"""
Component factory -- instantiates pipeline components from configuration.

Provides factory functions that compose all Sibyl pipeline objects
(client, strategy, risk, execution, monitoring) from a SibylConfig.
The CLI commands call these instead of doing manual wiring.

Usage:
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.loader import load_config

    cfg = load_config("configs/paper_nfl.toml")
    trader = create_live_trader(cfg, strategy="directional", domain="nfl",
                                exchange="kalshi", paper=True)
    await trader.start()
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

from sibyl.civil import Basis, civil_day
from sibyl.config.schema import SibylConfig
from sibyl.domains.base import DomainPlugin
from sibyl.domains.registry import DomainRegistry
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig, SettlementBatch
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import MarketClient
from sibyl.monitoring.alert_manager import AlertManager
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.kill_switch import KillSwitchConfig, format_trigger_metric
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


def _int_key_dict(d: dict[Any, float] | None) -> dict[int, float] | None:
    """Convert TOML string keys to int keys (e.g. ``{"0": 0.1}`` → ``{0: 0.1}``)."""
    if d is None:
        return None
    return {int(k): float(v) for k, v in d.items()}


def _canonical_path(path: str) -> str:
    """``path`` normalised lexically (".." collapsed; symlinks are not followed and the
    file need not exist yet), and relative to the process cwd when it lies under it (the
    units run from the repo root). Spellings of one path (./data/x.json,
    data/sub/../x.json, data/x.json, its absolute form) give one string."""
    p = Path(os.path.normpath(path))
    if p.is_absolute():
        try:
            p = p.relative_to(Path.cwd())
        except ValueError:
            pass
    return p.as_posix()


def _book_key(kind: str, path: str) -> str:
    """One file-name component per book: ``<kind>.<basename>.<digest>``, where kind is
    ``ckpt`` (a checkpoint path) or ``cfg`` (a config path) and the digest is the first
    12 hex of sha256 over the WHOLE canonical path, a leading "/" included. Readable,
    and distinct paths give distinct keys: data/a__b.json, data/a/b.json and
    data__a/b.json are three books, and so are /abs/x.json and abs/x.json."""
    canonical = _canonical_path(path)
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:12]
    return f"{kind}.{PurePosixPath(canonical).name}.{digest}"


def create_settlement_subscribers(
    domain_names: list[str],
    alert_manager: AlertManager | None = None,
    registry: DomainRegistry | None = None,
    *,
    enable_pg_bus: bool = True,
    book_checkpoint: str | None = None,
    book_config: str | None = None,
) -> tuple[Any, list[Any]]:
    """Create a SettlementBus (or PgEventBus) with subscribers.

    Args:
        domain_names: List of active domain names.
        alert_manager: Optional alert manager to pass to the tracker.
        enable_pg_bus: If True, use PgEventBus for cross-process delivery.
        book_checkpoint: The book's checkpoint path. It keys the bus's retry file and
            the tracker's file per BOOK.
        book_config: The book's config path (``--config``), the key when there is no
            checkpoint. With neither, nothing is persisted (a WARNING says so).

    Returns:
        Tuple of (bus, list of subscribers).
    """
    from sibyl.learning.model_tracker import PerModelTracker

    # The bus's retry file (May 2 audit P1.7) and the tracker's file are per BOOK
    # (#2165 c): two books of one domain run in two processes, and keyed by the domain
    # set they shared one file, each rewriting it from its own state. The key is the
    # checkpoint path, else the config path (_book_key); a process with neither
    # persists nothing, since the bare domain file would be shared by every such
    # process. The retry queue is persisted but NOT replayed: replay_events() has no
    # caller (#2418).
    domain_key = "_".join(sorted(domain_names)) if domain_names else "default"
    if book_checkpoint:
        book: str | None = _book_key("ckpt", book_checkpoint)
    elif book_config:
        book = _book_key("cfg", book_config)
    else:
        book = None
        logger.warning(
            "settlement state for %s is NOT persisted: no checkpoint_path and no config "
            "path to key its book by (#2165); its retry queue and tracker are in memory",
            domain_key,
        )
    bus_persistence = (
        Path("data") / "settlement_bus_retry" / f"{domain_key}@{book}.jsonl" if book else None
    )

    if enable_pg_bus:
        try:
            from sibyl.learning.pg_event_bus import PgEventBus

            bus: Any = PgEventBus(enable_pg=True, persistence_path=bus_persistence)
        except Exception:
            logger.warning("PgEventBus init failed, falling back to SettlementBus")
            from sibyl.learning.settlement_bus import SettlementBus

            bus = SettlementBus(persistence_path=bus_persistence)
    else:
        from sibyl.learning.settlement_bus import SettlementBus

        bus = SettlementBus(persistence_path=bus_persistence)
    subscribers: list[Any] = []

    # Per-model tracker (always). Rolling Brier / accuracy survives restart via its
    # persist file (May 2 audit P2B/P2E), keyed per BOOK like the retry file. Each
    # process's tracker counts only its own book's settlements: the PG bus delivers
    # other processes' events only after PgEventBus.start(), which no trader calls. Keyed
    # per domain set, the two weather books both rewrote one weather.json, so the last
    # writer's counts replaced the other's (#2165 c).
    tracker = PerModelTracker(
        alert_manager=alert_manager,
        persist_path=Path("data") / "per_model_tracker" / f"{domain_key}@{book}.json"
        if book
        else None,
    )
    bus.subscribe(tracker)
    subscribers.append(tracker)

    # ADR-021 P1 measurement keystone. ORDER MATTERS: the AlphaEventLedger MUST
    # subscribe BEFORE the ScoreboardSubscriber so the settled row is back-filled
    # (mark_settled) before the scoreboard reads the ledger to compute the series
    # point. Both are fail-soft (a write failure never breaks the settle path) and
    # the scoreboard is NFL-only in PR-2 (ScoreboardConfig.domains); the other
    # binary domains fan out in PR-3. Equities is untouched — it stays served by
    # festina_composite_stats (no double-write).
    alpha_ledger: Any | None = None
    try:
        from sibyl.learning.alpha_event_ledger import AlphaEventLedger

        alpha_ledger = AlphaEventLedger()
        bus.subscribe(alpha_ledger)
        # ADR-021 #52-weather: the ledger is NOT on the measurement channel — forecast-only
        # rows are back-filled DIRECTLY by the settle sweep (mark_settled_forecasts, every
        # open row per contract, failure-aware). The measurement channel only triggers the
        # scoreboard recompute below, AFTER that direct back-fill.
        subscribers.append(alpha_ledger)
    except Exception:
        logger.debug("AlphaEventLedger settlement subscriber not wired", exc_info=True)

    try:
        from sibyl.monitoring.scoreboard import ScoreboardSubscriber

        # Pass the settlement-side ledger so the scoreboard surfaces its health
        # counters (skipped_missing_identity / unmatched_settlements /
        # unmatched_no_identity).
        # defer=True: score on a worker thread, not on the settlement bus.
        # The bus dispatches 9 subscribers synchronously, so scoreboard PG I/O
        # used to block every other subscriber and the settle path itself
        # (ADR-027 D6 / #53). Ordering is preserved and in fact strengthened —
        # AlphaEventLedger still commits BEFORE this subscriber is reached, so
        # the worker always observes the settlement it was handed.
        scoreboard = ScoreboardSubscriber(ledger=alpha_ledger, defer=True)
        bus.subscribe(scoreboard)
        # ADR-021 #52-weather: recompute on FORECAST-only outcomes via the measurement
        # channel. The sweep back-fills the ledger directly FIRST, then publishes here, so
        # the CRPS window already includes the freshly-settled forecast rows. The
        # measurement channel is excluded from the main money/learning/domain fanout.
        bus.subscribe_measurement(scoreboard)
        subscribers.append(scoreboard)
    except Exception:
        logger.debug("ScoreboardSubscriber not wired", exc_info=True)

    # Domain-specific refit triggers
    for domain in domain_names:
        if domain in ("nfl", "nhl", "mlb"):
            from sibyl.learning.elo_refit_trigger import EloRefitTrigger

            elo_trigger = EloRefitTrigger(domain=domain)
            bus.subscribe(elo_trigger)
            subscribers.append(elo_trigger)
        elif domain == "economics":
            from sibyl.learning.economics_refit_trigger import EconomicsRefitTrigger

            econ_trigger = EconomicsRefitTrigger()
            bus.subscribe(econ_trigger)
            subscribers.append(econ_trigger)

            # Wire Bayesian expert online updates via settlement bus
            try:
                from sibyl.domains.economics.bayesian_update_subscriber import (
                    BayesianUpdateSubscriber,
                )

                econ_registry = registry or DomainRegistry()
                econ_plugin = econ_registry._plugins.get("economics")
                if econ_plugin is not None:
                    econ_model = econ_plugin.get_model()
                    econ_expert = getattr(econ_model, "_bayesian_expert", None)
                    if econ_expert is not None:
                        update_sub = BayesianUpdateSubscriber(
                            plugin=econ_plugin,
                            model=econ_model,
                            expert=econ_expert,
                            save_dir=getattr(econ_expert, "model_dir", None),
                            save_every=10,
                        )
                        bus.subscribe(update_sub)
                        subscribers.append(update_sub)
            except Exception:
                logger.debug(
                    "Economics Bayesian update subscriber not wired",
                    exc_info=True,
                )
        else:
            # Generic refit trigger for other domains (crypto, etc.)
            from sibyl.learning.refit_trigger import BayesianRefitTrigger

            refit_trigger = BayesianRefitTrigger(
                domain=domain,
                model_name=f"{domain}_model",
            )
            bus.subscribe(refit_trigger)
            subscribers.append(refit_trigger)

    # Equities Bayesian regime online updates via settlement bus. Mirrors the
    # economics wiring (equities settles through the bus); the binary outcome
    # maps directly onto the expert's regime update. Off the trader hot path,
    # fail-soft, and persists the evolved regime_probs so the learning survives
    # a restart. Runs alongside the generic refit trigger wired in the loop.
    if "equities" in domain_names:
        try:
            from sibyl.domains.equities.bayesian_update_subscriber import (
                EquitiesBayesianUpdateSubscriber,
            )

            eq_registry = registry or DomainRegistry()
            eq_plugin = eq_registry._plugins.get("equities")
            if eq_plugin is not None:
                eq_model = eq_plugin.get_model()
                eq_expert = getattr(eq_model, "_bayesian_expert", None)
                if eq_expert is not None:
                    eq_sub = EquitiesBayesianUpdateSubscriber(expert=eq_expert)
                    bus.subscribe(eq_sub)
                    subscribers.append(eq_sub)
        except Exception:
            logger.debug(
                "Equities Bayesian update subscriber not wired",
                exc_info=True,
            )

    # Weather Bayesian (city, season) bias online updates. Needs plugin (parser)
    # + model (forecast-temp cache) like economics; the realized temp is fetched
    # from NWS at settle time. Off the hot path, fail-soft, persists the evolved
    # bias posteriors so seasonal learning survives a restart.
    if "weather" in domain_names:
        try:
            from sibyl.domains.weather.bayesian_update_subscriber import (
                WeatherBayesianUpdateSubscriber,
            )

            wx_registry = registry or DomainRegistry()
            wx_plugin = wx_registry._plugins.get("weather")
            if wx_plugin is not None:
                wx_model = wx_plugin.get_model()
                wx_expert = getattr(wx_model, "_bayesian_expert", None)
                if wx_expert is not None:
                    wx_sub = WeatherBayesianUpdateSubscriber(
                        plugin=wx_plugin,
                        model=wx_model,
                        expert=wx_expert,
                        save_dir=getattr(wx_expert, "model_dir", None),
                        save_every=10,
                    )
                    bus.subscribe(wx_sub)
                    subscribers.append(wx_sub)
        except Exception:
            logger.debug(
                "Weather Bayesian update subscriber not wired",
                exc_info=True,
            )

    # ADR-013 A2: SHADOW-gated MTM producer for the futures book — appends the
    # daily variation margin to the paper ledger so the fold covers the one book
    # that realizes via mark-to-market, not FIFO open/close fills. No-op unless
    # SIBYL_PAPER_LEDGER_SHADOW=1; ready-but-dormant until the MarkToMarketSettler
    # is driven live (it is backtest-only today).
    if "futures" in domain_names:
        from sibyl.learning.paper_ledger_mtm import LedgerMtmSubscriber

        mtm_producer = LedgerMtmSubscriber(domain="futures", account="paper")
        bus.subscribe_mtm(mtm_producer)
        subscribers.append(mtm_producer)

        # WS-FLY (ADR-015): daily mark-to-market losses → research tickets on a
        # SEPARATE channel / threshold (MTM_DRAWDOWN_THRESHOLD_CENTS) / ticket
        # budget from the binary-domain settlement loop. Brings continuous-PnL
        # sleeves (futures, commodity, options overlays) into the flywheel.
        try:
            from sibyl.learning.anomaly_to_ticket import MtmAnomalySubscriber
            from sibyl.research.queue import ResearchQueue

            mtm_anomaly_sub = MtmAnomalySubscriber(queue=ResearchQueue())
            bus.subscribe_mtm(mtm_anomaly_sub)
            subscribers.append(mtm_anomaly_sub)
        except Exception:
            logger.debug("MtmAnomalySubscriber not wired", exc_info=True)

    # Calibration drift detector → feeds the DriftGate
    from sibyl.learning.drift_detector import CalibrationDriftDetector

    cal_detector = CalibrationDriftDetector()
    bus.subscribe(cal_detector)
    subscribers.append(cal_detector)

    # AnomalyToTicketSubscriber — settlement losses + drift/alpha-decay/regime
    # events route through anomaly_router into research_queue tickets.
    # Closes the trader-side anomaly loop (the dashboard wires its own
    # subscriber for dashboard-side bus traffic; this one catches trader
    # settlements). Sharing the singleton via set_subscriber() lets
    # detector publishers (drift_detector, online_feature_selection)
    # dispatch via get_subscriber().handle(...) without coupling.
    try:
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            get_subscriber,
            set_subscriber,
        )
        from sibyl.research.queue import ResearchQueue

        existing = get_subscriber()
        if existing is None:
            anomaly_sub: AnomalyToTicketSubscriber = AnomalyToTicketSubscriber(
                queue=ResearchQueue()
            )
            set_subscriber(anomaly_sub)
        else:
            anomaly_sub = existing
        bus.subscribe(anomaly_sub)
        subscribers.append(anomaly_sub)
    except Exception:
        logger.debug("AnomalyToTicketSubscriber not wired", exc_info=True)

    # Persistent per-domain BayesianCalibrationTracker subscriber.
    # Closes the online-recalibration loop: previously adjusted_prob()
    # was called from predict() but on_settlement() was never invoked,
    # so the trackers accumulated zero live data. Now each settlement
    # updates the domain's Beta posteriors AND persists state to disk.
    try:
        from sibyl.learning.persistent_calibration_subscriber import (
            PersistentCalibrationSubscriber,
        )

        reg = registry or DomainRegistry()
        plugin_map = {d: reg._plugins[d] for d in domain_names if d in reg._plugins}
        if plugin_map:
            cal_sub = PersistentCalibrationSubscriber(plugin_by_domain=plugin_map)
            bus.subscribe(cal_sub)
            subscribers.append(cal_sub)
    except Exception:
        logger.debug("PersistentCalibrationSubscriber not wired", exc_info=True)

    # Signal correlation monitor — tracks pred-vs-outcome correlation
    try:
        from sibyl.monitoring.signal_correlation import SignalCorrelationMonitor

        sig_corr = SignalCorrelationMonitor(alert_manager=alert_manager)
        bus.subscribe(sig_corr)
        subscribers.append(sig_corr)
    except Exception:
        logger.debug("SignalCorrelationMonitor not wired", exc_info=True)

    # Calibration-drift auto-refit (May 2 audit P2A): when rolling
    # calibration drifts past thresholds, spawn refit_beta_cal.py
    # subprocess. The refit's built-in OOS gate decides whether to
    # promote the new artifact. Rate-limited to one attempt per domain
    # per 24h. Enabled domains default to {nhl, mlb, nfl} — research
    # domains only (equities Festina has its own retrain orchestrator).
    try:
        from sibyl.monitoring.calibration_drift_alerting import (
            CalibrationDriftAutoRefitSubscriber,
        )

        auto_refit = CalibrationDriftAutoRefitSubscriber()
        bus.subscribe(auto_refit)
        subscribers.append(auto_refit)
    except Exception:
        logger.debug("CalibrationDriftAutoRefitSubscriber not wired", exc_info=True)

    # Settlement → lessons store write-back (CON-OP-4). Built in PR #367 but
    # the one-line wire never landed, so the cross-side ``lessons`` table got
    # zero settlement outcomes. Default-on like its neighbors (no env gate):
    # construction is cheap (LessonsStore resolves lazily on first event) and
    # the threshold knob is the module's own SIBYL_LESSONS_THRESHOLD_CENTS
    # (default 500 = $5). Event-time fail-soft boundary (verified, #1843 panel
    # round): ``on_settlement`` catches internally — including the lazy
    # LessonsStore resolution on the first event after a PG outage — so a
    # store failure never raises into the bus. ``SettlementBus.publish`` would
    # additionally isolate a per-subscriber exception (try/except + retry
    # queue, settlement_bus.py), but the subscriber's own wrap is the
    # operative boundary: it also keeps a dead store from churning the bus
    # retry queue on every publish. Proven by
    # tests/unit/learning/test_lessons_settlement_writeback.py::
    # test_lazy_store_outage_is_fail_soft_on_a_real_bus.
    try:
        from sibyl.learning.lessons_settlement_writeback import LessonsWritebackSubscriber

        lessons_writeback = LessonsWritebackSubscriber()
        bus.subscribe(lessons_writeback)
        subscribers.append(lessons_writeback)
    except Exception:
        # WARNING, not debug: this exact wire was silently absent for months
        # (built #367, first wired by CON-OP-4) — a broken lessons write-back
        # must be loud enough to notice.
        logger.warning("LessonsWritebackSubscriber not wired", exc_info=True)

    logger.info(
        "Settlement bus created with %d subscribers for domains: %s",
        bus.subscriber_count,
        domain_names,
    )
    return bus, subscribers


def create_market_client(config: SibylConfig, exchange: str, paper: bool) -> MarketClient:
    """Create a market client (paper or live exchange).

    Args:
        config: Sibyl configuration.
        exchange: Exchange name ("kalshi", "polymarket", or "alpaca").
        paper: If True, return a PaperMarketClient.

    Returns:
        A MarketClient implementation.

    Raises:
        ValueError: Unknown exchange name.
    """
    if paper and exchange == "alpaca":
        # Alpaca has its own paper trading API — use the real client
        # (AlpacaAuth.from_env() reads ALPACA_PAPER=true → paper endpoint)
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        alpaca_auth = AlpacaAuth.from_env()
        return AlpacaClient(auth=alpaca_auth)

    if paper and exchange == "tradier":
        # Tradier's sandbox IS a paper environment — use the real client
        # (TradierAuth.from_env() reads TRADIER_SANDBOX=true → sandbox host)
        from sibyl.exchanges.tradier.auth import TradierAuth
        from sibyl.exchanges.tradier.client import TradierClient

        return TradierClient(auth=TradierAuth.from_env())

    if paper:
        from sibyl.execution.trade_executor import cost_model_for_exchange
        from sibyl.markets.paper_client import PaperMarketClient

        return PaperMarketClient(
            initial_balance_cents=config.risk.bankroll_cents,
            default_spread_cents=config.trader.paper_spread_cents,
            fee_model=cost_model_for_exchange(
                exchange, product=getattr(config.trader, "product", None)
            ),
            ioc_mode=False,  # Maker orders rest on book for realistic fills
        )

    if exchange == "kalshi":
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        auth = KalshiAuth.from_env()
        return KalshiClient(auth=auth)

    if exchange == "polymarket":
        from sibyl.exchanges.polymarket.auth import PolymarketAuth
        from sibyl.exchanges.polymarket.client import PolymarketClient

        poly_auth = PolymarketAuth.from_env()
        return PolymarketClient(auth=poly_auth)

    if exchange == "alpaca":
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        alpaca_auth = AlpacaAuth.from_env()
        return AlpacaClient(auth=alpaca_auth)

    if exchange == "kraken":
        from sibyl.exchanges.kraken.auth import KrakenAuth
        from sibyl.exchanges.kraken.client import KrakenClient

        kraken_auth = KrakenAuth.from_env()
        return KrakenClient(auth=kraken_auth)

    if exchange == "ibkr":
        from sibyl.exchanges.ibkr.auth import IBKRAuth
        from sibyl.exchanges.ibkr.client import IBKRClient

        ibkr_auth = IBKRAuth.from_env()
        return IBKRClient(auth=ibkr_auth)

    if exchange == "ironbeam":
        from sibyl.exchanges.ironbeam.auth import IronbeamAuth
        from sibyl.exchanges.ironbeam.client import IronbeamClient

        return IronbeamClient(auth=IronbeamAuth.from_env())

    if exchange == "tradier":
        from sibyl.exchanges.tradier.auth import TradierAuth
        from sibyl.exchanges.tradier.client import TradierClient

        return TradierClient(auth=TradierAuth.from_env())

    if exchange == "public":
        from sibyl.exchanges.public.auth import PublicAuth
        from sibyl.exchanges.public.client import PublicClient

        public_auth = PublicAuth.from_env()
        return PublicClient(auth=public_auth)

    raise ValueError(
        f"Unknown exchange: {exchange!r}. "
        "Valid: kalshi, polymarket, alpaca, kraken, ibkr, ironbeam, tradier, public"
    )


# Sentinels a config's ``model_dir`` may use to follow the registry instead of
# pinning a fixed path. Paper sports domains use ``@production`` so an autonomous
# promotion (the sports_promotion gate) actually reaches the running flywheel on
# the next service start. ``@paper_active`` (flywheel actuation close,
# 2026-07-23) is the PAPER-ONLY tier below production: it serves a WS1
# canary-promoted challenger, falling back to production while the tier is
# empty. The equities LIVE path deliberately keeps an explicit pin
# (registry-independent, ADR-011) and must NOT use a sentinel —
# TestLiveConfigsRegistryIndependence fails CI if any live config tries.
_REGISTRY_MODEL_DIR_SENTINELS = frozenset(
    {"@production", "registry", "registry:production", "@paper_active"}
)


class UnknownDomainError(ValueError):
    """A domain name ``create_domain_plugin`` has no branch for: the ONE refusal
    ``create_domain_registry`` skips. Every other ``ValueError`` (a sentinel that
    resolves to nothing, the ADR-011 live belt) refuses the boot (#2389)."""


class RegistryUnavailableError(RuntimeError):
    """A domain follows the registry and the registry could not be READ (the database
    down, a file unreadable). It refuses the boot naming the domain and the cause, never
    as the backend's raw text (#2389)."""


def _registry_read_errors() -> tuple[type[BaseException], ...]:
    """What a registry read raises when the registry itself is unavailable: the pg
    backend's ``psycopg2.Error`` (``OperationalError`` for a database that is down), an
    ``OSError`` or a ``RuntimeError``."""
    try:
        import psycopg2
    except ImportError:  # pragma: no cover - psycopg2 is a core dependency
        return (OSError, RuntimeError)
    return (OSError, RuntimeError, psycopg2.Error)


def _resolve_registry_model(domain: str, model_dir: str) -> tuple[Any, str]:
    """Resolve a registry sentinel to ``(entry, tier)`` — the shared core of
    ``_resolve_model_dir`` (artifact path) and ``_resolve_production_model_id``
    (measurement identity), so the served model and its attribution can never
    diverge.

    ``@paper_active`` resolves ``get_paper_active(domain) or
    get_production(domain)`` — the exact fallback the registry's
    ``get_paper_active`` docstring prescribes. This is the wire that makes the
    WS1 ``shadow_production → paper_active`` auto-promotion actually change
    which model the PAPER trader serves; before it the tier was a label with no
    reader on any trader path (the same dead seam ``shadow_production`` was
    before WS1). PAPER-only by construction: ``get_paper_active`` can never
    surface on the live path (registry.py SAFETY note).

    Raises ValueError when nothing resolves — a loud misconfiguration beats
    silently loading nothing.
    """
    from sibyl.models.registry import ModelRegistry

    tier = "production"
    try:
        registry = ModelRegistry()
        if model_dir == "@paper_active":
            entry = registry.get_paper_active(domain)
            if entry is not None and entry.path:
                tier = "paper_active"
            else:
                entry = registry.get_production(domain)
        else:
            entry = registry.get_production(domain)
    except _registry_read_errors() as exc:
        raise RegistryUnavailableError(
            f"config model_dir='{model_dir}' for domain '{domain}' follows the registry, "
            f"but the registry could not be read: {type(exc).__name__}: {exc}"
        ) from exc
    if entry is None or not entry.path:
        tiers = "paper_active or production" if model_dir == "@paper_active" else "production"
        msg = (
            f"config model_dir='{model_dir}' for domain '{domain}' follows the "
            f"registry, but no {tiers} model is registered for it"
        )
        raise ValueError(msg)
    return entry, tier


def _resolve_model_dir(domain: str, model_dir: str) -> str:
    """Resolve a ``model_dir`` that follows the registry.

    A config may set ``model_dir = "@production"`` (or ``"@paper_active"`` for
    paper books that should serve a self-proved challenger the moment the WS1
    canary promotes it) to load whichever model the registry currently marks
    for that tier — so a promotion auto-propagates to the next service start
    instead of being stranded behind a hardcoded path. A plain filesystem path
    is returned unchanged.

    Raises ValueError if a sentinel is used but nothing resolves for the
    domain, or it resolves to an artifact DIRECTORY that is not on disk — a
    loud misconfiguration beats silently loading nothing. Only the directory
    is checked: one that exists without the file its model needs (economics'
    ``bayesian/posterior.json``) still loads, and still falls back without a
    word (#2414). Raises RegistryUnavailableError if the registry cannot be
    read.
    """
    if model_dir not in _REGISTRY_MODEL_DIR_SENTINELS:
        return model_dir
    entry, tier = _resolve_registry_model(domain, model_dir)
    if not Path(entry.path).exists():
        # Relative artifact paths are read against the cwd, which is the model's own
        # base: the units run from the repo root.
        raise ValueError(
            f"config model_dir='{model_dir}' for domain '{domain}' follows the registry to "
            f"{tier} {entry.model_id}, but its artifact {entry.path!s} is not on disk "
            f"(cwd {Path.cwd()})"
        )
    logger.info(
        "factory: %s model_dir=%s follows registry → %s %s (%s)",
        domain,
        model_dir,
        tier,
        entry.model_id,
        entry.path,
    )
    return str(entry.path)


def _resolve_production_model_id(domain: str | None, config: SibylConfig) -> str:
    """The registry ``model_id`` for ``domain`` IFF its config follows the
    registry (``model_dir`` is a registry sentinel) — sentinel-aware, so an
    ``@paper_active`` book attributes to the model it actually serves.

    ADR-021 PR-3b: binary sports paper books (mlb/nhl) set ``model_dir="@production"``
    with NO ``[tournament]`` block, so they have no alpha-ledger ``model_id`` source
    and ``_record_alpha_prediction`` would drop every row at ``if not model_id``.
    This supplies one that tracks ``sports_promotion`` auto-promotion (a hardcoded
    TOML id would go stale and would also arm the validator-outcome bridge). Returns
    ``""`` when the domain is pinned to a filesystem path or stamps ``model_id`` on
    its own signals (NFL) so those paths are untouched. Fail-soft: any registry
    error → ``""`` (the ledger then drops the row with a loud warning, never crashes
    the trade path).
    """
    if not domain:
        return ""
    try:
        dc = config.domains.get(domain)
        model_dir = getattr(dc, "model_dir", "") if dc is not None else ""
        if model_dir not in _REGISTRY_MODEL_DIR_SENTINELS:
            return ""
        entry, _tier = _resolve_registry_model(domain, model_dir)
        return getattr(entry, "model_id", "") or ""
    except Exception:
        logger.debug("registry model_id resolution failed for %s", domain, exc_info=True)
        return ""


def _effective_tournament_model_id(domain: str | None, config: SibylConfig) -> str:
    """``[tournament].model_id``, unless the domain's ``model_dir`` follows a
    registry sentinel that resolves to a DIFFERENT model — then the resolved id
    wins, loudly.

    Rationale (flywheel actuation close): ``paper_crypto.toml`` hardcodes
    ``[tournament].model_id = "crypto_v16b"`` so the settlement bridge
    attributes outcomes to the baseline. Once ``model_dir = "@paper_active"``
    serves a canary-promoted challenger, that hardcode would keep crediting the
    OLD model — the ADR-021 mis-key class, which would poison the paired
    comparison the promotion itself depends on. Attribution must track the
    SERVED model. Behavior-preserving while the tier is empty: the fallback
    resolves production, whose ``model_id`` equals the hardcode.

    Deliberately returns ``""`` when ``[tournament].model_id`` is unset — an
    empty tournament id must stay empty (it gates the validator-outcome bridge;
    arming it implicitly for the no-``[tournament]`` sports books would be a
    behavior change; their identity flows via ``production_model_id`` instead).
    """
    configured = config.tournament.model_id
    if not configured:
        return configured
    resolved = _resolve_production_model_id(domain, config)
    if not resolved:
        # Panel gate #1446 (Kimi): a sentinel-following book whose resolution
        # failed keeps the TOML hardcode — that may be stale if the served tier
        # changed. Never silent: the fail-soft "" must leave a trace.
        dc = config.domains.get(domain) if domain else None
        if dc is not None and getattr(dc, "model_dir", "") in _REGISTRY_MODEL_DIR_SENTINELS:
            logger.warning(
                "factory: [tournament].model_id=%r kept, but registry resolution "
                "FAILED for sentinel-following domain %s — attribution may be "
                "stale if the served tier changed this boot",
                configured,
                domain,
            )
        return configured
    if resolved != configured:
        logger.warning(
            "factory: [tournament].model_id=%r overridden by registry-resolved %r "
            "for domain %s (model_dir follows the registry; attribution tracks "
            "the served model)",
            configured,
            resolved,
            domain,
        )
        return resolved
    return configured


def create_domain_plugin(
    domain: str,
    config: SibylConfig,
    *,
    price_service: Any | None = None,
    data_store: Any | None = None,
) -> DomainPlugin:
    """Create and configure a domain plugin.

    Args:
        domain: Domain name ("nfl", "crypto").
        config: Sibyl configuration.
        price_service: Optional CryptoPriceService for crypto domain.
        data_store: Optional CryptoDataStore for crypto domain.
            Wired so the production paper trader's
            ``get_prediction_context`` can populate the supplementary
            feature slice (coinmetrics / exchange_flow / onchain /
            macro / fear_greed / options_chain). Without it the
            extractor NaN-fills ~138 of 214 features (audit 2026-05-24).

    Returns:
        A configured DomainPlugin.

    Raises:
        UnknownDomainError: Unknown domain name (a ``ValueError``; the only
            refusal ``create_domain_registry`` skips).
        ValueError: A LIVE config following the registry (see the runtime belt
            below), or a registry sentinel that resolves to nothing. Both refuse
            the boot.
    """
    # Runtime live-independence belt (panel gate #1446, defense-in-depth beside
    # the CI-time TestLiveConfigsRegistryIndependence glob): a real-capital
    # config must pin a hardcoded model_dir — a registry sentinel on a live
    # book (copy-paste of a paper config, say) must refuse to BOOT, not follow
    # a promotion. ADR-011 live independence, enforced at both CI and runtime.
    _dc = config.domains.get(domain)
    if (
        not config.paper_mode
        and _dc is not None
        and getattr(_dc, "model_dir", "") in _REGISTRY_MODEL_DIR_SENTINELS
    ):
        raise ValueError(
            f"LIVE config (paper_mode=false) must not follow the registry: domain "
            f"'{domain}' model_dir={_dc.model_dir!r} must be a hardcoded pin "
            f"(ADR-011 live independence)"
        )
    if domain == "nfl":
        from sibyl.domains.nfl.plugin import NFLDomainPlugin

        domain_cfg = config.domains.get("nfl")
        model_dir = _resolve_model_dir("nfl", domain_cfg.model_dir if domain_cfg else "")
        plugin = NFLDomainPlugin(model_dir=model_dir)
        if domain_cfg:
            plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return plugin

    if domain == "crypto":
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin

        domain_cfg = config.domains.get("crypto")
        crypto_plugin = CryptoDomainPlugin(
            price_service=price_service,
            data_store=data_store,
        )
        if domain_cfg:
            # Route through the registry resolver so paper_crypto's
            # model_dir="@paper_active" serves a canary-promoted challenger
            # (flywheel actuation close). Plain paths pass through unchanged.
            crypto_plugin.configure(
                {
                    "model_dir": _resolve_model_dir("crypto", domain_cfg.model_dir),
                    **domain_cfg.extra,
                }
            )
        return crypto_plugin

    if domain == "economics":
        from sibyl.domains.economics.plugin import EconomicsDomainPlugin

        domain_cfg = config.domains.get("economics")
        econ_plugin = EconomicsDomainPlugin()
        if domain_cfg:
            # #2389: paper_economics.toml says "@production". Passed raw, the model looked
            # for a directory of that name, found none and priced rule-based only, while
            # every ledger row claimed the registry's economics_bayesian_v3.
            econ_plugin.configure(
                {
                    "model_dir": _resolve_model_dir("economics", domain_cfg.model_dir),
                    **domain_cfg.extra,
                }
            )
        return econ_plugin

    if domain == "mlb":
        from sibyl.domains.mlb.plugin import MLBDomainPlugin

        domain_cfg = config.domains.get("mlb")
        model_dir = _resolve_model_dir("mlb", domain_cfg.model_dir if domain_cfg else "")
        mlb_plugin = MLBDomainPlugin(model_dir=model_dir)
        if domain_cfg:
            mlb_plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return mlb_plugin

    if domain == "nhl":
        from sibyl.domains.nhl.plugin import NHLDomainPlugin

        domain_cfg = config.domains.get("nhl")
        model_dir = _resolve_model_dir("nhl", domain_cfg.model_dir if domain_cfg else "")
        nhl_plugin = NHLDomainPlugin(model_dir=model_dir)
        if domain_cfg:
            nhl_plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return nhl_plugin

    if domain == "weather":
        from sibyl.domains.weather.plugin import WeatherDomainPlugin

        domain_cfg = config.domains.get("weather")
        raw_dir = domain_cfg.model_dir if domain_cfg else ""
        if raw_dir == "@paper_active":
            # A weather paper_active row is a θ of the weather_logit_blend family: a
            # transform of the parent's cells, with no model artifact. Its directory holds
            # params.json only, so loading it as a model_dir would price nothing and say
            # nothing (#2389's class). The book serves a θ through
            # domains.weather.theta_serving (RSI S3), never through model_dir.
            raise ValueError(
                "config model_dir='@paper_active' for domain 'weather': a weather "
                "paper_active θ has no model artifact; pin the parent (model_dir) and set "
                "[domains.weather] serve_registry_theta = true to serve it (RSI S3)"
            )
        # RSI S3 B3 (#2389): resolve a registry sentinel before the model sees it.
        model_dir = _resolve_model_dir("weather", raw_dir)
        forecast_svc = None
        if domain_cfg:
            cache_dir = domain_cfg.extra.get(
                "cache_dir",
                "data/weather/forecast_cache",
            )
            from sibyl.domains.weather.data.forecast_service import (
                WeatherForecastService,
            )

            forecast_svc = WeatherForecastService(cache_dir=cache_dir)

        weather_plugin = WeatherDomainPlugin(
            model_dir=model_dir,
            forecast_service=forecast_svc,
        )
        if domain_cfg:
            weather_plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return weather_plugin

    if domain == "equities":
        from sibyl.domains.equities.plugin import EquitiesDomainPlugin

        domain_cfg = config.domains.get("equities")
        # No equities config follows the registry today (the LIVE one must not: the belt
        # above), so this is a plain pass-through for every book; it stops a future
        # sentinel from reaching the model raw (#2389).
        model_dir = _resolve_model_dir("equities", domain_cfg.model_dir if domain_cfg else "")
        equities_plugin = EquitiesDomainPlugin(model_dir=model_dir)
        if domain_cfg:
            equities_plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return equities_plugin

    if domain == "futures":
        from sibyl.domains.futures.plugin import FuturesDomainPlugin

        domain_cfg = config.domains.get("futures")
        model_dir = _resolve_model_dir("futures", domain_cfg.model_dir if domain_cfg else "")
        futures_plugin = FuturesDomainPlugin(model_dir=model_dir)
        if domain_cfg:
            futures_plugin.configure({"model_dir": model_dir, **domain_cfg.extra})
        return futures_plugin

    raise UnknownDomainError(
        f"Unknown domain: {domain!r}. "
        "Valid: nfl, crypto, economics, mlb, nhl, weather, equities, futures"
    )


def create_domain_registry(
    config: SibylConfig,
    domains: list[str] | None = None,
    *,
    price_service: Any | None = None,
    data_store: Any | None = None,
) -> DomainRegistry:
    """Create a DomainRegistry with the specified domains registered.

    Args:
        config: Sibyl configuration.
        domains: Domain names to register. If None, registers all
                 enabled domains from config.
        price_service: Optional CryptoPriceService for crypto domain.
        data_store: Optional CryptoDataStore for crypto domain (drives
            the supplementary feature slice in
            ``get_prediction_context``).

    Returns:
        A configured DomainRegistry.
    """
    registry = DomainRegistry()

    if domains is None:
        # Auto-discover from config: register all enabled domains
        domains = [name for name, dcfg in config.domains.items() if dcfg.enabled]

    for domain_name in domains:
        try:
            plugin = create_domain_plugin(
                domain_name,
                config,
                price_service=price_service,
                data_store=data_store,
            )
            registry.register(plugin)
        except UnknownDomainError:
            # Only an unknown NAME is skipped. Until #2389 this caught every ValueError,
            # so a registry sentinel resolving to nothing, or a LIVE config following the
            # registry, booted the book WITHOUT the domain behind this same warning.
            logger.warning("Unknown domain %r, skipping", domain_name)

    return registry


def _create_mean_reversion_strategy(config: SibylConfig) -> TradingStrategy:
    """Create a MeanReversionStrategy from config.

    Shared helper used by both the standalone ``mean_reversion`` path and
    the auto-wrap ensemble path, eliminating config-mapping duplication.
    """
    from sibyl.trading.mean_reversion import MeanReversionConfig, MeanReversionStrategy

    mr_cfg = config.strategies.mean_reversion
    return MeanReversionStrategy(
        config=MeanReversionConfig(
            entry_z_threshold=mr_cfg.entry_z_threshold,
            exit_z_threshold=mr_cfg.exit_z_threshold,
            lookback_window=mr_cfg.lookback_window,
            velocity_lookback=mr_cfg.velocity_lookback,
            min_observations=mr_cfg.min_observations,
            min_days_to_expiry=mr_cfg.min_days_to_expiry,
            reversion_confidence=mr_cfg.reversion_confidence,
            kelly_fraction_cap=mr_cfg.kelly_fraction_cap,
            max_contracts_per_signal=mr_cfg.max_contracts_per_signal,
            cooldown_seconds=mr_cfg.cooldown_seconds,
            bankroll_cents=config.risk.bankroll_cents,
        ),
    )


def _wrap_with_mean_reversion(
    directional: TradingStrategy,
    config: SibylConfig,
) -> TradingStrategy:
    """Wrap a DirectionalStrategy with a MeanReversionStrategy in an ensemble.

    When both ``[strategy.directional]`` and ``[strategy.mean_reversion]``
    are enabled, this creates a ``SignalEnsembleStrategy`` that runs both
    strategies on every market data event.  This doubles signal diversity:
    directional captures ML-predicted edge while mean-reversion captures
    Bollinger-band dislocations.

    Uses ``min_agreement=0.4`` so that a single strategy's signal (50%
    agreement with 2 strategies) passes the ``> min_agreement`` filter.
    Sets ``require_unanimous_edge=False`` since mean-reversion signals
    use a different edge model than directional.

    Args:
        directional: The already-constructed DirectionalStrategy.
        config: Sibyl configuration (used for mean-reversion params).

    Returns:
        A SignalEnsembleStrategy wrapping both strategies.
    """
    from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy

    mr_strategy = _create_mean_reversion_strategy(config)

    ensemble = SignalEnsembleStrategy(
        strategies=[directional, mr_strategy],
        config=EnsembleConfig(
            min_agreement=0.4,
            combination_method="confidence_weighted",
            require_unanimous_edge=False,
        ),
    )

    logger.info(
        "Wrapped directional + mean_reversion in SignalEnsembleStrategy "
        "(min_agreement=0.4, require_unanimous_edge=False)",
    )
    return ensemble


def create_strategy(
    name: str,
    config: SibylConfig,
    registry: DomainRegistry | None = None,
    *,
    _skip_ensemble_wrap: bool = False,
) -> TradingStrategy:
    """Create a trading strategy from config.

    Args:
        name: Strategy name ("directional", "market_maker", "arbitrage", "stat_arb").
        config: Sibyl configuration.
        registry: DomainRegistry for contract routing (required for directional/hybrid).
        _skip_ensemble_wrap: Internal flag to prevent nested ensemble wrapping
            when called recursively from the ``ensemble`` path.

    Returns:
        A TradingStrategy instance.

    Raises:
        ValueError: Unknown strategy name.
    """
    # Equities holding-horizon soak: when [strategy.equities_value].enabled, the
    # equities paper trader uses the cross-sectional value-rebalance strategy
    # instead of the prediction-market DirectionalStrategy (which discards
    # dollar-priced stocks). Gated on the flag so only the equities configs that
    # set it are affected — every other domain's config leaves it False. The
    # strategy keeps its own isolated dollar ledger and emits no broker orders.
    if config.strategies.equities_value.enabled:
        from sibyl.trading.equities_value import (
            EquitiesValueConfig,
            EquitiesValueRebalanceStrategy,
        )

        evc = config.strategies.equities_value
        return EquitiesValueRebalanceStrategy(
            EquitiesValueConfig(
                model_dir=evc.model_dir,
                top_n=evc.top_n,
                max_holding_days=evc.max_holding_days,
                min_piotroski=evc.min_piotroski,
                min_altman_z=evc.min_altman_z,
                max_sector_pct=evc.max_sector_pct,
                include_adrs=evc.include_adrs,
                bankroll_dollars=evc.bankroll_dollars,
                round_trip_cost_bps=evc.round_trip_cost_bps,
                state_path=evc.state_path,
            )
        )

    if name == "directional":
        from sibyl.execution.trade_executor import (
            KALSHI_COSTS,
            KALSHI_DYNAMIC_COSTS,
            CostModel,
        )
        from sibyl.trading.directional import (
            BiasConfig,
            CalibrationConfig,
            DirectionalConfig,
            DirectionalStrategy,
            ExitConfig,
            KellyConfig,
            MakerConfig,
            OverlayConfig,
            RegimeConfig,
        )

        strat_cfg = config.strategies.directional

        # Apply monitor overrides (JSON sidecar patches TOML config)
        effective_min_edge = strat_cfg.min_edge_cents
        effective_kelly_cap = strat_cfg.kelly_fraction_cap
        if config.monitor.enabled:
            from sibyl.monitoring.config_adjuster import ConfigAdjuster

            overrides = ConfigAdjuster(config.monitor.overrides_path).load()
            if "min_edge_cents" in overrides:
                effective_min_edge = int(overrides["min_edge_cents"])
                logger.info("Monitor override: min_edge_cents=%d", effective_min_edge)
            if "kelly_fraction_cap" in overrides:
                effective_kelly_cap = float(overrides["kelly_fraction_cap"])
                logger.info("Monitor override: kelly_fraction_cap=%.3f", effective_kelly_cap)

        domain_cfg = config.domains.get("nfl")
        model_dir = domain_cfg.model_dir if domain_cfg else ""

        # Cost model: dynamic (order-book-aware) or static Kalshi fees.
        # Equities via Alpaca have $0 commissions — no cost model.
        trader_domain = config.trader.domain or ""
        if "equities" in trader_domain:
            cost_model: CostModel | None = None
        else:
            cost_model = KALSHI_DYNAMIC_COSTS if strat_cfg.use_dynamic_cost_model else KALSHI_COSTS

        # Regime Kelly caps: convert TOML string keys to int keys
        regime_kelly_caps = _int_key_dict(strat_cfg.regime_kelly_caps)
        regime_radius_multipliers = _int_key_dict(strat_cfg.regime_radius_multipliers)

        dc = DirectionalConfig(
            min_edge_cents=effective_min_edge,
            max_contracts_per_signal=strat_cfg.max_contracts_per_signal,
            use_meta_labeling=strat_cfg.use_meta_labeling,
            prediction_cache_seconds=strat_cfg.prediction_cache_seconds,
            model_dir=model_dir,
            bankroll_cents=config.risk.bankroll_cents,
            cost_model=cost_model,
            diagnostic_mode=strat_cfg.diagnostic_mode,
            prediction_cache_max_entries=strat_cfg.prediction_cache_max_entries,
            # Touchable-price edge ([trader.quote_quality].use_touchable_edge):
            # edge vs the price we can actually TRADE at (YES: ask; NO: bid),
            # entries priced to cross the spread. Default False — other
            # domains' edge math is byte-identical.
            use_touchable_edge=bool(
                getattr(getattr(config.trader, "quote_quality", None), "use_touchable_edge", False)
            ),
            # Base strategy fields
            min_confidence=strat_cfg.min_confidence,
            min_meta_prob=strat_cfg.min_meta_prob,
            cooldown_seconds=strat_cfg.cooldown_seconds,
            enabled_sports=strat_cfg.enabled_sports,
            # Sub-config groups
            kelly=KellyConfig(
                kelly_fraction_cap=effective_kelly_cap,
                use_kelly_sizing=strat_cfg.use_kelly_sizing,
                group_kelly_cap=strat_cfg.group_kelly_cap,
                portfolio_kelly_cap=strat_cfg.portfolio_kelly_cap,
                cross_group_correlation=strat_cfg.cross_group_correlation,
                vol_target=strat_cfg.vol_target,
                default_n_effective=strat_cfg.default_n_effective,
                correlation_scale_threshold=strat_cfg.correlation_scale_threshold,
                correlation_min_scale=strat_cfg.correlation_min_scale,
                use_wasserstein_kelly=strat_cfg.use_wasserstein_kelly,
                wasserstein_default_radius=strat_cfg.wasserstein_default_radius,
                wasserstein_min_radius=strat_cfg.wasserstein_min_radius,
                regime_kelly_caps=regime_kelly_caps,
                regime_radius_multipliers=regime_radius_multipliers,
            ),
            exits=ExitConfig(
                enable_exits=strat_cfg.enable_exits,
                exit_edge_cents=strat_cfg.exit_edge_cents,
                stop_loss_cents=strat_cfg.stop_loss_cents,
                partial_exit_enabled=strat_cfg.partial_exit_enabled,
                partial_exit_edge_cents=strat_cfg.partial_exit_edge_cents,
                dynamic_exit_enabled=strat_cfg.dynamic_exit_enabled,
                dynamic_exit_ramp_hours=strat_cfg.dynamic_exit_ramp_hours,
            ),
            bias=BiasConfig(
                longshot_threshold_cents=strat_cfg.longshot_threshold_cents,
                longshot_edge_multiplier=strat_cfg.longshot_edge_multiplier,
                favorite_threshold_cents=strat_cfg.favorite_threshold_cents,
                favorite_edge_multiplier=strat_cfg.favorite_edge_multiplier,
                price_bucket_edges=strat_cfg.price_bucket_edges,
                domain_price_bucket_overrides=strat_cfg.domain_price_bucket_overrides,
                yes_lowprice_threshold_cents=strat_cfg.yes_lowprice_threshold_cents,
                yes_lowprice_edge_multiplier=strat_cfg.yes_lowprice_edge_multiplier,
                no_highprice_threshold_cents=strat_cfg.no_highprice_threshold_cents,
                no_highprice_edge_multiplier=strat_cfg.no_highprice_edge_multiplier,
            ),
            maker=MakerConfig(
                maker_enabled=strat_cfg.maker_enabled,
                maker_spread_threshold_cents=strat_cfg.maker_spread_threshold_cents,
                maker_offset_cents=strat_cfg.maker_offset_cents,
                maker_max_wait_seconds=strat_cfg.maker_max_wait_seconds,
                maker_requote_aggression_cents=strat_cfg.maker_requote_aggression_cents,
                maker_max_requotes=strat_cfg.maker_max_requotes,
            ),
            calibration=CalibrationConfig(
                calibration_regime_filter=strat_cfg.calibration_regime_filter,
                calibration_audit_path=strat_cfg.calibration_audit_path,
                overconfident_scale=strat_cfg.overconfident_scale,
                underconfident_scale=strat_cfg.underconfident_scale,
            ),
            overlay=OverlayConfig(
                use_options_divergence=strat_cfg.use_options_divergence,
                min_options_divergence_pct=strat_cfg.min_options_divergence_pct,
                options_divergence_weight=strat_cfg.options_divergence_weight,
                use_settlement_boost=strat_cfg.use_settlement_boost,
                settlement_zone_hours=strat_cfg.settlement_zone_hours,
                settlement_edge_boost=strat_cfg.settlement_edge_boost,
                use_expiry_gamma_scaler=strat_cfg.use_expiry_gamma_scaler,
                expiry_min_tte_hours=strat_cfg.expiry_min_tte_hours,
                expiry_ramp_start_hours=strat_cfg.expiry_ramp_start_hours,
                expiry_min_scale=strat_cfg.expiry_min_scale,
                use_event_scaling=strat_cfg.use_event_scaling,
                event_edge_multipliers=strat_cfg.event_edge_multipliers,
                event_cooldown_hours=strat_cfg.event_cooldown_hours,
                event_approach_boost=strat_cfg.event_approach_boost,
                event_approach_hours=strat_cfg.event_approach_hours,
                use_cusum=strat_cfg.use_cusum,
                cusum_threshold=strat_cfg.cusum_threshold,
                cusum_drift=strat_cfg.cusum_drift,
                cusum_cooldown_seconds=strat_cfg.cusum_cooldown_seconds,
                use_lascal=strat_cfg.use_lascal,
                lascal_source_prior=strat_cfg.lascal_source_prior,
                lascal_ema_alpha=strat_cfg.lascal_ema_alpha,
                use_sentiment_filter=strat_cfg.use_sentiment_filter,
                sentiment_contra_scale=strat_cfg.sentiment_contra_scale,
                use_logit_diffusion=strat_cfg.use_logit_diffusion,
                logit_jump_scale=strat_cfg.logit_jump_scale,
                use_pin_filter=strat_cfg.use_pin_filter,
                pin_pause_threshold=strat_cfg.pin_pause_threshold,
                use_weather_consensus=strat_cfg.use_weather_consensus,
                weather_consensus_scale=strat_cfg.weather_consensus_scale,
                weather_disagreement_scale=strat_cfg.weather_disagreement_scale,
                weather_consensus_threshold_f=strat_cfg.weather_consensus_threshold_f,
                weather_disagreement_threshold_f=strat_cfg.weather_disagreement_threshold_f,
            ),
            regime=RegimeConfig(
                use_regime_tactics=strat_cfg.use_regime_tactics,
                bull_min_edge_mult=strat_cfg.bull_min_edge_mult,
                neutral_min_edge_mult=strat_cfg.neutral_min_edge_mult,
                bear_min_edge_mult=strat_cfg.bear_min_edge_mult,
                bull_kelly_scale=strat_cfg.bull_kelly_scale,
                neutral_kelly_scale=strat_cfg.neutral_kelly_scale,
                bear_kelly_scale=strat_cfg.bear_kelly_scale,
                unknown_regime_mult=strat_cfg.unknown_regime_mult,
                unknown_kelly_scale=strat_cfg.unknown_kelly_scale,
                use_vol_tracker=strat_cfg.use_vol_tracker,
                vol_tracker_window=strat_cfg.vol_tracker_window,
                vol_tracker_halflife=strat_cfg.vol_tracker_halflife,
                vol_tracker_target_vol=strat_cfg.vol_tracker_target_vol,
                vol_tracker_min_kelly_scale=strat_cfg.vol_tracker_min_kelly_scale,
            ),
        )

        # Create Black-Litterman allocator if enabled
        allocator = None
        portfolio_cfg = config.strategies.portfolio
        if portfolio_cfg.enabled:
            from sibyl.trading.portfolio_allocator import (
                BlackLittermanAllocator,
                PortfolioConfig,
            )

            allocator = BlackLittermanAllocator(
                config=PortfolioConfig(
                    risk_aversion=portfolio_cfg.risk_aversion,
                    tau=portfolio_cfg.tau,
                    min_weight=portfolio_cfg.min_weight,
                    max_weight=portfolio_cfg.max_weight,
                    equilibrium_method=portfolio_cfg.equilibrium_method,
                    denoise_covariance=portfolio_cfg.denoise_covariance,
                ),
            )
            logger.info("Black-Litterman allocator created for directional strategy")

        # Event calendar (F4): create when event scaling is enabled
        event_calendar = None
        if dc.use_event_scaling:
            try:
                from sibyl.domains.shared.event_engine import EventCalendar

                event_calendar = EventCalendar()
                logger.info("EventCalendar created for directional strategy")
            except Exception:
                logger.warning("Failed to create EventCalendar", exc_info=True)

        # Meta-labeler injection: extract from domain model if available
        meta_classifier = None
        if registry is not None:
            for plugin in registry._plugins.values():
                model = getattr(plugin, "_model", None)
                if model is not None:
                    ml = getattr(model, "meta_labeler", None)
                    if ml is not None:
                        meta_classifier = ml
                        logger.info(
                            "Meta-labeler injected from %s model",
                            type(model).__name__,
                        )
                        break

        strategy: TradingStrategy = DirectionalStrategy(
            config=dc,
            registry=registry,
            allocator=allocator,
            event_calendar=event_calendar,
            meta_classifier=meta_classifier,
        )

        # Auto-wrap: when mean_reversion is also enabled, combine both
        # strategies in a SignalEnsembleStrategy for signal diversity.
        # Skip when called from the explicit "ensemble" path to prevent nesting.
        mr_cfg = config.strategies.mean_reversion
        if mr_cfg.enabled and not _skip_ensemble_wrap:
            strategy = _wrap_with_mean_reversion(strategy, config)

        return strategy

    if name == "market_maker":
        from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig

        mm_cfg = config.strategies.market_maker
        mc = MarketMakerConfig(
            base_spread_cents=mm_cfg.base_spread_cents,
            max_inventory=mm_cfg.max_inventory,
            quote_size=mm_cfg.quote_size,
            uncertainty_multiplier=mm_cfg.uncertainty_multiplier,
        )
        return MarketMaker(config=mc)

    if name == "arbitrage":
        from sibyl.trading.arbitrage import ArbitrageConfig, ArbitrageStrategy

        arb_cfg = config.strategies.arbitrage
        ac = ArbitrageConfig(
            min_edge_cents=arb_cfg.min_edge_cents,
            max_contracts_per_signal=arb_cfg.max_contracts_per_signal,
            cooldown_seconds=arb_cfg.cooldown_seconds,
        )
        return ArbitrageStrategy(config=ac)

    if name == "stat_arb":
        from sibyl.trading.stat_arb import StatArbConfig, StatArbStrategy

        sa_cfg = config.strategies.stat_arb
        sc = StatArbConfig(
            z_score_threshold=sa_cfg.z_score_threshold,
            lookback_window=sa_cfg.lookback_window,
            min_observations=sa_cfg.min_observations,
            max_contracts_per_signal=sa_cfg.max_contracts_per_signal,
        )
        return StatArbStrategy(config=sc)

    if name == "hybrid":
        from sibyl.trading.hybrid import HybridConfig, HybridStrategy
        from sibyl.trading.market_maker import MarketMakerConfig

        strat_cfg = config.strategies.directional
        mm_cfg = config.strategies.market_maker
        domain_cfg = config.domains.get("nfl")
        model_dir = domain_cfg.model_dir if domain_cfg else ""
        hc = HybridConfig(
            directional_edge_cents=strat_cfg.min_edge_cents,
            mm_config=MarketMakerConfig(
                base_spread_cents=mm_cfg.base_spread_cents,
                max_inventory=mm_cfg.max_inventory,
                quote_size=mm_cfg.quote_size,
                uncertainty_multiplier=mm_cfg.uncertainty_multiplier,
            ),
            kelly_fraction_cap=strat_cfg.kelly_fraction_cap,
            max_directional_contracts=strat_cfg.max_contracts_per_signal,
            use_meta_labeling=strat_cfg.use_meta_labeling,
            min_meta_prob=strat_cfg.min_meta_prob,
            model_dir=model_dir,
            prediction_cache_seconds=strat_cfg.prediction_cache_seconds,
            bankroll_cents=config.risk.bankroll_cents,
            regime_kelly_caps=_int_key_dict(strat_cfg.regime_kelly_caps),
        )
        return HybridStrategy(config=hc, registry=registry)

    if name == "longshot_fader":
        from sibyl.trading.longshot_fader import LongshotFaderConfig, LongshotFaderStrategy

        lf_cfg = LongshotFaderConfig(
            bankroll_cents=config.risk.bankroll_cents,
        )
        return LongshotFaderStrategy(config=lf_cfg)

    if name == "mean_reversion":
        return _create_mean_reversion_strategy(config)

    if name == "ensemble":
        from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy

        ens_cfg = config.strategies.ensemble
        child_strategies = [
            create_strategy(
                child_name,
                config,
                registry=registry,
                _skip_ensemble_wrap=True,
            )
            for child_name in ens_cfg.strategies
        ]
        return SignalEnsembleStrategy(
            strategies=child_strategies,
            config=EnsembleConfig(
                min_agreement=ens_cfg.min_agreement,
                combination_method=ens_cfg.combination_method,
                require_unanimous_edge=ens_cfg.require_unanimous_edge,
            ),
        )

    if name == "futures":
        # ADR-003 Phase 1 futures overlay. Substrate-only wiring: returns
        # a TSMOMStrategy configured from `config.strategies.futures` with
        # a no-op series_fetcher when `series_source == "none"` (signals
        # won't fire until the parquet fetcher follow-up lands).
        from sibyl.markets.futures_registry import FuturesContractRegistry
        from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

        fut_cfg = config.strategies.futures
        tsmom_cfg = TSMOMConfig(
            lookback_observations=fut_cfg.lookback_observations,
            target_vol_annualized=fut_cfg.target_vol_annualized,
            max_leverage_per_family=fut_cfg.max_leverage_per_family,
            max_contracts_per_family=fut_cfg.max_contracts_per_family,
            base_capital_cents=fut_cfg.base_capital_cents,
            min_signal_magnitude=fut_cfg.min_signal_magnitude,
            enabled_roots=tuple(fut_cfg.enabled_roots),
            rebalance_cooldown_seconds=fut_cfg.rebalance_cooldown_seconds,
        )

        series_fetcher: Any | None
        if fut_cfg.series_source == "parquet":
            from sibyl.trading.futures.parquet_series_fetcher import (
                build_parquet_series_fetcher,
            )

            series_fetcher = build_parquet_series_fetcher(Path("data/futures"))
        else:
            # Boot-smoke mode: no fetcher; TSMOM.generate_signals will
            # return [] for any family without state. Lets the systemd
            # unit start cleanly before the data pipeline is online.
            series_fetcher = None

        # Macro-regime exposure overlay (ADR-015 4a): scales TSMOM gross exposure
        # down in high-VIX / inverted-curve regimes (never direction). Fail-soft —
        # a missing macro parquet leaves the multiplier at 1.0.
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        return TSMOMStrategy(
            config=tsmom_cfg,
            registry=FuturesContractRegistry(),
            series_fetcher=series_fetcher,
            macro_provider=MacroDataProvider(),
        )

    if name == "tail_harvester":
        # REFUSED, fail closed (2026-10-01 letter-parse audit; follow-up #2466). The
        # harvester prices every daily_high leg from registry.parse_contract -- the ticker-
        # LETTER parse -- as an exceedance tail at the letter's threshold, and never reads
        # the venue's strike_type. A `B` leg is a 1F `between` cell, so a cheap cell reads
        # as a 10-25% tail and is bought YES (KXHIGHAUS-26JUL01-B93.5 at 10c: edge 12c,
        # model 22%). The class and its tests stay. It is built again here, and goes back
        # into the weather_ensemble book, once it prices the venue's geometry. It stays in
        # VALID_STRATEGIES so a run that asks for it gets THIS reason, not "invalid".
        raise ValueError(
            "Strategy 'tail_harvester' is disabled (#2466): it prices every daily_high leg "
            "as an exceedance tail at the ticker letter's threshold and never reads the "
            "venue's strike_type, so a 1F `between` cell reads as a 10-25% tail. It returns "
            "once it prices the venue's geometry."
        )

    if name in (
        "cycle_sniper",
        "hrrr_override",
        "pair_trader",
        "precip_timing",
        "weather_ensemble",
    ):
        from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy
        from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
        from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader
        from sibyl.domains.weather.precip_timing import PrecipTimingConfig, PrecipTimingScanner

        def _cycle_sniper():
            return CycleSniperStrategy(config=CycleSniperConfig(), registry=registry)

        def _hrrr():
            return HRRROverrideStrategy(config=HRRROverrideConfig(), registry=registry)

        def _pair():
            return CrossCityPairTrader(config=CrossCityPairConfig(), registry=registry)

        def _precip():
            return PrecipTimingScanner(config=PrecipTimingConfig(), registry=registry)

        builders: dict[str, Callable[[], TradingStrategy]] = {
            "cycle_sniper": _cycle_sniper,
            "hrrr_override": _hrrr,
            "pair_trader": _pair,
            "precip_timing": _precip,
        }
        if name == "weather_ensemble":
            from sibyl.trading.signal_ensemble import EnsembleConfig, SignalEnsembleStrategy

            # tail_harvester is NOT a child of this book: see its refusal above (#2466).
            # The list is explicit so that re-adding it to the book is its own decision.
            # Dropping a child changes the AGGREGATE, not the other children: a lone
            # child's signal now carries agreement 1/4 (it was 1/5).
            ensemble_children = ("cycle_sniper", "hrrr_override", "pair_trader", "precip_timing")

            # Pass-through config: the weather strategies are orthogonal (different
            # signals / different contracts), so they rarely co-vote.  Setting
            # min_agreement=0.0 means agreement > 0.0 clears the vote gate
            # (see signal_ensemble.py line: `if agreement <= config.min_agreement: continue`),
            # so a single child's signal passes through.  require_unanimous_edge=False
            # allows signals without unanimous positive edge across children.
            return SignalEnsembleStrategy(
                [builders[child]() for child in ensemble_children],
                config=EnsembleConfig(min_agreement=0.0, require_unanimous_edge=False),
            )
        return builders[name]()

    raise ValueError(
        f"Unknown strategy: {name!r}. "
        "Valid: directional, market_maker, arbitrage, stat_arb, hybrid, "
        "longshot_fader, mean_reversion, ensemble, futures, "
        "cycle_sniper, hrrr_override, pair_trader, precip_timing, "
        "weather_ensemble (tail_harvester is refused: #2466)"
    )


def _build_group_resolver(registry: DomainRegistry | None) -> Any:
    """Build a dynamic correlation group resolver from a DomainRegistry.

    Returns a callable ``(contract_id: str) -> str | None`` that uses
    the registry's parser to extract the underlying asset (e.g. "BTC")
    or domain-specific grouping (e.g. "KC" for NFL team).
    """
    if registry is None:
        return None

    def resolve(contract_id: str) -> str | None:
        metadata = registry.parse_contract(contract_id)
        if metadata is None:
            return None
        return metadata.extra.get("asset") or metadata.extra.get("team") or metadata.domain

    return resolve


def _find_directional_config(strategy: Any) -> Any:
    """Extract DirectionalConfig from a strategy (possibly wrapped in ensemble).

    Recursively searches through ``_strategies`` for ensemble wrappers
    so the PPO tuner can mutate the config object in-place.

    Returns:
        DirectionalConfig reference, or None if not found.
    """
    if hasattr(strategy, "_config"):
        from sibyl.trading.directional import DirectionalConfig

        if isinstance(strategy._config, DirectionalConfig):
            return strategy._config
    if hasattr(strategy, "_strategies"):
        for child in strategy._strategies:
            result = _find_directional_config(child)
            if result is not None:
                return result
    return None


def create_risk_manager(
    config: SibylConfig,
    feature_groups: dict[str, dict] | None = None,
    drift_gate: Any | None = None,
    cvar_gate: Any | None = None,
    pca_detector: Any | None = None,
    pca_feature_names: list[str] | None = None,
    autoencoder_detector: Any | None = None,
    autoencoder_feature_names: list[str] | None = None,
    registry: DomainRegistry | None = None,
    online_selector: Any | None = None,
    *,
    event_bus: Any | None = None,
    audit_trail: Any | None = None,
    domain: str | None = None,
) -> tuple[RiskManager, Any]:
    """Create a risk manager from config.

    Args:
        config: Sibyl configuration.
        feature_groups: Domain-specific feature groups for health checking.
        drift_gate: Optional DriftGate for calibration drift scaling.
        cvar_gate: Optional CVaRGate for tail risk scaling/blocking.
        pca_detector: Optional PCADriftDetector loaded from model artifacts.
        pca_feature_names: Feature names for PCA drift detection.
        autoencoder_detector: Optional AutoencoderDriftDetector from model artifacts.
        autoencoder_feature_names: Feature names for autoencoder drift detection.

    Returns:
        Tuple of (RiskManager, VPINEstimator | None).
    """
    risk = config.risk
    # Per-contract position limit: use explicit config or default to
    # total exposure / number of contracts (at least 5% floor)
    position_pct = risk.max_position_pct
    if position_pct <= 0:
        n_contracts = len(config.trader.contract_ids) or 10
        position_pct = max(0.05, risk.max_total_exposure_pct / n_contracts)

    # VPIN toxicity gate (opt-in)
    vpin_estimator = None
    if risk.enforce_vpin_gate:
        from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

        vpin_config = VPINConfig(
            bucket_volume=risk.vpin_bucket_volume,
            n_buckets=risk.vpin_n_buckets,
            toxicity_threshold=risk.vpin_toxicity_threshold,
            scale_threshold=risk.vpin_scale_threshold,
            min_scale=risk.vpin_min_scale,
        )
        vpin_estimator = VPINEstimator(
            config=vpin_config,
            classification=risk.vpin_classification,
        )
        logger.info(
            "VPIN gate enabled (bucket=%d, n=%d, threshold=%.2f, classification=%s)",
            risk.vpin_bucket_volume,
            risk.vpin_n_buckets,
            risk.vpin_toxicity_threshold,
            risk.vpin_classification,
        )

    group_resolver = _build_group_resolver(registry)

    # Margin gate (Layer 2.6, ADR-003 — futures-only). When the operator
    # opts in via enable_margin_gate=true in the TOML, construct the gate
    # from the per-family margin config + thresholds. Falls back gracefully
    # to None (gate is a no-op) if the config file is missing or the
    # feature flag is off.
    margin_gate = None
    if risk.enable_margin_gate:
        try:
            from sibyl.risk.margin_gate import MarginGate
            from sibyl.risk.margin_manager import MarginConfig, MarginManager

            margin_config = MarginConfig(
                warning_utilization_pct=risk.margin_warning_utilization_pct,
                soft_block_utilization_pct=risk.margin_soft_block_utilization_pct,
                kill_switch_utilization_pct=risk.margin_kill_switch_utilization_pct,
                overnight_buffer_pct=risk.margin_overnight_buffer_pct,
                enable_cross_product_offsets=risk.margin_enable_cross_product_offsets,
            )
            margin_gate = MarginGate(MarginManager(margin_config))
            logger.info(
                "Margin gate enabled (warn=%.0f%%, soft_block=%.0f%%, kill=%.0f%%)",
                margin_config.warning_utilization_pct * 100,
                margin_config.soft_block_utilization_pct * 100,
                margin_config.kill_switch_utilization_pct * 100,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "MarginGate construction failed (%s); Layer 2.6 disabled. "
                "Futures positions will fall through margin checks.",
                exc,
            )

    rm_config = RiskManagerConfig(
        limit_config=LimitConfig(
            max_position_pct=position_pct,
            max_exposure_pct=risk.max_total_exposure_pct,
            max_correlation_pct=risk.max_correlation_pct,
        ),
        kill_switch_config=KillSwitchConfig(
            max_daily_loss_pct=risk.max_daily_loss_pct,
            max_drawdown_pct=risk.max_drawdown_pct,
            max_consecutive_errors=risk.max_consecutive_errors,
            rolling_realized_loss_enabled=risk.rolling_realized_loss_enabled,
            rolling_realized_loss_window_days=risk.rolling_realized_loss_window_days,
            max_rolling_realized_loss_pct=risk.max_rolling_realized_loss_pct,
            max_ruin_loss_pct=risk.max_ruin_loss_pct,
        ),
        enforce_feature_health=risk.enforce_feature_health,
        enforce_kill_switch=risk.enforce_kill_switch,
        enforce_position_limits=risk.enforce_position_limits,
        enforce_cvar_gate=risk.enforce_cvar_gate,
        enforce_vpin_gate=risk.enforce_vpin_gate,
        enforce_margin_gate=risk.enable_margin_gate,
        enforce_feature_starvation=risk.enforce_feature_starvation,
        enforce_data_quality_halt=risk.enforce_data_quality_halt,
        data_quality_env=risk.data_quality_env,
        enforce_correlation_stress=risk.enforce_correlation_stress,
    )
    rm = RiskManager(
        bankroll_cents=risk.bankroll_cents,
        config=rm_config,
        day_basis=risk.day_basis,
        feature_groups=feature_groups,
        drift_gate=drift_gate,
        pca_detector=pca_detector,
        pca_feature_names=pca_feature_names,
        autoencoder_detector=autoencoder_detector,
        autoencoder_feature_names=autoencoder_feature_names,
        cvar_gate=cvar_gate,
        vpin_estimator=vpin_estimator,
        group_resolver=group_resolver,
        online_selector=online_selector,
        kill_switch_on_trigger=_kill_switch_audit_callback(),
        margin_gate=margin_gate,
        event_bus=event_bus,
        audit_trail=audit_trail,
        domain=domain,
    )
    return rm, vpin_estimator


def _kill_switch_audit_callback() -> Callable[[Any], None]:
    """Build a best-effort callback that records kill-switch trips.

    Writes one ``kind='anomaly'`` lesson row tagged source='auto:kill_switch'
    so the gmk synthesizer can pick up halt patterns alongside other
    anomaly events. Failure to write is swallowed — the kill switch's
    primary job (halt trading) does not depend on observability.
    """

    def _emit(event: Any) -> None:
        try:
            from sibyl.learning.lessons import LessonsStore

            store = LessonsStore()
            summary = (
                f"kill_switch: {event.reason} "
                f"(value={format_trigger_metric(event.reason, event.trigger_value)}, "
                f"threshold={format_trigger_metric(event.reason, event.threshold)}, "
                f"equity=${event.equity_at_trigger_cents / 100:,.2f})"
            )
            detail = {
                "reason": event.reason,
                "trigger_value": float(event.trigger_value),
                "threshold": float(event.threshold),
                "equity_at_trigger_cents": int(event.equity_at_trigger_cents),
                "peak_equity_cents": int(event.peak_equity_cents),
                "positions_open": int(event.positions_open),
                "orders_open": int(event.orders_open),
                "triggered_at": event.triggered_at.isoformat(),
            }
            store.write(
                source="auto:kill_switch",
                kind="anomaly",
                summary=summary,
                detail=detail,
                domain="meta",
                confidence=1.0,
            )
        except Exception:
            # Best-effort: never let observability failure crash the halt path.
            pass

    return _emit


def _setup_crypto_price_service(
    config: SibylConfig,
    domain_names: list[str],
) -> Any:
    """Create and preload the CryptoPriceService for paper crypto trading.

    Returns None if crypto is not in the domain list or paper mode is off.
    """
    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore

    data_dir = "data/crypto"
    crypto_cfg = config.domains.get("crypto")
    if crypto_cfg and "data_dir" in crypto_cfg.extra:
        data_dir = crypto_cfg.extra["data_dir"]

    interval = "1d"
    if crypto_cfg and "price_interval" in crypto_cfg.extra:
        interval = crypto_cfg.extra["price_interval"]

    store = CryptoDataStore(data_dir)
    fetcher = CryptoDataFetcher()

    # Optional supplementary data fetchers
    derivatives_fetcher = None
    iv_fetcher = None
    macro_fetcher = None
    fear_greed_fetcher = None
    options_fetcher = None
    try:
        from sibyl.domains.crypto.data.derivatives_fetcher import (
            DerivativesFetcher,
        )

        derivatives_fetcher = DerivativesFetcher()
    except Exception:
        logger.debug("DerivativesFetcher unavailable", exc_info=True)
    try:
        from sibyl.domains.crypto.data.iv_fetcher import IVFetcher

        iv_fetcher = IVFetcher()
    except Exception:
        logger.debug("IVFetcher unavailable", exc_info=True)
    try:
        from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher

        macro_fetcher = MacroFetcher()
    except Exception:
        logger.debug("MacroFetcher unavailable", exc_info=True)
    try:
        from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher

        fear_greed_fetcher = FearGreedFetcher()
    except Exception:
        logger.debug("FearGreedFetcher unavailable", exc_info=True)
    try:
        from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher

        options_fetcher = OptionsFetcher()
    except Exception:
        logger.debug("OptionsFetcher unavailable", exc_info=True)

    crypto_price_service = CryptoPriceService(
        store,
        fetcher=fetcher,
        interval=interval,
        derivatives_fetcher=derivatives_fetcher,
        iv_fetcher=iv_fetcher,
        macro_fetcher=macro_fetcher,
        fear_greed_fetcher=fear_greed_fetcher,
        # Without this injection refresh_options_summaries silently no-ops
        # (fetcher-is-None guard) and the SVI chain / options-implied priors
        # starve — the third link of the dead chain #1219/#1220 fixed.
        options_fetcher=options_fetcher,
    )
    crypto_price_service.preload(["BTC", "ETH"])
    crypto_price_service.preload_supplementary(["BTC", "ETH"])

    # Bootstrap: fetch initial data if no parquet exists for this interval
    if interval != "1d":
        import asyncio

        for asset in ("BTC", "ETH"):
            prices = crypto_price_service.get_prices(asset, lookback_bars=1)
            if prices.empty:
                try:
                    asyncio.run(crypto_price_service.refresh(asset))
                except Exception:
                    logger.warning(
                        "Bootstrap fetch failed for %s (%s interval). "
                        "Trader will attempt recovery via contract refresh loop.",
                        asset,
                        interval,
                        exc_info=True,
                    )

    return crypto_price_service


# Kalshi weather series tracked by the paper weather books. Used by both the
# startup discovery and the hourly contract refresher (audit 2026-06-09 F#15:
# the universe was frozen at process start because only crypto wired a
# refresher, so contract_refresh_interval_seconds was silently inert).
# Live-probed against the Kalshi API 2026-07-16: Kalshi retired the legacy
# compact tickers (KXHIGHCH/KXHIGHLA/... and ALL KXLOW*/KXRAIN* — every one
# returns 0 open events) and lists daily-high series under longer codes.
# Only series with a FULL settlement mapping (parser city -> normalize_city
# -> CITY_STATIONS NWS station) belong here: an unmappable series scans and
# opens positions that can never settle — the exact NY wedge this list's
# 2026-07-16 refresh fixed. KXHIGHAUS + KXHIGHPHIL are live on Kalshi but
# EXCLUDED until their settlement stations are verified against the series
# rulebook and mapped (Kalshi settles Austin on Camp Mabry KATT, not the
# airport — wrong station = poisoned settlements).
_WEATHER_SERIES = [
    "KXHIGHNY",
    "KXHIGHCHI",
    "KXHIGHLAX",
    "KXHIGHMIA",
    "KXHIGHDEN",
]


async def _discover_weather_contracts() -> list[str]:
    """Discover open Kalshi weather markets across the tracked series.

    Creates a fresh KalshiClient inside the current event loop (the httpx
    async client is bound to its loop, so the startup scan client cannot be
    reused from a later refresh loop/thread).
    """
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    _wc = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
    found: list[str] = []
    for series in _WEATHER_SERIES:
        try:
            events = await _wc.get_events(series_ticker=series, limit=5, status="open")
            for ev in events[:3]:
                eticker = ev.get("event_ticker", "")
                markets = await _wc.get_markets(event_ticker=eticker, limit=10)
                for m in markets:
                    t = m.get("ticker", "")
                    if t:
                        found.append(t)
        except Exception:
            pass
    try:
        await _wc.close()
    except Exception:
        pass
    return found


def _discover_weather_contracts_sync() -> list[str]:
    """Run weather discovery in a fresh event loop.

    Safe both from the sync factory startup path and from a worker thread
    (LiveTrader._contract_refresh_loop invokes refreshers via
    ``asyncio.to_thread``, where no event loop is running).
    """
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_discover_weather_contracts())
    finally:
        loop.close()


def _make_weather_refresher() -> Callable[[], list[str]]:
    """Build a sync weather-universe refresher for the contract refresh loop.

    Mirrors the crypto ``_make_refresher`` pattern: a sync callable run via
    ``asyncio.to_thread`` that re-discovers open Kalshi weather markets and
    re-stamps the freshness sidecar (a 0-contract scan still means "the
    scanner ran"). Returns [] on failure so the refresh loop keeps the
    previous universe and fast-retries.
    """

    def _refresh() -> list[str]:
        try:
            found = _discover_weather_contracts_sync()
        except Exception:
            logger.warning("Weather Kalshi discovery failed", exc_info=True)
            found = []
        try:
            from sibyl.monitoring.freshness_sidecar import write_last_check_sidecar

            write_last_check_sidecar(
                Path("data/weather"),
                source="weather_scanner",
                universe_size=len(found),
                tickers_with_signals=len(found),
            )
        except Exception:
            logger.debug("Weather freshness sidecar write failed", exc_info=True)
        return found

    return _refresh


def _make_sports_refresher(domain: str) -> Callable[[], list[str]]:
    """Build a sync NHL/MLB/NFL universe refresher for the refresh loop.

    Each call creates a fresh KalshiClient inside a fresh event loop (the
    startup ``_scan_client`` is bound to the startup loop, which is closed by
    the time the refresh loop runs) and re-runs the domain's scanner-driven
    contract generator. Returns [] on failure so the refresh loop keeps the
    previous universe.
    """

    def _refresh() -> list[str]:
        import asyncio

        async def _scan() -> list[str]:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient

            scan_client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
            try:
                if domain == "nhl":
                    from sibyl.domains.nhl.contract_generator import generate_nhl_contracts

                    return await generate_nhl_contracts(scan_client, include_futures=True)
                if domain == "mlb":
                    from sibyl.domains.mlb.contract_generator import generate_mlb_contracts

                    return await generate_mlb_contracts(scan_client)
                from sibyl.domains.nfl.contract_generator import generate_nfl_contracts

                return await generate_nfl_contracts(scan_client)
            finally:
                try:
                    await scan_client.close()
                except Exception:
                    pass

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_scan())
        except Exception:
            logger.warning("%s contract refresh failed", domain.upper(), exc_info=True)
            return []
        finally:
            loop.close()

    return _refresh


def _economics_strikes_per_event(config: SibylConfig) -> int:
    """``[domains.economics] strikes_per_event``, or the module default.

    Raises at startup, rather than trading a universe nobody asked for, when the key is
    set to anything but a positive integer.
    """
    from sibyl.domains.economics.contract_generator import STRIKES_PER_EVENT

    dcfg = config.domains.get("economics")
    value = dcfg.extra.get("strikes_per_event", STRIKES_PER_EVENT) if dcfg else STRIKES_PER_EVENT
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"[domains.economics] strikes_per_event must be a positive integer, got {value!r}"
        )
    return value


def _make_economics_refresher(
    strikes_per_event: int | None = None,
) -> Callable[[], list[str]]:
    """Build a sync economics-universe refresher for the refresh loop.

    Same shape as :func:`_make_sports_refresher`: a fresh KalshiClient inside a fresh
    event loop per call, the open markets of each series in
    ``contract_generator.DISCOVERY_SERIES`` (with the venue's ``custom_strike``), then
    ``select_paper_contracts``, at most ``strikes_per_event`` per event (default
    ``contract_generator.STRIKES_PER_EVENT``). Returns [] on failure so the refresh loop
    keeps the previous universe.
    """

    def _refresh() -> list[str]:
        import asyncio

        from sibyl.domains.economics.contract_generator import (
            DISCOVERY_SERIES,
            STRIKES_PER_EVENT,
            select_paper_contracts,
        )

        async def _scan() -> list[dict]:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient

            scan_client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
            try:
                markets: list[dict] = []
                for series in DISCOVERY_SERIES:
                    markets.extend(
                        await scan_client.get_markets(
                            series_ticker=series, status="open", with_custom_strike=True
                        )
                    )
                return markets
            finally:
                try:
                    await scan_client.close()
                except Exception:
                    pass

        loop = asyncio.new_event_loop()
        try:
            markets = loop.run_until_complete(_scan())
        except Exception:
            logger.warning("Economics contract refresh failed", exc_info=True)
            return []
        finally:
            loop.close()
        return select_paper_contracts(
            markets,
            strikes_per_event=STRIKES_PER_EVENT if strikes_per_event is None else strikes_per_event,
        )

    return _refresh


def _compose_contract_refreshers(
    refreshers: list[Callable[[], list[str]]],
) -> Callable[[], list[str]]:
    """Compose per-domain refreshers into LiveTrader's single refresher slot.

    A single refresher is returned as-is (crypto-only books keep their
    existing behavior byte-for-byte). Multiple refreshers are concatenated —
    one failed/empty component contributes nothing while the others still
    refresh — then passed through the same string-level correlated-bet dedup
    the startup path applies.
    """
    if len(refreshers) == 1:
        return refreshers[0]

    def _refresh_all() -> list[str]:
        from sibyl.exchanges.kalshi.dedup import dedupe_contract_ids_by_event

        combined: list[str] = []
        for part in refreshers:
            try:
                combined.extend(part())
            except Exception:
                logger.warning("Contract refresher component failed", exc_info=True)
        return dedupe_contract_ids_by_event(combined)

    return _refresh_all


def _seed_paper_quotes(
    client: Any,
    contract_ids: list[str],
    registry: DomainRegistry,
    trader_domain: str,
) -> int:
    """Seed paper contracts at bootstrap — REAL Kalshi quotes when the scan has them.

    Quote-fix root cause: the crypto bracket scan fetches full Kalshi market
    dicts (carrying real ``yes_bid``/``yes_ask``) but the paper book was seeded
    from ``model_init_price`` — the model's OWN prediction — so edge ≡ 0 by
    construction (15h signal droughts), or from a 50¢ default (fantasy 35-45¢
    edges). For every contract present in the scanned-market cache with a sane
    two-sided quote, the REAL bid/ask is installed via ``update_quote``
    (provenance ``kalshi_live``); everything else keeps the legacy seed but is
    provenance-stamped (``model_seed``/``default``) so the
    [trader.quote_quality] gate can tell them apart. Returns the number of
    contracts seeded with real quotes.
    """
    from sibyl.domains.crypto.bracket_scan import get_scanned_market
    from sibyl.execution.price_feed import get_economics_init_price, model_init_price
    from sibyl.markets.paper_client import two_sided_quote_ok

    real_quoted = 0
    for cid in contract_ids:
        # register_contract is PaperMarketClient-only; skip for real exchanges
        if not hasattr(client, "register_contract"):
            continue
        scanned = get_scanned_market(cid)
        if scanned is not None:
            bid, ask = scanned.get("yes_bid"), scanned.get("yes_ask")
            if isinstance(bid, int) and isinstance(ask, int) and two_sided_quote_ok(bid, ask):
                client.register_contract(
                    cid, mid_price_cents=max(1, min(99, round((bid + ask) / 2)))
                )
                client.update_quote(cid, bid, ask, source="kalshi_live")
                real_quoted += 1
                continue
        # Equities: fixed 50¢ mid (not prediction markets).
        if "equities" in trader_domain:
            client.register_contract(cid, mid_price_cents=50)
            continue
        init_price = get_economics_init_price(cid)
        if init_price == 50:
            init_price = model_init_price(registry, cid)
        client.register_contract(cid, mid_price_cents=init_price, quote_source="model_seed")
    return real_quoted


def _auto_generate_contracts(
    domain_names: list[str],
    config: SibylConfig,
    client: MarketClient,
    crypto_price_service: Any,
    contract_ids: list[str],
    paper: bool,
) -> tuple[list[str], Any]:
    """Auto-generate paper contracts for each domain and sync prices.

    Returns (updated_contract_ids, contract_refresher).
    """
    import asyncio

    tc = config.trader
    contract_refresher = None
    # Per-domain refreshers collected here and composed into the single
    # LiveTrader._contract_refresher slot at the end (audit 2026-06-09 F#15).
    refreshers: list[Callable[[], list[str]]] = []

    # Auto-generate crypto contracts if enabled.
    # Bracket remediation: live-scan REAL Kalshi scalar-bracket markets (and
    # register their floor/cap geometry in the scanned-market cache so the
    # production model's predict path is bracket-aware via parse_from_market).
    # Falls back to the synthetic single-threshold generator offline/on scan
    # failure so CI + cold-start still produce contracts.
    if paper and "crypto" in domain_names and crypto_price_service is not None:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            from sibyl.domains.crypto.bracket_scan import scan_and_register_sync
            from sibyl.domains.crypto.contract_generator import generate_paper_contracts

            def _crypto_contracts(spots: dict[str, float]) -> list[str]:
                if not spots:
                    return []
                ids = scan_and_register_sync(tuple(spots.keys()), spots)
                if ids:
                    return ids
                logger.warning("crypto live bracket scan empty/failed; using synthetic tickers")
                return list(generate_paper_contracts(spots))

            spot_prices = {}
            for asset in ("BTC", "ETH"):
                prices = crypto_price_service.get_prices(asset, lookback_bars=1)
                if not prices.empty:
                    spot_prices[asset] = float(prices["close"].iloc[-1])
            if spot_prices:
                contract_ids = _crypto_contracts(spot_prices)
                logger.info(
                    "Auto-generated %d crypto paper contracts (live-scan, bracket-aware): %s",
                    len(contract_ids),
                    {k: f"${v:,.0f}" for k, v in spot_prices.items()},
                )
            else:
                logger.critical(
                    "No spot prices available for crypto paper contracts. "
                    "Trader will start with 0 contracts and attempt "
                    "recovery via contract refresh loop. "
                    "Run 'sibyl fetch-data' first or check network connectivity.",
                )

            # Always create refresher so the contract refresh loop can
            # recover from a failed bootstrap (empty price cache at startup);
            # it re-scans (and re-registers the cache) each refresh.
            def _make_refresher(svc):
                def _refresh():
                    spots = {}
                    for a in ("BTC", "ETH"):
                        p = svc.get_prices(a, lookback_bars=1)
                        if not p.empty:
                            spots[a] = float(p["close"].iloc[-1])
                    return _crypto_contracts(spots)

                return _refresh

            refreshers.append(_make_refresher(crypto_price_service))

    # Economics contracts: discovered from the venue's open markets and filtered to
    # the series and strikes the book prices (domains/economics/contract_generator).
    # Gated on tc.auto_generate_contracts like every other domain — pre-fix this
    # branch appended strike-less event-level ids the settler can never resolve.
    if paper and "economics" in domain_names:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            econ_refresher = _make_economics_refresher(_economics_strikes_per_event(config))
            econ_contracts = econ_refresher()
            if econ_contracts:
                # The curated config list may already carry some of them.
                contract_ids = list(dict.fromkeys(contract_ids + econ_contracts))
                logger.info(
                    "Discovered %d economics paper contracts on Kalshi",
                    len(econ_contracts),
                )
            # Wired even on an empty startup scan, so the refresh loop recovers and
            # the universe follows the release calendar instead of freezing.
            refreshers.append(econ_refresher)

    # Weather contracts: use real Kalshi contracts only (no synthetic)
    # Synthetic ForecastEx contracts disabled — they don't exist on Kalshi
    # and fill at fake 50c prices. Real contracts discovered below via
    # _scan_client Kalshi API.

    # Auto-generate NHL/MLB/NFL contracts via Kalshi scanner.
    # Paper mode uses PaperMarketClient which lacks get_events/get_markets,
    # so we create a separate KalshiClient (demo mode) for scanning.
    _scan_client = None
    if paper and ({"nhl", "mlb", "nfl", "weather"} & set(domain_names)):
        try:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient

            _scan_client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
        except Exception:
            logger.warning("Could not create Kalshi scan client for NHL/MLB/NFL", exc_info=True)

    if paper and "nhl" in domain_names and _scan_client is not None:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            from sibyl.domains.nhl.contract_generator import (
                generate_nhl_contracts_sync,
            )

            # Include Stanley Cup / conference / division futures alongside
            # game-level moneylines. NHLPredictionModel routes these to
            # NHLFuturesModel (Elo + 16-team MC) rather than the prior 0.5
            # uniform fallback. During playoffs the futures markets are the
            # most liquid + edge-rich NHL contracts on Kalshi.
            nhl_contracts = generate_nhl_contracts_sync(_scan_client, include_futures=True)
            if nhl_contracts:
                contract_ids = contract_ids + nhl_contracts
                logger.info(
                    "Auto-generated %d NHL paper contracts via scanner",
                    len(nhl_contracts),
                )
            # Always wire the refresher (even on an empty initial scan) so
            # the refresh loop can recover from a failed bootstrap and the
            # universe tracks new game days instead of freezing at startup.
            refreshers.append(_make_sports_refresher("nhl"))

    if paper and "mlb" in domain_names and _scan_client is not None:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            from sibyl.domains.mlb.contract_generator import (
                generate_mlb_contracts_sync,
            )

            mlb_contracts = generate_mlb_contracts_sync(_scan_client)
            if mlb_contracts:
                contract_ids = contract_ids + mlb_contracts
                logger.info(
                    "Auto-generated %d MLB paper contracts via scanner",
                    len(mlb_contracts),
                )
            refreshers.append(_make_sports_refresher("mlb"))

    if paper and "nfl" in domain_names and _scan_client is not None:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            from sibyl.domains.nfl.contract_generator import (
                generate_nfl_contracts_sync,
            )

            nfl_contracts = generate_nfl_contracts_sync(_scan_client)
            if nfl_contracts:
                contract_ids = contract_ids + nfl_contracts
                logger.info(
                    "Auto-generated %d NFL paper contracts via scanner",
                    len(nfl_contracts),
                )
            refreshers.append(_make_sports_refresher("nfl"))

    if paper and "weather" in domain_names and _scan_client is not None:
        auto_gen = tc.auto_generate_contracts
        if auto_gen or not contract_ids:
            # Discovery + refresh share one code path: _make_weather_refresher
            # creates a fresh scan client inside a fresh event loop per call
            # (httpx async client is bound to its event loop) and writes the
            # freshness sidecar — the dashboard's "Weather scanner" row probes
            # data/weather/.last_check; a 0-contract scan still means "the
            # scanner ran".
            weather_refresher = _make_weather_refresher()
            weather_contracts = weather_refresher()
            if weather_contracts:
                contract_ids = contract_ids + weather_contracts
                logger.info(
                    "Auto-generated %d weather paper contracts via Kalshi",
                    len(weather_contracts),
                )
            # Wire the refresher so contract_refresh_interval_seconds actually
            # drives an hourly re-discovery instead of freezing the universe
            # at the startup snapshot (audit 2026-06-09 F#15).
            refreshers.append(weather_refresher)

    # Sync paper client with real Kalshi prices for NHL/MLB/Weather
    # Defense-in-depth: dedup unambiguously-formatted binary-game contracts
    # (e.g. KXNHLGAME-DATE-MATCHUP-{TEAM}) regardless of source — scanner
    # output, manual TOML config, or CLI args. The primary scanner-level
    # dedup happens in each domain's contract_generator, but this catches
    # bypass paths that don't go through it. MLB/NFL contract IDs lack a
    # date field, so they pass through unchanged here and rely on the
    # contract_generator layer.
    if contract_ids:
        from sibyl.exchanges.kalshi.dedup import dedupe_contract_ids_by_event

        _pre_dedup = len(contract_ids)
        contract_ids = dedupe_contract_ids_by_event(contract_ids)
        if len(contract_ids) < _pre_dedup:
            logger.info(
                "Correlated-bet safety pass dropped %d contracts (%d -> %d)",
                _pre_dedup - len(contract_ids),
                _pre_dedup,
                len(contract_ids),
            )

    # so fills happen at realistic market levels
    if paper and _scan_client is not None and hasattr(client, "set_price"):

        async def _sync_prices() -> int:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient

            _sc = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
            synced = 0
            for cid in contract_ids:
                try:
                    _ob = await _sc.get_orderbook(cid)
                    if _ob.best_bid_cents and _ob.best_ask_cents:
                        _mid = (_ob.best_bid_cents + _ob.best_ask_cents) // 2
                        client.register_contract(cid, mid_price_cents=_mid)  # type: ignore[attr-defined]
                        synced += 1
                    else:
                        _md = await _sc.get_market_data(cid)
                        if _md.last_price_cents > 0:
                            client.register_contract(cid, mid_price_cents=_md.last_price_cents)  # type: ignore[attr-defined]
                            synced += 1
                except Exception:
                    pass
            try:
                await _sc.close()
            except Exception:
                pass
            return synced

        try:
            _loop = asyncio.new_event_loop()
            _synced = _loop.run_until_complete(_sync_prices())
            _loop.close()
        except Exception:
            logger.warning("Paper price sync failed", exc_info=True)
            _synced = 0
        if _synced:
            logger.info(
                "Synced %d/%d paper contracts with real Kalshi prices",
                _synced,
                len(contract_ids),
            )

    if refreshers:
        contract_refresher = _compose_contract_refreshers(refreshers)

    return contract_ids, contract_refresher


@dataclass(frozen=True)
class LedgerBaselinePlan:
    """What the boot-time desync guard is permitted to do to the risk baselines.

    Produced by :func:`_ledger_baseline_rebase_plan`, applied by
    :func:`_restore_checkpoint`. Separating the decision from the mutation is
    what makes the fail-closed rules testable without booting a trader —
    ``apply=False`` means *detected, refused, alarm only*.

    ``max_drawdown_pct`` is a FRACTION (0.10 = 10%), like every risk ``*_pct``.
    """

    ledger_equity_cents: int
    snapshot_equity_cents: int
    peak_equity_cents: int
    max_drawdown_pct: float
    apply: bool
    reason: str


def _ledger_baseline_rebase_plan(
    *,
    paper: bool,
    ledger_equity_cents: int,
    kill_switch_snapshot: dict | None,
    drawdown_snapshot: dict | None,
    tolerance_cents: int | None = None,
) -> LedgerBaselinePlan | None:
    """Decide what a checkpoint *baseline desync* is allowed to change.

    **Why the guard exists.** Trip #324 (2026-06-04, ``5c295facc``): a
    paper-ledger fold left the kill-switch / drawdown snapshot embedded in
    ``auxiliary_state`` on a *different equity scale* than the reconciled
    tracker ``from_checkpoint`` produced. The snapshot's ``day_start``
    described ~$15.7k while the ledger said ~$10k, so the first
    ``update_equity()`` computed ``(1574265-1000000)/1574265 = 0.36478`` and
    tripped ``daily_loss`` on a bookkeeping artifact. The original guard
    rebased BOTH gates down to the ledger — kill-switch peak, drawdown peak
    and ``max_drawdown_pct`` alike.

    **Why it is now one-directional (#2250).** The fold defect that produced
    #324 was fixed at source one day later by ``_shadow_reseed_on_boot``
    (2026-06-05, ``efbd2256f``, verify-before-write + recurrence breaker).
    What the guard kept firing on afterwards was not a scale artifact at all.
    All three firings surviving in the gmk journal (2026-09-10/13/14, all
    ``sibyl-paper-mlb``) have a snapshot equity EXACTLY equal to a preceding
    kill-switch trip equity — $36.04, $30.85, $15.78 — because
    :meth:`KillSwitch.update_equity` early-returns while ``_triggered`` and so
    stops writing ``_current_equity_cents``. The trip freezes the equity; the
    frozen equity reads as a desync; the desync rebased the gates down and
    (2026-09-10T19:48:09-04:00, ``was_triggered=True``) cleared the halt. A
    real loss was laundered into a fresh 10% drawdown budget, daily, for the
    whole of that book's $1,000 → $0.05 slide.

    So the rebase is allowed in exactly one direction — the one that can only
    TIGHTEN a gate:

    * ``ledger > snapshot``: re-anchoring raises the day-start anchor and can
      only raise the peak. Applied.
    * ``ledger < snapshot``: indistinguishable from a real loss, and adopting
      it hands the book a smaller baseline. **Refused**, loudly; the gates
      keep their restored baselines and trip if the loss is real.
    * kill switch restored as ``triggered``: **refused** in either direction.
      A latched halt is an operator decision and is also the very thing that
      manufactures the stale equity.

    Even when applied, the two history fields are monotone:
    ``peak_equity_cents`` is the max of both restored peaks and the ledger
    equity, and ``max_drawdown_pct`` is the max of the restored value and the
    drawdown the rebased equity implies. Returns ``None`` when there is no
    desync to act on at all.

    Paper-mode ONLY: a live trader's restored baselines must survive so a
    genuine overnight loss still trips through ``update_equity``.
    """
    if not paper:
        return None
    ks = kill_switch_snapshot or {}
    dd = drawdown_snapshot or {}
    snap_equity = int(ks.get("current_equity_cents", 0) or dd.get("current_equity_cents", 0))
    if ledger_equity_cents <= 0 or snap_equity <= 0:
        return None
    tol = tolerance_cents if tolerance_cents is not None else max(ledger_equity_cents // 100, 1)
    if abs(snap_equity - ledger_equity_cents) <= tol:
        return None

    # The high-water mark is the max of everything we know about, INCLUDING the
    # ledger equity itself — never the ledger equity alone.
    peak = max(
        int(ks.get("peak_equity_cents", 0) or 0),
        int(dd.get("peak_equity_cents", 0) or 0),
        ledger_equity_cents,
    )
    implied_dd = (peak - ledger_equity_cents) / peak if peak > 0 else 0.0
    max_dd = max(float(dd.get("max_drawdown_pct", 0.0) or 0.0), implied_dd)

    if bool(ks.get("triggered")):
        reason = "latched_halt"
        apply = False
    elif ledger_equity_cents < snap_equity:
        reason = "would_loosen"
        apply = False
    else:
        reason = "tightening_rebase"
        apply = True

    return LedgerBaselinePlan(
        ledger_equity_cents=ledger_equity_cents,
        snapshot_equity_cents=snap_equity,
        peak_equity_cents=peak,
        max_drawdown_pct=max_dd,
        apply=apply,
        reason=reason,
    )


def _ledger_book_id(
    trader_config: LiveTraderConfig, pnl_tracker: PnLTracker | None = None
) -> str | None:
    """The book id the ADR-013 ledger soak folds this trader's checkpoint under.

    The soak keys paper books by checkpoint-filename stem
    (``paper_<book>_state.json`` → ``<book>``, mirroring
    ``scripts/paper_ledger_soak._domain_from_state_filename``), and the
    fill/settlement producers tag events with the contract-resolved domain —
    which EQUALS that stem for single-domain books (crypto/nhl/…) and is the
    cohort label (``equities_250d``) for the horizon books. So any boot-time
    ledger logic MUST key off this, NOT ``trader_config.domain`` — that field is
    structurally unpopulated (``--domain`` sets the prediction domain, not the
    config attribute), so it resolves to ``"unknown"`` and folds the wrong
    bucket (the bug behind ``reconcile_on_boot`` reconciling ``unknown`` instead
    of ``crypto``).

    Returns the stem for ``paper_<book>_state.json``. For other checkpoint names
    (e.g. ``live_state.json``, whose stem ``live`` is not the book id) it
    resolves from a restored open position's ticker when a tracker is supplied —
    the same static resolver the producers fall back to — so a live book folds
    its real domain. Returns ``None`` when neither path yields an id.
    """
    # Shared with live_trader / the soak via paper_ledger, so producer and consumer
    # cannot drift. The old local copy had an `if book:` guard, which did NOT help:
    # the bad value is the truthy string "state.json".
    from sibyl.learning.paper_ledger import domain_from_checkpoint_path

    book = domain_from_checkpoint_path(getattr(trader_config, "checkpoint_path", "") or "")
    if book:
        return book
    if pnl_tracker is not None:
        try:
            from sibyl.learning.ticker_domain_resolver import resolve_domain_from_ticker

            for cid in pnl_tracker._positions:  # noqa: SLF001 — same-package internals
                resolved = resolve_domain_from_ticker(cid)
                if resolved:
                    return resolved
        except Exception:
            logger.debug("ledger book-id position resolution failed", exc_info=True)
    return None


#: How far back the recurrence breaker looks. A book that drifted, was healed, and
#: drifts again inside this window has a LIVE emitter defect — healing it a second
#: time only deletes the next batch of evidence.
#:
#: MEASURED, not guessed (this was judgement until a review asked). The five
#: observed automatic reseeds on gmk, 2026-07-06..08-05:
#:
#:     Aug 01 03:37  mlb               (only occurrence)
#:     Aug 01 07:38  weather_ensemble  ─┐ 23.2h
#:     Aug 01 07:41  futures           (only occurrence)
#:     Aug 02 06:47  weather_ensemble  ─┘ ─┐ 62.8h
#:     Aug 04 21:34  weather_ensemble       ─┘
#:
#: The only book that recurred did so at 23.2h and 62.8h. 168h covers the observed
#: maximum with 2.7x headroom, which is the margin that matters: a window SHORTER
#: than a real recurrence interval silently disarms the breaker (the drift returns
#: after the window and heals again, deleting evidence), while one too long only
#: delays a legitimate post-fix heal — and the operator tool bypasses the breaker
#: entirely, so that delay is never a lockout. The asymmetry is why this errs long.
#:
#: Re-measure if the observed cadence changes:
#:     SELECT domain, reseed_at,
#:            reseed_at - lag(reseed_at) OVER (PARTITION BY domain ORDER BY reseed_at)
#:     FROM paper_ledger_reseed_quarantine WHERE reseed_reason = 'boot_drift';
_RESEED_RECURRENCE_WINDOW_ENV = "SIBYL_RESEED_RECURRENCE_WINDOW_H"
_RESEED_RECURRENCE_WINDOW_DEFAULT_H = 168.0  # 7d; observed max recurrence 62.8h


def _reseed_recurrence_window_h() -> float:
    """The window, overridable per-deploy without a code change.

    An operator who has just fixed an emitter and wants the book re-baselined
    immediately can drop this to 0 rather than wait out the window — the same
    escape the operator reseed tool provides, reachable from the unit's
    EnvironmentFile. Fail-soft to the measured default on anything unparseable,
    because a malformed env var must not disarm the breaker.
    """
    import os

    raw = os.environ.get(_RESEED_RECURRENCE_WINDOW_ENV)
    if not raw:
        return _RESEED_RECURRENCE_WINDOW_DEFAULT_H
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number — using the default %.0fh",
            _RESEED_RECURRENCE_WINDOW_ENV,
            raw,
            _RESEED_RECURRENCE_WINDOW_DEFAULT_H,
        )
        return _RESEED_RECURRENCE_WINDOW_DEFAULT_H
    if value < 0:
        logger.warning(
            "%s=%r is negative — using the default %.0fh",
            _RESEED_RECURRENCE_WINDOW_ENV,
            raw,
            _RESEED_RECURRENCE_WINDOW_DEFAULT_H,
        )
        return _RESEED_RECURRENCE_WINDOW_DEFAULT_H
    if value == 0:
        # ZERO IS A FULL DISABLE, and it must not be a quiet one. A 0h window makes
        # `reseed_count_for_book` count nothing, so `prior_reseeds >= 1` is never
        # true and every repeat heal proceeds — the exact behaviour this breaker
        # exists to stop, reachable by setting one env var. It stays permitted
        # (an operator who has just fixed an emitter legitimately wants the next
        # heal to run) but it announces itself at ERROR every boot, so a value left
        # in an EnvironmentFile by accident cannot masquerade as a working guard.
        logger.error(
            "%s=0 — the reseed recurrence breaker is DISABLED for this process. "
            "Repeat drift will be re-baselined and its evidence deleted. Unset the "
            "variable to restore the %.0fh default.",
            _RESEED_RECURRENCE_WINDOW_ENV,
            _RESEED_RECURRENCE_WINDOW_DEFAULT_H,
        )
    return value


def _notify_reseed_refused(
    book: str, cash_delta: int, real_delta: int, prior_reseeds: int, window_h: float
) -> bool:
    """Raise the refusal as an INCIDENT, not just a log line.

    The whole failure this closes is that the existing WARNING told an operator
    exactly what to do ("investigate the live emitter coverage if it recurs every
    boot") and nothing consumed it, through five occurrences.

    THIS OPENS ITS OWN INCIDENT — it does NOT escalate the soak's, and an earlier
    version of this docstring claimed it did. Checked rather than assumed: the
    signature is `event_type|canonical(domain)|canonical(entity)|template(reason)`,
    and `scripts/paper_ledger_soak.py` emits `ledger_drift` with
    `{"drifted": [...], "canonical": ...}` — no `domain` key and no entity key, so
    its signature carries empty scopes. This one passes the book in both, so all
    three components differ and the two fork.

    Forking is the right outcome, which is why the fix was to the comment and not
    to the code. "Some books drifted" and "book X was REFUSED re-baselining, its
    evidence is intact, go look" are different conditions with different responses,
    and only the second is scoped to a book an operator can act on.

    THE LIFECYCLE, stated because it is the part that decides whether a human ever
    sees this. A NEW incident always projects, so the FIRST refusal for a book
    reaches GitHub and Slack. Subsequent refusals are plain recurrences at unchanged
    severity, which since P1c.1 project NOTHING — they bump `occurrence_count` and
    surface in the 9am digest. That is deliberate and correct: this book refuses on
    EVERY boot until its emitter is fixed, so projecting each time would rebuild the
    exact alert flood the incident pipeline exists to prevent. If the incident is
    later closed (3-day TTL, or an operator closing the issue) the next refusal
    inserts a fresh row and projects again, so the signal cannot be permanently lost.

    `critical` rather than `warning` for two concrete reasons, not emphasis: it
    bypasses the 5-minute webhook dedup keyed on (event_type, severity, message
    hash), and it ranks the incident above the soak's routine warning in the digest's
    top-5-by-occurrence ordering.

    Best-effort, like every other producer in this repo: a failed alert must not
    break a book's boot, and the refusal itself is already durable in the log and
    in the un-deleted rows.
    """
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        return bool(
            WebhookNotifier.from_env().notify_sync(
                "ledger_drift",
                f"paper-ledger REFUSED to re-baseline book={book}: drifted again "
                f"(cash {cash_delta}c, realized {real_delta}c) after {prior_reseeds} "
                f"prior re-seed(s) in {window_h:.0f}h. The log is "
                f"left drifted and INTACT so the evidence survives — the live emitter "
                f"for this book is dropping events and needs investigation.",
                {"domain": book, "entity": book, "prior_reseeds": prior_reseeds},
                severity="critical",
            )
        )
    except Exception:  # noqa: BLE001 — alerting is best-effort; the refusal is not
        logger.warning("reseed-refusal alert dispatch failed", exc_info=True)
        return False


def _shadow_reseed_on_boot(
    trader_config: LiveTraderConfig,
    pnl_tracker: PnLTracker,
    *,
    tolerance_cents: int = 5,
    db: object | None = None,
) -> None:
    """ADR-013 boot-time shadow self-heal (re-drift backstop).

    ``PnLTracker.from_checkpoint`` repopulates open positions by assigning
    ``_positions[cid]`` directly — it never calls ``record_fill``, so the fill
    producer (``LiveTrader._shadow_ledger_fill``) does NOT fire for restored
    lots. A restored position can therefore have no opening ``fill`` in the
    shadow event log; when it later settles, the fold's settlement branch is a
    no-op (no open lot to close) and BOTH cash and realized diverge — the
    'open-in-log / closed-in-checkpoint' drift the 2026-06-05 forensic found.
    The same window opens after any transient ``append_event`` failure (PG
    briefly unavailable ⇒ a fill is dropped fail-soft).

    On boot, if the shadow log no longer folds back to this checkpoint,
    re-baseline it from the checkpoint (the canonical truth) so drift cannot
    accumulate across restarts. Verify-before-write: the re-seed must fold back
    to the checkpoint within ``tolerance_cents`` or the log is left untouched.
    Shadow-only, fail-soft, idempotent — a clean restart whose fold already
    matches is a no-op. The book id is the checkpoint-filename stem (exactly the
    soak's key, ``paper_<book>_state.json`` → ``<book>``); other checkpoint names
    (e.g. ``live_state.json``) are skipped. Reuses the same atomic
    ``reseed_events`` + verify the operator reseed tool uses.
    """
    try:
        from datetime import UTC, datetime

        from sibyl.learning.paper_ledger import (
            InFlightAction,
            fold_to_tracker,
            load_events,
            reseed_count_for_book,
            reseed_events,
            seed_events_from_tracker,
        )

        # Paper-book self-heal keys off the checkpoint stem (the soak's key);
        # non-paper checkpoints (e.g. live_state.json) are out of scope here.
        book = _ledger_book_id(trader_config)
        if book is None:
            return
        account = "live" if getattr(trader_config, "mode", "") == "live" else "paper"
        initial = pnl_tracker._initial_equity_cents  # noqa: SLF001 — same-package internals
        existing = load_events(book, account=account, db=db)
        folded = fold_to_tracker(existing, initial)
        cash_delta = folded._cash_cents - pnl_tracker._cash_cents  # noqa: SLF001
        real_delta = folded.realized_pnl_cents - pnl_tracker.realized_pnl_cents
        if abs(cash_delta) <= tolerance_cents and abs(real_delta) <= tolerance_cents:
            return  # the log already reproduces the checkpoint — nothing to heal

        # RECURRENCE BREAKER. A FIRST heal has a known-benign explanation: the
        # `from_checkpoint` restore gap this function's docstring describes. A
        # SECOND one does not — it means whatever produced the drift is still
        # producing it, and healing again only deletes the next batch of evidence.
        #
        # This is not hypothetical. The log line below already says "investigate
        # the live emitter coverage if it recurs every boot"; it recurred 5 times
        # in 30 days (weather_ensemble x3, futures, mlb), nothing consumed the
        # line, and on 2026-08-04 the third weather_ensemble heal deleted the 26
        # fills that were the sole evidence for the split-identity bug PR #1697
        # then fixed. The drift WAS that bug's symptom. A self-healer that erases
        # its own alarm is the mechanism by which, in this system's recurring
        # phrase, silence gets treated as health.
        #
        # Refusing leaves the book drifted-but-honest, which is strictly the more
        # informative state: the drift stays visible to the soak, and the rows
        # that explain it stay on disk.
        window_h = _reseed_recurrence_window_h()
        prior_reseeds = reseed_count_for_book(book, account=account, since_hours=window_h, db=db)
        if prior_reseeds >= 1:
            logger.error(
                "ADR-013 shadow log drifted AGAIN for book=%s (Δcash=%dc Δreal=%dc) — "
                "REFUSING to re-baseline: this book has already been re-seeded %d "
                "time(s) in the last %.0fh, so the emitter defect is live and healing "
                "would delete the evidence. Leaving the log drifted and intact. "
                "Investigate the live emitter coverage for this book.",
                book,
                cash_delta,
                real_delta,
                prior_reseeds,
                window_h,
            )
            _notify_reseed_refused(book, cash_delta, real_delta, prior_reseeds, window_h)
            return

        try:
            events = seed_events_from_tracker(
                book, pnl_tracker, datetime.now(UTC), account=account, log=existing
            )
        except InFlightAction as exc:
            # #2358 round 4: re-seeding from a checkpoint that has not booked an
            # operator action's rows would quarantine them and UNDO the action. ERROR,
            # not the fail-soft DEBUG below: this is a refusal the operator must see.
            logger.error(
                "ADR-013 shadow self-heal REFUSED for book=%s: %s. The log was left "
                "intact; resume or finish the restatement action, do not force a re-seed.",
                book,
                exc,
            )
            return
        check = fold_to_tracker(events, initial)
        if (
            abs(check._cash_cents - pnl_tracker._cash_cents) > tolerance_cents  # noqa: SLF001
            or abs(check.realized_pnl_cents - pnl_tracker.realized_pnl_cents) > tolerance_cents
        ):
            logger.warning(
                "ADR-013 shadow self-heal: a re-seed of %s does not fold back to its "
                "checkpoint (Δcash=%dc Δreal=%dc) — leaving the log untouched (the "
                "checkpoint may itself be inconsistent).",
                book,
                check._cash_cents - pnl_tracker._cash_cents,  # noqa: SLF001
                check.realized_pnl_cents - pnl_tracker.realized_pnl_cents,
            )
            return
        n = reseed_events(book, events, account=account, reason="boot_drift", db=db)
        logger.warning(
            "ADR-013 shadow log drifted from the checkpoint at boot (book=%s, "
            "Δcash=%dc Δreal=%dc) — re-baselined the shadow log to %d seed events. "
            "This heals the from_checkpoint restore gap; investigate the live emitter "
            "coverage if it recurs every boot.",
            book,
            cash_delta,
            real_delta,
            n,
        )
    except Exception:  # pragma: no cover — the boot path must never break on the shadow leg
        logger.debug("ADR-013 shadow self-heal on boot failed (fail-soft)", exc_info=True)


class InFlightActionRefusesBoot(RuntimeError):
    """A paper book whose ledger holds an operator action's unbooked rows must not run."""


def _refuse_boot_while_an_action_is_in_flight(
    trader_config: LiveTraderConfig,
    pnl_tracker: PnLTracker,
    *,
    ledger_domain: str | None = None,
    lost_checkpoint: bool = False,
    db: object | None = None,
) -> None:
    """NO paper book runs while an operator action is in flight (#2358 rounds 4-5).

    An action (the venue restatement) writes the ledger and the checkpoint in turn, and a
    book started between its writes trades on a half-done checkpoint; the re-plan's
    deposit then absorbs whatever it did. The runbook's "keep the unit stopped" cannot
    stop a reboot or an accidental start. This check can: the boot raises, systemd
    retries, and the journal says why. The call sites run it for paper books only.

    Two sides, because either store can be the one ahead:

    * the CHECKPOINT (``paper_ledger.checkpoint_in_flight``, no database read):
      restatements booked and no bankroll re-seed yet. That is S2 (after the first
      checkpoint write), S3 (paper-weather after its re-baseline) and S4;
    * the LEDGER (a targeted read, ``paper_ledger.checkpoint_keyed_keys``): keyed rows
      the checkpoint has not booked. That is S1 (the ledger restated, the checkpoint
      not yet), S4, and a checkpoint lost or reset after the action.

    An unreadable ledger fails OPEN, with an ERROR. That is NOT because no action can be
    in flight while PG is down: it can. It is because an in-flight action cannot be
    DETECTED from the ledger then, and failing closed would hold every paper book down
    through any PG outage at boot (the units allow 5 starts per 600 s, so a slow PG
    after a reboot would leave the fleet ``failed``). The checkpoint side catches S2-S4
    without PG; the remaining window is S1 and a lost checkpoint, and needs a kill in
    the step-1 to first-checkpoint-write window, a start, and PG unreachable at once.
    Only driver errors fail open; anything else is a bug and raises.

    The book's ledger domain is resolved as its producers tag it: an explicit
    ``ledger_domain``, else the checkpoint-filename stem, else an open position's
    domain, else ``ledger_domain`` (the domain the factory boots the book for).
    paper-weather needs the last two: its checkpoint name yields no stem, which is also
    why the boot healer skips it, so a stem-only check would never see its rows.
    """
    import psycopg2

    from sibyl.learning.paper_ledger import checkpoint_in_flight, checkpoint_keyed_keys

    book = (
        getattr(trader_config, "ledger_domain", "")
        or _ledger_book_id(trader_config, pnl_tracker)
        or ledger_domain
    )
    remedy = (
        "Resume or finish the restatement action "
        "(scripts/restate_paper_books_from_venue.py); do not force-start. If the "
        "checkpoint was lost or reset AFTER the action completed, restore the NEWEST "
        "checkpoint taken after the action completed; never a pre-action backup once the "
        "book has traded (e.g. data/paper_state_weather_v2.json.bak-wx-cleanup-20260701): "
        "every check would read green while the restatement is booked as a bankroll "
        "withdrawal. If no such checkpoint exists, stop and run the script's --verify "
        "before anything else. Never delete the ledger's _BANKROLL_ rows."
    )
    restated = checkpoint_in_flight(pnl_tracker)
    if restated:
        msg = (
            f"REFUSING TO BOOT paper book {book or trader_config.checkpoint_path!r}: an "
            f"operator action is in flight. The checkpoint has booked {len(restated)} "
            "restatement(s) and no bankroll re-seed yet. " + remedy
        )
        logger.critical(msg)
        raise InFlightActionRefusesBoot(msg)
    if not book:
        logger.debug(
            "In-flight action check: no ledger book resolves for %s; not checked",
            trader_config.checkpoint_path,
        )
        return
    account = "live" if getattr(trader_config, "mode", "") == "live" else "paper"
    try:
        held = checkpoint_keyed_keys(book, account=account, db=db)
    except psycopg2.Error:
        logger.error(
            "In-flight action check: could not read the ledger for book=%s; booting "
            "without the ledger-side check (fail-open). The checkpoint side found nothing "
            "in flight; an action stopped between its ledger write and its first "
            "checkpoint write (S1) cannot be seen until the ledger is readable.",
            book,
            exc_info=True,
        )
        return
    keys = sorted(held - set(pnl_tracker.applied_adjustment_keys))
    if keys:
        lost = " (its checkpoint is missing)" if lost_checkpoint else ""
        msg = (
            f"REFUSING TO BOOT paper book {book!r}{lost}: an operator action is in flight "
            f"or its checkpoint was lost. The ledger holds {len(keys)} checkpoint-keyed "
            f"row(s) the checkpoint has not booked: {', '.join(keys)}. " + remedy
        )
        logger.critical(msg)
        raise InFlightActionRefusesBoot(msg)


def _restore_checkpoint(
    trader_config: LiveTraderConfig,
    pnl_tracker: PnLTracker,
    drawdown_monitor: DrawdownMonitor,
    risk_mgr: RiskManager,
    executor: TradeExecutor,
    client: MarketClient,
    paper: bool,
    *,
    ledger_domain: str | None = None,
) -> tuple[PnLTracker, dict[str, dict]]:
    """Load PnL checkpoint and signal registry, restoring full state.

    ``ledger_domain`` is the domain the book is booted for; the in-flight-action boot
    check falls back to it when the checkpoint name yields no ledger book (#2358 r4).

    Returns (pnl_tracker, signal_registry). The pnl_tracker may be replaced
    with one loaded from checkpoint.
    """
    signal_registry: dict[str, dict] = {}
    if not trader_config.checkpoint_path:
        return pnl_tracker, signal_registry

    try:
        pnl_tracker = PnLTracker.from_checkpoint(trader_config.checkpoint_path)
        logger.info("Loaded PnL checkpoint from %s", trader_config.checkpoint_path)
        # Before anything reads or heals the ledger against this checkpoint (#2358 r4).
        if paper:
            _refuse_boot_while_an_action_is_in_flight(
                trader_config, pnl_tracker, ledger_domain=ledger_domain
            )

        # ADR-013 phase 5 cutover (FLAG-GATED, default OFF): when
        # SIBYL_PAPER_LEDGER_CANONICAL=1, the append-only event log is
        # authoritative — fold it and let it win over the checkpoint on any
        # disagreement (logged CRITICAL). Default (flag unset) is a no-op:
        # the checkpoint tracker is returned unchanged, exactly as before.
        # Gated on the operator having run a clean shadow soak first.
        import os

        if os.environ.get("SIBYL_PAPER_LEDGER_CANONICAL") == "1":
            from sibyl.learning.paper_ledger import reconcile_on_boot

            # Fold the SAME bucket the producers tag + the soak folds — the
            # checkpoint-stem book id (paper_crypto_state.json → "crypto"), not
            # trader_config.domain. That attribute is structurally unpopulated
            # (--domain sets the prediction domain, not the config field) → it
            # resolved to "unknown", so reconcile_on_boot folded the empty/stale
            # "unknown" bucket instead of the trader's real events and never
            # actually reconciled. Falls back to a restored position's resolved
            # domain (live books, whose stem isn't the book id), then the config.
            _domain = (
                _ledger_book_id(trader_config, pnl_tracker)
                or getattr(trader_config, "domain", "")
                or "unknown"
            )
            # Fold the account this trader actually produces into (A1): a live
            # trader must reconcile against live events, not the paper book.
            _account = "live" if getattr(trader_config, "mode", "") == "live" else "paper"
            pnl_tracker = reconcile_on_boot(_domain, pnl_tracker, account=_account)
        elif os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") == "1":
            # Shadow phase (default): re-baseline the append-only log to this
            # checkpoint when it has drifted (from_checkpoint restores open lots
            # without emitting fills, so the log can lose their opening rows).
            # This is the INVERSE of the CANONICAL cutover above (which makes the
            # log authoritative), so the two are mutually exclusive. Fail-soft,
            # verify-gated, no-op when the fold already matches.
            _shadow_reseed_on_boot(trader_config, pnl_tracker)

        # Restore KillSwitch state from checkpoint (prevents the killer
        # bug where peak equity resets to bankroll on crash-restart,
        # effectively doubling permissible daily loss)
        aux = pnl_tracker.auxiliary_state
        if aux.get("kill_switch"):
            risk_mgr.kill_switch.restore_state(aux["kill_switch"])
            logger.info(
                "Restored kill switch state: triggered=%s, peak=$%.2f",
                aux["kill_switch"].get("triggered", False),
                aux["kill_switch"].get("peak_equity_cents", 0) / 100,
            )

        # Restore DrawdownMonitor state (peak equity, max drawdown)
        if aux.get("drawdown"):
            drawdown_monitor.restore_state(aux["drawdown"])
            logger.info(
                "Restored drawdown monitor: peak=$%.2f, max_dd=%.1f%%",
                aux["drawdown"].get("peak_equity_cents", 0) / 100,
                aux["drawdown"].get("max_drawdown_pct", 0) * 100,
            )

        # Guard: paper-only checkpoint baseline-desync (trip #324, 2026-06-04;
        # narrowed to fail-closed in #2250). A desync is DETECTED the same way
        # as before — the embedded kill-switch / drawdown snapshot's current
        # equity vs the reconciled tracker — but it may now only re-anchor the
        # baselines in the direction that TIGHTENS a gate, and it may never
        # lower a high-water mark, zero a recorded drawdown, or clear a latched
        # halt. See _ledger_baseline_rebase_plan for why: the guard's only
        # observed firings were on a real loss whose equity a latched trip had
        # frozen, and it laundered each one into a fresh drawdown budget.
        plan = _ledger_baseline_rebase_plan(
            paper=paper,
            ledger_equity_cents=int(pnl_tracker.total_equity_cents),
            kill_switch_snapshot=aux.get("kill_switch"),
            drawdown_snapshot=aux.get("drawdown"),
        )
        if plan is not None and not plan.apply:
            logger.critical(
                "Checkpoint baseline desync REFUSED (%s): snapshot equity $%.2f vs "
                "reconciled ledger equity $%.2f. Adopting the ledger here would move a "
                "risk baseline DOWN, and this guard cannot tell a bookkeeping artifact "
                "from a real loss. Baselines left as restored (peak=$%.2f, "
                "max_dd=%.2f%%) — the ladder will trip if the loss is real. "
                "Paper-mode only.",
                plan.reason,
                plan.snapshot_equity_cents / 100,
                plan.ledger_equity_cents / 100,
                plan.peak_equity_cents / 100,
                plan.max_drawdown_pct * 100,
            )
        elif plan is not None:
            logger.critical(
                "Checkpoint baseline desync: snapshot equity $%.2f != reconciled "
                "ledger equity $%.2f — re-anchoring kill-switch + drawdown baselines "
                "to the ledger (%s; peak held at $%.2f, max_dd held at %.2f%%). "
                "Paper-mode only.",
                plan.snapshot_equity_cents / 100,
                plan.ledger_equity_cents / 100,
                plan.reason,
                plan.peak_equity_cents / 100,
                plan.max_drawdown_pct * 100,
            )
            rebased = risk_mgr.kill_switch.rebase_baseline_scale(
                current_equity_cents=plan.ledger_equity_cents,
                peak_equity_cents=plan.peak_equity_cents,
            )
            if rebased:
                drawdown_monitor.rebase_baseline_scale(
                    current_equity_cents=plan.ledger_equity_cents,
                    peak_equity_cents=plan.peak_equity_cents,
                    max_drawdown_pct=plan.max_drawdown_pct,
                )
            else:
                logger.critical(
                    "Checkpoint baseline desync: the kill switch REFUSED the rebase the "
                    "plan approved (it latched between restore and rebase). Drawdown "
                    "monitor left on the restored scale so the two gates cannot diverge."
                )

        # "The ladder will trip if the loss is real" has to be true NOW, not one
        # poll cycle from now. `LiveTrader._poll_cycle` calls
        # `_process_cycle_signals` (and `_handle_market_data`) BEFORE its
        # mark-to-market `update_equity`, so cycle 1's signals are checked
        # against whatever the checkpoint restored. On a refusal that is, by
        # construction, an equity the book no longer has. Evaluate the gates
        # against the reconciled equity here, while the desync is in hand.
        #
        # Scoped to `plan is not None` deliberately: with no desync the snapshot
        # already agrees with the ledger to within a percent, so there is no
        # window worth closing and every other book's boot is unchanged.
        if plan is not None:
            # A latched switch early-returns from update_equity WITHOUT adopting
            # the ledger, so the monitor must not adopt it either — otherwise the
            # two gates end up on different scales, which is what the refusal
            # above exists to prevent.
            latched_before = risk_mgr.kill_switch.is_triggered
            boot_event = risk_mgr.kill_switch.update_equity(
                plan.ledger_equity_cents,
                positions_open=len(pnl_tracker.open_position_ids),
            )
            if not latched_before:
                drawdown_monitor.record_equity(plan.ledger_equity_cents)
            if boot_event is not None:
                logger.critical(
                    "Kill switch tripped on the reconciled boot equity: %s "
                    "(value=%s, threshold=%s, equity=$%.2f). The desync was %s.",
                    boot_event.reason,
                    format_trigger_metric(boot_event.reason, boot_event.trigger_value),
                    format_trigger_metric(boot_event.reason, boot_event.threshold),
                    plan.ledger_equity_cents / 100,
                    plan.reason,
                )

        # Ruin is measured against the bankroll, so it needs no desync to be in hand:
        # check it on the reconciled equity now, for the same reason as above (cycle 1
        # checks signals before its own mark-to-market update).
        ruin_event = risk_mgr.kill_switch.check_ruin(
            int(pnl_tracker.total_equity_cents),
            positions_open=len(pnl_tracker.open_position_ids),
        )
        if ruin_event is not None:
            logger.critical(
                "Kill switch tripped at boot on the reconciled equity: %r. Only an "
                "operator reset clears a ruin trip; the daily paper reset does not.",
                ruin_event,
            )

        # Restore tracked orders from checkpoint
        if aux.get("tracked_orders"):
            n = executor.restore_tracked_orders(aux["tracked_orders"])
            if n:
                logger.info("Restored %d tracked orders from checkpoint", n)

        # Merge checkpointed position IDs into the active contract list
        # so they continue to receive price updates and exit checks
        position_ids = pnl_tracker.open_position_ids
        current_set = set(trader_config.contract_ids)
        missing = position_ids - current_set
        if missing:
            trader_config.contract_ids = trader_config.contract_ids + sorted(missing)
            logger.info(
                "Added %d checkpoint position contracts to active list",
                len(missing),
            )
            # Register restored contracts with paper client
            if paper:
                from sibyl.markets.paper_client import PaperMarketClient

                if isinstance(client, PaperMarketClient):
                    for cid in missing:
                        # Never over a real-dollar mark. The boot FuturesPriceFeed update
                        # has priced the held front months; a 50¢ binary seed over them
                        # filled cycle 1's TSMOM BUYs at 50¢ (#2479 F0b). A binary
                        # contract is never real-dollar, so every Kalshi book is unchanged.
                        if not client.is_real_dollar(cid):
                            client.register_contract(cid, mid_price_cents=50)

        # Restore position state into paper client so strategy sees
        # existing holdings (prevents duplicate signals after restart).
        # Audit 2026-05-21 AU-FOLLOWUP-3: refactored from inline
        # private-member access to use the public
        # PaperMarketClient.sync_positions_from_local API + the
        # PnLTracker.open_positions property. Both return / accept the
        # canonical Position dataclass, eliminating the duplicated
        # avg_entry computation that lived here.
        if paper:
            from sibyl.markets.paper_client import PaperMarketClient

            if isinstance(client, PaperMarketClient):
                local_positions = pnl_tracker.open_positions
                client.sync_positions_from_local(local_positions)
                # Sync paper balance to PnL tracker's cash (the authoritative
                # source after checkpoint restore) UNCONDITIONALLY. Cash is
                # touched here, not in sync_positions_from_local, because that
                # method's contract is "positions only" \u2014 cash is a separate
                # concern the factory owns at startup.
                # MEDIUM-5 (audit 2026-05-30): this used to run only when
                # local_positions was non-empty, so a flat-book restart with
                # non-zero realized P&L left the paper client at the fresh
                # bankroll while the tracker carried realized \u2014 the two cash
                # figures diverged after every flat restart. Reseed always.
                client._balance_cents = pnl_tracker._cash_cents
                logger.info(
                    "Restored %d positions to paper client (balance: %d\u00a2)",
                    len(local_positions),
                    client._balance_cents,
                )
    except FileNotFoundError:
        logger.info("No checkpoint at %s, starting fresh", trader_config.checkpoint_path)
        # A LOST checkpoint is the same hazard: a fresh tracker books nothing, so a
        # ledger holding an action's rows refuses the boot instead of the book
        # trading fresh over them (#2358 round 4, F2's lost-checkpoint form).
        if paper:
            _refuse_boot_while_an_action_is_in_flight(
                trader_config, pnl_tracker, ledger_domain=ledger_domain, lost_checkpoint=True
            )

    # Load signal registry for settlement pairing: this book's OWN file only (#2365).
    # The retired shared <dir>/signal_registry.json is never read; an unreadable own
    # file is renamed aside, logged at ERROR and counted, and the book starts empty.
    from sibyl.execution.signal_registry_store import load_registry

    signal_registry = load_registry(trader_config.checkpoint_path)

    return pnl_tracker, signal_registry


def _wire_execution_alpha(trader: LiveTrader, config: SibylConfig) -> None:
    """Wire execution alpha modules into trader._execution_alpha.

    Handles: ExecutionMLSelector, ExecutionTimingAnalyzer,
    MakerTakerOptimizer, FillProbabilityModel, HawkesEstimator.
    """
    # Execution ML selector (opt-in \u2014 learned order type prediction)
    if config.execution_ml.enabled and config.execution_ml.model_path:
        try:
            from sibyl.execution.execution_ml import ExecutionMLSelector

            ml_path = Path(config.execution_ml.model_path)
            if ml_path.is_file():
                trader._execution_alpha.execution_ml = ExecutionMLSelector.load(str(ml_path))
                logger.info(
                    "Execution ML selector loaded (fitted=%s) from %s",
                    trader._execution_alpha.execution_ml.is_fitted,
                    ml_path,
                )
            else:
                logger.info(
                    "Execution ML model not found at %s \u2014 selector inactive",
                    ml_path,
                )
        except Exception:
            logger.warning("Failed to load execution ML selector", exc_info=True)

    # Execution timing analyzer (opt-in \u2014 defer to liquid windows)
    if config.execution_timing.enabled:
        try:
            from sibyl.execution.execution_timing import ExecutionTimingAnalyzer

            trader._execution_alpha.timing_analyzer = ExecutionTimingAnalyzer(
                max_deferral_hours=config.execution_timing.max_deferral_hours,
                liquidity_threshold=config.execution_timing.liquidity_threshold,
            )
            logger.info(
                "Execution timing analyzer enabled (max_deferral=%dh, liq_threshold=%.2f)",
                config.execution_timing.max_deferral_hours,
                config.execution_timing.liquidity_threshold,
            )
        except Exception:
            logger.warning("Failed to create execution timing analyzer", exc_info=True)

    # Maker/taker optimizer (opt-in \u2014 limit vs market order selection)
    if config.maker_taker.enabled:
        try:
            from sibyl.execution.maker_taker import MakerTakerOptimizer

            trader._execution_alpha.maker_taker_optimizer = MakerTakerOptimizer(
                fee_cents=config.maker_taker.fee_cents,
                expected_queue_hours=config.maker_taker.expected_queue_hours,
            )
            logger.info(
                "Maker/taker optimizer enabled (fee=%.1f\u00a2, queue=%.1fh)",
                config.maker_taker.fee_cents,
                config.maker_taker.expected_queue_hours,
            )
        except Exception:
            logger.warning("Failed to create maker/taker optimizer", exc_info=True)

    # Fill probability model (paired with maker/taker \u2014 provides dynamic fill_prob)
    if config.maker_taker.enabled:
        try:
            from sibyl.execution.fill_probability import FillProbabilityModel

            trader._execution_alpha.fill_probability_model = FillProbabilityModel()
            logger.info("Fill probability model initialized (untrained \u2014 uses default 0.5)")
        except Exception:
            logger.debug("FillProbabilityModel not available", exc_info=True)

    # Hawkes self-exciting point process (opt-in \u2014 order flow intensity)
    if config.hawkes.enabled:
        try:
            from sibyl.execution.hawkes_process import HawkesEstimator, HawkesParams

            trader._execution_alpha.hawkes_estimator = HawkesEstimator(
                HawkesParams(
                    mu=config.hawkes.mu,
                    alpha=config.hawkes.alpha,
                    beta=config.hawkes.beta,
                )
            )
            logger.info(
                "Hawkes estimator enabled (mu=%.2f, alpha=%.2f, beta=%.2f)",
                config.hawkes.mu,
                config.hawkes.alpha,
                config.hawkes.beta,
            )
        except Exception:
            logger.warning("Failed to create Hawkes estimator", exc_info=True)


def _wire_optional_modules(
    trader: LiveTrader,
    config: SibylConfig,
    strat: TradingStrategy,
    strategy: str,
    domain_names: list[str],
    settlement_bus: Any,
    dd_predictor: Any,
    strategy_selector: Any,
    contract_refresher: Any,
    crypto_price_service: Any,
    paper: bool,
    registry: Any = None,
) -> None:
    """Wire optional modules into a LiveTrader instance.

    Handles: SibylConfig, strategy selector, drawdown predictor,
    contract refresher, PPO tuner, execution quality trigger,
    DXBridge, contract settler.
    """
    # Wire SibylConfig for SIGUSR1 hot-reload (config_path set by CLI)
    trader._sibyl_config = config

    # Wire DomainRegistry as fallback for SettlementEvent.domain when an
    # orphaned position settles without a signal_registry entry. Without
    # this, AnomalyToTicketSubscriber sees domain="" and can't classify
    # the event, silently skipping it from the flywheel.
    if registry is not None:
        trader._domain_registry = registry

    if strategy_selector is not None:
        trader._strategy_selector = strategy_selector

    if dd_predictor is not None:
        trader._drawdown_predictor = dd_predictor

    if contract_refresher is not None:
        trader._contract_refresher = contract_refresher
    elif trader._config.contract_refresh_interval_seconds > 0:
        # Configured-but-unwired refresh must never be silent (audit
        # 2026-06-09 F#15: paper_weather.toml set
        # contract_refresh_interval_seconds=3600 but only crypto built a
        # refresher, so the universe froze at the startup snapshot and the
        # books signaled only settled markets).
        logger.warning(
            "contract_refresh_interval_seconds=%.0f is configured but no "
            "contract refresher was wired (domains=%s) — the contract "
            "universe will stay frozen at its startup snapshot",
            trader._config.contract_refresh_interval_seconds,
            domain_names,
        )

    # PPO strategy tuner (opt-in)
    if config.ppo_tuner.enabled:
        try:
            from sibyl.trading.ppo_tuner import PPOStrategyTuner
            from sibyl.trading.ppo_tuner import PPOTunerConfig as _PPOCfg

            dir_config = _find_directional_config(strat)
            ppo_cfg = _PPOCfg(
                enabled=True,
                update_every_n_cycles=config.ppo_tuner.update_every_n_cycles,
                min_edge_floor=config.ppo_tuner.min_edge_floor,
                min_edge_ceiling=config.ppo_tuner.min_edge_ceiling,
                kelly_cap_floor=config.ppo_tuner.kelly_cap_floor,
                kelly_cap_ceiling=config.ppo_tuner.kelly_cap_ceiling,
                edge_step_cents=config.ppo_tuner.edge_step_cents,
                kelly_step=config.ppo_tuner.kelly_step,
                model_path=config.ppo_tuner.model_path,
                sharpe_window_hours=config.ppo_tuner.sharpe_window_hours,
            )
            ppo_tuner = PPOStrategyTuner(config=ppo_cfg, strategy_config=dir_config)
            if ppo_cfg.model_path:
                try:
                    ppo_tuner.load(ppo_cfg.model_path)
                    logger.info("PPO tuner model loaded from %s", ppo_cfg.model_path)
                except FileNotFoundError:
                    logger.info("No PPO model at %s \u2014 tuner inactive", ppo_cfg.model_path)
            trader._ppo_tuner = ppo_tuner
        except ImportError:
            logger.warning("PPO tuner enabled but stable-baselines3 not installed")
        except Exception:
            logger.warning("Failed to create PPO tuner", exc_info=True)

    # Execution quality retrain trigger (subscribes to settlement bus)
    if config.execution_quality.enabled:
        try:
            from sibyl.learning.refit_trigger import ExecutionQualityRefitTrigger

            eq_trigger = ExecutionQualityRefitTrigger(
                domain=domain_names[0],
                model_name="execution_quality",
                min_trades=config.execution_quality.min_trades,
                edge_capture_threshold=config.execution_quality.edge_capture_threshold,
            )
            settlement_bus.subscribe(eq_trigger)
            logger.info(
                "Execution quality trigger subscribed (min_trades=%d, threshold=%.2f)",
                config.execution_quality.min_trades,
                config.execution_quality.edge_capture_threshold,
            )
        except Exception:
            logger.warning("Failed to create execution quality trigger", exc_info=True)

    # Execution alpha modules (ML selector, timing, maker/taker, fill prob, hawkes)
    _wire_execution_alpha(trader, config)

    # DXBridge IPC (opt-in \u2014 OCaml derivatives engine)
    if config.dx_bridge.enabled:
        try:
            from sibyl.ipc.bridge import DXBridge, ProductionIPCWriteRefused

            dx_bridge = DXBridge(base_dir=config.dx_bridge.base_dir)
            trader._dx_bridge = dx_bridge
            trader._dx_signal_instruments = config.dx_bridge.signal_instruments
            trader._dx_position_stale_s = config.dx_bridge.position_stale_s
            logger.info(
                "DXBridge enabled (base_dir=%s, instruments=%s)",
                config.dx_bridge.base_dir,
                config.dx_bridge.signal_instruments,
            )
        except ProductionIPCWriteRefused:
            # Never fail-QUIET on the test-isolation seal (#2249). This except
            # chain exists so a broken bridge degrades to "no DX" in production;
            # swallowing the seal instead turns "a test is reaching for the
            # production IPC directory" into a log line nobody reads — which is
            # the failure mode the seal exists to end. `DXBridgeConfig.base_dir`
            # defaults to the production path, so this is the site most likely
            # to hit it.
            raise
        except Exception:
            logger.warning("Failed to create DXBridge", exc_info=True)

    # Wire contract settler for auto-settling expired paper contracts.
    # Without this, paper traders never call settle_contract → never emit
    # SettlementEvent → PgEventBus stays silent → online-learning flywheel
    # starves. Crypto has had a settler since the original ADR-002 work;
    # NHL is added here (resolves moneylines against nhl_games final scores).
    settlers: list = []
    if paper and "crypto" in domain_names and crypto_price_service is not None:
        settlers.append(_make_crypto_settler(crypto_price_service))
    if paper and "nhl" in domain_names:
        settlers.append(_make_nhl_settler())
    if paper and "mlb" in domain_names:
        settlers.append(_make_mlb_settler())
    if paper and "nfl" in domain_names:
        settlers.append(_make_nfl_settler())
    if paper and "weather" in domain_names:
        settlers.append(_make_weather_settler())
    if paper and "equities" in domain_names:
        settlers.append(_make_equities_settler(trader._signal_registry))
    if paper and "futures" in domain_names:
        settlers.append(_make_futures_settler(trader._signal_registry, client=trader._client))
    if paper and "economics" in domain_names:
        settlers.append(_make_economics_settler())

    if settlers:
        trader._contract_settler = (
            settlers[0] if len(settlers) == 1 else _compose_settlers(settlers)
        )


def _compose_settlers(settlers: list[Callable[..., Any]]) -> Callable[[set[str]], SettlementBatch]:
    """One settler over several: concatenated settlements, unioned PENDING ids."""

    def _composed_settler(position_ids: set[str]) -> SettlementBatch:
        # Concatenate (never unpack) so a 3-tuple weather settle (which carries
        # the observed scalar for CRPS, ADR-021 #52-weather) flows through intact
        # alongside the 2-tuple settles from other domains. The PENDING ids of
        # every settler are unioned — a plain-list settler contributes none.
        out = SettlementBatch()
        pending: set[str] = set()
        conflicted: set[str] = set()
        for s in settlers:
            result = s(position_ids)
            out.extend(result)
            pending.update(getattr(result, "pending", ()))
            # A "last fair price" (#2393) two settlers price differently is not booked at
            # either: dropped and named (fail closed). The same price twice is one.
            for cid, cents in (getattr(result, "fractional", None) or {}).items():
                if cid in out.fractional and out.fractional[cid] != cents:
                    conflicted.add(cid)
                out.fractional.setdefault(cid, cents)
        for cid in sorted(conflicted):
            logger.warning(
                "settle: %s has conflicting last-fair-price payouts across settlers; "
                "not booked this sweep",
                cid,
            )
            out.fractional.pop(cid, None)
        out.pending = frozenset(pending)
        return out

    return _composed_settler


# Env flag that re-wires the PCA / autoencoder drift detectors (default OFF).
_DARK_DRIFT_DETECTORS_FLAG = "SIBYL_ENABLE_DARK_DRIFT_DETECTORS"


def _load_dark_drift_detectors(
    domain_names: list[str],
    config: SibylConfig,
) -> tuple[Any | None, list[str] | None, Any | None, list[str] | None]:
    """Load the PCA / autoencoder feature-drift detectors from model artifacts.

    ADR-021 Phase 0 (measurement-first flywheel cleanup): these two detectors
    are **DEACTIVATED by default**. No production code path writes their input
    artifacts (``pca_drift.json`` / ``autoencoder_drift.json``), so this load
    has always been a silent no-op in practice, and FeatureHealth treats their
    output as non-blocking — i.e. a dark, misleading "drift is being watched"
    surface. The detector classes and their tests are kept intact; set
    ``SIBYL_ENABLE_DARK_DRIFT_DETECTORS=1`` to re-wire construction here.
    DEACTIVATE, don't delete — this is reversible by a single env flag.

    Returns ``(pca_detector, pca_feature_names, ae_detector, ae_feature_names)``;
    every element is ``None`` while the flag is unset.
    """
    import os

    pca_detector: Any | None = None
    pca_feature_names: list[str] | None = None
    ae_detector: Any | None = None
    ae_feature_names: list[str] | None = None

    if os.environ.get(_DARK_DRIFT_DETECTORS_FLAG, "") != "1":
        return pca_detector, pca_feature_names, ae_detector, ae_feature_names

    for dname in domain_names:
        dcfg = config.domains.get(dname)
        if dcfg is None or not dcfg.model_dir:
            continue
        model_dir = Path(dcfg.model_dir)
        # Load feature names (shared by both detectors)
        _feat_names: list[str] | None = None
        feat_path = model_dir / "feature_importance.json"
        if feat_path.is_file():
            try:
                import json as _json

                _feat_names = list(_json.loads(feat_path.read_text()).keys())
            except Exception:
                logger.debug("Failed to load feature names from %s", feat_path)

        # PCA drift detector
        pca_path = model_dir / "pca_drift.json"
        if pca_path.is_file():
            try:
                from sibyl.learning.feature_drift import PCADriftDetector

                pca_detector = PCADriftDetector.load(pca_path)
                pca_feature_names = _feat_names
                logger.info("Loaded PCA drift detector from %s", pca_path)
            except Exception:
                logger.debug("Failed to load PCA drift detector from %s", pca_path)

        # Autoencoder drift detector
        ae_path = model_dir / "autoencoder_drift.json"
        if ae_path.is_file():
            try:
                from sibyl.learning.autoencoder_drift import AutoencoderDriftDetector

                ae_detector = AutoencoderDriftDetector.load(ae_path)
                ae_feature_names = _feat_names
                logger.info("Loaded autoencoder drift detector from %s", ae_path)
            except Exception:
                logger.debug(
                    "Failed to load autoencoder drift detector from %s",
                    ae_path,
                )

    return pca_detector, pca_feature_names, ae_detector, ae_feature_names


def create_live_trader(
    config: SibylConfig,
    *,
    strategy: str = "directional",
    domain: str = "nfl",
    exchange: str = "kalshi",
    paper: bool = True,
    config_path: str | None = None,
) -> LiveTrader:
    """Create a fully wired LiveTrader from configuration.

    This is the top-level factory that composes all pipeline components.

    Args:
        config: Sibyl configuration.
        strategy: Strategy name.
        domain: Primary domain plugin name (can be comma-separated for multi-domain).
        exchange: Exchange name (ignored when paper=True).
        paper: If True, use PaperMarketClient.
        config_path: The ``--config`` file ``config`` was loaded from. It keys the
            book's settlement state when the config names no checkpoint (#2165 c).

    Returns:
        A LiveTrader ready for start() -> run() -> stop().
    """
    # Client
    client = create_market_client(config, exchange, paper)

    # Domain registry — register all requested domains
    domain_names = [d.strip() for d in domain.split(",")]

    # Create price service for crypto domain (paper mode)
    crypto_price_service = None
    crypto_data_store: Any = None
    if paper and "crypto" in domain_names:
        crypto_price_service = _setup_crypto_price_service(config, domain_names)
        # Mirror the data_dir resolution in _setup_crypto_price_service so the
        # plugin sees the same parquet root the price service reads from.
        crypto_cfg = config.domains.get("crypto")
        data_dir = "data/crypto"
        if crypto_cfg and "data_dir" in crypto_cfg.extra:
            data_dir = crypto_cfg.extra["data_dir"]
        try:
            from sibyl.domains.crypto.data.store import CryptoDataStore

            crypto_data_store = CryptoDataStore(data_dir)
        except Exception:
            logger.warning(
                "Failed to construct CryptoDataStore for plugin context; "
                "supplementary features will be NaN-filled",
                exc_info=True,
            )

    registry = create_domain_registry(
        config,
        domain_names,
        price_service=crypto_price_service,
        data_store=crypto_data_store,
    )

    # Register Polymarket parser for crypto domain when using polymarket exchange
    if exchange == "polymarket" and "crypto" in domain_names:
        crypto_plugin = registry._plugins.get("crypto")
        if crypto_plugin is not None and hasattr(crypto_plugin, "get_polymarket_parser"):
            poly_parser = crypto_plugin.get_polymarket_parser()
            registry.add_parser("crypto", poly_parser)
            logger.info("Registered Polymarket crypto parser")

    # Inject registry into plugins that need cross-domain wiring
    for dname in ("economics", "equities"):
        if dname in domain_names:
            plugin = registry._plugins.get(dname)
            if plugin is not None:
                plugin._registry = registry  # type: ignore[attr-defined]

    # Wire FRED macro data into economics plugin
    if "economics" in domain_names:
        _wire_economics_macro(registry, config)

    # Merge feature groups from ALL active domains (for risk health checking)
    feature_groups: dict[str, dict] = {}
    for dname in domain_names:
        plugin = registry._plugins.get(dname)
        if plugin is not None:
            domain_groups = plugin.get_feature_groups()
            for group_name, group_def in domain_groups.items():
                # Prefix with domain name to avoid collisions across domains
                feature_groups[f"{dname}_{group_name}"] = group_def

    # Strategy (with registry)
    strat = create_strategy(strategy, config, registry=registry)

    # Weather feeder wrap: drive WeatherForecastService.refresh() each cycle.
    # Controlled by config.strategies.weather.use_forecast_feeder (default True).
    if domain == "weather" and config.strategies.weather.use_forecast_feeder:
        from sibyl.domains.weather.plugin import WeatherDomainPlugin

        plugin = registry.get_plugin_by_name("weather")
        fsvc = plugin.get_forecast_service() if isinstance(plugin, WeatherDomainPlugin) else None
        if fsvc is not None:
            from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder
            from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

            fetcher = getattr(fsvc, "_fetcher", None)
            strat = WeatherStrategyWrapper(
                strat, WeatherForecastFeeder(fsvc, fetcher=fetcher), registry
            )

    # Monitoring — AlertManager must be created before settlement bus
    bankroll = config.risk.bankroll_cents
    pnl_tracker = PnLTracker(initial_equity_cents=bankroll)
    drawdown_monitor = DrawdownMonitor(initial_equity_cents=bankroll)
    trade_logger = TradeLogger(TradeLoggerConfig(log_dir=config.monitoring.log_dir, domain=domain))
    from sibyl.monitoring.incident_hook import get_ingress as _get_incident_ingress

    _incident_ingress = _get_incident_ingress()
    alert_manager = AlertManager(
        incident_hook=_incident_ingress.alert_hook if _incident_ingress is not None else None,
    )

    # Online learning: settlement bus + domain-specific refit triggers
    settlement_bus, learning_subscribers = create_settlement_subscribers(
        domain_names,
        alert_manager=alert_manager,
        registry=registry,
        book_checkpoint=config.trader.checkpoint_path or None,
        book_config=config_path,
    )

    # Strategy selector: contextual bandit (learns from settlements)
    strategy_selector = None
    bandit_cfg = config.strategies.contextual_bandit
    if bandit_cfg.enabled:
        try:
            from sibyl.trading.contextual_selector import (
                ContextualBanditConfig,
                ContextualStrategySelector,
            )

            strategy_names = [strategy]  # Primary strategy always included
            # Add other enabled strategies for multi-armed selection
            for candidate in (
                "directional",
                "market_maker",
                "hybrid",
                "longshot_fader",
                "mean_reversion",
            ):
                if candidate != strategy and candidate not in strategy_names:
                    strategy_names.append(candidate)

            cb_config = ContextualBanditConfig(
                alpha=bandit_cfg.alpha,
                context_dim=bandit_cfg.context_dim,
                fallback_to_thompson=bandit_cfg.fallback_to_thompson,
                min_context_updates=bandit_cfg.min_context_updates,
            )
            strategy_selector = ContextualStrategySelector(
                strategy_names=strategy_names,
                config=cb_config,
            )
            settlement_bus.subscribe(strategy_selector)
            logger.info(
                "Contextual strategy selector subscribed to settlement bus (strategies: %s)",
                strategy_names,
            )
        except Exception:
            logger.warning(
                "Failed to create contextual strategy selector",
                exc_info=True,
            )

    # Subscribe Dirichlet stacker to settlement bus for online weight updates
    if "crypto" in domain_names:
        crypto_plugin = registry._plugins.get("crypto")
        if crypto_plugin is not None:
            _crypto_model = getattr(crypto_plugin, "_model", None)
            _stacker = getattr(_crypto_model, "_stacker", None) if _crypto_model else None
            if _stacker is not None:
                settlement_bus.subscribe(_stacker)
                logger.info("Dirichlet stacker subscribed to settlement bus")

    # Wire calibration drift gate into risk manager
    drift_gate = None
    for sub in learning_subscribers:
        from sibyl.learning.drift_detector import CalibrationDriftDetector

        if isinstance(sub, CalibrationDriftDetector):
            from sibyl.risk.drift_gate import DriftGate

            drift_gate = DriftGate(detector=sub, alert_manager=alert_manager)
            break

    # CVaR gate (EVT tail risk)
    cvar_gate = None
    if config.risk.enforce_cvar_gate:
        from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig

        cvar_config = TailRiskConfig(
            cvar_confidence=config.risk.cvar_confidence,
            threshold_quantile=config.risk.cvar_threshold_quantile,
            min_observations=config.risk.cvar_min_observations,
            elevated_cvar_cents=config.risk.cvar_elevated_cents,
            extreme_cvar_cents=config.risk.cvar_extreme_cents,
            equity_cents=config.risk.bankroll_cents,
            refit_interval_trades=config.risk.cvar_refit_interval,
            ewma_halflife_days=config.risk.cvar_ewma_halflife_days,
        )
        # roadmap: feed the warm R worker (evd) so the GPD tail fit also yields a
        # shape-xi confidence interval. get_rbridge() is None when R is absent →
        # CVaRGate stays on the scipy fit (fail-soft, no regression).
        from sibyl.ipc.r_bridge import get_rbridge

        cvar_gate = CVaRGate(config=cvar_config, rbridge=get_rbridge())

    # Load drift detectors from model directories (DEACTIVATED by default —
    # see _load_dark_drift_detectors / ADR-021 Phase 0).
    (
        pca_detector,
        pca_feature_names,
        ae_detector,
        ae_feature_names,
    ) = _load_dark_drift_detectors(domain_names, config)

    # Drawdown predictor (opt-in, scales Kelly via strategy — NOT a risk layer)
    dd_predictor = None
    if config.risk.enable_drawdown_predictor:
        from sibyl.risk.drawdown_predictor import DrawdownPredictor, DrawdownPredictorConfig

        dd_predictor = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                target_drawdown_pct=config.risk.drawdown_target_pct,
                forecast_horizon_days=config.risk.drawdown_forecast_days,
                min_kelly_scale=config.risk.drawdown_kelly_min_scale,
            ),
        )
        logger.info(
            "Drawdown predictor enabled (target=%.1f%%, horizon=%dd, min_scale=%.2f)",
            config.risk.drawdown_target_pct * 100,
            config.risk.drawdown_forecast_days,
            config.risk.drawdown_kelly_min_scale,
        )

    # Online feature selection (informational only \u2014 subscribes to settlement bus)
    online_selector = None
    online_feature_selection_enabled = False
    for dname in domain_names:
        dcfg = config.domains.get(dname)
        if dcfg and dcfg.extra.get("online_feature_selection", False):
            online_feature_selection_enabled = True
            break
    if online_feature_selection_enabled:
        try:
            from sibyl.learning.online_feature_selection import (
                OnlineFeatureSelector,
                OnlineFeatureSelectorConfig,
                set_online_selector,
            )

            online_selector = OnlineFeatureSelector(OnlineFeatureSelectorConfig())
            settlement_bus.subscribe(online_selector)
            # Register as process-wide singleton so per-domain prediction
            # paths can feed importance signals via get_online_selector()
            # without injecting it through every predict() call. See
            # online_feature_selection.py "Module singleton (P3E)".
            set_online_selector(online_selector)
            logger.info("Online feature selector subscribed to settlement bus")
        except Exception:
            logger.warning("Failed to create online feature selector", exc_info=True)

    # Risk. Thread settlement_bus (which is either SettlementBus or
    # PgEventBus — only the latter supports publish_kill_switch) and the
    # AuditTrail singleton through so KillSwitch._trigger() persists trips
    # to sibyl_events + audit JSONL (audit R-P0-1, postmortem P1 §7).
    # ``primary_domain`` is the trader's first declared domain — paper
    # traders are 1-to-1 (paper-crypto only handles crypto, etc.) so this
    # accurately attributes trips to their owning trader.
    primary_domain = domain_names[0] if domain_names else None
    _kill_switch_event_bus: Any | None = None
    if hasattr(settlement_bus, "publish_kill_switch"):
        _kill_switch_event_bus = settlement_bus
    try:
        from sibyl.monitoring.audit_trail import AuditTrail

        _kill_switch_audit = AuditTrail.get_instance()
        # One trader per process: stamp its rows with its book (K1+K2 fold-2).
        _kill_switch_audit.set_book(config_path)
    except Exception:  # pragma: no cover — defensive
        _kill_switch_audit = None

    risk_mgr, vpin_estimator = create_risk_manager(
        config,
        feature_groups,
        drift_gate=drift_gate,
        cvar_gate=cvar_gate,
        pca_detector=pca_detector,
        pca_feature_names=pca_feature_names,
        autoencoder_detector=ae_detector,
        autoencoder_feature_names=ae_feature_names,
        registry=registry,
        online_selector=online_selector,
        event_bus=_kill_switch_event_bus,
        audit_trail=_kill_switch_audit,
        domain=primary_domain,
    )

    # Execution — wire appropriate CostModel per exchange
    from sibyl.execution.trade_executor import (
        ALPACA_COSTS,
        IBKR_EQUITY_COSTS,
        IBKR_FUTURES_COSTS,
        KALSHI_COSTS,
        KRAKEN_COSTS,
        POLYMARKET_COSTS,
        CostModel,
        ExecutorConfig,
    )

    _EXCHANGE_COSTS = {
        "kalshi": KALSHI_COSTS,
        "polymarket": POLYMARKET_COSTS,
        "alpaca": ALPACA_COSTS,
        "kraken": KRAKEN_COSTS,
        "ibkr": IBKR_EQUITY_COSTS,
        # Ironbeam is a daemon-free drop-in for IBKR on the same CME micros →
        # the futures commission model, not the equity one.
        "ironbeam": IBKR_FUTURES_COSTS,
        # Tradier equities are commission-free ($0), same shape as Alpaca; the
        # KALSHI_COSTS default would apply a per-contract prediction-market fee.
        "tradier": ALPACA_COSTS,
    }

    # Paper mode: lightweight cost model using configured slippage.
    # The strategy's cost_model stays as KALSHI_COSTS so edge calculation
    # still accounts for real-world fees.
    if paper:
        exec_cost_model = CostModel(
            slippage_cents=config.trader.paper_slippage_cents,
            exchange_fee_cents=0,
        )
    else:
        exec_cost_model = _EXCHANGE_COSTS.get(exchange, KALSHI_COSTS)

    # Propagator impact model: if config file exists in a domain model dir,
    # load it and create a PropagatorCostModel for the executor.
    if not paper and config.strategies.directional.use_propagator_model:
        for dname in domain_names:
            dcfg = config.domains.get(dname)
            if dcfg is None or not dcfg.model_dir:
                continue
            prop_path = Path(dcfg.model_dir) / "propagator_model.json"
            if prop_path.is_file():
                try:
                    from sibyl.execution.propagator_model import (
                        PropagatorCostModel,
                        PropagatorModel,
                    )

                    propagator = PropagatorModel.load(prop_path)
                    # Carry forward the base cost model fields
                    base = exec_cost_model or KALSHI_COSTS
                    exec_cost_model = PropagatorCostModel(
                        slippage_cents=base.slippage_cents,
                        exchange_fee_cents=base.exchange_fee_cents,
                        exchange_fee_pct=base.exchange_fee_pct,
                        propagator=propagator,
                    )
                    logger.info(
                        "Loaded propagator impact model from %s (eta=%.4f, delta=%.4f, gamma=%.4f)",
                        prop_path,
                        propagator.params["eta"],
                        propagator.params["delta"],
                        propagator.params["gamma"],
                    )
                except Exception:
                    logger.warning(
                        "Failed to load propagator model from %s",
                        prop_path,
                        exc_info=True,
                    )
                break  # Use first found

    executor = TradeExecutor(client, config=ExecutorConfig(cost_model=exec_cost_model))

    # Reconciliation
    from sibyl.execution.reconciliation import Reconciler

    reconciler = Reconciler(
        client,
        local_balance_cents=bankroll,
        # AU-FOLLOWUP-2 (audit 2026-05-21): wire the adopter callback so
        # `auto_fix=True` actually adopts missing exchange positions into
        # PnLTracker instead of just logging a stub warning. Set
        # `[risk] reconciliation_auto_fix = true` in the trader's TOML to
        # enable per-cycle adoption.
        position_adopter=pnl_tracker.adopt_position,
        # Paper traders reconcile an in-process paper ledger against a PnLTracker
        # cash ledger that drift apart — a meaningless comparison that tripped a
        # false reconciliation_escalation kill switch. Skip the balance category
        # in paper mode; positions/fills + the real-loss kill-switch layers stay.
        reconcile_balance=not paper,
    )

    # Paper price feeds — crypto uses BS from spot, others use real Kalshi prices.
    # Typed Any so the variable can hold PaperPriceFeed, KalshiPriceFeed, or
    # CompositePriceFeed across the conditional reassignments below.
    price_feed: Any = None
    if paper:
        from sibyl.markets.paper_client import PaperMarketClient as _PaperClient

        if isinstance(client, _PaperClient):
            if crypto_price_service is not None:
                from sibyl.execution.price_feed import PaperPriceFeed

                price_feed = PaperPriceFeed(client, crypto_price_service, registry)

            from sibyl.execution.quote_feed import quote_feed_prefixes

            # Crypto real-quote sweep (quote-fix): a throttled read-only sweep
            # of tracked crypto contracts' REAL yes_bid/yes_ask from the public
            # Kalshi market endpoint, riding the per-cycle price_feed.update
            # hook. Composed AFTER the BS feed (which skips kalshi_live-quoted
            # contracts) so real quotes always win. Internally throttled
            # (full-sweep interval floored at 120s, sequential requests,
            # backoff + circuit breaker) — see execution/quote_feed.py.
            # The sweep universe comes from the ENABLED DOMAINS, not a literal
            # `if "crypto"`. That literal is why weather had no quote producer:
            # `update_quote`'s three call sites were all crypto-scoped, so
            # `quote_quality` stayed empty for weather, `best_bid_cents` fell back
            # to a SYNTHETIC `mid ± half_spread`, and the quote-quality gate —
            # itself defaulting to `domains: ["crypto"]` — could never bind to
            # notice. One sweep serves every domain that has a venue quote source:
            # a second caller would mean two rate-limit budgets and two notions of
            # "now", and the quote must be contemporaneous with the model snapshot
            # it gets compared against.
            _quote_prefixes = quote_feed_prefixes(domain_names)
            if _quote_prefixes:
                from sibyl.execution.quote_feed import MIN_SWEEP_INTERVAL_S, KalshiQuoteFeed

                _qq_cfg = getattr(config.trader, "quote_quality", None)
                _sweep_s = max(
                    MIN_SWEEP_INTERVAL_S,
                    float(getattr(_qq_cfg, "sweep_interval_s", MIN_SWEEP_INTERVAL_S)),
                )
                quote_feed = KalshiQuoteFeed(
                    client, sweep_interval_s=_sweep_s, contract_prefixes=_quote_prefixes
                )
                if price_feed is None:
                    price_feed = quote_feed
                else:
                    from sibyl.execution.price_feed import CompositePriceFeed

                    price_feed = CompositePriceFeed(price_feed, quote_feed)

            # Non-crypto domains need a real price source. Futures (real-dollar CME
            # contracts) use the continuous-settle parquet via FuturesPriceFeed; the
            # remaining Kalshi-listed domains use real Kalshi market data. Without this
            # split, futures fell into the Kalshi branch — which lists no futures — and
            # the books froze at the 50¢ default (the #26 root cause).
            non_crypto = [d for d in domain_names if d != "crypto"]
            feeds: list[Any] = []
            if "futures" in non_crypto:
                from sibyl.execution.price_feed import FuturesPriceFeed

                feeds.append(FuturesPriceFeed(client))
            if [d for d in non_crypto if d != "futures"]:
                try:
                    from sibyl.exchanges.kalshi.auth import KalshiAuth
                    from sibyl.exchanges.kalshi.client import KalshiClient
                    from sibyl.execution.price_feed import KalshiPriceFeed

                    kalshi_scan = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
                    feeds.append(KalshiPriceFeed(client, kalshi_scan))
                except Exception:
                    logger.warning(
                        "Could not create Kalshi price feed — "
                        "non-crypto domains will use 50¢ prices",
                        exc_info=True,
                    )
            for feed in feeds:
                if price_feed is None:
                    price_feed = feed
                else:
                    from sibyl.execution.price_feed import CompositePriceFeed

                    price_feed = CompositePriceFeed(price_feed, feed)

    # Trader config from [trader] section
    tc = config.trader
    mode = "paper" if paper else tc.mode
    # Nested [trader.market_band_filter] block (may be absent on hand-built
    # TraderConfigs from older callers — getattr-guarded like the other knobs).
    _mbf = getattr(tc, "market_band_filter", None)
    # Nested [trader.quote_quality] block (same getattr-guard rationale).
    _qq = getattr(tc, "quote_quality", None)
    # Nested [trader.shadow_predictor] block (same getattr-guard rationale).
    _sp = getattr(tc, "shadow_predictor", None)

    # Auto-generate contracts for all domains and sync paper prices
    contract_ids = tc.contract_ids
    contract_ids, contract_refresher = _auto_generate_contracts(
        domain_names, config, client, crypto_price_service, contract_ids, paper
    )

    trader_config = LiveTraderConfig(
        mode=mode,
        poll_interval_seconds=tc.poll_interval_seconds,
        equity_snapshot_interval_seconds=tc.equity_snapshot_interval_seconds,
        max_contracts_per_cycle=tc.max_contracts_per_cycle,
        reconciliation_interval_seconds=tc.reconciliation_interval_seconds,
        contract_ids=contract_ids,
        contract_refresh_interval_seconds=tc.contract_refresh_interval_seconds,
        checkpoint_path=tc.checkpoint_path,
        empty_cycle_warn_threshold=tc.empty_cycle_warn_threshold,
        # Plumb the operator's reconciliation_escalation_threshold from the
        # [trader] TOML into LiveTraderConfig. Previously LiveTraderConfig had
        # no such field, so live_trader's getattr(..., 3) always fell back to 3
        # and the deployed knob (e.g. =99) was silently inert (dead config).
        reconciliation_escalation_threshold=getattr(tc, "reconciliation_escalation_threshold", 3),
        ipc_heartbeat_interval_seconds=getattr(tc, "ipc_heartbeat_interval_seconds", 30.0),
        heartbeat_path=getattr(tc, "heartbeat_path", ""),
        heartbeat_alert_path=getattr(tc, "heartbeat_alert_path", "data/alerts.jsonl"),
        # Tournament harness — empty when not running under
        # sibyl-tournament@<variant>.service. See configs/tournament.toml +
        # scripts/tournament_runner.py for how the [tournament] block lands.
        tournament_variant=config.tournament.variant_name,
        # Sentinel-aware: a registry-following book's attribution tracks the
        # SERVED model (override warns on mismatch); plain configs unchanged.
        tournament_model_id=_effective_tournament_model_id(primary_domain, config),
        # ADR-021 PR-3b: @production model_id source for binary sports books that
        # have no [tournament] block (mlb/nhl). Sentinel-gated, fail-soft.
        production_model_id=_resolve_production_model_id(primary_domain, config),
        # Mid-band trade filter plumb-through ([trader.market_band_filter] →
        # LiveTraderConfig.market_band_filter_*). Same rationale as
        # reconciliation_escalation_threshold above: a TOML knob with no
        # LiveTraderConfig twin is dead config — the knob MUST reach the running
        # trader. Defaults (off; crypto; [0.15, 0.35]) carry the S1 evidence
        # provenance documented on MarketBandFilterConfig.
        market_band_filter_enabled=bool(getattr(_mbf, "enabled", False)),
        market_band_filter_domains=list(getattr(_mbf, "domains", None) or ["crypto"]),
        market_band_filter_band_min=float(getattr(_mbf, "band_min", 0.15)),
        market_band_filter_band_max=float(getattr(_mbf, "band_max", 0.35)),
        # Quote-quality gate plumb-through ([trader.quote_quality] →
        # LiveTraderConfig.quote_quality_*). Same dead-knob rationale as the
        # band filter above. use_touchable_edge is plumbed separately into
        # DirectionalConfig (create_strategy) — it changes edge math, not the
        # trader gate.
        quote_quality_require_real=bool(getattr(_qq, "require_real_quotes", False)),
        quote_quality_domains=list(getattr(_qq, "domains", None) or ["crypto"]),
        quote_quality_max_age_s=float(getattr(_qq, "max_quote_age_s", 240.0)),
        quote_quality_max_spread_cents=int(getattr(_qq, "max_spread_cents", 20)),
        # Shadow forecaster plumb-through ([trader.shadow_predictor] →
        # LiveTraderConfig.shadow_predictor_*). Same dead-knob rationale as the
        # band filter / quote-quality gates above — the ShadowForecaster
        # construction block below reads these BACK off trader_config (not the
        # raw TOML dataclass) to decide whether to build + attach one.
        shadow_predictor_enabled=bool(getattr(_sp, "enabled", False)),
        shadow_predictor_domains=list(getattr(_sp, "domains", None) or ["crypto"]),
    )

    # Seed paper contracts — REAL Kalshi quotes for scanned crypto brackets
    # (quote-fix), model/base-rate seeds elsewhere (provenance-stamped).
    if paper and trader_config.contract_ids:
        from sibyl.markets.paper_client import PaperMarketClient

        if isinstance(client, PaperMarketClient):
            _trader_domain = getattr(trader_config, "domain", "") or config.trader.domain or ""
            _real_quoted = _seed_paper_quotes(
                client, trader_config.contract_ids, registry, _trader_domain
            )
            if _real_quoted:
                logger.info(
                    "Seeded %d paper contracts with REAL Kalshi quotes (scan harvest)",
                    _real_quoted,
                )
            # Let price feed set real prices immediately
            if price_feed is not None:
                import asyncio

                try:
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        pass  # Will update on first poll cycle
                    else:
                        loop.run_until_complete(price_feed.update(trader_config.contract_ids))
                except RuntimeError:
                    pass  # No event loop — prices update on first poll

    # Load PnL checkpoint and signal registry if available
    pnl_tracker, signal_registry = _restore_checkpoint(
        trader_config,
        pnl_tracker,
        drawdown_monitor,
        risk_mgr,
        executor,
        client,
        paper,
        ledger_domain=domain,
    )

    # Price history tracker (shared infrastructure for mean-reversion, VPIN, etc.)
    from sibyl.execution.price_history import PriceHistoryTracker

    price_tracker = PriceHistoryTracker()

    trader = LiveTrader(
        config=trader_config,
        client=client,
        strategy=strat,
        risk_manager=risk_mgr,
        executor=executor,
        pnl_tracker=pnl_tracker,
        drawdown_monitor=drawdown_monitor,
        trade_logger=trade_logger,
        alert_manager=alert_manager,
        reconciler=reconciler,
        price_feed=price_feed,
        price_history=price_tracker,
        signal_registry=signal_registry,
        settlement_bus=settlement_bus,
        vpin_estimator=vpin_estimator,
    )

    # Wire all optional modules (PPO, selectors, DX bridge, execution alpha, etc.)
    _wire_optional_modules(
        trader,
        config,
        strat,
        strategy,
        domain_names,
        settlement_bus,
        dd_predictor,
        strategy_selector,
        contract_refresher,
        crypto_price_service,
        paper,
        registry=registry,
    )

    # Process-liveness heartbeat. If the trader config supplies a
    # heartbeat_path the LiveTrader poll loop will pulse it every cycle
    # (live_trader.py:660-662), and an external watcher service can detect
    # a hung trader via mtime. Disabled by default (empty path).
    if getattr(trader_config, "heartbeat_path", ""):
        from sibyl.monitoring.heartbeat import HeartbeatMonitor

        trader._heartbeat = HeartbeatMonitor(
            heartbeat_path=trader_config.heartbeat_path,
            alert_path=getattr(trader_config, "heartbeat_alert_path", "data/alerts.jsonl"),
        )
        logger.info(
            "HeartbeatMonitor wired: pulses to %s, alerts to %s",
            trader_config.heartbeat_path,
            trader._heartbeat.alert_path,
        )

    # Wire the audit trail singleton onto the trader so all 9 of its
    # `if self._audit is not None: self._audit.log_*` call sites actually
    # write — closes audit TODO #16. The 2026-05-13 logging audit found
    # `data/audit/trading_audit.jsonl` had only OPERATOR_OVERRIDE events
    # (3,192 of 3,192) and concluded the other 8 event types were dead
    # code. They weren't dead — they were guarded by `_audit is None`,
    # which was the default because nobody assigned it. After this wiring
    # SIGNAL/RISK_CHECK/ORDER_SENT/ORDER_FILL/ORDER_REJECTED/SETTLEMENT/
    # KILL_SWITCH/MARKET_SNAPSHOT all start landing in the JSONL.
    try:
        from sibyl.monitoring.audit_trail import AuditTrail

        trader._audit = AuditTrail.get_instance()
        trader._audit.set_book(config_path)
        logger.info("AuditTrail wired onto LiveTrader (audit TODO #16)")
    except Exception:  # pragma: no cover — defensive
        logger.warning("AuditTrail wire failed; audit JSONL writes will skip", exc_info=True)

    # Phase-1 shadow forecaster (ADR-023 Option B). Constructed only when
    # [trader.shadow_predictor] is enabled AND its configured domain set
    # includes crypto — Task 3 scope is crypto-only (other domains fan out
    # "after crypto proves the lap", per the plan's Out-of-Scope section).
    # Reads the flat LiveTraderConfig fields (not the raw TOML dataclass) —
    # the dead-knob-avoidance discipline used elsewhere in this function.
    _shadow_domains = trader_config.shadow_predictor_domains
    if trader_config.shadow_predictor_enabled and "crypto" in _shadow_domains:
        try:
            from sibyl.execution.shadow_forecaster import ShadowForecaster
            from sibyl.learning.alpha_event_ledger import AlphaEventLedger
            from sibyl.models.registry import ModelRegistry

            # Reuse the SAME AlphaEventLedger instance the trader's own record
            # path (_record_alpha_prediction) lazily constructs — both must
            # write through one object so its health counters (e.g.
            # skipped_missing_identity) stay coherent with what the scoreboard
            # subscriber reports, and so we don't stand up a second, redundant
            # DB-pool-touching object.
            if trader._alpha_ledger is None:
                trader._alpha_ledger = AlphaEventLedger()

            def _shadow_model_loader(path: str, _config: SibylConfig = config) -> Any:
                from sibyl.domains.crypto.model import CryptoPredictionModel

                crypto_cfg = _config.domains.get("crypto")
                interval = crypto_cfg.extra.get("price_interval", "1d") if crypto_cfg else "1d"
                model = CryptoPredictionModel(model_dir=path, interval=interval)
                model.load()
                return model

            # Constructed once and closed over — the PG-backed registry uses a
            # shared connection pool so a per-poll-cycle instantiation was
            # churn-only, not a correctness issue, but it's free to hoist.
            _shadow_registry = ModelRegistry()
            shadow_forecaster = ShadowForecaster(
                trader._alpha_ledger,
                registry_fetch=lambda: _shadow_registry.get_shadow_production("crypto"),
                model_loader=_shadow_model_loader,
                domain="crypto",
            )
            trader.set_shadow_forecaster(shadow_forecaster)
            logger.info("ShadowForecaster wired for crypto (Phase 1, ADR-023)")
        except Exception:
            logger.warning(
                "ShadowForecaster wiring failed; shadow predictions disabled", exc_info=True
            )

    _wire_theta_serving(trader, config, domain_names, paper=paper)
    return trader


def _wire_theta_serving(
    trader: Any, config: SibylConfig, domain_names: list[str], *, paper: bool
) -> None:
    """RSI S3: attach the weather θ serving sidecar when ``[domains.weather]`` opts in
    (``serve_registry_theta = true``, a literal true). The book then serves the registry's
    paper_active θ of the weather_logit_blend family, the incumbent while that tier is
    empty, and HOLDs new weather entries whenever it cannot tell which.

    Refused at boot (ValueError), never silently skipped: a LIVE book (θ is a paper tier),
    and a book whose strategy cannot apply the sidecar (it would trade the incumbent while
    its capability file said θ). A registry that cannot be read here is NOT a refusal: the
    sidecar starts in HOLD and reads it again every cycle.
    """
    from sibyl.domains.weather import theta_serving

    wcfg = config.domains.get("weather")
    if "weather" not in domain_names or wcfg is None:
        return
    if wcfg.extra.get(theta_serving.CONFIG_KEY) is not True:
        return
    if not paper:
        raise ValueError(
            f"[domains.weather] {theta_serving.CONFIG_KEY} = true on a LIVE book: a weather θ "
            "is served from paper_active, a paper-only tier (ADR-011)"
        )
    if getattr(trader, "_strategy_selector", None) is not None:
        # A contextual selector routes contracts to arms that never see the sidecar, so a
        # HOLD or an unquoted leg would not stop their entries.
        raise ValueError(
            f"[domains.weather] {theta_serving.CONFIG_KEY} = true with a strategy selector: "
            "its arms do not apply a served θ"
        )
    from sibyl.models.registry import ModelRegistry

    server = theta_serving.ThetaServer(
        registry_factory=ModelRegistry,
        capability_path=wcfg.extra.get(
            theta_serving.CAPABILITY_PATH_KEY, theta_serving.DEFAULT_CAPABILITY_PATH
        ),
    )
    if not trader.set_theta_server(server):
        raise ValueError(
            f"[domains.weather] {theta_serving.CONFIG_KEY} = true, but strategy "
            f"{getattr(trader._strategy, 'name', type(trader._strategy).__name__)!r} cannot "
            "apply a served θ (only directional, under the weather wrapper, does)"
        )
    # The first read now: a θ configured but unresolvable starts the book in HOLD.
    server.maybe_reload()
    logger.info("weather θ serving wired: %s (%s)", server.mode.value, server.resolution.reason)


def create_arb_trader(
    config: SibylConfig,
    *,
    domain: str = "crypto",
    paper: bool = True,
) -> tuple[LiveTrader, Any]:
    """Create directional LiveTrader + ArbOrchestrator for dual-exchange mode.

    Returns ``(trader, orchestrator)``. Caller runs::

        asyncio.gather(trader.run(), orchestrator.run())

    If only one exchange has credentials (or arb is disabled), returns
    ``(trader, None)`` with a warning — single-exchange mode still works.

    Args:
        config: Sibyl configuration.
        domain: Domain name (default: crypto).
        paper: Paper trading mode.

    Returns:
        (LiveTrader, ArbOrchestrator | None)
    """
    import os

    from sibyl.execution.arb_orchestrator import ArbOrchestrator, ArbOrchestratorConfig
    from sibyl.execution.dual_executor import DualExchangeExecutor
    from sibyl.execution.trade_executor import (
        KALSHI_COSTS,
        POLYMARKET_COSTS,
        ExecutorConfig,
    )

    arb_cfg = config.strategies.cross_exchange_arb

    # Create directional trader on primary exchange (kalshi)
    trader = create_live_trader(
        config,
        strategy="directional",
        domain=domain,
        exchange="kalshi",
        paper=paper,
    )

    # Check if dual-exchange is viable
    if not arb_cfg.enabled:
        logger.info("Cross-exchange arb disabled in config")
        return trader, None

    has_kalshi = bool(os.environ.get("KALSHI_KEY_ID")) or paper
    has_poly = bool(os.environ.get("POLYMARKET_API_KEY")) or paper
    if not (has_kalshi and has_poly):
        logger.warning(
            "Cross-exchange arb requires both exchange credentials. Running single-exchange only.",
        )
        return trader, None

    # Create second client (polymarket)
    poly_client = create_market_client(config, "polymarket", paper=paper)

    # Create two executors with per-exchange cost models
    kalshi_executor = TradeExecutor(
        trader._client,
        config=ExecutorConfig(cost_model=KALSHI_COSTS),
    )
    poly_executor = TradeExecutor(
        poly_client,
        config=ExecutorConfig(cost_model=POLYMARKET_COSTS),
    )
    # Use SmartOrderRouter if smart routing is enabled
    if config.smart_router.enabled:
        from sibyl.execution.smart_router import SmartOrderRouter
        from sibyl.execution.smart_router import SmartRouterConfig as _SmartCfg
        from sibyl.execution.trade_executor import KALSHI_DYNAMIC_COSTS, POLYMARKET_DYNAMIC_COSTS

        smart_cfg = _SmartCfg(
            use_smart_routing=True,
            min_price_advantage_cents=config.smart_router.min_price_advantage_cents,
            cache_ttl_seconds=config.smart_router.cache_ttl_seconds,
            use_price_discovery_tiebreak=config.smart_router.use_price_discovery_tiebreak,
            min_is_advantage=config.smart_router.min_is_advantage,
            use_latency_adjustment=config.smart_router.use_latency_adjustment,
        )
        dual_executor = SmartOrderRouter(
            kalshi_executor,
            poly_executor,
            smart_cfg,
            cost_model_kalshi=KALSHI_DYNAMIC_COSTS,
            cost_model_poly=POLYMARKET_DYNAMIC_COSTS,
        )
        logger.info(
            "Smart order routing enabled (min_advantage=%d cents)",
            config.smart_router.min_price_advantage_cents,
        )
    else:
        dual_executor = DualExchangeExecutor(kalshi_executor, poly_executor)  # type: ignore[assignment]

    # Create scanners
    from typing import cast

    from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
    from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanner
    from sibyl.exchanges.kalshi.client import KalshiClient

    kalshi_scanner = CryptoMarketScanner(cast(KalshiClient, trader._client))
    poly_scanner = PolymarketCryptoScanner()

    # Create registry + strategy
    from sibyl.domains.crypto.contract_registry import UnifiedContractRegistry
    from sibyl.trading.cross_exchange_arb import (
        CrossExchangeArbConfig,
        CrossExchangeArbStrategy,
    )

    registry = UnifiedContractRegistry()
    arb_strategy = CrossExchangeArbStrategy(
        CrossExchangeArbConfig(
            min_edge_cents=arb_cfg.min_edge_cents,
            max_contracts_per_leg=arb_cfg.max_contracts_per_leg,
            cooldown_seconds=arb_cfg.cooldown_seconds,
            max_open_pairs=arb_cfg.max_open_pairs,
            unhedged_timeout_seconds=arb_cfg.unhedged_timeout_seconds,
        ),
    )

    # Create orchestrator
    orch_config = ArbOrchestratorConfig(
        scan_interval_seconds=arb_cfg.scan_interval_seconds,
    )
    orchestrator = ArbOrchestrator(
        config=orch_config,
        strategy=arb_strategy,
        executor=dual_executor,
        registry=registry,
        kalshi_scanner=kalshi_scanner,
        poly_scanner=poly_scanner,
        risk_manager=trader._risk_manager,
        alert_manager=trader._alert_manager,
    )

    logger.info(
        "Created dual-exchange arb trader (scan_interval=%.1fs, min_edge=%d¢)",
        arb_cfg.scan_interval_seconds,
        arb_cfg.min_edge_cents,
    )

    return trader, orchestrator


def create_streaming_trader(
    config: SibylConfig,
    *,
    strategy: str = "directional",
    domain: str = "nfl",
    exchange: str = "kalshi",
    paper: bool = True,
    config_path: str | None = None,
) -> Any:
    """Create a StreamingTrader wrapping a LiveTrader.

    Builds a normal LiveTrader via :func:`create_live_trader`, then wraps it
    in a :class:`StreamingTrader` with a ``KalshiWebSocket`` (when not in
    paper mode and exchange is Kalshi).

    In paper mode the StreamingTrader operates in REST-only mode
    (``ws_client=None``) since there is no real WebSocket endpoint.

    Args:
        config: Sibyl configuration (must include ``streaming`` section).
        strategy: Strategy name.
        domain: Domain plugin name.
        exchange: Exchange name.
        paper: Paper trading mode.
        config_path: The ``--config`` file, passed to :func:`create_live_trader`.

    Returns:
        A StreamingTrader ready for start() -> run() -> stop().
    """
    from sibyl.execution.streaming_trader import StreamingConfig as _StreamingConfig
    from sibyl.execution.streaming_trader import StreamingTrader

    trader = create_live_trader(
        config,
        strategy=strategy,
        domain=domain,
        exchange=exchange,
        paper=paper,
        config_path=config_path,
    )

    # Build StreamingConfig from schema
    scfg = config.streaming
    streaming_config = _StreamingConfig(
        enabled=scfg.enabled,
        poll_slowdown_factor=scfg.poll_slowdown_factor,
        max_signals_per_second=scfg.max_signals_per_second,
        subscribe_orderbook=scfg.subscribe_orderbook,
        reconnect_delay_seconds=scfg.reconnect_delay_seconds,
        max_reconnect_attempts=scfg.max_reconnect_attempts,
    )

    # Create WebSocket client for live Kalshi trading
    ws_client = None
    if not paper and exchange == "kalshi":
        try:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.websocket import KalshiWebSocket

            auth = KalshiAuth.from_env()
            ws_client = KalshiWebSocket(
                auth=auth,
                reconnect_delay_seconds=scfg.reconnect_delay_seconds,
                max_reconnect_attempts=scfg.max_reconnect_attempts,
            )
            logger.info("Created KalshiWebSocket for streaming trader")
        except Exception:
            logger.warning(
                "Failed to create KalshiWebSocket, streaming in REST-only mode",
                exc_info=True,
            )

    # Get price history tracker from the LiveTrader (if wired)
    price_history = getattr(trader, "_price_history", None)

    streaming_trader = StreamingTrader(
        live_trader=trader,
        ws_client=ws_client,
        config=streaming_config,
        price_history=price_history,
    )
    logger.info(
        "Created streaming trader (ws=%s, slowdown=%.1fx)",
        "active" if ws_client is not None else "REST-only",
        streaming_config.poll_slowdown_factor,
    )
    return streaming_trader


def _wire_economics_macro(
    registry: DomainRegistry,
    config: SibylConfig,
) -> None:
    """Load FRED macro data and inject into the economics plugin.

    Tries to load from existing parquet files (if ``sibyl fetch-data`` has
    been run).  Falls back to an async FRED fetch if no local data exists
    and ``FRED_API_KEY`` is set.
    """
    import pandas as pd

    plugin = registry._plugins.get("economics")
    if plugin is None:
        return

    from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES, MacroFetcher, scrub_secret
    from sibyl.domains.economics.features import ECONOMICS_FRED_SERIES

    # Combine crypto's macro series with economics-specific series
    all_series = list(dict.fromkeys(list(MACRO_SERIES) + ECONOMICS_FRED_SERIES))

    # Try loading from parquet first (shared data directory)
    econ_cfg = config.domains.get("economics")
    data_dir = "data/crypto"
    if econ_cfg and "data_dir" in econ_cfg.extra:
        data_dir = econ_cfg.extra["data_dir"]

    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    macro: dict[str, pd.DataFrame] = {}
    for series_id in all_series:
        df = store.load_macro(series_id)
        if not df.empty:
            macro[series_id] = df

    # If no local data, attempt a live FRED fetch
    fetch_error: str | None = None
    if not macro:
        import asyncio
        import os

        api_key = os.environ.get("FRED_API_KEY", "")
        if api_key:
            from sibyl.domains.crypto.data.schema import MacroPoint

            def _describe(exc: BaseException) -> str:
                # FRED authenticates by QUERY PARAMETER and httpx errors carry the request
                # URL, so no exception text reaches a log or the reason unscrubbed, and no
                # raw traceback is logged here: a traceback would carry the key too.
                return f"{type(exc).__name__}: {scrub_secret(str(exc), api_key)}"

            # Fetch AND close under ONE asyncio.run (#2341). The fetcher's httpx client
            # pools connections bound to the loop that opened them, so closing it in a
            # SECOND asyncio.run raised "Event loop is closed". The old except caught
            # that BEFORE the build/save loop, so every fetched series was discarded and
            # no parquet was saved: every restart repeated it.
            async def _fetch_and_close() -> dict[str, list[MacroPoint]]:
                fetcher = MacroFetcher()
                try:
                    return await fetcher.fetch_all()
                finally:
                    try:
                        await fetcher.close()
                    except Exception as exc:  # noqa: BLE001 — cleanup; the series are in hand
                        logger.debug("FRED fetcher close failed: %s", _describe(exc))

            raw: dict[str, list[MacroPoint]] = {}
            try:
                raw = asyncio.run(_fetch_and_close())
            except Exception as exc:  # noqa: BLE001 — fail-soft; the EMPTY warning names it
                fetch_error = _describe(exc)
                logger.warning("Failed to fetch FRED data for economics: %s", fetch_error)

            # Build and save PER SERIES, outside the fetch's try: a series that cannot be
            # built or saved never costs the others and is never reported as a failed
            # FETCH. A series that fails only to SAVE is still used this run.
            for sid, points in raw.items():
                if not points:
                    continue
                try:
                    macro[sid] = pd.DataFrame(
                        {
                            "timestamp": [p.timestamp for p in points],
                            "value": [p.value for p in points],
                        },
                    )
                    store.save_macro(sid, points)
                except Exception as exc:  # noqa: BLE001 — per series; the rest continue
                    logger.warning(
                        "FRED series %s for economics could not be built or saved: %s",
                        sid,
                        _describe(exc),
                    )
            if raw:
                logger.info("Fetched FRED macro data for economics: %d series", len(macro))

    if macro:
        if hasattr(plugin, "set_macro_data"):
            plugin.set_macro_data(macro)
        logger.info(
            "Loaded macro data for economics: %s",
            {k: len(v) for k, v in macro.items()},
        )
    else:
        # Loud, actionable warning instead of a silent no-op. With no macro the
        # economics model scores EVERY macro contract on all-NaN features → the
        # neutral 0.5/confidence-0 no-edge stub (no garbage trades, but a fully
        # dark book). Previously this branch logged nothing, so a missing
        # FRED_API_KEY / empty parquet was invisible.
        import os

        # The reason names what HAPPENED: a fetch that raised is not FRED answering with
        # nothing, and reporting it as "returned no series" sent the reader to FRED.
        if not os.environ.get("FRED_API_KEY"):
            reason = "FRED_API_KEY unset and no local macro parquet"
        elif fetch_error is not None:
            reason = f"FRED fetch FAILED ({fetch_error}) and no local macro parquet"
        else:
            reason = "FRED fetch returned no series and no local macro parquet"
        logger.warning(
            "economics macro is EMPTY (%s) under data_dir=%s — the economics "
            "model will score every macro contract at the neutral "
            "0.5/confidence-0 no-edge stub. Set FRED_API_KEY or run "
            "`sibyl fetch-data` to populate the macro parquet.",
            reason,
            data_dir,
        )


def _kalshi_results_detailed(
    contract_ids: list[str],
) -> tuple[dict[str, str | None], set[str]]:
    """Batch-fetch Kalshi's authoritative ``result``, keeping 404 distinguishable.

    One client, one event loop (the async client cannot cross asyncio.run
    boundaries). Returns ``(results, gone)``:

    * ``results`` — {contract_id: "yes"|"no"|None}; None = not finalized,
      rotated out, or unreachable. Same shape ``_kalshi_results_sync`` returns.
    * ``gone`` — the subset the API AUTHORITATIVELY 404'd (``ContractNotFoundError``).
      That is a positive statement ("Kalshi no longer knows this market"), unlike
      a transport error or an unresolved market, and it is the ONLY evidence on
      which a caller may declare a contract permanently unresolvable. Mirrors the
      reconciler's ``ApiFetchResult.checked`` discipline: a contract skipped by a
      transport failure was never verified missing, so it stays out of ``gone``.
      A whole-batch failure yields an EMPTY ``gone`` for the same reason.
    """
    import asyncio

    if not contract_ids:
        return {}, set()

    async def _run() -> tuple[dict[str, str | None], set[str]]:
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import ContractNotFoundError, KalshiClient

        client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
        out: dict[str, str | None] = {}
        gone: set[str] = set()
        try:
            for cid in contract_ids:
                try:
                    contract = await client.get_contract(cid)
                    r = (getattr(contract, "result", None) or "").lower()
                    out[cid] = r if r in ("yes", "no") else None
                except ContractNotFoundError:
                    out[cid] = None
                    gone.add(cid)
                except Exception:  # noqa: BLE001 — one bad contract never blanks the batch
                    out[cid] = None
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
        return out, gone

    try:
        return asyncio.run(_run())
    except Exception:  # noqa: BLE001
        return dict.fromkeys(contract_ids, None), set()


def _kalshi_results_sync(contract_ids: list[str]) -> dict[str, str | None]:
    """Batch-fetch Kalshi's authoritative ``result`` for settled contracts.

    Returns {contract_id: "yes"|"no"|None}; None = not finalized / aged-out
    (404) / unreachable. Caller decides the fallback. Callers that need to tell
    an authoritative 404 apart from "unreachable" use
    ``_kalshi_results_detailed`` instead.
    """
    return _kalshi_results_detailed(contract_ids)[0]


def _make_crypto_settler(price_service):
    """Create a settler callback that identifies expired crypto contracts.

    Returns a function: (position_ids: set[str]) -> list[tuple[str, bool]]
    where each tuple is (contract_id, favorable_outcome=did the contract settle
    YES). Settlement uses Kalshi's AUTHORITATIVE ``result`` — required for
    scalar-bracket (between) contracts, which a single spot-vs-strike test cannot
    resolve. Genuine tails (greater/less) fall back to spot-vs-bound only when
    Kalshi is unreachable; anything else is skipped if Kalshi can't be read.

    That makes it impossible to self-settle on a GUESSED GEOMETRY. It does not
    make the spot fallback infallible — a bad print from the price service
    during a Kalshi outage still settles wrongly, and this path has no second
    source to catch that.

    The EXPIRY gate reads the ticker string (``parse_expiry_fields``), which
    carries the settlement instant for the dated ticker forms (a generic
    ``KXBTC-WEEKLY-*`` has none and is skipped), so a contract the live scan
    never published still reaches the authoritative Kalshi lookup. The DIRECTION
    is a different matter: since #2283 it comes only from the venue's
    ``strike_type``, so the spot fallback runs for a verified ``greater``/``less``
    tail and for nothing else.
    """
    from datetime import UTC, datetime

    from sibyl.domains.crypto.parser import CryptoContractParser

    parser = CryptoContractParser()

    def _settle(position_ids: set[str], *, now: datetime | None = None) -> list[tuple[str, bool]]:
        # ``now`` is injectable for tests only; production calls pass nothing.
        # The expiry gate below is the one line here that must never open early
        # — a contract that is still open returns no `result` from Kalshi, and
        # an unresolved result falls through to the spot branch — but with a
        # wall-clock `now` it could only be tested by fixtures far past expiry,
        # so a gate moved by up to 22 hours went unnoticed by every test.
        now = datetime.now(UTC) if now is None else now
        # First pass: expired contracts + their (cache-aware) parsed geometry.
        expired: list[tuple[str, dict]] = []
        for cid in position_ids:
            labels = parser.parse_expiry_fields(cid)
            if labels is None:
                continue
            year = labels.get("expiry_year")
            month = labels.get("expiry_month")
            day = labels.get("expiry_day")
            if year is None or month is None or day is None:
                continue
            # Kalshi settles 5PM ET = 22:00 UTC (EST) / 21:00 UTC (EDT); 22:00 conservative.
            if now < datetime(year, month, day, 22, 0, tzinfo=UTC):
                continue  # not yet expired
            # Venue geometry when the live scan published it; the ticker's own
            # labels (no direction) otherwise.
            meta = parser.parse(cid)
            expired.append((cid, meta.extra if meta is not None else labels))

        if not expired:
            return []

        results = _kalshi_results_sync([cid for cid, _ in expired])
        settlements: list[tuple[str, bool]] = []
        for cid, extra in expired:
            res = results.get(cid)
            if res is not None:
                settlements.append((cid, res == "yes"))  # authoritative
                continue
            # Kalshi unreadable. Self-settling needs a DIRECTION, and the venue's
            # strike_type is the only source of one (#2283). A `between` bracket
            # cannot be settled by a single spot-vs-strike test, and a contract
            # the scan never published has no direction at all — skip both rather
            # than record an outcome derived from the ticker letter.
            if extra.get("strike_type") not in ("greater", "less"):
                continue
            asset = extra.get("asset", "")
            strike = extra.get("strike", 0)
            direction = extra.get("direction", "")
            prices = price_service.get_prices(asset, lookback_bars=1)
            if prices.empty:
                continue
            spot = float(prices["close"].iloc[-1])
            market_yes = spot > strike if direction == "above" else spot < strike
            settlements.append((cid, market_yes))

        return settlements

    return _settle


# Kalshi NHL ticker codes use 2-3 char team abbreviations that mostly
# match the nhl_games table. These four are the known divergences.
_NHL_KALSHI_TO_DB = {"TB": "TBL", "LA": "LAK", "NJ": "NJD", "SJ": "SJS"}


_NHL_FUTURES_TYPES = ("stanley_cup", "conference", "division")


def _make_nhl_settler(db=None):
    """Create a settler callback for expired NHL paper contracts.

    Resolves moneyline contracts against final scores in ``nhl_games`` and
    futures (Stanley Cup / conference / division) against Kalshi's authoritative
    finalized ``result``. Puck-line and total contracts are skipped for now —
    the parser handles them, but the database does not yet store enough detail
    to settle them mechanically without re-deriving spread/total math.

    Without the futures path, a won/lost Cup future settled on Kalshi sat on the
    paper book indefinitely: the trader re-emitted an un-fillable exit every
    cycle (LiquidityGate spread_too_wide on the 2¢/120%-spread dead market) and
    carried a "books don't balance" residual, so the domain never soaked.

    Returns a function: (position_ids: set[str]) -> list[tuple[str, bool]]
    where each tuple is (contract_id, favorable_outcome).
    """
    from sibyl.db import get_db
    from sibyl.domains.nhl.parser import NHLContractParser

    parser = NHLContractParser()
    database = db or get_db()

    def _kalshi_to_db(team: str) -> str:
        return _NHL_KALSHI_TO_DB.get(team, team)

    def _settle(position_ids: set[str]) -> list[tuple[str, bool]]:
        settlements: list[tuple[str, bool]] = []
        futures_cids: list[str] = []

        for cid in position_ids:
            meta = parser.parse(cid)
            if meta is None:
                continue
            if meta.contract_type in _NHL_FUTURES_TYPES:
                futures_cids.append(cid)
                continue
            if meta.contract_type != "moneyline":
                continue
            extra = meta.extra
            home_db = _kalshi_to_db(extra["home_team"])
            away_db = _kalshi_to_db(extra["away_team"])
            team_db = _kalshi_to_db(extra["team"])
            game_date = extra["game_date"]

            try:
                row = database.fetch_one(
                    "SELECT home_score, away_score, game_state FROM nhl_games "
                    "WHERE game_date = %s AND home_team = %s AND away_team = %s "
                    "LIMIT 1",
                    (game_date, home_db, away_db),
                )
            except Exception:
                logger.warning("nhl_settler query failed for %s", cid, exc_info=True)
                continue

            if row is None:
                continue
            home_score, away_score, state = row
            if state not in ("OFF", "FINAL") or home_score is None or away_score is None:
                continue
            if home_score == away_score:
                continue  # tie / unresolved score — let the next pass try again

            home_won = home_score > away_score
            team_won = (team_db == home_db and home_won) or (team_db == away_db and not home_won)
            settlements.append((cid, team_won))

        # Futures settle on Kalshi's authoritative finalized result (the
        # nhl_games score path can't resolve a season-long Cup/conference/
        # division market). None = not finalized / unreachable → leave on the
        # book for the next pass rather than guess.
        if futures_cids:
            results = _kalshi_results_sync(futures_cids)
            for cid, res in results.items():
                if res is not None:
                    settlements.append((cid, res == "yes"))

        return settlements

    return _settle


def _expected_economics_release_date(contract_type: str, year: int, month: int):
    """The settler's release gate; the schedule lives in the economics domain, so the
    live trader's universe filter reads the same dates (2026-10-10)."""
    from sibyl.domains.economics.release_calendar import expected_release_date

    return expected_release_date(contract_type, year, month)


# FOMC meeting dates (announcement-day = second day of two-day meeting).
# Source: federalreserve.gov/monetarypolicy/fomccalendars.htm. Update yearly.
# Used by the fed_decision settler to compare DFF before vs after the meeting.
_FOMC_MEETINGS: dict[int, list] = {}  # populated lazily inside _make_economics_settler


def _populate_fomc_meetings():
    """Hardcoded FOMC announcement dates.

    Source: federalreserve.gov/monetarypolicy/fomccalendars.htm.
    Update yearly when the Fed publishes the next year's calendar
    (typically ~6 months ahead). Add a new year here AND extend any
    upper-bound check below.
    """
    # The dates live in the economics domain (2026-10-10), so the live trader's
    # universe filter reads the same announcement days as this settler.
    from sibyl.domains.economics.release_calendar import FOMC_MEETINGS

    if 2026 in _FOMC_MEETINGS:
        return
    _FOMC_MEETINGS.update({year: list(days) for year, days in FOMC_MEETINGS.items()})


# Latest year for which FOMC dates are baked in. When a contract for a
# later year hits the settler, log a one-time warning per year so the
# annual-update cadence is loud rather than silent.
_FOMC_HORIZON_YEAR = 2028
_FOMC_WARNED_YEARS: set[int] = set()


def _fomc_meeting_for(year: int, month: int):
    """Return the FOMC announcement date for a given year/month, or None.

    Logs a warning the first time a contract for a year > _FOMC_HORIZON_YEAR
    arrives — stops the settler from silently skipping all future-year
    contracts when the calendar lapses.
    """
    _populate_fomc_meetings()
    if year > _FOMC_HORIZON_YEAR and year not in _FOMC_WARNED_YEARS:
        _FOMC_WARNED_YEARS.add(year)
        logger.warning(
            "FOMC calendar missing for year %d — "
            "extend _FOMC_MEETINGS in cli/factory.py from "
            "federalreserve.gov/monetarypolicy/fomccalendars.htm. "
            "All KXFEDDECISION-%dXXX contracts will skip until then.",
            year,
            year - 2000,
        )
    for d in _FOMC_MEETINGS.get(year, []):
        if d.month == month:
            return d
    return None


# ─── Reading ONE Fed decision off the DFF store (KXFEDDECISION + KXRATECUTCOUNT) ───
#
# Bounds in calendar days. DFF is FRED's 7-day daily effective-rate series (a row
# for every calendar day, weekends included), so once the store has caught up the
# row ON the effective date exists; the bounds only need to admit a skipped '.'
# row, never a hole that would hand the read a different event's print.
_FED_PRE_MAX_GAP_DAYS = 7  # the pre row must be dated within this many days BEFORE the meeting
_FED_POST_MAX_GAP_DAYS = 3  # the first row on/after the effective date must be this close to it
_FED_SETTLE_STALE_DAYS = 10  # still no effective-date print this long after → WARNING, not INFO
_FED_STATUS_RESOLVED = "resolved"
_FED_STATUS_PENDING = "pending"
_FED_STATUS_UNRESOLVABLE = "unresolvable"

#: The basis a DFF row's observation day is read on, and why it is declared here
#: rather than inherited (ADR-029).
#:
#: FRED publishes ``obs.date`` as a bare label — "2026-09-17", no zone, no clock.
#: This deployment's ingest chose UTC to carry it: ``macro_fetcher`` stamps
#: ``strptime(obs.date, "%Y-%m-%d").replace(tzinfo=UTC)``, and
#: ``MacroDataProvider._load_uncached`` then forces ``pd.to_datetime(..., utc=True)``
#: over whatever the parquet holds. So UTC is not a property of the venue — FRED
#: has no publication zone — it is OUR accounting choice at the ingest boundary,
#: which is precisely what ``INTERNAL_UTC`` means and ``VENUE_UTC`` would misstate.
#:
#: (``VENUE_UTC`` is behaviourally identical — both are ``_Rule(ZoneInfo("UTC"))``
#: — so no test can separate them. The choice is documentary, and this comment is
#: the documentation.)
_FED_OBS_BASIS = Basis.INTERNAL_UTC


def _observation_day(stamp: _dt.datetime) -> _dt.date:
    """The day a DFF store row was observed on, read on ONE named basis.

    This replaces two bare ``.date()`` calls. ``.date()`` on an AWARE datetime
    returns its LOCAL day and does not convert, so those two lines derived the
    observation day in *whatever zone the frame happened to carry* — the one basis
    ADR-029 names as never correct ("never by what the storage layer happens to
    use"). Today every production frame is UTC-aware, so the two spellings agree
    and nothing noticed; the rule was still wrong, and it is a settlement outcome
    and not a cosmetic one, because ``_FED_POST_MAX_GAP_DAYS`` is counted in whole
    days from this value. A row at 23:30 ET and a row at 00:30 ET on one ET day are
    two different UTC days, and the gate falls between them.

    A ZONELESS stamp is restored to ``UTC`` rather than refused, and that is a
    decision, not an oversight. ``civil_day`` raises on a naive instant — correctly,
    in general, because a naive day is unknowable. Here it is knowable: both
    producers of this frame write UTC (above), so a tz-naive frame is those same
    labels with the zone dropped by a lossy read, which is a shape this tree pins
    as supported (``MacroDataProvider._series_and_stamp``'s ``tz_localize(None)``
    branch, and ``test_it_handles_a_tz_naive_frame``). And a raise here is not a
    local failure: BOTH settler call sites catch ``Exception`` and return with no
    batch (``live_trader._settle_expired`` and ``_settle_open_forecasts``), so one
    naive row makes every id in the sweep a miss, and three sweeps dead-letter all
    45 open September rows until a daemon restart — round 2's transient-store
    defect exactly, through a new door. Restoring preserves the value the old
    ``.date()`` produced on this input; refusing would not.

    The restore names ``UTC`` literally rather than ``_FED_OBS_BASIS.value.zone``,
    and the two are deliberately independent: UTC is what the INGEST wrote, which
    stays true whatever basis this settler later chooses to READ on. Re-pointing
    the constant would then read naive and aware rows on the same basis from
    different zones — correct, but only as long as this sentence is read with it.
    (``pd.NaT`` is the one shape that reaches ``civil_day`` still naive —
    ``NaT.replace(tzinfo=UTC)`` is ``NaT`` — and would raise. It cannot arrive:
    ``NaT`` compares False against everything, so both provider lookups filter it
    out before returning. Measured 2026-09-11, panel round 5.)
    """
    from datetime import UTC

    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=UTC)
    return civil_day(stamp, _FED_OBS_BASIS)


def _read_fed_decision(macro: Any, meeting: Any) -> tuple[str, int | None, str]:
    """``(status, delta_bps, detail)`` for the FOMC decision announced on *meeting*.

    ``status`` is one of ``_FED_STATUS_RESOLVED`` / ``_FED_STATUS_PENDING`` /
    ``_FED_STATUS_UNRESOLVABLE`` (see ``SettlementBatch`` for what each means to
    the consumer); ``delta_bps`` is the policy move on the 25bp grid, set only
    when resolved; ``detail`` is the reason, for the log line.

    A PURE function of the store — ``today`` never enters, so the outcome cannot
    depend on the UTC/ET date the daemon happens to run on (the time-basis
    concern the PR #2162 panel raised): the same parquet contents always give the
    same answer.

    The two reads, and why each is what it is:

    * ``pre``: the newest observation at or before ``meeting - 1`` (the meeting-day
      row is itself pre-decision — the new target is effective the NEXT day, per
      the FOMC implementation note). Gated to lie strictly before the meeting and
      within ``_FED_PRE_MAX_GAP_DAYS`` of it, so a gappy store cannot compute a
      "move" across months (and a mutation of the pre lookup date is a test
      failure, not a silent drift — the panel found ``_pre_ts`` was read by no
      gate at all).
    * ``post``: the FIRST observation dated at or after ``effective = meeting + 1``,
      NOT the newest row ≤ today. FRED rows carry their OBSERVATION date however
      late they arrive (``macro_fetcher`` stamps ``obs.date``), so publication lag
      means the effective-day row does not exist YET — the correct response is to
      wait for that row, reported as PENDING. "Newest row ≤ today" instead
      admits whatever the store holds once any row clears the date: after a
      pause that is a later meeting's print or an intermeeting move, attributed
      to this meeting. The first row on/after ``effective`` is gated to lie within
      ``_FED_POST_MAX_GAP_DAYS`` of it for the same reason.

    The move is the RAW basis-point difference quantized to the nearest 25 —
    never each level rounded to the 25bp grid first. Rounding levels puts the
    decision boundary at x.625 / x.875, which is where the effective rate
    actually sits (EFFR trades a few bp under the top of its range: 3.62-3.63 in a
    3.50-3.75 range, ~3.87 after a 25bp hike), so a 1bp wobble across a hold read
    as a 25bp move (3.62→3.50, 3.63→3.75) and a real 24bp hike read as a hold
    (3.63→3.75, 3.87→3.75). Quantizing the DIFFERENCE puts the boundaries at
    ±12.5bp, ±37.5bp — where the rate never sits across one meeting absent a
    policy move. (Considered and rejected: refusing every sub-12.5bp move would
    refuse the modal hold, whose two prints differ by a basis point; settling from
    the announced target range is what the contract asks but needs a series the
    store does not ingest — DFEDTARU/L — a separate change.)
    """
    from datetime import timedelta

    from sibyl.domains.shared.macro_provider import MacroDataProvider

    effective = meeting + timedelta(days=1)
    # The effective-day row FIRST. While it does not exist the store has not
    # caught up to the decision — the meeting may still be ahead, or its print
    # unpublished — and nothing about the pre side can be judged yet either (the
    # row at meeting-1 may not have arrived). That is PENDING, whatever else. Only
    # once the store holds the effective-day row is a missing/gappy pre side a
    # HOLE rather than a lag.
    post_obs = MacroDataProvider.first_observation_on_or_after(macro, "DFF", effective)
    if post_obs is None:
        return (
            _FED_STATUS_PENDING,
            None,
            f"no DFF observation dated on/after the {effective} effective date yet — "
            "a 'hold' here would be the publication lag, not the Fed",
        )
    post_ts, post_val = post_obs
    post_day = _observation_day(post_ts)
    if (post_day - effective).days > _FED_POST_MAX_GAP_DAYS:
        return (
            _FED_STATUS_UNRESOLVABLE,
            None,
            f"first DFF observation on/after the {effective} effective date is {post_day}, "
            f"more than {_FED_POST_MAX_GAP_DAYS}d later — a hole in the store; that row "
            "may be a different event's print",
        )
    pre_obs = MacroDataProvider.latest_observation(macro, "DFF", meeting - timedelta(days=1))
    if pre_obs is None:
        return (
            _FED_STATUS_UNRESOLVABLE,
            None,
            f"no DFF observation at or before {meeting - timedelta(days=1)} although the "
            f"{post_day} post-decision row exists — a hole in the store",
        )
    pre_ts, pre_val = pre_obs
    pre_day = _observation_day(pre_ts)
    if not (pre_day < meeting):
        return (
            _FED_STATUS_UNRESOLVABLE,
            None,
            f"pre observation {pre_day} is not before the {meeting} meeting",
        )
    if (meeting - pre_day).days > _FED_PRE_MAX_GAP_DAYS:
        return (
            _FED_STATUS_UNRESOLVABLE,
            None,
            f"newest pre-meeting DFF observation is {pre_day}, more than "
            f"{_FED_PRE_MAX_GAP_DAYS}d before the {meeting} meeting — a hole in the store",
        )
    raw_bps = (post_val - pre_val) * 100.0
    # `round` is banker's rounding, so the tie-break ALTERNATES across the grid
    # (+12.5 → 0 but +37.5 → +50). Unreachable with real data, and the invariant is
    # the reason: FRED publishes DFF to 2 decimals, so raw_bps is a whole number of
    # basis points n, and n/25 = k + 0.5 would need n = 25k + 12.5 — no integer
    # solution. The closest approach to a tie is 0.02, twelve orders of magnitude
    # above float noise on these values. If DFF ever gains a third decimal, revisit.
    delta_bps = int(round(raw_bps / 25.0)) * 25
    return (
        _FED_STATUS_RESOLVED,
        delta_bps,
        f"pre {pre_day}={pre_val:.2f} post {post_day}={post_val:.2f} "
        f"raw {raw_bps:+.1f}bp → {delta_bps:+d}bp",
    )


def _make_economics_fred_reader():
    """OUR reading of an economics contract from FRED: the realized scalar, and the
    agreement check against the venue. It does NOT decide the outcome any more; the venue
    does (_make_economics_settler, 2026-10-14). Kept whole because its arithmetic is
    the realized value the ledger records and the cross-check that names a disagreement.

    Handles four contract types via MacroDataProvider's FRED parquet:
      * KXCPI-{YY}{MON}-T{strike}     — MoM% threshold (CPIAUCSL)
      * KXPAYROLLS-{YY}{MON}-T{N}     — absolute jobs-added threshold (PAYEMS)
      * KXFEDDECISION-{YY}{MON}-X{N}  — Fed rate-change category (DFF before/after)
      * KXRATECUTCOUNT-{YY}{MON}{DD}-T{N} — count of >=25bp Fed cuts via DFF
        before/after every FOMC meeting between today and the horizon day.

    Other types (KXFEDCOMBO, KXLCPIMAXYOY) are skipped — they need per-type
    semantics not blocking the flywheel. See TODOs in the dispatch loop below.
    (KXGDP settles too — annualized QoQ growth from GDPC1 levels; an earlier
    version of this docstring listed it as skipped.)

    KXFEDDECISION ticker convention (verified against live Kalshi titles
    2026-05-09): the parser's "digit × 25 = bps" docstring is misleading.
    Real Kalshi semantics are simpler — the digit IS basis points, with a
    `+1` convention for the ">N" outcome:
        H0  → "Hike rates by 0 bps"   (== Fed holds, delta_bps == 0)
        H25 → "Hike rates by 25 bps"  (delta == +25)
        H26 → "Hike rates by >25 bps" (delta > +25)
        C25 → "Cut rates by 25 bps"   (delta == -25)
        C26 → "Cut rates by >25 bps"  (delta < -25)
    The five outcomes are a mutually-exclusive partition of every meeting,
    so exactly one resolves YES per (year, month) event. The settler
    re-parses the contract_id directly to bypass parser.basis_points
    (which encodes the wrong interpretation).

    Returns a function: (position_ids: set[str]) -> list of
    (contract_id, favorable_outcome, realized_value) — the 3rd element is the
    TRUE observed scalar the outcome was decided from (Fed: delta in bps;
    rate_cuts: cut count; gdp: annualized QoQ growth %; cpi: MoM %; payrolls:
    jobs added in thousands; gdp/cpi/payrolls rounded to the precision the agency
    publishes, which is the value the venue settles on), mirroring the weather settler (ADR-021
    #52-weather). It lands on alpha_event_ledger.realized_value at settle and
    is what the economics ladder-CRPS scorer (E3 Phase B) scores against —
    the generic consumer reads it positionally and tolerates 2-tuples.
    """
    import math
    import re as _re

    _FED_RE = _re.compile(r"^KXFEDDECISION-(\d{2})([A-Z]{3})-([HCI])(\d+)$", _re.IGNORECASE)
    from datetime import UTC, datetime

    from sibyl.domains.economics.parser import EconomicsContractParser
    from sibyl.domains.economics.venue_terms import (
        published_cpi_change,
        published_value,
        venue_outcome,
    )
    from sibyl.domains.shared.macro_provider import MacroDataProvider

    parser = EconomicsContractParser()
    provider = MacroDataProvider()

    def _month_pair(macro, series_id: str, year: int, month: int) -> tuple[float, float] | None:
        """The data month's own observation and the month before it, or None.

        Exact months, read by their stamps (FRED stamps a monthly row at the month's
        start): a missing month, or a NaN in either, is None, never a neighbour.
        """
        from datetime import date

        import pandas as _pd

        df = (macro or {}).get(series_id)
        if df is None or df.empty:
            return None
        prev_year, prev_month = (year, month - 1) if month > 1 else (year - 1, 12)
        # Each row's day on the one named observation basis (_observation_day), never
        # the zone the frame carries; NaT has no day and matches nothing.
        stamps = df["timestamp"].map(lambda t: None if _pd.isna(t) else _observation_day(t))
        rows = []
        for y, m in ((year, month), (prev_year, prev_month)):
            hit = df.loc[stamps == date(y, m, 1), "value"]
            if len(hit) != 1 or _pd.isna(hit.iloc[0]):
                return None
            rows.append(float(hit.iloc[0]))
        return rows[0], rows[1]

    def _series_has_data_for_month(macro, series_id: str, year: int, month: int) -> bool:
        """Confirm FRED parquet has a data point dated >= the data month start.

        Critical guard: latest_value silently returns the most-recent value
        at-or-before the as_of date, which for stale parquet data means we'd
        settle the contract using the WRONG month's value. Refusing to settle
        when the series doesn't extend through the data month avoids that.
        """
        from datetime import date

        df = (macro or {}).get(series_id)
        if df is None or df.empty:
            return False
        target = date(year, month, 1)
        latest_ts = df["timestamp"].iloc[-1]
        # The same named basis as _month_pair, so the guard and the read agree on a day.
        return cast(bool, _observation_day(latest_ts) >= target)

    # Once-per-day-per-(meeting, status) log stamps for the Fed reads: 45 open
    # rows at a 60s poll would otherwise print 45 lines a minute while waiting
    # (spam when it does not matter, and the one line that does matter — the
    # store never catching up — buried in it).
    _fed_log_stamp: dict[tuple[Any, str], Any] = {}
    # Absent-calendar refusals, once per (contract, year) per settler. The forecast
    # sweep self-silences via dead-letter after 3 misses, but the traded path has no
    # miss accounting and would otherwise warn every 60s forever (round 3: Kimi).
    _calendar_refusals: set[tuple[str, int]] = set()

    def _log_fed_read(cid: str, meeting: Any, status: str, detail: str, today: Any) -> None:
        from datetime import timedelta

        key = (meeting, status)
        if _fed_log_stamp.get(key) == today:
            return
        _fed_log_stamp[key] = today
        if status == _FED_STATUS_RESOLVED:
            logger.info("economics_settler: %s FOMC %s read: %s", cid, meeting, detail)
        elif status == _FED_STATUS_PENDING and today < meeting + timedelta(days=1):
            # Trivially pending — the meeting is still ahead (or was today). Not news.
            logger.debug("economics_settler: %s pending, FOMC %s not yet effective", cid, meeting)
        elif status == _FED_STATUS_PENDING and today > meeting + timedelta(
            days=_FED_SETTLE_STALE_DAYS
        ):
            logger.warning(
                "economics_settler: %s STILL pending %dd after the %s FOMC — %s. The DFF "
                "ingest has not caught up; check sibyl-macro ingest / FRED before this "
                "becomes 'never settled'",
                cid,
                (today - meeting).days,
                meeting,
                detail,
            )
        elif status == _FED_STATUS_PENDING:
            logger.info("economics_settler: %s pending (FOMC %s): %s", cid, meeting, detail)
        else:
            logger.warning(
                "economics_settler: %s UNRESOLVABLE from the current store (FOMC %s): %s",
                cid,
                meeting,
                detail,
            )

    def _settle(position_ids: set[str]) -> SettlementBatch:
        from datetime import date

        settlements = SettlementBatch()
        # Contract ids whose truth does not exist YET (release date ahead, FOMC
        # print not published, horizon not passed): reported so the forecast sweep
        # retries them instead of counting them toward dead-letter.
        pending: set[str] = set()
        today = datetime.now(UTC).date()
        macro = None  # lazy-load on first matching contract

        def _finish() -> SettlementBatch:
            settlements.pending = frozenset(pending)
            return settlements

        def _abandon_sweep() -> SettlementBatch:
            """Give up this sweep because the STORE could not be read.

            A macro-load failure is a fact about the parquet — a deploy replacing
            the file, an ingest lock, a disk hiccup — not about any contract, so
            no contract may be judged on it. This used to `return _finish()` with
            whatever had accumulated, leaving every id the loop had not yet
            reached in neither the list nor `pending`: a MISS. At
            `_FORECAST_DEAD_LETTER_MISSES = 3` and the economics daemon's 60s
            poll, three consecutive minutes of parquet trouble dead-lettered all
            45 open September rows until someone restarted the daemon — PR #2162
            round 1's outcome ("never settled until restart") through a side
            door, on a routine event (round 2: Grok, Kimi, GLM).

            Everything not already settled is reported PENDING. That is
            deliberately over-broad — an unparseable id gets its dead-letter
            deferred too — but only for as long as the store is unreadable;
            normal accounting resumes on the first sweep that loads.
            """
            pending.update(position_ids - {str(item[0]) for item in settlements})
            return _finish()

        for cid in position_ids:
            # ─── KXFEDDECISION: re-parse directly (parser.basis_points is wrong) ───
            fm = _FED_RE.match(cid)
            if fm:
                yy, mon_str, letter, digit_str = (
                    fm.group(1),
                    fm.group(2).upper(),
                    fm.group(3).upper(),
                    fm.group(4),
                )
                year = 2000 + int(yy)
                # Reuse the parser's month map by parsing a dummy moneyline-style date.
                month_map = {
                    "JAN": 1,
                    "FEB": 2,
                    "MAR": 3,
                    "APR": 4,
                    "MAY": 5,
                    "JUN": 6,
                    "JUL": 7,
                    "AUG": 8,
                    "SEP": 9,
                    "OCT": 10,
                    "NOV": 11,
                    "DEC": 12,
                }
                month = month_map.get(mon_str)
                digit = int(digit_str)
                meeting = _fomc_meeting_for(year, month) if month else None
                if meeting is None:
                    continue

                if macro is None:
                    try:
                        macro = provider.load()
                    except Exception:
                        logger.warning("economics_settler: macro load failed", exc_info=True)
                        return _abandon_sweep()

                # Gate on the DATA, not on a calendar offset.
                #
                # This used to open at `today >= meeting + 2 days`, on the comment
                # "DFF settles to new target by then". It does not. A new target is
                # effective the day AFTER the announcement, the New York Fed
                # publishes EFFR a business day late, and FRED's own store lags
                # further — measured on the live macro store, 5 days.
                #
                # So at meeting+2 the newest DFF row available is from BEFORE the
                # decision, and `latest_value` (at-or-before) silently returned it
                # for BOTH sides. Measured across every 2026 meeting with the store
                # truncated to its real lag: pre and post resolved to the same
                # pre-decision row every time, delta_bps was 0 every time, and every
                # KXFEDDECISION contract settled "the Fed held" — with no error, no
                # NaN and no warning — regardless of what the Fed actually did.
                #
                # `_read_fed_decision` waits for the effective-day row itself and
                # reports PENDING until it exists; the sweep retries a pending id
                # every cycle and never dead-letters it. Waiting is recoverable;
                # writing a fabricated "held" into the append-only ledger is not.
                status, delta, detail = _read_fed_decision(macro, meeting)
                _log_fed_read(cid, meeting, status, detail, today)
                if status == _FED_STATUS_PENDING:
                    pending.add(cid)
                    continue
                if status != _FED_STATUS_RESOLVED or delta is None:
                    continue  # unresolvable from this store: counts toward dead-letter
                delta_bps = delta

                # Map (letter, digit) → outcome match
                # H0 = hold (delta == 0); H25 = +25 exact; H26 = >+25;
                # C25 = -25 exact;       C26 = <-25.
                if digit == 0:
                    outcome_yes = delta_bps == 0
                elif digit % 25 == 0:  # exact match: 25, 50, 75, ...
                    sign = +1 if letter in ("H", "I") else -1
                    outcome_yes = delta_bps == sign * digit
                else:  # ">N" pattern: 26, 51, 76 ...  (digit-1 is the threshold)
                    threshold = digit - 1
                    if letter in ("H", "I"):
                        outcome_yes = delta_bps > threshold
                    else:
                        outcome_yes = delta_bps < -threshold

                settlements.append((cid, outcome_yes, float(delta_bps)))
                continue

            # ─── KXCPI / KXPAYROLLS / KXRATECUTCOUNT via parser ───
            meta = parser.parse(cid)
            if meta is None:
                continue
            ctype = meta.contract_type
            # TODO(stream-N): handle KXFEDCOMBO/KXLCPIMAXYOY — see plan
            if ctype not in ("cpi", "payrolls", "rate_cuts", "gdp"):
                continue

            extra = meta.extra
            year = extra.get("year")
            month = extra.get("month")
            direction = extra.get("direction", "above")
            threshold = extra.get("threshold")
            if year is None or month is None or threshold is None:
                continue

            # ─── KXRATECUTCOUNT: count >=25bp DFF cuts across FOMC meetings ───
            if ctype == "rate_cuts":
                horizon_day = extra.get("day")
                if horizon_day is None:
                    continue
                try:
                    horizon = date(year, month, horizon_day)
                except ValueError:
                    continue
                # Only settle once the horizon has passed (otherwise we'd
                # under-count cuts that happen after `today` but before
                # the contract's resolution date). A horizon still ahead is a
                # calendar fact that WILL pass: pending, not a miss.
                if today < horizon:
                    pending.add(cid)
                    continue

                # Trip the calendar-lapsed warning (no-op when horizon year
                # is already populated). Returns a single meeting or None.
                _fomc_meeting_for(year, month)
                _populate_fomc_meetings()
                # Predicate on the YEAR MAP, never on the horizon-filtered list.
                # `_FOMC_MEETINGS` is populated only through `_FOMC_HORIZON_YEAR`, so
                # a contract for a later year used to skip the meeting loop entirely,
                # leave `blocked` None, and settle `cut_count = 0` — a fabricated
                # "fewer than N cuts" computed from no data at all, into the
                # append-only ledger (round 2: Kimi). Refuse that: waiting cannot fix
                # a static table, and `_fomc_meeting_for` above has already named the
                # file to edit.
                #
                # But an empty FILTERED list is a different thing and must still
                # settle: a populated year whose first meeting falls after the
                # horizon (`KXRATECUTCOUNT-26JAN15-*` — the first 2026 meeting is
                # Jan 28) has provably had zero cuts by then, and the calendar's own
                # presence is the evidence. Round 3 caught this fold refusing it —
                # a deterministic refusal, so it would re-dead-letter after every
                # restart and the row would never settle (Gemini, Grok, DeepSeek,
                # GLM, Kimi, Mistral).
                if not _FOMC_MEETINGS.get(year):
                    if (cid, year) not in _calendar_refusals:
                        _calendar_refusals.add((cid, year))
                        logger.warning(
                            "economics_settler: %s — NO FOMC meetings on record for %d "
                            "at all; refusing to settle a cut count from an absent "
                            "calendar. Extend _FOMC_MEETINGS in cli/factory.py from "
                            "federalreserve.gov/monetarypolicy/fomccalendars.htm",
                            cid,
                            year,
                        )
                    continue
                meetings = [d for d in _FOMC_MEETINGS.get(year, []) if d <= horizon]

                if macro is None:
                    try:
                        macro = provider.load()
                    except Exception:
                        logger.warning("economics_settler: macro load failed", exc_info=True)
                        return _abandon_sweep()

                # Every meeting inside the horizon is read the SAME way as a
                # KXFEDDECISION contract (`_read_fed_decision`): the effective-day
                # row, waited for. This block used to read `latest_value` at
                # meeting-1 and meeting+2 — the identical publication-lag defect
                # (both sides the same pre-decision row, delta 0), so every cut
                # count was computed from pre-decision data. One meeting still
                # pending makes the whole count pending; one unresolvable makes it
                # unresolvable — a partial count is a wrong count.
                cut_count = 0
                blocked: str | None = None
                for meeting in meetings:
                    status, delta, detail = _read_fed_decision(macro, meeting)
                    _log_fed_read(cid, meeting, status, detail, today)
                    if status != _FED_STATUS_RESOLVED or delta is None:
                        blocked = status
                        break
                    if delta < 0:
                        # 50bp cut counts as 2, 75bp as 3, etc.
                        cut_count += (-delta) // 25

                if blocked == _FED_STATUS_PENDING:
                    pending.add(cid)
                    continue
                if blocked is not None:
                    continue

                # The venue lists every -T{N} as "Exactly N cuts" (strike_type
                # `between`, floor = cap = N), never "N or more" (venue_terms).
                outcome_yes = venue_outcome(ctype, direction, threshold, float(cut_count))
                settlements.append((cid, outcome_yes, float(cut_count)))
                continue

            release_date = _expected_economics_release_date(ctype, year, month)
            if release_date is None:
                continue
            if today < release_date:
                pending.add(cid)  # not yet released — the calendar will get there
                continue

            if macro is None:
                try:
                    macro = provider.load()
                except Exception:
                    logger.warning("economics_settler: macro load failed", exc_info=True)
                    return _abandon_sweep()

            # ─── KXGDP: annualized QoQ real GDP growth from GDPC1 levels ───
            if ctype == "gdp":
                import pandas as _pd

                quarter = extra.get("quarter")
                if quarter is None:
                    continue
                # GDPC1 rows are stamped at QUARTER START (Q2-2026 -> 2026-04-01);
                # meta's month is the quarter END (quarter*3), so the data-presence
                # guard must key the start month or the branch never settles.
                qstart = date(year, (quarter - 1) * 3 + 1, 1)
                df = (macro or {}).get("GDPC1")
                if df is None or df.empty:
                    continue
                # Positional end-to-end (panel hardening): label-based get_loc
                # returns a slice on duplicate stamps (vintage-bearing parquet)
                # and would crash the in-process settler; sort + mask instead.
                df = df.sort_values("timestamp").reset_index(drop=True)
                mask = (df["timestamp"].dt.date == qstart).to_numpy().nonzero()[0]
                if mask.size == 0:
                    pending.add(cid)  # BEA advance estimate not in the parquet yet
                    continue
                pos = int(mask[0])
                if pos == 0:
                    continue  # no prior quarter to grow from
                # The prior ROW must be the prior QUARTER — a gapped series
                # would otherwise compute growth across the gap.
                prev_qstart = date(
                    year if quarter > 1 else year - 1,
                    ((quarter - 2) % 4) * 3 + 1,
                    1,
                )
                if df["timestamp"].iloc[pos - 1].date() != prev_qstart:
                    continue
                gdp_curr_raw = df["value"].iloc[pos]
                gdp_prev_raw = df["value"].iloc[pos - 1]
                # float(NaN) does NOT raise — it silently flows into the
                # comparison and settles NO. Never guess on missing data.
                if _pd.isna(gdp_curr_raw) or _pd.isna(gdp_prev_raw):
                    continue
                gdp_curr, gdp_prev = float(gdp_curr_raw), float(gdp_prev_raw)
                # An invalid LEVEL decides nothing. GDPC1 is finite and positive; an inf
                # prior quarter gives a finite -100.0 growth, inf/inf gives NaN, and a
                # zero or negative current level gives -100.0 or a sign-erased 0.0.
                if not (math.isfinite(gdp_curr) and math.isfinite(gdp_prev)):
                    continue
                if gdp_prev <= 0 or gdp_curr <= 0:
                    continue
                # Headline BEA convention: annualized quarter-over-quarter %.
                # The venue settles on the one-decimal published value, strictly
                # (venue_terms): KXGDP-26JUL30-T1.5 printed 1.5 and settled NO.
                actual = published_value(ctype, ((gdp_curr / gdp_prev) ** 4 - 1.0) * 100.0)
                if not math.isfinite(actual):
                    continue  # an inf ratio or a x100 overflow: never settle on it
                outcome_yes = venue_outcome(ctype, direction, threshold, actual)
                settlements.append((cid, outcome_yes, actual))
                continue

            series_id = "PAYEMS" if ctype == "payrolls" else "CPIAUCSL"
            if not _series_has_data_for_month(macro, series_id, year, month):
                pending.add(cid)  # parquet stale — wait for daily ingest to refresh
                continue
            # Read the DATA month's own row and the month before it, never "the latest
            # as of the release date": FRED stamps a monthly observation at its month's
            # start, so a read as of the release returns the NEXT month's row once it
            # exists, and a settle that waits for the venue's verdict can run after it
            # does (#2540 panel: KXCPI-26SEP read 1.0% from October's row). And a MISSING
            # month (BLS skipped October 2025's CPI in the shutdown) must yield nothing,
            # not the neighbour's change: the guard above only proves a LATER row exists.
            pair = _month_pair(macro, series_id, year, month)
            if pair is None:
                continue
            curr, prev = pair

            if ctype == "payrolls":
                # Strike is in thousands of jobs ADDED (MoM change), per
                # Kalshi convention. PAYEMS is total nonfarm payrolls in
                # thousands; change over 1 observation == jobs added.
                actual = curr - prev

            else:  # cpi
                # MoM% = (curr - prev) / prev * 100
                if prev == 0:
                    continue
                # On CPIAUCSL's three-decimal indexes, in Decimal: a float quotient
                # can land a hair under a published tie (venue_terms).
                actual = published_cpi_change(curr, prev)

            # Strict, on the published value: CPI single-decimal, payrolls whole
            # thousands (venue_terms).
            actual = published_value(ctype, float(actual))
            if not math.isfinite(actual):
                continue  # a NaN compares False: it would settle NO on no data
            outcome_yes = venue_outcome(ctype, direction, threshold, actual)
            settlements.append((cid, outcome_yes, actual))

        return _finish()

    return _settle


def _make_economics_settler(
    db=None,
    *,
    now_fn: Callable[[], _dt.datetime] | None = None,
    verdicts_fn: Callable[[list[str]], Any] | None = None,
):
    """Settler for paper economics contracts. THE OUTCOME IS THE VENUE'S, NOT OURS.

    Each contract settles on Kalshi's own verdict, captured into venue_determination
    by the economics sweep since #2538, under the one finality policy weather uses
    (reality.determination_store.settleable: a finalized verdict at once, a
    determined-only one after UNFINALIZED_MAX_WAIT, never one under review). FRED
    no longer decides anything. Before this, the settler compared FRED's latest vintage
    with our reading of the strike, and KXGDP-26JUL30-T1.5 settled YES here where the
    venue finalized NO (expiration_value 1.5; #2533). Terms (#2533) fixed the rule; this
    takes the verdict, which also settles on the venue's first print rather than a
    revised vintage.

    The FRED reader (_make_economics_fred_reader) still runs every sweep, for two
    things only: the realized scalar the ledger records (the 3rd element; None when FRED
    has not caught up), and the agreement check, a WARNING whenever our reading and the
    venue's verdict disagree.

    No verdict yet is PENDING, never guessed, until VENUE_SETTLEMENT_BOUND past the
    end of the contract's resolution day (release_calendar.resolution_date: the day
    by which its outcome is certainly known). Past that bound it is neither settled nor
    pending, so the sweep's dead-letter accounting sees it; a contract with no
    resolution day (unparseable, an unknown type) is unresolvable at once. A failed
    verdict lookup holds EVERY id pending: the verdict was not read, so nothing was
    learned. A venue "last fair price" settle goes to fractional, as for weather.

    Returns a SettlementBatch of (contract_id, outcome, realized, settle_reason).
    """
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.economics.parser import EconomicsContractParser
    from sibyl.domains.economics.release_calendar import resolution_date
    from sibyl.reality.determination_store import (
        past_venue_settlement_bound,
        settleable,
        venue_verdicts,
    )

    fred = _make_economics_fred_reader()
    parser = EconomicsContractParser()

    def _read_verdicts(tickers: list[str]) -> Any:
        if verdicts_fn is not None:
            return verdicts_fn(tickers)
        return venue_verdicts(tickers, domain="economics", db=db)

    def _now() -> _dt.datetime:
        return now_fn() if now_fn is not None else datetime.now(UTC)

    # Once per contract per settler: a contract waits for weeks on an hourly sweep.
    _disagreement_logged: set[str] = set()
    _unusable_logged: set[str] = set()

    def _settle(position_ids: set[str]) -> SettlementBatch:
        ids = sorted({str(c) for c in position_ids})
        if not ids:
            return SettlementBatch()
        swept_at = _now()
        verdicts = _read_verdicts(ids)
        if verdicts.lookup_failed:
            logger.warning(
                "economics_settler: the venue verdict lookup failed; %d contract(s) held "
                "pending (nothing was learned)",
                len(ids),
            )
            return SettlementBatch(pending=ids)
        try:
            ours = fred(set(ids))
        except Exception:
            # Our reading is only the realized scalar and the cross-check; a failure
            # must not block a verdict the venue has given.
            logger.warning("economics_settler: the FRED reader raised", exc_info=True)
            ours = SettlementBatch()
        ours_by_cid = {str(item[0]): item for item in ours}

        settlements: list[tuple[str, bool, float | None, str]] = []
        pending: set[str] = set()
        fractional: dict[str, int] = {}
        for cid in ids:
            decision = settleable(verdicts, cid, now=swept_at)
            if decision is not None:
                outcome, settle_reason = decision
                mine = ours_by_cid.get(cid)
                realized = None
                if mine is not None and len(mine) > 2 and mine[2] is not None:
                    realized = float(mine[2])
                if mine is not None and bool(mine[1]) is not outcome:
                    if cid not in _disagreement_logged:
                        _disagreement_logged.add(cid)
                        logger.warning(
                            "economics_settler: %s — the venue settled %s; our FRED "
                            "reading says %s (realized %s). The venue's verdict stands.",
                            cid,
                            "YES" if outcome else "NO",
                            "YES" if mine[1] else "NO",
                            realized,
                        )
                settlements.append((cid, outcome, realized, settle_reason))
                continue
            if cid in verdicts.fractional:
                fractional[cid] = verdicts.fractional[cid]
                continue
            if (
                cid in verdicts.contradictory or cid in verdicts.unreadable
            ) and cid not in _unusable_logged:
                # The venue answered, but not in a way anything may settle on: say so
                # once, rather than wait silently for the bound (#2540 panel).
                _unusable_logged.add(cid)
                logger.warning(
                    "economics_settler: %s — the venue's captures are %s; held until the "
                    "bound, never settled on a guess",
                    cid,
                    "contradictory" if cid in verdicts.contradictory else "unreadable",
                )
            meta = parser.parse(cid)
            day = resolution_date(meta.contract_type, meta.extra) if meta is not None else None
            if day is None:
                continue  # no day to wait to: unresolvable, not pending
            day_end = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
            if past_venue_settlement_bound(day_end, swept_at) is False:
                pending.add(cid)
        return SettlementBatch(settlements, pending=pending, fractional=fractional)

    return _settle


# Kalshi MLB ticker codes mostly match the mlb_games TEAM_MAP from
# domains/mlb/data/fetcher.py. No known divergences today; the placeholder
# stays so adding a one-line override is the same pattern as NHL.
# Kalshi ticker codes → mlb_games Baseball-Reference-style codes. Only the
# ~8 divergent franchises need entries — _kalshi_to_db falls back to
# identity for the 22 teams whose codes already match. AZ/KC/SF/SD verified
# from live ledger tickers (2026-07-12); TB/WSH/ATH/CHW are Kalshi's
# published convention, mapped defensively (an unused key is harmless, a
# missing one is a position that NEVER settles — the silent-zombie class
# behind the 2026-07-06..12 measurement freeze, ADR-025 follow-up).
_MLB_KALSHI_TO_DB: dict[str, str] = {
    "AZ": "ARI",
    "ATH": "OAK",
    "CHW": "CWS",
    "KC": "KCR",
    "SD": "SDP",
    "SF": "SFG",
    "TB": "TBR",
    "WSH": "WSN",
}


def _make_mlb_settler(db=None):
    """Create a settler callback for expired MLB paper contracts.

    Resolves per-game moneyline contracts (KXMLBGAME-...) against final
    scores in ``mlb_games``. Spread/total + futures (World Series,
    pennant, division) are skipped — they need bracket / season-state
    machinery this V1 cut doesn't provide.

    Returns a function: (position_ids: set[str]) -> list[tuple[str, bool]].
    """
    from sibyl.db import get_db
    from sibyl.domains.mlb.parser import MLBContractParser

    parser = MLBContractParser()
    database = db or get_db()

    def _kalshi_to_db(team: str) -> str:
        return _MLB_KALSHI_TO_DB.get(team, team)

    def _settle(position_ids: set[str]) -> list[tuple[str, bool]]:
        from datetime import UTC as _UTC
        from datetime import date as _date
        from datetime import datetime as _datetime
        from datetime import timedelta as _timedelta

        settlements: list[tuple[str, bool]] = []
        n = {"attempted": 0, "parsed": 0, "matched": 0, "final": 0, "ambiguous": 0}
        # Kalshi-fallback pool: contracts the DB path cannot resolve (split
        # doubleheaders, unmatched games, mapping defects) whose game is old
        # enough that Kalshi has CERTAINLY settled the market. Kalshi's
        # ``result`` is authoritative for the contract regardless of our
        # parse, so this is safe even for the defect classes — but only past
        # the grace window, so an in-flight game is never queried.
        _stale_cutoff = _datetime.now(_UTC).date() - _timedelta(days=2)
        kalshi_fallback: list[str] = []

        def _stale(game_date_raw) -> bool:
            try:
                d = (
                    game_date_raw
                    if isinstance(game_date_raw, _date)
                    else _date.fromisoformat(str(game_date_raw))
                )
            except (TypeError, ValueError):
                return False
            return d <= _stale_cutoff

        for cid in position_ids:
            n["attempted"] += 1
            try:
                meta = parser.parse(cid)
                if meta is None or meta.contract_type != "win":
                    continue
                extra = meta.extra
                # Only KXMLBGAME contracts carry game_date + home/away; the
                # legacy KXMLB-{YY}-WIN-{TEAM} form lacks the date, so we
                # cannot mechanically resolve which game just settled.
                game_date = extra.get("game_date")
                home_raw = extra.get("home_team")
                away_raw = extra.get("away_team")
                team_raw = extra.get("team")
                if not game_date or not home_raw or not away_raw or not team_raw:
                    continue
                n["parsed"] += 1

                home_db = _kalshi_to_db(home_raw)
                away_db = _kalshi_to_db(away_raw)
                team_db = _kalshi_to_db(team_raw)
                if team_db not in (home_db, away_db):
                    # A mapping/parse defect must never default to a LOSS
                    # settlement (team_won would evaluate False).
                    logger.warning(
                        "mlb settler: contract team %s not in matchup %s@%s for %s",
                        team_db,
                        away_db,
                        home_db,
                        cid,
                    )
                    if _stale(game_date):
                        kalshi_fallback.append(cid)
                    continue

                # Exact-date match on the LOCAL day. Both sides are the game's
                # local calendar day: KXMLBGAME tickers encode first pitch in ET
                # (parser.py:38, :96 — "ET, NOT UTC"; the UTC instant is the
                # separate extra["game_start_utc"]), and mlb_games.game_date is
                # statsapi's officialDate, written by both the R ingest and
                # fetcher.py. Measured over 40,278 statsapi records 2010-2026,
                # officialDate equals the ET civil date of first pitch for 40,229
                # (99.88%); the 49 exceptions are suspended games resumed on a
                # later date, whose ticker still carries the original ET day.
                #
                # This comment previously read "tickers encode the game start in
                # UTC ... identical by construction". BOTH halves were wrong: the
                # parser has always been ET, and mlb_games.game_date was the UTC
                # day until #2159. They were not identical — they differed by one
                # day for every game starting at or after 20:00 ET, which is how a
                # shifted row settled against the PREVIOUS night's game. Measured
                # against statsapi: 12,294 of 39,855 rows disagree with
                # officialDate, of which 12,151 are exactly this UTC-day artifact;
                # the other 143 are stale reschedules in seasons the nightly job
                # no longer touches, a different defect with the same symptom.
                #
                # A date WINDOW here would import wrong-game vectors from
                # consecutive-day series (panel round 2026-07-12), so the match
                # stays exact.
                #
                # NOTE (#2159): the nightly ingest rewrites the CURRENT season
                # only, so rows for seasons <= 2025 still hold the UTC day until
                # an explicit backfill. This join is unaffected — it settles
                # current-season contracts — but a multi-season reader is not.
                rows = database.fetch_all(
                    "SELECT home_score, away_score, status FROM mlb_games "
                    "WHERE game_date = %s AND home_team = %s AND away_team = %s",
                    (game_date, home_db, away_db),
                )
                if not rows:
                    if _stale(game_date):
                        kalshi_fallback.append(cid)
                    continue
                n["matched"] += 1

                # Doubleheader safety: with >1 candidate row settle only
                # when EVERY game is Final AND all outcomes agree (a WIN
                # contract pays identically then). Any non-Final sibling
                # could be the contract's game — wait for it.
                if len(rows) > 1 and not all(
                    st == "Final" and hs is not None and as_ is not None for hs, as_, st in rows
                ):
                    if _stale(game_date):
                        kalshi_fallback.append(cid)
                    continue
                finals = [
                    (int(hs), int(as_))
                    for hs, as_, st in rows
                    if st == "Final" and hs is not None and as_ is not None and int(hs) != int(as_)
                ]
                if not finals:
                    if _stale(game_date):
                        kalshi_fallback.append(cid)
                    continue
                n["final"] += 1
                outcomes = {hs > as_ for hs, as_ in finals}
                if len(outcomes) > 1:
                    # Doubleheader split — the two games disagree and the
                    # date+teams key cannot say which one this contract is.
                    # Never guess from the DB; a stale hold goes to the
                    # Kalshi-authoritative fallback below instead.
                    n["ambiguous"] += 1
                    logger.warning(
                        "mlb settler: ambiguous doubleheader outcomes for %s — holding",
                        cid,
                    )
                    if _stale(game_date):
                        kalshi_fallback.append(cid)
                    continue

                home_won = outcomes.pop()
                team_won = (team_db == home_db and home_won) or (
                    team_db == away_db and not home_won
                )
                settlements.append((cid, team_won))
            except Exception:
                logger.warning("mlb_settler query failed for %s", cid, exc_info=True)
                continue

        # Kalshi-authoritative fallback for stale unresolvable holds
        # (2026-07-12 follow-up): the exchange's own ``result`` settles what
        # the DB path structurally cannot — a split doubleheader (which twin
        # is this contract?), a game missing from mlb_games, or a team-code
        # defect. Fail-soft: unreadable Kalshi (no creds / network / aged-out
        # market) leaves the position held, exactly as before.
        n_fallback_resolved = 0
        if kalshi_fallback:
            results = _kalshi_results_sync(kalshi_fallback)
            for cid, res in results.items():
                if res in ("yes", "no"):
                    settlements.append((cid, res == "yes"))
                    n_fallback_resolved += 1
            logger.info(
                "mlb settler: kalshi fallback resolved %d/%d stale holds",
                n_fallback_resolved,
                len(kalshi_fallback),
            )

        if n["attempted"]:
            # One aggregate line per sweep — the 2026-07-06..12 freeze was
            # invisible because every per-contract miss was a bare continue.
            logger.info(
                "mlb settler: attempted=%d parsed=%d matched=%d final=%d ambiguous=%d "
                "kalshi_fallback=%d settled=%d",
                n["attempted"],
                n["parsed"],
                n["matched"],
                n["final"],
                n["ambiguous"],
                n_fallback_resolved,
                len(settlements),
            )
        return settlements

    return _settle


# The games table uses nflreadr codes ('LA' for the Rams, not LAR).
# Kalshi codes are unverified off-season — .get(team, team) fails safe:
# a no-match skips (stays unsettled), never mis-settles.
_NFL_KALSHI_TO_DB = {"LAR": "LA", "JAC": "JAX", "WSH": "WAS"}

# Per-pass cap on the NFL Kalshi-authoritative fallback batch.
# ``_kalshi_results_detailed`` issues ONE serial HTTP GET per contract, and an NFL
# book holds season-scoped markets in bulk (32 Super Bowl legs + 32 division + 32
# win-total + …), so an unbounded pool would turn one settle sweep into hundreds of
# round-trips. The pool is sorted before slicing, so the remainder is picked up on
# later passes deterministically rather than starving a random subset forever.
_NFL_KALSHI_FALLBACK_MAX = 50

# Grace (days) after a game's ET date before its unresolvable hold is sent to Kalshi.
# Mirrors the MLB settler: past this window Kalshi has CERTAINLY settled the market,
# so an in-flight game is never queried.
_NFL_STALE_GRACE_DAYS = 2

# Machine-groupable reason for the ONE class this settler can PROVE will never
# resolve: the season is over AND Kalshi authoritatively 404s the market (the ``gone``
# set of ``_kalshi_results_detailed``, which excludes transport failures). Mirrors the
# reconciler's ``reconciler:api_lost_pre_capture`` naming.
#
# It is REPORTED, never acted on here. A settler's only output is a settlement, so
# fabricating one would poison the scoreboard, and the QUARANTINE decision belongs to
# ``learning/settlement_reconciler.py`` — which owns the ledger's ``quarantined`` /
# ``quarantine_reason`` columns and already refuses to quarantine anything the API did
# not authoritatively check. This log line is the evidence that decision consumes.
_NFL_UNRESOLVABLE_REASON = "nfl_settler:api_gone_pre_capture"


def _make_nfl_settler(db=None):
    """Create a settler callback for expired NFL paper contracts.

    Resolves per-game moneyline contracts (KXNFLGAME-{YY}{MON}{DD}{AWAY}
    {HOME}-{TEAM}) against final scores in the R-ingest-maintained
    ``games`` table; SEASON-SCOPED markets (the legacy KXNFL-{YY}-WIN-{TEAM}
    form, win totals, KXSB / KXAFC / KXNFC / KXNFLDIV / KXNFLMVP) resolve
    instead against Kalshi's own authoritative ``result``, since no
    final-score row can decide a season-long outcome. Spread / total stay
    unsupported — those need bracket machinery ``games`` doesn't provide.

    ``games`` has no status column; finality = scores populated. Kickoff
    is timestamptz, so the ticker's game_date keys the ET calendar date.
    Ties (possible in the NFL regular season) settle NO for BOTH team
    moneyline contracts — Kalshi's confirmed tie rule ("<team> wins" is
    false for either team on a tie), so the parsed team side settles
    ``(cid, False)`` mechanically instead of being skipped forever.

    Two properties, both learned from the 2026-07-08 → 2026-08-01 freeze
    (6,265 open NFL ledger rows, ZERO settled, ZERO quarantined, and not one
    log line saying so):

    * **A pass that settles nothing is never silent.** Every skip is counted
      by REASON and one summary line is emitted per pass — WARNING when the
      pass resolved nothing, INFO otherwise. "0 settled" caused by
      unparseable tickers, by a season still in flight, by a missing
      ``games`` row and by a not-yet-final game are four different
      diagnoses, so they are four different counters.
    * **Nothing is settled on a guess.** The DB path never guesses (a
      team-outside-the-matchup defect HOLDS rather than booking a fabricated
      loss), and the Kalshi fallback only fires past a grace window. A
      contract the API AUTHORITATIVELY 404s is *reported* under
      ``_NFL_UNRESOLVABLE_REASON`` and left un-settled — quarantine is the
      settlement reconciler's decision, not this function's.

    Returns a function: (position_ids: set[str]) -> list[tuple[str, bool]].
    """
    from sibyl.db import get_db
    from sibyl.domains.nfl.parser import SEASON_SCOPED_CONTRACT_TYPES, NFLContractParser

    parser = NFLContractParser()
    database = db or get_db()

    def _kalshi_to_db(team: str) -> str:
        return _NFL_KALSHI_TO_DB.get(team, team)

    def _settle(position_ids: set[str]) -> list[tuple[str, bool]]:
        from datetime import UTC as _UTC
        from datetime import date as _date
        from datetime import datetime as _datetime
        from datetime import timedelta as _timedelta

        settlements: list[tuple[str, bool]] = []
        n = {
            "attempted": 0,
            "parsed": 0,
            "matched": 0,
            "final": 0,
            "unparsed": 0,
            "unsupported": 0,
            "season_pending": 0,
            "season_ready": 0,
            "stale_hold": 0,
            "gone": 0,
            "kalshi": 0,
            "errors": 0,
        }
        _stale_cutoff = _datetime.now(_UTC).date() - _timedelta(days=_NFL_STALE_GRACE_DAYS)
        # Contracts the DB path cannot resolve, old enough that Kalshi has certainly
        # settled them. Kalshi's ``result`` is authoritative for the contract
        # regardless of our parse, so it is safe even for mapping defects.
        kalshi_pool: list[str] = []
        # season -> "its Super Bowl is final". Probed at most once per season per
        # pass: an NFL book holds dozens of season-scoped legs sharing one season.
        season_over: dict[int, bool] = {}

        def _stale(game_date_raw) -> bool:
            try:
                d = (
                    game_date_raw
                    if isinstance(game_date_raw, _date)
                    else _date.fromisoformat(str(game_date_raw))
                )
            except (TypeError, ValueError):
                return False
            return d <= _stale_cutoff

        def _season_is_over(season_raw) -> bool:
            """Has ``season``'s Super Bowl been played (final score in ``games``)?

            The gate on the season-futures fallback. A season-scoped market resolves
            when the season does, so asking Kalshi earlier would fire a GET per open
            future per pass against markets that are still live. FAIL-CLOSED
            everywhere: an unparseable season, no SB row, a non-final SB row, or a DB
            error all read as "not over" — the contract simply holds one more pass.
            Reading a probe failure as "over" would do the opposite and stampede the
            API, so the error branch must never optimistically default True.
            """
            try:
                season = int(season_raw)
            except (TypeError, ValueError):
                return False
            cached = season_over.get(season)
            if cached is not None:
                return cached
            over = False
            try:
                # game_type codes are nflreadr's (REG/WC/DIV/CONF/SB). The ticker's
                # {YY} is read as the SEASON-START year, matching games.season; if a
                # Kalshi series ever means the calendar year of the game instead, this
                # probe is one season LATE — i.e. it waits longer, the safe direction.
                sb_row = database.fetch_one(
                    "SELECT home_score, away_score FROM games "
                    "WHERE season = %s AND game_type = 'SB' "
                    "LIMIT 1",
                    (season,),
                )
                over = bool(sb_row) and sb_row[0] is not None and sb_row[1] is not None
            except Exception:
                logger.warning(
                    "nfl settler: season-resolution probe failed for season %s — "
                    "holding its season-scoped contracts this pass",
                    season,
                    exc_info=True,
                )
                over = False
            season_over[season] = over
            return over

        def _hold_for_kalshi(cid: str, game_date_raw) -> None:
            """Queue a DB-unresolvable game contract, but only once it's stale."""
            if _stale(game_date_raw):
                kalshi_pool.append(cid)
                n["stale_hold"] += 1

        def _resolve_one(cid: str) -> None:
            """Classify + (maybe) settle ONE contract. Counters/pools by side effect."""
            meta = parser.parse(cid)
            if meta is None:
                n["unparsed"] += 1
                return

            if meta.contract_type in SEASON_SCOPED_CONTRACT_TYPES:
                # No kickoff, no final score — the outcome is a SEASON's. Only
                # Kalshi's authoritative result can settle it, and only once the
                # season it belongs to has actually finished.
                if _season_is_over((meta.extra or {}).get("season")):
                    n["season_ready"] += 1
                    kalshi_pool.append(cid)
                else:
                    n["season_pending"] += 1
                return

            if meta.contract_type != "moneyline":
                n["unsupported"] += 1  # spread / total: no bracket machinery here
                return

            extra = meta.extra
            game_date = extra.get("game_date")
            home_raw = extra.get("home_team")
            away_raw = extra.get("away_team")
            team_raw = extra.get("team")
            if not game_date or not home_raw or not away_raw or not team_raw:
                n["unsupported"] += 1
                return
            n["parsed"] += 1

            home_db = _kalshi_to_db(home_raw)
            away_db = _kalshi_to_db(away_raw)
            team_db = _kalshi_to_db(team_raw)
            if team_db not in (home_db, away_db):
                # A mapping/parse defect must never default to a LOSS settlement
                # (team_won would evaluate False) — the MLB 2026-07-12 lesson.
                logger.warning(
                    "nfl settler: contract team %s not in matchup %s@%s for %s",
                    team_db,
                    away_db,
                    home_db,
                    cid,
                )
                _hold_for_kalshi(cid, game_date)
                return

            try:
                row = database.fetch_one(
                    "SELECT home_score, away_score FROM games "
                    "WHERE (kickoff AT TIME ZONE 'America/New_York')::date = %s "
                    "AND home_team = %s AND away_team = %s "
                    "LIMIT 1",
                    (game_date, home_db, away_db),
                )
            except Exception:
                # Transient by assumption: a DB error says nothing about the game, so
                # it is NOT promoted to the Kalshi pool on this pass.
                logger.warning("nfl_settler query failed for %s", cid, exc_info=True)
                return

            if row is None:
                _hold_for_kalshi(cid, game_date)  # ingest gap — Kalshi knows
                return
            n["matched"] += 1
            home_score, away_score = row
            if home_score is None or away_score is None:
                # Game not final yet — try again next pass, or ask Kalshi if the
                # kickoff is long past and `games` was simply never back-filled.
                _hold_for_kalshi(cid, game_date)
                return
            n["final"] += 1
            if home_score == away_score:
                # Tie: Kalshi settles BOTH team moneyline contracts NO ("<team>
                # wins" is false for either side) — settle the parsed side NO
                # instead of orphaning the contract forever.
                settlements.append((cid, False))
                return

            home_won = home_score > away_score
            team_won = (team_db == home_db and home_won) or (team_db == away_db and not home_won)
            settlements.append((cid, team_won))

        for cid in position_ids:
            n["attempted"] += 1
            try:
                _resolve_one(cid)
            except Exception:
                # Head-of-line safety: ONE malformed contract must never abort the
                # sweep and discard the settlements already collected. Counted so a
                # systematic defect shows up in the summary rather than as silence.
                n["errors"] += 1
                logger.warning("nfl settler: contract failed for %s", cid, exc_info=True)

        # Kalshi-authoritative fallback. Fail-soft: unreadable Kalshi (no creds /
        # network / aged-out market) leaves every contract held, exactly as before.
        if kalshi_pool:
            batch = sorted(set(kalshi_pool))[:_NFL_KALSHI_FALLBACK_MAX]
            results, gone = _kalshi_results_detailed(batch)
            for fb_cid, res in results.items():
                if res in ("yes", "no"):
                    settlements.append((fb_cid, res == "yes"))
                    n["kalshi"] += 1
            if gone:
                n["gone"] = len(gone)
                # The ONLY provably-unresolvable class: an authoritative 404 (never a
                # transport failure — `_kalshi_results_detailed` keeps those out of
                # `gone`) on a contract the DB path already cannot resolve. Reported,
                # NOT settled: inventing an outcome would poison the scoreboard, and
                # quarantining is the settlement reconciler's decision.
                logger.warning(
                    "nfl settler: %d contract(s) provably unresolvable (%s) — Kalshi "
                    "authoritatively 404s the market and no DB path can settle it; "
                    "left UNSETTLED for the reconciler to quarantine: %s",
                    len(gone),
                    _NFL_UNRESOLVABLE_REASON,
                    ", ".join(sorted(gone)[:20]),
                )

        if n["attempted"]:
            # One aggregate line per sweep. The freeze was invisible precisely
            # because every per-contract miss was a bare `continue`; a pass that
            # resolved NOTHING is a WARNING so it surfaces without a log dive.
            log = logger.info if settlements else logger.warning
            log(
                "nfl settler: attempted=%d parsed=%d matched=%d final=%d unparsed=%d "
                "unsupported=%d season_pending=%d season_ready=%d stale_hold=%d "
                "gone=%d kalshi=%d errors=%d — %d settled",
                n["attempted"],
                n["parsed"],
                n["matched"],
                n["final"],
                n["unparsed"],
                n["unsupported"],
                n["season_pending"],
                n["season_ready"],
                n["stale_hold"],
                n["gone"],
                n["kalshi"],
                n["errors"],
                len(settlements),
            )
        return settlements

    return _settle


# Open-Meteo / NWS fetchers are async. The settler runs inside
# asyncio.to_thread (live_trader.py:_settle_expired), so a worker
# thread has no running event loop — asyncio.run() is safe per call.
def _make_weather_settler(db=None, *, now_fn: Callable[[], _dt.datetime] | None = None):
    """Settler for expired Kalshi / ForecastEx weather contracts.

    THE OUTCOME IS THE VENUE'S, NOT OURS. The YES/NO comes from
    ``venue_determination`` — Kalshi's own settled verdict, transcribed by a decode
    path that imports nothing from this one (ADR-031 §1.0). NWS is still fetched, but
    only for the realized SCALAR that CRPS scores against; it no longer decides
    anything.

    That is a reversal, and the reason is measured rather than argued. This settler
    used to read the ticker letter as a direction — ``direction == "T"`` meant "at or
    above the threshold" and everything else meant "below". The letter never encoded
    that. ``T77`` is ``strike_type=greater`` while ``T70`` is ``less`` in the SAME
    event's ladder, and ``B76.5`` is the INTERVAL [76, 77], not "below 76.5". Scored
    against the venue's own verdicts:

      * Weather rows settled 2026-09-20..23 disagreed with Kalshi **346 of 750
        (46.1%)** — ``B`` 234/543, ``T`` 112/207 — and 292 of the 346 are "we said
        YES, the venue said NO" (gmk, measured 2026-09-23 23:58Z). 661 of the 750
        carry ``settle_reason='forecast'`` (306 disagree, 46.3%); the other 89 carry
        no reason, so which writer settled them is not recorded. Reading ``B76.5``
        as "below 76.5" is not wrong inside a half-degree window; it calls YES on
        every cell ABOVE the observation, so it over-calls the partition every day.
      * 260 of 335 events settled MORE THAN ONE YES, against a venue that reports
        exactly one YES on 344 of 345 events (2026-09-22). A weather event is a
        mutually exclusive partition and we were not producing one.

    CORRECTION (2026-09-23). This paragraph first said "360 of 7,369 — about 5% on
    each letter, which is why this survived for months". That was a BLEND of three
    populations, and it reconciles exactly (gmk, 2026-09-23 23:57Z):

      * 3,598 rows ``scripts/remediate_weather_from_venue.py`` had rewritten from
        the venue — 0 disagree, by construction. The script leaves a row whose
        outcome already agrees (``already_agrees``) and rewrites a row whose
        outcome is missing or disagrees — but only against a capture the venue had
        FINALIZED, with no contradicting capture. What it leaves behind is selected
        for agreement, except where the only capture was taken while the venue
        still reported ``determined``.
      * 3,220 older rows it left in place — 87 disagree. 26 of the 87 were still
        there on 2026-09-24 19:02Z: all four tickers' only usable capture was
        ``determined``, fetched on 2026-09-19 (before the 2026-09-24 ~00:01Z
        run), and nothing re-captures a market once it has a result (#2325). The
        rest no longer disagreed at 19:02Z.
      * 551 rows settled on 2026-09-20..22, after the remediation ran — 273
        disagree (95, 104 and 74 by settle day).

    3,598 + 3,220 + 551 = 7,369 and 0 + 87 + 273 = 360. Three quarters of the
    disagreements (273 of 360) came from the newest rows, which disagreed at
    49.5% (273/551) against 2.7% (87/3,220) for the older survivors, and the
    remediated population diluted the blend to "about 5%". The remediation
    script's own docstring put the old reading's AGREEMENT at 48.0% over its
    population at the time (52.0% disagreement); the 46.1% above is a different
    population (09-20..23), so the two figures describe different rows and
    neither contradicts the other. It survived because nothing compared a settled outcome
    with the venue's until determination capture began on 2026-09-17 — no
    reality contact, not a subtle error (ADR-031).

    Reading the geometry correctly would not have been enough, and that is the
    reason this takes the verdict rather than fixing the arithmetic.
    ``weather.parser.resolve_from_geometry`` — which does implement the venue's rules
    exactly — reproduces Kalshi only 85.3% of the time overall (99.3% once the
    observation sits more than 2F from a flip point), because the residual is a
    SOURCE defect and not a geometry one: we read NWS ``KORD`` while Kalshi settles on
    The Weather Company at ``CLIMDW``. No amount of correct arithmetic on the wrong
    station's number reproduces the venue's verdict near a boundary, which is exactly
    where it matters. The venue's word has no such residual.

    The cost is latency, and it is bounded and measured: the determination becomes
    available a median of 6.37h after this settler used to resolve (min 6.06h, max
    7.07h over 1,008 contracts settled since capture began). Until it arrives the
    contract is PENDING, never guessed — see the PENDING paragraph below, which is
    what makes waiting free rather than a dead-letter.

    The waiting itself is bounded at ``VENUE_SETTLEMENT_BOUND`` (10 days) past the target
    day's UTC end, because a contract the venue will never rule on is not "not yet" and
    parking it forever disarms the dead-letter guard. It was 24h until #2395. The venue
    publishes up to 211h late, and a dead-lettered row also leaves the capture, so a
    24h bound meant the late verdict was never fetched. Past 24h the wait is only
    announced. The one thing that must NOT start that clock is our
    own failure to read: a lookup error sets ``lookup_failed`` and every candidate is
    held PENDING without the window being consulted at all, since a failure says
    nothing about these contracts — including whether we have waited long enough to
    give up on them. Without that split, a database outage lasting three sweeps would
    dead-letter contracts whose verdict was in Postgres the whole time.

    Wind contracts (KXWIND) skip — the parser does not emit a decidable type for
    them. Skipping is honest: returning the wrong outcome would poison the flywheel.

    Returns a function: (position_ids: set[str]) -> SettlementBatch of
    (contract_id, outcome, realized_value) where the 3rd element is the true
    observed scalar (NWS value) for CRPS scoring (ADR-021 #52-weather); the
    generic settler consumer reads it positionally and tolerates the legacy
    2-tuple from other domains.

    ``pending`` carries the ids whose STATION-LOCAL day has not closed yet, and
    it is not decoration. ``_sweep_forecast_domain`` dead-letters a contract the
    settler leaves unresolved for ``_FORECAST_DEAD_LETTER_MISSES`` (3)
    CONSECUTIVE sweeps — "excluded from settler calls until restart" — and
    ``open_forecast_rows_for_domain`` returns EVERY open row, not a window near
    expiry. A contract is therefore attempted from the moment it is recorded,
    which for a target date a week out means it is unresolvable for a week, and
    at ``paper_weather.toml``'s 300-second poll (that value as of this writing)
    three sweeps is fifteen minutes. A plain list spends every one of those
    declines as a miss. Naming them PENDING is what ``SettlementBatch`` exists
    for — PR #2162 added it after the identical shape in the Fed settler, and
    ``live_trader.SettlementBatch``'s own docstring records the outcome:
    "'Settled wrong' had become 'never settled'".

    The honest causality, since an earlier draft of this paragraph got it wrong:
    the hazard PREDATES the station-local gate and is not meaningfully deepened
    by it. The cliff is at sweep three — fifteen minutes after a row enters the
    open set — and both the old UTC gate and the new one decline for far longer
    than that, so adding |station offset| + margin to the wait cannot deepen a
    cliff already hit. What the station-local gate changes is which thin cohort
    survives it: under the UTC gate, rows recorded within fifteen minutes of UTC
    midnight; under this one, rows recorded within fifteen minutes of local
    midnight + margin. The fix stands on its own merits, and this PR is the
    occasion for it rather than the cause.

    Which declines are PENDING, and which are not — the list is exhaustive on
    purpose, because "declines are covered" would overstate it:

      * ``closed is False`` (day still running) — PENDING. The truth arrives on
        a schedule nothing can stop.
      * ``closed is None`` (station zone unresolvable) — NOT pending, therefore
        a miss. It is not "not yet", and ``city_timezone`` is ``@cache``d so the
        None persists for the process lifetime. Consequence, stated rather than
        left to be discovered: after three sweeps those ids are dead-lettered,
        which removes them from ``attempted``, which means the warning below
        STOPS FIRING and a whole-domain tzdata failure reads as a quiet empty
        window. That is a known, recorded trade-off, not an oversight — a
        construction-time probe over ``CITY_STATIONS`` is the real fix and is a
        follow-up.
      * unparseable id / unsupported type / unknown city / unparseable date —
        NOT pending, and correctly so: the settler will never resolve them.
      * a CLOSED day whose observation fetch yields nothing — NOT pending, which
        is unchanged from before this PR and is the one entry in this list that
        arguably should change. It needs the fetcher to distinguish "outage"
        from "no such observation" first; follow-up.

    ``now_fn`` exists so the settlement gate's TIME LOGIC can be verified. Its
    clock was ``datetime.now(UTC)`` read inline, which meant no test could place
    the sweep at a chosen instant — and the defect this gate exists to fix
    (settling |station offset| hours before the local day ended) is invisible at
    any instant a test does not choose. A time gate that cannot be pinned is a
    time gate whose logic is unverifiable, so the seam is part of the fix.
    Production passes nothing and gets ``datetime.now(UTC)``. It is KEYWORD-ONLY:
    the sibling ``_make_nfl_settler(db=None)`` takes a db handle first
    positionally, so a caller writing ``_make_weather_settler(db)`` by analogy
    would otherwise bind a database to the clock.
    """
    import asyncio
    from datetime import UTC, datetime

    from sibyl.domains.weather.city_codes import normalize_city
    from sibyl.domains.weather.data.nws_fetcher import CITY_STATIONS, NWSFetcher
    from sibyl.domains.weather.parser import WeatherContractParser, target_day_end
    from sibyl.reality.determination_store import (
        SETTLE_REASON_FRACTIONAL,
        SETTLE_REASON_UNFINALIZED,
        UNFINALIZED_MAX_WAIT,
        VENUE_SETTLEMENT_BOUND,
        past_venue_settlement_bound,
        settleable,
        venue_verdicts,
    )

    parser = WeatherContractParser()
    # Contracts already announced as waiting past `verdict_wait` (#2395). It lives for the
    # PROCESS, not the sweep: a late verdict may take up to VENUE_SETTLEMENT_BOUND, and a
    # per-sweep warning per contract would be ~2,600 lines each at a 300 s poll. Each one
    # is announced once here, and every sweep logs one aggregate INFO line instead.
    announced_late: set[str] = set()
    # Contracts already announced as settled at a last fair price (#2393), once per process.
    announced_fractional: set[str] = set()

    # `_resolve_outcome` used to live here and decided YES/NO from the ticker letter.
    # It is gone rather than corrected: see this factory's docstring for why reading
    # the geometry right still leaves a 14.7% station residual the venue's own verdict
    # does not have. Nothing derives an outcome in this file any more.

    def _observed_value(ctype: str, obs) -> float | None:
        """The true observed scalar for a metric family (CRPS realized y, ADR-021 #52).

        ``obs`` is left unannotated so the threadpool's ``object``-typed observation
        can read its fields without a cast.

        This is the ONLY thing NWS still decides. It is the realized ``y`` CRPS scores
        against, not evidence about the outcome — and the two being different sources
        is a feature: the venue publishes a verdict but not the observation it settled
        on, so a scalar from NWS and a verdict from Kalshi is the best pairing
        available. The known limit rides along unchanged: near a flip point the two
        can describe different weather (``KORD`` vs ``CLIMDW``), which is why
        ``src/sibyl/reality/README.md`` records that outcome agreement cannot validate
        CRPS.
        """
        return {
            "daily_high": obs.observed_high_f,
            "daily_low": obs.observed_low_f,
            "precipitation": obs.precipitation_in,
            "snowfall": obs.snowfall_in,
        }.get(ctype)

    def _settle(position_ids: set[str]) -> SettlementBatch:
        from datetime import date

        from sibyl.domains.weather.station_tz import local_day_has_closed

        # ONE instant for the whole sweep, read once. Calling the clock per
        # contract would let two strikes of the SAME (city, date) land on
        # opposite sides of the boundary within a single pass and disagree about
        # whether that day had closed — the same shape as the two-different-
        # realized_values defect #2125 reports, arriving by a different route.
        # `is not None`, not `or`: a callable is never falsy today, but the `or`
        # idiom silently swallows any future falsy sentinel.
        clock = now_fn if now_fn is not None else (lambda: datetime.now(UTC))
        swept_at = clock()

        settlements: list[tuple[str, bool, float | None, str]] = []
        # Contracts the venue settled at a price, not yes/no (#2393): cid -> YES cents.
        fractional: dict[str, int] = {}
        # Ids whose station-local day is still running, OR whose venue verdict has not
        # been captured yet — see the PENDING paragraph in this factory's docstring.
        # Not a miss, not a settlement.
        pending: set[str] = set()
        # No per-SWEEP "already warned" set for the venue-verdict warnings below, and
        # the absence is deliberate. An earlier revision had two, guarded by
        # `if cid not in warned_x` — which suppressed nothing: the set is rebuilt every
        # sweep and each contract is visited exactly once within one, so the guard could
        # never be False. (`announced_late`, above, is per PROCESS, which is why its
        # guard does fire.) `warned_unresolvable` immediately below is NOT the same shape
        # and keeps its guard, because its key is `(city, target_date)` — coarser than
        # the thing being iterated, so one broken city really does collapse from
        # hundreds of lines to one.
        #
        # One warning per (city, target_date) per sweep, not per contract: a city
        # whose zone stops resolving has every open strike in `position_ids`, and
        # a per-contract line turns one broken instrument into hundreds of
        # identical lines a sweep.
        warned_unresolvable: set[tuple[str, str]] = set()

        # Group contracts by (city, target_date) so each (city, date)
        # incurs at most one NWS round-trip even when multiple strikes
        # share an observation.
        grouped: dict[tuple[str, str], list] = {}
        for cid in position_ids:
            meta = parser.parse(cid)
            if meta is None:
                continue
            ctype = meta.contract_type
            if ctype not in {"daily_high", "daily_low", "precipitation", "snowfall"}:
                continue  # wind_speed and any future types intentionally skip
            extra = meta.extra
            # The parser emits Kalshi's COMPACT city code ('NY' from KXHIGHNY);
            # CITY_STATIONS is keyed canonical ('NYC'). Without this normalize,
            # every non-canonical city silently skipped forever — NY sat at 678
            # open legs / 0 settled while DEN (compact==canonical) settled fine
            # (found 2026-07-16: the fleet's only measurement-health FAIL).
            city = normalize_city(extra.get("city"))
            target_date = extra.get("target_date")
            if not city or not target_date or city not in CITY_STATIONS:
                continue
            try:
                td = date.fromisoformat(target_date)
            except ValueError:
                continue
            # Gate on the STATION-LOCAL day, not the UTC one.
            #
            # This was `if td >= today` against `datetime.now(UTC).date()`, which
            # opened the station's own UTC offset EARLY. The measured per-series
            # figures live in ONE place — `station_tz.local_day_has_closed`'s
            # docstring — rather than being restated here to drift.
            # `_local_day_features` then
            # aggregated a TRUNCATED day, and truncation can only shrink an
            # observed range and a precipitation SUM, so a late-evening storm
            # recorded as not-having-happened. The wrong value went into
            # `alpha_event_ledger.realized_value` as CRPS ground truth, and that
            # write cannot be taken back.
            #
            # Named case: a sweep at 2026-08-15T00:05Z for DEN/2026-08-14 passed
            # the old gate while KDEN's clock read 18:05 MDT — 5h55m of the
            # settlement day still to come.
            #
            # None (timezone unresolvable) is NOT False, and neither is PENDING.
            # False = the day is still running, so the truth does not exist yet:
            # report it PENDING or the forecast sweep spends it as a dead-letter
            # miss. None = the instrument is broken; it is genuinely unresolvable
            # and is NOT named pending, because pretending it will resolve on its
            # own would keep it in the sweep forever with nothing to fix it.
            closed = local_day_has_closed(city, td, now=swept_at)
            if closed is None:
                key = (city, target_date)
                if key not in warned_unresolvable:
                    warned_unresolvable.add(key)
                    logger.warning(
                        "weather settle: no station timezone for %s — refusing to settle "
                        "%s rather than aggregate a day on a guessed boundary",
                        city,
                        target_date,
                    )
                continue
            if not closed:
                pending.add(cid)  # station-local observation window still open
                continue
            grouped.setdefault((city, target_date), []).append((cid, meta))

        if not grouped:
            return SettlementBatch(settlements, pending=pending)

        fetcher = NWSFetcher()

        async def _fetch_all() -> dict[tuple[str, str], object]:
            out: dict[tuple[str, str], object] = {}
            try:
                for city, target_date in grouped:
                    try:
                        out[(city, target_date)] = await fetcher.fetch_observation(
                            city, target_date
                        )
                    except Exception:
                        logger.warning(
                            "weather_settler: NWS fetch failed for %s/%s",
                            city,
                            target_date,
                            exc_info=True,
                        )
            finally:
                await fetcher.close()
            return out

        try:
            observations = asyncio.run(_fetch_all())
        except RuntimeError:
            # No event loop / nested loop. Surface as a warning and skip; the next
            # cycle's worker thread will retry. EVERY grouped contract is held PENDING,
            # the same disposition as a failed verdict lookup below: the verdict was
            # never read, so nothing was learned. Returning them unresolved made three
            # such sweeps dead-letter them, a within-bound row included, and a
            # dead-lettered row also leaves the capture (#2395 round 1, F1).
            pending.update(cid for entries in grouped.values() for cid, _meta in entries)
            logger.warning("weather_settler: asyncio.run failed", exc_info=True)
            return SettlementBatch(settlements, pending=pending)

        # ONE lookup for the whole sweep, for every contract that got this far. The
        # verdict is the venue's, so it is READ once rather than derived per contract.
        candidates = [cid for entries in grouped.values() for cid, _meta in entries]
        verdicts = venue_verdicts(candidates, domain="weather", db=db)

        if verdicts.lookup_failed:
            # "The database did not answer" is not "the venue has not ruled", and the
            # difference only shows up at the end of the wait window. An earlier
            # revision returned the same empty result for both, and a comment here
            # claimed that was safe because a dead reader "can only withhold
            # settlements". That was true inside the window and false outside it: past
            # the bound the contract drops out of `pending`, and three consecutive
            # failing sweeps — fifteen minutes at a 300s poll — dead-letter it until the
            # process restarts, for a verdict that may have been sitting in Postgres
            # unread the whole time. A DB outage is exactly the thing that lasts three
            # sweeps. So a failed lookup pends EVERYTHING and the window is not
            # consulted: we have learned nothing about these contracts, including
            # whether we have waited long enough to give up on them.
            pending.update(candidates)
            logger.warning(
                "weather settle: venue verdict lookup failed for %d contract(s) — "
                "holding all of them PENDING rather than reading the silence as 'no "
                "verdict'",
                len(candidates),
            )
            return SettlementBatch(settlements, pending=pending)

        # HOW LONG "not yet" is allowed to mean "not yet".
        #
        # Waiting for the venue is only free while the wait is bounded. A contract the
        # venue will NEVER rule on — rotated out of its API, answering 404 forever — is
        # not pending, it is unresolvable, and calling it pending would park it in the
        # sweep permanently and disarm the dead-letter guard that exists to notice
        # exactly that. `test_a_closed_day_is_not_pending` is the test that says so.
        #
        # 24h measured from the END of the target day in UTC, against a measured
        # maximum lag of 7.07h (median 6.37h, p90 6.75h, over the 1,008 contracts
        # settled since capture began). Anchoring to the day's end rather than to the
        # sweep instant is what makes the margin real: no station in CITY_STATIONS is
        # more than 10h behind UTC, so the station-local day has always closed by
        # then, and the contract still gets at least ~14h of asking after it does —
        # about twice the worst wait ever observed over that sample. The venue's
        # archive has a longer tail (#2395: 17 of 3,415 events past 24h, the latest
        # at 211.11h), so for a verdict that has not arrived at all 24h is now a
        # warning, and the wait runs to VENUE_SETTLEMENT_BOUND (the branch below).
        # Contradictory and unreadable verdicts still stop pending at 24h.
        verdict_wait = _dt.timedelta(hours=24)
        # How long past its day's end each contract still waiting past `verdict_wait`
        # has waited, this sweep: the aggregate INFO line after the loop.
        waiting_late: list[_dt.timedelta] = []

        for (city, target_date), entries in grouped.items():
            obs = observations.get((city, target_date))
            # One definition of the day's end, shared with VENUE_SETTLEMENT_BOUND and R3
            # (#2395). Every contract in a group names the same day. None (no day to
            # anchor on) cannot be waited on: unresolvable, not pending.
            day_end_utc = target_day_end(entries[0][0])
            still_worth_waiting = day_end_utc is not None and swept_at - day_end_utc <= verdict_wait
            for cid, meta in entries:
                # The next two states share a disposition, and the reason is worth
                # stating once: BOTH ARE ABSORBING ONCE FINAL. `venue_determination` is
                # append-only and the query aggregates DISTINCT over every usable row, so
                # a ticker's FINALIZED verdict set can only GROW: once `{yes, no}` exists
                # among finalized captures no later capture can reduce it to a singleton,
                # and one unreadable finalized value poisons a ticker the same way. Among
                # `determined`-only captures that is no longer true (#2325): a finalized
                # capture supersedes them, and the backfill now keeps asking until the
                # venue finalizes. Contradictory and unreadable verdicts are still
                # bounded by the window below; a decided-but-unfinalized one is bounded
                # by `settleable`'s 24h cap instead (the branch after these two).
                #
                # An earlier revision pended both indefinitely, on a comment claiming "a
                # later capture can break the tie". That is impossible by construction,
                # and an external reviewer proved it from the two facts above. Waiting
                # forever is not caution — it is a livelock the dead-letter accounting
                # cannot see, which is the one failure shape worse than giving up. So
                # both use the 24h `verdict_wait` window: an operator gets the warning
                # while the window is open, and after it the contract stops claiming it
                # will ever resolve. (An ABSENT verdict shared that window until #2395;
                # it now waits to VENUE_SETTLEMENT_BOUND, below.)
                if cid in verdicts.under_review:
                    # The venue's OUTCOME REVIEW (#2394). Rule 7.1(a): "Settlement will
                    # occur on the date that the Outcome Review Committee reaches a
                    # determination"; 7.1(c): it is final. So the pre-review verdict is
                    # never settled on, not even by the 24 h fallback, until a LATER
                    # finalized capture releases it. The wait is bounded the way an
                    # absent verdict's is (VENUE_SETTLEMENT_BOUND, #2395), not by a new
                    # timeout: past it the contract stops claiming it will resolve.
                    logger.warning(
                        "weather settle: %s is under the venue's outcome review (a "
                        "disputed/amended capture with no later finalized one) — not "
                        "settled on its pre-review verdict",
                        cid,
                    )
                    if past_venue_settlement_bound(day_end_utc, swept_at) is False:
                        pending.add(cid)
                    continue
                if cid in verdicts.contradictory:
                    # Deliberately NOT worded "captures disagree". A ticker holding one
                    # readable verdict beside one unreadable value lands here too, and
                    # "disagree" would send an operator looking for two verdicts when
                    # one of the two is garbage.
                    logger.warning(
                        "weather settle: the usable venue captures for %s are not a "
                        "unanimous readable yes/no — refusing to choose between them",
                        cid,
                    )
                    if still_worth_waiting:
                        pending.add(cid)
                    continue
                if cid in verdicts.unreadable:
                    # Its own message, which is the whole reason this state exists
                    # separately: an operator told "no verdict" waits for one that has
                    # already arrived.
                    logger.warning(
                        "weather settle: the venue's verdict for %s is neither 'yes' "
                        "nor 'no' — refusing to score it",
                        cid,
                    )
                    if still_worth_waiting:
                        pending.add(cid)
                    continue
                if cid in verdicts.fractional:
                    # The venue FINALIZED this market at a price, a "last fair price"
                    # settle (#2393): not yes/no, so it is never a list item (an
                    # unaware consumer would book it as one). It travels out of band;
                    # a held position is booked at the price, a record-only row is
                    # excluded under SETTLE_REASON_FRACTIONAL.
                    fractional[cid] = verdicts.fractional[cid]
                    if cid not in announced_fractional:
                        announced_fractional.add(cid)
                        logger.warning(
                            "weather settle: %s settled at the venue's last fair price, "
                            "%d¢ a YES contract (%s), not yes/no",
                            cid,
                            verdicts.fractional[cid],
                            SETTLE_REASON_FRACTIONAL,
                        )
                    continue
                decision = settleable(verdicts, cid, now=swept_at)
                if decision is None and cid in verdicts.unfinalized:
                    # The venue has DETERMINED this market but not yet finalized it
                    # (#2325, operator decision 2026-09-24: safety first). Waiting is
                    # bounded — `settleable` settles it `UNFINALIZED_MAX_WAIT` after the
                    # first such capture, under its own settle reason — so PENDING is
                    # honest here even past `verdict_wait`, which bounds a wait for a
                    # verdict that may never come. This one has come; it is not final.
                    pending.add(cid)
                    continue
                if decision is None:
                    # The venue has not ruled yet — median 6.37h out. "Not yet" is
                    # exactly what PENDING means, and it is what makes waiting for the
                    # venue free instead of a dead-letter. Past `verdict_wait` it is still
                    # "not yet" (#2395): the venue may hold a verdict for a revision, and
                    # 17 of 3,415 archived events settled later than 24h (the latest at
                    # 211.11h). A dead-lettered row also drops out of the capture, so the
                    # late verdict would never be fetched. The wait therefore runs to
                    # VENUE_SETTLEMENT_BOUND, and 24h only announces it. Past the bound,
                    # stop claiming it will resolve: leave it out of `pending` so the
                    # sweep's dead-letter accounting can see it.
                    if still_worth_waiting:
                        pending.add(cid)
                        continue
                    past = past_venue_settlement_bound(day_end_utc, swept_at)
                    if past is False:
                        pending.add(cid)
                        # `past is False` means a day end exists (None is the third case);
                        # mypy cannot narrow `day_end_utc` through that, hence the ignore.
                        waiting_late.append(swept_at - day_end_utc)  # type: ignore[operator]
                        if cid not in announced_late:
                            announced_late.add(cid)
                            logger.warning(
                                "weather settle: no venue verdict for %s more than %s "
                                "after its target day ended — still asking, up to %s "
                                "after it (announced once per process; each sweep's "
                                "INFO line counts every contract still waiting)",
                                cid,
                                verdict_wait,
                                VENUE_SETTLEMENT_BOUND,
                            )
                    elif past is True:
                        logger.warning(
                            "weather settle: no venue verdict for %s, past "
                            "VENUE_SETTLEMENT_BOUND (%s after its target day ended) — "
                            "unresolved, no longer waiting on it",
                            cid,
                            VENUE_SETTLEMENT_BOUND,
                        )
                    else:
                        # Unreachable while grouping requires a parseable target date,
                        # and named for what it is if that ever changes: no day, so no
                        # bound can be placed (#2395 round 1, F3).
                        logger.warning(
                            "weather settle: no venue verdict for %s, and its ticker "
                            "names no day to bound the wait — unresolved, not waiting",
                            cid,
                        )
                    continue
                outcome, settle_reason = decision
                if settle_reason == SETTLE_REASON_UNFINALIZED:
                    # The fallback, and never silent (operator, 2026-09-24): this
                    # settles on a verdict the venue has DETERMINED but not finalized,
                    # because it has not finalized within the cap.
                    logger.warning(
                        "weather settle: %s settled on the venue's DETERMINED verdict "
                        "(%s) — not finalized %s after its first capture at %s; "
                        "settle_reason=%s. scripts/remediate_weather_from_venue.py "
                        "corrects it if the venue finalizes differently.",
                        cid,
                        "yes" if outcome else "no",
                        UNFINALIZED_MAX_WAIT,
                        verdicts.unfinalized[cid].isoformat(),
                        settle_reason,
                    )
                # ADR-021 #52-weather (D1): carry the TRUE observed scalar so the CRPS
                # scoreboard scores against reality rather than a ladder-density
                # boundary. `None` when NWS has nothing for this (city, date): the
                # verdict no longer depends on the observation, so a correct outcome
                # with a NULL scalar is strictly better than withholding both — and an
                # honest NULL beats a fabricated number either way.
                observed = _observed_value(meta.contract_type, obs) if obs is not None else None
                settlements.append((cid, outcome, observed, settle_reason))

        if waiting_late:
            logger.info(
                "weather settle: %d contract(s) still waiting on a venue verdict more "
                "than %s after their target day (oldest %.1fh past its end); asking up "
                "to %s after it",
                len(waiting_late),
                verdict_wait,
                max(waiting_late) / _dt.timedelta(hours=1),
                VENUE_SETTLEMENT_BOUND,
            )
        return SettlementBatch(settlements, pending=pending, fractional=fractional)

    return _settle


def _make_equities_settler(
    signal_registry: dict[str, dict],
    *,
    data_dir: str = "data/equities",
    default_horizon_days: int = 21,
):
    """Settler for paper equities positions held past their model horizon.

    Equities don't settle the binary YES/NO way Kalshi contracts do
    (they close via SELL — see ``PnLTracker.record_settlement``'s
    equity-side guard). But the autonomous flywheel still needs a
    ``SettlementEvent`` so the tournament scorer and the
    ``validator_outcomes.jsonl`` bridge can attribute outcomes. This
    settler synthesises one at the horizon boundary: ``favorable``
    is true when the price moved in the predicted direction over the
    model's prediction horizon.

    Inputs:
        signal_registry: ``LiveTrader._signal_registry`` — read for
            ``registered_at``, ``side``, ``price_cents``, and
            ``metadata.horizon_days`` (falls back to
            ``default_horizon_days``).
        data_dir: location of the parquet store consumed by
            ``EquityDataStore``.
        default_horizon_days: applied when the signal metadata doesn't
            carry an explicit horizon.

    A position is skipped when:
        * the signal isn't in the registry (cold restart, no
          ``registered_at`` to anchor),
        * ``registered_at + horizon`` is still in the future,
        * ``EquityDataStore.load_prices`` has no row on or after the
          horizon date (data ingest hasn't caught up).
    """
    from datetime import UTC, datetime, timedelta

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.parser import EquitiesContractParser

    parser = EquitiesContractParser()
    store = EquityDataStore(data_dir)

    def _settle(position_ids: set[str]) -> list[tuple[str, bool]]:
        settlements: list[tuple[str, bool]] = []
        now = datetime.now(UTC)

        for cid in position_ids:
            meta = parser.parse(cid)
            if meta is None:
                continue
            sig = signal_registry.get(cid)
            if not sig:
                continue
            registered_raw = sig.get("registered_at")
            if not registered_raw:
                continue
            try:
                registered_at = datetime.fromisoformat(str(registered_raw))
            except ValueError:
                continue
            if registered_at.tzinfo is None:
                registered_at = registered_at.replace(tzinfo=UTC)

            sig_meta = sig.get("metadata") or {}
            try:
                horizon_days = int(sig_meta.get("horizon_days", default_horizon_days))
            except (TypeError, ValueError):
                horizon_days = default_horizon_days

            horizon_date = (registered_at + timedelta(days=horizon_days)).date()
            if now.date() < horizon_date:
                continue

            try:
                prices = store.load_prices(meta.raw_id)
            except Exception:
                logger.warning("equities_settler: price load failed for %s", cid, exc_info=True)
                continue
            if prices is None or prices.empty:
                continue

            # First trading-day close at-or-after the horizon date.
            try:
                date_col = prices["date"]
                exit_rows = prices[date_col >= horizon_date.isoformat()]
                if exit_rows.empty:
                    continue
                exit_close = float(exit_rows["close"].iloc[0])
            except Exception:
                logger.warning(
                    "equities_settler: exit close lookup failed for %s",
                    cid,
                    exc_info=True,
                )
                continue

            # Entry reference: prefer the signal's recorded fill price in cents
            # (paper book), else fall back to the last close on or before
            # registered_at.date().
            entry_close: float | None = None
            price_cents = sig.get("price_cents")
            if isinstance(price_cents, (int, float)) and price_cents:
                # PnLTracker stores prediction-market price in cents; for
                # equities the same field is filled with dollars-as-cents
                # (price_cents = round(usd * 100)). Convert back.
                entry_close = float(price_cents) / 100.0
            if entry_close is None or entry_close <= 0:
                try:
                    entry_rows = prices[prices["date"] <= registered_at.date().isoformat()]
                    if entry_rows.empty:
                        continue
                    entry_close = float(entry_rows["close"].iloc[-1])
                except Exception:
                    continue
            if entry_close is None or entry_close <= 0:
                continue

            side = str(sig.get("side", "")).lower()
            went_up = exit_close > entry_close
            if side in ("yes", "buy"):
                favorable = went_up
            elif side in ("no", "sell"):
                favorable = not went_up
            else:
                continue  # unknown side — refuse rather than guess

            settlements.append((cid, favorable))

        return settlements

    return _settle


def _make_futures_settler(
    signal_registry: dict[str, dict],
    *,
    client: Any,
    data_dir: str = "data/futures",
):
    """Settler for expired CME / CBOT futures paper positions.

    Resolves at the contract's last trading day per
    :class:`FuturesContractRegistry`. The settle reference comes from
    ``data/futures/<ROOT>_continuous.parquet`` (the same parquet the
    TSMOM strategy reads) — we take the ``raw_settle_cents`` row whose
    ``observation_date`` is on or just before the expiry date.

    A position resolves YES when the move from entry to settle is in
    the predicted direction. The side comes from
    ``signal_registry[cid]["side"]`` (``"buy"`` long, ``"sell"`` short).

    ``LiveTrader._settle_expired`` closes a resolved position at the paper
    ``client``'s CURRENT mark, so one resolves only on a real-dollar mark that is
    not halted; otherwise it is PENDING (#2479 D2). A halted contract is past its
    last trading day and carried at cost: closing there books zero, for good. A
    binary mark is the 50¢ restart seed, which takes the binary settle path: the
    client drops the leg and the tracker keeps it. ``client=None`` checks no mark
    (tests of the settle rule alone).
    """
    from datetime import UTC, datetime

    from sibyl.domains.futures.parser import FuturesContractParser
    from sibyl.markets.futures_registry import FuturesContractRegistry
    from sibyl.trading.futures.parquet_series_fetcher import build_parquet_series_fetcher

    parser = FuturesContractParser()
    try:
        registry = FuturesContractRegistry()
    except Exception:
        logger.warning("futures_settler: FuturesContractRegistry load failed", exc_info=True)
        registry = None  # type: ignore[assignment]

    fetch_series = build_parquet_series_fetcher(Path(data_dir))
    _series_cache: dict[str, list] = {}

    def _series_for(root: str):
        # Cache only non-empty results: `data/futures/<root>_continuous.parquet`
        # is rebuilt out-of-band (see feedback_cleanup_models_wipes_futures —
        # gmk's cleanup_models job wipes data/futures/*.parquet). A permanent
        # empty cache would silently swallow every settlement after the wipe
        # until the worker restarts.
        cached = _series_cache.get(root)
        if cached:
            return cached
        series = fetch_series(root) or []
        if series:
            _series_cache[root] = series
        return series

    def _resolve_year(root: str, year_digits: str, today_year: int) -> int | None:
        """CME's contract-year convention: 1-digit means closest year whose
        last digit matches; 2-digit means literal ``20YY``.
        """
        if len(year_digits) == 2:
            return 2000 + int(year_digits)
        digit = int(year_digits)
        for offset in range(-1, 3):  # accept last year through +2y
            cand = today_year + offset
            if cand % 10 == digit:
                return cand
        return None

    held_back: set[tuple[str, bool]] = set()  # (cid, halted) already warned

    def _settle(position_ids: set[str]) -> SettlementBatch:
        if registry is None:
            return SettlementBatch()

        settlements: list[tuple[str, bool]] = []
        pending: set[str] = set()
        today = datetime.now(UTC).date()

        for cid in position_ids:
            meta = parser.parse(cid)
            if meta is None:
                continue
            extra = meta.extra
            root = extra.get("root")
            year_digits = extra.get("year_digits")
            month_code = extra.get("month_code")
            if not root or not year_digits or not month_code:
                continue

            year = _resolve_year(root, year_digits, today.year)
            if year is None:
                continue
            try:
                expiry = registry.expiry_for(root, year, month_code)
            except (KeyError, ValueError):
                continue
            if today < expiry:
                continue

            series = _series_for(root)
            if not series:
                continue
            # Take the last point at-or-before expiry.
            settle_cents: int | None = None
            for point in series:
                if point.observation_date <= expiry:
                    settle_cents = point.raw_settle_cents
                else:
                    break
            if settle_cents is None:
                continue

            sig = signal_registry.get(cid)
            if not sig:
                continue
            entry_cents = sig.get("price_cents")
            side = str(sig.get("side", "")).lower()
            if not isinstance(entry_cents, (int, float)) or not entry_cents:
                continue
            went_up = settle_cents > entry_cents
            if side in ("buy", "yes"):
                favorable = went_up
            elif side in ("sell", "no"):
                favorable = not went_up
            else:
                continue

            halted = client is not None and client.is_halted(cid)
            if halted or (client is not None and not client.is_real_dollar(cid)):
                pending.add(cid)
                if (cid, halted) not in held_back:
                    held_back.add((cid, halted))
                    logger.warning(
                        "futures settle: %s left open, its mark is not a settlement price (%s)",
                        cid,
                        "halted past its last trading day, carried at cost; awaiting a "
                        "provenance final settlement, #2479 D2"
                        if halted
                        else "the 50¢ binary restart seed; retried once the feed prices it",
                    )
                continue
            settlements.append((cid, favorable))

        return SettlementBatch(settlements, pending=pending)

    return _settle
