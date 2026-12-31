"""Start the adjacent portable build, or use this checkout's source."""
from pathlib import Path
import runpy
import sys

script = Path(__file__).resolve()
bundle = script.with_name("luna.pyz")
if bundle.is_file():
    runpy.run_path(str(bundle), run_name="__main__")
elif (script.parents[1].parent.name == "skills" and
      script.parents[2].parent.name == ".agents" and
      (script.parents[4] / "luna" / "cli.py").is_file()):
    sys.path.insert(0, str(script.parents[4]))
    from luna.cli import main
    raise SystemExit(main())
else:
    raise SystemExit("Luna runtime missing. Use the project skill in its checkout or extract the complete luna-swarm.zip.")
