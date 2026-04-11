"""
Options signal generator for the equities domain.

Thin adapter that converts directional equity forecasts (from the XGBoost
outperformance model or Claude LLM analyst) into specific option contract
signals. These signals are written to IPC for the OCaml derivatives engine
(sibyl-dx) to price, risk-manage, and execute.

Signal flow:
    Python equities model forecast  →  OptionsSignalGenerator
                                        → find ATM option, ~30 DTE
                                        → write signal to IPC
                                        → OCaml sibyl-dx reads & executes

Usage:
    from sibyl.domains.equities.options_signals import OptionsSignalGenerator

    # Any client with get_options_chain() works (Alpaca, Public.com, etc.)
    gen = OptionsSignalGenerator(client=exchange_client)
    signals = await gen.generate_signals(
        underlying="AAPL",
        direction=1,        # bullish
        confidence=0.75,
    )
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Signal dataclass
# ---------------------------------------------------------------------------


@dataclass
class OptionsSignal:
    """A single options trading signal for IPC to OCaml sibyl-dx.

    Fields match what the OCaml signal_consumer expects.
    """

    symbol: str  # OCC symbol, e.g. "AAPL250620C00150000"
    underlying: str
    direction: int  # +1 bullish (buy call), -1 bearish (buy put)
    confidence: float  # 0.0 to 1.0
    option_type: str  # "call" or "put"
    strike_price: float  # dollars
    expiry: str  # ISO date
    quantity: int  # contracts to trade
    source: str  # "equities_model" or "claude_analyst"


# ---------------------------------------------------------------------------
# Signal generator
# ---------------------------------------------------------------------------


# Default IPC signal directory for sibyl-dx
IPC_DIR = Path(IPC_BASE_DIR)


class OptionsSignalGenerator:
    """Convert directional equity forecasts to option contract signals.

    Given a bullish/bearish call on an underlying, finds the appropriate
    ATM option contract (~30 DTE) and generates an options signal that
    the OCaml sibyl-dx engine can consume via IPC.
    """

    def __init__(
        self,
        client: object | None = None,
        target_dte: int = 30,
        max_dte_deviation: int = 10,
        ipc_dir: Path = IPC_DIR,
    ):
        """Initialize options signal generator.

        Args:
            client: AlpacaClient instance (for fetching options chain).
                    Can be None for testing (uses mock chain).
            target_dte: Target days to expiry (default 30).
            max_dte_deviation: Max days away from target_dte to accept (default 10).
            ipc_dir: Directory for IPC signal files.
        """
        self._client = client
        self._target_dte = target_dte
        self._max_dte_deviation = max_dte_deviation
        self._ipc_dir = ipc_dir

    async def generate_signals(
        self,
        underlying: str,
        direction: int,
        confidence: float,
        *,
        spot_price: float | None = None,
        source: str = "equities_model",
        max_contracts: int = 5,
    ) -> list[OptionsSignal]:
        """Generate options signals from a directional forecast.

        Args:
            underlying: Underlying symbol (e.g. "AAPL").
            direction: +1 for bullish, -1 for bearish.
            confidence: Model confidence 0.0-1.0.
            spot_price: Current stock price (dollars). If None, uses mid from chain.
            source: Signal source identifier.
            max_contracts: Max contracts to signal (scaled by confidence).

        Returns:
            List of OptionsSignal (typically 1 signal).
        """
        if confidence < 0.5:
            logger.debug(
                "Low confidence %.2f for %s, skipping signal",
                confidence,
                underlying,
            )
            return []

        # Determine option type from direction
        option_type = "call" if direction > 0 else "put"

        # Target expiry window
        today = date.today()
        target_expiry = today + timedelta(days=self._target_dte)
        min_expiry = target_expiry - timedelta(days=self._max_dte_deviation)
        max_expiry = target_expiry + timedelta(days=self._max_dte_deviation)

        # Fetch options chain if client available
        contract = await self._find_atm_contract(
            underlying=underlying,
            option_type=option_type,
            spot_price=spot_price,
            min_expiry=min_expiry,
            max_expiry=max_expiry,
        )

        if contract is None:
            logger.warning(
                "No suitable %s contract found for %s (DTE=%d±%d)",
                option_type,
                underlying,
                self._target_dte,
                self._max_dte_deviation,
            )
            return []

        # Scale quantity by confidence: 50% → 1 contract, 100% → max_contracts
        qty = max(1, int((confidence - 0.5) * 2 * max_contracts + 0.5))
        qty = min(qty, max_contracts)

        signal = OptionsSignal(
            symbol=contract["symbol"],
            underlying=underlying,
            direction=direction,
            confidence=confidence,
            option_type=option_type,
            strike_price=contract["strike"],
            expiry=contract["expiry"],
            quantity=qty,
            source=source,
        )

        logger.info(
            "Generated signal: %s %s %dx @ $%.2f exp=%s (conf=%.2f)",
            option_type.upper(),
            signal.symbol,
            qty,
            contract["strike"],
            contract["expiry"],
            confidence,
        )

        return [signal]

    async def _find_atm_contract(
        self,
        underlying: str,
        option_type: str,
        spot_price: float | None,
        min_expiry: date,
        max_expiry: date,
    ) -> dict | None:
        """Find the nearest ATM contract within the expiry window.

        Returns dict with keys: symbol, strike, expiry.
        """
        if self._client is None:
            return None

        # Use the client's get_options_chain method
        try:
            contracts = await self._client.get_options_chain(  # type: ignore[attr-defined]
                underlying,
                expiration_date_gte=min_expiry.isoformat(),
                expiration_date_lte=max_expiry.isoformat(),
                option_type=option_type,
            )
        except Exception:
            logger.exception("Failed to fetch options chain for %s", underlying)
            return None

        if not contracts:
            return None

        # Find closest to ATM by strike distance
        best = None
        best_dist = float("inf")
        effective_spot = spot_price or 0

        for c in contracts:
            if c.status != "active":
                continue
            dist = abs(c.strike_price - effective_spot) if effective_spot else 0
            if dist < best_dist:
                best_dist = dist
                best = c

        if best is None:
            return None

        return {
            "symbol": best.symbol,
            "strike": best.strike_price,
            "expiry": best.expiration_date,
        }

    @staticmethod
    def optimal_covered_call_strike(
        spot: float, iv: float, tau: float, otm_factor: float = 0.50
    ) -> float:
        """Optimal covered call strike at otm_factor × σ√τ OTM.

        Places the short call strike at a fraction of one standard deviation
        above spot, balancing premium income against assignment risk.

        Reference: Israelov & Nielsen (2015), "Covered Calls Uncovered."

        Args:
            spot: Current underlying price.
            iv: Annualized implied volatility.
            tau: Time to expiry in years.
            otm_factor: Fraction of σ√τ OTM (0.50 = half-sigma, default).

        Returns:
            Optimal strike price.
        """
        return spot * math.exp(otm_factor * iv * math.sqrt(tau))

    def write_signals_ipc(self, signals: list[OptionsSignal]) -> Path | None:
        """Write signals to IPC file for OCaml sibyl-dx consumption.

        Writes to /tmp/sibyl-dx/signals.json (matches OCaml signal_consumer).

        Returns the path written, or None if no signals.
        """
        if not signals:
            return None

        self._ipc_dir.mkdir(parents=True, exist_ok=True)
        path = self._ipc_dir / "signals.json"

        payload = {
            "signals": [asdict(s) for s in signals],
            "timestamp": date.today().isoformat(),
        }

        path.write_text(json.dumps(payload, indent=2))
        logger.info("Wrote %d signals to %s", len(signals), path)
        return path
