"""fair_value with a fake KalshiQuotes."""
from types import SimpleNamespace

import pytest

from fair_value import FairValue, kalshi_price


def quote(yes_bid=None, yes_ask=None, last=None):
    mid = None if yes_bid is None or yes_ask is None else (yes_bid + yes_ask) / 2
    return SimpleNamespace(yes_bid=yes_bid, yes_ask=yes_ask, last=last, yes_mid=mid)


class FakeKalshi:
    def __init__(self, quotes):
        self.quotes = quotes

    def for_exchange(self, exchange_id):
        return self.quotes.get(str(exchange_id))

    def many(self, exchange_ids):
        return {str(e): self.quotes[str(e)] for e in exchange_ids if str(e) in self.quotes}


def test_mid_when_both_sides():
    assert kalshi_price(quote(0.59, 0.61, last=0.7)) == pytest.approx(0.60)


def test_last_when_a_side_is_empty():
    assert kalshi_price(quote(None, 0.03, last=0.02)) == 0.02


def test_none_when_nothing_known():
    assert kalshi_price(quote()) is None
    assert kalshi_price(None) is None


def test_fair_value_by_exchange():
    fv = FairValue(FakeKalshi({"959": quote(0.59, 0.61), "1077": quote(None, None, 0.1)}))
    assert fv("959") == pytest.approx(0.60)
    assert fv(959) == pytest.approx(0.60)
    assert fv("unknown") is None
    assert fv.many(["959", 1077, "x"]) == {"959": pytest.approx(0.60), "1077": 0.1, "x": None}
