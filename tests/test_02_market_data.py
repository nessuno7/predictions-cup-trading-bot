"""Read-only market discovery and pricing."""
from helpers import data_of


def test_list_markets_shape(sm, ctx):
    page = sm.list_markets(limit=5, tournament_id=ctx.tournament_id)
    assert isinstance(page["data"], list) and len(page["data"]) <= 5
    assert "hasMore" in page["pagination"]
    for m in page["data"]:
        assert {"id", "title", "status", "exchanges"} <= set(m)


def test_iter_markets_paginates_without_duplicates(sm, ctx):
    ids = [m["id"] for m in sm.iter_markets(status="any", tournament_id=ctx.tournament_id,
                                            max_items=150)]
    assert len(ids) == len(set(ids))
    assert len(ids) <= 150


def test_get_market_matches_listing(sm, ctx):
    m = data_of(sm.get_market(ctx.market_id))
    assert str(m["id"]) == ctx.market_id
    assert any(str(e["id"]) == ctx.exchange_id for e in m["exchanges"])


def test_market_orderbook(sm, ctx):
    book = sm.get_market_orderbook(ctx.market_id, depth=5)
    assert isinstance(book["exchanges"], list) and book["exchanges"]
    for ex in book["exchanges"]:
        for lvl in ex["bids"] + ex["asks"]:
            assert 0 <= lvl["price"] <= 1 and lvl["quantity"] > 0


def test_market_nodes(sm, ctx):
    nodes = sm.get_market_nodes(ctx.market_id)
    assert "root" in nodes


def test_exchange_price(sm, ctx):
    price = sm.get_price(ctx.exchange_id)
    assert isinstance(price, dict) and price


def test_prices_for_several_exchanges(sm, ctx):
    ids = [str(e["id"]) for e in ctx.market["exchanges"]][:3]
    assert sm.get_prices(ids)


def test_exchange_orderbook_and_best_bid_ask(sm, ctx):
    bid, ask = sm.get_best_bid_ask(ctx.exchange_id)
    for p in (bid, ask):
        assert p is None or 0 <= p <= 1
    if bid is not None and ask is not None:
        assert bid <= ask


def test_price_history(sm, ctx):
    hist = sm.get_price_history(ctx.exchange_id, limit=10)
    assert isinstance(hist, (dict, list))


def test_trades(sm, ctx):
    trades = sm.get_trades(ctx.exchange_id, limit=10)
    assert isinstance(trades, (dict, list))


def test_list_exchanges(sm, ctx):
    assert sm.list_exchanges(limit=5, tournamentId=ctx.tournament_id)
