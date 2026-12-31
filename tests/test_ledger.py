"""Offline recovery tests. Isolate all checkpoints under a temporary root."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from luna.common import HarnessError
from luna.ledger import Ledger, list_runs, read_summary


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "runs"

    @contextmanager
    def assert_code(self, code):
        with self.assertRaises(HarnessError) as caught:
            yield
        self.assertEqual(caught.exception.code, code)

    def test_save_resume_finish(self):
        with Ledger(base=self.base) as run:
            self.assertEqual(run.data, {})
            self.assertRegex(run.id, r"^[0-9a-f]{32}$")
            run.data.update(task="private", summary={"status": "partial", "answer": "private", "completed": 12,
                                                     "cache": {"hit_requests": 3, "token": "private"},
                                                     "usage": {"input_tokens": 15, "answer": "private"}})
            run.save()
            run.data["completed"] = 1
            summary = read_summary(run.id, base=self.base)
            self.assertFalse(summary["finished"])
            self.assertEqual(summary["usage"], {"input_tokens": 15})
            self.assertEqual(summary["cache"], {"hit_requests": 3})
            self.assertEqual([summary], list_runs(base=self.base))
            self.assertNotIn("private", json.dumps(summary))
            if os.name == "posix":
                self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)
                self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.base.iterdir()))
        with self.assert_code("LEDGER_CLOSED"):
            run.save()
        with Ledger(run.id, base=self.base) as resumed:
            self.assertEqual(resumed.data["task"], "private")
            self.assertNotIn("completed", resumed.data)
            resumed.finish({"status": "completed", "usage_complete": True, "retries": 1, "completed": 22,
                            "billing_status": "unknown", "estimated_usd": "0.01230000", "reports": ["private"]})
            with self.assert_code("LEDGER_CLOSED"):
                resumed.save()
        with self.assert_code("RUN_FINISHED"), Ledger(run.id, base=self.base):
            self.fail("must not restart a completed run")
        final = read_summary(run.id, base=self.base)
        self.assertTrue(final["finished"] and final["usage_complete"])
        self.assertEqual(final["retries"], 1)
        self.assertEqual(final["estimated_usd"], "0.01230000")
        self.assertEqual(final["completed"], 22)
        for p in self.base.iterdir():
            self.assertNotIn(b"private", p.read_bytes())

    def test_projection_rejects_untrusted_types(self):
        with Ledger(base=self.base) as run:
            run.data["summary"] = {"status": "private", "mode": ["private"], "usage": "private",
                                   "estimated_usd": "private", "requests": 0, "cache": {"cached_tokens": "private"}}
            run.finish()
            result = read_summary(run.id, base=self.base)
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(result["requests"], 0)

    def test_meter_summary(self):
        with Ledger(base=self.base) as run:
            run.finish({"billing_status": "estimate_only", "peak_parallel": 6, "failed_requests": 1,
                        "pending_requests": 0, "reserved_output_tokens": 28, "estimated_usd": 0.000123,
                        "cache": {"mode": "auto", "warmup": False, "hit_request_pct": None}})
        result = read_summary(run.id, base=self.base)
        self.assertEqual(result["cache"], {"mode": "auto", "warmup": False, "hit_request_pct": None})
        self.assertEqual(result["estimated_usd"], 0.000123)
        self.assertEqual(result["billing_status"], "estimate_only")
        self.assertEqual(result["peak_parallel"], 6)

    def test_exclusive_across_processes_and_exit_releases(self):
        child = """
import os, sys
sys.path.insert(0,sys.argv[1])
from luna.ledger import Ledger
from luna.common import HarnessError
try:
    with Ledger(sys.argv[2], base=sys.argv[3]) as ledger:
        ledger.data["worker"] = "checkpoint"
        ledger.save()
        os._exit(0)
except HarnessError as e:
    print(e.code)
    sys.exit(1)
"""
        with Ledger(base=self.base) as run:
            args = [sys.executable, "-I", "-c", child, str(Path(__file__).resolve().parents[1]), run.id, str(self.base)]
            proc = subprocess.run(args, timeout=15, capture_output=True)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertEqual(proc.stdout.strip(), b"RUN_BUSY")
        proc = subprocess.run(args, timeout=15, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with Ledger(run.id, base=self.base) as resumed:
            self.assertEqual(resumed.data["worker"], "checkpoint")

    def test_missing_invalid_corrupt(self):
        self.assertEqual(list_runs(base=self.base), [])
        for bad in ("", "0"*31, "A"*32, 42, "a"*32+"\n", "../x", "C:\\test"):
            with self.assert_code("INVALID_ARGUMENT"):
                Ledger(bad, base=self.base)
        with self.assert_code("RUN_NOT_FOUND"), Ledger("1"*32, base=self.base):
            self.fail()
        self.assertFalse(self.base.exists())
        with Ledger(base=self.base) as run:
            pass
        path = self.base / (run.id + ".json")
        path.write_text("{", encoding="utf-8")
        with self.assert_code("LEDGER_CORRUPT"), Ledger(run.id, base=self.base):
            self.fail()
        self.assertEqual(path.read_text(), "{")

    def test_failed_replace_preserves_prior_checkpoint(self):
        with Ledger(base=self.base) as run:
            run.data["n"] = 1
            run.save()
            run.data["n"] = 2
            with mock.patch("luna.ledger.os.replace", side_effect=OSError()), self.assert_code("LEDGER_IO"):
                run.save()
            self.assertFalse(list(self.base.glob("*.tmp")))
            with self.assert_code("INVALID_ARGUMENT"):
                run.data["n"] = float("nan")
                run.save()
        with Ledger(run.id, base=self.base) as resumed:
            self.assertEqual(resumed.data["n"], 1)

    def test_hard_link_and_reparse_rejected(self):
        with Ledger(base=self.base) as run:
            outside = self.root / "outside"
            outside.write_text("untouched", encoding="utf-8")
            tmp = self.base / (run.id + ".tmp")
            os.link(outside, tmp)
            with self.assert_code("UNSAFE_PATH"):
                run.save()
            self.assertEqual(outside.read_text(), "untouched")
        with mock.patch("luna.ledger.Path.lstat", return_value=mock.Mock(st_mode=0o040700, st_file_attributes=0x400)):
            with self.assert_code("UNSAFE_PATH"):
                read_summary(run.id, base=self.base)
