"""Scrape RealClearPolling generic congressional ballot data, 2014-2026.

RCP pages are a Next.js App Router app: the data is not in __NEXT_DATA__ but in
the React Server Components payload (`self.__next_f.push([1, "..."])` scripts).
We concatenate those chunks, parse each "<id>:<json>" row and pull out:
  - candidatesData[].votes  -> daily RCP average (the chart series)
  - polls[] with type poll / poll_rcp_avg -> individual polls
  - finalData               -> actual national House result

Outputs (next to this script):
  rcp_generic_average.csv, rcp_generic_polls.csv, rcp_final_results.csv

Usage: python EDA/scrape_rcp_generic.py [cycle ...]   (default: all cycles)
Re-running with a subset (e.g. `2026`) replaces only those cycles in the CSVs.
"""

import json
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import requests

OUT_DIR = Path(__file__).resolve().parent
BASE = "https://www.realclearpolling.com/polls/state-of-the-union"
URLS = {
    2026: f"{BASE}/generic-congressional-vote",
    **{y: f"{BASE}/{y}/generic-congressional-vote" for y in (2024, 2022, 2020, 2018, 2016, 2014)},
}
ELECTION_DATES = {
    2014: date(2014, 11, 4), 2016: date(2016, 11, 8), 2018: date(2018, 11, 6),
    2020: date(2020, 11, 3), 2022: date(2022, 11, 8), 2024: date(2024, 11, 5),
    2026: date(2026, 11, 3),
}
# A bare browser User-Agent gets a DataDome 403; the full Accept headers pass.
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
DELAY_S = 2.5
POLL_TYPES = {"poll", "poll_rcp_avg"}


# --------------------------------------------------------------------------- fetch

def fetch_html(url):
    # No shared Session: re-sending the datadome cookie gets the next page a 403.
    for attempt in range(2):
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and "self.__next_f.push" in r.text:
            return r.text
        print(f"  requests got HTTP {r.status_code}")
        time.sleep(10)
    print("  falling back to Playwright")
    return fetch_html_playwright(url)


def fetch_html_playwright(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=HEADERS["User-Agent"])
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        html = page.content()
        browser.close()
    if "self.__next_f.push" not in html:
        raise RuntimeError(f"no RSC payload in {url} (blocked?)")
    return html


# --------------------------------------------------------------------------- parse

def rsc_rows(html):
    """Decode the Next.js flight payload into a list of parsed JSON rows."""
    chunks = re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", html, re.S)
    flight = "".join(c[1] for c in map(json.loads, chunks) if len(c) > 1 and isinstance(c[1], str))
    rows = []
    for part in re.split(r"\n(?=[0-9a-f]{1,4}:)", flight):
        _, _, payload = part.partition(":")
        try:
            rows.append(json.loads(payload))
        except ValueError:
            pass  # module refs ("I[...]") and text rows ("T...")
    return rows


def walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


def party_values(candidates):
    """{'D': float, 'R': float} from an RCP candidate list."""
    out = {}
    for c in candidates or []:
        aff = (c.get("affiliation") or c.get("name") or "").lower()
        key = "D" if aff.startswith("democrat") else "R" if aff.startswith("republican") else None
        if key and c.get("value") not in (None, "", "--"):
            out[key] = float(c["value"])
    return out


def parse_md(md, year):
    m, d = (int(x) for x in md.strip().split("/")[:2])
    return date(year, m, d)


def poll_dates(p, cycle):
    """(start, end) dates. Prefer data_start/end_date (full year); else infer from 'M/D - M/D'."""
    try:
        return (datetime.strptime(p["data_start_date"], "%Y/%m/%d").date(),
                datetime.strptime(p["data_end_date"], "%Y/%m/%d").date())
    except (KeyError, TypeError, ValueError):
        pass
    start_s, _, end_s = p["date"].partition("-")
    end_s = end_s or start_s
    election = ELECTION_DATES[cycle]
    end = parse_md(end_s, election.year)
    if end > election:  # e.g. 12/15 in a cycle polled before November -> previous year
        end = parse_md(end_s, election.year - 1)
    start = parse_md(start_s, end.year)
    if start > end:  # spans New Year: 12/28 - 1/3
        start = parse_md(start_s, end.year - 1)
    return start, end


def parse_sample(s):
    s = (s or "").strip()
    m = re.match(r"^(\d[\d,]*)?\s*([A-Za-z]+)?$", s)
    if not m:
        return None, None
    n = int(m.group(1).replace(",", "")) if m.group(1) else None
    return n, (m.group(2) or "").upper() or None


def parse_page(html, cycle):
    election = ELECTION_DATES[cycle]
    avg, polls, final = {}, {}, None
    for row in rsc_rows(html):
        for node in walk(row):
            # chart series: candidatesData = [{name, votes:[{date, value}]}, ...]
            cands = node.get("candidatesData")
            if isinstance(cands, list) and cands and isinstance(cands[0], dict) and "votes" in cands[0]:
                for c in cands:
                    key = "D" if c["name"].lower().startswith("democrat") else "R" if c["name"].lower().startswith("republican") else None
                    if not key:
                        continue
                    for v in c["votes"]:
                        if v.get("value") in (None, ""):
                            continue
                        d = datetime.fromisoformat(v["date"].lstrip("$D").replace("Z", "+00:00")).date()
                        avg.setdefault(d, {})[key] = float(v["value"])
            if node.get("type") in POLL_TYPES and "candidate" in node:
                vals = party_values(node["candidate"])
                if "D" not in vals or "R" not in vals:
                    continue
                start, end = poll_dates(node, cycle)
                n, pop = parse_sample(node.get("sampleSize"))
                pid = node.get("id") or (node["pollster"], start, end)
                polls[pid] = {
                    "cycle": cycle, "pollster": node["pollster"].strip(),
                    "start_date": start, "end_date": end,
                    "sample_size": n, "population": pop,
                    "dem": vals["D"], "rep": vals["R"],
                    "spread_r_minus_d": round(vals["R"] - vals["D"], 2),
                    "days_to_election": (election - end).days,
                    "in_final_average": node["type"] == "poll_rcp_avg",
                }
            fd = node.get("finalData")
            if isinstance(fd, dict) and fd.get("candidates"):
                vals = party_values(fd["candidates"])
                if "D" in vals and "R" in vals:
                    final = {"cycle": cycle, "dem_actual": vals["D"], "rep_actual": vals["R"],
                             "margin_r_minus_d_actual": round(vals["R"] - vals["D"], 2)}

    avg_rows = [{"cycle": cycle, "date": d, "dem_avg": v["D"], "rep_avg": v["R"],
                 "spread_r_minus_d": round(v["R"] - v["D"], 2), "election_date": election,
                 "days_to_election": (election - d).days}
                for d, v in sorted(avg.items()) if "D" in v and "R" in v]
    poll_rows = sorted(polls.values(), key=lambda p: (p["end_date"], p["pollster"]))
    return avg_rows, poll_rows, final


# --------------------------------------------------------------------------- main

def merge_save(df_new, name, cycles, sort_cols):
    path = OUT_DIR / name
    if path.exists() and set(cycles) != set(URLS):
        old = pd.read_csv(path)
        df_new = pd.concat([old[~old["cycle"].isin(cycles)], df_new], ignore_index=True)
    df_new = df_new.drop_duplicates().sort_values(sort_cols)
    df_new.to_csv(path, index=False)
    return path


def main(cycles):
    all_avg, all_polls, finals, warnings = [], [], [], []

    for i, cycle in enumerate(cycles):
        if i:
            time.sleep(DELAY_S)
        print(f"[{cycle}] {URLS[cycle]}")
        avg, polls, final = parse_page(fetch_html(URLS[cycle]), cycle)
        all_avg += avg
        all_polls += polls
        if final:
            finals.append(final)

        election = ELECTION_DATES[cycle]
        if avg:
            pre = [r for r in avg if r["date"] <= election]
            last = pre[-1] if pre else avg[-1]
            span = (avg[-1]["date"] - avg[0]["date"]).days
            print(f"  average: {len(avg)} days, {avg[0]['date']} -> {avg[-1]['date']}  "
                  f"last pre-election ({last['date']}): D {last['dem_avg']} R {last['rep_avg']} "
                  f"spread R-D {last['spread_r_minus_d']:+.1f}")
            if span < 180 or len(avg) < 0.8 * (span + 1):
                warnings.append(f"{cycle}: average covers {span + 1} days with {len(avg)} rows")
        else:
            warnings.append(f"{cycle}: no average series found")
        if polls:
            print(f"  polls: {len(polls)}, end dates {polls[0]['end_date']} -> {polls[-1]['end_date']}, "
                  f"{sum(p['in_final_average'] for p in polls)} in current/final average")
        if len(polls) < 30:
            warnings.append(f"{cycle}: only {len(polls)} polls")
        print(f"  final result: {final if final else 'not shown'}")

    p1 = merge_save(pd.DataFrame(all_avg), "rcp_generic_average.csv", cycles, ["cycle", "date"])
    p2 = merge_save(pd.DataFrame(all_polls), "rcp_generic_polls.csv", cycles, ["cycle", "end_date", "pollster"])
    print(f"\nsaved {p1.name}, {p2.name}", end="")
    if finals:
        p3 = merge_save(pd.DataFrame(finals), "rcp_final_results.csv", cycles, ["cycle"])
        print(f", {p3.name}")
    missing = [c for c in cycles if c not in {f["cycle"] for f in finals} and ELECTION_DATES[c] < date.today()]
    if missing:
        print(f"no final result on page for: {missing}")
    for w in warnings:
        print(f"WARNING {w}")


if __name__ == "__main__":
    main([int(a) for a in sys.argv[1:]] or sorted(URLS))
