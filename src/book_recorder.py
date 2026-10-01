"""Book recorder (TICKET-045): SIG top of book + external fair values every 60 s.

Runs inside src/main.py (one process, one limiter). Every `interval` seconds, from the
tournament open on:
    - SIG best bid / ask of every market from GET /exchanges/prices (100 ids per request,
      3 requests for the 237 markets, books pool). Only if the books pool has that many
      requests left above SigBooks' order reserve; otherwise the cached books are written
      with their age (sig_age). Fetched books are handed to SigBooks (absorb), so the
      trading loop doesn't fetch them again.
    - the blended / external fair values the bot saw last (MarketFV) and the raw Kalshi /
      Polymarket books behind them (bid, ask, sizes, near size, book timestamp, dropped
      reason) - what replaying the Kalman filter needs (TICKET-023 part 2: Q, R scale, k,
      staleness; gamma against SIG spreads).
    - our position per side.

Rows go to src/files/snapshots/YYYY-MM-DD.parquet (UTC date), rewritten every
`flush_every` snapshots and on exit (a restart appends to the day's file).
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from rate_limiter import BOOKS

log = logging.getLogger("supermarket.recorder")

OUT_DIR = Path(__file__).resolve().parent / "files" / "snapshots"
VENUES = ("kalshi", "polymarket")


class BookRecorder:
    def __init__(self, books, fvs, bot, inventory, ids, limiter=None, interval=60.0,
                 start_at=None, out_dir=OUT_DIR, flush_every=5, clock=time.time):
        self.books, self.fvs, self.bot, self.inv = books, fvs, bot, inventory
        self.ids = [str(e) for e in ids]
        self.limiter = limiter
        self.interval = interval
        self.start_at = start_at          # epoch seconds; None = now
        self.out_dir = Path(out_dir)
        self.flush_every = flush_every
        self.clock = clock
        self.rows = {}                    # "YYYY-MM-DD" -> [row]
        self.snapshots = 0
        self.fetched = 0                  # snapshots with fresh SIG books
        self.skipped_budget = 0           # snapshots that used cached books
        self.requests = 0

    # ---- SIG books

    def fetch_sig(self):
        """Fresh SIG books for all markets if the books pool allows; True if fetched."""
        per = self.books.per_request
        chunks = [self.ids[i:i + per] for i in range(0, len(self.ids), per)]
        budget = self.books.budget()
        if budget is not None and budget < len(chunks):
            self.skipped_budget += 1
            log.info("recorder: books pool has %s left above the order reserve, %d needed; "
                     "writing cached SIG books", budget, len(chunks))
            return False
        for chunk in chunks:
            started = self.clock()
            try:
                got = self.books.fetch(chunk)
            except Exception as e:
                log.warning("recorder: SIG prices failed: %s", e)
                return False
            self.requests += 1
            self.books.absorb({e: got.get(e, (None, None)) for e in chunk}, started)
        return True

    # ---- rows

    def snapshot(self, now=None):
        now = self.clock() if now is None else now
        fresh = self.fetch_sig()
        ts = datetime.fromtimestamp(now, timezone.utc)
        markets = getattr(self.bot, "last_markets", {}) or {}
        raw = getattr(self.fvs, "last_books", {}) or {}
        ests = getattr(self.fvs, "last_estimates", {}) or {}
        rows = []
        for e in self.ids:
            bid, ask = self.books.get(e)
            at = self.books.refreshed_at.get(e)
            m = markets.get(e)
            row = {"ts": ts, "exchange_id": e, "sig_bid": bid, "sig_ask": ask,
                   "sig_age": None if at is None else round(now - at, 1),
                   "fv": getattr(m, "fv", None), "fv_ext": getattr(m, "fv_ext", None),
                   "fv_sigma": getattr(m, "fv_sigma", None),
                   "p_model": getattr(m, "p_model", None), "w": getattr(m, "w", None),
                   "disagreement": getattr(m, "disagreement", None),
                   "stale": getattr(m, "stale", None), "jump": getattr(m, "jump", None),
                   "ext_spread": getattr(m, "spread", None),
                   "fresh_venues": ",".join(getattr(m, "fresh_venues", ()) or ()),
                   "pos_yes": self.inv.shares(e, "yes"), "pos_no": self.inv.shares(e, "no")}
            diag = getattr(ests.get(e), "diagnostics", None) or {}
            for k in ("z", "R", "innovation", "P"):
                row[f"kf_{k}"] = diag.get(k)
            vb = {b.venue: b for b in raw.get(e, [])}
            vd = diag.get("venues", {})
            for v in VENUES:
                b = vb.get(v)
                row[f"{v}_bid"] = getattr(b, "bid", None)
                row[f"{v}_bid_size"] = getattr(b, "bid_size", None)
                row[f"{v}_ask"] = getattr(b, "ask", None)
                row[f"{v}_ask_size"] = getattr(b, "ask_size", None)
                row[f"{v}_near_size"] = getattr(b, "near_size", None)
                row[f"{v}_book_ts"] = getattr(b, "timestamp", None)
                row[f"{v}_dropped"] = (vd.get(v) or {}).get("dropped")
            rows.append(row)
        self.rows.setdefault(ts.strftime("%Y-%m-%d"), []).extend(rows)
        self.snapshots += 1
        self.fetched += bool(fresh)
        return rows

    def flush(self):
        """Write each day's rows to its parquet file (merged with what is already there)."""
        import pandas as pd
        self.out_dir.mkdir(parents=True, exist_ok=True)
        for day, rows in list(self.rows.items()):
            if not rows:
                continue
            path = self.out_dir / f"{day}.parquet"
            df = pd.DataFrame(rows)
            if path.exists():
                df = pd.concat([pd.read_parquet(path), df], ignore_index=True)
            tmp = path.with_name(path.name + ".tmp")
            df.to_parquet(tmp, index=False)
            tmp.replace(path)
            self.rows[day] = []
            log.info("recorder: %d rows in %s", len(df), path.name)

    # ---- loop

    async def run(self):
        if self.start_at is not None:
            wait = self.start_at - self.clock()
            if wait > 0:
                log.info("recorder: waiting %.0f s for the tournament open", wait)
            while wait > 0:          # in steps, so the watchdog still sees a heartbeat
                self.last_beat = time.monotonic()
                await asyncio.sleep(min(wait, 60.0))
                wait = self.start_at - self.clock()
        while True:
            self.last_beat = time.monotonic()
            t0 = self.clock()
            try:
                await asyncio.to_thread(self.snapshot)
                if self.snapshots % self.flush_every == 0:
                    await asyncio.to_thread(self.flush)
            except Exception:
                log.exception("recorder: snapshot failed")
            await asyncio.sleep(max(self.interval - (self.clock() - t0), 1.0))

    def stats(self):
        return {"snapshots": self.snapshots, "fresh": self.fetched,
                "skipped_budget": self.skipped_budget, "requests": self.requests,
                "pending_rows": sum(len(r) for r in self.rows.values())}
