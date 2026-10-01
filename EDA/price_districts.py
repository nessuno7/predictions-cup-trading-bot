"""Monte Carlo fair values for the House district markets (2026 midterms).

    margin_i = m0 + m1*(N + e_nat) + beta*lean_i + delta*incumbent_i + adj_i + eps_i
    m0 + m1*N  = mapping from the national House margin N to the model's year effect
                 (alpha + u_t, regressed on the actual national margin by year)
    N          = latest RCP generic ballot (R-D) minus bias_frac * historical bias
    e_nat      ~ Normal(0, sigma_nat), shared by every district in a simulation
    eps_i      ~ Student-t(df) scaled to sd sigma_district, independent per district
    P(R wins)  = share of simulations with margin_i > 0

Inputs (this folder): eda_results.json, rcp_generic_average.csv, markets.csv,
incumbency_2026.csv, and the optional hand-edited files lean_overrides_2026.csv,
candidate_adjust.csv, market_prices.csv.
Outputs: fair_values.csv, fair_values.json, sim_winners.npz (not committed).

Usage:  conda run -n sigtrading python EDA/price_districts.py [--bias-frac 0.5] [--sims 200000]
"""

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from eda_pipeline import load_eda_results, names_match

HERE = Path(__file__).resolve().parent
NEW_LINE_STATES = {"AL", "CA", "FL", "LA", "MO", "NC", "OH", "TN", "TX", "UT"}  # new 2026 maps; VA kept
NATIONAL_PRES_2024 = 1.5
ELECTION_DAY = pd.Timestamp("2026-11-03")
HORIZON = 60          # days: sigma_nat and bias come from errors at 0..HORIZON days out
FIT_YEARS = (2018, 2024)
COMPARE_YEARS = (2012, 2024)
SEED = 20261103
OPTIONAL_FILES = {"lean_overrides_2026.csv": "district,lean_margin_pp,source\n",
                  "candidate_adjust.csv": "district,adjustment_pp,reason\n",
                  "market_prices.csv": "market_id,bid,ask\n"}


def section(title):
    print("\n" + "=" * 78 + f"\n{title}\n" + "=" * 78)


def read_optional(name):
    """Create the hand-edited file with headers if missing; return its rows."""
    path = HERE / name
    if not path.exists():
        path.write_text(OPTIONAL_FILES[name], encoding="utf-8")
    df = pd.read_csv(path)
    print(f"  {name}: {len(df)} rows")
    return df


# ---------------------------------------------------------------------------
# Step 3: re-estimate the inputs
# ---------------------------------------------------------------------------

def fit_params(panel, national, years):
    """Mixed model margin ~ lean + incumbent (groups=year) on the EDA model sample."""
    import statsmodels.formula.api as smf
    from scipy import stats
    d = panel[panel["in_model_sample"] & panel["year"].between(*years)].copy()
    d["incumbent"] = d["incumbent"].astype(float)
    res = smf.mixedlm("margin ~ lean + incumbent", d, groups=d["year"]).fit(reml=True)
    df_t, _, _ = stats.t.fit(res.resid)
    # year effect (alpha + u_t) vs the actual national House margin
    ye = pd.DataFrame({"year": [int(k) for k in res.random_effects],
                       "year_effect": [res.fe_params["Intercept"] + v.iloc[0] for v in res.random_effects.values()]})
    ye = ye.merge(national[["year", "house_margin_all"]], on="year")
    ols = smf.ols("year_effect ~ house_margin_all", ye).fit()
    return {
        "years": list(years), "n": int(res.nobs),
        "alpha": float(res.fe_params["Intercept"]), "beta": float(res.fe_params["lean"]),
        "delta": float(res.fe_params["incumbent"]),
        "beta_se": float(res.bse["lean"]), "delta_se": float(res.bse["incumbent"]),
        "sigma_national_re": math.sqrt(max(float(res.cov_re.iloc[0, 0]), 0)),
        "sigma_district": math.sqrt(res.scale), "t_df": float(df_t),
        "map_intercept": float(ols.params["Intercept"]), "map_slope": float(ols.params["house_margin_all"]),
        "map_intercept_se": float(ols.bse["Intercept"]), "map_slope_se": float(ols.bse["house_margin_all"]),
        "map_r2": float(ols.rsquared),
        "year_effects": ye.round(3).to_dict(orient="records"),
    }


def print_params(p):
    print(f"  {p['years'][0]}-{p['years'][1]} (n={p['n']}): beta {p['beta']:.3f} ({p['beta_se']:.3f}), "
          f"delta {p['delta']:.2f} ({p['delta_se']:.2f}), sigma_district {p['sigma_district']:.2f}, "
          f"t df {p['t_df']:.1f}, sigma_national(RE) {p['sigma_national_re']:.2f}")
    print(f"    year effect = {p['map_intercept']:.2f} ({p['map_intercept_se']:.2f}) + "
          f"{p['map_slope']:.3f} ({p['map_slope_se']:.3f}) * national House margin, R2 {p['map_r2']:.3f}")


def use_fitted_mapping(p):
    """Use the fitted mapping if its slope is clearly away from 1, else identity (year effect = N)."""
    far = abs(p["map_slope"] - 1) > max(0.1, 2 * p["map_slope_se"])
    if far:
        return p["map_intercept"], p["map_slope"], "fitted"
    # slope ~ 1: keep the fitted intercept only if it is distinguishable from 0
    c0 = p["map_intercept"] if abs(p["map_intercept"]) > 2 * p["map_intercept_se"] else 0.0
    return c0, 1.0, "identity" if c0 == 0 else "unit slope + fitted intercept"


# ---------------------------------------------------------------------------
# Step 4: 2026 inputs
# ---------------------------------------------------------------------------

def generic_ballot_inputs(results):
    """Latest RCP 2026 spread; RCP bias and cycle-bootstrap RMSE at 0..HORIZON days."""
    rcp = pd.read_csv(HERE / "rcp_generic_average.csv", parse_dates=["date"])
    cur = rcp[rcp.cycle == 2026].sort_values("date").iloc[-1]
    daily = pd.DataFrame(results["generic_ballot"]["daily_series"])
    e = daily[(daily.source == "rcp") & daily.error.notna() & (daily.days_to_election <= HORIZON)]
    per_cycle = e.groupby("cycle").error.agg(["mean", lambda s: (s ** 2).mean()])
    per_cycle.columns = ["bias", "mse"]
    bias = float(per_cycle["bias"].mean())                     # each cycle weighted equally
    rmse = float(math.sqrt(per_cycle["mse"].mean()))
    rng = np.random.default_rng(SEED)
    boot = [math.sqrt(per_cycle["mse"].values[rng.integers(0, len(per_cycle), len(per_cycle))].mean())
            for _ in range(5000)]
    return {"date": cur["date"].strftime("%Y-%m-%d"), "spread_raw": float(cur["spread_r_minus_d"]),
            "days_to_election_at_quote": int((ELECTION_DAY - cur["date"]).days),
            "bias_mean": bias, "sigma_nat": rmse, "sigma_nat_boot_mean": float(np.mean(boot)),
            "sigma_nat_boot_ci90": [float(np.percentile(boot, 5)), float(np.percentile(boot, 95))],
            "per_cycle": per_cycle.round(3).reset_index().to_dict(orient="records"),
            "source": "rcp", "horizon_days": HORIZON}


def build_districts(results, panel):
    markets = pd.read_csv(HERE / "markets.csv")
    inc = pd.read_csv(HERE / "incumbency_2026.csv")
    lines = pd.DataFrame(results["districts_2024_lines"]).set_index("district_id")
    overrides = read_optional("lean_overrides_2026.csv").set_index("district")
    adjust = read_optional("candidate_adjust.csv").set_index("district")

    wide = markets.pivot(index="district", columns="party", values=["market_id", "exch_id"])
    wide.columns = [f"{p.lower()}_{c}" for c, p in wide.columns]
    d = wide.reset_index().merge(inc, on="district", how="left", validate="1:1")
    if d["incumbent_code"].isna().any():
        raise SystemExit(f"incumbency_2026.csv is missing {d.loc[d.incumbent_code.isna(), 'district'].tolist()}")

    d["state"] = d["district"].str[:2]
    d["lean_2026"] = d["district"].map(lines["lean_2024"])
    d["status"] = "priced"
    d.loc[d["state"].isin(NEW_LINE_STATES), "status"] = "excluded_new_lines"
    for dist, row in overrides.iterrows():
        if dist in set(d["district"]):
            d.loc[d.district == dist, ["lean_2026", "status"]] = [float(row["lean_margin_pp"]), "manual_lean"]
    d.loc[d["status"] == "excluded_new_lines", "lean_2026"] = np.nan
    d["candidate_adj"] = d["district"].map(adjust["adjustment_pp"]).fillna(0.0) if len(adjust) else 0.0

    # incumbents first elected in 2024: won this seat in 2024 and never won a House race
    # before in the same state (so a member who switched seats, e.g. Boebert, is not a freshman)
    p24 = panel[panel.year == 2024].set_index("district_id")
    earlier = panel[panel.year < 2024].groupby("state")["winner_name"].apply(lambda s: s.dropna().unique())
    def freshman(r):
        if r["incumbent_code"] == 0 or r["district"] not in p24.index:
            return False
        name = p24.loc[r["district"], "winner_name"]
        if not names_match(name, r["incumbent_2024_winner"]):
            return False
        return not any(names_match(name, w) for w in earlier.get(r["state"], []))  # same state: avoids namesakes
    d["first_elected_2024"] = d.apply(freshman, axis=1)
    return d.sort_values("district").reset_index(drop=True)


# ---------------------------------------------------------------------------
# Step 5: Monte Carlo
# ---------------------------------------------------------------------------

def simulate(d, params, gb, bias_frac, n_sims, delta_scale=None, seed=SEED):
    """Return (mu, R-win boolean matrix [n_sims, n_districts], mapped national draws)."""
    c0, c1, _ = use_fitted_mapping(params)
    n_corr = gb["spread_raw"] - bias_frac * gb["bias_mean"]
    delta = params["delta"] * (np.ones(len(d)) if delta_scale is None else delta_scale)
    mu = (c0 + c1 * n_corr + params["beta"] * d["lean_2026"].values
          + delta * d["incumbent_code"].values + d["candidate_adj"].values)
    rng = np.random.default_rng(seed)
    e_nat = rng.normal(0.0, gb["sigma_nat"], n_sims)
    df = params["t_df"]
    scale = params["sigma_district"] * math.sqrt((df - 2) / df)
    eps = rng.standard_t(df, size=(n_sims, len(d))) * scale
    margin = mu[None, :] + c1 * e_nat[:, None] + eps
    return mu, margin > 0, c0 + c1 * (n_corr + e_nat)


# ---------------------------------------------------------------------------
# Step 6: outputs
# ---------------------------------------------------------------------------

def add_prices(out):
    prices = read_optional("market_prices.csv")
    if prices.empty:
        return out, False
    px = prices.set_index("market_id")
    for side, fair in (("d", "p_dem"), ("r", "p_rep")):
        ids = out[f"{side}_market_id"]
        out[f"{side}_bid"] = ids.map(px["bid"])
        out[f"{side}_ask"] = ids.map(px["ask"])
        out[f"{side}_mid"] = (out[f"{side}_bid"] + out[f"{side}_ask"]) / 2
        out[f"{side}_edge"] = out[fair] - out[f"{side}_mid"]
        out[f"{side}_fair_outside_spread"] = (out[fair] < out[f"{side}_bid"]) | (out[fair] > out[f"{side}_ask"])
    asks, bids = out["d_ask"] + out["r_ask"], out["d_bid"] + out["r_bid"]
    out["arb_asks_below_1"] = (asks < 1).where(asks.notna())   # blank when a side has no quote
    out["arb_bids_above_1"] = (bids > 1).where(bids.notna())
    out["max_abs_edge"] = out[["d_edge", "r_edge"]].abs().max(axis=1)
    return out, True


def to_native(o):
    if isinstance(o, dict):
        return {str(k): to_native(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [to_native(v) for v in o]
    if isinstance(o, np.ndarray):
        return to_native(o.tolist())
    if isinstance(o, (np.bool_, bool)):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, (np.floating, float)):
        return None if not np.isfinite(o) else float(o)
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bias-frac", type=float, default=0.5, choices=[0.0, 0.5, 1.0])
    ap.add_argument("--sims", type=int, default=200_000)
    args = ap.parse_args()

    results, panel = load_eda_results(HERE / "eda_results.json")
    national = pd.DataFrame(results["national_by_year"])

    section("STEP 3: re-estimate on recent years")
    params = fit_params(panel, national, FIT_YEARS)
    params_all = fit_params(panel, national, COMPARE_YEARS)
    print_params(params)
    print_params(params_all)
    for p in (params, params_all):
        c0, c1, how = use_fitted_mapping(p)
        p["mapping_used"] = {"intercept": c0, "slope": c1, "rule": how}
        print(f"  mapping used for {p['years']}: year effect = {c0:.2f} + {c1:.3f} * N  ({how})")
    if params["t_df"] <= 2.5:
        raise SystemExit(f"t df {params['t_df']:.2f} too low for a finite-variance scale")

    section("STEP 4: 2026 inputs")
    gb = generic_ballot_inputs(results)
    n_corr = gb["spread_raw"] - args.bias_frac * gb["bias_mean"]
    print(f"  RCP generic ballot {gb['date']} ({gb['days_to_election_at_quote']} days out): "
          f"R-D {gb['spread_raw']:+.2f}")
    print(f"  RCP historical bias at 0-{HORIZON} days (cycle-weighted): {gb['bias_mean']:+.2f} "
          f"(negative = polls too D); bias_frac {args.bias_frac} -> N = {n_corr:+.2f}")
    print(f"  sigma_nat = RMSE at 0-{HORIZON} days, cycle-weighted: {gb['sigma_nat']:.2f} "
          f"(bootstrap over cycles: mean {gb['sigma_nat_boot_mean']:.2f}, "
          f"90% {gb['sigma_nat_boot_ci90'][0]:.2f}-{gb['sigma_nat_boot_ci90'][1]:.2f})")
    print("  per-cycle error at 0-60 days:", {r["cycle"]: round(r["bias"], 2) for r in gb["per_cycle"]})
    d = build_districts(results, panel)
    pr = d["status"] != "excluded_new_lines"
    print(f"  districts: {len(d)}, priced {pr.sum()}, excluded (new lines) {(~pr).sum()}: "
          f"{d.loc[~pr, 'district'].tolist()}")
    fr = d.loc[pr & d.first_elected_2024, "district"].tolist()
    print(f"  incumbents first elected in 2024 (won the seat in 2024, no earlier House win in the data): {fr}")

    section("STEP 5: Monte Carlo")
    dp = d[pr].reset_index(drop=True)
    mu, rwin, nat_mapped = simulate(dp, params, gb, args.bias_frac, args.sims)
    dp["mu"] = mu
    dp["p_rep"] = rwin.mean(axis=0)
    dp["p_dem"] = 1 - dp["p_rep"]
    print(f"  {args.sims:,} sims x {len(dp)} districts done")

    # sensitivity runs reuse the same seed (common random numbers)
    for bf in (0.0, 0.5, 1.0):
        _, w, _ = simulate(dp, params, gb, bf, args.sims)
        dp[f"p_dem_bias{str(bf).replace('.', '')}"] = 1 - w.mean(axis=0)
    _, w, _ = simulate(dp, params_all, gb, args.bias_frac, args.sims)
    dp["p_dem_params_2012_2024"] = 1 - w.mean(axis=0)
    half = np.where(dp["first_elected_2024"], 0.5, 1.0)
    _, w, _ = simulate(dp, params, gb, args.bias_frac, args.sims, delta_scale=half)
    dp["p_dem_half_delta_freshmen"] = 1 - w.mean(axis=0)

    dwin = ~rwin
    corr = np.corrcoef(dwin.T.astype(np.float32))
    np.savez_compressed(HERE / "sim_winners.npz", r_wins_packed=np.packbits(rwin, axis=0),
                        n_sims=args.sims, districts=np.array(dp["district"].tolist(), dtype="U5"),
                        national_env=nat_mapped.astype(np.float32))

    section("STEP 6: outputs")
    out = d.merge(dp[["district", "mu", "p_dem", "p_rep", "p_dem_bias00", "p_dem_bias05", "p_dem_bias10",
                      "p_dem_params_2012_2024", "p_dem_half_delta_freshmen"]], on="district", how="left")
    open_close = (out["incumbent_code"] == 0) & (out["mu"].abs() < 5)
    out["confidence"] = np.where((out["district"] == "ME-02") | open_close, "low", "normal")
    out.loc[out["status"] == "excluded_new_lines", "confidence"] = None
    out["d_fair"], out["r_fair"] = out["p_dem"], out["p_rep"]
    out, have_prices = add_prices(out)
    cols = ["district", "status", "confidence", "lean_2026", "incumbent_code", "first_elected_2024", "candidate_adj",
            "mu", "p_dem", "p_rep", "d_market_id", "d_exch_id", "d_fair", "r_market_id", "r_exch_id", "r_fair",
            "p_dem_bias00", "p_dem_bias05", "p_dem_bias10", "p_dem_params_2012_2024", "p_dem_half_delta_freshmen",
            "d_nominee", "r_nominee", "notes"]
    if have_prices:
        cols += [c for c in out.columns if c.startswith(("d_bid", "d_ask", "d_mid", "d_edge", "d_fair_out",
                                                         "r_bid", "r_ask", "r_mid", "r_edge", "r_fair_out",
                                                         "arb_", "max_abs_edge"))]
    out = out[cols]
    out.round(4).to_csv(HERE / "fair_values.csv", index=False)

    seats_d = dwin.sum(axis=1)
    js = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "parameters": {"bias_frac": args.bias_frac, "n_sims": args.sims, "seed": SEED,
                       "fit_2018_2024": params, "fit_2012_2024": params_all,
                       "generic_ballot": gb, "national_env_corrected": n_corr,
                       "mapped_year_effect_mean": float(nat_mapped.mean()),
                       "national_pres_2024": NATIONAL_PRES_2024,
                       "new_line_states": sorted(NEW_LINE_STATES),
                       "district_error": "Student-t(df) * sigma_district * sqrt((df-2)/df)"},
        "generic_ballot_date": gb["date"],
        "seats_d_among_priced": {"mean": float(seats_d.mean()),
                                 "p5_p50_p95": [float(x) for x in np.percentile(seats_d, [5, 50, 95])]},
        "districts": out.to_dict(orient="records"),
        "correlation_d_win": {"districts": dp["district"].tolist(), "matrix": np.round(corr, 4)},
    }
    with open(HERE / "fair_values.json", "w", encoding="utf-8") as f:
        json.dump(to_native(js), f, indent=1, allow_nan=False)
    print("  saved fair_values.csv, fair_values.json, sim_winners.npz")

    # summary
    show = out[out.status != "excluded_new_lines"].copy()
    key = "max_abs_edge" if have_prices else "p_dem"
    show = show.sort_values(key, ascending=not have_prices)
    view = ["district", "status", "confidence", "lean_2026", "incumbent_code", "mu", "p_dem",
            "p_dem_bias00", "p_dem_bias10", "p_dem_params_2012_2024", "p_dem_half_delta_freshmen"]
    if have_prices:
        view += ["d_mid", "d_edge", "r_mid", "r_edge", "arb_asks_below_1", "arb_bids_above_1"]
    print(f"\nFair values (sorted by {key}; bias_frac {args.bias_frac}):")
    print(show[view].round(3).to_string(index=False))
    print(f"\nExcluded (new 2026 lines): {(out.status == 'excluded_new_lines').sum()} districts; "
          f"manual lean: {(out.status == 'manual_lean').sum()}")

    section("SANITY CHECKS")
    pd_ = show.set_index("district")["p_dem"]
    for dist, side in (("NY-13", "D"), ("MN-05", "D")):
        p = pd_[dist] if side == "D" else 1 - pd_[dist]
        print(f"  safe {dist}: P({side}) = {p:.4f}  {'OK' if p > 0.97 else 'CHECK'}")
    for dist in ("PA-07", "NE-02", "VA-02"):
        print(f"  competitive {dist}: P(D) = {pd_[dist]:.3f}  {'OK' if 0.25 <= pd_[dist] <= 0.75 else 'CHECK'}")
    print(f"  national environment used: N = {n_corr:+.2f} (R-D House popular vote), mapped year effect mean "
          f"{nat_mapped.mean():+.2f}")
    print(f"  seats among {len(dp)} priced districts: D {seats_d.mean():.1f} / R {len(dp) - seats_d.mean():.1f} "
          f"(D 5-95%: {np.percentile(seats_d, 5):.0f}-{np.percentile(seats_d, 95):.0f})")
    off = corr[~np.eye(len(corr), dtype=bool)]
    print(f"  D-win correlation between districts: median {np.median(off):.2f}, max {off.max():.2f}")


if __name__ == "__main__":
    main()
