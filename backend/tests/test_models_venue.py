from seating.demo import build_demo_problem, demo_late_party
from seating.models import Constraint
from seating.venue import build_venue
from helpers import mini_problem


def test_demo_wedding_shape():
    p = build_demo_problem()
    assert p.total_guests == 400
    assert len(p.venue.tables) == 48
    assert len({x.name for x in p.parties}) == len(p.parties), "household names must be unique"
    assert len({g.id for x in p.parties for g in x.guests}) == 400, "guest ids must be unique"


def test_demo_is_deterministic():
    a, b = build_demo_problem(), build_demo_problem()
    assert a.model_dump() == b.model_dump()


def test_venue_geometry_creates_contention():
    v = build_venue()
    warm = [t for t in v.tables if t.comfort >= 0.8]
    safe = [t for t in v.tables if t.draught <= 0.30]
    both = [t for t in v.tables if t.accessible and t.draught <= 0.30]
    assert 10 <= len(warm) <= 20, "a handful of genuinely warm tables"
    assert 20 <= len(safe) < len(v.tables), "some tables are too draughty for elders"
    assert 8 <= len(both) <= 16, "accessible + draught-safe tables are scarce"


def test_table_near_door_is_draughtier_than_table_near_heater():
    v = build_venue()
    by = {t.id: t for t in v.tables}
    assert by["T17"].draught > by["T21"].draught  # T17 is by the main door, T21 is further in
    assert by["T21"].draught > by["T23"].draught  # and the draught keeps falling off along the aisle


def test_party_flags():
    late = demo_late_party()
    assert late.size == 6 and late.units == 7  # wheelchair user takes two seat units
    assert late.needs_accessible and late.draught_sensitive


def test_normalized_applies_constraints_without_mutating():
    p = mini_problem(
        [
            Constraint(id="a", kind="accessible", a="g3"),  # g3 is Tia Nair in p2: the party now needs wheelchair access
            Constraint(id="b", kind="cold_sensitive", a="p3"),
            Constraint(id="c", kind="warm", a="p5"),
            Constraint(id="d", kind="pin", a="p7", table="T02"),
        ]
    )
    n = p.normalized()
    pm = n.party_map()
    assert pm["p2"].needs_accessible
    assert pm["p3"].cold_sensitive and pm["p3"].draught_sensitive
    assert pm["p5"].warm_boost == p.policy.warm_boost
    assert pm["p7"].pinned_table == "T02"
    # original untouched
    assert not p.party_map()["p2"].needs_accessible
    assert p.party_map()["p7"].pinned_table is None


def test_resolve_party_accepts_guest_or_party_ids():
    p = mini_problem()
    assert p.resolve_party("p4") == "p4"
    assert p.resolve_party("g1") == "p1"
    assert p.resolve_party("nope") is None
