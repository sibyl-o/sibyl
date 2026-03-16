#!/usr/bin/env python3
"""Economics paper trading with live Kalshi prices.

Bridges the economics prediction model to live Kalshi market data.
Polls each contract, computes model probability vs market mid,
generates paper trades when edge exceeds threshold, and tracks P&L
in a checkpoint JSON compatible with compare_paper.py.

Usage:
    uv run python scripts/paper_economics_live.py
    uv run python scripts/paper_economics_live.py --config configs/paper_economics.toml
    uv run python scripts/paper_economics_live.py --once
    uv run python scripts/paper_economics_live.py --min-edge 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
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
logger = logging.getLogger("paper_economics_live")

# ---------------------------------------------------------------------------
# Kalshi fee model: taker fee = 0.07 * P * (1 - P) per contract side
# Round-trip (buy + sell or buy + settlement) = 2 * taker
# ---------------------------------------------------------------------------
KALSHI_TAKER_RATE = 0.07


def kalshi_fee_cents(price_cents: float) -> float:
    """Round-trip Kalshi taker fee in cents for a contract at price_cents."""
    p = price_cents / 100.0
    return 2.0 * KALSHI_TAKER_RATE * p * (1.0 - p) * 100.0


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _load_config(path: str) -> dict:
    """Load TOML config and merge relevant sections."""
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return raw


# ---------------------------------------------------------------------------
# Paper Economics Trader
# ---------------------------------------------------------------------------


class PaperEconomicsTrader:
    """Live economics paper trader: Kalshi prices + model predictions."""

    def __init__(self, config: dict) -> None:
        self._raw_config = config

        # Extract nested config sections
        trader_cfg = config.get("trader", {})
        strategy_cfg = config.get("strategy", {}).get("directional", {})
        risk_cfg = config.get("risk", {})
        domain_cfg = config.get("domains", {}).get("economics", {})

        # Core settings
        self._checkpoint_path = Path(
            trader_cfg.get("checkpoint_path", "data/paper_economics_state.json")
        )
        self._poll_interval = trader_cfg.get("poll_interval_seconds", 60)
        self._bankroll_cents = risk_cfg.get("bankroll_cents", 1_000_000)

        # Trading thresholds
        self._min_edge_cents = strategy_cfg.get("min_edge_cents", 5)
        self._kelly_cap = strategy_cfg.get("kelly_fraction_cap", 0.10)
        self._max_contracts = strategy_cfg.get("max_contracts_per_signal", 50)
        self._max_position_pct = risk_cfg.get("max_position_pct", 0.10)

        # Model config
        self._model_dir = domain_cfg.get("model_dir", "models/economics_bayesian_v3")
        self._data_dir = domain_cfg.get("data_dir", "data/crypto")

        # Contract IDs from config (lives under [trader] in the TOML)
        self._contract_ids: list[str] = trader_cfg.get("contract_ids", [])
        if not self._contract_ids:
            # Fallback: check top-level
            self._contract_ids = config.get("contract_ids", [])
        if not self._contract_ids:
            logger.warning("No contract_ids in config, will discover via scanner")

        # Auto-discovery settings
        self._auto_discover = trader_cfg.get("auto_discover_contracts", False)
        self._refresh_interval = trader_cfg.get("contract_refresh_interval_seconds", 3600.0)
        self._last_discovery_time: float = 0.0

        self._running = True

        # Lazily initialized components
        self._client: Any = None
        self._parser: Any = None
        self._model: Any = None
        self._macro_provider: Any = None
        self._plugin: Any = None
        self._scanner: Any = None

        # Load or initialize state
        self._state = self._load_state()

        # Signal handlers
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down gracefully", signum)
        self._running = False

    # -------------------------------------------------------------------
    # State management (compare_paper.py compatible)
    # -------------------------------------------------------------------

    def _load_state(self) -> dict:
        """Load checkpoint or create initial state."""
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
                logger.warning("Failed to load checkpoint, starting fresh")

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
            "last_scan_time": None,
            "scan_count": 0,
            "errors": [],
        }

    def _save_state(self) -> None:
        """Persist state to checkpoint JSON."""
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    # -------------------------------------------------------------------
    # Component initialization
    # -------------------------------------------------------------------

    async def _init_components(self) -> None:
        """Initialize Kalshi client, parser, model, and macro data."""
        from sibyl.domains.economics.market_scanner import EconomicsMarketScanner
        from sibyl.domains.economics.model import EconomicsPredictionModel
        from sibyl.domains.economics.parser import EconomicsContractParser
        from sibyl.domains.economics.plugin import EconomicsDomainPlugin
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        # Kalshi REST client
        auth = KalshiAuth.from_env()
        self._client = KalshiClient(auth=auth)
        logger.info("Kalshi client initialized (prod)")

        # Parser
        self._parser = EconomicsContractParser()

        # Scanner (for auto-discovery)
        self._scanner = EconomicsMarketScanner(self._client, self._parser)

        # Model
        self._model = EconomicsPredictionModel(model_dir=self._model_dir)
        logger.info("Economics model loaded (dir=%s)", self._model_dir)

        # Macro data provider
        self._macro_provider = MacroDataProvider(data_dir=self._data_dir)
        macro = self._macro_provider.load()
        logger.info("Macro data loaded: %d FRED series", len(macro))

        # Plugin (for get_prediction_context which assembles all data sources)
        self._plugin = EconomicsDomainPlugin(
            model_dir=self._model_dir,
            config=self._raw_config.get("domains", {}).get("economics", {}),
            macro_data=macro,
        )

        # Auto-discover contracts on startup
        if self._auto_discover:
            await self._refresh_contracts()

    async def _close_components(self) -> None:
        """Clean up async resources."""
        if self._client is not None:
            await self._client.close()

    async def _refresh_contracts(self) -> None:
        """Auto-discover active economics contracts from Kalshi."""
        try:
            discovered = await self._scanner.auto_discover()
            if discovered:
                # Merge: keep config contracts + add newly discovered ones
                existing = set(self._contract_ids)
                new_tickers = [t for t in discovered if t not in existing]
                self._contract_ids = list(existing | set(discovered))
                self._last_discovery_time = time.monotonic()
                logger.info(
                    "Auto-discovered %d contracts (%d new), total %d",
                    len(discovered),
                    len(new_tickers),
                    len(self._contract_ids),
                )
            else:
                logger.warning("Auto-discovery returned 0 contracts")
        except Exception:
            logger.warning("Contract auto-discovery failed", exc_info=True)

    # -------------------------------------------------------------------
    # Market data fetching
    # -------------------------------------------------------------------

    async def _fetch_market(self, ticker: str) -> dict[str, Any] | None:
        """Fetch market data for a single ticker. Returns None on failure."""
        try:
            md = await self._client.get_market_data(ticker)
            return {
                "ticker": md.contract_id or ticker,
                "yes_bid": md.yes_bid_cents,
                "yes_ask": md.yes_ask_cents,
                "last_price": md.last_price_cents,
                "volume": md.volume_24h,
                "mid": md.mid_cents,
                "spread": md.spread_cents,
            }
        except Exception as e:
            # ContractNotFoundError is expected for expired contracts
            err_type = type(e).__name__
            if "NotFound" in err_type:
                logger.debug("Contract not found (expired?): %s", ticker)
            else:
                logger.warning("Failed to fetch market data for %s: %s", ticker, e)
            return None

    # -------------------------------------------------------------------
    # Prediction
    # -------------------------------------------------------------------

    def _predict(self, ticker: str) -> dict[str, Any] | None:
        """Run model prediction for a contract. Returns result dict or None."""
        metadata = self._parser.parse(ticker)
        if metadata is None:
            logger.debug("Parser cannot handle: %s", ticker)
            return None

        try:
            # Get full prediction context (macro, nowcast, consensus, FedWatch)
            ctx = self._plugin.get_prediction_context(metadata)
            result = self._model.predict_full(ticker, metadata, **ctx)
            return result
        except Exception as e:
            logger.warning("Prediction failed for %s: %s", ticker, e)
            return None

    # -------------------------------------------------------------------
    # Edge computation and trade generation
    # -------------------------------------------------------------------

    def _compute_edge(
        self,
        ticker: str,
        market: dict[str, Any],
        prediction: dict[str, Any],
    ) -> dict[str, Any]:
        """Compute edge between model probability and market mid."""
        model_prob = prediction["probability"]
        model_cents = model_prob * 100.0
        mid_cents = market["mid"]

        # If no valid mid, fall back to last_price
        if mid_cents <= 0:
            mid_cents = float(market["last_price"])
        if mid_cents <= 0:
            return {
                "ticker": ticker,
                "actionable": False,
                "reason": "no_market_price",
            }

        gross_edge = model_cents - mid_cents
        fees = kalshi_fee_cents(mid_cents)
        net_edge = abs(gross_edge) - fees

        # Direction: BUY YES if model > market, BUY NO if model < market
        if gross_edge > 0:
            side = "yes"
            entry_price = market["yes_ask"]  # We'd buy at ask
        else:
            side = "no"
            entry_price = 100 - market["yes_bid"]  # NO ask = 100 - YES bid

        return {
            "ticker": ticker,
            "model_prob": round(model_prob, 4),
            "model_cents": round(model_cents, 1),
            "mid_cents": round(mid_cents, 1),
            "gross_edge_cents": round(gross_edge, 1),
            "fees_cents": round(fees, 1),
            "net_edge_cents": round(net_edge, 1),
            "side": side,
            "entry_price_cents": entry_price,
            "indicator": prediction.get("indicator", ""),
            "model_type": prediction.get("model_type", ""),
            "confidence": prediction.get("confidence", 0),
            "actionable": net_edge >= self._min_edge_cents,
            "spread": market["spread"],
        }

    def _size_trade(self, edge: dict[str, Any]) -> int:
        """Compute position size using Kelly criterion (capped)."""
        if not edge["actionable"]:
            return 0

        model_prob = edge["model_prob"]
        entry_price = edge["entry_price_cents"]
        if entry_price <= 0 or entry_price >= 100:
            return 0

        # Kelly: f* = (p * b - q) / b where b = (100 - price) / price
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

        # Convert to contracts
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )

        # Position size limit
        max_position_value = equity * self._max_position_pct
        kelly_value = equity * kelly
        position_value = min(kelly_value, max_position_value)
        n_contracts = int(position_value / entry_price)
        n_contracts = max(0, min(n_contracts, self._max_contracts))

        return n_contracts

    # -------------------------------------------------------------------
    # Position tracking and P&L
    # -------------------------------------------------------------------

    def _record_trade(self, edge: dict[str, Any], quantity: int) -> None:
        """Record a paper trade in state."""
        ticker = edge["ticker"]
        side = edge["side"]
        price = edge["entry_price_cents"]
        ts = datetime.now(UTC).isoformat()

        trade = {
            "ticker": ticker,
            "side": side,
            "price_cents": price,
            "quantity": quantity,
            "edge_cents": round(edge["net_edge_cents"], 1),
            "model_prob": edge["model_prob"],
            "indicator": edge["indicator"],
            "model_type": edge["model_type"],
            "timestamp": ts,
        }

        # Add to trade log (keep last 500)
        log = self._state.setdefault("trade_log", [])
        log.append(trade)
        if len(log) > 500:
            self._state["trade_log"] = log[-500:]

        self._state["trade_count"] += 1

        # Update or create position
        positions = self._state["positions"]
        if ticker in positions:
            pos = positions[ticker]
            # Average in (FIFO tracking)
            fills = pos.setdefault("fills_fifo", [])
            fills.append([price, quantity])
            pos["quantity"] += quantity
            total_cost = sum(f[0] * f[1] for f in fills)
            total_qty = sum(f[1] for f in fills)
            pos["avg_price"] = round(total_cost / total_qty, 1) if total_qty > 0 else 0
        else:
            positions[ticker] = {
                "ticker": ticker,
                "side": side,
                "quantity": quantity,
                "avg_price": price,
                "entry_time": ts,
                "fills_fifo": [[price, quantity]],
                "model_prob_at_entry": edge["model_prob"],
                "indicator": edge["indicator"],
            }

        logger.info(
            "TRADE: %s %s %s x%d @ %d\u00a2  edge=%+.1f\u00a2  model=%.1f%%",
            "BUY",
            side.upper(),
            ticker,
            quantity,
            price,
            edge["net_edge_cents"],
            edge["model_prob"] * 100,
        )

    def _update_unrealized_pnl(self, market_prices: dict[str, dict]) -> None:
        """Update unrealized P&L from current market prices."""
        unrealized = 0
        positions = self._state["positions"]

        for ticker, pos in list(positions.items()):
            mkt = market_prices.get(ticker)
            if mkt is None:
                continue

            side = pos.get("side", "yes")
            qty = pos.get("quantity", 0)
            avg_entry = pos.get("avg_price")
            if avg_entry is None:
                fills = pos.get("fills_fifo", [])
                if fills:
                    total_cost = sum(f[0] * f[1] for f in fills)
                    total_qty = sum(f[1] for f in fills)
                    avg_entry = total_cost / total_qty if total_qty > 0 else 0
                else:
                    avg_entry = 0

            # Current exit price (we'd sell at bid)
            if side == "yes":
                current_bid = mkt["yes_bid"]
            else:
                current_bid = 100 - mkt["yes_ask"]  # NO bid = 100 - YES ask

            # P&L per contract = current_bid - entry_price
            pnl_per = current_bid - avg_entry
            unrealized += pnl_per * qty

        self._state["unrealized_pnl_cents"] = int(unrealized)

    def _update_drawdown(self) -> None:
        """Update max drawdown tracking."""
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        initial = self._state["initial_equity_cents"]
        if initial <= 0:
            return

        current_dd = max(0, (initial - equity) / initial)
        dd = self._state.setdefault("drawdown", {"max_drawdown_pct": 0.0})
        dd["max_drawdown_pct"] = max(dd.get("max_drawdown_pct", 0), current_dd)

    # -------------------------------------------------------------------
    # Rich console display
    # -------------------------------------------------------------------

    def _display_cycle(
        self,
        console: Any,
        edges: list[dict],
        trades_this_cycle: int,
    ) -> None:
        """Display current state with Rich tables."""
        from rich.panel import Panel
        from rich.table import Table

        now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        total_pnl = self._state["realized_pnl_cents"] + self._state["unrealized_pnl_cents"]
        pnl_pct = (
            total_pnl / self._state["initial_equity_cents"] * 100
            if self._state["initial_equity_cents"] > 0
            else 0
        )
        n_positions = len(self._state["positions"])

        # Header
        pnl_color = "green" if total_pnl >= 0 else "red"
        header = (
            f"[bold]Economics Paper Trader[/bold] -- {now_str}\n"
            f"Equity: [bold]${equity / 100:,.2f}[/bold]  "
            f"P&L: [{pnl_color}]"
            f"{'+' if total_pnl >= 0 else ''}"
            f"{total_pnl / 100:.2f}"
            f" ({pnl_pct:+.2f}%)"
            f"[/{pnl_color}]  "
            f"Trades: {self._state['trade_count']}  "
            f"Positions: {n_positions}  "
            f"Scan #{self._state.get('scan_count', 0)}"
        )
        console.print(Panel(header, border_style="blue"))

        # Edge table
        if edges:
            table = Table(
                title=f"Contract Edges ({len(edges)} contracts)",
                show_header=True,
                header_style="bold cyan",
            )
            table.add_column("Ticker", style="bold", min_width=24)
            table.add_column("Indicator", min_width=8)
            table.add_column("Mkt Mid", justify="right")
            table.add_column("Model", justify="right")
            table.add_column("Net Edge", justify="right")
            table.add_column("Spread", justify="right")
            table.add_column("Signal", justify="center")

            for e in sorted(edges, key=lambda x: -abs(x.get("net_edge_cents", 0))):
                if not e.get("actionable", False) and e.get("net_edge_cents", 0) == 0:
                    continue

                net = e.get("net_edge_cents", 0)
                if abs(net) < 1:
                    edge_style = "dim"
                    signal_str = "[dim]--[/dim]"
                elif not e.get("actionable"):
                    edge_style = "dim yellow"
                    signal_str = "[dim yellow]below threshold[/dim yellow]"
                elif e["side"] == "yes":
                    edge_style = "green"
                    signal_str = "[bold green]BUY YES[/bold green]"
                else:
                    edge_style = "red"
                    signal_str = "[bold red]BUY NO[/bold red]"

                table.add_row(
                    e["ticker"],
                    e.get("indicator", ""),
                    f"{e.get('mid_cents', 0):.0f}c",
                    f"{e.get('model_cents', 0):.1f}c",
                    f"[{edge_style}]{net:+.1f}c[/{edge_style}]",
                    f"{e.get('spread', 0)}c",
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
            pos_table.add_column("Ticker", style="bold", min_width=24)
            pos_table.add_column("Side", justify="center")
            pos_table.add_column("Qty", justify="right")
            pos_table.add_column("Avg Entry", justify="right")
            pos_table.add_column("Model@Entry", justify="right")

            for ticker, pos in self._state["positions"].items():
                # Compute avg_price from fills_fifo if not present
                avg_price = pos.get("avg_price")
                if avg_price is None:
                    fills = pos.get("fills_fifo", [])
                    if fills:
                        total_cost = sum(f[0] * f[1] for f in fills)
                        total_qty = sum(f[1] for f in fills)
                        avg_price = total_cost / total_qty if total_qty > 0 else 0
                    else:
                        avg_price = 0
                pos_table.add_row(
                    ticker,
                    pos.get("side", "?").upper(),
                    str(pos.get("quantity", 0)),
                    f"{avg_price:.0f}c",
                    f"{pos.get('model_prob_at_entry', 0) * 100:.1f}%",
                )
            console.print(pos_table)

        if trades_this_cycle > 0:
            console.print(
                f"\n  [bold green]New trades this cycle: {trades_this_cycle}[/bold green]"
            )
        console.print()

    # -------------------------------------------------------------------
    # Main evaluation cycle
    # -------------------------------------------------------------------

    async def _evaluate_cycle(self) -> tuple[list[dict], int]:
        """Single evaluation cycle. Returns (edges, trades_this_cycle)."""
        # Periodic contract refresh
        if self._auto_discover:
            elapsed = time.monotonic() - self._last_discovery_time
            if elapsed >= self._refresh_interval:
                await self._refresh_contracts()

        edges: list[dict] = []
        trades_this_cycle = 0
        market_prices: dict[str, dict] = {}

        for ticker in self._contract_ids:
            # Fetch market data
            mkt = await self._fetch_market(ticker)
            if mkt is None:
                continue
            market_prices[ticker] = mkt

            # Skip if no liquidity (both bid and ask are 0)
            if mkt["yes_bid"] == 0 and mkt["yes_ask"] == 0 and mkt["last_price"] == 0:
                continue

            # Get model prediction
            pred = self._predict(ticker)
            if pred is None:
                continue

            # Compute edge
            edge = self._compute_edge(ticker, mkt, pred)
            edges.append(edge)

            # Generate paper trade if actionable and no existing position
            if edge["actionable"] and ticker not in self._state["positions"]:
                qty = self._size_trade(edge)
                if qty > 0:
                    self._record_trade(edge, qty)
                    trades_this_cycle += 1

        # Update unrealized P&L for all positions
        self._update_unrealized_pnl(market_prices)
        self._update_drawdown()

        # Record equity snapshot in pnl_history
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        ts = datetime.now(UTC).isoformat()
        history = self._state.setdefault("pnl_history", [])
        history.append({"ts": ts, "equity_cents": equity})
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        # Update scan metadata
        self._state["last_scan_time"] = ts
        self._state["scan_count"] = self._state.get("scan_count", 0) + 1

        self._save_state()
        return edges, trades_this_cycle

    # -------------------------------------------------------------------
    # Run loop
    # -------------------------------------------------------------------

    async def _run_async(self, *, once: bool = False) -> None:
        """Async main loop."""
        try:
            from rich.console import Console
        except ImportError:
            print("pip install rich", file=sys.stderr)
            sys.exit(1)

        console = Console()

        await self._init_components()

        logger.info(
            "Economics Paper Trader starting (poll=%ds, bankroll=$%d, min_edge=%dc, contracts=%d)",
            self._poll_interval,
            self._bankroll_cents // 100,
            self._min_edge_cents,
            len(self._contract_ids),
        )

        try:
            while self._running:
                try:
                    edges, trades = await self._evaluate_cycle()
                    console.clear()
                    self._display_cycle(console, edges, trades)
                except Exception:
                    logger.exception("Evaluation cycle failed")
                    error_entry = {
                        "ts": datetime.now(UTC).isoformat(),
                        "error": "cycle_failed",
                    }
                    errors = self._state.setdefault("errors", [])
                    errors.append(error_entry)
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
        """Entry point: run the async loop."""
        asyncio.run(self._run_async(once=once))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Economics paper trading with live Kalshi prices")
    parser.add_argument(
        "--config",
        default="configs/paper_economics.toml",
        help="Config file path (default: configs/paper_economics.toml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run single evaluation cycle and exit",
    )
    parser.add_argument(
        "--min-edge",
        type=float,
        default=None,
        help="Override minimum edge threshold (cents)",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        help="Override poll interval (seconds)",
    )
    args = parser.parse_args()

    config = _load_config(args.config)

    # CLI overrides
    if args.min_edge is not None:
        config.setdefault("strategy", {}).setdefault("directional", {})["min_edge_cents"] = (
            args.min_edge
        )
    if args.poll_interval is not None:
        config.setdefault("trader", {})["poll_interval_seconds"] = args.poll_interval

    # Write PID file for dashboard process detection
    pid_file = Path("data/paper_economics_pid")
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()))
    try:
        trader = PaperEconomicsTrader(config)
        trader.run(once=args.once)
    finally:
        pid_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
