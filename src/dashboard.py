"""Local portfolio dashboard: value chart, day/total gain, open positions.

Every number is a *liquidation* value: cash + what selling every position right
now would bring in, walking the order book level by level (not the mid, not the
last trade). Shares the book can't absorb are valued at 0.

A background thread takes a snapshot every REFRESH seconds and appends it to
src/files/portfolio_snapshots.jsonl, so the chart keeps liquidation values across
restarts. Before the first local snapshot the chart falls back to the API's
portfolio history (mark-to-market, flagged as such in the tooltip).

Run: python src/dashboard.py [--port 8050] [--slug midterm-elections]
then open http://localhost:8050
"""
import argparse
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from supermarket_client import SuperMarket, position_rows, position_side_qty

HERE = Path(__file__).resolve().parent
PAGE_PATH = HERE / "dashboard.html"
SNAPSHOT_PATH = HERE / "files" / "portfolio_snapshots.jsonl"
DEFAULT_SLUG = "midterm-elections"
REFRESH = 15          # seconds between snapshots
BOOK_DEPTH = 200      # max levels the API returns
MIN_SNAPSHOT_GAP = 60  # seconds between snapshots written to disk


# ---------------------------------------------------------------- liquidation math

def sell_proceeds(book, side, shares):
    """(proceeds, shares_filled) for selling `shares` of `side` into `book` now.

    The book is quoted in YES prices. Selling YES hits the YES bids; selling NO is
    the same as buying YES, so it lifts the YES asks and earns 1 - ask per share.
    """
    if side == "yes":
        levels = sorted(book.get("bids") or [], key=lambda l: -l["price"])
        unit = lambda p: p
    else:
        levels = sorted(book.get("asks") or [], key=lambda l: l["price"])
        unit = lambda p: 1 - p
    left, proceeds = shares, 0.0
    for lvl in levels:
        if left <= 0:
            break
        take = min(left, lvl.get("quantity") or 0)
        proceeds += take * unit(lvl["price"])
        left -= take
    return proceeds, shares - left


def best_exit_price(book, side):
    """Best price one share of `side` sells at right now, or None."""
    if side == "yes":
        bids = [l["price"] for l in book.get("bids") or []]
        return max(bids) if bids else None
    asks = [l["price"] for l in book.get("asks") or []]
    return 1 - min(asks) if asks else None


def day_open(series, now=None):
    """Portfolio value at local midnight: last point at or before it, else the first
    point of the day. None with no points."""
    now = now or datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    before = [p for p in series if _ts(p["t"]) <= midnight]
    if before:
        return before[-1]["v"]
    return series[0]["v"] if series else None


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


# ---------------------------------------------------------------- data collection

class Portfolio:
    def __init__(self, slug=DEFAULT_SLUG, snapshot_path=SNAPSHOT_PATH, client=None,
                 fair_value=None):
        self.slug = slug
        self.sm = client or SuperMarket()
        self.snapshot_path = Path(snapshot_path)
        self.fair_value = fair_value
        self.tournament = self.sm.get_tournament(slug)
        self.sm.tournament_id = self.tournament["id"]
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.lock = threading.Lock()
        self.state = None
        self._last_saved = 0.0

    # One refresh: cash + every open position valued against its live book.
    def snapshot(self):
        t = self.sm.get_tournament(self.slug)
        cash = float(t.get("myBalance") or 0)
        rows = [p for p in position_rows(self.sm.get_positions(self.slug))
                if not p.get("settled") and position_side_qty(p)[1]]
        books = list(self.pool.map(
            lambda p: self.sm.get_orderbook(p["exchangeId"], depth=BOOK_DEPTH), rows))
        fvs = self._fair_values([p["exchangeId"] for p in rows])

        positions = []
        for p, book in zip(rows, books):
            book = book.get("data", book) if isinstance(book, dict) else {}
            side, shares = position_side_qty(p)
            proceeds, filled = sell_proceeds(book, side, shares)
            cost = float(p.get("costBasis") or 0)
            fv = fvs.get(str(p["exchangeId"]))
            positions.append({
                "exchangeId": p["exchangeId"],
                "marketId": p.get("marketId"),
                "title": p.get("marketTitle") or f"Exchange {p['exchangeId']}",
                "option": p.get("option"),
                "side": side,
                "shares": shares,
                "costBasis": cost,
                "avgCost": cost / shares if shares else None,
                "exitPrice": best_exit_price(book, side),
                "avgExit": proceeds / filled if filled else None,
                "value": proceeds,
                "unfilled": shares - filled,
                "pnl": proceeds - cost,
                "pnlPct": (proceeds - cost) / cost if cost else None,
                "fairValue": None if fv is None else (fv if side == "yes" else 1 - fv),
            })
        positions.sort(key=lambda r: -r["value"])
        holdings = sum(r["value"] for r in positions)
        return {
            "time": datetime.now(timezone.utc).isoformat(),
            "cash": cash,
            "holdings": holdings,
            "value": cash + holdings,
            "costBasis": sum(r["costBasis"] for r in positions),
            "positions": positions,
            "tournament": {k: t.get(k) for k in (
                "name", "slug", "status", "startDate", "endDate", "initialBalance",
                "currencyName")},
        }

    def _fair_values(self, exchange_ids):
        if not self.fair_value or not exchange_ids:
            return {}
        try:
            return self.fair_value.many(exchange_ids)
        except Exception:
            return {}  # books unavailable: the column just shows "—"

    # Chart points: API history (mark) until our first saved snapshot, then ours.
    def series(self):
        local = self._load_snapshots()
        # The API caps 1h points at a 31-day window; history starts at enrolment anyway.
        since = datetime.now(timezone.utc) - timedelta(days=30)
        try:
            hist = self.sm.get(f"/tournaments/{self.slug}/portfolio/history",
                               interval="1h", **{"from": since.strftime("%Y-%m-%dT%H:%M:%SZ")})
            api = [{"t": h["time"], "v": h["totalValue"], "src": "mark"}
                   for h in hist.get("data") or [] if h.get("totalValue") is not None]
        except Exception:
            api = []
        if local:
            first = _ts(local[0]["t"])
            api = [p for p in api if _ts(p["t"]) < first]
        return api + local

    def _load_snapshots(self):
        if not self.snapshot_path.exists():
            return []
        out = []
        for line in self.snapshot_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _save(self, snap):
        now = time.time()
        if now - self._last_saved < MIN_SNAPSHOT_GAP:
            return
        self._last_saved = now
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        with self.snapshot_path.open("a") as f:
            f.write(json.dumps({"t": snap["time"], "v": snap["value"],
                                "src": "liquidation"}) + "\n")

    def refresh(self):
        try:
            snap = self.snapshot()
            self._save(snap)
            series = self.series()
            if not series or series[-1]["t"] != snap["time"]:
                series.append({"t": snap["time"], "v": snap["value"], "src": "liquidation"})
            initial = float(snap["tournament"].get("initialBalance") or series[0]["v"])
            opened = day_open(series)
            snap.update({
                "series": series,
                "initial": initial,
                "dayOpen": opened,
                "dayChange": snap["value"] - opened if opened is not None else None,
                "totalChange": snap["value"] - initial,
                "totalPct": (snap["value"] - initial) / initial if initial else None,
                "error": None,
            })
        except Exception as e:  # keep serving the last good state, show the error
            with self.lock:
                snap = dict(self.state or {}, error=f"{type(e).__name__}: {e}")
        with self.lock:
            self.state = snap

    def loop(self):
        while True:
            self.refresh()
            time.sleep(REFRESH)


# ---------------------------------------------------------------- web server

def make_handler(portfolio):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE_PATH.read_bytes())
            elif self.path == "/api/state":
                with portfolio.lock:
                    state = portfolio.state
                if state is None:
                    self._send(503, "application/json", b'{"loading": true}')
                else:
                    self._send(200, "application/json", json.dumps(state).encode())
            else:
                self._send(404, "text/plain", b"not found")

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # quiet: the page polls every few seconds

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--slug", default=DEFAULT_SLUG)
    ap.add_argument("--no-fair-value", action="store_true",
                    help="skip the fair-value column (Kalshi + Polymarket books)")
    args = ap.parse_args()

    fv = None
    if not args.no_fair_value:
        from fair_value import FairValue
        fv = FairValue()
    portfolio = Portfolio(args.slug, fair_value=fv)
    threading.Thread(target=portfolio.loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(portfolio))
    print(f"Dashboard on http://localhost:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
