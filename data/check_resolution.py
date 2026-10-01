"""Resolution rules: SIG vs Kalshi vs Polymarket for every mapped market (TICKET-023 part 1).

Inputs (fetched by data/fetch_sig_nodes.py and data/fetch_external_rules.py):
    data/all_markets/sig_contract_details.json   GET /markets/{id}/nodes (root contract)
    data/all_markets/external_rules.json         Kalshi rules_primary/secondary, Polymarket description
Outputs:
    src/files/resolution_check.csv   market, sig_rule_summary, kalshi_match, polymarket_match,
                                     issue, action, category, sm_exchange_id
    data/all_markets/market_map.csv  columns exclude_kalshi / exclude_polymarket (1 = that
                                     venue is not used for the fair value, order_books.py)
                                     and resolution_issue

What SIG says (the API has no "Info" tab text): every district / seat / governor market is an
"Election Outcome" contract, resolutionType "Party Winner", raceStage "General" of one race
(raceId / stageId), winnerName = the party (Independent / Nonpartisan for the 3 I markets),
settlementDate 2026-11-04 17:00 UTC = tournament end. Chamber control is "Freeform", settled
manually once major news organizations call control ("party holding the majority of seats
when the new Congress is seated"). A market still open at tournament end is settled by
end-settlement at an organizer-submitted price (POST /dmm/tournaments/{slug}/end-settlement,
needsSubmittedPrice), not at the eventual result.

Kalshi: who is sworn in / inaugurated (eventual winner, runoffs and RCV included), early
determination on a media consensus. Polymarket: AP + Fox + NBC call or certification;
Senate "inclusive of any run-offs"; House: independents count for the party they caucus with.

SIG "Info" tab (same text on every district / seat / governor market, read by Nicola on
2026-10-01): resolves on which party wins the race, YES if the winning candidate is
affiliated with the party; a fusion candidate counts for every party on the ticket (more
than one party's market can resolve YES); source: official results from the election
authorities; resolution is based on final, CERTIFIED results and may be delayed for
recounts or legal challenges. So SIG waits for the result (the 2026-11-04 settlementDate
is not a cut-off) and ranked-choice tabulation / slow counts pay the same winner as Kalshi
and Polymarket, only later.

Rule: a venue is excluded when a plausible outcome pays differently on it than on SIG
(structural mismatch). Timing-only differences (race not called before 2026-11-04 17:00 UTC,
so SIG pays a submitted price) and low-probability wording differences are flagged, not
excluded.

    python data/check_resolution.py
"""
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "data" / "all_markets" / "market_map.csv"
SIG = ROOT / "data" / "all_markets" / "sig_contract_details.json"
EXT = ROOT / "data" / "all_markets" / "external_rules.json"
OUT = ROOT / "src" / "files" / "resolution_check.csv"

SIG_END = "2026-11-04 17:00 UTC"
RUNOFF_STATES = {"GA"}              # general needs 50% + 1, runoff 2026-12-01
RCV = {("senate", "AK", ""), ("governor", "AK", ""), ("senate", "ME", ""), ("house", "ME", "2")}
SLOW_COUNT = {("house", "CA", "22"), ("house", "CA", "48"), ("governor", "CA", "")}
TIMING = ("timing: SIG resolves on final certified results (Info tab), later than Kalshi / "
          "Polymarket media calls; same winner unless a call is reversed")
FUSION_STATES = {"NY", "CT", "VT", "SC", "OR", "DE", "ID", "MS"}   # fusion voting allowed


def category(r):
    if r["race"].endswith("control"):
        return r["race"]
    return f"{r['race']}_independent" if r["party"] == "I" else r["race"]


def sig_summary(r, node):
    cd = node.get("contract_details") or {}
    if cd.get("contractType") == "Freeform":
        return f"Freeform, manual: {cd.get('description')}"
    return (f"{cd.get('contractType')} / {cd.get('resolutionType')}: YES if winner of "
            f"'{cd.get('raceName')}' stage {cd.get('raceStage')} (race {cd.get('raceId')}, "
            f"stage {cd.get('stageId')}, election {cd.get('electionDate')}) is "
            f"'{cd.get('winnerName')}' (fusion: every party on the ticket); final certified "
            f"official results, delayed for recounts / challenges; nominal settlement "
            f"{node.get('settlement_date')}")


def check(r, node, ext):
    """(kalshi_match, polymarket_match, [issues], exclude_kalshi, exclude_polymarket)."""
    key = (r["race"], r["state"], r["district"])
    has_k, has_p = "kalshi" in ext, "polymarket" in ext
    km, pm = ("yes" if has_k else "n/a"), ("yes" if has_p else "n/a")
    ek = ep = False
    issues = []
    k_rule = (ext.get("kalshi") or {}).get("rules_primary") or ""
    p_rule = (ext.get("polymarket") or {}).get("description") or ""
    cd = node.get("contract_details") or {}

    if r["state"] in RUNOFF_STATES and not r["race"].endswith("control"):
        issues.append("runoff: Georgia needs 50%+1, runoff 2026-12-01. The SIG Info text "
                      "('which party wins', certified results) reads like the eventual "
                      "winner, but the contract is tied to the General stage "
                      "(raceStage General, its own stageId), whose certified result has no "
                      "winner in a runoff. Kept excluded until SIG confirms; "
                      "Kalshi/Polymarket follow the runoff winner")
        km, pm = ("no" if has_k else km), ("no" if has_p else pm)
        ek, ep = has_k, has_p
    if key in RCV:
        issues.append("RCV: final-round winner on all three (SIG waits for certified "
                      "results); only later (Maine ~1 week, Alaska ~2026-11-18)")
    if key in SLOW_COUNT:
        issues.append("slow count (California): resolution weeks after election day on all "
                      "venues; same winner")
    if r["race"] == "senate_control":
        issues.append("50-50 Senate / independents: SIG 'party holding the majority of "
                      "seats' vs Kalshi (President pro tempore) and Polymarket (VP breaks "
                      "a 50-50 tie, caucusing independents counted); same result unless "
                      "50-50 or decided by independents; settled manually on media calls")
        km, pm = "partial", "partial"
    if r["race"] == "house_control":
        issues.append("manual settlement on media calls; Kalshi falls back to the Speaker on "
                      "2027-02-01, Polymarket counts caucusing independents")
    if r["race"] == "house" and has_p and "intent to caucus" in p_rule:
        issues.append("Polymarket House counts an independent winner for the party they "
                      "caucus with; SIG and Kalshi pay NO to both parties (no serious "
                      "independent in these districts)")
        pm = "partial" if pm == "yes" else pm
    if r["party"] == "I":
        named = k_rule.split(" is ")[0].replace("If ", "") if k_rule else ""
        issues.append(f"SIG pays winnerName '{cd.get('winnerName')}' (any such candidate); "
                      f"Kalshi names one candidate ({named}); Polymarket 'an independent'")
        km = "partial" if km == "yes" else km
    if r["race"] == "governor" and r["state"] == "CA" and has_p:
        issues.append("Polymarket is a candidate market "
                      f"({r['polymarket_candidate']}); same as the party if the top-two "
                      "general is one D vs one R")
    if r["race"] == "senate" and r["state"] == "FL":
        issues.append("special election (Rubio seat): Kalshi says 'term beginning in 2027', "
                      "Polymarket names the special; same winner")
    if r["state"] in FUSION_STATES and not r["race"].endswith("control") and r["party"] in "DR":
        issues.append("fusion: SIG pays every party on a fusion ticket; Kalshi/Polymarket pay "
                      "the party of the member / nominee. Differs only if one candidate is on "
                      "both the D and R lines")
        km = "partial" if km == "yes" else km
        pm = "partial" if pm == "yes" else pm
    if not has_k:
        issues.append("no Kalshi market")
    if not has_p:
        issues.append("no Polymarket market (TICKET-021 if Alaska)")
    return km, pm, issues, ek, ep


TAGS = (("runoff", "runoff"), ("RCV", "rcv"), ("slow count", "slow_count"),
        ("50-50", "senate_tie"), ("manual settlement", "manual_control"),
        ("Polymarket House counts", "pm_house_caucus"), ("SIG pays winnerName", "named_independent"),
        ("Polymarket is a candidate", "pm_candidate"), ("special election", "special"),
        ("fusion", "fusion"),
        ("no Kalshi", "no_kalshi"), ("no Polymarket", "no_polymarket"))


def tag(issue):
    return next(t for prefix, t in TAGS if issue.startswith(prefix))


def main():
    with open(MAP, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames)
        rows = list(reader)
    sig = json.loads(SIG.read_text(encoding="utf-8"))
    ext = json.loads(EXT.read_text(encoding="utf-8"))
    for col in ("exclude_kalshi", "exclude_polymarket", "resolution_issue"):
        if col not in fields:
            fields.append(col)
    out = []
    for r in rows:
        node = sig[r["sm_market_id"]]["root"]
        km, pm, issues, ek, ep = check(r, node, ext.get(r["sm_market_id"], {}))
        excluded = [v for v, x in (("kalshi", ek), ("polymarket", ep)) if x]
        action = ("exclude " + "+".join(excluded)) if excluded else ("flag" if issues else "ok")
        r["exclude_kalshi"] = "1" if ek else ""
        r["exclude_polymarket"] = "1" if ep else ""
        r["resolution_issue"] = ";".join(tag(i) for i in issues)
        out.append({"market": f"{r['sm_market_id']} {r['title']}",
                    "sig_rule_summary": sig_summary(r, node),
                    "kalshi_match": km, "polymarket_match": pm,
                    "issue": " | ".join([TIMING] + issues),
                    "action": action, "category": category(r),
                    "sm_exchange_id": r["sm_exchange_id"]})
    with open(MAP, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)
    for a in ("exclude", "flag", "ok"):
        n = [o for o in out if o["action"].startswith(a)]
        print(f"{a}: {len(n)}")
        if a != "ok":
            for o in n:
                if a == "flag" and o["category"] == "house" and "rcv" not in o["issue"].lower()                         and "slow count" not in o["issue"]:
                    continue        # only the Polymarket caucus wording
                print(f"  {o['action']:<28} {o['market']}")


if __name__ == "__main__":
    main()
