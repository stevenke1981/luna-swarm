"""CLI for the same operations exposed by the stdio MCP server."""
import argparse
import sys
from pathlib import Path

from . import __version__, mcp
from .common import HarnessError, dumps, loads
from .service import Service
from .config import configure
from .usage import reconcile


def parser():
    base = argparse.ArgumentParser(add_help=False)
    base.add_argument("--root", type=Path, default=Path.cwd(), help="Workspace for local tools")
    access = base.add_mutually_exclusive_group()
    access.add_argument("--write", action="store_true", help="Allow explicit local edits with dry_run=false")
    access.add_argument("--no-files", action="store_true", help="Remove all file tools and context_file")
    base.add_argument("--env-file", type=Path, help="Explicit OpenAI key file, overrides the process environment")
    base.add_argument("--provider", choices=["openai"], default="openai")
    out = argparse.ArgumentParser(add_help=False)
    out.add_argument("--json", action="store_true", help="Print one JSON result")
    group = argparse.ArgumentParser(add_help=False)
    group.add_argument("--agents", type=int, default=None, help="8–22 total including one lead")
    group.add_argument("--parallel", type=int, default=6, help="1–21 concurrent specialists")
    p = argparse.ArgumentParser(prog="luna", description="GPT-6 Luna High Swarm | OpenAI Responses API only")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", parents=[base, out], help="Check setup locally")
    sub.add_parser("plan", parents=[base, out, group], help="Print roles without calling a model")
    usage = sub.add_parser("usage", parents=[base, out], help="Local dashboard or official Usage CSV")
    usage.add_argument("--run-id")
    usage.add_argument("--csv", type=Path, help="Local OpenAI minute export, paired with --start and --end")
    usage.add_argument("--start", help="Inclusive ISO timestamp (UTC)")
    usage.add_argument("--end", help="Exclusive ISO timestamp (UTC)")
    usage.add_argument("--project", help="Optional project ID filter for CSV only")
    run = sub.add_parser("run", parents=[base, out, group], help="Run a swarm (uses model quota)")
    run.add_argument("task", nargs="?", help="Task text, defaults to stdin")
    run.add_argument("--context-file", help="Relative UTF-8 reference sent to each role")
    run.add_argument("--timeout", type=int, default=300, help="Seconds per role")
    run.add_argument("--max-total-output-tokens", type=int, help="API only, divide equally across agents")
    run.add_argument("--max-output-tokens", type=int, help="API only, per role including reasoning")
    code = sub.add_parser("code", parents=[base, out, group], help="Stage coding agents. --write applies selected edits")
    for command in (run, code):
        command.add_argument("--retries", type=int, default=1, help="Extra attempts on output truncation (0–3)")
        command.add_argument("--resume", help="Reuse completed roles of this exact task by run ID")
        command.add_argument("--fixed-cap", action="store_true", help="Disable adaptive per-request caps")
        command.add_argument("--max-requests", type=int, help="Overall API request ceiling including retries")
        command.add_argument("--cache-mode", choices=["auto", "parallel"],
                             help="OpenAI only. Auto warms long prefixes. Parallel starts workers immediately.")
    code.add_argument("task", nargs="?", help="Task text or stdin")
    code.add_argument("--file", action="append", dest="paths", help="Explicit target, repeatable")
    code.add_argument("--cpp", action="store_true", help="Run trusted CMake C++23 build and CTest on staged copies")
    code.add_argument("--extra", action="append", help="Local CMake/test input, repeatable. Diagnostics may be sent.")
    code.add_argument("--test", help="Trusted root-level unittest module to run on copies. Executes candidate Python")
    code.add_argument("--iterations", type=int, default=2, help="1–6 attempts including Problem Solver rounds")
    mode = code.add_mutually_exclusive_group()
    mode.add_argument("--optimize", action="store_true", help="Minimize UTF-8 size while retaining passing checks")
    mode.add_argument("--score", action="store_true", help="Minimize luna_score() or CTest LUNA_SCORE")
    code.add_argument("--max-steps", type=int, default=4, help="Tool turns per role per attempt")
    code.add_argument("--max-output-tokens", type=int, help="Per API request including reasoning")
    code.add_argument("--max-total-output-tokens", type=int, help="Divided by the request ceiling")
    code.add_argument("--timeout", type=int, default=300)
    sub.add_parser("auto", parents=[code], add_help=False,
                   help="Analyze by default, code with --file (22 agents, 6 parallel)",
                   description="Analyze without files. Use --file to stage coding edits. Defaults to 22 agents, 6 parallel.")
    sub.add_parser("tools", parents=[base, out], help="List tools or show one schema").add_argument("name", nargs="?")
    call = sub.add_parser("call", parents=[base, out], help="Run a local tool using JSON input")
    call.add_argument("name")
    call.add_argument("args", nargs="?", help="JSON object, defaults to stdin")
    sub.add_parser("mcp", parents=[base], help="Serve MCP over stdio")
    return p


def dispatch(svc, ns):
    if ns.cmd == "tools":
        if not ns.name:
            return {"tools": [s["function"] for s in svc.specs()]}
        if ns.name not in svc.schemas:
            raise HarnessError("UNKNOWN_TOOL", "Run tools for a list.")
        return svc.schemas[ns.name]
    if ns.cmd == "call":
        if ns.name not in svc.names:
            raise HarnessError("UNKNOWN_TOOL", "call only accepts local tools. Use run for inference.")
        return svc.call(ns.name, loads(ns.args if ns.args is not None else sys.stdin.read()))
    if ns.cmd == "usage":
        if ns.csv:
            if ns.run_id or not ns.start or not ns.end:
                raise HarnessError("INVALID_ARGUMENT", "Use --csv with --start and --end only.")
            return reconcile(ns.csv, ns.start, ns.end, project=ns.project)
        if ns.start or ns.end or ns.project:
            raise HarnessError("INVALID_ARGUMENT", "Use --csv for time or project filters.")
        return svc.call("luna_usage", {"run_id": ns.run_id} if ns.run_id else {})
    if ns.cmd == "doctor":
        return svc.call("luna_doctor", {})
    args = {"agents": ns.agents, "parallel": ns.parallel}
    if ns.cmd == "plan":
        return svc.call("luna_plan", args)
    args.update(retries=ns.retries, adaptive=not ns.fixed_cap)
    if ns.cmd in ("code", "auto"):
        if ns.extra and not ns.cpp:
            raise HarnessError("INVALID_ARGUMENT", "--extra requires --cpp.")
        if not ns.paths and (ns.cmd == "code" or ns.cpp or ns.test or ns.write or ns.score or ns.optimize):
            raise HarnessError("INVALID_ARGUMENT", "Specify editable targets with --file.")
    args["task"] = ns.task if ns.task not in (None, "-") else sys.stdin.read()
    if getattr(ns, "paths", None):
        if ns.no_files:
            raise HarnessError("INVALID_ARGUMENT", "code requires OpenAI and file access.")
        if ns.score and not (ns.test or ns.cpp):
            raise HarnessError("INVALID_ARGUMENT", "--score requires --test or --cpp.")
        args.update(paths=ns.paths, iterations=ns.iterations, apply=ns.write,
                    max_steps=ns.max_steps, optimize=ns.optimize or ns.score)
    for key in ("max_requests", "resume", "context_file", "cache_mode", "timeout", "max_output_tokens", "max_total_output_tokens"):
        if getattr(ns, key, None) is not None:
            args[key] = getattr(ns, key)
    if getattr(ns, "paths", None):
        return svc.call("luna_code", args, test_name=ns.test, score=ns.score,
                        cpp_inputs=(ns.extra or []) if ns.cpp else None)
    return svc.call("luna_run", args)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    if not argv or argv[0] == "help":
        argv = argv[1:] + ["--help"]
    ns = parser().parse_args(argv)
    if getattr(ns, "agents", 0) is None:
        ns.agents = 22 if ns.cmd == "auto" else 8
    try:
        svc = Service(ns.root, files=not ns.no_files, write=ns.write, provider=ns.provider, persistent=True)
        if ns.cmd in ("run", "code", "auto", "doctor", "mcp"):
            svc.key_source = configure(ns.env_file)
            if ns.cmd in ("run", "code", "auto") and svc.key_source == "missing":
                raise HarnessError("NO_KEY", "Set OPENAI_API_KEY. Subscription fallback is disabled.")
        if ns.cmd == "mcp":
            return mcp.serve(svc)
        result = dispatch(svc, ns)
        if ns.json:
            print(dumps({"ok": True, "result": result}))
        elif ns.cmd in ("run", "code", "auto"):
            if "changes" in result:
                for item in result["changes"]:
                    print(item["path"], item["diff"], sep="\n")
                print(dumps({k: result[k] for k in ("applied", "verification", "requests", "best_iteration")}))

            print(result["answer"])
            print("run_id", result.get("run_id"), "estimated_usd", result["estimated_usd"], file=sys.stderr)
            if "cache" in result:
                print("cache", dumps(result["cache"]), file=sys.stderr)
            print(f'{result["completed"]}/{result["agents"]} agents | openai_api | usage {dumps(result["usage"])}',
                  file=sys.stderr)
        elif ns.cmd == "usage" and "runs" in result:
            print("RUN ID                            STATUS      DONE    CALLS   CACHE %   EST. USD")
            for item in result["runs"]:
                done = f'{item.get("completed",0)}/{item.get("agents",0)}'
                cache = item.get("cache", {}).get("cached_input_pct")
                print(f'{item["run_id"]}  {item["status"]:10}  {done:6}  {item.get("requests",0):5}'
                      f'   {str(cache):>7}   {item.get("estimated_usd")}')
        elif ns.cmd == "tools" and not ns.name:
            for item in result["tools"]:
                print(item["name"], "-", item["description"])
        else:
            print(dumps(result))
        return 1 if ns.cmd == "doctor" and not result["ready"] else 0
    except HarnessError as exc:
        print(dumps({"ok": False, "error": exc.as_dict()}),
              file=sys.stdout if getattr(ns, "json", False) else sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled. Check usage before retrying.", file=sys.stderr)
        return 130
