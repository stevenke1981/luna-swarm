"""Prefix equality, API accounting, coordination and isolation. Never contacts OpenAI."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from luna import cache, coding, platform, swarm
from luna.common import HarnessError
from luna.service import Service


def reply(read=0):
    return {"answer": "ok", "usage": {"input_tokens": 2000, "cached_tokens": read, "cache_write_tokens": 2}}


@patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class CacheTests(unittest.TestCase):
    def test_same_shared_prefix_even_for_lead(self):
        plan = swarm.plan(22)
        roles = plan["workers"] + [plan["lead"]]
        prompts = [swarm.prompt_for(role, "summarize", "中文資料" * 800,
                                    [] if role == plan["lead"] else None, structured=True)
                   for role in roles]
        blocks = [p[0]["content"] for p in prompts]
        self.assertTrue(all(parts[:-1] == blocks[0][:-1] for parts in blocks))
        self.assertEqual(len({p[-1]["text"] for p in blocks}), 22)
        self.assertTrue(all("prompt_cache_breakpoint" not in p[-1] for p in blocks))
        self.assertEqual(len(blocks[0]), 3)
        self.assertNotIn("assignment", blocks[0][0]["text"])
        self.assertIsInstance(swarm.prompt_for(roles[0], "summarize", "test"), str)

    def test_shared_file_boundary_stable_with_task_change(self):
        files = {"b": "X" * 4200, "a": "a"}
        one = cache.messages("dev", {"files": files, "task": "one"}, {"iteration": 1})
        two = cache.messages("dev", {"task": "two", "files": dict(reversed(files.items()))}, {"iteration": 2})
        a, b = (p[0]["content"] for p in (one, two))
        self.assertEqual(a[0], b[0])
        self.assertNotEqual(a[1:], b[1:])
        files["a"] = "changed"
        changed = cache.messages("dev", {"files": files, "task": "one"}, {"iteration": 1})
        self.assertNotEqual(changed[0]["content"][0], a[0])

    def test_lead_and_later_iterations_keep_the_worker_prefix(self):
        import tempfile
        seen = []

        def provider(inputs, cancel, t, max_output_tokens, tools, choice):
            content = inputs[0]["content"]
            data = json.loads(content[-1]["text"])
            if len(inputs) == 1:
                seen.append((data["assignment"]["id"], data["iteration"], json.dumps(tools),
                             [b["text"] for b in content[:-1]], choice))
                marks = ["prompt_cache_breakpoint" in b for b in content]
                self.assertLessEqual(sum(marks), 3)
                self.assertTrue(marks[0] and marks[-2] and marks[-3] and not marks[-1])
            usage = {"input_tokens": 1, "output_tokens": 1}
            if "proposals" in data:
                args = json.dumps({"ids": next(iter(data["proposals"])), "summary": "s"})
                return {"answer": "", "usage": usage,
                        "calls": [{"name": "select_changes", "call_id": "c", "arguments": args}]}
            if len(inputs) > 1:
                return {"answer": "done", "usage": usage}
            files = json.loads(content[0]["text"].split("\n")[1])["files"]
            for block in content[1:-1]:
                files.update(json.loads(block["text"]).get("current_files", {}))
            now = files["f.py"]
            args = json.dumps({"path": "f.py", "old": now, "new": now + "x"})
            return {"answer": "", "usage": usage,
                    "calls": [{"name": "edit_file", "call_id": "c", "arguments": args}]}

        with tempfile.TemporaryDirectory() as root, patch("luna.platform.infer", provider):
            (Path(root) / "f.py").write_text("(" + "#" * 3000, encoding="utf-8")  # never compiles
            with self.assertRaises(HarnessError) as err:
                Service(Path(root)).call("luna_code", {"paths": ["f.py"], "task": "t", "iterations": 3})
        self.assertEqual(err.exception.code, "NO_VERIFIED_CHANGE")
        self.assertEqual(len({s[2] for s in seen}), 1)  # identical tools for the workers and the lead
        for iteration in (1, 2, 3):
            self.assertEqual(len({tuple(s[3]) for s in seen if s[1] == iteration}), 1)
        rounds = [next(s[3] for s in seen if s[1] == iteration) for iteration in (1, 2, 3)]
        self.assertEqual([len(r) for r in rounds], [3, 4, 5])
        self.assertEqual(rounds[1][:3], rounds[0])  # every iteration only appends
        self.assertEqual(rounds[2][:4], rounds[1])
        self.assertEqual({s[0] for s in seen if s[1] == 2}, {"W01", "L01"})
        for role, _, _, _, choice in seen:
            names = {t["name"] for t in choice["tools"]}
            self.assertEqual(choice["mode"], "required" if role == "L01" else "auto")
            self.assertEqual(names == {"select_changes"}, role == "L01")
            self.assertEqual("edit_file" in names, role != "L01")

    @patch.dict("os.environ", {"OPENAI_API_KEY": "offline-only"})
    @patch("luna.platform.http.client.HTTPSConnection")
    def test_exact_api_controls_and_accounting(self, http):
        conn = http.return_value
        res = conn.getresponse.return_value
        res.status = 200
        res.read.return_value = json.dumps({
            "model": "gpt-6-luna", "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 1500, "input_tokens_details": {"cached_tokens": 1100, "cache_write_tokens": 280}}
        }).encode()
        for tools, choice, mode in [(None, "auto", "explicit"), ([coding.EDIT], "auto", "implicit"),
                                    ([coding.SELECT], "required", "explicit"),
                                    (coding.TOOLS, coding.allow(coding.TOOLS[:-1], "auto"), "implicit"),
                                    (coding.TOOLS, coding.allow([coding.SELECT], "required"), "explicit")]:
            msg = cache.messages("role", {"task": "x" * 5000}, {"assignment": "worker"})
            r = platform.infer(msg, threading.Event(), 5, tools=tools, choice=choice)
            body = json.loads(conn.request.call_args.args[2])
            self.assertEqual(body["prompt_cache_options"], {"mode": mode})
            self.assertEqual(body["input"][0]["content"][0]["prompt_cache_breakpoint"], {"mode": "explicit"})
            if tools:
                self.assertEqual(body["tool_choice"], choice)
            self.assertFalse(body["store"])
            self.assertNotIn("prompt_cache_key", body)
            self.assertEqual(r["usage"]["cache_write_tokens"], 280)

    @patch("luna.platform.infer")
    def test_one_real_worker_and_no_extra_call(self, infer):
        lock = threading.Lock()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def provider(prompt, *args, **kwargs):
            with lock:
                calls.append(prompt[0]["content"][-1]["text"])
                first = len(calls) == 1
            if first:
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("No release")
            return reply(0 if first else 1600)

        infer.side_effect = provider
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(Service(Path.cwd()).call, "luna_run", {"task": "a" * 5000, "agents": 8})
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
            r = future.result(timeout=5)
        self.assertEqual(len(set(calls)), 8)
        self.assertEqual(infer.call_count, 8)
        self.assertEqual(r["cache"]["hit_request_pct"], 87.5)
        self.assertEqual(r["cache"]["cached_input_pct"], 70)
        self.assertEqual(r["cache"]["cache_write_tokens"], 16)
        self.assertTrue(r["cache"]["warmup"])

    @patch("luna.platform.infer")
    def test_warmup_error_does_not_fan_out(self, infer):
        infer.side_effect = HarnessError("HTTP_429", "synthetic")
        with self.assertRaises(HarnessError) as err:
            Service(Path.cwd()).call("luna_run", {"task": "x" * 4000})
        self.assertEqual(err.exception.code, "HTTP_429")
        self.assertEqual(infer.call_count, 1)

    @patch("luna.platform.infer")
    def test_parallel_short_and_unknown_usage(self, infer):
        infer.return_value = {"answer": "ok", "usage": {"input_tokens": 122}}
        svc = Service(Path.cwd())
        for options in ({"task": "x"}, {"task": "x" * 5000, "cache_mode": "parallel"}):
            r = svc.call("luna_run", options)
            self.assertFalse(r["cache"]["warmup"])
            self.assertEqual(r["cache"]["requests"], 8)
            self.assertIsNone(r["cache"]["cached_input_pct"])
            self.assertIsNone(r["cache"]["hit_request_pct"])
        with self.assertRaises(HarnessError):
            svc.call("luna_run", {"task": "x", "cache_mode": "12h"})

    @patch("luna.platform.infer")
    def test_no_implicit_sharing_of_answers_or_private_tasks(self, infer):
        infer.return_value = reply()
        svc = Service(Path.cwd())
        first = svc.call("luna_run", {"task": "private A"})
        second = svc.call("luna_run", {"task": "private B"})
        self.assertEqual(infer.call_count, 16)
        self.assertEqual(first["cache"]["cached_input_pct"], 0)
        self.assertNotIn("private A", str(infer.call_args_list[-1]))
        self.assertNotIn("private A", str(second["cache"]))

    @patch("luna.platform.infer")
    def test_cancelled_waiters_do_not_consume_coding_budget(self, infer):
        import tempfile
        import time
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "target.txt").write_text("x" * 5000)
            job = coding.Coding(Service(Path(root)), {"paths": ["target.txt"], "task": "x"},
                                swarm.plan(8, 4), threading.Event())

            def fail_first(*args, **kwargs):
                deadline = time.monotonic() + 2
                while job.cache.entered < 4 and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertGreaterEqual(job.cache.entered, 4)
                raise HarnessError("HTTP_429", "synthetic")

            infer.side_effect = fail_first
            with self.assertRaises(HarnessError) as err:
                job.run()
            self.assertEqual(err.exception.code, "HTTP_429")
            self.assertEqual(infer.call_count, 1)
            self.assertEqual(job.requests, 1)
            self.assertEqual(sum(x["requests"] for x in job.receipts.values()), 1)
            self.assertEqual(job.cache.summary()["requests"], 1)

    @patch("luna.platform.infer")
    def test_warmup_wait_is_bounded(self, infer):
        batch = cache.Batch("auto", 2)
        event, release = threading.Event(), threading.Event()
        def provider(*args, **kwargs):
            if not event.is_set():
                event.set()
                release.wait(2)
            return reply()
        infer.side_effect = provider
        prompts = cache.messages("worker", {"task": "x" * 5000}, {})
        cancel = threading.Event()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(batch.infer, prompts, cancel, 5)
            try:
                self.assertTrue(event.wait(1))
                batch.infer(prompts, cancel, 0.4)
                self.assertTrue(batch.summary()["warmup_wait_limit_reached"])
            finally:
                release.set()
            first.result(timeout=2)
