"""Local request accounting and optional, offline OpenAI usage-export reconciliation."""
import csv
import re
from collections import Counter
from datetime import datetime, timezone
from threading import Lock

from . import MODEL
from .common import HarnessError

_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens",
           "reasoning_tokens", "total_tokens")
_INPUT, _OUTPUT, _READ, _WRITE = _FIELDS[:4]


def _now():
    return datetime.now(timezone.utc).isoformat()


def _counts(usage):
    if not isinstance(usage, dict):
        return {}
    return {k: usage[k] for k in _FIELDS if type(usage.get(k)) is int and usage[k] >= 0}


def _code(error):
    # Retain only machine codes. Never persist server error bodies, messages or prompts.
    if error is None:
        return None
    if isinstance(error, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,47}", error):
        return error
    return "UNKNOWN_ERROR"


def _nanos(u):
    # Standard API list price in nanodollars per token. Reasoning is included in output.
    if not all(k in u for k in (_INPUT, _OUTPUT, _READ, _WRITE)):
        return None
    regular = u[_INPUT] - u[_READ] - u[_WRITE]
    if regular < 0 or u.get("reasoning_tokens", 0) > u[_OUTPUT]:
        return None
    incoming = regular * 100 + u[_READ] * 10 + u[_WRITE] * 125
    if u[_INPUT] > 272000:
        return incoming * 2 + u[_OUTPUT] * 750
    return incoming + u[_OUTPUT] * 500


def _cache(rows):
    valid = [u for u in rows if _INPUT in u and _READ in u and u[_READ] + u.get(_WRITE, 0) <= u[_INPUT]]
    ready = bool(rows) and len(valid) == len(rows)
    total = sum(u[_INPUT] for u in valid)
    read = sum(u[_READ] for u in valid)
    written = sum(u[_WRITE] for u in valid if _WRITE in u)
    hits = sum(u[_READ] > 0 for u in valid)
    return {"requests": len(rows), "reported_requests": len(valid), "hit_requests": hits,
            "input_tokens": total if ready else None, "cached_tokens": read if ready else None,
            "cache_write_tokens": written if ready and all(_WRITE in u for u in valid) else None,
            "cached_input_pct": round(read * 100 / total, 3) if ready and total else None,
            "hit_request_pct": round(hits * 100 / len(rows), 3) if ready else None}


class Meter:
    """Reserve before dispatch. Unknown usage, including interrupted calls, keeps its full cap."""

    def __init__(self, max_requests, max_output_tokens, max_total_output_tokens, saved=None):
        if (type(max_requests) is not int or max_requests < 1 or any(
                x is not None and (type(x) is not int or x < 1)
                for x in (max_output_tokens, max_total_output_tokens))):
            raise HarnessError("INVALID_ARGUMENT", "Use positive request and token limits.")
        self.limit = max_requests
        self.cap = max_output_tokens
        self.total = max_total_output_tokens
        self._lock = Lock()
        self._rows = []
        self._active = 0
        self._reserved = 0
        if saved is not None:
            if not isinstance(saved, list):
                raise HarnessError("INVALID_USAGE", "Expected a request ledger.")
            for row in saved:
                self._restore(row)

    def _restore(self, row):
        # Rebuild from the narrow schema rather than trusting saved totals or extra fields.
        if (not isinstance(row, dict) or row.get("ticket") != len(self._rows) + 1
                or type(row.get("parallel")) is not int or not 1 <= row["parallel"] <= row["ticket"]
                or not isinstance(row.get("role"), str) or not isinstance(row.get("usage"), dict)
                or "cap" not in row or "end" not in row or "start" not in row):
            raise HarnessError("INVALID_USAGE", "Malformed saved request.")
        ticket = self.claim(row["role"], row["cap"])
        copy = self._rows[-1]
        copy.update(start=_utc(row["start"]).isoformat(), parallel=row["parallel"])
        if row["end"] is None:
            self.record(ticket, None, "INTERRUPTED")
        else:
            self.record(ticket, row["usage"], row.get("error"))
            copy["end"] = _utc(row["end"]).isoformat()

    @property
    def rows(self):
        with self._lock:
            return [{**r, "usage": r["usage"].copy()} for r in self._rows]

    def claim(self, role, cap):
        with self._lock:
            if len(self._rows) >= self.limit:
                raise HarnessError("REQUEST_LIMIT", "Stopped at the configured request limit.")
            if ((cap is None and (self.cap is not None or self.total is not None)) or
                    (cap is not None and (type(cap) is not int or cap < 1
                                          or (self.cap is not None and cap > self.cap)
                                          or (self.total is not None and self._reserved + cap > self.total)))):
                raise HarnessError("TOKEN_LIMIT", "Requested output exceeds the available token budget.")
            tag = role if isinstance(role, str) and re.fullmatch(r"(?:[WLS]|PS)[0-9]{1,3}", role) else "unknown"
            ticket = len(self._rows) + 1
            self._active += 1
            self._reserved += cap or 0
            self._rows.append({"ticket": ticket, "role": tag, "cap": cap, "start": _now(),
                               "parallel": self._active, "end": None, "error": None, "usage": {}})
            return ticket

    def record(self, ticket, usage, error=None):
        with self._lock:
            if type(ticket) is not int or not 1 <= ticket <= len(self._rows) or self._rows[ticket - 1]["end"]:
                raise HarnessError("INVALID_USAGE", "Unknown or already settled request.")
            row = self._rows[ticket - 1]
            counts = _counts(usage)
            nanos = _nanos(counts)
            row.update(usage=counts, error=_code(error), end=_now(),
                       estimated_usd=nanos / 1_000_000_000 if nanos is not None else None)
            self._active -= 1
            if _OUTPUT in counts:
                self._reserved += counts[_OUTPUT] - (row["cap"] or 0)

    def summary(self):
        with self._lock:
            receipts = [r["usage"] for r in self._rows]
            peak = max((r["parallel"] for r in self._rows), default=0)
            reserved, pending = self._reserved, self._active
            errors = sum(r["error"] is not None for r in self._rows)
        totals = Counter()
        for receipt in receipts:
            totals.update(receipt)
        prices = [_nanos(u) for u in receipts]
        complete = all(price is not None for price in prices)
        amount = sum(prices) / 1_000_000_000 if complete else None
        return {"requests": len(receipts), "failed_requests": errors, "pending_requests": pending,
                "peak_parallel": peak, "reserved_output_tokens": reserved,
                "usage": dict(totals), "usage_complete": complete, "cache": _cache(receipts),
                "estimated_usd": amount, "billing_status": "estimate_only" if complete else "incomplete"}


def _utc(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise HarnessError("INVALID_ARGUMENT", "Expected ISO 8601 times, default UTC.") from None


def _integer(value):
    # OpenAI exports can contain integral values as strings such as "318.0".
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}(?:\.0+)?", value):
        raise ValueError
    return int(value.partition(".")[0])


def reconcile(csv_path, start, end, *, project=None):
    """Aggregate fully enclosed [start, end) UTC buckets. Never infer a charge or a run ID."""
    start, end = _utc(start), _utc(end)
    if start >= end:
        raise HarnessError("INVALID_ARGUMENT", "End must be after start.")
    fields = {"num_model_requests": "requests", _INPUT: _INPUT, _OUTPUT: _OUTPUT,
              "input_cached_tokens": _READ, "input_cache_write_tokens": _WRITE}
    required = {"model", "start_time_iso", "end_time_iso", "num_model_requests", _INPUT, _OUTPUT}
    if project is not None:
        required.add("project_id")
    tiers = {"incentivized-tier": Counter(), "other": Counter(), "unknown": Counter()}
    total = Counter()
    missing = set()
    matched = 0
    try:
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            header = reader.fieldnames or []
            if not required.issubset(header) or len(header) != len(set(header)):
                raise ValueError
            for entry in reader:
                if entry["model"] != MODEL or (project is not None and entry["project_id"] != project):
                    continue
                left, right = _utc(entry["start_time_iso"]), _utc(entry["end_time_iso"])
                if right <= left or None in entry:
                    raise ValueError
                if left >= end or right <= start:
                    continue
                if left < start or right > end:
                    raise HarnessError("PARTIAL_BUCKET", "Align the interval with complete CSV buckets.")
                counts = {}
                for column, key in fields.items():
                    if not entry.get(column) and column not in required:
                        missing.add(key)
                    else:
                        counts[key] = _integer(entry[column])
                if counts.get(_READ, 0) + counts.get(_WRITE, 0) > counts[_INPUT]:
                    raise ValueError
                tier = entry.get("service_tier")
                name = "incentivized-tier" if tier == "incentivized-tier" else ("other" if tier else "unknown")
                tiers[name].update(counts)
                total.update(counts)
                matched += 1
    except (OSError, csv.Error, ValueError, UnicodeError):
        raise HarnessError("INVALID_CSV", "Use an OpenAI usage export grouped by model and service tier.") from None
    requests = total["requests"]
    free = tiers["incentivized-tier"]["requests"]
    status = "unknown"
    if requests and free:
        status = "incentivized-tier" if free == requests else "mixed"
    return {"model": MODEL, "start": start.isoformat(), "end": end.isoformat(),
            "matched_rows": matched, "requests": requests, "billing_status": status,
            "usage": {k: v for k, v in total.items() if k != "requests" and k not in missing},
            "tiers": {k: {f: v for f, v in t.items() if f not in missing} for k, t in tiers.items() if t}}
