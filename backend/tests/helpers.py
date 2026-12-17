"""Small fixtures so most tests run in milliseconds instead of solving the full wedding."""
from __future__ import annotations

from seating.models import Constraint, Guest, Party, Policy, Problem
from seating.venue import build_venue


def mini_problem(extra_constraints: list[Constraint] | None = None) -> Problem:
    """3x2 tables of 6 seats, 8 households, one elder, one wheelchair user."""
    venue = build_venue(cols=3, rows=2, capacity=6, width=24, height=16)
    n = 0

    def g(name: str, age: str = "adult", wc: bool = False) -> Guest:
        nonlocal n
        n += 1
        return Guest(id=f"g{n}", name=name, age_group=age, wheelchair=wc)  # type: ignore[arg-type]

    parties = [
        Party(id="p1", name="Rao household", guests=[g("Asha Rao", "elder"), g("Vijay Rao")]),
        Party(id="p2", name="Nair household", guests=[g("Hari Nair"), g("Gita Nair"), g("Tia Nair", "child")]),
        Party(id="p3", name="Bose household", guests=[g("Amit Bose"), g("Rina Bose")]),
        Party(id="p4", name="Das household", guests=[g("Kali Das", "elder", wc=True), g("Mira Das")]),
        Party(id="p5", name="Roy solo", guests=[g("Sam Roy")]),
        Party(id="p6", name="Sen household", guests=[g("Ila Sen"), g("Ravi Sen"), g("Anu Sen", "child"), g("Teja Sen", "child")]),
        Party(id="p7", name="Pal household", guests=[g("Dev Pal"), g("Uma Pal")]),
        Party(id="p8", name="Ghosh solo", guests=[g("Neel Ghosh")]),
    ]
    return Problem(
        venue=venue,
        parties=parties,
        constraints=list(extra_constraints or []),
        policy=Policy(draught_limit=1.0),
    )
