"""Small deterministic, side-effect-free tools for the Luna Swarm harness."""

from __future__ import annotations

import difflib
import hashlib
import re
from fractions import Fraction
from typing import Any

from .common import HarnessError, dumps, loads, validate


_MAX_EXPR = 256
_MAX_JSON = 64 * 1024
_MAX_DIFF = 64 * 1024
_MAX_STATS = 1024 * 1024
_MAX_TOKENS = 256
_MAX_DEPTH = 32


def _schema(properties: dict[str, dict[str, Any]], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def specs() -> list[dict]:
    """Return OpenAI function-tool definitions in stable order."""
    string = {"type": "string"}
    definitions = [
        ("decimal_calc", "Evaluate a bounded arithmetic expression using exact decimal values.",
         {"expression": {**string, "minLength": 1, "maxLength": _MAX_EXPR}}, ["expression"]),
        ("json_query", "Select a JSON value with an RFC 6901 JSON Pointer; return canonical JSON and pointer.",
         {"text": {**string, "maxLength": _MAX_JSON}, "pointer": {**string, "maxLength": 2048}}, ["text"]),
        ("text_diff", "Create a stable unified diff between two strings.",
         {"before": {**string, "maxLength": _MAX_DIFF}, "after": {**string, "maxLength": _MAX_DIFF}}, ["before", "after"]),
        ("text_stats", "Return character, UTF-8 byte, line, and SHA-256 statistics for text.",
         {"text": {**string, "maxLength": _MAX_STATS}}, ["text"]),
    ]
    return [{"type": "function", "function": {"name": name, "description": description,
             "parameters": _schema(properties, required)}}
            for name, description, properties, required in definitions]


def _fraction_text(value: Fraction) -> str:
    """Format a terminating rational as a canonical finite decimal."""
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        raise HarnessError("NON_TERMINATING", "division has no finite decimal result")
    places = max(twos, fives)
    scaled = value.numerator * (2 ** (places - twos)) * (5 ** (places - fives))
    sign = "-" if scaled < 0 else ""
    digits = str(abs(scaled))
    if places:
        digits = digits.rjust(places + 1, "0")
        whole, frac = digits[:-places], digits[-places:].rstrip("0")
        digits = whole + ("." + frac if frac else "")
    return sign + digits


def _eval_expr(expression: str) -> Fraction:
    token_re = re.compile(r"\s*(?:(\d+(?:\.\d*)?|\.\d+)|([()+*/-]))")
    tokens: list[str] = []
    pos = 0
    while pos < len(expression):
        match = token_re.match(expression, pos)
        if not match:
            raise HarnessError("INVALID_EXPRESSION", f"unexpected character at position {pos}")
        tokens.append(match.group(1) or match.group(2))
        if len(tokens) > _MAX_TOKENS:
            raise HarnessError("LIMIT_EXCEEDED", "expression has too many tokens")
        pos = match.end()
    i = 0

    def atom(depth: int) -> Fraction:
        nonlocal i
        if depth > _MAX_DEPTH:
            raise HarnessError("LIMIT_EXCEEDED", "expression nesting is too deep")
        if i >= len(tokens):
            raise HarnessError("INVALID_EXPRESSION", "expected a number or parenthesized expression")
        if tokens[i] in ("+", "-"):
            sign = -1 if tokens[i] == "-" else 1
            i += 1
            return sign * atom(depth + 1)
        token = tokens[i]
        if token == "(":
            i += 1
            value = expr(depth + 1)
            if i >= len(tokens) or tokens[i] != ")":
                raise HarnessError("INVALID_EXPRESSION", "missing closing parenthesis")
            i += 1
            return value
        if token == ")" or token in ("*", "/"):
            raise HarnessError("INVALID_EXPRESSION", "expected a number")
        i += 1
        whole, dot, frac = token.partition(".")
        digits = (whole or "0") + frac
        return Fraction(int(digits), 10 ** len(frac))

    def term(depth: int) -> Fraction:
        nonlocal i
        value = atom(depth)
        while i < len(tokens) and tokens[i] in ("*", "/"):
            op = tokens[i]
            i += 1
            rhs = atom(depth)
            if op == "/" and rhs == 0:
                raise HarnessError("DIVISION_BY_ZERO", "cannot divide by zero")
            value = value * rhs if op == "*" else value / rhs
        return value

    def expr(depth: int = 0) -> Fraction:
        nonlocal i
        value = term(depth)
        while i < len(tokens) and tokens[i] in ("+", "-"):
            op = tokens[i]
            i += 1
            rhs = term(depth)
            value = value + rhs if op == "+" else value - rhs
        return value

    if not tokens:
        raise HarnessError("INVALID_EXPRESSION", "expression is empty")
    result = expr()
    if i != len(tokens):
        raise HarnessError("INVALID_EXPRESSION", "unexpected token after expression")
    return result


def _canonical_pointer(pointer: str) -> list[str]:
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise HarnessError("INVALID_POINTER", "JSON Pointer must be empty or start with '/'")
    parts = []
    for raw in pointer[1:].split("/"):
        if re.search(r"~(?![01])", raw):
            raise HarnessError("INVALID_POINTER", "JSON Pointer contains an invalid '~' escape")
        parts.append(raw.replace("~1", "/").replace("~0", "~"))
    return parts


def _pointer_for(parts: list[str]) -> str:
    return "" if not parts else "/" + "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)


def _check_json_depth(value: Any, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        raise HarnessError("LIMIT_EXCEEDED", "JSON nesting is too deep")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise HarnessError("INVALID_JSON", "JSON object keys must be strings")
            _check_json_depth(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_json_depth(child, depth + 1)


def call(name: str, args: dict) -> dict:
    schemas = {s["function"]["name"]: s["function"]["parameters"] for s in specs()}
    if name not in schemas:
        raise HarnessError("UNKNOWN_TOOL", f"unknown pure tool: {name}")
    validate(schemas[name], args)
    if name == "decimal_calc":
        return {"value": _fraction_text(_eval_expr(args["expression"].strip()))}
    if name == "json_query":
        value = loads(args["text"])
        _check_json_depth(value)
        parts = _canonical_pointer(args.get("pointer", ""))
        selected = value
        for part in parts:
            if isinstance(selected, dict):
                if part not in selected:
                    raise HarnessError("POINTER_NOT_FOUND", f"object key not found: {part}")
                selected = selected[part]
            elif isinstance(selected, list):
                if part == "-" or not re.fullmatch(r"0|[1-9][0-9]*", part):
                    raise HarnessError("POINTER_NOT_FOUND", f"invalid array index: {part}")
                index = int(part)
                if index >= len(selected):
                    raise HarnessError("POINTER_NOT_FOUND", f"array index out of range: {part}")
                selected = selected[index]
            else:
                raise HarnessError("POINTER_NOT_FOUND", f"cannot descend through scalar at {part}")
        return {"pointer": _pointer_for(parts), "value": dumps(selected)}
    if name == "text_diff":
        return {"diff": unified(args["before"], args["after"])}
    text = args["text"]
    return {"chars": len(text), "utf8_bytes": len(text.encode("utf-8")),
            "lines": len(text.splitlines()), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def unified(before: str, after: str) -> str:
    """Retain changes to line endings and mark unterminated lines in any hunk."""
    rows = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                fromfile="before", tofile="after")
    return "".join(row if row.endswith("\n") else row + "\n\\ No newline at end of file\n"
                   for row in rows)
