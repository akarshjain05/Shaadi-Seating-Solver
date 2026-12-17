"""A tiny Amazon States Language interpreter, just enough to run statemachine/solve.asl.json.

It implements the subset the state machine uses: Task (lambda:invoke) with Parameters /
ResultSelector / ResultPath / OutputPath / Catch, Choice (BooleanEquals, StringEquals),
Parallel, Succeed and Fail. Lambda invocations are routed to the real worker handler, so
a test that passes here has exercised the actual wiring between the ASL and the code.
It is not a full ASL implementation (no Map, Wait, intrinsics) and is not a substitute
for a real Step Functions run: it exists to catch path/shape mistakes before deploying.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable

ASL_PATH = Path(__file__).resolve().parents[2] / "statemachine" / "solve.asl.json"


class StateMachineFailed(Exception):
    def __init__(self, error: str, cause: str):
        super().__init__(f"{error}: {cause}")
        self.error, self.cause = error, cause


def load_definition(substitutions: dict[str, str]) -> dict:
    text = ASL_PATH.read_text()
    for k, v in substitutions.items():
        text = text.replace("${" + k + "}", v)
    assert "${" not in text, "unresolved substitution in the ASL"
    return json.loads(text)


def _path(doc: Any, path: str) -> Any:
    if path == "$":
        return doc
    assert path.startswith("$."), path
    cur = doc
    for part in path[2:].split("."):
        cur = cur[part]
    return cur


def _set_path(doc: Any, path: str, value: Any) -> Any:
    if path == "$":
        return value
    out = copy.deepcopy(doc) if isinstance(doc, dict) else {}
    cur = out
    parts = path[2:].split(".")
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value
    return out


def _resolve(template: Any, context: Any) -> Any:
    """Parameters / ResultSelector semantics: keys ending in '.$' are JSONPath lookups."""
    if isinstance(template, dict):
        out = {}
        for k, v in template.items():
            if k.endswith(".$"):
                assert isinstance(v, str) and v.startswith("$"), f"only JSONPath values are supported: {k}={v}"
                out[k[:-2]] = _path(context, v)
            else:
                out[k] = _resolve(v, context)
        return out
    if isinstance(template, list):
        return [_resolve(x, context) for x in template]
    return template


def run(definition: dict, state_input: dict, invoke: Callable[[dict], Any], trace: list[str] | None = None) -> Any:
    states = definition["States"]
    name = definition["StartAt"]
    data = copy.deepcopy(state_input)
    # Step Functions limits the payload passed between states to 256 KiB.
    while True:
        if trace is not None:
            trace.append(name)
        assert len(json.dumps(data).encode()) < 256 * 1024, f"state payload too large at {name}"
        st = states[name]
        t = st["Type"]
        if t == "Succeed":
            return data
        if t == "Fail":
            raise StateMachineFailed(st.get("Error", ""), st.get("Cause", ""))
        if t == "Choice":
            nxt = st.get("Default")
            for rule in st["Choices"]:
                val = _path(data, rule["Variable"])
                if ("BooleanEquals" in rule and val == rule["BooleanEquals"]) or ("StringEquals" in rule and val == rule["StringEquals"]):
                    nxt = rule["Next"]
                    break
            name = nxt
            continue
        try:
            if t == "Task":
                assert st["Resource"] == "arn:aws:states:::lambda:invoke"
                params = _resolve(st.get("Parameters", {}), data)
                payload = json.loads(json.dumps(params["Payload"]))  # Lambda gets JSON, not live objects
                raw = {"Payload": json.loads(json.dumps(invoke(payload))), "StatusCode": 200}
                result = _resolve(st["ResultSelector"], raw) if "ResultSelector" in st else raw
                new = data if ("ResultPath" in st and st["ResultPath"] is None) else _set_path(data, st.get("ResultPath", "$"), result)
                data = _path(new, st["OutputPath"]) if "OutputPath" in st else new
            elif t == "Parallel":
                outs = [run({"StartAt": b["StartAt"], "States": b["States"]}, data, invoke, trace) for b in st["Branches"]]
                new = _set_path(data, st.get("ResultPath", "$"), outs)
                data = _path(new, st["OutputPath"]) if "OutputPath" in st else new
            else:
                raise AssertionError(f"unsupported state type {t}")
        except StateMachineFailed:
            raise
        except Exception as e:  # noqa: BLE001 - emulate Catch
            catchers = st.get("Catch") or []
            if not catchers:
                raise
            c = catchers[0]
            err = {"Error": type(e).__name__, "Cause": json.dumps({"errorMessage": str(e)})}
            data = _set_path(data, c["ResultPath"], err) if c.get("ResultPath") else data
            name = c["Next"]
            continue
        if st.get("End"):
            return data
        name = st["Next"]
