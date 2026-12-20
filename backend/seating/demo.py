"""Deterministic demo wedding: 400 guests, 48 tables, a few real-world headaches.

Everything is generated from a fixed seed so the demo, the tests and the
benchmark all see the same wedding.
"""
from __future__ import annotations

import random

from .models import Constraint, Guest, Party, Problem, Relation
from .venue import build_venue

_SURNAMES = [
    "Sharma", "Gupta", "Verma", "Agarwal", "Jain", "Singh", "Mehta", "Iyer", "Patel", "Khanna",
    "Joshi", "Malhotra", "Bansal", "Chopra", "Saxena", "Tiwari", "Mishra", "Bhatia", "Reddy", "Nair",
]
_MEN = ["Rahul", "Amit", "Vikram", "Sanjay", "Manoj", "Deepak", "Karan", "Rohit", "Arjun", "Nikhil", "Suresh", "Prakash", "Ashok", "Vivek", "Gaurav"]
_WOMEN = ["Priya", "Neha", "Anjali", "Sunita", "Meena", "Pooja", "Kavita", "Ritu", "Shweta", "Divya", "Nisha", "Seema", "Rekha", "Swati", "Isha"]
_KIDS_M = ["Aarav", "Vihaan", "Reyansh", "Kabir", "Ayaan", "Dev"]
_KIDS_F = ["Anaya", "Myra", "Kiara", "Saanvi", "Aditi", "Riya"]
_GRANDPA = ["Ramesh", "Mohan", "Gopal", "Harish", "Kishore", "Brijmohan"]
_GRANDMA = ["Kamla", "Savitri", "Shanti", "Leela", "Sarla", "Vimla"]

TARGET_GUESTS = 400


class _Gen:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.n_guest = 0
        self.n_party = 0

    def guest(self, name: str, age: str = "adult", wheelchair: bool = False, note: str = "") -> Guest:
        self.n_guest += 1
        return Guest(id=f"g{self.n_guest:03d}", name=name, age_group=age, wheelchair=wheelchair, note=note)  # type: ignore[arg-type]

    def party(self, name: str, family: str | None, guests: list[Guest]) -> Party:
        self.n_party += 1
        return Party(id=f"p{self.n_party:03d}", name=name, family=family, guests=guests)

    def adult_pair(self, sn: str) -> list[Guest]:
        r = self.rng
        return [self.guest(f"{r.choice(_MEN)} {sn}"), self.guest(f"{r.choice(_WOMEN)} {sn}")]

    def kids(self, sn: str, k: int) -> list[Guest]:
        r = self.rng
        return [self.guest(f"{r.choice(_KIDS_M + _KIDS_F)} {sn}", "child") for _ in range(k)]

    def grandparents(self, sn: str, wheelchair_gm: bool = False) -> list[Guest]:
        r = self.rng
        return [
            self.guest(f"{r.choice(_GRANDPA)} {sn} (Dadaji)", "elder"),
            self.guest(f"{r.choice(_GRANDMA)} {sn} (Dadi)", "elder", wheelchair=wheelchair_gm),
        ]


def build_demo_problem(seed: int = 7) -> Problem:
    """The demo wedding. Returns a Problem with 400 guests."""
    g = _Gen(seed)
    r = g.rng
    parties: list[Party] = []
    constraints: list[Constraint] = []

    # ---- the named storylines ------------------------------------------------
    # 1. The two uncles who must never share a table.
    mama = g.guest("Rajesh Gupta (Mama ji)", "elder")
    mami = g.guest("Sudha Gupta (Mami ji)", "elder")
    gupta_family = g.party("Gupta household (bride's maternal side)", "Gupta", [mama, mami] + g.kids("Gupta", 2))
    fufa = g.guest("Anil Sharma (Fufa ji)", "elder")
    bua = g.guest("Kusum Sharma (Bua ji)", "elder")
    sharma_family = g.party("Sharma household (groom's paternal side)", "Sharma", [fufa, bua] + g.adult_pair("Sharma"))
    parties += [gupta_family, sharma_family]
    constraints.append(Constraint(id="c-uncles", kind="separate", a=mama.id, b=fufa.id, hard=True,
                                  note="Mama ji and Fufa ji must be at separate tables", source="demo"))

    # 2. Two business partners who fell out.
    v1 = g.guest("Mahesh Verma", "adult")
    v2 = g.guest("Dinesh Agarwal", "adult")
    parties += [g.party("Verma household", "Verma", [v1, g.guest("Rekha Verma")]),
                g.party("Agarwal household", "Agarwal", [v2, g.guest("Sunita Agarwal"), g.guest("Tanya Agarwal", "child")])]
    constraints.append(Constraint(id="c-partners", kind="separate", a=v1.id, b=v2.id, hard=True,
                                  note="Former business partners", source="demo"))

    # 3. The immediate families sit up near the stage (pinned below).
    bride_parents = g.party("Bride's parents (Mehta)", "Mehta",
                            g.grandparents("Mehta", wheelchair_gm=True) + g.adult_pair("Mehta") + g.kids("Mehta", 2))
    groom_parents = g.party("Groom's parents (Khanna)", "Khanna",
                            g.grandparents("Khanna") + g.adult_pair("Khanna") + g.kids("Khanna", 1))
    parties += [bride_parents, groom_parents]

    # ---- everyone else -------------------------------------------------------
    wheelchair_left = 4  # a handful more wheelchair users spread across families
    kinds = ["joint", "nuclear", "nuclear", "couple", "single", "friends", "elder_couple", "joint", "nuclear"]
    # Surnames already used by the named households above, so generated ones are numbered 2, 3, ...
    fam_counter: dict[str, int] = {"Gupta": 1, "Sharma": 1, "Verma": 1, "Agarwal": 1, "Mehta": 1, "Khanna": 1}

    used_labels: set[str] = {p.name for p in parties}

    def remaining() -> int:
        return TARGET_GUESTS - sum(p.size for p in parties)

    while remaining() > 0:
        rem = remaining()
        sn = r.choice(_SURNAMES)
        fam_counter[sn] = fam_counter.get(sn, 0) + 1
        label = f"{sn} household" if fam_counter[sn] == 1 else f"{sn} household {fam_counter[sn]}"
        kind = r.choice(kinds)
        if rem <= 8:  # fill the last seats exactly
            kind = "friends" if rem > 2 else ("couple" if rem == 2 else "single")
        if kind == "joint" and rem >= 6:
            wc = wheelchair_left > 0 and r.random() < 0.35
            if wc:
                wheelchair_left -= 1
            members = g.grandparents(sn, wheelchair_gm=wc) + g.adult_pair(sn) + g.kids(sn, r.randint(0, 2))
        elif kind == "nuclear" and rem >= 3:
            members = g.adult_pair(sn) + g.kids(sn, r.randint(1, 3))
        elif kind == "couple" and rem >= 2:
            members = g.adult_pair(sn)
        elif kind == "elder_couple" and rem >= 2:
            members = g.grandparents(sn)
            label = f"{sn} elders"
        elif kind == "friends":
            k = min(rem, r.randint(3, 4))
            members = [g.guest(f"{r.choice(_MEN + _WOMEN)} {sn}") for _ in range(k)]
            label = f"Friends of the couple ({sn})"
        else:
            members = [g.guest(f"{r.choice(_MEN + _WOMEN)} {sn}")]
            label = f"{sn} (solo)"
        members = members[:rem]
        base, k = label, 2
        while label in used_labels:  # keep household names unique so they can be referred to by name
            label, k = f"{base} {k}", k + 1
        used_labels.add(label)
        parties.append(g.party(label, sn, members))

    # ---- constraints that come from the planner ------------------------------
    pm = {p.id: p for p in parties}
    # Immediate families sit near the stage (right-hand columns, either side of the aisle).
    constraints.append(Constraint(id="c-pin-bride", kind="pin", a=bride_parents.id, table="T24", hard=True,
                                  note="Bride's parents at the head table by the stage", source="demo"))
    constraints.append(Constraint(id="c-pin-groom", kind="pin", a=groom_parents.id, table="T32", hard=True,
                                  note="Groom's parents at the head table by the stage", source="demo"))

    # Soft: households of the same family would like to be at the same table.
    by_family: dict[str, list[Party]] = {}
    for p in parties:
        if p.family and not p.name.startswith("Friends") and p.id not in (bride_parents.id, groom_parents.id):
            by_family.setdefault(p.family, []).append(p)
    n = 0
    for fam, plist in sorted(by_family.items()):
        for a, b in zip(plist, plist[1:]):
            if a.units + b.units <= 10:  # only ask for what can physically fit
                n += 1
                constraints.append(Constraint(id=f"c-fam-{n:02d}", kind="together", a=a.id, b=b.id, hard=False,
                                              note=f"{fam} relatives would like to sit together", source="demo"))
    del pm

    relations = _knowledge_graph(seed, parties, gupta_family, sharma_family, bride_parents, groom_parents)
    problem = Problem(venue=build_venue(), parties=parties, constraints=constraints, relations=relations)
    assert problem.total_guests == TARGET_GUESTS, problem.total_guests
    return problem


# ---- knowledge graph for the demo ----------------------------------------------------------------
# Uses its own random stream so the guests, households and tables above stay exactly as before.
_LANG = {"Iyer": "Tamil", "Nair": "Malayalam", "Reddy": "Telugu", "Patel": "Gujarati", "Mehta": "Gujarati",
         "Singh": "Punjabi", "Bhatia": "Punjabi", "Joshi": "Marathi"}
_ONLY_REGIONAL = {"Iyer", "Nair", "Reddy"}  # some elders here speak only their home language
_HOME = {"Iyer": ["Chennai"], "Nair": ["Kochi"], "Reddy": ["Hyderabad"], "Patel": ["Ahmedabad", "Surat"],
         "Mehta": ["Ahmedabad"], "Singh": ["Amritsar", "Ludhiana"], "Bhatia": ["Ludhiana"], "Joshi": ["Pune"]}
_TOWNS = ["Delhi", "Jaipur", "Lucknow", "Kanpur", "Indore", "Bhopal", "Agra", "Varanasi"]


def _knowledge_graph(seed: int, parties: list[Party], gupta: Party, sharma: Party, bride: Party, groom: Party) -> list[Relation]:
    rng = random.Random(seed * 7919 + 1)
    rels: list[Relation] = []

    def rel(kind: str, a: Guest, b: Guest, note: str = "") -> None:
        rels.append(Relation(id=f"rel-{len(rels) + 1:03d}", kind=kind, a=a.id, b=b.id, note=note, source="demo"))  # type: ignore[arg-type]

    # Attributes: home language, hometown, side of the family.
    side_of: dict[str, str] = {"Gupta": "bride", "Mehta": "bride", "Sharma": "groom", "Khanna": "groom"}
    for p in parties:
        fam = p.family or ""
        lang = _LANG.get(fam)
        town = rng.choice(_HOME.get(fam, _TOWNS))
        p.side = "both" if p.name.startswith("Friends") else side_of.setdefault(fam, rng.choice(["bride", "groom"]))  # type: ignore[assignment]
        for g in p.guests:
            g.hometown = town
            g.languages = ["Hindi"] + ([lang] if lang else [])
            if lang and fam in _ONLY_REGIONAL and g.age_group == "elder" and rng.random() < 0.6:
                g.languages = [lang]

    # Storylines. The bride's mother is Mama ji's sister; Bua ji is the groom's father's sister.
    mama, mami, *gupta_kids = gupta.guests
    fufa, bua = sharma.guests[0], sharma.guests[1]
    bride_mother, bride_sib = bride.guests[3], bride.guests[4]
    groom_father = groom.guests[2]
    rel("sibling", mama, bride_mother, "Mama ji is the bride's mother's brother")
    rel("spouse", mama, mami)
    rel("parent_of", mama, gupta_kids[0])
    rel("parent_of", bride_mother, bride_sib)  # with the two above, I4 infers the cousins
    rel("spouse", fufa, bua)
    rel("sibling", bua, groom_father, "Bua ji is the groom's father's sister")  # I3: Fufa ji is the groom's father's in-law
    rel("feud", mama, fufa, "The old property dispute")
    # Fufa ji's brother lives in another Sharma household: R4 keeps him away from Mama ji too.
    other_sharma = next(p for p in parties if p.family == "Sharma" and p.id != sharma.id and p.guests[0].age_group == "adult")
    rel("sibling", fufa, other_sharma.guests[0], "Fufa ji's younger brother")

    # Exes: two solo guests from different families.
    solos = [p for p in parties if p.name.endswith("(solo)")]
    if len(solos) >= 2:
        a, b = rng.sample(solos, 2)
        rel("ex", a.guests[0], b.guests[0], "Broke up last year")

    # Families: households with the same surname are cousins or siblings.
    by_fam: dict[str, list[Party]] = {}
    for p in parties:
        if p.family and not p.name.startswith("Friends") and p.id not in (bride.id, groom.id):
            by_fam.setdefault(p.family, []).append(p)
    for plist in by_fam.values():
        for a, b in zip(plist, plist[1:]):
            if rng.random() < 0.6:
                rel(rng.choice(["cousin", "cousin", "sibling"]), a.guests[0], b.guests[0])

    # The couple's friends know each other; a few colleagues across families.
    friends = [p for p in parties if p.name.startswith("Friends")]
    for i, p in enumerate(friends):
        for q in rng.sample(friends[:i] + friends[i + 1:], min(2, len(friends) - 1)):
            rel("friend", rng.choice(p.guests), rng.choice(q.guests))
    adults = [(p, g) for p in parties for g in p.guests if g.age_group == "adult"]
    for _ in range(15):
        (pa, ga), (pb, gb) = rng.sample(adults, 2)
        if pa.id != pb.id:
            rel("colleague", ga, gb)
    return rels


def demo_late_relations() -> list[Relation]:
    """How the late Kapoor family connects to the wedding: Vivek is the groom's mother's brother."""
    groom_mother = next(p for p in build_demo_problem().parties if p.name.startswith("Groom's parents")).guests[3]
    return [Relation(id="rel-late-1", kind="sibling", a="g-late-3", b=groom_mother.id, note="Vivek Kapoor is the groom's mother's brother", source="demo"),
            Relation(id="rel-late-2", kind="parent_of", a="g-late-3", b="g-late-5", source="demo"),
            Relation(id="rel-late-3", kind="spouse", a="g-late-3", b="g-late-4", source="demo")]


def demo_late_party() -> Party:
    """The family that RSVPs the night before: a wheelchair user, an elder, kids."""
    return Party(
        id="p-late-kapoor",
        name="Kapoor household (late RSVP)",
        family="Kapoor",
        late=True,
        guests=[
            Guest(id="g-late-1", name="Ashok Kapoor", age_group="elder"),
            Guest(id="g-late-2", name="Leela Kapoor (Dadi)", age_group="elder", wheelchair=True),
            Guest(id="g-late-3", name="Vivek Kapoor"),
            Guest(id="g-late-4", name="Pooja Kapoor"),
            Guest(id="g-late-5", name="Kabir Kapoor", age_group="child"),
            Guest(id="g-late-6", name="Myra Kapoor", age_group="child"),
        ],
    )
