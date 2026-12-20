"""The solve pipeline: validate -> solve (one or two variants) -> explain.

These step functions are the single implementation used in both places:

* on AWS, each one is invoked by a Step Functions state (see statemachine/solve.asl.json
  and seating/worker.py), with state passed between steps as JSON;
* locally, `run_local` calls them in the same order from a background thread.

State shape (what flows between steps):
  {"job_id": ..., "request": {...}}                     input
  + "ok", "errors"                                       after validate
  + "single": {"variant","result"}                       after a plain solve
  + "results": [{"variant","result"}, ...]               after a re-solve (parallel branches)
"""
from __future__ import annotations

import json
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from .explain import diff_plans, narrative
from .models import Party, Problem, Relation
from .rules import apply_rules
from .solver import solve
from .store import JobStore
from .verify import precheck, verify

MAX_GUESTS = 1000
MAX_PARTIES = 400
MAX_TABLES = 150


class SolveRequest(BaseModel):
    mode: Literal["solve", "resolve"] = "solve"
    problem: Problem
    previous: Optional[dict[str, str]] = None  # party id -> table id, from the plan being adjusted
    add_parties: list[Party] = Field(default_factory=list)  # late RSVPs
    add_relations: list[Relation] = Field(default_factory=list)  # graph edges for the late RSVPs
    remove_party_ids: list[str] = Field(default_factory=list)  # dropouts
    new_party_ids: list[str] = Field(default_factory=list)  # filled in by validate
    move_penalty: int = 500  # reward per guest who stays put
    time_limit: float = 12.0
    inference: Optional[dict] = None  # rule-engine report, filled in by validate


def new_job_id() -> str:
    return uuid.uuid4().hex[:16]


def _fail(store: JobStore, job_id: str, errors: list[dict]) -> None:
    store.update(job_id, status="FAILED", step="validate", error=errors[0]["message"], errors=errors)


def step_validate(state: dict, store: JobStore) -> dict:
    job_id = state["job_id"]
    store.update(job_id, status="VALIDATING", step="validate")
    try:
        req = SolveRequest.model_validate(state["request"])
    except ValidationError as e:
        errors = [{"kind": "invalid_request", "message": f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"} for err in e.errors()[:5]]
        _fail(store, job_id, errors)
        return {"job_id": job_id, "ok": False, "errors": errors, "request": {}}

    problem = req.problem
    previous = dict(req.previous or {})
    if req.mode == "resolve":
        removed = set(req.remove_party_ids)
        existing = {p.id for p in problem.parties}
        clash = [p.id for p in req.add_parties if p.id in existing and p.id not in removed]
        if clash:
            errors = [{"kind": "duplicate_party", "message": f"Party id already in the plan: {', '.join(clash)}"}]
            _fail(store, job_id, errors)
            return {"job_id": job_id, "ok": False, "errors": errors, "request": {}}
        kept = [p for p in problem.parties if p.id not in removed]
        added = [p.model_copy(update={"late": True}) for p in req.add_parties]
        problem = problem.model_copy(update={"parties": kept + added})
        for pid in removed:
            previous.pop(pid, None)
        req.new_party_ids = [p.id for p in added]
        live = {g.id for p in problem.parties for g in p.guests} | {p.id for p in problem.parties}
        rels = [r for r in problem.relations if r.a in live and r.b in live] + list(req.add_relations)
        problem = problem.model_copy(update={"relations": rels})
        previous = {pid: tid for pid, tid in previous.items() if pid in {p.id for p in problem.parties}}

    # Strip previously derived facts/rules so the Step Functions state stays well under 256 KiB;
    # apply_rules() is deterministic and idempotent, so solve and explain recompute them locally.
    base_problem = problem.model_copy(
        update={
            "relations": [r for r in problem.relations if r.source != "inferred"],
            "constraints": [c for c in problem.constraints if c.source != "rule"],
        }
    )
    errors: list[dict] = []
    if base_problem.total_guests > MAX_GUESTS or len(base_problem.parties) > MAX_PARTIES or len(base_problem.venue.tables) > MAX_TABLES:
        errors.append({"kind": "too_large", "message": f"Limits: {MAX_GUESTS} guests, {MAX_PARTIES} households, {MAX_TABLES} tables"})
    else:
        expanded, _ = apply_rules(base_problem)  # knowledge graph -> rule constraints
        errors = precheck(expanded.normalized())
    if errors:
        _fail(store, job_id, errors)
        return {"job_id": job_id, "ok": False, "errors": errors, "request": {}}

    req.problem = base_problem
    req.previous = previous or None
    req.add_parties = []
    req.add_relations = []
    req.remove_party_ids = []
    req.inference = None
    req.time_limit = max(1.0, min(float(req.time_limit), 60.0))
    return {"job_id": job_id, "ok": True, "errors": [], "request": req.model_dump(mode="json")}


def step_solve(state: dict, variant: str, store: JobStore) -> dict:
    """variant: 'primary' (fresh solve), 'minimal' (stay-put re-solve), 'scratch' (re-solve ignoring the old plan)."""
    job_id = state["job_id"]
    store.update(job_id, status="SOLVING", step=f"solve:{variant}")
    req = SolveRequest.model_validate(state["request"])
    expanded, _ = apply_rules(req.problem)
    problem = expanded.normalized()
    if variant == "minimal":
        res = solve(problem, previous=req.previous, move_penalty=req.move_penalty, time_limit=req.time_limit)
    elif variant == "scratch":
        res = solve(problem, time_limit=min(req.time_limit, 3.0))  # only a baseline to count moves; 3 s is plenty now
    else:
        res = solve(problem, time_limit=req.time_limit)
    return {"variant": variant, "result": res.to_dict()}


def step_explain(state: dict, store: JobStore) -> dict:
    job_id = state["job_id"]
    store.update(job_id, status="EXPLAINING", step="explain")
    req = SolveRequest.model_validate(state["request"])
    expanded, inference = apply_rules(req.problem)
    problem = expanded.normalized()
    items = state.get("results") or ([state["single"]] if state.get("single") else [])
    variants = {it["variant"]: it["result"] for it in items}
    main = variants.get("minimal") or variants.get("primary")
    if not main or main["status"] not in ("OPTIMAL", "FEASIBLE"):
        msg = (main or {}).get("message") or "The solver found no valid seating plan."
        errors = [{"kind": "no_plan", "message": msg}]
        store.update(job_id, status="FAILED", step="explain", error=msg, errors=errors)
        return {"job_id": job_id, "ok": False, "errors": errors}

    assignments: dict[str, str] = main["assignments"]
    report = verify(problem, assignments)
    diff = diff_plans(problem, req.previous, assignments) if req.mode == "resolve" else None

    baseline = None
    scratch = variants.get("scratch")
    if scratch and scratch["status"] in ("OPTIMAL", "FEASIBLE") and req.previous:
        bdiff = diff_plans(problem, req.previous, scratch["assignments"])
        bverify = verify(problem, scratch["assignments"])
        baseline = {
            "moved_parties": bdiff["moved_parties"],
            "moved_guests": bdiff["moved_guests"],
            "comfort_score": bverify["metrics"]["comfort_score"],
            "wall_time": scratch["wall_time"],
        }

    result: dict[str, Any] = {
        "mode": req.mode,
        "status": main["status"],
        "assignments": assignments,
        "verify": report,
        "solve": {k: main.get(k) for k in ("status", "objective", "best_bound", "wall_time", "n_vars", "stats")},
        "diff": diff,
        "baseline": baseline,
        "new_party_ids": req.new_party_ids,
        "inference": inference,
        "problem": expanded.model_dump(mode="json"),
    }
    if diff is not None:
        result["narrative"] = narrative(problem, diff, baseline["moved_guests"] if baseline else None, problem.total_guests)
    else:
        m = report["metrics"]
        result["narrative"] = (
            f"Seated {m['guests']} guests in {m['parties']} households across {m['tables_used']} tables. "
            f"{m['draught_sensitive_ok']} of {m['draught_sensitive_parties']} draught-sensitive households are in the draught-safe zone, "
            f"{m['wheelchair_ok']} of {m['wheelchair_parties']} wheelchair households are on the aisle, "
            f"and {m['separate_ok']} of {m['separate_pairs']} 'keep apart' pairs are separated."
        )
        if m.get("companion_households"):
            result["narrative"] += (
                f" From the guest graph: {m['companion_ok']} of {m['companion_households']} households know someone at their table, "
                f"and {m['affinity_met']} of {m['affinity_pairs']} related pairs share one."
            )
    store.update(job_id, status="DONE", step="done", result=result)
    return {"job_id": job_id, "ok": True}


def step_fail(state: dict, error: Any, store: JobStore) -> dict:
    job_id = state.get("job_id", "unknown")
    msg = "The planning job failed."
    if isinstance(error, dict):
        cause = error.get("Cause") or error.get("Error") or ""
        try:  # Step Functions wraps Lambda failures as a JSON string in Cause
            cause = json.loads(cause).get("errorMessage", cause)
        except (TypeError, ValueError, AttributeError):
            pass
        msg = f"The planning job failed: {cause}" if cause else msg
    store.update(job_id, status="FAILED", step="failed", error=msg, errors=[{"kind": "job_failed", "message": msg}])
    return {"job_id": job_id, "ok": False}


def run_local(job_id: str, request: dict, store: JobStore) -> None:
    """Runs the same steps the Step Functions state machine runs, in-process."""
    state: dict[str, Any] = {"job_id": job_id, "request": request}
    try:
        state = step_validate(state, store)
        if not state.get("ok"):
            return
        if state["request"].get("mode") == "resolve":
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(step_solve, state, v, store) for v in ("minimal", "scratch")]
                state["results"] = [f.result() for f in futs]
        else:
            state["single"] = step_solve(state, "primary", store)
        step_explain(state, store)
    except Exception as e:  # noqa: BLE001 - surface any failure on the job record
        traceback.print_exc()
        step_fail(state, {"Error": type(e).__name__, "Cause": str(e)}, store)
