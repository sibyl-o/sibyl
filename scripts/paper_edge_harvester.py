#!/usr/bin/env python3
"""Multi-domain edge harvesting engine (paper mode).

Unified scanner that discovers contracts across all enabled domains,
computes model-based edges with cost-aware thresholds, and paper trades
the best opportunities with fractional Kelly sizing.

Unlike per-domain scripts (paper_economics_live.py), this consolidates
all domains into a single polling loop with domain-proportional allocation.

Usage:
    uv run python scripts/paper_edge_harvester.py
    uv run python scripts/paper_edge_harvester.py --config configs/paper_harvester.toml
    uv run python scripts/paper_edge_harvester.py --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("edge_harvester")


# ---------------------------------------------------------------------------
# Kalshi fee model
# ---------------------------------------------------------------------------

KALSHI_TAKER_RATE = 0.07


def kalshi_fee_cents(price_cents: float) -> float:
    """Round-trip Kalshi taker fee for a contract at price_cents.

    Fee = 0.07 * P * (1-P) per side; round-trip = 2× that.
    At 50¢: 3.50¢.  At 20¢: 2.24¢.  At 95¢: 0.665¢.
    """
    p = price_cents / 100.0
    return 2.0 * KALSHI_TAKER_RATE * p * (1.0 - p) * 100.0


def kalshi_rt_cost_cents(price_cents: float, slippage: float = 1.0) -> float:
    """Full round-trip cost: 2× (slippage + fee).

    At 50¢: 2×(1 + 1.75) = 5.50¢
    At 20¢: 2×(1 + 1.12) = 4.24¢
    At 95¢: 2×(1 + 0.33) = 2.66¢
    """
    return 2.0 * slippage + kalshi_fee_cents(price_cents)


# ---------------------------------------------------------------------------
# Polymarket fee model
# ---------------------------------------------------------------------------

POLYMARKET_FEE_RATE = 0.001  # 0.1% taker fee


def poly_fee_cents(price_cents: float) -> float:
    """Round-trip Polymarket taker fee. 0.1% per side × 2.

    At 50¢: 2 × 0.001 × 0.5 × 100 = 0.10¢
    At 20¢: 2 × 0.001 × 0.2 × 100 = 0.04¢
    """
    p = price_cents / 100.0
    return 2.0 * POLYMARKET_FEE_RATE * p * 100.0


def poly_rt_cost_cents(price_cents: float, slippage: float = 1.0) -> float:
    """Full round-trip cost: 2×slippage + fees.

    At 50¢: 2×1 + 0.10 = 2.10¢
    At 20¢: 2×1 + 0.04 = 2.04¢
    """
    return 2.0 * slippage + poly_fee_cents(price_cents)


def cost_based_min_edge(price_cents: float, buffer: int = 1) -> float:
    """Minimum edge needed to be profitable after costs.

    min_edge = rt_cost + buffer (default 1¢ safety margin).
    """
    return kalshi_rt_cost_cents(price_cents) + buffer


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _load_config(path: str) -> dict:
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

    with open(path, "rb") as f:
        return tomllib.load(f)


# ---------------------------------------------------------------------------
# Spot-freshness gate
# ---------------------------------------------------------------------------

# How many bar intervals the newest cached bar may lag *now* before the spot it
# implies is refused. Same value the crypto RV soak uses
# (``run_crypto_rv_soak.py::MAX_SPOT_STALE_INTERVALS``) and the same rationale:
# a `timestamp` is a bar OPEN, the current bar is still forming, and an ingest
# can miss one cycle — but 3 intervals is tight enough that a daily parquet can
# never masquerade as an hourly spot.
MAX_SPOT_STALE_INTERVALS = 3.0

# Assets whose spot backs the crypto scalar-bracket pricing path. Matches the
# `preload()` list; the gate is per-asset so a stale ETH cannot silence BTC.
SPOT_GATED_CRYPTO_ASSETS = ("BTC", "ETH")


# ---------------------------------------------------------------------------
# Domain adapter: wraps each domain's scanner + model + plugin
# ---------------------------------------------------------------------------


class DomainAdapter:
    """Wraps a domain's scanner, model, and plugin for the harvester."""

    def __init__(
        self,
        name: str,
        scanner: Any,
        model: Any,
        plugin: Any,
        parser: Any,
        allocation_pct: float,
        price_service: Any = None,
        spot_assets: tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.scanner = scanner
        self.model = model
        self.plugin = plugin
        self.parser = parser
        self.allocation_pct = allocation_pct
        # Spot-freshness gate (2026-08-01). Domains that price a contract off a
        # live underlying (crypto) hand their CryptoPriceService here so the
        # scan cycle can refresh it and abstain when it goes stale. Domains
        # with no live underlying (economics) leave it None and are never gated.
        self.price_service = price_service
        self.spot_assets = tuple(a.upper() for a in spot_assets)
        self._contract_cache: list[str] = []
        self._last_discovery: float = 0.0
        self._ctx_cache: dict[str, dict[str, Any]] = {}

    def clear_ctx_cache(self) -> None:
        """Clear prediction context cache (call once per scan cycle)."""
        self._ctx_cache.clear()

    async def refresh_spot_assets(self) -> frozenset[str]:
        """Refresh this domain's spot cache; return the assets with a FRESH spot.

        Both halves are load-bearing:

        * ``refresh()`` is what lets the cache MOVE. These services previously
          called only ``preload()`` at startup, so their spot was frozen for the
          whole process lifetime. Without a refresh here the staleness gate
          below would latch the daemon permanently silent after its first stale
          cycle instead of recovering when new bars land.
        * the ``spot_is_stale`` check is what stops a frozen cache from being
          priced. An edge is ``model_prob(spot) - market_mid``; the mid keeps
          moving and a frozen spot does not, so the "edge" grows without bound
          in whichever direction spot has drifted — and the scanner hands it to
          OCaml to execute. Abstaining costs a cycle of signal; serving a stale
          spot manufactures one.

        Fail-soft and fail-CLOSED: any refresh error drops that asset from the
        fresh set (a network blip abstains, it does not kill the daemon).
        """
        ps = self.price_service
        if ps is None:
            return frozenset()

        fresh: set[str] = set()
        for asset in self.spot_assets:
            try:
                await ps.refresh(asset)
            except Exception:  # noqa: BLE001 - a fetch blip must abstain, not crash
                logger.warning(
                    "[%s] spot refresh failed for %s — abstaining this cycle",
                    self.name,
                    asset,
                    exc_info=True,
                )
                continue
            try:
                stale = ps.spot_is_stale(asset, max_intervals=MAX_SPOT_STALE_INTERVALS)
            except Exception:  # noqa: BLE001 - unverifiable freshness == stale
                logger.warning(
                    "[%s] spot staleness check failed for %s — abstaining",
                    self.name,
                    asset,
                    exc_info=True,
                )
                continue
            if stale:
                age = ps.newest_bar_age_seconds(asset)
                logger.warning(
                    "[%s] ABSTAINING on %s — newest bar is %s old (limit %.0f intervals); "
                    "refusing to price contracts off a stale spot",
                    self.name,
                    asset,
                    f"{age:.0f}s" if age is not None else "unknown age",
                    MAX_SPOT_STALE_INTERVALS,
                )
                continue
            fresh.add(asset)
        return frozenset(fresh)

    def spot_is_usable(self, ticker: str, fresh_assets: frozenset[str]) -> bool:
        """Whether this contract may be priced given the cycle's fresh assets.

        Adapters with no ``price_service`` are unconstrained (economics prices
        off macro series, not a live spot). For a spot-gated adapter an
        unidentifiable asset fails CLOSED: if we cannot say which underlying the
        contract is priced against, we cannot say the price is current.
        """
        if self.price_service is None:
            return True
        try:
            metadata = self.parser.parse(ticker)
        except Exception:  # noqa: BLE001
            return False
        asset = metadata.extra.get("asset") if metadata is not None else None
        if not asset:
            return False
        return str(asset).upper() in fresh_assets

    async def discover_contracts(self) -> list[str]:
        """Discover active contracts via the domain scanner."""
        try:
            summary = await self.scanner.scan()
            tickers = []
            for m in summary.markets:
                if m.parsed is not None:
                    tickers.append(m.ticker)
            self._contract_cache = tickers
            self._last_discovery = time.monotonic()
            logger.info(
                "[%s] Discovered %d contracts",
                self.name,
                len(tickers),
            )
            return tickers
        except Exception:
            logger.warning("[%s] Contract discovery failed", self.name, exc_info=True)
            return self._contract_cache

    def predict(self, ticker: str) -> dict[str, Any] | None:
        """Run model prediction for a contract.

        Caches prediction context per indicator (economics) or domain
        (crypto) to avoid redundant HTTP calls across bracket contracts.
        """
        metadata = self.parser.parse(ticker)
        if metadata is None:
            return None
        try:
            # Cache key: indicator for economics, domain name for others
            cache_key = metadata.extra.get("indicator", self.name)
            if cache_key not in self._ctx_cache:
                self._ctx_cache[cache_key] = self.plugin.get_prediction_context(metadata)
            ctx = self._ctx_cache[cache_key]
            result = self.model.predict_full(ticker, metadata, **ctx)
            return result
        except Exception as e:
            logger.debug("[%s] Prediction failed for %s: %s", self.name, ticker, e)
            return None


# ---------------------------------------------------------------------------
# Edge Harvester
# ---------------------------------------------------------------------------


class EdgeHarvester:
    """Multi-domain edge harvesting paper trader."""

    def __init__(self, config: dict) -> None:
        self._raw = config
        trader = config.get("trader", {})
        strategy = config.get("strategy", {}).get("directional", {})
        risk = config.get("risk", {})

        # Core settings
        self._checkpoint_path = Path(
            trader.get("checkpoint_path", "data/paper_harvester_state.json")
        )
        self._poll_interval = trader.get("poll_interval_seconds", 30)
        self._bankroll_cents = risk.get("bankroll_cents", 10_000)
        self._max_drawdown_pct = risk.get("max_drawdown_pct", 0.15)
        self._max_position_pct = risk.get("max_position_pct", 0.10)
        self._max_exposure_pct = risk.get("max_total_exposure_pct", 0.60)
        self._auto_discover = trader.get("auto_discover_contracts", True)
        self._refresh_interval = trader.get(
            "contract_refresh_interval_seconds",
            1800.0,
        )

        # Strategy settings
        self._min_edge_mode = strategy.get("min_edge_mode", "cost_based")
        self._cost_buffer = strategy.get("cost_buffer_cents", 1)
        self._fixed_min_edge = strategy.get("min_edge_cents", 5)
        self._kelly_cap = strategy.get("kelly_fraction_cap", 0.10)
        self._max_contracts = strategy.get("max_contracts_per_signal", 20)
        self._cooldown_s = strategy.get("cooldown_seconds", 60)

        self._running = True
        self._domains: list[DomainAdapter] = []
        self._client: Any = None
        # httpx.AsyncClient owner — closed in _close_components so a restart
        # loop doesn't leak a connection pool per cycle.
        self._price_fetcher: Any = None

        # Cooldown tracker: ticker → last trade timestamp
        self._last_trade_time: dict[str, float] = {}

        # State
        self._state = self._load_state()

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Signal %d received, shutting down", signum)
        self._running = False

    # ── State management ──────────────────────────────────────

    def _load_state(self) -> dict:
        if self._checkpoint_path.exists():
            try:
                state = json.loads(self._checkpoint_path.read_text())
                logger.info(
                    "Loaded checkpoint: %d trades, %d positions",
                    state.get("trade_count", 0),
                    len(state.get("positions", {})),
                )
                return state
            except Exception:
                logger.warning("Corrupt checkpoint, starting fresh")

        return {
            "initial_equity_cents": self._bankroll_cents,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "positions": {},
            "pnl_history": [],
            "kill_switch": {"active": False},
            "drawdown": {"max_drawdown_pct": 0.0},
            "start_time": datetime.now(UTC).isoformat(),
            "trade_log": [],
            "domain_stats": {},
            "last_scan_time": None,
            "scan_count": 0,
            "errors": [],
        }

    def _save_state(self) -> None:
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    @property
    def _equity(self) -> int:
        return (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )

    # ── Component init ────────────────────────────────────────

    async def _init_components(self) -> None:
        """Initialize Kalshi client and all enabled domain adapters."""
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        auth = KalshiAuth.from_env()
        self._client = KalshiClient(auth=auth)
        logger.info("Kalshi client initialized")

        domains_cfg = self._raw.get("domains", {})

        # Crypto domain
        if domains_cfg.get("crypto", {}).get("enabled", False):
            adapter = await self._init_crypto(domains_cfg["crypto"])
            if adapter:
                self._domains.append(adapter)

        # Economics domain
        if domains_cfg.get("economics", {}).get("enabled", False):
            adapter = await self._init_economics(domains_cfg["economics"])
            if adapter:
                self._domains.append(adapter)

        logger.info(
            "Initialized %d domains: %s",
            len(self._domains),
            [d.name for d in self._domains],
        )

        # Initial contract discovery
        if self._auto_discover:
            for domain in self._domains:
                await domain.discover_contracts()

    async def _init_crypto(self, cfg: dict) -> DomainAdapter | None:
        """Initialize crypto domain adapter."""
        try:
            from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
            from sibyl.domains.crypto.data.price_service import CryptoPriceService
            from sibyl.domains.crypto.data.store import CryptoDataStore
            from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
            from sibyl.domains.crypto.model import CryptoPredictionModel
            from sibyl.domains.crypto.parser import CryptoContractParser
            from sibyl.domains.crypto.plugin import CryptoDomainPlugin

            model_dir = cfg.get("model_dir", "models/crypto_v11")
            data_dir = cfg.get("data_dir", "data/crypto")
            interval = cfg.get("price_interval", "1h")
            alloc = cfg.get("allocation_pct", 0.60)

            store = CryptoDataStore(data_dir)
            # `fetcher=` is load-bearing, and was MISSING (2026-08-01). Without
            # it this long-lived daemon could only ever serve the bar the
            # parquet held at startup: nothing in-process ingests, and no timer
            # writes 1h crypto bars at an hourly cadence (the crypto ingest
            # timers are daily + a 4-hourly 5m window), so even the honest
            # fetcher-less `refresh()` would find nothing new and the spot gate
            # below would keep the scanner permanently silent. Same fix, same
            # day, same bug class as `run_crypto_rv_soak.py::_build_price_service`.
            self._price_fetcher = CryptoDataFetcher()
            price_service = CryptoPriceService(
                store, fetcher=self._price_fetcher, interval=interval
            )
            price_service.preload(list(SPOT_GATED_CRYPTO_ASSETS))

            model = CryptoPredictionModel(model_dir=model_dir, interval=interval)
            parser = CryptoContractParser()
            plugin = CryptoDomainPlugin(
                model_dir=model_dir,
                config=cfg,
                price_service=price_service,
            )
            scanner = CryptoMarketScanner(self._client)

            logger.info(
                "Crypto domain ready (model=%s, interval=%s, alloc=%.0f%%)",
                model_dir,
                interval,
                alloc * 100,
            )
            return DomainAdapter(
                name="crypto",
                scanner=scanner,
                model=model,
                plugin=plugin,
                parser=parser,
                allocation_pct=alloc,
                price_service=price_service,
                spot_assets=SPOT_GATED_CRYPTO_ASSETS,
            )
        except Exception:
            logger.warning("Failed to init crypto domain", exc_info=True)
            return None

    async def _init_economics(self, cfg: dict) -> DomainAdapter | None:
        """Initialize economics domain adapter."""
        try:
            from sibyl.domains.economics.market_scanner import EconomicsMarketScanner
            from sibyl.domains.economics.model import EconomicsPredictionModel
            from sibyl.domains.economics.parser import EconomicsContractParser
            from sibyl.domains.economics.plugin import EconomicsDomainPlugin
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            model_dir = cfg.get("model_dir", "models/economics_bayesian_v3")
            data_dir = cfg.get("data_dir", "data/crypto")
            alloc = cfg.get("allocation_pct", 0.30)

            parser = EconomicsContractParser()
            scanner = EconomicsMarketScanner(self._client, parser)
            model = EconomicsPredictionModel(model_dir=model_dir)

            # Load macro data for prediction context
            macro_provider = MacroDataProvider(data_dir=data_dir)
            macro = macro_provider.load()
            plugin = EconomicsDomainPlugin(
                model_dir=model_dir,
                config=cfg,
                macro_data=macro,
            )

            logger.info(
                "Economics domain ready (model=%s, alloc=%.0f%%)",
                model_dir,
                alloc * 100,
            )
            return DomainAdapter(
                name="economics",
                scanner=scanner,
                model=model,
                plugin=plugin,
                parser=parser,
                allocation_pct=alloc,
            )
        except Exception:
            logger.warning("Failed to init economics domain", exc_info=True)
            return None

    async def _close_components(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._price_fetcher is not None:
            await self._price_fetcher.close()

    # ── Market data ───────────────────────────────────────────

    async def _fetch_market(self, ticker: str) -> dict[str, Any] | None:
        """Fetch live market data for a single ticker."""
        try:
            md = await self._client.get_market_data(ticker)
            return {
                "ticker": md.contract_id or ticker,
                "yes_bid": md.yes_bid_cents,
                "yes_ask": md.yes_ask_cents,
                "last_price": md.last_price_cents,
                "volume": md.volume_24h,
                "open_interest": md.open_interest,
                "mid": md.mid_cents,
                "spread": md.spread_cents,
            }
        except Exception as e:
            err_type = type(e).__name__
            if "NotFound" in err_type:
                logger.debug("Contract expired: %s", ticker)
            else:
                logger.debug("Market data fetch failed for %s: %s", ticker, e)
            return None

    # ── Edge computation ──────────────────────────────────────

    def _min_edge_for(self, mid_cents: float) -> float:
        """Compute minimum edge threshold for a given market mid price."""
        if self._min_edge_mode == "cost_based":
            return cost_based_min_edge(mid_cents, self._cost_buffer)
        return float(self._fixed_min_edge)

    def _compute_edge(
        self,
        ticker: str,
        domain: str,
        market: dict[str, Any],
        prediction: dict[str, Any],
    ) -> dict[str, Any]:
        """Compute edge between model probability and market mid."""
        model_prob = prediction["probability"]
        model_cents = model_prob * 100.0
        mid_cents = market["mid"]

        if mid_cents <= 0:
            mid_cents = float(market["last_price"])
        if mid_cents <= 0:
            return {"ticker": ticker, "actionable": False, "reason": "no_price"}

        gross_edge = model_cents - mid_cents
        rt_cost = kalshi_rt_cost_cents(mid_cents)
        net_edge = abs(gross_edge) - rt_cost
        min_edge = self._min_edge_for(mid_cents)

        # Direction
        if gross_edge > 0:
            side = "yes"
            entry_price = market["yes_ask"]
        else:
            side = "no"
            entry_price = 100 - market["yes_bid"]

        return {
            "ticker": ticker,
            "domain": domain,
            "model_prob": round(model_prob, 4),
            "model_cents": round(model_cents, 1),
            "mid_cents": round(mid_cents, 1),
            "gross_edge_cents": round(gross_edge, 1),
            "rt_cost_cents": round(rt_cost, 1),
            "net_edge_cents": round(net_edge, 1),
            "min_edge_cents": round(min_edge, 1),
            "side": side,
            "entry_price_cents": entry_price,
            "confidence": prediction.get("confidence", 0),
            "model_type": prediction.get("model_type", ""),
            "volume": market.get("volume", 0),
            "open_interest": market.get("open_interest", 0),
            "spread": market["spread"],
            "actionable": net_edge >= min_edge,
        }

    # ── Position sizing ───────────────────────────────────────

    def _size_trade(self, edge: dict[str, Any], domain_alloc_pct: float) -> int:
        """Kelly sizing with domain-proportional allocation."""
        if not edge["actionable"]:
            return 0

        model_prob = edge["model_prob"]
        entry_price = edge["entry_price_cents"]
        if entry_price <= 0 or entry_price >= 100:
            return 0

        # Kelly: f* = (p*b - q) / b
        p = model_prob if edge["side"] == "yes" else (1.0 - model_prob)
        q = 1.0 - p
        price_frac = entry_price / 100.0
        b = (1.0 - price_frac) / price_frac if price_frac > 0 else 0
        if b <= 0:
            return 0

        kelly = (p * b - q) / b
        kelly = max(0, min(kelly, self._kelly_cap))
        if kelly <= 0:
            return 0

        # Domain-proportional equity
        domain_equity = self._equity * domain_alloc_pct
        max_position_value = self._equity * self._max_position_pct
        kelly_value = domain_equity * kelly

        position_value = min(kelly_value, max_position_value)
        n = int(position_value / entry_price)
        return max(0, min(n, self._max_contracts))

    # ── Risk checks ───────────────────────────────────────────

    def _check_risk(self, edge: dict[str, Any], quantity: int) -> bool:
        """Pre-trade risk checks: drawdown, exposure, cooldown."""
        # Kill switch
        if self._state["kill_switch"].get("active", False):
            return False

        # Drawdown check
        dd = self._state.get("drawdown", {}).get("max_drawdown_pct", 0)
        if dd >= self._max_drawdown_pct:
            if not self._state["kill_switch"].get("active"):
                self._state["kill_switch"]["active"] = True
                self._state["kill_switch"]["reason"] = "max_drawdown"
                self._state["kill_switch"]["triggered_at"] = datetime.now(UTC).isoformat()
                logger.warning(
                    "Kill switch: drawdown %.1f%% >= limit %.1f%%",
                    dd * 100,
                    self._max_drawdown_pct * 100,
                )
            return False

        # Total exposure check
        total_exposure = sum(
            pos.get("quantity", 0) * pos.get("avg_price", 0)
            for pos in self._state["positions"].values()
        )
        new_exposure = quantity * edge["entry_price_cents"]
        if (total_exposure + new_exposure) > self._equity * self._max_exposure_pct:
            logger.debug(
                "Exposure limit: %d + %d > %.0f",
                total_exposure,
                new_exposure,
                self._equity * self._max_exposure_pct,
            )
            return False

        # Cooldown
        ticker = edge["ticker"]
        last = self._last_trade_time.get(ticker, 0)
        if time.monotonic() - last < self._cooldown_s:
            return False

        return True

    # ── Trade recording ───────────────────────────────────────

    def _record_trade(self, edge: dict[str, Any], quantity: int) -> None:
        """Record a paper trade in state."""
        ticker = edge["ticker"]
        side = edge["side"]
        price = edge["entry_price_cents"]
        ts = datetime.now(UTC).isoformat()

        trade = {
            "ticker": ticker,
            "domain": edge["domain"],
            "side": side,
            "price_cents": price,
            "quantity": quantity,
            "gross_edge_cents": round(edge["gross_edge_cents"], 1),
            "rt_cost_cents": round(edge["rt_cost_cents"], 1),
            "net_edge_cents": round(edge["net_edge_cents"], 1),
            "model_prob": edge["model_prob"],
            "confidence": edge["confidence"],
            "model_type": edge["model_type"],
            "timestamp": ts,
        }

        log = self._state.setdefault("trade_log", [])
        log.append(trade)
        if len(log) > 1000:
            self._state["trade_log"] = log[-1000:]

        self._state["trade_count"] += 1

        # Update domain stats
        ds = self._state.setdefault("domain_stats", {})
        dom = ds.setdefault(edge["domain"], {"trades": 0, "contracts": 0})
        dom["trades"] += 1
        dom["contracts"] += quantity

        # Update or create position
        positions = self._state["positions"]
        if ticker in positions:
            pos = positions[ticker]
            fills = pos.setdefault("fills_fifo", [])
            fills.append([price, quantity])
            pos["quantity"] += quantity
            total_cost = sum(f[0] * f[1] for f in fills)
            total_qty = sum(f[1] for f in fills)
            pos["avg_price"] = round(total_cost / total_qty, 1) if total_qty > 0 else 0
        else:
            positions[ticker] = {
                "ticker": ticker,
                "domain": edge["domain"],
                "side": side,
                "quantity": quantity,
                "avg_price": price,
                "entry_time": ts,
                "fills_fifo": [[price, quantity]],
                "model_prob_at_entry": edge["model_prob"],
            }

        self._last_trade_time[ticker] = time.monotonic()

        logger.info(
            "TRADE: BUY %s %s x%d @%d¢  net_edge=%+.1f¢  model=%.1f%%  [%s]",
            side.upper(),
            ticker,
            quantity,
            price,
            edge["net_edge_cents"],
            edge["model_prob"] * 100,
            edge["domain"],
        )

    # ── P&L tracking ──────────────────────────────────────────

    def _update_unrealized_pnl(self, market_prices: dict[str, dict]) -> None:
        unrealized = 0
        for ticker, pos in self._state["positions"].items():
            mkt = market_prices.get(ticker)
            if mkt is None:
                continue

            side = pos.get("side", "yes")
            qty = pos.get("quantity", 0)
            avg_entry = pos.get("avg_price", 0)

            if side == "yes":
                current_bid = mkt["yes_bid"]
            else:
                current_bid = 100 - mkt["yes_ask"]

            pnl_per = current_bid - avg_entry
            unrealized += pnl_per * qty

        self._state["unrealized_pnl_cents"] = int(unrealized)

    def _update_drawdown(self) -> None:
        initial = self._state["initial_equity_cents"]
        if initial <= 0:
            return
        current_dd = max(0, (initial - self._equity) / initial)
        dd = self._state.setdefault("drawdown", {"max_drawdown_pct": 0.0})
        dd["max_drawdown_pct"] = max(dd.get("max_drawdown_pct", 0), current_dd)

    # ── Display ───────────────────────────────────────────────

    def _display_cycle(
        self,
        console: Any,
        edges: list[dict],
        trades_this_cycle: int,
    ) -> None:
        from rich.panel import Panel
        from rich.table import Table

        now_str = datetime.now(UTC).strftime("%H:%M:%S UTC")
        total_pnl = self._state["realized_pnl_cents"] + self._state["unrealized_pnl_cents"]
        pnl_pct = (
            total_pnl / self._state["initial_equity_cents"] * 100
            if self._state["initial_equity_cents"] > 0
            else 0
        )
        n_pos = len(self._state["positions"])
        dd = self._state.get("drawdown", {}).get("max_drawdown_pct", 0)

        pnl_color = "green" if total_pnl >= 0 else "red"
        domains_str = " + ".join(d.name for d in self._domains)
        header = (
            f"[bold]Edge Harvester[/bold] [{domains_str}] — {now_str}\n"
            f"Equity: [bold]${self._equity / 100:,.2f}[/bold]  "
            f"P&L: [{pnl_color}]{total_pnl / 100:+.2f} ({pnl_pct:+.2f}%)[/{pnl_color}]  "
            f"Trades: {self._state['trade_count']}  "
            f"Positions: {n_pos}  "
            f"MaxDD: {dd:.1%}  "
            f"Scan #{self._state.get('scan_count', 0)}"
        )
        console.print(Panel(header, border_style="blue"))

        # Edge table — show actionable first, then top non-actionable
        actionable = [e for e in edges if e.get("actionable")]
        non_actionable = sorted(
            [e for e in edges if not e.get("actionable") and e.get("net_edge_cents", 0) > 0],
            key=lambda x: -x.get("net_edge_cents", 0),
        )[:10]
        display_edges = actionable + non_actionable

        if display_edges:
            table = Table(
                title=f"Edges ({len(actionable)} actionable / {len(edges)} scanned)",
                show_header=True,
                header_style="bold cyan",
            )
            table.add_column("Ticker", style="bold", min_width=22)
            table.add_column("Domain", min_width=6)
            table.add_column("Mid", justify="right")
            table.add_column("Model", justify="right")
            table.add_column("Net Edge", justify="right")
            table.add_column("Min Edge", justify="right")
            table.add_column("RT Cost", justify="right")
            table.add_column("Signal", justify="center")

            for e in sorted(display_edges, key=lambda x: -abs(x.get("net_edge_cents", 0))):
                net = e.get("net_edge_cents", 0)
                if e.get("actionable"):
                    edge_style = "green" if e["side"] == "yes" else "red"
                    signal_str = f"[bold {edge_style}]BUY {e['side'].upper()}[/bold {edge_style}]"
                else:
                    edge_style = "dim yellow"
                    signal_str = "[dim]below[/dim]"

                table.add_row(
                    e["ticker"],
                    e.get("domain", ""),
                    f"{e.get('mid_cents', 0):.0f}¢",
                    f"{e.get('model_cents', 0):.1f}¢",
                    f"[{edge_style}]{net:+.1f}¢[/{edge_style}]",
                    f"{e.get('min_edge_cents', 0):.1f}¢",
                    f"{e.get('rt_cost_cents', 0):.1f}¢",
                    signal_str,
                )
            console.print(table)

        # Positions table
        if self._state["positions"]:
            pos_table = Table(
                title="Open Positions",
                show_header=True,
                header_style="bold magenta",
            )
            pos_table.add_column("Ticker", style="bold", min_width=22)
            pos_table.add_column("Domain")
            pos_table.add_column("Side", justify="center")
            pos_table.add_column("Qty", justify="right")
            pos_table.add_column("Entry", justify="right")
            pos_table.add_column("Model@Entry", justify="right")

            for ticker, pos in self._state["positions"].items():
                pos_table.add_row(
                    ticker,
                    pos.get("domain", "?"),
                    pos.get("side", "?").upper(),
                    str(pos.get("quantity", 0)),
                    f"{pos.get('avg_price', 0):.0f}¢",
                    f"{pos.get('model_prob_at_entry', 0) * 100:.1f}%",
                )
            console.print(pos_table)

        if trades_this_cycle > 0:
            console.print(
                f"\n  [bold green]New trades: {trades_this_cycle}[/bold green]",
            )
        console.print()

    # ── Main evaluation cycle ─────────────────────────────────

    async def _evaluate_cycle(self) -> tuple[list[dict], int]:
        """Single scan→predict→trade cycle across all domains."""
        # Periodic re-discovery
        if self._auto_discover:
            for domain in self._domains:
                elapsed = time.monotonic() - domain._last_discovery
                if elapsed >= self._refresh_interval:
                    await domain.discover_contracts()

        all_edges: list[dict] = []
        trades_this_cycle = 0
        market_prices: dict[str, dict] = {}

        # Clear per-cycle context caches
        for domain in self._domains:
            domain.clear_ctx_cache()

        for domain in self._domains:
            tickers = domain._contract_cache
            if not tickers:
                continue

            # Move the spot cache forward, then find out which assets are still
            # priceable. A contract whose underlying spot is stale is skipped
            # entirely: its "edge" would be model_prob(frozen spot) vs a live
            # mid — fiction, and it would be paper-filled and booked as PnL.
            fresh_assets = await domain.refresh_spot_assets()

            for ticker in tickers:
                # Fetch market data
                mkt = await self._fetch_market(ticker)
                if mkt is None:
                    continue
                market_prices[ticker] = mkt

                # Skip illiquid
                if mkt["yes_bid"] == 0 and mkt["yes_ask"] == 0 and mkt["last_price"] == 0:
                    continue

                if not domain.spot_is_usable(ticker, fresh_assets):
                    continue

                # Predict
                pred = domain.predict(ticker)
                if pred is None:
                    continue

                # Respect hard stop from model (e.g., crypto ML unavailable)
                if pred.get("should_trade") is False:
                    continue

                # Compute edge
                edge = self._compute_edge(ticker, domain.name, mkt, pred)
                all_edges.append(edge)

                # Trade if actionable + no existing position
                if edge["actionable"] and ticker not in self._state["positions"]:
                    qty = self._size_trade(edge, domain.allocation_pct)
                    if qty > 0 and self._check_risk(edge, qty):
                        self._record_trade(edge, qty)
                        trades_this_cycle += 1

        # Update P&L
        self._update_unrealized_pnl(market_prices)
        self._update_drawdown()

        # Equity snapshot
        ts = datetime.now(UTC).isoformat()
        history = self._state.setdefault("pnl_history", [])
        history.append({"ts": ts, "equity_cents": self._equity})
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        self._state["last_scan_time"] = ts
        self._state["scan_count"] = self._state.get("scan_count", 0) + 1

        self._save_state()
        return all_edges, trades_this_cycle

    # ── Run loop ──────────────────────────────────────────────

    async def _run_async(self, *, once: bool = False) -> None:
        try:
            from rich.console import Console
        except ImportError:
            print("pip install rich", file=sys.stderr)
            sys.exit(1)

        console = Console()
        await self._init_components()

        if not self._domains:
            logger.error("No domains initialized. Check config and model dirs.")
            return

        logger.info(
            "Edge Harvester starting (poll=%ds, bankroll=$%.2f, "
            "kelly_cap=%.0f%%, mode=%s, domains=%d)",
            self._poll_interval,
            self._bankroll_cents / 100,
            self._kelly_cap * 100,
            self._min_edge_mode,
            len(self._domains),
        )

        try:
            while self._running:
                try:
                    edges, trades = await self._evaluate_cycle()
                    console.clear()
                    self._display_cycle(console, edges, trades)
                except Exception:
                    logger.exception("Evaluation cycle failed")
                    errors = self._state.setdefault("errors", [])
                    errors.append(
                        {
                            "ts": datetime.now(UTC).isoformat(),
                            "error": "cycle_failed",
                        }
                    )
                    if len(errors) > 100:
                        self._state["errors"] = errors[-100:]
                    self._save_state()

                if once:
                    break

                await asyncio.sleep(self._poll_interval)
        finally:
            logger.info("Shutting down, saving final state")
            self._save_state()
            await self._close_components()

    def run(self, *, once: bool = False) -> None:
        asyncio.run(self._run_async(once=once))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Multi-domain edge harvesting engine (paper mode)",
    )
    parser.add_argument(
        "--config",
        default="configs/paper_harvester.toml",
        help="Config file (default: configs/paper_harvester.toml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run single cycle and exit",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        help="Override poll interval (seconds)",
    )
    parser.add_argument(
        "--domains",
        type=str,
        default=None,
        help="Comma-separated domain list (e.g. crypto,economics)",
    )
    args = parser.parse_args()

    config = _load_config(args.config)

    if args.poll_interval is not None:
        config.setdefault("trader", {})["poll_interval_seconds"] = args.poll_interval

    # Domain filtering via CLI
    if args.domains:
        enabled = {d.strip() for d in args.domains.split(",")}
        for domain_name, domain_cfg in config.get("domains", {}).items():
            if isinstance(domain_cfg, dict):
                domain_cfg["enabled"] = domain_name in enabled

    harvester = EdgeHarvester(config)
    harvester.run(once=args.once)


if __name__ == "__main__":
    main()
