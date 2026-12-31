import csv
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from luna.common import HarnessError
from luna.usage import Meter, reconcile


def counts(incoming=100, outgoing=20, read=50, write=10):
    return {"input_tokens": incoming, "output_tokens": outgoing, "cached_tokens": read,
            "cache_write_tokens": write, "total_tokens": incoming + outgoing}


class MeterTests(TestCase):
    def test_atomic_limits(self):
        meter = Meter(22, 80, 480)

        def claim(index):
            try:
                return meter.claim(f"W{index:02}", 80)
            except HarnessError as exc:
                return exc.code

        with ThreadPoolExecutor(22) as pool:
            tickets = list(pool.map(claim, range(22)))
        self.assertEqual(tickets.count("TOKEN_LIMIT"), 16)
        self.assertEqual(meter.summary()["pending_requests"], 6)
        self.assertFalse(meter.summary()["usage_complete"])
        for t in tickets:
            if type(t) is int:
                meter.record(t, counts())
        self.assertEqual(meter.summary()["peak_parallel"], 6)
        self.assertEqual(meter.summary()["reserved_output_tokens"], 120)
        for _ in range(16):
            meter.record(meter.claim("W01", 40), counts())
        self.assertEqual(claim(23), "REQUEST_LIMIT")
        self.assertEqual(meter.summary()["usage"]["output_tokens"], 440)

    def test_known_failures_and_price(self):
        meter = Meter(2, 200, 300)
        meter.record(meter.claim("W01", 100), {**counts(), "reasoning_tokens": 12}, "INCOMPLETE")
        meter.record(meter.claim("W01", 200), counts())
        summary = meter.summary()
        self.assertEqual(summary["estimated_usd"], 2 * (40 * 100 + 50 * 10 + 10 * 125 + 20 * 500) / 1e9)
        self.assertEqual(summary["billing_status"], "estimate_only")
        self.assertEqual(summary["usage"]["total_tokens"], 240)
        self.assertEqual(summary["failed_requests"], 1)
        self.assertTrue(summary["usage_complete"])
        self.assertEqual(summary["cache"]["hit_request_pct"], 100)
        self.assertEqual(summary["cache"]["cached_input_pct"], 50)
        self.assertEqual(summary["cache"]["cache_write_tokens"], 20)

    def test_rows_only_retain_known_fields_and_role_ids(self):
        meter = Meter(1, 20, 20)
        meter.record(meter.claim("private", 20), {**counts(), "task": "private"}, "private text")
        row = meter.rows[0]
        self.assertNotIn("private", json.dumps(row))
        self.assertEqual(row["estimated_usd"], meter.summary()["estimated_usd"])
        row["usage"]["output_tokens"] = 0
        self.assertEqual(meter.summary()["usage"]["output_tokens"], 20)

    def test_per_request_long_context_surcharge(self):
        meter = Meter(3, None, None)
        for value in (272000, 272001):
            meter.record(meter.claim("W01", None), counts(value, 10, 0, 0))
        expected = (272000 * 100 + 10 * 500 + 272001 * 200 + 10 * 750) / 1e9
        self.assertEqual(meter.summary()["estimated_usd"], expected)

    def test_lost_responses_never_refund_or_invent_usage(self):
        meter = Meter(4, 64, 148)
        meter.record(meter.claim("W01", 64), counts())
        meter.record(meter.claim("W02", 64), None, "TIMEOUT")
        meter.claim("W03", 64)
        rows = meter.rows
        rows[0]["usage"]["raw_text"] = "not-for-storage"
        rows[1]["credential"] = "not-for-storage"
        rows[1]["error"] = "Server said not-for-storage"
        again = Meter(4, 64, 148, saved=json.loads(json.dumps(rows)))
        summary = again.summary()
        self.assertNotIn("not-for-storage", json.dumps(again.rows))
        self.assertEqual(again.rows[-1]["error"], "INTERRUPTED")
        self.assertEqual(summary["reserved_output_tokens"], 148)
        self.assertEqual(summary["pending_requests"], 0)
        self.assertFalse(summary["usage_complete"])
        self.assertIsNone(summary["estimated_usd"])
        self.assertIsNone(summary["cache"]["cached_input_pct"])
        self.assertEqual(summary["cache"]["reported_requests"], 1)
        self.assertEqual(summary["billing_status"], "incomplete")
        with self.assertRaises(HarnessError) as error:
            again.claim("W04", 16)
        self.assertEqual(error.exception.code, "TOKEN_LIMIT")

    def test_missing_cache_fields(self):
        meter = Meter(2, 64, None)
        meter.record(meter.claim("W01", 64), {"input_tokens": 100, "output_tokens": 55,
                                             "cached_tokens": 25, "private": 5})
        result = meter.summary()
        self.assertEqual(result["cache"]["cached_input_pct"], 25)
        self.assertIsNone(result["estimated_usd"])
        self.assertNotIn("private", result["usage"])
        meter.record(meter.claim("W02", 64), counts(read=200))
        self.assertIsNone(meter.summary()["cache"]["hit_request_pct"])

    def test_reject_invalid_caps_and_duplicate_settlement(self):
        meter = Meter(2, 16, 32)
        for cap in [None, -1, 0, 17, True, 1.5]:
            with self.assertRaises(HarnessError):
                meter.claim("W01", cap)
        self.assertEqual(meter.rows, [])
        ticket = meter.claim("W01", 16)
        meter.record(ticket, counts(outgoing=5))
        for invalid in (ticket, 0, 2, True):
            with self.assertRaises(HarnessError):
                meter.record(invalid, counts())
        self.assertEqual(meter.summary()["reserved_output_tokens"], 5)
        with self.assertRaises(HarnessError):
            Meter(2, 16, 32, saved=[{}])


class ReconcileTests(TestCase):
    start = "2026-01-01T01:00:00Z"
    end = "2026-01-01T01:01:00Z"
    header = ("start_time_iso", "end_time_iso", "model", "project_id", "num_model_requests",
              "input_tokens", "output_tokens", "input_cached_tokens", "input_cache_write_tokens", "service_tier")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.csv"
        self.row = [self.start, self.end, "gpt-6-luna", "private-id", "2.0", "100.0",
                    "3.0", "70.0", "25.0", "incentivized-tier"]

    def write(self, *rows):
        with self.path.open("w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows([self.header, *rows])

    def test_filters_and_mixed_tiers(self):
        self.write(self.row, self.row[:3] + ["other-id"] + self.row[4:-1] + ["default"],
                   self.row[:2] + ["gpt-6-luna-healthcare"] + self.row[3:],
                   [self.end, "2026-01-01T01:02Z"] + self.row[2:], [""] * len(self.header))
        report = reconcile(self.path, self.start, self.end)
        self.assertEqual(report["matched_rows"], 2)
        self.assertEqual(report["requests"], 4)
        self.assertEqual(report["billing_status"], "mixed")
        self.assertEqual(report["tiers"]["incentivized-tier"]["requests"], 2)
        only = reconcile(self.path, "2026-01-01T09:00+08:00", self.end, project="private-id")
        self.assertEqual(only["billing_status"], "incentivized-tier")
        self.assertEqual(only["usage"]["cached_tokens"], 70)
        self.assertNotIn("private-id", json.dumps(only))
        self.assertEqual(reconcile(self.path, self.start, self.end, project="no")["billing_status"], "unknown")

    def test_unattributed_data_and_partial_buckets(self):
        self.write(self.row[:-3] + ["", "", ""])
        report = reconcile(self.path, self.start, self.end)
        self.assertNotIn("cached_tokens", report["usage"])
        self.assertEqual(report["billing_status"], "unknown")
        with self.assertRaises(HarnessError) as err:
            reconcile(self.path, "2026-01-01T01:00:01Z", self.end)
        self.assertEqual(err.exception.code, "PARTIAL_BUCKET")

    def test_reject_malformed_export(self):
        for token in ("-1", "2.3", "NaN", "100000000000000000000", "99", "private-id"):
            self.write(self.row[:7] + [token] + self.row[8:])
            with self.assertRaises(HarnessError) as err:
                reconcile(self.path, self.start, self.end)
            self.assertNotIn("private-id", str(err.exception))
        with self.assertRaises(HarnessError):
            reconcile(self.path, self.end, self.start)
