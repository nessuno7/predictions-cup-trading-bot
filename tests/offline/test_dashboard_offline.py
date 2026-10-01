"""Dashboard liquidation math and snapshot with a fake client."""
import json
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


STATE = {
    "time": "2026-10-01T16:00:00Z", "cash": 1000,
    "tournament": {"name": "T", "status": "active", "initialBalance": 1000},
    "positions": [
        {"exchangeId": "1", "title": "A", "side": "yes", "shares": 10, "costBasis": 4.0,
         "bid": 0.45, "ask": 0.50, "fv": 0.5},
        {"exchangeId": "2", "title": "B", "side": "no", "shares": 4, "costBasis": 2.4,
         "bid": 0.45, "ask": 0.50, "fv": 0.4},
        {"exchangeId": "3", "title": "no book", "side": "yes", "shares": 5, "costBasis": 1.0,
         "bid": None, "ask": None},
    ],
}


def write_state(tmp_path, state=STATE):
    path = tmp_path / "bot_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_snapshot_values_positions_at_best_exit_from_state_file(tmp_path):
    p = Portfolio(write_state(tmp_path), snapshot_path=tmp_path / "snap.jsonl")
    snap = p.snapshot()
    a, b, c = sorted(snap["positions"], key=lambda r: r["title"])
    assert a["side"] == "yes" and a["value"] == pytest.approx(10 * 0.45)
    assert b["side"] == "no" and b["value"] == pytest.approx(4 * 0.50)
    assert b["pnl"] == pytest.approx(2.0 - 2.4)
    assert b["fairValue"] == pytest.approx(0.6)
    assert c["title"] == "no book" and c["value"] == 0 and c["unfilled"] == 5
    assert snap["value"] == pytest.approx(1000 + a["value"] + b["value"])


def test_refresh_computes_gains_and_saves_snapshot(tmp_path):
    path = tmp_path / "snap.jsonl"
    p = Portfolio(write_state(tmp_path), snapshot_path=path)
    p.refresh()
    s = p.state
    assert s["error"] is None
    assert s["totalChange"] == pytest.approx(s["value"] - 1000)
    assert s["series"][-1]["src"] == "liquidation"
    assert len(path.read_text().splitlines()) == 1


def test_dashboard_never_calls_the_api():
    import dashboard
    src = open(dashboard.__file__, encoding="utf-8").read()
    assert "supermarket_client" not in src and "SuperMarket" not in src


def test_missing_state_file_is_an_error_not_a_crash(tmp_path):
    p = Portfolio(tmp_path / "missing.json", snapshot_path=tmp_path / "snap.jsonl")
    p.refresh()
    assert p.state["error"]
