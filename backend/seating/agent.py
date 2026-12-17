"""Natural-language rules via a Strands Agent (AWS open source) on Amazon Bedrock.

The planner types: "Keep Mama ji and Fufa ji apart, and Dadi Savitri needs
somewhere warm". A Strands agent with two tools turns that into constraints:

    search_guests(query)   -> finds guest / household ids on the real guest list
    add_constraint(...)    -> validates and records one rule

The agent never invents ids: it has to look people up, and add_constraint
rejects anything that doesn't resolve, which the model sees and can correct.

When the agent isn't available (no AWS credentials, no Bedrock model access,
SEATING_AGENT=off) or it fails, parse_request() falls back to the rule-based
parser in nlp.py, so the app still works offline. The response says which one
answered ("source": "strands" or "rules").
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

from .models import Constraint, Problem
from .nlp import ParseResult, Resolver, parse_rules

ALLOWED_KINDS = ("separate", "together", "warm", "pin", "accessible", "cold_sensitive")

SYSTEM_PROMPT = """You turn a wedding planner's seating requests into structured constraints.

Rules:
- Always call search_guests to find the real guest or household id before using a name. Never invent ids.
- Call add_constraint once per rule. kinds:
    separate        two people/households must NOT share a table (needs subject + other)
    together        two people/households should sit together (needs subject + other)
    warm            subject should get a warm table
    cold_sensitive  subject must stay away from doors/draughts
    accessible      subject uses a wheelchair and needs an aisle table with extra space
    pin             subject must sit at a specific table, e.g. T12 (needs table)
- If a name matches several guests and the request doesn't say which, do NOT guess:
  add nothing for that rule and ask the planner to clarify in your final reply.
- If add_constraint returns an error, read it and try once more or explain.
- Finish with one short plain sentence saying what you set up. No markdown.
"""


def agent_enabled() -> bool:
    mode = os.environ.get("SEATING_AGENT", "auto").lower()
    if mode == "off":
        return False
    if mode == "on":
        return True
    # auto: use the agent when running on AWS, or locally when credentials are present.
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return True
    try:
        import boto3

        return boto3.Session().get_credentials() is not None
    except Exception:  # noqa: BLE001
        return False


def make_tools(problem: Problem, sink: list[Constraint]) -> list[Any]:
    """Builds the two Strands tools, closed over this request's guest list."""
    from strands import tool

    resolver = Resolver(problem)
    existing = len(problem.constraints)
    tables = problem.table_map()

    @tool
    def search_guests(query: str) -> str:
        """Find guests and households on the guest list by name.

        Args:
            query: A name or nickname, e.g. "Mama ji", "Verma", "Dadi Savitri".
        """
        hits = resolver.search(query)
        if not hits:
            return json.dumps({"matches": [], "note": "No one matches that name."})
        return json.dumps({"matches": hits})

    @tool
    def add_constraint(kind: str, subject_id: str, other_id: str = "", table: str = "", hard: bool = True, note: str = "") -> str:
        """Record one seating rule.

        Args:
            kind: One of separate, together, warm, cold_sensitive, accessible, pin.
            subject_id: Guest id (g...) or household id (p...) from search_guests.
            other_id: Second guest/household id; required for separate and together.
            table: Table id such as T12; required for pin.
            hard: True if the rule is mandatory, False if it is only a preference.
            note: Short human-readable description of the rule.
        """
        if kind not in ALLOWED_KINDS:
            return f"error: kind must be one of {', '.join(ALLOWED_KINDS)}"
        if problem.resolve_party(subject_id) is None:
            return f"error: '{subject_id}' is not a guest or household id. Use search_guests first."
        if kind in ("separate", "together"):
            if not other_id or problem.resolve_party(other_id) is None:
                return f"error: '{other_id}' is not a guest or household id. Use search_guests first."
            if problem.resolve_party(subject_id) == problem.resolve_party(other_id):
                return "error: both are in the same household, so this rule cannot apply."
        if kind == "pin" and table not in tables:
            return f"error: table '{table}' does not exist."
        c = Constraint(
            id=f"nl-{existing + len(sink) + 1}",
            kind=kind,  # type: ignore[arg-type]
            a=subject_id,
            b=other_id or None,
            table=table or None,
            hard=bool(hard),
            note=note or f"{kind}: {subject_id} {other_id}".strip(),
            source="nl",
        )
        sink.append(c)
        return f"ok: recorded {kind} rule {c.id}"

    return [search_guests, add_constraint]


def build_agent(problem: Problem, sink: list[Constraint]) -> Any:
    from strands import Agent
    from strands.models import BedrockModel

    model_id: Optional[str] = os.environ.get("BEDROCK_MODEL_ID")
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    model = BedrockModel(model_id=model_id, region_name=region) if model_id else BedrockModel(region_name=region)
    return Agent(model=model, system_prompt=SYSTEM_PROMPT, tools=make_tools(problem, sink), callback_handler=None)


def parse_with_agent(text: str, problem: Problem) -> ParseResult:
    sink: list[Constraint] = []
    agent = build_agent(problem, sink)
    reply = agent(text)
    return ParseResult(constraints=sink, source="strands", message=str(reply).strip())


def parse_request(text: str, problem: Problem, use_agent: Optional[bool] = None) -> ParseResult:
    """Strands agent if available, otherwise (or on any failure) the rule-based parser."""
    problem = problem.normalized()
    want = agent_enabled() if use_agent is None else use_agent
    if want:
        try:
            return parse_with_agent(text, problem)
        except Exception as e:  # noqa: BLE001 - never let the agent take the app down
            res = parse_rules(text, problem)
            res.agent_error = f"{type(e).__name__}: {str(e)[:200]}"
            return res
    return parse_rules(text, problem)
