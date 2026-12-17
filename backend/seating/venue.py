"""Builds the wedding hall and derives warmth / draught from its geometry.

Nothing here is hand-tuned per table: heaters and doors/windows are placed in
the hall, and every table's warmth and draught score falls out of its distance
to them. Move a heater and the whole warm map changes.
"""
from __future__ import annotations

import math

from .models import Opening, Point, Table, Venue, dist

HEATER_SIGMA = 6.5  # metres: how far a patio heater's warmth reaches
DOOR_LAMBDA = 8.0  # metres: how far a door's cold air reaches
WINDOW_LAMBDA = 4.0


def warmth_at(x: float, y: float, heaters: list[Point]) -> float:
    total = sum(math.exp(-((dist(x, y, h.x, h.y) / HEATER_SIGMA) ** 2)) for h in heaters)
    return max(0.0, min(1.0, total))


def draught_at(x: float, y: float, openings: list[Opening]) -> float:
    total = 0.0
    for o in openings:
        lam = DOOR_LAMBDA if o.kind == "door" else WINDOW_LAMBDA
        total += o.strength * math.exp(-dist(x, y, o.x, o.y) / lam)
    return max(0.0, min(1.0, total))


def build_venue(
    cols: int = 8,
    rows: int = 6,
    capacity: int = 10,
    width: float = 48.0,
    height: float = 34.0,
) -> Venue:
    """A 48 x 34 m banquet hall: entrance on the left, stage on the right,
    a main aisle through the middle, heaters scattered between the tables."""
    aisle_y = height / 2
    xs = [7.0 + i * (width - 14.0 - 5.0) / (cols - 1) for i in range(cols)]
    half = rows // 2
    top_ys = [5.5 + i * 4.6 for i in range(half)]
    bot_ys = [height - 5.5 - (half - 1 - i) * 4.6 for i in range(half)]
    ys = top_ys + bot_ys

    heaters = [
        Point(x=14.0, y=9.0),
        Point(x=24.0, y=23.0),
        Point(x=27.0, y=15.0),
        Point(x=37.0, y=24.0),
        Point(x=36.0, y=9.0),
    ]
    openings = [
        Opening(x=0.0, y=aisle_y, kind="door", strength=1.0, label="Main entrance"),
        Opening(x=11.0, y=height, kind="door", strength=0.8, label="Side door"),
        Opening(x=30.0, y=0.0, kind="door", strength=0.5, label="Service door"),
    ] + [
        Opening(x=wx, y=0.0, kind="window", strength=0.35, label="Window") for wx in (8.0, 17.0, 26.0, 40.0)
    ]

    tables: list[Table] = []
    for r, y in enumerate(ys):
        for c, x in enumerate(xs):
            # Rows next to the aisle have clear paths and room for wheelchair bays.
            accessible = r in (half - 1, half)
            tables.append(
                Table(
                    id=f"T{r * cols + c + 1:02d}",
                    x=round(x, 2),
                    y=round(y, 2),
                    capacity=capacity,
                    accessible=accessible,
                    warmth=round(warmth_at(x, y, heaters), 3),
                    draught=round(draught_at(x, y, openings), 3),
                )
            )

    return Venue(
        width=width,
        height=height,
        tables=tables,
        heaters=heaters,
        openings=openings,
        stage={"x": width - 4.0, "y": height / 2 - 6.0, "w": 4.0, "h": 12.0},
        aisle_y=aisle_y,
    )
