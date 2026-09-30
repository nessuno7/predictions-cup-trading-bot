"""Live test suite: every test talks to the real Super Market API.

Setup (.env or environment):
    SUPERMARKET_API_KEY           required; needs `read` (+ `trade` for trading tests)
    SUPERMARKET_TOURNAMENT_ID     optional; else taken from the first open market's context
    SUPERMARKET_TOURNAMENT_SLUG   optional; used for /tournaments/{slug}/portfolio/*
    SUPERMARKET_TEST_EXCHANGE_ID  optional; exchange used for trading tests
    SUPERMARKET_LIVE_TRADING=1    opt-in for tests that place (and cancel) real orders

Trading tests only use resting limit orders at the far edge of the book (buy YES at
0.005, or buy NO at a YES price of 0.995), quantity 1, and cancel them on teardown.

Run: python -m pytest            (add -m "not trading" to stay read-only)
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import data_of  # noqa: E402
from supermarket_client import SuperMarket, SuperMarketError, load_env  # noqa: E402
import inventory  # noqa: E402


@pytest.fixture(autouse=True)
def _inventory_state_in_tmp(tmp_path, monkeypatch):
    """Keep tests from reading or overwriting the real src/files/inventory.pkl."""
    monkeypatch.setattr(inventory, "STATE_PATH", tmp_path / "inventory.pkl")


@pytest.fixture(scope="session")
def sm():
    """Authenticated client. Fails every test that needs it if auth doesn't work."""
    load_env()
    if not os.environ.get("SUPERMARKET_API_KEY"):
        pytest.fail("SUPERMARKET_API_KEY is not set (.env or environment)", pytrace=False)
    client = SuperMarket()
    try:
        client.get_account()
    except SuperMarketError as e:
        pytest.fail(f"authentication failed ({e}) -> put a valid key in .env as "
                    "SUPERMARKET_API_KEY", pytrace=False)
    return client


@pytest.fixture(scope="session")
def ctx(sm):
    """Tournament context + an open market/exchange to test against."""
    tid = os.environ.get("SUPERMARKET_TOURNAMENT_ID")
    slug = os.environ.get("SUPERMARKET_TOURNAMENT_SLUG")
    if slug and not tid:
        tid = data_of(sm.get_tournament(slug))["id"]

    want_ex = os.environ.get("SUPERMARKET_TEST_EXCHANGE_ID")
    markets = sm.list_markets(limit=50, status="open", tournament_id=tid)["data"]
    market = None
    for m in markets:
        ex_ids = [str(e["id"]) for e in m.get("exchanges") or []]
        if ex_ids and (want_ex is None or want_ex in ex_ids):
            market = m
            break
    if market is None:
        pytest.fail("no open market found to test against"
                    + (f" (containing exchange {want_ex})" if want_ex else ""), pytrace=False)

    contexts = market.get("contexts") or []
    tournament = contexts[0].get("tournament") if contexts else None
    if tid is None and tournament:
        tid = tournament["id"]
    if slug is None and tournament:
        slug = tournament.get("slug")
    sm.tournament_id = tid
    info = data_of(sm.get_tournament(slug)) if slug else {}
    return SimpleNamespace(
        tournament_id=tid, slug=slug, market=market, market_id=str(market["id"]),
        exchange_id=want_ex or str(market["exchanges"][0]["id"]),
        tournament=info if isinstance(info, dict) else {},
    )


def _ts(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def trading_closed_reason(tournament):
    """Why orders can't be placed in this tournament right now, or None if they can.
    Seen live: a tournament in `draft` before its startDate rejects every order with
    403 FORBIDDEN "Tournament has not started yet"."""
    now = datetime.now(timezone.utc)
    name, status = tournament.get("slug", "?"), tournament.get("status")
    start, end = _ts(tournament.get("startDate")), _ts(tournament.get("endDate"))
    if start and now < start:
        return f"tournament {name!r} hasn't started (status={status}, opens {start:%Y-%m-%d %H:%M} UTC)"
    if end and now > end:
        return f"tournament {name!r} ended {end:%Y-%m-%d %H:%M} UTC"
    if status == "draft":
        return f"tournament {name!r} is still a draft"
    return None


@pytest.fixture
def trading(sm, ctx):
    """Opt-in guard for order tests. Yields a list; every order id appended to it is
    cancelled on teardown, even if the test fails."""
    if os.environ.get("SUPERMARKET_LIVE_TRADING") != "1":
        pytest.skip("set SUPERMARKET_LIVE_TRADING=1 to place real (far-from-market) orders")
    reason = trading_closed_reason(ctx.tournament)
    if reason:
        pytest.skip(reason)
    placed = []
    yield placed
    for oid in placed:
        try:
            sm.cancel_order(oid)
        except SuperMarketError:
            pass  # already filled / cancelled
