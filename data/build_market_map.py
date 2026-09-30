"""Map every Super Market market of the tournament to the equivalent Kalshi market.

Writes data/market_map.csv, one row per Super Market market:
    sm_market_id, sm_exchange_id, race, state, district, party, title,
    kalshi_event, kalshi_ticker, kalshi_candidate, polymarket_id, note

Matching is structural, not fuzzy: the Super Market title is parsed into
(race, state/district, party) and the Kalshi event is found by its *title*
("Ohio Senate winner?", "AZ-06 House winner?"), because Kalshi's tickers are not
reliable (e.g. SENATELA-26 is the Kentucky race). `note` is empty on a clean
match; anything else needs a look by hand.

Kalshi's public market-data API needs no key.
Run from the project root: python data/build_market_map.py
"""
import csv
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from supermarket_client import SuperMarket  # noqa: E402

OUT = Path(__file__).resolve().parent / "market_map.csv"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
TOURNAMENT_SLUG = "midterm-elections"
YEAR = "26"

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA",
    "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY",
    "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT",
    "Virginia": "VA", "Washington": "WA", "West Virginia": "WV", "Wisconsin": "WI",
    "Wyoming": "WY",
}
PARTY = {"Democratic": "D", "Republican": "R", "Independent": "I"}
# Kalshi market-ticker suffixes that mean a party (anything else is a named candidate).
KALSHI_PARTY_SUFFIX = {"D": "D", "DEM": "D", "R": "R", "GOP": "R", "REP": "R"}

SM_TITLE = re.compile(r"^Will the (\w+) Party win the (.+?)\?$")


def parse_sm_title(title):
    """'Will the Republican Party win the AZ-06 House race?' -> (race, state, district, party)."""
    m = SM_TITLE.match(title)
    if not m or m.group(1) not in PARTY:
        return None
    party, what = PARTY[m.group(1)], m.group(2)
    if what == "U.S. Senate":
        return "senate_control", "US", "", party
    if what == "U.S. House":
        return "house_control", "US", "", party
    m = re.match(r"^([A-Z]{2})-(\d+) House race$", what)
    if m:
        return "house", m.group(1), str(int(m.group(2))), party
    m = re.match(r"^(.+) (Senate|Governor)$", what)
    if m and m.group(1) in STATES:
        return m.group(2).lower(), STATES[m.group(1)], "", party
    return None


def kalshi_get(path, **params):
    url = f"{KALSHI}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def kalshi_open_events():
    """Every open Kalshi event with its markets (the API has no category filter)."""
    cursor = None
    while True:
        params = {"status": "open", "limit": 200, "with_nested_markets": "true"}
        if cursor:
            params["cursor"] = cursor
        page = kalshi_get("/events", **params)
        yield from page.get("events", [])
        cursor = page.get("cursor")
        if not cursor:
            return


def race_key_of_kalshi_event(event):
    """Kalshi event -> ((race, state, district), year_note) for this cycle's races, else None.

    Kalshi's ticker year is not always the election year (the 2026 New Hampshire and
    Kansas governor races are GOVPARTYNH-28 and GOVPARTYKS-27), so an event also counts
    when its sub_title says 20{YEAR}; a ticker from the next year with no year anywhere
    else is kept as a fallback and flagged in year_note.
    """
    title, ticker = event.get("title", ""), event["event_ticker"]
    sub_title = event.get("sub_title") or ""
    if event.get("category") != "Elections":
        return None
    if ticker == f"CONTROLS-20{YEAR}":
        return ("senate_control", "US", ""), ""
    if ticker == f"CONTROLH-20{YEAR}":
        return ("house_control", "US", ""), ""
    if re.search(r"\(20\d\d\)", title):  # "(2028)" titles are other cycles
        return None
    if re.search(rf"-{YEAR}(\b|[A-Z])", ticker) or f"20{YEAR}" in sub_title:
        year_note = ""
    elif re.search(rf"-{int(YEAR) + 1}\b", ticker):
        year_note = f"Kalshi ticker year is 20{int(YEAR) + 1}: check it is this race"
    else:
        return None
    key = race_key_of_title(title)
    return (key, year_note) if key else None


def race_key_of_title(title):
    title = re.sub(r" \(Party\)$", "", title)
    m = re.match(r"^([A-Z]{2})-(\d+|AL) House winner\?$", title)
    if m:
        district = "1" if m.group(2) == "AL" else str(int(m.group(2)))
        return "house", m.group(1), district
    m = re.match(r"^(.+?) (Senate|Governor|House) winner\?$", title, re.IGNORECASE)
    if m and m.group(1) in STATES:
        race = m.group(2).lower()
        # "Alaska House winner?" is the at-large seat.
        return (race, STATES[m.group(1)], "1" if race == "house" else "")
    return None


def pick_kalshi_market(events, party):
    """(event, ticker, candidate, note) for `party` among the Kalshi events of one race.

    A race can have several events (Alaska: one by candidate, one by party): keep the
    ones where the party market is found without ambiguity.
    """
    picks = [(ev, *pick_in_event(ev, party)) for ev in events]
    good = [p for p in picks if p[1]]
    if len(good) == 1:
        return good[0]
    if len(good) > 1:
        return None, "", "", "several Kalshi events: " + ", ".join(p[0]["event_ticker"] for p in good)
    return None, "", "", "; ".join(f"{p[0]['event_ticker']}: {p[3]}" for p in picks)


def pick_in_event(event, party):
    """(ticker, candidate, note) of the market for `party` inside one Kalshi event."""
    by_party, others = {}, []
    for mk in event.get("markets", []):
        suffix = mk["ticker"].rsplit("-", 1)[-1]
        if suffix in KALSHI_PARTY_SUFFIX:
            by_party.setdefault(KALSHI_PARTY_SUFFIX[suffix], []).append(mk)
        else:
            others.append(mk)
    if party in ("D", "R"):
        found = by_party.get(party, [])
        if len(found) == 1:
            return found[0]["ticker"], found[0].get("yes_sub_title", ""), ""
        return "", "", f"{len(found)} Kalshi markets for party {party}"
    # Independent: the one candidate that is neither D nor R.
    if len(others) == 1:
        return others[0]["ticker"], others[0].get("yes_sub_title", ""), "independent: check candidate"
    names = ", ".join(f"{o['ticker']} ({o.get('yes_sub_title')})" for o in others)
    return "", "", f"independent: pick by hand among [{names}]" if others else "no independent on Kalshi"


def main():
    sm = SuperMarket()
    markets = [m for m in sm.iter_markets(status=None)
               if any((c.get("tournament") or {}).get("slug") == TOURNAMENT_SLUG
                      for c in m.get("contexts") or [])]
    print(f"Super Market: {len(markets)} markets in {TOURNAMENT_SLUG}")

    events, fallback = {}, {}  # race key -> [event]; fallback = next-year tickers
    for ev in kalshi_open_events():
        found = race_key_of_kalshi_event(ev)
        if found:
            key, year_note = found
            ev["_year_note"] = year_note
            (fallback if year_note else events).setdefault(key, []).append(ev)
    for key, evs in fallback.items():
        events.setdefault(key, evs)
    print(f"Kalshi: {len(events)} 20{YEAR} races found")

    rows = []
    for m in markets:
        exchange_id = m["exchanges"][0]["id"] if m.get("exchanges") else ""
        row = {"sm_market_id": m["id"], "sm_exchange_id": exchange_id, "race": "",
               "state": "", "district": "", "party": "", "title": m["title"],
               "kalshi_event": "", "kalshi_ticker": "", "kalshi_candidate": "",
               "polymarket_id": "", "note": ""}
        parsed = parse_sm_title(m["title"])
        if not parsed:
            row["note"] = "title not parsed"
            rows.append(row)
            continue
        race, state, district, party = parsed
        row.update(race=race, state=state, district=district, party=party)
        found = events.get((race, state, district), [])
        if not found:
            row["note"] = "no Kalshi event"
        else:
            ev, ticker, candidate, note = pick_kalshi_market(found, party)
            if ev:
                note = "; ".join(n for n in (note, ev["_year_note"]) if n)
                row.update(kalshi_event=ev["event_ticker"], kalshi_ticker=ticker,
                           kalshi_candidate=candidate)
            row["note"] = note
        rows.append(row)

    rows.sort(key=lambda r: (r["race"], r["state"], int(r["district"] or 0), r["party"]))
    with open(OUT, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    matched = sum(1 for r in rows if r["kalshi_ticker"])
    print(f"Matched {matched}/{len(rows)} to Kalshi -> {OUT.relative_to(ROOT)}")
    for r in rows:
        if r["note"]:
            print(f"  [{r['sm_market_id']}] {r['title']}: {r['note']}")


if __name__ == "__main__":
    main()
