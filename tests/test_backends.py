import json
import os
from pathlib import Path
from threading import Event, Thread
from unittest import TestCase, mock

from luna import platform, swarm
from luna.common import HarnessError
from luna.service import Service


def response():
    return {"model": "gpt-6-luna", "status": "completed",
            "output": [{"type": "reasoning"}, {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "102"}]}],
            "usage": {"input_tokens": 50, "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 6}}}


@mock.patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class PlatformTests(TestCase):
    def setUp(self):
        patch = mock.patch("luna.platform.http.client.HTTPSConnection")
        self.http = patch.start()
        self.addCleanup(patch.stop)
        self.conn = self.http.return_value
        self.conn.sock = None
        self.res = self.conn.getresponse.return_value
        self.res.status = 200
        self.res.read.return_value = json.dumps(response()).encode()

    def test_api_parameters_and_final_answer(self):
        r = platform.infer("task", Event(), 15, 256)
        self.assertEqual(r["answer"], "102")
        self.assertEqual(r["usage"]["reasoning_tokens"], 6)
        self.http.assert_called_once_with("api.openai.com", timeout=15)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/responses"))
        self.assertEqual(json.loads(body), {"input": "task", "store": False, "model": "gpt-6-luna",
                                           "reasoning": {"effort": "high"}, "max_output_tokens": 256})
        self.assertNotIn("offline-test", str(r))

    @mock.patch("subprocess.Popen")
    def test_six_way_swarm_only_uses_responses_api(self, process):
        svc = Service(Path.cwd())
        result = svc.call("luna_run", {"task": "offline", "agents": 22, "parallel": 6})
        self.assertEqual((result["completed"], result["billing"]), (22, "openai_api"))
        self.assertFalse(result["subscription_fallback"])
        self.assertEqual(self.http.call_count, 22)
        for call in self.http.call_args_list:
            self.assertEqual(call.args[0], "api.openai.com")
        self.assertEqual(self.conn.request.call_count, 22)
        for call in self.conn.request.call_args_list:
            self.assertEqual(call.args[:2], ("POST", "/v1/responses"))
            self.assertEqual(call.args[3]["Authorization"], "Bearer offline-test")
        process.assert_not_called()

    def test_missing_key(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}), self.assertRaises(HarnessError) as e:
            platform.infer("test", Event(), 1)
        self.assertEqual(e.exception.code, "NO_KEY")
        self.http.assert_not_called()

    def test_http_no_retry(self):
        self.res.status = 429
        with self.assertRaises(HarnessError) as e:
            platform.infer("x", Event(), 1)
        self.assertEqual(e.exception.code, "HTTP_429")
        self.assertEqual(self.conn.request.call_count, 1)

    def test_cancel_during_connect_without_sending(self):
        cancel, connecting, resume, closed = Event(), Event(), Event(), Event()
        self.conn.connect.side_effect = lambda: (connecting.set(), resume.wait(4))
        self.conn.close.side_effect = closed.set
        errors = []

        def work():
            try:
                platform.infer("x", cancel, 12)
            except HarnessError as exc:
                errors.append(exc.code)

        task = Thread(target=work)
        task.start()
        try:
            self.assertTrue(connecting.wait(1))
            cancel.set()
            task.join(1)
            self.assertFalse(task.is_alive())
            self.assertEqual(errors, ["CANCELLED"])
        finally:
            resume.set()
            self.assertTrue(closed.wait(1))
        self.conn.request.assert_not_called()

    def test_timeout_and_bad_response(self):
        self.conn.connect.side_effect = TimeoutError()
        with self.assertRaises(HarnessError) as e:
            platform.infer("x", Event(), 5)
        self.assertEqual(e.exception.code, "TIMEOUT")
        for fields in [{"model": "other"}, {"status": "incomplete"}, {"output": []}]:
            with self.assertRaises(HarnessError):
                platform.parse_response({**response(), **fields})

    def test_budget_across_roles(self):
        svc = Service(Path.cwd())
        with mock.patch("luna.platform.infer", return_value={"answer": "102"}) as api:
            svc.call("luna_run", {"task": "x", "agents": 8, "max_total_output_tokens": 8193,
                                  "max_output_tokens": 5000})
            self.assertEqual([c.kwargs["max_output_tokens"] for c in api.call_args_list], [1024] * 8)
            with self.assertRaises(HarnessError):
                svc.call("luna_run", {"task": "x", "agents": 22, "max_total_output_tokens": 128})
            self.assertEqual(api.call_count, 8)

    def test_unexpected_failures_and_oversize_preserve_receipts(self):
        for result, expected in [(ValueError("private"), "BACKEND_ERROR"), (None, "INCOMPLETE"),
                                 ({"answer": "x" * 60000}, "REPORTS_TOO_LARGE")]:
            fake = mock.Mock(side_effect=result) if isinstance(result, Exception) else mock.Mock(return_value=result)
            with self.assertRaises(HarnessError) as e:
                swarm.run(swarm.plan(8, 1), "x", fake)
            self.assertEqual(e.exception.code, expected)
            self.assertNotIn("private", str(e.exception.details))
            self.assertEqual(fake.call_count, 7 if expected == "REPORTS_TOO_LARGE" else 1)
            self.assertFalse(e.exception.details["usage_complete"])

    @mock.patch("subprocess.Popen")
    def test_no_key_fails_before_work(self, process):
        svc = Service(Path.cwd())
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            for name, args in [("luna_run", {"context_file": "absent"}),
                               ("luna_code", {"paths": ["absent"]})]:
                with self.assertRaises(HarnessError) as err:
                    svc.call(name, {"task": "test", **args})
                self.assertEqual(err.exception.code, "NO_KEY")
        self.http.assert_not_called()
        process.assert_not_called()

    @mock.patch("subprocess.Popen")
    def test_api_rejection_never_launches_codex(self, process):
        svc = Service(Path.cwd())
        for status in (401, 403, 429):
            self.res.status = status
            with self.assertRaises(HarnessError) as err:
                svc.call("luna_run", {"task": "test", "parallel": 1})
            self.assertEqual(err.exception.code, f"HTTP_{status}")
        self.assertEqual(self.conn.request.call_count, 3)
        process.assert_not_called()
