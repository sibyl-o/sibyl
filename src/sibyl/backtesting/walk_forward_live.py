"""Walk-forward backtester using the production trading pipeline.

Replays historical market data through the SAME DirectionalStrategy,
RiskManager, TradeExecutor, and PnLTracker used in live trading. The
only difference is the data source: historical parquet files instead
of a live exchange API.

Key design:
- PaperMarketClient acts as the simulated exchange.
- At each time step, historical prices are injected via set_price().
- One poll_cycle() runs through the full production pipeline.
- Settlements use actual historical outcomes.
- Deterministic given the same data and model.

Usage::

    from sibyl.backtesting.walk_forward_live import (
        WalkForwardLiveBacktester,
        LiveBacktestConfig,
    )

    config = LiveBacktestConfig(
        start_date="2026-01-01",
        end_date="2026-04-01",
        domain="crypto",
        model_dir="models/crypto_v16b",
    )
    backtester = WalkForwardLiveBacktester(config)
    result = asyncio.run(backtester.run())
    print(result.summary())
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.registry import DomainRegistry
from sibyl.execution.trade_executor import CostModel, ExecutorConfig, TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.markets.base import ContractType
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.prediction_quality_gate import PredictionQualityConfig, PredictionQualityGate
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class LiveBacktestConfig:
    """Configuration for the walk-forward live backtester."""

    start_date: str = "2026-01-01"
    end_date: str = "2026-04-01"
    initial_capital_cents: int = 10_000  # $100
    domain: str = "crypto"
    model_dir: str = "models/crypto_v16b"
    rebalance_interval_days: int = 1
    cost_model: CostModel = field(default_factory=lambda: CostModel(slippage_cents=1))

    # Strategy tuning
    min_edge_cents: int = 3
    kelly_fraction_cap: float = 0.25
    max_contracts_per_signal: int = 50
    max_position_pct: float = 0.5
    max_exposure_pct: float = 0.8

    # Risk limits
    max_daily_loss_pct: float = 0.10
    max_drawdown_pct: float = 0.30

    # Data directories (auto-resolved from domain if empty)
    data_dir: str = ""

    # Futures pipeline (Phase 1 D.6 + final wiring) — opt-in. When False
    # the WalkForwardLiveBacktester runs identically to its pre-futures
    # behavior; when True, BacktestMtmDriver / BacktestMarginEnforcer /
    # BacktestRollDriver are instantiated and called per simulated day.
    enable_futures_pipeline: bool = False
    # Caller-injected fixture: maps (contract_id, date_str_iso) → settlement
    # price in cents. Empty when the pipeline is disabled.
    futures_settlement_prices: dict[tuple[str, str], int] = field(default_factory=dict)
    futures_abort_on_margin_call: bool = True

    # Wall-clock budget (seconds) for the whole walk-forward day loop. ``None``
    # or ``<= 0`` disables the bound (historical behaviour). When set and the
    # loop exceeds it, the backtest stops early *before* starting the next day,
    # sets ``LiveBacktestResult.timed_out = True``, and returns a partial
    # result. Guards the autopilot-retrain systemd budget: a slow/degenerate
    # domain (e.g. crypto with a stale/empty feed → hardcoded prices, no expiry
    # metadata, every contract blocked) can otherwise churn for hours and
    # SIGTERM the whole ``autopilot retrain --all`` sweep (OPS #2146).
    max_runtime_seconds: float | None = None


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class LiveBacktestResult:
    """Summary of a walk-forward live backtest run."""

    total_return_pct: float = 0.0
    annualized_return_pct: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown_pct: float = 0.0
    total_trades: int = 0
    win_rate: float = 0.0
    equity_curve: list[tuple[str, int]] = field(default_factory=list)
    signals_generated: int = 0
    signals_approved: int = 0
    signals_blocked: int = 0
    days_traded: int = 0
    final_equity_cents: int = 0
    initial_capital_cents: int = 0
    # Futures pipeline counters (Phase 1 final wiring) — zero when the
    # pipeline is disabled.
    mtm_events_emitted: int = 0
    roll_signals_emitted: int = 0
    margin_call_events: int = 0
    futures_pipeline_aborted: bool = False
    # True when the run stopped early because it exceeded
    # ``LiveBacktestConfig.max_runtime_seconds`` (partial result — callers
    # should treat the metrics as NO_BASELINE rather than a valid comparison).
    timed_out: bool = False

    def summary(self) -> dict[str, Any]:
        """Return a flat dict summary suitable for printing or JSON."""
        return {
            "total_return_pct": round(self.total_return_pct, 2),
            "annualized_return_pct": round(self.annualized_return_pct, 2),
            "sharpe_ratio": round(self.sharpe_ratio, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 2),
            "total_trades": self.total_trades,
            "win_rate": round(self.win_rate, 4),
            "signals_generated": self.signals_generated,
            "signals_approved": self.signals_approved,
            "signals_blocked": self.signals_blocked,
            "days_traded": self.days_traded,
            "final_equity_cents": self.final_equity_cents,
            "initial_capital_cents": self.initial_capital_cents,
            "mtm_events_emitted": self.mtm_events_emitted,
            "roll_signals_emitted": self.roll_signals_emitted,
            "margin_call_events": self.margin_call_events,
            "futures_pipeline_aborted": self.futures_pipeline_aborted,
            "timed_out": self.timed_out,
        }


# ---------------------------------------------------------------------------
# Stub plugin for backtest (loads real model, simple parser)
# ---------------------------------------------------------------------------


class _BacktestParser(ContractParser):
    """Matches any contract ID with the configured prefix."""

    def __init__(self, prefix: str = "BT-") -> None:
        self._prefix = prefix

    def can_handle(self, contract_id: str) -> bool:
        return contract_id.startswith(self._prefix)

    def parse(self, contract_id: str) -> ContractMetadata:
        # Parse domain info from contract ID: BT-{domain}-{asset}-{details}
        parts = contract_id.split("-", 3)
        domain = parts[1] if len(parts) > 1 else "backtest"
        # Asset rides in extra so domain models that key on it (crypto:
        # metadata.extra["asset"] selects the OHLCV frame) resolve the right
        # instrument instead of defaulting to BTC for every contract.
        extra: dict[str, Any] = {}
        if len(parts) > 2 and parts[2]:
            extra["asset"] = parts[2]
        return ContractMetadata(
            domain=domain,
            contract_type="binary",
            raw_id=contract_id,
            extra=extra,
        )


# Bars of daily OHLCV handed to the model per prediction. Mirrors the
# production price service's time-based sizing (longest feature window is
# ~90 calendar days — ret_90d, amihud_illiquidity_60d — plus margin).
_BT_CONTEXT_LOOKBACK_BARS = 120


class _BacktestPlugin(DomainPlugin):
    """Domain plugin that wraps a real PredictionModel for backtesting.

    Uses a simple prefix parser (BT-*) so the backtest can fabricate
    contract IDs that route through the production strategy pipeline.

    Point-in-time price context (OPS #2146 root cause): in production the
    crypto plugin's ``get_prediction_context`` supplies the OHLCV ``prices``
    frame the ML path REQUIRES — without it every backtest predict logged
    ``_predict_ml: no price data`` and quality-gated to should_trade=False,
    so the autopilot's crypto walk-forward evaluated NOTHING while churning
    for hours. The backtester now hands this plugin the per-asset daily
    frames plus the current backtest day, and the context is sliced
    STRICTLY ≤ that day — the live price service would leak future bars.
    """

    def __init__(self, model: PredictionModel, domain_name: str = "backtest") -> None:
        self._model = model
        self._domain_name = domain_name
        self._parser = _BacktestParser(prefix="BT-")
        self._price_frames: dict[str, Any] = {}
        self._current_day: Any = None  # datetime.date of the snapshot being replayed

    @property
    def name(self) -> str:
        return self._domain_name

    def get_model(self) -> PredictionModel:
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def set_price_frames(self, frames: dict[str, Any] | None) -> None:
        """Full-history per-asset daily OHLCV frames (loaded once per run)."""
        self._price_frames = frames or {}

    def set_current_day(self, day: Any) -> None:
        """Advance the PIT cutoff to the snapshot day being replayed."""
        self._current_day = day

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """PIT price context for the current backtest day.

        DECISION-INSTANT SEMANTICS (panel round, 2026-07-12): the replayed
        decision happens AT day-D's close — the fabricated contract's
        reference price IS day-D's close (``outcome_yes`` compares day-D+1's
        close against it), so day-D's completed bar is definitionally known
        at decision time and the ``<=`` slice is NOT look-ahead. What must
        never appear is the OUTCOME bar (D+1) — the slice excludes it by
        construction, and the invariant is pinned by test.
        """
        if not self._price_frames or self._current_day is None:
            return {}
        asset = (metadata.extra or {}).get("asset") or "BTC"
        df = self._price_frames.get(asset)
        if df is None or getattr(df, "empty", True):
            return {}
        # PIT slice: bars up to and including the current backtest day only.
        cut = df[df["date"].dt.date <= self._current_day].tail(_BT_CONTEXT_LOOKBACK_BARS)
        if cut.empty:
            return {}
        spot = float(cut["close"].iloc[-1])
        return {
            "prices": cut,
            # The LAST INCLUDED BAR's own timestamp, NOT wall-clock now() —
            # the extractor computes windows relative to as_of, so a live
            # timestamp would break the replay's point-in-time framing, and
            # a midnight-of-D stamp would ambiguously read as start-of-day.
            "as_of": cut["date"].iloc[-1].to_pydatetime(),
            "spot_price": spot,
        }


class _FixedProbModel(PredictionModel):
    """Model that returns a fixed probability -- used when no real model is available."""

    def __init__(self, probability: float = 0.5) -> None:
        self._prob = probability

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        return {
            "probability": self._prob,
            "confidence": 0.5,
            "should_trade": True,
        }

    @property
    def is_loaded(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# Data loaders
# ---------------------------------------------------------------------------


def _load_crypto_price_frames(data_dir: str) -> dict[str, Any]:
    """Load per-asset DAILY OHLCV frames from the CryptoDataStore layout.

    Only ``{ASSET}_1d.parquet`` files qualify — the store keeps 5m/1h bars,
    funding/OI/IV series and training artifacts in the same directory, and
    concatenating everything (the pre-fix behaviour) minted hundreds of
    duplicate contracts per day (every intraday bar became one) plus NaN
    spot prices from the non-OHLCV frames. Asset comes from the FILENAME —
    the frames carry no asset column.

    Frames are returned FULL-HISTORY (no date filtering): the prediction
    context needs bars from before the backtest start so day-1 features
    (ret_90d, …) aren't NaN.
    """
    import pandas as pd

    frames: dict[str, Any] = {}
    data_path = Path(data_dir)
    if not data_path.exists():
        return frames
    for pf in sorted(data_path.glob("*_1d.parquet")):
        asset = pf.stem.removesuffix("_1d").upper()
        try:
            df = pd.read_parquet(pf)
        except Exception:
            logger.debug("Failed to read %s", pf, exc_info=True)
            continue
        date_col = next(
            (c for c in ("date", "timestamp", "Date", "time", "datetime") if c in df.columns),
            None,
        )
        if date_col is None or "close" not in df.columns:
            continue
        df = df.copy()
        df["date"] = pd.to_datetime(df[date_col], utc=True, errors="coerce")
        df = df.dropna(subset=["date", "close"]).sort_values("date").reset_index(drop=True)
        if not df.empty:
            frames[asset] = df
    return frames


def _load_crypto_data(data_dir: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    """Load crypto OHLCV data from parquet and return daily snapshots.

    Each snapshot contains contract-like entries with prices and outcomes.
    Returns list of dicts: {date, contracts: [{id, mid_price, outcome_yes}]}

    Prefers the per-asset daily frames (one contract per asset per day —
    the honest unit of a "will it close higher tomorrow?" replay). Falls
    back to the legacy concat-everything path only when no ``*_1d.parquet``
    exists (generic domains reuse this loader on arbitrary parquet dirs).
    """
    import pandas as pd

    daily = _load_crypto_price_frames(data_dir)
    if daily:
        start_d = pd.Timestamp(start_date, tz="UTC").date()
        end_d = pd.Timestamp(end_date, tz="UTC").date()
        # date → asset → (close, next_close)
        by_date: dict[Any, list[dict[str, Any]]] = {}
        for asset, df in daily.items():
            dates = df["date"].dt.date
            closes = df["close"].astype(float)
            for i in range(len(df)):
                d = dates.iloc[i]
                if d < start_d or d > end_d:
                    continue
                outcome_yes: bool | None = None
                if i + 1 < len(df):
                    outcome_yes = float(closes.iloc[i + 1]) > float(closes.iloc[i])
                by_date.setdefault(d, []).append(
                    {
                        "contract_id": f"BT-crypto-{asset}-{d}",
                        "asset": asset,
                        "spot_price": float(closes.iloc[i]),
                        "mid_price_cents": 50,
                        "outcome_yes": outcome_yes,
                    }
                )
        return [{"date": str(d), "contracts": by_date[d]} for d in sorted(by_date.keys())]

    data_path = Path(data_dir)
    if not data_path.exists():
        logger.warning("Data directory %s does not exist", data_dir)
        return []

    # Look for parquet files (CryptoDataStore pattern)
    parquet_files = sorted(data_path.glob("*.parquet"))
    if not parquet_files:
        # Try subdirectories
        parquet_files = sorted(data_path.glob("**/*.parquet"))

    if not parquet_files:
        logger.warning("No parquet files found in %s", data_dir)
        return []

    # Load and concatenate
    frames = []
    for pf in parquet_files:
        try:
            df = pd.read_parquet(pf)
            frames.append(df)
        except Exception:
            logger.debug("Failed to read %s", pf, exc_info=True)
            continue

    if not frames:
        return []

    df = pd.concat(frames, ignore_index=True)

    # Ensure we have a date column
    date_col = None
    for candidate in ("date", "timestamp", "Date", "time", "datetime"):
        if candidate in df.columns:
            date_col = candidate
            break

    if date_col is None:
        logger.warning("No date column found in parquet data")
        return []

    df[date_col] = pd.to_datetime(df[date_col], utc=True, errors="coerce")
    df = df.dropna(subset=[date_col])
    df = df.sort_values(date_col)

    # Filter date range
    start_dt = pd.Timestamp(start_date, tz="UTC")
    end_dt = pd.Timestamp(end_date, tz="UTC")
    df = df[(df[date_col] >= start_dt) & (df[date_col] <= end_dt)]

    if df.empty:
        logger.warning("No data in range %s to %s", start_date, end_date)
        return []

    # Find price column
    price_col = None
    for candidate in ("close", "Close", "price", "mid_price"):
        if candidate in df.columns:
            price_col = candidate
            break

    if price_col is None:
        logger.warning("No price column found in parquet data")
        return []

    # Find asset column
    asset_col = None
    for candidate in ("asset", "symbol", "ticker", "Asset"):
        if candidate in df.columns:
            asset_col = candidate
            break

    # Group by date and generate daily snapshots
    snapshots: list[dict[str, Any]] = []
    grouped = df.groupby(df[date_col].dt.date)

    dates_sorted = sorted(grouped.groups.keys())
    for i, date in enumerate(dates_sorted):
        group = grouped.get_group(date)
        contracts: list[dict[str, Any]] = []

        for _, row in group.iterrows():
            asset = str(row[asset_col]) if asset_col else "BTC"
            price = float(row[price_col])

            # For prediction markets, convert spot price to implied probability
            # (mid_price_cents: 1-99). For crypto spot, we fabricate binary
            # contracts: "will BTC close higher tomorrow?"
            # Look ahead to next date for outcome
            outcome_yes = None
            if i + 1 < len(dates_sorted):
                next_date = dates_sorted[i + 1]
                next_group = grouped.get_group(next_date)
                if asset_col:
                    next_rows = next_group[next_group[asset_col] == asset]
                else:
                    next_rows = next_group
                if not next_rows.empty:
                    next_price = float(next_rows[price_col].iloc[0])
                    outcome_yes = next_price > price

            # Convert to implied prob: use a simple momentum-based heuristic
            # or a fixed 50 if no history. The real model will override this.
            mid_price_cents = 50  # Neutral implied prob

            contract_id = f"BT-crypto-{asset}-{date}"
            contracts.append(
                {
                    "contract_id": contract_id,
                    "asset": asset,
                    "spot_price": price,
                    "mid_price_cents": mid_price_cents,
                    "outcome_yes": outcome_yes,
                }
            )

        snapshots.append(
            {
                "date": str(date),
                "contracts": contracts,
            }
        )

    return snapshots


def _load_equities_data(data_dir: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    """Load equities data from parquet and return daily snapshots."""
    import pandas as pd

    data_path = Path(data_dir)
    if not data_path.exists():
        logger.warning("Data directory %s does not exist", data_dir)
        return []

    parquet_files = sorted(data_path.glob("*.parquet"))
    if not parquet_files:
        parquet_files = sorted(data_path.glob("**/*.parquet"))

    if not parquet_files:
        logger.warning("No parquet files found in %s", data_dir)
        return []

    frames = []
    for pf in parquet_files:
        try:
            df = pd.read_parquet(pf)
            frames.append(df)
        except Exception:
            logger.debug("Failed to read %s", pf, exc_info=True)
            continue

    if not frames:
        return []

    df = pd.concat(frames, ignore_index=True)

    # Find columns
    date_col = None
    for candidate in ("date", "timestamp", "Date", "time"):
        if candidate in df.columns:
            date_col = candidate
            break
    if date_col is None:
        return []

    price_col = None
    for candidate in ("close", "Close", "price", "adj_close"):
        if candidate in df.columns:
            price_col = candidate
            break
    if price_col is None:
        return []

    ticker_col = None
    for candidate in ("ticker", "symbol", "Ticker", "Symbol"):
        if candidate in df.columns:
            ticker_col = candidate
            break

    df[date_col] = pd.to_datetime(df[date_col], utc=True, errors="coerce")
    # Drop rows with NaT dates or NaN prices
    df = df.dropna(subset=[date_col])
    if price_col:
        df = df[pd.to_numeric(df[price_col], errors="coerce").notna()]
    df = df.sort_values(date_col)
    start_dt = pd.Timestamp(start_date, tz="UTC")
    end_dt = pd.Timestamp(end_date, tz="UTC")
    df = df[(df[date_col] >= start_dt) & (df[date_col] <= end_dt)]

    if df.empty:
        return []

    grouped = df.groupby(df[date_col].dt.date)
    dates_sorted = sorted(grouped.groups.keys())
    snapshots: list[dict[str, Any]] = []

    for i, date in enumerate(dates_sorted):
        group = grouped.get_group(date)
        contracts: list[dict[str, Any]] = []

        for _, row in group.iterrows():
            ticker = str(row[ticker_col]) if ticker_col else "SPY"
            try:
                price = float(row[price_col])
            except (ValueError, TypeError):
                continue

            outcome_yes: bool | None = None
            if i + 1 < len(dates_sorted):
                next_group = grouped.get_group(dates_sorted[i + 1])
                if ticker_col:
                    next_rows = next_group[next_group[ticker_col] == ticker]
                else:
                    next_rows = next_group
                if not next_rows.empty:
                    next_price = float(next_rows[price_col].iloc[0])
                    outcome_yes = next_price > price

            contract_id = f"BT-equities-{ticker}-{date}"
            contracts.append(
                {
                    "contract_id": contract_id,
                    "asset": ticker,
                    "spot_price": price,
                    "mid_price_cents": 50,
                    "outcome_yes": outcome_yes,
                }
            )

        snapshots.append({"date": str(date), "contracts": contracts})

    return snapshots


# Domains whose historical data lives in PostgreSQL (or, for economics, an
# event list) rather than parquet under data/{domain}/. WalkForwardLiveBacktester
# has no PG loader, so the generic parquet glob below would silently return []
# and run() would emit a zeroed LiveBacktestResult — a silent footgun. Fail loudly
# and name the real, PG-aware backtester instead. The autopilot already routes
# these correctly (sibyl.autopilot.retrain_loop._run_walk_forward); this guard
# protects ad-hoc callers (e.g. `sibyl walk-forward nfl`).
_PG_BACKED_DOMAINS: dict[str, str] = {
    "nfl": "sibyl.domains.nfl.backtest.NFLBacktester (postgres games/plays)",
    "mlb": "sibyl.domains.mlb.backtest.MLBBacktester (postgres mlb_games)",
    "nhl": "sibyl.domains.nhl.backtest.NHLBacktester (postgres nhl_games)",
    "economics": "sibyl.domains.economics.backtest.EconomicsBacktester (event list)",
}


def _load_data(domain: str, data_dir: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    """Dispatch to the domain-specific data loader.

    Raises:
        ValueError: when ``domain`` is PG-backed (nfl/mlb/nhl/economics) and no
            explicit ``data_dir`` of parquet snapshots was supplied — that domain
            has no parquet on disk, so a silent zeroed backtest would result.
    """
    if domain == "crypto":
        resolved_dir = data_dir or "data/crypto"
        return _load_crypto_data(resolved_dir, start_date, end_date)
    elif domain == "equities":
        resolved_dir = data_dir or "data/equities"
        return _load_equities_data(resolved_dir, start_date, end_date)
    else:
        if domain in _PG_BACKED_DOMAINS and not data_dir:
            raise ValueError(
                f"WalkForwardLiveBacktester is parquet-only and has no loader for the "
                f"PG-backed domain {domain!r}: its history lives in PostgreSQL, not "
                f"data/{domain}/*.parquet, so this backtest would silently produce a "
                f"zeroed result. Use {_PG_BACKED_DOMAINS[domain]} instead — the autopilot "
                f"routes it via sibyl.autopilot.retrain_loop._run_walk_forward, and "
                f"`sibyl backtest {domain}` exposes it on the CLI. To force the parquet "
                f"path anyway, pass an explicit data_dir of pre-materialized snapshots."
            )
        # Generic loader: try any parquet files in the data dir
        resolved_dir = data_dir or f"data/{domain}"
        return _load_crypto_data(resolved_dir, start_date, end_date)


# ---------------------------------------------------------------------------
# Model loader
# ---------------------------------------------------------------------------


def _load_model(domain: str, model_dir: str) -> PredictionModel:
    """Load the real production model for the given domain.

    Falls back to a fixed-probability stub if the model cannot be loaded.
    """
    if not model_dir or not Path(model_dir).exists():
        logger.warning("Model directory %s not found, using fixed-probability stub", model_dir)
        return _FixedProbModel(0.55)

    loaded: PredictionModel | None = None
    m: PredictionModel
    try:
        if domain == "crypto":
            from sibyl.domains.crypto.model import CryptoPredictionModel

            m = CryptoPredictionModel(model_dir=model_dir)
            # Crypto's load() is lazy (called on first predict_full); the
            # backtester needs it loaded eagerly so the `_loaded` gate
            # below correctly distinguishes "model artifact present + valid"
            # from "model artifact missing/corrupt → fall back to BS".
            # F11-crypto: without this, every crypto baseline returns
            # {sharpe: 0.0, hit_rate: 0.0} because _loaded stays False.
            if hasattr(m, "load") and not getattr(m, "_loaded", False):
                try:
                    m.load()
                except Exception:  # noqa: BLE001
                    logger.warning("CryptoPredictionModel.load() raised", exc_info=True)
            if getattr(m, "_loaded", False):
                loaded = m
            else:
                logger.warning("Crypto model failed to load from %s", model_dir)
        elif domain == "nfl":
            from sibyl.domains.nfl.model import NFLPredictionModel

            m = NFLPredictionModel(model_dir=model_dir)
            if getattr(m, "_loaded", False):
                loaded = m
        elif domain == "equities":
            from sibyl.domains.equities.model import EquitiesPredictionModel

            m = EquitiesPredictionModel(model_dir=model_dir)
            if getattr(m, "_loaded", False):
                loaded = m
        elif domain == "economics":
            from sibyl.domains.economics.model import EconomicsPredictionModel

            m = EconomicsPredictionModel()
            if getattr(m, "_loaded", False):
                loaded = m
        elif domain == "mlb":
            from sibyl.domains.mlb.model import MLBPredictionModel

            m = MLBPredictionModel(model_dir=model_dir)
            if getattr(m, "_loaded", False):
                loaded = m
        elif domain == "nhl":
            from sibyl.domains.nhl.model import NHLPredictionModel

            m = NHLPredictionModel(model_dir=model_dir)
            if getattr(m, "_loaded", False):
                loaded = m
        elif domain == "weather":
            from sibyl.domains.weather.model import WeatherPredictionModel

            m = WeatherPredictionModel(model_dir=model_dir)
            if getattr(m, "_loaded", False):
                loaded = m
    except Exception:
        logger.warning(
            "Failed to load %s model from %s, using stub",
            domain,
            model_dir,
            exc_info=True,
        )

    if loaded is not None:
        return loaded
    return _FixedProbModel(0.55)


# ---------------------------------------------------------------------------
# Backtester
# ---------------------------------------------------------------------------


class WalkForwardLiveBacktester:
    """Replay historical data through the production trading pipeline.

    Uses the SAME DirectionalStrategy, RiskManager, TradeExecutor, and
    PnLTracker as live trading. The only difference is the data source
    (historical parquet files instead of live exchange API).

    The backtest loops over daily snapshots:
      1. Load historical OHLCV data for that date
      2. Register contracts on the PaperMarketClient and set prices
      3. Run one poll_cycle() through the production pipeline
      4. Record equity, positions, signals
      5. At contract expiry (next day for daily contracts), settle
         using historical outcomes
    """

    def __init__(self, config: LiveBacktestConfig) -> None:
        self._config = config
        self._paper_client: PaperMarketClient | None = None
        self._strategy: DirectionalStrategy | None = None
        self._risk_manager: RiskManager | None = None
        self._executor: TradeExecutor | None = None
        self._pnl_tracker: PnLTracker | None = None
        self._settlement_bus: SettlementBus | None = None
        self._registry: DomainRegistry | None = None
        # The backtest plugin — held so run() can feed it the PIT price
        # frames + advance its current-day cutoff (crypto ML context).
        self._plugin: _BacktestPlugin | None = None

        # Outcome tracking: contract_id -> outcome_yes (resolved at next day)
        self._pending_outcomes: dict[str, bool] = {}
        # Signal registry for settlement event pairing
        self._signal_registry: dict[str, dict[str, Any]] = {}

        # Futures-pipeline drivers (lazy-built when enable_futures_pipeline=True).
        # Stay None when the flag is off so the existing code path runs
        # identically to the pre-futures backtester.
        self._futures_mtm_driver: Any = None
        self._futures_margin_enforcer: Any = None
        self._futures_roll_driver: Any = None

    def _build_trading_stack(
        self, model: PredictionModel
    ) -> tuple[
        PaperMarketClient,
        DirectionalStrategy,
        RiskManager,
        TradeExecutor,
        PnLTracker,
        SettlementBus,
    ]:
        """Build the same components as the production LiveTrader.

        Returns (client, strategy, risk_manager, executor, pnl_tracker, bus).
        """
        cfg = self._config
        bankroll = cfg.initial_capital_cents

        # 1. Paper exchange
        client = PaperMarketClient(
            initial_balance_cents=bankroll,
            default_spread_cents=2,
            ioc_mode=True,
        )

        # 2. Domain registry with the real model
        registry = DomainRegistry()
        plugin = _BacktestPlugin(model, domain_name=cfg.domain)
        self._plugin = plugin
        registry.register(plugin)

        # 3. Strategy (same as production DirectionalStrategy).
        # Backtesting uses a permissive prediction quality gate: options-chain
        # features are structurally NaN in historical replay (Deribit data was
        # not captured at that point in time), so the 30% NaN-ratio threshold
        # would silence every prediction.  Expert-failure rate is similarly
        # N/A — DL experts are intentionally absent from the candidate artifact
        # under evaluation.  All other checks (confidence floor, should_trade,
        # dead zone) remain active.  This mirrors the RiskManager relaxations
        # in step 4 below (enforce_feature_health=False, etc.).
        _bt_quality_gate = PredictionQualityGate(
            PredictionQualityConfig(
                max_nan_ratio=1.0,  # options features always NaN in BT — don't block
                max_expert_failure_ratio=1.0,  # DL experts absent by design in BT
            )
        )
        strategy = DirectionalStrategy(
            config=DirectionalConfig(
                min_edge_cents=cfg.min_edge_cents,
                bankroll_cents=bankroll,
                prediction_cache_seconds=0,  # No caching in backtest
                max_contracts_per_signal=cfg.max_contracts_per_signal,
            ),
            registry=registry,
            quality_gate=_bt_quality_gate,
        )

        # 4. Risk manager (production 6-layer hierarchy)
        risk_mgr = RiskManager(
            bankroll_cents=bankroll,
            config=RiskManagerConfig(
                limit_config=LimitConfig(
                    max_position_pct=cfg.max_position_pct,
                    max_exposure_pct=cfg.max_exposure_pct,
                ),
                kill_switch_config=KillSwitchConfig(
                    max_daily_loss_pct=cfg.max_daily_loss_pct,
                    max_drawdown_pct=cfg.max_drawdown_pct,
                    max_consecutive_errors=100,
                ),
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # 5. Executor with cost model
        executor = TradeExecutor(
            client,
            config=ExecutorConfig(cost_model=cfg.cost_model),
        )

        # 6. PnL tracker
        pnl = PnLTracker(initial_equity_cents=bankroll)

        # 7. Settlement bus
        bus = SettlementBus()

        self._registry = registry
        return client, strategy, risk_mgr, executor, pnl, bus

    def _build_futures_drivers(self, bus: SettlementBus) -> None:
        """Instantiate the futures-pipeline drivers (Phase 1 chunk D.6 + final).

        Wires three drivers:
          * BacktestMtmDriver — wraps a MarkToMarketSettler whose
            MarkPriceFetcher reads from config.futures_settlement_prices.
          * BacktestMarginEnforcer — wraps a default-config MarginManager.
          * BacktestRollDriver — wraps a RollScheduler over the
            FuturesContractRegistry.

        No-op when ``config.enable_futures_pipeline`` is False — leaves
        the three driver attributes at None and run() skips the per-day
        step entirely.
        """
        if not self._config.enable_futures_pipeline:
            return

        from sibyl.backtesting.futures_drivers import (
            BacktestMarginEnforcer,
            BacktestMtmDriver,
            BacktestRollDriver,
        )
        from sibyl.learning.mtm_settler import MarkToMarketSettler
        from sibyl.markets.futures_registry import FuturesContractRegistry
        from sibyl.markets.roll_scheduler import RollScheduler
        from sibyl.risk.margin_manager import MarginManager

        prices = self._config.futures_settlement_prices

        def _fetch_settle(contract_id: str, settle_date) -> int | None:
            return prices.get((contract_id, settle_date.isoformat()))

        def _resolve_instrument_id(position) -> str | None:
            cid = position.contract_id
            # Heuristic: only emit instrument_id for contract IDs matching
            # the futures suffix convention (3-char suffix, e.g. "ESM26").
            if len(cid) < 4:
                return None
            suffix = cid[-3:]
            if suffix[0] not in "FGHJKMNQUVXZ" or not suffix[1:].isdigit():
                return None
            return f"future:cme:{cid}"

        settler = MarkToMarketSettler(
            bus=bus,
            fetch_settlement_price=_fetch_settle,
            resolve_instrument_id=_resolve_instrument_id,
            venue="backtest",
        )
        registry = FuturesContractRegistry()
        scheduler = RollScheduler(registry)
        margin_mgr = MarginManager()

        self._futures_mtm_driver = BacktestMtmDriver(settler=settler)
        self._futures_margin_enforcer = BacktestMarginEnforcer(manager=margin_mgr)
        self._futures_roll_driver = BacktestRollDriver(scheduler=scheduler)

    async def _step_futures_pipeline(
        self,
        today,
        positions: list,
        equity_cents: int,
        result: LiveBacktestResult,
    ) -> bool:
        """Run all three futures drivers for one simulated day.

        Returns True when the run should abort (margin call hit and
        ``config.futures_abort_on_margin_call=True``). Otherwise returns
        False and the run continues. Updates the in-flight result with
        per-day driver counters so the final summary reflects pipeline
        activity.
        """
        if self._futures_mtm_driver is None:
            return False

        mtm_events = self._futures_mtm_driver.step(today, positions)
        result.mtm_events_emitted += len(mtm_events)

        roll_signals = self._futures_roll_driver.step(today, positions)
        result.roll_signals_emitted += len(roll_signals)
        # Roll-signal-to-Order conversion deferred — the executor doesn't
        # yet have a calendar-spread surface. Phase 1 paper-trading
        # validates the roll detector logic; Order conversion lands in
        # a follow-up.

        margin_event = self._futures_margin_enforcer.step(today, positions, equity_cents)
        if margin_event is not None:
            result.margin_call_events += 1
            logger.warning(
                "Backtest futures pipeline: margin call on %s (utilization=%.1f%%); "
                "%d candidates for forced reduction",
                today,
                margin_event.utilization_pct * 100,
                len(margin_event.forced_reduce_candidates),
            )
            if self._config.futures_abort_on_margin_call:
                result.futures_pipeline_aborted = True
                logger.error("Backtest aborting on margin call (futures_abort_on_margin_call=True)")
                return True
        return False

    async def run(self) -> LiveBacktestResult:
        """Run the full walk-forward backtest and return results."""
        cfg = self._config

        # Load historical data
        snapshots = _load_data(cfg.domain, cfg.data_dir, cfg.start_date, cfg.end_date)
        if not snapshots:
            logger.error("No historical data loaded for backtest")
            return LiveBacktestResult(initial_capital_cents=cfg.initial_capital_cents)

        logger.info(
            "Loaded %d daily snapshots from %s to %s",
            len(snapshots),
            cfg.start_date,
            cfg.end_date,
        )

        # Load model
        model = _load_model(cfg.domain, cfg.model_dir)

        # Build production trading stack
        client, strategy, risk_mgr, executor, pnl, bus = self._build_trading_stack(model)
        self._paper_client = client
        self._strategy = strategy
        self._risk_manager = risk_mgr
        self._executor = executor
        self._pnl_tracker = pnl
        self._settlement_bus = bus

        # Build futures-pipeline drivers (no-op when flag is off)
        self._build_futures_drivers(bus)

        # Wire fill callback (same as LiveTrader.start())
        executor.on_fill = self._on_fill_callback
        await strategy.on_start()

        # PIT price context for the crypto ML path (OPS #2146): hand the
        # plugin the full-history daily frames once; the per-day loop below
        # advances its cutoff so every prediction sees only past bars.
        if cfg.domain == "crypto" and self._plugin is not None:
            frames = _load_crypto_price_frames(cfg.data_dir or "data/crypto")
            self._plugin.set_price_frames(frames)
            if not frames:
                logger.warning(
                    "crypto backtest: no *_1d.parquet frames in %s — the ML "
                    "path will run without price context (BS-baseline only)",
                    cfg.data_dir or "data/crypto",
                )

        # Tracking
        equity_curve: list[tuple[str, int]] = []
        total_signals_generated = 0
        total_signals_approved = 0
        total_signals_blocked = 0
        daily_returns: list[float] = []
        peak_equity = cfg.initial_capital_cents
        max_drawdown_pct = 0.0
        futures_result = LiveBacktestResult(initial_capital_cents=cfg.initial_capital_cents)

        prev_equity = cfg.initial_capital_cents

        # Wall-clock budget: a slow/degenerate feed can otherwise churn for
        # hours and SIGTERM the autopilot-retrain sweep (OPS #2146). Checked
        # synchronously at the top of each day so it fires even while the
        # per-day work is CPU-bound (an asyncio timeout can't interrupt a
        # coroutine that never yields to the event loop).
        budget = cfg.max_runtime_seconds
        run_start = time.monotonic()
        timed_out = False

        for day_idx, snapshot in enumerate(snapshots):
            if budget is not None and budget > 0 and time.monotonic() - run_start > budget:
                logger.warning(
                    "Walk-forward backtest (%s) exceeded its %.0fs wall-clock "
                    "budget after %d/%d days; stopping early with a partial "
                    "result (timed_out=True). A stale/empty feed can otherwise "
                    "churn for hours and SIGTERM the autopilot-retrain sweep.",
                    cfg.domain,
                    budget,
                    day_idx,
                    len(snapshots),
                )
                timed_out = True
                break

            date_str = snapshot["date"]
            contracts = snapshot["contracts"]

            if not contracts:
                continue

            # Advance the plugin's PIT cutoff to today (crypto ML context).
            if self._plugin is not None:
                from datetime import date as _pit_date

                try:
                    self._plugin.set_current_day(_pit_date.fromisoformat(date_str))
                except ValueError:
                    pass

            # Step 1: Settle any pending contracts from previous days
            self._settle_pending(client, pnl, bus)

            # Step 1b: Futures pipeline (no-op when disabled)
            if self._futures_mtm_driver is not None:
                from datetime import date as _date

                try:
                    today = _date.fromisoformat(date_str)
                except ValueError:
                    today = None
                if today is not None:
                    positions_now = await client.get_positions()
                    abort = await self._step_futures_pipeline(
                        today,
                        positions_now,
                        pnl.total_equity_cents,
                        futures_result,
                    )
                    if abort:
                        break

            # Step 2: Reset daily loss tracking on the risk manager
            if day_idx % cfg.rebalance_interval_days == 0:
                equity = pnl.total_equity_cents
                risk_mgr.new_trading_day(equity)

            # Step 3: Register contracts and set prices on paper exchange
            contract_ids = []
            for c in contracts:
                cid = c["contract_id"]
                mid = c["mid_price_cents"]

                if cid not in client._contracts:
                    client.register_contract(
                        cid,
                        mid_price_cents=mid,
                        title=f"Backtest {c.get('asset', '')} {date_str}",
                        contract_type=ContractType.CUSTOM,
                        domain=cfg.domain,
                    )
                else:
                    client.set_price(cid, mid)

                contract_ids.append(cid)

                # Store outcome for settlement (resolved next day)
                if c.get("outcome_yes") is not None:
                    self._pending_outcomes[cid] = c["outcome_yes"]

            # Step 4: Run one production poll cycle
            # Fetch positions
            positions = await client.get_positions()
            await strategy.on_cycle_start(positions=positions)

            for cid in contract_ids:
                if risk_mgr.kill_switch.is_triggered:
                    break

                try:
                    md = await client.get_market_data(cid)
                    ob = await client.get_orderbook(cid)

                    if md.last_price_cents is None or md.last_price_cents <= 0:
                        continue

                    # Generate signals via the production strategy
                    signals = await strategy.on_market_data(cid, md, ob, positions=positions)

                    for signal in signals:
                        total_signals_generated += 1

                        if executor.queue_full:
                            total_signals_blocked += 1
                            continue

                        # Risk check (same as LiveTrader._handle_market_data)
                        result = risk_mgr.check_signal(signal, positions=positions, orderbook=ob)

                        if result.approved:
                            total_signals_approved += 1
                            self._signal_registry[signal.contract_id] = {
                                "model_prob": signal.model_prob,
                                "side": signal.side.value,
                                "price_cents": signal.price_cents,
                                "edge_cents": signal.edge_cents,
                                "quantity": signal.quantity,
                            }
                            await executor.submit_signal(result.signal)
                            # Refresh positions after trade
                            positions = await client.get_positions()
                        else:
                            total_signals_blocked += 1

                except Exception:
                    logger.debug("Error processing %s on %s", cid, date_str, exc_info=True)

            # Step 5: Mark-to-market equity update
            market_prices: dict[str, int] = {}
            for c in contracts:
                cid = c["contract_id"]
                if cid in client._markets:
                    market_prices[cid] = client._markets[cid].mid_price_cents

            if market_prices:
                pnl.update_unrealized_from_market(market_prices)
                equity = pnl.total_equity_cents
                risk_mgr.update_equity(equity)
                risk_mgr.update_bankroll(equity)
                strategy.update_bankroll(equity)
            else:
                equity = pnl.total_equity_cents

            equity_curve.append((date_str, equity))

            # Track daily return
            if prev_equity > 0:
                daily_ret = (equity - prev_equity) / prev_equity
            else:
                daily_ret = 0.0
            daily_returns.append(daily_ret)
            prev_equity = equity

            # Track drawdown
            if equity > peak_equity:
                peak_equity = equity
            if peak_equity > 0:
                dd = (peak_equity - equity) / peak_equity * 100.0
                if dd > max_drawdown_pct:
                    max_drawdown_pct = dd

            logger.debug(
                "Day %s: equity=%d signals=%d approved=%d",
                date_str,
                equity,
                total_signals_generated,
                total_signals_approved,
            )

        # Final settlement of any remaining positions
        self._settle_pending(client, pnl, bus)

        # Force-settle any remaining open positions at break-even
        for cid in list(pnl.open_position_ids):
            outcome = self._pending_outcomes.get(cid)
            if outcome is not None:
                pnl.settle_contract(cid, outcome)
                client.settle_contract(cid, outcome)
            else:
                # No known outcome -- settle as loss (conservative)
                pnl.settle_contract(cid, False)
                client.settle_contract(cid, False)

        await strategy.on_stop()

        # Compute result metrics
        final_equity = pnl.total_equity_cents
        initial = cfg.initial_capital_cents

        total_return_pct = ((final_equity - initial) / initial * 100.0) if initial > 0 else 0.0

        # Annualized return
        days = len(equity_curve)
        if days > 1 and initial > 0 and final_equity > 0:
            years = days / 365.0
            if years > 0:
                annualized = ((final_equity / initial) ** (1.0 / years) - 1.0) * 100.0
            else:
                annualized = 0.0
        else:
            annualized = 0.0

        # Sharpe ratio (annualized, daily returns)
        if len(daily_returns) > 1:
            import numpy as np

            returns_arr = np.array(daily_returns)
            mean_ret = float(np.mean(returns_arr))
            std_ret = float(np.std(returns_arr, ddof=1))
            if std_ret > 0:
                sharpe = mean_ret / std_ret * math.sqrt(252)
            else:
                sharpe = 0.0
        else:
            sharpe = 0.0

        return LiveBacktestResult(
            total_return_pct=total_return_pct,
            annualized_return_pct=annualized,
            sharpe_ratio=sharpe,
            max_drawdown_pct=max_drawdown_pct,
            total_trades=pnl.trade_count,
            win_rate=pnl.win_rate,
            equity_curve=equity_curve,
            signals_generated=total_signals_generated,
            signals_approved=total_signals_approved,
            signals_blocked=total_signals_blocked,
            days_traded=days,
            final_equity_cents=final_equity,
            initial_capital_cents=initial,
            mtm_events_emitted=futures_result.mtm_events_emitted,
            roll_signals_emitted=futures_result.roll_signals_emitted,
            margin_call_events=futures_result.margin_call_events,
            futures_pipeline_aborted=futures_result.futures_pipeline_aborted,
            timed_out=timed_out,
        )

    def _settle_pending(
        self,
        client: PaperMarketClient,
        pnl: PnLTracker,
        bus: SettlementBus,
    ) -> None:
        """Settle contracts whose outcomes are known."""
        open_ids = pnl.open_position_ids
        if not open_ids:
            return

        settled_ids: list[str] = []
        for cid in open_ids:
            outcome = self._pending_outcomes.get(cid)
            if outcome is None:
                continue

            # Settle on the paper client (credits balance)
            client.settle_contract(cid, outcome)

            # Settle on PnL tracker (realizes P&L)
            realized = pnl.settle_contract(cid, outcome)

            if realized is not None:
                sig_data = self._signal_registry.pop(cid, {})
                logger.debug(
                    "Settled %s: outcome=%s pnl=%+d",
                    cid,
                    "YES" if outcome else "NO",
                    realized,
                )
                # Publish settlement event
                from datetime import UTC, datetime

                from sibyl.learning.settlement_bus import SettlementEvent

                bus.publish(
                    SettlementEvent(
                        contract_id=cid,
                        predicted_prob=sig_data.get("model_prob", 0.5),
                        outcome=outcome,
                        realized_pnl_cents=realized,
                        side=sig_data.get("side", "yes"),
                        domain=self._config.domain,
                        settled_at=datetime.now(UTC),
                        # Panel backfill (3 legs, 2026-08-06): NO quantity here.
                        # sig_data carries the REQUESTED size, not a fill, and the
                        # live emit publishes qty only PAIRED with a measured fee —
                        # a qty-without-cost event is the one shape WS-3 forbids.
                    )
                )

            settled_ids.append(cid)

        # Remove settled contracts from pending
        for cid in settled_ids:
            self._pending_outcomes.pop(cid, None)

    def _on_fill_callback(self, order: Any, signal: Any) -> None:
        """Sync callback from executor on fill events.

        Mirrors LiveTrader._on_fill_callback but simplified for backtest.
        """
        if self._pnl_tracker is None:
            return

        fill_price = order.avg_fill_price_cents or order.price_cents
        self._pnl_tracker.record_fill(
            order.contract_id,
            order.side,
            fill_price,
            order.filled_quantity,
            fee_cents=getattr(order, "fee_cents", 0),
        )

        # Update equity on risk manager
        if self._risk_manager is not None:
            equity = self._pnl_tracker.total_equity_cents
            self._risk_manager.update_equity(equity)
