"""KalshiQuotes with the Kalshi HTTP call faked out."""
import csv

import pytest

from kalshi_quotes import KalshiQuotes

ROWS = [
    {"sm_market_id": "388", "sm_exchange_id": "1077", "title": "RI Senate R",
     "kalshi_ticker": "SENATERI-26-R"},
    {"sm_market_id": "270", "sm_exchange_id": "959", "title": "ME Senate D",
     "kalshi_ticker": "SENATEME-26-D"},
    {"sm_market_id": "999", "sm_exchange_id": "2000", "title": "unmatched",
     "kalshi_ticker": ""},
]
MARKETS = {
    "SENATEME-26-D": {"ticker": "SENATEME-26-D", "yes_bid_dollars": "0.5900",
                      "yes_ask_dollars": "0.6000", "no_bid_dollars": "0.4000",
                      "no_ask_dollars": "0.4100", "last_price_dollars": "0.6000",
                      "status": "active"},
    "SENATERI-26-R": {"ticker": "SENATERI-26-R", "yes_bid_dollars": "0.0000",
                      "yes_ask_dollars": "0.0300", "no_bid_dollars": "0.9700",
                      "no_ask_dollars": "0.0000", "status": "active"},
}


@pytest.fixture
def kq(tmp_path):
    path = tmp_path / "market_map.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(ROWS[0]))
        writer.writeheader()
        writer.writerows(ROWS)
    k = KalshiQuotes(map_path=path, ttl=60)
    k.calls = []

    def fake_fetch(tickers):
        k.calls.append(list(tickers))
        return {t: MARKETS[t] for t in tickers if t in MARKETS}
    k._fetch_markets = fake_fetch
    return k


def test_quote_by_exchange_and_market(kq):
    q = kq.for_exchange("959")
    assert (q.yes_bid, q.yes_ask, q.no_bid, q.no_ask) == (0.59, 0.60, 0.40, 0.41)
    assert q.yes_mid == pytest.approx(0.595) and q.no_mid == pytest.approx(0.405)
    assert kq.for_market(270) == q  # int ids work too, and the cache is reused
    assert len(kq.calls) == 1


def test_empty_side_is_none(kq):
    q = kq.for_exchange("1077")
    assert q.yes_bid is None and q.no_ask is None and q.yes_mid is None
    assert q.yes_ask == 0.03


def test_unmatched_market_is_none(kq):
    assert kq.for_exchange("2000") is None
    assert kq.for_market("12345") is None


def test_all_uses_one_call(kq):
    quotes = kq.all()
    assert set(quotes) == {"1077", "959"}
    assert kq.calls == [["SENATEME-26-D", "SENATERI-26-R"]]


def test_stale_cache_refetches(kq):
    kq.ttl = 0
    kq.for_exchange("959")
    kq.for_exchange("959")
    assert len(kq.calls) == 2


def test_ticker_missing_on_kalshi(kq):
    kq.by_exchange["959"] = dict(ROWS[1], kalshi_ticker="GONE-26-D")
    q = kq.for_exchange("959")
    assert q.status == "missing" and q.yes_bid is None
