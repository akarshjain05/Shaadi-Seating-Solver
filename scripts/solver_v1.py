"""The solver as it was before warm start + table pruning + LNS. Kept only as the baseline for scripts/tune.py.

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
  + affinity: graph-derived pair weights (rules R4, R6). Positive weights reward
             two households sharing a table, negative ones penalise it.
  + companions: a reward for each household that has at least one household it
             knows at its table (rules R7, R8). Hard companions are constraints.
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

from seating.models import Party, Problem, Table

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


class _Scorer:
    """The model's objective, evaluated directly on a plan, for the warm start."""

    HARD = 100_000

    def __init__(self, problem: Problem, allowed: dict[str, list[Table]]) -> None:
        pol = problem.policy
        self.pm = problem.party_map()
        self.allowed = {pid: [t.id for t in ts] for pid, ts in allowed.items()}
        tm = problem.table_map()
        self.comfort = {pid: {t.id: self.pm[pid].weight * round(t.comfort * COMFORT_SCALE) for t in ts} for pid, ts in allowed.items()}
        self.cap = {t.id: t.capacity for t in problem.venue.tables}
        self.pair_w: dict[str, dict[str, int]] = {pid: {} for pid in self.pm}
        self.comp: dict[str, tuple[set[str], int]] = {}
        self.waits_on: dict[str, set[str]] = {pid: set() for pid in self.pm}  # q -> parties whose companion set has q

        def add_w(a: str, b: str, w: int) -> None:
            self.pair_w[a][b] = self.pair_w[a].get(b, 0) + w
            self.pair_w[b][a] = self.pair_w[b].get(a, 0) + w

        for c in problem.constraints:
            pa = problem.resolve_party(c.a)
            pb = problem.resolve_party(c.b) if c.b else None
            if pa is None:
                continue
            if c.kind == "companion" and c.group:
                peers = {q for q in (problem.resolve_party(g) for g in c.group) if q and q != pa}
                w = self.HARD if c.hard else int(c.weight or pol.w_companion)
                old = self.comp.get(pa)
                self.comp[pa] = (peers | (old[0] if old else set()), max(w, old[1] if old else 0))
                for q in peers:
                    self.waits_on[q].add(pa)
            if pb is None or pb == pa:
                continue
            if c.kind == "separate":
                add_w(pa, pb, -self.HARD)
            elif c.kind == "together":
                add_w(pa, pb, self.HARD if c.hard else pol.w_together)
            elif c.kind == "affinity" and c.weight:
                add_w(pa, pb, int(c.weight))
        del tm

    def comp_ok(self, pid: str, plan: dict[str, str]) -> bool:
        peers, _ = self.comp[pid]
        t = plan.get(pid)
        return t is not None and any(plan.get(q) == t for q in peers)

    def local(self, pid: str, plan: dict[str, str]) -> float:
        """Every objective term that changes when `pid` moves."""
        t = plan.get(pid)
        if t is None:
            return 0.0
        v = float(self.comfort[pid][t])
        v += sum(w for q, w in self.pair_w[pid].items() if plan.get(q) == t)
        if pid in self.comp and self.comp_ok(pid, plan):
            v += self.comp[pid][1]
        v += sum(self.comp[q][1] for q in self.waits_on[pid] if self.comp_ok(q, plan))
        return v


def greedy_plan(problem: Problem, allowed: dict[str, list[Table]], budget: float = 3.0) -> dict[str, str]:
    """A quick plan used as a warm start for CP-SAT: greedy construction, then
    move / swap local search on the same objective the model maximises.
    Respects capacity and allowed tables; CP-SAT repairs anything else."""
    sc = _Scorer(problem, allowed)
    pm = sc.pm
    load = {t: 0 for t in sc.cap}
    plan: dict[str, str] = {}

    # Construction: most constrained first, then grow along the strongest pair edges.
    order = sorted(pm, key=lambda pid: (len(sc.allowed[pid]), -pm[pid].units))
    placed: set[str] = set()
    queue: list[str] = []
    tight = [pid for pid in order if len(sc.allowed[pid]) <= 3]  # pinned households first, so nobody takes their seat
    for root in tight + [pid for pid in order if pid not in tight]:
        queue.append(root)
        while queue:
            pid = queue.pop(0)
            if pid in placed:
                continue
            best, best_v = None, float("-inf")
            for t in sc.allowed[pid]:
                if load[t] + pm[pid].units > sc.cap[t]:
                    continue
                plan[pid] = t
                v = sc.local(pid, plan)
                if v > best_v:
                    best, best_v = t, v
            if best is None:
                plan.pop(pid, None)
                continue  # retried below, as its own root
            plan[pid] = best
            load[best] += pm[pid].units
            placed.add(pid)
            nxt = sorted((q for q, w in sc.pair_w[pid].items() if w > 0 and q not in placed and len(sc.allowed[q]) > 3),
                         key=lambda q: -sc.pair_w[pid][q])
            queue.extend(nxt)
    # Anyone left: first table with room, freeing a seat by moving a small household if needed.
    for pid in order:
        if pid in plan:
            continue
        for t in sorted(sc.allowed[pid], key=lambda t: load[t]):
            if load[t] + pm[pid].units <= sc.cap[t]:
                plan[pid] = t
                load[t] += pm[pid].units
                break

    # Local search: best single move, then pairwise swaps, until no gain or out of time.
    deadline = time.monotonic() + budget
    pids = [pid for pid in pm if pid in plan]
    improved = True
    while improved and time.monotonic() < deadline:
        improved = False
        for pid in pids:
            cur = plan[pid]
            base = sc.local(pid, plan)
            best, best_d = None, 1e-9
            for t in sc.allowed[pid]:
                if t == cur or load[t] + pm[pid].units > sc.cap[t]:
                    continue
                plan[pid] = t
                d = sc.local(pid, plan) - base
                if d > best_d:
                    best, best_d = t, d
            plan[pid] = cur
            if best is not None:
                plan[pid] = best
                load[cur] -= pm[pid].units
                load[best] += pm[pid].units
                improved = True
        for i, a in enumerate(pids):
            if time.monotonic() > deadline:
                break
            ta = plan[a]
            for b in pids[i + 1:]:
                tb = plan[b]
                if ta == tb or tb not in sc.comfort[a] or ta not in sc.comfort[b]:
                    continue
                du = pm[b].units - pm[a].units
                if load[ta] + du > sc.cap[ta] or load[tb] - du > sc.cap[tb]:
                    continue
                before = sc.local(a, plan) + sc.local(b, plan)  # a and b are at different tables
                plan[a], plan[b] = tb, ta
                after = sc.local(a, plan) + sc.local(b, plan)
                if after > before + 1e-9:
                    load[ta] += du
                    load[tb] -= du
                    ta = tb
                    improved = True
                else:
                    plan[a], plan[b] = ta, tb
    return plan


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

    # Knowledge-graph affinity (rules R4 / R6): aggregate per household pair.
    aff: dict[tuple[str, str], int] = {}
    for c in problem.constraints:
        if c.kind != "affinity" or not c.b or not c.weight:
            continue
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b)
        if pa is None or pb is None or pa == pb:
            continue
        k = (pa, pb) if pa <= pb else (pb, pa)
        aff[k] = aff.get(k, 0) + int(c.weight)
    n_aff = 0
    for (pa, pb), w in aff.items():
        if w == 0:
            continue
        for t in tables:
            va, vb = x.get((pa, t.id)), x.get((pb, t.id))
            if va is None or vb is None:
                continue
            z = model.NewBoolVar(f"a_{pa}_{pb}_{t.id}")
            if w > 0:
                model.AddImplication(z, va)
                model.AddImplication(z, vb)
            else:
                model.AddBoolOr([va.Not(), vb.Not(), z])  # both there => z = 1, so the penalty applies
            objective.append(w * z)
            n_aff += 1

    # Companions (rules R7 / R8): someone the household knows at its table.
    n_comp = 0
    for c in problem.constraints:
        if c.kind != "companion" or not c.group:
            continue
        pa = problem.resolve_party(c.a)
        if pa is None:
            continue
        peers = {problem.resolve_party(q) for q in c.group} - {None, pa}
        for t in allowed.get(pa, []):
            va = x[pa, t.id]
            there = [x[q, t.id] for q in peers if (q, t.id) in x]
            if c.hard:
                if there:
                    model.AddBoolOr(there).OnlyEnforceIf(va)
                else:
                    model.Add(va == 0)
            elif there:
                m = model.NewBoolVar(f"m_{pa}_{t.id}")
                model.AddImplication(m, va)
                model.AddBoolOr(there).OnlyEnforceIf(m)
                objective.append(int(c.weight or problem.policy.w_companion) * m)
                n_comp += 1
    pairs_soft += n_aff + n_comp

    # Stay-put reward for the minimal-disruption re-solve.
    if previous and move_penalty > 0:
        pm = problem.party_map()
        for pid, tid in previous.items():
            if pid in pm and (pid, tid) in x:
                objective.append(move_penalty * pm[pid].size * x[pid, tid])
                model.AddHint(x[pid, tid], 1)

    if not (previous and move_penalty > 0):  # a re-plan is hinted with the previous plan instead
        for pid, tid in greedy_plan(problem, allowed).items():
            if (pid, tid) in x:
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
