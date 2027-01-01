"""CLI-only verification of trusted CMake projects. A staging directory is not a sandbox."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic
import xml.etree.ElementTree as ET

from .common import HarnessError, dumps
from .processes import verifier_tree
from .verify import digest, materialize, verification_directory
from .workspace import Workspace

_TIMEOUT = 120
_MAX_LOG = 4 * 1024 * 1024
_MAX_DETAIL = 4000  # characters of diagnostics for the next iteration
_ERROR = re.compile(r"(?i)(?:\b(?:fatal )?error(?: [A-Z]+\d+)?\s*:|undefined (?:reference|symbol)|multiple definition)")
_CPP = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".ipp", ".inl", ".tpp", ".cppm"}
# Do not start CMake (including project code) until verifier_tree has attached.
_LAUNCH = """import subprocess, sys
if sys.stdin.buffer.readline().strip() != b'start':
    sys.exit(2)
sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))
"""


def _tool(name, path):
    exe = name + (".exe" if os.name == "nt" else "")
    for directory in path.split(os.pathsep):
        p = Path(directory) / exe
        if p.is_absolute() and p.is_file() and os.access(p, os.X_OK):
            return str(p)
    raise HarnessError("CPP_TOOL", f"Install {name} on the trusted toolchain PATH.")


def _environment(folder):
    allow = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "INCLUDE", "LIB", "LIBPATH", "SDKROOT"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allow}
    path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    env.update(PATH=path, HOME=str(folder), USERPROFILE=str(folder), TMP=str(folder),
               TEMP=str(folder), TMPDIR=str(folder), LC_ALL="C", LANG="C")
    return env


def _errors(text):
    """One line per distinct compiler or linker error. Commands, notes and source excerpts are left out."""
    return "\n".join(dict.fromkeys(line.strip()[:400] for line in text.splitlines() if _ERROR.search(line)))


def _clean(text, folder, limit=1200):
    for path in (folder, Path.home()):
        for name in (str(path), path.as_posix()):
            text = re.sub(re.escape(name), "<local>", text, flags=re.I)
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if key:
        text = text.replace(key, "[redacted]")
    text = re.sub(r"(?i)(?:sk-[\w-]{8,}|gh[pousr]_\w+|(?:api[_-]?key|token|password|secret|authorization)"
                  r"\s*[:=][^\r\n]*)", "[redacted]", text)
    return "".join(c for c in text if c.isprintable() or c == "\n")[-limit:]


def _run(argv, folder, env, cancel):
    if cancel.is_set():
        raise HarnessError("CANCELLED", "C++ verification cancelled.")
    command = [sys.executable, "-I", "-B", "-c", _LAUNCH, *argv]
    with tempfile.TemporaryFile() as log, subprocess.Popen(
            command, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=os.name != "nt") as proc:
        deadline = monotonic() + _TIMEOUT
        with verifier_tree(proc):
            while proc.poll() is None:
                if cancel.wait(0.05):
                    raise HarnessError("CANCELLED", "C++ verification cancelled.")
                if monotonic() >= deadline:
                    return None, "C++ verification timed out."
                if os.fstat(log.fileno()).st_size > _MAX_LOG:
                    return None, "C++ verification exceeded the output limit."
        length = os.fstat(log.fileno()).st_size
        if length > _MAX_LOG:
            return None, "C++ verification exceeded the output limit."
        if argv[-2:] == ["-t", "deps"] and proc.returncode == 0:
            # Parse the complete report locally. Never expose absolute paths to the model.
            log.seek(0)
            return 0, log.read().decode("utf-8", errors="replace")
        if "--build" in argv and proc.returncode:
            log.seek(0)
            errors = _errors(log.read().decode("utf-8", errors="replace"))
            if errors:
                # The first errors matter most. Cleaning never adds more than a few characters per line.
                return proc.returncode, _clean(errors, folder, len(errors) * 2)[:_MAX_DETAIL]
        log.seek(max(0, length - 4 * _MAX_DETAIL))
        return proc.returncode, _clean(log.read().decode("utf-8", errors="replace"), folder, _MAX_DETAIL)


def _compiled(folder, deps, files):
    """Prove membership in valid object dependency records from this fresh build."""
    build = folder / "build"
    inputs = set()
    objects = set()
    valid = False
    for line in deps.splitlines():
        if not line.startswith("    "):
            hit = re.fullmatch(r"(.+\.(?:obj|o)): #deps \d+, deps mtime \d+ \(VALID\)", line)
            valid = bool(hit and (build / hit[1]).is_file())
            if valid:
                objects.add(Path(os.path.abspath(build / hit[1])))
        elif valid:
            inputs.add(Path(os.path.abspath(build / line[4:])))
    # MSVC's /showIncludes omits the translation unit itself. The compilation
    # database alone is insufficient: it also lists EXCLUDE_FROM_ALL targets.
    db = build / "compile_commands.json"
    if db.is_file() and not db.is_symlink() and db.stat().st_size <= _MAX_LOG:
        rows = json.loads(db.read_bytes())
        for row in rows:
            if "output" in row:
                cwd = Path(row["directory"])
                if Path(os.path.abspath(cwd / row["output"])) in objects:
                    inputs.add(Path(os.path.abspath(cwd / row["file"])))
    return sorted(name for name, content in files.items()
                  if content is not None and (folder / "src" / name) in inputs)


def _results(path):
    # Test output may contain text resembling CTest summaries. Count XML cases instead.
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_LOG:
            return []
        data = path.read_bytes()
        if b"<!DOCTYPE" in data:
            return []
        root = ET.fromstring(data)
        cases = root.findall("testcase")
        if root.tag != "testsuite" or str(len(cases)) != root.get("tests"):
            return []
        return cases
    except (ET.ParseError, OSError, ValueError):
        return []


class CppVerifier:
    """Copy only declared UTF-8 files. Keep build and test inputs out of editable paths."""

    def __init__(self, root, paths, extras, cancel):
        self.workspace = Workspace(root)
        self.cancel = cancel
        self.paths = tuple(paths)
        self.names = ["CMakeLists.txt", *(p for p in extras if p != "CMakeLists.txt")]
        names = [*self.paths, *self.names]
        if not self.paths or len({p.casefold() for p in names}) != len(names):
            raise HarnessError("INVALID_ARGUMENT", "C++ targets and verification inputs must be distinct.")
        for name in self.paths:
            self.workspace._path(name, allow_missing=True)
            if Path(name).suffix.lower() not in _CPP:
                raise HarnessError("INVALID_ARGUMENT", "Edit only C++ source and header files.")
        self.inputs = self._read()
        self.fingerprint = digest(dumps({p: digest(t) for p, t in self.inputs.items()}))

    def _read(self):
        inputs = {}
        size = 0
        for name in self.names:
            item = self.workspace.call("read_file", {"path": name})
            size += len(item["text"].encode("utf-8"))
            if size > 8_000_000:
                raise HarnessError("TOO_LARGE", "Limit additional C++ verification inputs to 8 MB.")
            inputs[name] = item["text"]
        return inputs

    def assert_unchanged(self):
        try:
            if self._read() == self.inputs:
                return
        except (HarnessError, OSError):
            pass
        raise HarnessError("STALE_FILE", "CMake or test inputs changed. Start a new verification.")

    def check(self, files, score=False):
        if set(files) != set(self.paths):
            raise HarnessError("OUT_OF_SCOPE", "C++ verification requires the exact declared target set.")
        if self.cancel.is_set():
            raise HarnessError("CANCELLED", "C++ verification cancelled.")
        self.assert_unchanged()
        result = {"ok": False, "check": "cpp23", "tests": 0, "functional_tests": "NOT_RUN",
                  "bytes": sum(len(v.encode("utf-8")) for v in files.values() if v is not None),
                  "steps": [], "compiled": [], "diagnostics": ""}
        try:
            with verification_directory() as temp:
                folder = Path(temp).resolve()
                env = _environment(folder)
                cmake, ninja, ctest = (_tool(t, env["PATH"]) for t in ("cmake", "ninja", "ctest"))
                materialize(folder / "src", {**self.inputs, **files})
                report = folder / "results.xml"
                commands = [
                    ("configure", [cmake, "-S", "src", "-B", "build", "-G", "Ninja",
                                   f"-DCMAKE_MAKE_PROGRAM={ninja}", "-DCMAKE_CXX_STANDARD=23",
                                   "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
                                   "-DCMAKE_CXX_STANDARD_REQUIRED=ON", "-DCMAKE_CXX_EXTENSIONS=OFF",
                                   "-DCMAKE_BUILD_TYPE=Release", "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"]),
                    ("build", [cmake, "--build", "build", "--parallel", "1", "--", "-k", "0"]),
                    ("deps", [ninja, "-C", "build", "-t", "deps"]),
                    ("ctest", [ctest, "--test-dir", "build", "--no-tests=error", "--verbose",
                               "--timeout", "30", "--output-junit", str(report)])]
                for step, command in commands:
                    if step == "ctest" and (report.exists() or report.is_symlink()):
                        raise HarnessError("CPP_REPORT", "CTest report already exists before running tests.")
                    code, detail = _run(command, folder, env, self.cancel)
                    result["steps"].append({"name": step, "exit": code})
                    if step == "ctest":
                        cases = _results(report)
                        result.update(tests=len(cases), functional_tests="FAIL")
                    if code != 0:
                        result["diagnostics"] = f"{step} failed. {detail}"
                        return result
                    if step == "deps":
                        try:
                            result["compiled"] = _compiled(folder, detail, files)
                        except (ValueError, TypeError, KeyError):
                            result["diagnostics"] = "Cannot verify compiler dependency records."
                            return result
                        missing = sorted(set(files) - set(result["compiled"]))
                        if missing:
                            result["diagnostics"] = "Not compiled or included by Ninja: " + ", ".join(missing)[:1000]
                            return result
                if not cases or any(c.get("status") != "run" or c.find("skipped") is not None
                                    or c.find("failure") is not None or c.find("error") is not None for c in cases):
                    result["diagnostics"] = "Require at least one CTest case and no skipped, disabled or failed cases."
                    return result
                result["functional_tests"] = "PASS"
                if score:
                    markers = [line.strip() for case in cases for line in case.findtext("system-out", "").splitlines()
                               if line.strip().startswith("LUNA_SCORE=")]
                    if len(markers) != 1 or not re.fullmatch(r"LUNA_SCORE=[0-9]{1,20}", markers[0]):
                        result["diagnostics"] = "Expected exactly one LUNA_SCORE=<nonnegative integer> in test output."
                        return result
                    result["score"] = int(markers[0].split("=")[1])
                result["ok"] = True
                return result
        except OSError:
            raise HarnessError("CPP_IO", "Check the C++ staging directory and toolchain.") from None
