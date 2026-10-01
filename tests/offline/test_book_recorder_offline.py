"""Book recorder (TICKET-045): budget, SigBooks hand-off, parquet rows."""
from types import SimpleNamespace

import pandas as pd

from book_recorder import BookRecorder
from fair_value import MarketFV
from inventory import InventoryManager
from order_books import VenueBook
from rate_limiter import BOOKS, RateLimiter
from sig_books import SigBooks

T0 = 1_790_870_400.0          # 2026-10-01 16:00 UTC


def rig(tmp_path, n=237):
    ids = [str(1000 + i) for i in range(n)]
    clock = [T0]
    lim = RateLimiter(clock=lambda: clock[0], sleep=lambda s: None)
    calls = []

    def fetch(chunk):
        assert lim.try_acquire(BOOKS)
        calls.append(len(chunk))
        return {e: (0.40, 0.45) for e in chunk}
    books = SigBooks(None, lim, ids, fetch=fetch, clock=lambda: clock[0])
    fvs = SimpleNamespace(
        last_books={ids[0]: [VenueBook("kalshi", 0.41, 10.0, 0.43, 12.0, 30.0, T0 - 2)]},
        last_estimates={ids[0]: SimpleNamespace(diagnostics={
            "z": 0.1, "R": 0.2, "P": 0.01, "innovation": 0.0,
            "venues": {"kalshi": {"bid": 0.41}, "polymarket": {"dropped": "stale (90s)"}}})})
    bot = SimpleNamespace(last_markets={ids[0]: MarketFV(
        0.42, 0.42, None, 0.0, False, 0.01, 0.02, False, False, ("kalshi",))})
    inv = InventoryManager(None, state_path=None)
    rec = BookRecorder(books, fvs, bot, inv, ids, limiter=lim, out_dir=tmp_path,
                       clock=lambda: clock[0])
    return rec, books, lim, clock, calls, ids


def test_snapshot_fetches_all_in_three_requests_and_feeds_sig_books(tmp_path):
    rec, books, lim, clock, calls, ids = rig(tmp_path)
    rows = rec.snapshot()
    assert calls == [100, 100, 37] and lim.used[BOOKS] == 3
    assert len(rows) == 237 and rows[0]["sig_bid"] == 0.40 and rows[0]["sig_age"] == 0.0
    assert rows[0]["fv"] == 0.42 and rows[0]["fresh_venues"] == "kalshi"
    assert rows[0]["kalshi_bid_size"] == 10.0 and rows[0]["polymarket_dropped"] == "stale (90s)"
    # the trading loop sees them as refreshed (changed) and does not fetch them again
    assert books.refresh() == set(ids) and calls == [100, 100, 37]
    assert books.refresh() == set()


def test_snapshot_uses_cached_books_when_the_books_pool_is_short(tmp_path):
    rec, books, lim, clock, calls, ids = rig(tmp_path)
    rec.snapshot()
    while lim.available(BOOKS) > books.cfg["order_reserve"] + 2:
        lim.try_acquire(BOOKS)                     # trading used the pool
    clock[0] += 30
    rows = rec.snapshot()
    assert len(calls) == 3 and rec.skipped_budget == 1
    assert rows[0]["sig_bid"] == 0.40 and rows[0]["sig_age"] == 30.0


def test_flush_writes_one_parquet_per_utc_day_and_appends(tmp_path):
    rec, books, lim, clock, calls, ids = rig(tmp_path, n=5)
    rec.snapshot()
    rec.flush()
    clock[0] += 60
    rec.snapshot()
    rec.flush()
    df = pd.read_parquet(tmp_path / "2026-10-01.parquet")
    assert len(df) == 10 and df["ts"].nunique() == 2
    assert {"sig_bid", "sig_ask", "fv", "fv_ext", "kalshi_bid", "polymarket_ask"} <= set(df)
