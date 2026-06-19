"""Festina weekly-run orchestrator.

Pure-functional pipeline: takes a list of SignalSources, a
ConvictionComposite, a ticker universe, and an as-of timestamp; fetches
readings from every source, scores the composite, derives verdicts, and
returns a structured result (including a rendered markdown briefing).

The orchestrator has no I/O of its own — no DB writes, no file writes —
so it is trivially testable and can be driven from the CLI, a backtest,
or a notebook with the same semantics.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime

from sibyl.trading.festina import (
    VERDICT_TIERS,
    ConvictionComposite,
    ConvictionScore,
    SignalValue,
    _require_tz_aware,
    verdict_from_score,
)
from sibyl.trading.festina.sources import SignalSource
from sibyl.trading.festina.sources._file_backed import DEFAULT_NORMALIZER_NAME

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FestinaRunResult:
    """Structured output of a single Festina weekly run."""

    as_of: datetime
    scores: dict[str, ConvictionScore]
    verdicts: dict[str, str]  # ticker -> HOLD/WATCH/TRIM/EXIT
    sources_fired: tuple[str, ...]  # source names that returned ≥1 reading
    n_tickers_scored: int  # len(scores) — may be < len(tickers)
    briefing_md: str  # rendered markdown for persistence
    config_hash: str  # stable hash over composite weights

    def to_dict(self) -> dict[str, object]:
        """JSON-serializable form for festina_runs.scores persistence."""
        return {
            "as_of": self.as_of.isoformat(),
            "scores": {t: s.to_dict() for t, s in self.scores.items()},
            "verdicts": dict(self.verdicts),
            "sources_fired": list(self.sources_fired),
            "n_tickers_scored": self.n_tickers_scored,
            "config_hash": self.config_hash,
        }


def run_pipeline(
    sources: list[SignalSource],
    composite: ConvictionComposite,
    tickers: list[str],
    as_of: datetime,
) -> FestinaRunResult:
    """Execute one Festina weekly cycle.

    Args:
        sources: Concrete SignalSource adapters (order-independent).
        composite: ConvictionComposite configured with the weights to use.
        tickers: Universe to score.
        as_of: Timestamp used for decay computations and returned in the
            result.

    Returns:
        FestinaRunResult with scores, verdicts, and a markdown briefing.
    """
    # Fail-fast on naive as_of. Without this, a naive datetime would flow
    # through to FestinaRunResult.as_of and compare-fail against any tz-aware
    # downstream consumer (repo write, briefing render, UI code).
    _require_tz_aware(as_of, "as_of")
    signals_by_source: dict[str, dict[str, SignalValue]] = {}
    for source in sources:
        readings = source.fetch(tickers, as_of)
        if readings:
            signals_by_source[source.name] = readings
            logger.info("Festina source %s produced %d readings", source.name, len(readings))
        else:
            logger.warning("Festina source %s produced no readings", source.name)

    scores = composite.score(signals_by_source, now=as_of)
    verdicts = {ticker: verdict_from_score(score) for ticker, score in scores.items()}

    # Sort once so the briefing and the persisted result agree on order.
    sources_fired = tuple(sorted(signals_by_source))

    briefing_md = render_briefing_md(
        as_of=as_of,
        scores=scores,
        verdicts=verdicts,
        sources_fired=sources_fired,
    )
    config_hash = _hash_composite_config(composite)

    return FestinaRunResult(
        as_of=as_of,
        scores=scores,
        verdicts=verdicts,
        sources_fired=sources_fired,
        n_tickers_scored=len(scores),
        briefing_md=briefing_md,
        config_hash=config_hash,
    )


def render_briefing_md(
    *,
    as_of: datetime,
    scores: dict[str, ConvictionScore],
    verdicts: dict[str, str],
    sources_fired: tuple[str, ...],
) -> str:
    """Render a weekly briefing as markdown.

    Ordering: HOLD first, then WATCH, TRIM, EXIT. Within each tier,
    sorted by |composite| descending so the most conviction-extreme names
    are at the top of their tier (e.g. the strongest HOLD and the
    strongest EXIT both surface first in their respective sections).
    """
    # VERDICT_TIERS is best→worst, so the index is also the sort key.
    tier_order = {tier: i for i, tier in enumerate(VERDICT_TIERS)}
    # .get(v, len(VERDICT_TIERS)) pushes any unknown tier to the bottom
    # instead of crashing mid-briefing — defensive against a future caller
    # that passes a pre-built verdicts dict with a new tier string.
    sorted_items = sorted(
        scores.items(),
        key=lambda kv: (
            tier_order.get(verdicts[kv[0]], len(VERDICT_TIERS)),
            -abs(kv[1].composite),
        ),
    )

    lines: list[str] = []
    lines.append(f"# Festina briefing — {as_of.strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append("")
    lines.append(f"**Sources fired:** {', '.join(sources_fired) if sources_fired else '(none)'}")
    lines.append(f"**Tickers scored:** {len(scores)}")
    lines.append("")

    if not sorted_items:
        lines.append("_No tickers met the min_sources threshold this run._")
        return "\n".join(lines)

    lines.append("| ticker | verdict | composite | accel | n | missing |")
    lines.append("|--------|---------|-----------|-------|---|---------|")
    for ticker, score in sorted_items:
        verdict = verdicts[ticker]
        missing = ",".join(score.missing_sources) if score.missing_sources else "-"
        lines.append(
            f"| {ticker} | {verdict} | {score.composite:+.3f} | "
            f"{score.acceleration:+.2f} | {score.n_sources} | {missing} |"
        )
    return "\n".join(lines)


def _hash_composite_config(composite: ConvictionComposite) -> str:
    """Stable hex digest over composite weights + key config.

    Two runs with the same hash used the same signal blend; a change
    (e.g. the methodology-doc auto-refit) produces a new hash.
    """
    payload = {
        "weights": {k: round(v, 10) for k, v in composite.weights.items()},
        "min_sources": composite.config.min_sources,
        "missing_source_policy": composite.config.missing_source_policy,
        "decay_halflife_days": composite.config.decay_halflife_days,
        # The per-source normalizer is part of the signal blend — it reshapes
        # every composite — so a change must bump the hash, else the composite-IC
        # backtest splices two incomparable magnitude regimes under one history.
        "normalizer": DEFAULT_NORMALIZER_NAME,
    }
    blob = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]  # 64-bit prefix is plenty
