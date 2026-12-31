"""Shared wire encoding and the deliberately small tool schema vocabulary."""
import json
import math
import operator


class HarnessError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}

    def as_dict(self):
        return {"code": self.code, "message": self.message, **(
            {"details": self.details} if self.details else {}
        )}


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def loads(text):
    try:
        data = json.loads(text, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite)
        # Reject unpaired Unicode surrogates before they reach a file or stdout.
        dumps(data).encode("utf-8")
        return data
    except (ValueError, RecursionError, TypeError, OverflowError) as exc:
        raise HarnessError("INVALID_JSON", "Expected valid UTF-8 JSON with unique keys and finite numbers.") from exc


def validate(schema, args):
    if not isinstance(args, dict):
        raise HarnessError("INVALID_ARGUMENT", "Tool arguments must be a JSON object.")
    fields = schema["properties"]
    missing = sorted(set(schema.get("required", [])) - args.keys())
    if missing:
        raise HarnessError("INVALID_ARGUMENT", "Missing fields: " + ", ".join(missing))
    if args.keys() - fields.keys():
        raise HarnessError("INVALID_ARGUMENT", "Allowed fields: " + ", ".join(fields))
    for key, value in args.items():
        rule = fields[key]
        if rule["type"] == "array":
            if (not isinstance(value, list) or not rule["minItems"] <= len(value) <= rule["maxItems"]
                    or any(not isinstance(v, str) or not 1 <= len(v) <= 4096 for v in value)):
                raise HarnessError("INVALID_ARGUMENT", f"Invalid list of paths for {key}.")
            continue
        expected = {"string": str, "integer": int, "boolean": bool}[rule["type"]]
        if type(value) is not expected:
            raise HarnessError("INVALID_ARGUMENT", f"{key} must be a {rule['type']}.")
        if "enum" in rule and value not in rule["enum"]:
            raise HarnessError("INVALID_ARGUMENT", f"{key} must be one of {rule['enum']}.")
        for boundary, compare in (("minimum", operator.lt), ("maximum", operator.gt),
                                  ("minLength", operator.lt), ("maxLength", operator.gt)):
            if boundary in rule:
                actual = len(value) if boundary.endswith("Length") else value
                if compare(actual, rule[boundary]):
                    raise HarnessError("INVALID_ARGUMENT", f"{key} requires {boundary} {rule[boundary]}.")


def spec(name, description, properties, required=()):
    parameters = {"type": "object", "properties": properties, "required": list(required),
                  "additionalProperties": False}
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters,
    }}
