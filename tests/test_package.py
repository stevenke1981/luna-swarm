"""Cross-project checks run against a freshly built archive without credentials."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        base = Path(temp.name)
        cls.root = base / "獨立 project"
        cls.root.mkdir()
        (cls.root / "probe.txt").write_text("local only", encoding="utf-8")
        (cls.root / "luna.py").write_text("raise RuntimeError('unexpected import')", encoding="utf-8")
        for name in ["luna", ".agents"]:
            shutil.copytree(ROOT / name, base / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(ROOT / "build.py", base)
        cls.pyz = base / "dist/luna.pyz"
        cls.bundle = base / "dist/luna-swarm.zip"
        cls.env = {k: v for k, v in os.environ.items() if k.upper() != "OPENAI_API_KEY"}
        subprocess.run([sys.executable, "-I", "build.py"], cwd=base, check=True, capture_output=True, env=cls.env)
        with zipfile.ZipFile(cls.bundle) as z:
            z.extractall(base / "skills")
        cls.skill = base / "skills/luna-swarm/scripts/run.py"

    def cli(self, *args, code=0, entry=None, data=""):
        p = subprocess.run([sys.executable, "-I", entry or self.pyz, *args], input=data.encode(),
                           cwd=self.root, env=self.env, capture_output=True, timeout=15)
        self.assertEqual(p.returncode, code, p.stderr.decode(errors="replace"))
        return p.stdout.decode()

    def test_reproducible(self):
        first = [p.read_bytes() for p in (self.pyz, self.bundle)]
        subprocess.run([sys.executable, "-I", "build.py"], cwd=self.root.parent, check=True,
                       capture_output=True, env=self.env)
        self.assertEqual(first, [p.read_bytes() for p in (self.pyz, self.bundle)])

    def test_env_follows_archive_not_target_and_not_bundled(self):
        chosen = self.pyz.parent.parent / ".env"
        (self.root / ".env").write_text("OPENAI_API_KEY=unsafe-cwd\n")
        chosen.write_text("OPENAI_API_KEY=offline-only-example\n", encoding="utf-8")
        try:
            text = self.cli("doctor", "--json")
            self.assertEqual(json.loads(text)["result"]["key_source"], "project_env")
            self.assertNotIn("offline-only-example", text)
            explicit = self.cli("doctor", "--env-file", chosen, "--json")
            self.assertEqual(json.loads(explicit)["result"]["key_source"], "explicit_file")
            with zipfile.ZipFile(self.pyz) as archive:
                self.assertFalse(any(n.endswith(".env") for n in archive.namelist()))
        finally:
            chosen.unlink()
        self.assertFalse(json.loads(self.cli("doctor", "--json", code=1))["result"]["ready"])

    def test_extracted_skill_and_cli(self):
        plan = json.loads(self.cli("plan", "--agents", "22", "--json", entry=self.skill))
        self.assertEqual(len(plan["result"]["workers"]), 21)
        result = json.loads(self.cli("call", "read_file", "--json", data='{"path":"probe.txt"}'))
        self.assertEqual(result["result"]["text"], "local only")
        self.assertIn("--parallel", self.cli("help", "run"))
        for cmd in ("run", "code"):
            self.assertIn("--cache-mode", self.cli("help", cmd))
        bad = json.loads(self.cli("plan", "--agents", "23", "--json", code=1))
        self.assertFalse(bad["ok"])
        missing = json.loads(self.cli("doctor", "--json", code=1))
        self.assertFalse(missing["result"]["ready"])
        self.assertEqual(missing["result"]["workspace"], str(self.root.resolve()))

    def test_stdio_mcp(self):
        events = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"},
        ]
        for i, (name, args) in enumerate([
            ("luna_doctor", {}), ("luna_plan", {"agents": 22}), ("read_file", {"path": "probe.txt"}),
            ("decimal_calc", {"expression": "(12.50+0.25)*8"}),
            ("create_file", {"path": "blocked.txt", "content": "x", "dry_run": False}),
            ("luna_run", {"agents": 7, "task": "never run"})], 3):
            events.append({"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}})
        body = "".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in events)
        replies = {r["id"]: r["result"] for r in map(json.loads, self.cli("mcp", data=body).splitlines())}
        self.assertEqual(replies[1]["serverInfo"]["name"], "luna-swarm")
        self.assertEqual(len(replies[2]["tools"]), 14)
        for t in replies[2]["tools"]:
            if t["name"] in ("luna_run", "luna_code"):
                self.assertEqual(t["inputSchema"]["properties"]["cache_mode"]["default"], "auto")
        self.assertEqual(replies[3]["structuredContent"]["access"], "read")
        self.assertEqual(replies[4]["structuredContent"]["agents"], 22)
        self.assertEqual(replies[5]["structuredContent"]["text"], "local only")
        self.assertEqual(replies[6]["structuredContent"]["value"], "102")
        self.assertEqual(replies[7]["structuredContent"]["code"], "WRITE_DISABLED")
        self.assertEqual(replies[8]["structuredContent"]["code"], "INVALID_ARGUMENT")
        self.assertFalse((self.root / "blocked.txt").exists())

    def test_api_only_routes(self):
        for entry in (self.pyz, self.skill):
            for cmd in ("doctor", "mcp", "run"):
                self.cli(cmd, "--provider", "codex", entry=entry, code=2)
            no_key = json.loads(self.cli("run", "--json", entry=entry, code=1))
            self.assertEqual(no_key["error"]["code"], "NO_KEY")
            code = json.loads(self.cli("code", "--file", "absent.py", "--json", entry=entry, code=1))
            self.assertEqual(code["error"]["code"], "NO_KEY")
        with zipfile.ZipFile(self.pyz) as archive:
            self.assertNotIn("luna/backend.py", archive.namelist())

    def test_mcp_bridge_without_key(self):
        bridge = self.skill.with_name("mcp_call.py")
        doc = json.loads(self.cli("luna_doctor", data="{}", entry=bridge))
        self.assertEqual(doc["workspace"], str(self.root.resolve()))
        self.assertEqual((doc["provider"], doc["billing"]), ("openai", "openai_api"))
        self.assertFalse(doc["subscription_fallback"])
        self.assertFalse(doc["ready"])
        for tool in ("luna_run", "luna_code"):
            error = json.loads(self.cli(tool, data='{"task":"no charge"}', entry=bridge, code=1))
            self.assertEqual(error["code"], "NO_KEY")
        plan = json.loads(self.cli("luna_plan", data='{"agents":22,"parallel":6}', entry=bridge))
        self.assertEqual((plan["agents"], plan["parallel"]), (22, 6))
        self.assertEqual(plan["billing"], "openai_api")
        self.assertFalse(plan["subscription_fallback"])
        error = json.loads(self.cli("luna_plan", data='{"agents":1}', entry=bridge, code=1))
        self.assertEqual(error["code"], "INVALID_ARGUMENT")
        self.cli("luna_run", data="bad", entry=bridge, code=1)
        self.cli("luna_plan", data='{"agents":22,"agents":10}', entry=bridge, code=1)

    def test_mcp_bridge_with_key_is_read_only(self):
        bridge = self.skill.with_name("mcp_call.py")
        self.env["OPENAI_API_KEY"] = "offline-test"
        try:
            raw = self.cli("luna_doctor", data="{}", entry=bridge)
            self.assertNotIn("offline-test", raw)
            self.assertTrue(json.loads(raw)["ready"])
            denial = self.cli("luna_code", entry=bridge, code=1,
                              data='{"task":"x","paths":["probe.txt"],"apply":true}')
            self.assertEqual(json.loads(denial)["code"], "WRITE_DISABLED")
        finally:
            del self.env["OPENAI_API_KEY"]
