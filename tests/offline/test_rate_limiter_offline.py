"""Rate limiter, budget-aware SIG book refresh and bot loop (TICKET-025)."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import supermarket_client as sc
from config import CONFIG
from executor import BATCH_LIMIT, ExecutionReport
from factor_exposure import FactorModel
from fair_value import MarketFV
from inventory import InventoryManager
from rate_limiter import BOOKS, CANCEL, SYNC, RateLimiter, pool_for, use_pool
from sig_books import SigBooks, parse_book_dirty, parse_prices
from supermarket_realtime import Event


BEFORE = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def limiter(clock=None, **kw):
    """Limiter with margin 5 (95 usable): the pool arithmetic below is written for it,
    whatever margin the config uses."""
    clock = clock or Clock()
    kw.setdefault("margin", 5)
    return RateLimiter(clock=clock, sleep=clock.sleep, **kw), clock


# ---------------------------------------------------------------------- limiter

def test_pools_from_the_config():
    cfg = CONFIG["rate_limit"]
    lim = RateLimiter()
    assert lim.usable == cfg["limit"] - cfg["margin"]
    assert lim.caps == {CANCEL: cfg["cancel_reserve"], SYNC: cfg["sync_cap"],
                        BOOKS: lim.usable - cfg["cancel_reserve"] - cfg["sync_cap"]}
    lim, _ = limiter()
    assert lim.usable == 95
    assert lim.caps == {CANCEL: 20, SYNC: 10, BOOKS: 65}


def test_window_starts_at_first_request_and_resets_all_at_once():
    lim, clock = limiter(Clock(100.0))
    clock.t = 110.0                       # nothing sent yet: no window
    assert lim.window_start is None
    for _ in range(65):
        assert lim.try_acquire(BOOKS)
    assert lim.window_start == 110.0
    assert not lim.try_acquire(BOOKS)
    clock.t = 110.0 + CONFIG["rate_limit"]["window_seconds"] - 0.01
    assert lim.available(BOOKS) == 0
    assert lim.wait_time(BOOKS) == pytest.approx(0.01)
    clock.t = 110.0 + CONFIG["rate_limit"]["window_seconds"]
    assert lim.available(BOOKS) == 65 and lim.available(CANCEL) == 91   # 95 - sync floor 4
    assert lim.history[-1]["used"][BOOKS] == 65 and BOOKS in lim.history[-1]["exhausted"]


def test_blocking_acquire_waits_for_the_reset():
    lim, clock = limiter()
    for _ in range(10):
        lim.acquire(SYNC)
    waited = lim.acquire(SYNC)
    assert waited == pytest.approx(60.5, abs=1.0)
    assert lim.waits[SYNC] == 1 and lim.used[SYNC] == 1


def test_sync_and_books_never_touch_the_cancel_reserve():
    lim, _ = limiter()
    while lim.try_acquire(BOOKS):
        pass
    while lim.try_acquire(SYNC):
        pass
    assert lim.used == {CANCEL: 0, SYNC: 10, BOOKS: 65}
    assert lim.available(CANCEL) == 20
    for _ in range(20):
        assert lim.try_acquire(CANCEL)
    assert not lim.try_acquire(CANCEL)
    assert sum(lim.used.values()) == 95


def test_cancels_borrow_what_the_others_leave():
    lim, _ = limiter()
    for _ in range(30):
        lim.try_acquire(BOOKS)
    assert lim.available(CANCEL) == 61          # 95 - 30 - sync floor 4
    for _ in range(40):                         # reserve 20 + 20 borrowed
        assert lim.try_acquire(CANCEL)
    # 25 left in the window; the cancel reserve is spent, so books get all of it
    assert lim.available(BOOKS) == 25
    assert lim.available(SYNC) == 10


def test_cancels_never_borrow_the_sync_floor():
    # TICKET-044: however heavy the cancels, one REST sync (positions + orders + cash)
    # still fits in the window
    lim, _ = limiter()
    n = 0
    while lim.try_acquire(CANCEL):
        n += 1
    assert n == 91 and lim.available(SYNC) == 4
    for _ in range(4):
        assert lim.try_acquire(SYNC)
    assert not lim.try_acquire(SYNC) and not lim.try_acquire(CANCEL)


def test_cancel_reserve_is_kept_even_when_sync_is_idle():
    lim, _ = limiter()
    for _ in range(65):
        lim.try_acquire(BOOKS)
    assert lim.available(CANCEL) == 26           # 30 left - unused sync floor 4 >= reserve 20


def test_borrowed_cancels_shrink_the_others_but_never_past_95():
    lim, _ = limiter()
    for _ in range(80):
        assert lim.try_acquire(CANCEL)
    assert lim.available(BOOKS) == 15 and lim.available(SYNC) == 10
    n = 0
    while lim.try_acquire(BOOKS) or lim.try_acquire(SYNC):
        n += 1
    assert n == 15 and sum(lim.used.values()) == 95


def test_429_pauses_everything_but_the_cancel_reserve():
    lim, clock = limiter()
    lim.try_acquire(BOOKS)                       # our count: 1 of 95
    lim.on_429(retry_after=30)                   # server disagrees: window not ours
    assert lim.available(BOOKS) == 0 and lim.available(SYNC) == 0
    assert lim.available(CANCEL) == 20           # cancels keep their reserve ...
    for _ in range(20):
        assert lim.try_acquire(CANCEL)
    assert not lim.try_acquire(CANCEL)           # ... but borrow nothing while paused
    assert lim.wait_time(BOOKS) == pytest.approx(30)
    clock.t = 30.0
    assert lim.available(BOOKS) == 65 and lim.rate_limited == 1


def test_429_on_a_full_window_waits_for_our_own_reset():
    lim, clock = limiter()
    for pool in (BOOKS, SYNC, CANCEL):
        while lim.try_acquire(pool):
            pass
    clock.t = 20.0
    lim.on_429(retry_after=60)
    assert lim.blocked_until == pytest.approx(60.5)   # the window end, not now + 60
    clock.t = 60.5
    assert lim.available(BOOKS) == 65


@pytest.mark.parametrize("method, path, pool", [
    ("DELETE", "/orders/123", CANCEL), ("POST", "/orders/cancel-all", CANCEL),
    ("POST", "/orders", BOOKS), ("POST", "/orders/batch", BOOKS),
    ("POST", "/orders/multi-leg", BOOKS), ("GET", "/exchanges/prices", BOOKS),
    ("GET", "/exchanges/5/orderbook", BOOKS), ("GET", "/markets/3/orderbook", BOOKS),
    ("GET", "/tournaments/x/markets", BOOKS), ("GET", "/portfolio/positions", SYNC),
    ("GET", "/orders", SYNC), ("GET", "/orders/5", SYNC), ("GET", "/account", SYNC),
    ("POST", "/realtime/token", SYNC), ("GET", "/tournaments/x", SYNC),
])
def test_pool_for_paths(method, path, pool):
    assert pool_for(method, path) == pool


def test_pool_override():
    with use_pool(CANCEL):
        assert pool_for("GET", "/orders/5") == CANCEL
    assert pool_for("GET", "/orders/5") == SYNC


# ---------------------------------------------------------------------- client

class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status, self._body, self._headers = status, body, headers or {}
        self.will_close = False

    def read(self):
        return json.dumps(self._body).encode()

    def getheader(self, name):
        return self._headers.get(name)


class FakeConn:
    sock = object()

    def __init__(self, responses):
        self.responses = responses
        self.sent = []

    def request(self, method, target, body=None, headers=None):
        self.sent.append((method, target))

    def getresponse(self):
        return self.responses.pop(0)

    def close(self):
        pass


def test_client_takes_a_slot_per_attempt_and_handles_429(monkeypatch):
    lim, clock = limiter()
    sleeps = []
    monkeypatch.setattr(sc.time, "sleep", sleeps.append)
    c = sc.SuperMarket(api_key="x", tournament_id="T", limiter=lim)
    conn = FakeConn([
        FakeResponse(429, {"error": {"code": "RATE_LIMITED", "message": "slow"}},
                     {"Retry-After": "60"}),
        FakeResponse(200, {"data": []}),
    ])
    c._connection = lambda: conn
    c.get_prices(["1", "2"])
    assert len(conn.sent) == 2
    assert lim.rate_limited == 1
    assert sleeps == [0.0]                       # no Retry-After sleep: acquire waited
    assert clock.t == pytest.approx(60.0, abs=1) # ... until the server's window was over
    assert lim.total[BOOKS] == 2


def test_cancel_429_backs_off_briefly(monkeypatch):
    lim, _ = limiter()
    sleeps = []
    monkeypatch.setattr(sc.time, "sleep", sleeps.append)
    c = sc.SuperMarket(api_key="x", limiter=lim)
    conn = FakeConn([
        FakeResponse(429, {"error": {"code": "RATE_LIMITED", "message": "slow"}},
                     {"Retry-After": "60"}),
        FakeResponse(200, {"orderId": "9"}),
    ])
    c._connection = lambda: conn
    c.cancel_order("9")
    assert 0 < sleeps[0] <= 5.0 and lim.total[CANCEL] == 2


# ---------------------------------------------------------------------- SIG books

def test_parsers():
    assert parse_book_dirty({"bookDirty": ["1", 2, {"exchangeId": "3"}, None]}) == {"1", "2", "3"}
    assert parse_prices({"data": [{"exchangeId": "1", "bestBid": 0.4, "bestAsk": None}]}) == {
        "1": (0.4, None)}


def make_books(n=236, budget_clock=None, priorities=None, per_request=1, **cfg):
    lim, clock = limiter(budget_clock)
    calls = []

    def fetch(ids):
        assert lim.try_acquire(BOOKS), "fetched beyond the budget"
        calls.append(list(ids))
        return {e: (0.40, 0.45) for e in ids}
    ids = [str(i) for i in range(1, n + 1)]
    pr = priorities or {}
    books = SigBooks(None, lim, ids, priority=lambda e: pr.get(e, (0, 0, None)),
                     fetch=fetch, ids_per_request=per_request, cfg=cfg, clock=clock)
    return books, lim, clock, calls


def test_first_refresh_respects_the_budget_and_keeps_the_order_reserve():
    books, lim, clock, calls = make_books()
    done = books.refresh()
    assert len(calls) == 65 - CONFIG["books"]["order_reserve"]
    assert len(done) == len(calls)
    assert lim.available(BOOKS) == CONFIG["books"]["order_reserve"]


def test_bulk_prices_cover_236_markets_in_3_requests():
    books, lim, clock, calls = make_books(per_request=100)
    assert len(books.refresh()) == 236
    assert [len(c) for c in calls] == [100, 100, 36]


def test_refresh_priority_order():
    pr = {"5": (2000, 0, None), "6": (0, 3, None), "7": (0, 0, 0.06), "8": (0, 1, 0.0)}
    books, lim, clock, calls = make_books(n=10, priorities=pr)
    books.refresh()                                  # first pass: everything once
    clock.t += 61                                    # new window
    books.mark_dirty(["8", "7", "6", "5", "9"])
    books.refresh()
    order = [c[0] for c in calls[-4:]]
    # 5: 2000/500 = 4; 6: 3 orders; 7: 0.06/0.01 = 6; 8: 1 order. 9 is idle: skipped
    assert order == ["7", "5", "6", "8"]


def test_only_dirty_markets_refresh_and_idle_ones_every_5_minutes():
    pr = {"1": (100, 0, None)}
    books, lim, clock, calls = make_books(n=3, priorities=pr)
    books.refresh()
    clock.t += 61
    assert books.refresh() == set()                  # nothing dirty
    books.on_event(Event("market", "tournament:t", "market_batch", {"bookDirty": ["1", "2"]}))
    assert books.refresh() == {"1"}                  # 2 has no position/orders/edge
    clock.t += 300
    books.mark_dirty(["2"])
    assert books.refresh() == {"2"}
    books.on_event(Event("resync", "*", "resync"))
    assert books.dirty.keys() == {"1", "2", "3"}


def test_loop_never_exceeds_the_budget_with_236_markets():
    """236 markets, every book dirty every 5 s loop, one request per book (worst case):
    no window ever goes over its caps, and the refresher never has to wait."""
    books, lim, clock, calls = make_books(per_request=1)
    for _ in range(12 * 10):                         # 10 minutes of 5 s loops
        books.mark_dirty(books.ids)
        books.refresh()
        assert sum(lim.used.values()) <= lim.usable
        assert all(lim.used[p] <= lim.caps[p] for p in (SYNC, BOOKS))
        clock.t += 5
    assert lim.waits[BOOKS] == 0
    assert sum(len(c) for c in calls) >= 236          # every book got its turn
    assert len(set(e for c in calls for e in c)) == 236


def test_fits_counts_what_cancels_borrow():
    lim, _ = limiter()
    for _ in range(55):
        lim.try_acquire(BOOKS)
    assert lim.available(BOOKS) == 10 and lim.available(CANCEL) == 36   # 40 - sync floor
    assert lim.fits(cancel=20, books=10)
    assert lim.fits(cancel=21, books=10)        # the 21st borrows from the idle sync pool
    assert not lim.fits(cancel=21, sync=10, books=10)   # ... which then lacks one
    assert lim.fits(cancel=30, books=0)


# ---------------------------------------------------------------------- bot loop

def house_markets(n):
    out = []
    for i in range(n):
        party = "Democratic" if i % 2 == 0 else "Republican"
        state = ("TX", "CA", "NY", "FL")[(i // 2) // 40]
        out.append({"exchange_id": str(i + 1),
                    "title": f"Will the {party} Party win the {state}-{(i // 2) % 40 + 1:02d} House race?"})
    return out


class LoopExecutor:
    """Sends every request through the limiter the way the real client would: one slot
    per cancel, one per batch of 50 places; answers at once so quotes can move."""

    def __init__(self, lim, inv):
        self.lim, self.inv = lim, inv
        self.sm = SimpleNamespace()
        self.n = 0
        self.over = 0
        self.places = 0

    def register(self, bot_id):
        return SimpleNamespace(empty=lambda: True)

    def submit_nowait(self, r):
        if r.op in ("cancel", "cancel_all"):
            if not self.lim.try_acquire(CANCEL):
                self.over += 1
        else:
            if self.places % BATCH_LIMIT == 0 and not self.lim.try_acquire(BOOKS):
                self.over += 1
            self.places += 1
            self.n += 1
            r_id = str(self.n)
        self.inv.on_report(ExecutionReport(r.bot_id, "accepted", request=r,
                                           order_id=None if r.op != "place" else r_id,
                                           data={"open": True}))

    def end_loop(self):
        self.places = 0


async def test_trading_loop_with_236_markets_stays_in_budget(tmp_path):
    import trading_bot as tb
    from capital import CapitalManager

    clock = Clock(1_000_000.0)
    lim = RateLimiter(clock=clock, sleep=clock.sleep)
    n = 236
    inv = InventoryManager(SimpleNamespace(), state_path=None)
    cap = CapitalManager(inv, None, clock=lambda: BEFORE)
    cap.set_cash(100000.0)
    ex = LoopExecutor(lim, inv)
    factor = FactorModel(house_markets(n), sim=None, sigma_n=3.4)
    fv = {str(i + 1): 0.3 + 0.4 * (i % 7) / 7 for i in range(n)}

    class FVs:
        params = SimpleNamespace(stale_after=60)

        def markets(self, ids):
            return {e: MarketFV(fv[e], fv[e], None, 0.0, False, 0.005, 0.02, False, False)
                    for e in ids}

    def fetch(ids):
        assert lim.try_acquire(BOOKS), "book fetch beyond the budget"
        return {e: (round(fv[e] - 0.05, 3), round(fv[e] + 0.05, 3)) for e in ids}
    books = SigBooks(None, lim, list(fv), fetch=fetch, ids_per_request=1, clock=clock)
    bot = tb.TradingBot(ex, inv, cap, FVs(), factor, list(fv), books=books, limiter=lim,
                        pause_path=tmp_path / "PAUSED", clock=clock)
    sent = 0
    for loop in range(60):                           # 5 minutes
        for i, e in enumerate(fv):                   # everything moves every loop
            fv[e] = min(max(fv[e] + (0.01 if (i + loop) % 2 else -0.01), 0.1), 0.9)
        books.mark_dirty(books.ids)
        sent += len(await bot.step(now=BEFORE))
        ex.end_loop()
        assert sum(lim.used.values()) <= lim.usable
        clock.t += 5
    assert ex.over == 0, "the loop queued requests beyond the budget"
    assert lim.waits == {CANCEL: 0, SYNC: 0, BOOKS: 0}
    assert sent > 236                                 # it did trade, not just wait
