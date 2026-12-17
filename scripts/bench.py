#!/usr/bin/env python3
"""Benchmarks the solver on the demo wedding. Run from the repo root:  python scripts/bench.py"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from seating.demo import build_demo_problem, demo_late_party  # noqa: E402
from seating.solver import solve  # noqa: E402
from seating.verify import verify  # noqa: E402


def moved(prev, new, pm):
    return sum(pm[pid].size for pid, t in new.items() if pid in prev and prev[pid] != t)


base = build_demo_problem()
p0 = base.normalized()
print(f"Wedding: {p0.total_guests} guests, {len(p0.parties)} households, {len(p0.venue.tables)} tables")
for limit in (3, 6, 12):
    t = time.time()
    r = solve(p0, time_limit=limit)
    rep = verify(p0, r.assignments)
    m = rep["metrics"]
    print(f"  initial plan, {limit:>2}s limit: {r.status:<8} {time.time() - t:5.1f}s  comfort {m['comfort_score']}  together {m['together_met']}/{m['together_pairs']}  rules ok: {rep['ok']}")

r0 = solve(p0, time_limit=10)
grown = base.model_copy(deep=True)
grown.parties.append(demo_late_party())
gn = grown.normalized()
pm = gn.party_map()
smart = solve(gn, previous=r0.assignments, move_penalty=500, time_limit=8)
scratch = solve(gn, time_limit=8)
print(f"Late RSVP (6 guests, wheelchair): minimal-move plan moved {moved(r0.assignments, smart.assignments, pm)} guests, "
      f"re-planning from scratch moved {moved(r0.assignments, scratch.assignments, pm)}")
