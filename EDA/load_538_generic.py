"""Load FiveThirtyEight's generic congressional ballot data, 2018-2026 cycles.

538 shut down in March 2025 and projects.fivethirtyeight.com no longer serves the
CSVs, so we read the last good Wayback Machine snapshots of the official files
(`id_` = raw file, no Wayback rewriting):

  - generic_ballot_averages.csv         daily D/R average, cycles 2018-2024
                                        (last snapshot 2024-12-03; 538 never
                                        published a 2026 average)
  - generic_ballot_polls_historical.csv individual polls, cycles 2018-2024
  - generic_ballot_polls.csv            individual polls, cycle 2026
                                        (end dates 2025-01-12 -> 2025-03-03)

Polls files have one row per (poll_id, question_id, party answer) in wide form
already: `dem`, `rep`, `ind` columns.

Usage:  python EDA/load_538_generic.py        prints a summary, saves cleaned CSVs
        from load_538_generic import load_averages, load_polls
"""

import io
import time
from pathlib import Path

import pandas as pd
import requests

OUT_DIR = Path(__file__).resolve().parent
WAYBACK = "https://web.archive.org/web/{ts}id_/https://projects.fivethirtyeight.com/polls/data/{name}"
AVERAGES_URL = WAYBACK.format(ts="20241203003203", name="generic_ballot_averages.csv")
POLLS_HIST_URL = WAYBACK.format(ts="20250305204633", name="generic_ballot_polls_historical.csv")
POLLS_CURRENT_URL = WAYBACK.format(ts="20250305204633", name="generic_ballot_polls.csv")
RETRIES, DELAY_S = 4, 5
# the averages file leaves `election` blank for 2024
ELECTION_DATES = {2018: "2018-11-06", 2020: "2020-11-03", 2022: "2022-11-08",
                  2024: "2024-11-05", 2026: "2026-11-03"}


def fetch_csv(url):
    """Wayback is flaky ("temporarily offline" HTML pages): retry until we get a CSV."""
    for attempt in range(RETRIES):
        r = requests.get(url, timeout=120)
        if r.status_code == 200 and not r.text.lstrip().startswith("<"):
            return pd.read_csv(io.StringIO(r.text), low_memory=False)
        print(f"  HTTP {r.status_code} / non-CSV from Wayback, retry {attempt + 1}/{RETRIES}")
        time.sleep(DELAY_S * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}")


def load_averages(url=AVERAGES_URL):
    """One row per cycle/date: dem/rep estimate with lo/hi, spread_r_minus_d."""
    df = fetch_csv(url)
    df["date"] = pd.to_datetime(df["date"])
    df["election"] = pd.to_datetime(df["cycle"].map(ELECTION_DATES))
    party = df["candidate"].map({"Democrats": "dem", "Republicans": "rep"})
    wide = df.assign(party=party).pivot_table(
        index=["cycle", "date", "election"], columns="party", values=["pct_estimate", "lo", "hi"])
    wide.columns = [f"{p}_{v}" for v, p in wide.columns]  # dem_pct_estimate, rep_lo, ...
    wide = wide.reset_index()
    wide["spread_r_minus_d"] = wide["rep_pct_estimate"] - wide["dem_pct_estimate"]
    wide["days_to_election"] = (wide["election"] - wide["date"]).dt.days
    return wide.sort_values(["cycle", "date"]).reset_index(drop=True)


def load_polls(hist_url=POLLS_HIST_URL, current_url=POLLS_CURRENT_URL):
    """Individual polls, historical (2018-2024) + current (2026) cycles stacked."""
    df = pd.concat([fetch_csv(hist_url), fetch_csv(current_url)], ignore_index=True)
    for c in ("start_date", "end_date", "election_date"):
        df[c] = pd.to_datetime(df[c], format="mixed")
    df["created_at"] = pd.to_datetime(df["created_at"], format="mixed", errors="coerce")
    df["spread_r_minus_d"] = df["rep"] - df["dem"]
    df["days_to_election"] = (df["election_date"] - df["end_date"]).dt.days
    df = df.drop_duplicates(subset=["poll_id", "question_id"], keep="last")
    return df.sort_values(["cycle", "end_date", "pollster"]).reset_index(drop=True)


def main():
    avg = load_averages()
    polls = load_polls()

    print("averages:")
    for cycle, g in avg.groupby("cycle"):
        last = g[g["date"] <= g["election"]].iloc[-1]
        print(f"  {cycle}: {len(g)} days, {g['date'].min().date()} -> {g['date'].max().date()}  "
              f"last ({last['date'].date()}): D {last['dem_pct_estimate']:.1f} "
              f"R {last['rep_pct_estimate']:.1f} spread R-D {last['spread_r_minus_d']:+.1f}")

    print("polls:")
    for cycle, g in polls.groupby("cycle"):
        print(f"  {cycle}: {len(g)} questions, {g['poll_id'].nunique()} polls, "
              f"end dates {g['end_date'].min().date()} -> {g['end_date'].max().date()}")

    p1, p2 = OUT_DIR / "538_generic_averages.csv", OUT_DIR / "538_generic_polls.csv"
    avg.to_csv(p1, index=False)
    polls.to_csv(p2, index=False)
    print(f"\nsaved {p1.name}, {p2.name}")


if __name__ == "__main__":
    main()
