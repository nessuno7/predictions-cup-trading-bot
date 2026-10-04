"""Main script (TICKET-005): everything that calls the API, in ONE process with ONE limiter.

Run it with the python of the conda env `sigtrading` (never base):
    scripts\\run_bot.bat [args]          (Git Bash: scripts/run_bot.sh [args])

    python -m src.main                 dry run (default): computes and logs every order it
                                       would send, sends nothing
    python -m src.main --live          sends orders
    python -m src.main --kill          cancel every open order and pause all bots
                                       (same as `python src/trading_bot.py kill`)
    python -m src.main --stage N       set the go-live stage 0-3 (TICKET-043, src/ramp.py)
                                       and exit; a running live bot picks it up next loop
    python -m src.main --live --stage N   set the stage and trade; --live alone uses the
                                       stage in src/files/STAGE (missing = 0, no orders)
    python -m src.main --dry-run --stage N   dry run at stage N (default 3); the stage
                                       file is never touched by a dry run
    options: --keep-orders (don't cancel our open orders on exit), --duration SECONDS,
             --slug SLUG, --no-arb, --alerts (phone alerts in a dry run too)

Wiring: SuperMarket(limiter) [-> DryRunClient in dry run] -> Executor; InventoryManager
with the factor model and the relationship classes (relationship_classes.py);
BlendedFairValue (FairValue + model blend); CapitalManager (cash every 60 s); SigBooks
(bulk prices, budget-aware); one RealtimeFeed (user, tournament, violations) fanned out by
FeedRouter; FairValueBot + RelationshipArbBot (race arbitrage, TICKET-066) + DeleverageBot (capital
schedule, daily liquidity check) + RotationBot (sells what earns least for a better trade
free cash blocks, TICKET-069). Logs: src/files/logs/. State
file (positions, E, committed capital, free cash, budget use per pool, last fair values)
every 30 s at config state_path, for the dashboard. On exit: cancel all open orders unless
--keep-orders, stop the feed.

Watchdog (TICKET-037, src/watchdog.py): a dead or hung task stops the process with
cancel-all (even with --keep-orders) and exit code 2. Alerts (TICKET-038, src/alerts.py):
ntfy.sh push on start, exit, crash, watchdog, kill / pause, stale feeds and 429s, plus a
healthchecks.io ping every minute; live only unless --alerts. On Windows the PC is kept
from sleeping while the bot runs.
"""
import argparse
import asyncio
import csv
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from alerts import Alerter  # noqa: E402
from arb_bot import RelationshipArbBot  # noqa: E402
from book_recorder import BookRecorder  # noqa: E402
from capital import CapitalManager  # noqa: E402
from config import CONFIG  # noqa: E402
from deleverage_bot import DeleverageBot  # noqa: E402
from rotation_bot import RotationBot  # noqa: E402
from dry_run import DryRunClient  # noqa: E402
from executor import Executor  # noqa: E402
from factor_exposure import MAP_PATH, FactorModel  # noqa: E402
from fair_value import BlendedFairValue  # noqa: E402
from inventory import InventoryManager  # noqa: E402
from rate_limiter import POOLS, RateLimiter  # noqa: E402
import ramp as ramp_mod  # noqa: E402
from relationship_classes import apply_classes, build_classes, race_groups, report  # noqa: E402
from sig_books import SigBooks  # noqa: E402
from strategy_bot import FeedRouter  # noqa: E402
from supermarket_client import SuperMarket  # noqa: E402
from supermarket_realtime import RealtimeFeed  # noqa: E402
import trading_bot as tb  # noqa: E402
from watchdog import Watchdog  # noqa: E402

log = logging.getLogger("supermarket.main")

ROOT = SRC.parent
LOG_DIR = SRC / "files" / "logs"
DEFAULT_SLUG = "midterm-elections"
CASH_REFRESH = 60.0


def setup_logging(level=logging.INFO):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"main_{datetime.now():%Y%m%d_%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.setLevel(logging.WARNING)
    root.addHandler(fh)
    root.addHandler(sh)
    return path


def load_titles(path=MAP_PATH):
    with open(path, newline="", encoding="utf-8") as f:
        return {r["sm_exchange_id"]: r["title"] for r in csv.DictReader(f)}


# ---------------------------------------------------------------------- state file

def build_state(app):
    inv, cap, lim = app["inventory"], app["capital"], app["limiter"]
    books, titles, bot = app["books"], app["titles"], app["bot"]
    positions, unrealized, locked = [], 0.0, 0.0
    for ex, sides in sorted(inv._pos.items()):
        bid, ask = books.get(ex)
        pnl = inv.pnl(ex)
        unrealized += pnl["unrealized"] or 0.0
        locked += pnl["locked"]
        for side in ("yes", "no"):
            shares = sides.get(side, 0.0)
            if shares > 0:
                positions.append({
                    "exchangeId": ex, "title": titles.get(ex), "side": side,
                    "shares": shares, "costBasis": inv._cost.get(ex, {}).get(side),
                    "bid": bid, "ask": ask, "fv": bot.last_fv.get(ex),
                    "unrealized": pnl["unrealized"], "realized": pnl["realized"],
                    "locked": pnl["locked"], "remainingEdge": inv.remaining_edge(ex),
                    "converged": inv.converged(ex)})
    summary = cap.summary()
    return {
        "time": datetime.now(timezone.utc).isoformat(),
        "mode": "live" if app["live"] else "dry-run",
        "stage": app["ramp"].stage().stage,
        "tournament": app["tournament"],
        "cash": cap.cash,
        "free_cash": cap.free_cash(),
        "committed": cap.committed(),
        "cap_limit": summary.get("phase_limit"),
        "cap_share": summary.get("cap_share"),
        "phase": summary.get("phase"),
        "excess": cap.excess(),
        "deleverage": app["delev"].last_plan,
        "liquidity": app["delev"].liquidity,
        "rotation": app["rot"].last_plan,
        "national_exposure": inv.national_exposure(),
        "national_exposure_with_resting": inv.national_exposure(include_resting=True),
        "open_orders": len(inv.orders()),
        "pnl": {"realized": inv.realized_pnl(), "unrealized": unrealized, "locked": locked},
        "positions": positions,
        "budget": lim.stats(),
        "sync": {"interval": inv.sync_interval, "last_sync_at": inv.last_sync_at,
                 "reasons": dict(inv.sync_reasons), "discrepant_syncs": inv.discrepant_syncs,
                 "last_discrepancies": inv.last_discrepancies[:20]},
        "recorder": app["recorder"].stats(),
        "books": {"requests": books.requests, "errors": books.errors,
                  "dirty": len(books.dirty), "known": len(books.books)},
        "fair_values": {e: fv for e, fv in bot.last_fv.items() if fv is not None},
        "arb": app["arb"].summary(),
    }


def write_state(app, path=None):
    path = Path(path or ROOT / CONFIG["state_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(build_state(app), default=str), encoding="utf-8")
    os.replace(tmp, path)


async def state_loop(app):
    while True:
        try:
            write_state(app)
        except Exception:
            log.exception("state file not written")
        await asyncio.sleep(CONFIG["state_seconds"])


async def cash_loop(cap):
    """Cash every CASH_REFRESH s (run() already read it once at start-up)."""
    while True:
        await asyncio.sleep(CASH_REFRESH)
        try:
            await cap.refresh()
        except Exception as e:
            log.warning("cash refresh failed: %s", e)


def keep_awake(on=True):
    """Windows: no idle system sleep while the bot runs (TICKET-038). Closing the lid or a
    manual sleep still wins (see scripts/live_check.md, "Alerts and uptime")."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        es_continuous, es_system_required = 0x80000000, 0x00000001
        flags = es_continuous | (es_system_required if on else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception as e:
        log.warning("keep-awake not set: %s", e)
        return False


# ---------------------------------------------------------------------- startup

def startup_report(app, classes, unassigned):
    cfg, cap, lim = CONFIG, app["capital"], app["limiter"]
    now = time.time()
    st = app["ramp"].stage()
    lines = [
        f"mode: {'LIVE - orders are sent' if app['live'] else 'DRY RUN - nothing is sent'}",
        f"go-live stage {st.stage}{' (fixed, dry run)' if app['ramp'].fixed is not None else ''}: "
        f"{ramp_mod.describe(st)}; start-up orders spread over "
        f"{app['ramp'].warmup_seconds:.0f} s",
        f"tournament: {app['tournament'].get('name')} ({app['tournament'].get('status')}), "
        f"{len(app['ids'])} markets",
        f"config: gamma {cfg['gamma']:.2e}, E_MAX {cfg['national_limit']:,.0f}, "
        f"class capital caps {cfg['class_capital_cap']:,.0f} / control "
        f"{cfg['control_class_capital_cap']:,.0f} / called {cfg['called_class_capital_cap']:,.0f}, "
        f"take >= {cfg['take_threshold_min']}, quote r -+ {cfg['make_half_spread_min']}, "
        f"take size {cfg['max_take_size']}, quote size {cfg['quote_size']}, "
        f"loop {cfg['loop_seconds']} s",
        f"rate limit: {lim.usable} usable per {lim.window} s window; pools "
        + ", ".join(f"{p} {lim.caps[p]}" for p in POOLS),
        f"capital: {cap.schedule_text(now) if hasattr(cap, 'schedule_text') else cap.summary(now)}",
        report(classes, unassigned),
    ]
    text = "\n".join(l for l in lines if l)
    print(text)
    log.info("startup:\n%s", text)
    lines = [f"implied target size edge / (gamma p(1-p)), gamma {cfg['gamma']:.2e}:"]
    for e, p, n in tb.implied_target_sizes(cfg["gamma"]):
        lines.append(f"  edge {e:.2f} at p = {p:.1f}: {n:,.0f} shares")
    print("\n".join(lines))
    log.info("\n".join(lines))


def build(args, limiter=None):
    """Every component, wired. Returns the app dict (no task started)."""
    lim = limiter or RateLimiter()
    real = SuperMarket(limiter=lim)
    tournament = real.get_tournament(args.slug)
    real.tournament_id = tournament["id"]
    client = real if args.live else DryRunClient(real, lim)
    titles = load_titles()
    ids = sorted(titles, key=int)

    ex = Executor(client, realtime=False)
    # a dry run keeps its own inventory state: its fake orders never reach the live file
    import inventory as inventory_mod
    state = (inventory_mod.STATE_PATH if args.live
             else inventory_mod.STATE_PATH.with_name("inventory_dryrun.pkl"))
    inv = InventoryManager(client, tournament_id=real.tournament_id, slug=args.slug,
                           state_path=state)     # sync interval: CONFIG["sync"] (TICKET-044)
    classes, unassigned = build_classes()
    apply_classes(inv, classes)
    inv.attach(ex)
    factor = FactorModel.from_files()
    fvs = BlendedFairValue()
    cap = CapitalManager(inv, client)
    books = SigBooks(client, lim, ids)
    bot = tb.FairValueBot(ex, inv, cap, fvs, factor, ids, books=books, limiter=lim)
    inv.attach_market(books.get, bot.last_fv.get)
    arb = RelationshipArbBot(ex, inv, cap, tournament_id=real.tournament_id, limiter=lim,
                             groups=race_groups(), client=client,
                             # a dry run's fake pairs never reach the live ledger
                             ledger_path="default" if args.live
                             else ROOT / "src" / "files" / "arb_pairs_dryrun.json")
    arb.attach_books(books)
    cap.excluded = arb.committed           # arb pairs: own budget (TICKET-066)
    bot.reserved = arb.reserved
    delev = DeleverageBot(ex, inv, cap, client=client, limiter=lim)
    delev.reserved = arb.reserved
    rot = RotationBot(ex, inv, cap, limiter=lim)    # capital rotation (TICKET-069)
    rot.reserved = arb.reserved
    # live: the stage file (only `--stage N` writes it); dry run: fixed, default 3
    ramp = (ramp_mod.Ramp(pause_path=tb.PAUSE_PATH) if args.live
            else ramp_mod.Ramp(fixed=3 if args.stage is None else args.stage))
    if args.live:
        real.place_guard = lambda: not ramp.halted()   # TICKET-057
    for b in (bot, arb, delev, rot):
        b.ramp = ramp
        b.wait_first_sync = True   # no decisions on the stale state loaded from disk
    start = tournament.get("startDate")
    try:
        start_at = datetime.fromisoformat(str(start).replace("Z", "+00:00")).timestamp()
    except ValueError:
        start_at = None
    recorder = BookRecorder(books, fvs, bot, inv, ids, limiter=lim,
                            interval=CONFIG["recorder_seconds"], start_at=start_at)
    app = {"recorder": recorder, "ramp": ramp, "delev": delev, "rot": rot, "limiter": lim, "real": real, "client": client, "executor": ex, "inventory": inv,
           "capital": cap, "books": books, "bot": bot, "arb": arb, "factor": factor,
           "fvs": fvs, "titles": titles, "ids": ids, "live": args.live,
           "tournament": {k: tournament.get(k) for k in (
               "name", "slug", "status", "startDate", "endDate", "initialBalance",
               "currencyName")}}
    return app, classes, unassigned


async def run(args, alerter=None):
    """Returns True if the watchdog stopped the bot (main exits with 2)."""
    app, classes, unassigned = build(args)
    app["alerter"] = alerter or Alerter.from_env(
        enabled=args.live or args.alerts, prefix="" if args.live else "[dry run] ")
    await app["capital"].refresh()
    startup_report(app, classes, unassigned)
    print(app["alerter"].describe())
    loop = asyncio.get_running_loop()
    ex, inv, books, bot, arb = (app[k] for k in ("executor", "inventory", "books", "bot", "arb"))

    router = FeedRouter(loop)
    router.add(ex.feed_events.put_nowait, {"account", "resync"})
    router.add(books.on_event, {"market", "resync"})
    # a WebSocket (re)connect / gap may have lost fills: confirm positions over REST now
    router.add(lambda ev: inv.request_sync(urgent=True, reason="resync"), {"resync"})
    router.add(arb.on_event, arb.wants)
    feed = RealtimeFeed(app["client"], sink=router.sink)
    ex.feed = feed
    await asyncio.to_thread(feed.subscribe_user)
    feed.subscribe_tournament(app["real"].tournament_id)
    arb.subscribe(feed)
    feed.start()

    tasks = [asyncio.create_task(c, name=n) for n, c in (
        ("executor", ex.run()), ("inventory", inv.run()), ("cash", cash_loop(app["capital"])),
        ("state", state_loop(app)), ("bot", bot.run(report=False)),
        ("delev", app["delev"].run()), ("rot", app["rot"].run()),
        ("recorder", app["recorder"].run()))]
    if not args.no_arb:
        tasks.append(asyncio.create_task(arb.run(), name="arb"))

    stop = asyncio.Event()
    watchdog = Watchdog(app, list(tasks), stop, app["alerter"])
    tasks.append(asyncio.create_task(watchdog.run(), name="watchdog"))
    keep_awake(True)
    await app["alerter"].aping("start")
    await app["alerter"].asend(
        "bot started", f"{'LIVE' if args.live else 'dry run'}, stage "
        f"{app['ramp'].stage().stage}, {len(app['ids'])} markets", tags=["rocket"])
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):   # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    app.setdefault("exit_reason", "stop signal")
    try:
        if args.duration:
            await asyncio.wait_for(stop.wait(), args.duration)
        else:
            await stop.wait()
    except asyncio.TimeoutError:
        app["exit_reason"] = f"--duration {args.duration:.0f} s reached"
    except asyncio.CancelledError:
        app["exit_reason"] = "interrupted"
        raise
    except Exception as e:
        app["failed"] = True
        app["exit_reason"] = f"crash: {type(e).__name__}: {e}"
        raise
    finally:
        try:
            await shutdown(app, tasks, feed, keep_orders=args.keep_orders)
        finally:
            keep_awake(False)
    return bool(app.get("failed"))


async def shutdown(app, tasks, feed, keep_orders=False):
    failed = bool(app.get("failed"))
    alerter = app.get("alerter")
    cancel_note = "open orders kept"
    if failed and keep_orders:
        log.warning("exit after a failure: cancelling every order despite --keep-orders")
        keep_orders = False
    for t in tasks:
        if t.get_name() != "executor":
            t.cancel()
    await asyncio.gather(*(t for t in tasks if t.get_name() != "executor"),
                         return_exceptions=True)
    if not keep_orders:
        try:
            res = await asyncio.to_thread(app["client"].cancel_everything)
            log.info("exit: cancel-all %s", res)
            print(f"exit: cancelled open orders ({res})")
            cancel_note = f"cancel-all {res}"
        except Exception as e:
            log.error("exit: cancel-all failed: %s", e)
            print(f"exit: CANCEL-ALL FAILED ({e}); run `python -m src.main --kill`")
            cancel_note = f"CANCEL-ALL FAILED ({e}): run python -m src.main --kill"
            failed = True
    else:
        print("exit: open orders kept (--keep-orders)")
    try:
        write_state(app)
    except Exception:
        log.exception("final state file not written")
    try:
        app["recorder"].flush()
    except Exception:
        log.exception("recorder: final flush failed")
    stats = app["limiter"].stats()
    log.info("final budget: %s", stats)
    print("budget use: total " + ", ".join(f"{p} {stats['total'][p]}" for p in POOLS)
          + f"; waits {stats['waits']}; 429s {stats['rate_limited']}")
    await app["executor"].stop()
    for t in tasks:
        t.cancel()
    await asyncio.to_thread(feed.stop)
    if alerter is not None:
        reason = app.get("exit_reason", "stop")
        await alerter.asend("bot stopped" + (" (FAILURE)" if failed else ""),
                            f"{reason}; {cancel_note}",
                            priority="urgent" if failed else "default",
                            tags=["rotating_light" if failed else "stop_sign"])
        await alerter.aping("fail" if failed else "")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=False,
                      help="default: compute and log every order, send nothing")
    mode.add_argument("--live", action="store_true", help="send orders")
    mode.add_argument("--kill", action="store_true",
                      help="cancel every open order and pause all bots, then exit")
    ap.add_argument("--keep-orders", action="store_true",
                    help="don't cancel our open orders on exit")
    ap.add_argument("--duration", type=float, default=None, help="stop after SECONDS")
    ap.add_argument("--slug", default=DEFAULT_SLUG)
    ap.add_argument("--no-arb", action="store_true", help="don't start the arbitrage bot")
    ap.add_argument("--alerts", action="store_true",
                    help="phone alerts / healthcheck pings in a dry run too (live: always)")
    ap.add_argument("--stage", type=int, choices=ramp_mod.STAGES, default=None,
                    help="go-live stage 0-3; alone: set it and exit (TICKET-043)")
    args = ap.parse_args(argv)
    # `--stage N` alone only sets the stage; with --live / --dry-run / --duration it runs
    args.set_stage_only = (args.stage is not None and not args.live and not args.dry_run
                           and args.duration is None and not args.kill)
    if not args.live:
        args.dry_run = True
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.kill:
        res = tb.kill()
        print("cancel-all:", res)
        print(f"trading paused ({tb.PAUSE_PATH}); `python src/trading_bot.py resume` to restart")
        Alerter.from_env().send("KILL SWITCH", f"manual kill: cancel-all {res}; trading paused",
                                priority="urgent", tags=["octagonal_sign"])
        return
    if args.stage is not None and (args.live or args.set_stage_only):
        n = ramp_mod.write_stage(args.stage)
        print(f"go-live stage set to {n}: {ramp_mod.describe(ramp_mod.stage_params(n))}")
        if args.set_stage_only:
            print("a running live bot picks it up on its next loop "
                  "(dry run at this stage: --dry-run --stage N)")
            return
    path = setup_logging()
    print(f"log file: {path}")
    try:
        failed = asyncio.run(run(args))
    except KeyboardInterrupt:
        print("interrupted")
        return
    except Exception as e:
        log.exception("bot crashed")
        alerter = Alerter.from_env(enabled=args.live or args.alerts)
        alerter.send("BOT CRASHED", f"{type(e).__name__}: {e}. Check open orders: "
                     "python -m src.main --kill", priority="urgent", tags=["rotating_light"])
        alerter.ping("fail")
        raise
    if failed:
        print("exit: stopped by the watchdog (exit code 2)")
        sys.exit(2)


if __name__ == "__main__":
    main()
