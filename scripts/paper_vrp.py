#!/usr/bin/env python3
"""VRP Harvest paper trading runner.

Standalone loop that:
1. Fetches current VIX level and SPY prices
2. Computes VRP state via VRPCalculator
3. Generates signals via VRPHarvestStrategy
4. Logs state to checkpoint JSON for compare_paper.py

This is a monitoring/signal-generation loop. It does NOT auto-execute
options orders — it logs signals and tracks hypothetical P&L.
Actual Alpaca options execution can be enabled when comfortable.

Usage:
    uv run python scripts/paper_vrp.py
    uv run python scripts/paper_vrp.py --config configs/paper_vrp.toml
    uv run python scripts/paper_vrp.py --once  # Single evaluation, then exit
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

import numpy as np
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("paper_vrp")


def _load_config(path: str) -> dict:
    """Load TOML config."""
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return raw.get("vrp", raw)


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


def _fetch_spy_prices_from_parquet() -> pd.DataFrame | None:
    """Load SPY-like data from local Alpaca parquet if available."""
    for spy_path in [
        Path("data/equities/prices/SPY.parquet"),
        Path("data/equities/SPY_1d.parquet"),
        Path("data/equities/SPY.parquet"),
    ]:
        if spy_path.exists():
            try:
                return pd.read_parquet(spy_path)
            except Exception:
                continue
    return None


def _fetch_spy_prices_from_yfinance(days: int = 60) -> pd.DataFrame | None:
    """Fetch SPY prices from yfinance."""
    try:
        import yfinance as yf
        spy = yf.Ticker("SPY")
        hist = spy.history(period=f"{days}d")
        if hist.empty:
            return None
        df = hist.reset_index()
        df.columns = [c.lower() for c in df.columns]
        return df
    except Exception:
        return None


def _get_current_data() -> tuple[float | None, pd.DataFrame | None]:
    """Fetch current VIX level and SPY price history."""
    # VIX: try FRED parquet first, then yfinance
    vix = _fetch_vix_from_fred_parquet()
    if vix is None:
        vix = _fetch_vix_from_yfinance()

    # SPY: try local parquet first, then yfinance
    spy = _fetch_spy_prices_from_parquet()
    if spy is None:
        spy = _fetch_spy_prices_from_yfinance()

    return vix, spy


class VRPPaperTrader:
    """Standalone VRP paper trading loop."""

    def __init__(self, config: dict) -> None:
        self._cfg = config
        self._checkpoint_path = Path(config.get("checkpoint_path", "data/paper_vrp_state.json"))
        self._poll_interval = config.get("poll_interval", 300)
        self._bankroll_cents = int(config.get("bankroll_dollars", 5000) * 100)
        self._running = True

        # Load or initialize state
        self._state = self._load_state()

        # Signal handler
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down", signum)
        self._running = False

    def _load_state(self) -> dict:
        """Load checkpoint or create initial state."""
        if self._checkpoint_path.exists():
            try:
                return json.loads(self._checkpoint_path.read_text())
            except Exception:
                pass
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
            "vrp_snapshots": [],
            "signals_generated": 0,
            "last_vrp": None,
            "last_vix": None,
            "last_realized_vol": None,
        }

    def _save_state(self) -> None:
        """Persist state to checkpoint JSON."""
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    def evaluate(self) -> dict | None:
        """Single VRP evaluation cycle. Returns VRP state dict or None."""
        from sibyl.domains.equities.vrp_calculator import VRPCalculator, VRPState
        from sibyl.trading.vrp_harvest import VRPHarvestConfig, VRPHarvestStrategy

        vix, spy_df = _get_current_data()
        if vix is None:
            logger.warning("Could not fetch VIX level")
            return None
        if spy_df is None or len(spy_df) < 22:
            logger.warning("Insufficient SPY price data")
            return None

        # Compute VRP
        calc = VRPCalculator(lookback_days=21)
        try:
            vrp_state = calc.compute_vrp(vix_level=vix, spy_prices=spy_df)
        except Exception as e:
            logger.error("VRP computation failed: %s", e)
            return None

        # Log snapshot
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

        # Keep last 100 snapshots
        snapshots = self._state.setdefault("vrp_snapshots", [])
        snapshots.append(snapshot)
        if len(snapshots) > 100:
            self._state["vrp_snapshots"] = snapshots[-100:]

        # Record equity in pnl_history
        equity_cents = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        history = self._state.setdefault("pnl_history", [])
        history.append({
            "ts": snapshot["ts"],
            "equity_cents": equity_cents,
        })
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        # Setup strategy
        cfg = VRPHarvestConfig(
            fat_threshold=self._cfg.get("fat_threshold", 4.0),
            spread_threshold=self._cfg.get("spread_threshold", 6.0),
            panic_vix=self._cfg.get("panic_vix", 35.0),
            calm_vix=self._cfg.get("calm_vix", 20.0),
            base_kelly=self._cfg.get("base_kelly", 0.10),
            max_kelly=self._cfg.get("max_kelly", 0.25),
            bankroll_cents=self._bankroll_cents,
            max_contracts=self._cfg.get("max_contracts", 2),
        )
        strategy = VRPHarvestStrategy(config=cfg)
        strategy.update_vrp_from_state(vrp_state)
        strategy.update_bankroll(equity_cents)

        # Check if strategy would signal (using synthetic market data)
        from sibyl.markets.base import MarketData
        synthetic_market = MarketData(
            contract_id="SPY-PUT-VRP",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=0,
            open_interest=0,
        )

        loop = asyncio.new_event_loop()
        try:
            signals = loop.run_until_complete(
                strategy.on_market_data("SPY-PUT-VRP", synthetic_market)
            )
        finally:
            loop.close()

        if signals:
            self._state["signals_generated"] = self._state.get("signals_generated", 0) + len(signals)
            for sig in signals:
                logger.info(
                    "SIGNAL: %s side=%s qty=%d edge=%d¢ kelly=%.3f vrp=%.2f vix=%.1f",
                    sig.metadata.get("signal_type", "unknown"),
                    sig.side,
                    sig.quantity,
                    sig.edge_cents,
                    sig.kelly_fraction,
                    vrp_state.vrp,
                    vix,
                )

        # Log status
        regime = "PANIC" if vix >= cfg.panic_vix else (
            "STRESSED" if vix >= cfg.calm_vix else "CALM"
        )
        signal_str = f"{len(signals)} signal(s)" if signals else "no signal"
        logger.info(
            "VRP=%.2f VIX=%.1f RVol=%.1f Pct=%.0f%% Fat=%s Regime=%s → %s",
            vrp_state.vrp, vix, vrp_state.realized_vol,
            vrp_state.vrp_percentile * 100, vrp_state.is_premium_fat,
            regime, signal_str,
        )

        self._save_state()
        return snapshot

    def run(self, *, once: bool = False) -> None:
        """Main polling loop."""
        logger.info("VRP Paper Trader starting (poll=%ds, bankroll=$%d)",
                     self._poll_interval, self._bankroll_cents // 100)

        while self._running:
            try:
                self.evaluate()
            except Exception:
                logger.exception("Evaluation cycle failed")

            if once:
                break

            time.sleep(self._poll_interval)

        logger.info("VRP Paper Trader stopped")
        self._save_state()


def main() -> None:
    parser = argparse.ArgumentParser(description="VRP Harvest paper trading")
    parser.add_argument("--config", default="configs/paper_vrp.toml",
                        help="Config file path")
    parser.add_argument("--once", action="store_true",
                        help="Run single evaluation and exit")
    args = parser.parse_args()

    config = _load_config(args.config)
    trader = VRPPaperTrader(config)
    trader.run(once=args.once)


if __name__ == "__main__":
    main()
