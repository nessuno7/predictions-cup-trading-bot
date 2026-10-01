"""Local portfolio dashboard: value chart, day/total gain, open positions.

The dashboard never calls the API (TICKET-025: the rate limit is per key and belongs to
the trading process). It reads the state file src/main.py writes every 30 s
(src/files/bot_state.json: cash, positions at cost, SIG best bid / ask, fair values,
budget use).

Every number is a *liquidation* value at the best exit price: cash + shares x best bid
(YES) or 1 - best ask (NO). The state file has top of book only, so depth is not walked;
a side with no book is valued at 0.

A background thread takes a snapshot every REFRESH seconds and appends it to
src/files/portfolio_snapshots.jsonl, so the chart keeps values across restarts.

Run: python src/dashboard.py [--port 8050] [--state src/files/bot_state.json]
then open http://localhost:8050
"""
import argparse
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from config import CONFIG

HERE = Path(__file__).resolve().parent
PAGE_PATH = HERE / "dashboard.html"
SNAPSHOT_PATH = HERE / "files" / "portfolio_snapshots.jsonl"
STATE_PATH = HERE.parent / CONFIG["state_path"]
REFRESH = 15          # seconds between snapshots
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

def top_of_book_proceeds(bid, ask, side, shares):
    """(proceeds, exit price) selling `shares` at the best price only: the state file
    has top of book, not depth (depth costs one request per position, TICKET-025)."""
    book = {"bids": [] if bid is None else [{"price": bid, "quantity": shares}],
            "asks": [] if ask is None else [{"price": ask, "quantity": shares}]}
    return sell_proceeds(book, side, shares)[0], best_exit_price(book, side)


class Portfolio:
    """Reads the state file src/main.py writes every 30 s; never calls the API (the rate
    limit is per key and belongs to the trading process, TICKET-025)."""

    def __init__(self, state_path=STATE_PATH, snapshot_path=SNAPSHOT_PATH):
        self.state_path = Path(state_path)
        self.snapshot_path = Path(snapshot_path)
        self.lock = threading.Lock()
        self.state = None
        self._last_saved = 0.0

    # One refresh: cash + every open position valued at the best exit price.
    def snapshot(self):
        st = json.loads(self.state_path.read_text(encoding="utf-8"))
        cash = float(st.get("cash") or 0)
        positions = []
        for p in st.get("positions") or []:
            side, shares = p["side"], float(p["shares"])
            if shares <= 0:
                continue
            proceeds, exit_price = top_of_book_proceeds(p.get("bid"), p.get("ask"), side, shares)
            cost = float(p.get("costBasis") or 0)
            fv = p.get("fv")
            positions.append({
                "exchangeId": p["exchangeId"],
                "marketId": p.get("marketId"),
                "title": p.get("title") or f"Exchange {p['exchangeId']}",
                "option": p.get("option"),
                "side": side,
                "shares": shares,
                "costBasis": cost,
                "avgCost": cost / shares if shares else None,
                "exitPrice": exit_price,
                "avgExit": exit_price,
                "value": proceeds,
                "unfilled": 0 if exit_price is not None else shares,
                "pnl": proceeds - cost,
                "pnlPct": (proceeds - cost) / cost if cost else None,
                "fairValue": None if fv is None else (fv if side == "yes" else 1 - fv),
            })
        positions.sort(key=lambda r: -r["value"])
        holdings = sum(r["value"] for r in positions)
        return {
            "time": datetime.now(timezone.utc).isoformat(),
            "stateTime": st.get("time"),
            "cash": cash,
            "holdings": holdings,
            "value": cash + holdings,
            "costBasis": sum(r["costBasis"] for r in positions),
            "positions": positions,
            "tournament": st.get("tournament") or {},
            "bot": {k: st.get(k) for k in ("mode", "phase", "committed", "cap_limit",
                                          "free_cash", "national_exposure", "budget")},
        }

    # Chart points: our own saved snapshots only (no API history, TICKET-025).
    def series(self):
        return self._load_snapshots()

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
            initial = float(snap["tournament"].get("initialBalance")
                            or CONFIG["starting_balance"])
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
    ap.add_argument("--state", default=str(STATE_PATH),
                    help="state file written by src/main.py")
    args = ap.parse_args()

    portfolio = Portfolio(args.state)
    threading.Thread(target=portfolio.loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(portfolio))
    print(f"Dashboard on http://localhost:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
