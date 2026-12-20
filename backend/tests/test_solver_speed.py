"""Warm start, table pruning, LNS and the incremental re-plan."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
from helpers import mini_problem

from seating.demo import build_demo_problem, demo_late_party, demo_late_relations
from seating.models import Constraint, Guest, Party
from seating.rules import apply_rules
from seating.solver import (DEFAULT_CONFIG, HARD, _candidates, _comfort_bounds, _Ctx, allowed_tables, greedy_plan,
                            resolve_incremental, solve)
from seating.verify import verify


def _moved(prev, new, pm):
    return sum(pm[pid].size for pid, t in new.items() if pid in prev and prev[pid] != t)


@pytest.fixture(scope="module")
def demo():
    p, _ = apply_rules(build_demo_problem())
    return p.normalized()


@pytest.fixture(scope="module")
def demo_plan(demo):
    r = solve(demo, time_limit=4)
    assert r.ok and verify(demo, r.assignments)["ok"]
    return r


def test_warm_start_seats_everyone_legally_in_well_under_a_second(demo):
    allowed = {p.id: allowed_tables(demo, p) for p in demo.parties}
    t = time.monotonic()
    plan = greedy_plan(demo, allowed, budget=0.8)
    assert time.monotonic() - t < 2.0
    assert len(plan) == len(demo.parties)
    assert verify(demo, plan)["ok"]


def test_candidates_keep_the_warm_start_table(demo):
    allowed = {p.id: allowed_tables(demo, p) for p in demo.parties}
    ctx = _Ctx(demo, allowed)
    hint = greedy_plan(demo, allowed, budget=0.5, ctx=ctx)
    cand = _candidates(ctx, hint, 6)
    for pid, ts in cand.items():
        assert hint[pid] in ts and len(ts) <= max(6, len(ctx.allowed[pid]) if len(ctx.allowed[pid]) <= 6 else 6)


@pytest.mark.slow
def test_full_solve_uses_lns_and_meets_every_hard_rule(demo, demo_plan):
    st = demo_plan.stats
    assert st["lns_steps"] > 0 and st["lns_accepted"] > 0
    assert st["main_score"] >= st["warm_start_score"] - 1e-6
    assert demo_plan.wall_time < 4.5
    m = verify(demo, demo_plan.assignments)["metrics"]
    assert m["draught_sensitive_ok"] == m["draught_sensitive_parties"]
    assert m["wheelchair_ok"] == m["wheelchair_parties"]


@pytest.mark.slow
def test_tight_pruning_still_finds_a_valid_plan(demo):
    r = solve(demo, time_limit=3, config=replace(DEFAULT_CONFIG, candidates_k=1))
    assert r.ok and verify(demo, r.assignments)["ok"]


def test_small_weddings_are_solved_exactly():
    p = mini_problem().normalized()
    r = solve(p, time_limit=5)
    assert r.status == "OPTIMAL" and r.stats["mode"] == "exact"


def test_incremental_replan_only_touches_the_new_household():
    base = mini_problem()
    r0 = solve(base.normalized(), time_limit=5)
    grown = base.model_copy(deep=True)
    grown.parties.append(Party(id="p9", name="Late", guests=[Guest(id="g99", name="Late Guest")], late=True))
    gn = grown.normalized()
    r = resolve_incremental(gn, r0.assignments, move_penalty=1000, time_limit=5)
    assert r.ok and r.stats["affected"] == ["p9"]
    assert verify(gn, r.assignments)["ok"]
    assert _moved(r0.assignments, r.assignments, gn.party_map()) <= 2


def test_incremental_replan_applies_a_new_hard_rule():
    base = mini_problem().normalized()
    r0 = solve(base, time_limit=5)
    pm = base.party_map()
    a = "p3"  # 2 guests; pair it with the smallest household seated at another table
    b = min((p for p in r0.assignments if r0.assignments[p] != r0.assignments[a] and not pm[p].needs_accessible),
            key=lambda p: pm[p].units)
    ruled = base.model_copy(update={"constraints": [Constraint(id="nl", kind="together", a=a, b=b, hard=True, source="nl")]})
    r = solve(ruled, previous=r0.assignments, move_penalty=500, time_limit=5)
    assert r.ok and r.assignments[a] == r.assignments[b]
    assert set(r.stats["affected"]) >= {a, b}


def test_nothing_changed_means_nothing_moves():
    base = mini_problem().normalized()
    r0 = solve(base, time_limit=5)
    r = resolve_incremental(base, r0.assignments, time_limit=5)
    assert r.assignments == r0.assignments and r.stats["affected"] == []


def test_local_score_penalizes_breaking_other_hard_companion():
    p = mini_problem([Constraint(id="hc", kind="companion", a="p1", group=["p8"], hard=True)]).normalized()
    ctx = _Ctx(p, {x.id: allowed_tables(p, x) for x in p.parties})
    t1, t2 = ctx.allowed["p1"][0], ctx.allowed["p8"][-1]
    assert t1 != t2
    together = {"p1": t1, "p8": t1}
    apart = {"p1": t1, "p8": t2}
    # Moving p8 away from p1 breaks p1's hard companion constraint, so local("p8") must drop by ~HARD.
    assert ctx.local("p8", together) - ctx.local("p8", apart) >= HARD / 2


def test_comfort_bounds_are_valid_on_small_exact_solve():
    p = mini_problem().normalized()
    r = solve(p, time_limit=5)
    assert r.ok
    assert r.stats["comfort_objective"] <= r.stats["comfort_upper_bound"] + 1e-6
    assert 0.0 <= r.stats["comfort_gap_pct"] <= 100.0
    ctx = _Ctx(p, {x.id: allowed_tables(p, x) for x in p.parties})
    b = _comfort_bounds(ctx, r.assignments)
    assert b["comfort_objective"] <= b["comfort_upper_bound"] + 1e-6


@pytest.mark.slow
def test_late_family_is_absorbed_locally_and_fast(demo, demo_plan):
    grown = build_demo_problem()
    grown.parties.append(demo_late_party())
    grown.relations += demo_late_relations()
    g, _ = apply_rules(grown)
    gn = g.normalized()
    r = solve(gn, previous=demo_plan.assignments, move_penalty=500, time_limit=12)
    assert r.ok and verify(gn, r.assignments)["ok"]
    assert r.stats["mode"] == "incremental" and "fallback" not in r.stats
    assert r.wall_time < 5
    assert _moved(demo_plan.assignments, r.assignments, gn.party_map()) <= 40
