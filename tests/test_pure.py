import unittest
import hashlib

from luna.pure import call, specs
from luna.common import HarnessError


class PureToolsTests(unittest.TestCase):
    def test_specs_are_openai_function_tools(self):
        definitions = specs()
        self.assertEqual([item["function"]["name"] for item in definitions],
                         ["decimal_calc", "json_query", "text_diff", "text_stats"])
        self.assertTrue(all(item["type"] == "function" for item in definitions))

    def test_decimal_arithmetic_is_exact(self):
        self.assertEqual(call("decimal_calc", {"expression": "0.1 + 0.2 * 3"}), {"value": "0.7"})
        self.assertEqual(call("decimal_calc", {"expression": "(1 - 0.25) / 2"}), {"value": "0.375"})

    def test_decimal_rejects_unsafe_or_nonterminating_input(self):
        for expression, code in [("1 / 0", "DIVISION_BY_ZERO"), ("1 / 3", "NON_TERMINATING"),
                                 ("__import__('os')", "INVALID_EXPRESSION")]:
            with self.subTest(expression=expression), self.assertRaises(HarnessError) as caught:
                call("decimal_calc", {"expression": expression})
            self.assertEqual(caught.exception.code, code)

    def test_json_pointer_escaping_and_canonical_output(self):
        result = call("json_query", {"text": '{"a/b":{"~key": [1, 2]}}', "pointer": "/a~1b/~0key/1"})
        self.assertEqual(result, {"pointer": "/a~1b/~0key/1", "value": "2"})
        self.assertEqual(call("json_query", {"text": '[true]', "pointer": ""}),
                         {"pointer": "", "value": "[true]"})

    def test_json_pointer_errors(self):
        with self.assertRaises(HarnessError) as caught:
            call("json_query", {"text": '{"a":1}', "pointer": "/bad~2escape"})
        self.assertEqual(caught.exception.code, "INVALID_POINTER")

    def test_diff_is_stable_and_marks_missing_eol(self):
        result = call("text_diff", {"before": "old", "after": "new\n"})["diff"]
        self.assertIn("--- before\n+++ after\n", result)
        self.assertIn("-old\n\\ No newline at end of file\n", result)
        self.assertIn("+new\n", result)
        self.assertEqual(call("text_diff", {"before": "same\n", "after": "same\n"}), {"diff": ""})

    def test_text_stats_counts_unicode_and_hash(self):
        result = call("text_stats", {"text": "é\n🙂"})
        self.assertEqual(result["chars"], 3)
        self.assertEqual(result["utf8_bytes"], 7)
        self.assertEqual(result["lines"], 2)
        self.assertEqual(result["sha256"], hashlib.sha256("é\n🙂".encode("utf-8")).hexdigest())
        self.assertEqual(len(result["sha256"]), 64)

    def test_diff_newline_only_and_late_hunk(self):
        for first, second in [("a", "a\n"), ("a\r\n", "a\n"), ("a\n" * 12 + "b", "a\n" * 12 + "b\n")]:
            diff = call("text_diff", {"before": first, "after": second})["diff"]
            self.assertTrue(diff)
            if not first.endswith("\n"):
                self.assertEqual(diff.count("\\ No newline at end of file\n"), 1)


if __name__ == "__main__":
    unittest.main()
