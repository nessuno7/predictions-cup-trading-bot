"""Realtime feed for the Super Market API (Supabase Realtime private broadcast channels).

Runs the WebSocket on a background thread and pushes `Event`s onto a queue. Your
strategy loop consumes the queue and does REST calls there, so slow REST never stalls
the socket heartbeat.

    from supermarket_client import SuperMarket
    from supermarket_realtime import RealtimeFeed

    sm = SuperMarket.for_tournament("sig-tournament")
    feed = RealtimeFeed(sm)
    feed.subscribe_user()
    feed.subscribe_violations(sm.tournament_id)
    feed.subscribe_market("36")
    feed.start()
    while True:
        ev = feed.events.get()
        if ev.kind == "resync": ...        # rebuild state from REST (mandatory)
        elif ev.kind == "violation": ...   # GET /relationships/constraints, then trade

Event kinds:
    account    `account_batch` on user:{profile_id} (fills, orderUpdates, settlements, ...)
    market     `market_batch` on market:{exchange_id} / market:{market_id}:combined /
               tournament:{tournament_id} (one channel for every market of the tournament:
               a connection takes at most 100 channels, TICKET-025)
    violation  anything on relationships:violations[:{tournamentId}]
    leaderboard, other
    resync     emitted after every (re)connect + join, token refresh, and revision gap.
               Realtime has no replay buffer: on this, re-read state over REST.

Delivery is best-effort. Treat events as hints and reconcile with REST.
"""
import asyncio
import itertools
import json
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import websockets

log = logging.getLogger("supermarket.realtime")

HEARTBEAT_SECONDS = 25
TOKEN_REFRESH_MARGIN = 10 * 60  # re-mint this long before the 3 h expiry
MAX_BACKOFF = 30


@dataclass
class Event:
    kind: str
    topic: str                 # channel name without the "realtime:" prefix
    event: str                 # broadcast event name, e.g. "account_batch"
    payload: dict = field(default_factory=dict)
    received_at: float = field(default_factory=time.time)
    reason: str = ""           # for kind == "resync"


class RealtimeFeed:
    def __init__(self, client, maxsize=0, sink=None):
        """`sink(event)` is called from the feed thread for every Event; it defaults to
        `self.events.put`. Pass a thread-safe hand-off to route events elsewhere, e.g.
        into an asyncio loop via `loop.call_soon_threadsafe(q.put_nowait, ev)`."""
        self.client = client
        self.events = queue.Queue(maxsize=maxsize)
        self._sink = sink or self.events.put
        self._topics = set()
        self._joined = set()
        self._revisions = {}
        self._join_backoff = {}   # channel -> next rejoin delay after a refused join
        self._rejoining = set()   # channels with a rejoin already scheduled
        self._rejoin_tasks = set()
        self._token = None
        self._token_info = None
        self._token_expiry = 0.0
        self._ws = None
        self._loop = None
        self._thread = None
        self._stop = threading.Event()
        self._refs = itertools.count(1)

    # ------------------------------------------------------------------ subscriptions

    def subscribe(self, channel):
        """Subscribe to a raw channel name. Safe to call before or after start()."""
        self._topics.add(channel)
        if self._loop and self._ws is not None:
            asyncio.run_coroutine_threadsafe(self._join(channel), self._loop)

    def unsubscribe(self, channel):
        self._topics.discard(channel)
        if self._loop and self._ws is not None and channel in self._joined:
            asyncio.run_coroutine_threadsafe(self._leave(channel), self._loop)

    def subscribe_user(self):
        """Your private account feed. The channel name comes from the token response."""
        self._ensure_token()
        self.subscribe(self._token_info["channels"]["user"])

    def subscribe_market(self, exchange_id):
        self.subscribe(f"market:{exchange_id}")

    def subscribe_market_combined(self, market_id):
        self.subscribe(f"market:{market_id}:combined")

    def subscribe_tournament(self, tournament_id):
        """market_batch for every market of the tournament on one channel."""
        self.subscribe(f"tournament:{tournament_id}")

    def subscribe_violations(self, tournament_id=None):
        """Relationship-violation feed: tournament-scoped if an id is given, else global."""
        self.subscribe(f"relationships:violations:{tournament_id}" if tournament_id
                       else "relationships:violations")

    def subscribe_leaderboard(self):
        self.subscribe("leaderboard:all")

    # ------------------------------------------------------------------ lifecycle

    def start(self):
        """Run the feed on a daemon thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, name="sm-realtime",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout=5):
        self._stop.set()
        if self._loop and self._ws is not None:
            asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
        if self._thread:
            self._thread.join(timeout)

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._run())
        finally:
            self._loop.close()
            self._loop = None

    async def _run(self):
        backoff = 1
        while not self._stop.is_set():
            try:
                await asyncio.get_running_loop().run_in_executor(None, self._ensure_token)
                async with websockets.connect(self._ws_url(), ping_interval=None,
                                              max_size=None) as ws:
                    self._ws = ws
                    self._joined.clear()
                    self._revisions.clear()
                    for topic in list(self._topics):
                        await self._join(topic)
                    backoff = 1
                    # When any task ends (e.g. the reader on a clean server close), tear
                    # the rest down so we fall through to reconnect.
                    tasks = [asyncio.create_task(c) for c in (
                        self._reader(ws), self._heartbeat(ws), self._token_refresher())]
                    done, pending = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for t in done:
                        t.result()  # re-raise the failure, if any, for logging
                    if not self._stop.is_set():
                        log.warning("realtime connection closed; reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network drop, auth failure, server close
                if self._stop.is_set():
                    break
                log.warning("realtime disconnected (%s); reconnecting in %ss", e, backoff)
            finally:
                self._ws = None
                for t in list(self._rejoin_tasks):
                    t.cancel()
            if not self._stop.is_set():
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)

    # ------------------------------------------------------------------ token

    def _ensure_token(self, force=False):
        if not force and self._token and time.time() < self._token_expiry - TOKEN_REFRESH_MARGIN:
            return
        info = self.client.get_realtime_token()
        self._token_info = info
        self._token = info["token"]
        self._token_expiry = _parse_ts(info.get("expiresAt")) or time.time() + 3 * 3600

    async def _token_refresher(self):
        while True:
            wait = self._token_expiry - TOKEN_REFRESH_MARGIN - time.time()
            await asyncio.sleep(max(wait, 5))
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: self._ensure_token(force=True))
            for topic in list(self._joined):
                await self._send(f"realtime:{topic}", "access_token",
                                 {"access_token": self._token})
            self._emit_resync("*", "token refreshed")

    def _ws_url(self):
        base = self._token_info["supabaseUrl"].rstrip("/")
        base = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base}/realtime/v1/websocket?apikey={self._token_info['anonKey']}&vsn=1.0.0"

    # ------------------------------------------------------------------ protocol

    async def _send(self, topic, event, payload):
        ref = str(next(self._refs))
        await self._ws.send(json.dumps({"topic": topic, "event": event,
                                        "payload": payload, "ref": ref}))
        return ref

    async def _join(self, channel):
        await self._send(f"realtime:{channel}", "phx_join", {
            "config": {"broadcast": {"ack": False, "self": False},
                       "presence": {"key": ""}, "postgres_changes": [],
                       "private": True},
            "access_token": self._token,
        })

    async def _leave(self, channel):
        await self._send(f"realtime:{channel}", "phx_leave", {})
        self._joined.discard(channel)

    async def _heartbeat(self, ws):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            await self._send("phoenix", "heartbeat", {})

    async def _reader(self, ws):
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            topic = msg.get("topic", "")
            channel = topic[len("realtime:"):] if topic.startswith("realtime:") else topic
            event = msg.get("event")
            payload = msg.get("payload") or {}

            if event == "phx_reply":
                if channel == "phoenix":
                    continue
                if payload.get("status") == "ok":
                    if channel not in self._joined and channel in self._topics:
                        self._joined.add(channel)
                        self._join_backoff.pop(channel, None)
                        self._emit_resync(channel, "joined")
                else:
                    log.error("join/reply error on %s: %s", channel, payload.get("response"))
                    if channel not in self._joined:
                        self._schedule_rejoin(ws, channel)  # refused join: try again later
            elif event == "broadcast":
                self._on_broadcast(channel, payload.get("event", ""),
                                   payload.get("payload") or {})
            elif event in ("phx_error", "phx_close"):
                log.warning("%s on %s; rejoining", event, channel)
                self._joined.discard(channel)
                self._schedule_rejoin(ws, channel)
            elif event == "system" and payload.get("status") == "error":
                log.error("system error on %s: %s", channel, payload.get("message"))
            else:
                log.debug("ignored %s on %s: %s", event, channel, payload)

    def _schedule_rejoin(self, ws, channel):
        """Rejoin `channel` after a growing delay (1 s, 2 s, ... MAX_BACKOFF), without
        blocking the reader. Dropped if the channel is unsubscribed or the socket changes."""
        if channel not in self._topics or channel in self._rejoining or self._stop.is_set():
            return
        delay = self._join_backoff.get(channel, 1)
        self._join_backoff[channel] = min(delay * 2, MAX_BACKOFF)
        self._rejoining.add(channel)

        async def rejoin():
            try:
                await asyncio.sleep(delay)
                if (self._ws is ws and channel in self._topics and channel not in self._joined
                        and not self._stop.is_set()):
                    await self._join(channel)
            except Exception as e:  # socket closed meanwhile; reconnect rejoins anyway
                log.debug("rejoin of %s skipped: %s", channel, e)
            finally:
                self._rejoining.discard(channel)
        task = asyncio.get_running_loop().create_task(rejoin())
        self._rejoin_tasks.add(task)
        task.add_done_callback(self._rejoin_tasks.discard)

    def _on_broadcast(self, channel, event, payload):
        # Revision gap => we missed a batch; consumer must re-sync from REST.
        # Docs put the revisions under payload.delivery; accept top-level as a fallback.
        delivery = payload.get("delivery")
        src = delivery if isinstance(delivery, dict) else payload
        rev, prev = src.get("revision"), src.get("previousRevision")
        last = self._revisions.get(channel)
        if rev is not None:
            if last is not None and prev is not None and prev != last:
                self._emit_resync(channel, f"revision gap: had {last}, got prev={prev}")
            self._revisions[channel] = rev

        if channel.startswith("user:"):
            kind = "account"
        elif channel.startswith(("market:", "tournament:")):
            kind = "market"
        elif channel.startswith("relationships:violations"):
            kind = "violation"
        elif channel.startswith("leaderboard"):
            kind = "leaderboard"
        else:
            kind = "other"
        self._sink(Event(kind, channel, event, payload))

    def _emit_resync(self, channel, reason):
        self._sink(Event("resync", channel, "resync", reason=reason))


def _parse_ts(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e12 else value
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=dt.tzinfo or timezone.utc).timestamp()
    except ValueError:
        return None


if __name__ == "__main__":
    # Watch your account + relationship violations and print what arrives.
    from supermarket_client import SuperMarket

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sm = SuperMarket()
    feed = RealtimeFeed(sm)
    feed.subscribe_user()
    feed.subscribe_violations(sm.tournament_id)
    feed.start()
    try:
        while True:
            ev = feed.events.get()
            if ev.kind == "resync":
                print(f"[resync] {ev.topic}: {ev.reason}")
            elif ev.kind == "violation":
                print(f"[violation] {ev.event}: {json.dumps(ev.payload)[:500]}")
                print("  constraints:", json.dumps(sm.get_constraints())[:1000])
            else:
                print(f"[{ev.kind}] {ev.topic} {ev.event}: {json.dumps(ev.payload)[:300]}")
    except KeyboardInterrupt:
        feed.stop()
