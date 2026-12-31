"""Private local checkpoints. Writers hold a kernel lock for the full run.

Only summary projections are public. The caller serializes updates to .data
and explicitly saves at recovery boundaries. Secrets never belong in .data.
"""
from datetime import datetime, timezone
import errno
import os
from pathlib import Path
import re
import secrets
import stat
import time

from . import EFFORT, MODEL
from .common import HarnessError, dumps, loads


_MAX_BYTES = 32 * 1024 * 1024
_ID = re.compile(r"[0-9a-f]{32}")
_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_USAGE = {"input_tokens", "output_tokens", "reasoning_tokens", "total_tokens",
          "cached_tokens", "cache_write_tokens"}
_COUNTERS = {"agents", "completed", "parallel", "requests", "retries", "elapsed_ms",
             "failed", "iterations", "best_iteration", "max_requests", "max_output_tokens", "max_total_output_tokens", "pending",
             "failed_requests", "pending_requests", "peak_parallel", "reserved_output_tokens"}
_CACHE = {"requests", "reported_requests", "hit_requests", "input_tokens",
          "cached_tokens", "cache_write_tokens", "cached_input_pct", "hit_request_pct"}
_MODES = {"code", "run", "auto", "luna_code", "luna_run", "luna_auto"}
_ENUMS = {
    "tool": _MODES, "mode": _MODES, "kind": _MODES, "action": _MODES,
    "model": {MODEL}, "effort": {EFFORT}, "provider": {"openai"}, "billing": {"openai_api"},
    "status": {"running", "started", "pending", "interrupted", "partial", "failed", "cancelled",
               "incomplete", "paused", "completed", "complete", "finished", "success", "done",
               "error", "verified", "pass", "fail", "stopped", "retrying", "resumable"},
    "billing_status": {"estimated", "unknown", "standard", "incentivized-tier", "complimentary", "unverified",
                       "estimate_only", "incomplete", "mixed"},
}


def _check_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise HarnessError("INVALID_ARGUMENT", "Expected a 32-character lowercase hex run ID.")
    return value


def _numbers(obj, keys):
    return {k: v for k, v in obj.items() if k in keys and type(v) in (int, float) and 0 <= v <= 2**63 - 1}


def _summary(run_id, data, finished, timestamp):
    fields = data.get("summary")
    fields = fields if isinstance(fields, dict) else {}
    result = {"run_id": run_id, "finished": finished, "updated_utc": timestamp,
              "status": "completed" if finished else "pending", **_numbers(fields, _COUNTERS)}
    roles = fields.get("completed_roles")
    if isinstance(roles, list):
        result["completed_roles"] = sorted({r for r in roles if isinstance(r, str)
                                            and re.fullmatch(r"[1-6]:(W[0-2][0-9]|L01)", r)})
    for k, options in _ENUMS.items():
        val = fields.get(k)
        if isinstance(val, str) and val.lower() in options:
            result[k] = val
    if isinstance(fields.get("usage_complete"), bool):
        result["usage_complete"] = fields["usage_complete"]
    cost = fields.get("estimated_usd")
    if (type(cost) in (float, int) and 0 <= cost <= 10**12) or (
            isinstance(cost, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,18})?", cost)):
        result["estimated_usd"] = cost
    elif "estimated_usd" in fields and cost is None:
        result["estimated_usd"] = None
    for name, keys in (("usage", _USAGE), ("cache", _CACHE)):
        if isinstance(fields.get(name), dict):
            result[name] = _numbers(fields[name], keys)
    cache = fields.get("cache")
    if isinstance(cache, dict):
        for key in _CACHE:
            if key in cache and cache[key] is None:
                result["cache"][key] = None
        if cache.get("mode") in ("parallel", "auto"):
            result["cache"]["mode"] = cache["mode"]
        for key in ("warmup", "warmup_wait_limit_reached"):
            if isinstance(cache.get(key), bool):
                result["cache"][key] = cache[key]
    return result


def _safe(path, *, directory=False, private=True):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (not valid or getattr(info, "st_file_attributes", 0) & 0x400
            or (private and os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise HarnessError("UNSAFE_PATH", "Use a private local ledger without links or reparse points.")
    return True


def _directory(base, create=False):
    folder = Path(base) if base is not None else Path.home() / ".luna-swarm" / "runs"
    if not folder.is_absolute() or ".." in folder.parts or folder == folder.parent:
        raise HarnessError("UNSAFE_PATH", "Expected an absolute local ledger directory.")
    for path in (*reversed(folder.parents), folder):
        private = path == folder or (base is None and path == folder.parent)
        if not _safe(path, directory=True, private=private):
            if not create:
                return None
            path.mkdir(mode=0o700, exist_ok=True)
            if not _safe(path, directory=True, private=private):
                raise HarnessError("LEDGER_IO", "Cannot prepare the ledger directory.")
    return folder


def _read(folder, run_id):
    if folder is None or not _safe(folder / (run_id + ".json")):
        raise HarnessError("RUN_NOT_FOUND", "No checkpoint for this run.")
    path = folder / (run_id + ".json")
    with os.fdopen(os.open(path, os.O_RDONLY | _FLAGS), "rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    try:
        if len(raw) <= _MAX_BYTES:
            obj = loads(raw)
            if (isinstance(obj, dict) and obj.get("schema") == 1 and obj.get("run_id") == run_id
                    and isinstance(obj.get("data"), dict) and type(obj.get("finished")) is bool
                    and isinstance(obj.get("updated_utc"), str)):
                timestamp = datetime.fromisoformat(obj["updated_utc"]).astimezone(timezone.utc).isoformat()
                return obj["data"], obj["finished"], timestamp
    except (HarnessError, ValueError, OverflowError):
        pass
    raise HarnessError("LEDGER_CORRUPT", "Invalid checkpoint. Do not replay without checking prior usage.")


def _lock(path):
    _safe(path)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | _FLAGS, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise HarnessError("RUN_BUSY", "Another process owns this run.") from None
        raise
    return fd


def _io_error():
    return HarnessError("LEDGER_IO", "Cannot access the local checkpoint. Check permissions and available disk space.")


class Ledger:
    def __init__(self, run_id: str | None = None, *, base=None, defer=False):
        self._id = secrets.token_hex(16) if run_id is None else _check_id(run_id)
        self._base = base
        self._new = run_id is None
        self._defer = defer
        self._fd = None
        self._finished = False
        self.data = {}

    @property
    def id(self):
        return self._id

    def __enter__(self):
        if self._fd is not None:
            raise HarnessError("RUN_BUSY", "This ledger is already open.")
        try:
            folder = _directory(self._base, create=self._new)
            if folder is None:
                raise HarnessError("RUN_NOT_FOUND", "No checkpoint for this run.")
            self._path = folder / (self.id + ".json")
            exists = _safe(self._path)
            if self._new and exists:
                raise HarnessError("RUN_BUSY", "A run with that ID already exists.")
            if not self._new and not exists:
                raise HarnessError("RUN_NOT_FOUND", "No checkpoint for this run.")
            self._fd = _lock(self._path.with_suffix(".lock"))
            try:
                if self._new:
                    if _safe(self._path):
                        raise HarnessError("RUN_BUSY", "A run with that ID already exists.")
                    if not self._defer:
                        self.save()
                    self._new = False
                else:
                    self.data, self._finished, _ = _read(folder, self.id)
                    if self._finished:
                        raise HarnessError("RUN_FINISHED", "Completed runs cannot be resumed.")
                return self
            except BaseException:
                self.__exit__(None, None, None)
                raise
        except OSError:
            raise _io_error() from None

    def __exit__(self, *exc):
        if self._fd is not None:
            os.close(self._fd)  # OS releases the lock on close or process termination.
            self._fd = None

    def save(self):
        self._write(self.data, False)

    def finish(self, summary=None):
        clean = _summary(self.id, self.data if summary is None else {"summary": summary}, True,
                         datetime.now(timezone.utc).isoformat())
        self._write({"summary": clean}, True)
        self._finished = True
        self.data = {"summary": clean}

    def _write(self, data, finished):
        if self._fd is None or self._finished:
            raise HarnessError("LEDGER_CLOSED", "Checkpoint is closed for writing.")
        if not isinstance(data, dict):
            raise HarnessError("INVALID_ARGUMENT", "Checkpoint must be a JSON object.")
        try:
            raw = dumps({"schema": 1, "run_id": self.id, "finished": finished, "data": data,
                         "updated_utc": datetime.now(timezone.utc).isoformat()}).encode()
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise HarnessError("INVALID_ARGUMENT", "Checkpoint must contain finite JSON data.") from None
        if len(raw) > _MAX_BYTES:
            raise HarnessError("LEDGER_SIZE", "Checkpoint exceeds 32 MiB.")
        # A fixed, run-local staging name lets resume replace an interrupted save.
        temp = self._path.with_suffix(".tmp")
        try:
            if _directory(self._base) != self._path.parent:
                raise _io_error()
            _safe(self._path)
            _safe(temp)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _FLAGS, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                for attempt in range(6):
                    try:
                        os.replace(temp, self._path)
                        break
                    except PermissionError:
                        # A concurrent reader on Windows may briefly prevent replacement.
                        if os.name != "nt" or attempt == 5:
                            raise
                        time.sleep(0.02)
                if os.name == "posix":
                    parent = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(parent)
                    finally:
                        os.close(parent)
            finally:
                temp.unlink(missing_ok=True)
        except OSError:
            raise _io_error() from None


def read_summary(run_id, *, base=None):
    _check_id(run_id)
    try:
        return _summary(run_id, *_read(_directory(base), run_id))
    except OSError:
        raise _io_error() from None


def list_runs(*, base=None):
    try:
        folder = _directory(base)
        if folder is None:
            return []
        rows = [read_summary(path.stem, base=base) for path in folder.glob("*.json")
                if _ID.fullmatch(path.stem)]
        return sorted(rows, key=lambda row: (row["updated_utc"], row["run_id"]), reverse=True)
    except OSError:
        raise _io_error() from None
