"""Deterministic, bounded file tools for an agent workspace."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any

from .common import HarnessError, validate
from .pure import unified

_MAX_FILE = 1_000_000
_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "build", "dist", "target", "coverage"}
_SENSITIVE = re.compile(
    r"(^\.env(?:\.|$)|secret|credential|(?:^|[._-])tokens?(?:$|[._-])|(?:private|api).?key|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|\.(?:pem|key|p12|pfx)$)", re.I
)


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


def _str(minimum: int = 1, maximum: int = 4096) -> dict[str, Any]:
    return {"type": "string", "minLength": minimum, "maxLength": maximum}


def _int(minimum: int, maximum: int) -> dict[str, Any]:
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


_TOOLS = [
    ("list_files", "List visible workspace files in stable path order.", _schema({"path": _str(0, 4096), "limit": _int(1, 1000), "offset": _int(0, 1_000_000)})),
    ("read_file", "Read a bounded UTF-8 file, optionally selecting 1-based lines; includes SHA-256.", _schema({"path": _str(), "start_line": _int(1, 1_000_000), "end_line": _int(1, 1_000_000)}, ["path"])),
    ("search_text", "Search visible UTF-8 files for a literal substring in stable path and line order.", _schema({"query": _str(1, 4096), "path": _str(0, 4096), "limit": _int(1, 1000), "offset": _int(0, 1_000_000)}, ["query"])),
    ("file_hash", "Return the SHA-256 and byte size of a visible file.", _schema({"path": _str()}, ["path"])),
    ("edit_file", "Replace one unique exact text snippet. Preview by default. To save, pass current sha256 and dry_run=false in write mode.", _schema({"path": _str(), "old": _str(1, 200000), "new": _str(0, 200000), "sha256": _str(64, 64), "dry_run": {"type": "boolean"}}, ["path", "old", "new"])),
    ("create_file", "Create a new UTF-8 file exclusively; dry_run defaults to true. Set false to save when writable.", _schema({"path": _str(), "content": _str(0, 500000), "dry_run": {"type": "boolean"}}, ["path", "content"])),
]


class Workspace:
    def __init__(self, root: Path, write: bool = False):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise HarnessError("INVALID_ROOT", "Workspace root must be a directory")
        self.write = bool(write)

    def specs(self) -> list[dict]:
        return [{"type": "function", "function": {"name": n, "description": d, "parameters": p}} for n, d, p in _TOOLS]

    def call(self, name: str, args: dict) -> dict:
        if name not in {x[0] for x in _TOOLS}:
            raise HarnessError("UNKNOWN_TOOL", f"Unknown workspace tool: {name}")
        spec = next(x[2] for x in _TOOLS if x[0] == name)
        validate(spec, args)
        return getattr(self, "_" + name)(args)

    def _path(self, raw: str, *, allow_missing: bool = False) -> Path:
        if not raw or "\x00" in raw or ":" in raw or "\\" in raw:
            raise HarnessError("INVALID_PATH", "Use a nonempty relative path without ADS or backslashes")
        if any(part in ("", ".", "..") for part in raw.split("/")):
            raise HarnessError("INVALID_PATH", "Path must not contain empty, current, or parent components")
        p = PurePosixPath(raw)
        reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
        if p.is_absolute() or any(x in ("", ".", "..") or x.endswith((".", " ")) or x.split(".", 1)[0].upper() in reserved for x in p.parts):
            raise HarnessError("INVALID_PATH", "Path must stay inside the workspace")
        if not self._visible(p):
            raise HarnessError("SENSITIVE_FILE", "Hidden, generated or sensitive paths are blocked")
        candidate = self.root.joinpath(*p.parts)
        cur = self.root
        for part in p.parts:
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                if allow_missing:
                    continue
                raise HarnessError("NOT_FOUND", f"File not found: {raw}")
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                raise HarnessError("UNSAFE_PATH", "Reparse points and symlinks are not allowed")
        try:
            candidate.resolve(strict=not allow_missing).relative_to(self.root)
        except (ValueError, OSError):
            raise HarnessError("UNSAFE_PATH", "Path escapes workspace")
        return candidate

    @staticmethod
    def _visible(path: Path) -> bool:
        return not any(part.casefold() in _SKIP_DIRS or part.startswith(".") or _SENSITIVE.search(part) for part in path.parts)

    def _read_bytes(self, path: Path) -> bytes:
        try:
            if not path.is_file():
                raise HarnessError("NOT_FILE", "Path is not a regular file")
            with path.open("rb") as f:
                data = f.read(_MAX_FILE + 1)
        except OSError as e:
            raise HarnessError("IO_ERROR", str(e))
        if len(data) > _MAX_FILE:
            raise HarnessError("TOO_LARGE", f"Files are limited to {_MAX_FILE} bytes")
        return data

    def _walk_files(self, base: Path):
        for parent, dirs, files in os.walk(base, followlinks=False):
            here = Path(parent)
            keep = []
            for d in dirs:
                child = here / d
                if d.casefold() in _SKIP_DIRS or d.startswith(".") or _SENSITIVE.search(d):
                    continue
                try:
                    st = child.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                    continue
                keep.append(d)
            dirs[:] = sorted(keep, key=lambda x: (x.casefold(), x))
            for f in sorted(files, key=lambda x: (x.casefold(), x)):
                item = here / f
                if self._visible(item.relative_to(self.root)):
                    try:
                        st = item.lstat()
                        if stat.S_ISREG(st.st_mode) and not (getattr(st, "st_file_attributes", 0) & 0x400):
                            yield item
                    except OSError:
                        continue

    def _list_files(self, a: dict) -> dict:
        raw = a.get("path", "")
        base = self.root if raw in ("", ".") else self._path(raw)
        if not base.is_dir():
            raise HarnessError("NOT_DIRECTORY", "Path is not a directory")
        limit = a.get("limit", 500)
        offset = a.get("offset", 0)
        found = [f.relative_to(self.root).as_posix() for f in self._walk_files(base)]
        found.sort(key=lambda value: (value.casefold(), value))
        out = found[offset:offset + limit]
        return {"files": out, "truncated": offset + limit < len(found)}

    def _read_file(self, a: dict) -> dict:
        p = self._path(a["path"])
        data = self._read_bytes(p)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HarnessError("NOT_UTF8", "File is not valid UTF-8")
        lines = text.splitlines(keepends=True)
        start, end = a.get("start_line", 1), a.get("end_line", len(lines) or 1)
        if end < start:
            raise HarnessError("INVALID_RANGE", "end_line must be >= start_line")
        return {"path": a["path"], "text": "".join(lines[start - 1:end]), "start_line": start, "end_line": min(end, len(lines)), "sha256": hashlib.sha256(data).hexdigest(), "total_lines": len(lines)}

    def _search_text(self, a: dict) -> dict:
        query = a["query"]
        raw = a.get("path", "")
        base = self.root if raw in ("", ".") else self._path(raw)
        limit = a.get("limit", 100)
        matches = []
        offset = a.get("offset", 0)
        files = self._walk_files(base) if base.is_dir() else [base]
        for f in files:
            try:
                text = self._read_bytes(f).decode("utf-8")
            except (HarnessError, UnicodeDecodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if query in line:
                    if offset:
                        offset -= 1
                        continue
                    if len(matches) >= limit:
                        return {"matches": matches, "truncated": True}
                    start = max(0, line.index(query) - 256)
                    matches.append({"path": f.relative_to(self.root).as_posix(), "line": number,
                                    "text": line[start:start + max(2000, 256 + len(query))]})
        return {"matches": matches, "truncated": False}

    def _file_hash(self, a: dict) -> dict:
        data = self._read_bytes(self._path(a["path"]))
        return {"path": a["path"], "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    def _edit_file(self, a: dict) -> dict:
        p = self._path(a["path"])
        data = self._read_bytes(p)
        digest = hashlib.sha256(data).hexdigest()
        if a.get("sha256") and a["sha256"].lower() != digest:
            raise HarnessError("STALE_FILE", "SHA-256 does not match current file")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HarnessError("NOT_UTF8", "File is not valid UTF-8")
        old = a["old"]
        position = text.find(old)
        if position < 0 or position != text.rfind(old):
            raise HarnessError("SNIPPET_NOT_UNIQUE", "The old snippet must occur exactly once")
        updated = text.replace(old, a["new"], 1)
        new_data = updated.encode("utf-8")
        if len(new_data) > _MAX_FILE:
            raise HarnessError("TOO_LARGE", f"Files are limited to {_MAX_FILE} bytes")
        dry = a.get("dry_run", True)
        preview = unified(text, updated)
        if not dry:
            if not self.write:
                raise HarnessError("WRITE_DISABLED", "Workspace was opened read-only")
            if not a.get("sha256"):
                raise HarnessError("HASH_REQUIRED", "Applying an edit requires the current file SHA-256")
            if data != new_data:
                self._atomic_write(p, new_data, exclusive=False, expected_sha256=digest)
        return {"path": a["path"], "dry_run": dry, "changed": data != new_data, "old_sha256": digest, "new_sha256": hashlib.sha256(new_data).hexdigest(), "preview": preview[:8000], "preview_truncated": len(preview) > 8000}

    def _create_file(self, a: dict) -> dict:
        p = self._path(a["path"], allow_missing=True)
        data = a["content"].encode("utf-8")
        if len(data) > _MAX_FILE:
            raise HarnessError("TOO_LARGE", f"Files are limited to {_MAX_FILE} bytes")
        if not p.parent.is_dir():
            raise HarnessError("NOT_DIRECTORY", "Parent directory does not exist")
        if p.exists():
            raise HarnessError("ALREADY_EXISTS", "File already exists")
        dry = a.get("dry_run", True)
        if not dry:
            if not self.write:
                raise HarnessError("WRITE_DISABLED", "Workspace was opened read-only")
            self._atomic_write(p, data, exclusive=True)
        return {"path": a["path"], "dry_run": dry, "created": not dry, "sha256": hashlib.sha256(data).hexdigest()}

    def _atomic_write(self, path: Path, data: bytes, *, exclusive: bool, expected_sha256: str | None = None) -> None:
        import tempfile
        tmp = None
        try:
            if not path.parent.is_dir():
                raise HarnessError("NOT_DIRECTORY", "Parent directory does not exist")
            fd, name = tempfile.mkstemp(prefix=".workspace-", dir=path.parent)
            tmp = Path(name)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if exclusive:
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    raise HarnessError("ALREADY_EXISTS", "File already exists")
                tmp.unlink()
            else:
                current = self._read_bytes(self._path(path.relative_to(self.root).as_posix()))
                if hashlib.sha256(current).hexdigest() != expected_sha256:
                    raise HarnessError("STALE_FILE", "File changed while applying edit")
                mode = stat.S_IMODE(path.stat().st_mode)
                os.chmod(tmp, mode)
                os.replace(tmp, path)
        except HarnessError:
            raise
        except OSError as e:
            raise HarnessError("IO_ERROR", str(e))
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
