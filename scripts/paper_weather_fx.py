#!/usr/bin/env python3
"""ForecastEx weather paper trading runner.

Generates weather contracts, fetches GFS forecasts from Open-Meteo,
runs the WeatherPredictionModel, and logs signals + hypothetical P&L.

Works without IB Gateway — uses offline ForecastEx scanner + GFS model.
When IB Gateway is running, can optionally validate contracts live.

Usage:
    uv run python scripts/paper_weather_fx.py
    uv run python scripts/paper_weather_fx.py --once
    uv run python scripts/paper_weather_fx.py --horizon 14 --cities CHI,NYC,DEN
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("paper_weather_fx")
console = Console()


#: Set on the first failed notification, so a broken notifier is ONE error, not one per cycle.
_SD_NOTIFY_FAILED = False


def _sd_notify(state: str) -> None:
    """Best-effort systemd notification, never fatal.

    Outside systemd (no ``NOTIFY_SOCKET``) there is nothing to notify, and it returns.
    Under systemd it notifies with ``debug=True``: ``sdnotify``'s default swallows every
    connect and send failure, so a socket that is gone would starve the watchdog in
    silence. Such a failure (or the package missing) is logged ONCE at ERROR, since under
    WatchdogSec it means systemd kills this runner every period; later pings are still
    attempted, so a transient failure does not become permanent silence."""
    global _SD_NOTIFY_FAILED
    if not os.environ.get("NOTIFY_SOCKET"):
        return
    try:
        import sdnotify

        sdnotify.SystemdNotifier(debug=True).notify(state)
    except Exception:  # noqa: BLE001 - a notification must never stop the runner
        if not _SD_NOTIFY_FAILED:
            _SD_NOTIFY_FAILED = True
            logger.error(
                "sd_notify(%r) failed: under WatchdogSec, systemd will restart this runner "
                "every period",
                state,
                exc_info=True,
            )


#: Failed cycles in a row after which the loop stops pinging its watchdog, so systemd
#: restarts the runner rather than a loop that fails fast forever reporting itself alive.
#: One successful cycle resets the count.
MAX_FAILED_CYCLES_BEFORE_RESTART = 30


class ForecastExPaperTrader:
    """Paper trade weather contracts on ForecastEx using GFS model."""

    def __init__(
        self,
        model_dir: str = "models/weather_v2",
        horizon_days: int = 7,
        min_edge_cents: float = 5.0,
        cities: list[str] | None = None,
        poll_interval: int = 1800,  # 30 min — GFS updates every 6h
        checkpoint_path: str = "data/paper_weather_fx_state.json",
    ) -> None:
        self._model_dir = model_dir
        self._horizon_days = horizon_days
        self._min_edge = min_edge_cents
        self._cities = cities
        self._poll_interval = poll_interval
        self._checkpoint_path = Path(checkpoint_path)
        self._running = True

        # Load model + forecast service
        from sibyl.domains.weather.forecastex_scanner import ForecastExWeatherScanner
        from sibyl.domains.weather.model import WeatherPredictionModel
        from sibyl.domains.weather.parser import WeatherContractParser

        self._model = WeatherPredictionModel(model_dir=model_dir)
        self._parser = WeatherContractParser()
        self._scanner = ForecastExWeatherScanner(cities=cities)

        # State
        self._state = self._load_state()

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Received signal %d, shutting down", signum)
        self._running = False

    def _load_state(self) -> dict:
        if self._checkpoint_path.exists():
            try:
                return json.loads(self._checkpoint_path.read_text())
            except Exception:
                pass
        return {
            "initial_equity_cents": 100_000,  # $1000
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "positions": {},
            "pnl_history": [],
            "kill_switch": {"active": False},
            "drawdown": {"max_drawdown_pct": 0.0},
            "start_time": datetime.now(UTC).isoformat(),
            "signals": [],
            "last_scan": None,
            "contracts_scanned": 0,
            "signals_generated": 0,
        }

    def _save_state(self) -> None:
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._checkpoint_path.write_text(json.dumps(self._state, indent=2) + "\n")

    def evaluate(self) -> dict:
        """Single evaluation cycle: scan → predict → signal."""
        from sibyl.domains.weather.data.forecast_service import WeatherForecastService

        # Generate candidates
        candidates = self._scanner.generate_candidates(
            horizon_days=self._horizon_days,
        )
        logger.info("Generated %d ForecastEx weather candidates", len(candidates))

        # Refresh forecasts
        service = WeatherForecastService(
            cache_dir="data/weather/forecast_cache",
            horizon_days=self._horizon_days,
            ensemble=True,
        )
        try:
            n_fetched = asyncio.run(
                service.refresh(
                    cities=self._cities or None,
                )
            )
            logger.info("Fetched %d forecasts from Open-Meteo GFS", n_fetched)
        except Exception as e:
            logger.error("Forecast refresh failed: %s", e)
            n_fetched = 0

        from collections import Counter, defaultdict

        from sibyl.domains.weather.model import is_tradeable

        # Evaluate each candidate. Health is tracked PER CONTRACT FAMILY: the outage this
        # guards against was temperature-only (precipitation kept pricing), so a
        # cycle-wide "every prediction refused" test logged it at INFO.
        signals = []
        health: defaultdict[str, Counter[str]] = defaultdict(Counter)
        reasons: defaultdict[str, Counter[str]] = defaultdict(Counter)
        for cand in candidates:
            if cand.parsed is None:
                continue

            city = cand.parsed.extra.get("city", "")
            target_date = cand.parsed.extra.get("target_date", "")

            # Get forecast context
            forecast = service.get_forecast(city, target_date)
            if forecast is None:
                continue

            # Build context
            ctx: dict = {
                "forecast_high_f": forecast.forecast_high_f,
                "forecast_low_f": forecast.forecast_low_f,
            }
            if forecast.snowfall_sum_in is not None:
                ctx["snowfall_sum_in"] = forecast.snowfall_sum_in
            if forecast.precip_sum_in is not None:
                ctx["precip_sum_in"] = forecast.precip_sum_in
            if forecast.precip_probability_max is not None:
                ctx["precip_probability_max"] = forecast.precip_probability_max
            if forecast.wind_speed_max_mph is not None:
                ctx["wind_speed_max_mph"] = forecast.wind_speed_max_mph
            if forecast.wind_gusts_max_mph is not None:
                ctx["wind_gusts_max_mph"] = forecast.wind_gusts_max_mph

            # Ensemble
            ensemble = service.get_ensemble(city, target_date)
            if ensemble is not None:
                ctx["ensemble"] = ensemble

            # Predict. These are THRESHOLD contracts: the scanner stamps
            # `contract_geometry="threshold"` on each one. Without it the model reads a
            # Kalshi cell and refuses every leg of a pure-T ladder as `cell_unplaceable`.
            family = (
                "temperature"
                if cand.contract_type in ("daily_high", "daily_low")
                else cand.contract_type
            )
            health[family]["attempted"] += 1
            try:
                result = self._model.predict_full(
                    cand.kalshi_ticker,
                    cand.parsed,
                    **ctx,
                )
            except Exception as e:
                health[family]["raised"] += 1
                logger.debug("Prediction failed for %s: %s", cand.ticker, e)
                continue
            # A refusal is a dict carrying a 0.5 placeholder. It used to be neutralized
            # only by the hardcoded 50c mid — against any real price it would trade.
            if not is_tradeable(result):
                health[family]["refused"] += 1
                reasons[family][str(result.get("skip_reason") or "declined")] += 1
                continue
            health[family]["tradeable"] += 1

            prob = float(result["probability"])  # present: is_tradeable checked it
            confidence = result.get("confidence", 0.0)

            # Synthetic market price = 50¢ (midpoint) since no live data
            # In live mode, we'd get this from IBKR
            market_mid = 50

            # Edge in cents
            edge = abs(prob * 100 - market_mid)

            if edge >= self._min_edge and confidence > 0.1:
                side = "yes" if prob > 0.5 else "no"
                sig = {
                    "ts": datetime.now(UTC).isoformat(),
                    "ticker": cand.ticker,
                    "kalshi_ticker": cand.kalshi_ticker,
                    "city": city,
                    "target_date": target_date,
                    "contract_type": cand.contract_type,
                    "threshold": cand.threshold,
                    "model_prob": round(prob, 4),
                    "confidence": round(confidence, 3),
                    "market_mid_cents": market_mid,
                    "edge_cents": round(edge, 1),
                    "side": side,
                    "corrected_temp": result.get("corrected_temp"),
                    "sigma": result.get("sigma"),
                }
                signals.append(sig)

        # A refusal must be visible where an operator looks. An empty signal list is
        # also what a quiet market looks like, which is how this runner went dark
        # without anyone noticing. A family is DARK when it was attempted and not one
        # prediction came back usable — refused or raised. Zero signals from usable
        # predictions is a quiet market, not an outage, and is not warned about.
        for family, h in sorted(health.items()):
            failed = h["refused"] + h["raised"]
            if not failed:
                continue
            dark = h["tradeable"] == 0
            logger.log(
                logging.WARNING if dark else logging.INFO,
                "%s: %d of %d predictions failed (%d refused %s, %d raised)%s",
                family,
                failed,
                h["attempted"],
                h["refused"],
                dict(reasons[family]),
                h["raised"],
                f" — every {family} prediction failed, {family} is dark" if dark else "",
            )
        n_refused = sum(h["refused"] for h in health.values())
        n_raised = sum(h["raised"] for h in health.values())

        # Update state
        self._state["last_scan"] = datetime.now(UTC).isoformat()
        self._state["contracts_scanned"] = len(candidates)
        self._state["signals_generated"] = self._state.get("signals_generated", 0) + len(signals)

        # Keep last 500 signals
        all_sigs = self._state.setdefault("signals", [])
        all_sigs.extend(signals)
        if len(all_sigs) > 500:
            self._state["signals"] = all_sigs[-500:]

        # Record equity for PnL history
        equity = (
            self._state["initial_equity_cents"]
            + self._state["realized_pnl_cents"]
            + self._state["unrealized_pnl_cents"]
        )
        history = self._state.setdefault("pnl_history", [])
        history.append(
            {
                "ts": datetime.now(UTC).isoformat(),
                "equity_cents": equity,
            }
        )
        if len(history) > 10000:
            self._state["pnl_history"] = history[-10000:]

        self._save_state()

        # Display results
        self._display_results(candidates, signals, n_fetched)

        return {
            "candidates": len(candidates),
            "forecasts_fetched": n_fetched,
            "signals": len(signals),
            "refused": n_refused,
            "errored": n_raised,
        }

    def _display_results(
        self,
        candidates: list,
        signals: list[dict],
        n_fetched: int,
    ) -> None:
        """Rich console output for current cycle."""
        console.print(f"\n[bold]ForecastEx Weather Scan[/] — {datetime.now(UTC):%H:%M:%S UTC}")
        console.print(
            f"  Candidates: {len(candidates)}"
            f"  |  Forecasts: {n_fetched}"
            f"  |  Signals: {len(signals)}"
        )

        if not signals:
            console.print(f"  [dim]No signals above {self._min_edge:.0f}¢ edge threshold[/]")
            return

        table = Table(title=f"Weather Signals ({len(signals)})")
        table.add_column("Ticker", style="bold", max_width=35)
        table.add_column("City")
        table.add_column("Date")
        table.add_column("Type")
        table.add_column("Thresh")
        table.add_column("Prob", justify="right")
        table.add_column("Conf", justify="right")
        table.add_column("Edge", justify="right")
        table.add_column("Side")

        for s in sorted(signals, key=lambda x: -x["edge_cents"])[:20]:
            edge_style = "green" if s["edge_cents"] >= 10 else "yellow"
            table.add_row(
                s["ticker"][:35],
                s["city"],
                s["target_date"],
                s["contract_type"],
                str(s["threshold"]),
                f"{s['model_prob']:.1%}",
                f"{s['confidence']:.2f}",
                f"[{edge_style}]{s['edge_cents']:.0f}¢[/{edge_style}]",
                s["side"].upper(),
            )

        console.print(table)

        # City summary
        by_city: dict[str, int] = {}
        for s in signals:
            by_city[s["city"]] = by_city.get(s["city"], 0) + 1
        city_str = ", ".join(f"{c}={n}" for c, n in sorted(by_city.items(), key=lambda x: -x[1]))
        console.print(f"  By city: {city_str}")

    def run(self, *, once: bool = False) -> None:
        """Main polling loop."""
        logger.info(
            "ForecastEx Weather Paper Trader starting (model=%s, horizon=%dd, poll=%ds)",
            self._model_dir,
            self._horizon_days,
            self._poll_interval,
        )

        failed_in_a_row = 0
        while self._running:
            try:
                self.evaluate()
                failed_in_a_row = 0
            except Exception:
                failed_in_a_row += 1
                logger.exception("Evaluation cycle failed")
            # The unit's WatchdogSec needs this, or systemd kills the runner every period
            # (#1886). A failed cycle is a live loop and pings; a hung one goes quiet, and so
            # does one that has failed MAX_FAILED_CYCLES_BEFORE_RESTART in a row.
            if failed_in_a_row < MAX_FAILED_CYCLES_BEFORE_RESTART:
                _sd_notify("WATCHDOG=1")
            elif failed_in_a_row == MAX_FAILED_CYCLES_BEFORE_RESTART:
                logger.error(
                    "%d evaluation cycles failed in a row: no longer pinging the watchdog, "
                    "so systemd restarts this runner",
                    failed_in_a_row,
                )

            if once:
                break

            time.sleep(self._poll_interval)

        logger.info("ForecastEx Weather Paper Trader stopped")
        self._save_state()


def main() -> None:
    parser = argparse.ArgumentParser(description="ForecastEx weather paper trading")
    parser.add_argument("--model-dir", default="models/weather_v2", help="Weather model directory")
    parser.add_argument("--horizon", type=int, default=7, help="Forecast horizon in days")
    parser.add_argument("--min-edge", type=float, default=5.0, help="Minimum edge in cents")
    parser.add_argument("--cities", default=None, help="Comma-separated city codes (default: all)")
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=1800,
        help="Poll interval in seconds (default: 1800 = 30min)",
    )
    parser.add_argument("--once", action="store_true", help="Run single evaluation and exit")
    args = parser.parse_args()

    cities = args.cities.split(",") if args.cities else None

    trader = ForecastExPaperTrader(
        model_dir=args.model_dir,
        horizon_days=args.horizon,
        min_edge_cents=args.min_edge,
        cities=cities,
        poll_interval=args.poll_interval,
    )
    trader.run(once=args.once)


if __name__ == "__main__":
    main()
