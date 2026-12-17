import json

from seating.agent import SYSTEM_PROMPT, build_agent, make_tools, parse_request
from seating.demo import build_demo_problem
from seating.nlp import Resolver, parse_rules

P = build_demo_problem().normalized()


def test_separate_by_nickname():
    r = parse_rules("Keep Mama ji and Fufa ji at separate tables", P)
    assert len(r.constraints) == 1 and not r.unresolved
    c = r.constraints[0]
    assert c.kind == "separate" and c.hard and {c.a, c.b} == {"g001", "g005"}


def test_together_household_names_prefer_exact_match():
    r = parse_rules("Seat the Verma household with the Agarwal household", P)
    c = r.constraints[0]
    assert c.kind == "together" and not c.hard
    assert P.party_map()[c.a].name == "Verma household"


def test_must_makes_together_hard():
    r = parse_rules("Mahesh Verma and Dinesh Agarwal must sit together", P)
    assert r.constraints[0].kind == "together" and r.constraints[0].hard


def test_needs_warm_is_mandatory_but_wants_warm_is_a_preference():
    assert parse_rules("Mahesh Verma needs somewhere warm", P).constraints[0].hard
    assert not parse_rules("Mahesh Verma would like to sit near a heater", P).constraints[0].hard


def test_warm_pin_wheelchair_and_cold():
    r = parse_rules("Mahesh Verma needs somewhere warm. Put Anil Sharma at table 12; Rajesh Gupta feels the cold", P)
    assert [c.kind for c in r.constraints] == ["warm", "pin", "cold_sensitive"]
    assert r.constraints[1].table == "T12"
    r2 = parse_rules("Dinesh Agarwal uses a wheelchair", P)
    assert r2.constraints[0].kind == "accessible"


def test_ambiguous_name_is_not_guessed():
    r = parse_rules("Keep Sharma away from the door", P)
    assert not r.constraints
    assert r.unresolved and "more specific" in r.unresolved[0]["reason"]
    assert r.unresolved[0]["candidates"]


def test_unknown_name_and_gibberish():
    assert parse_rules("Seat Zorp Qux with Mama ji", P).unresolved
    assert parse_rules("Throw a party", P).unresolved


def test_same_household_separation_is_rejected_with_reason():
    r = parse_rules("Separate Mama ji and Mami ji", P)
    assert not r.constraints and "same household" in r.unresolved[0]["reason"]


def test_nonexistent_table_rejected():
    r = parse_rules("Put Mahesh Verma at table 99", P)
    assert not r.constraints and "no table" in r.unresolved[0]["reason"].lower()


def test_resolver_search_ranks_exact_first():
    hits = Resolver(P).search("Mama ji")
    assert hits and hits[0]["id"] == "g001"


# ---- Strands agent (offline checks: the model call itself needs Bedrock) ---------------------
def test_agent_tools_validate_and_record():
    sink: list = []
    search, add = make_tools(P, sink)
    found = json.loads(search(query="Mama ji"))
    assert found["matches"][0]["id"] == "g001"
    assert add(kind="separate", subject_id="g001", other_id="g005", note="uncles").startswith("ok")
    assert len(sink) == 1 and sink[0].source == "nl" and sink[0].hard
    assert add(kind="separate", subject_id="nope", other_id="g005").startswith("error")
    assert add(kind="separate", subject_id="g001", other_id="g002").startswith("error")  # same household
    assert add(kind="pin", subject_id="g001", table="T99").startswith("error")
    assert add(kind="explode", subject_id="g001").startswith("error")
    assert len(sink) == 1


def test_agent_builds_with_tools_and_prompt():
    agent = build_agent(P, [])
    assert set(agent.tool_names) == {"search_guests", "add_constraint"}
    assert "Never invent ids" in SYSTEM_PROMPT


def test_parse_request_falls_back_to_rules_when_agent_fails(monkeypatch):
    import seating.agent as ag

    def boom(text, problem):
        raise RuntimeError("Bedrock access denied")

    monkeypatch.setattr(ag, "parse_with_agent", boom)
    r = parse_request("Keep Mama ji and Fufa ji apart", P, use_agent=True)
    assert r.source == "rules" and r.constraints and "access denied" in r.agent_error


def test_parse_request_reports_agent_source(monkeypatch):
    import seating.agent as ag
    from seating.nlp import ParseResult

    monkeypatch.setattr(ag, "parse_with_agent", lambda t, p: ParseResult(source="strands", message="done"))
    assert parse_request("anything", P, use_agent=True).source == "strands"
    assert parse_request("Keep Mama ji and Fufa ji apart", P, use_agent=False).source == "rules"
