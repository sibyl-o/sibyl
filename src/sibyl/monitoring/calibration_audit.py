"""Unified calibration diagnostics for all Sibyl domains.

Provides Brier decomposition (Murphy 1973), per-bucket regime classification,
and ECE computation.  Reuses the binning pattern from the crypto and NFL
backtester modules and the online ECE from BayesianCalibrationTracker.

Regime classification labels each probability bucket as:
    well_calibrated  — |predicted - observed| / predicted ≤ tolerance
    overconfident    — predicted > observed beyond tolerance
    underconfident   — predicted < observed beyond tolerance

Usage:
    from sibyl.monitoring.calibration_audit import CalibrationAuditor

    auditor = CalibrationAuditor()
    result = auditor.audit(predictions, outcomes, bins=10)
    print(auditor.format_report(result, domain="crypto"))
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


# -------------------------------------------------------------------
# Data classes
# -------------------------------------------------------------------


@dataclass
class BucketStats:
    """Statistics for a single calibration bin."""

    bin_lo: float
    bin_hi: float
    predicted_mean: float
    observed_freq: float
    count: int
    regime: str  # "well_calibrated", "overconfident", "underconfident"


@dataclass
class BrierDecomposition:
    """Murphy (1973) Brier score decomposition.

    Brier = reliability - resolution + uncertainty
    """

    reliability: float
    resolution: float
    uncertainty: float
    brier_score: float


@dataclass
class CalibrationAuditResult:
    """Complete calibration audit output."""

    domain: str
    n_total: int
    ece: float
    brier: BrierDecomposition
    buckets: list[BucketStats] = field(default_factory=list)
    regimes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Serialize to a JSON-safe dict."""
        return asdict(self)

    def save(self, path: str | Path) -> None:
        """Write audit result as JSON."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2))
        logger.info("Calibration audit saved to %s", p)

    @classmethod
    def load(cls, path: str | Path) -> CalibrationAuditResult:
        """Load an audit result from JSON."""
        raw = json.loads(Path(path).read_text())
        buckets = [BucketStats(**b) for b in raw.pop("buckets", [])]
        brier_raw = raw.pop("brier", {})
        brier = BrierDecomposition(**brier_raw)
        return cls(buckets=buckets, brier=brier, **raw)


# -------------------------------------------------------------------
# Core auditor
# -------------------------------------------------------------------


class CalibrationAuditor:
    """Compute calibration diagnostics across domains.

    All methods are stateless — pass data in, get results out.
    """

    def audit(
        self,
        predictions: Sequence[float],
        outcomes: Sequence[bool | int],
        *,
        bins: int = 10,
        domain: str = "unknown",
        regime_tolerance: float = 0.20,
    ) -> CalibrationAuditResult:
        """Run a full calibration audit.

        Args:
            predictions: Model predicted probabilities (0-1).
            outcomes: Binary outcomes (True/1 = YES occurred).
            bins: Number of equal-width bins.
            domain: Domain name for labeling.
            regime_tolerance: Relative tolerance for regime classification.
                A bucket is "well_calibrated" when
                ``|predicted - observed| <= tolerance * max(predicted, 1/bins)``.

        Returns:
            CalibrationAuditResult with per-bucket stats, ECE, Brier decomposition.
        """
        n = len(predictions)
        if n == 0:
            return CalibrationAuditResult(
                domain=domain,
                n_total=0,
                ece=0.0,
                brier=BrierDecomposition(0.0, 0.0, 0.0, 0.0),
            )

        preds = list(predictions)
        outs = [int(o) for o in outcomes]

        bucket_stats = self._compute_buckets(preds, outs, bins)
        ece = self._compute_ece(bucket_stats, n)
        brier = self._brier_decomposition(preds, outs, bucket_stats, n)
        regimes = self._identify_regimes(bucket_stats, regime_tolerance, bins)

        # Tag each bucket with its regime
        for b in bucket_stats:
            key = f"{b.bin_lo:.2f}-{b.bin_hi:.2f}"
            b.regime = regimes.get(key, "well_calibrated")

        return CalibrationAuditResult(
            domain=domain,
            n_total=n,
            ece=ece,
            brier=brier,
            buckets=bucket_stats,
            regimes=regimes,
        )

    # ------------------------------------------------------------------
    # Bucket computation (mirrors crypto backtest _calibration_bins)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_buckets(
        preds: list[float],
        outs: list[int],
        n_bins: int,
    ) -> list[BucketStats]:
        """Group predictions into equal-width bins and compute stats."""
        bin_width = 1.0 / n_bins
        # Collect per-bin
        bin_preds: dict[int, list[float]] = {}
        bin_outs: dict[int, list[int]] = {}
        for p, o in zip(preds, outs):
            idx = min(int(p / bin_width), n_bins - 1)
            bin_preds.setdefault(idx, []).append(p)
            bin_outs.setdefault(idx, []).append(o)

        buckets: list[BucketStats] = []
        for i in range(n_bins):
            lo = i * bin_width
            hi = (i + 1) * bin_width
            bp = bin_preds.get(i, [])
            bo = bin_outs.get(i, [])
            count = len(bp)
            if count == 0:
                buckets.append(
                    BucketStats(
                        bin_lo=lo,
                        bin_hi=hi,
                        predicted_mean=(lo + hi) / 2,
                        observed_freq=0.0,
                        count=0,
                        regime="no_data",
                    )
                )
            else:
                pred_mean = sum(bp) / count
                obs_freq = sum(bo) / count
                buckets.append(
                    BucketStats(
                        bin_lo=lo,
                        bin_hi=hi,
                        predicted_mean=pred_mean,
                        observed_freq=obs_freq,
                        count=count,
                        regime="",  # filled later
                    )
                )
        return buckets

    # ------------------------------------------------------------------
    # ECE (Expected Calibration Error)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_ece(buckets: list[BucketStats], n_total: int) -> float:
        """Weighted average absolute calibration error across bins."""
        if n_total == 0:
            return 0.0
        ece = 0.0
        for b in buckets:
            if b.count > 0:
                ece += b.count * abs(b.predicted_mean - b.observed_freq)
        return ece / n_total

    # ------------------------------------------------------------------
    # Brier decomposition (Murphy 1973)
    # ------------------------------------------------------------------

    @staticmethod
    def _brier_decomposition(
        preds: list[float],
        outs: list[int],
        buckets: list[BucketStats],
        n_total: int,
    ) -> BrierDecomposition:
        """Decompose Brier score into reliability, resolution, uncertainty.

        Brier = reliability - resolution + uncertainty

        Reliability = (1/N) Σ n_k (f_k - ō_k)²   (lower = better calibration)
        Resolution  = (1/N) Σ n_k (ō_k - ō)²     (higher = better discrimination)
        Uncertainty = ō(1 - ō)                      (inherent randomness)
        """
        if n_total == 0:
            return BrierDecomposition(0.0, 0.0, 0.0, 0.0)

        o_bar = sum(outs) / n_total  # overall base rate

        reliability = 0.0
        resolution = 0.0
        for b in buckets:
            if b.count == 0:
                continue
            reliability += b.count * (b.predicted_mean - b.observed_freq) ** 2
            resolution += b.count * (b.observed_freq - o_bar) ** 2

        reliability /= n_total
        resolution /= n_total
        uncertainty = o_bar * (1.0 - o_bar)

        # Direct Brier score (for verification)
        brier_direct = sum((p - o) ** 2 for p, o in zip(preds, outs)) / n_total

        return BrierDecomposition(
            reliability=round(reliability, 6),
            resolution=round(resolution, 6),
            uncertainty=round(uncertainty, 6),
            brier_score=round(brier_direct, 6),
        )

    # ------------------------------------------------------------------
    # Regime identification
    # ------------------------------------------------------------------

    @staticmethod
    def _identify_regimes(
        buckets: list[BucketStats],
        tolerance: float,
        n_bins: int,
    ) -> dict[str, str]:
        """Classify each bucket as well_calibrated / overconfident / underconfident.

        A bucket is well_calibrated when the absolute difference between predicted
        and observed is within ``tolerance × max(predicted, 1/n_bins)`` (prevents
        division-by-zero at the low end).
        """
        regimes: dict[str, str] = {}
        min_denom = 1.0 / n_bins  # floor for relative comparison

        for b in buckets:
            key = f"{b.bin_lo:.2f}-{b.bin_hi:.2f}"
            if b.count == 0:
                regimes[key] = "no_data"
                continue

            diff = b.predicted_mean - b.observed_freq
            threshold = tolerance * max(b.predicted_mean, min_denom)

            if abs(diff) <= threshold:
                regimes[key] = "well_calibrated"
            elif diff > 0:
                regimes[key] = "overconfident"
            else:
                regimes[key] = "underconfident"

        return regimes

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    @staticmethod
    def format_report(result: CalibrationAuditResult) -> str:
        """Format a human-readable calibration report.

        Returns a multi-line string with:
        - Summary stats (ECE, Brier decomposition)
        - Per-bucket table
        - Regime summary
        """
        lines: list[str] = []
        lines.append(f"=== Calibration Audit: {result.domain.upper()} ===")
        lines.append(f"  Samples: {result.n_total}")
        lines.append(f"  ECE:     {result.ece:.4f}")
        lines.append("")

        # Brier decomposition
        b = result.brier
        lines.append("  Brier Decomposition (Murphy 1973):")
        lines.append(f"    Brier score  = {b.brier_score:.4f}")
        lines.append(f"    Reliability  = {b.reliability:.4f}  (lower = better calibration)")
        lines.append(f"    Resolution   = {b.resolution:.4f}  (higher = better discrimination)")
        lines.append(f"    Uncertainty  = {b.uncertainty:.4f}  (base rate entropy)")
        lines.append(
            f"    Decomp check = {b.reliability - b.resolution + b.uncertainty:.4f}"
            f"  (should ≈ {b.brier_score:.4f})"
        )
        lines.append("")

        # Per-bucket table
        lines.append("  Bucket          Predicted  Observed  Count  Regime")
        lines.append("  " + "-" * 62)
        for bk in result.buckets:
            regime_tag = {
                "well_calibrated": "  OK  ",
                "overconfident": " OVER ",
                "underconfident": " UNDER",
                "no_data": " NONE ",
            }.get(bk.regime, "  ?   ")
            lines.append(
                f"  [{bk.bin_lo:.1f}, {bk.bin_hi:.1f})  "
                f"   {bk.predicted_mean:6.3f}    {bk.observed_freq:6.3f}"
                f"  {bk.count:5d}  {regime_tag}"
            )
        lines.append("")

        # ASCII reliability diagram
        lines.append("  Reliability Diagram (predicted vs observed):")
        _MAX_BAR = 30
        for bk in result.buckets:
            if bk.count == 0:
                continue
            pred_bar = round(bk.predicted_mean * _MAX_BAR)
            obs_bar = round(bk.observed_freq * _MAX_BAR)
            pred_str = "P" * pred_bar + " " * (_MAX_BAR - pred_bar)
            obs_str = "O" * obs_bar + " " * (_MAX_BAR - obs_bar)
            lines.append(f"    [{bk.bin_lo:.1f},{bk.bin_hi:.1f}) P|{pred_str}|")
            lines.append(f"    {'':>12} O|{obs_str}|")

        # Regime summary
        n_over = sum(1 for r in result.regimes.values() if r == "overconfident")
        n_under = sum(1 for r in result.regimes.values() if r == "underconfident")
        n_ok = sum(1 for r in result.regimes.values() if r == "well_calibrated")
        n_nodata = sum(1 for r in result.regimes.values() if r == "no_data")
        lines.append("")
        lines.append(
            f"  Regimes: {n_ok} well-calibrated, {n_over} overconfident, "
            f"{n_under} underconfident, {n_nodata} no-data"
        )

        return "\n".join(lines)


# -------------------------------------------------------------------
# Regime gate helper (for DirectionalStrategy integration)
# -------------------------------------------------------------------


def load_regime_map(path: str | Path) -> dict[str, str]:
    """Load regime map from a calibration audit JSON.

    Returns a mapping of bucket key → regime string.
    The DirectionalStrategy uses this to gate or scale signals
    that fall in overconfident/underconfident buckets.
    """
    result = CalibrationAuditResult.load(path)
    return result.regimes


def get_regime_for_prob(
    probability: float,
    regime_map: dict[str, str],
    n_bins: int = 10,
) -> str:
    """Look up the regime for a given probability.

    Args:
        probability: Model predicted probability (0-1).
        regime_map: Bucket key → regime string.
        n_bins: Number of bins that generated the regime map.

    Returns:
        "well_calibrated", "overconfident", or "underconfident".
    """
    bin_width = 1.0 / n_bins
    idx = min(int(probability / bin_width), n_bins - 1)
    lo = idx * bin_width
    hi = (idx + 1) * bin_width
    key = f"{lo:.2f}-{hi:.2f}"
    return regime_map.get(key, "well_calibrated")
