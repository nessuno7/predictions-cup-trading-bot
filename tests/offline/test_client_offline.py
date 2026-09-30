"""SuperMarket REST client logic with the transport mocked out."""
import pytest

import supermarket_client as sc
from supermarket_client import SuperMarket, SuperMarketError, round_price


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)  # no real backoff waits
    c = SuperMarket(api_key="offline", tournament_id="T1")
    c.calls = []
    return c


def fake_transport(client, handler):
    def _request(method, path, params=None, body=None):
        client.calls.append((method, path, params, body))
        return handler(method, path, params, body)
    client._request = _request


@pytest.mark.parametrize("price, mode, expected", [
    (0.4231, "nearest", 0.425),
    (0.4231, "down", 0.42),
    (0.42, "up", 0.42),        # float noise must not push an on-tick price up a tick
    (0.421, "up", 0.425),
    (0.42, "down", 0.42),
    (1.2, "nearest", 0.995),
    (0, "nearest", 0.005),
])
def test_round_price(price, mode, expected):
    assert round_price(price, mode) == expected


def test_retry_reuses_idempotency_key(client):
    state = {"fails": 1}

    def handler(method, path, params, body):
        if state["fails"]:
            state["fails"] -= 1
            raise SuperMarketError(502, "ORDER_STATUS_UNKNOWN", "maybe placed")
        return {"orderId": "1"}
    fake_transport(client, handler)
    client.buy("36", "yes", 10, price=0.42)
    assert len(client.calls) == 2
    assert client.calls[0][3]["idempotencyKey"] == client.calls[1][3]["idempotencyKey"]
    assert client.calls[1][3]["tournamentId"] == "T1"
    assert client.calls[1][3]["price"] == 0.42


@pytest.mark.parametrize("code, status", [
    ("RATE_LIMITED", 429), ("TX_CONFLICT", 503), ("SERVICE_UNAVAILABLE", 503),
    ("REQUEST_IN_FLIGHT", 409),
])
def test_retryable_codes_are_retried(client, code, status):
    state = {"fails": 2}

    def handler(*a):
        if state["fails"]:
            state["fails"] -= 1
            raise SuperMarketError(status, code, "transient")
        return {"ok": True}
    fake_transport(client, handler)
    assert client.get_account() == {"ok": True}
    assert len(client.calls) == 3


@pytest.mark.parametrize("code, status", [
    ("VALIDATION_ERROR", 400), ("CONFLICT", 409), ("INSUFFICIENT_SCOPES", 403),
    ("NOT_FOUND", 404),
])
def test_non_retryable_codes_raise_immediately(client, code, status):
    def handler(*a):
        raise SuperMarketError(status, code, "nope")
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError) as exc:
        client.get_account()
    assert exc.value.code == code
    assert len(client.calls) == 1


def test_request_in_flight_waits_out_the_90s_lease(client, monkeypatch):
    slept = []
    monkeypatch.setattr(sc.time, "sleep", slept.append)

    def handler(*a):
        raise SuperMarketError(409, "REQUEST_IN_FLIGHT", "busy")
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError):
        client.buy("36", "yes", 1, price=0.5)
    assert sum(slept) >= 90
    assert len(client.calls) > client.max_retries + 1  # not bounded by max_retries
    assert len({c[3]["idempotencyKey"] for c in client.calls}) == 1


def test_retry_after_header_is_honoured(client, monkeypatch):
    slept, state = [], {"fails": 1}
    monkeypatch.setattr(sc.time, "sleep", slept.append)

    def handler(*a):
        if state["fails"]:
            state["fails"] -= 1
            raise SuperMarketError(429, "RATE_LIMITED", "slow down", retry_after=7)
        return {}
    fake_transport(client, handler)
    client.get_account()
    assert slept[0] >= 7


@pytest.mark.parametrize("status, retried", [(503, True), (429, True), (502, True), (500, False)])
def test_bare_proxy_errors(client, status, retried):
    def handler(*a):
        raise SuperMarketError(status, "HTTP_ERROR", "<html>bad gateway</html>")
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError):
        client.get_account()
    assert len(client.calls) == (client.max_retries + 1 if retried else 1)


def test_cancel_after_network_retry_treats_closed_order_as_cancelled(client):
    state = {"n": 0}

    def handler(method, path, params, body):
        if method == "DELETE":
            state["n"] += 1
            if state["n"] == 1:
                raise ConnectionError("timed out")  # the cancel landed, the reply was lost
            raise SuperMarketError(409, "CONFLICT", "order is not open")
        return {"id": 9, "open": False}
    fake_transport(client, handler)
    assert client.cancel_order("9")["open"] is False


def test_cancel_conflict_without_network_retry_still_raises(client):
    def handler(method, path, params, body):
        raise SuperMarketError(409, "CONFLICT", "order is not open")
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError):
        client.cancel_order("9")
    assert len(client.calls) == 1


def test_get_prices_splits_over_100_ids(client):
    def handler(method, path, params, body):
        ids = params["ids"].split(",")
        return {"data": [{"exchangeId": i} for i in ids], "missingIds": []}
    fake_transport(client, handler)
    out = client.get_prices(range(250))
    assert [len(c[2]["ids"].split(",")) for c in client.calls] == [100, 100, 50]
    assert len(out["data"]) == 250


def test_price_history_maps_from_keyword(client):
    fake_transport(client, lambda *a: {})
    client.get_price_history("36", resolution="5m", from_="2026-09-01T00:00:00Z", limit=10)
    params = client.calls[0][2]
    assert params["from"] == "2026-09-01T00:00:00Z" and params["resolution"] == "5m"
    assert params["tournamentId"] == "T1"


def test_non_json_success_body_raises_supermarket_error(live_client):
    with pytest.raises(SuperMarketError) as exc:
        live_client.get("/html")
    assert exc.value.code == "INVALID_RESPONSE"


def test_gives_up_after_max_retries(client):
    def handler(*a):
        raise SuperMarketError(503, "SERVICE_UNAVAILABLE", "down")
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError):
        client.get_account()
    assert len(client.calls) == client.max_retries + 1


@pytest.mark.parametrize("action, price", [
    ("buy", 0.423), ("buy", 0.4251), ("buy", 0.4249), ("buy", 1.2), ("buy", 0),
    ("sell", 1), ("sell", 0.001),
])
def test_off_tick_price_rejected_locally(client, action, price):
    fake_transport(client, lambda *a: pytest.fail("must not reach the network"))
    with pytest.raises(ValueError):
        client.place_order("36", "yes", action, 10, price)


def test_on_tick_price_sent_without_float_noise(client):
    fake_transport(client, lambda *a: {"orderId": "1"})
    client.buy("36", "yes", 1, price=0.1 + 0.2 + 0.12)  # 0.42000000000000004
    assert client.calls[0][3]["price"] == 0.42


@pytest.mark.parametrize("action, price", [("buy", 1), ("sell", 0)])
def test_market_order_price_sentinels_allowed(client, action, price):
    fake_transport(client, lambda *a: {"orderId": "1"})
    client.place_order("36", "yes", action, 1, price)
    assert client.calls[0][3]["price"] == price


def test_whole_float_quantity_sent_as_int(client):
    fake_transport(client, lambda *a: {"orderId": "1"})
    client.buy("36", "yes", 7.0, price=0.5)
    q = client.calls[0][3]["quantity"]
    assert q == 7 and isinstance(q, int)


@pytest.mark.parametrize("kwargs", [
    dict(side="maybe", action="buy", quantity=1),
    dict(side="yes", action="hold", quantity=1),
    dict(side="yes", action="buy", quantity=0),
    dict(side="yes", action="buy", quantity=1.5),
    dict(side="yes", action="buy", quantity=True),
    dict(side="yes", action="buy", quantity=2147483648),
])
def test_invalid_order_fields_rejected_locally(client, kwargs):
    fake_transport(client, lambda *a: pytest.fail("must not reach the network"))
    with pytest.raises(ValueError):
        client.place_order("36", **kwargs)


def test_market_order_omits_price(client):
    fake_transport(client, lambda *a: {"orderId": "1"})
    client.sell("36", "no", 3)
    assert client.calls[0][3]["price"] is None  # stripped from the JSON body by _request


def test_close_position_sells_everything_held(client):
    def handler(method, path, params, body):
        if path == "/portfolio/positions":
            # Docs shape: signed quantity, +YES / -NO, no side field.
            return {"positions": [{"exchangeId": "36", "quantity": 7, "settled": False},
                                  {"exchangeId": "41", "quantity": -2, "settled": False}],
                    "summary": {}}
        return {"orderId": "1"}
    fake_transport(client, handler)
    client.close_position("36", "yes")
    body = client.calls[-1][3]
    assert body["action"] == "sell" and body["side"] == "yes" and body["quantity"] == 7


def test_close_position_no_side_from_negative_quantity(client):
    def handler(method, path, params, body):
        if path == "/portfolio/positions":
            return {"positions": [{"exchangeId": "41", "quantity": -2}], "summary": {}}
        return {"orderId": "1"}
    fake_transport(client, handler)
    assert client.close_position("41", "yes") is None  # holds NO, not YES
    client.close_position("41", "no")
    body = client.calls[-1][3]
    assert body["side"] == "no" and body["action"] == "sell" and body["quantity"] == 2


def test_close_position_with_nothing_held(client):
    fake_transport(client, lambda *a: {"data": []})
    assert client.close_position("36", "yes") is None


def test_batch_and_multi_leg_limits(client):
    fake_transport(client, lambda *a: {})
    leg = {"exchange_id": "1", "side": "yes", "action": "buy", "quantity": 1}
    with pytest.raises(ValueError):
        client.place_batch([leg] * 51)
    with pytest.raises(ValueError):
        client.place_multi_leg([leg] * 11)


def test_cancel_all_needs_exactly_one_scope(client):
    fake_transport(client, lambda *a: {})
    with pytest.raises(ValueError):
        client.cancel_all()
    with pytest.raises(ValueError):
        client.cancel_all(exchange_id="1", market_id="2")
    with pytest.raises(ValueError):
        client.cancel_all(exchange_id="1", everything=True)


def test_cancel_everything_sends_only_the_tournament(client):
    fake_transport(client, lambda *a: {"cancelled": 3, "errors": []})
    assert client.cancel_everything()["cancelled"] == 3
    (method, path, _, body), = client.calls
    assert (method, path) == ("POST", "/orders/cancel-all")
    # None fields are stripped by _request before sending.
    assert {k: v for k, v in body.items() if v is not None} == {"tournamentId": "T1"}


def test_cancel_everything_default_context_omits_body(client):
    client.tournament_id = None
    fake_transport(client, lambda *a: {"cancelled": 0, "errors": []})
    client.cancel_everything()
    assert client.calls[0][3] is None


def test_cancel_everything_verifies_leftovers(client):
    def handler(method, path, params, body):
        if path == "/orders/cancel-all":
            return {"cancelled": 1, "errors": [{"orderId": "5", "error": "x"}]}
        assert params["exchangeId"] is None and params["marketId"] is None
        return {"data": [{"id": 5}], "pagination": {"hasMore": False}}
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError) as exc:
        client.cancel_everything()
    assert exc.value.code == "CANCEL_INCOMPLETE"


def test_cancel_all_partial_failure_verifies_open_orders(client):
    def handler(method, path, params, body):
        if path == "/orders/cancel-all":
            return {"errors": [{"orderId": "5"}]}
        return {"data": [{"orderId": "5"}], "pagination": {"hasMore": False}}
    fake_transport(client, handler)
    with pytest.raises(SuperMarketError) as exc:
        client.cancel_all(exchange_id="36")
    assert exc.value.code == "CANCEL_INCOMPLETE"


def test_paginate_follows_cursor(client):
    pages = {None: {"data": [1, 2], "pagination": {"hasMore": True, "nextCursor": "c2"}},
             "c2": {"data": [3], "pagination": {"hasMore": False, "nextCursor": None}}}
    fake_transport(client, lambda m, p, params, b: pages[params.get("cursor")])
    assert list(client.paginate("/x")) == [1, 2, 3]
    assert list(client.paginate("/x", max_items=2)) == [1, 2]


# ---------------------------------------------------------------- keep-alive transport

import json as _json  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive

    def setup(self):
        super().setup()
        self.server.connections += 1

    def log_message(self, *a):
        pass

    def _send(self, status, payload, close=False, silent_close=False):
        body = _json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        if close or silent_close:
            self.close_connection = True  # silent: client isn't told, like an idle timeout

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        path = self.path.split("?")[0]
        if path == "/api/v1/err":
            self._send(404, {"error": {"code": "NOT_FOUND", "message": "nope"}})
        elif path == "/api/v1/close":
            self._send(200, {"ok": True}, close=True)
        elif path == "/api/v1/html":
            body = b"<html>maintenance</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/v1/drop":
            self._send(200, {"ok": True}, silent_close=True)
        else:
            self._send(200, {"ok": True, "path": self.path})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = _json.loads(self.rfile.read(n)) if n else None
        self._send(200, {"echo": body})


@pytest.fixture
def http_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.connections, server.seen = 0, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def live_client(http_server):
    port = http_server.server_address[1]
    c = SuperMarket(api_key="k", base_url=f"http://127.0.0.1:{port}/api/v1")
    yield c
    c.close()


def test_requests_reuse_one_connection(live_client, http_server):
    for _ in range(5):
        assert live_client.get("/ok", a=1, b=None)["ok"]
    assert http_server.connections == 1
    path, auth = http_server.seen[0]
    assert path == "/api/v1/ok?a=1" and auth == "Bearer k"  # None params dropped


def test_post_body_and_none_fields_stripped(live_client):
    assert live_client.request("POST", "/orders", body={"x": 1, "y": None}) == {"echo": {"x": 1}}


def test_http_error_becomes_supermarket_error_and_keeps_connection(live_client, http_server):
    with pytest.raises(SuperMarketError) as exc:
        live_client.get("/err")
    assert (exc.value.status, exc.value.code) == (404, "NOT_FOUND")
    live_client.get("/ok")
    assert http_server.connections == 1


def test_server_connection_close_header_is_honoured(live_client, http_server):
    live_client.get("/close")
    live_client.get("/ok")
    assert http_server.connections == 2


def test_silently_dropped_connection_is_retried_transparently(live_client, http_server):
    live_client.get("/drop")          # server closes without saying so
    assert live_client.get("/ok")["ok"]  # stale socket -> reconnect + resend once
    assert http_server.connections == 2
    assert [p for p, _ in http_server.seen].count("/api/v1/ok") == 1


def test_one_connection_per_thread(live_client, http_server):
    def work():
        for _ in range(4):
            live_client.get("/ok")
    threads = [threading.Thread(target=work) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert http_server.connections == 3
    assert len(http_server.seen) == 12


def test_unreachable_host_raises_oserror_after_retries(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    c = SuperMarket(api_key="k", base_url="http://127.0.0.1:1/api/v1", timeout=2, max_retries=1)
    with pytest.raises(OSError):
        c.get("/ok")


def test_close_reopens_on_next_request(live_client, http_server):
    live_client.get("/ok")
    live_client.close()
    live_client.get("/ok")
    assert http_server.connections == 2
