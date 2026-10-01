"""Final bot configuration: blend, capital, trading rule, election night, kill switch."""
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import capital as cap_mod
import fair_value as fvm
import trading_bot as tb
from capital import CapitalManager, Candidate, Resting, edge_per_capital, order_capital
from config import CONFIG
from executor import ExecutionReport, OrderRequest
from factor_exposure import FactorModel
from fair_value import Estimate, MarketFV, blend
from inventory import InventoryManager, PENDING
from supermarket_client import position_cost

BEFORE = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
NIGHT = datetime(2026, 11, 3, 23, 30, tzinfo=timezone.utc).timestamp()   # 18:30 ET
CLOSED = datetime(2026, 11, 4, 17, 1, tzinfo=timezone.utc).timestamp()   # 12:01 ET

MARKETS = [
    {"exchange_id": "1", "title": "Will the Democratic Party win the PA-07 House race?"},
    {"exchange_id": "2", "title": "Will the Republican Party win the PA-07 House race?"},
    {"exchange_id": "3", "title": "Will the Democratic Party win the AZ-06 House race?"},
    {"exchange_id": "6", "title": "Will the Republican Party win the U.S. House?"},
    {"exchange_id": "968", "title": "Will the Democratic Party win the Nebraska Senate?"},
]


class FakeSM:
    def __init__(self):
        self.cancelled_everything = 0

    def get_positions(self, slug=None):
        return {"positions": []}

    def get_open_orders(self, **kw):
        return []

    def get_available_balance(self):
        return 100000.0

    def get_best_bid_ask(self, e):
        return None, None

    def cancel_everything(self):
        self.cancelled_everything += 1
        return {"cancelled": 0}


class FakeExecutor:
    def __init__(self):
        self.sm = FakeSM()
        self.sent = []

    def register(self, bot_id):
        return SimpleNamespace(empty=lambda: True)

    def submit_nowait(self, r):
        self.sent.append(r)


def mfv(fv, sigma=0.01, disagreement=False, stale=False, jump=False):
    return MarketFV(fv, fv, None, 0.0, disagreement, sigma, 0.02, stale, jump)


def setup(cash=100000.0, positions=None, clock=lambda: BEFORE):
    inv = InventoryManager(FakeSM(), state_path=None)
    for ex, (side, q, cost) in (positions or {}).items():
        inv._pos[ex] = {"yes": q if side == "yes" else 0.0, "no": q if side == "no" else 0.0}
        inv._cost[ex] = {"yes": cost if side == "yes" else 0.0, "no": cost if side == "no" else 0.0}
    cap = CapitalManager(inv, FakeSM(), clock=clock)
    cap.set_cash(cash)
    return inv, cap


# ---------------------------------------------------------------------- config

def test_config_values_and_implied_sizes():
    assert CONFIG["gamma"] == 2.5e-5 and CONFIG["national_limit"] == 4000
    sizes = {(e, p): round(n) for e, p, n in tb.implied_target_sizes(CONFIG["gamma"])}
    assert sizes[(0.05, 0.5)] == 8000
    assert sizes[(0.02, 0.5)] == 3200 and sizes[(0.10, 0.5)] == 16000
    assert sizes[(0.02, 0.2)] == 5000 and sizes[(0.05, 0.2)] == 12500 and sizes[(0.10, 0.2)] == 25000
    import factor_exposure
    assert factor_exposure.CONFIG is CONFIG


def test_968_and_no_price_markets_have_zero_beta():
    m = FactorModel(MARKETS, sigma_n=3.5)
    m.update_prices({"968": 0.3, "1": 0.5})
    assert m.beta("968") == 0.0 and m.method("968") == "zero"
    assert m.beta("3") == 0.0 and m.method("3") == "no_price"
    assert m.beta("1") > 0


# ---------------------------------------------------------------------- blend

def test_blend_default_weight():
    fv, w, dis = blend(0.60, 0.70)
    expect = fvm.sigmoid(0.9 * fvm.logit(0.60) + 0.1 * fvm.logit(0.70))
    assert (w, dis) == (0.10, False) and fv == pytest.approx(expect)


def test_blend_wide_or_stale_uses_quarter_weight():
    assert blend(0.60, 0.70, spread=0.11)[1] == 0.25
    assert blend(0.60, 0.70, spread=0.10)[1] == 0.10
    assert blend(0.60, 0.70, stale=True)[1] == 0.25


def test_blend_without_model_is_external_and_disagreement_falls_back():
    assert blend(0.6, None) == (0.6, 0.0, False)
    assert blend(None, 0.6) == (None, 0.0, False)          # no external quote: no fv
    fv, w, dis = blend(0.40, 0.65)                          # |diff| 0.25 > 0.20
    assert (fv, w, dis) == (0.40, 0.0, True)


def test_blend_clips_probabilities():
    fv, _, _ = blend(0.999, 0.995)
    assert fv == pytest.approx(0.99)


def test_model_probs_direction_mapping(tmp_path):
    p = tmp_path / "fv.csv"
    p.write_text("district,d_exch_id,r_exch_id,p_dem_slope1,p_dem\n"
                 "AZ-01,886,887,0.8,0.7\nAL-02,1007,1008,,\n", encoding="utf-8")
    probs = fvm.load_model_probs(p)
    assert probs == {"886": 0.8, "887": pytest.approx(0.2)}
    assert fvm.load_model_probs(p, "p_dem")["887"] == pytest.approx(0.3)


def test_real_model_file_has_the_66_district_markets():
    probs = fvm.load_model_probs()
    assert len(probs) == 66
    assert probs["886"] + probs["887"] == pytest.approx(1)


def test_market_fv_sigma_spread_and_flags():
    P = 0.04
    est = Estimate(fvm.sigmoid(0.2), 0.2, None, {
        "P": P, "jump": True, "stale": False,
        "venues": {"kalshi": {"bid": 0.50, "ask": 0.56}, "polymarket": {"bid": 0.52, "ask": 0.60},
                   "x": {"dropped": "stale"}}})
    m = fvm.market_fv(est, None)
    assert m.spread == pytest.approx(0.04) and m.jump and not m.disagreement
    assert m.fv_sigma == pytest.approx((fvm.sigmoid(0.4) - fvm.sigmoid(0.0)) / 2)
    m2 = fvm.market_fv(Estimate(0.5, 0.0, None, {"P": P, "stale": True, "venues": {}}), 0.55)
    assert m2.w == 0.25 and m2.stale


# ---------------------------------------------------------------------- capital

def test_order_capital_is_yes_denominated():
    assert order_capital("yes", "buy", 100, 0.3) == pytest.approx(30)
    assert order_capital("no", "buy", 100, 0.3) == pytest.approx(70)
    assert order_capital("yes", "sell", 100, 0.3, held=100) == 0
    assert order_capital("yes", "sell", 100, 0.3, held=40) == pytest.approx(60 * 0.7)
    assert order_capital("yes", "buy", 10, None) == 10          # market order: worst case


def test_phase_limits():
    inv, cap = setup(clock=lambda: BEFORE)
    assert cap.phase() == "before" and cap.phase_limit() == 80000   # TICKET-035 schedule
    assert cap.phase(NIGHT) == "night" and cap.phase_limit(NIGHT) == 95000
    assert cap.phase(CLOSED) == "closed" and cap.phase_limit(CLOSED) == 0
    # the switch is 18:00 ET = 23:00 UTC (EST, DST ended 2026-11-01)
    switch = datetime(2026, 11, 3, 23, 0, tzinfo=timezone.utc).timestamp()
    assert cap.phase(switch - 1) == "ramp" and cap.phase(switch) == "night"


def test_capital_check_shrinks_to_phase_limit():
    inv, cap = setup(positions={"1": ("yes", 100000, 79000.0)})
    c = cap.check(OrderRequest.place("b", "3", "yes", "buy", 5000, 0.5))
    assert c["binding"] == "phase" and c["max_quantity"] == 2000 and not c["allowed"]
    c = cap.check(OrderRequest.place("b", "3", "yes", "buy", 5000, 0.5), NIGHT)
    assert c["allowed"] and c["max_quantity"] == 5000


def test_capital_check_keeps_5000_free_cash():
    inv, cap = setup(cash=6000.0)
    c = cap.check(OrderRequest.place("b", "3", "yes", "buy", 5000, 0.5))
    assert c["binding"] == "cash_floor" and c["max_quantity"] == 2000
    # resting collateral comes out of free cash
    inv._orders["o1"] = tb_order("o1", "3", "yes", "buy", 1000, 0.5)
    assert cap.free_cash() == 5500
    assert cap.check(OrderRequest.place("b", "3", "yes", "buy", 5000, 0.5))["max_quantity"] == 1000


def test_capital_check_closed_no_cash_and_covered_sell():
    inv, cap = setup(clock=lambda: CLOSED)
    assert cap.check(OrderRequest.place("b", "3", "yes", "buy", 10, 0.5))["binding"] == "closed"
    inv, cap = setup(positions={"3": ("yes", 50, 20.0)})
    cap.cash = None
    assert cap.check(OrderRequest.place("b", "3", "yes", "buy", 10, 0.5))["binding"] == "no_cash"
    assert cap.check(OrderRequest.place("b", "3", "yes", "sell", 50, 0.5))["allowed"]


def test_edge_per_capital_formulas():
    assert edge_per_capital(0.55, 0.50, "yes") == pytest.approx(0.10)
    assert edge_per_capital(0.45, 0.50, "no") == pytest.approx(0.10)   # NO costs 0.5, worth 0.55
    assert edge_per_capital(0.55, 0.50, "no") < 0
    # same 0.05 edge, cheaper contract -> more edge per SUSQie
    assert edge_per_capital(0.15, 0.10, "yes") > edge_per_capital(0.55, 0.50, "yes")


def test_plan_ranks_by_edge_and_cancels_worst_resting():
    inv, cap = setup(cash=8000.0)         # spendable 3000 < headroom 60000: cash binds
    assert cap.cash_bound()
    cands = [Candidate("lo", 0.05, 2000), Candidate("hi", 0.30, 2500), Candidate("mid", 0.20, 1000)]
    resting = [Resting("r_bad", 0.01, 600), Resting("r_ok", 0.25, 5000)]
    funded, cancel = cap.plan(cands, resting)
    assert funded == ["hi"]               # 2500 of 3000; mid (1000) does not fit
    assert cancel == ["r_bad"]            # frees 600 for mid; r_ok has more edge than lo
    inv, cap = setup(cash=100000.0)       # cash doesn't bind: everything funded, no cancel
    assert cap.plan(cands, resting) == (["lo", "hi", "mid"], [])


# ---------------------------------------------------------------------- class capital cap

def tb_order(oid, ex, side, action, qty, price):
    from inventory import OrderRecord
    return OrderRecord(oid, ex, side, action, qty, price, "mm")


def test_capital_class_cap_in_max_exposure():
    inv, _ = setup(positions={"1": ("yes", 10000, 7000.0)})
    inv.attach_factor(FactorModel(MARKETS, sigma_n=3.5))
    inv.assign_class("PA07", {"1": 1, "2": -1})
    inv.set_capital_caps()
    c = inv.max_exposure(OrderRequest.place("b", "2", "yes", "buy", 5000, 0.5))
    assert c["binding"] == "capital_class" and c["max_quantity"] == pytest.approx(2000)
    # chamber-control class: 12,000
    inv._pos["6"] = {"yes": 10000, "no": 0.0}
    inv._cost["6"] = {"yes": 7000.0, "no": 0.0}
    c = inv.max_exposure(OrderRequest.place("b", "6", "yes", "buy", 20000, 0.5))
    assert c["binding"] == "capital_class" and c["max_quantity"] == pytest.approx(10000)
    # called race at night: 15,000
    inv.called = {"2"}
    c = inv.max_exposure(OrderRequest.place("b", "2", "yes", "buy", 50000, 0.5))
    assert c["max_quantity"] == pytest.approx(16000)


def test_costs_follow_fills_and_rest_cost_adapter():
    inv, _ = setup()
    req = OrderRequest.place("mm", "3", "no", "buy", 100, 0.3)
    inv.on_report(ExecutionReport("mm", "accepted", order_id="o1", request=req, data={}))
    inv.on_report(ExecutionReport("mm", "fill", order_id="o1", data={"id": 1, "quantity": 100}))
    assert inv.position_cost("3") == pytest.approx(70)            # NO at YES 0.3 costs 0.7
    inv._orders["o2"] = tb_order("o2", "3", "no", "sell", 40, 0.4)
    inv.on_report(ExecutionReport("mm", "fill", order_id="o2", data={"id": 2, "quantity": 40}))
    assert inv.position_cost("3") == pytest.approx(42)
    assert position_cost({"costBasis": 12.5, "quantity": 3}) == 12.5
    assert position_cost({"avgCost": 0.4, "quantity": -10}) == pytest.approx(4)
    assert position_cost({"quantity": 10}) is None


def test_pending_orders_count_until_answered():
    inv, cap = setup()
    req = OrderRequest.place("mm", "3", "yes", "buy", 100, 0.5)
    inv.add_pending(req)
    assert cap.resting_collateral() == 50
    inv.on_report(ExecutionReport("mm", "rejected", request=req))
    assert cap.resting_collateral() == 0


# ---------------------------------------------------------------------- trading rule

def test_take_thresholds():
    m = mfv(0.50, sigma=0.01)
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.475)   # 0.025 below r
    assert ("yes", "buy", 2000, 0.475, "take") in orders
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.485)   # inside 0.02
    assert not [o for o in orders if o.kind == "take"]
    # fv_sigma above 0.02 widens the threshold
    _, _, orders = tb.market_plan(mfv(0.5, sigma=0.04), 0.50, 0.40, 0.475)
    assert not [o for o in orders if o.kind == "take"]
    # rich bid: sell YES held, else buy NO
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.53, sig_ask=0.60, held_yes=300)
    assert ("yes", "sell", 300, 0.53, "take") in orders
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.53, sig_ask=0.60)
    assert ("no", "buy", 2000, 0.53, "take") in orders


def test_buy_side_sells_held_no_first():
    """TICKET-051: with NO held, the buy side sells NO instead of buying YES (no YES + NO
    pair); only the held shares are sold, and it ranks like the YES buy it replaces."""
    m = mfv(0.50, sigma=0.01)
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.475, held_no=300)
    assert ("no", "sell", 300, 0.475, "take") in orders
    assert not [o for o in orders if o.side == "yes" and o.action == "buy"]
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.60, held_no=800)
    assert ("no", "sell", 500, 0.485, "quote") in orders
    # the sell side is unchanged: no YES held -> buy NO
    assert ("no", "buy", 500, 0.515, "quote") in orders
    # under one share held: buy YES as before
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.475, held_no=0.5)
    assert ("yes", "buy", 2000, 0.475, "take") in orders
    sell_no = tb.Order("no", "sell", 300, 0.475, "take")
    buy_yes = tb.Order("yes", "buy", 300, 0.475, "take")
    assert tb._edge(0.50, sell_no) == tb._edge(0.50, buy_yes) > 0


def test_tail_min_edge():
    """TICKET-053: fv outside (0.08, 0.92) needs an absolute edge of tail_min_edge."""
    assert tb.thresholds(0.01, fv=0.50) == (0.02, 0.015)
    assert tb.thresholds(0.01, fv=0.05) == (0.03, 0.03)
    assert tb.thresholds(0.01, fv=0.95) == (0.03, 0.03)
    assert tb.thresholds(0.05, fv=0.05) == (0.05, 0.05)     # fv_sigma still wins if wider
    assert tb.thresholds(0.01, fv=0.08) == (0.02, 0.015)    # band edges are not tails
    m = mfv(0.06, sigma=0.005)
    # ask 0.035 is 0.025 under r = 0.06: a take in the middle, not in the tail
    _, _, orders = tb.market_plan(m, 0.06, sig_bid=0.01, sig_ask=0.035)
    assert not [o for o in orders if o.kind == "take"]
    _, _, orders = tb.market_plan(m, 0.06, sig_bid=0.01, sig_ask=0.025)
    assert [o for o in orders if o.kind == "take"]
    # quotes at r -+ 0.03
    _, _, orders = tb.market_plan(m, 0.06, sig_bid=0.005, sig_ask=0.20)
    assert {o.price for o in orders if o.kind == "quote"} == {0.03, 0.09}


def test_make_quotes_and_no_crossing():
    m = mfv(0.50, sigma=0.01)
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.60)
    assert ("yes", "buy", 500, 0.485, "quote") in orders and ("no", "buy", 500, 0.515, "quote") in orders
    _, _, orders = tb.market_plan(mfv(0.5, sigma=0.03), 0.50, 0.40, 0.60)
    assert {o.price for o in orders} == {0.47, 0.53}
    # SIG ask 0.485 is inside the threshold: our bid must not cross it
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.485)
    assert ("yes", "buy", 500, 0.48, "quote") in orders
    # a side that takes doesn't also quote
    _, _, orders = tb.market_plan(m, 0.50, sig_bid=0.40, sig_ask=0.47)
    assert [o.kind for o in orders if o.side == "yes" and o.action == "buy"] == ["take"]


def test_half_size_and_skips():
    _, _, orders = tb.market_plan(mfv(0.5, disagreement=True), 0.5, 0.40, 0.47)
    assert {o.quantity for o in orders} == {1000, 250}
    _, _, orders = tb.market_plan(mfv(0.025), 0.025, None, None)
    assert {o.quantity for o in orders} == {250}
    assert tb.market_plan(mfv(None), None, 0.4, 0.6)[0] == "no_fv"
    assert tb.market_plan(mfv(0.5, stale=True), 0.5, 0.4, 0.6)[0] == "stale"


# ---------------------------------------------------------------------- bot / election night

class FakeFVS:
    def __init__(self, markets):
        self.params = fvm.Params()
        self._m = markets

    def markets(self, ids):
        return {e: self._m[e] for e in ids}


def bot(markets, clock=lambda: BEFORE, positions=None, tmp_path=None, books=None):
    inv, cap = setup(positions=positions, clock=clock)
    ex = FakeExecutor()
    factor = FactorModel(MARKETS, sigma_n=3.5)
    b = tb.TradingBot(ex, inv, cap, FakeFVS(markets), factor, list(markets),
                      sig_book=lambda e: (books or {}).get(e, (0.40, 0.60)), clock=clock,
                      pause_path=tmp_path / "PAUSED")
    return b, ex, inv


async def test_bot_sets_caps_and_quotes(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5)}, tmp_path=tmp_path)
    assert inv.limits["NATIONAL"] == 4000 and inv.capital_caps["default"] == 8000
    assert b.factor.gamma == 2.5e-5
    sent = await b.step()
    assert {(r.params["side"], r.params["price"]) for r in sent} == {("yes", 0.485), ("no", 0.515)}
    assert all(r.params["quantity"] == 500 for r in sent)
    assert b.fvs.params.stale_after == 60
    # same targets next loop: pending quotes are kept, nothing new is sent
    assert await b.step() == []


async def test_night_staleness_and_stale_cancel(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5, stale=True)}, clock=lambda: NIGHT, tmp_path=tmp_path)
    inv._orders["q1"] = tb_order("q1", "1", "yes", "buy", 500, 0.48)
    sent = await b.step()
    assert b.fvs.params.stale_after == 15
    assert [(r.op, r.params.get("order_id")) for r in sent] == [("cancel", "q1")]


async def test_night_jump_cancels_market_then_requotes(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5, jump=True)}, clock=lambda: NIGHT, tmp_path=tmp_path)
    sent = await b.step()
    assert sent[0].op == "cancel_all" and sent[0].params["exchange_id"] == "1"
    assert [r.op for r in sent[1:]] == ["place", "place"]
    # jump flag during the day: no cancel-all
    b, ex, inv = bot({"1": mfv(0.5, jump=True)}, tmp_path=tmp_path)
    assert "cancel_all" not in [r.op for r in await b.step()]


async def test_night_called_race_caps_beta_and_size(tmp_path):
    called = mfv(0.985)
    b, ex, inv = bot({"1": called}, clock=lambda: NIGHT, tmp_path=tmp_path)
    await b.step()
    assert inv.called == {"1"} and b.factor.beta("1") == 0.0
    assert tb.size_factor(called, night=True) == 1.0
    assert tb.size_factor(called, night=False) == 0.5
    b2, _, inv2 = bot({"1": called}, tmp_path=tmp_path)
    await b2.step()
    assert inv2.called == set() and b2.factor.beta("1") != 0.0


async def test_closed_cancels_everything_once(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5)}, clock=lambda: CLOSED, tmp_path=tmp_path)
    sent = await b.step()
    assert [r.params.get("everything") for r in sent] == [True]
    assert await b.step() == []


async def test_kill_switch(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5)}, tmp_path=tmp_path)
    b.kill()
    assert ex.sent[-1].op == "cancel_all" and ex.sent[-1].params["everything"]
    assert (tmp_path / "PAUSED").exists() and await b.step() == []
    # the CLI command: pause file + REST cancel-all; a running bot sees the file
    tb.resume(tmp_path / "PAUSED")
    b2, ex2, _ = bot({"1": mfv(0.5)}, tmp_path=tmp_path)
    sm = FakeSM()
    tb.kill(sm, tmp_path / "PAUSED")
    assert sm.cancelled_everything == 1
    assert await b2.step() == [] and b2.paused
    assert [r.params.get("everything") for r in ex2.sent] == [True]
    tb.resume(tmp_path / "PAUSED")
    assert len(await b2.step()) == 2 and not b2.paused


async def test_cash_bound_loop_funds_best_edge(tmp_path):
    b, ex, inv = bot({"1": mfv(0.5), "3": mfv(0.5)}, tmp_path=tmp_path,
                     books={"1": (0.40, 0.47), "3": (0.40, 0.45)})
    b.cap.set_cash(5000 + 1000)       # 1000 spendable
    sent = [r for r in await b.step() if r.op == "place"]
    # market 3 has the larger edge per capital (ask 0.45 vs r 0.5) and goes first
    assert sent[0].params["exchange_id"] == "3" and sent[0].params["price"] == 0.45
    assert sum(order_capital(r.params["side"], r.params["action"], r.params["quantity"],
                             r.params["price"]) for r in sent) <= 1000 + 1e-9
    assert not [o for o in inv.orders() if o.order_id.startswith(PENDING)
                and o.order_id[len(PENDING):] not in {r.request_id for r in sent}]
