"""HTTP API (FastAPI).

Runs two ways with the same code:
  local : uvicorn seating.local:app   -> in-memory jobs, solves on a thread, serves ./frontend
  AWS   : API Gateway -> Lambda (Mangum, see lambda_api.py) -> Step Functions + DynamoDB

Solving is asynchronous (POST returns a job id, GET /api/jobs/{id} polls) because
API Gateway's 30 second limit is shorter than a thorough solve.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import agent_enabled, parse_request
from .demo import build_demo_problem, demo_late_party, demo_late_relations
from .kg import GuestGraph
from .models import Party, Problem, Relation
from .pipeline import SolveRequest, new_job_id
from .rules import apply_rules, explain_constraint
from .runner import LocalRunner, Runner, StepFunctionsRunner
from .store import DynamoStore, JobStore, MemoryStore


class SolveBody(BaseModel):
    problem: Problem
    time_limit: float = 12.0


class ResolveBody(BaseModel):
    problem: Problem
    previous: dict[str, str]
    add_parties: list[Party] = Field(default_factory=list)
    add_relations: list[Relation] = Field(default_factory=list)  # how late RSVPs connect to the guest graph
    remove_party_ids: list[str] = Field(default_factory=list)
    move_penalty: int = 500
    time_limit: float = 12.0


class GraphBody(BaseModel):
    problem: Optional[Problem] = None  # defaults to the demo wedding
    explain: Optional[str] = None  # a constraint id, e.g. "rule-002", to trace back to stated facts


class ParseBody(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    problem: Optional[Problem] = None  # defaults to the demo wedding
    use_agent: Optional[bool] = None


def create_app(store: Optional[JobStore] = None, runner: Optional[Runner] = None, frontend_dir: Optional[str] = None) -> FastAPI:
    if store is None:
        store = DynamoStore.from_env() if os.environ.get("JOBS_TABLE") else MemoryStore()
    if runner is None:
        arn = os.environ.get("STATE_MACHINE_ARN")
        runner = StepFunctionsRunner(arn) if arn else LocalRunner(store)

    app = FastAPI(title="Shaadi Seating Solver", version="1.0.0")
    origins = [o for o in os.environ.get("CORS_ORIGINS", "").split(",") if o]
    if origins:  # only needed when the frontend is served from a different origin in local dev
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "runner": runner.name, "agent": "strands" if agent_enabled() else "rules"}

    @app.get("/api/demo")
    def demo() -> dict:
        return {
            "problem": build_demo_problem().model_dump(mode="json"),
            "late_party": demo_late_party().model_dump(mode="json"),
            "late_relations": [r.model_dump(mode="json") for r in demo_late_relations()],
        }

    @app.post("/api/graph")
    def graph(body: GraphBody) -> dict:
        """The guest knowledge graph, the rules that fired, and (optionally) why a constraint exists."""
        problem, report = apply_rules(body.problem or build_demo_problem())
        out = {"graph": GuestGraph.build(problem).to_dict(), "inference": report}
        if body.explain:
            out["explanation"] = explain_constraint(problem, body.explain)
        return out

    def _submit(request: dict, mode: str) -> dict:
        job_id = new_job_id()
        store.create(job_id, mode=mode, step="queued")
        try:
            runner.submit(job_id, request)
        except Exception as e:  # noqa: BLE001
            store.update(job_id, status="FAILED", step="start", error=f"Could not start the job: {e}")
            raise HTTPException(status_code=502, detail=f"Could not start the job: {e}") from e
        return {"job_id": job_id, "runner": runner.name}

    @app.post("/api/solve", status_code=202)
    def solve_endpoint(body: SolveBody) -> dict:
        req = SolveRequest(mode="solve", problem=body.problem, time_limit=body.time_limit)
        return _submit(req.model_dump(mode="json"), "solve")

    @app.post("/api/resolve", status_code=202)
    def resolve_endpoint(body: ResolveBody) -> dict:
        req = SolveRequest(
            mode="resolve",
            problem=body.problem,
            previous=body.previous,
            add_parties=body.add_parties,
            add_relations=body.add_relations,
            remove_party_ids=body.remove_party_ids,
            move_penalty=body.move_penalty,
            time_limit=body.time_limit,
        )
        return _submit(req.model_dump(mode="json"), "resolve")

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        job = store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown job")
        return job

    @app.post("/api/parse")
    def parse(body: ParseBody) -> dict:
        problem = body.problem or build_demo_problem()
        return parse_request(body.text, problem, body.use_agent).to_dict()

    if frontend_dir and Path(frontend_dir).is_dir():
        app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")
    return app
