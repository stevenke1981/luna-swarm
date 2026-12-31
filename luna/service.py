"""One API for terminal and MCP. Model quota is used by luna_run, luna_code and luna_auto."""
from contextlib import nullcontext

from .session import Session, run_directory
from .ledger import Ledger, list_runs, read_summary
from pathlib import Path
from threading import Event, Lock

from . import EFFORT, MODEL, __version__, platform, pure, swarm
from .coding import Coding
from .cache import Batch
from .common import HarnessError, spec, validate
from .workspace import Workspace


def integer(low, high, default):
    return {"type": "integer", "minimum": low, "maximum": high, "default": default}


PLAN = {"agents": integer(8, 22, 8), "parallel": integer(1, 21, 6)}
RUN_ID = {"type": "string", "minLength": 32, "maxLength": 32}
RUN = {**PLAN, "resume": RUN_ID, "retries": integer(0, 3, 1),
       "adaptive": {"type": "boolean", "default": True},
       "max_requests": {"type": "integer", "minimum": 8, "maximum": 512}, "cache_mode": {"type": "string", "enum": ["auto", "parallel"], "default": "auto",
                              "description": "Auto lets one worker warm long prefixes. Parallel skips the wait."},
       "task": {"type": "string", "minLength": 1, "maxLength": 32000},
       "max_total_output_tokens": {"type": "integer", "minimum": 128, "maximum": 2816000,
                                   "description": "API only. Split evenly over all agents, remainder unused."},
       "timeout": integer(1, 7200, 300),
       "max_output_tokens": {"type": "integer", "minimum": 16, "maximum": 128000,
                             "description": "OpenAI API only, per role including reasoning tokens."}}


class Service:
    def __init__(self, root: Path, *, write=False, files=True, provider="openai", persistent=False, ledger_dir=None):
        if provider != "openai" or (write and not files):
            raise HarnessError("INVALID_ARGUMENT", "Only the OpenAI API is supported. Check provider and file permissions.")
        self.provider = provider
        self.key_source = "environment" if platform.has_key() else "missing"
        self.mode = ("write" if write else "read") if files else "none"
        try:
            self.workspace = Workspace(root, write) if files else None
        except (ValueError, RuntimeError, OSError):
            raise HarnessError("INVALID_ROOT", "Choose an existing workspace directory.") from None
        self.ledger_dir = ledger_dir or run_directory(self.workspace.root if files else Path(root).resolve())
        self.persistent = persistent
        self.lock = Lock()
        self.active = Lock()
        self.local = pure.specs() + (self.workspace.specs() if self.workspace else [])
        self.names = {s["function"]["name"] for s in self.local}
        fields = dict(RUN)
        if files:
            fields["context_file"] = {"type": "string", "minLength": 1, "maxLength": 4096,
                                      "description": "Optional relative UTF-8 file to send to every agent."}
        self.tools = [
            spec("luna_doctor", "Local diagnostics. No model call.", {}),
            spec("luna_plan", "Preview independent roles and lead without model calls.", PLAN),
            spec("luna_run", "Run 8–22 GPT-6 Luna high agents. Billed to the OpenAI API key. "
                 "Sends task, optional context and specialist reports.", fields, ["task"]),
            spec("luna_usage", "Offline usage dashboard for this workspace. Prices are estimates.",
                 {"run_id": RUN_ID}),
            *self.local,
        ]
        if files:
            coding = {**RUN, "paths": {"type": "array", "minItems": 1, "maxItems": 21,
                                       "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                                       "description": "Only these UTF-8 files may be sent to OpenAI and edited."},
                      "max_requests": {"type": "integer", "minimum": 8, "maximum": 512},
                      "max_steps": integer(1, 12, 4), "iterations": integer(1, 6, 2),
                      "optimize": {"type": "boolean", "default": False,
                                   "description": "Minimize total UTF-8 bytes while passing checks."},
                      "apply": {"type": "boolean", "default": False,
                                "description": "Apply selected changes only on a writable server."}}
            auto = {**fields, **coding, "agents": integer(8, 22, 22)}
            self.tools.append(spec("luna_auto", "With paths, stage coding edits. Without paths, analyze. "
                                   "Defaults to 22 agents, six parallel. Uses API quota.", auto, ["task"]))
            self.tools.insert(3, spec("luna_code", "Run staged coding agents with deterministic tools. "
                                     "Billed to the OpenAI API key. MCP checks syntax only. No shell or test execution.",
                                     coding, ["task", "paths"]))
        self.schemas = {s["function"]["name"]: s["function"]["parameters"] for s in self.tools}

    def specs(self):
        return self.tools

    def call(self, name, args, *, cancel=None, test_name=None, score=False, cpp_inputs=None):
        cancel = cancel or Event()
        if cancel.is_set():
            raise HarnessError("CANCELLED", "Cancelled before execution.")
        if name not in self.schemas:
            raise HarnessError("UNKNOWN_TOOL", "See tools for available functions.")
        validate(self.schemas[name], args)
        if name == "luna_usage":
            if "run_id" in args:
                return read_summary(args["run_id"], base=self.ledger_dir)
            return {"runs": list_runs(base=self.ledger_dir)}
        if name == "luna_auto":
            args = {"agents": 22, **args}
            name = "luna_code" if args.get("paths") else "luna_run"
            validate(self.schemas[name], args)
        if name in self.names:
            if name in {s["function"]["name"] for s in pure.specs()}:
                return pure.call(name, args)
            with self.lock:
                if cancel.is_set():
                    raise HarnessError("CANCELLED", "Cancelled before file access.")
                try:
                    return self.workspace.call(name, args)
                except OSError:
                    raise HarnessError("IO_ERROR", "Check workspace file access.") from None
        route = {"provider": self.provider, "billing": "openai_api", "subscription_fallback": False}
        if name == "luna_doctor":
            diag = {
                "endpoint": "https://api.openai.com/v1/responses",
                "ready": platform.has_key(), "api_key_present": platform.has_key(), "key_source": self.key_source,
                "prompt_cache": {"default": "auto", "modes": ["auto", "parallel"], "scope": "openai"},
                "hint": ("Offline only. API quota and model access are unverified." if platform.has_key()
                         else "Set OPENAI_API_KEY and restart this server. No subscription fallback.")}
            return {"model": MODEL, "effort": EFFORT, **route, "version": __version__,
                    "workspace": str(self.workspace.root) if self.workspace else None,
                    "access": self.mode, "persistent": self.persistent, "local_tools": sorted(self.names), **diag}
        schedule = swarm.plan(args.get("agents", 8), args.get("parallel", 6))
        if name == "luna_plan":
            return {**schedule, **route}
        if not args["task"].strip():
            raise HarnessError("INVALID_ARGUMENT", "Task cannot be blank.")
        if not platform.has_key():
            raise HarnessError("NO_KEY", "Set OPENAI_API_KEY. Subscription fallback is disabled.")
        if not self.active.acquire(blocking=False):
            raise HarnessError("BUSY", "A swarm is already running on this server.")
        try:
            book = Ledger(args.get("resume"), base=self.ledger_dir, defer=True) if self.persistent else nullcontext()
            with book as ledger:
                coding = None
                context = None
                if name == "luna_code":
                    coding = Coding(self, args, schedule, cancel, test_name, score,
                                    cpp_inputs=cpp_inputs, ledger=ledger)
                    session = coding.session
                else:
                    if "context_file" in args:
                        doc = self.call("read_file", {"path": args["context_file"]}, cancel=cancel)
                        if len(doc["text"].encode()) > 64000:
                            raise HarnessError("CONTEXT_SIZE", "Provide a UTF-8 reference up to 64000 bytes.")
                        context = doc["text"]
                    batch = Batch(args.get("cache_mode", "auto"), schedule["parallel"])
                    session = Session(args, schedule, batch, ledger, context=context)
                try:
                    if coding:
                        result = coding.run()
                    else:
                        result = swarm.run(schedule, args["task"], None, context=context, cancel=cancel,
                                           timeout=args.get("timeout", 300), structured=True, session=session)
                        if context is not None:
                            result["context_sha256"] = doc["sha256"]
                except HarnessError as exc:
                    session.close(exc.details, False)
                    exc.details.update(route)
                    raise
                session.close(result, True)
                return {**result, **route}
        finally:
            self.active.release()
