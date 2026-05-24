"""Long-horizon verdict override for Festina (Phase 2C of consolidation).

Consumes the horizon-alignment classification from Phase 2A
(:mod:`sibyl.domains.equities.horizon_alignment`) and the lead-time
features from Phase 2B
(:mod:`sibyl.domains.equities.lead_time_signal`) to *modify* the verdict
produced by :func:`sibyl.trading.festina.verdict_from_score` — not to
replace it.

The operator's $MU thesis: when the 52-week head says BUY because
revenue is locked in by a long binding commitment, short-term momentum
weakness shouldn't trigger EXIT. Conversely, when the long-horizon head
is weak but short-term momentum is hot (the inverse pattern), a HOLD
shouldn't ride the chase — demote to WATCH so position-sizing pulls
back.

The override is **off by default**. ``apply_override`` returns the
input verdict unchanged when ``alignment_weight == 0.0`` so this module
is purely additive — no production behavior changes until the operator
flips the config knob.

Pure functions. No I/O, no state. Wires into the runner via:

    base_verdict = verdict_from_score(score, ...)
    final_verdict = apply_override(
        base_verdict,
        alignment=...,        # from Phase 2A
        lead_time=...,        # from Phase 2B
        alignment_weight=cfg.long_horizon_alignment_weight,
    )
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover — typing only
    from sibyl.domains.equities.horizon_alignment import HorizonAlignment
    from sibyl.domains.equities.lead_time_signal import LeadTimeFeatures

logger = logging.getLogger(__name__)


# VERDICT_TIERS in __init__.py is ("HOLD", "WATCH", "TRIM", "EXIT") — best→worst.
# We index into this same order; do not import to avoid circular import.
_TIERS_BEST_FIRST: tuple[str, ...] = ("HOLD", "WATCH", "TRIM", "EXIT")

# Threshold: how many weeks of binding lead-time qualifies as "long enough
# to override an EXIT". 26 weeks (≈ 6 months) lines up with the LLM analyst
# prompt's "next 6 months" catalyst window and is conservative.
DEFAULT_LEAD_TIME_QUALIFIER_WEEKS = 26.0


@dataclass(frozen=True)
class VerdictOverride:
    """Result of :func:`apply_override`. Carries the *reason* for the override."""

    verdict: str
    """The (possibly modified) verdict. One of HOLD/WATCH/TRIM/EXIT."""

    overridden: bool
    """True iff verdict != input."""

    reason: str
    """One-line, structlog-safe explanation. Empty when not overridden."""


def _tier_index(verdict: str) -> int | None:
    try:
        return _TIERS_BEST_FIRST.index(verdict)
    except ValueError:
        return None


def apply_override(
    base_verdict: str,
    *,
    alignment: HorizonAlignment | None = None,
    lead_time: LeadTimeFeatures | None = None,
    alignment_weight: float = 0.0,
    lead_time_qualifier_weeks: float = DEFAULT_LEAD_TIME_QUALIFIER_WEEKS,
) -> VerdictOverride:
    """Modify ``base_verdict`` based on cross-horizon prediction shape.

    Off-by-default. Returns the input unchanged when ``alignment_weight == 0.0``
    so this function is a no-op in production until the operator opts in.

    Override rules (only fire when ``alignment_weight > 0``):

    * **Lead-time-long (the MU pattern)** — when the per-horizon shape is
      LEAD_TIME_LONG AND the binding lead-time is ≥ qualifier weeks
      (default 26 = 6 months), promote one tier toward HOLD: EXIT→TRIM,
      TRIM→WATCH, WATCH→HOLD. HOLD stays HOLD (already best tier).
    * **Momentum-fade** — when shape is MOMENTUM_FADE AND the mean rank is
      < 0.4 (long-end weak overall), demote one tier toward EXIT:
      HOLD→WATCH, WATCH→TRIM, TRIM→EXIT. EXIT stays EXIT.

    These move the position by **one tier**, not multiple. Multi-tier
    swings would be the kind of dramatic override that should require
    operator review, not an automatic policy.

    Args:
        base_verdict: Verdict from ``verdict_from_score``.
        alignment: Output of ``horizon_alignment.score_alignment``.
        lead_time: Output of ``lead_time_signal.extract_lead_time_features``.
        alignment_weight: 0.0 = disabled (default), > 0 = enabled. Currently
            binary — the weight value beyond truthiness is reserved for
            future graded-blend logic.
        lead_time_qualifier_weeks: Minimum binding lead-time to qualify a
            LEAD_TIME_LONG override.
    """
    if alignment_weight <= 0.0:
        return VerdictOverride(verdict=base_verdict, overridden=False, reason="")

    idx = _tier_index(base_verdict)
    if idx is None:
        logger.warning("apply_override: unknown verdict %r — passing through", base_verdict)
        return VerdictOverride(verdict=base_verdict, overridden=False, reason="")

    if alignment is None:
        return VerdictOverride(verdict=base_verdict, overridden=False, reason="")

    # Lazy string import of the StrEnum values to avoid a top-level import
    # cycle (festina <- equities and equities <- festina via different paths).
    state = str(alignment.state) if alignment.state is not None else ""

    # --- Lead-time-long (MU pattern): promote one tier toward HOLD.
    if state == "lead_time_long":
        lt_weeks = lead_time.llm_lead_time_weeks if lead_time is not None else float("nan")
        if (
            not math.isnan(lt_weeks)
            and lt_weeks >= lead_time_qualifier_weeks
            and idx > 0  # already at HOLD → no promotion needed
        ):
            new_idx = idx - 1
            new_verdict = _TIERS_BEST_FIRST[new_idx]
            return VerdictOverride(
                verdict=new_verdict,
                overridden=True,
                reason=(
                    f"lead_time_long pattern + {lt_weeks:.0f}w binding "
                    f"(>= {lead_time_qualifier_weeks:.0f}w threshold) — "
                    f"{base_verdict} -> {new_verdict}"
                ),
            )

    # --- Momentum-fade: demote one tier toward EXIT.
    if state == "momentum_fade" and alignment.mean_rank < 0.4 and idx < len(_TIERS_BEST_FIRST) - 1:
        new_idx = idx + 1
        new_verdict = _TIERS_BEST_FIRST[new_idx]
        return VerdictOverride(
            verdict=new_verdict,
            overridden=True,
            reason=(
                f"momentum_fade pattern (mean_rank={alignment.mean_rank:.2f}) — "
                f"{base_verdict} -> {new_verdict}"
            ),
        )

    return VerdictOverride(verdict=base_verdict, overridden=False, reason="")
