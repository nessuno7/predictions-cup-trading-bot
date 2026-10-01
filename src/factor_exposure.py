"""National-factor exposure: one shared national environment N moves every election market.

    beta_i = dp_i / d(1 point of national swing toward the Democrats), p_i = P(YES of i)
    E      = sum_j q_j * beta_j        q_j = YES-equivalent inventory (inventory.py)
             = $ P&L per point of national swing toward D
    r_i    = p_i - gamma * (C q)_i     reservation price; C = covariance of the 0/1 payoffs

C is either read from the House simulation (EDA/sim_winners.npz, C_ij = P(both YES) - p_i p_j)
or approximated by the factor model C_ij = beta_i beta_j sigma_N^2 (i != j), C_ii = p_i(1-p_i):
    r_i = p_i - gamma * (beta_i * E * sigma_N^2 + q_i * v_i),  v_i = max(p_i(1-p_i) - beta_i^2 sigma_N^2, v_floor)

beta per contract, first that applies:
  1. "simulation": the contract's district is in sim_winners.npz -> +-beta_dem, the central
     difference EDA/price_districts.py computes with N shifted +-0.5 pt (same draws);
  2. "market_implied": p = fv_prob clipped, beta = sign * lam_office * phi(Phi^-1(p)) / sigma_office
     ("market_implied_no_price" when there is no fv yet: p = 0.5, the largest |beta|);
  3. "zero": not an election outcome, or the party direction is unknown (Independent) -> 0, logged.

    model = FactorModel.from_files()            # classification + simulation + sigma_N
    model.update_prices(fv.many(ids))           # or: asyncio.create_task(model.run(fv))
    inv.attach_factor(model); inv.set_limit("NATIONAL", 50)
    inv.max_exposure(order)["binding"]          # "national" when the E cap bites
    inv.reservation_price("886")                # Reservation(r, p, ..., bid, ask)

Run: python src/factor_exposure.py [max_position]   (classification CSV, betas, gamma, E)
"""
import asyncio
import csv
import json
import logging
import math
import re
import time
from pathlib import Path
from statistics import NormalDist, median
from typing import NamedTuple

log = logging.getLogger("supermarket.factor")

ROOT = Path(__file__).resolve().parents[1]
MAP_PATH = ROOT / "data" / "all_markets" / "market_map.csv"
EDA_RESULTS_PATH = ROOT / "EDA" / "eda_results.json"
SIM_PATH = ROOT / "EDA" / "sim_winners.npz"
SIM_MARKETS_PATH = ROOT / "EDA" / "markets.csv"
CLASSIFICATION_PATH = Path(__file__).resolve().parent / "files" / "market_factor_map.csv"

CONFIG = {
    # market-implied beta: lam = share of the national swing that reaches the race,
    # sigma = sd (points) of the race margin around its expectation
    "offices": {
        "house": {"lam": 1.0, "sigma": 8.5},
        "senate": {"lam": 0.8, "sigma": 9.0},
        "governor": {"lam": 0.6, "sigma": 10.0},
        # chamber control is close to a bet on the national environment itself
        "house_control": {"lam": 1.0, "sigma": 4.0},
        "senate_control": {"lam": 1.0, "sigma": 4.0},
    },
    "clip": 0.01,                 # fv_prob clipped to [clip, 1 - clip] before Phi^-1
    "sigma_n_source": "pooled",   # eda_results.json generic_ballot.error_bins source
    "sigma_n_bins": ("0-7", "8-30", "31-60"),   # 0-60 days to the election
    "sigma_n_fallback": 3.5,      # if eda_results.json can't be read
    "v_floor": 1e-4,              # floor of the idiosyncratic variance v_i
    "refresh_move": 0.02,         # recompute a beta when its fv moved more than this
    "refresh_seconds": 60.0,      # ... or at least this often
    "poll_seconds": 10.0,         # FactorModel.run(): how often fair values are fetched
    "gamma": None,                # risk aversion; None = calibrate (see derive_gamma)
    "gamma_target": 0.5,          # a max-size position moves r by this fraction of a spread
    "typical_spread": 0.01,       # median Kalshi/Polymarket spread on 2026-10-01; remeasured by the CLI
    # TODO TICKET-023: constant quoting spread until there is a spread / volatility model
    "quote_spread": 0.02,
}

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA",
    "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH",
    "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN",
    "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
}
PARTY_DIRECTION = {"democratic": 1, "republican": -1}

_TITLE_RE = [
    ("control", re.compile(r"^Will the (\w+) Party win the U\.S\. (House|Senate)\?$")),
    ("house", re.compile(r"^Will the (\w+) Party win the ([A-Z]{2})-(\d{2}|AL) House race\?$")),
    ("statewide", re.compile(r"^Will the (\w+) Party win the (.+) (Governor|Senate)\?$")),
]
_N = NormalDist()


# ---------------------------------------------------------------------- classification

def load_markets(path=MAP_PATH):
    """Markets from data/all_markets/market_map.csv as {exchange_id, market_id, title, ...}."""
    with open(path, newline="", encoding="utf-8") as f:
        return [{"exchange_id": r["sm_exchange_id"], "market_id": r["sm_market_id"],
                 "title": r["title"], "race": r.get("race"), "state": r.get("state"),
                 "district": r.get("district"), "party": r.get("party"),
                 "ticker": r.get("kalshi_ticker")} for r in csv.DictReader(f)]


def classify_title(title):
    """{office, state, district, party_direction, flag} from a Super Market title.
    party_direction: +1 YES = Dem win, -1 YES = Rep win, 0 unknown (flag says why)."""
    for kind, rx in _TITLE_RE:
        m = rx.match((title or "").strip())
        if not m:
            continue
        party = m.group(1).lower()
        out = {"office": None, "state": None, "district": None,
               "party_direction": PARTY_DIRECTION.get(party, 0), "flag": ""}
        if kind == "control":
            out.update(office=f"{m.group(2).lower()}_control", state="US")
        elif kind == "house":
            out.update(office="house", state=m.group(2),
                       district=0 if m.group(3) == "AL" else int(m.group(3)))
        else:
            out.update(office=m.group(3).lower(), state=STATES.get(m.group(2)))
            if out["state"] is None:
                out["flag"] = f"unknown state {m.group(2)!r}"
        if out["party_direction"] == 0:
            out["flag"] = out["flag"] or f"party {m.group(1)!r}: direction vs the national swing unknown"
        return out
    return {"office": None, "state": None, "district": None, "party_direction": 0,
            "flag": "title not recognized as an election outcome"}


def classify_markets(markets):
    """{exchange_id: classification row}. The title decides; the map's race / state /
    party / ticker columns, when present, are a cross-check that flags disagreements."""
    out = {}
    for m in markets:
        ex = str(m["exchange_id"])
        c = classify_title(m.get("title"))
        c.update(contract=ex, market_id=m.get("market_id"), title=m.get("title"))
        checks = []
        if m.get("race") and c["office"] and m["race"] != c["office"]:
            checks.append(f"race {m['race']} != {c['office']}")
        if m.get("state") and c["state"] and m["state"] != c["state"]:
            checks.append(f"state {m['state']} != {c['state']}")
        if m.get("district") and c["district"] is not None and int(m["district"]) != c["district"]:
            checks.append(f"district {m['district']} != {c['district']}")
        want = {1: "D", -1: "R"}.get(c["party_direction"])
        if want and m.get("party") in ("D", "R", "I") and m["party"] != want:
            checks.append(f"party {m['party']} != {want}")
        ticker_party = (m.get("ticker") or "").rsplit("-", 1)[-1]
        if want and ticker_party in ("D", "R") and ticker_party != want:
            checks.append(f"ticker {m['ticker']} != {want}")
        if checks:  # don't guess which source is right
            c["flag"] = "; ".join([c["flag"]] * bool(c["flag"]) + checks)
            c["party_direction"] = 0
        out[ex] = c
    return out


# ---------------------------------------------------------------------- inputs

def load_sigma_n(path=EDA_RESULTS_PATH, config=CONFIG):
    """sigma_N: day-weighted generic-ballot RMSE over the 0-60 day bins of eda_results.json."""
    try:
        with open(path, encoding="utf-8") as f:
            bins = json.load(f)["generic_ballot"]["error_bins"]
        rows = [b for b in bins if b["source"] == config["sigma_n_source"]
                and b["bin"] in config["sigma_n_bins"]]
        if len(rows) != len(config["sigma_n_bins"]):
            raise ValueError(f"bins found: {[b['bin'] for b in rows]}")
        return math.sqrt(sum(b["n_days"] * b["rmse"] ** 2 for b in rows)
                         / sum(b["n_days"] for b in rows))
    except Exception as e:
        log.warning("sigma_N from %s failed (%s); using %s", path, e, config["sigma_n_fallback"])
        return config["sigma_n_fallback"]


class Simulation:
    """House district simulation saved by EDA/price_districts.py.

    sim_winners.npz: r_wins_packed (packbits over sims), n_sims, districts, and beta_dem
    (dP(D)/dpoint toward D by +-bump_pp central difference, common random numbers).
    EDA/markets.csv maps (district, party) to the D / R exchange ids."""

    def __init__(self, npz_path=SIM_PATH, markets_path=SIM_MARKETS_PATH):
        import numpy as np
        self.path = Path(npz_path)
        self.mtime = self.path.stat().st_mtime
        with np.load(self.path) as z:
            n = int(z["n_sims"])
            d_wins = ~np.unpackbits(z["r_wins_packed"], axis=0, count=n).astype(bool)
            districts = [str(d) for d in z["districts"]]
            beta_dem = z["beta_dem"] if "beta_dem" in z.files else None
        col = {d: i for i, d in enumerate(districts)}
        self.contracts = {}  # exchange_id -> (column, +1 D YES / -1 R YES)
        with open(markets_path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["district"] in col and r["party"] in ("D", "R"):
                    self.contracts[str(r["exch_id"])] = (col[r["district"]], 1 if r["party"] == "D" else -1)
        w = d_wins.astype(np.float64)
        self.p_dem = w.mean(axis=0)
        self.cov_dem = w.T @ w / n - np.outer(self.p_dem, self.p_dem)   # C_ij = P(both) - p_i p_j
        self.beta_dem = None if beta_dem is None else np.asarray(beta_dem, dtype=float)
        self.n_sims = n

    @classmethod
    def load(cls, npz_path=SIM_PATH, markets_path=SIM_MARKETS_PATH):
        """The simulation, or None if the file is missing or unreadable."""
        try:
            return cls(npz_path, markets_path)
        except FileNotFoundError:
            return None
        except Exception as e:
            log.warning("could not load simulation %s: %s", npz_path, e)
            return None

    def covers(self, ex):
        return str(ex) in self.contracts

    def beta(self, ex):
        """beta of a covered contract, or None (not covered / file without beta_dem)."""
        c = self.contracts.get(str(ex))
        if c is None or self.beta_dem is None:
            return None
        return c[1] * float(self.beta_dem[c[0]])

    def prob(self, ex):
        col, s = self.contracts[str(ex)]
        return self.p_dem[col] if s == 1 else 1 - self.p_dem[col]

    def cov(self, i, j):
        """Covariance of the YES payoffs of two covered contracts (R YES = 1 - D YES)."""
        (a, sa), (b, sb) = self.contracts[str(i)], self.contracts[str(j)]
        return sa * sb * float(self.cov_dem[a, b])


# ---------------------------------------------------------------------- betas

def implied_beta(p, office, direction, config=CONFIG):
    """sign * lam * phi(Phi^-1(p)) / sigma for the office, p clipped."""
    o = config["offices"][office]
    lo = config["clip"]
    z = _N.inv_cdf(min(max(p, lo), 1 - lo))
    return direction * o["lam"] * _N.pdf(z) / o["sigma"]


def beta_for(c, p, sim=None, config=CONFIG):
    """(beta, method) for one classification row and its fv_prob (None if unknown)."""
    ex = c["contract"]
    if c["party_direction"] == 0 or c["office"] not in config["offices"]:
        return 0.0, "zero"
    if sim is not None:
        b = sim.beta(ex)
        if b is not None:
            return b, "simulation"
    if p is None:
        return implied_beta(0.5, c["office"], c["party_direction"], config), "market_implied_no_price"
    return implied_beta(p, c["office"], c["party_direction"], config), "market_implied"


def beta_details(markets, prices, sim=None, config=CONFIG):
    """{exchange_id: (beta, method)}; markets = raw markets or classify_markets() output."""
    classes = markets if isinstance(markets, dict) else classify_markets(markets)
    out = {}
    for ex, c in classes.items():
        out[ex] = beta_for(c, prices.get(ex), sim, config)
        if out[ex][1] == "zero":
            log.info("beta = 0 for %s (%s): %s", ex, c.get("title"), c["flag"] or "not an election outcome")
    return out


def compute_betas(markets, prices, sim=None, config=CONFIG):
    """{exchange_id: beta} (see beta_details for the method of each)."""
    return {ex: b for ex, (b, _) in beta_details(markets, prices, sim, config).items()}


# ---------------------------------------------------------------------- exposure

def _beta_of(betas, ex):
    if hasattr(betas, "beta"):
        return betas.beta(ex)
    b = betas.get(str(ex))
    if b is None:
        log.warning("no beta for %s; counted as 0", ex)
        return 0.0
    return b


def national_exposure(inventory, betas, include_resting=True):
    """E = sum q_j beta_j. inventory: InventoryManager or {exchange_id: q}. betas: dict or
    FactorModel. With include_resting, resting orders that push |E| up are counted as filled
    (worst case, like max_exposure): the side of them that ends further from 0 wins."""
    if hasattr(inventory, "net_positions"):
        positions, orders = inventory.net_positions(), inventory.orders()
    else:
        positions, orders = inventory, []
    e = sum(q * _beta_of(betas, ex) for ex, q in positions.items() if q)
    if not include_resting:
        return e
    up = sum(c for c in (o.delta * _beta_of(betas, o.exchange_id) for o in orders) if c > 0)
    down = sum(c for c in (o.delta * _beta_of(betas, o.exchange_id) for o in orders) if c < 0)
    return e + up if abs(e + up) >= abs(e + down) else e + down


# ---------------------------------------------------------------------- reservation price

class Reservation(NamedTuple):
    r: float                       # reservation price (YES)
    p: float                       # fv_prob used
    shared_penalty: float          # gamma * (cross-contract term)
    idiosyncratic_penalty: float   # gamma * (own variance term)
    method: str                    # "simulation" | "factor"
    bid: float
    ask: float
    gamma: float


def factor_penalties(p, beta, q, e, sigma_n, gamma, v_floor=CONFIG["v_floor"], same_race=()):
    """(shared, idiosyncratic) = gamma * (beta * E * sigma_N^2 + race term, q * v).

    same_race: (q_j, p_j, beta_j) of the other contracts of the same race (Dem / Rep of one
    district). They can't both resolve YES, so C_ij = -p_i p_j exactly, not beta_i beta_j
    sigma_N^2: the race term swaps one for the other. Without it, holding Dem YES in a
    district would barely move the Rep YES reservation price of that district."""
    v = max(p * (1 - p) - beta ** 2 * sigma_n ** 2, v_floor)
    race = sum(q_j * (-p * p_j - beta * b_j * sigma_n ** 2) for q_j, p_j, b_j in same_race)
    return gamma * (beta * e * sigma_n ** 2 + race), gamma * q * v


def simulation_penalties(ex, positions, sim, gamma):
    """(shared, idiosyncratic) = gamma * (sum_{j != i} C_ij q_j, C_ii q_i), C from the simulation."""
    ex = str(ex)
    shared = sum(sim.cov(ex, j) * q for j, q in positions.items() if j != ex and q)
    return gamma * shared, gamma * sim.cov(ex, ex) * positions.get(ex, 0.0)


def quotes(r, spread, clip=CONFIG["clip"]):
    lo, hi = clip, 1 - clip
    return min(max(r - spread / 2, lo), hi), min(max(r + spread / 2, lo), hi)


def derive_gamma(typical_spread, max_position, variance=0.25, target=CONFIG["gamma_target"]):
    """gamma such that max_position shares of one toss-up (C_ii = p(1-p) = 0.25) and nothing
    else move r by target * typical_spread: gamma * max_position * variance = target * spread.
    Lopsided markets (smaller variance) then move less, which is the point of using C."""
    if not max_position or max_position == math.inf:
        return None
    return target * typical_spread / (max_position * variance)


def measure_typical_spread(books=None):
    """Median YES bid-ask spread over the Kalshi + Polymarket books of every mapped market.
    TODO: switch to the Super Market books once the tournament is open and they have depth."""
    from order_books import OrderBooks, load_map
    books = books or OrderBooks()
    got = books.many([r["sm_exchange_id"] for r in load_map()])
    spreads = [b.ask - b.bid for venue_books in got.values() for b in venue_books]
    return median(spreads) if spreads else None


# ---------------------------------------------------------------------- model + cache

class FactorModel:
    """Betas (cached, refreshed on fv moves), sigma_N, the simulation and gamma."""

    def __init__(self, markets, sim=None, sigma_n=None, config=None, sim_path=None):
        self.config = dict(CONFIG, **(config or {}))
        self.classes = markets if isinstance(markets, dict) else classify_markets(markets)
        self.sim = sim
        self.sim_path = Path(sim_path) if sim_path else (sim.path if sim else None)
        self.sigma_n = sigma_n if sigma_n is not None else load_sigma_n(config=self.config)
        self.gamma = self.config["gamma"]
        self.typical_spread = self.config["typical_spread"]
        self.prices = {}          # exchange_id -> latest fv_prob
        self._cache = {}          # exchange_id -> (beta, method, p used, time)
        self._last_full = 0.0
        self._unknown_logged = set()
        for ex, c in self.classes.items():
            if c["flag"]:
                log.warning("market %s (%s) flagged: %s", ex, c.get("title"), c["flag"])

    @classmethod
    def from_files(cls, map_path=MAP_PATH, sim_path=SIM_PATH, config=None):
        return cls(load_markets(map_path), Simulation.load(sim_path), config=config,
                   sim_path=sim_path)

    # ---- betas

    def update_prices(self, prices, now=None):
        """New fv_probs ({exchange_id: p or None}). Recomputes a beta when its p moved more
        than refresh_move, and every beta every refresh_seconds."""
        now = time.time() if now is None else now
        for ex, p in prices.items():
            if p is not None:
                self.prices[str(ex)] = p
        if now - self._last_full >= self.config["refresh_seconds"]:
            self._reload_sim_if_changed()
            self.recompute(now)
            return
        for ex, p in prices.items():
            ex = str(ex)
            cached = self._cache.get(ex)
            if p is not None and (cached is None or cached[2] is None
                                  or abs(p - cached[2]) > self.config["refresh_move"]):
                self._compute(ex, now)

    def recompute(self, now=None):
        now = time.time() if now is None else now
        for ex in self.classes:
            self._compute(ex, now)
        self._last_full = now

    def _compute(self, ex, now):
        c = self.classes.get(ex)
        if c is None:
            return None
        p = self.prices.get(ex)
        b, method = beta_for(c, p, self.sim, self.config)
        self._cache[ex] = (b, method, p, now)
        return self._cache[ex]

    def beta(self, ex):
        """Cached beta; computed on the spot (market-implied) if missing. Never raises:
        an unknown contract gets 0 and one warning."""
        ex = str(ex)
        try:
            cached = self._cache.get(ex) or self._compute(ex, time.time())
        except Exception as e:  # a bad input must not block trading
            log.warning("beta for %s failed (%s); using 0", ex, e)
            return 0.0
        if cached is None:
            if ex not in self._unknown_logged:
                self._unknown_logged.add(ex)
                log.warning("contract %s not in the market classification; beta = 0", ex)
            return 0.0
        return cached[0]

    def method(self, ex):
        cached = self._cache.get(str(ex))
        return cached[1] if cached else None

    def betas(self):
        return {ex: self.beta(ex) for ex in self.classes}

    def prob(self, ex):
        return self.prices.get(str(ex))

    def race_of(self, ex):
        """(office, state, district) of an election contract, None if unclassified."""
        c = self.classes.get(str(ex))
        if c is None or c["office"] is None:
            return None
        return c["office"], c["state"], c["district"]

    def same_race(self, ex, positions):
        """(q_j, p_j, beta_j) of the held contracts in the same race as ex. A missing p_j
        is taken as 1 - p_ex (two-party race)."""
        race = self.race_of(ex)
        if race is None:
            return []
        p_ex = self.prob(ex)
        out = []
        for j, q in positions.items():
            if j != str(ex) and q and self.race_of(j) == race:
                p_j = self.prob(j)
                if p_j is None and p_ex is not None:
                    p_j = 1 - p_ex
                out.append((q, p_j if p_j is not None else 0.5, self.beta(j)))
        return out

    def _reload_sim_if_changed(self):
        if self.sim_path is None or not self.sim_path.exists():
            return
        mtime = self.sim_path.stat().st_mtime
        if self.sim is None or mtime != self.sim.mtime:
            sim = Simulation.load(self.sim_path)
            if sim is not None:
                log.info("simulation %s (re)loaded", self.sim_path)
                self.sim = sim

    async def run(self, fv, interval=None):
        """Fetch fair values (fair_value.FairValue) every poll_seconds and update betas."""
        interval = interval or self.config["poll_seconds"]
        ids = list(self.classes)
        while True:
            try:
                self.update_prices(await asyncio.to_thread(fv.many, ids))
            except Exception as e:
                log.warning("fair value refresh failed: %s", e)
            await asyncio.sleep(interval)

    # ---- gamma / spread

    def calibrate_gamma(self, max_position, typical_spread=None):
        """Set gamma from derive_gamma (typical_spread: measured value; None = config)."""
        if typical_spread is not None:
            self.typical_spread = typical_spread
        self.gamma = derive_gamma(self.typical_spread, max_position,
                                  target=self.config["gamma_target"])
        log.info("gamma = %s (= %s * spread %s / (max_position %s * 0.25))", self.gamma,
                 self.config["gamma_target"], self.typical_spread, max_position)
        return self.gamma

    def gamma_for(self, max_position):
        """The configured / calibrated gamma, else derived from this cap (0 if no cap)."""
        if self.gamma is not None:
            return self.gamma
        g = derive_gamma(self.typical_spread, max_position, target=self.config["gamma_target"])
        return 0.0 if g is None else g

    def summary(self):
        """Counts by (office, method)."""
        counts = {}
        for ex, c in self.classes.items():
            self.beta(ex)
            key = (c["office"] or "unclassified", self.method(ex))
            counts[key] = counts.get(key, 0) + 1
        return counts

    def write_classification(self, path=CLASSIFICATION_PATH):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["contract", "market_id", "office", "state", "district", "party_direction",
                        "beta", "beta_method", "flag", "title"])
            for ex, c in sorted(self.classes.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0):
                w.writerow([ex, c.get("market_id"), c["office"] or "", c["state"] or "",
                            "" if c["district"] is None else c["district"], c["party_direction"],
                            f"{self.beta(ex):.5f}", self.method(ex), c["flag"], c.get("title")])
        return path


# ---------------------------------------------------------------------- CLI

def main(argv=None):
    import sys
    argv = sys.argv[1:] if argv is None else argv
    max_position = float(argv[0]) if argv else 300.0
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    from fair_value import FairValue

    model = FactorModel.from_files()
    print(f"sigma_N = {model.sigma_n:.3f} (generic-ballot RMSE 0-60 days, {model.config['sigma_n_source']})")
    print(f"simulation: {'%d sims, %d contracts' % (model.sim.n_sims, len(model.sim.contracts)) if model.sim else 'none'}")
    fv = FairValue()
    model.update_prices(fv.many(list(model.classes)))  # first call recomputes every beta
    path = model.write_classification()
    print(f"classification -> {path}")

    print("\ncounts by office and beta method:")
    for (office, method), n in sorted(model.summary().items()):
        print(f"  {office:<15} {method:<24} {n:>4}")
    flagged = {ex: c for ex, c in model.classes.items() if c["flag"]}
    print(f"\nflagged / unclassified ({len(flagged)}):")
    for ex, c in flagged.items():
        print(f"  {ex:>5}  {c['title']}  -> {c['flag']}")

    top = sorted(model.classes, key=lambda ex: -abs(model.beta(ex)))[:5]
    print("\nlargest |beta|:")
    for ex in top:
        p = model.prob(ex)
        print(f"  {ex:>5}  beta {model.beta(ex):+.4f}  {model.method(ex):<16} "
              f"fv {'-' if p is None else f'{p:.3f}'}  {model.classes[ex]['title']}")

    spread = measure_typical_spread(fv.books)
    g = model.calibrate_gamma(max_position, spread)
    print(f"\ntypical spread (median Kalshi+Polymarket YES spread) = {spread}")
    print(f"gamma = {model.config['gamma_target']} * {spread} / ({max_position:g} * 0.25) = {g:.3e}")
    return model


if __name__ == "__main__":
    main()
