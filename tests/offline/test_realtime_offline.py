"""RealtimeFeed against a local fake Phoenix server."""
import asyncio
import queue
import time

from executor import Executor, OrderRequest
from supermarket_realtime import RealtimeFeed, _parse_ts

from fakes import TokenClient, broadcast


def _drain_until(feed, done, timeout=15):
    evs, deadline = [], time.time() + timeout
    while time.time() < deadline and not done(evs):
        try:
            evs.append(feed.events.get(timeout=0.5))
        except queue.Empty:
            pass
    return evs


def test_join_payload_is_private_with_token(fake_server):
    server = fake_server()
    feed = RealtimeFeed(TokenClient(server.port))
    feed.subscribe_user()
    feed.start()
    try:
        _drain_until(feed, lambda evs: any(e.reason == "joined" for e in evs))
    finally:
        feed.stop()
    (_, topic, payload), = server.joins
    assert topic == "realtime:user:abc"
    assert payload["config"]["private"] is True
    assert payload["access_token"] == "tok"


def test_broadcasts_revision_gap_and_reconnect(fake_server):
    async def on_join(server, ws, topic, conn_no):
        if topic == "realtime:user:abc" and conn_no == 1:
            for rev, prev in [(1, None), (2, 1), (5, 3)]:
                await ws.send(broadcast(topic, "account_batch",
                                        {"fills": [], "delivery": {"revision": rev,
                                                                     "previousRevision": prev}}))
            await ws.send(broadcast("realtime:relationships:violations", "violation",
                                    {"relationshipId": "r1"}))
            await asyncio.sleep(0.2)
            await ws.close()  # force a reconnect

    server = fake_server(on_join)
    feed = RealtimeFeed(TokenClient(server.port))
    feed.subscribe_user()
    feed.subscribe_violations()
    feed.start()
    both = {"realtime:user:abc", "realtime:relationships:violations"}
    try:
        evs = _drain_until(feed, lambda evs: both <= {t for c, t, _ in server.joins if c >= 2}
                           and sum(e.reason == "joined" for e in evs) >= 3)
    finally:
        feed.stop()
    kinds = [e.kind for e in evs]
    assert kinds.count("account") == 3
    assert "violation" in kinds
    assert any("revision gap" in e.reason for e in evs)
    assert server.connections >= 2, "did not reconnect"
    # Whether the violations join landed before the forced close is a race; what
    # matters is that both channels are rejoined on the new connection.
    assert both <= {t for c, t, _ in server.joins if c == 2}, server.joins


def test_stop_is_prompt(fake_server):
    server = fake_server()
    feed = RealtimeFeed(TokenClient(server.port))
    feed.subscribe_user()
    feed.start()
    _drain_until(feed, lambda evs: any(e.reason == "joined" for e in evs))
    t0 = time.time()
    feed.stop()
    assert time.time() - t0 < 2
    assert not feed._thread.is_alive()


def test_custom_sink_receives_events(fake_server):
    server = fake_server()
    got = []
    feed = RealtimeFeed(TokenClient(server.port), sink=got.append)
    feed.subscribe_user()
    feed.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not got:
            time.sleep(0.05)
    finally:
        feed.stop()
    assert got and got[0].kind == "resync"
    assert feed.events.empty()


def test_parse_ts():
    assert _parse_ts("2099-01-01T00:00:00Z") > time.time()
    assert _parse_ts(1_700_000_000_000) == 1_700_000_000
    assert _parse_ts(None) is None and _parse_ts("garbage") is None


async def test_executor_routes_websocket_fill_to_owner(fake_server):
    server = fake_server()

    class SM(TokenClient):
        def place_order(self, *a, **k):
            return {"orderId": "77", "open": True}

        def get_order(self, oid):
            return {"orderId": oid, "status": "open"}

    ex = Executor(SM(server.port))
    inbox = ex.register("bot")
    run = asyncio.create_task(ex.run())
    try:
        await asyncio.sleep(0.5)
        ex.submit_nowait(OrderRequest.place("bot", "1", "yes", "buy", 1, 0.5, urgent=True))
        assert (await asyncio.wait_for(inbox.get(), 3)).kind == "accepted"
        await asyncio.to_thread(server.push, "user:abc", "account_batch",
                                {"fills": [{"orderId": "77", "quantity": 1, "price": 0.5}]})
        kinds = []
        while "fill" not in kinds:
            kinds.append((await asyncio.wait_for(inbox.get(), 3)).kind)
    finally:
        await ex.stop()
        await asyncio.wait_for(run, 5)  # run() returns after stop()
