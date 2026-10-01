"""Split all Super Market bets into four text files inside data/all_markets/.

  house_by_state.txt  - House district races, grouped by state
  national.txt        - House / Senate control
  governor.txt        - Governor races, by state
  senate_by_state.txt - Senate races, by state

Reads data/all_markets/market_map.csv (same 237 markets as the live API).
Run: python data/test_function/split_markets.py
"""
import csv
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE.parent / "all_markets"
MAP = OUT_DIR / "market_map.csv"

FILES = {
    "house": ("house_by_state.txt", "House district races, grouped by state"),
    "national": ("national.txt", "National bets (chamber control)"),
    "governor": ("governor.txt", "Governor races, by state"),
    "senate": ("senate_by_state.txt", "Senate races, by state"),
}


def bucket(race):
    return "national" if race.endswith("_control") else race


def line(r):
    return f"  [market {r['sm_market_id']:>3} | exch {r['sm_exchange_id']:>4}] {r['title']}"


def main():
    rows = list(csv.DictReader(MAP.open(encoding="utf-8")))
    groups = defaultdict(lambda: defaultdict(list))
    for r in rows:
        key = "" if bucket(r["race"]) == "national" else r["state"]
        groups[bucket(r["race"])][key].append(r)

    for b, (name, header) in FILES.items():
        states = groups[b]
        n = sum(len(v) for v in states.values())
        out = [f"{header} - {n} bets", ""]
        for state in sorted(states):
            items = sorted(states[state], key=lambda r: (r["race"], r["district"].zfill(3), r["party"]))
            if state:
                out.append(f"{state} ({len(items)})")
            out += [line(r) for r in items]
            out.append("")
        (OUT_DIR / name).write_text("\n".join(out), encoding="utf-8")
        print(f"{name}: {n} bets in {len(states)} group(s)")


if __name__ == "__main__":
    main()
