"""Rule-based natural-language constraint parser.

This is the offline fallback for the Strands agent in agent.py: it understands
the common phrasings a wedding planner actually types, resolves names against
the guest list, and refuses to guess when a name is ambiguous.

    "Keep Mama ji and Fufa ji at separate tables"
    "Seat the Verma household with the Agarwal household"
    "Dadi Savitri Sharma must sit somewhere warm"
    "Kamla Joshi uses a wheelchair"
    "Put the Mehta household at table 12"
    "Keep Ramesh Iyer away from the door"
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .models import Constraint, Problem

_STOP = {
    "the", "a", "an", "and", "ji", "mr", "mrs", "ms", "dr", "family", "families", "household", "households",
    "side", "of", "my", "our", "his", "her", "their", "with", "from", "to", "at", "uncle", "aunty", "aunt",
}
_FAMILY_WORDS = re.compile(r"\b(family|families|household|households|side|elders)\b", re.I)


def _tokens(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _STOP]


@dataclass
class Resolution:
    ref: Optional[str] = None  # guest id or party id
    label: str = ""
    problem: str = ""  # why it could not be resolved
    candidates: list[str] = field(default_factory=list)


class Resolver:
    """Maps a phrase like "Mama ji" or "the Verma household" to a guest or party id."""

    def __init__(self, problem: Problem) -> None:
        self.problem = problem
        self.guests = [(g.id, g.name, set(_tokens(g.name)), p.id) for p in problem.parties for g in p.guests]
        self.parties = [(p.id, p.name, set(_tokens(p.name))) for p in problem.parties]

    def search(self, query: str, limit: int = 8) -> list[dict]:
        """Loose search used by the agent's tool: best partial token matches first."""
        toks = set(_tokens(query))
        if not toks:
            return []
        scored: list[tuple[float, dict]] = []
        for gid, name, gt, pid in self.guests:
            hit = len(toks & gt)
            if hit:
                scored.append((hit / len(toks) + (0.5 if toks <= gt else 0), {"type": "guest", "id": gid, "name": name, "household_id": pid}))
        for pid, name, pt in self.parties:
            hit = len(toks & pt)
            if hit:
                scored.append((hit / len(toks) + (0.4 if toks <= pt else 0) - 0.01, {"type": "household", "id": pid, "name": name}))
        scored.sort(key=lambda s: -s[0])
        return [d for _, d in scored[:limit]]

    def resolve(self, phrase: str) -> Resolution:
        toks = set(_tokens(phrase))
        if not toks:
            return Resolution(problem=f"I couldn't tell who '{phrase.strip()}' is.")
        wants_family = bool(_FAMILY_WORDS.search(phrase))
        pm = self.problem.party_map()
        guest_hits = [(gid, name, pid) for gid, name, gt, pid in self.guests if toks <= gt]
        party_hits = [(pid, name) for pid, name, pt in self.parties if toks <= pt]

        exact_parties = [(pid, name) for pid, name, pt in self.parties if pt == toks]
        if wants_family and len(exact_parties) == 1:
            return Resolution(ref=exact_parties[0][0], label=exact_parties[0][1])
        if wants_family:
            if len(party_hits) == 1:
                return Resolution(ref=party_hits[0][0], label=party_hits[0][1])
            if len(party_hits) > 1:
                return Resolution(problem=f"'{phrase.strip()}' matches {len(party_hits)} households.", candidates=[n for _, n in party_hits[:5]])
        if len(guest_hits) == 1:
            return Resolution(ref=guest_hits[0][0], label=guest_hits[0][1])
        if len(guest_hits) > 1:
            parties_of_hits = {pid for _, _, pid in guest_hits}
            if len(parties_of_hits) == 1:
                pid = next(iter(parties_of_hits))
                return Resolution(ref=pid, label=pm[pid].name)
            return Resolution(
                problem=f"'{phrase.strip()}' matches {len(guest_hits)} guests. Please be more specific.",
                candidates=[n for _, n, _ in guest_hits[:5]],
            )
        if len(party_hits) == 1:
            return Resolution(ref=party_hits[0][0], label=party_hits[0][1])
        if len(party_hits) > 1:
            return Resolution(problem=f"'{phrase.strip()}' matches {len(party_hits)} households.", candidates=[n for _, n in party_hits[:5]])
        return Resolution(problem=f"I couldn't find anyone called '{phrase.strip()}' on the guest list.")


# ---- patterns ---------------------------------------------------------------------------------
_DR = r"(?:the\s+)?(?:door|doors|draught|draft|entrance|windows?|exit)"
_PIN = re.compile(r"^(?:please\s+)?(?:put|seat|place|pin|keep)\s+(?P<a>.+?)\s+(?:at|on|in)\s+table\s+t?0*(?P<n>\d+)\s*$", re.I)
_COLD = [
    re.compile(rf"^(?:please\s+)?(?:keep|seat|put|place)\s+(?P<a>.+?)\s+away\s+from\s+{_DR}\s*$", re.I),
    re.compile(r"^(?P<a>.+?)\s+(?:feels?|gets?|is\s+sensitive\s+to)\s+(?:the\s+)?(?:cold|draught|draft)\s*$", re.I),
]
_CHAIR = re.compile(r"^(?P<a>.+?)\s+(?:uses|is\s+in|is\s+on|needs|will\s+bring|is\s+bringing|has)\s+a\s+wheelchair(?:\s+access)?\s*$", re.I)
_WARM = [
    re.compile(
        r"^(?P<a>.+?)\s+(?:needs?|must|should|has\s+to|have\s+to|wants?|would\s+like)\s+(?:to\s+)?(?:be\s+)?(?:seated\s+|sit\s+)?"
        r"(?:somewhere\s+|at\s+a\s+table\s+|a\s+table\s+)?(?:warm|near\s+a\s+heater|by\s+a\s+heater|close\s+to\s+a\s+heater|near\s+the\s+heater)\s*$",
        re.I,
    ),
    re.compile(r"^(?:please\s+)?(?:keep|seat|put|place)\s+(?P<a>.+?)\s+(?:somewhere\s+warm|near\s+a\s+heater|by\s+a\s+heater|in\s+the\s+warm(?:\s+zone)?)\s*$", re.I),
]
_APART = r"(?:apart|separate(?:ly)?|at\s+(?:different|separate)\s+tables?|far\s+apart|away\s+from\s+each\s+other)"
_SEPARATE = [
    re.compile(rf"^(?:please\s+)?(?:keep|seat|put|place)\s+(?P<a>.+?)\s+(?:and|&|from|away\s+from)\s+(?P<b>.+?)\s+{_APART}\s*$", re.I),
    re.compile(r"^(?:please\s+)?(?:separate|split)\s+(?P<a>.+?)\s+(?:and|&|from)\s+(?P<b>.+?)\s*$", re.I),
    re.compile(
        r"^(?P<a>.+?)\s+(?:and|&)\s+(?P<b>.+?)\s+(?:must\s+not|should\s+not|mustn'?t|shouldn'?t|cannot|can'?t)\s+(?:sit|be\s+seated|be)\s+"
        r"(?:together|at\s+the\s+same\s+table|near\s+each\s+other|next\s+to\s+each\s+other)\s*$",
        re.I,
    ),
    re.compile(
        r"^(?P<a>.+?)\s+(?:must\s+not|should\s+not|mustn'?t|shouldn'?t|cannot|can'?t)\s+(?:sit|be\s+seated|be)\s+"
        r"(?:with|near|next\s+to|beside|at\s+the\s+same\s+table\s+(?:as|with))\s+(?P<b>.+?)\s*$",
        re.I,
    ),
    re.compile(r"^(?:please\s+)?keep\s+(?P<a>.+?)\s+away\s+from\s+(?P<b>.+?)\s*$", re.I),
]
_TOGETHER = [
    re.compile(r"^(?:please\s+)?(?:seat|put|place|keep)\s+(?P<a>.+?)\s+(?:with|next\s+to|near|beside|together\s+with|alongside|close\s+to|at\s+the\s+same\s+table\s+as)\s+(?P<b>.+?)\s*$", re.I),
    re.compile(r"^(?:please\s+)?(?:seat|put|place|keep)\s+(?P<a>.+?)\s+(?:and|&)\s+(?P<b>.+?)\s+together\s*$", re.I),
    re.compile(
        r"^(?P<a>.+?)\s+(?:and|&)\s+(?P<b>.+?)\s+(?:should|must|want\s+to|wants\s+to|would\s+like\s+to)\s+(?:sit|be\s+seated|be)\s+"
        r"(?:together|at\s+the\s+same\s+table|near\s+each\s+other)\s*$",
        re.I,
    ),
]


@dataclass
class ParseResult:
    constraints: list[Constraint] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)  # {"text", "reason", "candidates"}
    source: str = "rules"
    message: str = ""
    agent_error: str = ""

    def to_dict(self) -> dict:
        return {
            "constraints": [c.model_dump(mode="json") for c in self.constraints],
            "unresolved": self.unresolved,
            "source": self.source,
            "message": self.message,
            "agent_error": self.agent_error,
        }


def _sentences(text: str) -> list[str]:
    parts = re.split(r"[.;\n]+|\band also\b|\bplus\b", text, flags=re.I)
    return [p.strip(" ,!?") for p in parts if p.strip(" ,!?")]


def _first(patterns: list[re.Pattern[str]], s: str) -> Optional[re.Match[str]]:
    for p in patterns:
        m = p.match(s)
        if m:
            return m
    return None


def parse_rules(text: str, problem: Problem) -> ParseResult:
    res = ParseResult(source="rules")
    resolver = Resolver(problem)
    existing = len(problem.constraints)

    def cid() -> str:
        return f"nl-{existing + len(res.constraints) + 1}"

    def need(phrase: str, sentence: str) -> Optional[Resolution]:
        r = resolver.resolve(phrase)
        if r.ref is None:
            res.unresolved.append({"text": sentence, "reason": r.problem, "candidates": r.candidates})
            return None
        return r

    for s in _sentences(text):
        hard_word = bool(re.search(r"\b(must|has\s+to|have\s+to|needs?)\b", s, re.I))
        m = _PIN.match(s)
        if m:
            a = need(m["a"], s)
            if a:
                tid = f"T{int(m['n']):02d}"
                if tid not in problem.table_map():
                    res.unresolved.append({"text": s, "reason": f"There is no table {tid}.", "candidates": []})
                else:
                    res.constraints.append(Constraint(id=cid(), kind="pin", a=a.ref, table=tid, hard=True, note=f"Seat {a.label} at {tid}", source="nl"))
            continue
        m = _first(_COLD, s)
        if m:
            a = need(m["a"], s)
            if a:
                res.constraints.append(Constraint(id=cid(), kind="cold_sensitive", a=a.ref, hard=True, note=f"Keep {a.label} out of the draught", source="nl"))
            continue
        m = _CHAIR.match(s)
        if m:
            a = need(m["a"], s)
            if a:
                res.constraints.append(Constraint(id=cid(), kind="accessible", a=a.ref, hard=True, note=f"{a.label} uses a wheelchair: needs an aisle table and extra space", source="nl"))
            continue
        m = _first(_WARM, s)
        if m:
            a = need(m["a"], s)
            if a:
                res.constraints.append(Constraint(id=cid(), kind="warm", a=a.ref, hard=hard_word, note=f"Seat {a.label} somewhere warm", source="nl"))
            continue
        m = _first(_SEPARATE, s)
        if m:
            a, b = need(m["a"], s), need(m["b"], s)
            if a and b:
                if problem.resolve_party(a.ref) == problem.resolve_party(b.ref):
                    res.unresolved.append({"text": s, "reason": f"{a.label} and {b.label} are in the same household, so they can't be separated.", "candidates": []})
                else:
                    res.constraints.append(Constraint(id=cid(), kind="separate", a=a.ref, b=b.ref, hard=True, note=f"Keep {a.label} and {b.label} at separate tables", source="nl"))
            continue
        m = _first(_TOGETHER, s)
        if m:
            a, b = need(m["a"], s), need(m["b"], s)
            if a and b:
                res.constraints.append(Constraint(id=cid(), kind="together", a=a.ref, b=b.ref, hard=hard_word, note=f"Seat {a.label} with {b.label}", source="nl"))
            continue
        res.unresolved.append({"text": s, "reason": "I didn't understand that rule. Try 'Keep X and Y apart', 'Seat X with Y', 'X needs somewhere warm', 'X uses a wheelchair' or 'Put X at table 12'.", "candidates": []})

    if res.constraints:
        res.message = f"Understood {len(res.constraints)} rule{'s' if len(res.constraints) != 1 else ''}."
    elif not res.unresolved:
        res.message = "Nothing to add."
    return res
