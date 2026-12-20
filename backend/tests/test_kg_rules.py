"""Knowledge graph + rule engine: inference, constraint rules, conflicts, solver terms."""
from __future__ import annotations

from fastapi.testclient import TestClient
from helpers import mini_problem

from seating.api import create_app
from seating.demo import build_demo_problem
from seating.kg import GuestGraph
from seating.models import Constraint, Problem, Relation
from seating.rules import apply_rules, explain_constraint, find_conflicts
from seating.solver import allowed_tables, greedy_plan, solve
from seating.store import MemoryStore
from seating.verify import precheck, verify

# mini_problem guests: p1 g1 Asha Rao (elder), g2 Vijay Rao | p2 g3 Hari, g4 Gita, g5 Tia Nair (child)
# p3 g6 Amit, g7 Rina Bose | p4 g8 Kali Das (wheelchair), g9 Mira Das | p5 g10 Sam Roy
# p6 g11 Ila, g12 Ravi, g13 Anu, g14 Teja Sen | p7 g15 Dev, g16 Uma Pal | p8 g17 Neel Ghosh


def rel(i: int, kind: str, a: str, b: str) -> Relation:
    return Relation(id=f"r{i}", kind=kind, a=a, b=b, source="user")  # type: ignore[arg-type]


def with_rels(*rels: Relation, constraints: list[Constraint] | None = None, **policy) -> Problem:
    p = mini_problem(constraints)
    return p.model_copy(update={"relations": list(rels), "policy": p.policy.model_copy(update=policy)})


def by_rule(problem: Problem, rule: str) -> list[Constraint]:
    return [c for c in problem.constraints if c.derived_from and c.derived_from[0] == rule]


def solved(problem: Problem) -> tuple[Problem, dict[str, str]]:
    q, _ = apply_rules(problem)
    q = q.normalized()
    r = solve(q, time_limit=5, workers=2)
    assert r.ok, r.message
    return q, r.assignments


# ---- inference --------------------------------------------------------------------------------
def test_inference_rules_grow_the_graph_with_provenance():
    p = with_rels(
        rel(1, "sibling", "g2", "g6"),  # Vijay - Amit
        rel(2, "sibling", "g6", "g10"),  # Amit - Sam  => I1: Vijay - Sam
        rel(3, "spouse", "g12", "g9"),  # Ravi - Mira
        rel(4, "sibling", "g9", "g15"),  # Mira - Dev  => I3: Ravi in-law of Dev
        rel(5, "parent_of", "g3", "g5"),  # Hari -> Tia
        rel(6, "parent_of", "g3", "g13"),  # Hari -> Anu  => I2: Tia - Anu siblings
        rel(7, "parent_of", "g11", "g14"),  # Ila -> Teja
        rel(8, "sibling", "g3", "g11"),  # Hari - Ila  => I4: Tia / Anu cousins of Teja
    )
    q, rep = apply_rules(p)
    inferred = {(r.kind, frozenset((r.a, r.b))): r for r in q.relations if r.source == "inferred"}
    assert ("sibling", frozenset(("g2", "g10"))) in inferred
    assert inferred[("sibling", frozenset(("g2", "g10")))].derived_from[0] == "I1"
    assert ("in_law", frozenset(("g12", "g15"))) in inferred
    assert ("sibling", frozenset(("g5", "g13"))) in inferred
    assert ("cousin", frozenset(("g5", "g14"))) in inferred
    assert rep["inferred_relations"] == len(inferred)


def test_apply_rules_is_idempotent():
    q1, _ = apply_rules(build_demo_problem())
    q2, _ = apply_rules(q1)
    assert [c.id for c in q1.constraints] == [c.id for c in q2.constraints]
    assert len(q1.relations) == len(q2.relations)


# ---- constraint rules -------------------------------------------------------------------------
def test_spouses_in_different_households_sit_together():
    q, plan = solved(with_rels(rel(1, "spouse", "g7", "g10")))  # Rina Bose & Sam Roy
    [c] = by_rule(q, "R1")
    assert c.hard and c.kind == "together"
    assert plan["p3"] == plan["p5"]
    assert verify(q, plan)["ok"]


def test_young_child_sits_with_parent_in_another_household():
    q, plan = solved(with_rels(rel(1, "parent_of", "g17", "g13")))  # Neel Ghosh is Anu Sen's parent
    assert by_rule(q, "R2") and plan["p8"] == plan["p6"]


def test_feud_separates_and_spills_over_to_family():
    p = with_rels(
        rel(1, "feud", "g6", "g15"),  # Amit Bose vs Dev Pal
        rel(2, "sibling", "g15", "g17"),  # Dev's brother Neel
        rel(3, "friend", "g6", "g17"),  # ...who is Amit's friend (pulls them together)
    )
    q, plan = solved(p)
    assert by_rule(q, "R3")[0].kind == "separate"
    [spill] = by_rule(q, "R4")
    assert spill.weight and spill.weight < 0
    assert plan["p3"] != plan["p7"]
    assert plan["p3"] != plan["p8"], "the feud penalty outweighs the friendship"


def test_rule_does_not_repeat_a_planner_rule():
    c = Constraint(id="mine", kind="separate", a="g6", b="g15")
    q, rep = apply_rules(with_rels(rel(1, "feud", "g6", "g15"), constraints=[c]))
    assert not by_rule(q, "R3")
    assert any("already a rule (mine)" in s["message"] for s in rep["skipped"])


def test_language_buddy_and_companions():
    p = mini_problem()
    for party in p.parties:
        for g in party.guests:
            g.languages = ["Hindi"]
    p.party_map()["p1"].guests[0].languages = ["Bengali"]  # Asha Rao speaks only Bengali
    p.party_map()["p8"].guests[0].languages = ["Bengali", "Hindi"]  # so does Neel Ghosh
    q, plan = solved(p)
    [c] = by_rule(q, "R7")
    assert c.kind == "companion" and c.group == ["p8"]
    assert plan["p1"] == plan["p8"]
    assert verify(q, plan)["metrics"]["companion_ok"] >= 1


def test_hard_companion_is_checked_by_the_verifier():
    p = mini_problem([Constraint(id="c", kind="companion", a="p1", group=["p8"], hard=True)])
    p = p.normalized()
    t1, t2 = [t.id for t in p.venue.tables][:2]
    plan = {"p1": t1, "p8": t2}
    assert any(v["kind"] == "companion" for v in verify(p, plan)["violations"])
    r = solve(p, time_limit=5, workers=2)
    assert r.ok and r.assignments["p1"] == r.assignments["p8"]


def test_affinity_pulls_related_households_together():
    p = with_rels(rel(1, "sibling", "g2", "g17"), w_affinity=5000)
    q, plan = solved(p)
    assert by_rule(q, "R6") and plan["p1"] == plan["p8"]


def test_rules_can_be_switched_off():
    q, rep = apply_rules(with_rels(rel(1, "spouse", "g7", "g10"), rules_off=["R1", "R8"]))
    assert not by_rule(q, "R1") and not by_rule(q, "R8")
    assert next(r for r in rep["rules"] if r["id"] == "R1")["enabled"] is False


# ---- conflicts and explanations ---------------------------------------------------------------
def test_conflict_between_rules_is_reported_with_its_chain():
    p = with_rels(rel(1, "spouse", "g7", "g10"), rel(2, "ex", "g7", "g10"))
    q, rep = apply_rules(p)
    assert rep["conflicts"] and rep["conflicts"][0]["kind"] == "rule_conflict"
    chain_rules = {x["derived_from"][0] for x in rep["conflicts"][0]["chain"]}
    assert chain_rules == {"R1", "R5"}
    assert any(i["kind"] == "rule_conflict" for i in precheck(q.normalized()))


def test_cluster_bigger_than_a_table_is_reported():
    p = with_rels(rel(1, "spouse", "g11", "g6"), rel(2, "spouse", "g12", "g15"))  # Sen(4)+Bose(2)+Pal(2) = 8 > 6
    p = p.model_copy(update={"relations": p.relations + [rel(3, "spouse", "g7", "g16")]})
    _, rep = apply_rules(p)
    assert any(c["kind"] == "cluster_too_big" for c in rep["conflicts"])
    assert find_conflicts(mini_problem()) == []


def test_cluster_with_incompatible_table_requirements_is_reported():
    # p4 has a wheelchair user; make T01 non-accessible, pin p5 to it, and glue p4 & p5 as spouses.
    base = mini_problem()
    tables = [t.model_copy(update={"accessible": False}) if t.id == "T01" else t for t in base.venue.tables]
    pin = Constraint(id="pin-p5", kind="pin", a="p5", table="T01", hard=True)
    p = base.model_copy(update={
        "venue": base.venue.model_copy(update={"tables": tables}),
        "constraints": [pin],
        "relations": [rel(1, "spouse", "g9", "g10")],
    })
    q, rep = apply_rules(p)
    assert any(c["kind"] == "cluster_no_table" for c in rep["conflicts"])
    assert any(i["kind"] == "cluster_no_table" for i in precheck(q.normalized()))


def test_warm_capacity_precheck_catches_overbooking():
    p = mini_problem([Constraint(id=f"w-{pid}", kind="warm", a=pid, hard=True) for pid in ("p1", "p2", "p3", "p4", "p6")])
    # Force impossible warm_min so warm tables have zero capacity.
    p = p.model_copy(update={"policy": p.policy.model_copy(update={"warm_min": 1.1})})
    issues = precheck(p.normalized())
    assert any(i["kind"] == "warm_capacity" for i in issues)


def test_explanation_walks_back_to_stated_facts():
    q, _ = apply_rules(build_demo_problem())
    spill = by_rule(q, "R4")[0]
    lines = explain_constraint(q, spill.id)
    assert "R4" in lines[0]
    assert any("feud(" in ln and "stated" in ln for ln in lines)


# ---- graph, demo, warm start, API -------------------------------------------------------------
def test_demo_graph_has_the_storylines():
    q, rep = apply_rules(build_demo_problem())
    fired = {r["id"]: r["fired"] for r in rep["rules"]}
    assert fired["R4"] >= 1 and fired["R7"] >= 1 and fired["R6"] > 50 and fired["I3"] >= 1 and fired["I4"] >= 1
    assert rep["conflicts"] == []
    g = GuestGraph.build(q).to_dict()
    kinds = {n["type"] for n in g["nodes"]}
    assert {"household", "guest", "language", "hometown"} <= kinds


def test_greedy_warm_start_is_legal_on_a_small_wedding():
    q, _ = apply_rules(with_rels(rel(1, "sibling", "g2", "g17")))
    q = q.normalized()
    plan = greedy_plan(q, {p.id: allowed_tables(q, p) for p in q.parties})
    assert len(plan) == len(q.parties)
    assert verify(q, plan)["ok"]


def test_graph_endpoint():
    client = TestClient(create_app(store=MemoryStore()))
    demo = client.get("/api/demo").json()
    assert demo["late_relations"]
    q, _ = apply_rules(build_demo_problem())
    cid = by_rule(q, "R4")[0].id
    out = client.post("/api/graph", json={"explain": cid}).json()
    assert out["graph"]["nodes"] and out["inference"]["derived_constraints"] > 0
    assert out["explanation"] and "R4" in out["explanation"][0]
