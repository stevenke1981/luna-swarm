"""Small newline-delimited JSON-RPC MCP server over stdio."""

from __future__ import annotations

from collections import deque
import sys
import threading
import time
from typing import TextIO

from . import __version__
from .common import HarnessError, dumps, loads


# Versions commonly used by current MCP clients. The negotiated version is
# echoed when the client offers one of these; otherwise use the newest here.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "luna-swarm", "version": __version__}
MAX_ACTIVE_CALLS = 16


def serve(service: object) -> int:
    """Serve MCP JSON-RPC messages on stdin/stdout until EOF."""
    return _serve(service, sys.stdin, sys.stdout)


def _serve(service: object, source: TextIO, sink: TextIO) -> int:
    write_lock = threading.Lock()
    calls_lock = threading.Lock()
    calls: dict[object, threading.Event] = {}
    workers: list[threading.Thread] = []
    seen_ids: set[object] = set()
    recent = deque(maxlen=4096)
    negotiated = initialized = False

    def write(message: dict) -> None:
        line = dumps(message)
        with write_lock:
            sink.write(line + "\n")
            sink.flush()

    def reply(request_id: object, result: dict) -> None:
        write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def rpc_error(request_id: object, code: int, message: str, data: object = None) -> None:
        error = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        write({"jsonrpc": "2.0", "id": request_id, "error": error})

    def handle_tool(request_id: object, name: object, args: object, cancel: threading.Event) -> None:
        try:
            if not isinstance(name, str) or not isinstance(args, dict):
                raise HarnessError("INVALID_ARGUMENT", "tools/call requires a string name and object arguments")
            result = service.call(name, args, cancel=cancel)
            if not isinstance(result, dict):
                raise TypeError("service.call must return a dict")
            content = [{"type": "text", "text": dumps(result)}]
            reply(request_id, {"content": content, "structuredContent": result, "isError": False})
        except HarnessError as exc:
            payload = exc.as_dict()
            try:
                reply(request_id, {
                    "content": [{"type": "text", "text": dumps(payload)}],
                    "structuredContent": payload,
                    "isError": True,
                })
            except Exception:
                rpc_error(request_id, -32603, "Internal error")
        except Exception:
            rpc_error(request_id, -32603, "Internal error")
        finally:
            with calls_lock:
                calls.pop(request_id, None)

    for raw in source:
        if not raw.strip():
            continue
        request_id = None
        try:
            message = loads(raw)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                rpc_error(None, -32600, "Invalid Request")
                continue
            method = message.get("method")
            if not isinstance(method, str):
                rpc_error(message.get("id"), -32600, "Invalid Request")
                continue
            request_id = message.get("id")
            is_request = "id" in message
            if is_request and type(request_id) not in (str, int):
                rpc_error(None, -32600, "Invalid Request")
                continue
            if is_request:
                if isinstance(request_id, str) and len(request_id) > 256:
                    rpc_error(None, -32600, "Request id too long")
                    continue
                with calls_lock:
                    active = request_id in calls
                if active or request_id in seen_ids:
                    rpc_error(request_id, -32600, "Duplicate request id")
                    continue
                if len(recent) == recent.maxlen:
                    seen_ids.discard(recent.popleft())
                recent.append(request_id)
                seen_ids.add(request_id)
            params = message.get("params", {})
            if not isinstance(params, dict):
                if is_request:
                    rpc_error(request_id, -32602, "Invalid params")
                continue

            if method == "notifications/initialized":
                if not is_request and negotiated:
                    initialized = True
            elif method == "notifications/cancelled":
                target = params.get("requestId")
                if type(target) not in (str, int):
                    continue
                with calls_lock:
                    event = calls.get(target)
                if event is not None:
                    event.set()
            elif method == "initialize":
                if not is_request:
                    continue
                if negotiated:
                    rpc_error(request_id, -32600, "Already initialized")
                    continue
                offered = params.get("protocolVersion")
                if not isinstance(offered, str):
                    rpc_error(request_id, -32602, "Missing protocolVersion")
                    continue
                version = offered if offered in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                negotiated = True
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": dict(SERVER_INFO),
                }
                if is_request:
                    reply(request_id, result)
            elif method == "ping":
                if is_request:
                    reply(request_id, {})
            elif method in ("tools/list", "tools/call") and not initialized:
                if is_request:
                    rpc_error(request_id, -32002, "Server not initialized")
            elif method == "tools/list":
                specs = service.specs()
                tools = []
                for spec in specs:
                    fn = spec.get("function", {}) if isinstance(spec, dict) else {}
                    if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                        continue
                    tool = {"name": fn["name"], "description": fn.get("description", ""),
                            "inputSchema": fn.get("parameters", {"type": "object", "properties": {}})}
                    tools.append(tool)
                if is_request:
                    reply(request_id, {"tools": tools})
            elif method == "tools/call":
                if not is_request:
                    continue
                name = params.get("name")
                args = params.get("arguments", {})
                cancel = threading.Event()
                with calls_lock:
                    if len(calls) >= MAX_ACTIVE_CALLS:
                        rpc_error(request_id, -32000, "Too many active tool calls")
                        continue
                    calls[request_id] = cancel
                worker = threading.Thread(target=handle_tool, args=(request_id, name, args, cancel), daemon=True)
                workers[:] = [existing for existing in workers if existing.is_alive()]
                workers.append(worker)
                worker.start()
            elif method.startswith("notifications/"):
                continue
            elif is_request:
                rpc_error(request_id, -32601, "Method not found")
        except HarnessError as exc:
            if request_id is not None:
                rpc_error(request_id, -32602, exc.message, {"code": exc.code, "details": exc.details})
            else:
                rpc_error(None, -32700, "Parse error")
        except (ValueError, TypeError):
            if request_id is not None:
                rpc_error(request_id, -32600, "Invalid Request")
            else:
                rpc_error(None, -32700, "Parse error")

    # The input stream is closed. Signal in-flight calls so subprocess users
    # can shut down without leaving service work running.
    deadline = time.monotonic() + 1.0
    for worker in workers:
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
    with calls_lock:
        pending = tuple(calls.values())
    for event in pending:
        event.set()
    deadline = time.monotonic() + 1.0
    for worker in workers:
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
    return 0
