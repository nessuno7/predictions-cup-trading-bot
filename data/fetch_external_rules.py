"""Fetch the resolution rules of the matched Kalshi and Polymarket markets (TICKET-023 part 1).

Kalshi: GET /markets/{ticker} -> rules_primary, rules_secondary, settlement_sources,
expected_expiration_time. Polymarket: Gamma GET /markets/{id} -> description,
resolutionSource, endDate. Writes data/all_markets/external_rules.json keyed by sm_market_id.
"""
import csv, json, time
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "all_markets" / "external_rules.json"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"

def get(url):
    for i in range(4):
        r = requests.get(url, timeout=20)
        if r.status_code == 429:
            time.sleep(2 + 2 * i); continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()

def main():
    with open(ROOT / "data" / "all_markets" / "market_map.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = {}
    for r in rows:
        e = {}
        if r["kalshi_ticker"]:
            try:
                m = get(f"{KALSHI}/markets/{r['kalshi_ticker']}")["market"]
                e["kalshi"] = {k: m.get(k) for k in (
                    "ticker", "title", "yes_sub_title", "rules_primary", "rules_secondary",
                    "settlement_sources", "expected_expiration_time", "expiration_time",
                    "latest_expiration_time", "early_close_condition", "can_close_early")}
            except Exception as ex:
                e["kalshi_error"] = str(ex)
            time.sleep(0.12)
        if r["polymarket_id"]:
            try:
                m = get(f"{GAMMA}/markets/{r['polymarket_id'].split(';')[0]}")  # first leg
                e["polymarket"] = {k: m.get(k) for k in (
                    "id", "question", "description", "resolutionSource", "endDate", "groupItemTitle")}
            except Exception as ex:
                e["polymarket_error"] = str(ex)
            time.sleep(0.12)
        out[r["sm_market_id"]] = e
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print("done", len(out), sum("kalshi" in v for v in out.values()), sum("polymarket" in v for v in out.values()))

if __name__ == "__main__":
    main()
