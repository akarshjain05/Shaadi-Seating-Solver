#!/usr/bin/env python3
"""Compare solver configurations on the demo wedding at a fixed time budget.

Every plan is scored with the same objective the solver maximises (graph rules
included), so configurations are compared like for like. Run from the repo root:

    python scripts/tune.py                       # default config, 2 seeds
    python scripts/tune.py '{"candidates_k": 8}' '{"lns_tables": 8}'
    python scripts/tune.py v1                    # the old solver, for comparison
    TUNE_LIMIT=6 TUNE_SEEDS=1,2,3 python scripts/tune.py
"""
import json
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from seating.demo import build_demo_problem  # noqa: E402
from seating.rules import apply_rules  # noqa: E402
from seating.solver import DEFAULT_CONFIG, _Ctx, allowed_tables, solve  # noqa: E402
from seating.verify import verify  # noqa: E402

LIMIT = float(__import__("os").environ.get("TUNE_LIMIT", 12))
SEEDS = [int(s) for s in __import__("os").environ.get("TUNE_SEEDS", "1,2").split(",")]

problem, _ = apply_rules(build_demo_problem())
problem = problem.normalized()
ctx = _Ctx(problem, {p.id: allowed_tables(problem, p) for p in problem.parties})


def run(label: str, fn) -> None:
    scores, rows = [], []
    for seed in SEEDS:
        t = time.time()
        r = fn(seed)
        wall = time.time() - t
        rep = verify(problem, r.assignments)
        m = rep["metrics"]
        s = ctx.total(r.assignments)
        scores.append(s)
        rows.append(f"seed {seed}: score {s:>8.0f} {wall:4.1f}s ok={rep['ok']} comfort {m['comfort_score']} "
                    f"together {m['together_met']}/{m['together_pairs']} companion {m['companion_ok']}/{m['companion_households']} "
                    f"affinity {m['affinity_met']}/{m['affinity_pairs']} {getattr(r, 'stats', {}).get('lns_steps', '')}")
    print(f"{label:40s} mean score {statistics.mean(scores):>8.0f}", flush=True)
    for row in rows:
        print("    " + row, flush=True)


if __name__ == "__main__":
    args = sys.argv[1:] or ["{}"]
    for a in args:
        if a == "v1":
            import solver_v1  # scripts/solver_v1.py: the solver before warm start / pruning / LNS
            run(f"v1 (before) {LIMIT:.0f}s", lambda seed: solver_v1.solve(problem, time_limit=LIMIT, seed=seed))
            continue
        over = json.loads(a)
        cfg = replace(DEFAULT_CONFIG, **over)
        run(json.dumps(over) or "default", lambda seed, cfg=cfg: solve(problem, time_limit=LIMIT, seed=seed, config=cfg))
