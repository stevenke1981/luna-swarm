"""Opt-in synthetic A/B run. Explicit guard limits apply to both builds together."""
import argparse
import hashlib
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading

HERE = Path(__file__).resolve().parent
BASE = "f16760263896acc02fae393ae66088c882d97f5eecff87ee889bff3909d7d59d"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("variant", choices=("before", "after"))
    p.add_argument("mode", choices=("run", "code"))
    p.add_argument("--live", action="store_true", required=True)
    args = p.parse_args()
    archive = HERE.parent / "dist" / ("luna-0.1.0.pyz" if args.variant == "before" else "luna.pyz")
    version = hashlib.sha256(archive.read_bytes()).hexdigest()
    if args.variant == "before" and version != BASE:
        raise SystemExit("Original bundle required.")
    sys.path.insert(0, str(archive))
    from luna import platform
    from luna.service import Service

    target = HERE / f"cache-{args.variant}-{args.mode}.json"
    ledger = HERE / "cache-requests.jsonl"
    with target.open("x") as f:
        f.write("{}")
    send = http.client.HTTPSConnection.request
    parse = platform.parse_response
    lock = threading.Lock()
    local = threading.local()
    samples = []

    def guarded(conn, method, path, body, *a, **kw):
        data = json.loads(body)
        with lock:
            if (conn.host != "api.openai.com" or path != "/v1/responses" or method != "POST"
                    or data["model"] != "gpt-6-luna" or data["reasoning"]["effort"] != "high"
                    or data.get("max_output_tokens") != 512 or data["store"] is not False):
                raise ValueError("Unexpected request")
            with ledger.open("a+") as file:
                file.seek(0)
                sizes = [json.loads(s)["bytes"] for s in file]
                if len(sizes) >= 48 or sum(sizes) + len(body) > 450000:
                    raise ValueError("Budget reached.")
                entry = {"case": target.stem, "bytes": len(body), "index": len(sizes) + 1}
                file.write(json.dumps(entry) + "\n")
                local.index = entry["index"]
        return send(conn, method, path, body, *a, **kw)

    def observe(response, **kw):
        usage = response.get("usage", {})
        counts = usage.get("input_tokens_details") or {}
        with lock:
            samples.append({"index": local.index, "input": usage.get("input_tokens"),
                            "cached": counts.get("cached_tokens"), "written": counts.get("cache_write_tokens"),
                            "output": usage.get("output_tokens"), "model": response.get("model")})
        return parse(response, **kw)

    http.client.HTTPSConnection.request = guarded
    platform.parse_response = observe
    options = {"agents": 8, "parallel": 4, "max_output_tokens": 512, "timeout": 45}
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        if args.mode == "run":
            text = "".join(f"part-{i:04d} inventory={1234 + i * 37} bin={i % 17:02d}\n" for i in range(136))
            (root / "inventory.txt").write_text(text, encoding="ascii")
            options.update(context_file="inventory.txt", task="Look up part-0107. Everyone including lead: "
                           "reply ONLY with its inventory integer, no other text.")
        else:
            text = "RATES = {\n" + "".join(f"    'item{i:03d}': {31 + i * 13},\n" for i in range(176))
            text += "}\n\ndef quote(item):\n    return RATES[item] - 1\n"
            (root / "rates.py").write_text(text, encoding="ascii")
            options.update(paths=["rates.py"], max_requests=16, max_steps=2, iterations=1, task=(
                "Each worker: immediately call edit_file on rates.py once. Replace exactly 'return RATES[item] - 1' "
                "with 'return RATES[item]' and change nothing else. Then reply OK. Lead: select exactly one correct revision."))
        fixture_path = root / ("inventory.txt" if args.mode == "run" else "rates.py")
        summary = {"bundle": version, "fixture_sha256": hashlib.sha256(text.encode()).hexdigest(),
                   "file_bytes_sha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
                   "options": options}
        try:
            r = Service(root).call("luna_" + args.mode, options)
            if args.mode == "code":
                expected = (root / "rates.py").read_bytes().replace(b"return RATES[item] - 1", b"return RATES[item]")
                summary.update(expected_sha256=hashlib.sha256(expected).hexdigest(),
                               observed_sha256=r["changes"][0]["sha256"] if r["changes"] else None)
            ok = (all(row["answer"] == "5193" for row in r["reports"]) if args.mode == "run" else
                  len(r["changes"]) == 1 and summary["observed_sha256"] == summary["expected_sha256"])
            summary.update(ok=ok, elapsed_ms=r["elapsed_ms"], completed=r["completed"],
                           usage=r["usage"], cache=r.get("cache"))
        except Exception as exc:
            summary.update(ok=False, error=getattr(exc, "code", type(exc).__name__))
        summary["samples"] = sorted(samples, key=lambda v: v["index"])
        target.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(target.name, {k: summary.get(k) for k in ("ok", "error", "usage", "cache", "elapsed_ms")})
        if not summary["ok"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
