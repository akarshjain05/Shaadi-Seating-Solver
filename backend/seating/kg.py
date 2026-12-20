"""Guest knowledge graph.

The graph has two layers:

* People and households: guest nodes, household nodes, and typed relation
  edges between guests (spouse, sibling, cousin, friend, feud, ...).
* Attributes: language, hometown and side-of-the-family nodes that guests and
  households link to. Two households that share attribute nodes are "close"
  even if nobody wrote a relation down. That is the correlation part.

Households are the unit the solver places, so everything is rolled up to a
household-to-household affinity score in [-1, 1]:

    affinity(p, q) = min(1, strongest relation between them
                            + 0.5 * attribute similarity)

The rule engine (rules.py) reads this graph, infers more relations and turns
the result into solver constraints. This module only describes the graph; it
makes no decisions.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .models import SYMMETRIC_RELATIONS, Party, Problem, Relation

# How much each kind of relation pulls two households together (0..1).
# spouse / parent_of become hard rules, feud / ex become "keep apart" rules,
# so they don't appear here.
RELATION_STRENGTH: dict[str, float] = {
    "sibling": 0.9,
    "friend": 0.7,
    "cousin": 0.6,
    "in_law": 0.5,
    "colleague": 0.4,
}


def pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


@dataclass
class PartyFeatures:
    languages: set[str]
    hometowns: set[str]
    side: str | None
    ages: tuple[int, int, int]  # children, adults, elders


@dataclass
class GuestGraph:
    problem: Problem
    relations: list[Relation]
    guest_party: dict[str, str] = field(default_factory=dict)
    # party pair -> [(relation kind, relation id)]
    party_edges: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=lambda: defaultdict(list))
    features: dict[str, PartyFeatures] = field(default_factory=dict)

    # ---- construction -----------------------------------------------------------------------
    @classmethod
    def build(cls, problem: Problem, relations: list[Relation] | None = None) -> "GuestGraph":
        g = cls(problem=problem, relations=list(problem.relations if relations is None else relations))
        g.guest_party = problem.guest_party()
        for p in problem.parties:
            g.features[p.id] = _features(p)
        for r in g.relations:
            pa, pb = g.party_of(r.a), g.party_of(r.b)
            if pa is None or pb is None or pa == pb:
                continue
            g.party_edges[pair(pa, pb)].append((r.kind, r.id))
        return g

    def party_of(self, ref: str) -> str | None:
        if ref in self.features:
            return ref
        return self.guest_party.get(ref)

    # ---- scores --------------------------------------------------------------------------------
    def attribute_similarity(self, pa: str, pb: str) -> float:
        """0..1 from shared attribute nodes. Language and hometown are the
        signal; side of the family and age mix only count once one of those
        matches, so that 'both on the bride's side' alone links nobody."""
        fa, fb = self.features[pa], self.features[pb]
        common = set(self.problem.policy.common_languages)
        lang = bool((fa.languages - common) & (fb.languages - common))
        town = bool(fa.hometowns & fb.hometowns)
        if not (lang or town):
            return 0.0
        s = 0.35 * lang + 0.35 * town
        s += 0.1 * (fa.side is not None and fa.side == fb.side)
        s += 0.2 * _cosine(fa.ages, fb.ages)
        return min(1.0, s)

    def relation_strength(self, pa: str, pb: str) -> tuple[float, list[str]]:
        best, ids = 0.0, []
        for kind, rid in self.party_edges.get(pair(pa, pb), []):
            s = RELATION_STRENGTH.get(kind, 0.0)
            if s > 0:
                ids.append(rid)
                best = max(best, s)
        return best, ids

    def affinity(self, pa: str, pb: str) -> tuple[float, list[str]]:
        """Household affinity in [0, 1] plus the ids of the relations behind it."""
        rel, ids = self.relation_strength(pa, pb)
        attr = self.attribute_similarity(pa, pb)
        return min(1.0, rel + 0.5 * attr), ids

    def candidate_pairs(self) -> set[tuple[str, str]]:
        """Pairs worth scoring: any relation edge, or a shared language / hometown."""
        out = {k for k, v in self.party_edges.items() if any(RELATION_STRENGTH.get(kind) for kind, _ in v)}
        by_attr: dict[str, list[str]] = defaultdict(list)
        common = set(self.problem.policy.common_languages)
        for pid, f in self.features.items():
            for lang in f.languages - common:
                by_attr["lang:" + lang].append(pid)
            for town in f.hometowns:
                by_attr["town:" + town].append(pid)
        for members in by_attr.values():
            if len(members) > 40:  # a hub shared by most of the hall says nothing
                continue
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    if a != b:
                        out.add(pair(a, b))
        return out

    def top_affinities(self) -> dict[tuple[str, str], tuple[float, list[str]]]:
        """Each household's strongest `affinity_top_k` positive pairs (sparsified graph)."""
        pol = self.problem.policy
        scored: dict[tuple[str, str], tuple[float, list[str]]] = {}
        for a, b in self.candidate_pairs():
            s, ids = self.affinity(a, b)
            if s >= pol.affinity_min:
                scored[(a, b)] = (s, ids)
        per_party: dict[str, list[tuple[float, tuple[str, str]]]] = defaultdict(list)
        for k, (s, _) in scored.items():
            per_party[k[0]].append((s, k))
            per_party[k[1]].append((s, k))
        keep: set[tuple[str, str]] = set()
        for lst in per_party.values():
            lst.sort(key=lambda t: (-t[0], t[1]))
            keep.update(k for _, k in lst[: pol.affinity_top_k])
        return {k: scored[k] for k in sorted(keep)}

    # ---- export --------------------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Nodes and edges for drawing the graph in the browser."""
        nodes: list[dict] = []
        edges: list[dict] = []
        attr_nodes: set[str] = set()
        for p in self.problem.parties:
            f = self.features[p.id]
            nodes.append({"id": p.id, "type": "household", "label": p.name, "size": p.size, "side": p.side})
            for g in p.guests:
                nodes.append({"id": g.id, "type": "guest", "label": g.name, "age_group": g.age_group})
                edges.append({"source": g.id, "target": p.id, "kind": "member_of"})
            for lang in sorted(f.languages):
                attr_nodes.add("lang:" + lang)
                edges.append({"source": p.id, "target": "lang:" + lang, "kind": "speaks"})
            for town in sorted(f.hometowns):
                attr_nodes.add("town:" + town)
                edges.append({"source": p.id, "target": "town:" + town, "kind": "from"})
        for a in sorted(attr_nodes):
            kind, label = a.split(":", 1)
            nodes.append({"id": a, "type": "language" if kind == "lang" else "hometown", "label": label})
        for r in self.relations:
            edges.append({"source": r.a, "target": r.b, "kind": r.kind, "id": r.id,
                          "inferred": r.source == "inferred", "derived_from": r.derived_from})
        aff = [{"a": a, "b": b, "score": round(s, 3), "relations": ids} for (a, b), (s, ids) in self.top_affinities().items()]
        return {"nodes": nodes, "edges": edges, "affinity": aff}


def _features(p: Party) -> PartyFeatures:
    langs: set[str] = set()
    towns: set[str] = set()
    ages = [0, 0, 0]
    for g in p.guests:
        langs.update(g.languages)
        if g.hometown:
            towns.add(g.hometown)
        ages[{"child": 0, "adult": 1, "elder": 2}[g.age_group]] += 1
    return PartyFeatures(langs, towns, p.side, (ages[0], ages[1], ages[2]))


def _cosine(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if not na or not nb:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def is_symmetric(kind: str) -> bool:
    return kind in SYMMETRIC_RELATIONS
