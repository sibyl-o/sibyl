"""ADR-025 §4 live-secondary validation — pure comparison logic.

A gate-passing sports candidate that was auto-promoted (``sports_promotion``)
must not regress LIVE Brier before it sticks: its Brier over the first
~100–200 settled ledger events is compared against the incumbent's Brier over
the preceding same-length window, tolerance +0.01 (candidate may be at most
0.01 WORSE). MLB mandatory now; NHL joins once >=100 settled games exist after
the Oct-7 opener. The verdict is operator-discretionary input, not an
automatic demotion — this module only reports.

Windowing convention (documented, not in the ADR text): the boundary is the
candidate's FIRST settled_at; the incumbent's window is its last N settlements
strictly BEFORE that boundary. The incumbent keeps settling pre-promotion
predictions after the promotion, so anchoring on the candidate's first
settlement (not the promotion timestamp, which the registry does not durably
record) keeps both windows adjacent and non-overlapping in settlement time.

Driven by ``scripts/check_mlb_live_secondary.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass

__all__ = ["LiveSecondaryVerdict", "brier", "evaluate_live_secondary"]

#: ADR-025 §4 constants — change only with an ADR amendment.
DEFAULT_N_TARGET = 100
DEFAULT_TOLERANCE = 0.01


@dataclass(frozen=True)
class LiveSecondaryVerdict:
    verdict: str  # "PASS" | "REGRESSION" | "INSUFFICIENT_N"
    reason: str
    candidate_brier: float | None
    incumbent_brier: float | None
    delta: float | None  # candidate - incumbent; positive = candidate worse
    n_candidate: int
    n_incumbent: int
    n_compared: int  # the same-length window actually compared
    n_target: int
    tolerance: float
    provisional: bool  # True when computed below n_target

    def to_dict(self) -> dict:
        return asdict(self)


def brier(pairs: Sequence[tuple[float, bool]]) -> float | None:
    """Mean squared error of prob vs binary outcome. None on empty input."""
    if not pairs:
        return None
    return sum((p - (1.0 if y else 0.0)) ** 2 for p, y in pairs) / len(pairs)


def evaluate_live_secondary(
    candidate: Sequence[tuple[float, bool]],
    incumbent: Sequence[tuple[float, bool]],
    *,
    n_target: int = DEFAULT_N_TARGET,
    tolerance: float = DEFAULT_TOLERANCE,
) -> LiveSecondaryVerdict:
    """Compare candidate's first-N settled vs incumbent's preceding window.

    ``candidate``: (predicted_prob, outcome) in settlement order — the FIRST
    settled events after promotion, already capped by the caller.
    ``incumbent``: (predicted_prob, outcome) in settlement order — the events
    settled immediately BEFORE the candidate's first settlement.

    Both are trimmed to the same length: candidate keeps its EARLIEST rows
    (the ADR anchors on "first ~100 settled"), the incumbent keeps its LATEST
    rows (the window "preceding" the boundary).
    """
    n_compared = min(len(candidate), len(incumbent))
    if n_compared == 0:
        missing = "candidate" if not candidate else "incumbent"
        return LiveSecondaryVerdict(
            verdict="INSUFFICIENT_N",
            reason=f"no settled events for {missing} — cannot compare",
            candidate_brier=brier(candidate),
            incumbent_brier=brier(incumbent),
            delta=None,
            n_candidate=len(candidate),
            n_incumbent=len(incumbent),
            n_compared=0,
            n_target=n_target,
            tolerance=tolerance,
            provisional=True,
        )

    cand_window = list(candidate[:n_compared])
    inc_window = list(incumbent[-n_compared:])
    cand_brier = brier(cand_window)
    inc_brier = brier(inc_window)
    assert cand_brier is not None and inc_brier is not None  # n_compared > 0
    delta = cand_brier - inc_brier

    below_target = n_compared < n_target
    if below_target:
        verdict = "INSUFFICIENT_N"
        reason = (
            f"only {n_compared} comparable settled events (< n_target={n_target}); "
            f"provisional delta={delta:+.4f} "
            f"({'within' if delta <= tolerance else 'EXCEEDS'} +{tolerance} tolerance)"
        )
    elif delta <= tolerance:
        verdict = "PASS"
        reason = (
            f"candidate Brier {cand_brier:.4f} vs incumbent {inc_brier:.4f} "
            f"(delta {delta:+.4f} <= +{tolerance} tolerance) over {n_compared} events"
        )
    else:
        verdict = "REGRESSION"
        reason = (
            f"candidate Brier {cand_brier:.4f} regressed vs incumbent {inc_brier:.4f} "
            f"(delta {delta:+.4f} > +{tolerance} tolerance) over {n_compared} events"
        )

    return LiveSecondaryVerdict(
        verdict=verdict,
        reason=reason,
        candidate_brier=cand_brier,
        incumbent_brier=inc_brier,
        delta=delta,
        n_candidate=len(candidate),
        n_incumbent=len(incumbent),
        n_compared=n_compared,
        n_target=n_target,
        tolerance=tolerance,
        provisional=below_target,
    )
