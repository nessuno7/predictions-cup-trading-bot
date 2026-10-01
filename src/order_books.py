"""Top of the YES book on Kalshi and Polymarket for Super Market markets.

No third-party dependencies, no API key (both venues' books are public).

    from order_books import OrderBooks
    ob = OrderBooks()
    ob.for_exchange("1077")        # [VenueBook, ...] (0, 1 or 2 venues)
    ob.many(["1077", "959"])       # {exchange_id: [VenueBook, ...]}, bulk calls

Every book is normalized to the YES side in probabilities [0, 1]:
    Kalshi:     bid = best YES bid; ask = 1 - best NO bid (a NO bid at q is a YES
                offer at 1 - q), with that NO bid's size.
    Polymarket: best bid / ask of the YES token's book.
A venue whose book has an empty side is left out. Books are not cached: the fair
value filter wants fresh ones and drops those older than its staleness limit.
Run: python src/order_books.py          (prints every market)
     python src/order_books.py 842      (spot-check one exchange: raw levels, the
                                         parsed top, microprice, venue web pages)
"""
import csv
import json
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
POLYMARKET_CLOB_URL = "https://clob.polymarket.com"
MAP_PATH = Path(__file__).resolve().parents[1] / "data" / "all_markets" / "market_map.csv"
BOOKS_PER_CALL = 100    # Kalshi rejects more tickers per /markets/orderbooks call
DEPTH_WINDOW = 0.02     # near_size counts levels within this of the best bid / ask


@dataclass(frozen=True)
class VenueBook:
    venue: str           # "kalshi" | "polymarket"
    bid: float           # best YES bid
    bid_size: float      # contracts at it
    ask: float           # best YES ask
    ask_size: float
    near_size: float     # contracts within DEPTH_WINDOW of the best bid and ask
    timestamp: float     # time.time() of the book (Polymarket's own, else our fetch)


def load_map(path=MAP_PATH):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _levels(pairs):
    """[(price, size)] as floats, empty levels dropped."""
    out = []
    for price, size in pairs:
        price, size = float(price), float(size)
        if size > 0:
            out.append((price, size))
    return out


def _book(venue, bids, asks, timestamp, window=DEPTH_WINDOW):
    """VenueBook from YES bid / ask levels in any order, or None if a side is empty."""
    if not bids or not asks:
        return None
    bid, bid_size = max(bids)
    ask, ask_size = min(asks)
    window += 1e-9  # a level exactly `window` away still counts despite float error
    near = (sum(s for p, s in bids if p >= bid - window)
            + sum(s for p, s in asks if p <= ask + window))
    return VenueBook(venue, bid, bid_size, ask, ask_size, near, timestamp)


def kalshi_book(orderbook_fp, fetched_at, window=DEPTH_WINDOW):
    """Kalshi {'yes_dollars': [[p, size]], 'no_dollars': [...]} -> VenueBook or None."""
    yes = _levels(orderbook_fp.get("yes_dollars") or [])
    no = _levels(orderbook_fp.get("no_dollars") or [])
    asks = [(round(1 - p, 6), s) for p, s in no]
    return _book("kalshi", yes, asks, fetched_at, window)


def polymarket_book(book, fetched_at, window=DEPTH_WINDOW):
    """Polymarket CLOB book of the YES token -> VenueBook or None."""
    bids = _levels((lv["price"], lv["size"]) for lv in book.get("bids") or [])
    asks = _levels((lv["price"], lv["size"]) for lv in book.get("asks") or [])
    try:
        timestamp = int(book["timestamp"]) / 1000
    except (KeyError, TypeError, ValueError):
        timestamp = fetched_at
    return _book("polymarket", bids, asks, timestamp, window)


def excluded(row, venue):
    """True if the market map excludes `venue` for this market: its resolution rules
    differ from SIG's (column exclude_kalshi / exclude_polymarket, data/check_resolution.py,
    TICKET-023)."""
    return str(row.get(f"exclude_{venue}") or "").strip() in ("1", "true", "True", "yes")


def _keys(cell):
    """A map cell may list several keys separated by ';' (party = sum of its candidates)."""
    return [k.strip() for k in str(cell).split(";") if k.strip()]


def combine(books):
    """Synthetic YES book of "one of these mutually exclusive outcomes wins" (e.g. a party
    from its candidate markets, TICKET-021): buying every leg at its ask buys the union,
    selling every leg at its bid sells it. Size is the thinnest leg, timestamp the oldest.
    None if any leg has no book; a single book is returned as is."""
    if not books or any(b is None for b in books):
        return None
    if len(books) == 1:
        return books[0]
    return VenueBook(books[0].venue, round(sum(b.bid for b in books), 6),
                     min(b.bid_size for b in books), round(sum(b.ask for b in books), 6),
                     min(b.ask_size for b in books), min(b.near_size for b in books),
                     min(b.timestamp for b in books))


class OrderBooks:
    def __init__(self, map_path=MAP_PATH, kalshi_url=KALSHI_BASE_URL,
                 polymarket_url=POLYMARKET_CLOB_URL, timeout=15, window=DEPTH_WINDOW):
        self.kalshi_url = kalshi_url
        self.polymarket_url = polymarket_url
        self.timeout = timeout
        self.window = window
        self.by_exchange = {r["sm_exchange_id"]: r for r in load_map(map_path)}
        self.errors = {}  # venue -> last exception, so a venue being down is visible

    def for_exchange(self, exchange_id):
        return self.many([exchange_id]).get(str(exchange_id), [])

    def many(self, exchange_ids):
        """{exchange_id: [VenueBook]} for the mapped exchanges; a venue that fails
        is skipped (see self.errors) so the other one still counts."""
        rows = [self.by_exchange[str(e)] for e in exchange_ids if str(e) in self.by_exchange]
        out = {r["sm_exchange_id"]: [] for r in rows}
        for venue, column, fetch in (("kalshi", "kalshi_ticker", self._fetch_kalshi),
                                     ("polymarket", "polymarket_token_yes", self._fetch_polymarket)):
            use = [r for r in rows if r.get(column) and not excluded(r, venue)]
            keys = sorted({k for r in use for k in _keys(r[column])})
            try:
                books = fetch(keys) if keys else {}
                self.errors.pop(venue, None)
            except Exception as e:  # noqa: BLE001 - one venue down must not hide the other
                self.errors[venue] = e
                continue
            for r in use:
                book = combine([books.get(k) for k in _keys(r[column])])
                if book:
                    out[r["sm_exchange_id"]].append(book)
        return out

    def _fetch_kalshi(self, tickers):
        """GET /markets/orderbooks?tickers=A&tickers=B -> {ticker: VenueBook}."""
        out = {}
        for i in range(0, len(tickers), BOOKS_PER_CALL):
            query = "&".join(f"tickers={t}" for t in tickers[i:i + BOOKS_PER_CALL])
            data = self._get(f"{self.kalshi_url}/markets/orderbooks?{query}")
            fetched_at = time.time()
            for ob in data.get("orderbooks", []):
                book = kalshi_book(ob.get("orderbook_fp") or {}, fetched_at, self.window)
                if book:
                    out[ob["ticker"]] = book
        return out

    def _fetch_polymarket(self, token_ids):
        """POST /books [{token_id}] -> {token_id: VenueBook}."""
        out = {}
        for i in range(0, len(token_ids), BOOKS_PER_CALL):
            body = [{"token_id": t} for t in token_ids[i:i + BOOKS_PER_CALL]]
            data = self._get(f"{self.polymarket_url}/books", body)
            fetched_at = time.time()
            for ob in data:
                book = polymarket_book(ob, fetched_at, self.window)
                if book:
                    out[ob["asset_id"]] = book
        return out

    def _get(self, url, body=None):
        # Polymarket rejects urllib's default User-Agent.
        headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def spot_check(exchange_id, ob=None):
    """Print, per venue, the raw top levels as the API sends them, the parsed best
    bid / ask with sizes and the microprice, to compare with the venue's website."""
    from fair_value import Params, venue_observation  # here: fair_value imports this module

    ob = ob or OrderBooks()
    row = ob.by_exchange[str(exchange_id)]
    print(f"exchange {exchange_id}: {row['title']}")
    now = time.time()

    ticker = row.get("kalshi_ticker")
    if ticker:
        raw = ob._get(f"{ob.kalshi_url}/markets/orderbooks?tickers={ticker}")["orderbooks"][0]
        fp = raw.get("orderbook_fp") or {}
        print(f"\n  Kalshi {ticker}  https://kalshi.com/markets/{ticker.split('-')[0].lower()}")
        print(f"    raw yes_dollars (last 3, API order): {fp.get('yes_dollars', [])[-3:]}")
        print(f"    raw no_dollars  (last 3, API order): {fp.get('no_dollars', [])[-3:]}")
        _print_top(kalshi_book(fp, now, ob.window), now, venue_observation, Params())

    legs = []
    for token in _keys(row.get("polymarket_token_yes") or ""):
        raw = ob._get(f"{ob.polymarket_url}/books", [{"token_id": token}])[0]
        print(f"\n  Polymarket YES token ...{token[-8:]}  "
              f"https://polymarket.com/event/{row['polymarket_event']}  ({row['polymarket_candidate']})")
        print(f"    raw bids (last 3, API order): {[(l['price'], l['size']) for l in raw['bids'][-3:]]}")
        print(f"    raw asks (last 3, API order): {[(l['price'], l['size']) for l in raw['asks'][-3:]]}")
        legs.append(polymarket_book(raw, now, ob.window))
        _print_top(legs[-1], now, venue_observation, Params())
    if len(legs) > 1:
        print("\n  Polymarket combined (sum of the legs)")
        _print_top(combine(legs), now, venue_observation, Params())


def _print_top(book, now, venue_observation, params):
    if book is None:
        print("    -> dropped: a side is empty")
        return
    print(f"    -> YES bid {book.bid:.4f} x {book.bid_size:,.2f}   "
          f"YES ask {book.ask:.4f} x {book.ask_size:,.2f}")
    obs = venue_observation(book, now, params)
    if isinstance(obs, str):
        print(f"    -> dropped: {obs}")
        return
    micro = obs[3]
    print(f"    -> micro = ({book.bid:.4f}*{book.ask_size:,.2f} + {book.ask:.4f}*{book.bid_size:,.2f})"
          f" / ({book.bid_size:,.2f} + {book.ask_size:,.2f}) = {micro:.4f}"
          f"   (mid {(book.bid + book.ask) / 2:.4f})")


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        spot_check(sys.argv[1])
        sys.exit()
    ob = OrderBooks()
    books = ob.many(list(ob.by_exchange))
    print(f"{'exch':>5}  {'venue':<10} {'bid':>6} {'size':>9}  {'ask':>6} {'size':>9}  title")
    for e in sorted(books, key=int):
        for b in books[e]:
            print(f"{e:>5}  {b.venue:<10} {b.bid:>6.3f} {b.bid_size:>9.1f}  "
                  f"{b.ask:>6.3f} {b.ask_size:>9.1f}  {ob.by_exchange[e]['title']}")
    for venue, err in ob.errors.items():
        print(f"{venue} failed: {err}")
