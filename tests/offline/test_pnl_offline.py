"""Cost basis and P&L per side (TICKET-003)."""
import pytest

import supermarket_client as sc
from executor import ExecutionReport, OrderRequest
from inventory import InventoryManager
from supermarket_client import position_cost, position_costs_by_side


def make_inv(book=None, fv=None):
    inv = InventoryManager(None, state_path=None)
    inv.attach_market(lambda e: (book or {}).get(e, (None, None)),
                      lambda e: (fv or {}).get(e))
    return inv


def fill(inv, oid, ex, side, action, qty, limit, fill_price=None, fid=None):
    req = OrderRequest.place("b", ex, side, action, qty, limit)
    inv.on_report(ExecutionReport("b", "accepted", order_id=oid, request=req, data={}))
    item = {"id": fid or oid, "quantity": qty}
    if fill_price is not None:
        item["price"] = fill_price
    inv.on_report(ExecutionReport("b", "fill", order_id=oid, data=item))


def test_buy_cost_uses_the_fill_price_not_our_limit():
    inv = make_inv()
    fill(inv, "o1", "1", "yes", "buy", 100, 0.45, fill_price=0.40)
    assert inv._cost["1"]["yes"] == pytest.approx(40.0)
    fill(inv, "o2", "1", "no", "buy", 100, 0.45, fill_price=0.50)     # NO at YES 0.50
    assert inv._cost["1"]["no"] == pytest.approx(50.0)
    fill(inv, "o3", "1", "yes", "buy", 10, 0.30)                      # no price: limit
    assert inv._cost["1"]["yes"] == pytest.approx(43.0)


def test_sell_removes_cost_by_shares_and_books_realized():
    inv = make_inv()
    fill(inv, "o1", "1", "yes", "buy", 100, 0.40, fill_price=0.40)
    fill(inv, "o2", "1", "yes", "sell", 25, 0.55, fill_price=0.60)
    assert inv._cost["1"]["yes"] == pytest.approx(30.0)                # 75 x 0.40, not proceeds
    assert inv.realized_pnl("1") == pytest.approx(25 * 0.60 - 10.0)
    fill(inv, "o3", "1", "no", "buy", 50, 0.60, fill_price=0.40)      # NO fill price is per NO share
    fill(inv, "o4", "1", "no", "sell", 50, 0.70, fill_price=0.30)     # (TICKET-056)
    assert inv._cost["1"]["no"] == pytest.approx(0.0)
    assert inv.realized_pnl("1") == pytest.approx(5.0 + 50 * 0.30 - 20.0)
    assert inv.realized_pnl() == inv.realized_pnl("1")


def test_unrealized_at_best_bid_and_locked_pairs():
    inv = make_inv(book={"1": (0.55, 0.60)})
    fill(inv, "o1", "1", "yes", "buy", 100, 0.40, fill_price=0.40)    # cost 40
    fill(inv, "o2", "1", "no", "buy", 60, 0.50, fill_price=0.50)      # cost 30 (0.50 each)
    pnl = inv.pnl("1")
    # YES at the bid 0.55: 55 - 40; NO at 1 - ask = 0.40: 24 - 30
    assert pnl["unrealized"] == pytest.approx(15.0 - 6.0)
    # 60 pairs pay 1 each; a pair cost 0.40 + 0.50
    assert pnl["locked"] == pytest.approx(60 * (1 - 0.90))
    assert make_inv().pnl("1")["unrealized"] == 0.0
    inv.book = lambda e: (None, None)
    assert inv.pnl("1")["unrealized"] is None


def test_remaining_edge_and_convergence():
    inv = make_inv(book={"1": (0.48, 0.52), "2": (0.48, 0.52)}, fv={"1": 0.56, "2": 0.505})
    assert inv.remaining_edge("1") is None                            # flat
    inv._pos["1"] = {"yes": 10.0, "no": 0.0}
    inv._pos["2"] = {"yes": 0.0, "no": 10.0}
    assert inv.remaining_edge("1") == pytest.approx(0.06)
    assert inv.remaining_edge("2") == pytest.approx(-0.005)          # NO: mid - fv
    assert inv.converged("1") is False and inv.converged("2") is True
    # NO edge per SUSQie: (price - r) / (1 - price)
    assert inv.remaining_edge_per_capital("2", r=0.40, price=0.50) == pytest.approx(0.2)
    assert inv.remaining_edge_per_capital("1", r=0.60, price=0.50) == pytest.approx(0.2)


def test_rest_cost_from_lots_then_cost_basis_then_avg_cost():
    lots = {"quantity": 5, "lots": [{"side": "yes", "quantity": 10, "entryPrice": 0.4},
                                    {"side": "no", "quantity": 5, "entryPrice": 0.7}]}
    assert position_costs_by_side(lots) == {"yes": pytest.approx(4.0), "no": pytest.approx(3.5)}
    assert position_cost(lots) == pytest.approx(7.5)
    assert position_costs_by_side({"quantity": -10, "costBasis": 6}) == {"no": 6.0}
    assert position_costs_by_side({"quantity": -10, "avgCost": 0.6}) == {"no": pytest.approx(6)}
    assert position_costs_by_side({"quantity": 3}) is None
    bad = {"quantity": 3, "costBasis": 1.2, "lots": [{"side": "maybe"}]}
    assert position_costs_by_side(bad) == {"yes": 1.2}               # lots unusable


def test_field_names_live_in_one_mapping(monkeypatch):
    monkeypatch.setitem(sc.POSITION_FIELDS, "cost_basis", ("totalCost",))
    assert position_costs_by_side({"quantity": 2, "totalCost": 1.0}) == {"yes": 1.0}
    assert sc.FILL_FIELDS["price"][0] == "price"


async def test_sync_reads_the_cost_through_position_cost():
    class SM:
        def get_positions(self, slug=None):
            return {"positions": [
                {"exchangeId": "1", "quantity": 10,
                 "lots": [{"side": "yes", "quantity": 10, "entryPrice": 0.3}]},
                {"exchangeId": "2", "quantity": -4, "avgCost": 0.25}]}

        def get_open_orders(self, **kw):
            return []
    inv = InventoryManager(SM(), state_path=None)
    await inv.sync()
    assert inv._cost["1"]["yes"] == pytest.approx(3.0)
    assert inv._cost["2"]["no"] == pytest.approx(1.0)
    assert inv.committed_capital() == pytest.approx(4.0)


def test_realized_pnl_survives_a_restart(tmp_path):
    path = tmp_path / "inv.pkl"
    inv = InventoryManager(None, state_path=path)
    fill(inv, "o1", "1", "yes", "buy", 10, 0.4, fill_price=0.4)
    fill(inv, "o2", "1", "yes", "sell", 10, 0.5, fill_price=0.5)
    assert InventoryManager(None, state_path=path).realized_pnl("1") == pytest.approx(1.0)


def test_no_prices_flip_at_the_api_boundary():
    # TICKET-056: live, a NO order's price / priceLimit and a NO fill's price are per NO share.
    from supermarket_client import SuperMarket, wire_price
    from inventory import _parse_order
    body = SuperMarket.__new__(SuperMarket)._order_body("1", "no", "buy", 1, 0.995, "t")
    assert body["price"] == 0.005
    assert SuperMarket.__new__(SuperMarket)._order_body("1", "yes", "buy", 1, 0.995, "t")["price"] == 0.995
    assert wire_price(1, "no", "buy") == 1 and wire_price(None, "no") is None
    row = {"id": 7, "exchangeId": "1", "side": "no", "action": "buy", "quantity": 1,
           "priceLimit": 0.005, "open": True}
    assert _parse_order(row)["price"] == 0.995
