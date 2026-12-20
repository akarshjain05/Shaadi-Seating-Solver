"""Runs the real statemachine/solve.asl.json against the real worker handler (see asl_sim.py)."""
import json

import pytest

import asl_sim
from helpers import mini_problem
from seating.models import Guest, Party
from seating.pipeline import SolveRequest
from seating.store import DynamoStore
from seating.worker import handler
from test_pipeline_api import FakeTable

ARN = "arn:aws:lambda:ap-south-1:123456789012:function:worker"


def _machine(store):
    definition = asl_sim.load_definition({"WorkerFunctionArn": ARN})
    return definition, (lambda payload: handler(payload, None, store))


def test_asl_structure_is_consistent():
    d = asl_sim.load_definition({"WorkerFunctionArn": ARN})
    states = d["States"]
    assert d["StartAt"] in states

    def targets(st):
        out = [st.get("Next")] + [c["Next"] for c in st.get("Catch", [])] + [c["Next"] for c in st.get("Choices", [])] + [st.get("Default")]
        return [x for x in out if x]

    reachable, todo = set(), [d["StartAt"]]
    while todo:
        n = todo.pop()
        if n in reachable:
            continue
        reachable.add(n)
        assert n in states, f"{n} is referenced but not defined"
        todo += targets(states[n])
    assert reachable == set(states), f"unreachable states: {set(states) - reachable}"
    # every non-terminal top-level state must say where it goes next
    for n, st in states.items():
        assert st["Type"] in ("Succeed", "Fail", "Choice") or "Next" in st or st.get("End"), n


def test_solve_flow_end_to_end():
    table = FakeTable()
    store = DynamoStore("jobs", table=table)
    definition, invoke = _machine(store)
    p = mini_problem()
    store.create("sm1", mode="solve")
    trace = []
    asl_sim.run(definition, {"job_id": "sm1", "request": SolveRequest(problem=p, time_limit=3).model_dump(mode="json")}, invoke, trace)
    assert trace == ["Validate", "IsValid", "ChooseMode", "SolveOnce", "Explain", "Done"]
    job = store.get("sm1")
    assert job["status"] == "DONE" and job["result"]["verify"]["ok"] and job["result"]["verify"]["metrics"]["guests"] == 17


def test_replan_flow_runs_both_branches_in_parallel_state():
    store = DynamoStore("jobs", table=FakeTable())
    definition, invoke = _machine(store)
    p = mini_problem()
    store.create("a", mode="solve")
    asl_sim.run(definition, {"job_id": "a", "request": SolveRequest(problem=p, time_limit=3).model_dump(mode="json")}, invoke)
    prev = store.get("a")["result"]["assignments"]

    late = Party(id="late1", name="Late household", guests=[Guest(id="gl1", name="Lata"), Guest(id="gl2", name="Lalit")])
    store.create("b", mode="resolve")
    trace = []
    req = SolveRequest(mode="resolve", problem=p, previous=prev, add_parties=[late], remove_party_ids=["p8"], time_limit=3)
    asl_sim.run(definition, {"job_id": "b", "request": req.model_dump(mode="json")}, invoke, trace)
    assert "SolveBothWays" in trace and "SolveMinimal" in trace and "SolveScratch" in trace and trace[-1] == "Done"
    res = store.get("b")["result"]
    assert store.get("b")["status"] == "DONE" and res["verify"]["ok"]
    assert "late1" in res["assignments"] and "p8" not in res["assignments"]
    assert res["baseline"] and res["diff"]["newcomers"][0]["party"] == "late1"


def test_validation_failure_ends_cleanly_without_solving():
    store = DynamoStore("jobs", table=FakeTable())
    definition, invoke = _machine(store)
    p = mini_problem()
    p.venue.tables = p.venue.tables[:1]
    store.create("bad", mode="solve")
    trace = []
    asl_sim.run(definition, {"job_id": "bad", "request": SolveRequest(problem=p).model_dump(mode="json")}, invoke, trace)
    assert trace == ["Validate", "IsValid", "RejectedByValidation"]
    job = store.get("bad")
    assert job["status"] == "FAILED" and "seat units" in job["error"]


def test_a_crashing_task_is_caught_and_recorded_then_the_execution_fails():
    store = DynamoStore("jobs", table=FakeTable())
    definition, _ = _machine(store)
    p = mini_problem()

    def flaky(payload):
        if payload["step"] == "solve":
            raise RuntimeError("out of memory")
        return handler(payload, None, store)

    store.create("boom", mode="solve")
    trace = []
    with pytest.raises(asl_sim.StateMachineFailed):
        asl_sim.run(definition, {"job_id": "boom", "request": SolveRequest(problem=p, time_limit=3).model_dump(mode="json")}, flaky, trace)
    assert trace[-2:] == ["RecordFailure", "JobFailed"]
    job = store.get("boom")
    assert job["status"] == "FAILED" and "out of memory" in job["error"]


def test_demo_wedding_payload_fits_step_functions_limits():
    from seating.demo import build_demo_problem, demo_late_party, demo_late_relations
    from seating.pipeline import step_validate
    from seating.store import MemoryStore

    store = MemoryStore()
    store.create("big")
    p = build_demo_problem()
    prev = {x.id: "T01" for x in p.parties}
    req = SolveRequest(
        mode="resolve",
        problem=p,
        previous=prev,
        add_parties=[demo_late_party()],
        add_relations=demo_late_relations(),
        time_limit=12,
    ).model_dump(mode="json")
    init_size = len(json.dumps({"job_id": "big", "request": req}).encode())
    assert init_size < 200 * 1024, f"execution input is {init_size} bytes; the Step Functions limit is 256 KiB"

    state = step_validate({"job_id": "big", "request": req}, store)
    assert state["ok"]
    val_size = len(json.dumps(state).encode())
    assert val_size < 200 * 1024, f"post-validate state is {val_size} bytes; the Step Functions limit is 256 KiB"
    assert not any(c["source"] == "rule" for c in state["request"]["problem"]["constraints"])
    assert not any(r["source"] == "inferred" for r in state["request"]["problem"]["relations"])

    # Simulate the Parallel state output entering Explain.
    state["results"] = [
        {"variant": "minimal", "result": {"status": "FEASIBLE", "assignments": prev, "objective": 85000.0, "best_bound": None, "wall_time": 2.0, "n_vars": 500, "message": "", "stats": {"mode": "incremental"}}},
        {"variant": "scratch", "result": {"status": "FEASIBLE", "assignments": prev, "objective": 81000.0, "best_bound": None, "wall_time": 3.0, "n_vars": 500, "message": "", "stats": {"lns_steps": 10}}},
    ]
    post_parallel_size = len(json.dumps(state).encode())
    assert post_parallel_size < 200 * 1024, f"post-parallel state is {post_parallel_size} bytes; the Step Functions limit is 256 KiB"
