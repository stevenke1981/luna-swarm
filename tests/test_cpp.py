"""Exercise the C++ verifier offline, including a real C++23 executable and CTest."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from luna import cpp
from luna.common import HarnessError


CMAKE = """cmake_minimum_required(VERSION 3.21)
project(check LANGUAGES CXX)
enable_testing()
add_executable(probe tests.cpp)
"""
TEST = """#include "lib.hpp"
#include <cstdlib>
#include <cstdio>
int main() {
    if(std::getenv("OPENAI_API_KEY") || std::getenv("LUNA_SECRET")) return 2;
    if(answer() != 42) return 1;
    std::puts("LUNA_SCORE=17");
    return 0;
}
"""
CAN_COMPILE = all(shutil.which(tool) for tool in ("cmake", "ninja", "ctest")) and any(
    shutil.which(tool) for tool in ("c++", "clang++", "g++", "cl"))


class CppTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cancel = threading.Event()
        self.manifest = self.root / "CMakeLists.txt"
        self.manifest.write_text(CMAKE + "add_test(NAME verify COMMAND probe)\n", encoding="utf-8")
        self.tests = self.root / "tests.cpp"
        self.tests.write_text(TEST, encoding="utf-8")
        self.files = {"lib.hpp": "constexpr int answer() { return 42; }\n"}

    def verifier(self):
        return cpp.CppVerifier(self.root, list(self.files), ["tests.cpp"], self.cancel)

    def test_paths_and_verifier_fingerprint(self):
        v = self.verifier()
        for extra in (["../other.cpp"], [".env"], ["LIB.hpp"]):
            with self.assertRaises(HarnessError):
                cpp.CppVerifier(self.root, list(self.files), extra, self.cancel)
        with self.assertRaises(HarnessError):
            cpp.CppVerifier(self.root, ["CMakeLists.txt"], [], self.cancel)
        with self.assertRaises(HarnessError):
            v.check({"../other.cpp": "not staged"})
        self.assertEqual(v.fingerprint, self.verifier().fingerprint)
        self.tests.write_text("changed")
        self.assertNotEqual(v.fingerprint, self.verifier().fingerprint)
        with self.assertRaises(HarnessError) as e:
            v.assert_unchanged()
        self.assertEqual(e.exception.code, "STALE_FILE")

    def test_missing_tools_and_cancel(self):
        with patch.dict(os.environ, {"PATH": ""}), self.assertRaises(HarnessError) as e:
            self.verifier().check(self.files)
        self.assertEqual(e.exception.code, "CPP_TOOL")
        self.cancel.set()
        with self.assertRaises(HarnessError) as e:
            self.verifier().check(self.files)
        self.assertEqual(e.exception.code, "CANCELLED")

    def test_secrets_and_bounded_log(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test", "LUNA_SECRET": "offline-test"}):
            env = cpp._environment(self.root)
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("LUNA_SECRET", env)
            diagnostic = cpp._clean("x"*2000 + " offline-test\npassword=another-secret\n" + str(self.root), self.root)
            self.assertLessEqual(len(diagnostic), 1200)
            self.assertNotIn("offline-test", diagnostic)
            self.assertNotIn("another-secret", diagnostic)
            self.assertNotIn(str(self.root), diagnostic)

    def test_timeout_child_and_cleanup(self):
        marker = self.root / "should-not-exist"
        child = f"import pathlib,time; time.sleep(1.2); pathlib.Path({str(marker)!r}).touch()"
        with patch.object(cpp, "_TIMEOUT", 0.5):
            code, diagnostic = cpp._run([sys.executable, "-I", "-c", child], self.root,
                                        cpp._environment(self.root), self.cancel)
        self.assertIsNone(code)
        self.assertIn("timed out", diagnostic)
        time.sleep(1.0)
        self.assertFalse(marker.exists())

    def test_no_cases_skipped_and_invalid_scores(self):
        # Replay CTest receipts; the integration test below checks the actual JUnit schema.
        def check_receipt(body, count="1"):
            def run(argv, cwd, env, cancel):
                if "--output-junit" in argv:
                    Path(argv[-1]).write_text(f'<testsuite tests="{count}">{body}</testsuite>')
                return 0, "Tests passed"
            with patch.object(cpp, "_tool", return_value="/tool"), patch.object(cpp, "_run", run), \
                    patch.object(cpp, "_compiled", return_value=["lib.hpp"]):
                return self.verifier().check(self.files, score=True)
        self.assertFalse(check_receipt("", "0")["ok"])
        self.assertFalse(check_receipt('<testcase status="notrun"><skipped/></testcase>')["ok"])
        for marker in ("", "LUNA_SCORE=-1", "LUNA_SCORE=3.5", "LUNA_SCORE=3\nLUNA_SCORE=4"):
            case = f'<testcase status="run"><system-out>{marker}</system-out></testcase>'
            r = check_receipt(case)
            self.assertFalse(r["ok"])
            self.assertNotIn("score", r)

    @unittest.skipUnless(CAN_COMPILE, "Requires CMake 3.21+, Ninja and a C++23 compiler")
    def test_real_build_test_failure_repair_and_score(self):
        v = self.verifier()
        fail = v.check({"lib.hpp": "constexpr int answer() { return 41; }\n"})
        self.assertFalse(fail["ok"], fail)
        self.assertEqual((fail["functional_tests"], fail["tests"]), ("FAIL", 1), fail)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test", "LUNA_SECRET": "offline-test"}):
            passed = v.check(self.files, score=True)
        self.assertTrue(passed["ok"], passed)
        self.assertEqual((passed["functional_tests"], passed["tests"], passed["score"]), ("PASS", 1, 17))
        self.assertEqual([step["exit"] for step in passed["steps"]], [0, 0, 0, 0])
        self.assertEqual(passed["compiled"], ["lib.hpp"])
        self.assertFalse((self.root / "lib.hpp").exists())
        self.assertFalse((self.root / "build").exists())

    @unittest.skipUnless(CAN_COMPILE, "Requires CMake 3.21+, Ninja and a C++23 compiler")
    def test_one_build_reports_the_errors_of_every_file(self):
        names = ["one.cpp", "two.cpp", "three.cpp"]
        with self.manifest.open("a") as cmake:
            cmake.write(f"target_sources(probe PRIVATE {' '.join(names)})\n")
        self.files.update({n: f"int {n[:-4]}() {{ return missing_{n[:-4]}; }}\n" for n in names})
        result = self.verifier().check(self.files)
        self.assertFalse(result["ok"])
        for name in names:
            self.assertIn(f"missing_{name[:-4]}", result["diagnostics"])
        self.assertLessEqual(len(result["diagnostics"]), cpp._MAX_DETAIL + 100)
        self.assertNotIn("-DNDEBUG", result["diagnostics"])  # no compiler command lines
        self.assertNotIn(str(Path.home()), result["diagnostics"])

    @unittest.skipUnless(CAN_COMPILE, "Requires CMake 3.21+, Ninja and a C++23 compiler")
    def test_uncompiled_targets_are_rejected(self):
        # Listing a target in compile_commands does not mean it was built.
        with self.manifest.open("a") as cmake:
            cmake.write("add_library(unused STATIC EXCLUDE_FROM_ALL unused.cpp)\n")
        self.files.update({"unused.cpp": ":::invalid C++!!!", "ignored.hpp": "#error should_not_pass"})
        result = self.verifier().check(self.files)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["compiled"], ["lib.hpp"])
        self.assertIn("unused.cpp", result["diagnostics"])
        self.assertIn("ignored.hpp", result["diagnostics"])
        self.assertEqual(result["functional_tests"], "NOT_RUN")

    @unittest.skipUnless(CAN_COMPILE, "Requires CMake 3.21+, Ninja and a C++23 compiler")
    def test_header_and_compiled_source(self):
        with self.manifest.open("a") as cmake:
            cmake.write("target_sources(probe PRIVATE implementation.cpp)\n")
        self.files.update({"lib.hpp": "int answer();", "implementation.cpp": "int answer() { return 42; }"})
        result = self.verifier().check(self.files)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["compiled"], ["implementation.cpp", "lib.hpp"])
