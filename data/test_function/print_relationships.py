"""Print all current market relationships to the terminal.

Run: python data/test_function/print_relationships.py [tournament-slug]
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from supermarket_client import SuperMarket


def main(slug="midterm-elections"):
    client = SuperMarket.for_tournament(slug)
    rels, cursor = [], None
    while True:
        resp = client.get_relationships(cursor=cursor)
        rels += resp.get("data", [])
        cursor = resp.get("pagination", {}).get("nextCursor")
        if not cursor:
            break

    print(f"{len(rels)} relationships in '{slug}'\n")
    for r in rels:
        print(json.dumps(r, indent=2))
        print("-" * 40)


if __name__ == "__main__":
    main(*sys.argv[1:])
