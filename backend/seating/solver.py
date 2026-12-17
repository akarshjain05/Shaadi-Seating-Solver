"""CP-SAT seating solver.

The model
---------
x[p, t]  = 1 if party p sits at table t. Only *allowed* (p, t) pairs get a
           variable: wheelchair parties only get accessible tables, elders only
           get draught-safe tables, pinned parties only get their table. That
           pruning removes most of the 5,000+ possible pairs before search.

Hard constraints
  * every party sits at exactly one table
  * seat units at each table never exceed its capacity
  * "separate" pairs never share a table
  * hard "together" pairs always share a table

Objective (maximised)
  + comfort: sum over parties of (party weight) x (table comfort 0..100).
             Elders / wheelchair users / children weigh more, so they win the
             contested warm tables.
  + togetherness: a reward for every soft "sit together" pair that shares a table.
  + staying put (re-solve only): a reward of `move_penalty` per guest who stays at
             their previous table, i.e. a penalty for every guest we move.

That last term is what makes a late RSVP cheap: instead of re-seating 400 people,
the solver moves only the guests whose move pays for itself.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Optional

from ortools.sat.python import cp_model

from .models import Party, Problem, Table

COMFORT_SCALE = 100  # table comfort 0..1 -> integer 0..100 for the objective


@dataclass
class SolveResult:
    status: str  # OPTIMAL | FEASIBLE | INFEASIBLE | UNKNOWN
    assignments: dict[str, str] = field(default_factory=dict)  # party id -> table id
    objective: Optional[float] = None
    best_bound: Optional[float] = None
    wall_time: float = 0.0
    n_vars: int = 0
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("OPTIMAL", "FEASIBLE")

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "assignments": self.assignments,
            "objective": self.objective,
            "best_bound": self.best_bound,
            "wall_time": round(self.wall_time, 3),
            "n_vars": self.n_vars,
            "message": self.message,
        }


def allowed_tables(problem: Problem, party: Party) -> list[Table]:
    """Tables this party may legally sit at (hard, per-party rules)."""
    limit = problem.policy.draught_limit
    out: list[Table] = []
    for t in problem.venue.tables:
        if party.units > t.capacity:
            continue
        if party.needs_accessible and not t.accessible:
            continue
        if party.draught_sensitive and t.draught > limit:
            continue
        if party.warm_required and t.warmth < problem.policy.warm_min:
            continue
        if party.pinned_table and t.id != party.pinned_table:
            continue
        out.append(t)
    return out


def solve(
    problem: Problem,
    *,
    previous: Optional[dict[str, str]] = None,
    move_penalty: int = 0,
    time_limit: float = 15.0,
    workers: Optional[int] = None,
    seed: int = 1,
    gap: float = 0.005,
) -> SolveResult:
    """Solve the seating problem. `problem` should already be normalized()."""
    started = time.monotonic()
    model = cp_model.CpModel()
    tables = problem.venue.tables
    tmap = {t.id: t for t in tables}
    parties = problem.parties

    x: dict[tuple[str, str], cp_model.IntVar] = {}
    allowed: dict[str, list[Table]] = {}
    for p in parties:
        allowed[p.id] = allowed_tables(problem, p)
        if not allowed[p.id]:
            return SolveResult(
                status="INFEASIBLE",
                wall_time=time.monotonic() - started,
                message=f"No legal table for '{p.name}' (needs: "
                + ", ".join(
                    s
                    for s, on in (
                        ("accessible", p.needs_accessible),
                        ("draught-safe", p.draught_sensitive),
                        ("a warm table", p.warm_required),
                        (f"table {p.pinned_table}", bool(p.pinned_table)),
                        (f"{p.units} seat units", True),
                    )
                    if on
                )
                + ")",
            )
        for t in allowed[p.id]:
            x[p.id, t.id] = model.NewBoolVar(f"x_{p.id}_{t.id}")

    # Each party at exactly one table.
    for p in parties:
        model.AddExactlyOne(x[p.id, t.id] for t in allowed[p.id])

    # Capacity in seat units.
    by_table: dict[str, list[Party]] = {t.id: [] for t in tables}
    for p in parties:
        for t in allowed[p.id]:
            by_table[t.id].append(p)
    for t in tables:
        if by_table[t.id]:
            model.Add(sum(p.units * x[p.id, t.id] for p in by_table[t.id]) <= t.capacity)

    objective: list = []

    # Comfort: heavier parties compete harder for comfortable tables.
    for p in parties:
        w = p.weight
        for t in allowed[p.id]:
            objective.append(w * round(t.comfort * COMFORT_SCALE) * x[p.id, t.id])

    # Separate / together constraints (party-level).
    pairs_soft = 0
    for c in problem.constraints:
        if c.kind not in ("separate", "together") or not c.b:
            continue
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b)
        if pa is None or pb is None or pa == pb:
            continue
        if c.kind == "separate":
            for t in tables:
                va, vb = x.get((pa, t.id)), x.get((pb, t.id))
                if va is not None and vb is not None:
                    model.Add(va + vb <= 1)
        elif c.hard:
            for t in tables:
                va, vb = x.get((pa, t.id)), x.get((pb, t.id))
                if va is not None and vb is not None:
                    model.Add(va == vb)
                elif va is not None:
                    model.Add(va == 0)
                elif vb is not None:
                    model.Add(vb == 0)
        else:
            for t in tables:
                va, vb = x.get((pa, t.id)), x.get((pb, t.id))
                if va is None or vb is None:
                    continue
                s = model.NewBoolVar(f"s_{pa}_{pb}_{t.id}")
                model.AddImplication(s, va)
                model.AddImplication(s, vb)
                objective.append(problem.policy.w_together * s)
                pairs_soft += 1

    # Stay-put reward for the minimal-disruption re-solve.
    if previous and move_penalty > 0:
        pm = problem.party_map()
        for pid, tid in previous.items():
            if pid in pm and (pid, tid) in x:
                objective.append(move_penalty * pm[pid].size * x[pid, tid])
                model.AddHint(x[pid, tid], 1)

    model.Maximize(sum(objective))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit)
    solver.parameters.num_workers = int(workers or min(8, max(4, os.cpu_count() or 4)))
    solver.parameters.random_seed = seed
    solver.parameters.relative_gap_limit = gap
    status = solver.Solve(model)
    wall = time.monotonic() - started
    name = solver.StatusName(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        msg = {
            "INFEASIBLE": "The hard constraints cannot all be met (see validation hints).",
            "UNKNOWN": f"No plan found within {time_limit:.0f}s; try a longer time limit.",
        }.get(name, name)
        return SolveResult(status=name, wall_time=wall, n_vars=len(x) + pairs_soft, message=msg)

    assignments: dict[str, str] = {}
    for p in parties:
        for t in allowed[p.id]:
            if solver.Value(x[p.id, t.id]):
                assignments[p.id] = t.id
                break
    del tmap
    return SolveResult(
        status=name,
        assignments=assignments,
        objective=solver.ObjectiveValue(),
        best_bound=solver.BestObjectiveBound(),
        wall_time=wall,
        n_vars=len(x) + pairs_soft,
    )
