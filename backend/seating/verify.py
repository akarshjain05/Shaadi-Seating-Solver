"""Independent plan checker.

This deliberately does NOT reuse the solver's variables or pruning. It re-reads
the finished plan and checks every rule from scratch, so a bug in the model
can't hide itself. The pipeline runs it on every plan before returning it, and
the tests run it against solver output.
"""
from __future__ import annotations

from typing import Any

from .models import Problem


def verify(problem: Problem, assignments: dict[str, str]) -> dict[str, Any]:
    """`problem` should be normalized(). Returns {ok, violations, metrics}."""
    pm = problem.party_map()
    tm = problem.table_map()
    limit = problem.policy.draught_limit
    violations: list[dict] = []

    def bad(kind: str, msg: str, **extra: Any) -> None:
        violations.append({"kind": kind, "message": msg, **extra})

    # 1. Everyone is seated exactly once, at a table that exists.
    for p in problem.parties:
        tid = assignments.get(p.id)
        if tid is None:
            bad("unseated", f"{p.name} has no table", party=p.id)
        elif tid not in tm:
            bad("unknown_table", f"{p.name} is at unknown table {tid}", party=p.id)
    for pid in assignments:
        if pid not in pm:
            bad("unknown_party", f"Plan seats unknown party {pid}", party=pid)

    # 2. Capacity.
    load: dict[str, int] = {t.id: 0 for t in problem.venue.tables}
    for pid, tid in assignments.items():
        if pid in pm and tid in load:
            load[tid] += pm[pid].units
    for t in problem.venue.tables:
        if load[t.id] > t.capacity:
            bad("capacity", f"{t.id} holds {load[t.id]} seat units but fits {t.capacity}", table=t.id)

    # 3. Per-party rules.
    for p in problem.parties:
        tid = assignments.get(p.id)
        t = tm.get(tid) if tid else None
        if t is None:
            continue
        if p.needs_accessible and not t.accessible:
            bad("wheelchair", f"{p.name} needs wheelchair access but {t.id} is not on the aisle", party=p.id, table=t.id)
        if p.draught_sensitive and t.draught > limit:
            bad("draught", f"{p.name} is draught-sensitive but {t.id} is draughty ({t.draught:.2f})", party=p.id, table=t.id)
        if p.warm_required and t.warmth < problem.policy.warm_min:
            bad("warm", f"{p.name} must sit somewhere warm but {t.id} is cool ({t.warmth:.2f})", party=p.id, table=t.id)
        if p.pinned_table and p.pinned_table != t.id:
            bad("pin", f"{p.name} should be at {p.pinned_table} but is at {t.id}", party=p.id, table=t.id)

    # 4. Pair constraints.
    soft_total = soft_met = 0
    for c in problem.constraints:
        if c.kind not in ("separate", "together") or not c.b:
            continue
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b)
        if pa is None or pb is None:
            bad("unresolved", f"Constraint {c.id} refers to an unknown guest or party", constraint=c.id)
            continue
        ta, tb = assignments.get(pa), assignments.get(pb)
        same = ta is not None and ta == tb
        if c.kind == "separate":
            if pa == pb:
                bad("separate_same_party", f"{c.note or c.id}: both are in the same household", constraint=c.id)
            elif same:
                bad("separate", f"{c.note or c.id}: both are at {ta}", constraint=c.id, table=ta)
        elif c.hard:
            if not same:
                bad("together", f"{c.note or c.id}: parties are at {ta} and {tb}", constraint=c.id)
        else:
            soft_total += 1
            soft_met += int(same)

    # 4b. Knowledge-graph rules: companions (hard ones are rules, soft ones are metrics) and affinity.
    comp_total = comp_met = 0
    for c in problem.constraints:
        if c.kind != "companion":
            continue
        pa = problem.resolve_party(c.a)
        if pa is None or pa not in assignments:
            continue
        peers = {problem.resolve_party(q) for q in c.group} - {None, pa}
        met = any(assignments.get(q) == assignments[pa] for q in peers)
        if c.hard and not met:
            bad("companion", f"{c.note or c.id}: nobody they know is at {assignments[pa]}", constraint=c.id)
        comp_total += 1
        comp_met += int(met)
    aff_pos = aff_pos_met = aff_neg = aff_neg_hit = 0
    for c in problem.constraints:
        if c.kind != "affinity" or not c.b or not c.weight:
            continue
        pa, pb = problem.resolve_party(c.a), problem.resolve_party(c.b)
        if pa is None or pb is None:
            continue
        same = assignments.get(pa) is not None and assignments.get(pa) == assignments.get(pb)
        if c.weight > 0:
            aff_pos += 1
            aff_pos_met += int(same)
        else:
            aff_neg += 1
            aff_neg_hit += int(same)

    # 5. Metrics for the dashboard.
    total_w = sum(p.weight for p in problem.parties) or 1
    comfort = sum(pm[pid].weight * tm[tid].comfort for pid, tid in assignments.items() if pid in pm and tid in tm)
    elders = [p for p in problem.parties if p.draught_sensitive]
    elders_ok = sum(1 for p in elders if assignments.get(p.id) in tm and tm[assignments[p.id]].draught <= limit)
    chairs = [p for p in problem.parties if p.needs_accessible]
    chairs_ok = sum(1 for p in chairs if assignments.get(p.id) in tm and tm[assignments[p.id]].accessible)
    seats_used = sum(load.values())
    seats_total = sum(t.capacity for t in problem.venue.tables)
    warm_reqs = [c for c in problem.constraints if c.kind == "warm"]
    warm_ok = 0
    for c in warm_reqs:
        pid = problem.resolve_party(c.a)
        if pid and assignments.get(pid) in tm and tm[assignments[pid]].warmth >= problem.policy.warm_min:
            warm_ok += 1
    sep = [c for c in problem.constraints if c.kind == "separate"]
    sep_ok = sum(
        1
        for c in sep
        if c.b
        and problem.resolve_party(c.a)
        and problem.resolve_party(c.b)
        and assignments.get(problem.resolve_party(c.a)) != assignments.get(problem.resolve_party(c.b))
    )

    metrics = {
        "guests": problem.total_guests,
        "parties": len(problem.parties),
        "comfort_score": round(100 * comfort / total_w, 1),  # priority-weighted mean table comfort, 0-100
        "draught_sensitive_parties": len(elders),
        "draught_sensitive_ok": elders_ok,
        "wheelchair_parties": len(chairs),
        "wheelchair_ok": chairs_ok,
        "separate_pairs": len(sep),
        "separate_ok": sep_ok,
        "together_pairs": soft_total,
        "together_met": soft_met,
        "companion_households": comp_total,  # households that should know someone at their table
        "companion_ok": comp_met,
        "affinity_pairs": aff_pos,  # graph-derived pairs who'd enjoy sharing a table
        "affinity_met": aff_pos_met,
        "feud_spill_pairs": aff_neg,  # relatives of a feuding guest to keep away
        "feud_spill_shared": aff_neg_hit,
        "rule_constraints": sum(1 for c in problem.constraints if c.source == "rule"),
        "warm_requests": len(warm_reqs),
        "warm_requests_ok": warm_ok,
        "seat_units_used": seats_used,
        "seat_units_total": seats_total,
        "tables_used": sum(1 for v in load.values() if v > 0),
        "table_load": load,
    }
    return {"ok": not violations, "violations": violations, "metrics": metrics}


def precheck(problem: Problem) -> list[dict]:
    """Cheap feasibility diagnostics that explain *why* a problem can't work,
    before spending CPU on the solver. Returns a list of {kind, message}."""
    from .solver import allowed_tables  # local import: keeps this module light

    issues: list[dict] = []
    tm = problem.table_map()
    pm = problem.party_map()
    seen: set[str] = set()
    for p in problem.parties:
        if p.id in seen:
            issues.append({"kind": "duplicate_party", "message": f"Duplicate party id {p.id}"})
        seen.add(p.id)
        if not p.guests:
            issues.append({"kind": "empty_party", "message": f"{p.name} has no guests"})
        if p.pinned_table and p.pinned_table not in tm:
            issues.append({"kind": "bad_pin", "message": f"{p.name} is pinned to unknown table {p.pinned_table}"})

    total_units = sum(p.units for p in problem.parties)
    total_cap = sum(t.capacity for t in problem.venue.tables)
    if total_units > total_cap:
        issues.append({"kind": "capacity", "message": f"{total_units} seat units needed but the hall has {total_cap}"})

    limit = problem.policy.draught_limit
    sens = sum(p.units for p in problem.parties if p.draught_sensitive)
    safe_cap = sum(t.capacity for t in problem.venue.tables if t.draught <= limit)
    if sens > safe_cap:
        issues.append({"kind": "draught", "message": f"Draught-sensitive guests need {sens} seat units at draught-safe tables, only {safe_cap} exist"})
    chair = sum(p.units for p in problem.parties if p.needs_accessible)
    acc_cap = sum(t.capacity for t in problem.venue.tables if t.accessible)
    if chair > acc_cap:
        issues.append({"kind": "wheelchair", "message": f"Wheelchair parties need {chair} seat units at accessible tables, only {acc_cap} exist"})
    both = sum(p.units for p in problem.parties if p.needs_accessible)
    both_cap = sum(t.capacity for t in problem.venue.tables if t.accessible and t.draught <= limit)
    if both > both_cap:
        issues.append({"kind": "wheelchair_draught", "message": f"Wheelchair parties need {both} seat units at tables that are accessible AND draught-safe, only {both_cap} exist"})
    warm_min = problem.policy.warm_min
    warm_need = sum(p.units for p in problem.parties if p.warm_required)
    warm_cap = sum(t.capacity for t in problem.venue.tables if t.warmth >= warm_min)
    if warm_need > warm_cap:
        issues.append({"kind": "warm_capacity", "message": f"Mandatory-warm guests need {warm_need} seat units at warm tables, only {warm_cap} exist"})
    warm_safe_need = sum(p.units for p in problem.parties if p.warm_required and p.draught_sensitive)
    warm_safe_cap = sum(t.capacity for t in problem.venue.tables if t.warmth >= warm_min and t.draught <= limit)
    if warm_safe_need > warm_safe_cap:
        issues.append({"kind": "warm_draught_capacity", "message": f"Mandatory-warm draught-sensitive guests need {warm_safe_need} seat units at warm draught-safe tables, only {warm_safe_cap} exist"})
    warm_acc_need = sum(p.units for p in problem.parties if p.warm_required and p.needs_accessible)
    warm_acc_cap = sum(t.capacity for t in problem.venue.tables if t.warmth >= warm_min and t.accessible and t.draught <= limit)
    if warm_acc_need > warm_acc_cap:
        issues.append({"kind": "warm_wheelchair_capacity", "message": f"Mandatory-warm wheelchair guests need {warm_acc_need} seat units at warm accessible draught-safe tables, only {warm_acc_cap} exist"})

    for p in problem.parties:
        if not allowed_tables(problem, p):
            issues.append({"kind": "no_table", "message": f"No table can legally seat '{p.name}' (accessible/draught-safe/pinned/size rules)", "party": p.id})

    for c in problem.constraints:
        if c.kind in ("separate", "together"):
            pa = problem.resolve_party(c.a)
            pb = problem.resolve_party(c.b) if c.b else None
            if pa is None or pb is None:
                issues.append({"kind": "unresolved", "message": f"Constraint {c.id} refers to an unknown guest or party", "constraint": c.id})
            elif c.kind == "separate" and pa == pb:
                issues.append({"kind": "separate_same_party", "message": f"{c.note or c.id}: both people are in the same household ({pm[pa].name}), so they can't be separated. Split the household first."})
        elif problem.resolve_party(c.a) is None:
            issues.append({"kind": "unresolved", "message": f"Constraint {c.id} refers to an unknown guest or party", "constraint": c.id})
    from .rules import find_conflicts  # local import, as above

    issues.extend(find_conflicts(problem))
    return issues
