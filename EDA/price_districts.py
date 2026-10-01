"""Monte Carlo fair values for the House district markets (2026 midterms).

    margin_i = m0 + m1*(N + e_nat) + beta*lean_i + delta*incumbent_i + adj_i + eps_i
    m0 + m1*N  = mapping from the national House margin N to the model's year effect
                 (alpha + u_t, regressed on the actual national margin by year)
    N          = latest RCP generic ballot (R-D) minus bias_frac * historical bias
    e_nat      ~ Normal(0, sigma_nat), shared by every district in a simulation
    eps_i      ~ Student-t(df) scaled to sd sigma_district, independent per district
    P(R wins)  = share of simulations with margin_i > 0

Optional shared-error components (`shared`, see shared_components; the default only when
backtest_districts.py found they don't worsen calibration):
    + e_map    ~ Normal(0, sd of the year effects around the fitted mapping), shared
    + e_state  ~ Normal(0, sigma_state), one draw per state, shared by its districts;
                 eps_i then uses sqrt(sigma_district^2 - sigma_state^2) so the total
                 district variance is unchanged
    e_nat      ~ Student-t(4) with the same sd sigma_nat
The market-implied national environment N_implied is the N whose model P(D) best matches
market mids (market_prices.csv, else src/fair_value.py) in logit space, weighted 1/spread^2.

Inputs (this folder): eda_results.json, rcp_generic_average.csv, markets.csv,
incumbency_2026.csv, and the optional hand-edited files lean_overrides_2026.csv,
candidate_adjust.csv, market_prices.csv.
Outputs: fair_values.csv, fair_values.json, sim_winners.npz (not committed).
Reads backtest_results.json (from backtest_districts.py) to choose the error structure.
sim_winners.npz also holds beta_dem = dP(D)/d(point of national swing toward D) per district,
by central difference (N shifted +-BUMP_PP toward D, same draws); src/factor_exposure.py reads it.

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
BUMP_PP = 0.5         # national shift (points toward D) for the beta finite difference
NAT_T_DF = 4          # Student-t df of the national error when shared components are on
PROB_CLIP = 0.01      # probabilities clipped to [clip, 1 - clip] before logit (as in fair_value.py)
IMPLIED_RANGE = (0.05, 0.95)  # quotes outside this carry no information on N (logit clipped, bands
                              # collapse to ~0.002 so 1/spread^2 would let a few safe seats decide N)
SRC = HERE.parent / "src"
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


def mapping(params, shared=None):
    """(c0, c1) of year effect = c0 + c1*N; shared['slope'] forces the slope (intercept refit)."""
    if shared and shared.get("slope") is not None:
        ye = pd.DataFrame(params["year_effects"])
        c1 = float(shared["slope"])
        return float((ye["year_effect"] - c1 * ye["house_margin_all"]).mean()), c1
    c0, c1, _ = use_fitted_mapping(params)
    return c0, c1


def shared_components(panel, params, nat_df=NAT_T_DF, slope=None):
    """Shared-error settings estimated on the years of `params` (same fit sample).
    map_resid_sd: sd of the year effects around the fitted mapping (n-2 dof);
    state_sd: state-year mean residual variance minus the part due to district noise,
    sigma_state^2 = mean(m_sy^2 - s_w^2 / n_sy), s_w^2 = pooled within-state-year variance."""
    import statsmodels.formula.api as smf
    ye = pd.DataFrame(params["year_effects"])
    fit = params["map_intercept"] + params["map_slope"] * ye["house_margin_all"]
    dof = max(len(ye) - 2, 1)
    map_resid_sd = math.sqrt(((ye["year_effect"] - fit) ** 2).sum() / dof)

    d = panel[panel["in_model_sample"] & panel["year"].isin(ye["year"])].copy()
    d["incumbent"] = d["incumbent"].astype(float)
    res = smf.mixedlm("margin ~ lean + incumbent", d, groups=d["year"]).fit(reml=True)
    d["resid"] = res.resid
    g = d.groupby(["year", "state"])["resid"]
    sy = pd.DataFrame({"m": g.mean(), "n": g.size()})
    within = d["resid"] - g.transform("mean")
    s2_w = float((within ** 2).sum() / (len(d) - len(sy)))
    state_var = max(float((sy["m"] ** 2 - s2_w / sy["n"]).mean()), 0.0)
    state_var = min(state_var, 0.9 * params["sigma_district"] ** 2)
    return {"map_resid_sd": map_resid_sd, "map_resid_dof": dof, "state_sd": math.sqrt(state_var),
            "within_state_year_sd": math.sqrt(s2_w), "n_state_years": int(len(sy)),
            "nat_df": nat_df, "slope": slope}


# ---------------------------------------------------------------------------
# Step 4: 2026 inputs
# ---------------------------------------------------------------------------

def generic_ballot_inputs(results):
    """Latest RCP 2026 spread; RCP bias and cycle-bootstrap RMSE at 0..HORIZON days."""
    rcp = pd.read_csv(HERE / "rcp_generic_average.csv", parse_dates=["date"])
    cur = rcp[rcp.cycle == 2026].sort_values("date").iloc[-1]
    daily = pd.DataFrame(results["generic_ballot"]["daily_series"])
    return {"date": cur["date"].strftime("%Y-%m-%d"), "spread_raw": float(cur["spread_r_minus_d"]),
            "days_to_election_at_quote": int((ELECTION_DAY - cur["date"]).days), **gb_error_stats(daily)}


def gb_error_stats(daily, exclude_cycle=None):
    """RCP bias and RMSE at 0..HORIZON days, each cycle weighted equally; optionally without one cycle."""
    e = daily[(daily.source == "rcp") & daily.error.notna() & (daily.days_to_election <= HORIZON)]
    if exclude_cycle is not None:
        e = e[e.cycle != exclude_cycle]
    per_cycle = e.groupby("cycle").error.agg(["mean", lambda s: (s ** 2).mean()])
    per_cycle.columns = ["bias", "mse"]
    bias = float(per_cycle["bias"].mean())                     # each cycle weighted equally
    rmse = float(math.sqrt(per_cycle["mse"].mean()))
    rng = np.random.default_rng(SEED)
    boot = [math.sqrt(per_cycle["mse"].values[rng.integers(0, len(per_cycle), len(per_cycle))].mean())
            for _ in range(5000)]
    return {"bias_mean": bias, "sigma_nat": rmse, "sigma_nat_boot_mean": float(np.mean(boot)),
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

def district_mu(d, params, n_env, delta_scale=None, shared=None):
    """Expected margin per district at national environment n_env (R-D House margin)."""
    c0, c1 = mapping(params, shared)
    delta = params["delta"] * (np.ones(len(d)) if delta_scale is None else delta_scale)
    return (c0 + c1 * n_env + params["beta"] * d["lean_2026"].values
            + delta * d["incumbent_code"].values + d["candidate_adj"].values)


def simulate(d, params, gb, bias_frac, n_sims, delta_scale=None, seed=SEED, shift_d=0.0,
             shared=None, n_env=None):
    """Return (mu, R-win boolean matrix [n_sims, n_districts], mapped national draws).
    shift_d moves the national environment N by that many points toward the Democrats;
    n_env replaces the poll-based N; shared adds the shared-error components
    (None = original model, same random draws as before)."""
    c0, c1 = mapping(params, shared)
    n_corr = (gb["spread_raw"] - bias_frac * gb["bias_mean"] if n_env is None else n_env) - shift_d
    mu = district_mu(d, params, n_corr, delta_scale, shared)
    rng = np.random.default_rng(seed)
    s = shared or {}
    if s.get("nat_df"):
        k = s["nat_df"]
        e_nat = rng.standard_t(k, n_sims) * gb["sigma_nat"] * math.sqrt((k - 2) / k)
    else:
        e_nat = rng.normal(0.0, gb["sigma_nat"], n_sims)
    df = params["t_df"]
    sd_idio = math.sqrt(params["sigma_district"] ** 2 - s.get("state_sd", 0.0) ** 2)
    eps = rng.standard_t(df, size=(n_sims, len(d))) * sd_idio * math.sqrt((df - 2) / df)
    shock = c1 * e_nat
    if s.get("map_resid_sd"):
        shock = shock + rng.normal(0.0, s["map_resid_sd"], n_sims)
    margin = mu[None, :] + shock[:, None] + eps
    if s.get("state_sd"):
        states, idx = np.unique(d["state"].values, return_inverse=True)
        margin += rng.normal(0.0, s["state_sd"], (n_sims, len(states)))[:, idx]
    return mu, margin > 0, c0 + c1 * n_corr + shock


def national_betas(d, params, gb, bias_frac, n_sims, h=BUMP_PP, shared=None):
    """dP(D wins)/dN per point of national swing toward D, by central difference:
    reprice with N shifted by +h and -h toward D on the same draws (same seed)."""
    _, r_plus, _ = simulate(d, params, gb, bias_frac, n_sims, shift_d=h, shared=shared)
    _, r_minus, _ = simulate(d, params, gb, bias_frac, n_sims, shift_d=-h, shared=shared)
    return ((1 - r_plus.mean(axis=0)) - (1 - r_minus.mean(axis=0))) / (2 * h)


def median_offdiag_corr(rwin):
    """Median correlation of D-win indicators over district pairs; districts that never vary
    (e.g. a seat won in every simulation) have no correlation and are left out."""
    dwin = (~rwin).astype(np.float32)
    keep = dwin.std(axis=0) > 0
    c = np.corrcoef(dwin[:, keep].T)
    return float(np.median(c[~np.eye(len(c), dtype=bool)])), c


def load_backtest_verdict():
    """use_shared_errors from backtest_results.json; False (original model) if it is missing."""
    path = HERE / "backtest_results.json"
    if not path.exists():
        return False, "backtest_results.json missing: run backtest_districts.py"
    v = json.loads(path.read_text(encoding="utf-8"))["verdict"]
    return bool(v["use_shared_errors"]), v["rule"]


# ---------------------------------------------------------------------------
# Market-implied national environment
# ---------------------------------------------------------------------------

def market_observations(dp):
    """One row per priced market: mid (market_prices.csv, else src/fair_value.py fv_prob) and spread."""
    prices = read_optional("market_prices.csv")
    long = pd.concat([dp[["district", f"{s}_market_id", f"{s}_exch_id"]].set_axis(
        ["district", "market_id", "exch_id"], axis=1).assign(party=s.upper()) for s in ("d", "r")])
    if not prices.empty:
        px = prices.set_index("market_id")
        long["bid"], long["ask"] = long.market_id.map(px["bid"]), long.market_id.map(px["ask"])
        long["mid"] = (long.bid + long.ask) / 2
        long["spread"] = long.ask - long.bid
        long["source"] = "market_prices.csv"
    else:
        long = long.join(fair_value_quotes(long.exch_id), on="exch_id")
        long["source"] = "src/fair_value.py"
    long = long.dropna(subset=["mid", "spread"]).query("spread > 0")
    long["used_for_N"] = long["mid"].between(*IMPLIED_RANGE)
    return long.reset_index(drop=True)


def fair_value_quotes(exch_ids):
    """Current fv_prob per exchange from src/fair_value.py (Kalshi + Polymarket books);
    spread = width of its +-2 sd uncertainty band."""
    import sys
    sys.path.insert(0, str(SRC))
    from fair_value import FairValue
    ests = FairValue().estimates([str(e) for e in exch_ids])
    rows = {}
    for e in exch_ids:
        est = ests[str(e)]
        if est.fv_prob is not None and est.uncertainty is not None:
            rows[e] = {"mid": est.fv_prob, "spread": est.uncertainty[1] - est.uncertainty[0]}
    return pd.DataFrame.from_dict(rows, orient="index")


def smooth_p_dem(d, params, gb, shared, n_env, n_draws=20_000, seed=SEED):
    """P(D) per district as a smooth function of n_env: average over shared draws (national,
    map residual, state) of the Student-t CDF of the district error. Used for the N_implied fit."""
    from scipy import stats
    c0, c1 = mapping(params, shared)
    rng = np.random.default_rng(seed + 1)
    s = shared or {}
    if s.get("nat_df"):
        k = s["nat_df"]
        e_nat = rng.standard_t(k, n_draws) * gb["sigma_nat"] * math.sqrt((k - 2) / k)
    else:
        e_nat = rng.normal(0.0, gb["sigma_nat"], n_draws)
    shock = c1 * e_nat + (rng.normal(0.0, s["map_resid_sd"], n_draws) if s.get("map_resid_sd") else 0.0)
    shock = np.broadcast_to(np.asarray(shock, float)[:, None], (n_draws, len(d))).copy()
    if s.get("state_sd"):
        states, idx = np.unique(d["state"].values, return_inverse=True)
        shock += rng.normal(0.0, s["state_sd"], (n_draws, len(states)))[:, idx]
    df = params["t_df"]
    scale = math.sqrt(params["sigma_district"] ** 2 - s.get("state_sd", 0.0) ** 2) * math.sqrt((df - 2) / df)
    def p_dem(n):
        mu = district_mu(d, params, n, shared=shared)
        return stats.t.cdf(-(mu[None, :] + shock) / scale, df).mean(axis=0)
    return p_dem(n_env) if n_env is not None else p_dem


def implied_national(dp, params, gb, shared, obs):
    """N minimizing sum w * (logit(model P(party)) - logit(market mid))^2, w = 1/spread^2."""
    from scipy.optimize import minimize_scalar
    p_of = smooth_p_dem(dp, params, gb, shared, None)
    pos = dp.reset_index(drop=True).reset_index().set_index("district")["index"]
    i = obs.district.map(pos).values
    is_d = (obs.party == "D").values
    lg = lambda x: np.log(x / (1 - x))
    target = lg(np.clip(obs["mid"].values, PROB_CLIP, 1 - PROB_CLIP))
    w = 1 / obs["spread"].values ** 2
    def loss(n):
        pd_ = p_of(n)[i]
        model = np.clip(np.where(is_d, pd_, 1 - pd_), PROB_CLIP, 1 - PROB_CLIP)
        return float((w * (lg(model) - target) ** 2).sum())
    r = minimize_scalar(loss, bounds=(-25, 15), method="bounded", options={"xatol": 1e-3})
    # weighted least-squares SE: residual scale from the fit (the weights are only relative)
    h = 0.05
    curv = (loss(r.x + h) - 2 * r.fun + loss(r.x - h)) / h ** 2
    s2 = r.fun / max(len(obs) - 1, 1)
    return float(r.x), float(r.fun), (math.sqrt(2 * s2 / curv) if curv > 0 else None)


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

    shared = shared_components(panel, params)
    shared_slope1 = dict(shared, slope=1.0)
    print(f"  mapping slope {params['map_slope']:.3f}, SE {params['map_slope_se']:.3f} "
          f"(slope 1.0 sensitivity: intercept refit to {mapping(params, shared_slope1)[0]:.2f})")
    print(f"  shared errors: year-effect sd around the mapping {shared['map_resid_sd']:.2f} "
          f"(dof {shared['map_resid_dof']}), state sd {shared['state_sd']:.2f} "
          f"(within state-year sd {shared['within_state_year_sd']:.2f}, {shared['n_state_years']} state-years), "
          f"national error Student-t df {shared['nat_df']}")
    use_shared, rule = load_backtest_verdict()
    default_shared = shared if use_shared else None
    print(f"  default error structure: {'shared components' if use_shared else 'original (independent)'} "
          f"per backtest verdict ({rule})")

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
    mu, rwin, nat_mapped = simulate(dp, params, gb, args.bias_frac, args.sims, shared=default_shared)
    dp["mu"] = mu
    dp["p_rep"] = rwin.mean(axis=0)
    dp["p_dem"] = 1 - dp["p_rep"]
    print(f"  {args.sims:,} sims x {len(dp)} districts done")

    # sensitivity runs reuse the same seed (common random numbers)
    for bf in (0.0, 0.5, 1.0):
        _, w, _ = simulate(dp, params, gb, bf, args.sims, shared=default_shared)
        dp[f"p_dem_bias{str(bf).replace('.', '')}"] = 1 - w.mean(axis=0)
    shared_all = shared_components(panel, params_all) if use_shared else None
    _, w, _ = simulate(dp, params_all, gb, args.bias_frac, args.sims, shared=shared_all)
    dp["p_dem_params_2012_2024"] = 1 - w.mean(axis=0)
    half = np.where(dp["first_elected_2024"], 0.5, 1.0)
    _, w, _ = simulate(dp, params, gb, args.bias_frac, args.sims, delta_scale=half, shared=default_shared)
    dp["p_dem_half_delta_freshmen"] = 1 - w.mean(axis=0)
    # the error structure not chosen, and the mapping slope forced to 1
    alt_name = "p_dem_independent_errors" if use_shared else "p_dem_shared_errors"
    _, w_alt, _ = simulate(dp, params, gb, args.bias_frac, args.sims, shared=None if use_shared else shared)
    dp[alt_name] = 1 - w_alt.mean(axis=0)
    _, w, _ = simulate(dp, params, gb, args.bias_frac, args.sims, shared=shared_slope1)
    dp["p_dem_slope1"] = 1 - w.mean(axis=0)
    rw_base, rw_shared = (w_alt, rwin) if use_shared else (rwin, w_alt)
    med_base, _ = median_offdiag_corr(rw_base)
    med_shared, _ = median_offdiag_corr(rw_shared)
    print(f"  median D-win correlation between districts: independent errors {med_base:.3f} -> "
          f"shared errors {med_shared:.3f}")

    dp["beta_dem"] = national_betas(dp, params, gb, args.bias_frac, args.sims, shared=default_shared)
    print(f"  national beta (dP(D)/dpoint toward D, +-{BUMP_PP} pt, common random numbers): "
          f"median {dp['beta_dem'].median():.4f}, max {dp['beta_dem'].max():.4f}")

    section("MARKET-IMPLIED NATIONAL ENVIRONMENT")
    obs = market_observations(dp)
    implied = None
    if len(obs):
        used = obs[obs["used_for_N"]].reset_index(drop=True)
        n_imp, loss_imp, n_imp_se = implied_national(dp, params, gb, default_shared, used)
        n_all, _, _ = implied_national(dp, params, gb, default_shared, obs)
        _, w, _ = simulate(dp, params, gb, args.bias_frac, args.sims, shared=default_shared, n_env=n_imp)
        dp["p_dem_at_implied_N"] = 1 - w.mean(axis=0)
        mids = obs.pivot(index="district", columns="party", values="mid")
        dp["market_source"] = obs["source"].iloc[0]
        dp["d_market_mid"] = dp.district.map(mids.get("D"))
        dp["r_market_mid"] = dp.district.map(mids.get("R"))
        dp["d_relative_edge"] = dp["p_dem_at_implied_N"] - dp["d_market_mid"]
        dp["r_relative_edge"] = (1 - dp["p_dem_at_implied_N"]) - dp["r_market_mid"]
        n_poll = gb["spread_raw"] - args.bias_frac * gb["bias_mean"]
        implied = {"N_implied": n_imp, "N_implied_se": n_imp_se, "N_poll": n_poll, "loss": loss_imp,
                   "n_markets_used": int(len(used)), "n_markets": int(len(obs)), "mid_range_used": IMPLIED_RANGE,
                   "N_implied_all_quotes": n_all, "source": obs["source"].iloc[0],
                   "quotes": obs.to_dict(orient="records")}
        se = "" if n_imp_se is None else f" (SE {n_imp_se:.2f})"
        print(f"  {len(obs)} market quotes from {obs['source'].iloc[0]}; {len(used)} with mid in "
              f"{IMPLIED_RANGE} used for N (all quotes, dominated by safe seats: {n_all:+.2f})")
        print(f"  N_implied = {n_imp:+.2f}{se}  vs poll-based N = {n_poll:+.2f}  (R-D House margin)")
        edges = pd.concat([
            dp[["district", f"{s}_market_id", f"{s}_exch_id", f"{s}_market_mid", f"{s}_relative_edge"]].set_axis(
                ["district", "market_id", "exch_id", "market_mid", "relative_edge"], axis=1).assign(party=s.upper())
            for s in ("d", "r")], ignore_index=True)
        edges["fair_at_N_implied"] = edges["market_mid"] + edges["relative_edge"]
        top = edges.reindex(edges["relative_edge"].abs().sort_values(ascending=False).index).head(10)
        print("  largest |relative_edge| (fair at N_implied - market mid):")
        print(top[["district", "party", "market_id", "exch_id", "fair_at_N_implied", "market_mid",
                   "relative_edge"]].round(3).to_string(index=False))
        implied["markets"] = edges.to_dict(orient="records")
    else:
        print("  no market quotes available: N_implied not computed")

    dwin = ~rwin
    corr = np.corrcoef(dwin.T.astype(np.float32))
    np.savez_compressed(HERE / "sim_winners.npz", r_wins_packed=np.packbits(rwin, axis=0),
                        n_sims=args.sims, districts=np.array(dp["district"].tolist(), dtype="U5"),
                        national_env=nat_mapped.astype(np.float32),
                        beta_dem=dp["beta_dem"].values.astype(np.float64), bump_pp=BUMP_PP,
                        sigma_nat=gb["sigma_nat"])

    section("STEP 6: outputs")
    extra = [c for c in ("p_dem_at_implied_N", "market_source", "d_market_mid", "r_market_mid",
                         "d_relative_edge", "r_relative_edge") if c in dp]
    out = d.merge(dp[["district", "mu", "p_dem", "p_rep", "beta_dem", "p_dem_bias00", "p_dem_bias05", "p_dem_bias10",
                      "p_dem_params_2012_2024", "p_dem_half_delta_freshmen", alt_name, "p_dem_slope1"] + extra],
                  on="district", how="left")
    open_close = (out["incumbent_code"] == 0) & (out["mu"].abs() < 5)
    out["confidence"] = np.where((out["district"] == "ME-02") | open_close, "low", "normal")
    out.loc[out["status"] == "excluded_new_lines", "confidence"] = None
    out["d_fair"], out["r_fair"] = out["p_dem"], out["p_rep"]
    out, have_prices = add_prices(out)
    cols = ["district", "status", "confidence", "lean_2026", "incumbent_code", "first_elected_2024", "candidate_adj",
            "mu", "p_dem", "p_rep", "beta_dem", "d_market_id", "d_exch_id", "d_fair", "r_market_id", "r_exch_id", "r_fair",
            "p_dem_bias00", "p_dem_bias05", "p_dem_bias10", "p_dem_params_2012_2024", "p_dem_half_delta_freshmen",
            alt_name, "p_dem_slope1", *extra, "d_nominee", "r_nominee", "notes"]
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
                       "district_error": "Student-t(df) * sigma_district * sqrt((df-2)/df)",
                       "shared_errors_default": use_shared, "shared_errors_rule": rule,
                       "shared_components": shared,
                       "median_corr_d_win": {"independent_errors": med_base, "shared_errors": med_shared}},
        "implied_national": implied,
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
    view = ["district", "confidence", "lean_2026", "incumbent_code", "mu", "p_dem",
            "p_dem_bias00", "p_dem_bias10", alt_name, "p_dem_slope1"]
    if "p_dem_at_implied_N" in out:
        view += ["p_dem_at_implied_N", "d_market_mid", "d_relative_edge"]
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
    med, c = median_offdiag_corr(rwin)
    print(f"  D-win correlation between districts (seats that vary): median {med:.3f}, "
          f"max {c[~np.eye(len(c), dtype=bool)].max():.2f}")


if __name__ == "__main__":
    main()
