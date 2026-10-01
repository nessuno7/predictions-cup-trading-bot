"""fair_value / order_books with hand-made books, no network."""
import math

import pytest

from fair_value import (Estimate, FairValue, FilterState, Params, estimate, logit, sigmoid,
                        venue_observation)
from order_books import OrderBooks, VenueBook, kalshi_book, polymarket_book

NOW = 1_000_000.0


def book(bid, ask, bid_size=100.0, ask_size=100.0, venue="kalshi", ts=NOW, near=None):
    near = bid_size + ask_size if near is None else near
    return VenueBook(venue, bid, bid_size, ask, ask_size, near, ts)


# ---------------------------------------------------------------- order_books parsers

def test_kalshi_no_bid_becomes_yes_ask():
    ob = {"yes_dollars": [["0.5800", "10.00"], ["0.6000", "7.00"]],
          "no_dollars": [["0.3500", "3.00"], ["0.3800", "5.00"]]}
    b = kalshi_book(ob, NOW)
    assert (b.bid, b.bid_size) == (0.60, 7.0)
    assert b.ask == pytest.approx(0.62) and b.ask_size == 5.0
    assert b.near_size == 7 + 10 + 5  # the YES ask at 0.65 is 3¢ away


def test_polymarket_levels_in_any_order_and_own_timestamp():
    ob = {"bids": [{"price": "0.01", "size": "900"}, {"price": "0.40", "size": "20"}],
          "asks": [{"price": "0.99", "size": "900"}, {"price": "0.42", "size": "30"}],
          "timestamp": "1790801285133"}
    b = polymarket_book(ob, NOW)
    assert (b.bid, b.bid_size, b.ask, b.ask_size) == (0.40, 20.0, 0.42, 30.0)
    assert b.timestamp == pytest.approx(1790801285.133)


def test_empty_side_means_no_book():
    assert kalshi_book({"yes_dollars": [["0.5", "1"]], "no_dollars": []}, NOW) is None
    assert polymarket_book({"bids": [], "asks": [{"price": "0.5", "size": "1"}]}, NOW) is None


def test_one_venue_down_keeps_the_other(tmp_path):
    path = tmp_path / "map.csv"
    path.write_text("sm_exchange_id,kalshi_ticker,polymarket_token_yes\n959,K-1,tok1\n",
                    encoding="utf-8")
    ob = OrderBooks(map_path=path)
    ob._fetch_kalshi = lambda keys: {"K-1": book(0.5, 0.52)}

    def down(keys):
        raise OSError("polymarket down")
    ob._fetch_polymarket = down
    got = ob.many(["959", "unmapped"])
    assert [b.venue for b in got["959"]] == ["kalshi"]
    assert "unmapped" not in got
    assert "polymarket" in ob.errors


def test_excluded_venue_is_not_fetched(tmp_path):
    # TICKET-023: a venue whose resolution rules differ from SIG's never reaches the fv
    path = tmp_path / "map.csv"
    path.write_text("sm_exchange_id,kalshi_ticker,polymarket_token_yes,exclude_kalshi,"
                    "exclude_polymarket\n959,K-1,tok1,1,\n960,K-2,tok2,1,1\n", encoding="utf-8")
    ob = OrderBooks(map_path=path)
    asked = {}

    def fetch(venue):
        def f(keys):
            asked[venue] = keys
            return {k: book(0.5, 0.52, venue=venue) for k in keys}
        return f
    ob._fetch_kalshi, ob._fetch_polymarket = fetch("kalshi"), fetch("polymarket")
    got = ob.many(["959", "960"])
    assert [b.venue for b in got["959"]] == ["polymarket"]
    assert got["960"] == []
    assert asked == {"polymarket": ["tok1"]}


def test_a_party_is_the_sum_of_its_candidate_markets(tmp_path):
    # TICKET-021: Alaska on Polymarket only has candidate markets; R = Wilson + Bronson
    path = tmp_path / "map.csv"
    path.write_text("sm_exchange_id,kalshi_ticker,polymarket_token_yes\n"
                    "368,,tokD\n369,,tokW;tokB\n370,,tokW;tokX\n", encoding="utf-8")
    ob = OrderBooks(map_path=path)
    asked = []

    def fetch(keys):
        asked.extend(keys)
        return {"tokD": book(0.78, 0.79, venue="polymarket"),
                "tokW": book(0.19, 0.20, bid_size=50, ask_size=80, venue="polymarket", ts=NOW),
                "tokB": book(0.01, 0.02, bid_size=500, ask_size=30, venue="polymarket",
                             ts=NOW - 5)}
    ob._fetch_polymarket = fetch
    got = ob.many(["368", "369", "370"])
    assert sorted(asked) == ["tokB", "tokD", "tokW", "tokX"]
    assert got["368"][0].bid == 0.78
    r = got["369"][0]
    assert (r.bid, r.ask) == (pytest.approx(0.20), pytest.approx(0.22))
    assert (r.bid_size, r.ask_size, r.timestamp) == (50, 30, NOW - 5)
    assert got["370"] == []          # a leg without a book: no combined book


# ---------------------------------------------------------------- one venue

def test_microprice_leans_away_from_the_heavy_side():
    # Much more size on the bid -> buyers queued -> price closer to the ask.
    x, spread, w, micro = venue_observation(book(0.40, 0.42, bid_size=300, ask_size=100), NOW, Params())
    assert micro == pytest.approx((0.40 * 100 + 0.42 * 300) / 400)
    assert spread == pytest.approx(logit(0.42) - logit(0.40))
    assert w == pytest.approx(1 / spread ** 2)
    assert x == pytest.approx(logit(micro))


def test_stale_and_bad_books_are_dropped():
    p = Params(stale_after=60)
    assert venue_observation(book(0.4, 0.42, ts=NOW - 61), NOW, p).startswith("stale")
    assert venue_observation(book(0.42, 0.42), NOW, p) == "bad book"
    assert venue_observation(book(0.4, 0.42, bid_size=0), NOW, p) == "bad book"


def test_clipped_book_weight_is_capped():
    x, spread, w, _ = venue_observation(book(0.995, 0.998), NOW, Params())
    assert spread == Params().min_logit_spread
    assert x == pytest.approx(logit(0.99))


def test_trust_and_depth_scale_the_weight():
    p = Params(depth_target=400, trust={"kalshi": 1.0, "polymarket": 0.5})
    _, spread, w, _ = venue_observation(book(0.4, 0.42, venue="polymarket", near=200), NOW, p)
    assert w == pytest.approx(0.5 * 0.5 / spread ** 2)


# ---------------------------------------------------------------- filter

def test_first_call_starts_from_the_observation():
    state = FilterState()
    est = estimate([book(0.59, 0.61)], state, now=NOW)
    assert isinstance(est, Estimate)
    assert est.fv_prob == pytest.approx(0.60)
    assert state.x == pytest.approx(logit(0.60)) and state.P == pytest.approx(est.diagnostics["R"])
    lo, hi = est.uncertainty
    assert lo < 0.60 < hi


def test_tighter_venue_gets_more_weight():
    est = estimate([book(0.58, 0.62), book(0.64, 0.65, venue="polymarket")], FilterState(), now=NOW)
    assert 0.645 - 0.02 < est.fv_prob < 0.645  # much nearer to the 1¢ book than the 4¢ one


def test_small_move_is_smoothed_big_move_is_a_jump():
    p = Params(q=1e-6)
    state = FilterState()
    estimate([book(0.59, 0.61)], state, now=NOW, params=p)
    small = estimate([book(0.60, 0.62)], state, now=NOW + 15, params=p)
    assert 0.60 < small.fv_prob < 0.61 and not small.diagnostics["jump"]

    big = estimate([book(0.79, 0.81)], state, now=NOW + 30, params=p)
    assert big.diagnostics["jump"]
    assert big.fv_prob == pytest.approx(0.80, abs=0.01)


def test_no_venue_returns_previous_with_more_variance():
    p = Params(q=1e-4)
    state = FilterState()
    first = estimate([book(0.59, 0.61)], state, now=NOW, params=p)
    P0 = state.P
    later = estimate([book(0.59, 0.61, ts=NOW)], state, now=NOW + 100, params=p)  # stale book
    assert later.diagnostics["stale"]
    assert later.fv_prob == pytest.approx(first.fv_prob)
    assert state.P == pytest.approx(P0 + 1e-4 * 100)
    assert later.uncertainty[1] - later.uncertainty[0] > first.uncertainty[1] - first.uncertainty[0]


def test_nothing_ever_seen_is_none():
    est = estimate([], FilterState(), now=NOW)
    assert est.fv_prob is None and est.uncertainty is None and est.diagnostics["stale"]


# ---------------------------------------------------------------- FairValue

class FakeBooks:
    def __init__(self, books):
        self.books = books

    def many(self, exchange_ids):
        return {str(e): self.books[str(e)] for e in exchange_ids if str(e) in self.books}


def test_fair_value_keeps_a_state_per_exchange():
    import time
    fv = FairValue(FakeBooks({"959": [book(0.59, 0.61, ts=time.time())],
                              "1077": [book(0.09, 0.11, ts=time.time())]}))
    assert fv.many(["959", 1077, "x"]) == {"959": pytest.approx(0.60),
                                          "1077": pytest.approx(0.10, abs=1e-3), "x": None}
    assert fv(959) == pytest.approx(0.60)
    assert set(fv.states) == {"959", "1077", "x"}
    assert sigmoid(fv.states["959"].x) == pytest.approx(0.60)
    assert not math.isnan(fv.states["1077"].P)


# ---------------------------------------------------------------- microprice audit (TICKET-024)

def micro_of(b):
    return venue_observation(b, NOW, Params())[3]


@pytest.mark.parametrize("bid_size, ask_size, expected", [
    (100, 300, 0.41),  # more size on the ask -> leans toward the bid
    (300, 100, 0.43),  # more size on the bid -> leans toward the ask
    (100, 100, 0.42),  # equal sizes -> the mid
])
def test_microprice_weights_each_price_by_the_opposite_size(bid_size, ask_size, expected):
    assert micro_of(book(0.40, 0.44, bid_size, ask_size)) == pytest.approx(expected)


def test_kalshi_raw_book_to_microprice():
    # Best YES bid 40¢ x 100, best NO bid 56¢ x 300 -> YES ask 0.44 x 300 -> 0.41.
    ob = {"yes_dollars": [["0.3800", "999.00"], ["0.4000", "100.00"]],
          "no_dollars": [["0.5000", "777.00"], ["0.5600", "300.00"]]}
    b = kalshi_book(ob, NOW)
    assert (b.bid, b.bid_size) == (0.40, 100.0)
    assert b.ask == pytest.approx(0.44)
    assert b.ask_size == 300.0  # the NO bid's size, not the YES bid's
    assert micro_of(b) == pytest.approx(0.41)


@pytest.mark.parametrize("order", [lambda xs: xs, lambda xs: xs[::-1]])
def test_best_is_highest_bid_and_lowest_ask_whatever_the_api_order(order):
    # Polymarket sends bids ascending and asks descending (best last); Kalshi sends
    # both sides ascending. The parsers must not rely on either.
    bids = [{"price": "0.38", "size": "50"}, {"price": "0.40", "size": "100"}]
    asks = [{"price": "0.47", "size": "50"}, {"price": "0.44", "size": "300"}]
    b = polymarket_book({"bids": order(bids), "asks": order(asks)}, NOW)
    assert (b.bid, b.bid_size, b.ask, b.ask_size) == (0.40, 100.0, 0.44, 300.0)
    k = kalshi_book({"yes_dollars": order([["0.38", "50"], ["0.40", "100"]]),
                     "no_dollars": order([["0.53", "50"], ["0.56", "300"]])}, NOW)
    assert (k.bid, k.bid_size, k.ask_size) == (0.40, 100.0, 300.0)
    assert k.ask == pytest.approx(0.44)


def test_prices_are_probabilities_not_cents():
    # Both APIs send dollars ("0.4000"); a book in cents would fail 0 < bid < ask < 1.
    assert venue_observation(book(40, 44), NOW, Params()) == "bad book"


def test_zero_size_level_is_not_the_best():
    # A level with no size is not a real quote: the next real one is the best.
    b = polymarket_book({"bids": [{"price": "0.41", "size": "0"}, {"price": "0.40", "size": "100"}],
                         "asks": [{"price": "0.44", "size": "300"}]}, NOW)
    assert (b.bid, b.bid_size) == (0.40, 100.0)


@pytest.mark.parametrize("raw", [
    {"bids": [], "asks": [{"price": "0.44", "size": "300"}]},                 # empty bid side
    {"bids": [{"price": "0.40", "size": "100"}], "asks": []},                 # empty ask side
    {"bids": [{"price": "0.40", "size": "0"}], "asks": [{"price": "0.44", "size": "300"}]},  # zero size
    {},                                                                       # nothing at all
])
def test_empty_or_zero_size_side_drops_the_venue(raw):
    assert polymarket_book(raw, NOW) is None
    # ...and the other venue still gives the estimate.
    est = estimate([book(0.40, 0.44)], FilterState(), now=NOW)
    assert est.fv_prob == pytest.approx(0.42, abs=1e-3)


@pytest.mark.parametrize("bad, reason", [
    (book(0.44, 0.40, venue="polymarket"), "bad book"),              # crossed
    (book(0.42, 0.42, venue="polymarket"), "bad book"),              # locked
    (book(0.40, 0.44, bid_size=0, venue="polymarket"), "bad book"),  # zero size that got through
    (book(0.40, 0.44, ask_size=0, venue="polymarket"), "bad book"),
])
def test_crossed_locked_or_zero_size_book_is_dropped_not_crashed(bad, reason):
    est = estimate([book(0.40, 0.44), bad], FilterState(), now=NOW)
    assert est.diagnostics["venues"]["polymarket"] == {"dropped": reason}
    assert est.fv_prob == pytest.approx(0.42, abs=1e-3)
    alone = estimate([bad], FilterState(), now=NOW)
    assert alone.fv_prob is None and alone.diagnostics["stale"]


def test_crossed_kalshi_raw_book_is_dropped():
    # YES bid 0.50 and NO bid 0.56 -> YES ask 0.44 < bid.
    b = kalshi_book({"yes_dollars": [["0.50", "10"]], "no_dollars": [["0.56", "10"]]}, NOW)
    assert venue_observation(b, NOW, Params()) == "bad book"
