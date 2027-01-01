"""Regression coverage for partial worker and lead failures. No network."""
import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from luna.common import HarnessError
from luna.service import Service
from luna.platform import parse_response
from tests.test_coding import reply


def personal(prompt):
    return json.loads(prompt[0]["content"][-1]["text"])


@patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class RecoveryTests(TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.args = dict(task="recover", agents=22, parallel=6, max_requests=60)
        self.calls = []
        self.fail = set()
        p = patch("luna.platform.infer", self.provider)
        p.start()
        self.addCleanup(p.stop)

    def svc(self):
        return Service(self.root, write=True, persistent=True, ledger_dir=self.root / ".runs")

    def provider(self, prompt, *args, **kwargs):
        agent = personal(prompt)["assignment"]["id"]
        self.calls.append((agent, kwargs["max_output_tokens"]))
        if agent in self.fail:
            self.fail.remove(agent)
            return parse_response({"model": "gpt-6-luna", "status": "incomplete",
                                   "incomplete_details": {"reason": "max_output_tokens"},
                                   "usage": {"input_tokens": 12, "output_tokens": 25,
                                             "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}})
        if "tools" in kwargs:
            if agent == "L01":
                return reply("select_changes", ids="W02.1", summary="ok")
            if len(prompt) == 1:
                return reply("edit_file", path="a.cpp", old="42", new="100")
            return reply()
        return {"answer": "ok", "usage": {"input_tokens": 5, "output_tokens": 1,
                                          "cached_tokens": 0, "cache_write_tokens": 0}}

    def test_incomplete_worker_and_lead_grow_caps_within_budget(self):
        self.fail = {"W12", "L01"}
        out = self.svc().call("luna_run", self.args)
        self.assertEqual((out["completed"], out["requests"], out["retries"]), (22, 24, 2))
        self.assertEqual(out["usage"]["output_tokens"], 72)
        self.assertEqual(out["usage"]["input_tokens"], 134)
        self.assertEqual([n for a, n in self.calls if a == "W12"], [1536, 3072])
        self.assertEqual([n for a, n in self.calls if a == "L01"], [4096, 8192])
        self.assertTrue(out["usage_complete"])
        self.assertEqual(out["peak_parallel"] <= 6, True)
        self.assertTrue(self.svc().call("luna_usage", {"run_id": out["run_id"]})["finished"])

    def test_last_retry_reaches_an_explicit_limit(self):
        self.fail = {"W12"}
        self.svc().call("luna_run", {**self.args, "max_output_tokens": 40000})
        self.assertEqual([n for a, n in self.calls if a == "W12"], [1536, 40000])

    def test_worker_isolated_and_only_missing_work_resumed(self):
        self.fail = {"W12"}
        with self.assertRaises(HarnessError) as err:
            self.svc().call("luna_run", {**self.args, "retries": 0})
        info = err.exception.details
        self.assertEqual((err.exception.code, info["completed"], len(self.calls)), ("INCOMPLETE", 20, 21))
        self.assertEqual(self.svc().call("luna_usage", {})["runs"][0]["status"], "paused")
        args = {**self.args, "resume": info["run_id"]}
        with self.assertRaises(HarnessError) as stale:
            self.svc().call("luna_run", {**args, "task": "different"})
        self.assertEqual(stale.exception.code, "RESUME_MISMATCH")
        out = self.svc().call("luna_run", args)
        self.assertEqual((out["completed"], len(out["reused_roles"]), out["requests"]), (22, 20, 23))
        self.assertEqual([a for a, _ in self.calls[21:]], ["W12", "L01"])
        with self.assertRaises(HarnessError) as finished:
            self.svc().call("luna_run", args)
        self.assertEqual(finished.exception.code, "RUN_FINISHED")

    def test_lead_only_resume_rehydrates_staged_candidates(self):
        path = self.root / "a.cpp"
        path.write_text("int a=42;")
        self.fail = {"L01"}
        args = {**self.args, "paths": ["a.cpp"], "apply": True, "retries": 0}
        with self.assertRaises(HarnessError) as err:
            self.svc().call("luna_auto", args)
        self.assertEqual(err.exception.code, "INCOMPLETE")
        self.assertEqual(len(self.calls), 43)
        self.assertEqual(path.read_text(), "int a=42;")
        args["resume"] = err.exception.details["run_id"]
        path.write_text("external")
        with self.assertRaises(HarnessError) as stale:
            self.svc().call("luna_auto", args)
        self.assertEqual(stale.exception.code, "RESUME_MISMATCH")
        path.write_text("int a=42;")
        out = self.svc().call("luna_auto", args)
        self.assertEqual(len(out["reused_roles"]), 21)
        self.assertEqual(out["mode"], "code")
        self.assertEqual(path.read_text(), "int a=100;")
        self.assertEqual(len(self.calls), 44)
        self.assertNotIn("int a=", (self.root / ".runs" / (out["run_id"]+".json")).read_text())

    def test_auto_analysis_and_no_mcp_build_command(self):
        out = self.svc().call("luna_auto", {"task": "analysis"})
        self.assertEqual((out["agents"], out["parallel"], out["mode"]), (22, 6, "run"))
        for field in ("cpp", "shell", "test", "extra", "cpp_inputs"):
            with self.assertRaises(HarnessError):
                self.svc().call("luna_auto", {"task": "x", field: "x"})
        self.assertEqual(len(self.calls), 22)

    def test_recovery_counts_toward_request_limit(self):
        self.fail = {"L01"}
        with self.assertRaises(HarnessError) as err:
            self.svc().call("luna_run", {**self.args, "max_requests": 22})
        self.assertEqual(err.exception.code, "REQUEST_LIMIT")
        self.assertEqual(len(self.calls), 22)

    def test_resume_inherits_budgets_and_accounts_for_old_calls(self):
        self.fail = {"L01"}
        args = dict(task="limited", agents=8)
        with self.assertRaises(HarnessError) as first:
            self.svc().call("luna_run", dict(args, max_requests=8, max_output_tokens=32,
                                             max_total_output_tokens=256, retries=0))
        args["resume"] = first.exception.details["run_id"]
        with self.assertRaises(HarnessError) as second:
            self.svc().call("luna_run", args)
        self.assertEqual(second.exception.code, "REQUEST_LIMIT")
        self.assertEqual(len(self.calls), 8)
        out = self.svc().call("luna_run", dict(args, max_requests=9))
        self.assertEqual((out["requests"], out["max_total_output_tokens"], self.calls[-1]),
                         (9, 256, ("L01", 32)))

    def test_failed_status_empty_and_refusal_never_retried(self):
        for response in ({"status": "failed", "incomplete_details": {"reason": "max_output_tokens"}},
                         {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
                         {"status": "completed", "output": []},
                         {"status": "completed", "output": [{"type": "message", "role": "assistant",
                                                            "content": [{"type": "refusal"}]}]}):
            with self.subTest(response=response), patch("luna.platform.infer") as infer:
                def reject(*args, **kwargs):
                    return parse_response(dict(response, model="gpt-6-luna", usage={"output_tokens": 4}))
                infer.side_effect = reject
                with self.assertRaises(HarnessError) as error:
                    self.svc().call("luna_run", dict(task="stop", agents=8, retries=3))
                self.assertEqual(error.exception.details["retries"], 0)
                self.assertEqual(infer.call_count, 7)
                self.assertEqual(error.exception.details["usage"]["output_tokens"], 28)

    def test_missing_input_does_not_leave_pending_entry(self):
        with self.assertRaises(HarnessError):
            self.svc().call("luna_run", dict(self.args, context_file="absent.txt"))
        self.assertEqual(self.svc().call("luna_usage", {})["runs"], [])
