#!/usr/bin/env python3
"""Smoke test for a running API (local or deployed). Standard library only.

    python scripts/smoke.py http://localhost:8000
    python scripts/smoke.py https://abc123.execute-api.ap-south-1.amazonaws.com

Plans the 400-guest demo wedding, then adds the late-RSVP Kapoor family, and prints what
happened. Exits non-zero if anything fails or a rule is violated.
"""
import json
import sys
import time
import urllib.error
import urllib.request


def call(base: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{path}: HTTP {e.code}: {e.read().decode()[:300]}")


def run_job(base: str, path: str, body: dict) -> dict:
    job_id = call(base, path, body)["job_id"]
    t0 = time.time()
    last = ""
    while time.time() - t0 < 240:
        job = call(base, f"/api/jobs/{job_id}")
        if job["step"] != last:
            last = job["step"]
            print(f"   [{time.time() - t0:5.1f}s] {job['status']:<10} {last}")
        if job["status"] == "DONE":
            return job["result"]
        if job["status"] == "FAILED":
            sys.exit(f"job failed: {job.get('errors') or job.get('error')}")
        time.sleep(1)
    sys.exit("timed out")


def main() -> None:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
    print("health:", call(base, "/api/health"))
    demo = call(base, "/api/demo")
    print("1. Planning", sum(p["size"] for p in demo["problem"]["parties"]), "guests")
    r1 = run_job(base, "/api/solve", {"problem": demo["problem"], "time_limit": 12})
    print("  ", r1["narrative"])
    assert r1["verify"]["ok"], r1["verify"]["violations"]

    print("2. Late RSVP:", demo["late_party"]["name"])
    r2 = run_job(base, "/api/resolve", {"problem": r1["problem"], "previous": r1["assignments"], "add_parties": [demo["late_party"]], "time_limit": 10})
    print("  ", r2["narrative"])
    assert r2["verify"]["ok"], r2["verify"]["violations"]

    print("3. Plain-English rule")
    parsed = call(base, "/api/parse", {"text": "Keep Mama ji and Fufa ji at separate tables", "problem": r2["problem"]})
    print("   parsed by:", parsed["source"], "->", [c["note"] for c in parsed["constraints"]])
    print("OK")


if __name__ == "__main__":
    main()
