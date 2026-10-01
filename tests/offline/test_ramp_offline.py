"""Go-live ramp (TICKET-043): stage file, --stage command, stage rules, start-up warm-up."""
from types import SimpleNamespace

import pytest

import main as main_mod
import ramp as ramp_mod
import trading_bot as tb
from executor import OrderRequest
from factor_exposure import FactorModel
from fair_value import MarketFV
from rate_limiter import RateLimiter
from sig_books import SigBooks
from test_bots_offline import BEFORE, MARKETS, EchoBot, rig


# ---------------------------------------------------------------------- stage file / CLI

def test_stage_file_defaults_to_zero_and_rejects_bad_values(tmp_path):
    p = tmp_path / "STAGE"
    assert ramp_mod.read_stage(p) == 0                 # missing: no orders
    p.write_text("banana", encoding="utf-8")
    assert ramp_mod.read_stage(p) == 0
    p.write_text("7", encoding="utf-8")
    assert ramp_mod.read_stage(p) == 0
    assert ramp_mod.write_stage(2, p) == 2 and ramp_mod.read_stage(p) == 2
    with pytest.raises(ValueError):
        ramp_mod.write_stage(4, p)


def test_stage_command_sets_the_file_and_exits(tmp_path, monkeypatch):
    p = tmp_path / "STAGE"
    monkeypatch.setattr(ramp_mod, "stage_path", lambda cfg=None: p)
    a = main_mod.parse_args(["--stage", "2"])
    assert a.set_stage_only and a.dry_run and not a.live
    main_mod.main(["--stage", "2"])                   # returns without starting anything
    assert ramp_mod.read_stage(p) == 2
    a = main_mod.parse_args(["--live", "--stage", "1"])
    assert a.live and not a.set_stage_only and a.stage == 1
    a = main_mod.parse_args(["--dry-run", "--stage", "1"])
    assert a.dry_run and not a.set_stage_only
    assert main_mod.parse_args([]).stage is None
    with pytest.raises(SystemExit):
        main_mod.parse_args(["--stage", "5"])


def test_ramp_reads_the_file_every_time_and_never_advances(tmp_path):
    p = tmp_path / "STAGE"
    r = ramp_mod.Ramp(path=p)
    assert r.stage().stage == 0 and not r.allows("mm")
    ramp_mod.write_stage(1, p)
    assert r.stage().stage == 1 and r.allows("mm") and r.allows("delev")
    assert not r.allows("arb")
    for _ in range(5):
        r.stage()
    assert ramp_mod.read_stage(p) == 1
    assert ramp_mod.Ramp(path=p, fixed=3).stage().stage == 3


def test_stage_parameters_match_the_plan():
    s = [ramp_mod.stage_params(n) for n in ramp_mod.STAGES]
    assert not s[0].orders
    assert (s[1].size_mult, s[1].max_markets, s[1].both_venues, s[1].no_disagreement,
            s[1].quotes, s[1].committed_share) == (0.10, 20, True, True, False, 0.25)
    assert (s[2].size_mult, s[2].max_markets, s[2].quotes, s[2].committed_share) \
        == (0.5, None, True, None)
    assert s[3].size_mult == 1.0


# ---------------------------------------------------------------------- gate

async def test_stage_zero_drops_every_placement_but_not_cancels(tmp_path):
    inv, cap, ex = rig()
    b = EchoBot("delev", ex, inv, cap)
    b.ramp = ramp_mod.Ramp(fixed=0)
    sent = b.send([OrderRequest.place("delev", "1", "yes", "sell", 10, 0.5),
                   OrderRequest.cancel("delev", "o9")])
    assert [r.op for r in sent] == ["cancel"] and inv.orders() == []


# ---------------------------------------------------------------------- FairValueBot

def fv_rig(tmp_path, fv, sig, stage, venues=("kalshi", "polymarket"), disagree=(),
           clock0=1000.0):
    inv, cap, ex = rig()
    clock = [clock0]
    lim = RateLimiter(clock=lambda: clock[0], sleep=lambda s: None)

    def fetch(ids):
        lim.try_acquire("books")
        return {e: sig[e] for e in ids}

    class FVs:
        params = SimpleNamespace(stale_after=60)

        def markets(self, ids):
            return {e: MarketFV(fv[e], fv[e], None, 0.0, e in disagree, 0.005, 0.02, False,
                                False, venues if not isinstance(venues, dict) else venues[e])
                    for e in ids}
    ids = list(fv)
    books = SigBooks(None, lim, ids, fetch=fetch, clock=lambda: clock[0])
    markets = MARKETS + [{"exchange_id": e, "title": f"Will the Democratic Party win the "
                          f"TX-{e} House race?"} for e in ids if int(e) > 3]
    b = tb.FairValueBot(ex, inv, cap, FVs(), FactorModel(markets, sigma_n=3.5), ids,
                        books=books, limiter=lim, pause_path=tmp_path / "PAUSED",
                        clock=lambda: BEFORE)
    b.ramp = ramp_mod.Ramp(fixed=stage, clock=lambda: clock[0])
    b.ramp.warmup_seconds = 0.0          # warm-up tested on its own
    return b, ex, inv, cap, clock


async def test_stage_one_takes_only_small_and_both_venues(tmp_path):
    fv = {"1": 0.50, "2": 0.50, "3": 0.50}
    sig = {"1": (0.40, 0.45), "2": (0.40, 0.45), "3": (0.40, 0.45)}   # ask < r - 0.02: take
    venues = {"1": ("kalshi", "polymarket"), "2": ("kalshi",), "3": ("kalshi", "polymarket")}
    b, ex, inv, cap, clock = fv_rig(tmp_path, fv, sig, 1, venues=venues, disagree={"3"})
    sent = await b.step(now=BEFORE)
    places = [r for r in sent if r.op == "place"]
    assert {r.params["exchange_id"] for r in places} == {"1"}         # 2: one venue, 3: disagreement
    assert all(r.urgent for r in places)                             # takes only, no quotes
    assert places[0].params["quantity"] == int(tb.CONFIG["max_take_size"] * 0.10)
    assert cap.share_cap == 0.25 and cap.phase_limit(BEFORE) == pytest.approx(25000.0)


async def test_stage_three_quotes_full_size(tmp_path):
    fv = {"1": 0.50}
    b, ex, inv, cap, clock = fv_rig(tmp_path, fv, {"1": (0.40, 0.45)}, 3)
    sent = await b.step(now=BEFORE)
    kinds = sorted((r.urgent, r.params["quantity"]) for r in sent if r.op == "place")
    # the take is capped by the rig's class limit (default_limit 1000), not by the stage
    assert kinds == [(False, tb.CONFIG["quote_size"]), (True, min(tb.CONFIG["max_take_size"], 1000))]
    assert cap.share_cap is None


async def test_stage_one_caps_new_markets_best_edge_first(tmp_path, monkeypatch):
    monkeypatch.setitem(tb.CONFIG["ramp"]["stages"][1], "max_markets", 2)
    fv = {str(e): 0.50 for e in range(1, 6)}
    asks = {"1": 0.45, "2": 0.40, "3": 0.46, "4": 0.35, "5": 0.47}
    sig = {e: (0.30, a) for e, a in asks.items()}
    b, ex, inv, cap, clock = fv_rig(tmp_path, fv, sig, 1)
    b.ramp.cfg = dict(b.ramp.cfg)
    sent = await b.step(now=BEFORE)
    assert {r.params["exchange_id"] for r in sent if r.op == "place"} == {"4", "2"}


async def test_startup_orders_are_spread_over_the_warmup(tmp_path):
    fv = {str(e): 0.50 for e in range(1, 11)}
    sig = {e: (0.30, 0.40 + int(e) / 1000) for e in fv}       # lower ask = more edge
    b, ex, inv, cap, clock = fv_rig(tmp_path, fv, sig, 3)
    b.ramp.warmup_seconds = 300.0
    t0 = clock[0]
    placed = []                                               # takes: (time, exchange id)
    every = []                                                # time of every placement
    while clock[0] - t0 <= 330:
        sent = await b.step(now=BEFORE)
        taken = [r.params["exchange_id"] for r in sent if r.op == "place" and r.urgent]
        placed += [(clock[0] - t0, e) for e in taken]
        every += [clock[0] - t0 for r in sent if r.op == "place"]
        for e in taken:                  # the take filled: that ask is gone
            sig[e] = (0.30, 0.55)
        b.books.mark_dirty(taken)
        await b.wait_replies(sent, timeout=2)
        clock[0] += 5
    takes = [e for _, e in placed]
    assert sorted(takes, key=int) == list(fv)                 # every market eventually
    assert takes[0] == "1"                                    # highest edge first
    assert takes == sorted(takes, key=int)                    # best edge first
    first_loop = 20                                           # 10 takes + 10 quotes wanted
    assert every.count(0.0) == 1                              # not one burst
    assert sorted(every)[first_loop - 1] >= 270               # the first 20 take ~5 minutes
    warm = [t for t in every if t < 300]                      # after the warm-up: no limit
    assert max(warm.count(t) for t in set(warm)) <= 2
