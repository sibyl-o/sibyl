"""Fetch options-level data from Unusual Whales — P1 endpoints.

Consolidates: net premium ticks, max pain, OI change, options volume,
spot GEX by strike (gamma walls), and seasonality.

All endpoints verified against configs/uw_openapi.yaml.
"""

from __future__ import annotations

import logging
import math

import numpy as np

logger = logging.getLogger(__name__)
NAN = float("nan")


class UWNetPremiumFetcher:
    """Per-minute net call/put premium + delta ticks.

    Endpoint: GET /stock/{ticker}/net-prem-ticks
    Richer signal than flow-recent — per-minute delta breakdown.
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/net-prem-ticks")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """5 features from net premium ticks."""
        out = {
            "uw_net_premium_ratio": NAN,
            "uw_delta_flow_direction": NAN,
            "uw_premium_velocity": NAN,
            "uw_call_premium_zscore": NAN,
            "uw_premium_skew": NAN,
        }
        if not records:
            return out

        call_prems = []
        put_prems = []
        for r in records:
            cp = _sf(r.get("net_call_premium"))
            pp = _sf(r.get("net_put_premium"))
            if _v(cp):
                call_prems.append(cp)
            if _v(pp):
                put_prems.append(pp)

        if call_prems and put_prems:
            total_call = sum(call_prems)
            total_put = sum(put_prems)
            total = abs(total_call) + abs(total_put)
            if total > 0:
                out["uw_net_premium_ratio"] = total_call / total
            out["uw_premium_skew"] = total_call - total_put

        # Delta flow direction from fill deltas
        call_deltas = [_sf(r.get("call_fill_delta", r.get("net_call_volume", 0))) for r in records]
        put_deltas = [_sf(r.get("put_fill_delta", r.get("net_put_volume", 0))) for r in records]
        valid_cd = [d for d in call_deltas if _v(d)]
        valid_pd = [d for d in put_deltas if _v(d)]
        if valid_cd and valid_pd:
            out["uw_delta_flow_direction"] = sum(valid_cd) + sum(valid_pd)

        # Premium velocity: slope of cumulative premium
        if len(call_prems) >= 5:
            arr = np.array(call_prems)
            cumsum = np.cumsum(arr)
            x = np.arange(len(cumsum))
            if len(x) > 1:
                slope = np.polyfit(x, cumsum, 1)[0]
                out["uw_premium_velocity"] = float(slope)

        # Call premium z-score
        if len(call_prems) >= 5:
            arr = np.array(call_prems)
            std = arr.std()
            if std > 0:
                out["uw_call_premium_zscore"] = float((arr[-1] - arr.mean()) / std)

        return out


class UWMaxPainFetcher:
    """Max pain per expiry — price magnet near expiration.

    Endpoint: GET /stock/{ticker}/max-pain
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/max-pain")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """2 features from max pain data."""
        out = {"uw_max_pain_distance": NAN, "uw_max_pain_convergence": NAN}
        if not records:
            return out

        latest = records[0]
        close = _sf(latest.get("close"))
        max_pain = _sf(latest.get("max_pain"))

        if _v(close) and _v(max_pain) and close > 0:
            out["uw_max_pain_distance"] = (close - max_pain) / close

        # Convergence: how much has price moved toward max pain recently
        if len(records) >= 2:
            prev_close = _sf(records[1].get("close"))
            if _v(prev_close) and _v(max_pain) and _v(close):
                prev_dist = abs(prev_close - max_pain)
                curr_dist = abs(close - max_pain)
                if prev_dist > 0:
                    out["uw_max_pain_convergence"] = (prev_dist - curr_dist) / prev_dist

        return out


class UWOIChangeFetcher:
    """Open interest changes — new position conviction signal.

    Endpoint: GET /stock/{ticker}/oi-change
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/oi-change")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """3 features from OI change data."""
        out = {
            "uw_net_oi_change": NAN,
            "uw_oi_put_call_flow": NAN,
            "uw_max_oi_spike": NAN,
        }
        if not records:
            return out

        total_oi_change: float = 0.0
        call_oi: float = 0.0
        put_oi: float = 0.0
        max_change: float = 0.0

        for r in records:
            oi_chg = _sf(r.get("curr_oi", 0))
            symbol = r.get("option_symbol", "")
            if _v(oi_chg):
                total_oi_change += oi_chg
                max_change = max(max_change, abs(oi_chg))
                if "C" in symbol[10:12]:  # OCC format: after date chars
                    call_oi += oi_chg
                else:
                    put_oi += oi_chg

        out["uw_net_oi_change"] = float(total_oi_change)
        out["uw_max_oi_spike"] = float(max_change)
        total = abs(call_oi) + abs(put_oi)
        if total > 0:
            out["uw_oi_put_call_flow"] = call_oi / total

        return out


class UWOptionsVolumeFetcher:
    """Daily total options volume/premium by call/put.

    Endpoint: GET /stock/{ticker}/options-volume
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/options-volume")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """4 features from options volume data."""
        out = {
            "uw_pc_ratio": NAN,
            "uw_pc_premium_ratio": NAN,
            "uw_options_vol_vs_avg": NAN,
            "uw_premium_concentration": NAN,
        }
        if not records:
            return out

        latest = records[0] if isinstance(records, list) else records
        if isinstance(latest, list) and latest:
            latest = latest[0]

        call_vol = _sf(latest.get("call_volume"))
        put_vol = _sf(latest.get("put_volume"))
        call_prem = _sf(latest.get("call_premium"))
        put_prem = _sf(latest.get("put_premium"))
        avg_30d = _sf(latest.get("avg_30_day_call_volume", latest.get("avg_30_day_total_volume")))

        if _v(call_vol) and _v(put_vol) and call_vol > 0:
            out["uw_pc_ratio"] = put_vol / call_vol

        if _v(call_prem) and _v(put_prem):
            total_prem = abs(call_prem) + abs(put_prem)
            if total_prem > 0:
                out["uw_pc_premium_ratio"] = put_prem / total_prem
                out["uw_premium_concentration"] = max(abs(call_prem), abs(put_prem)) / total_prem

        if _v(call_vol) and _v(put_vol) and _v(avg_30d) and avg_30d > 0:
            out["uw_options_vol_vs_avg"] = (call_vol + put_vol) / avg_30d

        return out


class UWGammaWallFetcher:
    """Spot GEX by strike — gamma walls as support/resistance.

    Endpoint: GET /stock/{ticker}/spot-exposures/strike
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/spot-exposures/strike")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict], spot_price: float = 0.0) -> dict[str, float]:
        """4 features from strike-level GEX."""
        out = {
            "uw_gamma_wall_distance": NAN,
            "uw_negative_gamma_pct": NAN,
            "uw_put_gamma_concentration": NAN,
            "uw_strike_gex_skew": NAN,
        }
        if not records:
            return out

        # Iterate once — keep only rows where BOTH call and put gamma are valid
        # to prevent zip truncation from mismatched list lengths
        all_gammas = []
        total_call_g = 0.0
        total_put_g = 0.0
        for r in records:
            strike = _sf(r.get("strike", r.get("price")))
            cg = _sf(r.get("call_gamma", r.get("gex_per_1pct_call")))
            pg = _sf(r.get("put_gamma", r.get("gex_per_1pct_put")))
            if _v(cg) and _v(pg):
                all_gammas.append((strike, cg + pg))
                total_call_g += abs(cg)
                total_put_g += abs(pg)

        if not all_gammas:
            return out
        if all_gammas:
            max_strike, max_gex = max(all_gammas, key=lambda x: abs(x[1]))
            if spot_price > 0:
                out["uw_gamma_wall_distance"] = (max_strike - spot_price) / spot_price

        # Negative gamma percentage
        neg_count = sum(1 for _, g in all_gammas if g < 0)
        if all_gammas:
            out["uw_negative_gamma_pct"] = neg_count / len(all_gammas)

        # Put gamma concentration (totals computed in single pass above)
        total_g = total_put_g + total_call_g
        if total_g > 0:
            out["uw_put_gamma_concentration"] = total_put_g / total_g
            out["uw_strike_gex_skew"] = (total_call_g - total_put_g) / total_g

        return out


_SMART_MONEY_TAGS: set[str] = {"value_investor", "activist", "hedge_fund"}


class UWInstitutionalOwnershipFetcher:
    """Institutional ownership with tags (value_investor, activist).

    Endpoint: GET /institution/{ticker}/ownership
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str, *, limit: int = 50) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(
            f"/institution/{ticker.upper()}/ownership",
            params={"limit": str(limit)},
        )
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """9 features from institutional ownership.

        Original 5 (preserved):
            uw_inst_ownership_pct: count of institutional holders
            uw_inst_net_buying: net change in units / total units
            uw_activist_flag: 1.0 if any activist tag, else 0.0
            uw_value_investor_pct: share of holders tagged as value_investor
            uw_inst_units_trend: (deprecated stub, NaN)

        Added 2026-05-09 (ADR-004 fan-out):
            uw_inst_top10_concentration: top-10 share of total institutional value
            uw_inst_smart_money_share: value-share held by value/activist/HF tagged holders
            uw_inst_total_inst_value: total $ value of institutional positions
            uw_inst_pct_of_float: inst_value / shares_outstanding (proxy)
        """
        out = {
            "uw_inst_ownership_pct": NAN,
            "uw_inst_net_buying": NAN,
            "uw_activist_flag": 0.0,
            "uw_value_investor_pct": NAN,
            "uw_inst_units_trend": NAN,
            "uw_inst_top10_concentration": NAN,
            "uw_inst_smart_money_share": NAN,
            "uw_inst_total_inst_value": NAN,
            "uw_inst_pct_of_float": NAN,
        }
        if not records:
            return out

        total_units: float = 0.0
        net_change: float = 0.0
        activist_count = 0
        value_count = 0

        # For new features
        values: list[float] = []
        smart_value: float = 0.0
        pct_of_float_set: bool = False

        for r in records:
            units = _sf(r.get("units", 0))
            change = _sf(r.get("units_change", 0))
            tags = r.get("tags", [])
            if isinstance(tags, str):
                tags = [tags]

            if _v(units):
                total_units += units
            if _v(change):
                net_change += change
            if tags:
                for tag in tags:
                    if "activist" in str(tag).lower():
                        activist_count += 1
                    if "value" in str(tag).lower():
                        value_count += 1

            # New feature aggregations
            value = _sf(r.get("value"))
            if _v(value):
                values.append(value)
                tag_strs = [str(t).lower() for t in tags]
                if any(smt in tag_strs for smt in _SMART_MONEY_TAGS):
                    smart_value += value

            # First holder with both inst_value + shares_outstanding wins
            if not pct_of_float_set:
                so = _sf(r.get("shares_outstanding"))
                iv = _sf(r.get("inst_value"))
                if _v(so) and so > 0 and _v(iv):
                    out["uw_inst_pct_of_float"] = iv / so
                    pct_of_float_set = True

        if total_units > 0:
            out["uw_inst_net_buying"] = net_change / total_units
        out["uw_activist_flag"] = 1.0 if activist_count > 0 else 0.0
        if records:
            out["uw_value_investor_pct"] = value_count / len(records)
        out["uw_inst_ownership_pct"] = float(len(records))  # count of institutions

        # New feature compute
        if values:
            total_val = sum(values)
            out["uw_inst_total_inst_value"] = total_val
            if total_val > 0:
                top10 = sorted(values, reverse=True)[:10]
                out["uw_inst_top10_concentration"] = sum(top10) / total_val
                out["uw_inst_smart_money_share"] = smart_value / total_val

        return out


class UWAnalystFetcher:
    """Analyst ratings — upgrade/downgrade for true revision breadth.

    Endpoint: GET /screener/analysts
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str = "") -> list[dict]:
        client = self._ensure_client()
        params = {"limit": "500"}
        if ticker:
            params["ticker_symbol"] = ticker.upper()
        data = await client.get("/screener/analysts", params=params)
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict], ticker: str = "") -> dict[str, float]:
        """4 features from analyst ratings."""
        out = {
            "uw_analyst_consensus": NAN,
            "uw_upgrade_count_30d": NAN,
            "uw_mean_target_vs_price": NAN,
            "uw_analyst_action_momentum": NAN,
        }
        if not records:
            return out

        # Filter to ticker if provided
        if ticker:
            records = [r for r in records if r.get("ticker", "").upper() == ticker.upper()]

        if not records:
            return out

        # Consensus: map buy=1, hold=0, sell=-1
        rec_map = {"buy": 1.0, "strong_buy": 1.0, "hold": 0.0, "sell": -1.0, "strong_sell": -1.0}
        scores = [rec_map.get(r.get("recommendation", ""), 0.0) for r in records]
        if scores:
            out["uw_analyst_consensus"] = sum(scores) / len(scores)

        # Upgrade count
        action_map = {
            "upgraded": 1,
            "downgraded": -1,
            "initiated": 0,
            "maintained": 0,
            "reiterated": 0,
        }
        actions = [action_map.get(r.get("action", ""), 0) for r in records]
        out["uw_upgrade_count_30d"] = float(sum(1 for a in actions if a > 0))

        # Action momentum: upgrades - downgrades
        upgrades = sum(1 for a in actions if a > 0)
        downgrades = sum(1 for a in actions if a < 0)
        total = upgrades + downgrades
        if total > 0:
            out["uw_analyst_action_momentum"] = (upgrades - downgrades) / total

        return out


class UWSeasonalityFetcher:
    """Stock-specific monthly seasonality patterns.

    Endpoint: GET /seasonality/{ticker}/monthly
    """

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(f"/seasonality/{ticker.upper()}/monthly")
        return data.get("data", []) if data else []

    @staticmethod
    def compute_signals(records: list[dict], current_month: int = 0) -> dict[str, float]:
        """2 features from monthly seasonality."""
        from datetime import datetime

        out = {"uw_seasonal_return": NAN, "uw_seasonal_win_rate": NAN}
        if not records:
            return out

        if current_month == 0:
            current_month = datetime.now().month

        # Find current month's seasonality
        for r in records:
            month = r.get("month")
            if month is not None and int(month) == current_month:
                avg_return = _sf(r.get("avg_return", r.get("mean_return")))
                win_rate = _sf(r.get("win_rate", r.get("positive_pct")))
                if _v(avg_return):
                    out["uw_seasonal_return"] = avg_return
                if _v(win_rate):
                    out["uw_seasonal_win_rate"] = win_rate
                break

        return out


def _sf(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _v(val: float) -> bool:
    return not math.isnan(val)
