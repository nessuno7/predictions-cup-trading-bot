"""National-factor exposure (TICKET-029) and reservation price (TICKET-007). No network."""
import math

import numpy as np
import pytest

import factor_exposure as fe
from executor import OrderRequest
from factor_exposure import (FactorModel, Simulation, classify_markets, classify_title,
                             compute_betas, national_exposure)
from inventory import InventoryManager

pytestmark = pytest.mark.offline


class FakeSM:
    def get_positions(self, slug=None):
        return {"positions": []}

    def get_open_orders(self, **kw):
        return []


MARKETS = [
    {"exchange_id": "1", "title": "Will the Democratic Party win the PA-07 House race?"},
    {"exchange_id": "2", "title": "Will the Republican Party win the PA-07 House race?"},
    {"exchange_id": "3", "title": "Will the Democratic Party win the AZ-06 House race?"},
    {"exchange_id": "4", "title": "Will the Republican Party win the AZ-06 House race?"},
    {"exchange_id": "5", "title": "Will the Democratic Party win the North Carolina Senate?"},
    {"exchange_id": "6", "title": "Will the Republican Party win the U.S. House?"},
    {"exchange_id": "7", "title": "Will the Independent Party win the Nebraska Senate?"},
    {"exchange_id": "8", "title": "Will it rain on election day?"},
]
TOSS_UP_BETA = math.exp(-0.0) / math.sqrt(2 * math.pi) / 8.5   # phi(0) / sigma_house


def model(prices=None, sim=None):
    m = FactorModel(MARKETS, sim=sim, sigma_n=3.5)
    m.update_prices(prices if prices is not None else
                    {"1": 0.5, "2": 0.5, "3": 0.5, "4": 0.5, "5": 0.4, "6": 0.6})
    return m


def manager(m, positions=None, **kw):
    inv = InventoryManager(FakeSM(), state_path=None, **kw)
    inv._pos = {ex: {"yes": q, "no": 0.0} if q >= 0 else {"yes": 0.0, "no": -q}
                for ex, q in (positions or {}).items()}
    inv.attach_factor(m)
    return inv


def test_classification():
    c = classify_markets(MARKETS)
    assert (c["1"]["office"], c["1"]["state"], c["1"]["district"], c["1"]["party_direction"]) \
        == ("house", "PA", 7, 1)
    assert (c["5"]["office"], c["5"]["state"], c["5"]["party_direction"]) == ("senate", "NC", 1)
    assert (c["6"]["office"], c["6"]["party_direction"]) == ("house_control", -1)
    assert c["7"]["party_direction"] == 0 and "Independent" in c["7"]["flag"]
    assert c["8"]["office"] is None and c["8"]["flag"]
    assert classify_title("Will the Republican Party win the AK-AL House race?")["district"] == 0
    # a map that disagrees with the title is flagged, not guessed
    bad = classify_markets([dict(MARKETS[0], party="R")])["1"]
    assert bad["party_direction"] == 0 and "party R != D" in bad["flag"]


def test_1_toss_up_beta_and_exposure():
    m = model()
    assert m.beta("1") == pytest.approx(0.047, abs=5e-4)
    assert m.beta("1") == pytest.approx(TOSS_UP_BETA)
    assert m.method("1") == "market_implied"
    inv = manager(m, {"1": 100})
    assert inv.national_exposure() == pytest.approx(4.7, abs=0.05)
    assert national_exposure({"1": 100}, m.betas()) == pytest.approx(inv.national_exposure())


def test_2_dem_and_rep_in_two_toss_ups_net_out():
    inv = manager(model(), {"1": 100, "4": 100})
    assert inv.national_exposure() == pytest.approx(0, abs=1e-9)


def test_3_same_district_d_and_r_net_in_class_and_e():
    m = model({"1": 0.6, "2": 0.4})
    inv = manager(m, {"1": 100, "2": 100}, default_limit=500)
    inv.assign_class("PA-07", {"1": +1, "2": -1})
    assert inv.class_inventory("PA-07") == 0
    assert inv.national_exposure() == pytest.approx(0, abs=1e-9)


def test_4_national_cap_shrinks_and_binds():
    inv = manager(model(), {"1": 100}, default_limit=1000)
    inv.set_limit("NATIONAL", 10)
    c = inv.max_exposure(OrderRequest.place("b", "3", "yes", "buy", 200, 0.5))
    e, b = 100 * TOSS_UP_BETA, TOSS_UP_BETA
    assert c["binding"] == "national" and not c["allowed"]
    assert c["max_quantity"] == pytest.approx((10 - e) / b, rel=1e-6)
    assert c["national"]["exposure"] == pytest.approx(e)
    # buying Rep reduces E: allowed, up to the far side of the cap (-10)
    c = inv.max_exposure(OrderRequest.place("b", "4", "yes", "buy", 200, 0.5))
    assert c["allowed"] and c["max_quantity"] == pytest.approx((10 + e) / b, rel=1e-6)
    # a resting Dem buy counts as filled (worst case) ...
    inv._orders["r1"] = fe_record("r1", "3", "yes", "buy", 50)
    c2 = inv.max_exposure(OrderRequest.place("b", "3", "yes", "buy", 200, 0.5))
    assert c2["max_quantity"] == pytest.approx((10 - e - 50 * b) / b, rel=1e-6)
    assert national_exposure(inv, inv.factor) == pytest.approx(e + 50 * b)
    # ... and multi-leg legs sum their E deltas: a Dem + Rep toss-up pair is E-neutral
    pair = OrderRequest.multi_leg("b", [
        {"exchange_id": "3", "side": "yes", "action": "buy", "quantity": 500, "price": 0.5},
        {"exchange_id": "4", "side": "yes", "action": "buy", "quantity": 500, "price": 0.5}])
    assert inv.max_exposure(pair)["allowed"]


def fe_record(oid, ex, side, action, q):
    from inventory import OrderRecord
    return OrderRecord(oid, ex, side, action, float(q))


def test_class_caps_still_bind_before_national():
    inv = manager(model(), {"1": 100}, default_limit=150)
    inv.set_limit("NATIONAL", 1000)
    c = inv.max_exposure(OrderRequest.place("b", "1", "yes", "buy", 200, 0.5))
    assert c["binding"] == "class" and c["max_quantity"] == 50


def test_5_reservation_shifts_with_e():
    m = model()
    m.calibrate_gamma(300, 0.01)
    inv = manager(m, {"1": 300})
    assert inv.national_exposure() > 0
    dem, rep = inv.reservation_price("3"), inv.reservation_price("4")
    assert dem.method == rep.method == "factor"
    assert dem.r < dem.p and rep.r > rep.p
    assert dem.idiosyncratic_penalty == 0 and dem.shared_penalty > 0
    held = inv.reservation_price("1")
    # gamma calibration: max position in one toss-up moves r by about half a spread
    assert held.p - held.r == pytest.approx(0.005, rel=1e-6)
    assert held.bid == pytest.approx(held.r - 0.01) and held.ask == pytest.approx(held.r + 0.01)


def write_sim(tmp_path, mus, sigma_n=3.5, sigma_d=7.0, n=100_000, seed=1, h=0.5):
    """Synthetic sim in the EDA/price_districts.py format (margin = R - D)."""
    rng = np.random.default_rng(seed)
    nat = rng.normal(0, sigma_n, n)
    eps = rng.normal(0, sigma_d, (n, len(mus)))
    mus = np.asarray(mus, float)
    r_win = lambda shift: (mus[None, :] - shift + nat[:, None] + eps) > 0
    beta = ((1 - r_win(h).mean(0)) - (1 - r_win(-h).mean(0))) / (2 * h)
    districts = [f"XX-{i:02d}" for i in range(len(mus))]
    np.savez_compressed(tmp_path / "sim.npz", r_wins_packed=np.packbits(r_win(0.0), axis=0),
                        n_sims=n, districts=np.array(districts, dtype="U5"),
                        national_env=nat.astype(np.float32), beta_dem=beta)
    rows = ["district,party,market_id,exch_id"]
    markets = []
    for i, d in enumerate(districts):
        for party, ex in (("D", 100 + 2 * i), ("R", 101 + 2 * i)):
            rows.append(f"{d},{party},{ex},{ex}")
            name = "Democratic" if party == "D" else "Republican"
            markets.append({"exchange_id": str(ex), "title": f"Will the {name} Party win the {d} House race?"})
    (tmp_path / "markets.csv").write_text("\n".join(rows) + "\n")
    return Simulation(tmp_path / "sim.npz", tmp_path / "markets.csv"), markets


def compare_methods(sim, markets, sigma_n, positions):
    """(simulation, factor) Reservation of every covered contract, same p, gamma, inventory."""
    m = FactorModel(markets, sim=sim, sigma_n=sigma_n, config={"gamma": 1e-4})
    m.update_prices({ex: float(sim.prob(ex)) for ex in sim.contracts})
    assert all(m.method(ex) == "simulation" for ex in sim.contracts)
    with_sim = manager(m, positions)
    no_sim = FactorModel(markets, sim=None, sigma_n=sigma_n, config={"gamma": 1e-4})
    no_sim.prices, no_sim._cache, no_sim._last_full = m.prices, m._cache, m._last_full  # same betas
    with_factor = manager(no_sim, positions)
    return [(with_sim.reservation_price(ex), with_factor.reservation_price(ex)) for ex in sim.contracts]


def test_6_factor_matches_simulation_covariance(tmp_path):
    sim, markets = write_sim(tmp_path, [-6, -2, 0, 1, 4, 9])
    # betas by finite difference are close to the analytic phi(z)/sd for a normal model
    sd = math.hypot(3.5, 7.0)
    assert sim.beta("104") == pytest.approx(fe._N.pdf(0) / sd, rel=0.05)
    positions = {"100": 200, "103": -150, "104": 300, "109": 100}
    pairs = compare_methods(sim, markets, 3.5, positions)
    for s, f in pairs:
        assert s.method == "simulation" and f.method == "factor"
        tol = 0.15 * abs(s.p - s.r) + 2e-4
        assert f.r == pytest.approx(s.r, abs=tol)


@pytest.mark.skipif(not fe.SIM_PATH.exists(), reason="EDA/sim_winners.npz not generated")
def test_6b_real_simulation_file():
    sim = Simulation.load()
    if sim is None or sim.beta_dem is None:
        pytest.skip("simulation without beta_dem: rerun EDA/price_districts.py")
    markets = fe.load_markets()
    states = {ex: c["state"] for ex, c in classify_markets(markets).items()}
    # competitive districts, at most one per state: with shared state errors in the
    # simulation, same-state districts correlate beyond the national factor, which the
    # one-factor approximation does not model (the simulation covariance does)
    positions, held = {}, set()
    for i, ex in enumerate(sorted(sim.contracts, key=int)):
        if 0.2 < sim.prob(ex) < 0.8 and states[ex] not in held and i % 2 == 0:
            positions[ex] = 200.0 * (1 if len(positions) % 3 else -1)
            held.add(states[ex])
    assert positions
    sigma_n = fe.load_sigma_n()
    held_race = {(states[ex], sim.contracts[ex][0]) for ex in positions}
    worst, compared = 0.0, 0
    for ex, (s, f) in zip(sim.contracts, compare_methods(sim, markets, sigma_n, positions)):
        if states[ex] in held and (states[ex], sim.contracts[ex][0]) not in held_race:
            continue  # another district of a held state: state correlation, see above
        compared += 1
        tol = 0.25 * abs(s.p - s.r) + 5e-4
        worst = max(worst, abs(f.r - s.r) - tol)
    assert compared > len(positions) and worst <= 0


def test_7_missing_betas_fall_back_without_raising():
    m = FactorModel(MARKETS, sigma_n=3.5)   # no prices, nothing cached
    assert m.beta("1") == pytest.approx(TOSS_UP_BETA) and m.method("1") == "market_implied_no_price"
    m._cache.clear()
    m.prices["3"] = 0.8
    assert m.beta("3") == pytest.approx(fe.implied_beta(0.8, "house", 1)) and m.method("3") == "market_implied"
    assert m.beta("999") == 0.0          # not classified: 0, no exception
    assert m.beta("7") == 0.0 and m.method("7") == "zero"
    assert national_exposure({"1": 10, "999": 5}, {"1": 0.05}) == pytest.approx(0.5)
    # a simulation without the contract or without beta_dem also falls back
    inv = manager(m, {"1": 100}, default_limit=1000)
    inv.set_limit("NATIONAL", 5)
    m._cache.clear()
    assert inv.max_exposure(OrderRequest.place("b", "3", "yes", "buy", 10, 0.5))["binding"] == "national"


def test_beta_refresh_on_move_and_time():
    m = model()
    t = m._last_full
    b = m.beta("3")
    m.update_prices({"3": 0.51}, now=t + 1)          # small move: cached beta kept
    assert m.beta("3") == b
    m.update_prices({"3": 0.60}, now=t + 2)          # > 0.02: recomputed
    assert m.beta("3") == pytest.approx(fe.implied_beta(0.60, "house", 1))
    m.prices["5"] = 0.9
    m.update_prices({}, now=t + 61)                  # 60 s: everything recomputed
    assert m.beta("5") == pytest.approx(fe.implied_beta(0.9, "senate", 1))


def test_compute_betas_and_e_with_resting():
    betas = compute_betas(MARKETS, {"1": 0.5, "6": 0.5})
    assert betas["1"] == pytest.approx(TOSS_UP_BETA)
    assert betas["6"] == pytest.approx(-fe._N.pdf(0) / 4.0)
    assert betas["7"] == betas["8"] == 0.0
