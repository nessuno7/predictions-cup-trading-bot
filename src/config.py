"""Every number the trading bot uses, in one place.

    from config import CONFIG

factor_exposure.CONFIG is this same dict (the factor keys were moved here unchanged).
Times are Eastern: US daylight saving ends on 2026-11-01, so on 2026-11-03/04 ET = UTC-5.
"""
from datetime import datetime, timedelta, timezone

ET = timezone(timedelta(hours=-5), "EST")
EDT = timezone(timedelta(hours=-4), "EDT")   # before 2026-11-01 02:00 local

CONFIG = {
    # ------------------------------------------------------------ factor exposure (TICKET-030)
    # market-implied beta: lam = share of the national swing that reaches the race,
    # sigma = sd (points) of the race margin around its expectation
    "offices": {
        "house": {"lam": 1.0, "sigma": 8.5},
        "senate": {"lam": 0.8, "sigma": 9.0},
        "governor": {"lam": 0.6, "sigma": 10.0},
        # chamber control is close to a bet on the national environment itself
        "house_control": {"lam": 1.0, "sigma": 4.0},
        "senate_control": {"lam": 1.0, "sigma": 4.0},
    },
    "clip": 0.01,                 # fv_prob clipped to [clip, 1 - clip] before Phi^-1
    "sigma_n_source": "pooled",   # eda_results.json generic_ballot.error_bins source
    "sigma_n_bins": ("0-7", "8-30", "31-60"),   # 0-60 days to the election
    "sigma_n_fallback": 3.5,      # if eda_results.json can't be read
    "v_floor": 1e-4,              # floor of the idiosyncratic variance v_i
    "refresh_move": 0.02,         # recompute a beta when its fv moved more than this
    "refresh_seconds": 60.0,      # ... or at least this often
    "poll_seconds": 10.0,         # FactorModel.run(): how often fair values are fetched
    # beta forced to 0: Nebraska Senate Dem (no Dem nominee) and the Independent markets
    "zero_beta": ("968", "880", "965", "969"),

    # ------------------------------------------------------------ risk aversion / caps
    # target position ~ edge / (gamma p(1-p)): 0.05 edge at p = 0.5 -> 8,000 shares
    "gamma": 2.5e-5,
    "gamma_target": 0.5,          # only used when gamma is None (derive_gamma)
    "typical_spread": 0.01,       # median Kalshi/Polymarket spread on 2026-10-01
    "quote_spread": 0.02,         # reservation_price default bid/ask width when none given
    "national_limit": 4000.0,     # E_MAX, SUSQie per point of national swing
    "class_capital_cap": 8000.0,          # committed capital per relationship class
    "control_class_capital_cap": 12000.0,  # classes holding a chamber-control market
    "called_class_capital_cap": 15000.0,   # election night, fv outside called_band

    # ------------------------------------------------------------ fair value (TICKET-032)
    "blend": {
        "model_column": "p_dem_slope1",   # EDA/fair_values.csv; best backtest version
        "w": 0.10,                        # model weight in logit space
        "w_wide": 0.25,                   # ... if the external book is wide or stale
        "wide_spread": 0.10,              # combined external spread above this = wide
        "max_disagreement": 0.20,         # |p_model - fv_ext| above this: w = 0
        "clip": 0.01,
    },
    "stale_after": 60.0,          # s; external venue books older than this are dropped

    # ------------------------------------------------------------ capital (TICKET-033)
    "starting_balance": 100000.0,
    "phase_switch": datetime(2026, 11, 3, 18, 0, tzinfo=ET),   # election night starts
    "trading_close": datetime(2026, 11, 4, 12, 0, tzinfo=ET),
    # committed-capital cap (share of starting_balance), TICKET-035: 80% until
    # deleverage_start, linear down to 60% at phase_switch, 95% from there to trading_close
    "deleverage_start": datetime(2026, 11, 1, 0, 0, tzinfo=EDT),   # 00:00 ET, still EDT
    "committed_share_early": 0.80,
    "committed_share_before": 0.60,   # at phase_switch, end of the ramp
    "committed_share_night": 0.95,    # ... from the switch to the close
    # deleveraging (TICKET-035)
    "deleverage_cross_hours": 6.0,    # last hours before phase_switch: may cross the spread
    "deleverage_max_slippage": 0.02,  # ... at most this far from fv
    "converged_tol": 0.01,            # |SIG mid - fv| below this: converged
    "liquidity_band": 0.02,           # liquidity check: sellable within this of fv
    "deleverage_seconds": 60.0,       # DeleverageBot loop
    "min_free_cash": 5000.0,
    # TICKET-002: if GET balance already excludes resting-order collateral, set True
    "cash_excludes_resting": False,
    # cost per share assumed for a position whose cost is unknown (worst case: payout 1)
    "unknown_cost_per_share": 1.0,

    # ------------------------------------------------------------ trading rule (TICKET-034)
    "take_threshold_min": 0.02,   # take if mispriced by more than max(this, fv_sigma)
    "make_half_spread_min": 0.015,  # quote r -+ max(this, fv_sigma)
    "max_take_size": 2000,        # shares per take order (repeat next loop)
    "quote_size": 500,            # shares per side
    "half_size_band": (0.03, 0.97),   # fv outside: half size
    # favourite-longshot bias: Kalshi / Polymarket overprice longshots, so the external fv
    # is least reliable in the tails. fv outside tail_band: take threshold and quote
    # half-spread are at least tail_min_edge (absolute, YES price vs r)
    "tail_band": (0.08, 0.92),
    "tail_min_edge": 0.03,
    "tick": 0.005,
    "loop_seconds": 5.0,

    # ------------------------------------------------------------ rate limit (TICKET-025)
    "rate_limit": {
        "limit": 100,             # requests per fixed window per API key (measured 2026-09-30)
        "margin": 20,             # kept unused: 80 usable (TICKET-067: 5 gave a 429 every window)
        "window_seconds": 60.5,   # server resets ~60.2 s after the first request
        "cancel_reserve": 20,     # cancels: reserved, may borrow from the others
        "sync_cap": 10,           # positions / orders / balance / account / token
        "sync_floor": 4,          # sync slots cancels may never borrow (TICKET-044)
        "warn_exhausted": (3, 5),  # warn if a pool ran dry in 3 of the last 5 windows
    },
    "books": {
        "ids_per_request": 100,   # GET /exchanges/prices: best bid / ask of 100 ids per call
        "idle_refresh_seconds": 300.0,   # no position, no orders, no edge: at most this often
        "idle_edge": 0.01,        # |fv - SIG mid| below this counts as no edge
        "order_reserve": 10,      # books-pool requests a loop leaves to new orders
        # priority = |position| / quote_size + open orders + |edge| / edge_unit
        "edge_unit": 0.01,
        "requote_fv_move": 0.005,  # also process a market whose fv moved this much
    },
    # REST sync (TICKET-044): live state comes from the WebSocket fills / order updates;
    # REST confirms it every `interval`, at once after a WebSocket (re)connect / gap
    # (resync), `discrepancy_recheck` s after a sync that found a discrepancy (once), and
    # for other events (unknown order, fill during a sync, settlement) at most every
    # `event_gap` s
    "sync": {"interval": 60.0, "discrepancy_recheck": 5.0, "event_gap": 15.0},
    "recorder_seconds": 60.0,     # book recorder snapshot interval (TICKET-045)
    "state_path": "src/files/bot_state.json",   # written by src/main.py, read by the dashboard
    "state_seconds": 30.0,

    # ------------------------------------------------------------ watchdog / alerts (TICKET-037/038)
    # every `interval` s: a task that ended, or a loop whose heartbeat (last_beat) is older
    # than max_age s, stops the process with cancel-all (exit code 2). A loop with no
    # heartbeat yet counts from start-up + grace. Tasks not in max_age: done() only.
    "watchdog": {
        "interval": 10.0,
        "grace": 120.0,
        "max_age": {"executor": 30.0, "inventory": 240.0, "bot": 180.0, "delev": 300.0,
                    "recorder": 300.0},
        "ping_seconds": 60.0,         # healthchecks.io ping while healthy
        "stale_share": 0.9,           # alert when this share of markets has stale ext. books
    },

    # ------------------------------------------------------------ go-live ramp (TICKET-043)
    # stage set only by `python -m src.main --stage N` (file stage_path), never advanced
    # by the bot; missing file = stage 0. See src/ramp.py.
    "ramp": {
        "stage_path": "src/files/STAGE",
        "warmup_seconds": 300.0,      # start-up: first loop's orders spread over this
        "stages": {
            0: {"orders": False, "size_mult": 0.0, "max_markets": 0, "both_venues": True,
                "no_disagreement": True, "quotes": False, "committed_share": None,
                "bots": ()},
            1: {"orders": True, "size_mult": 0.10, "max_markets": 20, "both_venues": True,
                "no_disagreement": True, "quotes": False, "committed_share": 0.25,
                "bots": ("mm", "delev")},              # arb only from stage 2 (TICKET-066)
            2: {"orders": True, "size_mult": 0.5, "max_markets": None, "both_venues": False,
                "no_disagreement": False, "quotes": True, "committed_share": None,
                "bots": ("mm", "delev", "arb", "rot")},
            3: {"orders": True, "size_mult": 1.0, "max_markets": None, "both_venues": False,
                "no_disagreement": False, "quotes": True, "committed_share": None,
                "bots": ("mm", "delev", "arb", "rot")},
        },
    },

    # ------------------------------------------------------------ race arbitrage (TICKET-066)
    # At most one party wins a race: when the YES bids of its markets sum above 1, buying
    # NO on all of them locks in sum - 1 per unit. See src/arb_bot.py.
    "arb": {
        "min_edge": 0.01,             # locked-in profit per unit (sum of bids - 1)
        "budget_share": 0.25,         # own committed-capital cap, share of starting balance
        "max_quote_age": 30.0,        # s: both cached SIG quotes refreshed this recently
        "max_unit_qty": 2000,         # units per attempt (one share of every leg = 1 unit)
        "max_attempts_per_window": 3,  # each costs <= 3 books requests (2 orderbooks + order)
        "window_seconds": 60.5,
        "cooldown_seconds": 60.0,     # per race, after any attempt
        "fill_wait_seconds": 5.0,     # wait for WS fills when the reply has no fill counts
        "prune_after": 300.0,         # s a new pair stays in the ledger before held shares count
        "loop_seconds": 2.0,
        "ledger_path": "src/files/arb_pairs.json",
    },

    # ------------------------------------------------------------ capital rotation (TICKET-069)
    # When free cash blocks a near-certain trade (a fair-value take, a confirmed arb), sell
    # a held position only if it is cheap to let go: sold at most max_loss below cost, giving
    # up under max_hold_rate of expected profit per SUSQie freed, never one our side has at
    # fv >= protect_fv. The trade must earn `margin` more per SUSQie than what is given up.
    # See capital.rotation_plan and src/rotation_bot.py.
    "rotation": {
        "margin": 0.01,               # gain - hold rate (per SUSQie) a swap needs
        "max_hold_rate": 0.01,        # expected profit given up, per SUSQie freed: below this
        "max_loss": 0.01,             # sell price at least (1 - this) x cost per share
        "protect_fv": 0.90,           # fv of the held side at or above this: never sold
        "min_captured": 0.5,          # a winner is sold only once it made this share of its profit
        "demand_ttl": 30.0,           # s a blocked take stays a reason to sell
        "loop_seconds": 5.0,
    },

    # ------------------------------------------------------------ election night (TICKET-034)
    "night_stale_after": 15.0,
    "called_band": (0.02, 0.98),  # fv outside: race effectively called
}
