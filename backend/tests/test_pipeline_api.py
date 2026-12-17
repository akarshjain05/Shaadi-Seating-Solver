import json
import time

import pytest
from fastapi.testclient import TestClient

from seating.api import create_app
from seating.models import Guest, Party
from seating.pipeline import SolveRequest, run_local, step_explain, step_fail, step_solve, step_validate
from seating.runner import StepFunctionsRunner
from seating.store import DynamoStore, MemoryStore
from seating.worker import handler
from helpers import mini_problem


class FakeTable:
    """Just enough of a boto3 DynamoDB Table to exercise DynamoStore for real."""

    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        json.dumps(Item)  # DynamoDB can't take floats: stored values must be JSON-safe strings/ints
        assert not any(isinstance(v, float) for v in Item.values()), "floats are rejected by the DynamoDB SDK"
        self.items[Item["job_id"]] = dict(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        assert UpdateExpression.startswith("SET ")
        item = self.items.setdefault(Key["job_id"], {"job_id": Key["job_id"]})
        for part in UpdateExpression[4:].split(", "):
            name_ph, value_ph = [x.strip() for x in part.split("=")]
            value = ExpressionAttributeValues[value_ph]
            assert not isinstance(value, float), "floats are rejected by the DynamoDB SDK"
            item[ExpressionAttributeNames[name_ph]] = value

    def get_item(self, Key):
        item = self.items.get(Key["job_id"])
        return {"Item": dict(item)} if item else {}


def _wait(client, job_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("DONE", "FAILED"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def _body(p, **extra):
    return {"problem": p.model_dump(mode="json"), "time_limit": 3, **extra}


# ---- local pipeline -------------------------------------------------------------------------
def test_run_local_solve_then_resolve_with_dropout_and_late_rsvp():
    store = MemoryStore()
    p = mini_problem()
    store.create("j1")
    run_local("j1", {"mode": "solve", "problem": p.model_dump(mode="json"), "time_limit": 3}, store)
    job = store.get("j1")
    assert job["status"] == "DONE" and job["result"]["verify"]["ok"]
    assert job["result"]["verify"]["metrics"]["guests"] == 17

    late = Party(id="p-late", name="Late household", guests=[Guest(id="gl1", name="Lata"), Guest(id="gl2", name="Lalit")])
    store.create("j2")
    run_local(
        "j2",
        {
            "mode": "resolve",
            "problem": job["result"]["problem"],
            "previous": job["result"]["assignments"],
            "add_parties": [late.model_dump(mode="json")],
            "remove_party_ids": ["p8"],
            "time_limit": 3,
        },
        store,
    )
    res = store.get("j2")["result"]
    assert store.get("j2")["status"] == "DONE" and res["verify"]["ok"]
    assert "p8" not in res["assignments"] and "p-late" in res["assignments"]
    assert res["new_party_ids"] == ["p-late"]
    assert res["baseline"] is not None and "narrative" in res
    assert res["diff"]["newcomers"][0]["party"] == "p-late"
    assert any(pp["late"] for pp in res["problem"]["parties"] if pp["id"] == "p-late")


def test_invalid_problem_fails_validation_with_reason():
    store = MemoryStore()
    p = mini_problem()
    p.venue.tables = p.venue.tables[:1]
    store.create("j")
    run_local("j", {"mode": "solve", "problem": p.model_dump(mode="json")}, store)
    job = store.get("j")
    assert job["status"] == "FAILED" and "seat units" in job["error"]


def test_malformed_request_fails_cleanly():
    store = MemoryStore()
    store.create("j")
    out = step_validate({"job_id": "j", "request": {"mode": "solve"}}, store)
    assert out["ok"] is False and store.get("j")["status"] == "FAILED"


def test_duplicate_late_party_id_is_rejected():
    store = MemoryStore()
    p = mini_problem()
    store.create("j")
    dup = p.parties[0].model_dump(mode="json")
    out = step_validate({"job_id": "j", "request": {"mode": "resolve", "problem": p.model_dump(mode="json"), "previous": {}, "add_parties": [dup]}}, store)
    assert out["ok"] is False and out["errors"][0]["kind"] == "duplicate_party"


def test_step_fail_unwraps_step_functions_error():
    store = MemoryStore()
    store.create("j")
    step_fail({"job_id": "j"}, {"Error": "States.TaskFailed", "Cause": json.dumps({"errorMessage": "boom"})}, store)
    assert "boom" in store.get("j")["error"]


# ---- the Lambda worker, driven exactly like the state machine drives it -------------------------
def test_worker_handler_chain_with_dynamodb_store_matches_asl_flow():
    table = FakeTable()
    store = DynamoStore("jobs", table=table)
    p = mini_problem()
    store.create("jw", mode="solve")
    state = {"job_id": "jw", "request": SolveRequest(problem=p, time_limit=3).model_dump(mode="json")}

    state = handler({"step": "validate", "state": state}, None, store)
    assert state["ok"]
    single = handler({"step": "solve", "variant": "primary", "state": state}, None, store)
    assert single["variant"] == "primary"
    state["single"] = single  # ResultPath "$.single" in the ASL
    done = handler({"step": "explain", "state": state}, None, store)
    assert done["ok"]
    job = store.get("jw")
    assert job["status"] == "DONE" and job["result"]["verify"]["ok"]
    assert isinstance(table.items["jw"]["result_json"], str)  # stored as a string, not floats


def test_worker_resolve_parallel_shape():
    store = MemoryStore()
    p = mini_problem()
    store.create("jr")
    first = SolveRequest(problem=p, time_limit=3).model_dump(mode="json")
    s = handler({"step": "validate", "state": {"job_id": "jr", "request": first}}, None, store)
    s["results"] = [handler({"step": "solve", "variant": v, "state": s}, None, store) for v in ("primary",)]
    handler({"step": "explain", "state": s}, None, store)
    prev = store.get("jr")["result"]["assignments"]

    store.create("jr2")
    late = Party(id="pl", name="Late", guests=[Guest(id="gl", name="Late Guest")])
    req = SolveRequest(mode="resolve", problem=p, previous=prev, add_parties=[late], time_limit=3).model_dump(mode="json")
    s = handler({"step": "validate", "state": {"job_id": "jr2", "request": req}}, None, store)
    assert s["ok"] and s["request"]["new_party_ids"] == ["pl"]
    s["results"] = [handler({"step": "solve", "variant": v, "state": s}, None, store) for v in ("minimal", "scratch")]  # the Parallel state's output
    handler({"step": "explain", "state": s}, None, store)
    res = store.get("jr2")["result"]
    assert res["verify"]["ok"] and res["baseline"] and res["diff"]["moved_guests"] <= res["baseline"]["moved_guests"] + 5


def test_worker_rejects_unknown_step():
    with pytest.raises(ValueError):
        handler({"step": "dance", "state": {}}, None, MemoryStore())


# ---- Step Functions runner --------------------------------------------------------------------
def test_step_functions_runner_starts_execution_with_job_id_as_name():
    calls = []

    class FakeSFN:
        def start_execution(self, **kw):
            calls.append(kw)

    StepFunctionsRunner("arn:aws:states:eu-west-1:123456789012:stateMachine:x", client=FakeSFN()).submit("abc123", {"mode": "solve"})
    assert calls[0]["name"] == "abc123"
    assert json.loads(calls[0]["input"]) == {"job_id": "abc123", "request": {"mode": "solve"}}


# ---- HTTP API ---------------------------------------------------------------------------------
def test_api_solve_poll_resolve_roundtrip():
    c = TestClient(create_app())
    assert c.get("/api/health").json()["runner"] == "local"
    p = mini_problem()
    r = c.post("/api/solve", json=_body(p))
    assert r.status_code == 202
    job = _wait(c, r.json()["job_id"])
    assert job["status"] == "DONE", job

    late = Party(id="pl", name="Late household", guests=[Guest(id="gl", name="Late Guest")]).model_dump(mode="json")
    r2 = c.post("/api/resolve", json=_body(p, previous=job["result"]["assignments"], add_parties=[late]))
    job2 = _wait(c, r2.json()["job_id"])
    assert job2["status"] == "DONE" and "pl" in job2["result"]["assignments"]


def test_api_unknown_job_404_and_bad_body_422():
    c = TestClient(create_app())
    assert c.get("/api/jobs/nope").status_code == 404
    assert c.post("/api/solve", json={"problem": {}}).status_code == 422


def test_api_parse_endpoint_uses_rules_when_asked():
    c = TestClient(create_app())
    r = c.post("/api/parse", json={"text": "Keep Mama ji and Fufa ji at separate tables", "use_agent": False}).json()
    assert r["source"] == "rules" and r["constraints"][0]["kind"] == "separate"


def test_api_demo_payload():
    c = TestClient(create_app())
    d = c.get("/api/demo").json()
    assert len(d["problem"]["venue"]["tables"]) == 48 and d["late_party"]["late"] is True
    assert "comfort" in d["problem"]["venue"]["tables"][0]


def test_lambda_api_handler_serves_http_api_event(monkeypatch):
    monkeypatch.delenv("STATE_MACHINE_ARN", raising=False)
    monkeypatch.delenv("JOBS_TABLE", raising=False)
    from seating import lambda_api

    event = {
        "version": "2.0",
        "routeKey": "GET /api/health",
        "rawPath": "/api/health",
        "rawQueryString": "",
        "headers": {"host": "x.execute-api.ap-south-1.amazonaws.com"},
        "requestContext": {"http": {"method": "GET", "path": "/api/health", "sourceIp": "1.2.3.4", "protocol": "HTTP/1.1"}, "stage": "$default"},
        "isBase64Encoded": False,
    }
    out = lambda_api.handler(event, None)
    assert out["statusCode"] == 200 and json.loads(out["body"])["ok"] is True
