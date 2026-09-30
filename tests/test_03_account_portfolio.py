"""Account, tournaments, portfolio, relationships, leaderboards (read-only).

Several of these check field-name guesses made in the client where the docs don't give
a schema; a failure here means the parser needs updating, not that the API is broken.
"""
import numbers

from helpers import data_of


def test_tournaments(sm, ctx):
    assert sm.list_tournaments() is not None
    if ctx.slug:
        t = data_of(sm.get_tournament(ctx.slug))
        assert t["id"] == ctx.tournament_id


def test_tournament_leaderboard(sm, ctx):
    if ctx.slug:
        assert sm.get_tournament_leaderboard(ctx.slug) is not None


def test_leaderboards(sm):
    assert sm.get_leaderboards() is not None


def test_collateral(sm, ctx):
    assert sm.get_collateral() is not None


def test_available_balance_is_a_number(sm, ctx):
    """Checks the guessed field names in get_available_balance()."""
    bal = sm.get_available_balance()
    assert isinstance(bal, numbers.Number), f"no balance field recognised in: {bal}"
    assert bal >= 0


def test_positions(sm, ctx):
    assert sm.get_positions(ctx.slug) is not None


def test_pnl(sm, ctx):
    assert sm.get_pnl(ctx.slug) is not None


def test_history_transactions_settlements(sm, ctx):
    assert sm.get_history(ctx.slug) is not None
    assert sm.get_transactions(ctx.slug) is not None
    assert sm.get_settlements(ctx.slug) is not None


def test_fills(sm, ctx):
    fills = sm.get_fills(slug=ctx.slug, max_items=20)
    assert isinstance(fills, list)


def test_open_orders(sm, ctx):
    orders = sm.get_open_orders()
    assert isinstance(orders, list)


def test_relationships(sm, ctx):
    assert sm.get_relationships() is not None
    assert sm.get_constraints() is not None


def test_relationship_graph(sm, ctx):
    assert sm.get_relationship_graph(ctx.market_id) is not None


def test_realtime_token(sm):
    info = sm.get_realtime_token()
    assert {"token", "expiresAt", "supabaseUrl", "anonKey", "channels"} <= set(info)
    assert info["channels"]["user"].startswith("user:")
