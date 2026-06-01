"""Alpha-discovery funnel rollup.

Counts per stage of the candidate-to-production pipeline, plus
stage-to-stage drop-off ratios. Companion module to
``stagnation_scorecard.py`` — the scorecard tells you *which domain*
is stagnating; the funnel tells you *which stage of the pipeline* is
the bottleneck.

Stages:

1. **scout_findings** — URLs/papers picked up by ResearchScout this
   window (counted from ``research/scout-pending.md`` if present, else 0).
2. **hypothesis_tickets** — ``kind='HYPOTHESIS'`` rows in
   ``research_queue`` created in the window.
3. **tournament_runs** — ``kind='TOURNAMENT_RUN'`` rows in the queue
   created in the window (production candidate evaluations).
4. **auto_promotions** — ``lessons.kind='auto_promotion'`` rows.
5. **auto_deprecations** — ``lessons.kind='auto_deprecation'`` rows.

Drop-off at each stage is the conversion ratio: e.g.
``hypothesis_tickets / scout_findings`` is "how often does a scout pick
become a hypothesis ticket?" The asymptote diagnosis predicted the
biggest drop-off would be at the candidate→production step; the funnel
makes that hypothesis testable instead of folkloric.

This is observability infrastructure for Wedge 2 of the 2026-04-30
alpha-discovery push. The Wedge 3 work (auto-promotion + scout-digest
enrichment) will be evaluated against this funnel — if those changes
move the conversion ratios, the diagnosis was right; if not, revisit.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.learning.lessons import LessonsStore
    from sibyl.research.queue import ResearchQueue

logger = logging.getLogger(__name__)


_DEFAULT_SCOUT_FILE = Path("research/scout-pending.md")


@dataclass(frozen=True)
class FunnelStage:
    """Counts at a single stage of the alpha funnel."""

    name: str
    count: int
    label: str  # human-readable display name


@dataclass(frozen=True)
class FunnelReport:
    """Window-aggregated alpha funnel."""

    window_days: int
    stages: list[FunnelStage] = field(default_factory=list)
    drop_offs: dict[str, float | None] = field(default_factory=dict)
    # D6: per-domain counts for each stage that carries domain info.
    # Shape: {stage_name: {domain: count}}. Lets operators see which domain a
    # funnel stall is in instead of only an aggregate. Absent for scout_findings
    # (domain-agnostic text file); untagged items bucket under "".
    breakdown: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def total_promotions(self) -> int:
        for s in self.stages:
            if s.name == "auto_promotions":
                return s.count
        return 0

    @property
    def overall_conversion(self) -> float | None:
        """End-to-end ratio: promotions / scout_findings."""
        scout = next((s.count for s in self.stages if s.name == "scout_findings"), 0)
        if scout <= 0:
            return None
        return self.total_promotions / scout


class AlphaFunnel:
    """Compute end-to-end alpha-discovery funnel rollup.

    Args:
        queue: ResearchQueue handle. Lazy-constructed if omitted.
        lessons: LessonsStore handle. Lazy-constructed if omitted.
        scout_file: Path to ``scout-pending.md``. ``None`` disables.
        window_days: Lookback window. Default 7.
        now: Reference timestamp (injectable for testing).
    """

    def __init__(
        self,
        queue: ResearchQueue | None = None,
        lessons: LessonsStore | None = None,
        *,
        scout_file: Path | None = _DEFAULT_SCOUT_FILE,
        window_days: int = 7,
        now: datetime | None = None,
    ) -> None:
        self._queue = queue
        self._lessons = lessons
        self._scout_file = scout_file
        self._window_days = window_days
        self._now = now or datetime.now(UTC)

    def _get_queue(self) -> ResearchQueue:
        if self._queue is None:
            from sibyl.research.queue import ResearchQueue

            self._queue = ResearchQueue()
        return self._queue

    def _get_lessons(self) -> LessonsStore:
        if self._lessons is None:
            from sibyl.learning.lessons import LessonsStore

            self._lessons = LessonsStore()
        return self._lessons

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def report(self) -> FunnelReport:
        """Compute the full funnel + drop-offs."""
        scout_n = self._count_scout_findings()
        hypothesis_n = self._count_queue_window(kind="HYPOTHESIS")
        tournament_n = self._count_queue_window(kind="TOURNAMENT_RUN")
        promotions_n = self._count_lessons_window(kind="auto_promotion")
        deprecations_n = self._count_lessons_window(kind="auto_deprecation")

        stages = [
            FunnelStage("scout_findings", scout_n, "Scout findings"),
            FunnelStage("hypothesis_tickets", hypothesis_n, "Hypothesis tickets"),
            FunnelStage("tournament_runs", tournament_n, "Tournament runs"),
            FunnelStage("auto_promotions", promotions_n, "Auto-promotions"),
            FunnelStage("auto_deprecations", deprecations_n, "Auto-deprecations"),
        ]

        drop_offs = self._compute_drop_offs(stages)

        # D6: per-domain breakdown for the stages that carry domain info.
        # scout_findings is domain-agnostic (text file) → no entry.
        breakdown = {
            "hypothesis_tickets": self._breakdown_queue_window(kind="HYPOTHESIS"),
            "tournament_runs": self._breakdown_queue_window(kind="TOURNAMENT_RUN"),
            "auto_promotions": self._breakdown_lessons_window(kind="auto_promotion"),
            "auto_deprecations": self._breakdown_lessons_window(kind="auto_deprecation"),
        }

        return FunnelReport(
            window_days=self._window_days,
            stages=stages,
            drop_offs=drop_offs,
            breakdown=breakdown,
        )

    def to_dict(self, report: FunnelReport) -> dict[str, Any]:
        """JSON-friendly rollup for portal endpoints."""
        return {
            "window_days": report.window_days,
            "stages": [{"name": s.name, "count": s.count, "label": s.label} for s in report.stages],
            "drop_offs": dict(report.drop_offs),
            "overall_conversion": report.overall_conversion,
            "total_promotions": report.total_promotions,
            # D6: additive — existing consumers ignore unknown keys.
            "breakdown": report.breakdown,
        }

    # ------------------------------------------------------------------
    # Stage counters
    # ------------------------------------------------------------------

    def _count_scout_findings(self) -> int:
        if self._scout_file is None:
            return 0
        path = self._scout_file
        try:
            if not path.exists():
                return 0
            text = path.read_text()
        except OSError:
            logger.warning("alpha_funnel: scout file unreadable", exc_info=True)
            return 0
        return _count_scout_entries(text)

    def _count_queue_window(self, *, kind: str) -> int:
        try:
            queue = self._get_queue()
            tickets = queue.list_tickets(kind=kind, limit=10_000)
        except Exception:
            logger.warning(
                "alpha_funnel: queue.list_tickets(kind=%s) failed",
                kind,
                exc_info=True,
            )
            return 0
        cutoff = self._now - timedelta(days=self._window_days)
        return sum(1 for t in tickets if _to_utc(t.created_at) >= cutoff)

    def _count_lessons_window(self, *, kind: str) -> int:
        try:
            lessons = self._get_lessons()
            return len(
                lessons.list_recent(
                    kinds=[kind],
                    days=self._window_days,
                    limit=10_000,
                )
            )
        except Exception:
            logger.warning(
                "alpha_funnel: lessons.list_recent(kind=%s) failed",
                kind,
                exc_info=True,
            )
            return 0

    def _breakdown_queue_window(self, *, kind: str) -> dict[str, int]:
        """Per-domain counts for a queue-backed stage within the window (D6).

        Mirrors :meth:`_count_queue_window` but buckets by
        ``ticket.payload["domain"]`` (untagged → ""). Same single
        ``list_tickets`` call — zero extra DB round-trips.
        """
        try:
            queue = self._get_queue()
            tickets = queue.list_tickets(kind=kind, limit=10_000)
        except Exception:
            logger.warning(
                "alpha_funnel: breakdown queue.list_tickets(kind=%s) failed",
                kind,
                exc_info=True,
            )
            return {}
        cutoff = self._now - timedelta(days=self._window_days)
        out: dict[str, int] = {}
        for t in tickets:
            if _to_utc(t.created_at) < cutoff:
                continue
            payload = getattr(t, "payload", None) or {}
            domain = str(payload.get("domain") or "")
            out[domain] = out.get(domain, 0) + 1
        return out

    def _breakdown_lessons_window(self, *, kind: str) -> dict[str, int]:
        """Per-domain counts for a lessons-backed stage within the window (D6).

        Buckets ``Lesson.domain`` (None → "") for the same rows
        :meth:`_count_lessons_window` counts.
        """
        try:
            lessons = self._get_lessons()
            rows = lessons.list_recent(kinds=[kind], days=self._window_days, limit=10_000)
        except Exception:
            logger.warning(
                "alpha_funnel: breakdown lessons.list_recent(kind=%s) failed",
                kind,
                exc_info=True,
            )
            return {}
        out: dict[str, int] = {}
        for row in rows:
            domain = str(getattr(row, "domain", None) or "")
            out[domain] = out.get(domain, 0) + 1
        return out

    @staticmethod
    def _compute_drop_offs(stages: list[FunnelStage]) -> dict[str, float | None]:
        """Conversion ratio for each adjacent stage pair, plus the
        promotion/tournament ratio (the headline asymptote metric).

        Ratios are clamped to [0, 1] so the dashboard can't display
        absurdities like 400% conversion when the same window has
        tournament_runs=1 but auto_promotions=4 (e.g. a single new run
        promoted four pre-existing candidates that had been queued up
        from prior runs). The semantically-honest interpretation in
        that case is "100%-saturated", not >100%.
        """
        by_name = {s.name: s.count for s in stages}
        out: dict[str, float | None] = {}

        def _ratio(num_key: str, den_key: str) -> float | None:
            den = by_name.get(den_key, 0)
            if den <= 0:
                return None
            num = by_name.get(num_key, 0)
            # Clamp to [0, 1] — a >100% ratio is a window-mismatch
            # artifact, not a real conversion lift. See docstring.
            return min(num / den, 1.0)

        out["scout_to_hypothesis"] = _ratio("hypothesis_tickets", "scout_findings")
        out["hypothesis_to_tournament"] = _ratio("tournament_runs", "hypothesis_tickets")
        out["tournament_to_promotion"] = _ratio("auto_promotions", "tournament_runs")
        out["promotion_to_deprecation"] = _ratio("auto_deprecations", "auto_promotions")
        return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_SCOUT_ENTRY_PATTERNS = (
    re.compile(r"^- \[", re.MULTILINE),  # markdown bullet with link
    re.compile(r"^\* \[", re.MULTILINE),  # alt bullet form
)


def _count_scout_entries(text: str) -> int:
    """Count entries in scout-pending.md.

    The scout's renderer writes one bullet per finding (``- [title](url)``).
    We count those bullets — robust enough for an observability rollup
    without coupling to the exact scout format.
    """
    if not text:
        return 0
    total = 0
    for pat in _SCOUT_ENTRY_PATTERNS:
        total += len(pat.findall(text))
    return total


def _to_utc(ts: datetime) -> datetime:
    """Coerce a timestamp to tz-aware UTC (PG returns naive sometimes)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)
