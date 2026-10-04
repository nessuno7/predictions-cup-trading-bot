"""Main script wiring, dry-run client and state file (TICKET-005)."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import main as main_mod
from dry_run import DryRunClient
from executor import Executor, OrderRequest
from inventory import InventoryManager
from rate_limiter import BOOKS, CANCEL, RateLimiter


class FakeReal:
    tournament_id = None

    def __init__(self, *a, **kw):
        self.limiter = kw.get("limiter")
        self.calls = []

    def get_tournament(self, slug):
        return {"id": "T1", "name": "Midterms", "status": "draft", "slug": slug,
                "initialBalance": 100000}

    def get_open_orders(self, **kw):
        self.calls.append("open_orders")
        return [{"id": "real-1", "exchangeId": "5", "side": "yes", "action": "buy",
                 "quantity": 3, "priceLimit": 0.1, "open": True}]

    def get_positions(self, slug=None):
        return {"positions": []}

    def get_order(self, oid):
        return {"id": oid, "open": True}

    def place_order(self, *a, **k):
        raise AssertionError("dry run must never send an order")

    place_batch = place_multi_leg = cancel_order = cancel_all = cancel_everything = place_order


def test_args_default_to_dry_run():
    a = main_mod.parse_args([])
    assert a.dry_run and not a.live and not a.kill and not a.keep_orders
    a = main_mod.parse_args(["--live", "--keep-orders"])
    assert a.live and not a.dry_run and a.keep_orders
    with pytest.raises(SystemExit):
        main_mod.parse_args(["--live", "--kill"])


def test_kill_flag_uses_the_existing_kill(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(main_mod.tb, "kill", lambda: called.append(1) or {"cancelled": 2})
    main_mod.main(["--kill"])
    assert called == [1] and "cancel-all" in capsys.readouterr().out


def test_dry_run_order_ids_differ_between_runs():
    import time
    first = DryRunClient(FakeReal()).place_order("1", "yes", "buy", 10, 0.4)["orderId"]
    time.sleep(0.002)
    second = DryRunClient(FakeReal()).place_order("1", "yes", "buy", 10, 0.4)["orderId"]
    assert first != second and second.startswith("dry-")


def test_dry_run_client_logs_counts_budget_and_sends_nothing():
    lim = RateLimiter(clock=lambda: 0.0, sleep=lambda s: None)
    c = DryRunClient(FakeReal(), lim)
    r = c.place_order("1", "yes", "buy", 10, 0.4)
    b = c.place_batch([{"exchange_id": "2", "side": "no", "action": "buy", "quantity": 5,
                        "price": 0.6}, {"exchange_id": "2", "side": "yes", "action": "sell",
                                        "quantity": 5, "price": None}])
    assert r["open"] and r["orderId"].startswith("dry-")
    assert [x["data"]["open"] for x in b["results"]] == [True, False]   # market: not resting
    assert {o["id"] for o in c.get_open_orders()} == {"real-1", r["orderId"],
                                                       b["results"][0]["data"]["orderId"]}
    c.cancel_order(r["orderId"])
    c.cancel_all(exchange_id="2")
    assert {o["id"] for o in c.get_open_orders()} == {"real-1"}
    assert lim.total == {CANCEL: 2, "sync": 0, BOOKS: 2}
    assert [k for k, _ in c.sent] == ["place", "batch", "cancel", "cancel_all"]
    assert c.get_order("dry-99")["open"] is False


async def test_dry_run_through_executor_and_inventory():
    c = DryRunClient(FakeReal())
    ex = Executor(c, realtime=False)
    ex.register("b")
    inv = InventoryManager(c, state_path=None)
    inv.attach(ex)
    task = asyncio.create_task(ex.run())
    for _ in range(3):
        ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 10, 0.4))
    await asyncio.sleep(0.2)
    assert len(inv.orders()) == 3 and all(o.order_id.startswith("dry-") for o in inv.orders())
    await inv.sync()                      # the fake orders survive a REST sync
    assert len([o for o in inv.orders() if o.order_id.startswith("dry-")]) == 3
    await ex.stop()
    await asyncio.wait_for(task, 5)


def test_build_wires_one_limiter_and_the_classes(monkeypatch):
    monkeypatch.setattr(main_mod, "SuperMarket", FakeReal)
    args = main_mod.parse_args([])
    app, classes, unassigned = main_mod.build(args)
    lim = app["limiter"]
    assert isinstance(app["client"], DryRunClient) and app["client"].limiter is lim
    assert app["real"].limiter is lim and app["books"].limiter is lim
    assert app["bot"].limiter is lim and app["bot"].books is app["books"]
    assert len(classes) == 117 and unassigned == []
    assert app["inventory"].class_of("841") == "house_control"
    assert app["inventory"].factor is app["factor"]
    assert len(app["ids"]) == 237
    assert app["inventory"].state_path.name == "inventory_dryrun.pkl"


def test_state_file_has_what_the_dashboard_needs(tmp_path, monkeypatch):
    monkeypatch.setattr(main_mod, "SuperMarket", FakeReal)
    app, _, _ = main_mod.build(main_mod.parse_args([]))
    inv = app["inventory"]
    inv._pos["841"] = {"yes": 10.0, "no": 2.0}
    inv._cost["841"] = {"yes": 4.0, "no": 1.0}
    app["books"].books["841"] = (0.40, 0.45)
    app["bot"].last_fv["841"] = 0.42
    app["capital"].set_cash(90000.0)
    path = tmp_path / "state.json"
    main_mod.write_state(app, path)
    st = json.loads(path.read_text(encoding="utf-8"))
    assert st["mode"] == "dry-run" and st["cash"] == 90000.0
    assert {(p["side"], p["shares"], p["costBasis"]) for p in st["positions"]} == {
        ("yes", 10.0, 4.0), ("no", 2.0, 1.0)}
    assert st["positions"][0]["bid"] == 0.40 and st["positions"][0]["fv"] == 0.42
    assert set(st["budget"]["used"]) == {"cancel", "sync", "books"}
    assert st["committed"] == pytest.approx(5.0) and "national_exposure" in st
    assert st["fair_values"] == {"841": 0.42}
    # the dashboard reads it
    from dashboard import Portfolio
    snap = Portfolio(path, snapshot_path=tmp_path / "s.jsonl").snapshot()
    assert snap["cash"] == 90000.0 and len(snap["positions"]) == 2


class _Alerts:
    def __init__(self):
        self.sent, self.pings = [], []

    async def asend(self, title, message="", priority="default", **kw):
        self.sent.append((title, message, priority))

    async def aping(self, kind=""):
        self.pings.append(kind)


def _shutdown_app(failed):
    cancelled = []

    async def stop():
        pass
    app = {"client": SimpleNamespace(cancel_everything=lambda: cancelled.append(1) or {"n": 3}),
           "recorder": SimpleNamespace(flush=lambda: None), "limiter": RateLimiter(),
           "executor": SimpleNamespace(stop=stop), "alerter": _Alerts(),
           "exit_reason": "watchdog: task executor ended" if failed else "stop signal"}
    if failed:
        app["failed"] = True
    return app, cancelled


@pytest.mark.parametrize("failed", [True, False])
async def test_shutdown_after_a_watchdog_trip_cancels_despite_keep_orders(monkeypatch, failed):
    """TICKET-037/038: a failure always cancels every order and sends an urgent alert."""
    monkeypatch.setattr(main_mod, "write_state", lambda app: None)
    app, cancelled = _shutdown_app(failed)
    await main_mod.shutdown(app, [], SimpleNamespace(stop=lambda: None), keep_orders=True)
    assert cancelled == ([1] if failed else [])
    (title, msg, prio), = app["alerter"].sent
    assert prio == ("urgent" if failed else "default") and app["exit_reason"] in msg
    assert app["alerter"].pings == (["fail"] if failed else [""])


async def test_failed_cancel_all_on_exit_is_an_urgent_alert(monkeypatch):
    monkeypatch.setattr(main_mod, "write_state", lambda app: None)
    app, _ = _shutdown_app(False)
    app["client"] = SimpleNamespace(cancel_everything=lambda: 1 / 0)
    await main_mod.shutdown(app, [], SimpleNamespace(stop=lambda: None))
    (title, msg, prio), = app["alerter"].sent
    assert prio == "urgent" and "CANCEL-ALL FAILED" in msg and app["alerter"].pings == ["fail"]


def test_args_alerts_flag():
    assert not main_mod.parse_args([]).alerts and main_mod.parse_args(["--alerts"]).alerts
