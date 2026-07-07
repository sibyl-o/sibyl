"""Fetch options chain data from Deribit public API.

Deribit provides free, US-accessible endpoints for:
  - Active option instrument listings (strikes, expiries)
  - Book summaries with volume, OI, greeks per instrument

Usage:
    fetcher = OptionsFetcher()
    summaries = await fetcher.fetch_options_summary("BTC")
    chain = await fetcher.fetch_options_chain("BTC")
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import OptionsChain, OptionSummary
from sibyl.pricing.bs import bs_greeks

logger = logging.getLogger(__name__)

DERIBIT_BASE = "https://www.deribit.com"

_CURRENCY_MAP = {"BTC": "BTC", "ETH": "ETH"}


class OptionsFetcher:
    """Fetch options chain data from Deribit public API."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(base_url=DERIBIT_BASE, timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_options_summary(self, asset: str) -> list[OptionSummary]:
        """Fetch all active option summaries for an asset.

        Uses ``GET /api/v2/public/get_book_summary_by_currency`` which
        returns volume, OI, bid/ask, and greeks for every listed option.

        Args:
            asset: "BTC" or "ETH".

        Returns:
            List of OptionSummary dataclasses, one per instrument.
        """
        currency = _CURRENCY_MAP.get(asset.upper())
        if currency is None:
            # Expected steady-state for assets Deribit lists no options for
            # (SOL/AVAX) — now called on a live cooldown, so keep it at debug
            # to avoid a warning every cooldown window per unsupported asset.
            logger.debug("No Deribit options market for asset: %s", asset)
            return []

        try:
            await self._limiter.acquire()
            resp = await self._client.get(
                "/api/v2/public/get_book_summary_by_currency",
                params={"currency": currency, "kind": "option"},
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._client.get(
                    "/api/v2/public/get_book_summary_by_currency",
                    params={"currency": currency, "kind": "option"},
                )
            resp.raise_for_status()
            data = resp.json().get("result", [])
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Deribit options summary fetch failed: %s", exc)
            return []

        summaries: list[OptionSummary] = []
        for item in data:
            instrument = item.get("instrument_name", "")
            parsed = self._parse_instrument_name(instrument)
            if parsed is None:
                continue

            strike, expiry, option_type = parsed

            # Greeks may be absent for illiquid options
            greeks = item.get("greeks") or {}
            delta = greeks.get("delta")
            gamma = greeks.get("gamma")
            vega = greeks.get("vega")
            theta = greeks.get("theta")

            underlying_price = float(item.get("underlying_price", 0))
            # Deribit's get_book_summary_by_currency returns mark_iv but NO greeks
            # object, so delta/gamma/vega/theta are None for EVERY row — which the
            # downstream per-strike chain drops (`if s.delta is None: continue`),
            # starving the entire SVI/eSSVI surface-feature family. The endpoint
            # gives everything needed to price the option ourselves, so when
            # Deribit omits greeks we compute them locally from the row's mark_iv.
            # mark_iv is a PERCENT (same convention as iv_fetcher.py) → /100.
            mark_iv = item.get("mark_iv")
            if delta is None and mark_iv is not None and underlying_price > 0:
                vol = float(mark_iv) / 100.0
                tte = (expiry - datetime.now(UTC)).total_seconds() / (365.25 * 86400.0)
                # NOTE: locally-computed theta/vega are annualized / per-1.00-vol,
                # whereas Deribit's ticker-endpoint greeks convention is per-day /
                # per-1% — irrelevant today (this endpoint never returns greeks;
                # chain consumers use only delta as a gate + iv) but a unit trap
                # if a future consumer aggregates greeks.
                if strike > 0 and vol > 0 and tte > 0:
                    try:
                        g = bs_greeks(underlying_price, strike, tte, vol, 0.0, option_type)
                        delta, gamma, vega, theta = g.delta, g.gamma, g.vega, g.theta
                    except (ValueError, ZeroDivisionError):
                        pass

            summaries.append(
                OptionSummary(
                    instrument_name=instrument,
                    strike=strike,
                    expiry=expiry,
                    option_type=option_type,
                    open_interest=float(item.get("open_interest", 0)),
                    volume_24h=float(item.get("volume", 0)),
                    mark_price=float(item.get("mark_price", 0)),
                    underlying_price=underlying_price,
                    delta=float(delta) if delta is not None else None,
                    gamma=float(gamma) if gamma is not None else None,
                    vega=float(vega) if vega is not None else None,
                    theta=float(theta) if theta is not None else None,
                    mark_iv=float(mark_iv) if mark_iv is not None else None,
                ),
            )

        logger.info(
            "Deribit: fetched %d option summaries for %s",
            len(summaries),
            asset,
        )
        return summaries

    async def fetch_options_chain(self, asset: str) -> OptionsChain | None:
        """Fetch options summary and compute aggregate chain metrics.

        Args:
            asset: "BTC" or "ETH".

        Returns:
            OptionsChain with total OI, max pain, net gamma, put/call ratio.
            Returns None if no data could be fetched.
        """
        summaries = await self.fetch_options_summary(asset)
        if not summaries:
            return None

        now = datetime.now(UTC)

        total_oi = sum(s.open_interest for s in summaries)
        call_oi = sum(s.open_interest for s in summaries if s.option_type == "call")
        put_oi = sum(s.open_interest for s in summaries if s.option_type == "put")
        put_call_oi_ratio = put_oi / call_oi if call_oi > 0 else float("nan")

        # Nearest expiry
        future_expiries = [s.expiry for s in summaries if s.expiry > now]
        nearest_expiry = min(future_expiries) if future_expiries else None

        # Max pain: strike where total option holder pain is minimized
        max_pain_strike = self._compute_max_pain(summaries)

        # Net gamma: sum(call_gamma * call_OI - put_gamma * put_OI)
        net_gamma = self._compute_net_gamma(summaries)

        chain = OptionsChain(
            timestamp=now,
            asset=asset.upper(),
            total_oi=total_oi,
            max_pain_strike=max_pain_strike,
            net_gamma=net_gamma,
            nearest_expiry=nearest_expiry,
            put_call_oi_ratio=put_call_oi_ratio,
        )

        logger.info(
            "Deribit: %s chain — OI=%.0f, max_pain=%.0f, net_gamma=%.6f, P/C=%.2f",
            asset,
            total_oi,
            max_pain_strike,
            net_gamma,
            put_call_oi_ratio,
        )
        return chain

    # ── Private helpers ────────────────────────────────────

    @staticmethod
    def _parse_instrument_name(name: str) -> tuple[float, datetime, str] | None:
        """Parse Deribit instrument name into (strike, expiry, option_type).

        Format: ``BTC-28FEB26-100000-C`` → (100000.0, datetime, "call")
        """
        parts = name.split("-")
        if len(parts) < 4:
            return None

        # Option type: last part is "C" or "P"
        opt_char = parts[-1].upper()
        if opt_char == "C":
            option_type = "call"
        elif opt_char == "P":
            option_type = "put"
        else:
            return None

        # Strike: second-to-last part
        try:
            strike = float(parts[-2])
        except ValueError:
            return None

        # Expiry: second part, format like "28FEB26"
        try:
            expiry = datetime.strptime(parts[1], "%d%b%y").replace(tzinfo=UTC)
        except ValueError:
            return None

        return strike, expiry, option_type

    @staticmethod
    def _compute_max_pain(summaries: list[OptionSummary]) -> float:
        """Compute max pain strike (minimum total option holder pain).

        For each candidate strike, compute the total intrinsic value
        that all option holders would lose if the underlying expired there:
        - Calls: max(0, strike_candidate - call_strike) * call_OI  (calls ITM below)
        - Puts: max(0, put_strike - strike_candidate) * put_OI  (puts ITM above)

        The strike with minimum total pain is max pain.
        """
        # Collect unique strikes
        strikes = sorted({s.strike for s in summaries})
        if not strikes:
            return 0.0

        # Build OI by strike and type
        call_oi: dict[float, float] = defaultdict(float)
        put_oi: dict[float, float] = defaultdict(float)
        for s in summaries:
            if s.option_type == "call":
                call_oi[s.strike] += s.open_interest
            else:
                put_oi[s.strike] += s.open_interest

        best_strike = strikes[0]
        best_pain = float("inf")

        for candidate in strikes:
            pain = 0.0
            # Pain for call holders: calls are ITM when candidate > call_strike
            for k, oi in call_oi.items():
                if candidate > k:
                    pain += (candidate - k) * oi
            # Pain for put holders: puts are ITM when candidate < put_strike
            for k, oi in put_oi.items():
                if candidate < k:
                    pain += (k - candidate) * oi

            if pain < best_pain:
                best_pain = pain
                best_strike = candidate

        return best_strike

    @staticmethod
    def _compute_net_gamma(summaries: list[OptionSummary]) -> float:
        """Compute net dealer gamma estimate.

        If gamma is available from the API:
            net_gamma = sum(call_gamma * call_OI - put_gamma * put_OI)

        If gamma is not available, approximate using OI distribution:
            Options near the money contribute more gamma. Use a simple
            Gaussian approximation based on distance from underlying.
        """
        has_greeks = any(s.gamma is not None for s in summaries)

        if has_greeks:
            # Use actual gamma values from Deribit
            net = 0.0
            for s in summaries:
                if s.gamma is None:
                    continue
                if s.option_type == "call":
                    net += s.gamma * s.open_interest
                else:
                    net -= s.gamma * s.open_interest
            return net

        # Fallback: approximate gamma from OI distribution
        # Gamma is highest ATM and decays with distance from spot
        net = 0.0
        for s in summaries:
            if s.underlying_price <= 0 or s.open_interest <= 0:
                continue
            # Normalized distance from spot
            moneyness = math.log(s.underlying_price / s.strike) if s.strike > 0 else 0.0
            # Approximate gamma as Gaussian centered at ATM
            approx_gamma = math.exp(-0.5 * (moneyness / 0.1) ** 2)
            if s.option_type == "call":
                net += approx_gamma * s.open_interest
            else:
                net -= approx_gamma * s.open_interest
        return net

    @staticmethod
    def _compute_net_vega(summaries: list[OptionSummary]) -> float:
        """Compute net dealer vega exposure.

        net_vega = sum(call_vega * call_OI - put_vega * put_OI)

        Positive net vega means dealers benefit from IV increases;
        negative means they're short vol and may hedge by selling.
        Returns 0.0 if no vega data available.
        """
        net = 0.0
        for s in summaries:
            if s.vega is None:
                continue
            if s.option_type == "call":
                net += s.vega * s.open_interest
            else:
                net -= s.vega * s.open_interest
        return net

    @staticmethod
    def _compute_avg_theta_atm(summaries: list[OptionSummary]) -> float:
        """Compute average theta for near-ATM options.

        ATM defined as |log(underlying/strike)| < 0.05.
        Returns NaN if no ATM options with theta data.
        """
        thetas: list[float] = []
        for s in summaries:
            if s.theta is None or s.underlying_price <= 0 or s.strike <= 0:
                continue
            moneyness = abs(math.log(s.underlying_price / s.strike))
            if moneyness < 0.05:
                thetas.append(s.theta)
        return sum(thetas) / len(thetas) if thetas else float("nan")
