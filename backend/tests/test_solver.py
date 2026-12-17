import pytest

from seating.demo import build_demo_problem, demo_late_party
from seating.models import Constraint
from seating.solver import allowed_tables, solve
from seating.verify import precheck, verify
from helpers import mini_problem


def _moved(prev, new, pm):
    return sum(pm[pid].size for pid, t in new.items() if pid in prev and prev[pid] != t)


def test_mini_problem_is_solved_and_verified():
    p = mini_problem().normalized()
    r = solve(p, time_limit=5)
    assert r.ok
    rep = verify(p, r.assignments)
    assert rep["ok"], rep["violations"]
    assert set(r.assignments) == {x.id for x in p.parties}


def test_wheelchair_party_gets_accessible_table():
    p = mini_problem().normalized()
    r = solve(p, time_limit=5)
    tm = p.table_map()
    assert tm[r.assignments["p4"]].accessible


def test_separate_constraint_is_respected():
    p = mini_problem([Constraint(id="s", kind="separate", a="g1", b="g3")]).normalized()  # Asha vs Tia (different parties)
    r = solve(p, time_limit=5)
    assert r.assignments["p1"] != r.assignments["p2"]


def test_hard_together_is_respected():
    p = mini_problem([Constraint(id="t", kind="together", a="p5", b="p8", hard=True)]).normalized()
    r = solve(p, time_limit=5)
    assert r.assignments["p5"] == r.assignments["p8"]


def test_soft_together_is_usually_met_when_it_fits():
    p = mini_problem([Constraint(id="t", kind="together", a="p5", b="p8", hard=False)]).normalized()
    r = solve(p, time_limit=5)
    assert r.assignments["p5"] == r.assignments["p8"]


def test_pin_is_respected():
    p = mini_problem([Constraint(id="pin", kind="pin", a="p7", table="T05")]).normalized()
    r = solve(p, time_limit=5)
    assert r.assignments["p7"] == "T05"


def test_warm_request_pulls_party_to_warmer_table():
    base = mini_problem().normalized()
    boosted = mini_problem([Constraint(id="w", kind="warm", a="p8")]).normalized()
    tm = base.table_map()
    r0, r1 = solve(base, time_limit=5), solve(boosted, time_limit=5)
    assert tm[r1.assignments["p8"]].comfort >= tm[r0.assignments["p8"]].comfort


def test_capacity_overflow_is_infeasible_and_diagnosed():
    p = mini_problem()
    p.venue.tables = p.venue.tables[:2]  # 12 seats for 17 guests
    issues = precheck(p.normalized())
    assert any(i["kind"] == "capacity" for i in issues)


def test_no_legal_table_gives_clear_message():
    p = mini_problem([Constraint(id="pin", kind="pin", a="p4", table="T01")])
    p.venue.tables[0].accessible = False  # p4 uses a wheelchair but T01 isn't accessible
    n = p.normalized()
    assert allowed_tables(n, n.party_map()["p4"]) == []
    r = solve(n, time_limit=2)
    assert r.status == "INFEASIBLE" and "Das household" in r.message


def test_same_household_separate_is_diagnosed():
    p = mini_problem([Constraint(id="s", kind="separate", a="g1", b="g2")])  # both in p1
    assert any(i["kind"] == "separate_same_party" for i in precheck(p.normalized()))


def test_verifier_catches_bad_plans():
    p = mini_problem([Constraint(id="s", kind="separate", a="g1", b="g3")]).normalized()
    r = solve(p, time_limit=5)
    bad = dict(r.assignments)
    bad["p2"] = bad["p1"]  # put the separated pair together
    kinds = {v["kind"] for v in verify(p, bad)["violations"]}
    assert "separate" in kinds
    bad2 = dict(r.assignments)
    bad2["p4"] = next(t.id for t in p.venue.tables if not t.accessible) if any(not t.accessible for t in p.venue.tables) else bad2["p4"]
    del bad2["p5"]
    assert "unseated" in {v["kind"] for v in verify(p, bad2)["violations"]}
    over = {pid: "T01" for pid in r.assignments}
    assert "capacity" in {v["kind"] for v in verify(p, over)["violations"]}


def test_move_penalty_reduces_disruption():
    base = mini_problem()
    r0 = solve(base.normalized(), time_limit=5)
    grown = base.model_copy(deep=True)
    from seating.models import Guest, Party

    grown.parties.append(Party(id="p9", name="Late household", guests=[Guest(id="g99", name="Late Guest"), Guest(id="g98", name="Late Guest 2")], late=True))
    gn = grown.normalized()
    pm = gn.party_map()
    stay = solve(gn, previous=r0.assignments, move_penalty=1000, time_limit=5)
    assert stay.ok and verify(gn, stay.assignments)["ok"]
    assert _moved(r0.assignments, stay.assignments, pm) <= 2


@pytest.mark.slow
def test_demo_wedding_full_solve_meets_every_hard_rule():
    p = build_demo_problem().normalized()
    r = solve(p, time_limit=10)
    assert r.ok, r.message
    rep = verify(p, r.assignments)
    assert rep["ok"], rep["violations"][:3]
    m = rep["metrics"]
    assert m["draught_sensitive_ok"] == m["draught_sensitive_parties"] == 45
    assert m["wheelchair_ok"] == m["wheelchair_parties"]
    assert m["separate_ok"] == m["separate_pairs"] == 2
    tm = p.table_map()
    gp = p.guest_party()
    assert r.assignments[gp["g001"]] != r.assignments[gp["g005"]], "the two uncles share a table"
    assert tm[r.assignments[gp["g001"]]].draught <= p.policy.draught_limit


@pytest.mark.slow
def test_late_rsvp_moves_far_fewer_guests_than_replanning_from_scratch():
    base = build_demo_problem()
    r0 = solve(base.normalized(), time_limit=8)
    grown = base.model_copy(deep=True)
    grown.parties.append(demo_late_party())
    gn = grown.normalized()
    pm = gn.party_map()
    minimal = solve(gn, previous=r0.assignments, move_penalty=500, time_limit=8)
    scratch = solve(gn, time_limit=8)
    assert minimal.ok and scratch.ok
    assert verify(gn, minimal.assignments)["ok"]
    m_moved = _moved(r0.assignments, minimal.assignments, pm)
    s_moved = _moved(r0.assignments, scratch.assignments, pm)
    assert m_moved <= 40, m_moved
    assert s_moved > 3 * max(m_moved, 1), (m_moved, s_moved)


def test_mandatory_warm_request_forces_a_warm_table():
    base = mini_problem([Constraint(id="w", kind="warm", a="p8", hard=True)]).normalized()
    tm = base.table_map()
    assert base.party_map()["p8"].warm_required
    warm_ids = {t.id for t in base.venue.tables if t.warmth >= base.policy.warm_min}
    assert warm_ids, "the mini hall needs at least one warm table for this test"
    r = solve(base, time_limit=5)
    assert r.ok and r.assignments["p8"] in warm_ids
    assert verify(base, r.assignments)["ok"]
    # and the verifier flags a plan that ignores it
    cold = next(t.id for t in base.venue.tables if t.id not in warm_ids)
    bad = dict(r.assignments)
    bad["p8"] = cold
    assert "warm" in {v["kind"] for v in verify(base, bad)["violations"]}


def test_soft_warm_request_does_not_restrict_tables():
    p = mini_problem([Constraint(id="w", kind="warm", a="p8", hard=False)]).normalized()
    assert not p.party_map()["p8"].warm_required and p.party_map()["p8"].warm_boost > 1
