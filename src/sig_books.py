"""Super Market top of book for the traded markets, refreshed inside the rate budget
(TICKET-025).

Where the books come from: GET /exchanges/prices returns bestBid / bestAsk for up to 100
exchanges per request (checked live 2026-10-01), so all 237 markets cost 3 requests. The
per-exchange GET /exchanges/{id}/orderbook (depth) is kept for the liquidity check only.
GET /tournaments/{slug}/markets carries no book (latestPrice only).

When a book is refreshed:
    - never fetched yet, or flagged in a realtime `market_batch` bookDirty[] (channel
      tournament:{id}; a resync marks everything dirty);
    - a market with no position, no open orders and no edge (|fv - SIG mid| < idle_edge)
      at most once per idle_refresh_seconds, even when dirty;
    - highest priority first: |position| / quote_size + open orders + |edge| / edge_unit;
    - never more requests than the books pool has left in this window, minus
      order_reserve requests kept for new orders.

    books = SigBooks(client, limiter, ids, priority=bot.book_priority)
    feed sink -> books.on_event(ev)
    refreshed = books.refresh()          # set of exchange ids refreshed now
    books.get("886")                     # (best bid, best ask), None for an empty side
"""
import logging
import time

from config import CONFIG
from rate_limiter import BOOKS

log = logging.getLogger("supermarket.books")


def parse_book_dirty(payload):
    """Exchange ids flagged in a market_batch payload.
    TODO TICKET-002: bookDirty[] items not seen live; ids or {exchangeId} objects accepted."""
    out = set()
    for item in (payload or {}).get("bookDirty") or []:
        if isinstance(item, dict):
            item = item.get("exchangeId", item.get("exchange_id", item.get("id")))
        if item is not None and not isinstance(item, bool):
            out.add(str(item))
    return out


def parse_prices(resp):
    """{exchange_id: (best bid, best ask)} from GET /exchanges/prices."""
    out = {}
    rows = resp.get("data", []) if isinstance(resp, dict) else resp or []
    for row in rows:
        if not isinstance(row, dict) or row.get("exchangeId") is None:
            continue
        bid, ask = row.get("bestBid"), row.get("bestAsk")
        out[str(row["exchangeId"])] = (
            float(bid) if isinstance(bid, (int, float)) else None,
            float(ask) if isinstance(ask, (int, float)) else None)
    return out


class SigBooks:
    def __init__(self, client, limiter, exchange_ids, priority=None, fetch=None,
                 ids_per_request=None, cfg=None, clock=time.time):
        """
        priority(ex) -> (|position| shares, open orders, |edge| or None)
        fetch(ids) -> {ex: (bid, ask)} with ONE API request (default: bulk prices)
        """
        self.cfg = dict(CONFIG["books"], **(cfg or {}))
        self.sm = client
        self.limiter = limiter
        self.ids = [str(e) for e in exchange_ids]
        self.priority = priority
        self.fetch = fetch or (lambda ids: parse_prices(client.get_prices(ids)))
        self.per_request = ids_per_request or self.cfg["ids_per_request"]
        self.clock = clock
        self.books = {}               # ex -> (bid, ask)
        self.refreshed_at = {}        # ex -> time of the last successful fetch
        self.dirty = {e: 0.0 for e in self.ids}   # ex -> time it was flagged
        self.requests = 0
        self.errors = 0
        self._absorbed = set()        # refreshed by someone else (book recorder)

    # ---- inputs

    def mark_dirty(self, ids, now=None):
        now = self.clock() if now is None else now
        for e in ids:
            self.dirty[str(e)] = now

    def on_event(self, ev):
        """Realtime Event: market_batch -> bookDirty; resync -> everything dirty."""
        if ev.kind == "resync":
            self.mark_dirty(self.ids)
        elif ev.kind == "market" and ev.event == "market_batch":
            self.mark_dirty(parse_book_dirty(ev.payload) & set(self.ids))

    # ---- reads

    def get(self, ex):
        return self.books.get(str(ex), (None, None))

    def mid(self, ex):
        bid, ask = self.get(ex)
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    # ---- planning

    def score(self, ex):
        if self.priority is None:
            return 0.0, False
        pos, orders, edge = self.priority(ex)
        edge = abs(edge or 0.0)
        idle = not pos and not orders and edge < self.cfg["idle_edge"]
        s = (abs(pos or 0.0) / CONFIG["quote_size"] + (orders or 0)
             + edge / self.cfg["edge_unit"])
        return s, idle

    def due(self, now=None):
        """Dirty markets allowed to refresh now, best first (never fetched ones first)."""
        now = self.clock() if now is None else now
        out = []
        for e in self.dirty:
            s, idle = self.score(e)
            last = self.refreshed_at.get(e)
            if last is not None and idle and now - last < self.cfg["idle_refresh_seconds"]:
                continue
            out.append((last is None, s, e))
        out.sort(key=lambda t: (not t[0], -t[1], t[2]))
        return [e for _, _, e in out]

    def budget(self):
        """Book requests this loop may make: books pool room minus the order reserve."""
        if self.limiter is None:
            return None
        return max(self.limiter.available(BOOKS) - self.cfg["order_reserve"], 0)

    def plan(self, now=None):
        """Chunks of ids to fetch now, one request each, within the budget."""
        due = self.due(now)
        chunks = [due[i:i + self.per_request] for i in range(0, len(due), self.per_request)]
        n = self.budget()
        return chunks if n is None else chunks[:n]

    # ---- refresh

    def absorb(self, got, started):
        """Books fetched by someone else (the recorder, TICKET-045): store them as a
        refresh, so the next refresh() reports the changed ones and skips them."""
        for e, book in got.items():
            e = str(e)
            if e not in self.dirty and e not in self.refreshed_at and e not in self.ids:
                continue
            changed = self.books.get(e) != book
            self.books[e] = book
            self.refreshed_at[e] = started
            if self.dirty.get(e, 0.0) <= started:
                self.dirty.pop(e, None)
            if changed:
                self._absorbed.add(e)

    def refresh(self, now=None):
        """Fetch the planned chunks; returns the set of exchange ids refreshed (plus those
        the recorder refreshed with a changed book since the last call)."""
        done, self._absorbed = set(self._absorbed), set()
        for chunk in self.plan(now):
            started = self.clock()
            try:
                got = self.fetch(chunk)
            except Exception as e:
                self.errors += 1
                log.warning("SIG book refresh of %d market(s) failed: %s", len(chunk), e)
                break
            self.requests += 1
            for e in chunk:
                self.books[e] = got.get(e, (None, None))
                self.refreshed_at[e] = started
                if self.dirty.get(e, 0.0) <= started:   # not flagged again meanwhile
                    self.dirty.pop(e, None)
                done.add(e)
        return done
