"""Relationship classes from the market map (interim TICKET-008).

Until GET /relationships is verified live (TICKET-002), the InventoryManager classes come
from data/all_markets/market_map.csv, cross-checked with EDA/markets.csv: the markets of
one race (House district, Senate seat, governor, chamber control) form one class.

    Dem market   sign +1      YES = the class outcome
    Rep market   sign -1      YES = the opposite (D and R of a race net out)
    Independent  sign  0      no netting, but its capital counts toward the class cap

A market is left unassigned (it stays a class of its own) when its race is missing, its
party is not D / R / I, its race lacks a D or an R market or has two of one party, or
EDA/markets.csv disagrees with the map about it: printed, never guessed.

    classes, unassigned = build_classes()
    apply_classes(inventory, classes)

Run: python src/relationship_classes.py     (number of classes, unassigned markets)
"""
import csv
import logging
from collections import defaultdict
from pathlib import Path

log = logging.getLogger("supermarket.classes")

ROOT = Path(__file__).resolve().parents[1]
MAP_PATH = ROOT / "data" / "all_markets" / "market_map.csv"
MARKETS_PATH = ROOT / "EDA" / "markets.csv"
SIGNS = {"D": 1, "R": -1, "I": 0}


def class_name(race, state, district):
    if race.endswith("_control"):
        return race
    if race == "house":
        return f"house:{state}-{int(district):02d}" if district else f"house:{state}-AL"
    return f"{race}:{state}"


def _read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _house_check(markets_path):
    """{exchange_id: (state, district int, party)} from EDA/markets.csv (House only)."""
    out = {}
    if markets_path is None or not Path(markets_path).exists():
        return out
    for r in _read(markets_path):
        state, _, dist = r["district"].partition("-")
        out[str(r["exch_id"])] = (state, 0 if dist == "AL" else int(dist), r["party"])
    return out


def build_classes(map_path=MAP_PATH, markets_path=MARKETS_PATH):
    """({class name: {exchange_id: sign}}, [(exchange_id, title, reason)])."""
    check = _house_check(markets_path)
    races, unassigned = defaultdict(list), []
    for r in _read(map_path):
        ex, race, party = str(r["sm_exchange_id"]), r.get("race") or "", r.get("party") or ""
        if not race:
            unassigned.append((ex, r.get("title"), "no race in the map"))
            continue
        if party not in SIGNS:
            unassigned.append((ex, r.get("title"), f"party {party!r} not D / R / I"))
            continue
        if ex in check:
            state, dist, p = check[ex]
            mine = (r.get("state"), int(r["district"] or 0), party)
            if race != "house" or (state, dist, p) != mine:
                unassigned.append((ex, r.get("title"),
                                   f"EDA/markets.csv says {state}-{dist} {p}, map {race} {mine}"))
                continue
        races[class_name(race, r.get("state") or "", r.get("district"))].append(
            (ex, party, r.get("title")))

    classes = {}
    for name, members in sorted(races.items()):
        parties = [p for _, p, _ in members]
        if parties.count("D") != 1 or parties.count("R") != 1 or len(parties) != len(set(parties)):
            for ex, p, title in members:
                unassigned.append((ex, title, f"race {name} has parties {sorted(parties)}"))
            continue
        classes[name] = {ex: SIGNS[p] for ex, p, _ in members}
    return classes, unassigned


def race_groups(map_path=MAP_PATH):
    """{race name: [exchange_id, ...]} of every race with two or more party markets in the
    map (TICKET-066). At most one of them resolves YES; no D / R completeness needed."""
    races = defaultdict(list)
    for r in _read(map_path):
        race = r.get("race") or ""
        if race and (r.get("party") or "") in SIGNS:
            races[class_name(race, r.get("state") or "", r.get("district"))].append(
                str(r["sm_exchange_id"]))
    return {name: sorted(exs, key=int) for name, exs in sorted(races.items())
            if len(set(exs)) >= 2}


def apply_classes(inventory, classes):
    for name, members in classes.items():
        inventory.assign_class(name, members)


def report(classes, unassigned):
    n = sum(len(m) for m in classes.values())
    zero = sorted(ex for m in classes.values() for ex, s in m.items() if s == 0)
    lines = [f"relationship classes: {len(classes)} ({n} markets; sign 0: {', '.join(zero) or '-'})"]
    if unassigned:
        lines.append(f"unassigned markets: {len(unassigned)}")
        lines += [f"  {ex} {title}: {why}" for ex, title, why in unassigned]
    else:
        lines.append("unassigned markets: none")
    return "\n".join(lines)


if __name__ == "__main__":
    print(report(*build_classes()))
