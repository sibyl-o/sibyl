"""FOMC rate-move probability fetcher.

Per-meeting rate probabilities are the single most informative prior for rate
decisions — the "smart money" consensus for each upcoming FOMC meeting.

Source (2026-06-04): Kalshi public KXFEDDECISION markets. The CME FedWatch
endpoint (https://www.cmegroup.com/services/fed-funds-target) is dead for
server-side use — it ReadTimeouts, and CME's current machine API
(markets.api.cmegroup.com/fedwatch) is OAuth-gated/paid. Kalshi's
KXFEDDECISION series is unauthenticated JSON, maps 1:1 onto the hold/cut/hike
buckets, and is the same venue Sibyl already trades. No auth required.

The fetcher extracts:
- Meeting-by-meeting rate probabilities (hold, 25bp cut, 50bp cut, etc.)
- Cumulative expected cuts by year-end
- Implied probability of any cut at next meeting

Cached with 1-hour TTL since the markets update intraday.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

from sibyl.domains.economics.targets import FED_CATEGORIES, FED_DELTA_TARGET

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


@dataclass(frozen=True)
class MeetingProbabilities:
    """Rate probabilities for a single FOMC meeting."""

    meeting_date: str
    hold_prob: float  # P(no change)
    cut_25_prob: float  # P(25bp cut)
    cut_50_prob: float  # P(50bp cut)
    hike_25_prob: float  # P(25bp hike)
    any_cut_prob: float  # P(any cut) = 1 - hold - hike
    current_rate: float  # Current target rate midpoint
    hike_gt25_prob: float = 0.0
    event_ticker: str = ""
    category_probabilities: dict[str, float] | None = None


@dataclass
class FedWatchData:
    """Full FedWatch data for all upcoming meetings."""

    meetings: list[MeetingProbabilities] = field(default_factory=list)
    year_end_expected_cuts: float = 0.0
    as_of: str = ""

    @property
    def next_meeting(self) -> MeetingProbabilities | None:
        return self.meetings[0] if self.meetings else None

    def features(self) -> dict[str, float]:
        """Extract features for the economics feature extractor."""
        f: dict[str, float] = {
            "fedwatch_hold_prob": float("nan"),
            "fedwatch_cut_prob": float("nan"),
            "fedwatch_year_end_cuts": float("nan"),
            "fedwatch_vs_model_divergence": float("nan"),
        }
        nm = self.next_meeting
        if nm is not None:
            f["fedwatch_hold_prob"] = nm.hold_prob
            f["fedwatch_cut_prob"] = nm.any_cut_prob
        f["fedwatch_year_end_cuts"] = self.year_end_expected_cuts
        return f

    def for_event(self, event_ticker: str) -> dict | None:
        """Return a complete exact/tail prior for this one named meeting only."""
        matches = [m for m in self.meetings if m.event_ticker == event_ticker]
        if len(matches) != 1 or matches[0].category_probabilities is None:
            return None
        return {
            "event_ticker": event_ticker,
            "target_contract": FED_DELTA_TARGET,
            "probabilities": dict(matches[0].category_probabilities),
        }


# DEAD (2026-06-04): ReadTimeouts server-side; CME's current API is OAuth-paid.
_FEDWATCH_URL = "https://www.cmegroup.com/services/fed-funds-target"
# Kalshi public FOMC-decision markets — unauthenticated JSON; buckets H0/C25/
# C26/H25/H26 map onto hold/cut_25/cut_50/hike. NOTE: v2 prices are
# DOLLAR-denominated STRINGS (yes_bid_dollars="0.46" == 46% prob) — do NOT /100.
_KALSHI_FEDDECISION_URL = (
    "https://api.elections.kalshi.com/trade-api/v2/markets"
    "?series_ticker=KXFEDDECISION&status=open&limit=200"
)


class FedWatchFetcher:
    """Fetches CME FedWatch meeting-by-meeting rate probabilities.

    The public JSON endpoint requires no authentication. Cached for 1 hour.

    Parameters
    ----------
    cache_ttl_seconds:
        Cache duration (default 1 hour).
    """

    def __init__(self, cache_ttl_seconds: int = 3600) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cache: tuple[float, FedWatchData] | None = None

    def get_fedwatch(self) -> FedWatchData | None:
        """Fetch the latest per-meeting rate probabilities (via Kalshi).

        Returns None if the fetch fails or httpx is unavailable.
        """
        cached = self._check_cache()
        if cached is not None:
            return cached

        if not _HAS_HTTPX:
            return None

        try:
            resp = httpx.get(
                _KALSHI_FEDDECISION_URL,
                timeout=10.0,
                follow_redirects=True,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            result = self._parse_kalshi_feddecision(data)
            if result is not None:
                self._cache = (time.monotonic(), result)
            return result
        except Exception:
            logger.warning("FedWatch (Kalshi KXFEDDECISION) fetch failed", exc_info=True)
            return None

    def get_features(self) -> dict[str, float]:
        """Convenience: fetch + extract features dict."""
        data = self.get_fedwatch()
        if data is None:
            return {
                "fedwatch_hold_prob": float("nan"),
                "fedwatch_cut_prob": float("nan"),
                "fedwatch_year_end_cuts": float("nan"),
                "fedwatch_vs_model_divergence": float("nan"),
            }
        return data.features()

    @staticmethod
    def _parse_fedwatch(data: Any) -> FedWatchData | None:
        """Parse CME FedWatch JSON response.

        The response format varies — we handle multiple structures:
        - Direct list of meeting objects
        - Nested under "meetings" or "data" key
        """
        try:
            meetings_raw: list[dict] = []
            if isinstance(data, list):
                meetings_raw = data
            elif isinstance(data, dict):
                meetings_raw = data.get("meetings", data.get("data", []))  # type: ignore[assignment]
                if not isinstance(meetings_raw, list):
                    meetings_raw = []

            meetings: list[MeetingProbabilities] = []
            current_rate = 5.25  # Default, updated from data if available

            for m in meetings_raw:
                # Extract probabilities — different possible keys
                probs = m.get("probabilities", m.get("outcomes", {}))
                if isinstance(probs, list):
                    # List of {target, probability} objects
                    prob_dict: dict[str, float] = {}
                    for p in probs:
                        target = str(p.get("target", p.get("rate", "")))
                        prob_dict[target] = float(p.get("probability", p.get("prob", 0.0)))
                    probs = prob_dict

                hold = float(probs.get("hold", probs.get("unchanged", 0.0)))
                cut25 = float(probs.get("cut_25", probs.get("-25", 0.0)))
                cut50 = float(probs.get("cut_50", probs.get("-50", 0.0)))
                hike25 = float(probs.get("hike_25", probs.get("+25", 0.0)))

                # Normalize if given as percentages (0-100 → 0-1)
                if hold > 1.0 or cut25 > 1.0:
                    hold /= 100.0
                    cut25 /= 100.0
                    cut50 /= 100.0
                    hike25 /= 100.0

                cut75 = float(probs.get("cut_75", probs.get("-75", 0.0)))
                any_cut = max(0.0, min(1.0, cut25 + cut50 + cut75))

                if m.get("currentRate") or m.get("current_rate"):
                    current_rate = float(m.get("currentRate", m.get("current_rate", current_rate)))

                meetings.append(
                    MeetingProbabilities(
                        meeting_date=str(m.get("date", m.get("meetingDate", ""))),
                        hold_prob=hold,
                        cut_25_prob=cut25,
                        cut_50_prob=cut50,
                        hike_25_prob=hike25,
                        any_cut_prob=any_cut,
                        current_rate=current_rate,
                    )
                )

            if not meetings:
                return None

            # Compute expected year-end cuts (sum of expected cuts per meeting)
            year_end_cuts = sum(m.cut_25_prob * 1.0 + m.cut_50_prob * 2.0 for m in meetings)

            return FedWatchData(
                meetings=meetings,
                year_end_expected_cuts=year_end_cuts,
            )

        except (KeyError, TypeError, ValueError):
            logger.warning("Failed to parse FedWatch response", exc_info=True)
            return None

    @staticmethod
    def _parse_kalshi_feddecision(data: Any) -> FedWatchData | None:
        """Parse Kalshi KXFEDDECISION ``/markets`` JSON into per-meeting probs.

        One market per (meeting × bucket); ``event_ticker`` groups a meeting,
        ticker suffix is the bucket (H0=hold, C25=cut25, C26=cut>25→cut_50 slot,
        H25=hike25, H26=hike>25). Prices are dollar strings already in [0,1] —
        use the bid/ask mid (fallback last_price). Meetings sorted by close_time
        ascending so meetings[0] is the soonest. Fail-soft → None.
        """
        try:
            markets = data.get("markets", []) if isinstance(data, dict) else []
            if not markets:
                return None

            def _prob(m: dict) -> float | None:
                try:
                    bid, ask = m.get("yes_bid_dollars"), m.get("yes_ask_dollars")
                    if bid is not None and ask is not None and bid != "" and ask != "":
                        bid, ask = float(bid), float(ask)
                        if not (math.isfinite(bid) and math.isfinite(ask) and 0 <= bid <= ask <= 1):
                            return None
                        if ask > 0:
                            return (bid + ask) / 2
                    value = float(m["last_price_dollars"])
                    return value if math.isfinite(value) and 0 <= value <= 1 else None
                except (KeyError, TypeError, ValueError):
                    return None

            by_meeting: dict[str, dict[str, Any]] = {}
            for m in markets:
                et = m.get("event_ticker")
                tk = m.get("ticker", "")
                if not et or "-" not in tk:
                    continue
                suffix = tk.rsplit("-", 1)[-1]  # H0 / C25 / C26 / H25 / H26
                d = by_meeting.setdefault(et, {"_close": m.get("close_time", "")})
                if not et.startswith("KXFEDDECISION-") or tk != f"{et}-{suffix}":
                    d["_invalid"] = True
                    continue
                if suffix not in FED_CATEGORIES or suffix in d:
                    d["_invalid"] = True
                    continue
                d[suffix] = _prob(m)
                if not d.get("_close"):
                    d["_close"] = m.get("close_time", "")

            if not by_meeting:
                return None

            meetings: list[MeetingProbabilities] = []
            for et, d in sorted(by_meeting.items(), key=lambda kv: kv[1].get("_close", "")):
                hold = float(d.get("H0") or 0.0)
                cut25 = float(d.get("C25") or 0.0)
                cut50 = float(d.get("C26") or 0.0)  # Legacy count proxy treats tail as 50bp.
                hike25 = float(d.get("H25") or 0.0)
                hike_gt25 = float(d.get("H26") or 0.0)
                any_cut = max(0.0, min(1.0, cut25 + cut50))
                categories = None
                if not d.get("_invalid") and all(d.get(s) is not None for s in FED_CATEGORIES):
                    total = sum(d[s] for s in FED_CATEGORIES)
                    if total > 0:
                        categories = {s: d[s] / total for s in FED_CATEGORIES}
                meetings.append(
                    MeetingProbabilities(
                        meeting_date=et.replace("KXFEDDECISION-", ""),
                        hold_prob=hold,
                        cut_25_prob=cut25,
                        cut_50_prob=cut50,
                        hike_25_prob=hike25,
                        any_cut_prob=any_cut,
                        current_rate=0.0,  # not exposed by Kalshi; backfill from FRED if needed
                        hike_gt25_prob=hike_gt25,
                        event_ticker=et,
                        category_probabilities=categories,
                    )
                )
            if not meetings:
                return None

            year_end = sum(m.cut_25_prob * 1.0 + m.cut_50_prob * 2.0 for m in meetings)
            return FedWatchData(
                meetings=meetings,
                year_end_expected_cuts=year_end,
                as_of="kalshi_feddecision",
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("Failed to parse Kalshi KXFEDDECISION response", exc_info=True)
            return None

    @staticmethod
    def from_manual(
        hold_prob: float,
        cut_prob: float,
        year_end_cuts: float,
        current_rate: float = 5.25,
    ) -> FedWatchData:
        """Create FedWatchData from manually specified probabilities.

        Useful for testing or when the CME endpoint is unavailable and
        values can be read manually from the website.
        """
        meeting = MeetingProbabilities(
            meeting_date="manual",
            hold_prob=hold_prob,
            cut_25_prob=cut_prob * 0.7,  # Rough split
            cut_50_prob=cut_prob * 0.3,
            hike_25_prob=max(0.0, 1.0 - hold_prob - cut_prob),
            any_cut_prob=cut_prob,
            current_rate=current_rate,
        )
        return FedWatchData(
            meetings=[meeting],
            year_end_expected_cuts=year_end_cuts,
        )

    def _check_cache(self) -> FedWatchData | None:
        if self._cache is None:
            return None
        ts, data = self._cache
        if time.monotonic() - ts > self._cache_ttl:
            self._cache = None
            return None
        return data

    def clear_cache(self) -> None:
        self._cache = None

    @staticmethod
    def from_kalshi_prices(prices: dict[str, int]) -> FedWatchData | None:
        """Derive FedWatch-equivalent data from Kalshi KXRATECUTCOUNT prices.

        Kalshi rate-cut-count contracts price the market-implied probability
        of N or more rate cuts by year-end — a direct substitute for CME
        FedWatch which has been unreliable since ~2025.

        Parameters
        ----------
        prices:
            Mapping of contract_id → last_price (cents, 1-99).
            Expected IDs like KXRATECUTCOUNT-26DEC31-T1, -T2, -T3, etc.

        Returns
        -------
        FedWatchData with hold/cut probabilities derived from Kalshi prices,
        or None if no usable prices found.
        """
        if not prices:
            return None

        # Extract threshold → price mapping from contract IDs
        threshold_prices: dict[int, float] = {}
        for cid, price_cents in prices.items():
            upper = cid.upper()
            # Match -T{n} suffix for threshold
            if "-T" not in upper:
                continue
            try:
                t_str = upper.split("-T")[-1]
                t = int(float(t_str))
                # Price in cents → probability
                threshold_prices[t] = max(0.01, min(0.99, price_cents / 100.0))
            except (ValueError, IndexError):
                continue

        if not threshold_prices:
            return None

        # P(≥1 cut) from the T1 contract (or lowest threshold)
        sorted_thresholds = sorted(threshold_prices.keys())
        any_cut_prob = threshold_prices.get(1, 0.5)
        hold_prob = 1.0 - any_cut_prob

        # Expected cuts: E[cuts] = Σ P(≥k) for k=1,2,3,...
        # Since P(≥k) is the price of the T{k} contract
        expected_cuts = sum(threshold_prices.get(k, 0.0) for k in sorted_thresholds)

        meeting = MeetingProbabilities(
            meeting_date="kalshi_implied",
            hold_prob=hold_prob,
            cut_25_prob=any_cut_prob * 0.6,  # Rough split (most cuts are 25bp)
            cut_50_prob=any_cut_prob * 0.3,
            hike_25_prob=max(0.0, 1.0 - hold_prob - any_cut_prob),
            any_cut_prob=any_cut_prob,
            current_rate=0.0,  # Not available from Kalshi
        )

        return FedWatchData(
            meetings=[meeting],
            year_end_expected_cuts=expected_cuts,
            as_of="kalshi",
        )
