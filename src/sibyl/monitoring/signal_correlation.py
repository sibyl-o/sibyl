"""Rolling signal-vs-outcome correlation monitor.

Subscribes to :class:`SettlementBus` and maintains a rolling window of
(predicted_prob, outcome) pairs.  Computes Pearson *r* and point-biserial
correlation to measure model discrimination over time.  Alerts via
:class:`AlertManager` when correlation drops below a configurable
threshold.

Also tracks rolling Brier score to catch calibration drift.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from typing import Any

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CorrelationReport:
    """Snapshot of signal-vs-outcome health metrics."""

    n_observations: int = 0
    pearson_r: float | None = None
    rank_correlation: float | None = None
    rolling_brier: float | None = None
    rolling_accuracy: float | None = None
    is_degraded: bool = False

    @property
    def is_default(self) -> bool:
        return self.n_observations == 0


@dataclass
class SignalCorrelationConfig:
    """Tunables for :class:`SignalCorrelationMonitor`."""

    window: int = 100
    min_observations: int = 20
    pearson_threshold: float = 0.15
    brier_threshold: float = 0.30
    enabled: bool = True


class SignalCorrelationMonitor:
    """Track correlation between model predictions and settlements.

    Implements the ``SettlementSubscriber`` protocol (duck-typed).
    Wire it up with ``settlement_bus.subscribe(monitor)``.

    Parameters
    ----------
    config : SignalCorrelationConfig | None
        Thresholds and window size.  ``None`` → sensible defaults.
    alert_manager : AlertManager | None
        Optional alert dispatcher.  Degradation alerts are sent when
        Pearson *r* drops below ``config.pearson_threshold``.
    """

    def __init__(
        self,
        config: SignalCorrelationConfig | None = None,
        alert_manager: Any | None = None,
    ) -> None:
        self._config = config or SignalCorrelationConfig()
        self._alert_manager = alert_manager

        self._predictions: deque[float] = deque(maxlen=self._config.window)
        self._outcomes: deque[float] = deque(maxlen=self._config.window)
        self._n_updates: int = 0
        self._n_alerts: int = 0

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """Ingest a settlement event into the rolling window."""
        if not self._config.enabled:
            return
        # YES-space or nothing (#1682). `predicted_prob` is SIDE-relative at
        # position publishers while `outcome` is YES-space, so pairing them raw
        # made every NO trade an anti-correlated observation by construction —
        # a skilled mixed book measured r ≈ 0 and fired false degradation
        # alerts. `prob_yes` is None when side_known=False: skip, don't guess.
        p_yes = event.prob_yes
        if p_yes is None:
            return
        self._predictions.append(p_yes)
        self._outcomes.append(float(event.outcome))
        self._n_updates += 1

        # Check for degradation after sufficient observations
        if len(self._predictions) >= self._config.min_observations:
            report = self.report()
            if report.is_degraded and self._alert_supported(report):
                logger.warning(
                    "signal_correlation degraded: pearson_r=%.3f brier=%.4f accuracy=%.3f n=%d",
                    report.pearson_r or 0.0,
                    report.rolling_brier or 0.0,
                    report.rolling_accuracy or 0.0,
                    report.n_observations,
                )
                self._maybe_alert(report)

    def _alert_supported(self, report: CorrelationReport) -> bool:
        """Does the DATA support paging, or is `is_degraded` sampling noise?

        At the min_observations floor (n=20) Pearson r has a standard error of
        ~0.23 — the #1682 alert stream fired on r ∈ [-0.06, +0.09] against a
        0.15 threshold, a range indistinguishable from zero at that n (7-leg
        panel, unanimous). The REPORT still shows the point estimate; paging
        additionally requires the one-sided 95% Fisher upper bound of r to sit
        BELOW the threshold, i.e. "confidently degraded", not "noisily low".

        The Brier branch is deliberately left ungated: with prob_yes pairing
        its breach magnitude is meaningful, and gating both branches on the
        pearson CI would let a genuinely mis-calibrated model hide behind a
        noisy r.
        """
        # SYMMETRIC confidence (panel round 2): the first cut gated pearson but
        # let a raw Brier breach page unconditionally — so at n=20 a Brier of
        # 0.31 vs a 0.30 threshold (well inside its own sampling noise) paged
        # anyway, re-opening the exact small-n hole the pearson gate closes.
        # Both branches now require their one-sided 95% bound to clear the
        # threshold: Brier's LOWER bound above it, pearson's UPPER bound below.
        brier_confident = self._brier_confidently_degraded()
        r = report.pearson_r
        n = report.n_observations
        if r is None or n < 4:
            # No usable r (zero-variance outcome window): Brier is the only
            # page path, still confidence-gated.
            return brier_confident
        if brier_confident:
            return True
        z = math.atanh(max(-0.999999, min(0.999999, r)))
        upper = math.tanh(z + 1.645 / math.sqrt(n - 3))
        return upper < self._config.pearson_threshold

    def _brier_confidently_degraded(self) -> bool:
        """One-sided 95% LOWER bound of the mean squared error above threshold.

        The Brier score in the report is a sample mean over the window; its own
        SE is sd(sq_errors)/sqrt(n). A constant-error window has sd=0 and the
        bound equals the point estimate — a genuinely terrible model (e.g.
        Brier 0.81 from confident-and-wrong) still pages immediately.
        """
        n = len(self._predictions)
        if n < 2:
            return False
        sq_errors = [(p - o) ** 2 for p, o in zip(self._predictions, self._outcomes, strict=True)]
        mean = sum(sq_errors) / n
        var = sum((e - mean) ** 2 for e in sq_errors) / (n - 1)
        lower = mean - 1.645 * math.sqrt(var / n)
        return lower > self._config.brier_threshold

    # -- Public interface -------------------------------------------------

    def report(self) -> CorrelationReport:
        """Compute current signal health metrics."""
        n = len(self._predictions)
        if n < self._config.min_observations:
            return CorrelationReport(n_observations=n)

        preds = list(self._predictions)
        outcomes = list(self._outcomes)

        pearson = _pearson_r(preds, outcomes)
        rank_corr = _rank_correlation(preds, outcomes)
        brier = _brier_score(preds, outcomes)
        accuracy = _accuracy(preds, outcomes)

        degraded = False
        if pearson is not None and pearson < self._config.pearson_threshold:
            degraded = True
        if brier is not None and brier > self._config.brier_threshold:
            degraded = True

        return CorrelationReport(
            n_observations=n,
            pearson_r=pearson,
            rank_correlation=rank_corr,
            rolling_brier=brier,
            rolling_accuracy=accuracy,
            is_degraded=degraded,
        )

    @property
    def n_updates(self) -> int:
        return self._n_updates

    @property
    def n_alerts(self) -> int:
        return self._n_alerts

    # -- Internals --------------------------------------------------------

    def _maybe_alert(self, report: CorrelationReport) -> None:
        if self._alert_manager is None:
            return
        try:
            from sibyl.monitoring.alert_manager import AlertLevel

            self._alert_manager.alert(
                AlertLevel.WARNING,
                "Signal Correlation Degraded",
                (
                    # None-safe formatting: pearson_r is None on a zero-variance
                    # window (e.g. every settlement in the window had the same
                    # outcome) and rolling_brier can be None likewise. The old
                    # `f"{None:.3f}"` raised INSIDE the try, so a Brier-degraded
                    # model with a constant-outcome window could never page —
                    # the alert silently no-opped. Found by the #1682 tests.
                    f"Model discrimination degraded: Pearson r={report.pearson_r:.3f} "
                    if report.pearson_r is not None
                    else "Model discrimination degraded: Pearson r=n/a "
                )
                + (
                    f"(threshold={self._config.pearson_threshold:.3f}), "
                    + (
                        f"Brier={report.rolling_brier:.4f}, "
                        if report.rolling_brier is not None
                        else "Brier=n/a, "
                    )
                    + f"n={report.n_observations}"
                ),
                {
                    # Registered policy slug (P1a canonicalization pattern):
                    # without it the incident ingress keys on the prose TITLE
                    # ("Signal Correlation Degraded"), which no inhibition/
                    # recovery/TTL policy can reference (fail-open ingress
                    # flags it every sweep as an un-triaged type).
                    "event_type": "model_degradation",
                    # Source identity survives the shared slug (the signature
                    # already keeps these rows distinct via the message
                    # template; this is for forensics/dashboards).
                    "degradation_source": "signal_correlation",
                    "pearson_r": report.pearson_r,
                    "brier": report.rolling_brier,
                    "rank_correlation": report.rank_correlation,
                    "accuracy": report.rolling_accuracy,
                    "n_observations": report.n_observations,
                },
            )
            self._n_alerts += 1
        except Exception:
            logger.debug("Failed to send degradation alert", exc_info=True)


# -- Pure math helpers (module-level) ------------------------------------


def _pearson_r(x: list[float], y: list[float]) -> float | None:
    """Pearson product-moment correlation coefficient."""
    n = len(x)
    if n < 2:
        return None
    mx = sum(x) / n
    my = sum(y) / n
    sx = math.sqrt(max(sum((xi - mx) ** 2 for xi in x), 0.0))
    sy = math.sqrt(max(sum((yi - my) ** 2 for yi in y), 0.0))
    if sx == 0.0 or sy == 0.0:
        return None
    cov = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y))
    return cov / (sx * sy)


def _rank_correlation(x: list[float], y: list[float]) -> float | None:
    """Spearman rank correlation (computed without scipy)."""
    n = len(x)
    if n < 2:
        return None
    rx = _ranks(x)
    ry = _ranks(y)
    return _pearson_r(rx, ry)


def _ranks(values: list[float]) -> list[float]:
    """Assign fractional ranks (average ties)."""
    indexed = sorted(enumerate(values), key=lambda t: t[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j < len(indexed) and indexed[j][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j - 1) / 2.0 + 1.0
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        i = j
    return ranks


def _brier_score(preds: list[float], outcomes: list[float]) -> float | None:
    """Mean squared error between predictions and binary outcomes."""
    n = len(preds)
    if n == 0:
        return None
    return sum((p - o) ** 2 for p, o in zip(preds, outcomes)) / n


def _accuracy(preds: list[float], outcomes: list[float]) -> float | None:
    """Classification accuracy at 0.5 threshold."""
    n = len(preds)
    if n == 0:
        return None
    correct = sum(1 for p, o in zip(preds, outcomes) if (p >= 0.5) == (o >= 0.5))
    return correct / n
