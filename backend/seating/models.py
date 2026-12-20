"""Domain model for the seating problem.

Vocabulary
----------
Guest   - one person (age group, wheelchair user or not).
Party   - one RSVP / household. A party is the unit we place: everyone in it
          sits at the same table. Weddings work this way in practice, and it
          keeps the optimisation model small enough to solve in seconds.
Table   - a round table with a position in the hall, a capacity in "seat
          units", and geometry-derived warmth / draught scores.
Venue   - hall dimensions, tables, heaters and doors/windows.
Problem - venue + parties + constraints + policy knobs.
"""
from __future__ import annotations

import math
from typing import Literal, Optional

from pydantic import BaseModel, Field, computed_field

AgeGroup = Literal["child", "adult", "elder"]

# How much a guest "counts" when the solver hands out the warm tables.
# Elders and wheelchair users feel the cold most; small children next.
_PRIORITY = {"child": 2, "adult": 1, "elder": 3}


class Guest(BaseModel):
    id: str
    name: str
    age_group: AgeGroup = "adult"
    wheelchair: bool = False
    note: str = ""
    languages: list[str] = Field(default_factory=list)  # knowledge-graph attribute, e.g. ["Tamil"]
    hometown: Optional[str] = None  # knowledge-graph attribute

    @property
    def units(self) -> int:
        """Seat units used. A wheelchair user needs a clear bay: two units."""
        return 2 if self.wheelchair else 1

    @property
    def priority(self) -> int:
        p = _PRIORITY[self.age_group]
        return max(p, 3) if self.wheelchair else p


class Party(BaseModel):
    id: str
    name: str
    family: Optional[str] = None
    guests: list[Guest]
    pinned_table: Optional[str] = None
    cold_sensitive: bool = False  # set by a constraint, e.g. "Nani feels the cold"
    warm_boost: int = 1  # set by soft "somewhere warm" requests
    warm_required: bool = False  # set by mandatory "must be warm" requests
    late: bool = False  # RSVPed after the plan was first solved
    side: Optional[Literal["bride", "groom", "both"]] = None  # whose guest this household is

    @computed_field  # type: ignore[prop-decorator]
    @property
    def size(self) -> int:
        return len(self.guests)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def units(self) -> int:
        return sum(g.units for g in self.guests)

    @property
    def needs_accessible(self) -> bool:
        return any(g.wheelchair for g in self.guests)

    @property
    def draught_sensitive(self) -> bool:
        """Elders, wheelchair users and anyone flagged must avoid draughty tables."""
        return self.cold_sensitive or any(g.age_group == "elder" or g.wheelchair for g in self.guests)

    @property
    def weight(self) -> int:
        """How hard this party competes for comfortable tables."""
        return sum(g.priority for g in self.guests) * max(1, self.warm_boost)


class Point(BaseModel):
    x: float
    y: float


class Opening(BaseModel):
    """A door or window that lets cold air in."""

    x: float
    y: float
    kind: Literal["door", "window"] = "door"
    strength: float = 1.0
    label: str = ""


class Table(BaseModel):
    id: str
    x: float
    y: float
    capacity: int = 10
    accessible: bool = False  # on the main aisle, room for wheelchair bays
    warmth: float = 0.0  # 0..1, from distance to heaters
    draught: float = 0.0  # 0..1, from distance to doors and windows

    @computed_field  # type: ignore[prop-decorator]
    @property
    def comfort(self) -> float:
        """Single 0..1 comfort score: warm and out of the draught."""
        return max(0.0, min(1.0, 0.65 * self.warmth + 0.35 * (1.0 - self.draught)))


class Venue(BaseModel):
    width: float
    height: float
    tables: list[Table]
    heaters: list[Point] = Field(default_factory=list)
    openings: list[Opening] = Field(default_factory=list)
    stage: Optional[dict] = None  # {"x":..,"y":..,"w":..,"h":..} purely for drawing
    aisle_y: Optional[float] = None  # y of the main aisle, purely for drawing


ConstraintKind = Literal[
    "separate", "together", "warm", "pin", "accessible", "cold_sensitive",
    # inferred from the guest knowledge graph (see seating/rules.py)
    "affinity",  # soft: reward (weight > 0) or penalty (weight < 0) when a and b share a table
    "companion",  # a should share a table with at least one party in `group`
]


class Constraint(BaseModel):
    """A rule from the planner. `a` / `b` are guest ids or party ids."""

    id: str
    kind: ConstraintKind
    a: str
    b: Optional[str] = None
    table: Optional[str] = None
    hard: bool = True
    note: str = ""
    source: Literal["demo", "user", "nl", "rule"] = "user"
    weight: Optional[int] = None  # affinity / soft companion strength
    group: list[str] = Field(default_factory=list)  # companion candidates (party ids)
    derived_from: list[str] = Field(default_factory=list)  # provenance: rule id + facts that fired it


RelationKind = Literal[
    "spouse", "parent_of", "sibling", "cousin", "in_law", "friend", "colleague", "feud", "ex",
]
SYMMETRIC_RELATIONS = {"spouse", "sibling", "cousin", "in_law", "friend", "colleague", "feud", "ex"}


class Relation(BaseModel):
    """An edge in the guest knowledge graph. `a` / `b` are guest ids or party ids.
    For parent_of, a is the parent and b the child."""

    id: str
    kind: RelationKind
    a: str
    b: str
    note: str = ""
    source: Literal["demo", "user", "nl", "inferred"] = "user"
    derived_from: list[str] = Field(default_factory=list)


class Policy(BaseModel):
    draught_limit: float = 0.30  # draught-sensitive parties only sit at tables <= this
    warm_min: float = 0.5  # what "somewhere warm" means when we verify it
    w_together: int = 250  # reward for each satisfied soft "sit together"
    warm_boost: int = 6  # multiplier for a "must be warm" request
    # --- knowledge-graph rules (seating/rules.py) ---
    rules_off: list[str] = Field(default_factory=list)  # rule ids to switch off, e.g. ["R7"]
    w_affinity: int = 150  # reward for a pair with affinity 1.0 sharing a table (kept below w_together: stated beats inferred)
    w_companion: int = 200  # reward for each household that has someone it knows at its table
    w_feud_spill: int = 500  # penalty when a feud spills over to a relative (rule R4)
    affinity_top_k: int = 6  # keep each household's strongest positive edges only
    affinity_min: float = 0.25  # ignore weaker pairs
    common_languages: list[str] = Field(default_factory=lambda: ["Hindi", "English"])


class Problem(BaseModel):
    venue: Venue
    parties: list[Party]
    constraints: list[Constraint] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)  # guest knowledge graph edges
    policy: Policy = Field(default_factory=Policy)

    # -- lookups -----------------------------------------------------------
    def party_map(self) -> dict[str, Party]:
        return {p.id: p for p in self.parties}

    def table_map(self) -> dict[str, Table]:
        return {t.id: t for t in self.venue.tables}

    def guest_party(self) -> dict[str, str]:
        return {g.id: p.id for p in self.parties for g in p.guests}

    def resolve_party(self, ref: str) -> Optional[str]:
        """Accepts a party id or a guest id and returns the party id."""
        pm = self.party_map()
        if ref in pm:
            return ref
        return self.guest_party().get(ref)

    @property
    def total_guests(self) -> int:
        return sum(p.size for p in self.parties)

    def normalized(self) -> "Problem":
        """Returns a copy with constraint side-effects applied to the parties.

        accessible     -> the guest becomes a wheelchair user
        cold_sensitive -> the party avoids draughty tables
        warm           -> the party gets a bigger share of the warm tables
        pin            -> the party is fixed to a table
        """
        out = self.model_copy(deep=True)
        pm = out.party_map()
        gp = out.guest_party()
        for c in out.constraints:
            pid = out.resolve_party(c.a)
            if pid is None:
                continue
            party = pm[pid]
            if c.kind == "accessible":
                for g in party.guests:
                    if g.id == c.a:
                        g.wheelchair = True
                if c.a == pid:  # whole-party reference: mark the eldest guest
                    target = next((g for g in party.guests if g.age_group == "elder"), party.guests[0])
                    target.wheelchair = True
            elif c.kind == "cold_sensitive":
                party.cold_sensitive = True
            elif c.kind == "warm":
                if c.hard:
                    party.warm_required = True  # only tables with warmth >= policy.warm_min
                party.warm_boost = max(party.warm_boost, out.policy.warm_boost)
            elif c.kind == "pin" and c.table:
                party.pinned_table = c.table
        del gp
        return out


def dist(ax: float, ay: float, bx: float, by: float) -> float:
    return math.hypot(ax - bx, ay - by)
