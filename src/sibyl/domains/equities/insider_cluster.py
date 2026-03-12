"""Insider cluster detection for the equities domain.

Detects coordinated insider buying events (clusters) where multiple distinct
insiders purchase shares within a rolling time window.  Cluster events are
scored following the methodology of Allredge & Blank (2019) "Do Insiders
Cluster Trades with Colleagues?" (Journal of Financial Research).

A cluster score rewards:
    - More unique buyers (n_insiders)
    - Larger total purchase value (log-scaled to dampen outliers)
    - C-suite officer participation (+50%)
    - Director participation (+30%)

Usage:
    detector = InsiderClusterDetector(window_days=30, min_insiders=3)
    clusters = detector.detect_clusters(txns)          # single ticker
    scores   = detector.rank_tickers(ticker_txns)      # multi-ticker ranking
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Role classification
# ---------------------------------------------------------------------------

# Short acronyms (CEO, CFO, …) require word-boundary matching to prevent
# substring false positives (e.g. "cto" inside "director").  Longer phrases
# are matched with plain substring containment since they are unambiguous.
_OFFICER_ACRONYMS_RE = re.compile(
    r"\b(ceo|cfo|coo|cto|cso|cmo|cro|evp|svp)\b",
    re.IGNORECASE,
)
_OFFICER_PHRASES = frozenset(
    {
        "chief",
        "president",
        "executive vice president",
        "senior vice president",
    }
)
_DIRECTOR_KEYWORDS = frozenset({"director", "board"})


def _classify_role(title: str) -> tuple[bool, bool]:
    """Return (is_officer, is_director) for an insider title string.

    Uses word-boundary regex for short acronyms (CEO/CFO/…) to prevent
    substring false positives (e.g. "cto" inside "director").

    Args:
        title: Raw title string from Form 4 filing (case-insensitive).

    Returns:
        Tuple of (is_officer, is_director).
    """
    lower = title.lower()
    is_officer = bool(_OFFICER_ACRONYMS_RE.search(lower)) or any(
        phrase in lower for phrase in _OFFICER_PHRASES
    )
    is_director = any(kw in lower for kw in _DIRECTOR_KEYWORDS)
    return is_officer, is_director


@dataclass(frozen=True)
class ClusterEvent:
    """A detected insider cluster buying event for a single ticker.

    Attributes:
        ticker: Stock ticker symbol.
        start_date: ISO date string of the earliest purchase in the cluster.
        end_date: ISO date string of the latest purchase in the cluster.
        n_insiders: Number of unique insider buyers within the window.
        total_value: Aggregate dollar value of all purchases in the cluster.
        insider_names: Tuple of unique insider names who purchased.
        cluster_score: Composite score (Allredge & Blank 2019 inspired).
        has_officer: True if at least one C-suite officer purchased.
        has_director: True if at least one director purchased.
    """

    ticker: str
    start_date: str
    end_date: str
    n_insiders: int
    total_value: float
    insider_names: tuple[str, ...]
    cluster_score: float
    has_officer: bool
    has_director: bool


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------


class InsiderClusterDetector:
    """Detect coordinated insider buying clusters within a rolling window.

    Implements sliding-window cluster detection: a cluster exists when
    *min_insiders* or more **unique** insiders submit buy transactions within
    *window_days* calendar days of each other.

    References:
        Allredge, D., & Blank, B. (2019). Do insiders cluster trades with
        colleagues? Journal of Financial Research, 42(4), 785–815.

    Args:
        window_days: Calendar-day width of the detection window.
        min_insiders: Minimum number of unique insiders required to declare
            a cluster.
    """

    def __init__(self, window_days: int = 30, min_insiders: int = 3) -> None:
        if window_days < 1:
            raise ValueError(f"window_days must be >= 1, got {window_days}")
        if min_insiders < 2:
            raise ValueError(f"min_insiders must be >= 2, got {min_insiders}")
        self.window_days = window_days
        self.min_insiders = min_insiders

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def detect_clusters(
        self,
        txns: list[dict],
        ticker: str = "",
    ) -> list[ClusterEvent]:
        """Detect cluster buying events from a list of insider transactions.

        Only purchase transactions (transaction_type == "buy") are considered.
        Multiple purchases by the same insider on the same day are collapsed
        into a single buy event for cluster membership purposes (they still
        contribute their full dollar value).

        For each purchase event *i* (sorted ascending by date), a forward
        window [date_i, date_i + window_days] is examined.  All unique insiders
        who purchased within that window are collected.  If the unique-insider
        count meets *min_insiders*, a ClusterEvent is emitted.

        Overlapping windows that produce subsets of a larger cluster are
        de-duplicated: only the window that maximises n_insiders (and then
        total_value) is retained per date-range.

        Args:
            txns: List of transaction dicts from InsiderFetcher.fetch_insider_txns.
                Each dict must contain keys: date (ISO YYYY-MM-DD),
                insider_name, title, transaction_type, shares, price, value.
            ticker: Ticker symbol to attach to returned ClusterEvents.  If
                empty, ClusterEvent.ticker will be an empty string.

        Returns:
            List of ClusterEvent objects, one per detected non-overlapping
            cluster, sorted by start_date ascending then cluster_score
            descending.
        """
        buys = self._filter_and_parse_buys(txns)
        if len(buys) < self.min_insiders:
            logger.debug(
                "Insufficient buy transactions for cluster detection "
                "(ticker=%s, n_buys=%d, min_insiders=%d)",
                ticker,
                len(buys),
                self.min_insiders,
            )
            return []

        # Sort ascending by date then by insider name for determinism.
        buys.sort(key=lambda r: (r["dt"], r["name"]))

        # Sliding window: anchor at each buy event.
        candidates: list[ClusterEvent] = []
        n = len(buys)
        for i in range(n):
            anchor_dt = buys[i]["dt"]
            window_end = anchor_dt + timedelta(days=self.window_days)

            # Collect all buy records within the window.
            window_records: list[dict] = []
            for j in range(i, n):
                if buys[j]["dt"] > window_end:
                    break
                window_records.append(buys[j])

            # Aggregate by unique insider name.
            seen: dict[str, dict] = {}
            for rec in window_records:
                name = rec["name"]
                if name not in seen:
                    seen[name] = {
                        "value": 0.0,
                        "title": rec["title"],
                    }
                seen[name]["value"] += rec["value"]

            if len(seen) < self.min_insiders:
                continue

            # Compute role flags across all insiders in this cluster.
            has_officer = False
            has_director = False
            for name, meta in seen.items():
                is_off, is_dir = _classify_role(meta["title"])
                has_officer = has_officer or is_off
                has_director = has_director or is_dir

            insider_names = tuple(sorted(seen.keys()))
            total_value = sum(m["value"] for m in seen.values())
            n_insiders = len(seen)
            score = self._compute_cluster_score(
                n_insiders,
                total_value,
                has_officer,
                has_director,
            )

            event = ClusterEvent(
                ticker=ticker,
                start_date=anchor_dt.strftime("%Y-%m-%d"),
                end_date=window_end.strftime("%Y-%m-%d"),
                n_insiders=n_insiders,
                total_value=total_value,
                insider_names=insider_names,
                cluster_score=score,
                has_officer=has_officer,
                has_director=has_director,
            )
            candidates.append(event)

        clusters = self._deduplicate(candidates)
        logger.info(
            "Detected %d cluster(s) for ticker=%s (window=%dd, min=%d insiders)",
            len(clusters),
            ticker,
            self.window_days,
            self.min_insiders,
        )
        return clusters

    @staticmethod
    def score_ticker(clusters: list[ClusterEvent]) -> float:
        """Return the maximum cluster score for a ticker.

        Args:
            clusters: List of ClusterEvents (all assumed same ticker).

        Returns:
            Maximum cluster_score across all events, or 0.0 if no clusters.
        """
        if not clusters:
            return 0.0
        return max(c.cluster_score for c in clusters)

    def rank_tickers(
        self,
        ticker_txns: dict[str, list[dict]],
    ) -> list[tuple[str, float]]:
        """Rank tickers by their maximum insider cluster score.

        Only tickers with at least one detected cluster (score > 0) are
        included in the output.

        Args:
            ticker_txns: Mapping of ticker symbol to list of transaction dicts
                from InsiderFetcher.fetch_insider_txns.

        Returns:
            List of (ticker, max_cluster_score) tuples sorted by score
            descending.  Empty if no tickers have clusters.
        """
        results: list[tuple[str, float]] = []
        for ticker, txns in ticker_txns.items():
            clusters = self.detect_clusters(txns, ticker=ticker)
            score = self.score_ticker(clusters)
            if score > 0.0:
                results.append((ticker, score))

        results.sort(key=lambda x: x[1], reverse=True)
        logger.info(
            "Ranked %d/%d tickers with insider clusters",
            len(results),
            len(ticker_txns),
        )
        return results

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_cluster_score(
        n_insiders: int,
        total_value: float,
        has_officer: bool,
        has_director: bool,
    ) -> float:
        """Compute a composite cluster score.

        Formula (Allredge & Blank 2019 inspired):

            role_weight = 1.0 + 0.5 * has_officer + 0.3 * has_director
            score = n_insiders * log1p(total_value) * role_weight

        This penalises noise (few buyers, trivial dollar amounts) and rewards
        coordinated buying by senior insiders.  log1p ensures non-negative
        output for zero-value edge cases.

        Args:
            n_insiders: Number of unique insiders who purchased.
            total_value: Aggregate dollar value of all purchases.
            has_officer: At least one C-suite officer participated.
            has_director: At least one director participated.

        Returns:
            Non-negative float cluster score.
        """
        role_weight = 1.0 + 0.5 * int(has_officer) + 0.3 * int(has_director)
        return n_insiders * math.log1p(max(total_value, 0.0)) * role_weight

    @staticmethod
    def _filter_and_parse_buys(txns: list[dict]) -> list[dict]:
        """Filter to purchases only and parse date strings to datetime.

        Args:
            txns: Raw transaction dicts from InsiderFetcher.

        Returns:
            List of dicts with keys: dt (datetime), name (str), title (str),
            value (float).  Records with unparseable dates are skipped.
        """
        result: list[dict] = []
        for t in txns:
            if t.get("transaction_type") != "buy":
                continue
            date_str = t.get("date", "")
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                logger.debug("Skipping transaction with bad date: %r", date_str)
                continue
            result.append(
                {
                    "dt": dt,
                    "name": t.get("insider_name", "Unknown"),
                    "title": t.get("title", ""),
                    "value": float(t.get("value", 0.0)),
                }
            )
        return result

    @staticmethod
    def _deduplicate(candidates: list[ClusterEvent]) -> list[ClusterEvent]:
        """Remove dominated cluster events to avoid double-counting.

        Two ClusterEvent objects are considered overlapping if their
        insider_names sets share any member.  When overlapping candidates
        exist, the one with the higher cluster_score is retained; ties are
        broken by total_value descending.

        Args:
            candidates: All candidate ClusterEvents, possibly overlapping.

        Returns:
            Deduplicated list sorted by start_date ascending.
        """
        if not candidates:
            return []

        # Sort by score descending so we keep the best candidate first.
        ordered = sorted(
            candidates,
            key=lambda c: (c.cluster_score, c.total_value),
            reverse=True,
        )

        kept: list[ClusterEvent] = []
        used_insiders: set[str] = set()

        for event in ordered:
            event_set = set(event.insider_names)
            if event_set & used_insiders:
                # This window shares insiders with a higher-scoring window.
                continue
            kept.append(event)
            used_insiders |= event_set

        kept.sort(key=lambda c: c.start_date)
        return kept
