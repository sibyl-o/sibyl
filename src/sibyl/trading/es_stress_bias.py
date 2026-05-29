"""ES stress-headroom → futures_share bias scalar (FU2 PR-5).

Converts the dashboard's :class:`StressSoakComparison` (FU2 PR-4 substrate,
#390) into a recommended futures-allocation share in ``[floor, ceil]``.
Pure function — no IO, no global state — so callers can apply it wherever
the allocator split eventually lands without re-coupling to IPC.

The function is intentionally **scalar-out, not vector-out**: there is no
attempt here to redistribute weights across futures sub-strategies (TSMOM
roots, beta hedge, etc.). That's a downstream concern; this PR ships the
top-level futures-vs-equities knob only.

Sign convention (matches ADR-002 §"stress_headroom" + Festina_writer):

- ``tail_headroom > 0`` → surface implies LESS tail risk than baseline
  → favorable for futures exposure → bias upward toward ``ceil``
- ``tail_headroom < 0`` → surface implies MORE tail risk than baseline
  → stressed regime → bias downward toward ``floor``
- missing/uncalibrated → return ``base`` (no bias applied)

Defaults match ADR-003 + CLAUDE.md:
- ``base=0.30, floor=0.20, ceil=0.40``
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from sibyl.ipc.festina_artifacts import StressSoakComparison


@dataclass(frozen=True)
class StressBiasResult:
    """The bias scalar + the reasoning trail.

    Returned as a dataclass (not a bare float) so the dashboard panel +
    future allocator wiring can show the operator WHY a particular share
    was recommended, not just the number. Surfaces the same fields the
    soak runbook uses for human review.

    ``es_mean`` holds the stress-signal magnitude for whichever source
    produced this result: the ES Bates tail-headroom mean for the
    ``es_bates`` source, or the VIX z-score for the ``vix`` source
    (FU2 PR-7). ``source`` disambiguates; it defaults to ``"es_bates"``
    for backward compatibility with the PR-6c artifact serializer.
    """

    futures_share: float
    base: float
    floor: float
    ceil: float
    es_mean: float | None
    sign_agreement: bool | None
    biased: bool
    reason: str
    source: str = "es_bates"


def compute_futures_share_bias(
    comp: StressSoakComparison,
    *,
    base: float = 0.30,
    floor: float = 0.20,
    ceil: float = 0.40,
    saturation: float = 0.10,
) -> StressBiasResult:
    """Map an ES stress signal to a futures_share in ``[floor, ceil]``.

    Args:
        comp: the side-by-side comparison from
            :func:`sibyl.ipc.festina_artifacts.read_stress_soak_comparison`.
        base: default futures_share when no bias applies (ADR-003 = 0.30).
        floor: lower bound for stressed regimes (ADR-003 = 0.20).
        ceil: upper bound for favorable regimes (ADR-003 = 0.40).
        saturation: magnitude of ``es_mean`` at which we hit ``floor``
            (or ``ceil``). The smile-fit residual tends to be in the
            ±0.05–0.15 range, so 0.10 is a sensible default. Tunable
            once the soak produces a real distribution.

    Returns:
        :class:`StressBiasResult` with the recommended share + the
        reasoning trail.

    Invariants:
        - ``floor <= base <= ceil``
        - ``floor <= result.futures_share <= ceil`` always
        - When the ES artifact is missing/uncalibrated, returns ``base``
          with ``biased=False`` and a human-readable reason

    Soak-gate guard: when ``comp.sign_agreement is False``, the bias is
    skipped (we use ``base``) even if the ES side has data, because
    contradicting signs between the equity proxy and the ES surface
    indicate the calibration isn't trustworthy yet. The soak runbook
    flags this as a hold condition; honoring it here keeps the
    allocator from acting on a flapping signal.
    """
    if not (floor <= base <= ceil):
        raise ValueError(f"invariant violated: floor={floor} <= base={base} <= ceil={ceil}")
    if saturation <= 0:
        raise ValueError(f"saturation must be > 0, got {saturation}")

    es_mean = comp.es_mean
    sign_agreement = comp.sign_agreement

    if not comp.es_enabled or es_mean is None:
        return StressBiasResult(
            futures_share=base,
            base=base,
            floor=floor,
            ceil=ceil,
            es_mean=None,
            sign_agreement=None,
            biased=False,
            reason="es_artifact_missing",
        )

    # Soak-gate: sign disagreement between equity proxy + ES is a
    # documented hold condition (docs/runbooks/es_bates_shadow_soak.md).
    # Stay at base until the calibration agrees.
    if sign_agreement is False:
        return StressBiasResult(
            futures_share=base,
            base=base,
            floor=floor,
            ceil=ceil,
            es_mean=es_mean,
            sign_agreement=False,
            biased=False,
            reason="sign_disagreement_with_equity_proxy",
        )

    # Map es_mean to a [-1, +1] activation via tanh, then to [floor, ceil].
    # tanh saturates smoothly so extreme values don't bounce off the
    # bounds; saturation parameter sets the |es_mean| at which we're
    # ~76% of the way to the bound (tanh(1) ≈ 0.76).
    activation = math.tanh(es_mean / saturation)

    if activation >= 0:
        share = base + activation * (ceil - base)
        reason = "favorable_headroom"
    else:
        share = base + activation * (base - floor)
        reason = "stress_detected"

    # Defensive clamp — tanh-bounded math should never exit the band,
    # but pin to [floor, ceil] in case of numerical edge.
    share = max(floor, min(ceil, share))

    return StressBiasResult(
        futures_share=share,
        base=base,
        floor=floor,
        ceil=ceil,
        es_mean=es_mean,
        sign_agreement=sign_agreement,
        biased=True,
        reason=reason,
    )
