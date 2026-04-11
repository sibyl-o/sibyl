"""Fetch unusual options activity and market flow from Unusual Whales.

Provides sweep detection, institutional flow classification, and
premium-weighted directional signals that Alpaca's basic options chain
data lacks.  Also provides market-wide flow gauges (tide, sector flow).

Endpoints (per UW OpenAPI spec configs/uw_openapi.yaml):
    GET /stock/{ticker}/flow-recent  — per-ticker options flow
    GET /option-trades/flow-alerts   — market-wide unusual flow alerts
    GET /market/market-tide          — aggregate market flow gauge

Usage:
    client = UnusualWhalesClient()
    fetcher = UWFlowFetcher(client=client)
    flow = await fetcher.fetch_ticker_flow("AAPL")
    signals = UWFlowFetcher.compute_flow_signals(flow)
    tide = await fetcher.fetch_market_tide()
    tide_signals = UWFlowFetcher.compute_market_tide_signals(tide)
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime

import numpy as np

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWFlowFetcher:
    """Fetch unusual options flow and market-wide gauges from UW.

    Args:
        client: Shared :class:`UnusualWhalesClient`.  If *None*, a new
                one is created on first use.
    """

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    # ── Per-ticker flow ──────────────────────────────────────

    async def fetch_ticker_flow(
        self,
        ticker: str,
        *,
        limit: int = 500,
    ) -> list[dict]:
        """Fetch options flow data for a single ticker.

        Args:
            ticker: Stock symbol (e.g. ``"AAPL"``).
            limit: Max records to return.

        Returns:
            List of normalized flow dicts with keys:
            ``date``, ``premium``, ``option_type``, ``strike``,
            ``expiry``, ``sentiment``, ``is_sweep``, ``is_block``,
            ``ask_side_premium``, ``bid_side_premium``.
            Empty list on error.
        """
        client = self._ensure_client()
        ticker = ticker.upper()

        data = await client.get(f"/stock/{ticker}/flow-recent")
        if not data:
            return []

        raw = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(raw, list):
            logger.warning("Unexpected flow response for %s: %s", ticker, type(raw))
            return []

        results = []
        for r in raw[:limit]:
            try:
                premium = _safe_float(r.get("total_premium", r.get("premium", 0)))
                if not (premium > 0):  # NaN-safe: NaN > 0 is False
                    continue

                ts_raw = r.get("date", r.get("executed_at", r.get("created_at", "")))
                try:
                    dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                    date_str = dt.strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    date_str = ""

                option_type = str(
                    r.get("put_call", r.get("option_type", r.get("type", "")))
                ).lower()
                sentiment = str(r.get("sentiment", "")).lower()
                is_sweep = (
                    bool(r.get("is_sweep", False)) or "sweep" in str(r.get("type", "")).lower()
                )
                is_block = bool(r.get("is_block", False))

                ask_side = _safe_float(r.get("total_ask_side_prem", r.get("ask_side_premium", 0)))
                bid_side = _safe_float(r.get("total_bid_side_prem", r.get("bid_side_premium", 0)))

                # Classify direction from premium side
                if option_type == "call":
                    bullish = ask_side > bid_side  # buying calls
                elif option_type == "put":
                    bullish = bid_side > ask_side  # selling puts
                else:
                    bullish = sentiment in ("bullish", "very_bullish")

                results.append(
                    {
                        "date": date_str,
                        "premium": premium,
                        "option_type": option_type,
                        "strike": _safe_float(r.get("strike", 0)),
                        "expiry": str(r.get("expiry", r.get("expiration_date", ""))),
                        "sentiment": sentiment,
                        "is_sweep": is_sweep,
                        "is_block": is_block,
                        "ask_side_premium": ask_side,
                        "bid_side_premium": bid_side,
                        "is_bullish": bullish,
                        # Institutional classification: use UW's flag if available,
                        # otherwise heuristic based on premium size (>$50K is
                        # institutional-scale; volume alone is unreliable).
                        "is_institutional": (
                            bool(r.get("is_institutional", False)) or premium >= 50_000 or is_block
                        ),
                    }
                )
            except (ValueError, TypeError, KeyError):
                continue

        logger.info("uw_flow %s: %d flow records fetched", ticker, len(results))
        return results

    # ── Market-wide tide ─────────────────────────────────────

    async def fetch_market_tide(self) -> dict:
        """Fetch market-wide flow gauge.

        Returns:
            Dict with market tide data including overall tide value,
            sector flows, institutional vs retail breakdown.
            Empty dict on error.
        """
        client = self._ensure_client()
        data = await client.get("/market/market-tide")
        if not data:
            return {}

        # Normalize the response
        tide_data = data.get("data", data) if isinstance(data, dict) else {}
        if not isinstance(tide_data, dict):
            # If data is a list, take the latest entry
            if isinstance(tide_data, list) and tide_data:
                tide_data = tide_data[-1]
            else:
                return {}

        return {
            "date": str(tide_data.get("date", datetime.now().strftime("%Y-%m-%d"))),
            "market_tide": _safe_float(tide_data.get("net_premium", tide_data.get("tide", 0))),
            "call_premium": _safe_float(tide_data.get("call_premium", 0)),
            "put_premium": _safe_float(tide_data.get("put_premium", 0)),
            "institutional_flow": _safe_float(tide_data.get("institutional_flow", 0)),
            "retail_flow": _safe_float(tide_data.get("retail_flow", 0)),
        }

    # ── Signal computation ───────────────────────────────────

    @staticmethod
    def compute_flow_signals(
        flow_data: list[dict],
        history: list[dict] | None = None,
    ) -> dict[str, float]:
        """Compute 7 feature-ready options flow signals.

        Args:
            flow_data: Recent flow records (from :meth:`fetch_ticker_flow`).
            history: Optional longer history (252 days) for z-score
                and percentile computation.

        Returns:
            Dict with 7 ``uw_flow_*`` feature keys.
        """
        out: dict[str, float] = {
            "uw_flow_premium_zscore": NAN,
            "uw_flow_call_put_premium_ratio": NAN,
            "uw_flow_sweep_pct": NAN,
            "uw_flow_bullish_pct": NAN,
            "uw_flow_large_trade_pctile": NAN,
            "uw_flow_put_call_oi_zscore": NAN,
            "uw_flow_institutional_ratio": NAN,
        }

        if not flow_data:
            return out

        total_premium = 0.0
        call_premium = 0.0
        put_premium = 0.0
        sweep_count = 0
        bullish_count = 0
        institutional_count = 0
        large_count = 0  # premium > $100K
        total_count = 0

        for f in flow_data:
            premium = float(f.get("premium", 0))
            if not (premium > 0):  # NaN-safe
                continue
            total_count += 1
            total_premium += premium

            opt_type = f.get("option_type", "")
            if opt_type == "call":
                call_premium += premium
            elif opt_type == "put":
                put_premium += premium

            if f.get("is_sweep", False):
                sweep_count += 1
            if f.get("is_bullish", False):
                bullish_count += 1
            if f.get("is_institutional", False):
                institutional_count += 1
            if premium >= 100_000:
                large_count += 1

        if total_count == 0:
            return out

        # uw_flow_sweep_pct
        out["uw_flow_sweep_pct"] = sweep_count / total_count

        # uw_flow_bullish_pct
        out["uw_flow_bullish_pct"] = bullish_count / total_count

        # uw_flow_institutional_ratio
        out["uw_flow_institutional_ratio"] = institutional_count / total_count

        # uw_flow_call_put_premium_ratio
        if put_premium > 0:
            out["uw_flow_call_put_premium_ratio"] = call_premium / put_premium
        elif call_premium > 0:
            out["uw_flow_call_put_premium_ratio"] = 10.0  # cap at 10x

        # uw_flow_premium_zscore + uw_flow_large_trade_pctile + uw_flow_put_call_oi_zscore
        if history:
            # Group history by day for z-score computation
            daily_premiums = _aggregate_daily_premiums(history)
            if len(daily_premiums) >= 20:
                arr = np.array(daily_premiums)
                std = np.std(arr, ddof=1)
                if std > 0:
                    out["uw_flow_premium_zscore"] = (total_premium - np.mean(arr)) / std

            # Large trade percentile
            daily_large_counts = _aggregate_daily_large_counts(history)
            if len(daily_large_counts) >= 20:
                pctile = np.sum(np.array(daily_large_counts) <= large_count)
                out["uw_flow_large_trade_pctile"] = pctile / len(daily_large_counts)

            # Put/call ratio z-score
            daily_pc_ratios = _aggregate_daily_pc_ratios(history)
            if len(daily_pc_ratios) >= 20:
                arr = np.array(daily_pc_ratios)
                std = np.std(arr, ddof=1)
                if std > 0:
                    if call_premium > 0:
                        current_ratio = put_premium / call_premium
                    elif put_premium > 0:
                        current_ratio = 10.0  # all-put: cap consistent with history
                    else:
                        current_ratio = None  # no classified options — skip
                    if current_ratio is not None:
                        out["uw_flow_put_call_oi_zscore"] = (current_ratio - np.mean(arr)) / std

        return out

    @staticmethod
    def compute_market_tide_signals(
        tide_data: dict,
        history: list[dict] | None = None,
        sector: str = "",
        sector_flows: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Compute 4 market-wide flow signals.

        Args:
            tide_data: Latest tide snapshot (from :meth:`fetch_market_tide`).
            history: Optional historical tide snapshots for z-score.
            sector: Ticker's GICS sector for sector rank.
            sector_flows: Dict of sector -> flow value.

        Returns:
            Dict with 4 ``uw_market_*`` feature keys.
        """
        out: dict[str, float] = {
            "uw_market_tide": NAN,
            "uw_market_tide_zscore": NAN,
            "uw_sector_flow_rank": NAN,
            "uw_institutional_retail_ratio": NAN,
        }

        if not tide_data:
            return out

        # Raw tide value, rescale to roughly -1 to +1
        raw_tide = float(tide_data.get("market_tide", 0))
        call_prem = float(tide_data.get("call_premium", 0))
        put_prem = float(tide_data.get("put_premium", 0))
        total_prem = call_prem + put_prem

        if total_prem > 0:
            # Net call premium as fraction of total
            out["uw_market_tide"] = (call_prem - put_prem) / total_prem
        elif raw_tide != 0:
            # Fallback: normalize raw net_premium to [-1, 1].
            # Divisor assumes raw value in dollars; $1B = full scale.
            # Calibrate against actual API response once live data available.
            out["uw_market_tide"] = max(-1.0, min(1.0, raw_tide / 1e9))

        # Institutional / retail ratio (clamped to [-10, 10])
        inst = float(tide_data.get("institutional_flow", 0))
        retail = float(tide_data.get("retail_flow", 0))
        if retail != 0:
            ratio = inst / retail
            out["uw_institutional_retail_ratio"] = max(-10.0, min(10.0, ratio))
        elif inst > 0:
            out["uw_institutional_retail_ratio"] = 10.0
        elif inst < 0:
            out["uw_institutional_retail_ratio"] = -10.0

        # Z-score from history
        if history and len(history) >= 20:
            hist_tides = []
            for h in history:
                cp = float(h.get("call_premium", 0))
                pp = float(h.get("put_premium", 0))
                tp = cp + pp
                if tp > 0:
                    hist_tides.append((cp - pp) / tp)
            if len(hist_tides) >= 20 and not np.isnan(out["uw_market_tide"]):
                arr = np.array(hist_tides)
                std = np.std(arr, ddof=1)
                if std > 0:
                    out["uw_market_tide_zscore"] = (out["uw_market_tide"] - np.mean(arr)) / std

        # Sector flow rank
        if sector_flows and sector:
            sorted_sectors = sorted(sector_flows.values())
            my_flow = sector_flows.get(sector, 0)
            n = len(sorted_sectors)
            if n > 0:
                rank = sum(1 for v in sorted_sectors if v <= my_flow)
                out["uw_sector_flow_rank"] = rank / n

        return out

    async def close(self) -> None:
        """Close the underlying client if we created it."""
        if self._client is not None:
            await self._client.close()


# ── Helpers ──────────────────────────────────────────────────


def _safe_float(val) -> float:
    """Convert to float, returning 0.0 on failure or NaN input."""
    try:
        result = float(str(val).replace(",", "").replace("$", ""))
        # NaN != NaN in IEEE 754 — guard against API returning "nan"
        if result != result:
            return 0.0
        return result
    except (ValueError, TypeError):
        return 0.0


def _aggregate_daily_premiums(records: list[dict]) -> list[float]:
    """Sum premiums per day from flow records."""
    daily: dict[str, float] = defaultdict(float)
    for r in records:
        date = r.get("date", "")
        premium = float(r.get("premium", 0))
        if date and premium > 0:
            daily[date] += premium
    return [daily[d] for d in sorted(daily.keys())]


def _aggregate_daily_large_counts(records: list[dict]) -> list[float]:
    """Count large trades (>$100K) per day."""
    daily: dict[str, int] = defaultdict(int)
    dates_seen: set[str] = set()
    for r in records:
        date = r.get("date", "")
        if not date:
            continue
        dates_seen.add(date)
        premium = float(r.get("premium", 0))
        if premium >= 100_000:
            daily[date] += 1
    return [daily.get(d, 0) for d in sorted(dates_seen)]


def _aggregate_daily_pc_ratios(records: list[dict]) -> list[float]:
    """Compute daily put/call premium ratios."""
    daily_call: dict[str, float] = defaultdict(float)
    daily_put: dict[str, float] = defaultdict(float)
    for r in records:
        date = r.get("date", "")
        premium = float(r.get("premium", 0))
        if not date or premium <= 0:
            continue
        opt_type = r.get("option_type", "")
        if opt_type == "call":
            daily_call[date] += premium
        elif opt_type == "put":
            daily_put[date] += premium

    all_dates = sorted(set(daily_call.keys()) | set(daily_put.keys()))
    ratios = []
    for d in all_dates:
        c = daily_call.get(d, 0)
        p = daily_put.get(d, 0)
        if c > 0:
            ratios.append(p / c)
        elif p > 0:
            # All-put day (no call premium): cap at 10.0 to avoid
            # excluding extreme bearish days from the distribution.
            ratios.append(10.0)
    return ratios
