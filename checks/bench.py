"""Offline scheduling comparison. Same 22 roles, 20 ms simulated I/O per role."""
import json
from pathlib import Path
import platform
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from luna import swarm  # noqa: E402


def fake(prompt, cancel, timeout):
    time.sleep(0.020)
    return {"answer": "102"}


def main():
    times = {1: [], 4: [], 8: [], 21: []}
    for i in range(5):
        for limit in (list(times) if i % 2 == 0 else reversed(times)):
            result = swarm.run(swarm.plan(22, limit), "Synthetic I/O", fake)
            if result["completed"] != 22 or result["answer"] != "102":
                raise RuntimeError("Incomplete benchmark")
            times[limit].append(result["elapsed_ms"])
    print(json.dumps({"platform": platform.platform(), "python": platform.python_version(),
                      "agents": 22, "simulated_delay_ms": 20, "samples_ms": times,
                      "median_ms": {k: statistics.median(v) for k, v in times.items()}}, indent=2))


if __name__ == "__main__":
    main()
