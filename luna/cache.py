"""Per-swarm coordination for OpenAI's prefix cache. No local prompts or answers are retained."""
import threading
from time import monotonic

from . import platform
from .common import dumps, HarnessError


def stop_batch(error):
    # A single truncated answer should not discard sibling work.
    return (not isinstance(error, HarnessError) or error.code in {
        "NO_KEY", "HTTP_401", "HTTP_403", "HTTP_404", "HTTP_429", "CANCELLED",
        "REQUEST_LIMIT", "TOKEN_LIMIT", "MODEL_MISMATCH", "LEDGER_IO", "BUDGET_LIMIT",
    })


def messages(instruction, shared, personal, states=()):
    """Order data from most to least reusable: files, task, one appended state per iteration, role."""
    blocks = []

    def mark(text):
        blocks.append({"type": "input_text", "text": text,
                       "prompt_cache_breakpoint": {"mode": "explicit"}})

    # Canonical JSON within each block. Never sort role/assignment keys ahead of shared data.
    reference = {k: shared[k] for k in ("files", "reference") if k in shared}
    first = instruction + "\n"
    if reference:
        first += dumps(reference) + "\n"
    task = dumps({k: v for k, v in shared.items() if k not in reference}) + "\n"
    if reference and len(first.encode()) >= 2048:
        mark(first)
        mark(task)
    else:
        mark(first + task)
    for state in states:
        mark(dumps(state) + "\n")
    # One request writes at most four boundaries, and a tool history uses one of them. Keep the files,
    # the previous iteration (to read) and this iteration (to write).
    for block in blocks[1:-2]:
        del block["prompt_cache_breakpoint"]
    blocks.append({"type": "input_text", "text": dumps(personal)})
    return [{"role": "user", "content": blocks}]


def long_prefix(inputs, tools):
    # A scheduling heuristic in bytes, not a tokenizer. Only API receipts establish a hit.
    size = sum(len(b["text"].encode()) for b in inputs[0]["content"] if "prompt_cache_breakpoint" in b)
    return size + (len(dumps(tools).encode()) if tools else 0) >= 3584


class Batch:
    """Let one actual worker populate a cold prefix before the rest start, at most once."""

    def __init__(self, mode, parallel):
        self.mode = mode
        self.parallel = parallel
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.warmup = False
        self.entered = 0
        self.started = 0
        self.wait_limit_reached = False
        self.usage = []

    def infer(self, prompt, cancel, timeout, *, claim=None, **kwargs):
        with self.lock:
            first = self.entered == 0
            if first:
                self.warmup = (self.mode == "auto" and self.parallel > 1
                               and long_prefix(prompt, kwargs.get("tools")))
            self.entered += 1
        if not first and self.warmup and not self.ready.is_set():
            start = monotonic()
            # Never consume a whole role deadline if the first response is slow.
            limit = min(3.0, timeout / 4)
            while not self.ready.wait(min(0.05, limit)):
                if cancel.is_set():
                    raise HarnessError("CANCELLED", "Cancelled during prefix warm-up.")
                if monotonic() - start >= limit:
                    self.wait_limit_reached = True
                    self.ready.set()
                    break
            timeout -= monotonic() - start
        try:
            if cancel.is_set():
                raise HarnessError("CANCELLED", "Cancelled before issuing a request.")
            if timeout <= 0:
                raise HarnessError("TIMEOUT", "Role deadline exceeded during prefix warm-up.")
            if claim is not None:
                claim()
            with self.lock:
                self.started += 1
            result = platform.infer(prompt, cancel, timeout, **kwargs)
            if isinstance(result, dict):
                with self.lock:
                    self.usage.append(result.get("usage", {}))
            return result
        except BaseException as exc:
            if stop_batch(exc):
                cancel.set()
            raise
        finally:
            if first:
                self.ready.set()

    def summary(self):
        rows = self.usage
        valid = [r for r in rows if type(r.get("input_tokens")) is int
                 and type(r.get("cached_tokens")) is int
                 and 0 <= r["cached_tokens"] <= r["input_tokens"]]
        total = sum(r["input_tokens"] for r in valid)
        cached = sum(r["cached_tokens"] for r in valid)
        hits = sum(r["cached_tokens"] > 0 for r in valid)
        complete = len(valid) == self.started and self.started > 0
        writes = [r.get("cache_write_tokens") for r in rows]
        return {"mode": self.mode, "warmup": self.warmup, "requests": self.started,
                "warmup_wait_limit_reached": self.wait_limit_reached,
                "reported_requests": len(valid), "hit_requests": hits,
                "cached_tokens": cached if complete else None,
                "input_tokens": total if complete else None,
                "cache_write_tokens": sum(writes) if complete and all(type(n) is int for n in writes) else None,
                "cached_input_pct": round(100 * cached / total, 3) if complete and total else None,
                "hit_request_pct": round(100 * hits / len(valid), 3) if complete else None}
