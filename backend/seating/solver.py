"""CP-SAT seating solver.

The model
---------
x[p, t]  = 1 if party p sits at table t. Only *allowed* (p, t) pairs get a
           variable: wheelchair parties only get accessible tables, elders only
           get draught-safe tables, pinned parties only get their table.

Hard constraints
  * every party sits at exactly one table
  * seat units at each table never exceed its capacity
  * "separate" pairs never share a table
  * hard "together" pairs always share a table
  * hard companions: someone the household knows is at its table

Objective (maximised)
  + comfort: sum over parties of (party weight) x (table comfort 0..100).
             Elders / wheelchair users / children weigh more, so they win the
             contested warm tables.
  + togetherness: a reward for every soft "sit together" pair that shares a table.
  + affinity: graph-derived pair weights (rules R4, R6). Positive weights reward
             two households sharing a table, negative ones penalise it.
  + companions: a reward for each household that has at least one household it
             knows at its table (rules R7, R8).
  + staying put (re-solve only): a reward of `move_penalty` per guest who stays at
             their previous table, i.e. a penalty for every guest we move.

How the time budget is spent (solve)
------------------------------------
1. Warm start: greedy construction + move/swap local search on the objective.
2. Main solve (optional, `main_share`): CP-SAT on every household, each
   restricted to its `candidates_k` most promising tables. Tuning showed that at
   12-30 s budgets the time is better spent on step 3, so it is off by default.
3. Large neighbourhood search (LNS): free the households at a handful of tables
   chosen from the guest graph (an unhappy household, its relatives' tables),
   re-solve just those exactly, keep the result if the whole plan improves.
   Freed households get every legal table among the freed ones, so LNS also
   repairs anything the pruning in step 2 cut off.

A re-plan (late RSVP or new rule) instead goes through `resolve_incremental`:
only the affected households and the tables around them are re-solved, the
rest of the hall stays fixed. It falls back to a full solve if that region
can't absorb the change.
"""
from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass, field
from typing import Optional

from ortools.sat.python import cp_model

from .models import Party, Problem, Table

COMFORT_SCALE = 100  # table comfort 0..1 -> integer 0..100 for the objective
HARD = 100_000  # stand-in weight for hard rules when scoring a plan outside CP-SAT


@dataclass
class SolverConfig:
    """Tuned on the 400-guest demo wedding with a 12 s budget on 2 vCPUs (see scripts/tune.py)."""

    workers: Optional[int] = None  # None: one per CPU core (oversubscribing cores slows CP-SAT down)
    candidates_k: int = 12  # tables per household in the main solve (0 = all legal tables)
    warm_share: float = 0.08  # most of the budget the greedy warm start may use
    main_share: float = 0.0  # share of the budget for a whole-hall CP-SAT solve before LNS. Tuned: 0 wins at 12 s
    # and 30 s; at these budgets LNS's small exact re-solves beat one big model. Kept for larger budgets / venues.
    lns_tables: int = 5  # tables freed per LNS step
    lns_step: float = 0.35  # seconds per LNS sub-solve
    small_problem: int = 40  # up to this many households, just solve the full model exactly
    region_tables: int = 4  # incremental re-plan: tables opened up around each affected household


DEFAULT_CONFIG = SolverConfig()


@dataclass
class SolveResult:
    status: str  # OPTIMAL | FEASIBLE | INFEASIBLE | UNKNOWN
    assignments: dict[str, str] = field(default_factory=dict)  # party id -> table id
    objective: Optional[float] = None
    best_bound: Optional[float] = None
    wall_time: float = 0.0
    n_vars: int = 0
    message: str = ""
    stats: dict = field(default_factory=dict)  # how the time was spent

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
            "stats": self.stats,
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


def _no_table_message(p: Party) -> str:
    needs = [
        s
        for s, on in (
            ("accessible", p.needs_accessible),
            ("draught-safe", p.draught_sensitive),
            ("a warm table", p.warm_required),
            (f"table {p.pinned_table}", bool(p.pinned_table)),
            (f"{p.units} seat units", True),
        )
        if on
    ]
    return f"No legal table for '{p.name}' (needs: " + ", ".join(needs) + ")"


# ---- the objective, as plain data ---------------------------------------------------------------
class _Ctx:
    """Everything the model and the plan scorer need, indexed by party id."""

    def __init__(self, problem: Problem, allowed: dict[str, list[Table]],
                 previous: Optional[dict[str, str]] = None, move_penalty: int = 0) -> None:
        pol = problem.policy
        self.problem = problem
        self.pm = problem.party_map()
        self.tm = problem.table_map()
        self.cap = {t.id: t.capacity for t in problem.venue.tables}
        self.allowed = {pid: [t.id for t in ts] for pid, ts in allowed.items()}
        self.move_penalty = max(0, int(move_penalty))
        self.comfort_coef: dict[str, dict[str, int]] = {}  # pure comfort (no stay-put)
        self.coef: dict[str, dict[str, int]] = {}  # per (party, table): comfort + stay-put
        prev = previous or {}
        for pid, ts in allowed.items():
            p = self.pm[pid]
            comfort = {t.id: p.weight * round(t.comfort * COMFORT_SCALE) for t in ts}
            self.comfort_coef[pid] = comfort
            self.coef[pid] = dict(comfort)
            if move_penalty > 0 and prev.get(pid) in self.coef[pid]:
                self.coef[pid][prev[pid]] += move_penalty * p.size
        self.soft: dict[str, dict[str, int]] = {pid: {} for pid in self.pm}
        self.sep: dict[str, set[str]] = {pid: set() for pid in self.pm}
        self.glue: dict[str, set[str]] = {pid: set() for pid in self.pm}
        self.comp: dict[str, tuple[set[str], int, bool]] = {}  # party -> (peers, weight, hard)
        self.waits_on: dict[str, set[str]] = {pid: set() for pid in self.pm}

        for c in problem.constraints:
            pa = problem.resolve_party(c.a)
            if pa is None:
                continue
            if c.kind == "companion" and c.group:
                peers = {q for q in (problem.resolve_party(g) for g in c.group) if q and q != pa}
                old = self.comp.get(pa, (set(), 0, False))
                w = int(c.weight or pol.w_companion)
                self.comp[pa] = (old[0] | peers, max(old[1], w), old[2] or c.hard)
                for q in peers:
                    self.waits_on[q].add(pa)
                continue
            pb = problem.resolve_party(c.b) if c.b else None
            if pb is None or pb == pa:
                continue
            if c.kind == "separate":
                self.sep[pa].add(pb)
                self.sep[pb].add(pa)
            elif c.kind == "together" and c.hard:
                self.glue[pa].add(pb)
                self.glue[pb].add(pa)
            elif c.kind == "together" or (c.kind == "affinity" and c.weight):
                w = pol.w_together if c.kind == "together" else int(c.weight or 0)
                self.soft[pa][pb] = self.soft[pa].get(pb, 0) + w
                self.soft[pb][pa] = self.soft[pb].get(pa, 0) + w

    # ---- scoring a whole plan (used by the warm start, LNS and the tuner) ----
    def comp_ok(self, pid: str, plan: dict[str, str]) -> bool:
        t = plan.get(pid)
        return t is not None and any(plan.get(q) == t for q in self.comp[pid][0])

    def local(self, pid: str, plan: dict[str, str]) -> float:
        """Every objective term that changes when `pid` moves (hard rules as big weights)."""
        t = plan.get(pid)
        if t is None or t not in self.coef[pid]:
            return -HARD
        v = float(self.coef[pid][t])
        for q, w in self.soft[pid].items():
            if plan.get(q) == t:
                v += w
        v -= HARD * sum(1 for q in self.sep[pid] if plan.get(q) == t)
        v -= HARD * sum(1 for q in self.glue[pid] if plan.get(q) != t)
        if pid in self.comp:
            ok = self.comp_ok(pid, plan)
            v += self.comp[pid][1] if ok else (-HARD if self.comp[pid][2] else 0)
        for q in self.waits_on[pid]:
            if self.comp_ok(q, plan):
                v += self.comp[q][1]
            elif self.comp[q][2]:
                v -= HARD
        return v

    def total(self, plan: dict[str, str]) -> float:
        """The objective CP-SAT maximises (constant-free), with hard-rule breaks as -HARD."""
        v = 0.0
        for pid in self.pm:
            t = plan.get(pid)
            if t is None or t not in self.coef[pid]:
                v -= HARD
                continue
            v += self.coef[pid][t]
            v += sum(w for q, w in self.soft[pid].items() if q > pid and plan.get(q) == t)
            v -= HARD * sum(1 for q in self.sep[pid] if q > pid and plan.get(q) == t)
            v -= HARD * sum(1 for q in self.glue[pid] if q > pid and plan.get(q) != t)
            if pid in self.comp:
                ok = self.comp_ok(pid, plan)
                v += self.comp[pid][1] if ok else (-HARD if self.comp[pid][2] else 0)
        return v

    def related(self, pid: str) -> list[str]:
        """Households this one has a positive pull towards, strongest first."""
        out = {q: w for q, w in self.soft[pid].items() if w > 0}
        for q in self.glue[pid]:
            out[q] = HARD
        if pid in self.comp:
            for q in self.comp[pid][0]:
                out[q] = out.get(q, 0) + self.comp[pid][1]
        return sorted(out, key=lambda q: -out[q])


# ---- warm start ---------------------------------------------------------------------------------
def greedy_plan(problem: Problem, allowed: dict[str, list[Table]], budget: float = 3.0,
                ctx: Optional[_Ctx] = None) -> dict[str, str]:
    """A quick plan used as a warm start for CP-SAT: greedy construction, then
    move / swap local search on the same objective the model maximises.
    Respects capacity and allowed tables; CP-SAT repairs anything else."""
    sc = ctx or _Ctx(problem, allowed)
    pm = sc.pm
    load = {t: 0 for t in sc.cap}
    plan: dict[str, str] = {}
    deadline = time.monotonic() + budget

    order = sorted(pm, key=lambda pid: (len(sc.allowed[pid]), -pm[pid].units))
    tight = [pid for pid in order if len(sc.allowed[pid]) <= 3]  # pinned households first
    placed: set[str] = set()
    for root in tight + [pid for pid in order if pid not in tight]:
        queue = [root]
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
                continue
            plan[pid] = best
            load[best] += pm[pid].units
            placed.add(pid)
            queue.extend(q for q in sc.related(pid) if q not in placed and len(sc.allowed[q]) > 3)
    for pid in order:  # anyone left: any table with room, else make room by moving one household
        if pid in plan:
            continue
        units = pm[pid].units
        spot = next((t for t in sorted(sc.allowed[pid], key=lambda t: load[t]) if load[t] + units <= sc.cap[t]), None)
        if spot is None:
            spot = _make_room(sc, plan, load, pid)
        if spot is not None:
            plan[pid] = spot
            load[spot] += units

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
                if ta == tb or tb not in sc.coef[a] or ta not in sc.coef[b]:
                    continue
                du = pm[b].units - pm[a].units
                if load[ta] + du > sc.cap[ta] or load[tb] - du > sc.cap[tb]:
                    continue
                before = sc.local(a, plan) + sc.local(b, plan)
                plan[a], plan[b] = tb, ta
                if sc.local(a, plan) + sc.local(b, plan) > before + 1e-9:
                    load[ta] += du
                    load[tb] -= du
                    ta = tb
                    improved = True
                else:
                    plan[a], plan[b] = ta, tb
    return plan


def _make_room(sc: _Ctx, plan: dict[str, str], load: dict[str, int], pid: str) -> Optional[str]:
    """Ejection: find a legal table for `pid` where moving one (or two) households
    elsewhere frees enough seats. Returns the table, with `plan` / `load` updated."""
    pm = sc.pm
    need = pm[pid].units
    for depth in (1, 2):
        for t in sorted(sc.allowed[pid], key=lambda t: load[t]):
            deficit = load[t] + need - sc.cap[t]
            here = sorted((q for q, qt in plan.items() if qt == t and len(sc.allowed[q]) > 1 and q not in sc.glue[pid]),
                          key=lambda q: pm[q].units)
            combos = [[q] for q in here] if depth == 1 else [[a, b] for i, a in enumerate(here) for b in here[i + 1:]]
            for movers in combos:
                if sum(pm[q].units for q in movers) < deficit:
                    continue
                moved: list[tuple[str, str]] = []
                for q in movers:
                    dest = next((u for u in sc.allowed[q] if u != t and load[u] + pm[q].units <= sc.cap[u]
                                 and not any(plan.get(r) == u for r in sc.sep[q])), None)
                    if dest is None:
                        break
                    moved.append((q, dest))
                    load[dest] += pm[q].units
                if len(moved) == len(movers):
                    for q, dest in moved:
                        plan[q] = dest
                        load[t] -= pm[q].units
                    return t
                for q, dest in moved:  # undo a partial attempt
                    load[dest] -= pm[q].units
    return None


# ---- one CP-SAT model over the free households, around the fixed ones ---------------------------
@dataclass
class _Sub:
    status: str
    plan: dict[str, str]
    objective: Optional[float] = None
    bound: Optional[float] = None
    n_vars: int = 0


def _submodel(ctx: _Ctx, free: list[str], fixed: dict[str, str], cand: dict[str, list[str]],
              hint: dict[str, str], time_limit: float, workers: int, seed: int, gap: float) -> _Sub:
    model = cp_model.CpModel()
    free_set = set(free)
    fixed_load: dict[str, int] = {t: 0 for t in ctx.cap}
    at_table: dict[str, list[str]] = {t: [] for t in ctx.cap}
    for q, t in fixed.items():
        fixed_load[t] += ctx.pm[q].units
        at_table[t].append(q)

    x: dict[tuple[str, str], cp_model.IntVar] = {}
    tables_of: dict[str, list[str]] = {}
    for p in free:
        ts = []
        forced = {fixed[q] for q in ctx.glue[p] if q in fixed}
        for t in cand[p]:
            if any(fixed.get(q) == t for q in ctx.sep[p]):
                continue
            if forced and t not in forced:
                continue
            if ctx.pm[p].units > ctx.cap[t] - fixed_load[t]:
                continue
            ts.append(t)
        if not ts:
            return _Sub("INFEASIBLE", {})
        tables_of[p] = ts
        for t in ts:
            x[p, t] = model.NewBoolVar(f"x_{p}_{t}")
        model.AddExactlyOne(x[p, t] for t in ts)

    by_table: dict[str, list[str]] = {t: [] for t in ctx.cap}
    for p in free:
        for t in tables_of[p]:
            by_table[t].append(p)
    for t, ps in by_table.items():
        if ps:
            model.Add(sum(ctx.pm[p].units * x[p, t] for p in ps) <= ctx.cap[t] - fixed_load[t])

    obj: list = []
    n_aux = 0
    for p in free:
        comp = ctx.comp.get(p)
        for t in tables_of[p]:
            c = ctx.coef[p][t] + sum(ctx.soft[p].get(q, 0) for q in at_table[t])
            if comp and not comp[2] and any(q in comp[0] for q in at_table[t]):
                c += comp[1]  # a fixed household p knows is already there
            if c:
                obj.append(c * x[p, t])

    # Pairs among free households.
    done: set[tuple[str, str]] = set()
    for p in free:
        for q in ctx.soft[p].keys() | ctx.sep[p] | ctx.glue[p]:
            if q not in free_set or (q, p) in done:
                continue
            done.add((p, q))
            w = ctx.soft[p].get(q, 0)
            common = set(tables_of[p]) & set(tables_of[q])
            if q in ctx.sep[p]:
                for t in common:
                    model.Add(x[p, t] + x[q, t] <= 1)
            if q in ctx.glue[p]:
                for t in set(tables_of[p]) | set(tables_of[q]):
                    a, b = x.get((p, t)), x.get((q, t))
                    if a is not None and b is not None:
                        model.Add(a == b)
                    elif a is not None:
                        model.Add(a == 0)
                    elif b is not None:
                        model.Add(b == 0)
            if w and q not in ctx.sep[p] and q not in ctx.glue[p]:
                for t in common:
                    z = model.NewBoolVar("")
                    if w > 0:
                        model.AddImplication(z, x[p, t])
                        model.AddImplication(z, x[q, t])
                    else:
                        model.AddBoolOr([x[p, t].Not(), x[q, t].Not(), z])
                    obj.append(w * z)
                    n_aux += 1

    # Companions of free households (not already met by a fixed household at that table).
    for p in free:
        comp = ctx.comp.get(p)
        if not comp:
            continue
        peers, w, hard = comp
        for t in tables_of[p]:
            if any(q in peers for q in at_table[t]):
                continue
            there = [x[q, t] for q in peers if (q, t) in x]
            if hard:
                if there:
                    model.AddBoolOr(there).OnlyEnforceIf(x[p, t])
                else:
                    model.Add(x[p, t] == 0)
            elif there:
                m = model.NewBoolVar("")
                model.AddImplication(m, x[p, t])
                model.AddBoolOr(there).OnlyEnforceIf(m)
                obj.append(w * m)
                n_aux += 1
    # Companions of fixed households that only a free household could satisfy.
    for q, t in fixed.items():
        comp = ctx.comp.get(q)
        if not comp or any(fixed.get(r) == t for r in comp[0]):
            continue
        there = [x[p, t] for p in comp[0] if (p, t) in x]
        if comp[2]:
            if not there:
                return _Sub("INFEASIBLE", {})
            model.AddBoolOr(there)
        elif there:
            m = model.NewBoolVar("")
            model.AddBoolOr(there).OnlyEnforceIf(m)
            obj.append(comp[1] * m)
            n_aux += 1

    for p in free:
        t = hint.get(p)
        if t is not None and (p, t) in x:
            model.AddHint(x[p, t], 1)
    model.Maximize(sum(obj))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.05, float(time_limit))
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = seed
    solver.parameters.relative_gap_limit = gap
    status = solver.Solve(model)
    name = solver.StatusName(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return _Sub(name, {}, n_vars=len(x) + n_aux)
    plan = {p: t for p in free for t in tables_of[p] if solver.Value(x[p, t])}
    return _Sub(name, plan, solver.ObjectiveValue(), solver.BestObjectiveBound(), len(x) + n_aux)


# ---- candidate tables (#1) and LNS neighbourhoods (#3) ------------------------------------------
def _candidates(ctx: _Ctx, hint: dict[str, str], k: int) -> dict[str, list[str]]:
    """Each household's k most promising legal tables: best comfort, its warm-start
    table, and the warm-start tables of the households it is pulled towards."""
    out: dict[str, list[str]] = {}
    for p, ts in ctx.allowed.items():
        if k <= 0 or len(ts) <= k:
            out[p] = list(ts)
            continue
        legal = set(ts)
        pick: list[str] = []
        for t in [hint.get(p)] + [hint.get(q) for q in ctx.related(p)[:k]]:
            if t in legal and t not in pick:
                pick.append(t)
        pick = pick[: max(1, k // 2)]
        for t in sorted(ts, key=lambda t: -ctx.coef[p][t]):
            if len(pick) >= k:
                break
            if t not in pick:
                pick.append(t)
        out[p] = pick
    return out


def _neighbourhood(ctx: _Ctx, plan: dict[str, str], n_tables: int, rng: random.Random) -> list[str]:
    """Tables to re-solve together. Usually seeded by an unhappy household (an
    unmet pull, a penalty it pays) plus its relatives' tables; sometimes random,
    so the search doesn't circle the same few tables."""
    tables: list[str] = []
    if rng.random() < 0.75:
        unhappy = []
        for p, t in plan.items():
            missed = sum(w for q, w in ctx.soft[p].items() if w > 0 and plan.get(q) != t)
            paid = sum(-w for q, w in ctx.soft[p].items() if w < 0 and plan.get(q) == t)
            if p in ctx.comp and not ctx.comp_ok(p, plan):
                missed += ctx.comp[p][1]
            if missed + paid > 0:
                unhappy.append((missed + paid, p))
        if unhappy:
            total = sum(s for s, _ in unhappy)
            r = rng.random() * total
            for s, p in unhappy:
                r -= s
                if r <= 0:
                    break
            tables.append(plan[p])
            for q in ctx.related(p):
                t = plan.get(q)
                if t and t not in tables:
                    tables.append(t)
                if len(tables) >= n_tables:
                    break
    used = sorted({t for t in plan.values()})
    while len(tables) < n_tables and len(tables) < len(used):
        t = rng.choice(used)
        if t not in tables:
            tables.append(t)
    return tables[:n_tables]


def _lns(ctx: _Ctx, plan: dict[str, str], deadline: float, cfg: SolverConfig, workers: int, seed: int) -> tuple[dict[str, str], int, int]:
    rng = random.Random(seed)
    best = ctx.total(plan)
    steps = accepted = 0
    while time.monotonic() + 0.05 < deadline:
        tables = _neighbourhood(ctx, plan, cfg.lns_tables, rng)
        # Empty tables can be used too: add a few so households can spread out.
        empty = [t for t in ctx.cap if t not in set(plan.values())]
        tables += rng.sample(empty, min(2, len(empty)))
        tset = set(tables)
        free = [p for p, t in plan.items() if t in tset]
        if not free:
            continue
        fixed = {p: t for p, t in plan.items() if t not in tset}
        cand = {p: [t for t in ctx.allowed[p] if t in tset] for p in free}
        sub = _submodel(ctx, free, fixed, cand, plan, min(cfg.lns_step, deadline - time.monotonic()), workers, rng.randrange(1 << 30), 0.0)
        steps += 1
        if sub.status in ("OPTIMAL", "FEASIBLE"):
            trial = {**fixed, **sub.plan}
            v = ctx.total(trial)
            if v > best + 1e-6:
                plan, best = trial, v
                accepted += 1
    return plan, steps, accepted


# ---- public entry points ------------------------------------------------------------------------
def _workers(workers: Optional[int], cfg: SolverConfig) -> int:
    return int(workers or cfg.workers or max(1, min(8, os.cpu_count() or 2)))


def _prepare(problem: Problem) -> tuple[Optional[SolveResult], dict[str, list[Table]]]:
    allowed: dict[str, list[Table]] = {}
    for p in problem.parties:
        allowed[p.id] = allowed_tables(problem, p)
        if not allowed[p.id]:
            return SolveResult(status="INFEASIBLE", message=_no_table_message(p)), allowed
    return None, allowed


def solve(
    problem: Problem,
    *,
    previous: Optional[dict[str, str]] = None,
    move_penalty: int = 0,
    time_limit: float = 15.0,
    workers: Optional[int] = None,
    seed: int = 1,
    gap: float = 0.005,
    config: Optional[SolverConfig] = None,
) -> SolveResult:
    """Solve the seating problem. `problem` should already be normalized().
    With `previous` and a `move_penalty`, this is a minimal-disruption re-plan."""
    if previous and move_penalty > 0:
        return resolve_incremental(problem, previous, move_penalty=move_penalty, time_limit=time_limit,
                                   workers=workers, seed=seed, config=config)
    started = time.monotonic()
    cfg = config or DEFAULT_CONFIG
    deadline = started + float(time_limit)
    early, allowed = _prepare(problem)
    if early:
        early.wall_time = time.monotonic() - started
        return early
    ctx = _Ctx(problem, allowed)
    nw = _workers(workers, cfg)
    pids = [p.id for p in problem.parties]
    stats: dict = {"workers": nw}

    if len(pids) <= cfg.small_problem:  # small: the exact model is cheap, use it all
        sub = _submodel(ctx, pids, {}, ctx.allowed, {}, time_limit, nw, seed, gap)
        return _result(sub, ctx, started, stats | {"mode": "exact"}, pruned=False)

    t0 = time.monotonic()
    hint = greedy_plan(problem, allowed, budget=cfg.warm_share * time_limit, ctx=ctx)
    stats["warm_start_s"] = round(time.monotonic() - t0, 2)
    broken = _hard_breaks(ctx, hint)
    if broken:  # complete the warm start locally, the same way a late RSVP is absorbed
        fixed_hint = _repair(ctx, hint, broken, cfg, min(2.0, 0.15 * time_limit), deadline, nw, seed, {})
        stats["warm_start_repaired"] = sorted(broken)
        if fixed_hint is not None:
            hint = fixed_hint
    stats["warm_start_score"] = ctx.total(hint)

    cand = _candidates(ctx, hint, cfg.candidates_k)
    pruned = cand != ctx.allowed
    main_time = cfg.main_share * time_limit - (time.monotonic() - started)
    if cfg.main_share > 0:
        sub = _submodel(ctx, pids, {}, cand, hint, max(0.5, main_time), nw, seed, gap)
    else:  # straight from the warm start to LNS
        sub = _Sub("UNKNOWN", {})
    hint_ok = len(hint) == len(pids) and not _hard_breaks(ctx, hint)
    if not sub.plan and pruned and not hint_ok:  # the pruning was too tight (only if the warm start is incomplete)
        cand = _candidates(ctx, hint, 3 * cfg.candidates_k)
        pruned = cand != ctx.allowed
        sub = _submodel(ctx, pids, {}, cand, hint, max(0.5, cfg.main_share * (deadline - time.monotonic())), nw, seed, gap)
        stats["pruning_fallback"] = True
    if not sub.plan and hint_ok:
        sub = _Sub("FEASIBLE", hint, ctx.total(hint))  # the warm start is a valid plan: improve it with LNS
        stats["main_fallback"] = "warm_start"
    if not sub.plan and deadline - time.monotonic() > 0.5:  # last resort: the full model, all remaining time
        pruned = False
        sub = _submodel(ctx, pids, {}, ctx.allowed, hint, deadline - time.monotonic(), nw, seed, gap)
        stats["main_fallback"] = "full_model"
    if not sub.plan:
        return _result(sub, ctx, started, stats, pruned)
    stats["main_score"] = ctx.total(sub.plan)
    stats["main_status"] = sub.status

    if not (sub.status == "OPTIMAL" and not pruned):
        plan, steps, acc = _lns(ctx, sub.plan, deadline, cfg, nw, seed)
        stats |= {"lns_steps": steps, "lns_accepted": acc}
        sub = _Sub("FEASIBLE", plan, ctx.total(plan), sub.bound if not pruned else None, sub.n_vars)
    return _result(sub, ctx, started, stats, pruned)


def resolve_incremental(
    problem: Problem,
    previous: dict[str, str],
    *,
    move_penalty: int = 500,
    time_limit: float = 12.0,
    workers: Optional[int] = None,
    seed: int = 1,
    config: Optional[SolverConfig] = None,
) -> SolveResult:
    """Re-plan after a late RSVP, a dropout or a new rule (#5).

    Finds the households the change touches: new ones, ones whose table is no
    longer legal, ones in a broken hard rule, and the people named in the
    planner's own rules that the old plan doesn't meet. Opens up the tables
    around them, re-solves only those households, and keeps everyone else
    where they were. Widens the region once, then falls back to a full
    minimal-move solve if the change can't be absorbed locally.
    """
    started = time.monotonic()
    cfg = config or DEFAULT_CONFIG
    deadline = started + float(time_limit)
    early, allowed = _prepare(problem)
    if early:
        early.wall_time = time.monotonic() - started
        return early
    ctx = _Ctx(problem, allowed, previous, move_penalty)
    nw = _workers(workers, cfg)
    plan = {p: t for p, t in previous.items() if p in ctx.pm and t in ctx.coef[p]}

    affected = {p for p in ctx.pm if p not in plan}
    for p, t in plan.items():
        if any(plan.get(q) == t for q in ctx.sep[p]) or any(plan.get(q) != t for q in ctx.glue[p]):
            affected.add(p)
        if p in ctx.comp and ctx.comp[p][2] and not ctx.comp_ok(p, plan):
            affected.add(p)
    load = _loads(ctx, plan)
    for t, used in load.items():  # an over-full table (a household grew): everyone there
        if used > ctx.cap[t]:
            affected.update(p for p, pt in plan.items() if pt == t)
    for c in problem.constraints:
        if c.source in ("user", "nl"):
            pa = problem.resolve_party(c.a)
            pb = problem.resolve_party(c.b) if c.b else None
            met = True
            if c.kind == "together" and pa and pb:
                met = plan.get(pa) is not None and plan.get(pa) == plan.get(pb)
            elif c.kind == "warm" and pa and plan.get(pa):
                met = ctx.tm[plan[pa]].warmth >= problem.policy.warm_min
            elif c.kind == "pin" and pa:
                met = plan.get(pa) == c.table
            if not met:
                affected.update(x for x in (pa, pb) if x)
    stats: dict = {"mode": "incremental", "affected": sorted(affected), "workers": nw}
    if not affected:
        sub = _Sub("OPTIMAL", plan, ctx.total(plan))
        return _result(sub, ctx, started, stats | {"region_tables": 0}, pruned=False)

    repaired = _repair(ctx, plan, affected, cfg, max(1.0, 0.25 * time_limit), deadline, nw, seed, stats)
    if repaired is not None:
        return _result(_Sub("FEASIBLE", repaired, ctx.total(repaired)), ctx, started, stats, pruned=True)

    # Couldn't absorb it locally: full minimal-move solve with what's left of the budget.
    stats["fallback"] = "full"
    sub = _submodel(ctx, list(ctx.pm), {}, ctx.allowed, plan, max(1.0, deadline - time.monotonic()), nw, seed, 0.005)
    return _result(sub, ctx, started, stats, pruned=False)


def _loads(ctx: _Ctx, plan: dict[str, str]) -> dict[str, int]:
    load = {t: 0 for t in ctx.cap}
    for p, t in plan.items():
        load[t] += ctx.pm[p].units
    return load


def _comfort_bounds(ctx: _Ctx, plan: dict[str, str]) -> dict[str, float]:
    """Achieved comfort objective vs. a provably valid relaxed upper bound.

    Takes the tighter of:
      1. Every household getting its own best allowed table (ignores capacity).
      2. Rearrangement inequality bound over all seat units and table seats
         (ignores per-party restrictions, respects exact table capacities).
    """
    achieved = sum(ctx.comfort_coef[p][t] for p, t in plan.items() if t in ctx.comfort_coef.get(p, {}))
    per_party = sum(max(cs.values()) for cs in ctx.comfort_coef.values() if cs)
    unit_weights = sorted(
        (p.weight / max(1, p.units) for p in ctx.pm.values() for _ in range(max(1, p.units))),
        reverse=True,
    )
    seat_comforts = sorted(
        (round(t.comfort * COMFORT_SCALE) for t in ctx.tm.values() for _ in range(t.capacity)),
        reverse=True,
    )
    global_cap = sum(w * c for w, c in zip(unit_weights, seat_comforts))
    upper = float(min(per_party, global_cap))
    gap_pct = 0.0 if upper <= 0 else max(0.0, 100.0 * (upper - achieved) / upper)
    return {
        "comfort_objective": float(achieved),
        "comfort_upper_bound": round(upper, 1),
        "comfort_gap_pct": round(gap_pct, 2),
    }


def _repair(ctx: _Ctx, plan: dict[str, str], affected: set[str], cfg: SolverConfig, budget: float,
            deadline: float, nw: int, seed: int, stats: dict) -> Optional[dict[str, str]]:
    """Re-solve only the `affected` households plus everyone at the tables they
    could best use; the rest of `plan` stays fixed. Displaced households may also
    move to the tables with the most spare seats. Widens once before giving up;
    on minimal-move re-plans, if the narrow region still moves existing guests,
    it checks the wider region too and keeps the better plan."""
    orig_plan = dict(plan)
    plan = {p: t for p, t in plan.items() if p not in affected}
    load = _loads(ctx, plan)
    best_plan: Optional[dict[str, str]] = None
    best_score = float("-inf")
    best_meta: dict = {}
    seat_bonus = max(50, ctx.move_penalty)
    for width in (cfg.region_tables, cfg.region_tables * 3):
        region: list[str] = []
        for p in sorted(affected):
            here = [t for t in ctx.allowed[p] if t not in region]

            def gain(t: str, p: str = p) -> float:  # comfort, people it knows, and open seats (avoiding moves)
                g = ctx.coef[p][t] + sum(ctx.soft[p].get(q, 0) for q, qt in plan.items() if qt == t)
                free_seats = max(0, ctx.cap[t] - load[t])
                fit_bonus = seat_bonus * min(ctx.pm[p].units, free_seats) + 10 * free_seats
                return g + fit_bonus

            here.sort(key=lambda t: -gain(t))
            region += here[:width]
            region += [plan[q] for q in ctx.glue[p] if q in plan and plan[q] not in region]
        rset = set(region)
        free = sorted(affected | {p for p, t in plan.items() if t in rset})
        fixed = {p: t for p, t in plan.items() if p not in set(free)}
        spare = sorted((t for t in ctx.cap if t not in rset and load[t] < ctx.cap[t]), key=lambda t: load[t] - ctx.cap[t])
        open_tables = rset | set(spare[: 2 * width])
        cand = {p: [t for t in ctx.allowed[p] if t in open_tables] or ctx.allowed[p] for p in free}
        left = deadline - time.monotonic()
        if left < 0.1:
            break
        sub = _submodel(ctx, free, fixed, cand, plan, min(budget, left), nw, seed, 0.0)
        if sub.plan:
            candidate = {**fixed, **sub.plan}
            score = ctx.total(candidate)
            meta = {"region_tables": len(rset), "spare_tables": len(open_tables - rset), "freed_households": len(free)}
            if score > best_score + 1e-6:
                best_plan, best_score, best_meta = candidate, score, meta
            if ctx.move_penalty <= 0:
                break
            moved_existing = sum(1 for p, t in orig_plan.items() if p in candidate and candidate[p] != t)
            if moved_existing == 0:
                break
    if best_plan is not None:
        stats |= best_meta
    return best_plan


def _hard_breaks(ctx: _Ctx, plan: dict[str, str]) -> set[str]:
    """Households that are unseated, over capacity or in a broken hard rule under `plan`."""
    bad = {p for p in ctx.pm if p not in plan or plan[p] not in ctx.coef[p]}
    load = _loads(ctx, {p: t for p, t in plan.items() if p not in bad})
    for p, t in plan.items():
        if p in bad:
            continue
        if any(plan.get(q) == t for q in ctx.sep[p]) or any(plan.get(q) != t for q in ctx.glue[p]):
            bad.add(p)
        elif p in ctx.comp and ctx.comp[p][2] and not ctx.comp_ok(p, plan):
            bad.add(p)
        elif load[t] > ctx.cap[t]:
            bad.add(p)
    return bad


def _result(sub: _Sub, ctx: _Ctx, started: float, stats: dict, pruned: bool) -> SolveResult:
    wall = time.monotonic() - started
    if not sub.plan:
        msg = {
            "INFEASIBLE": "The hard constraints cannot all be met (see validation hints).",
            "UNKNOWN": "No plan found in the time limit; try a longer time limit.",
        }.get(sub.status, sub.status)
        return SolveResult(status=sub.status, wall_time=wall, n_vars=sub.n_vars, message=msg, stats=stats)
    status = sub.status if (sub.status == "OPTIMAL" and not pruned) else "FEASIBLE"
    stats |= _comfort_bounds(ctx, sub.plan)
    return SolveResult(status=status, assignments=dict(sorted(sub.plan.items())), objective=ctx.total(sub.plan),
                       best_bound=sub.bound, wall_time=wall, n_vars=sub.n_vars, stats=stats)
