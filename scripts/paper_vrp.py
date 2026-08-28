#!/usr/bin/env python3
"""VRP Harvest paper trading runner — with trade recording and mark-to-market.

Standalone loop that:
1. Fetches current VIX level and SPY prices (yfinance preferred, FRED fallback)
2. Computes VRP state via VRPCalculator
3. Generates signals via VRPHarvestStrategy
4. Records paper trades with FIFO position tracking
5. Marks positions to market each cycle using VIX-derived pricing
6. Settles positions at maturity (configurable DTE)
7. Checks profit-take / stop-loss exits each cycle
8. Logs state to checkpoint JSON compatible with compare_paper.py

Each "contract" is a synthetic binary: "VRP will be positive at settlement."
The market mid is derived from the current VIX level — low VIX prices higher
(historically VRP is positive ~80%), high VIX prices lower (more stress).

Usage:
    uv run python scripts/paper_vrp.py
    uv run python scripts/paper_vrp.py --config configs/paper_vrp.toml
    uv run python scripts/paper_vrp.py --once  # Single evaluation, then exit
    uv run python scripts/paper_vrp.py --reset  # Reset state file and run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("paper_vrp")


# ---------------------------------------------------------------------------
# Fee model (Kalshi-style round-trip taker fee)
# ---------------------------------------------------------------------------
TAKER_FEE_RATE = 0.07


def kalshi_fee_cents(price_cents: float) -> float:
    """Round-trip Kalshi taker fee in cents for a contract at *price_cents*."""
    p = price_cents / 100.0
    return 2.0 * TAKER_FEE_RATE * p * (1.0 - p) * 100.0


# ---------------------------------------------------------------------------
# VIX → synthetic contract mid pricing (term-structure grounded)
# ---------------------------------------------------------------------------

# Cache for VIX3M to avoid repeated fetches within a cycle
_vix3m_cache: dict[str, tuple[float, float]] = {}  # date_str -> (value, fetch_time)


def _fetch_vix3m() -> float | None:
    """Fetch VIX3M (3-month VIX) for term-structure spread.

    VIX3M - VIX measures term structure slope:
    - Contango (VIX3M > VIX): market expects vol mean-reversion → VRP likely positive
    - Backwardation (VIX3M < VIX): stress regime → VRP uncertain
    """
    cached = _vix3m_cache.get("vix3m")
    if cached and (time.monotonic() - cached[1]) < 300:  # 5-min cache
        return cached[0]

    try:
        import yfinance as yf

        vix3m = yf.Ticker("^VIX3M")
        hist = vix3m.history(period="5d")
        if not hist.empty:
            val = float(hist["Close"].iloc[-1])
            _vix3m_cache["vix3m"] = (val, time.monotonic())
            return val
    except Exception:
        logger.warning("Failed to fetch VIX3M", exc_info=True)
    return None


def _fetch_spy_turnover_ratio() -> float | None:
    """Fetch SPY volume / 30d average volume ratio.

    Abnormal turnover > 1.2x indicates institutional activity — VRP edge
    tends to be wider during high-volume days (Item 1.3).
    """
    try:
        import yfinance as yf

        spy = yf.Ticker("SPY")
        hist = spy.history(period="40d")
        if hist.empty or len(hist) < 5:
            return None
        volumes = hist["Volume"]
        avg_30d = volumes.iloc[-31:-1].mean() if len(volumes) >= 31 else volumes.iloc[:-1].mean()
        if avg_30d <= 0:
            return None
        return float(volumes.iloc[-1] / avg_30d)
    except Exception:
        logger.warning("Failed to fetch SPY turnover ratio", exc_info=True)
        return None


def _apply_gap_slippage(
    exit_price: int,
    vix: float,
    gap_slippage_min: float = 0.30,
    gap_slippage_max: float = 0.50,
) -> int:
    """Apply VIX-dependent gap slippage to stop-loss exits (Item 1.8).

    Stop-loss fills are worse in high-vol regimes due to gap risk.
    At VIX=20, stops fill 30% worse. At VIX=40+, stops fill 50% worse.
    """
    if vix <= 15.0:
        slippage_pct = gap_slippage_min * 0.5  # Minimal slippage in calm
    elif vix >= 40.0:
        slippage_pct = gap_slippage_max
    else:
        # Linear interpolation between VIX 15 and 40
        t = (vix - 15.0) / 25.0
        slippage_pct = gap_slippage_min * 0.5 + t * (gap_slippage_max - gap_slippage_min * 0.5)

    # Slippage makes the exit price worse (lower for long, we apply to the price directly)
    adjustment = int(exit_price * slippage_pct)
    return max(1, exit_price - adjustment)


def _vix_to_market_mid(vix: float, realized_vol: float | None = None) -> int:
    """Map VIX level to a synthetic contract mid price (cents).

    Uses a multi-signal approach grounded in actual market data:

    1. **Base rate**: Historical VRP is positive ~82% of the time (Bollerslev 2009),
       so the unconditional prior is 82¢.

    2. **VIX term structure**: VIX3M vs VIX spot. Contango (VIX3M > VIX) signals
       vol mean-reversion → VRP likely positive. Backwardation signals stress.
       Adjustment: +/- up to 8¢ based on term structure slope.

    3. **Current VRP magnitude**: If realized vol is available, the current VRP
       spread itself is informative. Large positive VRP → higher confidence.
       Adjustment: +/- up to 5¢.

    4. **VIX level regime**: Extreme VIX (>30) increases uncertainty regardless
       of term structure. Penalty: up to -10¢ above VIX 25.
    """
    # 1. Base rate: 82% historical VRP positive
    mid = 82.0

    # 2. Term structure signal
    vix3m = _fetch_vix3m()
    if vix3m is not None and vix > 0:
        # Contango ratio: (VIX3M / VIX) - 1
        # Typical range: -0.15 (backwardation) to +0.15 (contango)
        contango = (vix3m / vix) - 1.0
        # Scale: ±0.15 contango → ±8¢
        ts_adj = max(-8, min(8, contango * 53.0))
        mid += ts_adj
        logger.debug("Term structure: VIX3M=%.1f contango=%.3f adj=%+.1f¢", vix3m, contango, ts_adj)
    else:
        # Fallback: mild VIX-level adjustment (less aggressive than old linear)
        # VIX 15 → +3¢, VIX 20 → 0¢, VIX 30 → -6¢
        vix_adj = max(-8, min(5, -(vix - 18.0) * 0.6))
        mid += vix_adj

    # 3. Current VRP magnitude (if realized vol available)
    if realized_vol is not None and realized_vol > 0:
        current_vrp = vix - realized_vol
        # Large positive VRP → higher confidence; negative → lower
        # VRP of 5 pts → +3¢, VRP of -5 → -5¢ (asymmetric — downside is scarier)
        if current_vrp >= 0:
            vrp_adj = min(5, current_vrp * 0.6)
        else:
            vrp_adj = max(-5, current_vrp * 1.0)
        mid += vrp_adj

    # 4. VIX regime penalty: extreme VIX increases uncertainty
    if vix > 25:
        regime_penalty = min(10, (vix - 25) * 1.0)
        mid -= regime_penalty

    return max(20, min(90, int(round(mid))))


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _load_config(path: str) -> dict:
    """Load TOML config."""
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return raw.get("vrp", raw)


# ---------------------------------------------------------------------------
# Data fetching — yfinance preferred for freshness, parquet fallback
# ---------------------------------------------------------------------------


def _fetch_vix_from_yfinance() -> float | None:
    """Fetch current VIX from yfinance."""
    try:
        import yfinance as yf

        vix = yf.Ticker("^VIX")
        hist = vix.history(period="5d")
        if hist.empty:
            return None
        return float(hist["Close"].iloc[-1])
    except Exception:
        return None


def _fetch_vix_from_fred_parquet() -> float | None:
    """Try to get latest VIX from local FRED parquet."""
    for vix_path in [
        Path("data/crypto/macro_VIXCLS.parquet"),
        Path("data/crypto/VIXCLS.parquet"),
    ]:
        if not vix_path.exists():
            continue
        try:
            df = pd.read_parquet(vix_path)
            df = df.dropna(subset=["value"])
            if df.empty:
                continue
            return float(df["value"].iloc[-1])
        except Exception:
            continue
    return None


def _fetch_spy_prices(days: int = 60) -> pd.DataFrame | None:
    """Fetch SPY prices — yfinance preferred for freshness, parquet fallback."""
    # yfinance first (live data)
    try:
        import yfinance as yf

        spy = yf.Ticker("SPY")
        hist = spy.history(period=f"{days}d")
        if not hist.empty:
            df = hist.reset_index()
            df.columns = [c.lower() for c in df.columns]
            return df
    except Exception:
        pass

    # Fallback: local parquet
    for spy_path in [
        Path("data/equities/prices/SPY.parquet"),
        Path("data/equities/SPY_1d.parquet"),
    ]:
        if spy_path.exists():
            try:
                return pd.read_parquet(spy_path)
            except Exception:
                continue
    return None


def _get_current_data() -> tuple[float | None, pd.DataFrame | None]:
    """Fetch current VIX level and SPY price history."""
    # VIX: yfinance first (live), then FRED parquet (may be stale)
    vix = _fetch_vix_from_yfinance()
    source = "yfinance"
    if vix is None:
        vix = _fetch_vix_from_fred_parquet()
        source = "FRED parquet"
    if vix is not None:
        logger.debug("VIX=%.2f from %s", vix, source)

    spy = _fetch_spy_prices()
    return vix, spy


# ---------------------------------------------------------------------------
# VRP Paper Trader
# ---------------------------------------------------------------------------

SPREAD_CENTS = 2  # Synthetic bid/ask spread


class VRPPaperTrader:
    """VRP paper trading with trade recording, mark-to-market, and exits."""

    def __init__(self, config: dict) -> None:
        self._cfg = config
        self._checkpoint_path = Path(config.get("checkpoint_path", "data/paper_vrp_state.json"))
        self._poll_interval = config.get("poll_interval", 300)
        self._bankroll_cents = int(config.get("bankroll_dollars", 5000) * 100)

        # Trading params
        self._min_edge_cents = config.get("min_edge_cents", 5)
        self._max_positions = config.get("max_positions", 3)
        self._position_dte_days = config.get("position_dte_days", 30)
        self._profit_take_pct = config.get("profit_take_pct", 0.50)
        self._stop_loss_pct = config.get("stop_loss_pct", 2.0)
        self._max_contracts = config.get("max_contracts", 2)

        self._running = True

        # Load or initialize state
        self._state = self._load_state()

        # Persistent strategy instance (preserves signal cooldown between cycles)
        self._strategy = None

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down", signum)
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
                # Boot reconcile vs the append-only ledger (shared residual-
                # book protection, 2026-07-12): a SIGKILL between the shadow
                # append and the checkpoint flush otherwise mis-states
                # realized forever. Gated + fail-soft inside the helper.
                try:
                    from sibyl.learning.paper_ledger import reconcile_realized_checkpoint

                    state["realized_pnl_cents"] = reconcile_realized_checkpoint(
                        "vrp", int(state.get("realized_pnl_cents") or 0)
                    )
                except Exception:  # noqa: BLE001 — reconcile must never block boot
                    logger.debug("vrp boot reconcile skipped", exc_info=True)
                return state
            except Exception:
                logger.warning("Failed to load checkpoint, starting fresh")

        return self._fresh_state()

    def _fresh_state(self) -> dict:
        """Create a clean initial state."""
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
            "vrp_snapshots": [],
            "signals_generated": 0,
            "last_vrp": None,
            "last_vix": None,
            "last_realized_vol": None,
            "scan_count": 0,
            "errors": [],
            "settled_positions": [],
        }

    def _save_state(self) -> None:
        """Persist state to checkpoint JSON."""
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    # -------------------------------------------------------------------
    # Trade recording (modeled on economics live)
    # -------------------------------------------------------------------

    def _record_trade(
        self,
        sig: Any,
        vrp_snapshot: dict,
        market_mid: int,
    ) -> None:
        """Record a paper trade from a VRP signal with FIFO position tracking."""
        ts = datetime.now(UTC).isoformat()

        # Unique contract ID per entry (seconds precision to avoid collisions)
        entry_tag = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        contract_id = f"VRP-{sig.metadata.get('signal_type', 'sell')}-{entry_tag}"

        settlement_date = (datetime.now(UTC) + timedelta(days=self._position_dte_days)).isoformat()

        # Entry price: ask for YES, (100 - bid) for NO
        if sig.side.value == "yes":
            entry_price = market_mid + SPREAD_CENTS // 2
        else:
            entry_price = 100 - (market_mid - SPREAD_CENTS // 2)

        fees = kalshi_fee_cents(entry_price)

        trade = {
            "ticker": contract_id,
            "side": sig.side.value,
            "price_cents": entry_price,
            "quantity": sig.quantity,
            "edge_cents": round(sig.edge_cents - fees, 1),
            "model_prob": round(sig.model_prob, 4),
            "signal_type": sig.metadata.get("signal_type"),
            "vrp": vrp_snapshot.get("vrp"),
            "vix_at_entry": vrp_snapshot.get("vix"),
            "realized_vol_at_entry": vrp_snapshot.get("realized_vol"),
            "settlement_date": settlement_date,
            "timestamp": ts,
        }

        # Trade log (keep last 500)
        log = self._state.setdefault("trade_log", [])
        log.append(trade)
        if len(log) > 500:
            self._state["trade_log"] = log[-500:]

        self._state["trade_count"] += 1

        # Create position
        self._state["positions"][contract_id] = {
            "ticker": contract_id,
            "side": sig.side.value,
            "quantity": sig.quantity,
            "avg_price": entry_price,
            "entry_time": ts,
            "fills_fifo": [[entry_price, sig.quantity]],
            "model_prob_at_entry": round(sig.model_prob, 4),
            "vix_at_entry": vrp_snapshot.get("vix"),
            "realized_vol_at_entry": vrp_snapshot.get("realized_vol"),
            "vrp_at_entry": vrp_snapshot.get("vrp"),
            "signal_type": sig.metadata.get("signal_type"),
            "settlement_date": settlement_date,
            "fees_cents": round(fees * sig.quantity, 1),
        }

        logger.info(
            "TRADE: BUY %s %s x%d @ %d\u00a2  edge=%.1f\u00a2  vrp=%.2f vix=%.1f",
            sig.side.value.upper(),
            contract_id,
            sig.quantity,
            entry_price,
            trade["edge_cents"],
            vrp_snapshot.get("vrp", 0),
            vrp_snapshot.get("vix", 0),
        )

    # -------------------------------------------------------------------
    # Mark-to-market
    # -------------------------------------------------------------------

    def _update_unrealized_pnl(self, current_vix: float, realized_vol: float | None = None) -> None:
        """Mark all open positions to market using VIX-derived pricing."""
        unrealized = 0
        current_mid = _vix_to_market_mid(current_vix, realized_vol)

        for _ticker, pos in self._state["positions"].items():
            side = pos.get("side", "yes")
            qty = pos.get("quantity", 0)
            avg_entry = pos.get("avg_price", 0)

            # Current exit price (sell at bid)
            if side == "yes":
                current_bid = current_mid - SPREAD_CENTS // 2
            else:
                current_bid = 100 - (current_mid + SPREAD_CENTS // 2)

            pnl_per = current_bid - avg_entry
            unrealized += pnl_per * qty

        self._state["unrealized_pnl_cents"] = int(unrealized)

    # -------------------------------------------------------------------
    # Position exits — profit take, stop loss, settlement
    # -------------------------------------------------------------------

    def _check_exits(
        self,
        current_vix: float,
        current_vrp: float,
        realized_vol: float | None = None,
    ) -> int:
        """Check profit take, stop loss, and settlement for all positions.

        Returns the number of positions closed this cycle.
        """
        current_mid = _vix_to_market_mid(current_vix, realized_vol)
        now = datetime.now(UTC)
        to_close: list[tuple[str, str, int]] = []

        for ticker, pos in list(self._state["positions"].items()):
            side = pos.get("side", "yes")
            avg_entry = pos.get("avg_price", 0)

            if side == "yes":
                current_bid = current_mid - SPREAD_CENTS // 2
            else:
                current_bid = 100 - (current_mid + SPREAD_CENTS // 2)

            pnl_per = current_bid - avg_entry

            # Settlement: position matured
            settlement_str = pos.get("settlement_date")
            if settlement_str:
                try:
                    settlement_dt = datetime.fromisoformat(settlement_str)
                    if now >= settlement_dt:
                        # VRP positive at settlement → YES wins (100¢)
                        if current_vrp > 0:
                            exit_price = 100 if side == "yes" else 0
                        else:
                            exit_price = 0 if side == "yes" else 100
                        to_close.append((ticker, "settlement", exit_price))
                        continue
                except Exception:
                    pass

            if avg_entry <= 0:
                continue

            # Profit take
            if pnl_per > 0 and pnl_per / avg_entry >= self._profit_take_pct:
                to_close.append((ticker, "profit_take", current_bid))
                continue

            # Stop loss — with gap slippage (Item 1.8)
            if pnl_per < 0 and abs(pnl_per) / avg_entry >= self._stop_loss_pct:
                slipped_price = _apply_gap_slippage(
                    current_bid,
                    current_vix,
                    self._cfg.get("gap_slippage_min_pct", 0.30),
                    self._cfg.get("gap_slippage_max_pct", 0.50),
                )
                to_close.append((ticker, "stop_loss", slipped_price))
                continue

        # Close positions
        for ticker, reason, exit_price in to_close:
            self._close_position(ticker, reason, exit_price)

        return len(to_close)

    def _close_position(self, ticker: str, reason: str, exit_price: int) -> None:
        """Close a position and realize P&L."""
        pos = self._state["positions"].get(ticker)
        if pos is None:
            return

        side = pos.get("side", "yes")
        qty = pos.get("quantity", 0)
        avg_entry = pos.get("avg_price", 0)
        fees = pos.get("fees_cents", 0)

        pnl_per = exit_price - avg_entry
        gross_pnl = pnl_per * qty
        net_pnl = int(gross_pnl - fees)

        if net_pnl > 0:
            self._state["winning_trades"] = self._state.get("winning_trades", 0) + 1

        self._state["realized_pnl_cents"] += net_pnl
        self._shadow_ledger_realized(ticker, side, qty, exit_price, net_pnl)

        # Archive
        settled = self._state.setdefault("settled_positions", [])
        settled.append(
            {
                **pos,
                "exit_time": datetime.now(UTC).isoformat(),
                "exit_price": exit_price,
                "exit_reason": reason,
                "realized_pnl_cents": net_pnl,
            }
        )
        if len(settled) > 200:
            self._state["settled_positions"] = settled[-200:]

        del self._state["positions"][ticker]

        logger.info(
            "EXIT: %s %s reason=%s exit=%d\u00a2 pnl=%+d\u00a2 ($%+.2f)",
            side.upper(),
            ticker,
            reason,
            exit_price,
            net_pnl,
            net_pnl / 100,
        )

    def _shadow_ledger_realized(
        self,
        contract_id: str,
        side: str,
        quantity: int,
        exit_price_cents: int,
        realized_pnl_cents: int,
    ) -> None:
        """Append a realized-P&L ``adjustment`` to the shadow paper-ledger (ADR-013).

        The VRP book is a residual book \u2014 it persists only ``realized_pnl_cents``,
        no FIFO tracker \u2014 so each close books an ``adjustment`` carrying the
        per-exit realized delta (``fold_realized_matches`` compares \u03a3 adjustments
        vs the book's persisted realized). Gated behind ``SIBYL_PAPER_LEDGER_SHADOW
        =1``, fail-soft \u2014 never affects the trading loop.
        """
        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import LedgerEvent, append_event, idempotency_key

            occurred = datetime.now(UTC)
            append_event(
                LedgerEvent(
                    domain="vrp",
                    event_type="adjustment",
                    contract_id=contract_id,
                    side=side,
                    quantity=int(quantity),
                    price_cents=int(exit_price_cents),
                    realized_pnl_cents=int(realized_pnl_cents),
                    occurred_at=occurred,
                    idempotency_key=idempotency_key("adjustment", contract_id, occurred),
                )
            )
        except Exception:  # noqa: BLE001 \u2014 shadow path must never break the VRP loop
            logger.debug("vrp shadow-ledger append failed", exc_info=True)

    # -------------------------------------------------------------------
    # Drawdown
    # -------------------------------------------------------------------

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
    # Rich display
    # -------------------------------------------------------------------

    def _display_cycle(
        self,
        console: Any,
        vrp_snapshot: dict | None,
        trades_this_cycle: int,
        exits_this_cycle: int,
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
        initial = self._state["initial_equity_cents"]
        pnl_pct = total_pnl / initial * 100 if initial > 0 else 0
        n_positions = len(self._state["positions"])

        pnl_color = "green" if total_pnl >= 0 else "red"
        vrp_str = (
            f"VRP={vrp_snapshot['vrp']:.1f} VIX={vrp_snapshot['vix']:.1f} "
            f"RVol={vrp_snapshot['realized_vol']:.1f}"
            if vrp_snapshot
            else "no data"
        )

        header = (
            f"[bold]VRP Paper Trader[/bold] \u2014 {now_str}\n"
            f"Equity: [bold]${equity / 100:,.2f}[/bold]  "
            f"P&L: [{pnl_color}]"
            f"{'+' if total_pnl >= 0 else ''}{total_pnl / 100:.2f}"
            f" ({pnl_pct:+.2f}%)[/{pnl_color}]  "
            f"Trades: {self._state['trade_count']}  "
            f"Positions: {n_positions}  "
            f"Scan #{self._state.get('scan_count', 0)}\n"
            f"{vrp_str}"
        )
        console.print(Panel(header, border_style="blue"))

        # Positions table
        if self._state["positions"]:
            pos_table = Table(
                title="Open Positions",
                show_header=True,
                header_style="bold magenta",
            )
            pos_table.add_column("Contract", style="bold", min_width=28)
            pos_table.add_column("Side", justify="center")
            pos_table.add_column("Qty", justify="right")
            pos_table.add_column("Entry", justify="right")
            pos_table.add_column("VIX\u2009@\u2009Entry", justify="right")
            pos_table.add_column("VRP\u2009@\u2009Entry", justify="right")
            pos_table.add_column("Settles", justify="right")

            for ticker, pos in self._state["positions"].items():
                avg_price = pos.get("avg_price", 0)
                settles = pos.get("settlement_date", "?")
                if settles != "?":
                    try:
                        settles = datetime.fromisoformat(settles).strftime("%m/%d")
                    except Exception:
                        pass
                pos_table.add_row(
                    ticker,
                    pos.get("side", "?").upper(),
                    str(pos.get("quantity", 0)),
                    f"{avg_price}\u00a2",
                    f"{pos.get('vix_at_entry', 0):.1f}",
                    f"{pos.get('vrp_at_entry', 0):.1f}",
                    settles,
                )
            console.print(pos_table)

        # Recent settled positions
        settled = self._state.get("settled_positions", [])
        if settled:
            last_settled = settled[-5:]  # Show last 5
            stbl = Table(
                title=f"Recent Exits ({len(settled)} total)",
                show_header=True,
                header_style="bold yellow",
            )
            stbl.add_column("Contract", style="bold")
            stbl.add_column("Reason", justify="center")
            stbl.add_column("P&L", justify="right")
            for s in reversed(last_settled):
                pnl = s.get("realized_pnl_cents", 0)
                pnl_style = "green" if pnl >= 0 else "red"
                stbl.add_row(
                    s.get("ticker", "?"),
                    s.get("exit_reason", "?"),
                    f"[{pnl_style}]{'+' if pnl >= 0 else ''}{pnl / 100:.2f}[/{pnl_style}]",
                )
            console.print(stbl)

        if trades_this_cycle > 0:
            console.print(
                f"\n  [bold green]New trades this cycle: {trades_this_cycle}[/bold green]"
            )
        if exits_this_cycle > 0:
            console.print(f"  [bold yellow]Exits this cycle: {exits_this_cycle}[/bold yellow]")
        console.print()

    # -------------------------------------------------------------------
    # Main evaluation cycle
    # -------------------------------------------------------------------

    def evaluate(self) -> tuple[dict | None, int, int]:
        """Single VRP evaluation cycle.

        Returns:
            (vrp_snapshot, trades_this_cycle, exits_this_cycle)
        """
        from sibyl.domains.equities.vrp_calculator import VRPCalculator
        from sibyl.markets.base import MarketData
        from sibyl.trading.vrp_harvest import VRPHarvestConfig, VRPHarvestStrategy

        vix, spy_df = _get_current_data()
        if vix is None:
            logger.warning("Could not fetch VIX level")
            return None, 0, 0
        if spy_df is None or len(spy_df) < 22:
            n = 0 if spy_df is None else len(spy_df)
            logger.warning("Insufficient SPY price data (%d rows)", n)
            return None, 0, 0

        # Compute VRP
        calc = VRPCalculator(lookback_days=21)
        try:
            vrp_state = calc.compute_vrp(vix_level=vix, spy_prices=spy_df)
        except Exception as e:
            logger.error("VRP computation failed: %s", e)
            return None, 0, 0

        # Snapshot
        snapshot = {
            "ts": datetime.now(UTC).isoformat(),
            "vix": round(vix, 2),
            "vrp": round(vrp_state.vrp, 2),
            "realized_vol": round(vrp_state.realized_vol, 2),
            "vrp_percentile": round(vrp_state.vrp_percentile, 3),
            "is_premium_fat": vrp_state.is_premium_fat,
        }
        self._state["last_vrp"] = snapshot["vrp"]
        self._state["last_vix"] = snapshot["vix"]
        self._state["last_realized_vol"] = snapshot["realized_vol"]

        snapshots = self._state.setdefault("vrp_snapshots", [])
        snapshots.append(snapshot)
        if len(snapshots) > 100:
            self._state["vrp_snapshots"] = snapshots[-100:]

        # Derive market mid from VIX + realized vol + term structure
        market_mid = _vix_to_market_mid(vix, vrp_state.realized_vol)

        # Initialize strategy once (preserves cooldown)
        if self._strategy is None:
            cfg = VRPHarvestConfig(
                fat_threshold=self._cfg.get("fat_threshold", 4.0),
                spread_threshold=self._cfg.get("spread_threshold", 6.0),
                panic_vix=self._cfg.get("panic_vix", 35.0),
                calm_vix=self._cfg.get("calm_vix", 20.0),
                base_kelly=self._cfg.get("base_kelly", 0.10),
                max_kelly=self._cfg.get("max_kelly", 0.25),
                bankroll_cents=self._bankroll_cents,
                max_contracts=self._max_contracts,
            )
            self._strategy = VRPHarvestStrategy(config=cfg)

        # Update strategy with current state
        equity_cents = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        self._strategy.update_vrp_from_state(vrp_state)
        self._strategy.update_bankroll(equity_cents)

        # IVTS gate: compute VIX/VIX3M ratio (Item 1.1)
        vix3m = _fetch_vix3m()
        if vix3m is not None and vix3m > 0:
            self._strategy.update_ivts(vix, vix3m)
            # Term structure carry (Item 1.9)
            self._strategy.update_term_structure(vix, vix3m)
            snapshot["vix3m"] = round(vix3m, 2)
            snapshot["ivts"] = round(vix / vix3m, 4)
            snapshot["term_carry"] = round((vix3m - vix) / 90.0, 5)

        # Abnormal turnover check (Item 1.3)
        turnover = _fetch_spy_turnover_ratio()
        if turnover is not None:
            snapshot["spy_turnover_ratio"] = round(turnover, 3)

        # Market data with VIX-derived pricing (not hardcoded 50¢)
        contract_id = "VRP-HARVEST"
        market_data = MarketData(
            contract_id=contract_id,
            last_price_cents=market_mid,
            yes_bid_cents=market_mid - SPREAD_CENTS // 2,
            yes_ask_cents=market_mid + SPREAD_CENTS // 2,
            volume_24h=0,
            open_interest=0,
        )

        # Generate signals
        loop = asyncio.new_event_loop()
        try:
            signals = loop.run_until_complete(
                self._strategy.on_market_data(contract_id, market_data)
            )
        finally:
            loop.close()

        # Record trades from signals
        trades_this_cycle = 0
        n_open = len(self._state["positions"])

        if signals:
            self._state["signals_generated"] = self._state.get("signals_generated", 0) + len(
                signals
            )
            for sig in signals:
                # Check edge threshold (net of fees)
                fees = kalshi_fee_cents(market_mid)
                net_edge = sig.edge_cents - fees
                if net_edge < self._min_edge_cents:
                    logger.info(
                        "SKIP: net_edge=%.1f¢ < min=%d¢ (gross=%.1f¢ fees=%.1f¢)",
                        net_edge,
                        self._min_edge_cents,
                        sig.edge_cents,
                        fees,
                    )
                    continue

                # Position limit
                if n_open >= self._max_positions:
                    logger.info(
                        "SKIP: max positions reached (%d/%d)",
                        n_open,
                        self._max_positions,
                    )
                    break

                self._record_trade(sig, snapshot, market_mid)
                trades_this_cycle += 1
                n_open += 1

        # Mark to market (with realized vol for term-structure grounded pricing)
        self._update_unrealized_pnl(vix, vrp_state.realized_vol)

        # Check exits (profit take, stop loss, settlement)
        exits_this_cycle = self._check_exits(vix, vrp_state.vrp, vrp_state.realized_vol)

        # Update drawdown
        self._update_drawdown()

        # Equity snapshot for pnl_history
        equity_cents = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        history = self._state.setdefault("pnl_history", [])
        history.append({"ts": snapshot["ts"], "equity_cents": equity_cents})
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        # Scan metadata
        self._state["scan_count"] = self._state.get("scan_count", 0) + 1
        self._state["last_scan_time"] = snapshot["ts"]

        # Log status
        regime = (
            "PANIC"
            if vix >= self._cfg.get("panic_vix", 35)
            else "STRESSED"
            if vix >= self._cfg.get("calm_vix", 20)
            else "CALM"
        )
        logger.info(
            "VRP=%.2f VIX=%.1f RVol=%.1f Mid=%d\u00a2 %s \u2192 "
            "%d sig / %d trade / %d exit / %d open",
            vrp_state.vrp,
            vix,
            vrp_state.realized_vol,
            market_mid,
            regime,
            len(signals) if signals else 0,
            trades_this_cycle,
            exits_this_cycle,
            len(self._state["positions"]),
        )

        self._save_state()
        return snapshot, trades_this_cycle, exits_this_cycle

    # -------------------------------------------------------------------
    # Run loop
    # -------------------------------------------------------------------

    def run(self, *, once: bool = False) -> None:
        """Main polling loop."""
        try:
            from rich.console import Console
        except ImportError:
            Console = None  # type: ignore[assignment,misc]

        console = Console() if Console else None

        logger.info(
            "VRP Paper Trader starting (poll=%ds, bankroll=$%d, max_pos=%d)",
            self._poll_interval,
            self._bankroll_cents // 100,
            self._max_positions,
        )

        while self._running:
            try:
                snapshot, trades, exits = self.evaluate()
                if console:
                    console.clear()
                    self._display_cycle(console, snapshot, trades, exits)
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

            time.sleep(self._poll_interval)

        logger.info("VRP Paper Trader stopped")
        self._save_state()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="VRP Harvest paper trading")
    parser.add_argument("--config", default="configs/paper_vrp.toml", help="Config file path")
    parser.add_argument("--once", action="store_true", help="Run single evaluation and exit")
    parser.add_argument("--reset", action="store_true", help="Reset state file and start fresh")
    parser.add_argument(
        "--min-edge",
        type=float,
        default=None,
        help="Override minimum edge threshold (cents)",
    )
    args = parser.parse_args()

    config = _load_config(args.config)

    if args.min_edge is not None:
        config["min_edge_cents"] = args.min_edge

    # Reset state if requested
    if args.reset:
        state_path = Path(config.get("checkpoint_path", "data/paper_vrp_state.json"))
        if state_path.exists():
            state_path.unlink()
            logger.info("Reset: deleted %s", state_path)

    # Write PID file for dashboard process detection
    pid_file = Path("data/paper_vrp_pid")
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()))
    try:
        trader = VRPPaperTrader(config)
        trader.run(once=args.once)
    finally:
        pid_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
