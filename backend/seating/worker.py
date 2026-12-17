"""Lambda entry point for the Step Functions tasks.

The state machine invokes this one function with {"step": ..., "state": {...}}
and uses the returned dict as the next state. See statemachine/solve.asl.json.
"""
from __future__ import annotations

from typing import Any, Optional

from . import pipeline
from .store import DynamoStore, JobStore

_store: Optional[JobStore] = None


def _get_store() -> JobStore:
    global _store
    if _store is None:
        _store = DynamoStore.from_env()
    return _store


def handler(event: dict[str, Any], context: Any = None, store: Optional[JobStore] = None) -> dict[str, Any]:
    store = store or _get_store()
    step = event["step"]
    state = event["state"]
    if step == "validate":
        return pipeline.step_validate(state, store)
    if step == "solve":
        return pipeline.step_solve(state, event.get("variant", "primary"), store)
    if step == "explain":
        return pipeline.step_explain(state, store)
    if step == "fail":
        return pipeline.step_fail(state, event.get("error"), store)
    raise ValueError(f"Unknown step: {step}")
