"""Advisory LLM self-consistency guard.

LLM judgement calls in Sibyl (the equities analyst's ``overall_conviction``, the
Fed-statement analyzer's ``hawkish_score``) run at ``temperature=0`` and return a
single number that feeds a trading signal. Temperature-0 is *near*-deterministic,
not deterministic — and when the model's judgement is genuinely unstable on a
given input, that one number is noise dressed as signal.

This module measures that instability. It re-samples the same judgement ``K`` times
at *elevated* temperature and reports the dispersion of the target field. It is
strictly **advisory**: it logs a low-confidence warning when the samples disagree
but never alters the returned score, never blocks, and never raises into the caller.

**Dark by default.** A default :class:`SelfConsistencyConfig` has ``k == 1`` and is
disabled — the guard is a no-op until ``SIBYL_LLM_CONSISTENCY_K`` (or an explicit
config with ``k > 1``) turns it on. Re-sampling multiplies LLM cost by ``K``, so it
is meant for offline/experimental runs that hunt for names/statements where the
model can't make up its mind, not for every production cycle.

Pure core: :func:`consistency_report` is side-effect-free and fully testable; the
:func:`run_self_consistency` runner owns the (best-effort) re-sampling + logging.
"""

from __future__ import annotations

import logging
import os
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Extra-sample temperatures, cycled if ``k - 1`` exceeds the tuple length. Chosen
# above 0 so the re-samples actually probe judgement stability rather than echoing
# the (near-)greedy baseline.
_DEFAULT_TEMPERATURES: tuple[float, ...] = (0.4, 0.7)
_DEFAULT_LOW_CONFIDENCE_STD = 0.15


@dataclass(frozen=True)
class SelfConsistencyConfig:
    """When/how aggressively to re-sample an LLM judgement.

    ``k`` is the *total* sample count including the baseline, so ``k <= 1`` means
    "don't re-sample" (the dark default). ``temperatures`` are the elevated temps
    used for the ``k - 1`` extra samples; ``low_confidence_std`` is the dispersion
    threshold (in the target field's own units) above which a result is flagged.
    """

    k: int = 1
    temperatures: tuple[float, ...] = _DEFAULT_TEMPERATURES
    low_confidence_std: float = _DEFAULT_LOW_CONFIDENCE_STD

    @property
    def enabled(self) -> bool:
        return self.k > 1

    @classmethod
    def from_env(cls) -> SelfConsistencyConfig:
        """Build from ``SIBYL_LLM_CONSISTENCY_{K,TEMPS,STD}`` (all optional).

        Malformed values fall back to the dark default rather than raising — a
        bad env var must never break an analyst at construction time.
        """
        try:
            k = max(1, int(os.environ.get("SIBYL_LLM_CONSISTENCY_K", "1") or "1"))
        except ValueError:
            k = 1
        temps_raw = os.environ.get("SIBYL_LLM_CONSISTENCY_TEMPS", "")
        temps = tuple(float(t) for t in _split_floats(temps_raw)) or _DEFAULT_TEMPERATURES
        try:
            std = float(
                os.environ.get("SIBYL_LLM_CONSISTENCY_STD", "") or _DEFAULT_LOW_CONFIDENCE_STD
            )
        except ValueError:
            std = _DEFAULT_LOW_CONFIDENCE_STD
        return cls(k=k, temperatures=temps, low_confidence_std=std)


def _split_floats(raw: str) -> list[float]:
    out: list[float] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out


@dataclass(frozen=True)
class ConsistencyReport:
    """Dispersion of a scalar LLM field across ``n`` samples."""

    values: tuple[float, ...]
    mean: float
    stdev: float
    spread: float  # max - min
    n: int
    low_confidence: bool


def consistency_report(
    values: Sequence[float],
    *,
    low_confidence_std: float,
) -> ConsistencyReport:
    """Summarize the dispersion of ``values`` (pure; no I/O).

    ``low_confidence`` is True when the population stdev exceeds the threshold.
    Population (not sample) stdev is used so the metric is well-defined and stable
    for the small ``n`` (2-4) this guard runs with.
    """
    vals = [float(v) for v in values]
    n = len(vals)
    if n == 0:
        return ConsistencyReport((), 0.0, 0.0, 0.0, 0, False)
    mean = statistics.fmean(vals)
    stdev = statistics.pstdev(vals) if n > 1 else 0.0
    spread = (max(vals) - min(vals)) if n > 1 else 0.0
    return ConsistencyReport(
        values=tuple(vals),
        mean=mean,
        stdev=stdev,
        spread=spread,
        n=n,
        low_confidence=stdev > low_confidence_std,
    )


def run_self_consistency(
    baseline_value: float,
    resample_fn: Callable[[float], float | None],
    *,
    config: SelfConsistencyConfig,
    label: str,
    low_confidence_std: float | None = None,
) -> ConsistencyReport | None:
    """Re-sample a scalar LLM judgement and log its dispersion. Advisory.

    Parameters
    ----------
    baseline_value:
        The production (temperature-0) value; always included as the first sample.
    resample_fn:
        ``temperature -> value | None``. Called ``k - 1`` times at the configured
        elevated temperatures. Returning ``None`` (e.g. a parse failure) drops that
        sample. Exceptions are caught and the sample is dropped — re-sampling must
        never break the caller's real result.
    config:
        Disabled (``k <= 1``) ⇒ this is a no-op returning ``None``.
    label:
        Identifier for the log line (e.g. ``"equities:AAPL"``).
    low_confidence_std:
        Per-call threshold override (the field's range differs: conviction ∈ [0,1],
        hawkish_score ∈ [-1,1]); falls back to ``config.low_confidence_std``.

    Returns
    -------
    ConsistencyReport | None
        ``None`` when disabled, else the dispersion report (also logged).
    """
    if not config.enabled:
        return None

    threshold = low_confidence_std if low_confidence_std is not None else config.low_confidence_std
    temps = config.temperatures or _DEFAULT_TEMPERATURES
    values: list[float] = [float(baseline_value)]
    for i in range(config.k - 1):
        temperature = temps[i % len(temps)]
        try:
            sampled = resample_fn(temperature)
        except Exception:  # noqa: BLE001 — advisory; a failed resample must not propagate
            logger.warning("self-consistency resample failed (%s)", label, exc_info=True)
            continue
        if sampled is not None:
            values.append(float(sampled))

    report = consistency_report(values, low_confidence_std=threshold)
    if report.low_confidence:
        logger.warning(
            "LLM self-consistency LOW (%s): stdev=%.3f spread=%.3f n=%d values=%s "
            "(threshold=%.3f) — the model's judgement is unstable on this input; "
            "treat the score as low-confidence",
            label,
            report.stdev,
            report.spread,
            report.n,
            [round(v, 3) for v in report.values],
            threshold,
        )
    else:
        logger.info(
            "LLM self-consistency ok (%s): stdev=%.3f n=%d",
            label,
            report.stdev,
            report.n,
        )
    return report
