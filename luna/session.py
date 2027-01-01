"""Metered inference with workspace-bound role checkpoints."""
from threading import RLock
from time import monotonic
from pathlib import Path

from . import __version__, MODEL, EFFORT
from .common import HarnessError, dumps
from .usage import Meter
from .verify import digest


def run_directory(root):
    return Path.home() / ".luna-swarm" / "runs" / digest(str(root))[:24]


class Session:
    def __init__(self, args, schedule, batch, ledger, *, coding=None, context=None):
        self.batch, self.book = batch, ledger
        self.lock = RLock()
        self.schedule = schedule
        self.kind = "code" if coding else "run"
        self.attempts = args.get("retries", 1)
        default = schedule["agents"] * (4 if coding else 1 + self.attempts) + (8 if coding else 0)
        self.state = ledger.data if ledger else {}
        limits = self.state.get("limits", {})
        self.limit = args.get("max_requests", limits.get("max_requests", default))
        self.maximum = args.get("max_output_tokens", limits.get("max_output_tokens", 8192))
        self.raised = "max_output_tokens" in args
        total = args.get("max_total_output_tokens", limits.get("max_total_output_tokens"))
        if total:
            self.maximum = min(self.maximum, total // (self.limit if coding else schedule["agents"]))
        if self.maximum < 16 or self.limit < schedule["agents"]:
            raise HarnessError("INVALID_ARGUMENT", "Allow a request and at least 16 output tokens per agent.")
        self.adaptive = args.get("adaptive", True)
        options = {k: v for k, v in args.items() if k not in {
            "resume", "retries", "max_requests", "max_output_tokens", "max_total_output_tokens",
            "timeout", "iterations", "max_steps", "adaptive", "cache_mode"}}
        signature = digest(dumps([__version__, self.kind, options, schedule, context,
                                  coding.original if coding else None, coding.test if coding else None,
                                  coding.metric if coding else None,
                                  coding.cpp.fingerprint if coding and coding.cpp else None]))
        if self.state and self.state.get("signature") != signature:
            raise HarnessError("RESUME_MISMATCH", "Task, permissions, files or verifier changed.")
        if args.get("resume") and not ledger:
            raise HarnessError("NO_LEDGER", "Enable persistent storage to resume.")
        self.state["signature"] = signature
        self.done = self.state.setdefault("done", {})
        self.retries = self.state.get("retries", 0)
        self.reused = []
        self.meter = Meter(self.limit, self.maximum, total, self.state.get("rows"))
        self.state["limits"] = dict(max_requests=self.limit, max_output_tokens=self.maximum,
                                    max_total_output_tokens=total)
        self.started = monotonic()
        self.save()

    def summary(self, status):
        info = self.meter.summary()
        info["cache"] = {**self.batch.summary(), **info["cache"]}
        return dict(info, status=status, completed_roles=sorted(self.done), **self.state["limits"], mode=self.kind, model=MODEL, effort=EFFORT,
                    agents=self.schedule["agents"], parallel=self.schedule["parallel"],
                    completed=sum(k.startswith("1:") for k in self.done), retries=self.retries,
                    elapsed_ms=round((monotonic() - self.started) * 1000))

    def save(self, status="running"):
        if self.book:
            with self.lock:
                self.state.update(rows=self.meter.rows, retries=self.retries, summary=self.summary(status))
                self.book.save()

    def close(self, result, success):
        status = "completed" if success else "paused"
        info = self.summary(status)
        result.update(info)
        result["receipts"] = self.meter.rows
        result["reused_roles"] = self.reused
        if self.book:
            result["run_id"] = self.book.id
            if success:
                self.book.finish(info)
            else:
                self.save(status)

    def perform(self, role, coding, execute):
        """Reuse only finished roles, rebuilding the staged candidates for the lead."""
        key = f'{coding.iteration if coding else 1}:{role["id"]}'
        with self.lock:
            old = self.done.get(key)
            if old:
                if coding:
                    if old.get("inputs") != digest(dumps(coding.files)):
                        raise HarnessError("RESUME_MISMATCH", "Staged files changed before recovery.")
                    with coding.lock:
                        for pid, proposal in old["proposals"].items():
                            if proposal[0] not in coding.paths:
                                raise HarnessError("RESUME_MISMATCH", "Unlisted proposal path.")
                            coding.candidates[pid] = proposal
                        if role["id"] == "L01":
                            coding.select(old["ids"])
                self.reused.append(key)
                return old["result"]
        result = execute()
        if not isinstance(result, dict) or not isinstance(result.get("answer"), str) or not result["answer"].strip():
            raise HarnessError("INCOMPLETE", "Empty agent output.")
        with self.lock:
            entry = {"result": result}
            if coding:
                entry["inputs"] = digest(dumps(coding.files))
                with coding.lock:
                    entry["proposals"] = {k: coding.candidates[k] for k in result.get("proposals", [])}
                if role["id"] == "L01":
                    entry["ids"] = result["actions"][-1]["ids"]
            self.done[key] = entry
            self.save()
        return result

    def infer(self, agent, prompt, cancel, timeout, *, receipt=None, **kwargs):
        initial = 4096 if agent == "L01" else (1536 if len(dumps(prompt)) < 6000 else 2048)
        cap = min(initial, self.maximum) if self.adaptive else self.maximum
        deadline = monotonic() + timeout
        for attempt in range(self.attempts + 1):
            ticket = None

            def claim():
                nonlocal ticket
                with self.lock:
                    ticket = self.meter.claim(agent, cap)
                    if receipt is not None:
                        receipt["requests"] += 1
                    self.retries += int(attempt > 0)
                    self.save()

            try:
                answer = self.batch.infer(prompt, cancel, timeout, claim=claim,
                                          max_output_tokens=cap, **kwargs)
            except BaseException as exc:
                if ticket is not None:
                    self.meter.record(ticket, getattr(exc, "details", {}).get("usage"),
                                      getattr(exc, "code", "UNKNOWN"))
                    self.save()
                if (not isinstance(exc, HarnessError) or exc.code != "INCOMPLETE"
                        or exc.details.get("reason") != "max_output_tokens"
                        or attempt == self.attempts or cancel.is_set()):
                    raise
                timeout = deadline - monotonic()
                if timeout <= 0:
                    raise
                # A caller who raised the limit must be able to reach it before the run stops.
                final = self.raised and attempt + 1 == self.attempts
                cap = self.maximum if final else min(cap * 2, self.maximum)
                continue
            self.meter.record(ticket, answer.get("usage"))
            self.save()
            return answer
