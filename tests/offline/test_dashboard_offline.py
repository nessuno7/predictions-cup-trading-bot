"""Dashboard liquidation math and snapshot with a fake client."""
from datetime import datetime

import pytest

from dashboard import Portfolio, best_exit_price, day_open, sell_proceeds

BOOK = {"bids": [{"price": 0.40, "quantity": 10}, {"price": 0.45, "quantity": 5}],
        "asks": [{"price": 0.55, "quantity": 5}, {"price": 0.50, "quantity": 10}]}


def test_sell_yes_walks_bids_best_first():
    proceeds, filled = sell_proceeds(BOOK, "yes", 8)
    assert filled == 8
    assert proceeds == pytest.approx(5 * 0.45 + 3 * 0.40)


def test_sell_no_lifts_yes_asks():
    proceeds, filled = sell_proceeds(BOOK, "no", 12)
    assert filled == 12
    assert proceeds == pytest.approx(10 * 0.50 + 2 * 0.45)


def test_thin_book_leaves_unfilled_shares():
    proceeds, filled = sell_proceeds(BOOK, "yes", 20)
    assert filled == 15
    assert proceeds == pytest.approx(5 * 0.45 + 10 * 0.40)
    assert sell_proceeds({"bids": []}, "yes", 3) == (0.0, 0)


def test_best_exit_price():
    assert best_exit_price(BOOK, "yes") == 0.45
    assert best_exit_price(BOOK, "no") == pytest.approx(0.50)
    assert best_exit_price({}, "no") is None


def test_day_open_uses_last_point_before_midnight():
    now = datetime(2026, 10, 5, 15, 0).astimezone()
    iso = lambda h, d=5: datetime(2026, 10, d, h, 0).astimezone().isoformat()
    series = [{"t": iso(20, 4), "v": 100}, {"t": iso(23, 4), "v": 110},
              {"t": iso(9), "v": 120}]
    assert day_open(series, now) == 110
    assert day_open(series[2:], now) == 120
    assert day_open([], now) is None


class FakeClient:
    tournament_id = None

    def get_tournament(self, slug):
        return {"id": "t1", "name": "T", "status": "active", "myBalance": 1000,
                "initialBalance": 1000, "currencyName": "X"}

    def get_positions(self, slug=None):
        return {"positions": [
            {"exchangeId": "1", "marketTitle": "A", "quantity": 10, "costBasis": 4.0},
            {"exchangeId": "2", "marketTitle": "B", "quantity": -4, "costBasis": 2.4},
            {"exchangeId": "3", "marketTitle": "settled", "quantity": 5, "settled": True},
        ]}

    def get_orderbook(self, exchange_id, depth=None):
        return {"data": BOOK}

    def get(self, path, **params):
        return {"data": [{"time": "2026-10-01T16:00:00Z", "totalValue": 1000}]}


def test_snapshot_values_positions_at_liquidation(tmp_path):
    p = Portfolio("s", snapshot_path=tmp_path / "snap.jsonl", client=FakeClient())
    snap = p.snapshot()
    a, b = sorted(snap["positions"], key=lambda r: r["title"])
    assert a["side"] == "yes" and a["value"] == pytest.approx(5 * 0.45 + 5 * 0.40)
    assert b["side"] == "no" and b["value"] == pytest.approx(4 * 0.50)
    assert b["pnl"] == pytest.approx(2.0 - 2.4)
    assert snap["value"] == pytest.approx(1000 + a["value"] + b["value"])


def test_refresh_computes_gains_and_saves_snapshot(tmp_path):
    path = tmp_path / "snap.jsonl"
    p = Portfolio("s", snapshot_path=path, client=FakeClient())
    p.refresh()
    s = p.state
    assert s["error"] is None
    assert s["totalChange"] == pytest.approx(s["value"] - 1000)
    assert s["series"][-1]["src"] == "liquidation"
    assert len(path.read_text().splitlines()) == 1
