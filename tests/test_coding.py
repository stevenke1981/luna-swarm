import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from luna.common import HarnessError
from luna.service import Service


def reply(tool=None, **args):
    calls = [] if not tool else [{"name": tool, "call_id": "fake", "arguments": json.dumps(args)}]
    return {"answer": "done", "usage": {"input_tokens": 10, "output_tokens": 3}, "calls": calls}


@patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test"})
class CodingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "f.py"
        self.src.write_bytes(b"def f(x):\n    return x-1\n")
        self.test = self.root / "test_f.py"
        self.test.write_text("import unittest\nfrom f import f\nclass T(unittest.TestCase):\n"
                             "    def test_one(self): self.assertEqual(f(2),3)\n", encoding="utf-8")
        self.service = Service(self.root, write=True)
        self.args = {"paths": ["f.py"], "task": "fix", "apply": True, "iterations": 2}
        self.change = "x+1"

    def fake(self, inputs, cancel, t, max_output_tokens, tools, choice):
        data = {**json.loads(inputs[0]["content"][0]["text"].split("\n")[1]),
                **json.loads(inputs[0]["content"][-1]["text"])}
        if "proposals" in data:
            return reply("select_changes", ids="W01.1", summary="first")
        if len(inputs) > 1:
            self.assertEqual(inputs[-1]["type"], "function_call_output")
            return reply()
        files = data["files"]
        for block in inputs[0]["content"][1:-1]:
            files = {**files, **json.loads(block["text"]).get("current_files", {})}
        original = files["f.py"].split("return ")[1].strip()
        return reply("edit_file", path="f.py", old=original, new=self.change)

    def test_cli_verifier_and_receipts(self):
        with patch("luna.platform.infer", self.fake):
            result = self.service.call("luna_code", self.args, test_name=self.test.name)
        self.assertFalse(result["baseline"]["ok"])
        self.assertTrue(result["verification"]["ok"])
        self.assertEqual(result["verification"]["tests"], 1)
        self.assertEqual(result["applied"], ["f.py"])
        self.assertEqual(self.src.read_bytes(), b"def f(x):\n    return x+1\n")
        self.assertEqual(result["requests"], 15)

    def test_problem_solver_second_pass(self):
        def repair(inputs, *args, **kwargs):
            self.change = "x+1" if '"iteration":2' in inputs[0]["content"][-1]["text"] else "x+2"
            return self.fake(inputs, *args, **kwargs)
        with patch("luna.platform.infer", repair):
            result = self.service.call("luna_code", self.args, test_name=self.test.name)
        self.assertEqual(result["best_iteration"], 2)
        self.assertEqual(result["requests"], 18)
        self.assertEqual(result["cache"]["requests"], 18)
        self.assertIsNone(result["cache"]["hit_request_pct"])
        self.assertEqual(result["usage"]["output_tokens"], 54)
        self.assertIn("Problem Solver", result["iterations"][1]["reports"][0]["role"])
        self.assertIn("x+1", self.src.read_text())

    def test_worker_is_told_to_shorten_an_oversized_change(self):
        seen = []

        def verbose(inputs, *args, **kwargs):
            if len(inputs) == 3 and "proposals" not in inputs[0]["content"][-1]["text"]:
                seen.append(json.loads(inputs[-1]["output"]).get("warning", ""))
                return reply("edit_file", path="f.py", old="#" * 33000, new="")
            return self.fake(inputs, *args, **kwargs)
        self.change = "x+1" + "#" * 33000
        with patch("luna.platform.infer", verbose):
            result = self.service.call("luna_code", self.args, test_name=self.test.name)
        self.assertTrue(seen and all("Shorten it to 32000" in text for text in seen))
        self.assertEqual(result["applied"], ["f.py"])
        self.assertEqual(self.src.read_bytes(), b"def f(x):\n    return x+1\n")

    def test_model_is_not_billed_for_reading_its_own_file_back(self):
        outputs = []

        def reader(inputs, *args, **kwargs):
            data = json.loads(inputs[0]["content"][-1]["text"])
            if "proposals" in data:
                return reply("select_changes", ids="W01.1", summary="new")
            if len(inputs) > 1:
                outputs.append(json.loads(inputs[-1]["output"]))
            steps = [("create_file", dict(path="g.py", content="a = 1\n")), ("read_file", dict(path="g.py")),
                     ("edit_file", dict(path="g.py", old="1", new="2")), ("read_file", dict(path="g.py"))]
            step = len(inputs) // 2
            return reply(steps[step][0], **steps[step][1]) if step < len(steps) else reply()
        with patch("luna.platform.infer", reader):
            try:
                self.service.call("luna_code", {**self.args, "paths": ["g.py"], "apply": False, "iterations": 1,
                                                "max_steps": 5, "parallel": 1}, test_name=self.test.name)
            except HarnessError as exc:
                self.assertEqual(exc.code, "NO_VERIFIED_CHANGE")  # f.py stays broken on purpose
        self.assertTrue(outputs[1]["unchanged"])
        self.assertNotIn("text", outputs[1])
        self.assertEqual(outputs[3]["text"], "a = 2\n")  # an edited file is returned in full

    def test_worse_iteration_discarded(self):
        def degrade(inputs, *args, **kwargs):
            self.change = "(x+1)" if '"iteration":2' in inputs[0]["content"][-1]["text"] else "x+1"
            return self.fake(inputs, *args, **kwargs)
        with patch("luna.platform.infer", degrade):
            r = self.service.call("luna_code", {**self.args, "optimize": True}, test_name=self.test.name)
        self.assertEqual(r["best_iteration"], 1)
        self.assertFalse(r["iterations"][1]["accepted"])
        self.assertNotIn("(x+1)", self.src.read_text())

    def test_no_write_on_failure_or_budget_exhaustion(self):
        self.change = "x+2"
        before = self.src.read_bytes()
        for opts in [{"max_requests": 8}, {"iterations": 1}]:
            with patch("luna.platform.infer", self.fake), self.assertRaises(HarnessError) as err:
                self.service.call("luna_code", {**self.args, **opts}, test_name=self.test.name)
            self.assertIn(err.exception.code, ("REQUEST_LIMIT", "NO_VERIFIED_CHANGE"))
            self.assertEqual(before, self.src.read_bytes())

    def test_dry_run_conflict_and_stale(self):
        with patch("luna.platform.infer", self.fake):
            r = self.service.call("luna_code", {**self.args, "apply": False})
        self.assertEqual(r["applied"], [])
        self.assertIn("x-1", self.src.read_text())

        def change_during_lead(inputs, *args, **kwargs):
            if '"proposals":' in inputs[0]["content"][-1]["text"]:
                self.src.write_text("external\n")
            return self.fake(inputs, *args, **kwargs)
        with patch("luna.platform.infer", change_during_lead), self.assertRaises(HarnessError) as e:
            self.service.call("luna_code", self.args)
        self.assertEqual(e.exception.code, "STALE_FILE")
        self.assertEqual(self.src.read_text().strip(), "external")

    def test_no_explicit_write_no_model_call(self):
        with patch("luna.platform.infer") as api:
            for opts in [{"paths": ["../secret"]}, {"paths": [".env"]}, {"paths": ["f.py", "F.py"]},
                         {"paths": []}, {"test": "test_f.py"}, {"max_requests": 7}]:
                with self.assertRaises(HarnessError):
                    self.service.call("luna_code", {**self.args, **opts})
            with self.assertRaises(HarnessError):
                Service(self.root).call("luna_code", self.args)
            api.assert_not_called()

    def test_unlisted_tool_target_rejected(self):
        def outside(inputs, *args, **kwargs):
            if '"proposals":' in inputs[0]["content"][-1]["text"]:
                return reply("select_changes", ids="", summary="none")
            if len(inputs) == 1:
                return reply("create_file", path="unlisted.py", content="new")
            self.assertIn("OUT_OF_SCOPE", inputs[-1]["output"])
            return reply()
        with patch("luna.platform.infer", outside), self.assertRaises(HarnessError) as e:
            self.service.call("luna_code", self.args)
        self.assertEqual(e.exception.code, "NO_VERIFIED_CHANGE")
        self.assertFalse((self.root / "unlisted.py").exists())
