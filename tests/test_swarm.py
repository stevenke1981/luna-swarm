import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from luna import swarm
from luna.common import HarnessError
from luna.service import Service


@patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class SwarmTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.svc = Service(self.root)

    def test_full_range_and_determinism(self):
        for size in range(8, 23):
            s = swarm.plan(size, 21)
            self.assertEqual(s, swarm.plan(size, 21))
            self.assertEqual(len(set(r["role"] for r in s["workers"])), size - 1)
            self.assertEqual(s["parallel"], size - 1)
            self.assertEqual((s["model"], s["effort"]), ("gpt-6-luna", "high"))

    @patch("luna.platform.infer")
    def test_invalid_never_spends(self, infer):
        for bad in [{"agents": x} for x in [7, 23, 8.0, True]] + [
            {"parallel": 0}, {"parallel": 22}, {"task": "   "}, {"timeout": 0},
            {"max_output_tokens": 15}, {"model": "other"}, {"context_file": "../file"}]:
            with self.subTest(bad=bad), self.assertRaises(HarnessError):
                self.svc.call("luna_run", {"task": "check", **bad})
        infer.assert_not_called()

    @patch("luna.platform.infer")
    def test_bounded_22_with_ordered_evidence(self, infer):
        active = peak = 0
        lock = threading.Lock()
        roles = []
        (self.root / "例.txt").write_text("參考", encoding="utf-8")

        def fake(prompt, cancel, timeout, max_output_tokens):
            nonlocal active, peak
            data = {**json.loads(prompt[0]["content"][0]["text"].split("\n")[1]),
                    **json.loads(prompt[0]["content"][-1]["text"])}
            self.assertEqual(data["reference"], "參考")
            self.assertEqual(max_output_tokens, 512)
            self.assertEqual(timeout, 42)
            role = data["assignment"]["id"]
            with lock:
                active += 1
                peak = max(active, peak)
                roles.append(role)
            if role == "L01":
                self.assertEqual([r["answer"] for r in data["reports"]], sorted(roles[:-1]))
                self.assertEqual(len(roles), 22)
            else:
                self.assertNotIn("reports", data)
                time.sleep(0.01)
            with lock:
                active -= 1
            return {"answer": role, "usage": {"input_tokens": 3, "output_tokens": 1}}

        infer.side_effect = fake
        r = self.svc.call("luna_run", {"task": "test", "agents": 22, "parallel": 4,
                                      "timeout": 42, "max_output_tokens": 512, "context_file": "例.txt"})
        self.assertEqual((r["completed"], r["answer"], infer.call_count), (22, "L01", 22))
        self.assertEqual(peak, 4)
        self.assertEqual(r["usage"]["input_tokens"], 66)
        self.assertEqual(len(r["context_sha256"]), 64)

    def test_cancel_before_start(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(HarnessError) as fail:
            self.svc.call("luna_run", {"task": "cancel"}, cancel=event)
        self.assertEqual(fail.exception.code, "CANCELLED")

    @patch("luna.platform.infer")
    def test_worker_failure_skips_lead_and_allows_recovery(self, infer):
        infer.side_effect = HarnessError("HTTP_429", "No automatic retry")
        with self.assertRaises(HarnessError) as fail:
            self.svc.call("luna_run", {"task": "x", "parallel": 1})
        self.assertEqual(fail.exception.code, "HTTP_429")
        self.assertTrue(all(x["id"] != "L01" for x in fail.exception.details["reports"]))
        infer.side_effect = None
        infer.return_value = {"answer": "ok"}
        self.assertEqual(self.svc.call("luna_run", {"task": "retry"})["completed"], 8)

    @patch("luna.platform.infer")
    def test_lead_failure_retains_completed_work(self, infer):
        def fake(prompt, *a, **kw):
            if '"L01"' in prompt[0]["content"][-1]["text"]:
                raise HarnessError("TIMEOUT", "stopped")
            return {"answer": "ok"}
        infer.side_effect = fake
        with self.assertRaises(HarnessError) as fail:
            self.svc.call("luna_run", {"task": "x"})
        self.assertEqual(fail.exception.details["completed"], 7)
        self.assertEqual(fail.exception.code, "TIMEOUT")

    @patch("luna.platform.infer")
    def test_no_files_mode_and_busy(self, infer):
        offline = Service(self.root, files=False)
        for name, args in (("read_file", {"path": "a"}), ("luna_run", {"task": "x", "context_file": "x"})):
            with self.assertRaises(HarnessError):
                offline.call(name, args)
        with self.svc.active, self.assertRaises(HarnessError) as fail:
            self.svc.call("luna_run", {"task": "x"})
        self.assertEqual(fail.exception.code, "BUSY")
        infer.assert_not_called()

    @patch("luna.platform.infer")
    @patch("subprocess.Popen")
    def test_reject_subscription(self, process, api):
        with self.assertRaises(HarnessError) as exc:
            Service(self.root, provider="codex")
        self.assertEqual(exc.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(HarnessError):
            self.svc.call("luna_run", {"task": "x", "provider": "codex"})
        api.assert_not_called()
        process.assert_not_called()
