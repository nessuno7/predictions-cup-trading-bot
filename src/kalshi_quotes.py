"""Kalshi YES/NO quotes for Super Market markets, via data/all_markets/market_map.csv.

No third-party dependencies, no API key (Kalshi's market data is public).

    from kalshi_quotes import KalshiQuotes
    kq = KalshiQuotes()
    kq.for_exchange("1077")       # Super Market exchange id -> KalshiQuote
    kq.for_market("388")          # Super Market market id   -> KalshiQuote
    kq.all()                      # {sm_exchange_id: KalshiQuote}, one bulk fetch

Prices are in dollars in [0, 1], like Super Market's. The YES of a Super Market
market is the YES of its Kalshi ticker (both are "party X wins"), so the quotes
compare directly: Kalshi yes_ask < our best bid -> buy on Kalshi / sell here, etc.
Quotes are cached for `ttl` seconds so a bot can call this in a loop.
Run: python src/kalshi_quotes.py  (prints every market)
"""
import csv
import json
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
MAP_PATH = Path(__file__).resolve().parents[1] / "data" / "all_markets" / "market_map.csv"
TICKERS_PER_CALL = 100


@dataclass(frozen=True)
class KalshiQuote:
    sm_market_id: str
    sm_exchange_id: str
    title: str
    kalshi_ticker: str
    yes_bid: float | None      # best price someone pays for YES
    yes_ask: float | None      # best price you can buy YES at
    no_bid: float | None
    no_ask: float | None
    last: float | None
    yes_bid_size: float | None  # contracts at the best bid / ask
    yes_ask_size: float | None
    status: str                 # Kalshi market status, "active" when tradeable
    updated_time: str           # Kalshi's last update of the market
    fetched_at: float           # time.time() of our fetch

    @property
    def yes_mid(self):
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return (self.yes_bid + self.yes_ask) / 2

    @property
    def no_mid(self):
        mid = self.yes_mid
        return None if mid is None else 1 - mid


def load_map(path=MAP_PATH):
    """Rows of data/all_markets/market_map.csv that have a Kalshi ticker."""
    with open(path, newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row.get("kalshi_ticker")]


def _price(value):
    """Kalshi sends '0.5900'; an empty side comes back as 0 (or missing) -> None."""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


class KalshiQuotes:
    def __init__(self, map_path=MAP_PATH, ttl=2.0, base_url=KALSHI_BASE_URL, timeout=15):
        self.base_url = base_url
        self.ttl = ttl
        self.timeout = timeout
        self.rows = load_map(map_path)
        self.by_exchange = {r["sm_exchange_id"]: r for r in self.rows}
        self.by_market = {r["sm_market_id"]: r for r in self.rows}
        self._cache = {}  # kalshi ticker -> (fetched_at, raw market dict)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ public

    def for_exchange(self, exchange_id):
        """Quote for a Super Market exchange id, or None if it has no Kalshi match."""
        row = self.by_exchange.get(str(exchange_id))
        return self._quotes([row])[0] if row else None

    def for_market(self, market_id):
        """Quote for a Super Market market id, or None if it has no Kalshi match."""
        row = self.by_market.get(str(market_id))
        return self._quotes([row])[0] if row else None

    def many(self, exchange_ids):
        """{exchange_id: KalshiQuote} for several exchanges in one Kalshi call."""
        rows = [self.by_exchange[str(e)] for e in exchange_ids if str(e) in self.by_exchange]
        return {q.sm_exchange_id: q for q in self._quotes(rows)}

    def all(self):
        """{sm_exchange_id: KalshiQuote} for every mapped market."""
        return {q.sm_exchange_id: q for q in self._quotes(self.rows)}

    # ------------------------------------------------------------------ internals

    def _quotes(self, rows):
        self._refresh([r["kalshi_ticker"] for r in rows])
        out = []
        for r in rows:
            fetched_at, m = self._cache.get(r["kalshi_ticker"], (time.time(), {}))
            out.append(KalshiQuote(
                sm_market_id=r["sm_market_id"], sm_exchange_id=r["sm_exchange_id"],
                title=r["title"], kalshi_ticker=r["kalshi_ticker"],
                yes_bid=_price(m.get("yes_bid_dollars")),
                yes_ask=_price(m.get("yes_ask_dollars")),
                no_bid=_price(m.get("no_bid_dollars")),
                no_ask=_price(m.get("no_ask_dollars")),
                last=_price(m.get("last_price_dollars")),
                yes_bid_size=_price(m.get("yes_bid_size_fp")),
                yes_ask_size=_price(m.get("yes_ask_size_fp")),
                status=m.get("status", "missing"),
                updated_time=m.get("updated_time", ""),
                fetched_at=fetched_at,
            ))
        return out

    def _refresh(self, tickers):
        """Fetch the tickers whose cached quote is older than ttl."""
        now = time.time()
        with self._lock:
            stale = sorted({t for t in tickers
                            if now - self._cache.get(t, (0, None))[0] >= self.ttl})
            for i in range(0, len(stale), TICKERS_PER_CALL):
                chunk = stale[i:i + TICKERS_PER_CALL]
                markets = self._fetch_markets(chunk)
                fetched_at = time.time()
                for t in chunk:  # tickers Kalshi did not return stay "missing"
                    self._cache[t] = (fetched_at, markets.get(t, {}))

    def _fetch_markets(self, tickers):
        """GET /markets?tickers=... -> {ticker: market dict}."""
        query = urllib.parse.urlencode({"tickers": ",".join(tickers), "limit": 1000})
        with urllib.request.urlopen(f"{self.base_url}/markets?{query}",
                                    timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {m["ticker"]: m for m in data.get("markets", [])}


def _fmt(x):
    return "  -  " if x is None else f"{x:.3f}"


if __name__ == "__main__":
    quotes = KalshiQuotes().all()
    print(f"{'exch':>5}  {'YES bid':>7} {'YES ask':>7}  {'NO bid':>7} {'NO ask':>7}  "
          f"{'kalshi ticker':<22} title")
    for q in sorted(quotes.values(), key=lambda q: int(q.sm_exchange_id)):
        print(f"{q.sm_exchange_id:>5}  {_fmt(q.yes_bid):>7} {_fmt(q.yes_ask):>7}  "
              f"{_fmt(q.no_bid):>7} {_fmt(q.no_ask):>7}  {q.kalshi_ticker:<22} {q.title}")
