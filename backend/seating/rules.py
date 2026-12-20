"""Rule engine: knowledge graph -> inferred relations -> solver constraints.

Two stages, both forward chaining:

1. Inference rules (I1-I4) grow the graph until nothing new can be derived,
   e.g. "my parent's sibling's child is my cousin".
2. Constraint rules (R1-R8) read the grown graph and emit Constraint objects
   (source="rule") for the CP-SAT solver: hard together/apart rules, soft
   affinity rewards and penalties, and "don't seat anyone among strangers".

Every derived fact and constraint records `derived_from`: the rule id followed
by the ids of the facts that fired it. That chain is what lets the app answer
"why is Fufa ji at T14?".

Rules can be switched off per wedding with `policy.rules_off`, and their
weights live on Policy, so a planner can tune them without code changes.

apply_rules() is idempotent: it drops earlier rule output before deriving
again, so it is safe to run on a problem that already went through it (as a
re-plan does).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from .kg import GuestGraph, is_symmetric, pair
from .models import Constraint, Problem, Relation


@dataclass(frozen=True)
class Rule:
    id: str
    stage: str  # "inference" | "constraint"
    name: str
    description: str


RULES: list[Rule] = [
    Rule("I1", "inference", "Siblings of siblings", "sibling(A,B) and sibling(B,C) => sibling(A,C)"),
    Rule("I2", "inference", "Same parent, siblings", "parent_of(P,A) and parent_of(P,B) => sibling(A,B)"),
    Rule("I3", "inference", "Spouse's sibling is an in-law", "spouse(A,B) and sibling(B,C) => in_law(A,C)"),
    Rule("I4", "inference", "Parents' siblings' children are cousins", "parent_of(P,A), sibling(P,Q), parent_of(Q,B) => cousin(A,B)"),
    Rule("R1", "constraint", "Spouses sit together", "spouse(A,B) in different households => together(A,B), hard"),
    Rule("R2", "constraint", "Young children sit with a parent", "parent_of(P,C), C is a child => together(P,C), hard"),
    Rule("R3", "constraint", "A feud keeps people apart", "feud(A,B) => separate(A,B), hard"),
    Rule("R4", "constraint", "A feud spills over to close family", "feud(A,B) and (spouse|sibling)(B,C) => avoid(A,C), soft penalty"),
    Rule("R5", "constraint", "Exes sit apart", "ex(A,B) => separate(A,B), hard"),
    Rule("R6", "constraint", "Relations and shared roots pull together", "affinity(P,Q) from the graph => reward sharing a table, soft"),
    Rule("R7", "constraint", "Language buddy", "guest speaks no common language => at least one table-mate who speaks theirs, soft (strong)"),
    Rule("R8", "constraint", "No household among strangers", "household with known peers => at least one at its table, soft"),
]
RULE_MAP = {r.id: r for r in RULES}

_MAX_ROUNDS = 10


class _Facts:
    """Relation store with symmetric-aware lookup."""

    def __init__(self, relations: list[Relation]) -> None:
        self.rels: list[Relation] = []
        self._keys: set[tuple[str, str, str]] = set()
        self._out: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)  # (kind, x) -> [(y, rel id)]
        self._n = 0
        for r in relations:
            self.add(r)

    def key(self, kind: str, a: str, b: str) -> tuple[str, str, str]:
        if is_symmetric(kind):
            a, b = pair(a, b)
        return (kind, a, b)

    def has(self, kind: str, a: str, b: str) -> bool:
        return self.key(kind, a, b) in self._keys

    def add(self, r: Relation) -> bool:
        k = self.key(r.kind, r.a, r.b)
        if r.a == r.b or k in self._keys:
            return False
        self._keys.add(k)
        self.rels.append(r)
        self._out[(r.kind, r.a)].append((r.b, r.id))
        if is_symmetric(r.kind):
            self._out[(r.kind, r.b)].append((r.a, r.id))
        else:
            self._out[("~" + r.kind, r.b)].append((r.a, r.id))  # reverse index, e.g. children -> parents
        return True

    def nbrs(self, kind: str, x: str) -> list[tuple[str, str]]:
        return list(self._out.get((kind, x), []))

    def of_kind(self, kind: str) -> list[Relation]:
        return [r for r in self.rels if r.kind == kind]

    def derive(self, kind: str, a: str, b: str, rule: str, because: list[str]) -> bool:
        if a == b or self.has(kind, a, b):
            return False
        self._n += 1
        return self.add(Relation(id=f"inf-{self._n:03d}", kind=kind, a=a, b=b, source="inferred",  # type: ignore[arg-type]
                                 derived_from=[rule, *because], note=RULE_MAP[rule].name))


def _infer(facts: _Facts, off: set[str], tally: dict[str, list[str]]) -> None:
    def fire(kind: str, a: str, b: str, rule: str, because: list[str]) -> bool:
        if facts.derive(kind, a, b, rule, because):
            tally[rule].append(facts.rels[-1].id)
            return True
        return False

    for _ in range(_MAX_ROUNDS):
        changed = False
        snapshot = list(facts.rels)
        for r in snapshot:
            if r.kind == "sibling" and "I1" not in off:
                for end, other in ((r.a, r.b), (r.b, r.a)):
                    for c, rid in facts.nbrs("sibling", other):
                        changed |= fire("sibling", end, c, "I1", [r.id, rid])
            if r.kind == "parent_of" and "I2" not in off:
                for c, rid in facts.nbrs("parent_of", r.a):
                    changed |= fire("sibling", r.b, c, "I2", [r.id, rid])
            if r.kind == "spouse" and "I3" not in off:
                for end, other in ((r.a, r.b), (r.b, r.a)):
                    for c, rid in facts.nbrs("sibling", other):
                        changed |= fire("in_law", end, c, "I3", [r.id, rid])
            if r.kind == "parent_of" and "I4" not in off:
                for q, sid in facts.nbrs("sibling", r.a):
                    for kid, pid in facts.nbrs("parent_of", q):
                        changed |= fire("cousin", r.b, kid, "I4", [r.id, sid, pid])
        if not changed:
            break


def apply_rules(problem: Problem) -> tuple[Problem, dict[str, Any]]:
    """Returns (problem with inferred relations + rule constraints, report)."""
    pol = problem.policy
    off = set(pol.rules_off)
    base_rels = [r for r in problem.relations if r.source != "inferred"]
    base_cons = [c for c in problem.constraints if c.source != "rule"]
    tally: dict[str, list[str]] = defaultdict(list)
    skipped: list[dict] = []

    facts = _Facts(base_rels)
    _infer(facts, off, tally)
    rels = facts.rels

    out = problem.model_copy(update={"relations": rels, "constraints": base_cons})
    g = GuestGraph.build(out, rels)
    pm = out.party_map()
    names = {gu.id: gu.name for p in out.parties for gu in p.guests} | {p.id: p.name for p in out.parties}

    # What the planner already said, so rules don't repeat it.
    stated: dict[tuple[str, str, str], str] = {}
    for c in base_cons:
        if c.b and c.kind in ("separate", "together"):
            pa, pb = out.resolve_party(c.a), out.resolve_party(c.b)
            if pa and pb:
                stated[(c.kind + ("!" if c.hard else "?"),) + pair(pa, pb)] = c.id

    derived: list[Constraint] = []
    n = 0

    def emit(rule: str, kind: str, a: str, b: str | None, *, hard: bool, because: list[str], note: str,
             weight: int | None = None, group: list[str] | None = None) -> None:
        nonlocal n
        pa = g.party_of(a)
        pb = g.party_of(b) if b else None
        if kind in ("separate", "together", "affinity") and (pa is None or pb is None):
            return
        if kind in ("separate", "together", "affinity") and pa == pb:
            if kind == "separate":
                skipped.append({"rule": rule, "message": f"{note}: same household, so they can't be split", "because": because})
            return
        if kind in ("separate", "together") and pa and pb:
            for k in (kind + ("!" if hard else "?"), kind + "!"):
                if (k,) + pair(pa, pb) in stated:
                    skipped.append({"rule": rule, "message": f"{note}: already a rule ({stated[(k,) + pair(pa, pb)]})", "because": because})
                    return
            stated[(kind + ("!" if hard else "?"),) + pair(pa, pb)] = f"rule-{n + 1:03d}"
        n += 1
        derived.append(Constraint(id=f"rule-{n:03d}", kind=kind, a=a, b=b, hard=hard, note=note, source="rule",  # type: ignore[arg-type]
                                  weight=weight, group=group or [], derived_from=[rule, *because]))
        tally[rule].append(derived[-1].id)

    def on(rule: str) -> bool:
        return rule not in off

    # R1 spouses, R2 children with a parent
    if on("R1"):
        for r in facts.of_kind("spouse"):
            emit("R1", "together", r.a, r.b, hard=True, because=[r.id], note=f"{names.get(r.a, r.a)} and {names.get(r.b, r.b)} are married")
    if on("R2"):
        guest_age = {gu.id: gu.age_group for p in out.parties for gu in p.guests}
        for r in facts.of_kind("parent_of"):
            if guest_age.get(r.b) == "child":
                emit("R2", "together", r.a, r.b, hard=True, because=[r.id], note=f"{names.get(r.b, r.b)} sits with parent {names.get(r.a, r.a)}")

    # R3 feuds, R5 exes, R4 feud spill-over
    if on("R3"):
        for r in facts.of_kind("feud"):
            emit("R3", "separate", r.a, r.b, hard=True, because=[r.id], note=f"{names.get(r.a, r.a)} and {names.get(r.b, r.b)} don't get along")
    if on("R5"):
        for r in facts.of_kind("ex"):
            emit("R5", "separate", r.a, r.b, hard=True, because=[r.id], note=f"{names.get(r.a, r.a)} and {names.get(r.b, r.b)} are exes")
    if on("R4"):
        spilled: set[tuple[str, str]] = set()
        for r in facts.of_kind("feud"):
            for side, other in ((r.a, r.b), (r.b, r.a)):
                for kin_kind in ("spouse", "sibling"):
                    for c, rid in facts.nbrs(kin_kind, other):
                        pa, pc, po = g.party_of(side), g.party_of(c), g.party_of(other)
                        if not pa or not pc or pc in (pa, po) or pair(pa, pc) in spilled:
                            continue
                        spilled.add(pair(pa, pc))
                        emit("R4", "affinity", side, c, hard=False, weight=-pol.w_feud_spill, because=[r.id, rid],
                             note=f"Keep {names.get(side, side)} away from {names.get(c, c)} ({kin_kind} of {names.get(other, other)})")

    # R6 graph affinity (relations + shared language / hometown), sparsified to top-k per household
    top = g.top_affinities()
    if on("R6"):
        for (a, b), (score, ids) in top.items():
            if ("together!",) + (a, b) in stated:
                continue  # already guaranteed; a soft request stacks with the graph's evidence
            reasons = sorted({k for k, _ in g.party_edges.get((a, b), []) if k in ("sibling", "cousin", "in_law", "friend", "colleague")})
            fa, fb = g.features[a], g.features[b]
            common = set(pol.common_languages)
            reasons += [f"both speak {l}" for l in sorted((fa.languages - common) & (fb.languages - common))]
            reasons += [f"both from {t}" for t in sorted(fa.hometowns & fb.hometowns)]
            emit("R6", "affinity", a, b, hard=False, weight=max(1, round(score * pol.w_affinity)), because=ids,
                 note=f"{pm[a].name} and {pm[b].name}: {', '.join(reasons) or 'related'} (affinity {score:.2f})")

    # R7 language buddy
    if on("R7"):
        common = set(pol.common_languages)
        speakers: dict[str, set[str]] = defaultdict(set)
        for pid, f in g.features.items():
            for lang in f.languages:
                speakers[lang].add(pid)
        for p in out.parties:
            for gu in p.guests:
                if gu.languages and not (set(gu.languages) & common):
                    group = sorted(set().union(*(speakers[l] for l in gu.languages)) - {p.id})
                    if group:
                        emit("R7", "companion", p.id, None, hard=False, weight=2 * pol.w_companion, group=group, because=[gu.id],
                             note=f"{gu.name} speaks only {', '.join(gu.languages)}: seat someone who does at the table")
                    break

    # R8 nobody among strangers
    if on("R8"):
        has_r7 = {c.a for c in derived if c.kind == "companion"}
        nbrs: dict[str, set[str]] = defaultdict(set)
        for a, b in top:
            nbrs[a].add(b)
            nbrs[b].add(a)
        for c in base_cons:  # the planner's own "sit together" partners count as people you know
            if c.kind == "together" and c.b:
                pa, pb = out.resolve_party(c.a), out.resolve_party(c.b)
                if pa and pb and pa != pb:
                    nbrs[pa].add(pb)
                    nbrs[pb].add(pa)
        for pid in sorted(nbrs):
            if pid in has_r7 or pm[pid].pinned_table:
                continue
            emit("R8", "companion", pid, None, hard=False, weight=pol.w_companion, group=sorted(nbrs[pid]), because=[],
                 note=f"{pm[pid].name} should know someone at their table")

    out = out.model_copy(update={"constraints": base_cons + derived})
    report = {
        "rules": [
            {"id": r.id, "stage": r.stage, "name": r.name, "description": r.description,
             "enabled": r.id not in off, "fired": len(tally.get(r.id, [])), "examples": tally.get(r.id, [])[:5]}
            for r in RULES
        ],
        "inferred_relations": sum(1 for r in rels if r.source == "inferred"),
        "derived_constraints": len(derived),
        "skipped": skipped,
        "conflicts": find_conflicts(out),
    }
    return out, report


def find_conflicts(problem: Problem) -> list[dict]:
    """Hard 'together' rules glue households into clusters. A hard 'separate'
    inside a cluster, or a cluster bigger than any table, can never be met.
    Returns each conflict with the rule chain behind it."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    glue: dict[str, list[str]] = defaultdict(list)  # cluster root -> constraint ids
    hard_together = [c for c in problem.constraints if c.kind == "together" and c.hard and c.b]
    for c in hard_together:
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b or "")
        if pa and pb:
            ra, rb = find(pa), find(pb)
            if ra != rb:
                parent[ra] = rb
    for c in hard_together:
        pa = problem.resolve_party(c.a)
        if pa:
            glue[find(pa)].append(c.id)

    by_id = {c.id: c for c in problem.constraints}

    def chain(ids: list[str]) -> list[dict]:
        return [{"constraint": i, "note": by_id[i].note, "derived_from": by_id[i].derived_from} for i in ids]

    out: list[dict] = []
    for c in problem.constraints:
        if c.kind != "separate" or not c.b:
            continue
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b)
        if pa and pb and pa != pb and find(pa) == find(pb):
            ids = glue[find(pa)]
            out.append({"kind": "rule_conflict",
                        "message": f"'{c.note or c.id}' contradicts the sit-together rules {', '.join(ids)}",
                        "chain": chain([c.id] + ids)})
    pm = problem.normalized().party_map()
    max_cap = max((t.capacity for t in problem.venue.tables), default=0)
    clusters: dict[str, list[str]] = defaultdict(list)
    for pid in pm:
        if pid in parent:
            clusters[find(pid)].append(pid)
    for root, members in clusters.items():
        if len(members) <= 1:
            continue
        units = sum(pm[m].units for m in members)
        if units > max_cap:
            out.append({"kind": "cluster_too_big",
                        "message": f"Sit-together rules join {len(members)} households ({units} seat units) but the biggest table fits {max_cap}",
                        "chain": chain(glue[root])})
            continue
        # Also verify at least one table satisfies the combined requirements of the whole cluster.
        limit = problem.policy.draught_limit
        warm_min = problem.policy.warm_min
        need_acc = any(pm[m].needs_accessible for m in members)
        need_safe = any(pm[m].draught_sensitive for m in members)
        need_warm = any(pm[m].warm_required for m in members)
        pins = {pm[m].pinned_table for m in members if pm[m].pinned_table}
        legal = [
            t for t in problem.venue.tables
            if units <= t.capacity
            and (not need_acc or t.accessible)
            and (not need_safe or t.draught <= limit)
            and (not need_warm or t.warmth >= warm_min)
            and (not pins or (len(pins) == 1 and t.id in pins))
        ]
        if not legal:
            if len(pins) > 1:
                msg = f"Sit-together rules join households pinned to different tables ({', '.join(sorted(pins))})"
            else:
                msg = f"Sit-together rules join {len(members)} households ({units} seat units) with no single table meeting all their access/draught/warm/pin requirements"
            out.append({"kind": "cluster_no_table", "message": msg, "chain": chain(glue[root])})
    return out


def explain_constraint(problem: Problem, cid: str) -> list[str]:
    """Human-readable rule chain for one constraint, following inferred relations back to stated facts."""
    by_c = {c.id: c for c in problem.constraints}
    by_r = {r.id: r for r in problem.relations}
    names = {g.id: g.name for p in problem.parties for g in p.guests} | {p.id: p.name for p in problem.parties}
    lines: list[str] = []

    def walk(ref: str, depth: int, seen: set[str]) -> None:
        if ref in seen:
            return
        seen.add(ref)
        pad = "  " * depth
        if ref in by_c:
            c = by_c[ref]
            rule = RULE_MAP.get(c.derived_from[0]) if c.derived_from else None
            lines.append(f"{pad}{c.note}" + (f"  [{rule.id}: {rule.name}]" if rule else ""))
            for x in c.derived_from[1:]:
                walk(x, depth + 1, seen)
        elif ref in by_r:
            r = by_r[ref]
            rule = RULE_MAP.get(r.derived_from[0]) if r.derived_from else None
            lines.append(f"{pad}{r.kind}({names.get(r.a, r.a)}, {names.get(r.b, r.b)})" + (f"  inferred by {rule.id}: {rule.name}" if rule else f"  stated ({r.source})"))
            for x in r.derived_from[1:]:
                walk(x, depth + 1, seen)

    walk(cid, 0, set())
    return lines

