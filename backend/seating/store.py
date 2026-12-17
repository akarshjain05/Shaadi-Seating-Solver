"""Job storage: an in-memory dict for local runs, DynamoDB on AWS.

Both expose the same three calls (create / update / get), so the pipeline code
is identical in both places. Results are stored as JSON *strings* because
DynamoDB's SDK rejects Python floats.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Optional, Protocol

JOB_TTL_SECONDS = 24 * 3600


class JobStore(Protocol):
    def create(self, job_id: str, **fields: Any) -> None: ...
    def update(self, job_id: str, **fields: Any) -> None: ...
    def get(self, job_id: str) -> Optional[dict]: ...


def _public(raw: dict) -> dict:
    """Shape a stored record the way the API returns it."""
    out: dict[str, Any] = {
        "job_id": raw["job_id"],
        "status": raw.get("status", "QUEUED"),
        "step": raw.get("step", ""),
        "mode": raw.get("mode", ""),
        "created_at": float(raw.get("created_at", 0)),
        "updated_at": float(raw.get("updated_at", 0)),
    }
    if raw.get("error"):
        out["error"] = raw["error"]
    if raw.get("errors_json"):
        out["errors"] = json.loads(raw["errors_json"])
    if raw.get("result_json"):
        out["result"] = json.loads(raw["result_json"])
    return out


def _prepare(fields: dict[str, Any]) -> dict[str, Any]:
    """Serialise structured fields into the string columns we actually store."""
    f = dict(fields)
    if "result" in f:
        f["result_json"] = json.dumps(f.pop("result"), separators=(",", ":"))
    if "errors" in f:
        f["errors_json"] = json.dumps(f.pop("errors"), separators=(",", ":"))
    return f


class MemoryStore:
    def __init__(self) -> None:
        self._data: dict[str, dict] = {}
        self._lock = threading.Lock()

    def create(self, job_id: str, **fields: Any) -> None:
        now = time.time()
        with self._lock:
            self._data[job_id] = {"job_id": job_id, "status": "QUEUED", "created_at": now, "updated_at": now, **_prepare(fields)}

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            rec = self._data.setdefault(job_id, {"job_id": job_id, "created_at": time.time()})
            rec.update(_prepare(fields))
            rec["updated_at"] = time.time()

    def get(self, job_id: str) -> Optional[dict]:
        with self._lock:
            rec = self._data.get(job_id)
            return _public(dict(rec)) if rec else None


class DynamoStore:
    """One table, partition key `job_id`, TTL attribute `expires_at`."""

    def __init__(self, table_name: str, table: Any = None) -> None:
        if table is None:
            import boto3  # imported lazily so local runs don't need AWS configured

            table = boto3.resource("dynamodb").Table(table_name)
        self.table = table

    @classmethod
    def from_env(cls) -> "DynamoStore":
        return cls(os.environ["JOBS_TABLE"])

    def create(self, job_id: str, **fields: Any) -> None:
        now = int(time.time())
        item = {"job_id": job_id, "status": "QUEUED", "created_at": now, "updated_at": now, "expires_at": now + JOB_TTL_SECONDS}
        item.update(_prepare(fields))
        self.table.put_item(Item=item)

    def update(self, job_id: str, **fields: Any) -> None:
        f = _prepare(fields)
        f["updated_at"] = int(time.time())
        names = {f"#k{i}": k for i, k in enumerate(f)}
        values = {f":v{i}": v for i, v in enumerate(f.values())}
        expr = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(f)))
        self.table.update_item(
            Key={"job_id": job_id},
            UpdateExpression=expr,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def get(self, job_id: str) -> Optional[dict]:
        resp = self.table.get_item(Key={"job_id": job_id})
        item = resp.get("Item")
        return _public(item) if item else None
