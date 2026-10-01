"""Strategy bot base class, FairValueBot on fake books, arbitrage skeleton (TICKET-004)."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import arb_bot
import trading_bot as tb
from capital import CapitalManager
from executor import ExecutionReport, OrderRequest
from factor_exposure import FactorModel
from fair_value import MarketFV
from inventory import InventoryManager
from rate_limiter import RateLimiter
from relationship_classes import apply_classes, build_classes
from sig_books import SigBooks
from strategy_bot import FeedRouter, StrategyBot
from supermarket_realtime import Event

BEFORE = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
MARKETS = [
    {"exchange_id": "1", "title": "Will the Democratic Party win the PA-07 House race?"},
    {"exchange_id": "2", "title": "Will the Republican Party win the PA-07 House race?"},
    {"exchange_id": "3", "title": "Will the Democratic Party win the AZ-06 House race?"},
]


class FakeExecutor:
    """Answers every request with `accepted` (place: a new order id) after `delay`."""

    def __init__(self, delay=0.01, reject=()):
        self.inboxes = {}
        self.sent = []
        self.delay = delay
        self.reject = set(reject)
        self.n = 0
        self.listeners = []
        self.sm = SimpleNamespace()

    def register(self, bot_id):
        return self.inboxes.setdefault(bot_id, asyncio.Queue())

    def submit_nowait(self, r):
        self.sent.append(r)
        asyncio.get_running_loop().call_later(self.delay, self._answer, r)

    def _answer(self, r):
        kind = "rejected" if r.op in self.reject else "accepted"
        oid = None
        if r.op == "place" and kind == "accepted":
            self.n += 1
            oid = f"o{self.n}"
        rep = ExecutionReport(r.bot_id, kind, request_id=r.request_id, order_id=oid,
                              data={"open": True}, request=r)
        self.inboxes[r.bot_id].put_nowait(rep)
        for fn in self.listeners:
            fn(rep)

    def add_listener(self, fn):
        self.listeners.append(fn)


def rig(cash=100000.0, delay=0.01):
    inv = InventoryManager(None, state_path=None, default_limit=1000)
    cap = CapitalManager(inv, None, clock=lambda: BEFORE)
    cap.set_cash(cash)
    ex = FakeExecutor(delay)
    inv.attach(ex)
    return inv, cap, ex


class EchoBot(StrategyBot):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.reports = []

    def on_report(self, report):
        self.reports.append(report.kind)


# ---------------------------------------------------------------------- base class

async def test_size_uses_the_smaller_of_exposure_and_capital():
    inv, cap, ex = rig(cash=5000.0 + 300.0)          # 300 spendable
    b = EchoBot("b", ex, inv, cap)
    qty, binding = b.size(OrderRequest.place("b", "1", "yes", "buy", 5000, 0.5), BEFORE)
    assert (qty, binding) == (600, "cash_floor")
    cap.set_cash(1e6)
    qty, binding = b.size(OrderRequest.place("b", "1", "yes", "buy", 5000, 0.5), BEFORE)
    assert (qty, binding) == (1000, "class")         # default_limit 1000
    assert b.sized(OrderRequest.place("b", "1", "yes", "buy", 5000, 0.5), BEFORE) \
        .params["quantity"] == 1000
    inv._pos["1"] = {"yes": 1000.0, "no": 0.0}
    assert b.sized(OrderRequest.place("b", "1", "yes", "buy", 5, 0.5), BEFORE) is None


async def test_send_counts_pending_and_waits_for_the_replies():
    inv, cap, ex = rig(delay=0.05)
    b = EchoBot("b", ex, inv, cap)
    reqs = [OrderRequest.place("b", "1", "yes", "buy", 10, 0.4),
            OrderRequest.place("b", "3", "no", "buy", 10, 0.6)]
    b.send(reqs)
    assert len(inv.orders()) == 2 and all(o.order_id.startswith("pending:") for o in inv.orders())
    ex.inboxes["b"].put_nowait(ExecutionReport("b", "fill", order_id="x", data={}))
    replies = await b.wait_replies(reqs, timeout=2)
    assert set(replies) == {r.request_id for r in reqs}
    assert all(r.kind == "accepted" for r in replies.values())
    assert b.reports == ["fill"]                     # non-reply reports go to on_report
    assert {o.order_id for o in inv.orders()} == {"o1", "o2"}


async def test_wait_replies_times_out_and_reports_rejections():
    inv, cap, ex = rig()
    ex.reject = {"cancel"}
    b = EchoBot("b", ex, inv, cap)
    got = await b.send_and_wait([OrderRequest.cancel("b", "9")], timeout=1)
    assert [r.kind for r in got.values()] == ["rejected"]
    ex.delay = 5
    t0 = asyncio.get_running_loop().time()
    assert await b.wait_replies([OrderRequest.cancel("b", "9")], timeout=0.1) == {}
    assert asyncio.get_running_loop().time() - t0 < 1


def test_feed_router_fans_out_by_kind():
    r = FeedRouter()
    seen = {"a": [], "b": []}
    r.add(seen["a"].append, {"account", "resync"})
    r.add(seen["b"].append, {"market", "resync"})
    for kind in ("account", "market", "resync", "violation"):
        r.sink(Event(kind, "t", "e"))
    assert [e.kind for e in seen["a"]] == ["account", "resync"]
    assert [e.kind for e in seen["b"]] == ["market", "resync"]


# ---------------------------------------------------------------------- FairValueBot

class FVs:
    def __init__(self, fv):
        self.fv = fv
        self.params = SimpleNamespace(stale_after=60)

    def markets(self, ids):
        return {e: MarketFV(self.fv[e], self.fv[e], None, 0.0, False, 0.005, 0.02, False, False)
                for e in ids}


def fv_bot(tmp_path, fv, sig):
    inv, cap, ex = rig()
    clock = [1000.0]
    lim = RateLimiter(clock=lambda: clock[0], sleep=lambda s: None)
    fetched = []

    def fetch(ids):
        lim.try_acquire("books")
        fetched.append(list(ids))
        return {e: sig[e] for e in ids}
    books = SigBooks(None, lim, list(fv), fetch=fetch, clock=lambda: clock[0])
    b = tb.FairValueBot(ex, inv, cap, FVs(fv), FactorModel(MARKETS, sigma_n=3.5), list(fv),
                        books=books, limiter=lim, pause_path=tmp_path / "PAUSED",
                        clock=lambda: BEFORE)
    return b, ex, inv, books, clock, fetched


async def test_fair_value_bot_processes_only_refreshed_or_moved_markets(tmp_path):
    fv = {"1": 0.50, "2": 0.50, "3": 0.30}
    sig = {"1": (0.40, 0.60), "2": (0.40, 0.60), "3": (0.20, 0.40)}
    b, ex, inv, books, clock, fetched = fv_bot(tmp_path, fv, sig)
    assert isinstance(b, StrategyBot) and tb.TradingBot is tb.FairValueBot
    sent = await b.step(now=BEFORE)
    assert {r.params["exchange_id"] for r in sent} == {"1", "2", "3"}
    await b.wait_replies(sent, timeout=2)
    clock[0] += 5
    assert await b.step(now=BEFORE) == []            # nothing dirty, nothing moved
    assert len(fetched) == 1
    books.mark_dirty(["3"])
    sig["3"] = (0.10, 0.25)                          # ask 0.25 < r - 0.02: take
    clock[0] += 5
    mine3 = {o.order_id for o in inv.orders("3")}
    sent = await b.step(now=BEFORE)
    assert {r.params["exchange_id"] for r in sent if r.op == "place"} == {"3"}
    assert {r.params["order_id"] for r in sent if r.op == "cancel"} <= mine3
    assert any(r.op == "place" and r.params["price"] == 0.25 and r.params["side"] == "yes"
               for r in sent)
    await b.wait_replies(sent, timeout=2)
    fv["1"] = 0.53                                   # fv moved: requote market 1 only
    clock[0] += 5
    sent = await b.step(now=BEFORE)
    assert {r.params.get("exchange_id") for r in sent if r.op == "place"} == {"1"}


async def test_fair_value_bot_waits_for_replies_in_its_loop(tmp_path):
    fv = {"1": 0.50}
    b, ex, inv, books, clock, fetched = fv_bot(tmp_path, fv, {"1": (0.40, 0.60)})
    ex.delay = 0.2
    task = asyncio.create_task(b.run(interval=0.01))
    await asyncio.sleep(0.1)
    assert len(ex.sent) == 2                         # first step sent, waiting for replies
    assert all(o.order_id.startswith("pending:") for o in inv.orders())
    await asyncio.sleep(0.3)
    task.cancel()
    assert len(ex.sent) == 2                         # nothing re-sent: quotes now resting
    assert {o.order_id for o in inv.orders()} == {"o1", "o2"}


# ---------------------------------------------------------------------- arbitrage skeleton

async def test_arb_bot_subscribes_and_trades_nothing_until_the_format_is_known():
    inv, cap, ex = rig()
    b = arb_bot.RelationshipArbBot(ex, inv, cap, tournament_id="T1")
    feed = SimpleNamespace(subs=[], subscribe_violations=lambda t: feed.subs.append(t))
    b.subscribe(feed)
    assert feed.subs == ["T1"]
    b.on_event(Event("market", "tournament:T1", "market_batch"))   # not wanted
    b.on_event(Event("violation", "relationships:violations:T1", "violation", {"x": 1}))
    assert b.events.qsize() == 1
    assert await b.step() == [] and ex.sent == []
    assert arb_bot.VIOLATION_EVENT is None


async def test_arb_bot_sizes_legs_with_max_exposure_and_capital(monkeypatch):
    inv, cap, ex = rig()
    apply_classes(inv, {"house:PA-07": {"1": 1, "2": -1}})
    inv._pos["1"] = {"yes": 900.0, "no": 0.0}        # class at 900 of 1000
    b = arb_bot.RelationshipArbBot(ex, inv, cap, tournament_id="T1")
    legs = [{"exchange_id": "1", "side": "yes", "action": "buy", "quantity": 400, "price": 0.4},
            {"exchange_id": "3", "side": "yes", "action": "buy", "quantity": 400, "price": 0.4}]
    req = b.size_legs(legs, BEFORE)
    assert [l["quantity"] for l in req.params["legs"]] == [100, 100]    # class cap: x0.25
    cap.set_cash(5000.0 + 40.0)                      # 40 spendable: 50 units of 0.8
    req = b.size_legs(legs, BEFORE)
    assert [l["quantity"] for l in req.params["legs"]] == [50, 50]
    monkeypatch.setattr(arb_bot, "VIOLATION_EVENT", "violation")
    monkeypatch.setattr(b, "legs_from_violation", lambda ev: legs)
    b.on_event(Event("violation", "relationships:violations:T1", "violation"))
    sent = await b.step(BEFORE)
    assert sent[0].op == "multi_leg" and ex.sent == sent
    assert (await b.wait_replies(sent, timeout=2))[sent[0].request_id].kind == "accepted"
