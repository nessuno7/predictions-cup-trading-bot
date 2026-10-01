"""EDA pipeline for the district-level House fair-value model (2026 midterms).

Model this feeds:
    margin_it = alpha + beta*lean_it + delta*incumbent_it + u_t + eps_it
    margin    = R minus D share of the two-party House vote, percentage points
    lean      = district presidential margin (R-D) - national presidential margin
    u_t       = national environment of year t (random effect)
plus sigma(d): how the generic-ballot error vs the final national House vote
shrinks with d = days to election.

Inputs (read only, all in this folder):
    MEDLS-house-result-by-district.tab                   MIT Election Lab House results
    2008-2012-2016-2020-presidential-election-results.tsv The Downballot, pres by CD
    2020-2024-presidential-election-results.tsv          The Downballot, pres by CD
    rcp_generic_average.csv, rcp_final_results.csv       RealClearPolling generic ballot
    538_generic_averages.csv                             FiveThirtyEight generic ballot

Outputs (this folder): eda_results.json and eda_*.png

Usage:  python EDA/eda_pipeline.py
        from eda_pipeline import load_eda_results
        results, panel = load_eda_results("EDA/eda_results.json")
"""

import json
from pathlib import Path

import pandas as pd


def load_eda_results(path):
    """Return (results dict, district_panel as a DataFrame) from eda_results.json."""
    with open(path, encoding="utf-8") as f:
        results = json.load(f)
    panel = pd.DataFrame(results.get("district_panel") or [])
    return results, panel


# ---------------------------------------------------------------------------
# Pipeline. scipy / statsmodels / matplotlib are imported inside the steps so
# that importing load_eda_results stays light.
# ---------------------------------------------------------------------------

import math
import re
import unicodedata
import warnings
from datetime import datetime, timezone

import numpy as np

HERE = Path(__file__).resolve().parent
OUT_JSON = HERE / "eda_results.json"

F_MEDSL = HERE / "MEDLS-house-result-by-district.tab"
F_PRES_OLD = HERE / "2008-2012-2016-2020-presidential-election-results.tsv"
F_PRES_NEW = HERE / "2020-2024-presidential-election-results.tsv"
F_RCP_AVG = HERE / "rcp_generic_average.csv"
F_RCP_FINAL = HERE / "rcp_final_results.csv"
F_538_AVG = HERE / "538_generic_averages.csv"
INPUT_FILES = [F_MEDSL, F_PRES_OLD, F_PRES_NEW, F_RCP_AVG, HERE / "rcp_generic_polls.csv",
               F_RCP_FINAL, F_538_AVG, HERE / "538_generic_polls.csv"]

MODEL_YEARS = range(2012, 2025)
MIDTERMS = [2014, 2018, 2022]
ELECTION_DATES = {2014: "2014-11-04", 2016: "2016-11-08", 2018: "2018-11-06",
                  2020: "2020-11-03", 2022: "2022-11-08", 2024: "2024-11-05",
                  2026: "2026-11-03"}
# R-D national popular vote margins, used because the Downballot files only
# carry percentages (no raw vote totals to sum)
NATIONAL_PRES_MARGIN = {2008: -7.3, 2012: -3.9, 2016: -2.1, 2020: -4.5, 2024: 1.5}
# No lookahead: most recent presidential election strictly before House year t
PRES_FOR_HOUSE = {2012: 2008, 2014: 2012, 2016: 2012, 2018: 2016, 2020: 2016,
                  2022: 2020, 2024: 2020}

# Mid-decade redraws. File 1 is on the lines used in the 2020 election, file 2
# on the lines used in 2024. A state listed for year t used DIFFERENT lines in t
# than the file covering t, so its lean is NaN for that year.
#   2012-2014: FL (new map 2016), VA (2016), NC (2016 and 2020), PA (2018)
#   2016: NC (2020 map), PA (2018 map);  2018: NC (2020 map)
#   2022: AL, GA, LA, NY, NC, OH all used a different map in 2024
LINES_DIFFER = {2012: {"FL", "VA", "NC", "PA"}, 2014: {"FL", "VA", "NC", "PA"},
                2016: {"NC", "PA"}, 2018: {"NC"}, 2020: set(),
                2022: {"AL", "GA", "LA", "NY", "NC", "OH"}, 2024: set()}
# States whose House lines changed vs the previous election (for incumbency)
REDRAWN_VS_PREVIOUS = {2016: {"FL", "VA", "NC"}, 2018: {"PA"}, 2020: {"NC"},
                       2024: {"AL", "GA", "LA", "NY", "NC", "OH"}}
DECENNIAL_YEARS = {1982, 1992, 2002, 2012, 2022}
# States that adopted new maps for 2026 as of mid-2026 (from public reporting,
# NOT derived from these files; verify before relying on it)
LIKELY_REDRAWN_FOR_2026 = ["CA", "MO", "NC", "OH", "TX", "UT"]

D_LABELS = {"DEMOCRAT", "DEMOCRATIC", "DEMOCRATIC-FARMER-LABOR", "DEMOCRATIC-FARM-LABOR",
            "DEMOCRATIC-NONPARTISAN LEAGUE", "DEMOCRATIC-NPL"}
# INDEPENDENT-REPUBLICAN = MN GOP name until 1995; "REPUBLICAN, LIBERTARIAN" = VT 2024 R nominee
R_LABELS = {"REPUBLICAN", "INDEPENDENT-REPUBLICAN", "REPUBLICAN, LIBERTARIAN"}
# Rows that are not votes for anyone; dropped from totals (SCATTERING / OTHER are kept as other votes)
NONVOTE_RE = re.compile(r"^(BLANK|VOID|UNDER ?VOTE|OVER ?VOTE|EXHAUSTED)")
SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}
NICKNAMES = [{"WILLIAM", "BILL", "WILL", "BILLY"}, {"ROBERT", "BOB", "BOBBY", "ROB"},
             {"JAMES", "JIM", "JIMMY"}, {"MICHAEL", "MIKE"}, {"THOMAS", "TOM", "TOMMY"},
             {"RICHARD", "DICK", "RICK", "RICH"}, {"CHARLES", "CHUCK", "CHARLIE"},
             {"JOSEPH", "JOE"}, {"DANIEL", "DAN", "DANNY"}, {"DAVID", "DAVE"},
             {"STEPHEN", "STEVEN", "STEVE"}, {"ANTHONY", "TONY"}, {"EDWARD", "ED", "TED"},
             {"THEODORE", "TED"}, {"JOHN", "JACK", "JOHNNY"}, {"ELIZABETH", "LIZ", "BETSY", "BETH"},
             {"KATHERINE", "KATHY", "KATE", "KATIE", "CATHERINE", "CATHY"},
             {"MARGARET", "PEG", "PEGGY", "MAGGIE"}, {"HENRY", "HANK"}, {"GERALD", "JERRY"},
             {"KENNETH", "KEN", "KENNY"}, {"RONALD", "RON"}, {"DONALD", "DON"},
             {"GREGORY", "GREG"}, {"PATRICK", "PAT"}, {"PATRICIA", "PAT", "PATTY"},
             {"SUSAN", "SUE", "SUZANNE"}, {"DEBORAH", "DEBBIE", "DEBRA", "DEB"},
             {"ANDREW", "ANDY", "DREW"}, {"TIMOTHY", "TIM"}, {"BENJAMIN", "BEN"},
             {"FREDERICK", "FRED"}, {"DOUGLAS", "DOUG"}, {"MATTHEW", "MATT"},
             {"CHRISTOPHER", "CHRIS"}, {"CHRISTINE", "CHRIS"}, {"NICHOLAS", "NICK"},
             {"ALBERT", "AL"}, {"ALAN", "AL"}, {"ALEXANDER", "ALEX"}, {"SAMUEL", "SAM"},
             {"ABIGAIL", "ABBY"}, {"JENNIFER", "JENNY", "JEN"}, {"VINCENT", "VINCE"},
             {"RAYMOND", "RAY"}, {"LAWRENCE", "LARRY"}, {"GARRETT", "GARY"}]

CAT_COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300",
              "#4a3aa7", "#e34948"]  # fixed categorical order (dataviz reference palette)
INK, INK2, GRID = "#0b0b0b", "#52514e", "#e4e3df"

LOG = []


def log(msg):
    """Print a cleaning decision / warning and keep it for the JSON."""
    LOG.append(msg)
    print(f"  [log] {msg}")


def section(title):
    print("\n" + "=" * 78 + f"\n{title}\n" + "=" * 78)


# ---------------------------------------------------------------------------
# Step 0: inspect inputs
# ---------------------------------------------------------------------------

def read_medsl():
    """The .tab file is actually comma separated: sniff the separator from the header."""
    with open(F_MEDSL, "rb") as f:
        head = f.readline().decode("latin-1")
    sep = "\t" if head.count("\t") > head.count(",") else ","
    try:
        df = pd.read_csv(F_MEDSL, sep=sep, encoding="utf-8", low_memory=False)
        enc = "utf-8"
    except UnicodeDecodeError:
        df = pd.read_csv(F_MEDSL, sep=sep, encoding="latin-1", low_memory=False)
        enc = "latin-1"
    log(f"MEDSL file read with sep={sep!r} (despite the .tab extension) and encoding={enc}")
    return df


def inspect(name, df, cats=()):
    print(f"\n--- {name}: shape {df.shape}")
    print(df.dtypes.to_string())
    print(df.head(3).to_string())
    for c in cats:
        vc = df[c].value_counts(dropna=False)
        shown = vc.head(25).to_dict()
        print(f"  {c}: {len(vc)} unique -> {shown}{' ...' if len(vc) > 25 else ''}")


def step0_inspect():
    section("STEP 0: inspect inputs")
    medsl = read_medsl()
    inspect("MEDSL House", medsl, ["year", "stage", "special", "runoff", "mode", "writein",
                                    "fusion_ticket", "unofficial", "version", "party"])
    for f in (F_PRES_OLD, F_PRES_NEW):
        raw = pd.read_csv(f, sep="\t", header=None, dtype=str, keep_default_na=False)
        print(f"\n--- {f.name}: raw shape {raw.shape}, header rows:")
        print(raw.head(4).to_string())
    for f, cats in ((F_RCP_AVG, ["cycle"]), (F_RCP_FINAL, []), (F_538_AVG, ["cycle"])):
        inspect(f.name, pd.read_csv(f), cats)
    for f in (HERE / "rcp_generic_polls.csv", HERE / "538_generic_polls.csv"):
        d = pd.read_csv(f, low_memory=False)
        print(f"\n--- {f.name}: shape {d.shape} (individual polls; not used, the averages are)")
        print(f"  columns: {list(d.columns)}")
    return medsl


# ---------------------------------------------------------------------------
# Step 1: clean MEDSL -> one row per (year, state, district)
# ---------------------------------------------------------------------------

def norm_tokens(name):
    """Upper-case ASCII tokens, nicknames in quotes/parens, suffixes and initials dropped."""
    s = str(name)
    s = re.sub(r"[\"“”(].*?[\"“”)]", " ", s)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().upper()
    s = re.sub(r"[-/]", " ", s)
    s = re.sub(r"[^A-Z ]", "", s)
    toks = [t for t in s.split() if t not in SUFFIXES and len(t) > 1]
    return toks


def cand_key(name):
    return " ".join(norm_tokens(name))


def same_first(a, b):
    if a == b or a[0] == b[0]:
        return True
    return any(a in g and b in g for g in NICKNAMES)


def names_match(a, b):
    """Same person? last names equal and first names equal / same initial / nickname."""
    ta, tb = norm_tokens(a), norm_tokens(b)
    if not ta or not tb or ta[-1] != tb[-1]:
        return False
    return same_first(ta[0], tb[0])


def party_class(label):
    if label in D_LABELS:
        return "D"
    if label in R_LABELS:
        return "R"
    return "O"


def step1_clean(medsl):
    section("STEP 1: clean MEDSL House results")
    m = medsl.copy()
    n0 = len(m)

    # party mapping, printed in full
    labels = sorted(m["party"].dropna().unique())
    mapping = {p: party_class(p) for p in labels}
    print(f"Party mapping -> D: {sorted(k for k, v in mapping.items() if v == 'D')}")
    print(f"Party mapping -> R: {sorted(k for k, v in mapping.items() if v == 'R')}")
    others = sorted(k for k, v in mapping.items() if v == "O")
    print(f"Party mapping -> other ({len(others)} labels, plus missing party): {others}")
    log("Party map: D = DEMOCRAT/DEMOCRATIC/DFL/DEM-NPL variants; R = REPUBLICAN, "
        "INDEPENDENT-REPUBLICAN (MN 1992), 'REPUBLICAN, LIBERTARIAN' (VT 2024); "
        "'WRITE-IN (REPUBLICAN)'/'WRITE-IN (DEMOCRATIC)' (AZ/MD 2020 write-ins) and all else = other")

    # filters
    gen = m["stage"].eq("GEN")
    special = m["special"].astype(bool)
    runoff = m["runoff"].astype(str).str.upper().eq("TRUE")
    log(f"Dropped {(~gen).sum()} primary rows (stage != GEN: TX 1996)")
    log(f"Dropped {(gen & special).sum()} special-election rows (TX 1996 and 2006 court-ordered specials)")
    log(f"Dropped {(gen & ~special & runoff).sum()} runoff rows (TX 1996, LA 2002)")
    m = m[gen & ~special & ~runoff].copy()
    if (m["state_po"] == "DC").any():
        log(f"Dropped {(m['state_po'] == 'DC').sum()} DC delegate rows (non-voting seat, not in Downballot)")
        m = m[m["state_po"] != "DC"]

    # vote modes: TOTAL rows where a candidate has them, else the sum of the modes
    m["party_cls"] = m["party"].map(mapping).fillna("O")
    m["cand_key"] = m["candidate"].map(cand_key)
    line = ["year", "state_po", "district", "cand_key", "party"]
    has_total = m.assign(t=m["mode"].eq("TOTAL")).groupby(line, dropna=False)["t"].transform("any")
    dropped_modes = (has_total & ~m["mode"].eq("TOTAL")).sum()
    m = m[~has_total | m["mode"].eq("TOTAL")]
    log(f"Vote modes in file: {sorted(m['mode'].unique())}; dropped {dropped_modes} non-TOTAL rows "
        "duplicated by a TOTAL row (no double counting)")

    # unreported votes (FL lists unopposed winners with -1/0/1 votes)
    bad = m["candidatevotes"] <= 1
    nr_races = set(map(tuple, m.loc[bad & (m["totalvotes"] <= 1), ["year", "state_po", "district"]].values))
    log(f"{len(nr_races)} races have no reported votes (FL unopposed, votes in -1..1); votes set to 0, flagged")
    m.loc[m["candidatevotes"] < 0, "candidatevotes"] = 0

    m["nonvote"] = m["candidate"].fillna("").str.upper().str.match(NONVOTE_RE)
    log(f"{m['nonvote'].sum()} BLANK/VOID/UNDER/OVER/EXHAUSTED rows excluded from total_votes")
    m = m[~m["nonvote"]]

    # fusion: one candidate per race, all party lines summed
    race = ["year", "state_po", "district"]
    fused = (m.groupby(race + ["cand_key"], dropna=False)
             .agg(candidate=("candidate", "first"), votes=("candidatevotes", "sum"),
                  lines=("party", lambda s: sorted(set(s.dropna()))),
                  classes=("party_cls", lambda s: set(s)),
                  writein=("writein", "all"), unofficial=("unofficial", "any"))
             .reset_index())
    multi = fused["lines"].map(len) > 1
    log(f"Fusion: {multi.sum()} candidate-races appear on more than one party line "
        f"({sorted(fused.loc[multi, 'state_po'].unique())}); their lines were summed per candidate")

    def cls(c):
        if "D" in c and "R" in c:
            return "DR"
        return "D" if "D" in c else "R" if "R" in c else "O"
    fused["pcls"] = fused["classes"].map(cls)
    fused.loc[fused["cand_key"].eq("") | fused["writein"], "pcls"] = "O"
    n_dr = (fused["pcls"] == "DR").sum()
    log(f"{n_dr} candidates were on both the D and R lines (cross-endorsed, NY 1976-1990): race flagged")

    # race level
    def agg_race(g):
        g = g.sort_values("votes", ascending=False)
        top = g.iloc[0]
        second_cls = g.iloc[1]["pcls"] if len(g) > 1 else None
        return pd.Series({
            "dem_votes": g.loc[g["pcls"] == "D", "votes"].sum(),
            "rep_votes": g.loc[g["pcls"] == "R", "votes"].sum(),
            "total_votes": g["votes"].sum(),
            "n_dem": (g["pcls"] == "D").sum(), "n_rep": (g["pcls"] == "R").sum(),
            "winner_name": top["candidate"], "winner_key": top["cand_key"],
            "winner_party": top["pcls"] if top["pcls"] in ("D", "R") else "O",
            "top2_same_party": second_cls is not None and top["pcls"] == second_cls and top["pcls"] in ("D", "R"),
            "cross_endorsed": (g["pcls"] == "DR").any(),
            "unofficial": g["unofficial"].any(),
        })
    races = fused.groupby(race).apply(agg_race, include_groups=False).reset_index()

    # district ids; a state with a single district coded 1 is at-large too
    nd = races.groupby(["year", "state_po"])["district"].transform("nunique")
    al = (races["district"] == 0) | ((nd == 1) & (races["district"] == 1))
    log(f"{((nd == 1) & (races['district'] == 1)).sum()} single-district state-years coded as district 1 -> AL")
    races["district_id"] = np.where(al, races["state_po"] + "-AL",
                                    races["state_po"] + "-" + races["district"].astype(int).astype(str).str.zfill(2))
    races = races.rename(columns={"state_po": "state"})

    two = races["dem_votes"] + races["rep_votes"]
    races["margin"] = np.where(two > 0, 100 * (races["rep_votes"] - races["dem_votes"]) / two.where(two > 0), np.nan)

    # flags
    races["flag_no_votes_reported"] = [(y, s, d) in nr_races for y, s, d in
                                       zip(races["year"], races["state"], races["district"])]
    races["flag_uncontested"] = (races["dem_votes"] <= 0) | (races["rep_votes"] <= 0)
    races["flag_same_party"] = races["top2_same_party"] & races["flag_uncontested"]
    races["flag_louisiana"] = races["state"] == "LA"
    races["flag_rcv"] = ((races["state"] == "ME") & (races["year"] >= 2018)) | \
                        ((races["state"] == "AK") & (races["year"] >= 2022))
    races["flag_cross_endorsed"] = races["cross_endorsed"].astype(bool)
    races["flag_unofficial"] = races["unofficial"].astype(bool)
    races["exclude_model"] = races[["flag_uncontested", "flag_same_party", "flag_louisiana",
                                    "flag_rcv", "flag_cross_endorsed"]].any(axis=1)
    races["in_model_years"] = races["year"].between(2012, 2024)
    races = races.drop(columns=["top2_same_party", "cross_endorsed", "unofficial"])

    log("RCV: AK 2022+ rows are first-round counts; ME 2018+ rows look like final-round (or mixed) "
        "tallies with an 'EXHAUSTED' line, first round is not available in MEDSL. Both flagged and excluded")
    log("NC-09 2018 (never certified) and WV 2018 rows are marked unofficial in MEDSL: flagged, kept")
    log("Louisiana: November rows are the jungle primary (December runoffs dropped); winner may be wrong, excluded")
    log("Specials between cycles are not in the file: a member who won a special counts as non-incumbent")

    w = races["in_model_years"]
    print(f"\nRows: {n0} raw candidate rows -> {len(races)} district-years ({w.sum()} in 2012-2024)")
    for f in ["flag_uncontested", "flag_same_party", "flag_louisiana", "flag_rcv", "flag_cross_endorsed",
              "flag_unofficial", "flag_no_votes_reported", "exclude_model"]:
        print(f"  {f:28s} all years {races[f].sum():5d}   2012-2024 {races.loc[w, f].sum():4d}")
    print(races[w].groupby("year").size().rename("districts").to_frame().T.to_string())
    return races.sort_values(["year", "state", "district"]).reset_index(drop=True), fused, mapping


# ---------------------------------------------------------------------------
# Step 2: incumbency
# ---------------------------------------------------------------------------

def step2_incumbency(races, fused):
    section("STEP 2: incumbency")
    cands = fused[fused["pcls"].isin(["D", "R"])].rename(columns={"state_po": "state"})
    by_race = {k: g for k, g in cands.groupby(["year", "state", "district"])}
    winners = races.set_index(["year", "district_id"])
    win_by_state = {k: g for k, g in races.groupby(["year", "state"])}

    inc, method = [], []
    counts = {"same_district": 0, "statewide": 0, "nan_no_previous": 0, "nan_ambiguous": 0,
              "nan_incumbent_not_major": 0}
    for r in races.itertuples():
        prev = r.year - 2
        c = by_race.get((r.year, r.state, r.district))
        c = c if c is not None else cands.iloc[0:0]
        redrawn = r.year in DECENNIAL_YEARS or r.state in REDRAWN_VS_PREVIOUS.get(r.year, set()) \
            or r.year < 2012
        single = r.district_id.endswith("-AL")
        if (prev, r.state) not in win_by_state:
            inc.append(np.nan); method.append("no_previous_election"); counts["nan_no_previous"] += 1
            continue
        if single or not redrawn:
            if (prev, r.district_id) not in winners.index:
                inc.append(np.nan); method.append("no_previous_race"); counts["nan_no_previous"] += 1
                continue
            w = winners.loc[(prev, r.district_id)]
            hits = c[np.array([names_match(w["winner_name"], n) for n in c["candidate"]], dtype=bool)]
            meth = "same_district"
        else:
            # lines changed: did any member elected statewide last time run here?
            ws = win_by_state[(prev, r.state)]["winner_name"].tolist()
            hits = c[np.array([any(names_match(w, n) for w in ws) for n in c["candidate"]], dtype=bool)]
            meth = "statewide_after_redistricting" if r.year >= 2012 else "statewide_pre2012"
        parties = set(hits["pcls"])
        if len(parties) == 0:
            # the previous winner may still be running as a minor-party candidate
            if meth == "same_district":
                allc = fused[(fused["year"] == r.year) & (fused["state_po"] == r.state)
                             & (fused["district"] == r.district)]
                if any(names_match(w["winner_name"], n) for n in allc["candidate"]):
                    inc.append(np.nan); method.append(meth + "_incumbent_not_major")
                    counts["nan_incumbent_not_major"] += 1
                    continue
            inc.append(0)
        elif len(parties) == 1:
            inc.append(1 if parties == {"R"} else -1)
        else:
            inc.append(np.nan); meth += "_ambiguous"; counts["nan_ambiguous"] += 1
        method.append(meth)
        counts["same_district" if meth == "same_district" else "statewide"] += 1
    races["incumbent"] = inc
    races["incumbency_method"] = method
    w = races["in_model_years"]
    log(f"Incumbency (all years): {counts}")
    log(f"Incumbency 2012-2024: {races.loc[w, 'incumbent'].value_counts(dropna=False).to_dict()} "
        f"(NaN = no previous election in data, incumbent-vs-incumbent after a redraw, or incumbent on a minor line)")
    log("After a redraw (2012, 2022, FL/VA/NC 2016, PA 2018, NC 2020, AL/GA/LA/NY/NC/OH 2024) a candidate counts "
        "as incumbent if they won ANY district of the state last time; D-vs-R incumbent pairings -> NaN")
    print(pd.crosstab(races.loc[w, "year"], races.loc[w, "incumbent"].fillna(9).map(
        {-1: "D inc", 0: "open", 1: "R inc", 9: "NaN"})).to_string())
    return races


# ---------------------------------------------------------------------------
# Step 3: presidential lean
# ---------------------------------------------------------------------------

D_PRES, R_PRES = {"Biden", "Clinton", "Obama", "Harris"}, {"Trump", "Romney", "McCain"}


def parse_downballot(path):
    """Long table: district_id, pres_year, dem_pct, rep_pct, margin_given_d_minus_r, incumbent."""
    raw = pd.read_csv(path, sep="\t", header=None, dtype=str, keep_default_na=False)
    is_data = raw[0].str.match(r"^[A-Z]{2}-(\d{2}|AL)$")
    first = int(is_data.values.argmax())
    hdr = raw.iloc[:first]
    year_of, label_of = {}, {}
    for r in hdr.index:
        cur = None
        for c in raw.columns:
            v = hdr.at[r, c].strip()
            if re.fullmatch(r"(19|20)\d\d", v):
                cur = int(v)
                year_of[c] = cur
            elif cur is not None and c not in year_of and c >= 3:
                year_of[c] = cur
            if v and not re.fullmatch(r"(19|20)\d\d", v):
                label_of[c] = v
    data = raw[is_data].reset_index(drop=True)
    rows = []
    for yr in sorted(set(year_of.values())):
        cols = [c for c in year_of if year_of[c] == yr]
        get = lambda names: next((c for c in cols if label_of.get(c) in names), None)
        cd, cr, cm = get(D_PRES), get(R_PRES), get({"Margin"})
        out = pd.DataFrame({
            "district_id": data[0], "incumbent_name": data[1], "incumbent_party": data[2],
            "pres_year": yr,
            "dem_cand": label_of[cd], "rep_cand": label_of[cr],
            "dem_pct": pd.to_numeric(data[cd]), "rep_pct": pd.to_numeric(data[cr]),
            "margin_given_d_minus_r": pd.to_numeric(data[cm]) if cm is not None else np.nan})
        rows.append(out)
    return pd.concat(rows, ignore_index=True)


def step3_lean(races):
    section("STEP 3: presidential lean (Downballot)")
    old, new = parse_downballot(F_PRES_OLD), parse_downballot(F_PRES_NEW)
    seats = lambda d: d.drop_duplicates("district_id")["district_id"].str[:2].value_counts()
    s_old, s_new = seats(old), seats(new)

    # ---- which lines? evidence, and a hard stop if it does not hold
    print(f"{F_PRES_OLD.name}: pres years {sorted(old.pres_year.unique())}, {len(s_old.index)} states, "
          f"{s_old.sum()} districts")
    print(f"{F_PRES_NEW.name}: pres years {sorted(new.pres_year.unique())}, {len(s_new.index)} states, "
          f"{s_new.sum()} districts")
    diff = pd.DataFrame({"file1": s_old, "file2": s_new}).fillna(0).astype(int)
    diff = diff[diff.file1 != diff.file2]
    print("Seat counts that differ between the files (2010 vs 2020 apportionment):")
    print(diff.T.to_string())
    inc_old = old.drop_duplicates("district_id").set_index("district_id")["incumbent_name"]
    inc_new = new.drop_duplicates("district_id").set_index("district_id")["incumbent_name"]
    n24 = new[new.pres_year == 2024].set_index("district_id")
    print(f"File 1 incumbents: WY-AL {inc_old.get('WY-AL')}, WV-03 {inc_old.get('WV-03')}, "
          f"AL-01 {inc_old.get('AL-01')}, CA has {s_old.get('CA')} seats")
    print(f"File 2 incumbents: AK-AL {inc_new.get('AK-AL')}, WV-02 {inc_new.get('WV-02')}, "
          f"AL-01 {inc_new.get('AL-01')}, CA has {s_new.get('CA')} seats")
    ut_best_harris = (n24.loc[n24.index.str.startswith('UT'), 'dem_pct']
                      - n24.loc[n24.index.str.startswith('UT'), 'rep_pct']).max()
    tx35 = n24.loc["TX-35", "dem_pct"] - n24.loc["TX-35", "rep_pct"]
    ca01 = n24.loc["CA-01", "dem_pct"] - n24.loc["CA-01", "rep_pct"]
    print(f"File 2, 2024 pres D-R: best UT district {ut_best_harris:+.0f}, TX-35 {tx35:+.0f}, CA-01 {ca01:+.0f} "
          "(2026 maps: UT gets a Harris district, TX-35 becomes a Trump seat, CA-01 flips toward D)")
    ok_old = s_old.get("CA") == 53 and s_old.get("WV") == 3 and s_old.get("TX") == 36 and s_old.sum() == 435
    ok_new = (s_new.get("CA") == 52 and s_new.get("WV") == 2 and s_new.get("TX") == 38
              and ut_best_harris < 0 and tx35 > 0 and ca01 < 0)
    if not (ok_old and ok_new):
        raise SystemExit("STOP: the district lines of the Downballot files do not match the expected "
                         "2020-election / 2024-election maps. Check the files and tell me which lines they use.")
    lines_used = {
        F_PRES_OLD.name: "Lines used in the 2020 House election (116th/117th Congress, 2010 apportionment: "
                         "CA 53, TX 36, WV 3, PA 2018 court map, NC 2020 map, FL/VA 2016 maps). "
                         "Presidential 2008/2012/2016/2020 recomputed on those lines.",
        F_PRES_NEW.name: "Lines used in the 2024 House election (119th Congress incumbents, 2020 apportionment: "
                         "CA 52, TX 38, WV 2). Presidential 2020/2024 on those lines. NOT the 2026 maps.",
    }
    for k, v in lines_used.items():
        print(f"CONCLUSION {k}: {v}")
    log("Lines: file 1 = 2020-election lines (evidence: WV-03 and CA-53 exist, WY-AL incumbent Liz Cheney); "
        "file 2 = 2024-election lines (evidence: CA 52/TX 38/WV 2 seats, incumbents Begich AK-AL, Riley Moore WV-02, "
        "UT has no Harris district, TX-35 Harris +34, CA-01 Trump +25)")

    # ---- district presidential margins (R-D, given percentages; two-party also stored)
    def margins(d):
        d = d.copy()
        # file 2's Margin column is D-R from unrounded shares, more precise than the rounded percentages
        d["pres_margin"] = np.where(d["margin_given_d_minus_r"].notna(), -d["margin_given_d_minus_r"],
                                    d["rep_pct"] - d["dem_pct"])
        d["pres_margin_2p"] = 100 * (d["rep_pct"] - d["dem_pct"]) / (d["rep_pct"] + d["dem_pct"])
        d["lean"] = d["pres_margin"] - d["pres_year"].map(NATIONAL_PRES_MARGIN)
        return d
    old, new = margins(old), margins(new)
    print("National presidential margins: Downballot files only carry percentages (no raw votes), "
          f"so the given popular-vote margins are used: {NATIONAL_PRES_MARGIN}")
    log("District pres margin = R% - D% as given (file 2: minus the unrounded Margin column); "
        "two-party version stored as pres_margin_2p. National margins: hard-coded popular vote values. "
        "File 2 percentages are mostly whole numbers (+/-0.5pp rounding)")

    # ---- attach to House years without lookahead and only on matching lines
    races["pres_year_used"] = races["year"].map(PRES_FOR_HOUSE)
    races["pres_source_file"] = None
    races["pres_margin"], races["pres_margin_2p"], races["lean"] = np.nan, np.nan, np.nan
    races["lean_missing_reason"] = None
    for y in sorted(PRES_FOR_HOUSE):
        py = PRES_FOR_HOUSE[y]
        src, fname = (old, F_PRES_OLD.name) if y <= 2020 else (new, F_PRES_NEW.name)
        tab = src[src.pres_year == py].set_index("district_id")
        idx = races.index[races.year == y]
        bad_states = LINES_DIFFER[y]
        n_lines, n_missing = 0, 0
        for i in idx:
            st, did = races.at[i, "state"], races.at[i, "district_id"]
            if st in bad_states:
                races.at[i, "lean_missing_reason"] = "lines_differ_from_pres_file"
                n_lines += 1
                continue
            if did not in tab.index:
                races.at[i, "lean_missing_reason"] = "district_not_in_pres_file"
                n_missing += 1
                continue
            races.loc[i, ["pres_margin", "pres_margin_2p", "lean"]] = tab.loc[did, ["pres_margin", "pres_margin_2p", "lean"]].values
            races.at[i, "pres_source_file"] = fname
        # same district count per state in both sources? (sanity check on line match)
        hs = races.loc[idx].groupby("state").size()
        ps = tab.index.str[:2].value_counts()
        mism = [s for s in hs.index if s not in bad_states and ps.get(s, 0) != hs[s]]
        if mism:
            log(f"{y}: district count mismatch vs pres file in {mism} -> lean NaN there")
            races.loc[idx[races.loc[idx, 'state'].isin(mism)], ["pres_margin", "pres_margin_2p", "lean"]] = np.nan
            races.loc[idx[races.loc[idx, 'state'].isin(mism)], "lean_missing_reason"] = "district_count_mismatch"
        log(f"House {y} <- pres {py} from {fname}: lean NaN for {sorted(bad_states)} "
            f"({n_lines} districts, lines differ), {n_missing} districts not found")

    # ---- 2026 lines?
    has_2026 = False
    print("\n*** NO 2026-LINE PRESIDENTIAL DATA: neither Downballot file is on the 2026 maps. ***")
    print(f"*** Get 2024 presidential results on the 2026 lines (at least {LIKELY_REDRAWN_FOR_2026}, which "
          "redrew after 2024 per public reporting; verify the full list). ***")
    log("has_2026_lines = False: districts_2026 is null. districts_2024_lines (2024 pres on 2024 lines) is "
        "provided as a stand-in that is only valid for states that kept their 2024 map")
    t24 = new[new.pres_year == 2024].set_index("district_id")
    t20 = new[new.pres_year == 2020].set_index("district_id")
    d24 = pd.DataFrame({
        "district_id": t24.index, "state": t24.index.str[:2],
        "incumbent_name": t24["incumbent_name"].values, "incumbent_party": t24["incumbent_party"].str.strip("()").values,
        "pres_margin_2024": t24["pres_margin"].values, "lean_2024": t24["lean"].values,
        "pres_margin_2020": t20.loc[t24.index, "pres_margin"].values, "lean_2020": t20.loc[t24.index, "lean"].values})
    d24["likely_redrawn_for_2026"] = d24["state"].isin(LIKELY_REDRAWN_FOR_2026)
    m = races["in_model_years"]
    print(f"\nLean coverage 2012-2024: {races.loc[m, 'lean'].notna().sum()} of {m.sum()} district-years")
    print(races[m].groupby("year")["lean"].apply(lambda s: s.notna().sum()).rename("with lean").to_frame().T.to_string())
    return races, lines_used, has_2026, d24


# ---------------------------------------------------------------------------
# Step 4: national environment by year
# ---------------------------------------------------------------------------

def step4_national(races):
    section("STEP 4: national House vote by year")
    rows = []
    for y, g in races.groupby("year"):
        c = g[~g["flag_uncontested"]]
        f = lambda d: 100 * (d.rep_votes.sum() - d.dem_votes.sum()) / (d.rep_votes.sum() + d.dem_votes.sum())
        rows.append({"year": y, "house_margin_all": f(g), "house_margin_contested": f(c),
                     "house_margin_all_raw": 100 * (g.rep_votes.sum() - g.dem_votes.sum()) / g.total_votes.sum(),
                     "pres_margin": NATIONAL_PRES_MARGIN.get(y)})
    nat = pd.DataFrame(rows)
    rcp = pd.read_csv(F_RCP_FINAL).rename(columns={"cycle": "year", "margin_r_minus_d_actual": "rcp_final_margin"})
    nat = nat.merge(rcp[["year", "rcp_final_margin"]], on="year", how="left")
    nat["diff_raw_vs_rcp"] = nat["house_margin_all_raw"] - nat["rcp_final_margin"]
    print(nat[nat.year >= 2008].round(2).to_string(index=False))
    log("National House margin: two-party R-D over all races (house_margin_all, used as the 'actual' for generic "
        "ballot errors), contested-only version, and raw R-D over all votes (house_margin_all_raw, comparable to "
        "RCP's final numbers); DC excluded")
    big = nat[nat["diff_raw_vs_rcp"].abs() > 1]
    if len(big):
        log(f"MEDSL vs RCP national margin differ by >1pp in {big.year.tolist()}")
    return nat


# ---------------------------------------------------------------------------
# Step 5: generic ballot error vs days to election
# ---------------------------------------------------------------------------

BINS = [(0, 7), (8, 30), (31, 60), (61, 120), (121, 200), (201, 300)]


def fit_sigma(sub, n_boot=1000, seed=0):
    """sigma^2(d) = a + b*d on squared daily errors, d <= 300."""
    from scipy.optimize import curve_fit
    f = lambda d, a, b: a + b * d
    sub = sub[sub.days_to_election <= 300]
    x, y = sub.days_to_election.values.astype(float), (sub.error ** 2).values
    p, cov = curve_fit(f, x, y, p0=[max(y.mean(), 1e-3), 0.0], bounds=([0, 0], [np.inf, np.inf]))
    se = np.sqrt(np.diag(cov))
    # bootstrap over (source, cycle) blocks: daily errors are strongly autocorrelated
    rng = np.random.default_rng(seed)
    blocks = [g for _, g in sub.groupby(["source", "cycle"])]
    boots = []
    for _ in range(n_boot):
        s = pd.concat([blocks[i] for i in rng.integers(0, len(blocks), len(blocks))])
        try:
            pb, _ = curve_fit(f, s.days_to_election.values.astype(float), (s.error ** 2).values,
                              p0=p, bounds=([0, 0], [np.inf, np.inf]))
            boots.append(pb)
        except RuntimeError:
            pass
    boots = np.array(boots)
    return {"a": p[0], "b": p[1], "a_se": se[0], "b_se": se[1],
            "a_se_bootstrap": boots[:, 0].std(), "b_se_bootstrap": boots[:, 1].std(),
            "n_days": len(sub), "cycles": sorted(sub.cycle.unique().tolist()),
            "sources": sorted(sub.source.unique().tolist()),
            "sigma_at_days": {str(d): math.sqrt(p[0] + p[1] * d) for d in (0, 7, 30, 34, 60, 120, 200, 300)}}


def step5_generic(nat):
    section("STEP 5: generic ballot error vs days to election")
    rcp = pd.read_csv(F_RCP_AVG, parse_dates=["date"])
    f38 = pd.read_csv(F_538_AVG, parse_dates=["date"])
    std = []
    for name, d in (("rcp", rcp), ("538", f38)):
        d = d[["cycle", "date", "spread_r_minus_d"]].copy()
        d["source"] = name
        d["election"] = pd.to_datetime(d["cycle"].map(ELECTION_DATES))
        d["days_to_election"] = (d["election"] - d["date"]).dt.days
        bad = d["days_to_election"] < 0
        if bad.any():
            log(f"{name}: dropped {bad.sum()} rows dated after election day")
        std.append(d[~bad].drop(columns="election"))
    daily = pd.concat(std, ignore_index=True)
    actual = nat.set_index("year")["house_margin_all"]
    daily["actual_margin"] = daily["cycle"].map(actual).where(daily["cycle"] < 2026)
    daily["error"] = daily["spread_r_minus_d"] - daily["actual_margin"]
    print(daily.groupby(["source", "cycle"]).agg(days=("date", "size"), first=("date", "min"),
                                                 last=("date", "max")).to_string())
    log("Generic ballot: error = average spread (R-D, raw poll shares) - actual two-party national House margin "
        "(MEDSL, all races). RCP 2016 starts only 203 days out; 538 has no 2014/2016 and no 2026")

    done = daily[daily["error"].notna()].copy()
    done["bin"] = None
    for lo, hi in BINS:
        done.loc[done.days_to_election.between(lo, hi), "bin"] = f"{lo}-{hi}"
    b = done[done["bin"].notna()]
    rows = []
    for (src, bn), g in list(b.groupby(["source", "bin"])) + [(("pooled", k), g) for k, g in b.groupby("bin")]:
        rows.append({"source": src, "bin": bn, "n_days": len(g), "n_cycles": g.cycle.nunique(),
                     "bias": g.error.mean(), "rmse": math.sqrt((g.error ** 2).mean())})
    for (src, bn), g in [(("midterm_pooled", k), g) for k, g in b[b.cycle.isin(MIDTERMS)].groupby("bin")]:
        rows.append({"source": src, "bin": bn, "n_days": len(g), "n_cycles": g.cycle.nunique(),
                     "bias": g.error.mean(), "rmse": math.sqrt((g.error ** 2).mean())})
    bins = pd.DataFrame(rows)
    order = {f"{lo}-{hi}": i for i, (lo, hi) in enumerate(BINS)}
    bins = bins.sort_values(["source", "bin"], key=lambda s: s.map(order) if s.name == "bin" else s)
    print(bins.round(2).to_string(index=False))
    per_cycle = done[done.days_to_election <= 7].groupby(["source", "cycle"]).error.mean()
    print("Final-week mean error by cycle:\n" + per_cycle.round(2).to_string())

    fits = {"rcp": fit_sigma(done[done.source == "rcp"]),
            "538": fit_sigma(done[done.source == "538"]),
            "pooled": fit_sigma(done),
            "midterm_only": fit_sigma(done[done.cycle.isin(MIDTERMS)]),
            "midterm_only_rcp": fit_sigma(done[(done.source == "rcp") & done.cycle.isin(MIDTERMS)]),
            "midterm_only_538": fit_sigma(done[(done.source == "538") & done.cycle.isin(MIDTERMS)])}
    print("\nsigma^2(d) = a + b*d  (d <= 300; SEs: curve_fit / block bootstrap over source-cycles)")
    for k, v in fits.items():
        print(f"  {k:18s} a={v['a']:7.2f} ({v['a_se']:.2f} / {v['a_se_bootstrap']:.2f})  "
              f"b={v['b']:.4f} ({v['b_se']:.4f} / {v['b_se_bootstrap']:.4f})  "
              f"sigma(0)={v['sigma_at_days']['0']:.2f} sigma(34)={v['sigma_at_days']['34']:.2f} "
              f"sigma(300)={v['sigma_at_days']['300']:.2f}  cycles={v['cycles']}")
    log("WARNING: sigma(d) rests on ~6 cycles (3 midterms); daily errors within a cycle are nearly the same "
        "number, so curve_fit SEs are far too small. Use the bootstrap SEs, and treat the fit as noisy. "
        "Pooled RCP+538 counts 2018-2024 twice")
    return daily, bins, fits


# ---------------------------------------------------------------------------
# Step 7: models
# ---------------------------------------------------------------------------

def mixed(data):
    import statsmodels.formula.api as smf
    with warnings.catch_warnings(record=True) as wlist:
        warnings.simplefilter("always")
        res = smf.mixedlm("margin ~ lean + incumbent", data, groups=data["year"]).fit(reml=True)
    for w in wlist:
        log(f"MixedLM warning: {w.message}")
    re_var = float(res.cov_re.iloc[0, 0])
    out = {"n": int(res.nobs), "years": sorted(data.year.unique().tolist()),
           "coefs": {k: float(v) for k, v in res.fe_params.items()},
           "se": {k: float(res.bse[k]) for k in res.fe_params.index},
           "sigma_national": math.sqrt(max(re_var, 0)), "sigma_district": math.sqrt(res.scale),
           "year_effects_u": {str(k): float(v.iloc[0]) for k, v in res.random_effects.items()},
           "converged": bool(res.converged), "loglik_reml": float(res.llf)}
    return res, out


def step7_models(races, nat):
    section("STEP 7: models (2012-2024, contested, lean and incumbency known)")
    import statsmodels.formula.api as smf
    w = races["in_model_years"]
    d = races[w & ~races["exclude_model"] & races["lean"].notna() & races["incumbent"].notna()].copy()
    print(f"Model sample: {len(d)} district-years. Dropped from 2012-2024 ({w.sum()}): "
          f"excluded flags {(w & races['exclude_model']).sum()}, then lean NaN "
          f"{(w & ~races['exclude_model'] & races['lean'].isna()).sum()}, then incumbent NaN "
          f"{(w & ~races['exclude_model'] & races['lean'].notna() & races['incumbent'].isna()).sum()}")
    print(d.groupby("year").size().rename("n").to_frame().T.to_string())

    resA, mA = mixed(d)
    print("\nModel A  MixedLM margin ~ lean + incumbent, groups=year")
    print(resA.summary().tables[1].to_string())
    print(f"  sigma_national = {mA['sigma_national']:.2f}  sigma_district = {mA['sigma_district']:.2f}")

    resB = smf.ols("margin ~ lean + incumbent + C(year)", d).fit()
    mB = {"n": int(resB.nobs), "coefs": {k: float(v) for k, v in resB.params.items()},
         "se": {k: float(v) for k, v in resB.bse.items()}, "resid_sd": math.sqrt(resB.scale),
         "r2": float(resB.rsquared)}
    print(f"\nModel B  OLS + year FE: lean {mB['coefs']['lean']:.3f} ({mB['se']['lean']:.3f}), "
          f"incumbent {mB['coefs']['incumbent']:.2f} ({mB['se']['incumbent']:.2f}), "
          f"resid SD {mB['resid_sd']:.2f}, R2 {mB['r2']:.3f}")

    dm = d[d.year.isin(MIDTERMS)]
    resC, mC = mixed(dm)
    print(f"\nModel C  MixedLM midterms {mC['years']}: lean {mC['coefs']['lean']:.3f} ({mC['se']['lean']:.3f}), "
          f"incumbent {mC['coefs']['incumbent']:.2f} ({mC['se']['incumbent']:.2f}), "
          f"sigma_national {mC['sigma_national']:.2f}, sigma_district {mC['sigma_district']:.2f}")

    resI = smf.ols("margin ~ C(year) + lean:C(year) + incumbent", d).fit()
    F, p, ddf = resI.compare_f_test(resB)
    slopes = {}
    for y in sorted(d.year.unique()):
        k = f"lean:C(year)[{y}]"
        slopes[str(y)] = {"slope": float(resI.params[k]), "se": float(resI.bse[k]), "n": int((d.year == y).sum())}
    mS = {"by_year": slopes, "f_test_vs_common_slope": {"F": float(F), "p": float(p), "df_diff": float(ddf)}}
    print("\nLean slope by year (OLS with year FE and lean x year):")
    for y, v in slopes.items():
        print(f"  {y}: {v['slope']:.3f} ({v['se']:.3f})  n={v['n']}")
    print(f"  F-test, slopes equal across years: F={F:.2f}, p={p:.3g}")
    log(f"Lean slope differs by year: F={F:.2f}, p={p:.3g}")

    d["resid"] = resA.resid
    d["fitted"] = resA.fittedvalues
    sd = {"open": float(d.loc[d.incumbent == 0, "resid"].std()),
          "incumbent": float(d.loc[d.incumbent != 0, "resid"].std()),
          "d_incumbent": float(d.loc[d.incumbent == -1, "resid"].std()),
          "r_incumbent": float(d.loc[d.incumbent == 1, "resid"].std()),
          "n_open": int((d.incumbent == 0).sum()), "n_incumbent": int((d.incumbent != 0).sum())}
    print(f"\nResidual SD (Model A): open {sd['open']:.2f} (n={sd['n_open']}), incumbent {sd['incumbent']:.2f} "
          f"(n={sd['n_incumbent']}; D {sd['d_incumbent']:.2f}, R {sd['r_incumbent']:.2f})")

    from scipy import stats
    df_t, loc_t, scale_t = stats.t.fit(d["resid"])
    print(f"Student-t fit on residuals: df={df_t:.2f}, loc={loc_t:.2f}, scale={scale_t:.2f}; "
          f"excess kurtosis {stats.kurtosis(d['resid']):.2f}")
    if len(mA["years"]) < 5:
        log("WARNING: few years with lean, sigma_national is poorly identified")
    models = {"mixedlm": mA, "ols_year_fe": mB, "mixedlm_midterms": mC, "slope_by_year": mS,
              "residual_sd_by_incumbency": sd, "student_t_df": float(df_t),
              "student_t_fit": {"df": float(df_t), "loc": float(loc_t), "scale": float(scale_t)},
              "sample": {"n": len(d), "by_year": d.groupby("year").size().astype(int).to_dict()}}
    return models, d, resA


# ---------------------------------------------------------------------------
# Step 6: plots
# ---------------------------------------------------------------------------

def style(ax):
    ax.grid(True, color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(INK2)
    ax.tick_params(colors=INK2, labelsize=9)


def step6_plots(d, races, nat, daily, fits, models):
    section("STEP 6: plots")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from scipy import stats
    plt.rcParams.update({"font.size": 10, "axes.titlecolor": INK, "axes.labelcolor": INK2,
                         "figure.facecolor": "white", "axes.facecolor": "white"})
    years = sorted(d.year.unique())
    color = {y: CAT_COLORS[i % len(CAT_COLORS)] for i, y in enumerate(years)}
    saved = []

    # house vs lean: small multiples, one per year (scatter with > 3 colors is unreadable)
    n = len(years)
    cols = 4
    rows = math.ceil(n / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(4 * cols, 3.8 * rows), sharex=True, sharey=True)
    axes = np.atleast_1d(axes).ravel()
    lim = (-80, 80)
    for ax, y in zip(axes, years):
        g = d[d.year == y]
        ax.scatter(g.lean, g.margin, s=10, color=color[y], alpha=0.55, lw=0)
        ax.plot(lim, lim, color=INK2, lw=1, ls="--")
        b, a = np.polyfit(g.lean, g.margin, 1)
        xs = np.array(lim)
        ax.plot(xs, a + b * xs, color=INK, lw=2)
        ax.set_title(f"{y}  slope {b:.2f}, n={len(g)}", fontsize=10)
        ax.set_xlim(lim); ax.set_ylim(lim)
        style(ax)
    for ax in axes[n:]:
        ax.axis("off")
    fig.supxlabel("Lean (district pres margin - national, R-D pp)", color=INK2)
    fig.supylabel("House margin (R-D two-party pp)", color=INK2)
    fig.suptitle("House margin vs presidential lean, contested races  (dashed = 45°, solid = per-year OLS of margin on lean only)",
                 color=INK)
    fig.tight_layout()
    p = HERE / "eda_house_vs_lean.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)

    # residuals by incumbency
    fig, ax = plt.subplots(figsize=(7, 4.5))
    groups = [(-1, "D incumbent"), (0, "Open seat"), (1, "R incumbent")]
    data = [d.loc[d.incumbent == k, "resid"] for k, _ in groups]
    bp = ax.boxplot(data, patch_artist=True, widths=0.5, medianprops={"color": INK, "lw": 2},
                    flierprops={"marker": "o", "ms": 3, "mfc": INK2, "mec": "none", "alpha": 0.5})
    ax.set_xticks(range(1, 4), [f"{l}\nn={len(x)}, SD={x.std():.1f}" for (_, l), x in zip(groups, data)])
    for patch in bp["boxes"]:
        patch.set_facecolor("#dfe9f7"); patch.set_edgecolor(CAT_COLORS[0])
    ax.axhline(0, color=INK2, lw=1)
    ax.set_ylabel("Model A residual (pp)")
    ax.set_title("Mixed-model residuals by incumbency")
    style(ax)
    fig.tight_layout()
    p = HERE / "eda_residuals_by_incumbency.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)

    # QQ normal + t
    fig, ax = plt.subplots(figsize=(6, 6))
    r = np.sort(d["resid"].values)
    q = stats.norm.ppf((np.arange(1, len(r) + 1) - 0.5) / len(r))
    z = (r - r.mean()) / r.std()
    ax.scatter(q, z, s=10, color=CAT_COLORS[0], lw=0, alpha=0.7, label="residuals vs normal")
    tf = models["student_t_fit"]
    qt = stats.t.ppf((np.arange(1, len(r) + 1) - 0.5) / len(r), tf["df"]) * tf["scale"] / r.std()
    ax.plot(q, qt, color=CAT_COLORS[1], lw=2, label=f"Student-t fit, df={tf['df']:.1f}")
    ax.plot([-4, 4], [-4, 4], color=INK2, lw=1, ls="--", label="normal")
    ax.set_xlabel("Normal quantile"); ax.set_ylabel("Standardized residual")
    ax.set_title("Residual QQ plot (Model A)")
    ax.legend(frameon=False, fontsize=9)
    style(ax)
    fig.tight_layout()
    p = HERE / "eda_residual_qq.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)

    # year effects vs national margin
    A = models["mixedlm"]
    ye = pd.DataFrame({"year": [int(k) for k in A["year_effects_u"]],
                       "u": list(A["year_effects_u"].values())})
    ye["alpha_plus_u"] = A["coefs"]["Intercept"] + ye["u"]
    ye = ye.merge(nat[["year", "house_margin_all", "pres_margin"]], on="year")
    fig, ax = plt.subplots(figsize=(6.5, 5.5))
    ax.scatter(ye.house_margin_all, ye.alpha_plus_u, s=60, color=CAT_COLORS[0], zorder=3,
               edgecolor="white", lw=2)
    for rr in ye.itertuples():
        ax.annotate(str(rr.year), (rr.house_margin_all, rr.alpha_plus_u),
                    xytext=(6, -12) if rr.year == 2022 else (6, 4),
                    textcoords="offset points", fontsize=9, color=INK)
    lo_, hi_ = ye[["house_margin_all", "alpha_plus_u"]].min().min() - 2, ye[["house_margin_all", "alpha_plus_u"]].max().max() + 2
    ax.plot([lo_, hi_], [lo_, hi_], color=INK2, lw=1, ls="--")
    ax.set_xlabel("National House margin, MEDSL (R-D two-party pp)")
    ax.set_ylabel("alpha + u_t from Model A (pp)")
    ax.set_title("Estimated year effects vs actual national House margin")
    style(ax)
    fig.tight_layout()
    p = HERE / "eda_year_effects.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)

    # generic error vs days, one panel per source
    done = daily[daily.error.notna() & (daily.days_to_election <= 300)]
    cycles = sorted(done.cycle.unique())
    ccol = {c: CAT_COLORS[i] for i, c in enumerate(cycles)}
    fig, axes = plt.subplots(1, 2, figsize=(13, 5), sharey=True)
    dd = np.arange(0, 301)
    for ax, src in zip(axes, ["rcp", "538"]):
        fit = fits[src]
        s = np.sqrt(fit["a"] + fit["b"] * dd)
        ax.fill_between(dd, -s, s, color="#d9d8d3", alpha=0.6, lw=0, label="±σ(d) fit")
        for c in cycles:
            g = done[(done.source == src) & (done.cycle == c)].sort_values("days_to_election")
            if len(g):
                ax.plot(g.days_to_election, g.error, color=ccol[c], lw=2, label=str(c))
        ax.axhline(0, color=INK2, lw=1)
        ax.set_xlim(300, 0)
        ax.set_title(f"{src.upper()}  σ²(d) = {fit['a']:.1f} + {fit['b']:.3f}·d")
        ax.set_xlabel("Days to election")
        style(ax)
    axes[0].set_ylabel("Generic spread - actual House margin (R-D pp)")
    h, l = axes[0].get_legend_handles_labels()
    fig.legend(h, l, frameon=False, fontsize=9, ncol=len(l), loc="lower center")
    fig.suptitle("Generic ballot error vs days to election (positive = polls too Republican)", color=INK)
    fig.tight_layout(rect=(0, 0.07, 1, 1))
    p = HERE / "eda_generic_error_vs_days.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)

    # national margins by year
    nn = nat[nat.year >= 1976]
    fig, ax = plt.subplots(figsize=(10, 4.5))
    ax.plot(nn.year, nn.house_margin_all, color=CAT_COLORS[0], lw=2, marker="o", ms=5, label="All races")
    ax.plot(nn.year, nn.house_margin_contested, color=CAT_COLORS[1], lw=2, marker="o", ms=5,
            label="Contested races only")
    r_ = nn.dropna(subset=["rcp_final_margin"])
    ax.scatter(r_.year, r_.rcp_final_margin, s=60, marker="D", color=CAT_COLORS[2], zorder=3,
               label="RCP final (raw shares)")
    ax.axhline(0, color=INK2, lw=1)
    ax.set_ylabel("National House margin (R-D pp)")
    ax.set_title("National House popular vote margin by year (MEDSL)")
    ax.legend(frameon=False, fontsize=9)
    style(ax)
    fig.tight_layout()
    p = HERE / "eda_national_margins.png"; fig.savefig(p, dpi=130); plt.close(fig); saved.append(p)
    for p in saved:
        print(f"  saved {p.name}")
    return ye


# ---------------------------------------------------------------------------
# Step 8: JSON
# ---------------------------------------------------------------------------

def to_native(o):
    if isinstance(o, dict):
        return {str(k): to_native(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [to_native(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, (pd.Timestamp, datetime)):
        return o.strftime("%Y-%m-%d")
    if o is pd.NA or o is pd.NaT:
        return None
    return o


def records(df):
    return [to_native(r) for r in df.to_dict(orient="records")]


def main():
    print(f"EDA pipeline - {datetime.now():%Y-%m-%d %H:%M}")
    medsl = step0_inspect()
    races, fused, mapping = step1_clean(medsl)
    races = step2_incumbency(races, fused)
    races, lines_used, has_2026, d24 = step3_lean(races)
    nat = step4_national(races)
    daily, bins, fits = step5_generic(nat)
    models, dmod, resA = step7_models(races, nat)
    ye = step6_plots(dmod, races, nat, daily, fits, models)
    models["year_effects_vs_national"] = records(ye)

    section("STEP 8: save eda_results.json")
    panel_cols = ["year", "state", "district_id", "district", "dem_votes", "rep_votes", "total_votes", "margin",
                  "winner_party", "winner_name", "incumbent", "incumbency_method", "lean", "pres_margin",
                  "pres_margin_2p", "pres_year_used", "pres_source_file", "lean_missing_reason",
                  "flag_uncontested", "flag_same_party", "flag_louisiana", "flag_rcv", "flag_cross_endorsed",
                  "flag_unofficial", "flag_no_votes_reported", "exclude_model", "in_model_years"]
    panel = races[panel_cols].copy()
    panel["in_model_sample"] = panel.set_index(["year", "district_id"]).index.isin(
        dmod.set_index(["year", "district_id"]).index)
    nat_out = nat[["year", "house_margin_all", "house_margin_contested", "pres_margin", "house_margin_all_raw",
                   "rcp_final_margin"]]
    results = {
        "metadata": {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "script": Path(__file__).name,
            "input_files": [p.name for p in INPUT_FILES],
            "conventions": {"margin": "R minus D share of the two-party vote, percentage points",
                            "lean": "district presidential margin (R%-D%) minus national popular-vote margin",
                            "incumbent": "+1 R incumbent running, -1 D incumbent running, 0 open seat, null unknown",
                            "generic_error": "average spread (R-D) minus actual two-party national House margin",
                            "days_to_election": "election date minus date"},
            "lines_used_per_file": lines_used,
            "pres_year_for_house_year": PRES_FOR_HOUSE,
            "lean_nan_states_by_year": {str(k): sorted(v) for k, v in LINES_DIFFER.items()},
            "national_pres_margin_source": "hard-coded popular-vote margins (Downballot files have no raw votes)",
            "national_pres_margin": NATIONAL_PRES_MARGIN,
            "has_2026_lines": has_2026,
            "likely_redrawn_for_2026_unverified": LIKELY_REDRAWN_FOR_2026,
            "party_mapping": mapping,
            "notes": ["No 2026-line presidential data in either Downballot file: districts_2026 is null; "
                      "districts_2024_lines is a stand-in valid only for states that kept their 2024 map.",
                      "sigma(d) fits rest on ~6 cycles; treat as noisy, prefer bootstrap SEs.",
                      "Modeling sample: 2012-2024, contested, non-LA, non-RCV races with lean and incumbency known."],
        },
        "cleaning_log": LOG,
        "district_panel": records(panel),
        "districts_2026": None,
        "districts_2024_lines": records(d24),
        "national_by_year": records(nat_out),
        "generic_ballot": {"daily_series": records(daily[["source", "cycle", "date", "days_to_election",
                                                          "spread_r_minus_d", "actual_margin", "error"]]),
                           "error_bins": records(bins), "sigma_fit": to_native(fits)},
        "models": to_native(models),
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(to_native(results), f, indent=1, allow_nan=False)
    res2, panel2 = load_eda_results(OUT_JSON)
    print(f"  saved {OUT_JSON.name} ({OUT_JSON.stat().st_size / 1e6:.1f} MB), reload ok: "
          f"{len(panel2)} panel rows, keys {list(res2)}")

    final_report(races, dmod, lines_used, models, fits)


def final_report(races, dmod, lines_used, models, fits):
    section("FINAL REPORT")
    w = races["in_model_years"]
    print(f"District-years cleaned: {len(races)} (all years), {w.sum()} in 2012-2024")
    print(f"  excluded by flags (2012-2024): {(w & races.exclude_model).sum()}  "
          f"[uncontested {(w & races.flag_uncontested).sum()}, same-party {(w & races.flag_same_party).sum()}, "
          f"LA {(w & races.flag_louisiana).sum()}, RCV {(w & races.flag_rcv).sum()}]")
    print(f"  lean missing among the rest: {(w & ~races.exclude_model & races.lean.isna()).sum()}; "
          f"incumbency missing: {(w & ~races.exclude_model & races.lean.notna() & races.incumbent.isna()).sum()}")
    print(f"  model sample: {len(dmod)}  by year {dmod.groupby('year').size().to_dict()}")
    print("Lines / year mapping:")
    for y, py in PRES_FOR_HOUSE.items():
        f = F_PRES_OLD.name if y <= 2020 else F_PRES_NEW.name
        print(f"  House {y} <- pres {py} ({f}); lean NaN for {sorted(LINES_DIFFER[y]) or 'none'}")
    A, C = models["mixedlm"], models["mixedlm_midterms"]
    print(f"Model A (MixedLM): alpha {A['coefs']['Intercept']:.2f} ({A['se']['Intercept']:.2f}), "
          f"beta_lean {A['coefs']['lean']:.3f} ({A['se']['lean']:.3f}), "
          f"delta_inc {A['coefs']['incumbent']:.2f} ({A['se']['incumbent']:.2f})")
    print(f"  sigma_national {A['sigma_national']:.2f} pp, sigma_district {A['sigma_district']:.2f} pp")
    print(f"Model C (midterms): beta_lean {C['coefs']['lean']:.3f}, delta_inc {C['coefs']['incumbent']:.2f}, "
          f"sigma_national {C['sigma_national']:.2f}, sigma_district {C['sigma_district']:.2f}")
    print(f"Student-t df of residuals: {models['student_t_df']:.1f}")
    for k in ("rcp", "538", "pooled", "midterm_only"):
        v = fits[k]
        print(f"sigma^2(d) {k:13s}: a={v['a']:.2f} +/- {v['a_se_bootstrap']:.2f}, b={v['b']:.4f} +/- {v['b_se_bootstrap']:.4f} "
              f"-> sigma(34 days) {v['sigma_at_days']['34']:.2f} pp")
    print("WARNING: ~6 cycles behind sigma(d); noisy.")
    print("\nDATA PROBLEMS TO FIX:")
    print("  1. No presidential results on the 2026 district lines. Needed: 2024 pres by CD on the 2026 maps "
          f"(at least {LIKELY_REDRAWN_FOR_2026}; verify which states changed).")
    print("  2. Lean is NaN where a state's map changed within a decade: "
          + ", ".join(f"{y}: {'/'.join(sorted(s))}" for y, s in LINES_DIFFER.items() if s)
          + ". Pres-by-CD results on those maps would fill them.")
    print("  3. Maine 2018+ RCV rows in MEDSL are not first-round counts (excluded anyway).")
    print("  4. Special-election winners are missing, so a few incumbents are coded as open seats.")


if __name__ == "__main__":
    main()
