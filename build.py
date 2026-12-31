"""Build a reproducible, portable, standard-library-only Python zipapp."""
from pathlib import Path
from zipfile import ZipFile, ZipInfo
import hashlib

ROOT = Path(__file__).resolve().parent


def build():
    output = ROOT / "dist" / "luna.pyz"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w") as z:
        z.writestr(ZipInfo("__main__.py"), b"from luna.cli import main\nraise SystemExit(main())\n")
        for src in sorted((ROOT / "luna").glob("*.py")):
            z.writestr(ZipInfo("luna/" + src.name), src.read_text(encoding="utf-8").encode("utf-8"))
    print(hashlib.sha256(output.read_bytes()).hexdigest(), output)
    skill = ROOT / ".agents" / "skills" / "luna-swarm"
    archive = output.with_name("luna-swarm.zip")
    with ZipFile(archive, "w") as z:
        for name in ("SKILL.md", "agents/openai.yaml", "scripts/run.py", "scripts/mcp_call.py"):
            z.writestr(ZipInfo("luna-swarm/" + name), (skill / name).read_text(encoding="utf-8").encode())
        z.writestr(ZipInfo("luna-swarm/scripts/luna.pyz"), output.read_bytes())
    print(hashlib.sha256(archive.read_bytes()).hexdigest(), archive)


if __name__ == "__main__":
    build()
