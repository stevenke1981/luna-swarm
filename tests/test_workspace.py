import hashlib
import tempfile
import unittest
from pathlib import Path

from luna.common import HarnessError
from luna.workspace import Workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = Workspace(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_specs_and_stable_listing_exclude_sensitive_and_build_files(self):
        (self.root / "z.txt").write_text("z\n", encoding="utf-8")
        (self.root / "A.txt").write_text("a\n", encoding="utf-8")
        (self.root / ".env").write_text("private", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        self.assertEqual([x["function"]["name"] for x in self.ws.specs()],
                         ["list_files", "read_file", "search_text", "file_hash", "edit_file", "create_file"])
        self.assertEqual(self.ws.call("list_files", {})["files"], ["A.txt", "z.txt"])
        self.assertEqual(self.ws.call("list_files", {"offset": 1, "limit": 1})["files"], ["z.txt"])

    def test_read_range_hash_and_literal_search(self):
        p = self.root / "notes.txt"
        p.write_bytes("alpha\r\nbeta hit\nend".encode())
        result = self.ws.call("read_file", {"path": "notes.txt", "start_line": 2, "end_line": 2})
        self.assertEqual(result["text"], "beta hit\n")
        self.assertEqual(result["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())
        self.assertEqual(self.ws.call("search_text", {"query": "hit"})["matches"],
                         [{"path": "notes.txt", "line": 2, "text": "beta hit"}])

    def test_edit_defaults_to_preview_and_requires_hash_to_apply(self):
        p = self.root / "edit.txt"
        p.write_text("one\ntwo\n", encoding="utf-8")
        preview = self.ws.call("edit_file", {"path": "edit.txt", "old": "two", "new": "three"})
        self.assertTrue(preview["dry_run"])
        self.assertIn("-two", preview["preview"])
        self.assertEqual(p.read_text(encoding="utf-8"), "one\ntwo\n")
        writable = Workspace(self.root, write=True)
        with self.assertRaises(HarnessError) as caught:
            writable.call("edit_file", {"path": "edit.txt", "old": "two", "new": "three", "dry_run": False})
        self.assertEqual(caught.exception.code, "HASH_REQUIRED")
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        writable.call("edit_file", {"path": "edit.txt", "old": "two", "new": "three", "sha256": digest, "dry_run": False})
        self.assertEqual(p.read_text(encoding="utf-8"), "one\nthree\n")

    def test_edit_rejects_ambiguous_or_stale_snippet(self):
        p = self.root / "edit.txt"
        p.write_text("x x", encoding="utf-8")
        for args, code in [({"path": "edit.txt", "old": "x", "new": "y"}, "SNIPPET_NOT_UNIQUE"),
                           ({"path": "edit.txt", "old": "x x", "new": "y", "sha256": "0" * 64}, "STALE_FILE")]:
            with self.subTest(code=code), self.assertRaises(HarnessError) as caught:
                self.ws.call("edit_file", args)
            self.assertEqual(caught.exception.code, code)

    def test_create_is_exclusive_and_write_controlled(self):
        args = {"path": "new.txt", "content": "hi"}
        self.assertFalse(self.ws.call("create_file", args)["created"])
        with self.assertRaises(HarnessError) as caught:
            self.ws.call("create_file", {**args, "dry_run": False})
        self.assertEqual(caught.exception.code, "WRITE_DISABLED")
        Workspace(self.root, write=True).call("create_file", {**args, "dry_run": False})
        with self.assertRaises(HarnessError) as caught:
            Workspace(self.root, write=True).call("create_file", {**args, "dry_run": False})
        self.assertEqual(caught.exception.code, "ALREADY_EXISTS")

    def test_path_and_type_guards(self):
        for path in ("../escape", "C:/secret", "file:stream", "CON.txt", "folder./x", ".git/config", ".env"):
            with self.subTest(path=path), self.assertRaises(HarnessError):
                self.ws.call("read_file", {"path": path})
        with self.assertRaises(HarnessError):
            self.ws.call("read_file", {"path": 3})

    def test_non_utf8_and_oversized_data_fail_closed(self):
        (self.root / "binary").write_bytes(b"\xff")
        with self.assertRaises(HarnessError) as caught:
            self.ws.call("read_file", {"path": "binary"})
        self.assertEqual(caught.exception.code, "NOT_UTF8")
        (self.root / "big").write_bytes(b"a" * 1_000_001)
        with self.assertRaises(HarnessError) as caught:
            self.ws.call("file_hash", {"path": "big"})
        self.assertEqual(caught.exception.code, "TOO_LARGE")

    def test_search_pagination_and_overlap(self):
        (self.root / "a").write_bytes(b"aaa\nab\n")
        match = self.ws.call("search_text", {"path": ".", "query": "a", "limit": 1, "offset": 1})
        self.assertEqual(match["matches"][0]["line"], 2)
        self.assertFalse(match["truncated"])
        with self.assertRaises(HarnessError) as caught:
            self.ws.call("edit_file", {"path": "a", "old": "aa", "new": "x"})
        self.assertEqual(caught.exception.code, "SNIPPET_NOT_UNIQUE")


if __name__ == "__main__":
    unittest.main()
