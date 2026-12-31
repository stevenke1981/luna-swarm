"""Resolve only OPENAI_API_KEY. No expansion, shell evaluation or cwd search."""
import os
from pathlib import Path

from .common import HarnessError


def default_file():
    location = Path(__file__).resolve().parent.parent
    if location.suffix == ".pyz":
        location = location.parent
        if location.name == "dist":
            location = location.parent
    return location / ".env"


def read_key(path):
    try:
        with path.open("rb") as file:
            raw = file.read(65537)
        if len(raw) > 65536:
            raise HarnessError("ENV_FILE", "Configuration exceeds 64 KiB.")
        lines = raw.decode("utf-8-sig").splitlines()
    except (UnicodeError, OSError):
        raise HarnessError("ENV_FILE", "Cannot read UTF-8 configuration file.") from None
    key = None
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if name.strip() != "OPENAI_API_KEY":
            continue
        if not sep or key is not None:
            raise HarnessError("ENV_FILE", "Expected one OPENAI_API_KEY assignment.")
        key = value.strip()
        if key.startswith(("'", '"')):
            if len(key) < 2 or key[0] != key[-1]:
                raise HarnessError("ENV_FILE", "Unmatched quotes in OPENAI_API_KEY.")
            key = key[1:-1]
        if not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
            raise HarnessError("ENV_FILE", "Use an ASCII key with no embedded whitespace.")
    return key or ""


def configure(explicit=None):
    if explicit is None and os.getenv("OPENAI_API_KEY", "").strip():
        return "environment"
    path = explicit if explicit is not None else default_file()
    if explicit is None and not path.is_file():
        return "missing"
    key = read_key(path)
    if not key:
        if explicit is not None:
            raise HarnessError("ENV_FILE", "Selected file has no OPENAI_API_KEY. No fallback.")
        return "missing"
    os.environ["OPENAI_API_KEY"] = key
    return "explicit_file" if explicit is not None else "project_env"
