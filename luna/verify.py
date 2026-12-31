"""Deterministic checks on copies. A trusted unittest file can be selected only by CLI."""
import ast
import hashlib
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from contextlib import contextmanager

from .common import HarnessError
from .processes import verifier_tree


def digest(text):
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def materialize(base, files):
    for name, text in files.items():
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            target.write_bytes(text.encode("utf-8"))


def syntax(name, text):
    try:
        ast.parse(text, filename=name)
        compile(text, name, "exec", dont_inherit=True)
        return {"valid": True}
    except (ValueError, OverflowError, SyntaxError, RecursionError) as exc:
        return {"valid": False, "diagnostic": str(exc)[:300]}


# Do not pass a shell string or import project files into the MCP server.
_RUNNER = """import sys, unittest, os
if sys.stdin.buffer.readline().strip() != b"start":
    sys.exit(2)
sys.path.insert(0, os.getcwd())
suite = unittest.defaultTestLoader.discover('.', pattern=sys.argv[1])
r = unittest.TextTestRunner(verbosity=1).run(suite)
if not r.testsRun or r.skipped or not r.wasSuccessful():
    sys.exit(1)
if sys.argv[2] == "score":
    import math
    value = sys.modules[sys.argv[1][:-3]].luna_score()
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("luna_score() must return a nonnegative finite number")
    print("LUNA_SCORE", repr(value), flush=True)
"""


@contextmanager
def verification_directory():
    temp = tempfile.TemporaryDirectory(prefix="luna-check-")
    try:
        yield temp.name
    finally:
        # Windows may still hold a directory open briefly after the job becomes empty.
        for attempt in range(21):
            try:
                temp.cleanup()
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 20:
                    raise
                sleep(0.05)


def check(files, test, cancel, score=False):
    for name, text in files.items():
        if name.lower().endswith(".py") and text is not None:
            status = syntax(name, text)
            if not status["valid"]:
                return {"ok": False, "check": "python_syntax", "path": name, **status}
    # A reproducible size objective for tasks explicitly requesting --optimize.
    size = sum(len(v.encode()) for v in files.values() if v is not None)
    if not test:
        checked = [p for p in files if p.lower().endswith(".py") and files[p] is not None]
        return {"ok": True, "check": "syntax_only" if checked else "files_only",
                "python_files": checked, "functional_tests": "NOT_RUN", "bytes": size}
    name, source = test
    with verification_directory() as folder:
        materialize(Path(folder), {**files, name: source})
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL"}}
        args = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _RUNNER, name, "score" if score else "test"]
        with tempfile.TemporaryFile() as log, subprocess.Popen(
                args, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=log, start_new_session=os.name != "nt",
                stderr=subprocess.STDOUT) as proc:
            deadline = monotonic() + 20
            with verifier_tree(proc):
                while proc.poll() is None:
                    if cancel.wait(0.05):
                        raise HarnessError("CANCELLED", "Cancelled testing.")
                    if monotonic() >= deadline:
                        return {"ok": False, "check": "unittest", "diagnostic": "timeout"}
            log.seek(max(0, log.tell() - 2048))
            out = log.read().decode("utf-8", "replace").replace(folder, "<test>")
            hit = re.search(r"Ran (\d+) tests? in ", out)
            count = int(hit.group(1)) if hit else 0
            ok = proc.returncode == 0 and count > 0
            metric = {}
            if ok and score:
                marker = re.search(r"^LUNA_SCORE ([0-9.eE+\-]+)\s*\Z", out, re.M)
                if marker is None or not math.isfinite(float(marker[1])):
                    raise HarnessError("SCORE_MISSING", "Use a test module with a finite luna_score() result.")
                metric["score"] = float(marker[1])
            return {**metric, "ok": ok, "check": "unittest", "tests": count, "exit": proc.returncode,
                    "bytes": size, **({} if ok else {"diagnostic": out[-1000:]})}
