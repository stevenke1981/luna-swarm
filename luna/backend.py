"""Run one isolated ephemeral Codex process per role, using the existing login."""
import os
import subprocess
import tempfile
import time
from pathlib import Path

from . import MODEL, EFFORT
from .common import HarnessError, loads


def executable():
    # Do not implicitly pick up an executable from the caller's working directory.
    name = "codex.exe" if os.name == "nt" else "codex"
    for folder in os.get_exec_path():
        if os.path.isabs(folder):
            path = Path(folder) / name
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    raise HarnessError("NO_CODEX", "Install Codex CLI on PATH and run codex login.")


def doctor():
    try:
        path = executable()
        version = subprocess.run([path, "--version"], capture_output=True, timeout=10)
        login = subprocess.run([path, "login", "status"], capture_output=True, timeout=10)
        return {"cli": path, "version_cli": version.stdout.decode(errors="replace").strip()[:100],
                "logged_in": login.returncode == 0, "ready": not (version.returncode or login.returncode),
                "hint": "Run codex login if needed. Local checks do not confirm model access."}
    except (HarnessError, OSError, subprocess.TimeoutExpired):
        return {"ready": False, "hint": "Check codex --version and codex login status."}


def command():
    return [executable(), "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
            "-m", MODEL, "-c", f'model_reasoning_effort="{EFFORT}"', "-s", "read-only",
            "--disable", "shell_tool", "--disable", "plugins", "--disable", "apps",
            "--disable", "multi_agent", "--disable", "multi_agent_v2",
            "-c", 'web_search="disabled"', "--json", "-"]


def parse_events(data, rc):
    final = None
    usage = None
    warnings = 0
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            event = loads(line)
        except HarnessError:
            raise HarnessError("CODEX_PROTOCOL", "Invalid JSONL from codex exec.") from None
        if not isinstance(event, dict):
            raise HarnessError("CODEX_PROTOCOL", "Invalid event from codex exec.")
        kind = event.get("type")
        if kind == "turn.failed":
            raise HarnessError("CODEX_FAILED", "Codex turn failed. Check login, model access and usage limits.")
        if kind == "turn.completed":
            stats = event.get("usage") or {}
            usage = {k: v for k, v in stats.items() if type(v) is int and v >= 0} if isinstance(stats, dict) else {}
        if kind == "item.completed":
            item = event.get("item") or {}
            if not isinstance(item, dict):
                continue
            if item.get("type") == "error":
                warnings += 1
            if item.get("type") == "agent_message" and item.get("phase") in (None, "final_answer"):
                final = item.get("text")
    if rc:
        raise HarnessError("CODEX_EXIT", f"codex exec exited {rc}. Check CLI version, login and quota.")
    if usage is None or not isinstance(final, str) or not final.strip():
        raise HarnessError("INCOMPLETE", "No final answer and completed turn from Codex.")
    return {"answer": final.strip(), "usage": usage, "warnings": warnings}


def infer(prompt, cancel, timeout):
    args = command()
    if cancel.is_set():
        raise HarnessError("CANCELLED", "Cancelled before starting Codex.")
    try:
        with tempfile.TemporaryDirectory(prefix="luna-") as cwd:
            # The task never goes into argv or the shell. Only parse the JSON event stream.
            with subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                deadline = time.monotonic() + timeout
                data = prompt.encode("utf-8")
                try:
                    while True:
                        remaining = deadline - time.monotonic()
                        if cancel.is_set() or remaining <= 0:
                            code = "CANCELLED" if cancel.is_set() else "TIMEOUT"
                            raise HarnessError(code, "Stopped Codex. Partial usage may still count.")
                        try:
                            output, _ = process.communicate(data, timeout=min(0.3, remaining))
                            return parse_events(output, process.returncode)
                        except subprocess.TimeoutExpired:
                            data = None
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
    except OSError:
        raise HarnessError("CODEX_IO", "Check Codex CLI execution and temporary directory access.") from None
