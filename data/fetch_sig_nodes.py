"""Fetch GET /markets/{id}/nodes for every market in the map (resolution check, TICKET-023).

Writes data/all_markets/sig_contract_details.json {market_id: root node}. Uses the client's
rate limiter, so it can run next to nothing else on the same key (books/sync pools).
"""
import csv, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from rate_limiter import RateLimiter  # noqa: E402
from supermarket_client import SuperMarket  # noqa: E402

OUT = ROOT / "data" / "all_markets" / "sig_contract_details.json"

def main():
    sm = SuperMarket.for_tournament("midterm-elections", limiter=RateLimiter())
    with open(ROOT / "data" / "all_markets" / "market_map.csv", newline="", encoding="utf-8") as f:
        ids = [r["sm_market_id"] for r in csv.DictReader(f)]
    out = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    for i, mid in enumerate(ids):
        if mid in out:
            continue
        r = sm.get_market_nodes(mid)
        out[mid] = {"root": r.get("root"), "settlementDate": r.get("root", {}).get("settlement_date")}
        if i % 20 == 0:
            print(i, mid, flush=True)
            OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print("done", len(out))

if __name__ == "__main__":
    main()
