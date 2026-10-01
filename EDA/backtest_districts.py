"""Leave-one-year-out backtest of price_districts.py on 2018, 2020, 2022 and 2024.

For each held-out year Y:
  - refit the mixed model and the year-effect mapping on the other 2018-2024 years;
  - national environment = RCP generic ballot (R-D) at 34 days before Y's election,
    corrected by bias_frac * (RCP bias at 0-60 days computed without cycle Y);
    sigma_nat = RCP RMSE at 0-60 days without cycle Y;
  - simulate Y's model-sample districts (contested, not LA/RCV, lean and incumbency known)
    with the lean / incumbency they had in Y, and score P(D) against who actually won.
Configurations: the current model ("baseline"), the shared-error components ("shared":
map residual + state error + Student-t(4) national), and "shared" with slope 1.0.

Outputs: backtest_results.json (read by price_districts.py to choose the default error
structure) and eda_calibration.png.

Usage:  conda run -n sigtrading python EDA/backtest_districts.py [--sims 40000]
"""

import argparse
import json
import math
import warnings
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import price_districts as P
from eda_pipeline import load_eda_results

YEARS = [2018, 2020, 2022, 2024]
DAYS_OUT = 34
BIAS_FRAC = 0.5
COMPETITIVE = 10      # |lean| below this counts as competitive
BINS = np.linspace(0, 1, 11)
# a configuration may replace the baseline only if it is not worse by more than this
TOL = {"brier": 0.001, "log_loss": 0.003}


def rcp_spread_at(daily, cycle, days=DAYS_OUT):
    r = daily[(daily.source == "rcp") & (daily.cycle == cycle)].copy()
    r["gap"] = (r.days_to_election - days).abs()
    row = r.sort_values(["gap", "days_to_election"]).iloc[0]
    return float(row.spread_r_minus_d), str(row.date), int(row.days_to_election)


def scores(p, y):
    p = np.asarray(p, float); y = np.asarray(y, float)
    pc = np.clip(p, 1e-4, 1 - 1e-4)
    out = {"n": int(len(p)), "brier": float(np.mean((p - y) ** 2)),
           "log_loss": float(-np.mean(y * np.log(pc) + (1 - y) * np.log(1 - pc))),
           "mean_pred": float(p.mean()), "mean_actual": float(y.mean())}
    # calibration slope: logistic regression of the outcome on logit(p); < 1 = overconfident
    import statsmodels.api as sm
    x = np.log(pc / (1 - pc))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fit = sm.Logit(y, sm.add_constant(x)).fit(disp=0)
        out["calib_slope"], out["calib_slope_se"] = float(fit.params[1]), float(fit.bse[1])
        out["calib_intercept"] = float(fit.params[0])
    except Exception as e:  # perfect separation etc.
        out["calib_slope"] = out["calib_slope_se"] = out["calib_intercept"] = None
        out["calib_note"] = str(e)
    return out


def calibration_table(p, y):
    b = pd.cut(p, BINS, include_lowest=True, labels=[f"{int(lo*100)}-{int(hi*100)}%" for lo, hi in zip(BINS[:-1], BINS[1:])])
    t = pd.DataFrame({"bin": b, "p": p, "y": y}).groupby("bin", observed=False).agg(
        n=("y", "size"), predicted=("p", "mean"), actual=("y", "mean"))
    return t.reset_index()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sims", type=int, default=40_000)
    args = ap.parse_args()

    results, panel = load_eda_results(P.HERE / "eda_results.json")
    national = pd.DataFrame(results["national_by_year"])
    daily = pd.DataFrame(results["generic_ballot"]["daily_series"])
    actual_nat = national.set_index("year")["house_margin_all"]

    rows, years_info = [], []
    for Y in YEARS:
        P.section(f"Held out {Y}")
        train_panel = panel[panel.year != Y]
        params = P.fit_params(train_panel, national, P.FIT_YEARS)
        P.print_params(params)
        shared = P.shared_components(train_panel, params)
        shared1 = dict(shared, slope=1.0)
        configs = {"baseline": None, "shared": shared, "shared_slope1": shared1}
        spread, date, days = rcp_spread_at(daily, Y)
        gb = {"spread_raw": spread, **P.gb_error_stats(daily, exclude_cycle=Y)}
        n_env = spread - BIAS_FRAC * gb["bias_mean"]
        c0, c1 = P.mapping(params)
        info = {"year": Y, "train_years": [y for y in YEARS if y != Y],
                "rcp_date": date, "rcp_days_out": days, "rcp_spread": spread,
                "bias_mean_wo_year": gb["bias_mean"], "sigma_nat_wo_year": gb["sigma_nat"],
                "N_used": n_env, "N_actual": float(actual_nat[Y]), "N_error": n_env - float(actual_nat[Y]),
                "beta": params["beta"], "delta": params["delta"], "sigma_district": params["sigma_district"],
                "t_df": params["t_df"], "map_intercept": c0, "map_slope": c1,
                "map_slope_se": params["map_slope_se"], "shared": shared}
        print(f"  RCP {date} ({days} d out) spread {spread:+.2f}; bias w/o {Y} {gb['bias_mean']:+.2f}; "
              f"N {n_env:+.2f} vs actual {actual_nat[Y]:+.2f}; sigma_nat {gb['sigma_nat']:.2f}")
        print(f"  shared: map resid sd {shared['map_resid_sd']:.2f} (dof {shared['map_resid_dof']}), "
              f"state sd {shared['state_sd']:.2f}, national t df {shared['nat_df']}")
        years_info.append(info)

        d = panel[(panel.year == Y) & panel.in_model_sample].copy()
        d = d.rename(columns={"lean": "lean_2026"}).assign(
            incumbent_code=lambda x: x.incumbent.astype(float), candidate_adj=0.0)
        d = d.reset_index(drop=True)
        y = (d["margin"] < 0).astype(int).values
        for name, sh in configs.items():
            mu, rwin, _ = P.simulate(d, params, gb, BIAS_FRAC, args.sims, shared=sh, n_env=n_env)
            p = 1 - rwin.mean(axis=0)
            rows.append(pd.DataFrame({"year": Y, "config": name, "district_id": d.district_id, "lean": d.lean_2026,
                                      "incumbent": d.incumbent_code, "mu": mu, "margin": d.margin,
                                      "p_dem": p, "dem_won": y}))
            s = scores(p, y)
            print(f"  {name:14s} n={s['n']} Brier {s['brier']:.4f}  log loss {s['log_loss']:.4f}  "
                  f"pred D {s['mean_pred']:.3f} vs actual {s['mean_actual']:.3f}")

    allp = pd.concat(rows, ignore_index=True)
    allp["competitive"] = allp["lean"].abs() < COMPETITIVE

    P.section("Backtest scores (4 held-out years pooled)")
    summary, calib = {}, {}
    for name, g in allp.groupby("config", sort=False):
        summary[name] = {}
        for subset, gg in (("all", g), ("competitive", g[g.competitive])):
            s = scores(gg.p_dem.values, gg.dem_won.values)
            s["by_year"] = {int(yr): scores(x.p_dem.values, x.dem_won.values)["brier"] for yr, x in gg.groupby("year")}
            summary[name][subset] = s
            calib[f"{name}/{subset}"] = calibration_table(gg.p_dem.values, gg.dem_won.values)
    for subset in ("all", "competitive"):
        print(f"\n[{subset}]")
        for name in summary:
            s = summary[name][subset]
            cs = "n/a" if s["calib_slope"] is None else f"{s['calib_slope']:.2f} ({s['calib_slope_se']:.2f})"
            print(f"  {name:14s} n={s['n']:4d}  Brier {s['brier']:.4f}  log loss {s['log_loss']:.4f}  "
                  f"calibration slope {cs}  Brier by year {({k: round(v, 3) for k, v in s['by_year'].items()})}")
    for key in ("baseline/all", "baseline/competitive", "shared/all", "shared/competitive"):
        print(f"\nCalibration {key}:")
        print(calib[key].round(3).to_string(index=False))

    # residual SD: in-sample (full 2018-2024 fit) and out-of-sample (actual - predicted mu)
    import statsmodels.formula.api as smf
    full = panel[panel.in_model_sample & panel.year.between(*P.FIT_YEARS)].copy()
    full["incumbent"] = full["incumbent"].astype(float)
    fr = smf.mixedlm("margin ~ lean + incumbent", full, groups=full["year"]).fit(reml=True)
    full["resid"] = fr.resid
    comp = full.lean.abs() < COMPETITIVE
    base = allp[allp.config == "baseline"].copy()
    base["oos_err"] = base["margin"] - base["mu"]
    base["oos_err_demeaned"] = base["oos_err"] - base.groupby("year")["oos_err"].transform("mean")
    resid = {"in_sample_all": float(full.resid.std()), "in_sample_competitive": float(full.loc[comp, "resid"].std()),
             "n_competitive": int(comp.sum()), "sigma_district_model": float(math.sqrt(fr.scale)),
             "oos_all": float(base.oos_err.std()), "oos_competitive": float(base.loc[base.competitive, "oos_err"].std()),
             "oos_competitive_year_demeaned": float(base.loc[base.competitive, "oos_err_demeaned"].std()),
             "oos_mean_error_by_year": base.groupby("year")["oos_err"].mean().round(2).to_dict()}
    print(f"\nResidual SD: in-sample all {resid['in_sample_all']:.2f}, competitive (|lean|<{COMPETITIVE}) "
          f"{resid['in_sample_competitive']:.2f} (n={resid['n_competitive']}); model sigma_district "
          f"{resid['sigma_district_model']:.2f}")
    print(f"  out-of-sample (actual - predicted mu): all {resid['oos_all']:.2f}, competitive "
          f"{resid['oos_competitive']:.2f}, competitive with the year's mean error removed "
          f"{resid['oos_competitive_year_demeaned']:.2f}; mean error by year {resid['oos_mean_error_by_year']}")

    # verdict
    b, s = summary["baseline"], summary["shared"]
    not_worse = all(s[sub][m] <= b[sub][m] + TOL[m] for sub in ("all", "competitive") for m in TOL)
    bc = b["competitive"]["calib_slope"]
    over = bc is not None and bc < 1
    verdict = {
        "use_shared_errors": bool(not_worse),
        "rule": f"shared replaces baseline if Brier and log loss are not worse by more than {TOL} on all and "
                f"competitive races",
        "baseline_overconfident": bool(over),
        "baseline_calib_slope_competitive": bc,
        "shared_calib_slope_competitive": s["competitive"]["calib_slope"],
    }
    P.section("Verdict")
    print(f"  baseline calibration slope (competitive) {bc:.2f}: "
          f"{'OVERCONFIDENT (slope < 1: predictions too extreme)' if over else 'not overconfident'}")
    print(f"  shared errors {'do not worsen' if not_worse else 'WORSEN'} calibration -> "
          f"{'use as new default' if not_worse else 'keep as sensitivity'}")

    plot(calib)
    out = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "settings": {"years": YEARS, "days_out": DAYS_OUT, "bias_frac": BIAS_FRAC, "sims": args.sims,
                        "competitive_abs_lean": COMPETITIVE},
           "years": years_info, "scores": summary,
           "calibration": {k: v.to_dict(orient="records") for k, v in calib.items()},
           "residual_sd": resid, "verdict": verdict}
    with open(P.HERE / "backtest_results.json", "w", encoding="utf-8") as f:
        json.dump(P.to_native(out), f, indent=1, allow_nan=False)
    print("  saved backtest_results.json, eda_calibration.png")


def plot(calib):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    colors = {"baseline": "#2a78d6", "shared": "#eb6834"}
    fig, axes = plt.subplots(1, 2, figsize=(12, 5.6), sharey=True)
    for ax, subset in zip(axes, ("all", "competitive")):
        ax.plot([0, 1], [0, 1], color="#52514e", lw=1, ls="--", label="perfect calibration")
        for name, col in colors.items():
            t = calib[f"{name}/{subset}"].dropna(subset=["predicted"])
            ax.plot(t.predicted, t.actual, color=col, lw=2, marker="o", ms=8, mec="white", mew=2,
                    label="current model" if name == "baseline" else "with shared errors")
            if name == "baseline":
                for r in t.itertuples():
                    ax.annotate(f"n={r.n}", (r.predicted, r.actual), xytext=(6, -12), textcoords="offset points",
                                fontsize=8, color="#52514e")
        ax.set_title(f"{'All model races' if subset == 'all' else 'Competitive races (|lean| < 10)'}",
                     color="#0b0b0b")
        ax.set_xlabel("Predicted P(D wins), bin mean", color="#52514e")
        ax.set_xlim(0, 1); ax.set_ylim(-0.02, 1.02)
        ax.grid(True, color="#e4e3df"); ax.set_axisbelow(True)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
    axes[0].set_ylabel("Actual D win rate", color="#52514e")
    axes[0].legend(frameon=False, fontsize=9, loc="upper left")
    fig.suptitle("Leave-one-year-out calibration, 2018-2024 (RCP generic ballot 34 days out)", color="#0b0b0b")
    fig.tight_layout()
    fig.savefig(P.HERE / "eda_calibration.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
