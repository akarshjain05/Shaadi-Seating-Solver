"""Turns a re-solve into something a wedding planner can read.

A late RSVP creates a ripple: the newcomers need a table, someone makes room,
that someone needs a table, and so on. This module reconstructs the ripple and
says why each household moved, using only facts from the plans (no LLM needed).
"""
from __future__ import annotations

from typing import Optional

from .models import Problem


def _describe_table(problem: Problem, tid: str) -> str:
    t = problem.table_map()[tid]
    bits = []
    if t.warmth >= problem.policy.warm_min:
        bits.append("warm")
    if t.accessible:
        bits.append("on the aisle")
    bits.append("out of the draught" if t.draught <= problem.policy.draught_limit else "draughty")
    return f"{tid} ({', '.join(bits)})"


def diff_plans(problem: Problem, before: Optional[dict[str, str]], after: dict[str, str]) -> dict:
    """Compare two plans over `problem` (the *new* problem, newcomers included)."""
    pm = problem.party_map()
    tm = problem.table_map()
    before = before or {}
    newcomers = [pid for pid in after if pid not in before and pid in pm]
    moved = [pid for pid in after if pid in before and before[pid] != after[pid] and pid in pm]

    # Who left each table, who arrived?
    left_from: dict[str, list[str]] = {}
    for pid in moved:
        left_from.setdefault(before[pid], []).append(pid)

    def pname(pid: str) -> str:
        return pm[pid].name

    moves = []
    for pid in moved:
        src, dst = before[pid], after[pid]
        delta = round((tm[dst].comfort - tm[src].comfort) * 100)
        # Who took the seats this household freed?
        takers = [n for n in newcomers if after[n] == src] + [m for m in moved if m != pid and after[m] == src]
        if takers:
            reason = f"Freed seats at {src} for {pname(takers[0])}"
        else:
            reason = f"Moved to make the plan fit around the new arrival"
        if delta > 3:
            tone = "now at a warmer table"
        elif delta >= -3:
            tone = "similar comfort"
        elif delta >= -20:
            tone = "now at a slightly cooler table"
        else:
            tone = "now at a cooler table (still draught-safe)"
        moves.append(
            {
                "party": pid,
                "name": pname(pid),
                "size": pm[pid].size,
                "from": src,
                "to": dst,
                "comfort_delta": delta,
                "reason": f"{reason}; {tone}.",
            }
        )
    moves.sort(key=lambda m: (-m["size"], m["name"]))

    placed = [
        {
            "party": pid,
            "name": pname(pid),
            "size": pm[pid].size,
            "table": after[pid],
            "table_description": _describe_table(problem, after[pid]),
        }
        for pid in newcomers
    ]
    return {
        "moved_parties": len(moves),
        "moved_guests": sum(m["size"] for m in moves),
        "moves": moves,
        "newcomers": placed,
    }


def narrative(problem: Problem, diff: dict, baseline_moved_guests: Optional[int], total_guests: int) -> str:
    """One short paragraph for the top of the screen."""
    parts: list[str] = []
    for n in diff["newcomers"]:
        parts.append(f"{n['name']} ({n['size']} guests) is seated at {n['table_description']}.")
    mg, mp = diff["moved_guests"], diff["moved_parties"]
    arrivals = sum(n["size"] for n in diff["newcomers"])
    households = f"{mp} household{'s' if mp != 1 else ''}"
    if mg == 0:
        parts.append("Nobody else had to move." if arrivals else "Nobody had to move.")
    elif arrivals:
        parts.append(f"To make room, {mg} guests in {households} moved; the other {total_guests - mg - arrivals} stayed put.")
    else:
        parts.append(f"The plan was updated: {mg} guests in {households} moved; the other {total_guests - mg} stayed put.")
    if baseline_moved_guests is not None and baseline_moved_guests > mg:
        parts.append(f"Re-planning from scratch would have moved {baseline_moved_guests} guests.")
    return " ".join(parts)
