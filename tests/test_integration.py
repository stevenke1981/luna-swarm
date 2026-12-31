import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import threading
import time

from luna import config
from luna.common import HarnessError
from luna.mcp import _serve
from luna.service import Service
from luna.verify import check
from tests.test_coding import reply


@patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_env_precedence_no_disclosure(self):
        path = self.root / ".env"
        path.write_text('export OPENAI_API_KEY="offline-example"\n', encoding="utf-8-sig")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "process-value"}), patch.object(config, "default_file", return_value=path):
            self.assertEqual(config.configure(), "environment")
            self.assertEqual(config.configure(path), "explicit_file")
            self.assertEqual(os.environ["OPENAI_API_KEY"], "offline-example")
            del os.environ["OPENAI_API_KEY"]
            self.assertEqual(config.configure(), "project_env")
            svc = Service(self.root)
            self.assertNotIn("offline-example", json.dumps(svc.call("luna_doctor", {})))
            with self.assertRaises(HarnessError):
                svc.call("read_file", {"path": ".env"})
            for value in ["", "a b", "test\nOPENAI_API_KEY=value"]:
                path.write_text("OPENAI_API_KEY=" + value)
                with self.assertRaises(HarnessError):
                    config.configure(path)

    def test_mcp_agent_creates_file(self):
        def fake(inputs, *args, **kwargs):
            if '"proposals":' in inputs[0]["content"][-1]["text"]:
                return reply("select_changes", ids="W01.1", summary="save")
            if len(inputs) == 1:
                return reply("create_file", path="result.py", content="z = 42\n")
            return reply()
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "luna_code", "arguments": {
                "paths": ["result.py"], "task": "create result", "apply": True}}},
        ]
        raw = "\n".join(json.dumps({**m, "jsonrpc": "2.0"}) for m in messages)
        out = io.StringIO()
        with patch("luna.platform.infer", fake):
            _serve(Service(self.root, write=True), io.StringIO(raw), out)
        result = json.loads(out.getvalue().splitlines()[-1])["result"]["structuredContent"]
        self.assertEqual(result["applied"], ["result.py"])
        self.assertEqual(result["verification"]["functional_tests"], "NOT_RUN")
        self.assertEqual((self.root / "result.py").read_text(), "z = 42\n")

    def test_metric_optimization_accepts_larger_faster_program(self):
        module = self.root / "test_calc.py"
        module.write_text("import unittest, calc\nclass T(unittest.TestCase):\n"
                          "    def test_sum(self): self.assertEqual(calc.f(3),6)\n"
                          "def luna_score():\n    return 10 if 'sum' in calc.f.__code__.co_names else 1\n")
        src = self.root / "calc.py"
        source = "def f(n): return sum(range(n+1))\n"
        better = "def f(n):\n    # constant time\n    return n*(n+1)//2\n"
        src.write_bytes(source.encode())
        def fake(inputs, *args, **kwargs):
            if '"proposals":' in inputs[0]["content"][-1]["text"]:
                return reply("select_changes", ids="W01.1", summary="best")
            if len(inputs) > 1:
                return reply()
            return reply("edit_file", path="calc.py", old=source, new=better)
        with patch("luna.platform.infer", fake):
            result = Service(self.root, write=True).call("luna_code", {
                "paths": ["calc.py"], "task": "optimize", "iterations": 1, "optimize": True, "apply": True,
            }, test_name=module.name, score=True)
        self.assertEqual(result["baseline"]["score"], 10)
        self.assertEqual(result["verification"]["score"], 1)
        self.assertGreater(result["verification"]["bytes"], result["baseline"]["bytes"])
        self.assertEqual(src.read_text(), better)

    def test_verifier_process_tree_cleanup(self):
        # A child scheduled to write a marker after its parent exits must be stopped.
        marker = self.root / "child.txt"
        child = f"import pathlib,time;time.sleep(0.7);pathlib.Path({str(marker)!r}).write_text('leak')"
        code = ("import subprocess,sys,unittest\nclass T(unittest.TestCase):\n"
                f"    def test_child(self): subprocess.Popen([sys.executable,'-I','-c',{child!r}])\n")
        result = check({}, ("test_tree.py", code), threading.Event())
        self.assertTrue(result["ok"], result)
        time.sleep(1)
        self.assertFalse(marker.exists())

    def test_no_unittest_cases_cannot_pass(self):
        self.assertFalse(check({}, ("test_none.py", "pass\n"), threading.Event())["ok"])
