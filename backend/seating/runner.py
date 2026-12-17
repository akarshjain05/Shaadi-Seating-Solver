"""How a job gets started: in-process thread locally, Step Functions on AWS."""
from __future__ import annotations

import json
import threading
from typing import Any, Protocol

from .pipeline import run_local
from .store import JobStore


class Runner(Protocol):
    name: str

    def submit(self, job_id: str, request: dict) -> None: ...


class LocalRunner:
    """Runs the pipeline on a background thread, same steps as the state machine."""

    name = "local"

    def __init__(self, store: JobStore) -> None:
        self.store = store

    def submit(self, job_id: str, request: dict) -> None:
        threading.Thread(target=run_local, args=(job_id, request, self.store), daemon=True, name=f"job-{job_id}").start()


class StepFunctionsRunner:
    """Starts an execution of the solve state machine (validate -> solve -> explain)."""

    name = "stepfunctions"

    def __init__(self, state_machine_arn: str, client: Any = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("stepfunctions")
        self.arn = state_machine_arn
        self.client = client

    def submit(self, job_id: str, request: dict) -> None:
        self.client.start_execution(
            stateMachineArn=self.arn,
            name=job_id,
            input=json.dumps({"job_id": job_id, "request": request}, separators=(",", ":")),
        )
