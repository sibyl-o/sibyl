"""
Live trading orchestrator — main loop wiring strategy, risk, and execution.

Connects the full pipeline:
    MarketClient → Strategy → RiskManager → TradeExecutor → Exchange
             ↑                                       |
             └──── PnLTracker ← DrawdownMonitor ←────┘
                        ↓
                   TradeLogger + AlertManager

Supports both paper and live modes (determined by which MarketClient
is injected). The poll loop iterates contracts, feeds market data to
the strategy, and submits approved signals.

Usage:
    from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig

    trader = LiveTrader(
        config=LiveTraderConfig(mode="paper"),
        client=paper_client,
        strategy=nfl_strategy,
        risk_manager=risk_mgr,
        executor=executor,
        pnl_tracker=pnl,
    )
    await trader.start()
    await trader.run()
    await trader.stop()
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json
import logging
import math
import signal as _signal
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.config.schema import SibylConfig
    from sibyl.execution.execution_ml import ExecutionMLSelector
    from sibyl.execution.execution_timing import ExecutionTimingAnalyzer
    from sibyl.execution.fill_probability import FillProbabilityModel
    from sibyl.execution.hawkes_process import HawkesEstimator
    from sibyl.execution.maker_taker import MakerTakerOptimizer
    from sibyl.execution.price_history import PriceHistoryTracker
    from sibyl.execution.reconciliation import Reconciler
    from sibyl.ipc.bridge import DXBridge
    from sibyl.risk.drawdown_predictor import DrawdownPredictor
    from sibyl.risk.vpin_gate import VPINEstimator
    from sibyl.trading.ppo_tuner import PPOStrategyTuner

import structlog.contextvars

from sibyl.execution import signal_registry_store
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import (
    KALSHI_FEE_DOMAINS,
    kalshi_fee_cents,
)
from sibyl.learning.alpha_event_ledger import (
    OPEN_FORECAST_DEFAULT_LIMIT as _OPEN_FORECAST_DEFAULT_LIMIT,
)
from sibyl.learning.prob_convention import WEATHER_BASELINE_BASIS
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import MarketClient, MarketData, MarketError, Order, OrderBook
from sibyl.monitoring.alert_manager import AlertManager
from sibyl.monitoring.ledger_divergence import (
    compute_position_divergences,
    summarize_divergences,
)
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.monitoring.trade_logger import TradeLogger
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.risk_manager import RiskCheckResult, RiskManager
from sibyl.trading.signal import Signal, is_exit_signal, is_refused_flatten
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


def settlement_label(pnl_cents: int) -> str:
    """WIN/LOSS/FLAT for a settled POSITION, read from its P&L sign.

    Never from the market's outcome: a NO position loses when the market settles YES,
    and the 2026-11-19 trip journal logged exactly that as "WIN (-350¢)" (#2767).
    """
    if pnl_cents > 0:
        return "WIN"
    if pnl_cents < 0:
        return "LOSS"
    return "FLAT"


#: One-shot latch for `LiveTrader._ledger_domain_for`'s fallback warning. Module
#: level, not instance level: the failure it reports is a half-built instance, on
#: which an attribute latch may not survive.
_LEDGER_DOMAIN_RESOLUTION_WARNED = False


def _merge_retained_position_ids(new_ids: list[str], position_ids: Iterable[str]) -> list[str]:
    """Append open-position contract IDs that a fresh refresh dropped.

    Keeps the refresher's ordering for ``new_ids``, then appends any
    ``position_ids`` not already present, in sorted order so the result is
    deterministic. Always returns a NEW list (never mutates/aliases
    ``new_ids``); when nothing is missing the result equals ``list(new_ids)``.

    Extracted from :meth:`LiveTrader._contract_refresh_loop` so the
    retention logic is unit-testable without racing the async loop +
    ``asyncio.to_thread`` against a wall-clock sleep (the source of the
    TestPositionRetention CI flakes).
    """
    missing = set(position_ids) - set(new_ids)
    return new_ids + sorted(missing)


@dataclass
class ExecutionAlphaContext:
    """Optional execution quality modules — all opt-in.

    These modules enhance order execution quality (timing, maker/taker
    decision, fill probability) but are fully independent of each other
    and the core trading loop.  Bundled into a single object to reduce
    LiveTrader's attribute count.
    """

    timing_analyzer: ExecutionTimingAnalyzer | None = None
    maker_taker_optimizer: MakerTakerOptimizer | None = None
    fill_probability_model: FillProbabilityModel | None = None
    execution_ml: ExecutionMLSelector | None = None
    hawkes_estimator: HawkesEstimator | None = None


# Consecutive CLEAN reconciliation rounds required to auto-clear a self-healed
# reconciliation_escalation kill-switch latch. Small so a recovered trader
# re-arms within a couple of cycles; scoped strictly to the recon reason so real
# risk trips (drawdown/daily_loss/CVaR) are never auto-cleared.
_RECON_AUTOCLEAR_CLEAN_ROUNDS = 2

# Canonical settlements sink (flywheel audit 2026-06-09 #4). Every settled
# contract is appended here regardless of the book's configured log_dir, so the
# per-domain settlement poller (scripts/settle_binary_outcomes.py, default
# logs/trading/settlements.jsonl → validator_outcomes.jsonl) sees EVERY domain.
# Before this, weather books wrote to logs/trading_weather_*/ and NFL wrote
# nowhere (log_dir=""), so their tournament rounds scored ic=None forever. Must
# match the poller's DEFAULT_SETTLEMENTS_PATH.
_CANONICAL_SETTLEMENTS_PATH = Path("logs/trading/settlements.jsonl")

# #1268 item 3: a client↔tracker position divergence must persist this many
# consecutive cycles before the observe-only tripwire WARNs — a one-cycle
# fill-in-flight gap is transient noise, not the #1267 persistent-discard signal.
_DIVERGENCE_WARN_STREAK = 2


def settled_id_confidently_foreign(
    cid: str,
    book_domain: str | None,
    get_plugin: Any | None,
) -> bool:
    """Pure predicate for the #1268 item-2 settled-set hygiene guard.

    True ONLY when a DIFFERENT domain confidently owns ``cid``. FAIL-OPEN by
    construction (returns False on ANY doubt): dropping a genuinely-native id
    would make the book forget it settled and re-settle it — the double-book bug
    the settled set exists to prevent. Drops (True) only when ``get_plugin(cid)``
    resolves to a plugin with a non-empty ``.name`` that differs from
    ``book_domain``. An unknown book domain, no resolver, a resolver error, an
    unresolved id (None), or an unnamed plugin all keep the id (False).

    ``get_plugin`` is the registry's ``get_plugin`` bound method (or None) — the
    resolver is injected so this is testable without a DomainRegistry.
    """
    book = (book_domain or "").strip().lower()
    if not book or get_plugin is None:
        return False
    try:
        plugin = get_plugin(str(cid))
        # ``.name`` inside the try too: a plugin whose name is a property that
        # raises must fail-open (keep the id), not propagate into the save/seed.
        name = (getattr(plugin, "name", "") or "").strip().lower() if plugin is not None else ""
    except Exception:  # noqa: BLE001 — a resolver/introspection error must never drop a native id
        return False
    return bool(name) and name != book


# Domains whose predictions are recorded into the ADR-021 alpha_event_ledger.
# PR-1 was NFL-only; PR-3a added crypto (scalar-bracket / RPS scoring); PR-3b
# adds mlb (pure binary, same-day settle → Brier/rank-IC via compute_scoreboard).
# weather (#1146) records pre-gate (CRPS). economics (PR3) records POST-gate; scored
# since WS-3 (interim binary-strikes Brier). nhl (2026-07-01 cross-domain fan-out) is
# pure binary like mlb — its settler (`_make_nhl_settler`) + `_RESULT_RESOLVABLE_DOMAINS`
# membership were already wired; it was starved SOLELY by absence here + from
# `ScoreboardConfig.domains`. Both added together (pair-locked). Off-season now, so rows
# accrue when the NHL season opens — the STRUCTURAL fix, not a live number today.
_LEDGER_DOMAINS = frozenset({"nfl", "crypto", "mlb", "weather", "economics", "nhl"})

# Recorded-but-deliberately-NOT-yet-scored domains. Empty since WS-3 (master
# measurement plan 2026-08-05) promoted economics to the interim binary-strikes
# Brier series: its threshold strikes (KXGDP/KXCPI/KXPAYROLLS/KXRATECUTCOUNT,
# independent above/below claims) score via compute_scoreboard while the Fed
# partition (KXFEDDECISION, exactly-one-of — do NOT binary-score a partition) is
# excluded by the scoreboard's ticker-prefix guard until a per-prefix shape
# router exists. The mechanism stays: the gate-consistency invariant
# (test_scoreboard_gate_consistency) exempts members from its "every recorded
# domain is routed by ScoreboardConfig" rule, so the next deferred domain
# declares itself here instead of silently producing rows-with-no-series.
RECORD_ONLY_DOMAINS: frozenset[str] = frozenset()

# ADR-021 #52-weather (2026-06-29): forecast-skill domains whose predictions are
# recorded for EVERY scanned contract at decision time — BEFORE the risk-approval gate
# — so the CRPS scoreboard scores the model's full forecast distribution, not just the
# risk-approved subset (panel-endorsed: gating on approval biases the skill metric and
# starves a fully-capacity-capped book). Keep in sync with ScoreboardConfig.crps_domains.
# These domains record-once per contract (in-memory dedup) and settle their un-traded
# forecasts via the measurement channel (publish_measurement) so the ~15 other
# settlement-bus subscribers never see a "settlement" for a contract we never traded.
_CRPS_FORECAST_DOMAINS = frozenset({"weather"})

# Domains whose predictions are recorded BEFORE the risk/approval gate (superset of
# the CRPS domains above). crypto joins (2026-07-02, S1 skill map on live gmk, n=384
# side-reconstructed settled v16b contracts): the mid-band trade filter below blocks
# TRADING outside |market_prob - 0.5| ∈ [0.15, 0.35], so post-approval recording would
# shrink the measured universe to exactly the band we already believe in — the
# scoreboard could never re-observe the band structure (near-money ~zero skill,
# far-OTM NEGATIVE -0.065) that justified the filter. Pre-gate recording keeps the
# FULL scanned universe measurable, and recording whole bracket ladders also improves
# the RPS scoreboard's event-completeness gate (it drops events whose partitions
# aren't fully recorded). Every pre-gate domain MUST also be record-once (below) —
# the record call fires every scan cycle for every scanned contract.
_PRE_GATE_RECORD_DOMAINS = _CRPS_FORECAST_DOMAINS | frozenset({"crypto"})

# Domains whose ledger recording is ONCE-forever per contract (in-memory dedup, same
# `_forecast_seen` set as the CRPS pre-gate path). economics joins the pre-gate
# domains here: its contracts resolve on monthly/quarterly prints but the book
# re-scores them every 60s poll cycle, and the ledger natural key includes
# `predicted_at`, so without this guard each contract wrote ~230 duplicate rows/day
# (ADR-021 wants ONE decision-time row per contract; the prediction doesn't change
# until the print lands). crypto is covered via _PRE_GATE_RECORD_DOMAINS: pre-gate
# recording fires per scan cycle AND the legacy post-approval record call still runs
# for approved signals — the same seen-set dedups both, so an approved crypto signal
# never double-writes.
#
# The sports domains (mlb/nfl/nhl) join here for the SAME reason (2026-07-13): they
# record POST-approval (not pre-gate), but the approved-signal record call fires every
# 30s poll cycle for each still-open contract, and `predicted_at=now()` in the natural
# key meant each contract wrote 10-30 duplicate now()-stamped rows (the 07-11/12 MLB
# lookahead-contamination burst). This is the flood stopgap; it does NOT fix the deeper
# "predicted after game start" validity problem — a game-start guard is the root fix.
#
# Keying `_forecast_seen` on contract_id alone is CORRECT for this ledger (not a coarse
# collision hazard): the alpha_event_ledger is a FORECAST-skill ledger where ADR-021
# wants exactly ONE decision-time row per contract; Kalshi sports contract_ids are
# side-specific (…-LAA ≠ …-SEA), so opposite sides never collide; sports paper books run
# a single @production model, so no cross-model collision; and EXIT/TRIM position
# lifecycle is tracked in `_signal_registry`/PnLTracker, NOT here — an EXIT reaching this
# path would only re-record the same forecast, which record-once rightly suppresses.
_RECORD_ONCE_DOMAINS = _PRE_GATE_RECORD_DOMAINS | frozenset({"economics", "mlb", "nfl", "nhl"})


def _served_model_id(signal: Any) -> str | None:
    """The registry model_id of the weather θ that priced ``signal`` (its
    ``theta_served`` stamp, RSI S3), or None: the book's own identity applies."""
    meta = getattr(signal, "metadata", None)
    if not isinstance(meta, dict) or "theta_served" not in meta:
        return None
    from sibyl.domains.weather.theta_serving import served_model_id

    return served_model_id(meta)


#: A registry entry's model attribution: the provenance ``mint_signal_provenance`` stamps,
#: and a served θ's stamp. An approved exit on a θ-serving book keeps its position's.
_POSITION_IDENTITY_KEYS = (
    "prediction_id",
    "model_id",
    "model_version",
    "model_dir",
    "feature_set_id",
    "regime_id",
    "challenger_name",
    "theta_served",
)


def _served_identity(signal: Any) -> tuple[int, str | None] | None:
    """``(model_version, model_dir)`` of the θ that priced ``signal``, from its stamp: the
    registry row the sidecar resolved this cycle (RSI S3). None for any other signal."""
    meta = getattr(signal, "metadata", None)
    if not isinstance(meta, dict) or "theta_served" not in meta:
        return None
    from sibyl.domains.weather.theta_serving import theta_stamp

    stamp = theta_stamp(meta)
    version = stamp.get("model_version") if stamp is not None else None
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    model_dir = stamp.get("model_dir") if stamp is not None else None
    return version, (str(model_dir) if model_dir else None)


def _forecast_seen_key(signal: Any) -> str:
    """``_forecast_seen``'s key: the contract, or ``<contract>@<θ>`` for a θ-served
    decision row (RSI S3), so the two models' rows never suppress each other."""
    served = _served_model_id(signal)
    cid = str(signal.contract_id)
    return f"{cid}@{served}" if served else cid


#: Kalshi NFL ticker team code -> the code the `games` table uses (nflfastR
#: convention). The two disagree on exactly two teams, and the game-start guard
#: looks kickoffs up BY TEAM PAIR, so every contract involving them resolved to
#: no kickoff and the guard — correctly fail-closed — dropped the alpha record.
#: NFL traded without recording a single measurable prediction.
#:
#: Measured 2026-08-29 by running the real `generate_nfl_contracts` against the
#: live KXNFLGAME slate: 34 contracts, 32 distinct codes, exactly these two
#: absent from `games`. Kept MINIMAL — an alias for a code the DB already has is
#: a rewrite waiting to go wrong, and a test asserts the map stays that way.
NFL_TICKER_TEAM_TO_DB: dict[str, str] = {
    "JAC": "JAX",  # Jaguars
    "LAR": "LA",  # Rams
}


def nfl_db_team_code(ticker_code: str) -> str:
    """Translate a Kalshi ticker team code to the `games` table's code.

    Unknown codes pass through UNCHANGED rather than raising or returning None:
    an unrecognised team should miss in the query, where the guard's
    transient-vs-terminal logic can reason about it, not vanish here.
    """
    return NFL_TICKER_TEAM_TO_DB.get(ticker_code, ticker_code)


# Domains whose alpha-ledger recording is GUARDED against lookahead: a prediction
# whose decision time is at/after the game's scheduled start is a non-forecast and
# is dropped (fail-closed) rather than recorded (the MLB 07-11/12 burst root fix,
# PR-C). ONLY domains whose game START is reliably resolvable belong here:
#   - mlb: parsed from the Kalshi ticker (ET→UTC) — enabled now.
#   - nfl: looked up from the `games.kickoff` timestamptz via the NFL plugin DB
#     (tickers are date-only, so the start can't be parsed) — enabled now (PR-C2),
#     structurally ahead of the Sep NFL season so rows accrue clean at kickoff.
#   - nhl: looked up from `nhl_games.game_start_utc` timestamptz (fetched from the
#     NHL API's startTimeUTC) via the NHL plugin DB — enabled now; populated at the
#     next schedule ingest (rows before that migration are NULL → transient miss).
# A domain NOT in this set records unguarded (crypto/weather have no game-start
# concept). Fail-CLOSED within the set: an unresolvable start time skips + counts,
# rather than silently re-admitting the bug.
_GAME_START_GUARDED_DOMAINS = frozenset({"mlb", "nfl", "nhl"})

# ADR-023 P1b: unknown-price placeholder for a crypto full-ladder record-only row.
# The end-of-cycle single-writer pass has no per-bracket market data in scope (the
# non-traded far-OTM legs were never fetched as individual contracts), so it books
# every bracket at this placeholder — mirroring ShadowForecaster._UNKNOWN_PRICE_CENTS
# so the production and shadow ladders are shaped identically.
#
# WARNING, and the reason this constant caused an outage: the line that used to
# sit here read "market_price_cents is informational only (the RPS scoreboard
# scores predicted_prob, not the price)". That was TRUE when written and was
# silently invalidated by migration 049, which added the market-relative sidecar
# (`market_rps`, `rps_skill`). `_market_rps_for_event` now builds the ENTIRE
# market baseline from that column and disqualifies an event when any bracket
# sits at exactly this value — so booking the placeholder there stopped
# market-relative scoring for the whole domain, and the only symptom was silence.
#
# This sentinel is therefore for `Signal.price_cents`/`edge_cents` ONLY (both
# need a non-optional int). It must never reach the ledger: see
# `LiveTrader._ledger_market_price_cents`, which maps it to NULL.
_CRYPTO_LADDER_UNKNOWN_PRICE_CENTS = 50

#: How often the shadow-ladder failure WARNING may repeat. The first failure always
#: logs; this only bounds the REPEATS, so a permanent break stays visible without
#: emitting ~1,400 identical tracebacks an hour (24 events x 60s cycles).
_SHADOW_FAIL_LOG_INTERVAL_S = 300.0

# The two-sided-quote recovery lives in `crypto_bracket_fields` — the module that
# exists precisely so the production record path and the ShadowForecaster stamp
# IDENTICAL per-ticker fields. A quote is the same class of field as the bracket
# geometry beside it: derived from the same scan cache, and worthless unless BOTH
# identities of a paired comparison derive it the same way. Re-exported under the
# original private names so this module's call site and tests are unchanged.
from sibyl.execution.crypto_bracket_fields import (  # noqa: E402
    scanned_quote_cents as _scanned_quote_cents,
)
from sibyl.execution.crypto_bracket_fields import (  # noqa: E402
    traded_side_quote as _traded_side_quote,
)

#: Re-exported from the ledger, which owns the concept and enforces it.
from sibyl.learning.alpha_event_ledger import (  # noqa: E402
    MARKET_PRICE_UNKNOWN_KEY as _MARKET_PRICE_UNKNOWN_KEY,
)

# Cache sentinel: distinguishes "not yet resolved" from a resolved None (a contract
# whose game start genuinely can't be determined) so a None result is still cached.
_UNSET = object()


class _NoTripReported:
    """No kill-switch trip has had its first refusal reported yet (#2373). A type of its
    own, compared by identity: distinct from a restored trip's key, which is None."""


_NO_TRIP_REPORTED = _NoTripReported()


def _wx_generation_source() -> Any:
    """The weather ladder-cache module, as a patchable seam for tests."""
    from sibyl.domains.weather import ladder_cache

    return ladder_cache


#: The quantum at which two weather forecasts are the SAME forecast: decimals of
#: `(corrected_temp, sigma)`. The model's ladder-memo key already rounds to
#: (2, 3) dp, so this is the memo's own temp quantum and a slightly coarser
#: sigma one — a sub-0.01 sigma wobble from a re-derived forecast is the same
#: view re-served, not a moved forecast that re-records the whole universe
#: every poll (the ~230-rows/contract/day flood the recorder exists to stop).
#: A real move (a new GFS run shifting corrected_temp by 0.5F+) clears it by
#: orders of magnitude.
_WX_FORECAST_QUANTUM_DP = 2

#: `(city, date, metric)` — the weather ladder-memo's event identity, and the key
#: the recorder freezes a snapshot pair under.
_WxEventKey = tuple[str, str, str]


def _wx_forecast_identity(corrected_temp: Any, sigma: Any) -> tuple[float, float]:
    """`(corrected_temp, sigma)` quantized to `_WX_FORECAST_QUANTUM_DP`.

    Raises ``TypeError``/``ValueError`` on a malformed pair; the caller decides
    the blast radius (per entry, never the whole pass).
    """
    return (
        round(float(corrected_temp), _WX_FORECAST_QUANTUM_DP),
        round(float(sigma), _WX_FORECAST_QUANTUM_DP),
    )


def _wx_snapshot_key(forecast: tuple[float, float], first_seen: datetime) -> str:
    """The per-event snapshot key: the FORECAST identity plus when it was first seen.

    Deliberately not the ladder generation — that advances every poll, so a
    gap-fill after a partial write would mint a second snapshot for the same
    forecast and fork the ladder. The first-seen stamp keeps a forecast that
    moves away and back (84 → 85 → 84) distinct from its earlier self: it is
    a new view at a new time, not the old one resumed. Full microsecond
    resolution, because `first_seen` IS the ladder's `predicted_at` and the
    key must be exactly as distinct as that timestamp is.
    """
    return f"t{forecast[0]:.2f}s{forecast[1]:.2f}-{first_seen:%Y%m%dT%H%M%S.%f}"


def _wx_baseline_now() -> datetime:
    """The weather baseline recorder's clock. One call per pass; tests pin it."""
    return datetime.now(UTC)


def _wx_aware(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _wx_forecast_cutoff(event_key: _WxEventKey) -> datetime | None:
    """When a pass for ``event_key`` stops being a forecast, or None if unknowable.

    The fitness scorer's own rule (``weather_fitness.forecast_cutoff_utc``: 10:00
    local on the target date), read from there so the recorder and the scorer cannot
    disagree about it. Any fault, and a naive result, is None, which refuses.
    """
    try:
        from sibyl.research import weather_fitness

        city, target_date, _contract_type = event_key
        cutoff = weather_fitness.forecast_cutoff_utc(date.fromisoformat(target_date), city)
    except Exception:  # noqa: BLE001 — an unknowable cutoff refuses, per event
        return None
    return cutoff if _wx_aware(cutoff) else None


def _wx_split_at_cutoff(
    event_key: _WxEventKey,
    contract_ids: list[str],
    predicted_at: datetime,
    quote_for: Callable[[str], Any],
) -> tuple[list[str], list[str], datetime | None]:
    """``(kept, refused, cutoff)`` for one event's legs bound for a pass at ``predicted_at``.

    #2437. The fitness scorer drops a pass made at or after the forecast cutoff by its
    ``predicted_at`` alone, so a pass predicted BEFORE the cutoff takes a leg only when
    the leg's quote was OBSERVED before it: the evidence's clock, not the recorder's.
    That holds on every write path (a gap-fill, a fresh mint, a moved forecast), so a
    poll straddling the cutoff, a skewed clock or a late gap-fill cannot put post-cutoff
    information into a scored pass, and a pre-cutoff quote processed late is still
    written. A pass at or after the cutoff takes every leg: the scorer drops it whole.
    The predicate is ``predicted_at < cutoff <= quote_observed_at``, the quarantine
    script's. A leg with no quote is kept: the builder records nothing for it and it
    retries. An unknowable cutoff, or a quote time that cannot be placed, refuses.
    """
    cutoff = _wx_forecast_cutoff(event_key)
    if cutoff is not None and predicted_at >= cutoff:
        return list(contract_ids), [], cutoff
    kept: list[str] = []
    refused: list[str] = []
    for cid in contract_ids:
        quote = quote_for(cid)
        if quote is None:
            kept.append(cid)
        elif cutoff is None or not _wx_aware(quote.observed_at) or quote.observed_at >= cutoff:
            refused.append(cid)
        else:
            kept.append(cid)
    return kept, refused, cutoff


#: A gap-filled leg keeps its pass's frozen ``predicted_at`` but takes the quote read on the
#: poll that fills it, which can be hours later. A quote observed more than this long after
#: the pass's ``predicted_at`` is not written (#2437 follow-up), so a written quote is at
#: most 300 s after its predicted_at. (A naive quote time cannot be placed: the cutoff
#: split refuses it before the cutoff, and the scorer drops a pass at or after it.) The
#: bound is the builder's own ``_MAX_QUOTE_AGE_S`` ("was the market there at this
#: predicted_at"), pinned equal by a test; the builder is imported lazily, so the value is
#: repeated here.
_WX_MAX_QUOTE_AFTER_S = 300.0
#: Recordable touches remembered per leg, newest last: 128 polls is about 11.5 h at the
#: ~5.4 min poll, past the 6.1 h maximum lag measured on gmk. Process-local, like the
#: snapshot memory: a restart forgets it, and a restart also ends gap-filling. So after a
#: restart a late leg with no recordable touch since then is skipped, not substituted:
#: variant B1's cost, measured at 0.001-0.005 per round.
_WX_TOUCH_MEMORY = 128


def _wx_latest_touch(seen: Iterable[Any], at: datetime) -> Any:
    """The newest remembered touch observed at or before ``at`` (``seen`` is oldest
    first), or None."""
    for q in reversed(list(seen)):
        if q.observed_at <= at:
            return q
    return None


def _wx_resolve_late_quotes(
    contract_ids: list[str],
    predicted_at: datetime,
    quote_for: Callable[[str], Any],
    prior_touch: Callable[[str, datetime], Any],
) -> tuple[list[str], dict[str, Any], list[str], int]:
    """``(kept, substitutes, skipped, on_time)`` for one event's legs bound for a pass.

    A leg whose quote was observed more than ``_WX_MAX_QUOTE_AFTER_S`` after the pass's
    ``predicted_at`` takes, instead, that leg's latest remembered touch observed AT OR
    BEFORE ``predicted_at`` (``prior_touch``): stale, not later than the pass. Measured on
    v3's scored rounds (variant B3 of the late-quote impact study) the substitution moves
    every θ's paired lower bound by at most 0.00022 and flips nothing, where dropping the
    leg moved them by 0.001-0.005. With no such touch the leg is ``skipped``. A kept leg's
    own quote is at most ``_WX_MAX_QUOTE_AFTER_S`` (300 s) after ``predicted_at``, not
    necessarily at or before it. A leg with no quote at all is
    kept: the builder counts it ``no_quote`` and it retries. A leg whose quote time is not
    tz-aware cannot be placed against ``predicted_at`` and is kept as before this check (the
    cutoff split refuses it before the cutoff; the scorer drops a pass at or after it); it
    is not counted on time. ``on_time`` counts legs whose own aware quote is inside the
    bound. The touch memory behind ``prior_touch`` is process-local, so after a restart a
    late leg with no recordable touch since then is skipped: variant B1's cost, measured at
    0.001-0.005 per round. Runs after ``_wx_split_at_cutoff``."""
    bound = timedelta(seconds=_WX_MAX_QUOTE_AFTER_S)
    kept: list[str] = []
    substitutes: dict[str, Any] = {}
    skipped: list[str] = []
    on_time = 0
    for cid in contract_ids:
        quote = quote_for(cid)
        if (
            quote is None
            or not _wx_aware(quote.observed_at)
            or quote.observed_at - predicted_at <= bound
        ):
            kept.append(cid)
            on_time += quote is not None and _wx_aware(quote.observed_at)
            continue
        prior = prior_touch(cid, predicted_at)
        if prior is None:
            skipped.append(cid)
        else:
            kept.append(cid)
            substitutes[cid] = prior
    return kept, substitutes, skipped, on_time


def _ledger_quote_fields(signal: Any) -> tuple[int | None, int | None, datetime | None]:
    """``(quote_bid_cents, quote_ask_cents, quote_observed_at)`` off a signal's metadata.

    The raw two-sided touch rides `Signal.metadata` from the ladder writer to here,
    then lands in its OWN ledger columns (migration 061). It has to be re-extracted
    rather than passed as an argument because every caller of
    ``_record_alpha_prediction`` shares one signature.

    Every domain has a quote to give. This once read "only the crypto ladder has a
    quote to give", which described where the keys were STAMPED, not where a quote
    existed — ``_stamp_quote_metadata`` now supplies them centrally from the paper
    client''s ``quote_quality`` snapshot, so a domain no longer has to remember.

    Strict and all-or-nothing. A partial or malformed quote yields ``(None, None,
    None)``: a lone bid cannot anchor a two-sided baseline, and half a quote recorded
    as a whole one is precisely the class of plausible-looking fabrication this
    column exists to end. Never raises — a metadata problem must not stop a
    prediction being recorded.
    """
    meta = getattr(signal, "metadata", None) or {}
    bid, ask, seen = (
        meta.get("quote_bid_cents"),
        meta.get("quote_ask_cents"),
        meta.get("quote_observed_at"),
    )
    # `bool` is a subclass of `int`, so `isinstance(True, int)` is True and a stray
    # flag would be stored as 1c. Both sides need the check — an earlier revision
    # guarded only `bid`, and the test written alongside it only covered `bid`,
    # because guard and test came from the same wrong mental model.
    # `bool` subclasses `int`, so `isinstance(True, int)` is True and a stray flag
    # would be stored as 1c. BOTH sides need it — an earlier revision guarded only
    # `bid`, and the test written alongside covered only `bid`, because guard and
    # test came from the same wrong mental model.
    #
    # Written as explicit per-name checks rather than a loop so the type checker
    # narrows them; a generator over `(bid, ask)` reads identically and narrows
    # neither, which is how the range check below silently became `int >= None`.
    if not isinstance(bid, int) or isinstance(bid, bool):
        return None, None, None
    if not isinstance(ask, int) or isinstance(ask, bool):
        return None, None, None
    # RANGE, not just type. These values arrive via `Signal.metadata`, a free-form
    # dict any producer can write — `scanned_quote_cents`'s `two_sided_quote_ok`
    # guard protects the path that produced them TODAY, not this one. `SMALLINT`
    # accepts +-32767, so without this a crossed or out-of-range book lands in the
    # baseline columns looking perfectly ordinary.
    if not 0 <= bid <= ask <= 100:
        return None, None, None
    if isinstance(seen, str):
        try:
            seen = datetime.fromisoformat(seen)
        except ValueError:
            return None, None, None
    if not isinstance(seen, datetime):
        return None, None, None
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return bid, ask, seen


class _PinnedQuotes:
    """One event's quote observations, resolved at most ONCE per ticker.

    Production and the ShadowForecaster write their halves of an event's ladder
    microseconds apart, but the scan cache is refreshed by a SEPARATE loop
    (`_contract_refresh_loop`, hourly). A refresh landing between the two writes
    would give the two identities different books for the same event — one scored
    against a market the other never saw. `_market_rps_for_event` is all-or-nothing
    per event, so that does not blur a number, it silently DROPS the event from one
    identity's baseline and keeps it in the other's: a partially-paired comparison,
    which is worse than an unpaired one because it still looks like a pairing.

    Rare (a millisecond window against an hourly refresh) but not rateable, and
    exactly the class of race that shows up as inexplicable metric drift months
    later. This is the same discipline already applied to `snapshot`, extended from
    "one predicted_at per partition" to "one market observation per partition".

    MEMOIZING rather than pre-enumerated on purpose: the two identities' partitions
    need not contain the same tickers (they are different models), so a pre-built
    map keyed off production's partition would hand the shadow a `None` for any
    bracket only IT scored — silently converting "quoted" into "unquoted" and
    re-creating the absence-coercion this whole arc is about, just in the opposite
    direction.
    """

    __slots__ = ("_cache",)

    def __init__(self) -> None:
        self._cache: dict[str, tuple[int, int, datetime] | None] = {}

    def get(self, ticker: str) -> tuple[int, int, datetime] | None:
        if ticker not in self._cache:
            # Resolved through the module global so a test patching
            # `_scanned_quote_cents` still reaches this path.
            self._cache[ticker] = _scanned_quote_cents(ticker)
        return self._cache[ticker]


class _NotAGame:
    """Type of the :data:`NOT_A_GAME` sentinel (a class so ``is`` + repr are clean)."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover — debugging affordance
        return "NOT_A_GAME"


# Third state for a game-start resolution, alongside "a kickoff" and "None".
#
# ``None`` means the lookup FAILED — we expected a start time and could not get one,
# so the lookahead guard fails CLOSED and drops the prediction. ``NOT_A_GAME`` means
# there is no start time BY CONSTRUCTION: the contract's outcome is decided by a
# SEASON, not by one kickoff (``KXNFL-26-WIN-KC``, ``KXSB-26-KC``, …). Collapsing the
# two is what froze NFL recording — every season-scoped prediction looked like a
# failed kickoff lookup and was dropped forever (6,265 open ledger rows, nothing
# recorded after 2026-07-08). A non-game cannot be a lookahead trade, so the guard is
# INAPPLICABLE to it and the prediction records.
#
# Deliberately NOT "anything without a date": a dateless contract that IS a game (an
# NFL spread/total) keeps failing closed, because there its start is merely
# unresolvable. The classifier is the parser's ``SEASON_SCOPED_CONTRACT_TYPES``.
NOT_A_GAME = _NotAGame()

# ADR-021 #44 crypto-void (2026-06-29): scalar-bracket domains whose recorded
# predictions are settled from Kalshi's AUTHORITATIVE public result (read-only, no
# auth) on the measurement channel — the paper position-settler can't read Kalshi
# (no creds) so `between` brackets never settle, starving the event-level RPS
# scoreboard. Settled per-EVENT (the partition is the unit): only when every open
# bracket is FINALIZED and EXACTLY ONE settled YES. Keep in sync with
# ScoreboardConfig.scalar_bracket_domains.
_SCALAR_BRACKET_FORECAST_DOMAINS = frozenset({"crypto"})

# ADR-021 signal-settlement reconciler (2026-06-30): domains whose UNFILLED signal
# predictions (recorded WATCH/HOLD names never traded) are settled OFF the trade path
# via the factory-injected `_contract_settler` — which for these domains resolves any
# contract by id against authoritative ground truth (for weather the venue's own
# determination since #2313, an NWS observation before it / final game score),
# POSITION-INDEPENDENTLY. The keystone bug (flywheel audit): `_settle_expired`
# settles only FILLED positions, so the scoreboard measured the EXECUTED subset, never
# the SIGNAL (its whole purpose). This generalizes the weather forecast-settle sweep to
# every settler-resolvable domain — the `_contract_settler` IS the per-domain result
# provider; crypto is the one exception (its book can't read Kalshi auth, so it settles
# via the public-result path in `_settle_crypto_brackets`). Settled on the MEASUREMENT
# channel (pnl=0) so an un-traded outcome never reaches the money/validator/drift subs.
# CONTRACT (panel review): each domain's `_contract_settler` MUST be a PURE READER (no
# P&L / lock / state mutation) — the sweep calls it with UNFILLED contract-ids off the
# trade path, so any side effect would corrupt state for predictions we never traded.
# (weather = NWS read, mlb/nfl/nhl = final-score DB read, economics = FRED-parquet read —
# all pure today.) economics (2026-07-01 cross-domain fan-out) settles here to DRAIN its
# 3.7k orphaned recordings against ground truth (`_make_economics_settler`: CPI/payrolls/
# GDP threshold strikes + the Fed 5-way partition via DFF, guarded on the effective-day DFF
# observation EXISTING — PENDING until it does, PR #2162). It stays RECORD_ONLY (unscored) —
# settling banks the resolved data + clears the `stale_open` starvation FAIL; scoring waits on
# the mixed-geometry
# per-contract shape router (see RECORD_ONLY_DOMAINS). Settle ≠ score (measurement-first).
_RESULT_RESOLVABLE_DOMAINS = frozenset({"weather", "mlb", "nfl", "nhl", "economics"})

# ADR-031 §1.0 — domains whose forecast-settle sweep ALSO captures the venue's own
# determination into `venue_determination`, as a second record whose truth does not
# depend on our parser. Weather first because it is where the wrong-event defects
# were found (a `T` letter whose inequality direction is not in the letter, a `B`
# interval read as a bound, a city centroid standing in for the venue's named
# station). Capture runs BEFORE the settler call and is NOT conditioned on its
# result: a determination that only exists where our settler succeeded is a record
# of our own successes, not of the venue's verdicts. Economics since 2026-10-12: its
# settler decided outcomes from FRED, and KXGDP-26JUL30-T1.5 settled YES here where
# the venue finalized NO (#2533). Economics is in `_RESULT_RESOLVABLE_DOMAINS`, so its
# sweep reaches the capture (unlike crypto; see `sibyl/reality/README.md`).
_DETERMINATION_CAPTURE_DOMAINS = frozenset({"weather", "economics"})
# Domains whose CONFIGURED contracts are capture candidates too, not only their ledger
# contracts (2026-10-18). A ledger row exists only when a signal is not SKIP, so a
# contract the book models and always skips had no row and was never asked about: on gmk
# KXCPI-26SEP-T0.1/0.2/0.3 had 0 ledger rows and 0 venue_determination rows after 20,661
# SKIP evaluations. Economics only: its list is a curated 25 tickers (paper_economics.toml)
# and its ledger arms asked 21 distinct tickers, ~18 asks an hour, over the 24h to
# 2026-10-18 19:46Z, inside the budget. Weather's universe is AUTO-GENERATED (60
# contracts per book on gmk, two books) and its ledger arms already asked 170 distinct
# tickers, ~110 an hour, against the 25-per-sweep cap; adding its universe would take
# budget from the backfill tail and change weather's capture. These captures never
# create a ledger row or reach a settler, and they are not in the agreement check's
# denominator (its `_LEDGER_SQL` reads settled ledger rows). They DO affect the check:
# they refresh R1's capture freshness. `check_determination_agreement._FRESHNESS_SQL`
# reads every capture in the domain with no ledger join, so a usable answer for a
# configured-only market resets `capture_age_hours`, and with it R1's stale/PASS read.
# That is intended: the venue's verdict on a market we model is a real reality contact,
# and the capture path that produced it is alive. A restart does not re-ask a finalized
# one early (`_seed_configured_clock`), so the reset tracks the venue's answers, not
# deploys. They do not enter the check's informational `venue_settled_ledger_open`
# orphan count: that query reads only tickers with a ledger row.
_CONFIGURED_CAPTURE_DOMAINS = frozenset({"economics"})
# Kill switch. Default ON: an instrument that ships disabled is the "not
# instrumented" state ADR-031 exists to make visible. Set to "0" on a host that
# must not make the outbound public GET.
_DETERMINATION_CAPTURE_FLAG = "SIBYL_VENUE_DETERMINATION_CAPTURE"
# Per-sweep fetch budget and per-ticker cooldown. The sweep runs ~every 60s over
# every OPEN forecast row, most of which are contracts the venue has not settled
# yet, so an uncapped capture would re-ask the venue about hundreds of in-flight
# markets every minute. A capture is TERMINAL once the venue reports a non-empty
# `result` AND a `finalized` status; everything else — `determined` included (#2326)
# — is retried after the cooldown, so a market that settles or finalizes later is
# still captured. Never marking a not-yet-settled market as done is the
# difference between an instrument and a fail-open one.
_DETERMINATION_MAX_PER_SWEEP = 25
_DETERMINATION_RECAPTURE_S = 3600.0
# ... and a TERMINAL (finalized) ticker is still asked AGAIN, slowly (#2396, R4 B8): the
# venue's Rule 5.17(g)(3) provides for a post-settlement "expiration value adjustment"
# with no time limit, so a finalized verdict is re-asked at most once per this interval
# for ``_DETERMINATION_BACKFILL_DAYS`` after its FIRST usable finalized capture in
# ``venue_determination``: ONE durable anchor, read from the store, for the in-process
# check and the backfill's re-ask arm alike (``first_finalized_at`` /
# ``_FIRST_FINALIZED_SQL``), so a restart never resets it. A later answer that differs
# reads as a contradiction, never silently.
_FINALIZED_REASK_S = 7 * 86400.0
# An OUTSTANDING outcome review (#2394 panel G4) is re-asked on its OWN cadence, whatever
# its finalized market's #2396 window says: the venue's Rule 7.1(b) gives its committee
# 24 h to decide, so at most once per this interval, for VENUE_SETTLEMENT_BOUND from the
# review (``review_due_for_reask``). Past that bound the #2396 re-ask arm owns it again
# (the ownership rule in ``_determination_backfill_candidates``).
_REVIEW_REASK_S = 24 * 3600.0


def _determination_wall_now() -> datetime:
    """The wall clock the re-ask window is measured on (a seam for the tests)."""
    return datetime.now(UTC)


def _is_transient_fetch_failure(determination: Any) -> bool:
    """A fetch the venue did not ANSWER: no HTTP status (a timeout, a network error, an
    unbuilt client), a 429, or a 5xx; the same split ``kalshi_determination._fetch_one``
    retries on. A 404, any other 4xx, or a malformed 200 body is the venue answering
    (cap2 verify finding 1: on gmk every economics pass carries 404s), so it never marks
    a capture pass troubled."""
    if getattr(determination, "fetch_error", None) is None:
        return False
    status = getattr(determination, "http_status", None)
    return status is None or status == 429 or (isinstance(status, int) and status >= 500)


# Wall-clock budget for one capture pass. The fetch is SYNCHRONOUS inside the
# settle sweep, and a venue that hangs costs 4 attempts x 10s per ticker: an
# unbudgeted pass of 25 would stall weather settlement for ~16 minutes. "Never
# blocks a settlement" is only true of exceptions unless time is bounded too.
# The budget is checked BETWEEN tickers, so the real ceiling is the budget plus
# one ticker's worth of timeout.
_DETERMINATION_MAX_SECONDS_PER_SWEEP = 60.0
# How far back the BACKFILL looks for settled rows with no usable determination.
# Settled Kalshi markets leave the LIVE endpoint after ~2-3 months; the capture then
# reads them from the venue's archive (``kalshi_determination``: a live 404 asks
# /historical/markets), so a longer window would no longer buy only 404s. It is kept at 45
# days because widening it is a BACKFILL of history, which is the operator's decision
# (ADR-031 Erratum 2026-09-30, #2420); a shorter one drops contracts that settled
# during an outage. Bounded further by the per-sweep budget above.
_DETERMINATION_BACKFILL_DAYS = 45
_DETERMINATION_BACKFILL_LIMIT = 200

# Head-of-line starvation guard (panel-approved 2026-07-02): a contract id the
# domain's settler failed to resolve this many CONSECUTIVE sweeps is dead-lettered
# for the rest of the process lifetime — excluded from the settler CALL (never from
# the ledger query, so the open rows stay visible and a restart retries everything).
# Bounded by open contracts; a resolved contract resets its miss count. Cheap
# in-process complement to the SQL DISTINCT-ON window fix: permanently-unresolvable
# contracts (legacy strike-less economics forms, voided markets) stop burning the
# settler's ground-truth lookups every cycle.
_FORECAST_DEAD_LETTER_MISSES = 3

# One settler result: ``(contract_id, outcome)`` or ``(contract_id, outcome,
# realized_value)`` — see ``_settle_expired`` for the 3rd element's meaning.
# A settler's per-contract result, grown twice by the same rule: consumers read it
# POSITIONALLY and default anything they do not find, so a longer tuple is additive and
# a settler that has nothing extra to say keeps returning the short one.
#   2-tuple: (contract_id, outcome)
#   3-tuple: + the realized scalar CRPS scores against (ADR-021 #52-weather)
#   4-tuple: + the ``settle_reason`` stamped on the ledger row, which exists so that
#            WHERE a verdict came from is a per-row fact rather than a convention
#            readers have to know. Weather now settles on the venue's own
#            determination while every other domain still derives its own outcome, and
#            an unmarked column holding both would be the same silent
#            two-conventions-in-one-column defect this repo has already paid for.
SettlementItem = (
    tuple[str, bool] | tuple[str, bool, float | None] | tuple[str, bool, float | None, str]
)


class SettlementBatch(list[SettlementItem]):
    """A settler's return: the resolved settlements as list items, plus the
    contract ids it recognised but could NOT YET resolve — ``pending``.

    Three outcomes per attempted contract id:

    * **resolved** — an item in the list;
    * **pending** — in ``pending``: the truth does not exist yet (a release date
      not reached, a horizon not passed, the FRED observation that could show a
      Fed decision not yet published). Retry later. NOT a miss: the sweep's
      dead-letter accounting resets on it exactly as it does on a resolve;
    * **unresolvable** — in neither: the settler cannot act on this id and has
      no reason to expect that to change (unparseable, unknown type, a series
      the store lacks). Counts toward ``_FORECAST_DEAD_LETTER_MISSES``.

    A plain ``list`` return means "nothing pending" — every unresolved id is a
    miss — which is exactly what every settler returned before this type
    existed, so settlers that never wait need no change.

    Why a list subclass with an attribute rather than a sentinel item: both
    consumers read outcomes positionally (``_settlement_item[1]``,
    ``bool(item[1])``), so a ``(cid, None)`` marker in the list would settle NO
    in any consumer that did not know about it. Here an unaware consumer sees
    only real settlements; the worst case is the old behaviour, never a
    fabricated outcome.

    Background (PR #2162 panel, 7/7 legs): the KXFEDDECISION settler learned to
    REFUSE while FRED's DFF store lags the decision (~5 days) instead of
    fabricating "the Fed held" from a pre-decision row. But the forecast sweep
    counted each refusal as a miss, so at a 60-second poll the 45 open September
    rows would have been dead-lettered within three minutes of deploy — days
    before the data could exist — and never attempted again until a restart.
    "Settled wrong" had become "never settled".
    """

    def __init__(self, items: Any = (), *, pending: Any = (), fractional: Any = None) -> None:
        super().__init__(items)
        self.pending: frozenset[str] = frozenset(str(c) for c in pending)
        #: Contracts the venue settled at a PRICE, not yes/no (#2393), mapped to what it
        #: paid a YES contract in whole cents. OUT OF BAND for the same reason as
        #: ``pending``: an unaware consumer reads items positionally, so a list item
        #: here would be booked as a fabricated yes/no. An unaware consumer sees nothing
        #: and settles nothing, the old behaviour; ``_settle_expired`` books a held
        #: position at the price, and the forecast sweep excludes the record-only row.
        self.fractional: dict[str, int] = dict(fractional or {})


def settlement_pending_ids(settlements: Any) -> frozenset[str]:
    """The ``pending`` ids of a settler result — empty for a plain list."""
    return frozenset(str(c) for c in getattr(settlements, "pending", ()))


def settlement_fractional_payouts(settlements: Any) -> dict[str, int]:
    """The ``fractional`` payouts (cid -> YES cents) of a settler result — empty for a
    plain list. Whole cents in [0, 100] only: anything else (a float, a bool, a string, out
    of range) is skipped and named, never coerced or truncated into a payout."""
    out: dict[str, int] = {}
    for c, v in (getattr(settlements, "fractional", None) or {}).items():
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100:
            logger.warning(
                "settle: last-fair-price payout for %s is %r, not whole cents in [0, 100]; skipped",
                c,
                v,
            )
            continue
        out[str(c)] = v
    return out


# Stop re-polling Kalshi for a scalar-bracket event that has been expired this long
# and still isn't settled — it was voided/cancelled or its winning bracket was never
# in our recorded set, so it can never complete. It stays open + excluded from RPS
# (counted as incomplete in measurement-health), but we don't HTTP-poll it forever
# (panel review: bound the resource leak).
_CRYPTO_SETTLE_MAX_AGE_DAYS = 14

# Crypto scalar-bracket geometry + horizon-bucket helpers, + the shared
# parser instance. Lifted to ``crypto_bracket_fields.py`` (2026-07-04, Phase 1
# Task 3 Step 0) so the Phase-1 ShadowForecaster seam (directional.py/
# hybrid.py) can derive the IDENTICAL geometry production stamps here, rather
# than duplicating the parse logic. Re-exported under the original private
# names for backward compatibility with this module's own call sites (below)
# and existing tests that import the two functions directly from
# ``live_trader``.
from sibyl.execution.crypto_bracket_fields import _CRYPTO_PARSER  # noqa: E402
from sibyl.execution.crypto_bracket_fields import (  # noqa: E402
    crypto_horizon_bucket as _crypto_horizon_bucket,
)
from sibyl.execution.crypto_bracket_fields import (  # noqa: E402
    crypto_scalar_bracket_fields as _crypto_scalar_bracket_fields,
)


def _append_jsonl_locked(path: Path, line: str) -> None:
    """Append one line to ``path`` under an exclusive advisory lock.

    All paper daemons run from the same ``WorkingDirectory``, so they all
    append to the one relative canonical ``settlements.jsonl``. A bare
    ``open(a)+write`` is atomic only up to PIPE_BUF (~4 KB on Linux); a record
    that ever exceeds that could interleave with another daemon's write and
    corrupt a line. An exclusive ``flock`` serializes concurrent writers so a
    fat record stays whole. Fail-soft: if locking is unavailable (e.g. an FS
    that doesn't support flock) we still write — never drop the record. The
    lock auto-releases when the fd closes.
    """
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        locked = False
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            locked = True
        except OSError:
            pass  # no flock support → fall back to PIPE_BUF-atomic bare append
        try:
            f.write(line)
        finally:
            if locked:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


@dataclass
class LiveTraderConfig:
    """Configuration for the live trader."""

    mode: str = "paper"  # "paper" or "live"
    poll_interval_seconds: float = 5.0
    equity_snapshot_interval_seconds: float = 60.0
    max_contracts_per_cycle: int = 50
    reconciliation_interval_seconds: float = 3600.0
    contract_ids: list[str] = field(default_factory=list)
    contract_refresh_interval_seconds: float = 0.0  # 0 = disabled
    checkpoint_path: str = ""  # Path for PnL state checkpoints
    # ADR-013: the domain tag for this book's shadow paper-ledger events. When
    # empty it is derived process-level from the ``checkpoint_path`` stem (e.g.
    # ``data/paper_equities_250d_state.json`` → ``equities_250d``) so a single-
    # domain book's fills, the seed, and the soak all agree on ONE domain —
    # instead of per-contract resolution that tags fills with the plugin name
    # (``equities``) while the soak folds the filename-derived ``equities_250d``.
    # Set explicitly only to override the derived value (rare).
    ledger_domain: str = ""
    empty_cycle_warn_threshold: int = 10  # Warn after N empty cycles
    allocation_path: str = ""  # Path to allocation.json for per-domain caps
    # H11: Max transient errors before escalating to kill switch
    max_transient_errors: int = 50
    # H12: Max consecutive price feed failures before warning
    max_price_feed_failures: int = 5
    # IPC liveness heartbeat: writes /tmp/sibyl-dx/heartbeat.json
    # sibyl_last_seen on this cadence. 0 = disable. Defaults to 30s
    # because dx engine writes dx_last_seen ~every second; 30s gives 8x
    # cushion vs the 240s alert threshold.
    ipc_heartbeat_interval_seconds: float = 30.0
    # Process-liveness heartbeat (HeartbeatMonitor): writes a file whose
    # mtime an external watcher (sibyl-heartbeat-watcher.timer) checks to
    # detect a hung trader. Empty string disables. Each paper trader
    # should set a unique path so the watcher can attribute staleness to
    # a specific service. Example: "/tmp/sibyl-heartbeat-nhl".
    heartbeat_path: str = ""
    heartbeat_alert_path: str = "data/alerts.jsonl"
    # Tournament harness (configs/tournament.toml → tournament_runner.py →
    # /var/lib/sibyl/tournament/<variant>.toml [tournament] block). When
    # ``tournament_variant`` is non-empty the trader publishes one
    # TradeRecommendation per executed signal so the leaderboard +
    # autopilot canary can attribute fills to this variant. Empty means
    # the trader is NOT running under the harness (regular per-domain
    # paper trader, autopilot, etc.) — the publisher path is a no-op.
    # ``tournament_model_id`` is required for the §2 validator-outcome
    # bridge so binary-domain tournament scorers can scope rows.
    tournament_variant: str = ""
    tournament_model_id: str = ""
    # ADR-021 PR-3b: the registry's @production model_id for this book's domain.
    # Used as the alpha_event_ledger model_id source when there is NO tournament id
    # and the signal carries none — sports paper books (mlb/nhl) follow the registry
    # via model_dir="@production" and have no [tournament] block, so without this
    # _record_alpha_prediction would drop every row at `if not model_id`. Tracks
    # sports_promotion auto-promotion (a hardcoded TOML id would go stale). Unlike
    # tournament_model_id it is scoreboard-scoped and does NOT arm the
    # validator-outcome/flywheel bridge.
    production_model_id: str = ""
    # Consecutive critical reconciliation rounds before escalating to a kill
    # switch. Mirrors TraderConfig.reconciliation_escalation_threshold so the
    # [trader] TOML knob actually reaches the running trader (previously absent
    # here, so the escalation read getattr(..., 3) and the deployed value was
    # dead config). With paper balance reconciliation now skipped this is mostly
    # a live-mode / defense-in-depth control.
    reconciliation_escalation_threshold: int = 3
    # Mid-band trade filter — mirrors TraderConfig.market_band_filter (the
    # [trader.market_band_filter] TOML block) so the knob reaches the running
    # trader (reconciliation_escalation_threshold precedent: a TOML knob with no
    # LiveTraderConfig field is dead config). For signals in the configured
    # domains, TRADING is rejected (measurement/recording never is) when
    # band = |price_cents/100 - 0.5| falls outside [band_min, band_max].
    # Default band [0.15, 0.35] provenance — S1 skill map, live gmk, n=384
    # side-reconstructed settled v16b contracts: v16b skill vs Kalshi mid =
    # +0.017 overall; +0.105 with 80.6% hit in the MID band |market_prob - 0.5|
    # ∈ [0.15, 0.35] (n=103); ~zero near-money (<0.15); NEGATIVE (-0.065)
    # far-OTM (>0.35). Disabled by default (overlays-off repo convention);
    # the crypto paper book enables it in its TOML.
    market_band_filter_enabled: bool = False
    market_band_filter_domains: list[str] = field(default_factory=lambda: ["crypto"])
    market_band_filter_band_min: float = 0.15
    market_band_filter_band_max: float = 0.35
    # Quote-quality gate — mirrors TraderConfig.quote_quality (the
    # [trader.quote_quality] TOML block; same dead-knob rationale as the band
    # filter above). When require_real is True, a signal in the configured
    # domains is SKIPPED at signal-processing time (never risk-checked, never
    # ordered) unless the paper client reports a REAL quote for its contract:
    # provenance kalshi_live AND age <= max_age_s AND spread <= max_spread.
    # Measurement is untouched: the ADR-021 pre-gate ledger record fires
    # BEFORE this gate, so skipped contracts are still scored. Entry-only:
    # exits/stop-losses always pass (same trap-loser rationale as the band
    # filter). Defaults OFF; the crypto paper book enables it in its TOML.
    quote_quality_require_real: bool = False
    quote_quality_domains: list[str] = field(default_factory=lambda: ["crypto"])
    quote_quality_max_age_s: float = 240.0
    quote_quality_max_spread_cents: int = 20
    # In-process shadow forecaster (Phase 1, ADR-023) — mirrors
    # TraderConfig.shadow_predictor (the [trader.shadow_predictor] TOML block;
    # same dead-knob rationale as the band filter / quote-quality fields
    # above). ``cli/factory.py`` reads these BACK off the built
    # LiveTraderConfig (not the raw TOML dataclass) to decide whether to
    # construct a ShadowForecaster and attach it via
    # ``LiveTrader.set_shadow_forecaster()`` — so a TOML knob with no
    # LiveTraderConfig twin never becomes dead config. The actual runtime
    # gate for the poll-cycle reload + the strategy seam is a plain
    # None-check on the attached forecaster (Global Constraints: "Forecaster
    # absent -> zero behavior change"), not a re-read of these fields.
    shadow_predictor_enabled: bool = False
    shadow_predictor_domains: list[str] = field(default_factory=lambda: ["crypto"])


class LiveTrader:
    """Main trading orchestration loop.

    Wires strategy → risk → execution → monitoring into a single
    async service. Call start() to activate, run() to begin polling,
    and stop() for graceful shutdown.
    """

    # ADR-002: venues deprecated for production (live-mode) order routing.
    # Retail options and prediction-market trading cannot beat microstructure
    # costs (50-300bp round-trip). These clients remain available in
    # mode='paper' as research substrate / risk-library callers.
    _PRODUCTION_FORBIDDEN_VENUES: frozenset[str] = frozenset({"kalshi", "polymarket", "deribit"})

    def __init__(
        self,
        config: LiveTraderConfig,
        client: MarketClient | None = None,
        strategy: TradingStrategy = None,  # type: ignore[assignment]
        risk_manager: RiskManager = None,  # type: ignore[assignment]
        executor: TradeExecutor = None,  # type: ignore[assignment]
        pnl_tracker: PnLTracker = None,  # type: ignore[assignment]
        drawdown_monitor: DrawdownMonitor | None = None,
        trade_logger: TradeLogger | None = None,
        alert_manager: AlertManager | None = None,
        reconciler: Reconciler | None = None,
        price_feed: Any | None = None,
        price_history: PriceHistoryTracker | None = None,
        signal_registry: dict[str, dict] | None = None,
        settlement_bus: SettlementBus | None = None,
        vpin_estimator: VPINEstimator | None = None,
        clients: dict[str, MarketClient] | None = None,
        primary_venue: str | None = None,
    ):
        self._config = config

        # Phase 1 (ADR-003): support multi-venue futures alongside legacy
        # single-client callers. Either `client=` (legacy, single venue) OR
        # `clients=` (new, multi-venue) must be provided. Internally normalize
        # to a dict so multi-venue iteration is uniform; preserve self._client
        # as the primary so every existing call site still works untouched.
        if client is None and not clients:
            raise ValueError(
                "LiveTrader requires either client=<MarketClient> (legacy) or "
                "clients={venue: client, ...} (multi-venue, Phase 1+)"
            )
        # Required dependencies (defaulted to None only so `client` could
        # land in the optional position; missing them is still a fatal error).
        for arg_name, arg_val in (
            ("strategy", strategy),
            ("risk_manager", risk_manager),
            ("executor", executor),
            ("pnl_tracker", pnl_tracker),
        ):
            if arg_val is None:
                raise TypeError(f"LiveTrader.__init__ missing required argument: {arg_name}")
        if clients:
            if primary_venue is None:
                # Default to the first key in insertion order
                primary_venue = next(iter(clients))
            if primary_venue not in clients:
                raise ValueError(
                    f"primary_venue {primary_venue!r} not found in clients keys {list(clients)}"
                )
            self._clients: dict[str, MarketClient] = dict(clients)
            self._primary_venue: str = primary_venue
        else:
            # Legacy single-client path — derive venue name from the class
            # so the dict view exists even without explicit naming.
            assert client is not None  # narrowed by the check above
            venue_name = primary_venue or client.__class__.__name__.lower().replace("client", "")
            self._clients = {venue_name: client}
            self._primary_venue = venue_name
        self._client = self._clients[self._primary_venue]
        # ADR-002: enforce production-mode venue policy before any other state
        # is set, so a forbidden client never reaches the event loop.
        if self._config.mode == "live":
            self._enforce_production_venue_policy()
        self._strategy = strategy
        self._risk_manager = risk_manager
        self._executor = executor
        self._pnl_tracker = pnl_tracker
        self._drawdown_monitor = drawdown_monitor
        self._trade_logger = trade_logger
        self._alert_manager = alert_manager
        self._reconciler = reconciler
        # Cross-client mirror (positions-ledger rule): paper clients fill
        # resting (non-IOC) orders asynchronously inside update_quote/set_price
        # sweeps; without this listener those fills mutate the client book but
        # never reach PnLTracker (the 2026-07-11 crypto phantom-flip incident).
        # hasattr-gated so real exchange clients (which report fills via their
        # own order lifecycle) are untouched.
        for _venue_client in self._clients.values():
            if hasattr(_venue_client, "set_fill_listener"):
                _venue_client.set_fill_listener(self._on_sweep_fill)

        # TRADE approval gate (ADR-005 §"PROMOTE auto-execution
        # asymmetry" sibling). Constructed unconditionally so paper
        # traders can opt into "observe" mode without LiveTrader
        # rewiring — the gate's own SIBYL_TRADE_APPROVAL_MODE env knob
        # picks between off/observe/live. Default `off` is a fast no-op
        # for paper trades.
        self._approval_gate: Any = None
        try:
            from sibyl.execution.trade_approval import (
                ApprovalDenied,
                TradeApprovalGate,
                _env_mode,
            )

            mode = _env_mode("live" if self._config.mode == "live" else "off")
            if mode != "off":
                session_id = f"{self._config.mode}:{self._primary_venue}:{int(time.time())}"
                self._approval_gate = TradeApprovalGate(session_id=session_id, mode=mode)
                self._approval_denied_cls = ApprovalDenied
                logger.info(
                    "trade-approval gate active: mode=%s threshold=$%.2f session=%s",
                    self._approval_gate.mode,
                    self._approval_gate.threshold_usd,
                    session_id,
                )
        except Exception as exc:  # noqa: BLE001
            if self._config.mode == "live":
                # Fail-closed: a live trader without its approval gate is a
                # safety hole (D3). Raise so __init__ never completes and the
                # event loop never starts. For paper/observe/off modes the gate
                # is best-effort — a substrate outage must not kill a paper run.
                raise RuntimeError(
                    "trade-approval gate failed to initialise in live mode — "
                    f"refusing to start without safety gate: {exc}"
                ) from exc
            logger.warning(
                "trade-approval gate disabled (init failed: %s); "
                "proceeding because mode=%s is not live",
                exc,
                self._config.mode,
            )
            self._approval_gate = None
        self._price_feed = price_feed
        self._price_history = price_history
        self._on_cycle: Any = None  # Optional callback(trader) after each cycle
        self._contract_refresher: Any = None  # Optional () -> list[str] callback

        # Hot-reload: SibylConfig + config file path (set by factory)
        self._sibyl_config: SibylConfig | None = None  # For hot-reload
        self._config_path: str | None = None  # Path to TOML config file
        # Optional (set[str]) -> settlements callback for settling expired contracts.
        # Returns (contract_id, favorable) pairs, or (contract_id, favorable,
        # realized_value) for weather (the 3rd = the observed scalar for CRPS scoring).
        self._contract_settler: Any = None
        # ADR-021 #52-weather: contracts whose pre-gate forecast has already been
        # recorded this process, so a re-scan every poll cycle does not flood the ledger
        # (record-once per contract; the natural decision-time is the first sighting).
        # In-memory only — a restart re-records once per contract, harmless (the scorer
        # dedups to the earliest predicted_at).
        self._forecast_seen: set[str] = set()
        # ADR-031 §1.0 venue-determination capture bookkeeping, in-memory only.
        # `_determination_terminal` holds tickers the venue has already answered
        # with a non-empty `result` — a settled market's verdict does not change,
        # so re-asking is pure cost. `_determination_last_attempt` throttles the
        # rest (monotonic seconds). A restart re-captures once per open contract,
        # which appends a second row: append-only by design, and two captures that
        # DISAGREE are evidence the agreement check reports rather than hides.
        self._determination_terminal: set[str] = set()
        self._determination_last_attempt: dict[str, float] = {}
        # The CONFIGURED arm (`_CONFIGURED_CAPTURE_DOMAINS`). Every contract id configured
        # at any point in this process, per domain, in first-seen order: the past-date
        # filter drops a contract from `contract_ids` the day after its resolution date,
        # which is when the venue's verdict exists. Maps each id to the domain it resolved
        # to, once (`_resolve_ledger_domain`). A configured-only ticker the venue answers
        # 404 `_FORECAST_DEAD_LETTER_MISSES` consecutive times is dead-lettered from this
        # arm for the process lifetime; a restart retries it.
        self._determination_configured: dict[str, str] = {}
        self._determination_configured_404s: dict[str, int] = {}
        self._determination_configured_dead: set[str] = set()
        # The configured arm's DURABLE clock (verify F2, 2026-10-18): a configured id is
        # "seen" once the store's finalized timing for it has been read in this process
        # (``finalized_capture_timing``); a hit seeds the terminal set and, if this
        # process has no attempt of its own, the last attempt from the stored last
        # capture, so a restart resumes the #2396 weekly clock rather than re-asking
        # every finalized ticker at once. An unread timing holds the unseen ids out.
        self._determination_configured_seen: set[str] = set()
        # Domains whose last capture pass that fetched was SICK (verify budget S7): a fetch
        # it consumed failed transiently (``_is_transient_fetch_failure``: a timeout, a
        # network error, a 429, a 5xx), or the pass raised. Domains whose last such pass
        # was CUT instead: the wall-clock budget stopped it while every consumed fetch was
        # answered (a slow venue, cap2 verify finding 2). And when the configured arm last
        # had a ticker in a pass's batch. After a sick pass the arm sits out until a pass
        # completes clean, or until one recapture interval has passed since the arm last
        # ran: a hung venue then blocks the sweep about once an hour (the ledger arms'
        # cadence), not every sweep while the configured remainder drains two tickers at
        # a time. After a cut pass the arm sits out only while ledger work is due, so a
        # slow venue's remainder runs on the next idle sweep. The ledger arms are never
        # held.
        self._determination_configured_troubled: set[str] = set()
        self._determination_configured_cut: set[str] = set()
        self._determination_configured_in_at: dict[str, float] = {}
        # One log line the first time the kill switch suppresses a capture. A
        # silent producer and a working one look identical in the journal, and an
        # env var set in a unit override is an ordinary operator mistake.
        self._determination_disabled_logged = False
        # ADR-023 P1b: crypto scalar-bracket events scored THIS cycle. The
        # end-of-cycle single-writer pass (_record_crypto_full_ladders) records
        # each event's FULL ladder from the model's warm partition at ONE snapshot
        # so the recorded partition telescopes to Σp≈1. Reset at the top of every
        # _poll_cycle; populated as crypto contracts are scored in the loop.
        self._crypto_events_scored: set[str] = set()
        # Contracts settled in this process (audit 2026-06-09 F#18:
        # settle→re-signal→re-fill churn). _settle_expired prunes settled ids
        # from config.contract_ids, but a contract refresher can legally
        # re-discover a market Kalshi still lists as open after our paper
        # settlement; the pre-scan universe filter consults this set so a
        # settled market can never be re-signaled.
        self._settled_contract_ids: set[str] = set()
        # ADR-021 #44: optional injected crypto-bracket resolver (contract_ids ->
        # {cid: "yes"|"no"|None}). None → the read-only public Kalshi fetcher. Injected
        # in tests so the measurement sweep never hits the network.
        self._kalshi_bracket_resolver: Callable[[list[str]], dict[str, str | None]] | None = None
        # futures contracts we've already warned about lacking a settle mark — keeps the
        # "no mark, position left open" warning to once per contract instead of once per
        # poll cycle (a stranded futures position is otherwise caught by the dormancy /
        # reconciliation monitors). Cleared when the position finally closes.
        self._futures_settle_unmarked: set[str] = set()
        # Futures contracts already logged as refused while unpriced (#2479 F0b).
        self._futures_unpriced_logged: set[str] = set()
        # Forecast-sweep skip accounting (ledger re-key, 2026-07-01): the starvation
        # bugs this observability replaces were invisible because every early return
        # was silent. First skip per reason logs at INFO, repeats at DEBUG.
        self._signal_settle_skips: dict[str, int] = {}
        # Observe-only client↔tracker divergence tripwire (#1268 item 3). The
        # current divergence "fingerprint" (set of contract+reason), a streak of
        # consecutive cycles it has held, and whether we've warned for it. A
        # divergence must PERSIST >= _DIVERGENCE_WARN_STREAK cycles before a
        # WARNING fires (a one-cycle fill-in-flight gap is transient noise, not
        # the #1267 persistent-discard signal); a warned divergence then repeats
        # at DEBUG, not WARNING. The `warned` flag is set only AFTER a successful
        # log, so a transient logger failure can never permanently mute a real
        # persistent divergence.
        self._position_divergence_key: frozenset[tuple[str, str]] = frozenset()
        self._position_divergence_streak: int = 0
        self._position_divergence_warned: bool = False
        # Forecast-sweep dead-letter (2026-07-02 head-of-line fix): per-domain
        # consecutive settler-miss counts and the per-domain dead-letter sets built
        # from them (see _FORECAST_DEAD_LETTER_MISSES). In-process only — a restart
        # clears both, so a transient ground-truth gap never orphans a contract
        # across deploys. _forecast_dead_letter_total counts entries for ops.
        self._forecast_settle_misses: dict[str, dict[str, int]] = {}
        self._forecast_dead_letter: dict[str, set[str]] = {}
        # Record-only contracts the venue settled at a last fair price (#2393), per domain:
        # EXCLUDED under SETTLE_REASON_FRACTIONAL, never settled (a 99c is not a yes/no
        # label) and never dead-lettered (nothing about them is unresolved). In-process
        # like the dead-letter; a restart re-learns each one from its capture.
        self._forecast_fractional: dict[str, set[str]] = {}
        self._forecast_dead_letter_total = 0
        # Pending (not-yet-resolvable) visibility, PR #2162: the per-domain set of
        # forecast contract ids the settler reported as PENDING on the last sweep
        # (INFO when it grows, never a miss), and the held-position ids currently
        # awaiting their truth in `_settle_expired` (INFO on entry, cleared on
        # resolve). The traded path has no dead-letter and retried silently forever;
        # a position waiting on data is now visible in the log.
        self._forecast_settle_pending: dict[str, set[str]] = {}
        self._position_settle_pending: set[str] = set()
        # Full-window-zero accounting (2026-07-02): a sweep that fetched a FULL
        # ledger window yet settled nothing was previously indistinguishable from
        # nothing-due. Counted per domain; INFO on first occurrence, DEBUG after
        # (rate-limited — a stuck backlog would otherwise log every cycle).
        self._forecast_full_window_zero: dict[str, int] = {}
        # contract_id -> ISO event date parsed from the domain registry
        # (None = unparseable; kept fail-open). The date encoded in a ticker
        # never changes, so entries are cached for the process lifetime.
        self._event_date_cache: dict[str, str | None] = {}
        # Optional DomainRegistry used as a domain fallback when settling
        # contracts whose original signal isn't in _signal_registry (orphaned
        # positions from before the signal-tracking wiring). Set by factory
        # post-construction; without it the SettlementEvent.domain falls back
        # to "" and downstream AnomalyToTicketSubscriber can't classify the
        # event by domain.
        self._domain_registry: Any = None  # DomainRegistry
        self._strategy_selector: Any = None  # ContextualStrategySelector
        self._drawdown_predictor: DrawdownPredictor | None = None
        self._ppo_tuner: PPOStrategyTuner | None = None

        self._settlement_bus = settlement_bus
        self._vpin_estimator = vpin_estimator

        # SSL substrate: ValidatorOutcomeRecorder subscribes to the bus and
        # joins ClaudeSignalValidator decisions to settlements, writing
        # data/validator_outcomes.jsonl. Best-effort wiring — if the
        # ledger module is missing or import fails, we silently skip so
        # trader startup never depends on the SSL plumbing.
        if self._settlement_bus is not None:
            try:
                from sibyl.trading.validator_outcome_ledger import (
                    ValidatorOutcomeRecorder,
                )

                self._settlement_bus.subscribe(ValidatorOutcomeRecorder())
            except Exception as exc:  # noqa: BLE001 — never block trader startup
                logger.debug("ValidatorOutcomeRecorder wiring skipped: %s", exc)

        # DXBridge IPC (OCaml derivatives engine)
        self._dx_bridge: DXBridge | None = None
        self._dx_signal_instruments: list[str] = []
        self._dx_position_stale_s: float = 300.0

        # Execution alpha modules (all opt-in, set via factory)
        self._execution_alpha = ExecutionAlphaContext()

        # Heartbeat monitor (optional, set by factory or caller)
        self._heartbeat: Any = None

        # Audit trail (optional, set by factory or caller)
        self._audit: Any = None

        # Per-(contract_id, layer) rejection cooldown — audit TODO #30.
        # When the risk manager rejects a signal on a state-bound layer
        # (correlation, position_limits, etc.) the strategy keeps emitting
        # the same signal every cycle and gets the same rejection. The
        # 2026-05-13 audit found 1,250 risk_breach events over 3 days were
        # the same economics signal being re-rejected on the correlation
        # layer (~1 per 4 minutes). Cache the (contract_id, layer) tuple
        # for ``_signal_rejection_cooldown_s`` and short-circuit re-emit
        # before reaching ``check_signal``. Cleared automatically when
        # the entry expires; never persisted across restarts (in-memory
        # only — a fresh trader gets a fresh look at every signal).
        self._signal_rejection_cache: dict[tuple[str, str], float] = {}
        self._signal_rejection_cooldown_s: float = 300.0
        self._signals_skipped_cooldown: int = 0

        # Signal registry: maps contract_id → prediction data for settlement pairing
        self._signal_registry: dict[str, dict] = signal_registry or {}
        # ADR-021 P1-1 alpha event ledger (NFL-only in PR-1). Lazily constructed
        # on the first NFL prediction; fail-soft so a ledger / DB outage never
        # blocks the trade path. ``_alpha_model_cache`` memoizes the registry
        # lookup of (version, model_dir) per model_id (the hot path mustn't hit
        # the registry every signal).
        self._alpha_ledger: Any = None  # AlphaEventLedger
        self._alpha_model_cache: dict[str, tuple[int | None, str | None]] = {}
        # Phase-1 shadow forecaster sidecar (ADR-023 Option B). None unless
        # ``cli/factory.py`` attaches one via ``set_shadow_forecaster()`` (gated
        # on [trader.shadow_predictor] being enabled for a domain this book
        # routes) — the None-check IS the enable/disable switch everywhere this
        # is read (Global Constraints: "Forecaster absent -> zero behavior
        # change").
        self._shadow_forecaster: Any = None  # ShadowForecaster
        # When True, the next loop iteration in _poll_cycle will re-fetch
        # positions from the exchange. Set in the fill callback (so refreshes
        # happen only after actual broker state changes), not on signal
        # approval (which doesn't guarantee a fill landed). Eliminates the
        # N+1 get_positions per cycle that the May 2 audit flagged. Replaces
        # the older _cycle_signal_contracts gate (audit C14) which fired on
        # every signal-approval, including approvals that never reached fill.
        self._positions_dirty: bool = False

        # State
        self._running = False
        # Set by _handle_sigterm()/stop() to break the poll loop's interruptible
        # sleep immediately, so graceful shutdown completes within systemd's
        # TimeoutStopSec instead of parking for a full poll_interval (equities =
        # 86400s) and being SIGKILLed. Constructed loop-free (asyncio.Event no
        # longer binds a loop at creation on py3.10+).
        self._stop_event: asyncio.Event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._consecutive_empty_cycles = 0
        self._transient_errors = 0  # H11: track transient error count
        self._price_feed_failures = 0  # H12: track consecutive price feed failures

        # systemd notify support (optional — graceful degradation).
        # Try sdnotify first (pure-Python, ships in core deps) → fall back to
        # systemd.daemon (C extension, only present when libsystemd-dev was
        # available at venv build time). On gmk's deploy image neither was
        # guaranteed before this commit, so Type=notify units silently never
        # sent READY=1 and systemd timed them out after 90s.
        self._sd_notify: Any = None
        try:
            import sdnotify

            self._sd_notify = sdnotify.SystemdNotifier().notify
        except ImportError:
            try:
                from systemd.daemon import notify  # type: ignore[import-not-found]

                self._sd_notify = notify
            except ImportError:
                pass

        # Watchdog cycle-progress timestamps (monotonic). The dedicated
        # _watchdog_heartbeat_loop reads these to decide whether to feed the
        # systemd watchdog: it pings while idle/healthy but withholds the ping
        # once a single poll cycle has been running longer than
        # _WATCHDOG_MAX_CYCLE_SECONDS, so a wedged cycle is still restarted.
        self._cycle_start_monotonic: float | None = None
        self._cycle_end_monotonic: float = 0.0

        # Fill dedup: prevent double-counting if callback fires twice for same order
        self._processed_fill_ids: set[str] = set()
        self._max_fill_id_cache = 10_000  # Prevent unbounded growth

        # Reconciliation escalation counter
        self._consecutive_recon_critical = 0
        # Consecutive CLEAN reconciliation rounds — used to auto-clear a
        # self-healed reconciliation_escalation kill-switch latch (the latch
        # otherwise persists indefinitely after the condition resolves).
        self._consecutive_recon_clean = 0

        # M10: Checkpoint save failure escalation counter
        self._consecutive_checkpoint_failures = 0
        self._max_checkpoint_failures = 5  # Escalate to ERROR after N failures

        # Supervisor integration: reload flag set by SIGUSR1
        self._reload_requested = False

        # Stats
        self._cycles = 0
        self._signals_generated = 0
        self._signals_approved = 0
        self._signals_blocked = 0
        # Mid-band trade filter rejections (subset of _signals_blocked) — signals
        # recorded to the ledger but never traded because |price/100 - 0.5| fell
        # outside the configured [band_min, band_max] skill band.
        self._signals_blocked_band = 0
        # Quote-quality gate rejections (subset of _signals_blocked) — signals
        # recorded to the ledger but never traded because their contract's
        # paper quote wasn't a fresh, tight kalshi_live quote.
        self._signals_blocked_quote = 0
        # Max quote age (seconds) observed on signals THIS cycle — surfaced in
        # cycle_summary so a stalling quote sweep is visible in the journal.
        self._cycle_max_quote_age_s: float | None = None
        # #2373: a trip no longer stops the loop, so Layer 1 refuses every signal every
        # cycle. The first kill-switch refusal of a trip is reported in full; the rest
        # are counted. The key is the trip event's triggered_at (None for a trip
        # restored from a checkpoint, which carries no event); _NO_TRIP_REPORTED until
        # the first.
        self._kill_switch_breach_reported: datetime | None | _NoTripReported = _NO_TRIP_REPORTED
        self._kill_switch_breaches_counted = 0
        self._cycle_kill_switch_breaches_counted = 0
        self._foreign_contracts_blocked = 0  # ADR-013 cross-domain guard
        self._api_errors = 0
        # Producer-side game-start guard (MLB lookahead-contamination PR-C,
        # 2026-07-13): a sports prediction made AT/AFTER first pitch is not a
        # forecast and must never reach the alpha ledger (the 07-11/12 MLB burst).
        # Per-contract resolved game start is cached so the every-cycle re-skip of an
        # already-started contract doesn't re-resolve (or re-hit the DB, for NFL).
        # NOT_A_GAME is a cached value like any other: it is a terminal CLASSIFICATION
        # ("this contract has no kickoff by construction"), not an unresolved lookup.
        self._game_start_cache: dict[tuple[str, str], datetime | _NotAGame | None] = {}
        self._record_skipped_game_started: dict[str, int] = {}  # domain -> count
        self._record_skipped_no_game_start: dict[str, int] = {}  # domain -> count
        self._skipped_contracts_logged: set[str] = set()  # per-contract log dedup
        self._nfl_db_missing_warned = False  # one-shot: NFL kickoff DB not wired
        self._nhl_db_missing_warned = False  # one-shot: NHL game-start DB not wired

    # Shadow-ladder failure accounting for the rate-limited log in
    # `_record_crypto_full_ladders`. CLASS attributes, not `__init__` state, and that
    # is load-bearing: they are read inside an `except` block whose entire job is to
    # be fail-soft, so an `AttributeError` there would convert a caught error into an
    # escaping one. Any instance built without `__init__` — `__new__` in tests, a
    # future `__reduce__`, an unpickle — would do exactly that. Proved by the test
    # that already asserts this handler never propagates: it went red on the first
    # attempt, and the escaping exception was the LOGGING, not the failure it was
    # meant to report. Monotonic clock, so a wall-clock step cannot wedge the gate.
    #: contract_id -> the (corrected_temp, sigma) whose observation was last
    #: WRITTEN for it. A CLASS attribute for the reason directly above — the
    #: recorder reads it inside a fail-soft handler, so an AttributeError on an
    #: instance built without ``__init__`` would turn a caught failure into an
    #: escaping one. ``None`` rather than ``{}`` so no mutable state is ever
    #: shared through the class; the first use installs an instance dict.
    _weather_observed: dict[str, tuple[float, float]] | None = None
    #: (city, date, metric) -> (forecast identity, snapshot_key, predicted_at) of
    #: the event's ladder snapshot that last LANDED (at least one leg written).
    #: A gap-fill for the same forecast reuses the pair so the ladder stays ONE
    #: snapshot; a moved forecast mints a new one. Class attribute for the same
    #: fail-soft reason as ``_weather_observed`` directly above.
    _weather_snapshots: dict[_WxEventKey, tuple[tuple[float, float], str, datetime]] | None = None
    _shadow_ladder_failures = 0
    _shadow_fail_logged_at = 0
    #: Verdict of the boot-time shadow contract check.
    #:   None            — not checked: no shadow attached, or detached again
    #:   ""              — parameters actually walked, and all of them are callable
    #:   "unverified: …" — could not check (test double, unintrospectable callable)
    #:   anything else   — the reason(s) it will not record, "; "-joined
    #: The "unverified" state exists because "" is a CLAIM, and a skip has no
    #: grounds to make it.
    #:
    #: HONEST STATUS: this is RECORDED, not yet consumed. `get_stats()` surfaces it,
    #: but `LiveTrader.get_stats()` currently has no callers — so today the operative
    #: signal is still the ERROR log below, and this field is the in-process record a
    #: future consumer will read. The panel's advice was "keep no-raise AND add a
    #: flag/probe, don't rely on the log alone"; this is the flag, and the probe is
    #: tracked separately. Said plainly because an earlier draft of this comment
    #: claimed "a probe or an operator sees a dead shadow leg", which was aspirational
    #: — and a comment asserting a consumer that does not exist is precisely the trap
    #: that produced `quote_observed_at` (stamped into metadata never persisted) and
    #: `volume_basis` (a column nothing read).
    _shadow_contract_error: str | None = None
    _shadow_fail_last_log_s = -_SHADOW_FAIL_LOG_INTERVAL_S
    #: RSI S3: the weather θ serving sidecar (``domains/weather/theta_serving.py``), or
    #: None. A CLASS default so an instance built without __init__ has none.
    _theta_server: Any = None
    #: model_id -> the poll cycle its registry identity lookup last FAILED in (retried the
    #: next cycle, never cached for the process). None until the first miss.
    _alpha_model_misses: dict[str, int | None] | None = None

    def set_theta_server(self, server: Any) -> bool:
        """Attach the weather θ serving sidecar (RSI S3); True only when the strategy
        applies it. Called by ``cli/factory.py`` once, at construction, for a book whose
        ``[domains.weather]`` opts in (``serve_registry_theta = true``); the factory
        refuses a book whose strategy cannot apply it. The sidecar reads quotes through
        the baseline recorder's own reader (:meth:`_weather_observed_quote`)."""
        hook = getattr(self._strategy, "set_theta_server", None)
        accepted = bool(hook(server)) if callable(hook) else False
        if not accepted:
            return False
        self._theta_server = server
        if server is not None:
            server.bind_quote(self._weather_observed_quote)
        return True

    async def _theta_fed(self, contracts: list[str]) -> set[str]:
        """The legs this cycle's loop will hand the strategy, by the loop's own rule: its
        market data and order book read without error and a positive last price (H13).
        The θ pass predicts no other leg (RSI S3), so the incumbent's cell memo, and with
        it the weather_baseline cohort, is what it would be with no θ served."""
        fed: set[str] = set()
        for cid in contracts:
            try:
                md = await self._client.get_market_data(cid)
                await self._client.get_orderbook(cid)
            except Exception:  # noqa: BLE001 — the loop would skip this leg too
                continue
            last = getattr(md, "last_price_cents", None)
            if last is not None and last > 0:
                fed.add(cid)
        return fed

    async def _cancel_held_entries(self, contract_id: str | None = None) -> None:
        """Cancel every resting θ entry the serving state no longer allows (all contracts,
        or one), never requoting it (RSI S3). Only a positively identified θ entry is
        cancelled (``ThetaServer.must_cancel``): exits, and orders of unknown nature (one
        restored from a checkpoint), stand. Fail-soft: a cancel that fails is retried at
        the next check, and nothing here raises into the cycle."""
        if self._theta_server is None:
            return
        cancel = getattr(self._executor, "cancel_refused", None)
        if cancel is None:
            return
        try:
            await cancel(self._theta_server.must_cancel, contract_id=contract_id)
        except Exception:
            logger.warning("weather θ serving: resting-order cancel failed", exc_info=True)

    def _sweep_gate(self) -> dict[str, Any]:
        """The maker sweep's serving gate (RSI S3, B1): with a θ serving sidecar, a resting
        or requoted ENTRY must clear the same serving state a new entry does. Empty (the
        sweep's own behaviour, unchanged) without one."""
        if self._theta_server is None:
            return {}
        gate: dict[str, Any] = self._theta_server.sweep_gate()
        return gate

    def _entry_attribution(self, signal: Any) -> dict[str, Any] | None:
        """The registry entry of the position an EXIT closes, whose attribution the exit
        must keep (RSI S3, S2), or None. Only on a θ-serving book: there one contract can
        carry decision rows of two models (``<contract>`` and ``<contract>@<θ>``), so an
        exit priced by one model must not hand the settlement of a position the OTHER
        opened to its own row. Without the sidecar the registry is written as before."""
        if self._theta_server is None or not is_exit_signal(signal):
            return None
        return self._signal_registry.get(signal.contract_id)

    def _keep_entry_attribution(self, contract_id: str, prior: dict[str, Any] | None) -> None:
        """Re-stamp the entry's model attribution onto the registry entry an approved exit
        just wrote: the position's settlement P&L stays with the model that OPENED it."""
        if prior is None:
            return
        reg = self._signal_registry.get(contract_id)
        if reg is None:
            return
        prior_meta = prior.get("metadata") or {}
        meta = dict(reg.get("metadata") or {})
        for key in _POSITION_IDENTITY_KEYS:
            if key in prior_meta:
                meta[key] = prior_meta[key]
            else:
                meta.pop(key, None)
        reg["metadata"] = meta
        if prior.get("model_id"):
            reg["model_id"] = prior["model_id"]
        else:
            reg.pop("model_id", None)

    def set_shadow_forecaster(self, forecaster: Any) -> None:
        """Attach the Phase-1 ``ShadowForecaster`` sidecar (ADR-023 Option B).

        Called by ``cli/factory.py`` once, at construction time, already gated
        on ``[trader.shadow_predictor]`` being enabled for a domain this book
        routes — this method itself does no config gating, it just stores the
        reference and propagates it to the active strategy (hasattr-gated,
        mirroring the settle-contract cross-client pattern: not every strategy
        exposes ``set_shadow_forecaster``, and that's fine — a strategy that
        doesn't is simply never observed).

        ``forecaster`` may be ``None`` (explicit detach); the poll-cycle reload
        call and the strategy seam both treat ``None`` as "disabled", never as
        an error.
        """
        self._shadow_forecaster = forecaster
        if forecaster is not None:
            self._assert_shadow_ladder_contract(forecaster)
        else:
            # Detach must CLEAR the verdict. Without this, a book that attached a
            # healthy shadow and later detached keeps reporting "" (contract OK)
            # with no shadow attached at all — the field would assert health for a
            # leg that does not exist, which is the same misleading-operator-signal
            # this whole check exists to prevent.
            self._shadow_contract_error = None
        if hasattr(self._strategy, "set_shadow_forecaster"):
            try:
                self._strategy.set_shadow_forecaster(forecaster)
            except Exception:
                logger.warning("Failed to propagate shadow forecaster to strategy", exc_info=True)
        elif forecaster is not None:
            # LOUD, not silent: a wrapper strategy without the hook means the
            # seam never fires and zero shadow rows accrue while everything
            # else looks wired (the exact failure the 2026-07-04 gmk live
            # verify caught — signal_ensemble lacked the forward).
            logger.warning(
                "shadow forecaster attached but strategy %r does not accept it — "
                "the shadow seam will NOT fire on this book",
                getattr(self._strategy, "name", type(self._strategy).__name__),
            )

    # ------------------------------------------------------------------
    # ADR-002: production venue policy
    # ------------------------------------------------------------------

    def _enforce_production_venue_policy(self) -> None:
        """Refuse to run live with a venue forbidden by ADR-002.

        Called from __init__ when mode='live'. No-op in paper mode —
        research substrate is explicitly allowed to exercise these
        clients against paper/sandbox endpoints.

        Policy check walks the full MRO of every registered client so a
        wrapper like ``ExchangeProxy(KalshiClient)`` is still caught.
        Checking only the concrete class name would let any wrapper
        silently bypass the policy. Multi-venue traders (Phase 1 of
        futures expansion, ADR-003) iterate all clients — a single
        forbidden client in the dict trips the policy.
        """
        for venue, cli in self._clients.items():
            for cls in type(cli).__mro__:
                lowered = cls.__name__.lower()
                for forbidden in self._PRODUCTION_FORBIDDEN_VENUES:
                    if forbidden in lowered:
                        raise RuntimeError(
                            f"ADR-002: {cli.__class__.__name__} "
                            f"(venue={venue}, matched via {cls.__name__}) "
                            f"cannot be used with mode='live'. Retail "
                            f"options / prediction-market trading is "
                            f"deprecated (see "
                            f"docs/adr/002-festina-operating-discipline.md). "
                            f"Use mode='paper' if you need this client "
                            f"for research."
                        )

    @property
    def live_venues(self) -> frozenset[str]:
        """Venue names this trader will route live orders to.

        Empty in paper mode (no live routing). In live mode, returns the
        set of all venue keys in the clients dict — the policy above
        guarantees none of them match ``_PRODUCTION_FORBIDDEN_VENUES``.
        """
        if self._config.mode != "live":
            return frozenset()
        return frozenset(self._clients.keys())

    # ------------------------------------------------------------------
    # Shadow paper-ledger producer (ADR-013 phase 2)
    # ------------------------------------------------------------------

    def _ledger_account(self) -> str:
        """Ledger ``account`` tag for this trader — 'live' or 'paper'.

        The shadow ledger keys on ``UNIQUE(domain, account, idempotency_key)``.
        Without distinguishing live from paper, a live and a paper book for the
        same domain would collide on identical (domain, idempotency_key) — so
        the account tag (ADR-013 A1) keeps the two books' events separate. The
        live producers are not paper-gated; the account tag is what makes them
        safe to run in both modes.
        """
        return "live" if getattr(self._config, "mode", "") == "live" else "paper"

    def _resolve_ledger_domain(self, contract_id: str) -> str:
        """Resolve the ledger ``domain`` for a contract.

        ``TraderConfig`` has no ``domain`` field, so the fill producer's old
        ``getattr(self._config, "domain", "")`` was always empty and EVERY
        book's fills were mis-tagged ``"unknown"`` — a single conflated bucket
        the soak (which folds per-domain) never reconciles (ADR-013 cutover
        bug). Resolve per-contract via the same registry → static-prefix chain
        ``_settle_expired`` uses, so single- and multi-domain traders both tag
        fills with the book's real domain. Fail-soft to ``"unknown"``.
        """
        domain = ""
        if self._domain_registry is not None:
            try:
                plugin = self._domain_registry.get_plugin(contract_id)
                if plugin is not None:
                    domain = plugin.name
            except Exception:
                logger.warning(
                    "ledger domain registry lookup raised for %s; trying static resolver",
                    contract_id,
                    exc_info=True,
                )
        if not domain:
            try:
                from sibyl.learning.ticker_domain_resolver import resolve_domain_from_ticker

                resolved = resolve_domain_from_ticker(contract_id)
                if resolved is not None:
                    domain = resolved
            except Exception:
                logger.debug(
                    "static ticker domain resolver raised for %s", contract_id, exc_info=True
                )
        return domain or "unknown"

    def _process_ledger_domain(self) -> str | None:
        """Process-level ledger domain for a single-domain book (ADR-013).

        Returns the explicit ``config.ledger_domain`` if set, else the
        ``checkpoint_path`` filename stem (same rule the soak/seed use:
        ``paper_<X>_state.json`` → ``<X>``). Returns None when neither is
        available OR the trader is genuinely multi-domain (>1 registered
        plugin) — those keep per-contract resolution so each fill is tagged by
        its own contract's domain. Mirrors the copy-book precedent
        (``copy_trader`` → ``copy``).
        """
        explicit = getattr(self._config, "ledger_domain", "")
        if explicit:
            return explicit
        # Multi-domain traders must resolve per-contract — a fixed process
        # domain would mis-tag the other domains' fills.
        registry = self._domain_registry
        if registry is not None:
            plugins = getattr(registry, "_plugins", None)
            if isinstance(plugins, dict) and len(plugins) > 1:
                return None
        # ONE implementation, in paper_ledger, because this rule was duplicated in
        # four places and all four were wrong identically — see its docstring for
        # the `paper_state.json` overlap that produced a domain literally named
        # "state.json" for 257 live crypto fills.
        from sibyl.learning.paper_ledger import domain_from_checkpoint_path

        return domain_from_checkpoint_path(getattr(self._config, "checkpoint_path", ""))

    def _ledger_domain_for(self, contract_id: str) -> str:
        """THE ledger identity for an event on ``contract_id`` — "whose money moved".

        ONE implementation, because the fill and settlement writers spelled this
        out separately and drifted: settlement was handed the PLUGIN domain by its
        caller while fill resolved the process-level one, so a single book wrote
        its two event types under two identities (see
        ``_shadow_ledger_settlement``). They also disagreed on the fallback — fill
        passed the resolved value straight through, settlement coerced with
        ``or "unknown"``. Stated precisely, because the imprecise version is the
        kind of comment that gets believed: that COERCION asymmetry was LATENT.
        ``_resolve_ledger_domain`` already ends ``return domain or "unknown"``, so
        the trailing coercion could never fire. It is emphatically NOT the reason
        the writers disagreed — they disagreed because they read the domain from
        two different SOURCES, which is the live bug above. (An earlier draft of
        this paragraph said the coercion meant "both writers produced identical
        values", which is flatly false: producing different values is the entire
        incident. Corrected on review — in a paragraph about precision, which is
        the joke.) It would have become a second, independent split the moment
        that distant guarantee changed. The
        ``or "unknown"`` below is therefore belt-and-braces at the point of USE
        rather than a dependency on a promise made three hundred lines away —
        keeping it costs nothing and removes the coupling.

        Two copies of a rule is the precondition; the copies being *nearly*
        identical is what makes the drift survive review.

        Distinct from the PLUGIN/market domain ("whose model predicted this"),
        which the settlement record and the settlement bus event correctly use.

        KNOWN LIMITATION, deliberately not addressed here: this resolves per
        event, so a book whose registry gains or loses a plugin BETWEEN a fill and
        its settlement can still land the two under different domains
        (``_process_ledger_domain`` returns None once a second plugin registers).
        Every production book today is single-domain and registers its plugins at
        startup, so the incident this fixes cannot recur; closing the temporal gap
        needs the domain persisted with the position, which is a larger change.

        TOTAL AGAINST ``Exception`` — the signature says ``-> str`` and this makes
        that true for every error a writer could survive. ``BaseException``
        (``KeyboardInterrupt``, ``SystemExit``) still propagates, deliberately: a
        shadow ledger must not intercept process-kill signals.
        Both callers invoke it INSIDE their catch-all ``except Exception``,
        so a raise here does not degrade the domain, it DROPS THE EVENT: the writer
        logs at debug and no row is written at all. A fill with no settlement is
        precisely the settlement-starved signature this whole investigation chased,
        so the fail-soft path must not be able to manufacture one.
        ``_resolve_ledger_domain`` already swallows its own registry/resolver
        errors, but ``_process_ledger_domain`` does not — it touches
        ``self._config`` and ``self._domain_registry`` directly, so a partially
        constructed instance or a config property that raises reaches this frame.
        Four review legs flagged it independently; the cost of being wrong is a
        silently missing row, which is the one outcome this module exists to
        prevent.
        """
        global _LEDGER_DOMAIN_RESOLUTION_WARNED

        # FALL THROUGH, do not bail. Guarding only the step that can raise leaves
        # the rest of the chain intact, so a contract the registry knows still
        # lands under its CORRECT domain while the process-level lookup is broken.
        # Bailing to "unknown" instead would re-create this module's own bug: the
        # motivating failure (a partially constructed instance) is TRANSIENT, so
        # early events would land "unknown" and later ones the real domain — one
        # book, two identities, split by time instead of by event type.
        # `_resolve_ledger_domain` is already self-guarding, so this is no less
        # safe. It also keeps "unknown" meaning exactly one thing: the resolver
        # ran and could not resolve.
        try:
            process_domain = self._process_ledger_domain()
        except Exception:  # noqa: BLE001 — a dropped row is worse than a vague one
            # LATCHED, and module-level rather than on `self`: the case this
            # exists for is a half-built instance, where an attribute latch may
            # not survive. Unlatched this is a WARNING plus a traceback ~2x per
            # traded contract forever, which is the opposite of a shadow path and
            # trains an operator to filter the module (the #1644 lesson).
            if not _LEDGER_DOMAIN_RESOLUTION_WARNED:
                _LEDGER_DOMAIN_RESOLUTION_WARNED = True
                logger.warning(
                    "ledger domain resolution raised for %s; falling back to "
                    "per-contract resolution. Logged once per process.",
                    contract_id,
                    exc_info=True,
                )
            else:
                logger.debug("ledger domain resolution still failing for %s", contract_id)
            process_domain = None
        return process_domain or self._resolve_ledger_domain(contract_id) or "unknown"

    def _foreign_contract_blocked(self, contract_id: str) -> bool:
        """Block a signal whose contract belongs to no domain this trader handles.

        ADR-013 contamination guard: a single-domain paper book must never trade
        a contract from another domain (the MESM26 cross-domain bug — a futures
        contract that landed in equities/mlb/… PnLTracker checkpoints). The
        trader's ``_domain_registry`` IS its set of handleable domains, so a
        contract no registered plugin can parse is foreign by construction —
        drop it before it reaches the executor / PnLTracker.

        Correct across books: the futures trader registers the futures plugin, so
        ``get_plugin("MESM26")`` resolves → NOT blocked; an equities/mlb/… trader
        has no futures plugin, so ``get_plugin`` is None → blocked. (Note: the
        static ticker resolver maps MES → ``futures`` globally, so the registry —
        not ``_resolve_ledger_domain`` — is the per-trader handleability signal.)

        Fail-open when no registry is wired (can't determine foreignness — every
        production trader wires one via ``create_live_trader``) and via the escape
        hatch ``SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD=1``.
        """
        import os

        if os.environ.get("SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD") == "1":
            return False
        registry = self._domain_registry
        if registry is None:
            return False  # fail-open: can't determine the trader's domain set
        try:
            handled = registry.get_plugin(contract_id) is not None
        except Exception:
            logger.debug("foreign-contract registry lookup raised for %s", contract_id)
            return False  # fail-open on a registry error — never wedge a book
        if handled:
            return False
        self._foreign_contracts_blocked += 1
        logger.warning(
            "Blocking foreign contract %s (no registered domain plugin handles it) — "
            "not trading it on this book",
            contract_id,
        )
        if self._alert_manager is not None:
            try:
                self._alert_manager.alert_risk_breach(
                    "foreign_contract_guard",
                    f"contract {contract_id} foreign to this book — blocked",
                    contract_id,
                )
            except Exception:
                logger.debug("foreign-contract alert failed", exc_info=True)
        return True

    def _shadow_ledger_fill(self, order: Any, fill_price: int, quantity: int | None = None) -> None:
        """Append a fill to the shadow paper-ledger event log.

        ``quantity``: the INCREMENTAL fill quantity. Defaults to
        ``order.filled_quantity`` (the placement path, where the order fills
        once and cumulative == incremental); the sweep path passes
        ``fill.quantity`` explicitly so a future partial fill can never
        fold-diverge the shadow ledger from ``record_fill``.

        ADR-013 phase 2: gated behind ``SIBYL_PAPER_LEDGER_SHADOW=1`` and
        fully fail-soft — the append-only log runs ALONGSIDE the authoritative
        PnLTracker so a fold can be validated against it before any cutover.
        Never affects the trading path: any error is swallowed, and the flag
        is off by default. Fires for BOTH paper and live traders; the account
        tag (``_ledger_account``) keeps the two books' events distinct.
        """
        import os

        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import (
                LedgerEvent,
                append_event,
                idempotency_key,
            )

            # Single-domain books tag with the process-level domain (= checkpoint
            # stem) so fills/seed/soak agree; multi-domain books fall back to
            # per-contract resolution. SHARED with the settlement writer — see
            # `_ledger_domain_for`; these were two copies and they drifted.
            domain = self._ledger_domain_for(order.contract_id)
            side = getattr(order.side, "value", str(order.side))
            occurred = datetime.now(UTC)
            append_event(
                LedgerEvent(
                    domain=domain,
                    account=self._ledger_account(),
                    event_type="fill",
                    contract_id=order.contract_id,
                    side=side,
                    quantity=quantity if quantity is not None else order.filled_quantity,
                    price_cents=fill_price,
                    fee_cents=getattr(order, "fee_cents", 0),
                    occurred_at=occurred,
                    idempotency_key=idempotency_key(
                        "fill", order.contract_id, occurred, order.order_id
                    ),
                )
            )
        except Exception:  # pragma: no cover — shadow path must never break trading
            logger.debug("shadow paper-ledger append failed", exc_info=True)

    def _shadow_ledger_settlement(
        self,
        contract_id: str,
        market_outcome_yes: bool,
        pnl_cents: int,
        *,
        yes_payout_cents: int | None = None,
    ) -> None:
        """Append a settlement to the shadow paper-ledger event log.

        ADR-013 phase 2, gated behind ``SIBYL_PAPER_LEDGER_SHADOW=1``,
        fail-soft. ``price_cents`` encodes the market outcome (100 = YES, 0 =
        NO) so the fold's ``settle_contract`` reproduces the live realized P&L;
        ``realized_pnl_cents`` carries the realized delta for cross-check.

        TAKES NO ``domain`` ARGUMENT, deliberately. It used to, and the caller
        handed it the PLUGIN/market domain — correct for the settlement record and
        the bus event ("whose model predicted this"), wrong for the ledger ("whose
        money moved"). One book therefore wrote its fills and its settlements under
        two different identities: measured on live gmk 2026-08-04,
        ``sibyl-paper-weather-ensemble`` filed 26 fills under ``weather_ensemble``
        and every settlement under ``weather``, confirmed to the cent across all 10
        of its contracts (a ``weather`` row equal to exactly -(ensemble cost basis)
        on a loss, or ``qty*100 - cost`` on a win).

        Passing the domain in was the defect, so the parameter is gone: this writer
        now resolves it the SAME way ``_shadow_ledger_fill`` does, and a caller can
        no longer express the wrong answer. Fixing the call site alone would have
        left the next caller free to repeat it — and a test that pinned the call
        site's argument still passed with the fix reverted, because the writer
        faithfully recorded whatever it was handed.
        """
        import os

        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import (
                LedgerEvent,
                append_event,
                idempotency_key,
            )

            # THE SAME CALL the fill writer makes, not a copy of it. A book whose
            # fills and settlements land under different domains is unreconcilable
            # in both directions — the starved one reads as dead, the other's
            # series is contaminated with a book that isn't it.
            domain = self._ledger_domain_for(contract_id)
            occurred = datetime.now(UTC)
            append_event(
                LedgerEvent(
                    domain=domain,
                    account=self._ledger_account(),
                    event_type="settlement",
                    contract_id=contract_id,
                    side="",  # settle_contract derives favorability from the held lot
                    quantity=0,
                    # What the venue paid a YES contract: 100/0 for yes/no, the price
                    # itself for a last fair price settle (#2393). The fold replays a
                    # 1..99 price at that value (paper_ledger.apply_ledger_event).
                    price_cents=(
                        yes_payout_cents
                        if yes_payout_cents is not None
                        else (100 if market_outcome_yes else 0)
                    ),
                    realized_pnl_cents=pnl_cents,
                    occurred_at=occurred,
                    idempotency_key=idempotency_key("settlement", contract_id, occurred),
                )
            )
        except Exception:  # pragma: no cover — shadow path must never break trading
            logger.debug("shadow paper-ledger settlement append failed", exc_info=True)

    # ------------------------------------------------------------------
    # Checkpoint helper
    # ------------------------------------------------------------------

    def _save_full_checkpoint(self) -> None:
        """Save PnL + kill switch + drawdown state in a single atomic write.

        Called after every fill, settlement, periodic snapshot, and shutdown
        so all critical trading state survives restarts.

        M10: Tracks consecutive failures and escalates to ERROR level after
        ``_max_checkpoint_failures`` consecutive failures. Resets on success.
        """
        if not self._config.checkpoint_path:
            return
        # Accounting self-consistency (audit 2026-05-30 'loud-failure
        # backstop'): the tracker's books must balance — cash + open cost
        # basis - realized == initial. A non-zero residual is the signature
        # of a store mutated without its counterpart. SOFT only: log a
        # warning (never raise — a ≤1¢/settlement H6 rounding artifact is
        # expected) so silent divergence becomes visible in the journal.
        try:
            ok, residual = self._pnl_tracker.check_accounting_consistency(tolerance_cents=5)
            if not ok:
                logger.warning(
                    "pnl_tracker accounting residual=%d¢ (cash=%d open_basis=%d "
                    "realized=%d initial=%d) — books don't balance; possible "
                    "store-divergence bug",
                    residual,
                    self._pnl_tracker._cash_cents,
                    self._pnl_tracker.open_cost_basis_cents(),
                    self._pnl_tracker.realized_pnl_cents,
                    self._pnl_tracker._initial_equity_cents,
                )
        except Exception:  # pragma: no cover — diagnostic must never break save
            logger.debug("accounting consistency check failed", exc_info=True)
        try:
            ks_state = self._risk_manager.kill_switch.snapshot_state()
            dd_state = self._drawdown_monitor.snapshot_state() if self._drawdown_monitor else None
            tracked = self._executor.snapshot_tracked_orders()
            self._pnl_tracker.save_checkpoint(
                self._config.checkpoint_path,
                kill_switch_state=ks_state,
                drawdown_state=dd_state,
                tracked_orders=tracked,
                # Observability piggyback: the signal-settle sweep skip counters
                # ride the checkpoint so the dashboard's measurement-health
                # panel can read them cross-process (portal is a separate
                # process; see measurement_health.collect_signal_settle_skips).
                signal_settle_skips=(
                    dict(self._signal_settle_skips) if self._signal_settle_skips else None
                ),
            )
            self._consecutive_checkpoint_failures = 0
            # Persist the settled-contract set alongside the checkpoint so a
            # restart doesn't forget what already settled and re-fill →
            # re-settle → re-book PnL on an already-decided market (flywheel
            # audit #4: e.g. KXCPI booked its loss 3x across restarts). Best-
            # effort — a sidecar failure must never fail the real checkpoint.
            self._save_settled_ids()
        except Exception:
            self._consecutive_checkpoint_failures += 1
            if self._consecutive_checkpoint_failures >= self._max_checkpoint_failures:
                logger.error(
                    "Checkpoint save failed %d consecutive times — "
                    "trading state may not survive restart",
                    self._consecutive_checkpoint_failures,
                    exc_info=True,
                )
            else:
                logger.warning(
                    "Checkpoint save failed (%d/%d)",
                    self._consecutive_checkpoint_failures,
                    self._max_checkpoint_failures,
                    exc_info=True,
                )
            raise

    # ------------------------------------------------------------------
    # Allocation cap helper
    # ------------------------------------------------------------------

    def _read_allocation_cap(self) -> int | None:
        """Read per-domain bankroll cap from allocation.json.

        Returns allocated bankroll_cents for the active domain, or None
        if allocation is not configured or the domain isn't found.

        Falls back to ``data/book_allocation.json`` (PR-6a / FU2) for
        the equities + futures books when not found in the primary
        allocation file. This lets ``paper_futures.toml`` (domain=
        "futures") + ``paper_equities.toml`` (domain="equities") opt
        into the book-split bankroll without an explicit allocator
        config — the PortfolioOrchestrator's ``allocate_book_split()``
        writer is the source of truth.
        """
        if not self._config.allocation_path:
            return None
        from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator

        # Determine active domain from config first — short-circuit if
        # we can't even know what to look up.
        domain = getattr(self._config, "domain", "") or ""
        if not domain:
            return None

        domains = PortfolioOrchestrator.load(self._config.allocation_path)
        if domains is not None:
            entry = domains.get(domain)
            if entry is not None:
                return entry.get("bankroll_cents")

        # Book-split fallback (PR-6a): equities / futures live in a
        # separate JSON written by allocate_book_split(). Use the
        # configured book_output_path; default is sibling of
        # allocation.json so a stale primary doesn't suppress the
        # book-split lookup.
        book_path = "data/book_allocation.json"
        book_domains = PortfolioOrchestrator.load(book_path)
        if book_domains is None:
            return None
        book_entry = book_domains.get(domain)
        if book_entry is None:
            return None
        return book_entry.get("bankroll_cents")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Activate the strategy and wire executor callbacks."""
        # Restore the settled-contract set before the first scan so a restart
        # never re-fills/re-settles an already-decided market (flywheel audit #4).
        self._load_settled_ids()
        await self._strategy.on_start()

        # Verify IPC schema compatibility with OCaml DX (if running).
        # Best-effort — logs warnings on mismatch but doesn't block trading.
        try:
            from sibyl.ipc.schema_versions import check_compatibility

            check_compatibility()
        except Exception:
            logger.debug("IPC schema compat check failed", exc_info=True)

        # Wire fill callback
        self._executor.on_fill = self._on_fill_callback

        self._running = True
        self._setup_signal_handlers()

        # Tell systemd we're ready (Type=notify)
        if self._sd_notify:
            self._sd_notify("READY=1")

        # Write PID file for supervisor signal integration
        self._write_pid_file()

        logger.info("LiveTrader started (mode=%s)", self._config.mode)

    async def stop(self) -> None:
        """Graceful shutdown: cancel orders, save state, stop strategy."""
        self._running = False
        self._stop_event.set()

        # Cancel any pending orders before shutting down
        try:
            cancelled = await self._executor.cancel_all()
            if cancelled:
                logger.info("Cancelled %d pending orders on shutdown", cancelled)
        except Exception:
            logger.warning("Failed to cancel orders on shutdown", exc_info=True)

        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        await self._strategy.on_stop()

        # Save full checkpoint (PnL + kill switch + drawdown)
        try:
            self._save_full_checkpoint()
            if self._config.checkpoint_path:
                logger.info("Saved checkpoint to %s", self._config.checkpoint_path)
        except Exception:
            logger.warning("Failed to save checkpoint on shutdown", exc_info=True)

        # Save signal registry for settlement pairing across restarts: this book's OWN
        # file, written atomically (#2365). Saved even when empty, so a stale earlier
        # file is never reloaded.
        if self._config.checkpoint_path:
            try:
                reg_path = signal_registry_store.save_registry(
                    self._config.checkpoint_path, self._signal_registry
                )
                logger.info(
                    "Saved signal registry (%d entries) to %s", len(self._signal_registry), reg_path
                )
            except Exception:
                logger.warning("Failed to save signal registry on shutdown", exc_info=True)

        if self._sd_notify:
            self._sd_notify("STOPPING=1")

        # Remove PID file
        self._remove_pid_file()

        logger.info("LiveTrader stopped")

    async def run(self) -> None:
        """Main loop: poll market data, generate signals, execute.

        Launches background tasks for equity snapshots and reconciliation,
        then enters the poll loop until stopped.
        """
        # asyncio.Event is one-shot; clear any prior shutdown signal so a reused
        # instance (or a re-entered run()) parks in the poll wait instead of
        # busy-spinning on an already-set event. If a SIGTERM arrived before
        # run(), _running is already False and the loop below exits at once.
        self._stop_event.clear()
        # Launch background periodic tasks
        self._tasks.append(asyncio.create_task(self._equity_snapshot_loop()))
        self._tasks.append(asyncio.create_task(self._reconciliation_loop()))
        if (
            self._contract_refresher is not None
            and self._config.contract_refresh_interval_seconds > 0
        ):
            self._tasks.append(asyncio.create_task(self._contract_refresh_loop()))
        if getattr(self._config, "ipc_heartbeat_interval_seconds", 0) > 0:
            self._tasks.append(asyncio.create_task(self._ipc_heartbeat_loop()))
        import os as _os

        if _os.environ.get("SIBYL_CVAR_STRESS_FLOOR", "").strip().lower() in ("1", "true", "yes"):
            self._tasks.append(asyncio.create_task(self._stress_floor_loop()))

        # Kick the heartbeat loop (feeds the systemd watchdog on its own
        # clock, decoupled from poll_interval_seconds). Without this a
        # daily-cadence trader (equities, poll_interval=86400) can never feed a
        # 30-min WatchdogSec from inside the poll loop, so systemd SIGABRTs it
        # ~48×/day. See _watchdog_heartbeat_loop.
        if self._sd_notify and self._watchdog_usec() > 0:
            self._tasks.append(asyncio.create_task(self._watchdog_heartbeat_loop()))

        while self._running:
            try:
                from sibyl.log_config import log_timing

                self._cycle_start_monotonic = time.monotonic()
                with log_timing(logger, "poll_cycle", cycle=self._cycles + 1):
                    await self._poll_cycle()
                self._cycle_end_monotonic = time.monotonic()
                self._cycle_start_monotonic = None

                # Hot-reload when supervisor sends SIGUSR1
                if self._reload_requested:
                    self._apply_config_reload()
                    self._apply_override_reload()
                    self._reload_requested = False
            except asyncio.CancelledError:
                break
            except Exception as exc:
                # Cycle raised — clear the in-flight marker so the watchdog
                # heartbeat doesn't misread a failed cycle as a wedged one.
                # The error itself is handled by the kill-switch path below.
                self._cycle_start_monotonic = None
                self._api_errors += 1
                logger.exception("Error in poll cycle")
                if getattr(exc, "transient", False):
                    # H11: Track transient errors; escalate when threshold exceeded
                    self._transient_errors += 1
                    if self._transient_errors >= self._config.max_transient_errors:
                        logger.error(
                            "Transient error threshold exceeded (%d >= %d), "
                            "escalating to kill switch",
                            self._transient_errors,
                            self._config.max_transient_errors,
                        )
                        ks_event = self._risk_manager.record_api_error()
                        if ks_event:
                            await self._handle_kill_switch(ks_event)
                    else:
                        self._risk_manager.record_api_success()
                else:
                    # Non-transient error: record as API error but do NOT
                    # reset _transient_errors counter — a non-transient error
                    # interspersed with transient errors should not reset the
                    # transient threshold. The counter accumulates until a
                    # successful cycle clears it.
                    ks_event = self._risk_manager.record_api_error()
                    if ks_event:
                        await self._handle_kill_switch(ks_event)

            if self._running:
                # Interruptible poll-interval sleep: a SIGTERM (which sets
                # _stop_event) breaks the wait at once so run() returns and the
                # entrypoint's `finally: await stop()` shuts down within
                # systemd's TimeoutStopSec. A bare asyncio.sleep() parks a
                # daily-cadence trader (equities, poll_interval=86400) until the
                # next cycle, so SIGTERM waited the full 90s TimeoutStopSec and
                # systemd SIGKILLed it (status 9) — the flap.
                interval = self._config.poll_interval_seconds
                if interval <= 0:
                    # 0 = "poll as fast as possible": yield once (matches the old
                    # asyncio.sleep(0)); a zero-timeout wait_for would busy-spin.
                    await asyncio.sleep(0)
                else:
                    # TimeoutError = the normal interval elapsed with no stop
                    # request (asyncio.TimeoutError is its alias on 3.11+).
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                    except TimeoutError:
                        pass

    # ------------------------------------------------------------------
    # Poll cycle
    # ------------------------------------------------------------------

    async def _check_rolls(self, positions: list) -> None:
        """WS-FLY FLY-3: structural calendar rolls (close-near + open-far).

        Inert unless a ``RollScheduler`` is injected (``self._roll_scheduler``),
        so existing traders are unaffected. Due rolls convert to paired orders
        via :class:`PairedExecutor`, bypassing discretionary gates (a roll is a
        contract migration, not a tactical trade). A leg whose price can't be
        resolved is skipped + logged rather than submitted at zero — the next
        cycle retries (full activation needs a far-month price source).
        """
        scheduler = getattr(self, "_roll_scheduler", None)
        if scheduler is None or not positions:
            return
        from datetime import UTC, datetime

        try:
            rolls = scheduler.evaluate(positions, as_of=datetime.now(UTC).date())
        except Exception:  # noqa: BLE001 — a scheduler hiccup must not kill the cycle
            logger.warning("roll scheduler evaluate failed", exc_info=True)
            return
        if not rolls:
            return

        from sibyl.trading.futures.paired_executor import PairedExecutor

        by_contract = {p.contract_id: p for p in positions}

        def _price_for(contract_id: str) -> int | None:
            pos = by_contract.get(contract_id)
            if pos is not None:
                cp: int | None = getattr(pos, "current_price_cents", None)
                return cp if cp is not None else int(pos.avg_entry_cents)
            snap = getattr(self, "_last_market_data", {}).get(contract_id)
            mid: int | None = getattr(snap, "mid_cents", None) if snap is not None else None
            return mid

        executor = PairedExecutor(self._executor, price_resolver=_price_for)
        results = await executor.execute_rolls(rolls)
        executed = sum(1 for close_o, _ in results if close_o is not None)
        logger.info("WS-FLY rolls: evaluated %d, executed %d", len(rolls), executed)

    async def _poll_cycle(self) -> None:
        """Iterate over contracts, get market data, feed strategy."""
        # Phase-1 shadow forecaster (ADR-023): per-cycle top-of-loop registry
        # poll, never mid-contract-loop (a model load is a multi-second
        # operation — acceptable only at this poll boundary). Fail-soft: a
        # reload failure must never stall the production cycle it precedes.
        if self._shadow_forecaster is not None:
            try:
                self._shadow_forecaster.maybe_reload()
            except Exception:
                logger.warning("shadow_forecaster.maybe_reload failed", exc_info=True)
        # RSI S3: what the weather book serves this cycle, from the registry. Fail-soft by
        # contract (a fault is a HOLD, never a raise into the cycle or the kill switch).
        if self._theta_server is not None:
            try:
                self._theta_server.maybe_reload()
            except Exception:
                logger.warning("weather θ serving reload failed", exc_info=True)
            # The serving state just read governs resting orders NOW, before the quote
            # feed and the price syncs below can fill one: a HOLD (or a passed cutoff)
            # cancels a resting θ entry here, not at the end-of-cycle sweep.
            await self._cancel_held_entries()

        self._cycles += 1
        self._cycle_signals: list[dict] = []
        self._cycle_max_quote_age_s = None
        self._cycle_kill_switch_breaches_counted = 0
        self._market_prices: dict[str, int] = {}
        # ADR-023 P1b: reset the per-cycle crypto scalar-bracket event set. The
        # end-of-cycle single-writer pass records the FULL ladder of every event
        # populated here (below, as crypto contracts are scored).
        self._crypto_events_scored = set()

        # Settle expired contracts before processing new data.
        # Run in thread to avoid blocking the async event loop — settlement
        # does file I/O (JSONL writes) and bus publishing.
        await asyncio.to_thread(self._settle_expired)
        # ADR-021 signal-settlement reconciler: also settle UNFILLED signal predictions
        # (recorded but never traded) via the measurement channel so the scoreboard
        # measures the SIGNAL, not just the executed subset — generalized across every
        # settler-resolvable domain (weather/mlb/nfl/nhl). No-op for other books. Off-
        # thread (DB query + settler NWS/score fetch + publish).
        await asyncio.to_thread(self._settle_signal_forecasts)
        # ADR-021 #44 crypto-void: settle recorded crypto scalar-bracket predictions from
        # Kalshi's authoritative public result (the paper unit can't read Kalshi → the
        # 0-settled void) on the measurement channel so the event-level RPS scoreboard
        # gets data. No-op for non-scalar-bracket books. Off-thread (DB + Kalshi GETs).
        await asyncio.to_thread(self._settle_crypto_brackets)

        # Pre-scan universe filter (audit 2026-06-09 F#18): drop contracts
        # that can no longer produce a valid new trade — already settled in
        # this process, or whose parsed event date is older than today-1
        # (UTC). Fail-open: unparseable ids are kept; open positions are
        # always retained so exits + settlement keep seeing price updates.
        self._filter_expired_contracts()

        contracts = self._config.contract_ids[: self._config.max_contracts_per_cycle]

        # W-c batch seam: register every weather event's FULL strike ladder
        # before the predict loop, so the first strike of an event already sees
        # all siblings and the model serves a PAVA-coherent ladder
        # (weather.ladder_cache → the recorded exceedance ladder is monotone and
        # the CRPS scoreboard stops dropping the event). Built from the FULL
        # contract_ids, NOT the per-cycle slice: if max_contracts splits an
        # event's strikes across cycles, each cycle still PAVAs the COMPLETE
        # ladder, so legs recorded in different cycles stay mutually monotone (no
        # boundary tear when the scorer reads the whole event). Fail-soft; a
        # no-op parse pass for non-weather books.
        try:
            from sibyl.domains.weather import ladder_cache as _wx_ladder_cache

            _wx_ladder_cache.build_from_contracts(list(self._config.contract_ids))
        except Exception:
            logger.debug("weather ladder cache build failed", exc_info=True)

        # Fetch positions for strategy cycle seeding (group Kelly budgets)
        try:
            positions = await self._client.get_positions()
        except Exception:
            logger.warning(
                "Failed to fetch positions — using last known positions (NOT empty)",
                exc_info=True,
            )
            positions = getattr(self, "_last_known_positions", [])
        else:
            self._last_known_positions = positions
            # Observe-only tripwire (#1268 item 3): does the client's position
            # view match the tracker's? A silent gap here is the #1267 flip class
            # (sweep fills discarded between client and tracker → phantom
            # drawdown). NEVER on the risk path — reports only, never gates.
            self._check_position_divergence(positions)

        # Let strategy reset per-cycle state (e.g., correlation allocations)
        await self._strategy.on_cycle_start(positions=positions)

        # WS-FLY FLY-3: structural calendar rolls (inert unless a RollScheduler
        # is injected via self._roll_scheduler).
        await self._check_rolls(positions)

        # Cycle-driven strategies (e.g. TSMOMStrategy weekly futures rebalance)
        # emit signals once per cycle from generate_cycle_signals(). Default
        # ABC impl returns [] so tick-driven strategies are unaffected.
        try:
            equity_cents = self._pnl_tracker.total_equity_cents if self._pnl_tracker else None
            cycle_signals = await self._strategy.generate_cycle_signals(
                positions=positions,
                equity_cents=equity_cents,
            )
            if cycle_signals:
                await self._process_cycle_signals(cycle_signals, positions=positions)
        except Exception:
            logger.warning("Cycle signal generation/processing error", exc_info=True)

        # Update paper prices from real market data
        if self._price_feed is not None:
            try:
                await self._price_feed.update(contracts)
                self._price_feed_failures = 0  # Reset on success
            except Exception:
                # H12: Track consecutive price feed failures with staleness warning
                self._price_feed_failures += 1
                logger.warning(
                    "Price feed update error (consecutive failures: %d/%d)",
                    self._price_feed_failures,
                    self._config.max_price_feed_failures,
                    exc_info=True,
                )
                if self._price_feed_failures >= self._config.max_price_feed_failures:
                    logger.error(
                        "Price feed stale: %d consecutive failures — market data may be outdated",
                        self._price_feed_failures,
                    )

        # RSI S3: the cycle's weather legs, after the price-feed update and before the
        # strategy sees any of them. Each event's θ ladder is computed at its first leg.
        if self._theta_server is not None:
            try:
                fed = await self._theta_fed(contracts) if self._theta_server.serving else None
                self._theta_server.begin_cycle(
                    contracts, generation=_wx_generation_source().generation(), fed=fed
                )
            except Exception:
                logger.warning("weather θ serving begin_cycle failed", exc_info=True)

        # _positions_dirty (set in the fill callback) controls mid-cycle
        # refresh. Nothing to reset here — the flag persists across cycles
        # if a fill landed but no later iteration consumed it, which is
        # the desired behavior.

        # #2373: a tripped kill switch does NOT end this loop. A trip stops ORDERS, and
        # Layer 1 of check_signal refuses every one of them (entries and exits alike);
        # it never stops OBSERVATION. A paper book under a trip still reads market
        # data, prices, records its decision rows and the weather_baseline cohort, and
        # marks to market. Breaking here once silenced a tripped paper-weather book.
        for contract_id in contracts:
            if not self._running:
                break

            # Re-fetch positions mid-cycle ONLY when an actual fill has
            # landed (positions_dirty). Previously this fired on every
            # iteration after any signal was approved, producing N+1
            # get_positions() per 50-contract cycle (May 2 audit). Signal
            # approval doesn't imply fill — orders can be partial,
            # rejected, or queued — so the dirty flag is the correct
            # gate, set in the fill callback below.
            if self._positions_dirty:
                try:
                    positions = await self._client.get_positions()
                    self._last_known_positions = positions
                    self._positions_dirty = False
                except Exception:
                    logger.debug("Position refresh failed, using stale", exc_info=True)

            try:
                md = await self._client.get_market_data(contract_id)
                ob = await self._client.get_orderbook(contract_id)
                # H13: Validate market data — skip if price is None or invalid.
                # A None price flowing into the strategy causes TypeError downstream.
                if md.last_price_cents is None or md.last_price_cents <= 0:
                    logger.warning(
                        "Invalid market data for %s: last_price_cents=%s, skipping",
                        contract_id,
                        md.last_price_cents,
                    )
                    continue
                # RSI S3: the leg's own cutoff can pass mid-cycle. Its resting θ entry is
                # judged again before the price sync below re-sweeps it.
                if self._theta_server is not None:
                    await self._cancel_held_entries(contract_id)
                # Sync paper client with real orderbook prices so fills
                # happen at realistic market levels, not BS-implied.
                # #2373: NOT while tripped. set_price re-sweeps resting orders, and a
                # contract the Kalshi feed skipped carries a stale synthetic book, so the
                # sync could fill a resting order the trip was meant to freeze. Before
                # #2373 the trip's break skipped this; observation does not need it.
                if (
                    ob is not None
                    and hasattr(self._client, "set_price")
                    and not self._risk_manager.kill_switch.is_triggered
                ):
                    bid = ob.best_bid_cents
                    ask = ob.best_ask_cents
                    real_mid = (bid + ask) // 2 if bid is not None and ask is not None else 0
                    if real_mid > 0:
                        try:
                            self._client.set_price(contract_id, real_mid)
                        except Exception:
                            logger.debug(
                                "Paper price sync failed for %s",
                                contract_id,
                                exc_info=True,
                            )
                self._market_prices[contract_id] = md.last_price_cents
                # Record price in shared tracker (for VPIN, streaming, etc.)
                if self._price_history is not None:
                    self._price_history.record(
                        contract_id,
                        md.last_price_cents,
                        md.volume_24h,
                    )
                # Feed VPIN estimator from price feed (not just fills)
                # so it accumulates data even in paper mode with sparse fills
                if self._vpin_estimator is not None and self._price_history is not None:
                    pc = self._price_history.last_price_change(contract_id)
                    if pc != 0.0:
                        # Infer side from price direction for tick classification;
                        # BVC mode ignores side and uses price_change instead.
                        vpin_side = "buy" if pc > 0 else "sell"
                        # L3: volume_24h is divided by 100 to approximate the
                        # per-bucket volume for VPIN calculation. VPIN expects
                        # trade-level volume per tick, but we only have 24h
                        # aggregate volume. Dividing by 100 (~rough number of
                        # poll cycles/day) converts to per-cycle volume proxy.
                        self._vpin_estimator.update(
                            price_cents=md.last_price_cents,
                            volume=max(md.volume_24h // 100, 1),
                            side=vpin_side,
                            price_change=pc,
                        )
                self._risk_manager.record_api_success()
                await self._handle_market_data(contract_id, md, ob, positions=positions)
            except MarketError as exc:
                self._api_errors += 1
                logger.warning("API error for %s", contract_id, exc_info=True)
                if getattr(exc, "transient", False):
                    self._risk_manager.record_api_success()
                else:
                    ks_event = self._risk_manager.record_api_error()
                    if ks_event:
                        await self._handle_kill_switch(ks_event)

        # Drop the last contract's bound log context so cycle-level logs below
        # (mark-to-market, heartbeat, empty-cycle) don't inherit a stale
        # contract_id (structlog contextvar leak fix).
        structlog.contextvars.clear_contextvars()

        # Mark-to-market: update unrealized P&L from collected prices.
        # Mark every OPEN position at the paper client's current price — not just the
        # contracts scanned this cycle. A futures front-month registered by the price
        # feed but absent from the static contract_ids (e.g. VXN26 when the config pins
        # VXM26) is never scanned, so its mark would otherwise be missing and its
        # unrealized silently dropped ("no price for VXN26, skipping").
        if hasattr(self._client, "current_mark_cents"):
            for cid in self._pnl_tracker.open_position_ids:
                if cid not in self._market_prices:
                    mark = self._client.current_mark_cents(cid)
                    if mark is not None:
                        self._market_prices[cid] = mark
        if self._market_prices:
            self._pnl_tracker.update_unrealized_from_market(self._market_prices)
            equity = self._pnl_tracker.total_equity_cents
            # Trip context (trip-706 class): a kill-switch trip snapshot without
            # the open-position/order counts is undiagnosable. Telemetry-only —
            # no trip condition reads these (kill_switch.py update_equity).
            self._risk_manager.update_equity(
                equity,
                positions_open=len(self._pnl_tracker.open_position_ids),
                orders_open=self._tracked_order_count(),
            )
            self._risk_manager.update_bankroll(equity)
            self._strategy.update_bankroll(equity)
            if self._drawdown_monitor:
                self._drawdown_monitor.record_equity(equity)

        # Heartbeat: signal that the trading loop is alive
        if self._heartbeat is not None:
            self._heartbeat.pulse()
            self._heartbeat.check_kill_switch(self._risk_manager)

        # Zero-signal detection
        if not self._cycle_signals:
            self._consecutive_empty_cycles += 1
            threshold = self._config.empty_cycle_warn_threshold
            if (
                threshold > 0
                and self._consecutive_empty_cycles >= threshold
                and self._consecutive_empty_cycles % threshold == 0
            ):
                logger.warning(
                    "No signals for %d consecutive cycles (%d contracts polled)",
                    self._consecutive_empty_cycles,
                    len(self._config.contract_ids),
                )
        else:
            self._consecutive_empty_cycles = 0

        # Sweep stale maker orders + evict old tracked orders.
        # Skip requoting if kill switch is active — no new orders.
        try:
            if self._risk_manager.kill_switch.is_triggered:
                replacements = []
            else:
                replacements = await self._executor.sweep_stale_orders(**self._sweep_gate())
            if replacements:
                logger.info("Requoted %d stale maker orders", len(replacements))
            evicted = self._executor.evict_stale_tracked()
            if evicted:
                logger.info("Evicted %d stale tracked orders (>24h)", evicted)
        except Exception:
            logger.warning("Stale order sweep error", exc_info=True)

        # PPO tuner: periodically adjust strategy parameters
        if self._ppo_tuner is not None:
            try:
                regime = self._get_regime_state()
                avg_edge = self._get_avg_edge_cents()
                result = self._ppo_tuner.update(
                    cycle=self._cycles,
                    pnl_tracker=self._pnl_tracker,
                    drawdown_monitor=self._drawdown_monitor,
                    regime_state=regime,
                    avg_edge_cents=avg_edge,
                )
                if result is not None:
                    logger.info(
                        "PPO tuner action=%d: min_edge=%d kelly_cap=%.3f",
                        result.get("action", -1),
                        result.get("min_edge_cents", 0),
                        result.get("kelly_fraction_cap", 0),
                    )
            except Exception:
                logger.warning("PPO tuner update error", exc_info=True)

        # Per-cycle execution quality summary
        cycle_approved = sum(1 for s in self._cycle_signals if s.get("approved"))
        cycle_blocked = sum(1 for s in self._cycle_signals if not s.get("approved"))
        cycle_band_blocked = sum(
            1 for s in self._cycle_signals if s.get("reason") == "market_band_filter"
        )
        cycle_quote_blocked = sum(
            1 for s in self._cycle_signals if s.get("reason") == "quote_quality"
        )
        cycle_edges = [s.get("edge_cents", 0) for s in self._cycle_signals if s.get("approved")]
        cycle_avg_edge = sum(cycle_edges) / len(cycle_edges) if cycle_edges else 0.0
        logger.info(
            "cycle_summary: signals=%d approved=%d blocked=%d band_blocked=%d "
            "quote_blocked=%d max_quote_age=%s avg_edge=%.1f registry_corrupt=%d "
            "registry_aside_failed=%d kill_switch_breaches_counted=%d",
            len(self._cycle_signals),
            cycle_approved,
            cycle_blocked,
            cycle_band_blocked,
            cycle_quote_blocked,
            (
                f"{self._cycle_max_quote_age_s:.0f}s"
                if self._cycle_max_quote_age_s is not None
                else "n/a"
            ),
            cycle_avg_edge,
            # #2365: this book's registry was unreadable at startup (renamed aside), and
            # whether that rename-aside itself failed.
            signal_registry_store.LOAD_COUNTS["corrupt"],
            signal_registry_store.LOAD_COUNTS["aside_failed"],
            # #2373: kill-switch refusals counted instead of logged (see
            # _report_risk_breach).
            self._cycle_kill_switch_breaches_counted,
        )

        # ADR-023 P1b: end-of-cycle single-writer full-ladder recording. The SOLE
        # writer of the crypto scalar-bracket partition — records ALL brackets of
        # every event scored this cycle, for BOTH the production and shadow
        # identities, from each model's warm partition at ONE snapshot, so the
        # recorded partition telescopes to Σp≈1. Fail-soft (mirrors the top-of-cycle
        # shadow maybe_reload hook): a failure records nothing this cycle and never
        # stalls the production loop.
        try:
            self._record_crypto_full_ladders()
        except Exception:
            logger.warning("crypto full-ladder recording failed", exc_info=True)

        # Weather's unselected market baseline. The pre-gate record above removed
        # the RISK-APPROVAL selection layer; it cannot remove the earlier one,
        # because `_record_alpha_prediction` takes a Signal and the strategies
        # return `[]` before constructing one when edge < min_edge_cents. So the
        # ledger holds only contracts the model DISAGREED with the market about,
        # and every market statistic computed on it returns that filter instead.
        # Same fail-soft contract as the crypto pass.
        try:
            self._record_weather_baseline_observations()
        except Exception:
            logger.warning("weather baseline observation recording failed", exc_info=True)

        # Notify observer
        if self._on_cycle is not None:
            try:
                self._on_cycle(self)
            except Exception:
                logger.debug("on_cycle callback error", exc_info=True)

    def _futures_unpriced(self, signal: Signal) -> bool:
        """True for a futures signal whose contract the paper client does not price
        real-dollar (#2479 F0b), logged once per contract.

        Only ``FuturesPriceFeed`` registers a contract real-dollar. Until it has, the
        contract is unregistered or the 50¢ binary restart seed, and a BUY limit (capped
        at 99¢) fills against it at 50¢. Every other domain, and a client that prices its
        own book (no ``is_real_dollar``), passes.
        """
        if signal.domain != "futures" or not hasattr(self._client, "is_real_dollar"):
            return False
        cid = signal.contract_id
        if self._client.is_real_dollar(cid):
            return False
        if cid not in self._futures_unpriced_logged:
            self._futures_unpriced_logged.add(cid)
            logger.warning(
                "futures %s %d %s refused: not real-dollar priced yet (the 50¢ binary "
                "restart seed, or unregistered); retried next cycle (#2479 F0b)",
                signal.side.value,
                signal.quantity,
                cid,
            )
        return True

    async def _process_cycle_signals(
        self,
        signals: list[Signal],
        positions: list | None = None,
    ) -> None:
        """Signal pipeline for cycle-driven strategies (e.g. TSMOM weekly rebalance).

        Distinct from _handle_market_data: cycle signals don't have an associated
        market_data tick or orderbook snapshot — they're portfolio-level rebalance
        directives. Runs the minimum critical pipeline: audit → risk → execute,
        skipping per-contract optimizations (maker/taker, execution ML, timing
        deferral, cooldown cache) that depend on per-tick orderbook context and
        don't apply to weekly futures rebalance.
        """
        # Clear first so a stale contract_id from the prior cycle's per-contract
        # loop doesn't bleed into these cycle-level (portfolio rebalance) logs.
        trace_id = uuid.uuid4().hex[:12]
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            cycle=self._cycles,
            pipeline="cycle_signals",
        )

        for signal in signals:
            self._signals_generated += 1

            # Audit: log signal generation
            if self._audit is not None:
                try:
                    self._audit.log_signal(
                        signal,
                        model_prob=signal.model_prob,
                        market_price=signal.price_cents,
                        edge_cents=signal.edge_cents,
                    )
                except Exception:
                    logger.debug("Audit signal log failed (cycle)", exc_info=True)

            # Quote provenance stamp (quote-fix): quote_source / quote_age_s /
            # spread_cents ride signal.metadata into the registry + ledger so
            # settled outcomes are stratifiable by quote regime.
            self._stamp_quote_metadata(signal)

            # ADR-021: pre-gate record domains (weather CRPS + crypto) record the
            # prediction BEFORE the risk gate (record-once per contract), so a
            # risk-capped or band-filtered book is still scored on the scoreboard.
            # Other domains keep recording post-approval.
            # ADR-023 P1b: crypto records its FULL scalar-bracket ladder via the
            # end-of-cycle single-writer pass (_record_crypto_full_ladders), NOT
            # mid-loop — suppress the per-contract write here so every bracket of an
            # event shares ONE model snapshot and the recorded partition telescopes
            # to Σp≈1. Non-crypto pre-gate domains (weather CRPS) are unaffected.
            if self._is_pre_gate_record_signal(signal) and not self._crypto_records_end_of_cycle(
                signal
            ):
                self._record_alpha_prediction(signal)

            # #2479 F0b: no futures order until FuturesPriceFeed has priced the contract
            # real-dollar. Before that its paper book is the 50¢ binary restart seed, and
            # this pipeline runs before the cycle's feed update. Skip, don't block-after.
            if self._futures_unpriced(signal):
                self._signals_blocked += 1
                self._cycle_signals.append(
                    {
                        "contract_id": signal.contract_id,
                        "side": signal.side.value,
                        "quantity": signal.quantity,
                        "price_cents": signal.price_cents,
                        "approved": False,
                        "reason": "futures_unpriced",
                    }
                )
                continue

            # Quote-quality gate (quote-fix): trading requires a fresh, tight,
            # REAL kalshi_live quote. AFTER the pre-gate record (the forecast
            # stays measurable), BEFORE the band filter (a band computed off a
            # fake price is meaningless) and the risk pipeline (skip, don't
            # generate-then-block). Entry-only: exits pass.
            _quote_reason = self._quote_quality_rejects(signal, positions=positions)
            if _quote_reason is not None:
                self._reject_signal_quote(signal, _quote_reason)
                continue

            # Mid-band trade filter (S1 evidence): blocks TRADING outside the
            # measured-skill band. Must run AFTER the pre-gate record above
            # (the signal stays measurable) and BEFORE the risk/approval
            # pipeline (no order path is ever reached). Entry-only: exits pass.
            if self._market_band_filter_rejects(signal, positions=positions):
                self._reject_signal_band(signal)
                continue

            # Thompson lot-weight (tournament variants, paper-only): scale the
            # ENTRY quantity BEFORE the risk check so limits bind on the size
            # actually traded. No-op for non-variant books / exits / mult=1.
            self._apply_tournament_lot_weight(signal, positions)

            # Risk check (no orderbook — liquidity gate falls back to its
            # no-orderbook path, typically a permissive default for futures
            # where the orderbook abstraction doesn't fit IBKR semantics).
            result = self._risk_manager.check_signal(
                signal, positions=positions or [], orderbook=None
            )

            # Audit: log risk check result
            if self._audit is not None:
                try:
                    self._audit.log_risk_check(
                        signal,
                        result,
                        layer_details={"layer": result.layer, "reason": result.reason},
                    )
                except Exception:
                    logger.debug("Audit risk check log failed (cycle)", exc_info=True)

            if self._trade_logger:
                self._trade_logger.log_signal(signal, result)

            if result.approved:
                self._signals_approved += 1
                if not signal.metadata:
                    signal.metadata = {}
                signal.metadata["trace_id"] = trace_id
                signal.metadata.setdefault("source", "cycle_signal")
                # Register for settlement pairing. Not a refused-contract flatten: it
                # has no probability, and the entry it closes keeps its own entry.
                if not is_refused_flatten(signal):
                    _entry = self._entry_attribution(signal)  # RSI S3: before the overwrite
                    self._signal_registry[signal.contract_id] = {
                        "model_prob": signal.model_prob,
                        "confidence": signal.confidence,
                        "side": signal.side.value,
                        "price_cents": signal.price_cents,
                        "edge_cents": signal.edge_cents,
                        "quantity": signal.quantity,
                        "strategy": signal.strategy,
                        "domain": getattr(signal, "domain", ""),
                        "metadata": getattr(signal, "metadata", {}),
                        "registered_at": datetime.now(UTC).isoformat(),
                    }
                    # Tournament rec publisher (cycle-signal path — TSMOM weekly
                    # futures rebalance, etc.). Same semantics as the tick path
                    # in _handle_market_data.
                    rec_id = self._publish_tournament_rec(signal)
                    if rec_id:
                        signal.metadata["rec_request_id"] = rec_id
                        self._signal_registry[signal.contract_id]["rec_request_id"] = rec_id
                    if self._config.tournament_model_id:
                        # A θ-served signal is θ's (RSI S3); the book's own id otherwise.
                        self._signal_registry[signal.contract_id]["model_id"] = (
                            _served_model_id(signal) or self._config.tournament_model_id
                        )
                    self._keep_entry_attribution(signal.contract_id, _entry)
                # ADR-021 P1-1: mint provenance + record the open alpha-event
                # ledger row (NFL-only, fail-soft). ADR-023 P1b: crypto is the
                # end-of-cycle single-writer's job — suppress the mid-loop write so
                # the whole ladder shares ONE snapshot (single-writer, single-snapshot).
                if not self._crypto_records_end_of_cycle(signal):
                    self._record_alpha_prediction(signal)
                if self._foreign_contract_blocked(result.signal.contract_id):
                    continue
                if not self._trade_approval_check(result.signal):
                    continue
                order = await self._executor.submit_signal(result.signal)
                if order is None:
                    # Circuit breaker skipped this signal pre-submission — a
                    # legitimate no-op, not a failure. Skip to the next signal.
                    continue
                if self._audit is not None:
                    try:
                        self._audit.log_order_sent(order, signal)
                    except Exception:
                        logger.debug("Audit order sent log failed (cycle)", exc_info=True)
                self._cycle_signals.append(
                    {
                        "contract_id": signal.contract_id,
                        "side": signal.side.value,
                        "quantity": signal.quantity,
                        "price_cents": signal.price_cents,
                        "edge_cents": getattr(signal, "edge_cents", 0),
                        "model_prob": getattr(signal, "model_prob", None),
                        "approved": True,
                    }
                )
                if self._trade_logger:
                    self._trade_logger.log_order(
                        order.order_id,
                        signal.contract_id,
                        signal.side.value,
                        signal.price_cents,
                        signal.quantity,
                        signal.strategy,
                    )
            else:
                self._signals_blocked += 1
                self._cycle_signals.append(
                    {
                        "contract_id": signal.contract_id,
                        "side": signal.side.value,
                        "quantity": signal.quantity,
                        "price_cents": signal.price_cents,
                        "approved": False,
                        "reason": result.reason,
                    }
                )
                self._report_risk_breach(result, signal.contract_id)

    async def _handle_market_data(
        self,
        contract_id: str,
        md: MarketData,
        ob: OrderBook,
        positions: list | None = None,
    ) -> None:
        """Signal pipeline for a single contract: strategy → risk → execute."""
        # Bind trace context for this contract's pipeline. Clear first so the
        # PREVIOUS contract's contract_id can't bleed into this one's logs —
        # bind_contextvars overwrites only the keys it's given, so without a
        # clear a stale contract_id persists across iterations (the leak that
        # produced tens of thousands of mislabeled "MESM26" journal lines).
        trace_id = uuid.uuid4().hex[:12]
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            contract_id=contract_id,
            cycle=self._cycles,
        )

        if positions is None:
            positions = await self._client.get_positions()

        # Audit: market snapshot at decision time
        if self._audit is not None:
            try:
                self._audit.log_market_snapshot(
                    contract_id=contract_id,
                    bid=md.yes_bid_cents,
                    ask=md.yes_ask_cents,
                    mid=md.mid_cents,
                    volume=md.volume_24h,
                )
            except Exception:
                logger.debug("Audit market snapshot failed", exc_info=True)

        # Use strategy selector (bandit) if available, else primary strategy
        active_strategy = self._strategy
        if self._strategy_selector is not None:
            try:
                selector_ctx = self._build_selector_context(md, ob)
                selected = self._strategy_selector.select(context=selector_ctx)
                if selected is not None:
                    active_strategy = selected
            except Exception:
                logger.debug("Strategy selector failed, using primary", exc_info=True)

        signals = await active_strategy.on_market_data(
            contract_id,
            md,
            ob,
            positions=positions,
        )

        # ADR-023 P1b: remember this crypto scalar-bracket event was scored this
        # cycle (its coherent partition is now warm in the model memo), so the
        # end-of-cycle single-writer pass can record its FULL ladder from ONE
        # snapshot. Tracks the CONTRACT scored (whether or not it produced a
        # signal) so no warmed event is missed; fail-soft, crypto-only.
        self._track_crypto_event_scored(contract_id)

        # Arb atomic check: if two signals share an arb_pair_id, both must
        # pass risk before either is executed. Pre-validate arb pairs so that
        # the per-signal loop only sees already-approved arb legs.
        _arb_blocked_ids: set[str] = set()
        _arb_pair_groups: dict[str, list[Signal]] = {}
        for sig in signals:
            pair_id = sig.metadata.get("arb_pair_id") if sig.metadata else None
            if pair_id:
                _arb_pair_groups.setdefault(pair_id, []).append(sig)

        for pair_id, pair_legs in _arb_pair_groups.items():
            all_ok = True
            for leg in pair_legs:
                r = self._risk_manager.check_signal(leg, positions=positions, orderbook=ob)
                if not r.approved:
                    all_ok = False
                    break
            if not all_ok:
                # Block all legs in this pair
                for leg in pair_legs:
                    _arb_blocked_ids.add(str(id(leg)))
                logger.warning(
                    "Arb pair %s rejected atomically — %d legs blocked",
                    pair_id[:8],
                    len(pair_legs),
                )

        for signal in signals:
            self._signals_generated += 1

            # Audit: log signal generation
            if self._audit is not None:
                try:
                    self._audit.log_signal(
                        signal,
                        model_prob=signal.model_prob,
                        market_price=signal.price_cents,
                        edge_cents=signal.edge_cents,
                    )
                except Exception:
                    logger.debug("Audit signal log failed", exc_info=True)

            # Skip arb legs whose pair failed atomic risk check
            if str(id(signal)) in _arb_blocked_ids:
                self._signals_blocked += 1
                continue

            # Backpressure: skip when executor has too many in-flight orders
            if self._executor.queue_full:
                self._signals_blocked += 1
                logger.warning(
                    "Backpressure: skipping signal for %s (pending=%d)",
                    signal.contract_id,
                    self._executor.pending_count,
                )
                continue

            # Execution timing: defer to more liquid windows
            # L4: Max deferral of 4 hours prevents indefinite trade deferral.
            # After 4 cycles of deferral, the trade executes regardless.
            if self._execution_alpha.timing_analyzer is not None:
                try:
                    now = datetime.now(UTC)
                    delay = self._execution_alpha.timing_analyzer.optimal_delay_hours(
                        contract_type=getattr(signal, "domain", "default"),
                        current_hour=now.hour,
                        current_dow=now.weekday(),
                        is_time_critical=signal.edge_cents >= 15,
                    )
                    # Cap deferral at 4 hours to prevent indefinite delay
                    _MAX_DEFERRAL_HOURS = 4
                    if 0 < delay <= _MAX_DEFERRAL_HOURS:
                        logger.debug(
                            "Timing deferral: %s deferred %dh (max %dh)",
                            signal.contract_id,
                            delay,
                            _MAX_DEFERRAL_HOURS,
                        )
                        continue  # defer, re-evaluate next cycle
                    elif delay > _MAX_DEFERRAL_HOURS:
                        logger.info(
                            "Timing deferral capped: %s wanted %dh, executing now (max %dh)",
                            signal.contract_id,
                            delay,
                            _MAX_DEFERRAL_HOURS,
                        )
                except Exception:
                    logger.debug("Timing analyzer error", exc_info=True)

            # Per-(contract_id, layer) rejection cooldown (audit TODO #30).
            # If the same signal was rejected on a state-bound layer
            # (correlation/position_limits/etc) within the last
            # ``_signal_rejection_cooldown_s`` seconds, skip the re-check —
            # the underlying state hasn't moved enough to flip the verdict
            # and re-running just adds noise to trades.jsonl + the audit
            # trail. ``kill_switch`` is excluded because a trip is not per-contract
            # state and a cached refusal would outlive a reset; since #2373 the loop
            # runs under a trip and ``_report_risk_breach`` counts the repeated
            # refusals instead. ``liquidity`` is excluded because
            # order books move fast enough that a 5-min cache is too long.
            _now = time.monotonic()
            _cooldown_hit: str | None = None
            for (_cid, _layer), _expiry in list(self._signal_rejection_cache.items()):
                if _expiry < _now:
                    del self._signal_rejection_cache[(_cid, _layer)]
                elif _cid == signal.contract_id:
                    _cooldown_hit = _layer
                    break
            if _cooldown_hit is not None:
                self._signals_skipped_cooldown += 1
                self._signals_blocked += 1
                logger.debug(
                    "Signal cooldown: skip %s (recently rejected on %s)",
                    signal.contract_id,
                    _cooldown_hit,
                )
                continue

            # Quote provenance stamp (quote-fix): quote_source / quote_age_s /
            # spread_cents ride signal.metadata into the registry + ledger so
            # settled outcomes are stratifiable by quote regime.
            self._stamp_quote_metadata(signal)

            # ADR-021: pre-gate record domains (weather CRPS + crypto) record the
            # prediction BEFORE the risk gate (record-once per contract) so a
            # risk-capped or band-filtered book is still scored. Other domains keep
            # recording post-approval (below).
            # ADR-023 P1b: crypto records its FULL scalar-bracket ladder via the
            # end-of-cycle single-writer pass (_record_crypto_full_ladders), NOT
            # mid-loop — suppress the per-contract write here so every bracket of an
            # event shares ONE model snapshot and the recorded partition telescopes
            # to Σp≈1. Non-crypto pre-gate domains (weather CRPS) are unaffected.
            if self._is_pre_gate_record_signal(signal) and not self._crypto_records_end_of_cycle(
                signal
            ):
                self._record_alpha_prediction(signal)

            # Quote-quality gate (quote-fix): trading requires a fresh, tight,
            # REAL kalshi_live quote. AFTER the pre-gate record (the forecast
            # stays measurable), BEFORE the band filter (a band computed off a
            # fake price is meaningless) and the risk pipeline (skip, don't
            # generate-then-block). Entry-only: exits pass.
            _quote_reason = self._quote_quality_rejects(signal, positions=positions)
            if _quote_reason is not None:
                self._reject_signal_quote(signal, _quote_reason)
                continue

            # Mid-band trade filter (S1 evidence): blocks TRADING outside the
            # measured-skill band. Must run AFTER the pre-gate record above (the
            # signal stays measurable) and BEFORE the risk/approval pipeline (no
            # order path is ever reached). Entry-only: exits pass.
            if self._market_band_filter_rejects(signal, positions=positions):
                self._reject_signal_band(signal)
                continue

            # Thompson lot-weight (tournament variants, paper-only): scale the
            # ENTRY quantity BEFORE the risk check so limits bind on the size
            # actually traded. No-op for non-variant books / exits / mult=1.
            self._apply_tournament_lot_weight(signal, positions)

            # Risk check (includes liquidity gate via order book)
            # Reuse positions fetched above to avoid TOCTOU race
            result = self._risk_manager.check_signal(signal, positions=positions, orderbook=ob)
            # #2373: a DIRECT trip gate, independent of Layer 1's enforce flag. With the
            # operator override (enforce_kill_switch=False) Layer 1 does not run, and the
            # trip break this loop used to have was the only barrier on this chain. So a
            # tripped book still observes (it got here), and its approval becomes a refusal.
            if result.approved and self._risk_manager.kill_switch.is_triggered:
                result = RiskCheckResult(
                    approved=False,
                    signal=signal,
                    reason="Kill switch active (direct trip gate)",
                    layer="kill_switch",
                    original_quantity=signal.quantity,
                    kill_switch_active=True,
                )

            # Cache state-bound rejections so the next cycle short-circuits.
            # Excluded layers (kill_switch, liquidity) per the rationale above.
            if (
                not result.approved
                and result.layer
                and result.layer
                not in {
                    "kill_switch",
                    "liquidity",
                }
            ):
                self._signal_rejection_cache[(signal.contract_id, result.layer)] = (
                    _now + self._signal_rejection_cooldown_s
                )

            # Audit: log risk check result
            if self._audit is not None:
                try:
                    self._audit.log_risk_check(
                        signal,
                        result,
                        layer_details={"layer": result.layer, "reason": result.reason},
                    )
                except Exception:
                    logger.debug("Audit risk check log failed", exc_info=True)

            if self._trade_logger:
                self._trade_logger.log_signal(signal, result)

            if result.approved:
                self._signals_approved += 1
                # Persist trace_id in signal metadata for async fill callback
                if not signal.metadata:
                    signal.metadata = {}
                signal.metadata["trace_id"] = trace_id
                # Register signal for settlement pairing. Not a refused-contract
                # flatten (#2593/#2594): it has no probability, and overwriting the
                # entry here would hand the settlement of any remainder the exit's
                # placeholder as its predicted_prob. The entry it closes stays.
                if not is_refused_flatten(signal):
                    _entry = self._entry_attribution(signal)  # RSI S3: before the overwrite
                    self._signal_registry[signal.contract_id] = {
                        "model_prob": signal.model_prob,
                        "confidence": signal.confidence,
                        "side": signal.side.value,
                        "price_cents": signal.price_cents,
                        "edge_cents": signal.edge_cents,
                        "quantity": signal.quantity,
                        "strategy": signal.strategy,
                        "domain": getattr(signal, "domain", ""),
                        "metadata": getattr(signal, "metadata", {}),
                        "registered_at": datetime.now(UTC).isoformat(),
                    }
                    # Tournament rec publisher (no-op unless tournament_variant set).
                    # Stash request_id + model_id in the registry so the fill
                    # callback and the settlement bridge can attribute later.
                    rec_id = self._publish_tournament_rec(signal)
                    if rec_id:
                        signal.metadata["rec_request_id"] = rec_id
                        self._signal_registry[signal.contract_id]["rec_request_id"] = rec_id
                    if self._config.tournament_model_id:
                        # A θ-served signal is θ's (RSI S3); the book's own id otherwise.
                        self._signal_registry[signal.contract_id]["model_id"] = (
                            _served_model_id(signal) or self._config.tournament_model_id
                        )
                    self._keep_entry_attribution(signal.contract_id, _entry)
                # ADR-021 P1-1: mint provenance + record the open alpha-event
                # ledger row (NFL-only, fail-soft). ADR-023 P1b: crypto is the
                # end-of-cycle single-writer's job — suppress the mid-loop write so
                # the whole ladder shares ONE snapshot (single-writer, single-snapshot).
                if not self._crypto_records_end_of_cycle(signal):
                    self._record_alpha_prediction(signal)
                # NOTE: Signal metadata is modified below AFTER risk check approval.
                # This is a known issue (audit C18): the risk-checked parameters
                # may not match execution. Only metadata (execution_style) is
                # changed — core fields (price, quantity, side) are NOT mutated.

                # Maker/taker optimizer: recommend limit vs market
                if self._execution_alpha.maker_taker_optimizer is not None:
                    try:
                        spread = ob.spread_cents if ob and ob.spread_cents else 0
                        # Use fill probability model if available
                        fill_prob = 0.5
                        if self._execution_alpha.fill_probability_model is not None:
                            try:
                                fill_prob = self._execution_alpha.fill_probability_model.predict(
                                    spread_bps=float(spread) * 100.0,
                                    depth_ratio=1.0,
                                    mid_vol=0.01,
                                    size_pct=0.05,
                                    horizon_s=60.0,
                                )
                            except Exception:
                                pass  # Fall back to default 0.5
                        decision = self._execution_alpha.maker_taker_optimizer.recommend(
                            edge_cents=float(signal.edge_cents),
                            fill_prob=fill_prob,
                            spread_cents=float(spread),
                            edge_half_life_hours=2.0,
                        )
                        signal.metadata["maker_taker_style"] = decision.style
                        if decision.style == "maker" and "execution_style" not in signal.metadata:
                            signal.metadata["execution_style"] = "maker"
                            signal.metadata.setdefault(
                                "maker_max_wait_seconds",
                                60.0,
                            )
                    except Exception:
                        logger.debug("Maker/taker optimizer error", exc_info=True)

                # Execution ML selector: learned order type prediction
                _eml = self._execution_alpha.execution_ml
                if _eml is not None and _eml.is_fitted:
                    try:
                        ml_features = {
                            "spread_bps": (float(ob.spread_cents or 0) if ob else 0.0),
                            "hawkes_intensity": self.hawkes_intensity,
                            "vpin": (self._vpin_estimator.vpin if self._vpin_estimator else 0.0),
                            "edge_cents": float(signal.edge_cents),
                            "hour_of_day": float(
                                datetime.now(UTC).hour,
                            ),
                        }
                        predicted = _eml.predict(ml_features)
                        signal.metadata["execution_ml_style"] = predicted
                        if "execution_style" not in signal.metadata and predicted == "passive":
                            signal.metadata["execution_style"] = "maker"
                    except Exception:
                        logger.debug(
                            "Execution ML selector error",
                            exc_info=True,
                        )

                if self._foreign_contract_blocked(result.signal.contract_id):
                    continue
                if not self._trade_approval_check(result.signal):
                    continue
                order = await self._executor.submit_signal(result.signal)
                if order is None:
                    # Circuit breaker skipped this signal pre-submission — a
                    # legitimate no-op, not a failure. Skip to the next signal.
                    continue

                # Audit: log order sent
                if self._audit is not None:
                    try:
                        self._audit.log_order_sent(order, signal)
                    except Exception:
                        logger.debug("Audit order sent log failed", exc_info=True)

                self._cycle_signals.append(
                    {
                        "contract_id": signal.contract_id,
                        "side": signal.side.value,
                        "quantity": signal.quantity,
                        "price_cents": signal.price_cents,
                        "edge_cents": getattr(signal, "edge_cents", 0),
                        "model_prob": getattr(signal, "model_prob", None),
                        "approved": True,
                    }
                )
                if self._trade_logger:
                    self._trade_logger.log_order(
                        order.order_id,
                        signal.contract_id,
                        signal.side.value,
                        signal.price_cents,
                        signal.quantity,
                        signal.strategy,
                    )
            else:
                self._signals_blocked += 1
                self._cycle_signals.append(
                    {
                        "contract_id": signal.contract_id,
                        "side": signal.side.value,
                        "quantity": signal.quantity,
                        "price_cents": signal.price_cents,
                        "approved": False,
                        "reason": result.reason,
                    }
                )
                self._report_risk_breach(result, signal.contract_id)

    # ------------------------------------------------------------------
    # Tournament rec publisher (LiveTraderConfig.tournament_variant)
    # ------------------------------------------------------------------

    def _tracked_order_count(self) -> int:
        """Open tracked-order count for kill-switch trip context (telemetry-only).

        Fail-soft to 0 — mirrors the reconciliation-escalation site's pattern;
        a snapshot must never crash the equity-update path.
        """
        try:
            return len(self._executor.snapshot_tracked_orders() or [])
        except Exception:
            return 0

    def _publish_tournament_rec(self, signal: Signal) -> str | None:
        """Publish a pending TradeRecommendation tagged with the tournament variant.

        Returns the rec request_id on success, None when tournament mode
        is off or publishing fails. The id is stored in signal.metadata
        + signal_registry so the fill callback and settlement path can
        mark the same rec across the lifecycle:

            signal-approval → pending
            fill            → filled (broker_order_id, fill_price)
            settlement      → filled (realized_pnl_cents)
        """
        variant = self._config.tournament_variant
        if not variant:
            return None
        try:
            from sibyl.monitoring.recommendations import (
                TradeRecommendation,
                publish_recommendation,
            )

            # Effective Thompson lot multiplier (scaled/original — rounding-
            # true), from the _apply_tournament_lot_weight stamp. The ranker
            # divides this rec's realized PnL by it to recover unit-size
            # ("shadow") ranking metrics. An UNSTAMPED signal is genuinely
            # unscaled by construction — the stamp and the quantity mutation
            # are atomic in _apply_tournament_lot_weight (stamp written first,
            # same object, same pipeline) — so eff_mult=1.0 here is exact,
            # never a lost-stamp guess.
            meta = signal.metadata or {}
            orig_qty = meta.get("pre_lot_weight_quantity")
            eff_mult = (
                float(signal.quantity) / float(orig_qty)
                if isinstance(orig_qty, (int, float)) and orig_qty > 0
                else 1.0
            )
            rec = TradeRecommendation.create(
                strategy=variant,
                ticker=signal.contract_id,
                side=signal.side.value,
                qty=float(signal.quantity),
                est_price=float(signal.price_cents) / 100.0,
                reason=(
                    f"tournament:{variant} edge={signal.edge_cents}¢ prob={signal.model_prob:.3f}"
                ),
                confidence=float(signal.confidence),
                risk_cents=0,
                lot_mult=eff_mult,
            )
            publish_recommendation(rec)
            return rec.request_id
        except Exception:
            logger.warning(
                "Failed to publish tournament rec for %s",
                signal.contract_id,
                exc_info=True,
            )
            return None

    # Thompson lot-weighting — the CONSUMER side of trading/tournament_bandit
    # (SSL #3). The nightly ranker Thompson-weights the variant leaderboard
    # into data/tournament/allocation_weights.json; these two methods close
    # the previously-severed wire by scaling a variant's ENTRY quantities so
    # winners trade more lots and laggards fewer (floored, never zero).
    # ------------------------------------------------------------------

    _LOT_WEIGHT_TTL_S = 300.0

    def _tournament_lot_multiplier(self) -> float:
        """Current Thompson lot multiplier for this tournament variant.

        Applies ONLY when this trader is a tournament variant
        (``tournament_variant`` set) AND running in paper mode — a live-mode
        book never scales off the weights file, even if misconfigured with a
        variant name. Degrades to 1.0 (the legacy uniform behavior) on: the
        ``SIBYL_TOURNAMENT_LOT_WEIGHTS_DISABLE=1`` kill env, a missing/corrupt
        weights file, an unlisted variant, or any read error. The file changes
        nightly; the read is TTL-cached (300s, monotonic).

        Posterior honesty (panel-reviewed, stated precisely): the ranker's
        weights derive from 30d Sharpe and fill COUNT (``n_filled`` increments
        once per fill, not per contract — tournament_leaderboard.py), so the
        confidence term is scale-clean and Sharpe is invariant under any FIXED
        multiplier. Two residual contaminations are accepted and documented,
        not hidden: (a) the multiplier changes nightly, so a 30d window mixes
        leverage regimes — Sharpe is only approximately scale-invariant across
        regime changes; (b) the leaderboard's ``realized_30d_cents`` TIEBREAKER
        is scale-dependent (tiebreaker only). The stamped
        ``tournament_lot_mult`` metadata enables a future ranker-side
        normalization (divide per-fill PnL by the multiplier active at fill).
        """
        import os

        variant = self._config.tournament_variant
        if not variant or self._config.mode != "paper":
            return 1.0
        if os.environ.get("SIBYL_TOURNAMENT_LOT_WEIGHTS_DISABLE") == "1":
            return 1.0
        now = time.monotonic()
        cached: tuple[float, float] | None = getattr(self, "_lot_mult_cache", None)
        if cached is not None and (now - cached[0]) < self._LOT_WEIGHT_TTL_S:
            return cached[1]
        try:
            from sibyl.trading.tournament_bandit import lot_multiplier_for

            mult = float(lot_multiplier_for(variant))
        except Exception:
            # Fail-soft to 1.0 but do NOT cache the failure — a transient
            # read error must not mute the weights for a full TTL; the next
            # signal retries (one local file read, trivial).
            logger.debug("tournament lot-multiplier read failed; using 1.0", exc_info=True)
            return 1.0
        self._lot_mult_cache = (now, mult)
        return mult

    def _apply_tournament_lot_weight(self, signal: Signal, positions: list | None) -> None:
        """Scale an ENTRY signal's quantity by the Thompson lot multiplier.

        Mutates ``signal.quantity`` in place BEFORE the risk check, so
        position limits / exposure caps bind on the size actually traded.
        Exits are never scaled — an opposite-side signal against a held
        position must close the REAL position, not today's multiple of it
        (same exemption predicate as the quote-quality / mid-band gates).
        Floors at 1 contract so a laggard variant keeps trading enough to
        generate ranking signal (the bandit's exploration floor). Stamps the
        multiplier + original quantity into ``signal.metadata`` for
        attribution.
        """
        qty = int(getattr(signal, "quantity", 0) or 0)
        if qty <= 0:
            return
        # Idempotency: a signal is scaled at most once, even if it ever
        # traversed both pipelines or a retry path (metadata stamp = applied).
        if signal.metadata and "tournament_lot_mult" in signal.metadata:
            return
        # A side-less signal is unclassifiable as entry-vs-exit — never scale
        # a malformed signal (unscaled is the safe direction).
        signal_side = getattr(signal, "side", None)
        if signal_side is None:
            return
        mult = self._tournament_lot_multiplier()
        if mult == 1.0:
            return
        # Exit exemption: opposite-side signal against a held position (the
        # _quote_quality_rejects / mid-band predicate, kept in lockstep;
        # positions are side-based with positive quantity in this codebase).
        # NOTE: a reversal/flip order (opposite-side qty > held) is therefore
        # treated as an unscaled exit in full — accepted: the roster's
        # directional strategies emit entries and position-reducing exits,
        # never flips.
        for pos in positions or []:
            if (
                getattr(pos, "contract_id", None) == signal.contract_id
                and getattr(pos, "quantity", 0) > 0
                and getattr(pos, "side", None) is not None
                and getattr(pos, "side", None) != signal_side
            ):
                return
        # Stamp BEFORE the rounding no-op check, so attribution can always
        # distinguish "mult was 1.0" from "mult applied but rounding/floor ate
        # it" (panel consensus). The floor also means a 1-lot signal is never
        # shrunk — the bandit's 0.25x floor is intentionally defeated at the
        # smallest size (exploration beats precision there).
        scaled = max(1, round(qty * mult))
        if not signal.metadata:
            signal.metadata = {}
        signal.metadata["tournament_lot_mult"] = round(mult, 4)
        signal.metadata["pre_lot_weight_quantity"] = qty
        if scaled == qty:
            return
        signal.quantity = scaled
        logger.info(
            "tournament lot-weight: %s qty %d -> %d (mult %.2f, variant %s)",
            signal.contract_id,
            qty,
            scaled,
            mult,
            self._config.tournament_variant,
        )

    def _write_validator_outcome_row(
        self,
        *,
        contract_id: str,
        domain: str,
        model_id: str,
        outcome_yes: bool,
        realized_pnl_cents: int,
        sig_data: dict[str, Any],
    ) -> None:
        """Write a synthetic validator-outcome row for binary-domain tournament scoring.

        Mirrors ``trading/validator_outcome_ledger._build_outcome_row`` so
        ``research.tournament.score_round_for_binary_challenger`` consumes
        it without scorer changes. Pre-fix (2026-05-23): the only
        producers of validator_outcomes.jsonl were the cohort runners
        and the optional ClaudeSignalValidator path; LiveTrader signals
        never landed in the file, so every binary tournament round
        returned ic=None.
        """
        import json as _json
        from pathlib import Path as _Path

        from sibyl.trading.validator_outcome_ledger import compute_yes_prob, normalize_side

        out_path = _Path("data/validator_outcomes.jsonl")
        side = str(sig_data.get("side", "yes")).lower()
        outcome_correct = (("yes" in side) and outcome_yes) or (("no" in side) and not outcome_yes)
        now_iso = datetime.now(UTC).isoformat()
        row = {
            "decided_at": now_iso,
            "settled_at": now_iso,
            "contract_id": contract_id,
            "domain": domain,
            "model_id": model_id,
            "decision": "approve",
            "decision_confidence": float(sig_data.get("confidence", 0.0)),
            "decision_reasoning": "auto:settlement_bridge",
            "suggested_quantity": int(sig_data.get("quantity", 0) or 0),
            "signal_quantity": int(sig_data.get("quantity", 0) or 0),
            "signal_predicted_prob": float(sig_data.get("model_prob", 0.0) or 0.0),
            # ADR-021 #24 (YES-prob coherence): the traded side + the calibrated
            # P(YES). signal_predicted_prob above is SIDE-RELATIVE — the
            # fail-closed scorers (score_round_for_binary_challenger,
            # _crypto_paired_comparison) read yes_prob only.
            "side": normalize_side(side),
            "actual_outcome_yes": bool(outcome_yes),
            "outcome_correct": outcome_correct,
            "realized_pnl_cents": int(realized_pnl_cents),
            "from_cache": False,
        }
        yes_prob = compute_yes_prob(
            sig_data.get("model_prob"),
            side,
            (sig_data.get("metadata") or {}).get("forecast_prob"),
        )
        if yes_prob is not None:
            row["yes_prob"] = yes_prob
        # Locked append: data/validator_outcomes.jsonl is the SETTLEMENTS sink's
        # sibling — written concurrently by all 5 paper daemons (and cohort
        # runners per the bridge docstring), so it has the same >PIPE_BUF
        # cross-process interleave exposure. Use the same flock helper (handles
        # mkdir + fail-soft).
        _append_jsonl_locked(out_path, _json.dumps(row, default=str) + "\n")

    # ------------------------------------------------------------------
    # Fill handling
    # ------------------------------------------------------------------

    def _infer_side_from_contract(self, contract_id: str, domain: str) -> str | None:
        """Best-effort recovery of trade side when sig_data lost it.

        Returns the inferred ``Side`` value (string from the StrEnum) for
        Kalshi-style binary prediction-market contracts, where the
        dominant pattern is "buy the YES side of one contract" and a
        position with missing ``side`` field is overwhelmingly a YES
        position. Returns None when the inference isn't safe — caller
        will skip publishing rather than risk a corrupt SettlementEvent.

        This is the post-`sig_data` fallback for audit 2026-05-24 §1.3.
        The function intentionally takes the conservative path:

        - Binary-market domains (nfl, mlb, nhl, weather, economics, crypto
          when traded on Kalshi) → default to ``"yes"``.
        - Equities → default to ``"buy"`` (sig_data being absent for
          equities is rarer because the Festina path persists per-order
          metadata; default is for completeness).
        - Anything else (futures, options, unknown) → return None and
          let the caller skip publish + warn.
        """
        if not contract_id or not domain:
            return None
        binary_kalshi_domains = {
            "nfl",
            "mlb",
            "nhl",
            "weather",
            "economics",
            "crypto",
        }
        if domain in binary_kalshi_domains and contract_id.startswith("KX"):
            return "yes"
        if domain == "equities":
            return "buy"
        return None

    def _trade_approval_check(self, signal: Signal) -> bool:
        """Run the TRADE approval gate; return True if the order should
        proceed, False if it must be skipped.

        Mode dispatch lives inside the gate itself — this caller only
        cares about the boolean. Failures from the gate (PG outage,
        chat_actions hiccup) MUST NOT block the trader; in that case we
        log + proceed. This is consistent with the rest of the
        chat_actions surface: substrate availability never gates the
        actual decision path.
        """
        gate = self._approval_gate
        if gate is None:
            return True
        denied_cls = getattr(self, "_approval_denied_cls", None)
        # Estimate notional from signal. Prices are cents (cf. CLAUDE.md
        # "All monetary values in cents") so dollars = (price_cents *
        # quantity) / 100.
        try:
            price_cents = float(getattr(signal, "price_cents", 0) or 0)
            qty = float(getattr(signal, "quantity", 0) or 0)
            notional_usd = max(0.0, (price_cents * qty) / 100.0)
        except (TypeError, ValueError):
            notional_usd = 0.0
        side = getattr(signal, "side", None)
        if side is None:
            side_str = ""
        elif hasattr(side, "value"):
            side_str = str(side.value)
        else:
            side_str = str(side)
        try:
            gate.check(
                notional_usd=notional_usd,
                ticker=getattr(signal, "contract_id", "?"),
                side=side_str,
                extra={
                    "strategy": getattr(signal, "strategy", ""),
                    "domain": getattr(signal, "domain", ""),
                    "edge_cents": getattr(signal, "edge_cents", None),
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001
            if denied_cls is not None and isinstance(exc, denied_cls):
                logger.warning(
                    "trade-approval skipped order: ticker=%s notional=$%.2f (%s)",
                    getattr(signal, "contract_id", "?"),
                    notional_usd,
                    exc,
                )
                return False
            # Substrate hiccup — proceed but log.
            logger.warning(
                "trade-approval gate raised non-denial (%s); proceeding",
                exc,
            )
            return True

    def _on_sweep_fill(self, fill: Any, order: Order) -> None:
        """Record a resting-order sweep fill from the paper client.

        Registered via ``PaperMarketClient.set_fill_listener`` (hasattr-gated
        in ``__init__``). Sweep fills happen INSIDE the client on
        ``update_quote``/``set_price`` — there is no executor Order round-trip,
        so ``_on_fill_callback`` never fires for them. Before this hook those
        fills silently diverged the client book from the tracker (2026-07-11
        crypto phantom-flip incident: client no×900 vs tracker no×100 → exit
        sized from the inflated client quantity → PnLTracker flip branch minted
        134,100¢ of phantom residuals and false-tripped the drawdown gate).

        Mirrors the core bookkeeping of ``_on_fill_callback``: fill-id dedup,
        ``record_fill``, shadow-ledger append, positions-dirty flag. Signal-
        context extras (VPIN, alpha stamping) don't apply — a sweep fill has no
        signal in scope; its signal-side accounting happened at placement.
        """
        # Dedup key: fill_id is uuid4 from the paper client; if it is ever
        # absent, fall back to a composite instead of the collapsing "sweep:"
        # (an empty-key collapse would silently drop every later sweep fill —
        # the incident's failure mode wearing a different hat).
        fill_id = getattr(fill, "fill_id", None)
        fill_key = (
            f"sweep:{fill_id}"
            if fill_id
            else f"sweep:{getattr(order, 'order_id', '?')}:{getattr(order, 'filled_quantity', 0)}"
        )
        processed = getattr(self, "_processed_fill_ids", None)
        if processed is None:
            self._processed_fill_ids = set()
            processed = self._processed_fill_ids
        if fill_key in processed:
            return
        processed.add(fill_key)
        # Same bounded-cache prune as _on_fill_callback — a sweep-only book
        # (no placement fills) must not grow the shared set unboundedly.
        max_cache = getattr(self, "_max_fill_id_cache", 10_000)
        if len(processed) > max_cache:
            ordered = list(processed)
            self._processed_fill_ids = set(ordered[max_cache // 2 :])

        try:
            self._pnl_tracker.record_fill(
                fill.contract_id,
                fill.side,
                fill.price_cents,
                fill.quantity,
                fee_cents=getattr(fill, "fee_cents", 0),
            )
        except Exception:
            # Panel-mandated containment (PR #1267 review): the client book has
            # ALREADY committed this fill — a failed mirror means the ledger is
            # diverged RIGHT NOW, which is the incident class itself. A log
            # line does not stop trading against a poisoned tracker; the kill
            # switch does. (A bare re-raise would vanish into the quote path's
            # own fail-soft catches at debug level — strictly worse.)
            logger.critical(
                "sweep-fill mirror FAILED for %s on %s — client book and PnL ledger "
                "are now DIVERGED; tripping kill switch",
                fill_key,
                fill.contract_id,
                exc_info=True,
            )
            try:
                self._risk_manager.kill_switch.trigger(
                    "sweep-fill ledger mirror failed — client/tracker divergence"
                )
            except Exception:
                logger.critical("kill-switch trigger failed after mirror failure", exc_info=True)
            return
        # Shadow paper-ledger producer (ADR-013) — same append the placement
        # path does, so the fold reconciles sweep fills too. Quantity passed
        # EXPLICITLY (fill.quantity, the increment) — order.filled_quantity is
        # cumulative and would fold-diverge if partial fills ever land.
        self._shadow_ledger_fill(order, fill.price_cents, quantity=fill.quantity)
        self._positions_dirty = True
        logger.info(
            "sweep fill recorded: %s %s %dx @%d¢ (resting order %s) — tracker mirrored",
            fill.side.value if hasattr(fill.side, "value") else fill.side,
            fill.contract_id,
            fill.quantity,
            fill.price_cents,
            getattr(order, "order_id", "?")[:8],
        )

    def _on_fill_callback(self, order: Order, signal: Signal) -> None:
        """Sync callback from executor on fill events.

        Updates PnL, drawdown monitor, kill switch, and notifies strategy.
        Deduplicates by order_id to prevent double-counted P&L.

        H10 limitation: If the kill switch triggers in this callback (via
        update_equity), orders already in-flight (submitted but not yet
        filled) will NOT be cancelled here. Cancellation happens at the
        start of the next poll cycle when ``_handle_kill_switch()`` runs.
        In fast markets, this may result in additional fills after the kill
        switch triggers.

        H14 limitation: This callback runs synchronously within the executor's
        fill notification path. If multiple fills arrive concurrently (e.g.,
        from websocket), they are processed sequentially due to the GIL and
        the dedup guard, but ordering of PnL updates is not guaranteed to
        match exchange fill ordering.
        """
        # Dedup: skip if we already processed this fill
        fill_key = f"{getattr(order, 'order_id', '')}:{getattr(order, 'filled_quantity', 0)}"
        processed = getattr(self, "_processed_fill_ids", None)
        if processed is None:
            self._processed_fill_ids = set()
            processed = self._processed_fill_ids
        if fill_key in processed:
            logger.debug("Skipping duplicate fill callback for %s", order.order_id[:8])
            return
        processed.add(fill_key)
        # Prevent unbounded growth of dedup cache.
        # Use insertion order (Python 3.7+ dicts/sets preserve it) but convert
        # to list for safe slicing — keep the NEWEST half (audit C17: was random).
        max_cache = getattr(self, "_max_fill_id_cache", 10_000)
        if len(processed) > max_cache:
            ordered = list(processed)  # insertion order preserved in Python 3.7+
            keep_newest = ordered[max_cache // 2 :]  # drop oldest half
            self._processed_fill_ids = set(keep_newest)

        # Re-bind trace context from signal metadata (async boundary)
        fill_trace_id = (signal.metadata or {}).get("trace_id", "")
        if fill_trace_id:
            structlog.contextvars.bind_contextvars(
                trace_id=fill_trace_id,
                contract_id=order.contract_id,
            )

        # Update PnL
        fill_price = order.avg_fill_price_cents or order.price_cents
        self._pnl_tracker.record_fill(
            order.contract_id,
            order.side,
            fill_price,
            order.filled_quantity,
            fee_cents=getattr(order, "fee_cents", 0),
        )
        # Shadow paper-ledger producer (ADR-013 phase 2, off by default).
        # Appends the same fill to the append-only event log so a fold can be
        # validated against the live tracker before any cutover. Fail-soft +
        # flag-gated — never affects the trading path.
        self._shadow_ledger_fill(order, fill_price)
        # Broker positions just changed — flag so the next _poll_cycle
        # iteration re-fetches positions before evaluating the next
        # contract.
        self._positions_dirty = True

        # Feed VPIN estimator with fill data (map yes/no → buy/sell).
        # BVC classification needs price_change from PriceHistoryTracker.
        if self._vpin_estimator is not None:
            side_val = getattr(order.side, "value", str(order.side))
            vpin_side = "sell" if side_val in ("sell", "no") else "buy"
            price_change = 0.0
            if self._price_history is not None:
                price_change = self._price_history.last_price_change(
                    order.contract_id,
                )
            self._vpin_estimator.update(
                price_cents=fill_price,
                volume=order.filled_quantity,
                side=vpin_side,
                price_change=price_change,
            )

        # Feed Hawkes estimator with fill timestamp
        if self._execution_alpha.hawkes_estimator is not None:
            try:
                import time as _time

                self._execution_alpha.hawkes_estimator.update(t=_time.monotonic())
            except Exception:
                logger.debug("Hawkes estimator update error", exc_info=True)

        # Update kill switch equity and position limit bankroll.
        # positions_open/orders_open: trip context (trip-706 class), telemetry-only.
        equity = self._pnl_tracker.total_equity_cents
        ks_event = self._risk_manager.update_equity(
            equity,
            positions_open=len(self._pnl_tracker.open_position_ids),
            orders_open=self._tracked_order_count(),
        )
        self._risk_manager.update_bankroll(equity)
        self._strategy.update_bankroll(equity)

        # Update drawdown monitor
        if self._drawdown_monitor:
            self._drawdown_monitor.record_equity(equity)

        # Audit: log fill
        if self._audit is not None:
            try:
                self._audit.log_order_fill(order, signal, fill_price, order.filled_quantity)
            except Exception:
                logger.debug("Audit order fill log failed", exc_info=True)

        # Tournament rec lifecycle: mark filled at broker confirmation.
        # No-op when tournament_variant is empty or the rec wasn't tagged
        # (cycle-signal paths without rec_request_id). The settlement
        # path later updates the same rec with realized_pnl_cents.
        rec_id = (signal.metadata or {}).get("rec_request_id")
        if rec_id:
            try:
                from sibyl.monitoring.recommendations import RecommendationQueue

                RecommendationQueue().mark(
                    rec_id,
                    "filled",
                    broker_order_id=getattr(order, "order_id", ""),
                    fill_price=float(fill_price) / 100.0,
                    fill_qty=float(order.filled_quantity),
                )
            except Exception:
                logger.debug("Tournament rec mark(filled) failed", exc_info=True)

        # Log
        if self._trade_logger:
            self._trade_logger.log_fill(
                order.contract_id,
                order.side.value,
                fill_price,
                order.filled_quantity,
            )

        # Alert
        if self._alert_manager:
            self._alert_manager.alert_fill(
                order.contract_id,
                order.side.value,
                fill_price,
                order.filled_quantity,
            )

        # Save checkpoint after fill (includes kill switch + drawdown state)
        try:
            self._save_full_checkpoint()
        except Exception:
            logger.warning("Failed to save checkpoint after fill", exc_info=True)

        # Notify strategy (fire-and-forget async)
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(
                self._strategy.on_fill(
                    order.contract_id,
                    order.side.value,
                    fill_price,
                    order.filled_quantity,
                )
            )
            task.add_done_callback(self._on_fill_task_done)
        except RuntimeError:
            pass  # No running loop (in tests)

        # Handle kill switch if triggered
        if ks_event:
            # Audit: log kill switch from fill callback
            if self._audit is not None:
                try:
                    self._audit.log_kill_switch(
                        reason=ks_event.reason,
                        equity_cents=ks_event.equity_at_trigger_cents,
                        trigger_value=ks_event.trigger_value,
                    )
                except Exception:
                    logger.debug("Audit kill switch log failed", exc_info=True)

            if self._trade_logger:
                self._trade_logger.log_kill_switch(ks_event)
            if self._alert_manager:
                self._alert_manager.alert_kill_switch(
                    ks_event.reason, ks_event.equity_at_trigger_cents
                )
            self._running = False
            # Cancel running background tasks so the main loop exits promptly
            for t in self._tasks:
                t.cancel()

    @property
    def hawkes_intensity(self) -> float:
        """Current Hawkes process intensity (0.0 if estimator not configured)."""
        if self._execution_alpha.hawkes_estimator is None:
            return 0.0
        try:
            import time as _time

            intensity = self._execution_alpha.hawkes_estimator.current_intensity(
                t=_time.monotonic(),
            )
            return float(intensity)
        except Exception:
            return 0.0

    @staticmethod
    def _on_fill_task_done(task: asyncio.Task) -> None:  # type: ignore[type-arg]
        """Log exceptions from fire-and-forget on_fill tasks."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Strategy on_fill callback failed", exc_info=exc)

    # ------------------------------------------------------------------
    # Background tasks
    # ------------------------------------------------------------------

    # Hard ceiling on how long a single poll cycle may run before the
    # watchdog heartbeat withholds its ping (letting systemd SIGABRT a
    # genuinely wedged cycle). Generous vs the slowest observed equities
    # cycle (~41s with Alpaca rate-limit backoff) so normal operation never
    # trips it, but far below any sane WatchdogSec so a real hang is caught.
    _WATCHDOG_MAX_CYCLE_SECONDS: float = 600.0

    @staticmethod
    def _watchdog_usec() -> int:
        """systemd's WatchdogSec for this unit, in microseconds (0 if unset).

        systemd exports ``WATCHDOG_USEC`` (and ``WATCHDOG_PID`` on newer
        versions) into the service environment when ``WatchdogSec=`` is
        configured. Returns 0 when not running under a watchdog-enabled unit
        (manual runs, tests, units without WatchdogSec) so the heartbeat loop
        is simply never started.
        """
        import os

        raw = os.environ.get("WATCHDOG_USEC", "").strip()
        if not raw:
            return 0
        try:
            usec = int(raw)
        except ValueError:
            return 0
        # WATCHDOG_PID, when present, scopes the watchdog to a specific PID —
        # honor it so a heartbeat from a forked child doesn't count.
        wd_pid = os.environ.get("WATCHDOG_PID", "").strip()
        if wd_pid and wd_pid != str(os.getpid()):
            return 0
        return max(0, usec)

    async def _watchdog_heartbeat_loop(self) -> None:
        """Feed the systemd watchdog on its own clock, not the poll cadence.

        Pings ``WATCHDOG=1`` every ``WATCHDOG_USEC / 2`` (the conventional
        half-interval safety margin), independent of
        ``poll_interval_seconds``. This is what lets a daily-cadence trader
        (equities, ``poll_interval=86400``) coexist with a 30-min
        ``WatchdogSec`` — the old per-cycle ping inside ``run()`` could only
        fire once a day, so systemd SIGABRT'd the process ~48×/day.

        Liveness is *gated on cycle progress*, so the watchdog keeps its real
        meaning: if a single poll cycle has been in-flight longer than
        ``_WATCHDOG_MAX_CYCLE_SECONDS``, the ping is withheld and systemd
        restarts the wedged process. An idle trader between daily polls
        (no cycle in flight) is healthy and keeps pinging.
        """
        usec = self._watchdog_usec()
        if usec <= 0 or not self._sd_notify:
            return
        # Half-interval, floored at 1s so tiny test/edge configs still tick.
        interval_s = max(1.0, (usec / 1_000_000.0) / 2.0)
        logger.info(
            "watchdog heartbeat loop started (WatchdogSec=%.0fs, ping every %.0fs)",
            usec / 1_000_000.0,
            interval_s,
        )
        while self._running:
            try:
                await asyncio.sleep(interval_s)
                if not self._running:
                    break
                in_flight = self._cycle_start_monotonic
                if in_flight is not None:
                    elapsed = time.monotonic() - in_flight
                    if elapsed > self._WATCHDOG_MAX_CYCLE_SECONDS:
                        # Wedged cycle — withhold the ping so systemd restarts
                        # us. Log loudly; this is a real fault, not idle time.
                        logger.error(
                            "watchdog: poll cycle in-flight %.0fs > %.0fs ceiling — "
                            "withholding WATCHDOG=1 to force systemd restart",
                            elapsed,
                            self._WATCHDOG_MAX_CYCLE_SECONDS,
                        )
                        continue
                self._sd_notify("WATCHDOG=1")
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("watchdog heartbeat tick failed", exc_info=True)

    async def _equity_snapshot_loop(self) -> None:
        """Periodic equity recording for monitoring."""
        while self._running:
            try:
                await asyncio.sleep(self._config.equity_snapshot_interval_seconds)
                if not self._running:
                    break

                equity = self._pnl_tracker.total_equity_cents
                if self._drawdown_monitor:
                    self._drawdown_monitor.record_equity(equity)
                if self._trade_logger:
                    self._trade_logger.log_equity_snapshot(
                        equity,
                        self._pnl_tracker.realized_pnl_cents,
                        self._pnl_tracker.unrealized_pnl_cents,
                        self._pnl_tracker.trade_count,
                    )
                # Periodic checkpoint (PnL + kill switch + drawdown)
                try:
                    self._save_full_checkpoint()
                except Exception:
                    logger.warning("Periodic checkpoint save failed", exc_info=True)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Equity snapshot error", exc_info=True)

    async def _stress_floor_loop(self) -> None:
        """Periodic Student-t copula CVaR stress-floor refit (workstream 3, dark).

        Only launched when ``SIBYL_CVAR_STRESS_FLOOR`` is truthy (cadence from
        ``SIBYL_CVAR_STRESS_FLOOR_INTERVAL_S``, default 600s). Builds a
        cross-asset basket returns matrix from the equities price store and
        refits the CVaR gate's stress floor on a slow cadence — an R copula fit
        is serialized through the warm worker, so this runs as a DEDICATED loop
        (a slow fit can never stall equity checkpointing). Fail-soft end to end:
        the floor only ever tightens the gate (``check`` uses
        ``max(historical, floor)``); any data/R fault leaves the floor unchanged.
        """
        import os as _os

        try:
            interval = int(_os.environ.get("SIBYL_CVAR_STRESS_FLOOR_INTERVAL_S", "600"))
        except ValueError:
            interval = 600
        if self._risk_manager is None or not hasattr(self._risk_manager, "refit_cvar_stress_floor"):
            return
        data_dir = _os.path.join(_os.environ.get("SIBYL_DATA_DIR", "data"), "equities")
        while self._running:
            try:
                await asyncio.sleep(interval)
                if not self._running:
                    break
                from sibyl.risk.stress_scenarios import build_basket_returns_matrix

                built = build_basket_returns_matrix(data_dir=data_dir)
                if built is None:
                    continue  # price store empty (off-gmk) → leave the floor as-is
                returns, names = built
                # weights keyed in column order (refit applies them positionally)
                weights = {name: 1.0 / len(names) for name in names}
                floor = self._risk_manager.refit_cvar_stress_floor(returns, weights)
                logger.info("CVaR stress floor refit: %s cents (basket=%s)", floor, names)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("stress floor refit tick failed", exc_info=True)

    async def _reconciliation_loop(self) -> None:
        """Periodic position verification against exchange."""
        while self._running:
            try:
                await asyncio.sleep(self._config.reconciliation_interval_seconds)
                if not self._running:
                    break

                if self._reconciler is not None:
                    auto_fix = getattr(
                        self._config,
                        "reconciliation_auto_fix",
                        False,
                    )
                    # Refresh local-side snapshot from PnL tracker so
                    # balance drift is measured against CURRENT internal
                    # cash, not the bankroll frozen at startup. Without
                    # this every reconciliation reports a stale-vs-live
                    # mismatch and three in a row trip the kill switch.
                    #
                    # Positions get the same refresh treatment as of P1-C
                    # (2026-05-15): without `positions=...`, the
                    # reconciler's ``_local_positions`` is empty,
                    # ``_check_positions`` sees every broker position as
                    # "Missing position" critical, and the same 3-round
                    # trip pattern fires. Symmetric fix to the balance
                    # refresh above.
                    if hasattr(self._reconciler, "update_local_state"):
                        try:
                            self._reconciler.update_local_state(
                                balance_cents=self._pnl_tracker.summary().get("cash_cents"),
                                positions=self._pnl_tracker.open_positions,
                            )
                        except Exception:
                            logger.debug(
                                "Reconciler local-state refresh failed",
                                exc_info=True,
                            )
                    # D10: read OCaml DX positions and feed both the risk manager
                    # (consolidated exposure) and the reconciler (surface DX drift
                    # as a discrepancy). No-op when DXBridge isn't configured
                    # (_dx_bridge is None — the default).
                    if self._dx_bridge is not None:
                        try:
                            dx_ledger = self._dx_bridge.read_positions()
                            if dx_ledger is not None:
                                from sibyl.markets.base import Position as _Pos
                                from sibyl.markets.base import Side as _Side

                                dx_mkt_positions: list[_Pos] = []
                                for entry in dx_ledger.positions:
                                    try:
                                        dx_mkt_positions.append(
                                            _Pos(
                                                contract_id=entry.instrument,
                                                side=_Side.BUY,  # OCaml long positions
                                                quantity=abs(int(entry.quantity)),
                                                avg_entry_cents=int(entry.avg_price_cents),
                                                domain="dx",
                                                asset_class=entry.asset_class or "",
                                            )
                                        )
                                    except Exception:
                                        logger.debug(
                                            "DX position entry conversion failed: %r",
                                            entry,
                                        )
                                self._risk_manager.update_external_positions(dx_mkt_positions)
                            else:
                                # No file yet — clear stale external positions so the
                                # risk manager doesn't hold OCaml state across a DX
                                # restart that hasn't written.
                                self._risk_manager.update_external_positions([])
                            if hasattr(self._reconciler, "update_dx_positions"):
                                self._reconciler.update_dx_positions(dx_ledger)
                        except Exception:
                            logger.debug("DX position read/refresh failed", exc_info=True)
                    report = await self._reconciler.run(
                        auto_fix=auto_fix,
                    )
                    logger.info(
                        "Reconciliation: %s (%d discrepancies)",
                        "CLEAN" if report.clean else "ISSUES",
                        len(report.discrepancies),
                    )
                    # Escalation tracking
                    if report.critical_count > 0:
                        # Empty-book guard (2026-05-26): when the local book is
                        # truly empty (positions=0 AND orders=0), the
                        # reconciliation ratio computation reliably reports a
                        # 300%/300% mismatch even though there's nothing real
                        # to reconcile against. 16+ benign trips of this shape
                        # since 2026-05-14 across crypto/futures/nhl/mlb
                        # (see project_reconciliation_escalation_noise memory
                        # and the 2026-05-26 crypto trip postmortem at
                        # data/kill_switch_investigations/298.response.md).
                        # Track the cycle but never escalate to a kill switch
                        # on an empty book — there's no broker drift to detect.
                        n_local_positions = len(self._pnl_tracker.open_positions or [])
                        try:
                            n_tracked_orders = len(self._executor.snapshot_tracked_orders() or [])
                        except Exception:  # noqa: BLE001 — executor may not implement on all clients
                            n_tracked_orders = 0
                        if n_local_positions == 0 and n_tracked_orders == 0:
                            logger.info(
                                "Reconciliation: %d critical discrepancies but "
                                "local book is empty (positions=0, orders=0) — "
                                "known arithmetic false-positive, resetting "
                                "escalation counter (was %d).",
                                report.critical_count,
                                self._consecutive_recon_critical,
                            )
                            self._consecutive_recon_critical = 0
                            # Skip the rest of the escalation/alert path.
                            # Fall through to the post-block code (no else).
                        else:
                            self._consecutive_recon_critical += 1
                            threshold = getattr(
                                self._config,
                                "reconciliation_escalation_threshold",
                                3,
                            )
                            # Paper-mode guard (trip 706, 2026-06-11): in paper
                            # mode the reconciler compares the PnLTracker view
                            # against the PaperMarketClient view — two
                            # representations of the same paper positions that
                            # are never kept in lockstep (the same rationale as
                            # reconcile_balance=not paper, reconciliation.py
                            # 160-171). A persistent position/fill discrepancy
                            # here is NOT real broker drift, so it must not trip
                            # the kill switch. The empty-book guard above only
                            # catches positions==0 AND orders==0; this catches
                            # the non-empty variant (trip 706 had positions_open=9).
                            # Real-loss protection still comes from the
                            # drawdown/daily_loss/CVaR layers. The counter and
                            # alert path below still run so the divergence stays
                            # visible to the operator.
                            paper_mode = self._config.mode == "paper"
                            if self._consecutive_recon_critical >= threshold and paper_mode:
                                logger.warning(
                                    "Reconciliation: %d consecutive critical rounds "
                                    "in PAPER mode — NOT tripping kill switch (no real "
                                    "broker to drift against). Likely paper-ledger "
                                    "divergence; surfaced for operator review.",
                                    self._consecutive_recon_critical,
                                )
                            elif self._consecutive_recon_critical >= threshold:
                                ks = self._risk_manager.kill_switch
                                if not ks.is_triggered:
                                    # Audit 2026-05-21 AU-3: bind a trace_id to
                                    # structlog contextvars so KillSwitch._persist_trip
                                    # picks it up and writes a non-null trace_id to
                                    # sibyl_events. Pre-fix: reconciliation_escalation
                                    # halts had trace_id=null in /api/portal/halts/active
                                    # while daily_loss halts had a populated trace_id.
                                    recon_trace_id = uuid.uuid4().hex[:12]
                                    structlog.contextvars.bind_contextvars(
                                        trace_id=recon_trace_id,
                                    )
                                    logger.error(
                                        "Reconciliation: %d consecutive critical "
                                        "rounds — triggering kill switch",
                                        self._consecutive_recon_critical,
                                    )
                                    # M11: Uses private _trigger() because manual_trigger()
                                    # doesn't accept value/threshold for audit logging.
                                    # TODO: Add public trigger_with_context() to KillSwitch.
                                    ks_event = ks._trigger(
                                        reason="reconciliation_escalation",
                                        value=float(self._consecutive_recon_critical),
                                        threshold=float(threshold),
                                        positions_open=n_local_positions,
                                        orders_open=n_tracked_orders,
                                    )
                                    await self._handle_kill_switch(ks_event)
                                else:
                                    # Already halted; the discrepancy is persistent.
                                    # Log at info-level so the operator can still see
                                    # cycle progress without the misleading
                                    # "triggering kill switch" spam (audit 2026-05-21
                                    # AU-1: paper-crypto consecutive=14, paper-nhl
                                    # consecutive=7 today, all post-trip cycles).
                                    logger.info(
                                        "Reconciliation: %d consecutive critical "
                                        "rounds — kill switch already triggered, "
                                        "persistent discrepancy",
                                        self._consecutive_recon_critical,
                                    )
                            if self._alert_manager and not (
                                self._risk_manager.kill_switch.is_triggered
                                and self._consecutive_recon_critical > threshold
                            ):
                                # Suppress per-cycle alert spam once already halted
                                # AND past threshold — first trip still alerts via
                                # _handle_kill_switch above. Pre-threshold cycles
                                # (consecutive < threshold) still alert.
                                self._alert_manager.alert_risk_breach(
                                    "reconciliation",
                                    f"{report.critical_count} critical discrepancies "
                                    f"(consecutive={self._consecutive_recon_critical})",
                                    "",
                                )
                    else:
                        self._consecutive_recon_critical = 0
                        # Auto-clear a self-healed reconciliation_escalation
                        # latch: once reconciliation is CLEAN for N consecutive
                        # rounds the false-positive condition is gone, so re-arm
                        # the kill switch IN MEMORY (the source of truth — a
                        # state-file-only clear is clobbered by the next
                        # _save_full_checkpoint; persistence here follows the
                        # in-memory reset). Scoped strictly to the recon reason
                        # so drawdown/daily_loss/CVaR trips never auto-clear.
                        ks = self._risk_manager.kill_switch
                        if (
                            ks.is_triggered
                            and ks.last_trigger_reason == "reconciliation_escalation"
                        ):
                            self._consecutive_recon_clean += 1
                            if self._consecutive_recon_clean >= _RECON_AUTOCLEAR_CLEAN_ROUNDS:
                                logger.warning(
                                    "Reconciliation CLEAN for %d rounds — "
                                    "auto-clearing self-healed "
                                    "reconciliation_escalation kill switch",
                                    self._consecutive_recon_clean,
                                )
                                ks.reset()
                                self._consecutive_recon_clean = 0
                        else:
                            self._consecutive_recon_clean = 0
                else:
                    # Fallback: basic position/balance check across ALL venues.
                    # Single-venue traders have one entry so behaviour is
                    # identical to the pre-fix direct call. Multi-venue traders
                    # (ADR-003 Phase 1: ibkr+kraken) previously polled only the
                    # primary venue, so secondary-venue drift was invisible on
                    # this path — now all venues are covered (D11), mirroring the
                    # per-venue iteration used elsewhere in the loop.
                    total_positions = 0
                    total_balance = 0
                    for venue, cli in self._clients.items():
                        try:
                            venue_positions = await cli.get_positions()
                            venue_balance = await cli.get_balance_cents()
                            total_positions += len(venue_positions)
                            total_balance += venue_balance
                        except Exception:
                            logger.debug(
                                "Reconciliation fallback: venue %s query failed",
                                venue,
                                exc_info=True,
                            )
                    logger.info(
                        "Reconciliation: %d positions, balance=%d¢",
                        total_positions,
                        total_balance,
                    )
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Reconciliation error", exc_info=True)

    async def _ipc_heartbeat_loop(self) -> None:
        """Periodically write /tmp/sibyl-dx/heartbeat.json sibyl_last_seen.

        Pairs with the OCaml DX engine's dx_last_seen tick: the IPC
        staleness alert reads both fields and pages the operator when
        either ages past threshold. Using a dedicated DXBridge instance
        here so the heartbeat fires regardless of whether the trader
        also has DX wired (every paper trader is a valid liveness
        proxy).

        Atomic write + last-writer-wins is fine across multiple traders
        — the file just needs a recent timestamp from any sibyl process.
        """
        from sibyl.ipc.bridge import DXBridge

        # No explicit base_dir: DXBridge's default IS IPC_BASE_DIR, and naming
        # the constant here pinned the production path past the test-isolation
        # redirect in tests/conftest.py (#2249).
        bridge = DXBridge()
        interval = self._config.ipc_heartbeat_interval_seconds
        while self._running:
            try:
                bridge.write_heartbeat()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("IPC heartbeat write failed", exc_info=True)
                await asyncio.sleep(interval)

    # Fast-retry interval used when contract_ids stays empty after a refresh
    # attempt. Without this, a DNS-cold-boot at 04:02 (after the box's
    # 04:00 reboot) misses the initial scan and the trader idles for a
    # full ``contract_refresh_interval_seconds`` (typically 3600s) before
    # the next attempt. Capped by ``_EMPTY_REFRESH_FAST_RETRY_MAX`` so we
    # don't busy-loop forever if Kalshi is genuinely unreachable.
    _EMPTY_REFRESH_FAST_RETRY_SECONDS = 60.0
    _EMPTY_REFRESH_FAST_RETRY_MAX = 10

    async def _contract_refresh_loop(self) -> None:
        """Periodically regenerate contract IDs from a refresher callback.

        Behaves in two modes:
          * **Normal mode** (contract_ids non-empty): sleep
            ``contract_refresh_interval_seconds`` then refresh.
          * **Bootstrap mode** (contract_ids empty AND fast-retry budget
            unused): sleep ``_EMPTY_REFRESH_FAST_RETRY_SECONDS`` then
            refresh, up to ``_EMPTY_REFRESH_FAST_RETRY_MAX`` consecutive
            attempts. This handles the DNS-cold-boot case where the
            scanner's initial call fails and the trader would otherwise
            idle for ``contract_refresh_interval_seconds`` (1h default).
        """
        fast_retry_remaining = self._EMPTY_REFRESH_FAST_RETRY_MAX
        while self._running:
            try:
                # Choose sleep duration based on current bootstrap state.
                # An empty contract_ids list means we haven't yet acquired
                # the universe (either initial startup or post-Kalshi-
                # outage); poll quickly until we get something back.
                # ``min`` against the configured interval handles two
                # cases at once: prod with a 3600s normal cadence
                # bootstraps at 60s, while tests with a 0.01s cadence
                # are not penalized by the fast-retry constant.
                if not self._config.contract_ids and fast_retry_remaining > 0:
                    sleep_s = min(
                        self._EMPTY_REFRESH_FAST_RETRY_SECONDS,
                        self._config.contract_refresh_interval_seconds,
                    )
                    await asyncio.sleep(sleep_s)
                    fast_retry_remaining -= 1
                else:
                    await asyncio.sleep(self._config.contract_refresh_interval_seconds)
                if not self._running:
                    break

                if self._contract_refresher is not None:
                    # If we have no contracts, proactively refresh price data
                    # to break the bootstrap deadlock: empty contracts → no
                    # price_feed refresh → no prices → refresher returns []
                    if not self._config.contract_ids and self._price_feed is not None:
                        logger.info(
                            "No contracts — refreshing price data for recovery",
                        )
                        await self._price_feed.refresh_assets()

                    # Run the refresher in a worker thread: it does blocking
                    # network I/O (the crypto refresher live-scans Kalshi via
                    # asyncio.run, which would raise inside this running event
                    # loop), and blocking the loop here would stall the trader.
                    new_ids = await asyncio.to_thread(self._contract_refresher)
                    if new_ids:
                        # Successful acquisition — reset the fast-retry
                        # budget so the next bootstrap event (e.g. a
                        # mid-day Kalshi outage) gets the full quota.
                        fast_retry_remaining = self._EMPTY_REFRESH_FAST_RETRY_MAX
                        old_count = len(self._config.contract_ids)
                        # Retain contract IDs for open positions so they
                        # continue to get price updates and exit checks.
                        # Pure merge extracted to _merge_retained_position_ids
                        # (unit-tested directly; see TestPositionRetention).
                        position_ids = self._pnl_tracker.open_position_ids
                        merged = _merge_retained_position_ids(new_ids, position_ids)
                        retained = len(merged) - len(new_ids)
                        if retained:
                            logger.info(
                                "Retaining %d position contracts after refresh",
                                retained,
                            )
                        new_ids = merged
                        self._config.contract_ids = new_ids
                        logger.info(
                            "Contract refresh: %d → %d contracts",
                            old_count,
                            len(new_ids),
                        )
                        # Register new contracts with paper client
                        if hasattr(self._client, "register_contract"):
                            self._register_refreshed_contracts(new_ids)
                            # Update prices via price feed
                            if self._price_feed is not None:
                                try:
                                    await self._price_feed.update(new_ids)
                                except Exception:
                                    logger.warning(
                                        "Price feed update after contract refresh failed",
                                        exc_info=True,
                                    )
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning("Contract refresh error", exc_info=True)

    def _register_refreshed_contracts(self, new_ids: list[str]) -> None:
        """Register refreshed contracts on the paper client — without clobbering.

        Pre-fix this loop re-registered EVERY refreshed contract at a 50¢ mid
        each refresh cycle, wiping any real price/quote already installed (the
        50¢ fantasy-edge root cause: model at ~15¢ vs a fake 50¢ book = a
        35-45¢ "edge") and resetting the mark on open positions. Only
        genuinely NEW contracts get the 50¢ placeholder now; already-registered
        contracts keep their live book. After registration the REAL
        yes_bid/yes_ask harvested by the crypto bracket re-scan (the scanned-
        market cache the refresher just repopulated) is (re)applied as
        kalshi_live quotes. Fail-soft; no-op for books without scanned markets.
        """
        client: Any = self._client  # register_contract/update_quote are paper-only (hasattr-gated)
        for cid in new_ids:
            already = (
                hasattr(client, "current_mark_cents") and client.current_mark_cents(cid) is not None
            )
            if already:
                continue
            client.register_contract(cid, mid_price_cents=50)
        if hasattr(self._client, "update_quote"):
            try:
                from sibyl.execution.quote_feed import apply_scanned_quotes

                applied = apply_scanned_quotes(self._client, new_ids)
                if applied:
                    logger.info(
                        "Applied %d real Kalshi quotes from the contract-refresh scan",
                        applied,
                    )
            except Exception:  # noqa: BLE001 — quote harvest must never break the refresh
                logger.debug("scanned-quote application failed", exc_info=True)

    def _check_position_divergence(self, positions: list[Any]) -> None:
        """Observe-only tripwire (#1268 item 3): warn if the client's positions
        disagree with the PnLTracker's per-contract view.

        The #1267 incident (phantom 13.72% drawdown kill-switch trip) was a
        client↔tracker gap that took a deploy-restart mark-to-market cliff to
        surface. #1267 fixed the known source; this catches ANY future silent
        gap regardless of code path. Reports ONLY — never gates a trade, never
        mutates a store, never raises (fail-soft, off the risk path; same
        discipline as ``monitoring/feature_starvation.py``).

        A divergence must PERSIST ``_DIVERGENCE_WARN_STREAK`` cycles before a
        WARNING fires (a one-cycle fill-in-flight gap is transient noise, not the
        #1267 persistent-discard signal); a warned divergence then repeats at
        DEBUG. The ``warned`` flag is committed only AFTER a successful WARNING,
        so a transient logger failure re-attempts next cycle instead of muting a
        real divergence permanently."""
        try:
            tracker_positions = getattr(self._pnl_tracker, "_positions", None)
            if tracker_positions is None:
                # A tracker that doesn't expose _positions is non-standard — we
                # cannot observe its state, so skip (rather than treat as {},
                # which would false-flag every client position as missing).
                return
            divergences = compute_position_divergences(positions or [], tracker_positions)
            key = frozenset((d.contract_id, d.reason) for d in divergences)

            if key != self._position_divergence_key:
                # The divergence set changed. If we had a live WARNING and it is
                # now clean, announce the clear (before committing new state, so
                # a logger failure retries the clear next cycle).
                if not key and self._position_divergence_warned:
                    logger.info("client↔tracker position divergence cleared")
                self._position_divergence_key = key
                self._position_divergence_streak = 1 if key else 0
                self._position_divergence_warned = False
                return

            # Same divergence set as last cycle.
            if not key:
                return  # steady clean — nothing to do
            self._position_divergence_streak += 1
            if self._position_divergence_warned:
                logger.debug("position divergence persists: %s", summarize_divergences(divergences))
            elif self._position_divergence_streak >= _DIVERGENCE_WARN_STREAK:
                logger.warning(
                    "client↔tracker position divergence (#1268 tripwire, observe-only): %s",
                    summarize_divergences(divergences),
                )
                self._position_divergence_warned = True  # commit only after the log succeeds
            # else: streak still building — stay quiet (likely a transient gap)
        except Exception:  # pragma: no cover — a diagnostic must never break the cycle
            logger.debug("position divergence check failed", exc_info=True)

    def _settled_ids_path(self) -> Path | None:
        """Per-book sidecar for the persisted settled-contract set, or None.

        Namespaced by the checkpoint STEM, not just its parent directory. Every
        paper book keeps its checkpoint in ``data/``, so a shared
        ``data/settled_contracts.json`` had all ~20 books read/write ONE file:
        each ``_save_settled_ids()`` overwrote it with only its own set, so a
        book loaded a foreign/empty set on restart, forgot what it had settled,
        and re-filled + re-settled it (double-booked PnL — observed 4x on gmk,
        re-audit 2026-06-10). One file per book closes that collision.
        """
        if not self._config.checkpoint_path:
            return None
        ckpt = Path(self._config.checkpoint_path)
        return ckpt.with_name(f"{ckpt.stem}_settled_contracts.json")

    def _settled_id_is_confidently_foreign(self, cid: str) -> bool:
        """True ONLY when a DIFFERENT domain confidently owns ``cid`` (#1268 item 2).

        The settled-set sidecar accumulates foreign ids (``KXCPI``/``KXGDP``/
        ``KXHIGH*`` in the crypto book) because ``_settled_ids_from_canonical``
        seeds from the SHARED settlement log. This is functionally HARMLESS — a
        foreign id never matches this book's scanner/universe filter, so it is
        never re-traded — but it is the cosmetic cross-domain contamination class
        of ``.claude/rules/positions-ledger.md``.

        IMPORTANT (verified 2026-07-17): this fail-open guard is **INERT on the
        real single-domain paper daemons**. Each paper book registers only its
        OWN domain (e.g. the crypto daemon config enables only
        ``[domains.crypto]``), so ``get_plugin("KXCPI")`` returns None (there is
        no economics plugin to NAME it foreign) and the fail-open branch keeps
        it. It would only drop a foreign id in a MULTI-domain registry. It is
        kept as a correct, never-drops-a-native-id safety net; the contamination
        is left as-is (harmless) and surfaced by
        ``scripts/audit_settled_id_contamination.py``. A single-domain "purge"
        (drop ids the book's own registry can't handle) was deliberately NOT
        pursued (panel 5/6, 2026-07-17): it would invert the fail-open posture on
        the load-bearing settled set for a purely cosmetic gain. Delegates to the
        pure ``settled_id_confidently_foreign`` (tested in isolation)."""
        registry = self._domain_registry
        return settled_id_confidently_foreign(
            cid,
            getattr(self._config, "domain", ""),
            registry.get_plugin if registry is not None else None,
        )

    def _save_settled_ids(self) -> None:
        """Persist ``_settled_contract_ids`` next to the checkpoint (best-effort).

        Runs the #1268 item-2 fail-open foreign-id filter on write. NOTE: on the
        real single-domain paper daemons this filter is INERT (see
        ``_settled_id_is_confidently_foreign``) — the sidecar is NOT purged, and
        that is intentional (the contamination is harmless). The in-memory set is
        untouched. A native id is never dropped."""
        path = self._settled_ids_path()
        if path is None:
            return
        # Resolve the book domain + registry resolver ONCE (not per id) — a large
        # settled set would otherwise re-do the getattr/registry lookup N times.
        book_domain = getattr(self._config, "domain", "")
        registry = self._domain_registry
        get_plugin = registry.get_plugin if registry is not None else None
        native = sorted(
            c
            for c in self._settled_contract_ids
            if not settled_id_confidently_foreign(c, book_domain, get_plugin)
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"settled": native}))
        except Exception:
            logger.debug("Failed to persist settled-contract set", exc_info=True)

    def _settled_ids_from_canonical(self) -> set[str]:
        """Contract ids recorded in the canonical settlements.jsonl (best-effort).

        The settlement log is the authoritative record of what has settled;
        seeding from it makes the restored set self-healing when the per-book
        sidecar is missing (first restart after the per-book-path migration) or
        was historically clobbered by the shared-file bug. Contract ids are
        globally unique, so ids belonging to other books never match this book's
        universe in ``_filter_expired_contracts`` — a foreign id is harmless to
        behavior but pollutes the sidecar. The #1268 item-2 fail-open filter runs
        here too, but is INERT on the single-domain paper daemons (see
        ``_settled_id_is_confidently_foreign``) — so the seeded set still includes
        foreign ids, harmlessly. A native id is never dropped.
        """
        path = _CANONICAL_SETTLEMENTS_PATH
        if not path.exists():
            return set()
        ids: set[str] = set()
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    cid = rec.get("contract_id") if isinstance(rec, dict) else None
                    if cid and not self._settled_id_is_confidently_foreign(str(cid)):
                        ids.add(str(cid))
        except Exception:
            logger.debug("Failed to read canonical settlements for seed", exc_info=True)
        return ids

    def _load_settled_ids(self) -> None:
        """Restore the settled-contract set at startup so the universe filter +
        settler remember what already settled across restarts (flywheel audit #4).

        Unions two sources: the per-book sidecar (fast path) AND the canonical
        ``settlements.jsonl`` (authoritative). The canonical seed reconstructs
        the set even when the sidecar is absent/corrupt, so a book never
        re-settles a contract it already booked — including on the very first
        restart after the shared-file fix, when no per-book sidecar exists yet.
        """
        before = len(self._settled_contract_ids)
        path = self._settled_ids_path()
        if path is not None and path.exists():
            try:
                data = json.loads(path.read_text())
                ids = data.get("settled", []) if isinstance(data, dict) else []
                self._settled_contract_ids.update(str(c) for c in ids)
            except Exception:
                logger.warning("Failed to restore settled-contract set", exc_info=True)
        self._settled_contract_ids.update(self._settled_ids_from_canonical())
        restored = len(self._settled_contract_ids) - before
        if restored:
            logger.info("Restored %d settled-contract ids (sidecar + canonical)", restored)

    def _append_settlement_record(self, record: dict[str, Any]) -> None:
        """Append a settlement to the canonical sink + the per-book copy.

        Always writes ``logs/trading/settlements.jsonl`` (what the per-domain
        poller reads) so no book is invisible to the flywheel because of its
        configured log_dir (flywheel audit #4). Also writes the per-book
        ``<log_dir>/settlements.jsonl`` for back-compat when log_dir is set and
        resolves to a different file. Each target is best-effort and isolated so
        one unwritable path never drops the other.
        """
        targets = [_CANONICAL_SETTLEMENTS_PATH]
        log_dir = self._trade_logger.config.log_dir if self._trade_logger else ""
        if log_dir:
            per_book = Path(log_dir) / "settlements.jsonl"
            try:
                same = per_book.resolve() == _CANONICAL_SETTLEMENTS_PATH.resolve()
            except OSError:
                same = str(per_book) == str(_CANONICAL_SETTLEMENTS_PATH)
            if not same:
                targets.append(per_book)
        line = json.dumps(record, default=str) + "\n"
        for path in targets:
            try:
                _append_jsonl_locked(path, line)
            except Exception:
                logger.warning("Failed to write settlements.jsonl at %s", path, exc_info=True)

    def _settle_expired(self) -> None:
        """Settle any expired contracts held in PnL tracker.

        Calls the settler callback (if set) with current position IDs to
        determine which contracts have expired and their outcomes.  Settled
        positions are removed from the tracker and their P&L is realized.
        """
        if self._contract_settler is None:
            if not getattr(self, "_no_settler_warned", False):
                self._no_settler_warned = True
                logger.warning(
                    "settle: no contract settler wired for this domain — "
                    "open positions will never settle from this process"
                )
            return

        position_ids = self._pnl_tracker.open_position_ids
        if not position_ids:
            return

        try:
            settlements = self._contract_settler(position_ids)
        except Exception:
            logger.warning("Contract settler error", exc_info=True)
            return

        # Held positions the settler reported PENDING (truth not yet available —
        # see SettlementBatch): there is deliberately no dead-letter on the traded
        # path (a position must eventually settle for its P&L), so make the wait
        # visible instead of retrying in silence: INFO once on entry, cleared when
        # the contract resolves.
        pending = settlement_pending_ids(settlements) & set(position_ids)
        for contract_id in sorted(pending - self._position_settle_pending):
            logger.info(
                "settle: position %s awaiting its settlement truth (settler reports "
                "PENDING) — retrying every cycle, not dead-lettered",
                contract_id,
            )
        self._position_settle_pending = set(pending)

        # A "last fair price" settle (#2393): the venue paid a PRICE, not yes/no. Booked
        # at that price, in whole cents, on the tracker, the paper client and the shadow
        # ledger alike. No SettlementEvent is published: the event carries a yes/no
        # outcome that would label the ledger row, and a 99c is not a yes. The row stays
        # excluded under SETTLE_REASON_FRACTIONAL, as the record-only rows are.
        booked_fractional = 0
        for contract_id, yes_cents in sorted(settlement_fractional_payouts(settlements).items()):
            if contract_id not in position_ids:
                continue
            pnl = self._pnl_tracker.settle_contract_at(contract_id, yes_cents)
            if hasattr(self._client, "settle_contract_at"):
                try:
                    self._client.settle_contract_at(contract_id, yes_cents)
                except Exception:
                    logger.warning(
                        "paper settle_contract_at failed for %s", contract_id, exc_info=True
                    )
            self._settled_contract_ids.add(contract_id)
            if contract_id in self._config.contract_ids:
                self._config.contract_ids.remove(contract_id)
            self._signal_registry.pop(contract_id, None)
            if pnl is not None:
                logger.info(
                    "Settled expired %s at the venue's last fair price, %d¢ a YES "
                    "contract (%+d¢, venue_fractional_settle)",
                    contract_id,
                    yes_cents,
                    pnl,
                )
                self._shadow_ledger_settlement(
                    contract_id, yes_cents >= 100, pnl, yes_payout_cents=yes_cents
                )
                booked_fractional += 1
        if booked_fractional:
            # As after a yes/no settle: a restart must not re-book what was just paid.
            try:
                self._save_full_checkpoint()
            except Exception:
                logger.warning(
                    "Failed to save checkpoint after a last-fair-price settlement",
                    exc_info=True,
                )

        for _settlement_item in settlements:
            # Settlers yield ``(contract_id, outcome)`` or — for a domain that resolves
            # against a continuous truth (weather) — ``(contract_id, outcome,
            # realized_value)``. The optional 3rd element is the true observed scalar
            # (e.g. the NWS daily-high temp) threaded onto the SettlementEvent so the
            # CRPS scoreboard scores against the real value (ADR-021 #52-weather D1),
            # not a ladder-density-dependent boundary reconstruction.
            # The optional 4th element is ``settle_reason``: WHERE the outcome came
            # from. Weather's settler returns the venue's (``venue_determination`` /
            # ``venue_determined_unfinalized``), and weather books DO hold positions that
            # settle on this path. It rides the SettlementEvent onto the one ledger row
            # this settle updates (#2349). This path used to skip it, so that row read
            # as a verdict our settler DERIVED, and the agreement check counted the venue
            # agreeing with itself. A settler that names no reason (every other domain)
            # leaves it None and its rows keep NULL, unchanged.
            contract_id, favorable = _settlement_item[0], _settlement_item[1]
            realized_value = _settlement_item[2] if len(_settlement_item) > 2 else None
            # A 4th element of None is "no reason", never the string "None".
            _reason = _settlement_item[3] if len(_settlement_item) > 3 else None
            settle_reason = None if _reason is None else str(_reason)
            # Futures settle to a PRICE, not a binary 0/100¢ payout. record_settlement
            # deliberately rejects BUY/SELL, so the binary settle path below would leave
            # the tracker position open (drift at expiry) while the client drops it at a
            # 0 payout — they desync. Close the futures position at its final settle mark
            # (the price feed set it to the expiry settle) so realized P&L is
            # (settle - entry)*qty long / (entry - settle)*qty short, on BOTH ledgers.
            if (
                hasattr(self._client, "is_real_dollar")
                and hasattr(self._client, "current_mark_cents")
                and self._client.is_real_dollar(contract_id)
            ):
                mark = self._client.current_mark_cents(contract_id)
                if mark is None:
                    # No settle mark yet — leave the position open and retry next cycle.
                    # Do NOT mark it settled (that would suppress re-trading a still-open
                    # position); just skip the binary settle path, which rejects it anyway.
                    # Warn once per contract, not once per poll cycle.
                    if contract_id not in self._futures_settle_unmarked:
                        self._futures_settle_unmarked.add(contract_id)
                        logger.warning(
                            "futures settle: no mark for %s — position left open", contract_id
                        )
                    continue
                self._futures_settle_unmarked.discard(contract_id)
                self._pnl_tracker.close_position_at(contract_id, mark)
                if hasattr(self._client, "close_position_at"):
                    try:
                        self._client.close_position_at(contract_id, mark)
                    except Exception:
                        logger.warning(
                            "paper close_position_at failed for %s",
                            contract_id,
                            exc_info=True,
                        )
                self._settled_contract_ids.add(contract_id)
                if contract_id in self._config.contract_ids:
                    self._config.contract_ids.remove(contract_id)
                continue

            # WS-3: capture the FILLED quantity AND the FIFO fill lots before
            # settle_contract deletes the position (record_settlement pops the
            # dict entry). The lots are the fee input: the signal-registry
            # quantity is the REQUESTED size and the signal price is the
            # DECISION price, so a fee derived from them fabricates on any
            # multi-lot position (panel F1). Anything unprovable publishes
            # None (un-costed, the honest direction) — same fail-closed rule
            # the cost producer applies.
            _q = self._pnl_tracker.position_quantity(contract_id)
            filled_qty = _q if isinstance(_q, int) and not isinstance(_q, bool) and _q > 0 else None
            _lots = self._pnl_tracker.position_fill_lots(contract_id)
            filled_lots = _lots if isinstance(_lots, list) else []
            pnl = self._pnl_tracker.settle_contract(contract_id, favorable)
            # AU-FOLLOWUP-4 (audit 2026-05-21): mirror the close on the
            # paper market client. Without this, PnLTracker drops the
            # position from its dict but the paper market client's
            # `self._positions` still carries quantity > 0, so the next
            # reconciliation flags it as a phantom on the broker side
            # (`local=none exchange='YES N'`). Real exchanges don't
            # expose a settle hook — their `get_positions()` reflects
            # settlement at the venue, so the hasattr-gate scopes this
            # to PaperMarketClient.
            if hasattr(self._client, "settle_contract"):
                try:
                    self._client.settle_contract(contract_id, favorable)
                except Exception:
                    logger.warning(
                        "paper settle_contract failed for %s",
                        contract_id,
                        exc_info=True,
                    )

            # Remove from the active scan universe and remember the
            # settlement — unconditionally, not only when PnL was realized
            # (audit 2026-06-09 F#18). A settled market must never be
            # re-signaled: the next cycle would re-fill it at frozen paper
            # prices and book phantom P&L on an already-determined outcome.
            self._settled_contract_ids.add(contract_id)
            if contract_id in self._config.contract_ids:
                self._config.contract_ids.remove(contract_id)

            if pnl is not None:
                logger.info(
                    "Settled expired %s: %s (%+d¢; market settled %s)",
                    contract_id,
                    settlement_label(pnl),
                    pnl,
                    "YES" if favorable else "NO",
                )

                # Audit: log settlement
                if self._audit is not None:
                    try:
                        sig_data_peek = self._signal_registry.get(contract_id, {})
                        self._audit.log_settlement(
                            contract_id=contract_id,
                            outcome=favorable,
                            pnl_cents=pnl,
                            model_prob=sig_data_peek.get("model_prob"),
                        )
                    except Exception:
                        logger.debug("Audit settlement log failed", exc_info=True)

                # Emit settlement event with paired prediction data
                sig_data = self._signal_registry.pop(contract_id, {})

                # Domain fallback chain. Without an attributable domain
                # the SettlementEvent lands as an orphan on PgEventBus
                # and AnomalyToTicketSubscriber skips it silently — a
                # class of regression that surfaces only via ad-hoc SQL
                # over sibyl_events. Three independent paths:
                #   1. sig_data['domain'] — set when the trade signal
                #      was generated; missing for orphaned positions
                #      with no _signal_registry entry.
                #   2. self._domain_registry — registry-based resolver,
                #      works for any contract whose parser is registered.
                #      Added 2026-05-09 to close the original orphan
                #      gap.
                #   3. ticker_domain_resolver — static prefix table, no
                #      process-state dependency. Defense-in-depth so a
                #      misconfigured registry can't silently strand the
                #      flywheel. Added 2026-05-10 after a 44-event
                #      FOMC-orphan flood was observed in sibyl_events.
                domain = sig_data.get("domain", "") or ""
                if not domain and self._domain_registry is not None:
                    try:
                        plugin = self._domain_registry.get_plugin(contract_id)
                        if plugin is not None:
                            domain = plugin.name
                    except Exception:
                        # Promoted from debug → warning: a silent debug
                        # log here is exactly how the FOMC-orphan flood
                        # went undetected for hours. If the registry
                        # path raises, we want to know about it next
                        # cycle, not after-the-fact via SQL.
                        logger.warning(
                            "domain registry fallback raised for %s; trying static resolver",
                            contract_id,
                            exc_info=True,
                        )
                if not domain:
                    from sibyl.learning.ticker_domain_resolver import (
                        resolve_domain_from_ticker,
                    )

                    resolved = resolve_domain_from_ticker(contract_id)
                    if resolved is not None:
                        domain = resolved
                        logger.info(
                            "domain resolved via static ticker prefix: %s -> %s",
                            contract_id,
                            domain,
                        )

                # Tournament rec lifecycle: mark settled with realized PnL.
                # For equities the fill callback already marked filled with
                # broker price; this re-mark updates realized_pnl_cents which
                # the soak monitor + StrategyAttribution read.
                rec_id = sig_data.get("rec_request_id", "")
                if rec_id:
                    try:
                        from sibyl.monitoring.recommendations import (
                            RecommendationQueue,
                        )

                        RecommendationQueue().mark(
                            rec_id,
                            "filled",
                            realized_pnl_cents=int(pnl),
                        )
                    except Exception:
                        logger.debug(
                            "Tournament rec mark(settled) failed",
                            exc_info=True,
                        )

                # §2 Settlement → ValidatorOutcome bridge. Binary-domain
                # tournament scorers (NFL/MLB/NHL/weather/economics/crypto)
                # read data/validator_outcomes.jsonl; without this bridge
                # they returned ic=None forever because nothing in the
                # LiveTrader path wrote that file.
                _model_id_for_bridge = (
                    sig_data.get("model_id", "") or self._config.tournament_model_id
                )
                if _model_id_for_bridge and domain in {
                    "nfl",
                    "mlb",
                    "nhl",
                    "weather",
                    "economics",
                    "crypto",
                }:
                    try:
                        self._write_validator_outcome_row(
                            contract_id=contract_id,
                            domain=domain,
                            model_id=_model_id_for_bridge,
                            outcome_yes=favorable,
                            realized_pnl_cents=pnl,
                            sig_data=sig_data,
                        )
                    except Exception:
                        logger.debug(
                            "Validator outcome bridge failed",
                            exc_info=True,
                        )

                if self._trade_logger:
                    self._trade_logger.log_settlement(
                        contract_id=contract_id,
                        outcome_yes=favorable,
                        realized_pnl_cents=pnl,
                        predicted_prob=sig_data.get("model_prob"),
                        side=sig_data.get("side", ""),
                        entry_price_cents=sig_data.get("price_cents", 0),
                        settlement_price_cents=100 if favorable else 0,
                        metadata=sig_data.get("metadata"),
                    )

                # settlements.jsonl for the evaluation pipeline. Built + written
                # OUTSIDE the trade_logger gate (flywheel audit #4): a book with
                # no trade_logger or an empty log_dir (NFL) must still land in the
                # canonical sink the poller reads, else its tournament arm is dark.
                # Note this is still INSIDE the `pnl is not None` gate by design:
                # a settlement with no realized P&L isn't a scoreable prediction,
                # so it belongs in `_settled_contract_ids` (no re-signal) but NOT
                # in the projector's input. (`_settled_contract_ids.add` above is
                # the unconditional half; the sink write is the scoreable half.)
                from sibyl.trading.validator_outcome_ledger import compute_yes_prob

                record = {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "contract_id": contract_id,
                    "outcome_yes": favorable,
                    "realized_pnl_cents": pnl,
                    "predicted_prob": sig_data.get("model_prob"),
                    "side": sig_data.get("side", ""),
                    # ADR-021 #24: predicted_prob above is SIDE-RELATIVE (the
                    # traded-side bet-confidence). yes_prob is the calibrated
                    # P(YES) — stamped forecast_prob first, else side-converted —
                    # which the settlement projector carries into the outcome rows
                    # the fail-closed Brier scorers read.
                    "yes_prob": compute_yes_prob(
                        sig_data.get("model_prob"),
                        sig_data.get("side", ""),
                        (sig_data.get("metadata") or {}).get("forecast_prob"),
                    ),
                    "entry_price_cents": sig_data.get("price_cents", 0),
                    "quantity": sig_data.get("quantity", 1),
                    "edge_cents": sig_data.get("edge_cents", 0),
                    "strategy": sig_data.get("strategy", ""),
                    "domain": domain,
                    "confidence": sig_data.get("confidence"),
                    # Carry model_id so the per-domain settlement poller
                    # (settle_binary_outcomes) attributes the outcome row to the
                    # model that predicted it, rather than the domain default.
                    "model_id": sig_data.get("model_id")
                    or self._config.tournament_model_id
                    or None,
                }
                self._append_settlement_record(record)

                if self._settlement_bus:
                    # Audit R-P1-1: thread the fill-time trace_id through to
                    # the settlement event so cross-process subscribers can
                    # correlate the settlement back to its originating signal
                    # via sibyl_events.payload.trace_id. The trace_id was
                    # re-bound onto contextvars in the fill callback (live_trader.py
                    # ~line 1139) from signal.metadata["trace_id"], so it's
                    # present here when the settlement closes the same loop.
                    settlement_trace_id: str | None = None
                    try:
                        import structlog.contextvars

                        _ctx = structlog.contextvars.get_contextvars()
                        _tid = _ctx.get("trace_id")
                        if isinstance(_tid, str):
                            settlement_trace_id = _tid
                    except Exception:  # pragma: no cover — defensive
                        pass

                    # Audit 2026-05-24 §1.3 → MEDIUM-3 (2026-05-30): when
                    # sig_data lost the `side` field (positions checkpointed
                    # before side-tracking), publishing with side="" used to
                    # make EXPLAIN consumers flag every such settlement as
                    # anomalous — the MLB cascade of 22 tickets/hour. The old
                    # fix DROPPED the event, which also starved the counting
                    # subscribers (PerModelTracker, ValidatorOutcomeRecorder)
                    # and undercounted realized P&L vs the money side. Now we
                    # always publish — money mutation and bus publish are
                    # all-or-nothing — but mark side_known=False so EXPLAIN
                    # consumers opt out (they can't explain a side-less loss)
                    # while counting subscribers still receive it. We still
                    # try to infer a side for Kalshi binary contracts (the
                    # dominant YES-open pattern) before falling back.
                    side = sig_data.get("side", "") or ""
                    side_known = bool(side)
                    if not side:
                        inferred = self._infer_side_from_contract(contract_id, domain) or ""
                        if inferred:
                            side = inferred
                            side_known = True
                    if not side_known:
                        logger.warning(
                            "settlement.side_unknown contract=%s domain=%s "
                            "(published with side_known=False — counted by "
                            "money/learning subscribers, EXPLAIN opted out)",
                            contract_id,
                            domain,
                        )
                    # ADR-021 P1-1: thread the prediction-time provenance spine
                    # (stamped onto signal.metadata at record_prediction) through
                    # to the settlement event so the alpha_event_ledger can join
                    # the settlement back to the model that predicted it. NFL-only
                    # in PR-1: non-NFL sig_data lacks these keys → None (the
                    # optional-default contract). cost_cents is carried NULL here
                    # (the publish site has no venue CostModel handle) — a NULL is
                    # the explicit "un-costed / gross" flag the join honors.
                    _meta = sig_data.get("metadata") or {}
                    # Crash-durable identity recovery (ADR-021, task #51): an
                    # ungraceful restart drops the in-memory _signal_registry
                    # entry (it persists only on graceful on_stop), so _meta
                    # lacks model_version and BOTH the ledger back-fill and the
                    # scoreboard would silently drop this settlement. Recover the
                    # identity persisted crash-durably to the PG ledger at
                    # decision time, matched by contract_id. Ledger-domains only;
                    # in-memory metadata (when present) wins over recovered.
                    if domain in _LEDGER_DOMAINS and not _meta.get("model_version"):
                        recovered = self._recover_ledger_identity(contract_id)
                        if recovered:
                            merged = dict(recovered)
                            merged.update({k: v for k, v in _meta.items() if v is not None})
                            _meta = merged
                    _opened_raw = sig_data.get("created_at") or sig_data.get("registered_at")
                    _opened_at: datetime | None = None
                    if isinstance(_opened_raw, str):
                        try:
                            _opened_at = datetime.fromisoformat(_opened_raw)
                        except (ValueError, TypeError):
                            _opened_at = None
                    # WS-3 panel F1: MEASURED per-lot entry fee, provable only —
                    # the lots must fully account for the captured position qty
                    # (same _PositionState by construction; a mismatch signals
                    # tracker corruption) and every lot must carry a real 1..99
                    # fill price. Kalshi-fee venues only; anything else stays
                    # None = un-costed.
                    _entry_fee: int | None = None
                    # Shape + int-strictness (panel backfill 2026-08-06): a
                    # malformed lot must yield None, never an exception — the
                    # position is already deleted, so an exception here loses
                    # the settlement event permanently.
                    _lots_ok = all(
                        isinstance(lot, tuple)
                        and len(lot) == 2
                        and type(lot[0]) is int
                        and type(lot[1]) is int
                        and 0 < lot[0] < 100
                        and lot[1] > 0
                        for lot in filled_lots
                    )
                    if (
                        filled_qty is not None
                        and domain in KALSHI_FEE_DOMAINS
                        and filled_lots
                        and _lots_ok
                        and sum(q for _p, q in filled_lots) == filled_qty
                    ):
                        _entry_fee = sum(kalshi_fee_cents(p, q) for p, q in filled_lots)
                    self._settlement_bus.publish(
                        SettlementEvent(
                            contract_id=contract_id,
                            predicted_prob=sig_data.get("model_prob", 0.5),
                            outcome=favorable,
                            realized_pnl_cents=pnl,
                            side=side,
                            domain=domain,
                            settled_at=datetime.now(UTC),
                            trace_id=settlement_trace_id,
                            side_known=side_known,
                            prediction_id=_meta.get("prediction_id"),
                            # A ledger book stamps its OWN id when neither the
                            # registry nor recovery supplied one, so the ledger can
                            # tell a lost identity (a genuine miss) from a book that
                            # has none (by design, #2357).
                            model_id=_meta.get("model_id")
                            or sig_data.get("model_id")
                            or (self._ledger_model_id() if domain in _LEDGER_DOMAINS else None)
                            or None,
                            model_version=_meta.get("model_version"),
                            opened_at=_opened_at,
                            entry_price_cents=sig_data.get("price_cents"),
                            edge_cents=sig_data.get("edge_cents"),
                            regime_id=_meta.get("regime_id"),
                            # WS-3 panel F1: the publish site now HAS the venue
                            # fee inputs (the pre-settle FIFO lots), so a
                            # provable position carries its MEASURED per-lot
                            # entry fee. Quantity and cost publish as a PAIR —
                            # qty without a measured cost would re-open the
                            # derive-from-decision-price fabrication downstream.
                            cost_cents=_entry_fee,
                            realized_value=realized_value,
                            quantity=filled_qty if _entry_fee is not None else None,
                            settle_reason=settle_reason,
                        )
                    )

                # Shadow paper-ledger producer (ADR-013 phase 2, off by
                # default). `favorable` here is the market_outcome_yes value
                # passed to settle_contract, so the fold replays the identical
                # settlement. Outside the bus block so it fires even when the
                # bus is absent.
                #
                # NOTE it is NOT passed `domain`. The ledger domain is the BOOK
                # ("whose money moved"); the `domain` in scope here is the
                # PLUGIN/market domain ("whose model predicted this"), which is
                # correct for the settlement record and the bus event above and
                # wrong for the ledger. Handing it over is what made one book write
                # its fills and settlements under two identities — see the writer's
                # docstring. The writer now resolves its own domain, so this call
                # site cannot get it wrong.
                self._shadow_ledger_settlement(contract_id, favorable, pnl)

                # Save checkpoint after settlement (PnL + kill switch + drawdown)
                try:
                    self._save_full_checkpoint()
                except Exception:
                    logger.warning(
                        "Failed to save checkpoint after settlement",
                        exc_info=True,
                    )

    def _forecast_settle_domains(self) -> set[str]:
        """Domains this book's forecast sweep covers — the ledger re-key's domain leg.

        In priority order:

        1. a DECLARED ``ledger_domain``, strictly: ``{declared} & resolvable``;
        2. a DERIVED name (``_process_ledger_domain``, the checkpoint stem) that IS a
           resolvable market: exactly ``{derived}``;
        3. the book's REGISTERED domain plugins (the actual topology) ``& resolvable``;
        4. nothing.

        Config-artifact parsing proved fragile:
        weather's nonconforming checkpoint stem (``paper_state_weather_v2.json``) and
        nfl's missing ``checkpoint_path`` both made ``_process_ledger_domain`` return
        None → the sweep silently starved every cycle while recording (which has a
        per-contract fallback) kept minting rows. Intersected with
        ``_RESULT_RESOLVABLE_DOMAINS`` — a book that DECLARES a non-resolvable
        ``ledger_domain`` (crypto, which settles via its own Kalshi-public path) sweeps
        nothing, never "falls through" to other domains.

        A DERIVED name that is not a resolvable market falls back to the plugins
        (#2346). The checkpoint stem names the BOOK, which is not always a market:
        ``paper_weather_ensemble_state.json`` derives ``weather_ensemble``, the
        ensemble's paper-ledger identity (its fills and settlements are filed under it
        on purpose, see ``_shadow_ledger_settlement``). Intersected with the resolvable
        set, that name swept nothing, so the ensemble never ran its own sweep and its
        positions settled only through sibyl-paper-weather's. Only the sweep's MARKET
        leg changes here; ``_process_ledger_domain`` still names the book. A real
        market stem is unaffected: the crypto book's plugins are crypto, which the
        resolvable set excludes.
        """
        # `_config.ledger_domain` is the SOLE source of a declared domain: nothing else is
        # a declaration, and an unset or None value takes the derived path.
        declared = getattr(self._config, "ledger_domain", "")
        if declared:
            return {declared} & _RESULT_RESOLVABLE_DOMAINS
        derived = self._process_ledger_domain()
        if derived in _RESULT_RESOLVABLE_DOMAINS:
            return {derived}
        registry = self._domain_registry
        plugins = getattr(registry, "_plugins", None) if registry is not None else None
        if isinstance(plugins, dict):
            return {str(d) for d in plugins} & _RESULT_RESOLVABLE_DOMAINS
        return set()

    def _note_signal_settle_skip(self, reason: str) -> None:
        """Count + surface a sweep skip — the starvation bugs this replaces were
        invisible precisely because every early return was silent (or DEBUG). First
        occurrence per reason logs at INFO; repeats at DEBUG (a live-mode book skips
        every cycle by design — no settler — and must not spam)."""
        n = self._signal_settle_skips.get(reason, 0) + 1
        self._signal_settle_skips[reason] = n
        if n == 1:
            logger.info("signal settle: skipped (reason=%s)", reason)
        else:
            logger.debug("signal settle: skipped (reason=%s, n=%d)", reason, n)

    def _settle_signal_forecasts(self) -> None:
        """Settle UNFILLED signal predictions (recorded WATCH/HOLD names never traded) so
        the scoreboard measures the SIGNAL, not just the EXECUTED subset — ADR-021
        signal-settlement reconciler (the flywheel-audit keystone: ``_settle_expired``
        settles only FILLED positions, orphaning every un-traded prediction forever).

        LEDGER-DRIVEN (panel-approved re-key, 2026-07-01): both identities the sweep
        needs come from the ledger itself, not config — the domain leg falls back to
        the book's registered plugins (``_forecast_settle_domains``), and each open row
        settles under its OWN carried ``(model_id, model_version)``
        (``open_forecast_rows_for_domain``). The prior config-derived resolution
        silently starved weather (nonconforming checkpoint stem), nfl (no
        checkpoint_path) and nhl (filesystem-pinned model_dir → empty model_id) while
        mlb — the one conforming book — measured, and could never cover
        challenger/cohort books' rows.

        Per domain: the factory-injected ``_contract_settler`` resolves contracts
        against authoritative ground truth (for weather the venue's own determination
        since #2313 / final game score / FRED), position-independently. Contracts held
        by THIS book are excluded from it (they settle via ``_settle_expired`` with real
        PnL) but still offered to the venue-determination capture (#2345); the
        ``_settled_contract_ids`` scanner-suppression set deliberately does NOT gate the
        sweep — rows the position back-fill missed (crash orphans) must heal here, and
        ``mark_settled_forecasts`` is idempotent so re-sweeps are free. A row another
        book position-settles later upgrades cleanly (``_mark_settled``'s
        forecast-upgrade clause). Successful writes suppress the scanner + publish on
        the MEASUREMENT channel only (never money/validator/anomaly/drift
        subscribers). Observe-only: pnl=0, no tracker mutation. Fail-soft. Multiple
        books sweeping one domain race benignly (first writer wins, n=0 for the rest);
        at ≥3 cohort books per domain, extract to a standalone per-domain settlement
        worker instead of adding advisory locks here. (Crypto settles via its own
        Kalshi-public path — ``_settle_crypto_brackets``.)
        """
        if self._contract_settler is None or self._settlement_bus is None:
            self._note_signal_settle_skip("no_settler_or_bus")
            return
        domains = self._forecast_settle_domains()
        if not domains:
            self._note_signal_settle_skip("no_resolvable_domain")
            return
        try:
            if self._alpha_ledger is None:
                from sibyl.learning.alpha_event_ledger import AlphaEventLedger

                self._alpha_ledger = AlphaEventLedger()
        except Exception:
            logger.debug("signal settle: ledger init failed", exc_info=True)
            return
        ledger = self._alpha_ledger
        if ledger is None:  # mypy guard
            return
        for domain in sorted(domains):
            try:
                self._sweep_forecast_domain(domain, ledger)
            except Exception:
                logger.warning("signal settle: sweep failed (domain=%s)", domain, exc_info=True)

    @staticmethod
    def _budgeted(determinations: Iterable[Any]) -> Iterable[Any]:
        """Stop consuming the capture generator once the wall-clock budget is spent.

        Checked BETWEEN tickers, so the real ceiling is the budget plus one
        ticker's worth of venue timeout — bounded, which an unbudgeted pass is
        not. Whatever was already fetched is still stored; the remainder is
        re-offered next sweep by the ordinary cooldown machinery.
        """
        deadline = time.monotonic() + _DETERMINATION_MAX_SECONDS_PER_SWEEP
        for determination in determinations:
            yield determination
            if time.monotonic() >= deadline:
                logger.warning(
                    "venue determination: capture pass hit its %.0fs wall-clock "
                    "budget — remainder deferred to the next sweep",
                    _DETERMINATION_MAX_SECONDS_PER_SWEEP,
                )
                return

    def _stamped(self, determinations: Iterable[Any], now_s: float) -> Iterable[Any]:
        """Stamp each ticker's attempt as its fetch is CONSUMED (#2447). The fetcher is a
        generator that fetches one ticker per ``next()``, and ``_budgeted`` stops pulling
        between tickers, so a ticker the budget never reached is never stamped and stays
        eligible next sweep; stamping the whole batch up front suppressed it for a full
        cooldown (7 days for a finalized one, long enough to age out of its window)."""
        for determination in determinations:
            self._determination_last_attempt[determination.requested_ticker] = now_s
            yield determination

    def _configured_capture_candidates(self, domain: str, ledger_ids: set[str]) -> list[str]:
        """The CONFIGURED arm: this domain's configured contracts no ledger arm offers.

        Every id ever in ``contract_ids`` during this process that resolves to ``domain``
        (``_resolve_ledger_domain``: the registry, then the static ticker table; an id it
        cannot place is left out), in first-seen order, minus ``ledger_ids`` (a contract
        a ledger arm already offers is asked THERE, at that arm's priority) and minus the
        configured-arm dead letter. Empty outside ``_CONFIGURED_CAPTURE_DOMAINS``. Never
        raises."""
        if domain not in _CONFIGURED_CAPTURE_DOMAINS:
            return []
        try:
            known = self._determination_configured
            for raw in list(getattr(self._config, "contract_ids", None) or ()):
                cid = str(raw) if raw else ""
                if cid and cid not in known:
                    known[cid] = self._resolve_ledger_domain(cid)
            dead = self._determination_configured_dead
            return [
                cid
                for cid, d in known.items()
                if d == domain and cid not in ledger_ids and cid not in dead
            ]
        except Exception:
            logger.debug(
                "venue determination: configured lookup failed (domain=%s)", domain, exc_info=True
            )
            return []

    def _seed_configured_clock(
        self, configured: list[str], domain: str, now_s: float, wall_now: datetime
    ) -> list[str]:
        """Read the store's finalized timing for the configured ids not yet seen in this
        process, once each (verify F2, 2026-10-18). A ticker the store holds FINALIZED
        joins the terminal set, and, when this process has no attempt of its own, its
        last attempt is seeded from the stored last capture: the #2396 weekly clock and
        45-day window then hold it exactly as before the restart. The ledger arms keep
        that clock in SQL (``_FINALIZED_DUE_FOR_REASK``); this arm has no SQL behind it.
        An unread timing (None, or any error) holds the unseen ids out of this pass and
        retries them next pass: unknown is never "not finalized". Returns the ids this
        pass may consider."""
        seen = self._determination_configured_seen
        unseen = [cid for cid in configured if cid not in seen]
        if not unseen:
            return configured
        held = set(unseen)
        try:
            from sibyl.reality.determination_store import finalized_capture_timing

            timing = finalized_capture_timing(unseen, domain=domain)
            if timing is None:
                return [cid for cid in configured if cid not in held]
            seeds: dict[str, float] = {}
            for cid, (_first, last) in timing.items():
                if cid in held:
                    seeds[cid] = now_s - max(0.0, (wall_now - last).total_seconds())
        except Exception:
            logger.debug(
                "venue determination: configured timing read failed (domain=%s)",
                domain,
                exc_info=True,
            )
            return [cid for cid in configured if cid not in held]
        for cid in unseen:
            seen.add(cid)
            if cid in seeds:
                self._determination_terminal.add(cid)
                self._determination_last_attempt.setdefault(cid, seeds[cid])
        return configured

    def _dead_letter_configured_404s(
        self, determinations: Iterable[Any], configured: set[str]
    ) -> Iterable[Any]:
        """Count the venue's 404s for CONFIGURED-ARM tickers as they are consumed.

        A 404 from the live endpoint AND the archive (``fetch_determinations`` asks the
        archive on a live 404) means the venue has no such market: a typo or a delisting.
        ``_FORECAST_DEAD_LETTER_MISSES`` in a row dead-letters the ticker from the
        configured arm, so it is not re-asked hourly forever. A clean answer resets the
        count; a transient failure (429, 5xx, network) neither counts nor resets. A
        ledger arm's tickers are never counted here: their cadence is unchanged."""
        for determination in determinations:
            cid = determination.requested_ticker
            if cid in configured:
                if getattr(determination, "http_status", None) == 404:
                    misses = self._determination_configured_404s.get(cid, 0) + 1
                    self._determination_configured_404s[cid] = misses
                    if misses >= _FORECAST_DEAD_LETTER_MISSES:
                        self._determination_configured_dead.add(cid)
                        logger.info(
                            "venue determination: configured ticker %s dead-lettered after "
                            "%d consecutive venue 404s (no such market at the venue); a "
                            "restart retries it",
                            cid,
                            misses,
                        )
                elif determination.fetch_error is None:
                    self._determination_configured_404s.pop(cid, None)
            yield determination

    def _determination_backfill_candidates(
        self, domain: str
    ) -> tuple[list[str], list[str], list[str]]:
        """The backfill's three ARMS, kept apart, each in its persisted order. Never raises.

        ``uncaptured``: settled contracts with no usable finalized determination yet
        (``_UNCAPTURED_SETTLED`` in ``sibyl/reality/determination_store.py`` says why).
        ``review``: settled contracts under an OUTSTANDING outcome review, due a re-ask on
        their own cadence (#2394 panel G4). ``reask``: settled contracts the venue has
        finalized, due for a re-ask (#2396). The REVIEW and RE-ASK arms are each fetched
        with their OWN full limit (#2394 round 2 H2, and tau for #2396): sized from the raw
        uncaptured count, 200 cooling-down uncaptured tickers left them a limit of 0 every
        sweep and starved a due review, or a due re-ask, out of its window. Priority is the
        sweep's order of the arms, cut AFTER eligibility, never the fetch. Venue
        identifiers to ASK about; no value any produces ever reaches a stored column.

        WHO OWNS A TICKER UNDER AN OUTSTANDING REVIEW (#2394 round 3; one rule, in the SQL
        and in ``_capture_venue_determinations``' ``_due``):

        * inside ``VENUE_SETTLEMENT_BOUND`` of the episode's first review: the REVIEW arm
          alone, on the review's 24 h cadence. The re-ask SQL leaves it out
          (``review_since``).
        * past the bound: the RE-ASK arm, on the #2396 terminal rule (7-day cadence, 45
          days from the first finalized capture), so a review the venue never answered
          inside the bound is still asked. A never-finalized ticker is not in that arm, so
          past the bound nobody asks it.
        * the UNCAPTURED arm never holds one, inside or past the bound: a frozen
          past-bound head on its ORDER BY / LIMIT walled the arm off (round 3 H3).
        """
        try:
            from sibyl.reality.determination_store import (
                VENUE_SETTLEMENT_BOUND,
                finalized_due_for_reask,
                review_due_for_reask,
                uncaptured_settled_tickers,
            )

            now = _determination_wall_now()
            since = now - timedelta(days=_DETERMINATION_BACKFILL_DAYS)
            uncaptured = uncaptured_settled_tickers(
                domain, since=since, limit=_DETERMINATION_BACKFILL_LIMIT
            )
            seen = set(uncaptured)
            review = [
                cid
                for cid in review_due_for_reask(
                    domain,
                    review_since=now - VENUE_SETTLEMENT_BOUND,
                    asked_before=now - timedelta(seconds=_REVIEW_REASK_S),
                    limit=_DETERMINATION_BACKFILL_LIMIT,
                )
                if cid not in seen
            ]
            seen |= set(review)
            reask = finalized_due_for_reask(
                domain,
                finalized_since=since,
                review_since=now - VENUE_SETTLEMENT_BOUND,
                asked_before=now - timedelta(seconds=_FINALIZED_REASK_S),
                limit=_DETERMINATION_BACKFILL_LIMIT,
            )
            return uncaptured, review, [cid for cid in reask if cid not in seen]
        except Exception:
            logger.debug(
                "venue determination: backfill lookup failed (domain=%s)", domain, exc_info=True
            )
            return [], [], []

    def _capture_venue_determinations(self, domain: str, contract_ids: set[str]) -> None:
        """Append the venue's own determination for ``contract_ids`` (ADR-031 §1.0).

        The independent realize leg's producer. Reads the venue's public market
        endpoint and appends ``result`` / ``status`` / ``ticker`` verbatim to
        ``venue_determination``; nothing of ours stands between the venue's bytes
        and the stored row (see ``sibyl/reality/kalshi_determination.py``).

        Never raises. It is also BOUNDED IN TIME (``_DETERMINATION_MAX_SECONDS_PER_
        SWEEP``) because the fetch is synchronous and on the settle path: an
        unbudgeted pass against a hanging venue would stall weather settlement for
        ~16 minutes, and "never blocks a settlement" is only true of exceptions
        unless the clock is bounded too.

        Selection, and why each clause is here:

        * ``domain`` must be in ``_DETERMINATION_CAPTURE_DOMAINS`` — weather and economics.
        * the candidate pool is the sweep's OPEN contracts **plus a BACKFILL** of
          settled ledger contracts that still carry no usable FINALIZED
          determination. Open rows alone are not enough: a contract leaves that set
          the instant its row settles, and a row can settle BEFORE the venue
          finalises. Since #2326 that happens on a ``determined`` verdict past the
          24h cap; before #2313 it happened on an NWS observation, when the last
          capture could read ``result=''``. Either way nothing would ever re-ask. The open
          contracts include this book's HELD ones (the rows with real money on
          them), which the sweep offers here but never to its forecast-settle call
          (#2345). The backfill cannot be what reaches them: since #2313 a held weather position
          settles only on a captured verdict, so until one is captured it has no
          settled row for the backfill to find.
          The backfill does NOT reach a DEAD-LETTERED contract: that one never settles, so
          it has no settled ledger row — and for the same reason it is not in the
          check's denominator either. See `src/sibyl/reality/README.md` for that
          limit, which is not closed here.
        * in ``_CONFIGURED_CAPTURE_DOMAINS`` (economics) the pool also holds the book's
          CONFIGURED contracts that no ledger arm offers (``_configured_capture_
          candidates``): a contract the book models and always SKIPs has no ledger row,
          so neither arm above ever reached it (KXCPI-26SEP on gmk, 2026-10-18). Same
          cadence, terminal rule and budget as everything else, LAST in priority; a
          configured-only ticker the venue 404s is dead-lettered from that arm
          (``_dead_letter_configured_404s``). Nothing here writes the ledger or
          settles, and the check's denominator is settled ledger rows; but these rows
          DO refresh the check's domain-wide capture freshness, and so R1's verdict on
          it, by intent (see ``_CONFIGURED_CAPTURE_DOMAINS``). A finalized one keeps
          the store's clock across a restart (``_seed_configured_clock``). After a
          SICK pass (a consumed fetch failed transiently, ``_is_transient_fetch_
          failure``, or the pass raised; a 404 is an answer, not a failure) the arm sits
          out until a pass completes clean or an hour has passed since the arm last
          ran; after a pass the wall-clock budget CUT on an answering venue it sits out
          only while ledger work is due, inside the same hour.
        * a ticker the venue has already answered with a non-empty ``result`` AND a
          ``finalized`` status is TERMINAL: it leaves the hourly cadence, and is
          re-asked only once per ``_FINALIZED_REASK_S`` while within
          ``_DETERMINATION_BACKFILL_DAYS`` of its first usable finalized capture IN THE
          STORE (#2396: the venue may adjust a settled market, Rule 5.17(g)(3); one
          durable anchor, which a restart never resets). A ``determined`` answer
          is NOT terminal — it is re-asked like any other until the venue finalizes it
          (#2326; see ``CaptureSummary``).
        * everything else is re-asked at most once per ``_DETERMINATION_RECAPTURE_S``.
          Crucially, "the venue has not settled this yet" is NOT terminal — marking
          it so would leave the contract permanently uncaptured the moment it did
          settle, which is the fail-open shape this instrument exists to detect.
        * a ticker under an OUTSTANDING outcome review keeps the review's timing whichever
          arm offers it, inside ``VENUE_SETTLEMENT_BOUND``; past it, only the re-ask arm
          asks it, on the terminal rule (the ownership rule in
          ``_determination_backfill_candidates``).
        * at most ``_DETERMINATION_MAX_PER_SWEEP`` fetches per pass, the arms in order
          (open, then the uncaptured backfill, then the outstanding reviews, then the
          re-asks, then the configured arm; never one cross-arm sort), each
          least-recently-attempted first, then its own stable order. A ticker's attempt
          is stamped as its fetch is consumed, so whatever the wall-clock budget cuts
          off stays eligible next sweep (#2447).
        """
        import os

        if domain not in _DETERMINATION_CAPTURE_DOMAINS:
            return
        if os.environ.get(_DETERMINATION_CAPTURE_FLAG, "1").strip() == "0":
            if not self._determination_disabled_logged:
                self._determination_disabled_logged = True
                logger.warning(
                    "venue determination: capture DISABLED by %s=0 (domain=%s) — the "
                    "ADR-031 instrument is not running on this host, and every row "
                    "settled from now on will report missing:no_capture",
                    _DETERMINATION_CAPTURE_FLAG,
                    domain,
                )
            return
        now_s = time.monotonic()
        uncaptured, review, reask = self._determination_backfill_candidates(domain)
        open_ids = {cid for cid in contract_ids if cid}
        uncaptured = [cid for cid in uncaptured if cid not in open_ids]
        review = [cid for cid in review if cid not in open_ids]
        reask = [cid for cid in reask if cid not in open_ids]
        # The CONFIGURED arm (economics): contracts the book models that no ledger arm
        # offers. Empty for every other domain.
        configured = self._configured_capture_candidates(
            domain, {*open_ids, *uncaptured, *review, *reask}
        )
        wall_now = _determination_wall_now()
        in_hold_window = (
            now_s - self._determination_configured_in_at.get(domain, float("-inf"))
            < _DETERMINATION_RECAPTURE_S
        )
        if configured and domain in self._determination_configured_troubled and in_hold_window:
            # The last pass was sick (a transient fetch failure, or it raised) and the arm
            # ran within the hour: it sits out (verify budget S7).
            configured = []
        # The last pass was cut on an answering venue: the arm yields to ledger work only
        # (applied once the ledger arms' eligibility is known, below).
        cut_hold = in_hold_window and domain in self._determination_configured_cut
        if configured:
            configured = self._seed_configured_clock(configured, domain, now_s, wall_now)
        # A TERMINAL ticker's window runs from its first finalized capture IN THE STORE
        # (#2396: one durable anchor, never an in-memory one a restart resets). An
        # unreadable anchor keeps it out this pass: the backfill's re-ask arm still
        # reaches it on the same clock.
        terminal = [
            c
            for c in (*open_ids, *uncaptured, *reask, *configured)
            if c in self._determination_terminal
        ]
        anchors: dict[str, datetime] = {}
        if terminal:
            from sibyl.reality.determination_store import first_finalized_at

            anchors = first_finalized_at(terminal) or {}
        # An OUTSTANDING outcome review keeps ITS OWN timing whichever arm offers the
        # ticker (#2394 round 2 H3): an open contract would otherwise fall to the hourly
        # ask with no episode bound, and the SQL arms are read at a different instant from
        # this. Read for every candidate, once; an unreadable read leaves the arms' own
        # rules (the review arm's SQL still decides).
        from sibyl.reality.determination_store import (
            VENUE_SETTLEMENT_BOUND,
            outstanding_review_timing,
        )

        reviews = (
            outstanding_review_timing(
                {*open_ids, *uncaptured, *review, *reask, *configured}, domain=domain
            )
            or {}
        )
        reask_set = set(reask)

        def _due(cid: str) -> bool:
            since_last = now_s - self._determination_last_attempt.get(cid, float("-inf"))
            if cid in reviews:
                # The ownership rule (``_determination_backfill_candidates``). Inside
                # VENUE_SETTLEMENT_BOUND of the episode's first review, Rule 7.1(b): once
                # per 24 h after the last capture, and never twice in one process within
                # the hourly throttle. Past it, only the re-ask arm asks it, on the
                # #2396 terminal rule below (#2394 round 3 R3-REG-2).
                first_review, last_capture = reviews[cid]
                if wall_now - first_review <= VENUE_SETTLEMENT_BOUND:
                    return (
                        wall_now - last_capture >= timedelta(seconds=_REVIEW_REASK_S)
                        and since_last >= _DETERMINATION_RECAPTURE_S
                    )
                if cid not in reask_set:
                    return False
            if cid not in self._determination_terminal:
                return since_last >= _DETERMINATION_RECAPTURE_S
            first = anchors.get(cid)
            return (
                first is not None
                and wall_now - first <= timedelta(days=_DETERMINATION_BACKFILL_DAYS)
                and since_last >= _FINALIZED_REASK_S
            )

        def _review_arm_due(cid: str) -> bool:
            # The review arm's SQL already decided it is due; the timing read agrees, or,
            # unread, the hourly throttle alone holds it.
            if cid in reviews:
                return _due(cid)
            since_last = now_s - self._determination_last_attempt.get(cid, float("-inf"))
            return since_last >= _DETERMINATION_RECAPTURE_S

        def _eligible(cids: list[str], due: Any = _due) -> list[str]:
            # Least recently attempted first (never attempted: -inf), then the arm's
            # own STABLE order (a backfill arm's persisted SQL order; the open set's id).
            rank = {cid: i for i, cid in enumerate(cids)}
            picked = [cid for cid in cids if due(cid)]
            picked.sort(
                key=lambda cid: (
                    self._determination_last_attempt.get(cid, float("-inf")),
                    rank[cid],
                )
            )
            return picked

        # The ARMS take the budget in order, never in one cross-arm sort (#2396 round 1:
        # a merged sort let a re-ask outrank a contract with no verdict at all). OPEN
        # contracts first: dated weather tickers sort older-first, so a merged pool would
        # hand every slot to the backfill, and the backfill is a healer; it does not get to
        # outrank what it heals. Then the UNCAPTURED arm, the larger hole; then an
        # OUTSTANDING REVIEW (#2394 G4: its SQL already decided it is due, so the finalized
        # ticker's #2396 window and cadence never hold it back); then the re-asks. The
        # budget is cut AFTER eligibility (round 2 H2), so cooling-down tickers never
        # take a slot from a due one.
        eligible = (
            _eligible(sorted(open_ids))
            + _eligible(uncaptured)
            + _eligible(review, due=_review_arm_due)
            + _eligible(reask)
        )
        if not (cut_hold and eligible):
            eligible += _eligible(configured)
        if not eligible:
            return
        batch = eligible[:_DETERMINATION_MAX_PER_SWEEP]
        if configured and not set(configured).isdisjoint(batch):
            self._determination_configured_in_at[domain] = now_s
        # What this pass consumed, and how many of those failed transiently: the
        # configured arm's hold reads them (a cut pass is CUT, a transient failure SICK).
        consumed = [0, 0]

        def _counted(determinations: Iterable[Any]) -> Iterable[Any]:
            for determination in determinations:
                consumed[0] += 1
                if _is_transient_fetch_failure(determination):
                    consumed[1] += 1
                yield determination

        try:
            from sibyl.reality.determination_store import DeterminationStore
            from sibyl.reality.kalshi_determination import fetch_determinations

            store = DeterminationStore()
            fetched: Iterable[Any] = fetch_determinations(batch)
            if configured:
                fetched = self._dead_letter_configured_404s(fetched, set(configured))
            summary = store.record_many(
                _counted(self._budgeted(self._stamped(fetched, now_s))), domain=domain
            )
        except Exception:
            self._determination_configured_troubled.add(domain)
            self._determination_configured_cut.discard(domain)
            logger.warning(
                "venue determination: capture pass failed (domain=%s, n=%d)",
                domain,
                len(batch),
                exc_info=True,
            )
            return

        # A capture is terminal only when the venue itself answered with a
        # non-empty result AND echoed back the ticker we asked about. The store
        # counts that as `n_usable`; recover the exact ids by re-reading nothing —
        # the fetcher is a generator, so terminality is decided here from what the
        # store already classified, per ticker, in `record_many`.
        for cid in summary.terminal_tickers:
            self._determination_terminal.add(cid)
        # SICK = a consumed fetch failed transiently (a timeout, a network error, a 429, a
        # 5xx; never a 404 or another answer). CUT = otherwise, the wall-clock budget left
        # part of the batch unconsumed (a pass that consumed its whole batch is not cut,
        # however long it took). A clean pass clears both.
        sick = consumed[1] > 0
        cut = not sick and consumed[0] < len(batch)
        if sick:
            self._determination_configured_troubled.add(domain)
        else:
            self._determination_configured_troubled.discard(domain)
        if cut:
            self._determination_configured_cut.add(domain)
        else:
            self._determination_configured_cut.discard(domain)

        if summary.n_failed or summary.n_fetch_error or summary.n_unverifiable:
            logger.warning(
                "venue determination (domain=%s): attempted=%d recorded=%d usable=%d "
                "store_failed=%d fetch_error=%d unverifiable=%d — a settled ledger row "
                "with no usable determination FAILS check_determination_agreement.py",
                domain,
                summary.n_attempted,
                summary.n_recorded,
                summary.n_usable,
                summary.n_failed,
                summary.n_fetch_error,
                summary.n_unverifiable,
            )
        elif summary.n_recorded:
            logger.info(
                "venue determination (domain=%s): recorded %d determination(s), %d usable",
                domain,
                summary.n_recorded,
                summary.n_usable,
            )

    def _sweep_forecast_domain(self, domain: str, ledger: Any) -> None:
        """One domain's forecast-settle pass — see ``_settle_signal_forecasts``."""
        bus = self._settlement_bus
        if bus is None:  # caller-gated; re-narrowed here for mypy (union-attr)
            return
        try:
            open_rows = ledger.open_forecast_rows_for_domain(domain)
        except Exception:
            logger.debug(
                "signal settle: open-forecast lookup failed (domain=%s)", domain, exc_info=True
            )
            return
        if not open_rows:
            # Nothing open, but the BACKFILL still has settled contracts to ask about: a
            # book whose every forecast settled (an economics list that rotted, #2533) must
            # not stop the instrument. Gated, budgeted and fail-soft inside (#2538 panel).
            self._capture_venue_determinations(domain, set())
            return
        full_window = len(open_rows) >= _OPEN_FORECAST_DEFAULT_LIMIT

        held = set(self._pnl_tracker.open_position_ids)
        idents_by_cid: dict[str, list[dict[str, Any]]] = {}
        held_open: set[str] = set()
        for r in open_rows:
            cid = str(r["contract_id"])
            if cid in held:
                # This book's positions settle via _settle_expired with real PnL, never
                # through the forecast settler below. They are still ASKED about (#2345).
                held_open.add(cid)
                continue
            idents_by_cid.setdefault(cid, []).append(r)

        # Dead-letter exclusion (head-of-line fix, 2026-07-02): contracts the settler
        # already failed to resolve _FORECAST_DEAD_LETTER_MISSES consecutive sweeps
        # are excluded from the settler CALL only — the ledger query above still
        # returns them (rows stay open + visible; a restart clears the set).
        dead = self._forecast_dead_letter.setdefault(domain, set())
        # A last-fair-price contract (#2393) is excluded under its NAME, never retried as
        # if it might still resolve to yes/no; see `_forecast_fractional`.
        excluded = self._forecast_fractional.setdefault(domain, set())
        attempted = set(idents_by_cid) - dead - excluded

        # ADR-031 §1.0: capture the VENUE's own determination for these contracts
        # BEFORE our settler runs, and independently of what it returns. Ordering is
        # the claim — a capture placed after the settler and gated on its output
        # would record the venue's verdict only where our parser already produced
        # one, so the two columns could never disagree about a contract our parser
        # got wrong, which is the only disagreement worth having. Fail-soft.
        #
        # The held contracts go to the capture too, and it runs BEFORE both early
        # returns below (#2345). Since #2313 a weather position settles only on a
        # captured venue verdict, which `_settle_expired` reads back through the
        # settler; skipping held contracts here left a held position PENDING unless
        # some OTHER book's sweep happened to ask for its verdict. The capture's own cap and
        # least-recently-asked order still bound the fetches. With nothing to ask
        # (every unheld contract dead-lettered, none held) it is skipped, as before.
        if attempted or held_open:
            self._capture_venue_determinations(domain, attempted | held_open)
        if not attempted:
            if idents_by_cid:
                self._note_full_window_zero(domain, full_window)
            return

        try:
            settlements = self._contract_settler(attempted)  # type: ignore[misc]
        except Exception:
            logger.warning("signal settle: settler error (domain=%s)", domain, exc_info=True)
            return

        # Consecutive-miss accounting: resolved contracts reset; unresolved ones
        # count up and dead-letter at the threshold (one INFO log on entry).
        #
        # PENDING is not a miss (PR #2162). A settler that returns a
        # SettlementBatch names the ids whose truth does not exist YET — a FOMC
        # meeting still ahead, a FRED print not yet published, a release date not
        # reached. Those reset the count exactly like a resolve: the settler has
        # positively recognised the contract, so nothing is unresolvable about it.
        # Before this, a 60-second poll dead-lettered every not-yet-due row within
        # three sweeps and never asked again until a restart.
        resolved = {str(item[0]) for item in settlements}
        pending = settlement_pending_ids(settlements) & attempted
        prev_pending = self._forecast_settle_pending.get(domain, set())
        if pending - prev_pending:
            logger.info(
                "signal settle: %d contract(s) PENDING (domain=%s) — settlement truth "
                "not yet available; retried every sweep, never counted toward "
                "dead-letter (newly pending: %s)",
                len(pending),
                domain,
                sorted(pending - prev_pending)[:5],
            )
        self._forecast_settle_pending[domain] = set(pending)
        # The venue settled these at a PRICE (#2393). A record-only row is not settled
        # (a 99c is not a yes/no label, and a NULL outcome reads as NO to readers that
        # only filter `settled_at`); it is excluded under the reason's name. Not a miss
        # either: nothing about it is unresolved, so it never dead-letters.
        fractional = set(settlement_fractional_payouts(settlements)) & attempted
        if fractional - excluded:
            from sibyl.reality.determination_store import SETTLE_REASON_FRACTIONAL

            for cid in sorted(fractional - excluded):
                logger.info(
                    "signal settle: %s (domain=%s) settled at the venue's last fair price — "
                    "its record-only rows are EXCLUDED as %s, never labelled yes/no and "
                    "not dead-lettered",
                    cid,
                    domain,
                    SETTLE_REASON_FRACTIONAL,
                )
            excluded.update(fractional)
        misses = self._forecast_settle_misses.setdefault(domain, {})
        for cid in attempted:
            if cid in resolved or cid in pending or cid in fractional:
                misses.pop(cid, None)
                continue
            n_miss = misses.get(cid, 0) + 1
            if n_miss >= _FORECAST_DEAD_LETTER_MISSES:
                misses.pop(cid, None)
                dead.add(cid)
                self._forecast_dead_letter_total += 1
                logger.info(
                    "signal settle: dead-lettered %s (domain=%s) after %d consecutive "
                    "unresolved sweeps — excluded from settler calls until restart "
                    "(total dead-lettered=%d)",
                    cid,
                    domain,
                    n_miss,
                    self._forecast_dead_letter_total,
                )
            else:
                misses[cid] = n_miss

        now = datetime.now(UTC)
        n_published = 0
        for item in settlements:
            cid = str(item[0])
            favorable = bool(item[1])
            realized_value = item[2] if len(item) > 2 else None
            # Where this verdict came from, defaulted exactly as `realized_value` is.
            # A settler that does not say keeps the ledger's own "forecast" default, so
            # every domain but weather is byte-behaviour-unchanged.
            settle_reason = str(item[3]) if len(item) > 3 else "forecast"
            # Settle + publish PER LEDGER IDENTITY — one contract can hold open rows
            # from several (model, version) cohorts; each is its own scoreboard series.
            for ident in idents_by_cid.get(cid, []):
                if not ident.get("model_id"):
                    continue
                # Back-fill the ledger DIRECTLY, settling EVERY open row for the
                # (contract, identity) — a restart resets the in-memory record-once
                # guard, so a re-scan can mint a second open row per contract;
                # settling only one would orphan the rest.
                try:
                    n = ledger.mark_settled_forecasts(
                        contract_id=cid,
                        model_id=str(ident["model_id"]),
                        model_version=ident.get("model_version"),
                        outcome=favorable,
                        realized_value=realized_value,
                        settled_at=now,
                        settle_reason=settle_reason,
                    )
                except Exception:
                    logger.warning(
                        "signal settle: ledger back-fill failed for %s", cid, exc_info=True
                    )
                    continue  # leave rows open + un-suppressed; retry next cycle
                if n <= 0:
                    continue  # already settled (idempotent) — no redundant recompute
                # Only NOW (durable write succeeded) suppress the scanner so it stops
                # re-signalling a resolved market, and trigger the scoreboard
                # recompute. These are past-date (the settler skips future dates), so
                # suppression is correct.
                self._settled_contract_ids.add(cid)
                bus.publish_measurement(
                    SettlementEvent(
                        contract_id=cid,
                        predicted_prob=float(ident.get("predicted_prob") or 0.5),
                        outcome=favorable,
                        realized_pnl_cents=0,  # observe-only: no position, no P&L
                        side="yes",
                        domain=domain,
                        settled_at=now,
                        prediction_id=ident.get("prediction_id"),
                        model_id=ident.get("model_id"),
                        model_version=ident.get("model_version"),
                        regime_id=ident.get("regime_id"),
                        realized_value=realized_value,
                    )
                )
                n_published += 1
        if n_published:
            logger.info(
                "signal settle: published %d un-traded signal outcome(s) on the "
                "measurement channel (domain=%s)",
                n_published,
                domain,
            )
        else:
            self._note_full_window_zero(domain, full_window)

    def _note_full_window_zero(self, domain: str, full_window: bool) -> None:
        """Count + surface a full-window-settled-0 sweep (head-of-line signature,
        2026-07-02): the ledger returned a FULL window of open identities yet nothing
        settled durably — previously indistinguishable from nothing-due. INFO on the
        first occurrence per domain, DEBUG after (rate-limited)."""
        if not full_window:
            return
        n = self._forecast_full_window_zero.get(domain, 0) + 1
        self._forecast_full_window_zero[domain] = n
        msg = (
            "signal settle: FULL window fetched but 0 settled (domain=%s, n=%d) — "
            "backlog may be pinned by unresolvable contracts"
        )
        if n == 1:
            logger.info(msg, domain, n)
        else:
            logger.debug(msg, domain, n)

    @staticmethod
    def _crypto_event_stem(contract_id: str) -> str:
        """Event id for a crypto bracket contract — the ticker minus the trailing
        ``-{B,T,L}strike`` bracket suffix (``KXETH-26JUN2901-B1600`` →
        ``KXETH-26JUN2901``). Used only as a fallback when the ledger row carries no
        ``event_ticker``."""
        return contract_id.rsplit("-", 1)[0] if "-" in contract_id else contract_id

    def _crypto_event_expired(self, rows: list[dict[str, Any]]) -> bool:
        """True if the event's settlement time has passed — OR can't be determined,
        in which case we defer to Kalshi's ``finalized`` status (fetch + let the
        result gate it). Returns False ONLY for a confidently-parsed FUTURE expiry, so
        an in-flight partition isn't fetched from Kalshi every cycle. Fail-open."""
        cid = str(rows[0].get("contract_id") or "") if rows else ""
        if not cid:
            return True
        try:
            meta = _CRYPTO_PARSER.parse(cid)
            extra = getattr(meta, "extra", None) or {}
            y, mo, d = extra.get("expiry_year"), extra.get("expiry_month"), extra.get("expiry_day")
            if y is None or mo is None or d is None:
                return True  # unknown expiry → let Kalshi's finalized-status be the gate
            hh = int(extra.get("expiry_hour_utc") or 23)
            mm = int(extra.get("expiry_minute_utc") or 59)
            expiry = datetime(int(y), int(mo), int(d), hh, mm, tzinfo=UTC)
            now = datetime.now(UTC)
            if expiry < now - timedelta(days=_CRYPTO_SETTLE_MAX_AGE_DAYS):
                return False  # too old to ever complete → stop re-polling Kalshi
            return expiry <= now
        except Exception:
            return True  # parse failure → fetch + let Kalshi decide

    def _settle_crypto_brackets(self) -> None:
        """Settle recorded crypto scalar-bracket predictions from Kalshi's AUTHORITATIVE
        public result so the event-level RPS scoreboard gets data — ADR-021 #44 crypto-void.

        The paper position-settler skips ``between`` brackets when it can't read Kalshi
        (the paper unit has no creds → the 0-settled void). This OBSERVE-ONLY sweep
        resolves the void via a read-only PUBLIC Kalshi result fetch — NOT a spot guess
        (a unanimous 7-provider panel review rejected spot-at-expiry: a price-vs-bracket
        guess flips two adjacent brackets at a boundary and poisons RPS, and mixing
        sources stratifies the bootstrap CIs). Settled on the MEASUREMENT channel only,
        so a forecast-only outcome never reaches the money/validator/anomaly/drift
        subscribers.

        LEDGER-WIDE (Phase-1 shadow-forecaster generalization, 2026-07-04): the fetch is
        domain-wide (``open_forecast_rows_for_domain``), not scoped to the configured
        ``tournament_model_id``/``production_model_id`` — a contract can carry open rows
        from SEVERAL ledger identities at once (production + an in-process
        ``ShadowForecaster``, or a demoted shadow's stranded history). Kalshi's result for
        a contract is identity-independent, so each contract is resolved against Kalshi
        ONCE per event and the outcome is fanned out to every identity holding an open row
        on it. This also HEALS historical stranding: a demoted shadow's old open rows
        settle on the next sweep, same as production's — bounded by the
        ``_CRYPTO_SETTLE_MAX_AGE_DAYS`` re-poll cut-off (events expired longer ago than
        that are never re-fetched from Kalshi, so their rows stay open by design). To make
        the heal actually reach stranded identities, the fetch loop deliberately does NOT
        gate on ``_settled_contract_ids`` (same stance as ``_settle_signal_forecasts``):
        that set is keyed on bare contract_id and durably persisted, so production's past
        settles would discard a shadow's still-open rows on the same contracts before the
        identity grouping ever saw them. Re-sweeps are free — ``mark_settled_forecasts``
        is idempotent (``settled_at IS NULL``) and ``n<=0`` never re-publishes. The
        reconciliation guard (``event_has_settled_bracket``) is evaluated PER IDENTITY — a
        prior partial settle can leave one identity's partition touched while another's is
        still clean, so a tripped guard drops only that identity's rows for this event, not
        the whole event.

        Per-EVENT joint resolution — the partition is the settlement unit, not the row:
        an event is settled ONLY when every open bracket is FINALIZED on Kalshi and
        EXACTLY ONE settled YES (a valid mutually-exclusive partition). Otherwise the
        whole event is skipped + left open (the RPS scorer's completeness gate excludes
        incomplete/multi-YES partitions anyway, so a partial settle would just sit
        un-scored). Idempotent (``mark_settled_forecasts`` on ``settled_at IS NULL``).
        Fail-soft per contract AND per identity — never raises into the settle loop.
        """
        if self._settlement_bus is None:
            return
        domain = self._process_ledger_domain()
        if domain not in _SCALAR_BRACKET_FORECAST_DOMAINS:
            return
        try:
            if self._alpha_ledger is None:
                from sibyl.learning.alpha_event_ledger import AlphaEventLedger

                self._alpha_ledger = AlphaEventLedger()
            open_rows = self._alpha_ledger.open_forecast_rows_for_domain(domain)
        except Exception:
            logger.debug("crypto bracket settle: open-row lookup failed", exc_info=True)
            return
        if not open_rows:
            return
        ledger = self._alpha_ledger
        if ledger is None:  # mypy guard
            return

        # Group open brackets by EVENT (the partition is the settlement unit). A
        # contract can appear more than once here — one row per (model_id,
        # model_version) ledger identity holding it open — all sharing the same
        # real-world Kalshi resolution.
        by_event: dict[str, list[dict[str, Any]]] = {}
        for r in open_rows:
            cid = str(r.get("contract_id") or "")
            if not cid:
                continue
            # Deliberately NOT gated on self._settled_contract_ids (the sibling
            # _settle_signal_forecasts' documented stance): that set is keyed on
            # bare contract_id, durably persisted (checkpoint + settlements.jsonl),
            # and populated by production's settles — gating here would discard a
            # shadow (or demoted-shadow) identity's still-open rows on any contract
            # production already settled, silently defeating the multi-identity
            # heal. The ledger query already excludes settled rows, and
            # mark_settled_forecasts is idempotent (settled_at IS NULL) with
            # n<=0 never re-publishing, so re-sweeps are free.
            eid = str(r.get("event_ticker") or "") or self._crypto_event_stem(cid)
            if eid:
                by_event.setdefault(eid, []).append(r)
        # Only resolve EXPIRED events — don't fetch Kalshi for in-flight partitions.
        expired = {e: rows for e, rows in by_event.items() if self._crypto_event_expired(rows)}
        if not expired:
            return

        from sibyl.domains.crypto.data.kalshi_public_results import fetch_kalshi_public_results

        resolver = self._kalshi_bracket_resolver or fetch_kalshi_public_results
        now = datetime.now(UTC)
        n_events = 0
        ident_settled: dict[str, int] = {}  # "model_id:vN" → rows settled this cycle
        for eid, rows in expired.items():
            ev_ticker = str(rows[0].get("event_ticker") or "")

            # Split this event's open rows by ledger IDENTITY, then apply the
            # reconciliation guard PER IDENTITY (panel review): if ANY bracket
            # already settled for a given (model_id, model_version) — by another
            # path, or by a prior partial settle of this sweep — that identity's
            # open-subset n_yes check would be unsound, so its rows are dropped
            # for this cycle. Other identities on the same event are unaffected.
            by_identity: dict[tuple[str, Any], list[dict[str, Any]]] = {}
            for r in rows:
                mid = r.get("model_id")
                if not mid:
                    continue
                by_identity.setdefault((str(mid), r.get("model_version")), []).append(r)
            if not by_identity:
                continue

            surviving: dict[tuple[str, Any], list[dict[str, Any]]] = {}
            for (mid, mver), ident_rows in by_identity.items():
                if ev_ticker and ledger.event_has_settled_bracket(
                    event_ticker=ev_ticker, model_id=mid, model_version=mver
                ):
                    continue
                surviving[(mid, mver)] = ident_rows
            if not surviving:
                continue  # every identity's partition already touched — nothing to do

            # Resolve each CONTRACT's Kalshi outcome ONCE — the real-world result is
            # identity-independent — over the union of surviving identities'
            # recorded brackets, then fan the outcome out per identity below.
            cids = sorted({str(r["contract_id"]) for grp in surviving.values() for r in grp})
            try:
                results = resolver(cids)
            except Exception:
                logger.warning("crypto bracket settle: resolver error for %s", eid, exc_info=True)
                continue
            outcomes = {cid: results.get(cid) for cid in cids}
            # Joint completeness: EVERY open bracket finalized + EXACTLY ONE yes.
            if any(o is None for o in outcomes.values()):
                continue  # not all finalized — partial; the scorer would exclude it anyway
            n_yes = sum(1 for o in outcomes.values() if o == "yes")
            if n_yes != 1:
                logger.warning(
                    "crypto bracket settle: event %s has %d YES across %d finalized "
                    "bracket(s) (expected exactly 1) — skipping to protect partition "
                    "integrity",
                    eid,
                    n_yes,
                    len(cids),
                )
                continue
            settled_any = False
            for (mid, mver), ident_rows in surviving.items():
                for r in ident_rows:
                    cid = str(r["contract_id"])
                    favorable = outcomes[cid] == "yes"
                    try:
                        n = ledger.mark_settled_forecasts(
                            contract_id=cid,
                            model_id=mid,
                            model_version=mver,
                            outcome=favorable,
                            realized_value=None,  # RPS scores the partition, not a scalar
                            settled_at=now,
                        )
                    except Exception:
                        logger.warning(
                            "crypto bracket settle: back-fill failed for %s (model=%s v%s)",
                            cid,
                            mid,
                            mver,
                            exc_info=True,
                        )
                        continue  # this identity's row stays open; others unaffected
                    if n <= 0:
                        continue
                    # Ledger is the source of truth + the scoreboard recomputes the
                    # FULL window from it on ANY published event, so a single
                    # publish failure doesn't lose this bracket (a sibling's
                    # publish re-includes it) — but isolate it so one bus error
                    # can't abort the rest of the partition.
                    self._settled_contract_ids.add(cid)
                    settled_any = True
                    ident_key = f"{mid}:v{mver}"
                    ident_settled[ident_key] = ident_settled.get(ident_key, 0) + 1
                    try:
                        self._settlement_bus.publish_measurement(
                            SettlementEvent(
                                contract_id=cid,
                                predicted_prob=float(r.get("predicted_prob") or 0.0),
                                outcome=favorable,
                                realized_pnl_cents=0,  # observe-only: no position, no P&L
                                side="yes",
                                domain=domain,
                                settled_at=now,
                                prediction_id=r.get("prediction_id"),
                                model_id=mid,
                                model_version=mver,
                                regime_id=r.get("regime_id"),
                            )
                        )
                    except Exception:
                        logger.error(
                            "crypto bracket settle: measurement publish failed for %s "
                            "(ledger settled; scoreboard recomputes on the next event)",
                            cid,
                            exc_info=True,
                        )
            if settled_any:
                n_events += 1
        if n_events:
            logger.info(
                "crypto bracket settle: settled %d event partition(s) from Kalshi public "
                "results (domain=%s, identities: %s)",
                n_events,
                domain,
                ", ".join(f"{k}={n}" for k, n in sorted(ident_settled.items())),
            )

    def _contract_event_date(self, contract_id: str) -> str | None:
        """ISO event date parsed from a contract id, or None if unknown.

        Uses the domain registry parser metadata (weather ``target_date``,
        MLB/NHL ``game_date``, economics' release calendar). Returns None —
        the caller keeps the contract, fail-open — when no registry is wired, no parser matches, the
        metadata carries no date, or the date string is malformed. Results
        are cached: the event date encoded in a ticker never changes.
        """
        if contract_id in self._event_date_cache:
            return self._event_date_cache[contract_id]
        event_date: str | None = None
        if self._domain_registry is not None:
            try:
                meta = self._domain_registry.parse_contract(contract_id)
                extra = getattr(meta, "extra", None) or {}
                raw = extra.get("target_date") or extra.get("game_date")
                if raw is None and getattr(meta, "domain", None) == "economics":
                    # Economics ids carry year/month, not a date: read the date the
                    # outcome is determined from the settler's own release calendar
                    # (2026-10-10: the book was pricing decided Jul–Sep events).
                    from sibyl.domains.economics.release_calendar import resolution_date

                    resolved = resolution_date(getattr(meta, "contract_type", None), extra)
                    raw = resolved.isoformat() if resolved is not None else None
                if isinstance(raw, str):
                    date.fromisoformat(raw)  # validate — raises on garbage
                    event_date = raw
            except Exception:
                event_date = None  # fail-open: keep the contract
        self._event_date_cache[contract_id] = event_date
        return event_date

    def _filter_expired_contracts(self) -> None:
        """Drop settled / past-dated contracts from the scan universe.

        Two drop conditions (audit 2026-06-09 F#18), both scoped to
        contracts WITHOUT an open position (held contracts must keep
        receiving price updates for exits + settlement):

        * the contract settled in this process (``_settled_contract_ids``) —
          a refresher may re-discover it while Kalshi still lists the market
          open, and re-signaling it books phantom paper P&L;
        * the parsed event date is older than today-1 (UTC) — the outcome is
          already determined, so any fill is free fake P&L at frozen prices.

        Fail-open: ids with no parseable event date are kept.
        """
        ids = self._config.contract_ids
        if not ids:
            return
        try:
            open_ids = set(self._pnl_tracker.open_position_ids)
        except Exception:
            open_ids = set()
        cutoff = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
        kept: list[str] = []
        dropped: list[str] = []
        for cid in ids:
            if cid in open_ids:
                kept.append(cid)
                continue
            if cid in self._settled_contract_ids:
                dropped.append(cid)
                continue
            event_date = self._contract_event_date(cid)
            if event_date is not None and event_date < cutoff:
                dropped.append(cid)
            else:
                kept.append(cid)
        if dropped:
            self._config.contract_ids = kept
            logger.info(
                "Universe filter dropped %d settled/past-dated contracts (%d -> %d): %s",
                len(dropped),
                len(ids),
                len(kept),
                dropped[:5],
            )

    def _report_risk_breach(self, result: RiskCheckResult, contract_id: str) -> None:
        """Log and alert a refused signal: every refusal, except under a kill-switch trip.

        #2373: a trip no longer stops the per-contract loop, so Layer 1 refuses every
        signal on every cycle for as long as the trip lasts (days, when no reset reaches
        the book, #2374). The first refusal of each trip is logged and alerted in full;
        the rest are counted into the cycle summary. The trip is identified by its
        event's ``triggered_at``, so a new trip reports again. A trip restored from a
        checkpoint has no event and is keyed None. Only a refusal while the switch IS
        triggered is counted: the data-quality halt also refuses with layer
        ``kill_switch`` but is not a trip, and stays reported every time. (While the
        switch is triggered no data-quality refusal can arise: Layer 1 returns the trip's
        refusal before it reads the halt, and with Layer 1 not enforced the direct trip
        gate in ``_handle_market_data`` is the refusal. So every kill_switch-layer refusal
        counted here is the trip's.) The audit row, the trades.jsonl signal line and
        ``_cycle_signals`` are written by the caller for every signal, as before.

        The counts are of SUPPRESSED refusals only: a trip's first refusal is reported,
        not counted.
        """
        kill_switch = self._risk_manager.kill_switch
        if result.layer == "kill_switch" and kill_switch.is_triggered:
            event = kill_switch.trigger_event
            trip = event.triggered_at if event is not None else None
            reported = self._kill_switch_breach_reported
            if reported is not _NO_TRIP_REPORTED and reported == trip:
                self._kill_switch_breaches_counted += 1
                self._cycle_kill_switch_breaches_counted += 1
                return
            self._kill_switch_breach_reported = trip
        if self._trade_logger:
            self._trade_logger.log_risk_breach(result)
        if self._alert_manager:
            self._alert_manager.alert_risk_breach(result.layer, result.reason, contract_id)

    async def _handle_kill_switch(self, event) -> None:
        """Handle kill switch activation: log, alert, cancel orders."""
        # Audit: log kill switch activation
        if self._audit is not None:
            try:
                self._audit.log_kill_switch(
                    reason=event.reason,
                    equity_cents=event.equity_at_trigger_cents,
                    trigger_value=event.trigger_value,
                )
            except Exception:
                logger.debug("Audit kill switch log failed", exc_info=True)

        if self._trade_logger:
            self._trade_logger.log_kill_switch(event)
        if self._alert_manager:
            self._alert_manager.alert_kill_switch(event.reason, event.equity_at_trigger_cents)
        try:
            await self._executor.cancel_all()
        except Exception:
            logger.warning("Failed to cancel all orders on kill switch", exc_info=True)
        self._running = False

    # ------------------------------------------------------------------
    # PPO tuner helpers
    # ------------------------------------------------------------------

    def _resolve_alpha_model_identity(self, model_id: str) -> tuple[int | None, str | None]:
        """Look up (model_version, model_dir) for ``model_id`` from the registry.

        Cached per process — the registry is the source of truth for the
        config-pinned live model's version + dir, but we must not query it on
        every signal. Returns ``(None, None)`` when the model isn't registered;
        ``record_prediction`` then skips the row (logged) rather than fabricate
        identity.
        """
        cached = self._alpha_model_cache.get(model_id)
        if cached is not None:
            return cached
        # A FAILED lookup is not cached for the process (RSI S3 review, S5): it is retried
        # on the next poll cycle, at most once per cycle, so one registry blip at first use
        # cannot drop a model's rows for the life of the book.
        if self._alpha_model_misses is None:
            self._alpha_model_misses = {}
        misses = self._alpha_model_misses
        cycle = getattr(self, "_cycles", None)
        if cycle is not None and misses.get(model_id) == cycle:
            return None, None
        version: int | None = None
        model_dir: str | None = None
        try:
            from sibyl.models.registry import ModelRegistry

            entry = ModelRegistry().get(model_id)
            if entry is not None:
                version = int(entry.version)
                model_dir = entry.path
        except Exception:
            logger.debug("alpha ledger: registry lookup failed for %s", model_id, exc_info=True)
        if version is None:
            misses[model_id] = cycle
            return None, None
        self._alpha_model_cache[model_id] = (version, model_dir)
        return version, model_dir

    def _ledger_model_id(self) -> str:
        """This book's own alpha-ledger model_id, from its CONFIG: the tournament id,
        else the @production-resolved id; ``""`` when the book has none.

        ONE definition for the record site (``_record_alpha_prediction``) and the
        recovery scope (``_recover_ledger_identity``), so the identity a book records
        under and the identity it recovers by cannot drift apart (#2357). A book whose
        only identity is on its signals has no config-level id: it records under the
        signal's id but recovers nothing after a lost registry, the safe direction.

        RSI S3: the record site overrides it PER SIGNAL for a signal a served weather θ
        priced (its ``theta_served`` stamp names θ's registry model_id). This, the
        BOOK's identity, and so the recovery scope, stays the config's: a θ row is never
        recovered after an ungraceful restart, the safe direction again.
        """
        return self._config.tournament_model_id or self._config.production_model_id or ""

    def _recover_ledger_identity(self, contract_id: str) -> dict[str, Any] | None:
        """Recover settlement identity from the crash-durable PG ledger (ADR-021).

        The settlement→prediction join rides the in-memory ``_signal_registry``,
        which is persisted only on graceful ``on_stop`` (NOT in the periodic
        checkpoint). An ungraceful restart (crash / OOM / SIGKILL / watchdog)
        loses every prediction recorded since the last graceful stop, so at
        settlement ``_meta`` lacks ``model_version`` and both ledger back-fill +
        scoreboard silently drop the event. The ``alpha_event_ledger`` persisted
        the identity crash-durably to Postgres at decision time; recover it by
        ``contract_id``, scoped to THIS book's model (``_ledger_model_id``). A book
        with no identity recovers nothing: recovering "the newest open row of any
        model" is how the ensemble book borrowed paper-weather's rows (#2357).
        Fail-soft: never raises into the settle path.
        """
        try:
            own = self._ledger_model_id()
            if not own:
                return None
            if self._alpha_ledger is None:
                from sibyl.learning.alpha_event_ledger import AlphaEventLedger

                self._alpha_ledger = AlphaEventLedger()
            return self._alpha_ledger.lookup_open_identity(contract_id, model_id=own)  # type: ignore[no-any-return]
        except Exception:
            logger.debug(
                "alpha ledger: identity recovery failed for %s", contract_id, exc_info=True
            )
            return None

    def _resolve_signal_domain(self, signal: Any) -> str:
        """Resolve a signal's domain the SAME way ``_record_alpha_prediction`` does —
        signal.domain, else the book's process domain, else the contract parser — so
        an empty signal.domain (EXIT signals / unresolved at construction) doesn't
        misclassify it out of a domain-scoped path.
        """
        domain = getattr(signal, "domain", "") or ""
        if not domain:
            domain = (
                self._process_ledger_domain()
                or self._resolve_ledger_domain(getattr(signal, "contract_id", "") or "")
                or ""
            )
        return domain

    def _is_pre_gate_record_signal(self, signal: Any) -> bool:
        """True if this signal is in a domain that records EVERY prediction pre-gate
        (ADR-021 #52-weather CRPS domains + crypto, see _PRE_GATE_RECORD_DOMAINS):
        recording must cover the full scanned universe, not the risk-approved subset,
        so a capacity-capped or band-filtered book is still scored.
        """
        return self._resolve_signal_domain(signal) in _PRE_GATE_RECORD_DOMAINS

    def _market_band_filter_rejects(self, signal: Any, positions: list | None = None) -> bool:
        """True if the mid-band trade filter blocks this signal from TRADING.

        Config-driven, domain-scoped ENTRY gate (LiveTraderConfig
        .market_band_filter_*, from the [trader.market_band_filter] TOML block).
        For signals whose domain is in the configured set, computes
        band = |price_cents/100 - 0.5| and rejects when band < band_min or
        band > band_max (the boundaries themselves are tradeable). Provenance of
        the default [0.15, 0.35] band — S1 skill map, live gmk, n=384
        side-reconstructed settled v16b contracts: v16b skill vs Kalshi mid =
        +0.017 overall; +0.105 with 80.6% hit in the MID band
        |market_prob - 0.5| ∈ [0.15, 0.35] (n=103); ~zero near-money (<0.15);
        NEGATIVE (-0.065) far-OTM (>0.35).

        Runs AFTER the pre-gate ledger record and BEFORE the risk/approval
        pipeline: it blocks trading, never measurement. Note a 50¢-exact price
        (the paper unknown-price placeholder) lands at band=0 → filtered as
        near-money — the safe, conservative behavior for a contract whose real
        price is unknown.

        ENTRY gate only: a position-REDUCING signal (an opposite-side signal on
        a contract we hold — how the directional strategy expresses exits and
        stop-losses on Kalshi binaries, where buying NO closes YES) is NEVER
        blocked. A collapsing position drifts OUT of the band exactly when its
        stop-loss must fire (YES entered @65¢ falling to 10¢ → band 0.40), so
        band-filtering exits would trap losers open until settlement.
        """
        if not getattr(self._config, "market_band_filter_enabled", False):
            return False
        domains = getattr(self._config, "market_band_filter_domains", None) or []
        if self._resolve_signal_domain(signal) not in domains:
            return False
        # Exit/stop-loss exemption: opposite-side signal against a held position.
        signal_side = getattr(signal, "side", None)
        for pos in positions or []:
            if (
                getattr(pos, "contract_id", None) == signal.contract_id
                and getattr(pos, "quantity", 0) > 0
                and getattr(pos, "side", None) is not None
                and getattr(pos, "side", None) != signal_side
            ):
                return False
        band = abs(float(getattr(signal, "price_cents", 50)) / 100.0 - 0.5)
        band_min = float(getattr(self._config, "market_band_filter_band_min", 0.15))
        band_max = float(getattr(self._config, "market_band_filter_band_max", 0.35))
        return band < band_min or band > band_max

    def _reject_signal_band(self, signal: Any) -> None:
        """Book-keep a mid-band-filter rejection (counters + audit + cycle summary).

        Mirrors the risk-layer rejection pattern: dedicated counter + the general
        _signals_blocked, a per-signal DEBUG log, an audit RISK_CHECK row with
        reason/layer "market_band_filter", and a _cycle_signals entry so the
        cycle_summary blocked count includes band rejections. The signal was
        already recorded to the alpha ledger pre-gate — this blocks the TRADE only.
        """
        from types import SimpleNamespace

        self._signals_blocked_band += 1
        self._signals_blocked += 1
        band = abs(float(getattr(signal, "price_cents", 50)) / 100.0 - 0.5)
        logger.debug(
            "Mid-band filter: blocked %s (price=%d¢ band=%.2f outside [%.2f, %.2f])",
            signal.contract_id,
            signal.price_cents,
            band,
            getattr(self._config, "market_band_filter_band_min", 0.15),
            getattr(self._config, "market_band_filter_band_max", 0.35),
        )
        if self._audit is not None:
            try:
                self._audit.log_risk_check(
                    signal,
                    SimpleNamespace(
                        approved=False,
                        reason="market_band_filter",
                        layer="market_band_filter",
                    ),
                    layer_details={"layer": "market_band_filter", "band": band},
                )
            except Exception:
                logger.debug("Audit band-filter rejection log failed", exc_info=True)
        self._cycle_signals.append(
            {
                "contract_id": signal.contract_id,
                "side": signal.side.value,
                "quantity": signal.quantity,
                "price_cents": signal.price_cents,
                "approved": False,
                "reason": "market_band_filter",
            }
        )

    def _quote_quality_info(self, contract_id: str) -> dict[str, Any] | None:
        """The paper client's quote provenance snapshot, or None.

        None when the client has no ``quote_quality`` surface (a REAL exchange
        client — its quotes are real by construction, the gate passes) or when
        the contract isn't registered on it (no quote info at all).
        """
        qq = getattr(self._client, "quote_quality", None)
        if qq is None:
            return None
        try:
            info = qq(contract_id)
        except Exception:  # noqa: BLE001 — a diagnostics read must never break the pipeline
            logger.debug("quote_quality read failed for %s", contract_id, exc_info=True)
            return None
        # Only a dict is trusted (a mock/misbehaving client surface returns
        # something else — treat as "no quote info" rather than stamping it).
        if isinstance(info, dict):
            return info
        import inspect

        if inspect.iscoroutine(info):  # AsyncMock client in tests — don't leak a warning
            info.close()
        return None

    def _stamp_quote_metadata(self, signal: Any) -> dict[str, Any] | None:
        """Stamp quote provenance onto signal.metadata (fail-soft); return the info.

        ``quote_source`` / ``quote_age_s`` / ``spread_cents`` ride
        signal.metadata into the signal registry, the validator snapshot, and
        the alpha-event ledger row — so settled outcomes can be stratified by
        quote regime (the S1 re-derivation need). ``setdefault`` for
        spread_cents: the strategy stamps the exact spread it priced against
        when touchable-edge is on. Also feeds the cycle max-age counter.

        The raw two-sided touch (``quote_bid_cents`` / ``quote_ask_cents`` /
        ``quote_observed_at``, migration 061) is stamped ONLY when the snapshot
        says the installed quote is ``fresh`` — the freshness gate from the
        #2046 design (tag ``ref/weather-provenance-2026-08-31``). A producer
        that already stamped a ``quote_basis`` is final: this fallback never
        overwrites it.
        """
        info = self._quote_quality_info(signal.contract_id)
        if info is None:
            return None
        try:
            if not signal.metadata:
                signal.metadata = {}
            age = info.get("age_s")
            # A decision-time basis is FINAL. The producer that priced this
            # signal already recorded what it priced against; this stamp is a
            # FALLBACK for producers that do not, and it reads the book a second
            # time. Overwriting here would replace that verdict and back-fill the
            # keys the producer deliberately omitted — recording a synthetic-
            # priced decision as real whenever a sweep landed in between. The
            # weather observation builder (`weather/baseline_observations.py`)
            # is the first producer that sets it: its rows never route through
            # here today, and if one ever does this early return is what keeps
            # a fresh observed touch from being relabelled by a later book read.
            if signal.metadata.get("quote_basis"):
                if age is not None:
                    prev = self._cycle_max_quote_age_s
                    self._cycle_max_quote_age_s = age if prev is None else max(prev, age)
                return info
            signal.metadata["quote_source"] = info.get("source")
            signal.metadata["quote_age_s"] = round(age, 1) if age is not None else None
            if info.get("spread_cents") is not None:
                signal.metadata.setdefault("spread_cents", info.get("spread_cents"))
            # The RAW two-sided touch, for every domain (migration 061 columns) —
            # but ONLY when it is the touch the decision actually used.
            #
            # `_ledger_quote_fields` reads these off metadata, and its docstring
            # said "only the crypto ladder has a quote to give" — true only
            # because crypto's ladder writer was the sole thing stamping them,
            # not because the quote was unavailable. It is right here in the
            # snapshot this method already reads, on the pre-gate path, before
            # the ledger write. Dropping it cost weather its entire market
            # baseline: 0 of 4,575 settled rows carried a quote, so entry cost
            # was unknowable and mid could not be separated from the traded side.
            #
            # `quote_quality` reports whatever quote is INSTALLED, regardless of
            # age, plus `fresh` (#2055) — while `best_bid_cents`/`best_ask_cents`,
            # what the strategy priced against, fall back to a synthetic
            # `mid ± half_spread` once it goes stale. Stamping the stale touch
            # would attribute the decision to a market nobody consulted — worse
            # than recording nothing, because a NULL is honestly unknown while a
            # stale touch looks authoritative and would justify an edge that was
            # never available. Recording only the used touch makes the persisted
            # columns a clean biconditional, with no migration to separate the
            # populations:
            #
            #   quote_bid_cents IS NOT NULL  <=>  real fresh two-sided quote used
            #   quote_bid_cents IS NULL      <=>  synthetic fallback used
            #
            # Both sides or neither, matching the reader: a lone bid cannot
            # anchor a two-sided baseline, and half a quote stored as a whole one
            # is the fabrication these columns exist to end. `setdefault` so a
            # writer that already stamped an exact touch (the crypto ladder)
            # keeps it — this fills the gap, it does not overrule.
            bid, ask = info.get("bid_cents"), info.get("ask_cents")
            fresh = bool(info.get("fresh"))
            if (
                fresh
                and isinstance(bid, int)
                and not isinstance(bid, bool)
                and isinstance(ask, int)
                and not isinstance(ask, bool)
            ):
                signal.metadata.setdefault("quote_bid_cents", bid)
                signal.metadata.setdefault("quote_ask_cents", ask)
                signal.metadata.setdefault("quote_observed_at", info.get("updated_at"))
            elif (bid is not None or ask is not None) and "quote_bid_cents" not in signal.metadata:
                # A quote exists but was not used. Say so, rather than letting
                # `quote_source` keep naming the venue that supplied it.
                #
                # ONLY when nobody else stamped a touch. `directional.py` and the
                # crypto ladder recorder write the exact touch they priced
                # against before this runs — that is why the bid/ask above use
                # `setdefault` — and relabelling such a row `synthetic_stale`
                # because THIS client's installed quote happens to be stale would
                # mislabel a genuine touch, breaking the biconditional for the
                # one domain that already had it right.
                signal.metadata["quote_source"] = "synthetic_stale"
            if age is not None:
                prev = self._cycle_max_quote_age_s
                self._cycle_max_quote_age_s = age if prev is None else max(prev, age)
        except Exception:  # noqa: BLE001
            logger.debug("quote metadata stamp failed", exc_info=True)
        return info

    def _quote_quality_rejects(self, signal: Any, positions: list | None = None) -> str | None:
        """Reason string if the quote-quality gate blocks this signal, else None.

        Fail-honest ENTRY gate (LiveTraderConfig.quote_quality_*, from the
        [trader.quote_quality] TOML block): when require_real_quotes is on for
        this book, a signal in the configured domains trades ONLY against a
        REAL quote — provenance ``kalshi_live`` AND age <= max_age_s AND
        spread <= max_spread_cents. Everything else (model_seed / 50¢ default
        / stale / degenerate / unregistered) is skipped BEFORE the
        risk/approval pipeline: no order path is ever reached, no
        signal-flood noise — but AFTER the ADR-021 pre-gate ledger record, so
        the model's forecast on the full scanned universe is still scored.

        Entry-only: a position-reducing (opposite-side) signal is never
        blocked — same trap-loser rationale as the mid-band filter. A real
        exchange client (no ``quote_quality`` surface) passes trivially.
        """
        if not getattr(self._config, "quote_quality_require_real", False):
            return None
        domains = getattr(self._config, "quote_quality_domains", None) or []
        if self._resolve_signal_domain(signal) not in domains:
            return None
        # Exit/stop-loss exemption: opposite-side signal against a held position.
        signal_side = getattr(signal, "side", None)
        for pos in positions or []:
            if (
                getattr(pos, "contract_id", None) == signal.contract_id
                and getattr(pos, "quantity", 0) > 0
                and getattr(pos, "side", None) is not None
                and getattr(pos, "side", None) != signal_side
            ):
                return None
        qq = getattr(self._client, "quote_quality", None)
        if qq is None:
            return None  # real exchange — quotes are real by construction
        info = self._quote_quality_info(signal.contract_id)
        if info is None:
            return "no_quote_info"
        if info.get("source") != "kalshi_live":
            return f"source={info.get('source')}"
        age = info.get("age_s")
        max_age = float(getattr(self._config, "quote_quality_max_age_s", 240.0))
        if age is None or age > max_age:
            return f"stale age={age if age is None else round(age, 1)}s>{max_age:.0f}s"
        spread = info.get("spread_cents")
        max_spread = int(getattr(self._config, "quote_quality_max_spread_cents", 20))
        if spread is None or spread > max_spread:
            return f"spread={spread}¢>{max_spread}¢"
        return None

    def _reject_signal_quote(self, signal: Any, reason: str) -> None:
        """Book-keep a quote-quality rejection (counters + audit + cycle summary).

        Mirrors ``_reject_signal_band``: dedicated counter + the general
        _signals_blocked, a per-signal DEBUG log, an audit RISK_CHECK row with
        layer "quote_quality", and a _cycle_signals entry so cycle_summary's
        quote_blocked count is queryable. The signal was already recorded to
        the alpha ledger pre-gate — this blocks the TRADE only.
        """
        from types import SimpleNamespace

        self._signals_blocked_quote += 1
        self._signals_blocked += 1
        logger.debug(
            "Quote-quality gate: skipped %s (%s)",
            signal.contract_id,
            reason,
        )
        if self._audit is not None:
            try:
                self._audit.log_risk_check(
                    signal,
                    SimpleNamespace(
                        approved=False,
                        reason=f"quote_quality:{reason}",
                        layer="quote_quality",
                    ),
                    layer_details={"layer": "quote_quality", "detail": reason},
                )
            except Exception:
                logger.debug("Audit quote-quality rejection log failed", exc_info=True)
        self._cycle_signals.append(
            {
                "contract_id": signal.contract_id,
                "side": signal.side.value,
                "quantity": signal.quantity,
                "price_cents": signal.price_cents,
                "approved": False,
                "reason": "quote_quality",
            }
        )

    def _resolve_game_start_utc(self, domain: str, contract_id: str):
        """The game's scheduled start (tz-aware UTC), or None if unresolvable.

        Cached per (domain, contract_id): the guard re-checks an already-started
        contract every cycle (it's never recorded), so we must not re-resolve each
        time. MLB parses the start from the Kalshi ticker; NFL looks it up from
        games.kickoff. A resolver may report a result as NON-cacheable (a TRANSIENT
        miss — e.g. an NFL game not ingested yet): fail-closed for this cycle but
        re-resolve next time so the forecast records once the schedule lands, rather
        than poisoning the cache with a recoverable None for the daemon's life.

        A resolver may instead return :data:`NOT_A_GAME` — this contract has no start
        BY CONSTRUCTION (an NFL season future), so the lookahead guard is INAPPLICABLE
        rather than failed. That is a terminal classification, so it caches like any
        other resolved value; the caller must test it BEFORE the ``None`` branch."""
        key = (domain, contract_id)  # keyed by domain too: nhl joins later
        cached = self._game_start_cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached
        game_start: datetime | _NotAGame | None = None
        cacheable = True
        if domain == "mlb":
            # Lazy import breaks a circular dep (live_secondary imports from the
            # execution layer). Runs only on a cache MISS, so ~once per contract.
            from sibyl.autopilot.live_secondary import mlb_game_start_utc

            game_start = mlb_game_start_utc(contract_id)  # deterministic → cacheable
        elif domain == "nfl":
            game_start, cacheable = self._resolve_nfl_game_start(contract_id)
        elif domain == "nhl":
            game_start, cacheable = self._resolve_nhl_game_start(contract_id)
        else:
            # A domain is in _GAME_START_GUARDED_DOMAINS but has no resolver here:
            # a wiring mistake (e.g. adding "nhl" to the set before its resolver
            # lands) that would fail-closed and SILENTLY drop every record for it.
            # Make it loud rather than a mysteriously-empty ledger.
            logger.error(
                "game-start guard enabled for domain=%s but no resolver — dropping "
                "its alpha records; add a resolver branch to _resolve_game_start_utc",
                domain,
            )
        if not cacheable:
            # Transient miss: fail-closed this cycle, but don't remember it — retry
            # on the next cycle so a not-yet-ingested game records once its row lands.
            return game_start
        # Bound the cache (season-scale is only a few thousand contracts, but the
        # daemon runs for weeks): re-resolving after a clear is deterministic + cheap.
        if len(self._game_start_cache) > 8192:
            self._game_start_cache.clear()
            self._skipped_contracts_logged.clear()
        self._game_start_cache[key] = game_start
        return game_start

    def _resolve_nfl_game_start(self, contract_id: str) -> tuple[datetime | _NotAGame | None, bool]:
        """Resolve an NFL kickoff → ``(kickoff_utc | NOT_A_GAME | None, cacheable)``.

        NFL Kalshi tickers are DATE-ONLY (``KXNFLGAME-YYMONDD{AWAY}{HOME}-TEAM``), so
        unlike MLB the start can't be parsed from the ticker — it's looked up from the
        ``games.kickoff`` timestamptz via the NFL plugin's DB. ``cacheable`` is False
        for a TRANSIENT miss (no DB wired, a DB error, or an UPCOMING game not ingested
        yet) so the guard re-resolves next cycle instead of permanently dropping a real
        pre-game forecast; True for a TERMINAL result (a resolved kickoff, a ticker we
        can't map to a game, or a game whose date has already passed — none of which a
        later cycle can change). Fail-soft: never raises.

        A SEASON-SCOPED contract (``SEASON_SCOPED_CONTRACT_TYPES``: the legacy
        ``KXNFL-{YY}-WIN-{TEAM}`` season future, win totals, Super Bowl / conference /
        division / MVP) returns :data:`NOT_A_GAME` BEFORE any DB round-trip. It has no
        kickoff by definition, so treating its missing start as a failed lookup —
        which is what the code did — fail-closed the whole class forever. The check is
        keyed on the parsed contract TYPE, not on "no date": an NFL spread/total is
        also dateless but IS a game, so it still falls through and fails closed."""
        from sibyl.domains.nfl.parser import SEASON_SCOPED_CONTRACT_TYPES, NFLContractParser

        meta = NFLContractParser().parse(contract_id)
        if meta is not None and meta.contract_type in SEASON_SCOPED_CONTRACT_TYPES:
            # Not a game: no kickoff exists to look up and none ever will, so the
            # lookahead guard does not apply. Terminal (a class fact, not a miss).
            return NOT_A_GAME, True
        extra = meta.extra if (meta is not None and meta.extra) else {}
        game_date = extra.get("game_date")  # ET calendar date, "YYYY-MM-DD"
        home = extra.get("home_team")
        away = extra.get("away_team")
        if not (game_date and home and away):
            # Unparseable, or a ticker shape carrying no date/teams → can't map to a
            # game and never will: terminal fail-closed (cache the None).
            logger.info("nfl game-start: unmappable ticker %s (terminal)", contract_id)
            return None, True
        try:
            # Validate the date BEFORE the ::date query so a malformed date is a clean
            # terminal miss, not a per-cycle DB cast exception. (The parser builds this
            # from ints so it's normally always valid; this is defense-in-depth.)
            game_day = date.fromisoformat(game_date)
        except (ValueError, TypeError):
            logger.info("nfl game-start: bad date %r in %s (terminal)", game_date, contract_id)
            return None, True
        registry = self._domain_registry
        plugin = registry.get_plugin_by_name("nfl") if registry is not None else None
        db = getattr(plugin, "_db", None) if plugin is not None else None
        if db is None:
            # No DB handle (registry not wired, or the plugin's `_db` seam moved under
            # a refactor). Without this branch the guard would silently drop EVERY nfl
            # record — so make it LOUD, but once (a global condition, not per-contract).
            if not self._nfl_db_missing_warned:
                self._nfl_db_missing_warned = True
                logger.error(
                    "nfl game-start: no NFL DB available (registry/plugin/_db is None) "
                    "— cannot resolve kickoffs; nfl records drop until the DB is wired"
                )
            return None, False  # transient: a wiring fix restores it without a flush
        self._nfl_db_missing_warned = False  # DB present → re-arm for a future outage
        try:
            # Match on the team pair + a ±1-day kickoff::date window around the ET
            # ticker date. NO season filter: games.season is the SEASON-START year (a
            # January playoff game has season = prior year) whereas the ticker year is
            # the game's CALENDAR year, so a season filter would silently miss every
            # playoff game. A (home, away) pair plays at most once in any 3-day window
            # across all seasons, so team + date-window is already unique; a late
            # (SNF/MNF) kickoff that rolls into the next UTC day still lands in it.
            # Kalshi ticker codes are not the DB's codes for two teams; translate
            # before the lookup or those games never resolve a kickoff.
            db_home = nfl_db_team_code(home)
            db_away = nfl_db_team_code(away)
            row = db.fetch_one(
                "SELECT kickoff FROM games WHERE home_team = %s AND away_team = %s "
                "AND kickoff IS NOT NULL AND kickoff::date "
                "BETWEEN %s::date - INTERVAL '1 day' AND %s::date + INTERVAL '1 day' "
                "ORDER BY kickoff LIMIT 1",
                (db_home, db_away, game_date, game_date),
            )
        except Exception as exc:  # noqa: BLE001 — fail-soft, never block recording
            logger.warning("nfl kickoff lookup failed for %s: %s", contract_id, exc)
            return None, False  # transient DB error
        if not row or row[0] is None:
            # Not in the DB. A late (SNF/MNF) kickoff on ET date D can start as late as
            # ~05:00 UTC on D+1, so the game isn't provably over until the UTC date is
            # >= D+2 — i.e. game_day < today_utc - 1day. Only THEN (still no row) can no
            # future ingestion make this a pre-game forecast (any prediction now is
            # post-start), so it's TERMINAL; earlier it's an upcoming/just-past game
            # still worth re-querying. This bounds retries for permanently-missing games.
            if game_day < datetime.now(UTC).date() - timedelta(days=1):
                return None, True  # date safely passed → terminal (bounds the retries)
            return None, False  # upcoming, not ingested yet → transient
        kickoff = row[0]
        if kickoff.tzinfo is None:  # timestamptz is tz-aware; surface it if ever not
            logger.warning("nfl kickoff for %s is tz-naive; assuming UTC", contract_id)
            kickoff = kickoff.replace(tzinfo=UTC)
        return kickoff, True

    def _resolve_nhl_game_start(self, contract_id: str) -> tuple[datetime | None, bool]:
        """Resolve an NHL game start → ``(start_utc, cacheable)`` (mirrors NFL).

        NHL Kalshi tickers are DATE-ONLY (``KXNHLGAME-YYMONDD{AWAY}{HOME}-TEAM``), so
        the start is looked up from ``nhl_games.game_start_utc`` (the NHL API's
        ``startTimeUTC``, populated at schedule ingest) via the NHL plugin DB. Same
        transient/terminal ``cacheable`` contract as NFL: a not-yet-ingested UPCOMING
        game is transient (re-resolve so the forecast records once the row lands); an
        unmappable ticker or a date already past is terminal. Fail-soft: never raises.
        Uses the NHL DB's ``fetch_dataframe`` (its only read seam; runs once per
        contract thanks to the cache)."""
        import pandas as pd

        from sibyl.domains.nhl.parser import NHLContractParser

        meta = NHLContractParser().parse(contract_id)
        extra = meta.extra if (meta is not None and meta.extra) else {}
        game_date = extra.get("game_date")  # ET calendar date, "YYYY-MM-DD"
        home = extra.get("home_team")
        away = extra.get("away_team")
        if not (game_date and home and away):
            logger.info("nhl game-start: unmappable ticker %s (terminal)", contract_id)
            return None, True
        try:
            game_day = date.fromisoformat(game_date)
        except (ValueError, TypeError):
            logger.info("nhl game-start: bad date %r in %s (terminal)", game_date, contract_id)
            return None, True
        registry = self._domain_registry
        plugin = registry.get_plugin_by_name("nhl") if registry is not None else None
        db = getattr(plugin, "_db", None) if plugin is not None else None
        if db is None:
            if not self._nhl_db_missing_warned:
                self._nhl_db_missing_warned = True
                logger.error(
                    "nhl game-start: no NHL DB available (registry/plugin/_db is None) "
                    "— cannot resolve starts; nhl records drop until the DB is wired"
                )
            return None, False  # transient: a wiring fix restores it without a flush
        self._nhl_db_missing_warned = False  # DB present → re-arm for a future outage
        try:
            # Match on the team pair + a ±1-day nhl_games.game_date window (both sides
            # come from the API `gameDate`, so they normally agree exactly; the window
            # only tolerates a date-convention skew). Order by DATE PROXIMITY, not by
            # start time: NHL runs same-venue back-to-backs, so two rows for the same
            # (home, away) can fall in the window — earliest-wins would pick the wrong
            # night and false-drop the second game. Closest-date-wins picks correctly.
            df = db.fetch_dataframe(
                "SELECT game_start_utc FROM nhl_games WHERE home_team = %s "
                "AND away_team = %s AND game_start_utc IS NOT NULL "
                "AND game_date BETWEEN %s::date - 1 AND %s::date + 1 "
                "ORDER BY ABS(game_date - %s::date), game_start_utc LIMIT 1",
                (home, away, game_date, game_date, game_date),
            )
        except Exception as exc:  # noqa: BLE001 — fail-soft, never block recording
            logger.warning("nhl game-start lookup failed for %s: %s", contract_id, exc)
            return None, False  # transient DB error
        start = None if (df is None or df.empty) else df.iloc[0]["game_start_utc"]
        if start is None or pd.isna(start):  # pd.isna also catches NaT (NaT is not None)
            # Not in the DB (schedule not ingested, or pre-migration NULL). Terminal
            # once the date is safely past (no later ingestion helps); else transient.
            if game_day < datetime.now(UTC).date() - timedelta(days=1):
                return None, True
            return None, False
        # fetch_dataframe returns a pandas Timestamp for timestamptz → tz-aware datetime.
        start = start.to_pydatetime() if hasattr(start, "to_pydatetime") else start
        if start.tzinfo is None:
            logger.warning("nhl game_start_utc for %s is tz-naive; assuming UTC", contract_id)
            start = start.replace(tzinfo=UTC)
        return start, True

    def _bump_skip(self, counter: dict, domain: str, signal: Any, reason: str) -> None:
        """Increment a per-domain skip counter; log each unique contract ONCE so a
        spike (e.g. a ticker-format regression) shows WHICH contracts, not just a
        count. A missing/unparseable start ('no-game-start') is a failure mode → WARN;
        a genuine post-start drop is routine → INFO."""
        contract_id = getattr(signal, "contract_id", "?")
        if contract_id not in self._skipped_contracts_logged:
            self._skipped_contracts_logged.add(contract_id)
            emit = logger.warning if reason == "no-game-start" else logger.info
            emit(
                "alpha-record skipped (game-start guard, %s): domain=%s contract=%s",
                reason,
                domain,
                contract_id,
            )
        counter[domain] = counter.get(domain, 0) + 1

    @staticmethod
    def _ledger_market_price_cents(signal: Signal) -> int | None:
        """The market's quote for this bracket, or None when there wasn't one.

        A synthesized full-ladder row (ADR-023 P1b) covers a bracket the trader
        never evaluated, so no quote was ever fetched. ``Signal.price_cents`` is
        a non-optional int, so the synthesizer must put *something* there and
        uses ``_CRYPTO_LADDER_UNKNOWN_PRICE_CENTS`` (50) to mean "unknown".

        Writing that 50 into ``alpha_event_ledger.market_price_cents`` conflates
        two different facts and breaks measurement in both directions:

        * 50 is ALSO a legitimate price. ``_market_rps_for_event`` disqualifies
          an event when any bracket sits at exactly 50, so a bracket the market
          genuinely quotes at 50c silently disqualifies its own event. The only
          symptom of that false positive is silence.
        * It makes "no quote" indistinguishable from "quoted at even money", so
          the 97.7%-placeholder figure could not be interpreted at all.

        NULL is the honest encoding. It does not by itself restore market
        scoring — the event stays market-ineligible because the quote genuinely
        is unknown — but it stops the false positive permanently and makes the
        gap measurable, which is the prerequisite for plumbing real quotes in.
        """
        if (signal.metadata or {}).get(_MARKET_PRICE_UNKNOWN_KEY):
            return None
        return signal.price_cents

    def _weather_ladder_index(
        self, model: Any, generation: int
    ) -> dict[tuple[str, str, str], tuple[dict[float, float], float, float]]:
        """`(city, date, metric) -> {threshold: coherent P(YES)}` from the model's memo.

        Reads the ladder the model ALREADY served this cycle rather than scoring
        again. A second `predict_full` pass would be both wasteful and wrong: the
        strategies serve a PAVA-projected ladder (`_coherent_ladder_probability`),
        and re-scoring per contract would record un-projected probabilities the
        book never acted on — measuring a model that does not exist.

        The memo key carries `(city, date, metric, corrected_temp, sigma,
        generation)`; only the first three identify the event. The memo is an LRU
        with most-recently-used LAST, so a later entry for the same event is the
        fresher snapshot and wins.
        """
        index: dict[tuple[str, str, str], tuple[dict[float, float], float, float]] = {}
        # `_cell_memo`, not `_ladder_memo`: the recorder needs the CELL probability the
        # book acted on, keyed by CONTRACT STRIKE. `_ladder_memo` holds survival values,
        # and since the cell rewrite it holds two entries per event (strikes and cuts)
        # that this function's (city, date, metric) collapse cannot tell apart — the cut
        # ladder won, contract strikes were absent from it, and every lookup returned
        # None.
        memo = getattr(model, "_cell_memo", None)
        if not isinstance(memo, dict):
            return index
        for key, ladder in memo.items():
            # The key carries the ladder generation last; require it and MATCH it.
            # Collapsing on (city, date, metric) alone and taking whatever came
            # last is wrong twice over: an LRU orders by most-recently-USED, so a
            # lookup of a stale entry moves it to the end and it wins; and a
            # single event can hold several entries at different corrected_temp /
            # sigma, which are different forecasts, not refinements of one.
            if not isinstance(key, tuple) or len(key) < 6 or not isinstance(ladder, dict):
                continue
            if key[5] != generation:
                continue
            city, target_date, metric = key[0], key[1], key[2]
            # (corrected_temp, sigma) rides along: it IS the forecast identity, and
            # the only thing that distinguishes a genuinely new view of an event
            # from the same view re-served on the next poll. Quantized here
            # (`_WX_FORECAST_QUANTUM_DP`) so the identity the recorder compares
            # is the one it stores. Guarded PER ENTRY: one malformed memo entry
            # costs that entry, not the whole pass — the outer fail-soft handler
            # would otherwise turn it into "zero observations this cycle" with
            # every other event's ladder perfectly valid.
            try:
                temp, sigma = _wx_forecast_identity(key[3], key[4])
            except (TypeError, ValueError):
                logger.debug("weather baseline: malformed ladder memo key %r skipped", key)
                continue
            index[(str(city).upper(), str(target_date), str(metric))] = (ladder, temp, sigma)
        return index

    def _weather_observed_quote(self, cid: str) -> Any:
        """The book's installed touch for ``cid`` as an ``ObservedQuote``, or None.

        The baseline recorder's quote reader, and the θ serving path's (RSI S3): both read
        a leg's touch the same way, so the cells θ is served on are the cells the cohort
        records."""
        from sibyl.domains.weather.baseline_observations import ObservedQuote

        info = self._quote_quality_info(cid)
        if not info:
            return None
        bid, ask, seen = info.get("bid_cents"), info.get("ask_cents"), info.get("updated_at")
        if bid is None or ask is None or seen is None:
            return None
        # Passed through UNCOERCED: the builder validates types before it
        # converts, and an int() here would truncate a float and turn a bool
        # into 1, defeating the guard downstream. `fresh` is the book's own
        # verdict — the same `quote_quality()["fresh"]` the decision-row
        # stamp (`_stamp_quote_metadata`) gates on, so both cohorts agree on
        # what a touch is; the builder refuses anything else as stale.
        return ObservedQuote(
            bid=bid,
            ask=ask,
            observed_at=seen,
            age_s=info.get("age_s"),
            source=str(info.get("source") or "unknown"),
            fresh=bool(info.get("fresh")),
        )

    def _record_weather_baseline_observations(self) -> None:
        """Record one observation row per SCANNED weather contract (record-only).

        The complement to the traded rows: uniform P(YES), the real two-sided
        touch, `quantity=0`, one shared snapshot per event ladder. Together with
        the decision rows it makes weather's edge-vs-market answerable — but the
        two sets are never unioned, and filtering to "the ones we did not trade"
        re-creates the bias in reverse (that set over-represents agreement,
        because disagreement is what got traded out of it).

        Once per MOVED FORECAST, not per poll cycle. The forecast identity is
        `(corrected_temp, sigma)` as the model's own ladder memo carries it
        (quantized by `_wx_forecast_identity`); an unchanged one is the same
        view re-served, and recording it per 60s poll would multiply
        autocorrelated duplicates that inflate row counts without adding one
        independent observation. The ladder GENERATION is not that boundary:
        `ladder_cache.clear()` bumps it on every `build_from_contracts`, once
        per poll, so it is the cycle counter under another name.

        Snapshot identity is a function of EVENT + FORECAST identity, never of
        the generation or the pass. The `(snapshot_key, predicted_at)` pair is
        frozen per event on the first write that lands for a forecast and reused
        while that forecast stands, so a gap-fill after a partial write completes
        the SAME ladder instead of forking it into two snapshots with two
        `predicted_at`s (`_weather_snapshots`). A moved forecast mints a new pair.

        Every pass predicted before its event's forecast cutoff takes a leg only if the
        leg's quote was observed before that cutoff (`_wx_split_at_cutoff`, #2437).

        `_weather_observed` and `_weather_snapshots` are PROCESS-LOCAL: a restart forgets
        both. After a restart past the cutoff, the event mints a fresh pass stamped `now`,
        which the scorer drops, and a refusal is logged once more.
        """
        if "weather" not in _CRPS_FORECAST_DOMAINS:  # pragma: no cover - config guard
            return
        registry = getattr(self, "_domain_registry", None)
        if registry is None or "weather" not in (
            getattr(registry, "registered_domains", None) or ()
        ):
            # Not a weather book. `_poll_cycle` calls this on EVERY book, so
            # without this guard a crypto/sports book would warn "no model"
            # once per poll for the life of the process.
            return
        contract_ids = list(getattr(self._config, "contract_ids", ()) or ())
        generation = _wx_generation_source().generation()
        if not contract_ids:
            # The recorder's universe IS the strategy's — `_config.contract_ids`
            # is what the poll loop iterates and what the contract refresher
            # rewrites — so an empty one on a weather book means the scanner or
            # generator produced nothing this cycle: a baseline with no rows and
            # no failure anywhere, which is exactly the silent shape to refuse.
            logger.warning(
                "weather baseline: gen=%s no contract_ids on this cycle — no observations recorded",
                generation,
            )
            return

        model = None
        try:
            model = registry.get_model("weather")
        except Exception:
            logger.debug("weather baseline: get_model failed", exc_info=True)
        if model is None:
            logger.warning(
                "weather baseline: no model for gen=%s over %s scanned contracts "
                "— no observations recorded",
                generation,
                len(contract_ids),
            )
            return

        index = self._weather_ladder_index(model, generation)
        if not index:
            # Model present but nothing on THIS generation: the ladder memo has
            # not been populated for it yet, or this pass ran before the weather
            # pricing loop. Either way it is an anomaly, not a routine skip.
            logger.warning(
                "weather baseline: empty ladder index for gen=%s (memo=%s) over %s "
                "scanned contracts — no observations recorded",
                generation,
                len(getattr(model, "_ladder_memo", ()) or ()),
                len(contract_ids),
            )
            return

        from sibyl.domains.weather.baseline_observations import (
            ObservedQuote,
            build_observation_signals,
            is_recordable_touch,
        )
        from sibyl.domains.weather.parser import WeatherContractParser

        parser = WeatherContractParser()

        def _entry_for(
            cid: str,
        ) -> tuple[dict[float, float], tuple[float, float], float, _WxEventKey] | None:
            """`(ladder, forecast identity, threshold, event key)` for a contract, or None."""
            try:
                meta = parser.parse(cid)
                if meta is None:
                    return None
                city = str(meta.extra.get("city", "")).upper()
                target_date = str(meta.extra.get("target_date", ""))
                threshold = meta.extra.get("threshold")
                if not city or not target_date or threshold is None:
                    return None
                event_key: _WxEventKey = (city, target_date, str(meta.contract_type))
                entry = index.get(event_key)
                if entry is None:
                    return None
                ladder, temp, sigma = entry
                return ladder, (temp, sigma), float(threshold), event_key
            except Exception:
                return None

        def _probability_for(cid: str) -> float | None:
            entry = _entry_for(cid)
            return None if entry is None else entry[0].get(entry[2])

        # One observation per contract per DISTINCT forecast. Without this the
        # pass writes the full universe every poll — ~230 rows per contract per
        # day of autocorrelated duplicates that inflate n without adding one
        # independent observation. `_forecast_seen` cannot serve here: it is keyed
        # on contract_id alone and never cleared, so it means "once per process".
        observed = self._weather_observed
        if observed is None:
            observed = self._weather_observed = {}
        snapshots = self._weather_snapshots
        if snapshots is None:
            snapshots = self._weather_snapshots = {}

        # The moved contracts, grouped by EVENT: the snapshot pair is per event,
        # and the builder takes one `(snapshot_key, now)` per call, so one call
        # per event is what makes "all strikes of an event share a snapshot"
        # hold by construction. Contracts with no ladder entry (unparseable, or
        # not scored this generation) still go through the builder so the
        # funnel counts them — they can never become a signal.
        pending: dict[_WxEventKey | None, list[str]] = {}
        forecast_of: dict[_WxEventKey, tuple[float, float]] = {}
        unchanged = 0
        for cid in dict.fromkeys(contract_ids):
            entry = _entry_for(cid)
            if entry is None:
                pending.setdefault(None, []).append(cid)
                continue
            _ladder, fid, _threshold, event_key = entry
            if observed.get(cid) == fid:
                unchanged += 1
                continue
            pending.setdefault(event_key, []).append(cid)
            forecast_of[event_key] = fid
        if not any(key is not None for key in pending):
            logger.debug(
                "weather baseline: gen=%s no forecast moved (%s contracts unchanged)",
                generation,
                unchanged,
            )
            return

        _quote_for = self._weather_observed_quote

        # ONE quote read per leg per pass: the cutoff rule and the builder must judge
        # and record the same quote, or a quote moving across the cutoff between the
        # two reads would reach the row the rule passed.
        quotes: dict[str, ObservedQuote | None] = {}

        # Every recordable touch read is remembered per leg, so a late gap-fill can take
        # the leg's latest touch from at or before its pass instead (_wx_resolve_late_quotes).
        touches: dict[str, collections.deque[ObservedQuote]] | None = getattr(
            self, "_weather_touches", None
        )
        if touches is None:
            touches = {}
            self._weather_touches = touches

        def _quote_once(cid: str) -> ObservedQuote | None:
            if cid not in quotes:
                quotes[cid] = q = _quote_for(cid)
                if q is not None and _wx_aware(q.observed_at) and is_recordable_touch(q):
                    seen = touches.setdefault(cid, collections.deque(maxlen=_WX_TOUCH_MEMORY))
                    if not seen or seen[-1].observed_at < q.observed_at:
                        seen.append(q)
            return quotes[cid]

        def _prior_touch(cid: str, at: datetime) -> ObservedQuote | None:
            found: ObservedQuote | None = _wx_latest_touch(touches.get(cid, ()), at)
            return found

        now = _wx_baseline_now()
        signals: list[Signal] = []
        funnel: dict[str, int] = {}
        #: event -> the pair this pass wrote under; persisted below ONLY for
        #: events with at least one landed leg (a pass that writes nothing has
        #: no snapshot to freeze, and its predicted_at would be a lie).
        minted: dict[_WxEventKey, tuple[tuple[float, float], str, datetime]] = {}
        refused = failed = substituted = no_prior = on_time = 0
        n_pending = sum(len(cids) for cids in pending.values())
        #: contract -> the touch it takes instead of a late quote (this pass only).
        pass_subs: dict[str, ObservedQuote] = {}

        def _quote_for_pass(cid: str) -> ObservedQuote | None:
            sub = pass_subs.get(cid)
            return sub if sub is not None else _quote_once(cid)

        for group, cids in pending.items():
            if group is None:
                snapshot_key, predicted_at = "unscored", now
            else:
                fid = forecast_of[group]
                prior = snapshots.get(group)
                if prior is not None and prior[0] == fid:
                    # Gap-fill: the forecast that partially landed still stands,
                    # so the missing legs join the SAME snapshot at the SAME
                    # predicted_at — one ladder, not two.
                    _fid, snapshot_key, predicted_at = prior
                else:
                    snapshot_key, predicted_at = _wx_snapshot_key(fid, now), now
                try:
                    cids, late, cutoff = _wx_split_at_cutoff(group, cids, predicted_at, _quote_once)
                except Exception:  # noqa: BLE001 — one event's fault never stops the others
                    # Fail closed for THIS event: nothing written, nothing marked
                    # observed, so the next poll retries it.
                    failed += len(cids)
                    logger.warning(
                        "weather baseline: gen=%s cutoff check FAILED for %s; its legs are "
                        "not recorded this pass: %s",
                        generation,
                        group,
                        ", ".join(cids),
                        exc_info=True,
                    )
                    continue
                if late:
                    # A quote's time only moves forward, so a refusal is final for this
                    # forecast: marked observed, it is logged once, not every poll.
                    for cid in late:
                        observed[cid] = fid
                    refused += len(late)
                    logger.warning(
                        "weather baseline: gen=%s refused %s leg(s) quoted at or after the "
                        "forecast cutoff for %s (cutoff %s, pass predicted_at %s): %s",
                        generation,
                        len(late),
                        group,
                        cutoff.isoformat() if cutoff is not None else "unknown",
                        predicted_at.isoformat(),
                        ", ".join(late),
                    )
                cids, subs, skipped, timely = _wx_resolve_late_quotes(
                    cids, predicted_at, _quote_once, _prior_touch
                )
                on_time += timely
                if skipped:
                    # No touch at or before the pass exists, and a later poll can only bring
                    # a later quote: final for this forecast, marked observed, logged once.
                    for cid in skipped:
                        observed[cid] = fid
                    no_prior += len(skipped)
                    logger.warning(
                        "weather baseline: gen=%s skipped %s leg(s) quoted more than %.0fs "
                        "after their pass's predicted_at with no earlier touch for %s "
                        "(predicted_at %s): %s",
                        generation,
                        len(skipped),
                        _WX_MAX_QUOTE_AFTER_S,
                        group,
                        predicted_at.isoformat(),
                        ", ".join(skipped),
                    )
                if subs:
                    substituted += len(subs)
                    logger.info(
                        "weather baseline: gen=%s %s late leg(s) for %s take their latest touch "
                        "at or before predicted_at %s: %s",
                        generation,
                        len(subs),
                        group,
                        predicted_at.isoformat(),
                        ", ".join(
                            f"{cid} (observed {q.observed_at.isoformat()})"
                            for cid, q in subs.items()
                        ),
                    )
                pass_subs.update(subs)
                minted[group] = (fid, snapshot_key, predicted_at)
            built, part = build_observation_signals(
                contract_ids=cids,
                probability_for=_probability_for,
                quote_for=_quote_for_pass,
                now=predicted_at,
                snapshot_key=snapshot_key,
                # prob_convention (migration 071): THIS caller attests. `_probability_for`
                # reads the model's `_cell_memo`, which `WeatherPredictionModel` writes
                # only after computing a PLACED cell's mass, the event the contract
                # settles on. The observations never pass through `predict_full`'s output,
                # so the model's own attestation cannot reach them.
                prob_convention_basis=WEATHER_BASELINE_BASIS,
            )
            for sig in built:
                if sig.contract_id in pass_subs:
                    # Not persisted (the ledger keeps no metadata column); the row's own
                    # quote_observed_at, never predicted_at, carries the substitute's age.
                    sig.metadata["quote_substituted"] = True
            signals.extend(built)
            for name, count in part.items():
                funnel[name] = funnel.get(name, 0) + count

        written = 0
        landed: set[_WxEventKey] = set()
        for signal in signals:
            # `_record_alpha_prediction` swallows every failure and returns None on
            # any early return, so the CALL succeeding proves nothing. Count the
            # prediction_id it hands back, or the funnel reports a healthy pass
            # that wrote no rows at all.
            if self._record_alpha_prediction(signal) is not None:
                written += 1
                entry = _entry_for(signal.contract_id)
                if entry is not None:
                    observed[signal.contract_id] = entry[1]
                    landed.add(entry[3])
        for event_key in landed:
            snapshots[event_key] = minted[event_key]
        funnel["unchanged_forecast"] = unchanged

        # scanned-vs-written on every pass. `logger` here is stdlib, not
        # structlog — %-style, no structured kwargs.
        logger.info(
            "weather baseline observations: gen=%s scanned=%s written=%s built=%s "
            "unchanged=%s "
            "no_probability=%s no_quote=%s one_sided=%s crossed=%s stale=%s unparseable=%s "
            "refused_after_cutoff=%s late_quote_substituted=%s late_quote_no_prior=%s "
            "quote_on_time=%s cutoff_check_failed=%s",
            generation,
            funnel.get("scanned", 0),
            written,
            funnel.get("recorded", 0),
            unchanged,
            funnel.get("no_probability", 0),
            funnel.get("no_quote", 0),
            funnel.get("one_sided", 0),
            funnel.get("crossed", 0),
            funnel.get("stale_quote", 0),
            funnel.get("unparseable", 0),
            refused,
            substituted,
            no_prior,
            on_time,
            failed,
        )

        if written < funnel.get("recorded", 0):
            # A partial write leaves the unwritten legs UNOBSERVED — they were
            # never stamped into `observed` — so the next pass retries them, and
            # because their event's snapshot pair was frozen on the legs that
            # landed, the retry completes the same ladder rather than forking it.
            logger.warning(
                "weather baseline: partial write %s/%s built for gen=%s — unwritten legs "
                "stay unobserved and retry next pass under the SAME snapshot",
                written,
                funnel.get("recorded", 0),
                generation,
            )
            return
        if written == 0:
            if refused + no_prior == n_pending:
                # Every moved leg was refused at the cutoff or skipped with no earlier touch,
                # warned above and marked observed, so "next pass retries" would be false.
                # A failed cutoff check is not a refusal: those legs do retry, and this
                # still warns.
                return
            logger.warning(
                "weather baseline: gen=%s produced NO observations from %s scanned "
                "— nothing marked observed, next pass retries",
                generation,
                funnel.get("scanned", 0),
            )
            return

    def _record_alpha_prediction(self, signal: Any) -> str | None:
        """Record an open alpha_event_ledger row for a prediction (ADR-021).

        NFL (binary) + crypto (scalar-bracket / RPS) in PR-3a; other domains fan
        out as their geometry + settlement-identity wiring lands. Fail-soft: any
        error is logged and swallowed — the keystone ledger must never break the
        trade path. Mints + stamps the provenance spine onto ``signal.metadata``
        and writes the open row. For a crypto scalar-bracket signal the row also
        captures the ORDERED-partition geometry (strike_type / floor / cap), the
        ``scalar_bracket_event_id`` (as ``event_ticker``), and the real
        decision→settle ``horizon_bucket`` the RPS scoreboard needs.
        """
        if is_refused_flatten(signal):
            # The exit of a contract the model refused (#2593/#2594) is not a
            # prediction: a row would carry a probability nobody made. Checked here,
            # not at the call sites, so no path (pre-gate or post-approval) writes one.
            return None
        try:
            domain = getattr(signal, "domain", "") or ""
            if not domain:
                # The strategy leaves signal.domain empty on EXIT (TRIM/EXIT)
                # signals and whenever the registry/prediction didn't resolve it
                # at construction (directional.py). Resolve it from the book's
                # process domain / the contract — mirroring the settlement path
                # (_settle_expired runs the same fallback) — and stamp it back so
                # record_prediction + the registry + the SettlementEvent all carry
                # the right domain. Without this a single-domain sports book (mlb)
                # records ZERO rows despite being in _LEDGER_DOMAINS, because the
                # gate below drops every empty-domain signal.
                resolved = (
                    self._process_ledger_domain()
                    or self._resolve_ledger_domain(signal.contract_id)
                    or ""
                )
                if resolved:
                    domain = resolved
                    signal.domain = resolved
            if domain not in _LEDGER_DOMAINS:
                return None
            # ADR-021 #52-weather: forecast-skill + monthly-print domains record ONCE
            # per contract (the call fires every scan cycle; without this the ledger
            # floods). Checked AFTER domain resolution; the set is updated only after a
            # successful write below, so a failed write retries next cycle.
            # `_forecast_seen` is keyed on contract_id alone and is never cleared,
            # so record-once here means once per contract PER PROCESS. That is
            # right for a DECISION row — the book re-scores the same contract every
            # 60s poll and the ledger would otherwise take ~230 duplicates a day.
            #
            # It is wrong for an OBSERVATION row, and silently so. The decision row
            # is written earlier in the same cycle and adds the contract to this
            # set, so the end-of-cycle baseline pass would find every contract the
            # model TRADED already seen and drop it — leaving an "unselected"
            # baseline consisting of exactly the contracts we did not trade. That
            # is the reverse selection `weather/baseline_observations.py` exists to
            # avoid, arriving through the dedup guard rather than the filter.
            # Observations carry their own dedup (on the forecast identity) in
            # `_record_weather_baseline_observations`.
            is_observation = bool((signal.metadata or {}).get("observation"))
            # RSI S3: a θ-served decision row is another model's forecast of the contract,
            # recorded once per (θ, contract): never suppressed by the incumbent's row for
            # the same contract, nor the reverse. The incumbent's key is unchanged.
            seen_key = _forecast_seen_key(signal)
            if (
                not is_observation
                and domain in _RECORD_ONCE_DOMAINS
                and seen_key in self._forecast_seen
            ):
                return None
            # Producer-side game-start guard (PR-C): drop a sports prediction whose
            # decision time is at/after first pitch — it's a non-forecast (the MLB
            # 07-11/12 lookahead burst). Runs before recording, so a skipped contract
            # is never added to _forecast_seen and would re-skip next cycle — hence the
            # per-contract cache in _resolve_game_start_utc. predicted_at here is the
            # value record_prediction will stamp (signal.created_at, else now()).
            if domain in _GAME_START_GUARDED_DOMAINS:
                game_start = self._resolve_game_start_utc(domain, signal.contract_id)
                # NOT_A_GAME is checked FIRST and is NOT a miss: a season-scoped
                # contract (NFL season future / Super Bowl / MVP …) has no kickoff by
                # construction, so there is no lookahead to guard against and the
                # prediction records. Only a genuinely FAILED lookup is None.
                if game_start is not NOT_A_GAME:
                    predicted_at = getattr(signal, "created_at", None) or datetime.now(UTC)
                    if predicted_at.tzinfo is None:
                        predicted_at = predicted_at.replace(tzinfo=UTC)
                    if game_start is None:
                        # fail-closed: an EXPECTED-resolvable start that didn't parse is
                        # suspicious — skip + count (loud if it ever spikes) rather than
                        # silently re-admit lookahead.
                        self._bump_skip(
                            self._record_skipped_no_game_start, domain, signal, "no-game-start"
                        )
                        return None
                    if predicted_at >= game_start:
                        self._bump_skip(
                            self._record_skipped_game_started, domain, signal, "post-start"
                        )
                        return None
            # model_id source, in priority order: the tournament id (which ALSO
            # arms the validator-outcome/flywheel bridge — crypto/nfl set it), then
            # the @production-resolved id (scoreboard-scoped; sports paper configs
            # use model_dir="@production" with NO [tournament] block, so this is
            # their only source), then any id the signal itself carries. The first
            # two are the book's own identity, shared with recovery (#2357).
            # RSI S3: a θ-served signal records under θ's registry model_id, a per-signal
            # override of the book's own identity (``_ledger_model_id``).
            model_id = (
                _served_model_id(signal)
                or self._ledger_model_id()
                or ((signal.metadata or {}).get("model_id") if signal.metadata else None)
            )
            if not model_id:
                return None
            version, model_dir = _served_identity(signal) or self._resolve_alpha_model_identity(
                model_id
            )

            from sibyl.learning.alpha_event_ledger import (
                AlphaEventLedger,
                mint_signal_provenance,
            )

            mint_signal_provenance(
                signal,
                model_id=model_id,
                model_version=version,
                model_dir=model_dir,
                # Regime stamped AT DECISION TIME (0/1/2 from the latest cycle) so
                # the ledger row carries the regime the prediction was made under.
                regime_id=str(self._get_regime_state()),
                challenger_name=self._config.tournament_variant or None,
            )
            if self._alpha_ledger is None:
                self._alpha_ledger = AlphaEventLedger()

            # Scalar-bracket (crypto) geometry + horizon so the settled row is
            # RPS-scoreable. NFL leaves these None (binary path is unchanged).
            event_ticker: str | None = None
            horizon_bucket: str | None = None
            strike_type: str | None = None
            floor_strike: float | None = None
            cap_strike: float | None = None
            if domain == "crypto":
                event_ticker, strike_type, floor_strike, cap_strike = _crypto_scalar_bracket_fields(
                    signal
                )
                horizon_bucket = _crypto_horizon_bucket(signal)
            elif domain == "weather":
                # ADR-021 #52-weather: stamp the cumulative-ladder family key so all
                # legs of one (city, date, metric) event share an event_ticker — the
                # grouping the CRPS scoreboard relies on. ``scalar_bracket_event_id``
                # (WX:METRIC:DATE:CITY) is robust to negative-temp strikes and the FX-
                # prefix that a naive trailing-split would mangle. Threshold/direction/
                # metric are parsed from the contract_id by the scorer, so no extra
                # geometry stamp is needed (strike_type/floor/cap stay None).
                from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

                event_ticker = scalar_bracket_event_id(signal.contract_id)

            # ADR-023 P1b: a row minted purely to complete a scalar-bracket
            # partition's forecast ladder carries ``record_only=True`` in its
            # metadata (the crypto end-of-cycle single-writer pass sets it on every
            # synthesized bracket signal). Defaults False so every other path — and
            # every non-crypto domain — is byte-behavior-unchanged.
            record_only = bool((signal.metadata or {}).get("record_only", False))
            quote_bid, quote_ask, quote_seen_at = _ledger_quote_fields(signal)
            prediction_id = self._alpha_ledger.record_prediction(
                signal,
                market_price_cents=self._ledger_market_price_cents(signal),
                quote_bid_cents=quote_bid,
                quote_ask_cents=quote_ask,
                quote_observed_at=quote_seen_at,
                event_ticker=event_ticker,
                horizon_bucket=horizon_bucket,
                strike_type=strike_type,
                floor_strike=floor_strike,
                cap_strike=cap_strike,
                record_only=record_only,
            )
            if domain in _RECORD_ONCE_DOMAINS and prediction_id is not None:
                # Record-once guard: gated on the RETURN of record_prediction, which
                # is fail-soft (None on no-DB / write error / missing identity, never
                # raises) — marking seen on a FAILED write would orphan the contract
                # until restart (the weather precedent documents this contract). A
                # failed write leaves the contract unseen so the next cycle retries.
                if not is_observation:
                    # An observation must not mark the contract seen either, or the
                    # next DECISION row for it would be suppressed — the same
                    # collision in the opposite direction.
                    self._forecast_seen.add(seen_key)
            # Mirror the minted provenance into the settlement-pairing registry
            # so the publish site can enrich the SettlementEvent (the join half).
            #
            # DECISION rows only. The registry entry is the signal the strategy
            # TRADED this cycle; the end-of-cycle weather observation for the
            # same contract arrives here later under its own identity
            # (record_only / observation / snapshot_id / forecast_prob / a
            # different created_at) and must not replace that provenance — the
            # settlement join would then attribute the fill to an observation
            # that never traded, on exactly the contracts a decision was made
            # about. Same discriminator as the `_forecast_seen` bypass above.
            # RSI S3 (S2): on a θ-serving book an EXIT's row never re-points the position
            # it closes: the settlement stays with the model that opened it.
            if not is_observation and self._entry_attribution(signal) is None:
                reg = self._signal_registry.get(signal.contract_id)
                if reg is not None:
                    reg["metadata"] = signal.metadata
                    reg["created_at"] = signal.created_at.isoformat()
            # `record_prediction` is typed loosely; narrow at the boundary so the
            # caller's "did a row land?" test is a real string check.
            return str(prediction_id) if prediction_id is not None else None
        except Exception:  # noqa: BLE001 — never block the trade path
            logger.debug("alpha ledger record_prediction skipped", exc_info=True)
        # Every early return above lands here: not recorded. Callers that need to
        # know a row exists must test this, not assume the call implies a write —
        # this method swallows every failure by design, so an incrementing counter
        # beside the call reports success for suppressed and failed writes alike.
        return None

    def _crypto_records_end_of_cycle(self, signal: Any) -> bool:
        """True iff this signal is a crypto scalar-bracket forecast, which records
        via the end-of-cycle single-writer full-ladder pass
        (:meth:`_record_crypto_full_ladders`) — NOT mid-loop (ADR-023 P1b).

        Mid-loop crypto recording is SUPPRESSED at every ``_record_alpha_prediction``
        call site so all brackets of one event are written at ONE model snapshot and
        the recorded scalar-bracket partition telescopes to Σp≈1 (single-writer,
        single-snapshot). Non-crypto domains are never suppressed — they record
        mid-loop exactly as before. Resolves the domain the SAME way
        :meth:`_record_alpha_prediction` does (signal.domain → process → contract) so
        an EXIT signal with an empty ``signal.domain`` is still classified crypto.
        """
        return self._resolve_signal_domain(signal) == "crypto"

    def _track_crypto_event_scored(self, contract_id: str) -> None:
        """Record that a crypto scalar-bracket event was scored this cycle (P1b).

        Called after the strategy scores each contract in the loop. When the contract
        is crypto, its ``scalar_bracket_event_id`` is added to
        ``self._crypto_events_scored`` so the end-of-cycle single-writer pass records
        that event's FULL ladder from the model's warm partition. Fail-soft and
        crypto-only: over-tracking a cold event is harmless (the pass no-ops on a None
        partition), while under-tracking would silently drop an event's ladder — so
        this fires for EVERY crypto contract fed to the strategy, whether or not it
        produced a signal (scoring any leg warms the whole event's partition).
        """
        try:
            if self._resolve_ledger_domain(contract_id) != "crypto":
                return
            from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

            event_ticker = scalar_bracket_event_id(contract_id)
            if event_ticker:
                self._crypto_events_scored.add(event_ticker)
        except Exception:
            logger.debug("crypto event tracking failed for %s", contract_id, exc_info=True)

    def _record_crypto_full_ladders(self) -> None:
        """End-of-cycle single-writer full-ladder recording (ADR-023 P1b).

        The SOLE writer of the crypto scalar-bracket partition. For every event
        scored this cycle (``self._crypto_events_scored``), records ALL of its
        brackets — for BOTH the production and shadow identities — from each model's
        freshest warm partition at ONE snapshot, so the recorded partition telescopes
        to Σp≈1:

        * **Production** — reads ``latest_partition(event_ticker)`` off the SAME
          registry-cached crypto model the strategy warmed this cycle (never a new
          handle), then synthesizes one quantity=0, ``record_only=True`` crypto
          ``Signal`` per bracket, all sharing ONE ``created_at`` (→ one predicted_at),
          routed through :meth:`_record_alpha_prediction` (which resolves the
          production identity + stamps bracket geometry). A cold event
          (``latest_partition`` is None) records nothing and is skipped.
        * **Shadow** — delegates to ``ShadowForecaster.record_event_ladder`` (records
          the shadow's own warm partition under the shadow's identity, record-only).

        Every crypto ledger row is ``record_only=True``: crypto paper is observe-only
        ($0 live), so every row is a forecast, not a trade — no traded/non-traded
        distinction is worth tracking here, and the position/PnL path (not this
        ledger) owns any execution accounting. Fail-soft per event AND overall (the
        caller in ``_poll_cycle`` additionally wraps it): a failure records nothing and
        never stalls the production cycle.
        """
        events = self._crypto_events_scored
        if not events:
            return

        # Reach the production crypto model the SAME way the strategy loop does — via
        # the registry's per-domain cache — so latest_partition reads THIS cycle's
        # warm memo (the identical shared instance, never a fresh load).
        model: Any = None
        registry = getattr(self, "_domain_registry", None)
        if registry is not None:
            try:
                model = registry.get_model("crypto")
            except Exception:
                logger.debug("crypto full-ladder: get_model('crypto') failed", exc_info=True)
                model = None
        latest_partition = getattr(model, "latest_partition", None)

        from sibyl.markets.base import Side as _Side

        # ONE snapshot timestamp for EVERY row written this cycle → the whole
        # partition shares a single predicted_at and telescopes coherently.
        snapshot = datetime.now(UTC)

        for event_ticker in events:
            # Pin this event's quotes BEFORE either identity writes, so production
            # and shadow can never observe different books for the same event.
            quotes = _PinnedQuotes()
            # --- Production identity: the full ladder from the warm memo ---
            if callable(latest_partition):
                try:
                    probs = latest_partition(event_ticker)
                except Exception:
                    logger.debug(
                        "crypto full-ladder: latest_partition raised for %s",
                        event_ticker,
                        exc_info=True,
                    )
                    probs = None
                if probs:
                    for ticker, p_yes in probs.items():
                        try:
                            forecast_prob = float(p_yes)
                        except (TypeError, ValueError):
                            continue
                        # NaN/inf guard (panel): float("nan") passes the cast above
                        # but round(nan*100) raises OUTSIDE any per-bracket handler —
                        # aborting the rest of the pass mid-event and splitting the
                        # partition across two snapshots (this cycle's partial write +
                        # next cycle's remainder). Skip the bad bracket instead; an
                        # incomplete partition is honestly firewall-dropped downstream.
                        if not math.isfinite(forecast_prob):
                            continue
                        model_prob_cents = round(forecast_prob * 100)
                        # The scan that produced this ladder ALREADY fetched every
                        # bracket's book in one bulk `get_markets` call, so a real
                        # two-sided quote is usually sitting in the scan cache. Use
                        # it: edge-vs-market is unmeasurable without it (ADR-027),
                        # and it costs no additional API call.
                        quote = quotes.get(ticker)
                        meta: dict[str, Any] = {
                            "forecast_prob": forecast_prob,
                            "record_only": True,
                        }
                        if quote is None:
                            # No usable quote (not scanned, one-sided/crossed book,
                            # or the scan cache went stale). price_cents below is
                            # the sentinel edge_cents needs, not a market opinion —
                            # keep it out of the measurement column.
                            price_cents = _CRYPTO_LADDER_UNKNOWN_PRICE_CENTS
                            edge_cents = model_prob_cents - price_cents
                            side = _Side.YES if edge_cents >= 0 else _Side.NO
                            meta[_MARKET_PRICE_UNKNOWN_KEY] = True
                        else:
                            bid, ask, quote_ts = quote
                            side, price_cents, edge_cents = _traded_side_quote(
                                model_prob_cents, bid, ask
                            )
                            # Provenance on the value AND on its observation time:
                            # a quote without a timestamp is unfalsifiable later,
                            # which is the same second-time-axis gap that produced
                            # the placeholder problem in the first place.
                            meta["quote_source"] = "kalshi_scan"
                            meta["quote_observed_at"] = quote_ts.isoformat()
                            # The RAW two-sided touch, NOT side-relative: the bid is
                            # the YES bid whichever side this model took. A market
                            # baseline built from `market_price_cents` alone is a
                            # function of the MODEL's side choice, so production and
                            # shadow would be scored against different baselines
                            # exactly where they disagree (migration 061).
                            meta["quote_bid_cents"] = bid
                            meta["quote_ask_cents"] = ask
                        sig = Signal(
                            contract_id=ticker,
                            side=side,
                            quantity=0,  # record-only: never submitted as an order
                            price_cents=price_cents,
                            edge_cents=edge_cents,
                            model_prob=forecast_prob,
                            confidence=0.0,
                            strategy="crypto_full_ladder",
                            domain="crypto",
                            metadata=meta,
                            created_at=snapshot,
                        )
                        self._record_alpha_prediction(sig)
                else:
                    # LOUD (panel): a silent production-half dropout would starve the
                    # paired comparator's production leg while the shadow leg accrues.
                    logger.warning(
                        "crypto full-ladder: %s has no warm production partition; "
                        "production half NOT recorded this cycle",
                        event_ticker,
                    )

            # --- Shadow identity: its own warm partition, record-only ---
            # Pass the SAME snapshot AND the SAME pinned quote map production used,
            # so all rows of BOTH identities' partitions share ONE predicted_at (the
            # paired comparator's `since` predicate can never bisect a partition) AND
            # one market observation (neither identity can be scored against a market
            # the other never saw).
            shadow = getattr(self, "_shadow_forecaster", None)
            if shadow is not None:
                try:
                    shadow.record_event_ladder(event_ticker, snapshot=snapshot, quotes=quotes)
                except Exception:
                    # WARNING, not debug. The production half already logs its
                    # dropout loudly because a silent one starves the paired
                    # comparator's production leg; the shadow leg is exactly as
                    # load-bearing and was only whispering. Discovered the hard
                    # way: adding the `quotes` kwarg broke a duck-typed
                    # collaborator's signature, and this handler turned a
                    # TypeError into a TOTAL, SILENT shadow outage that the test
                    # suite caught only because it asserted on recorded rows.
                    # RATE-LIMITED. A permanently broken shadow raises once per
                    # event per cycle — at 24 events and a 60s cycle that is ~1,400
                    # identical stack traces an hour, which trains an operator to
                    # filter the string. First failure is loud with the traceback;
                    # after that, one line every `_SHADOW_FAIL_LOG_INTERVAL_S` with
                    # the suppressed count, so the signal survives its own volume.
                    self._shadow_ladder_failures += 1
                    now_s = time.monotonic()
                    if now_s - self._shadow_fail_last_log_s >= _SHADOW_FAIL_LOG_INTERVAL_S:
                        logger.warning(
                            "crypto full-ladder: shadow record_event_ladder raised "
                            "for %s; shadow half NOT recorded (%d failure(s) since "
                            "start, %d since the last of these lines)",
                            event_ticker,
                            self._shadow_ladder_failures,
                            self._shadow_ladder_failures - self._shadow_fail_logged_at,
                            exc_info=True,
                        )
                        self._shadow_fail_last_log_s = now_s
                        self._shadow_fail_logged_at = self._shadow_ladder_failures

    def _assert_shadow_ladder_contract(self, forecaster: Any) -> None:
        """Fail at BOOT if the shadow cannot accept the pinned quote map.

        The per-event handler around ``record_event_ladder`` catches everything, so
        a signature mismatch there is not an error — it is a TOTAL, SILENT shadow
        outage that renders one half of the ADR-023 paired comparison empty while
        every other indicator looks healthy. That is not hypothetical: adding the
        ``quotes`` kwarg did exactly this to a duck-typed collaborator, and only a
        test asserting on recorded ROWS caught it.

        A WARNING per event per cycle is the wrong instrument for a permanent,
        structural break — it is unmissable for ten minutes and then it is
        wallpaper. A startup failure is checked once, cannot be scrolled past, and
        happens before any measurement is lost.

        Deliberately NOT raising: a diagnostic must not be able to take down a book
        that would otherwise trade. It logs at ERROR, which the deploy healthcheck
        surfaces, and lets production run with the shadow leg explicitly known-dead
        rather than silently so.
        """
        import inspect

        # NOT set to "" yet. "" means VERIFIED HEALTHY, and the skip paths below
        # return without walking a single parameter — labelling those "" would
        # certify an unchecked collaborator, which is exactly the "manufactured
        # confidence" this check exists to prevent. Each skip records WHY it could
        # not verify instead.
        self._shadow_contract_error = None

        def _fail(reason: str) -> None:
            # ACCUMULATE. Last-write-wins loses the first reason when both
            # parameters are broken, and worse, a later WARNING (kwargs-absorbed)
            # could overwrite an earlier ERROR (positional-only) and silently
            # downgrade the recorded severity. Both are logged either way; this
            # keeps the summary field lossless too.
            prior = self._shadow_contract_error
            self._shadow_contract_error = f"{prior}; {reason}" if prior else reason

        method = getattr(forecaster, "record_event_ladder", None)
        if method is None:
            _fail("no record_event_ladder")
            logger.error(
                "shadow forecaster %r has no record_event_ladder — the shadow half "
                "of the paired comparison will record NOTHING",
                type(forecaster).__name__,
            )
            return
        name = type(forecaster).__name__

        # A bare Mock/MagicMock introspects to `(*args, **kwargs)`, so the loop
        # below would flag it "absorbed by **kwargs" — technically true of a Mock
        # and completely uninformative. Skip it, but record that we skipped: a test
        # double must never be able to read as verified.
        #
        # (An earlier revision of this comment said a Mock "would pass every check
        # below". That described the OLD name-membership logic, not this loop —
        # under the current code it is flagged, not passed. Corrected because a
        # comment describing superseded behaviour is how the last three defects in
        # this file survived review.)
        #
        # An autospec'd double is deliberately NOT skipped: it introspects as the
        # real function, so it gets genuinely verified. That is a property worth
        # keeping.
        if type(method).__module__.startswith("unittest.mock"):
            _fail("unverified: unittest.mock double")
            return
        try:
            params = inspect.signature(method).parameters
        except (TypeError, ValueError):  # builtins / C callables: unintrospectable
            _fail("unverified: unintrospectable callable")
            return

        # An `async def record_event_ladder` passes every signature check and then
        # returns an UNAWAITED COROUTINE on every call. Nothing raises, so the
        # catch-all never fires, and the shadow records nothing — precisely the
        # silent outage this check exists to catch, sailing through it. Not
        # hypothetical: the identical mistake (a sync wrapper around an async test)
        # was made in this codebase earlier today and only surfaced because two
        # tests failed loudly.
        if inspect.iscoroutinefunction(method):
            _fail("async def — the call site is synchronous")
            logger.error(
                "shadow forecaster %r.record_event_ladder is `async def` but the "
                "ladder call site is synchronous — every call returns an unawaited "
                "coroutine and the shadow half records NOTHING, silently",
                name,
            )
            return

        self._shadow_contract_error = ""  # real walk begins: healthy until _fail

        # POSITIONAL-ONLY is a real hole in a name-membership test: a collaborator
        # declared `(self, event_ticker, snapshot, quotes, /)` HAS both names, so a
        # membership check certifies it — and then every keyword call raises. The
        # call site passes `snapshot=`/`quotes=` by keyword, so positional-only is
        # exactly as broken as absent, and must be reported as such.
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        for required in ("snapshot", "quotes"):
            p = params.get(required)
            if p is not None and p.kind is not inspect.Parameter.POSITIONAL_ONLY:
                continue
            if p is not None:
                _fail(f"{required} is positional-only")
                logger.error(
                    "shadow forecaster %r.record_event_ladder declares %r as "
                    "POSITIONAL-ONLY — the call site passes it by keyword, so every "
                    "ladder call will raise and the shadow half will record NOTHING",
                    name,
                    required,
                )
            elif accepts_kwargs:
                # `**kwargs` ABSORBS the call, so nothing raises — the quieter and
                # more dangerous failure: the pin is accepted and may be ignored,
                # silently un-pinning the paired comparison. Deliberately NOT an
                # early return (an earlier revision returned here and therefore
                # skipped this loop entirely, checking nothing at all).
                _fail(f"{required} absorbed by **kwargs (may be ignored)")
                logger.warning(
                    "shadow forecaster %r.record_event_ladder has no explicit %r "
                    "parameter and absorbs it via **kwargs — the call will SUCCEED "
                    "and the value may be silently ignored",
                    name,
                    required,
                )
            else:
                _fail(f"{required} not accepted")
                logger.error(
                    "shadow forecaster %r.record_event_ladder does not accept %r — "
                    "every ladder call will raise and the shadow half will record "
                    "NOTHING this deploy",
                    name,
                    required,
                )

    def _get_regime_state(self) -> int:
        """Extract regime state from the most recent cycle signals."""
        for sig in self._cycle_signals:
            regime = sig.get("regime")
            if regime is not None:
                return int(regime)
        return 1  # default: neutral

    def _build_selector_context(
        self,
        market_data: Any,
        orderbook: Any | None,
    ) -> dict[str, float]:
        """Build LinUCB context dict for the contextual strategy selector.

        Features: spread_pct, vol, depth_ratio, regime_state, recent_win_rate.
        Missing values use selector defaults (spread=0, vol=0, regime=neutral).
        """
        ctx: dict[str, float] = {}

        # Spread as fraction of mid price
        if orderbook is not None:
            bid = getattr(orderbook, "best_bid_cents", 0) or 0
            ask = getattr(orderbook, "best_ask_cents", 0) or 0
            if bid > 0 and ask > 0:
                mid = (bid + ask) / 2.0
                ctx["spread_pct"] = (ask - bid) / mid

            # Depth ratio: ask depth / bid depth
            ask_side = getattr(orderbook, "ask_side", []) or []
            bid_side = getattr(orderbook, "bid_side", []) or []
            ask_depth = sum(sz for _, sz in ask_side) if ask_side else 0
            bid_depth = sum(sz for _, sz in bid_side) if bid_side else 0
            if bid_depth > 0:
                ctx["depth_ratio"] = ask_depth / bid_depth

        # Volatility from market data (implied or realized)
        iv = getattr(market_data, "implied_vol", None)
        if iv is not None:
            ctx["vol"] = float(iv)

        # HMM regime state (0=bear, 1=neutral, 2=bull)
        ctx["regime_state"] = float(self._get_regime_state())

        return ctx

    def _get_avg_edge_cents(self) -> float:
        """Compute average edge (cents) from approved signals this cycle."""
        edges = [s.get("edge_cents", 0) for s in self._cycle_signals if s.get("approved")]
        return sum(edges) / len(edges) if edges else 0.0

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def price_history(self) -> Any | None:
        """Shared PriceHistoryTracker (if configured)."""
        return self._price_history

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def stats(self) -> dict:
        """Get trader statistics."""
        pnl = self._pnl_tracker.summary()
        exec_stats = self._executor.stats
        return {
            "mode": self._config.mode,
            "running": self._running,
            "cycles": self._cycles,
            "signals_generated": self._signals_generated,
            "signals_approved": self._signals_approved,
            "signals_blocked": self._signals_blocked,
            "signals_blocked_band": self._signals_blocked_band,
            # #2373: kill-switch refusals counted instead of logged, since start (each
            # trip's first refusal is logged, not counted).
            "kill_switch_breaches_counted": self._kill_switch_breaches_counted,
            # #2365: startup loads of this book's registry that found it unreadable.
            "signal_registry_corrupt_loads": signal_registry_store.LOAD_COUNTS["corrupt"],
            "signal_registry_aside_failures": signal_registry_store.LOAD_COUNTS["aside_failed"],
            "api_errors": self._api_errors,
            # Shadow health. None = no shadow attached; "" = contract OK. Recorded
            # here for a consumer that does not exist yet (see the field's comment) —
            # the live signal today is the boot-time ERROR log.
            "shadow_contract_error": self._shadow_contract_error,
            "shadow_ladder_failures": self._shadow_ladder_failures,
            "record_skipped_game_started": (
                dict(self._record_skipped_game_started)
                if self._record_skipped_game_started
                else None
            ),
            "record_skipped_no_game_start": (
                dict(self._record_skipped_no_game_start)
                if self._record_skipped_no_game_start
                else None
            ),
            "equity_cents": pnl["total_equity_cents"],
            "cash_cents": pnl["cash_cents"],
            "realized_pnl_cents": pnl["realized_pnl_cents"],
            "unrealized_pnl_cents": pnl["unrealized_pnl_cents"],
            "trade_count": pnl["trade_count"],
            "fill_count": exec_stats["filled"],
            "position_count": pnl["open_positions"],
            "cycle_signals": getattr(self, "_cycle_signals", []),
        }

    # ------------------------------------------------------------------
    # Supervisor integration
    # ------------------------------------------------------------------

    def _write_pid_file(self) -> None:
        """Write PID file so supervisor can send SIGUSR1 for hot-reload."""
        if not self._config.checkpoint_path:
            return
        import os

        ckpt = Path(self._config.checkpoint_path)
        # Derive domain from checkpoint filename (paper_crypto_state.json → crypto)
        name = ckpt.stem  # e.g. "paper_crypto_state"
        parts = name.replace("paper_", "").replace("_state", "").split("_")
        domain = parts[0] if parts else "unknown"
        pid_path = ckpt.parent / f"paper_{domain}_pid"
        try:
            pid_path.write_text(str(os.getpid()))
            logger.debug("Wrote PID file %s (pid=%d)", pid_path, os.getpid())
        except OSError:
            logger.warning("Failed to write PID file %s", pid_path)

    def _remove_pid_file(self) -> None:
        """Remove PID file on shutdown."""
        if not self._config.checkpoint_path:
            return
        ckpt = Path(self._config.checkpoint_path)
        name = ckpt.stem
        parts = name.replace("paper_", "").replace("_state", "").split("_")
        domain = parts[0] if parts else "unknown"
        pid_path = ckpt.parent / f"paper_{domain}_pid"
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _apply_config_reload(self) -> None:
        """Re-read TOML config and hot-reload mutable fields.

        Called when SIGUSR1 sets ``_reload_requested``.  Requires both
        ``_sibyl_config`` and ``_config_path`` to be set (done by the
        factory at construction time).  If either is missing, this is
        a no-op.  If the TOML is malformed, the error is logged and the
        existing config is kept.
        """
        if self._sibyl_config is None or self._config_path is None:
            return

        logger.info("Config reload requested via SIGUSR1")
        try:
            from sibyl.config.loader import load_config

            new_config = load_config(self._config_path)
            changes = self._sibyl_config.reload_from(new_config)

            if changes:
                for change in changes:
                    logger.info("  config change: %s", change)

                # Propagate trader-level fields that LiveTraderConfig mirrors
                self._config.poll_interval_seconds = self._sibyl_config.trader.poll_interval_seconds

            logger.info("Config reload complete")
        except Exception:
            logger.error("Config reload failed — keeping existing config", exc_info=True)

    def _apply_override_reload(self) -> None:
        """Re-read monitor overrides and apply to running strategy.

        Called when SIGUSR1 sets ``_reload_requested``.  Reads the
        ConfigAdjuster sidecar and patches strategy parameters in place.
        """
        try:
            from sibyl.monitoring.config_adjuster import ConfigAdjuster

            adjuster = ConfigAdjuster()
            overrides = adjuster.load()
            if not overrides:
                logger.info("No overrides to apply")
                return

            applied = []

            # Patch strategy parameters if accessible
            strategy = self._strategy
            if hasattr(strategy, "_config"):
                cfg = strategy._config
                if "min_edge_cents" in overrides and hasattr(cfg, "min_edge_cents"):
                    old = cfg.min_edge_cents
                    cfg.min_edge_cents = int(overrides["min_edge_cents"])
                    applied.append(f"min_edge_cents: {old}→{cfg.min_edge_cents}")
                if "kelly_fraction_cap" in overrides and hasattr(cfg, "kelly_fraction_cap"):
                    old = cfg.kelly_fraction_cap
                    cfg.kelly_fraction_cap = float(overrides["kelly_fraction_cap"])
                    applied.append(f"kelly_fraction_cap: {old}→{cfg.kelly_fraction_cap}")

            # Check kill switch override
            if overrides.get("kill_switch_active"):
                if not self._risk_manager.kill_switch.is_triggered:
                    self._risk_manager.kill_switch.trigger("supervisor emergency pause")
                    applied.append("kill_switch: triggered")

            if applied:
                logger.info("Applied overrides: %s", ", ".join(applied))
            else:
                logger.info("Overrides present but no applicable fields")

        except Exception:
            logger.warning("Failed to reload overrides", exc_info=True)

    # ------------------------------------------------------------------
    # Signal handlers
    # ------------------------------------------------------------------

    def _setup_signal_handlers(self) -> None:
        """Register SIGTERM for graceful shutdown and SIGUSR1 for stats dump."""
        loop = asyncio.get_running_loop()

        loop.add_signal_handler(
            _signal.SIGTERM,
            functools.partial(self._handle_sigterm),
        )
        loop.add_signal_handler(
            _signal.SIGUSR1,
            functools.partial(self._handle_sigusr1),
        )
        logger.debug("Signal handlers registered (SIGTERM, SIGUSR1)")

    def _handle_sigterm(self) -> None:
        """SIGTERM → graceful shutdown."""
        logger.info("Received SIGTERM, initiating graceful shutdown")
        self._running = False
        self._stop_event.set()

    def _handle_sigusr1(self) -> None:
        """SIGUSR1 → dump stats + request config reload on next cycle."""
        s = self.stats
        pnl = self._pnl_tracker.total_equity_cents
        logger.info(
            "SIGUSR1 stats dump: cycles=%d approved=%d blocked=%d "
            "errors=%d equity=%d¢ kill_switch=%s",
            s["cycles"],
            s["signals_approved"],
            s["signals_blocked"],
            s["api_errors"],
            pnl,
            self._risk_manager.kill_switch.is_triggered,
        )
        # Flag for config/override hot-reload on next poll cycle
        self._reload_requested = True
        logger.info("Config reload requested (will apply on next cycle)")
