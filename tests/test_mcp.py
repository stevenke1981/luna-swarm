import json
import unittest

from luna.common import HarnessError, spec
from luna.mcp import SUPPORTED_PROTOCOL_VERSIONS, _serve


class FakeService:
    def specs(self):
        return [spec("luna_run", "Run a prompt", {"prompt": {"type": "string"}}, ["prompt"])]

    def call(self, name, args, *, cancel=None):
        if name == "fail":
            raise HarnessError("FAIL", "expected failure", {"why": "test"})
        if name == "wait":
            cancel.wait(2)
            return {"cancelled": cancel.is_set()}
        return {"name": name, "args": args}


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return json.dumps(message, ensure_ascii=False)


class MCPTests(unittest.TestCase):
    def serve_lines(self, lines):
        import io
        sink = io.StringIO()
        status = _serve(FakeService(), io.StringIO("\n".join(lines) + "\n"), sink)
        return status, [json.loads(line) for line in sink.getvalue().splitlines()]

    def test_initialize_negotiates_offered_version_and_ping(self):
        status, out = self.serve_lines([
            rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}),
            rpc("ping", request_id=2),
        ])
        self.assertEqual(status, 0)
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", out[0]["result"]["capabilities"])
        self.assertEqual(out[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_unknown_version_falls_back_and_supported_versions_are_nonempty(self):
        _, out = self.serve_lines([rpc("initialize", {"protocolVersion": "future-version"})])
        self.assertTrue(SUPPORTED_PROTOCOL_VERSIONS)
        self.assertEqual(out[0]["result"]["protocolVersion"], SUPPORTED_PROTOCOL_VERSIONS[0])

    def test_tools_list_converts_openai_specs(self):
        _, out = self.serve_lines([rpc("initialize", {"protocolVersion": "2025-11-25"}),
                                   rpc("notifications/initialized", request_id=None),
                                   rpc("tools/list", request_id=2)])
        self.assertEqual(out[-1]["result"]["tools"], [{
            "name": "luna_run", "description": "Run a prompt",
            "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}},
                            "required": ["prompt"], "additionalProperties": False},
        }])

    def test_tool_call_returns_structured_content_and_text(self):
        _, out = self.serve_lines([
            rpc("initialize", {"protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0]}),
            rpc("notifications/initialized", request_id=None),
            rpc("tools/call", {"name": "luna_run", "arguments": {"prompt": "你好"}}, 9),
        ])
        result = next(x["result"] for x in out if x.get("id") == 9)
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], {"name": "luna_run", "args": {"prompt": "你好"}})
        self.assertIn("你好", result["content"][0]["text"])

    def test_harness_error_is_tool_error_with_structured_details(self):
        _, out = self.serve_lines([
            rpc("initialize", {"protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0]}),
            rpc("notifications/initialized", request_id=None),
            rpc("tools/call", {"name": "fail", "arguments": {}}, 4),
        ])
        result = next(x["result"] for x in out if x.get("id") == 4)
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["code"], "FAIL")
        self.assertEqual(result["structuredContent"]["details"], {"why": "test"})

    def test_cancellation_notification_sets_call_event(self):
        lines = [
            rpc("initialize", {"protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0]}),
            rpc("notifications/initialized", request_id=None),
            rpc("tools/call", {"name": "wait", "arguments": {}}, 7),
            rpc("notifications/cancelled", {"requestId": 7}, request_id=None),
        ]
        _, out = self.serve_lines(lines)
        result = next(x["result"] for x in out if x.get("id") == 7)
        self.assertTrue(result["structuredContent"]["cancelled"])

    def test_unknown_method_and_uninitialized_call_report_rpc_errors(self):
        _, out = self.serve_lines([
            rpc("missing", request_id=3),
            rpc("tools/call", {"name": "x", "arguments": {}}, 4),
        ])
        self.assertEqual([x["error"]["code"] for x in out], [-32601, -32002])

    def test_duplicate_and_invalid_request_ids_are_rejected(self):
        _, out = self.serve_lines([
            rpc("ping", request_id=3),
            rpc("ping", request_id=3),
            '{"jsonrpc":"2.0","id":null,"method":"ping"}',
            '{"jsonrpc":"2.0","id":true,"method":"ping"}',
        ])
        self.assertEqual(out[0]["result"], {})
        self.assertEqual(out[1]["error"]["code"], -32600)
        self.assertEqual(out[2]["id"], None)
        self.assertEqual(out[2]["error"]["code"], -32600)
        self.assertEqual(out[3]["id"], None)
        self.assertEqual(out[3]["error"]["code"], -32600)

    def test_eof_and_empty_lines_are_clean(self):
        self.assertEqual(self.serve_lines([]), (0, []))
        self.assertEqual(self.serve_lines([""]), (0, []))


if __name__ == "__main__":
    unittest.main()
