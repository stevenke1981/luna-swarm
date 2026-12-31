"""Compare equivalent correct implementations of the synthetic sum task."""
import json
import platform
from pathlib import Path
from statistics import median
from time import perf_counter_ns

folder = Path(__file__).resolve().parent


def load(name, corrected=False):
    source = (folder / name).read_text(encoding="utf-8")
    if corrected:
        source = source.replace("range(n)", "range(n + 1)")
    ns = {}
    exec(compile(source, name, "exec"), ns)
    return ns["sum_to"]


def main():
    funcs = {"corrected_loop": load("series-before.txt", True), "luna": load("series-after.txt")}
    for n in (*range(101), 1000, 12345):
        if not all(f(n) == n * (n + 1) // 2 for f in funcs.values()):
            raise ValueError("Functional mismatch")
    samples = {k: [] for k in funcs}
    for iteration in range(10):
        for key in (list(funcs) if iteration % 2 else reversed(funcs)):
            f = funcs[key]
            start = perf_counter_ns()
            total = sum(f(1000) for _ in range(1000))
            elapsed = perf_counter_ns() - start
            if total != 500500000:
                raise ValueError("Bad sum")
            samples[key].append(elapsed / 1000)
    print(json.dumps({"platform": platform.platform(), "python": platform.python_version(),
                      "n": 1000, "calls_per_sample": 1000, "samples_ns_per_call": samples,
                      "median_ns_per_call": {k: median(v) for k, v in samples.items()}}, indent=2))


if __name__ == "__main__":
    main()
