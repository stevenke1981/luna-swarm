"""Call the installed read-only MCP server when a host lacks native discovery."""
import json
from pathlib import Path
import subprocess
import sys
from threading import Timer


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def invoke(tool, args):
    entry = Path(__file__).resolve().with_name("run.py")
    cmd = [sys.executable, "-I", str(entry), "mcp", "--provider", "openai"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as child:
        def rpc(method, params, seq=None):
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if seq is not None:
                msg["id"] = seq
            child.stdin.write(json.dumps(msg, allow_nan=False) + "\n")
            child.stdin.flush()
            if seq is None:
                return
            response = json.loads(child.stdout.readline())
            if response.get("id") != seq or "result" not in response:
                raise ValueError("MCP protocol error")
            return response["result"]

        timer = Timer(900, child.kill)
        timer.start()
        try:
            info = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "luna-skill", "version": "1"}}, 1)
            if info["serverInfo"]["name"] != "luna-swarm":
                raise ValueError("Unexpected MCP server")
            rpc("notifications/initialized", {})
            if tool in ("luna_run", "luna_code", "luna_auto"):
                doc = rpc("tools/call", {"name": "luna_doctor", "arguments": {}}, 2)["structuredContent"]
                if (doc.get("provider") != "openai" or doc.get("billing") != "openai_api"
                        or doc.get("subscription_fallback") is not False or doc.get("access") != "read"
                        or Path(doc["workspace"]).resolve() != Path.cwd().resolve()):
                    raise ValueError("MCP preflight failed")
                if not doc.get("ready"):
                    return {"isError": True, "structuredContent": {
                        "code": "NO_KEY", "message": "Set OPENAI_API_KEY. No subscription fallback."}}
            return rpc("tools/call", {"name": tool, "arguments": args}, 3)
        finally:
            timer.cancel()
            child.stdin.close()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 2:
        sys.exit("Usage: python -I mcp_call.py TOOL < arguments.json")
    try:
        args = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"), object_pairs_hook=unique_object)
        if not isinstance(args, dict):
            raise ValueError("Expected an object")
        reply = invoke(sys.argv[1], args)
        print(json.dumps(reply["structuredContent"], ensure_ascii=False))
        return int(reply["isError"])
    except (ValueError, OSError, KeyError, TypeError, RecursionError):
        print(json.dumps({"code": "MCP_BRIDGE", "message": "Check JSON and MCP installation. "
                          "If sent, usage may count. Do not automatically retry."}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
