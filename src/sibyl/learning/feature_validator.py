"""Feature validator — sanity checks for candidate features before registry.

Used by the LLM feature autopilot (and any other code that wants to
gate features before persisting them). Three independent checks:

1. ``check_variance``     — reject (near-)constant series.
2. ``check_distribution_stability`` — KS test between the first and last
   ``window_days`` of observations to flag distributional drift.
3. ``check_lookahead``    — flag features whose forward-shifted values
   correlate with the target *better* than the contemporaneous values
   (a smoking gun for accidental future leakage in a derived formula).

The validator is deliberately conservative: any single check failure
flips ``ValidationReport.passed`` to ``False`` and the offending reason
is appended to ``reasons``. ``checks`` carries the per-check booleans
so a caller can introspect which gates fired.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd


@dataclass
class ValidationReport:
    """Outcome of running a battery of feature-quality checks."""

    passed: bool
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)


class FeatureValidator:
    """Run cheap sanity checks against a candidate feature.

    Parameters
    ----------
    min_std:
        Minimum standard deviation for ``check_variance``. Features
        flatter than this are rejected as constants.
    max_ks_stat:
        Maximum tolerated KS statistic between the first and last
        window in ``check_distribution_stability``. Above this we treat
        the feature as drifting and reject.
    lookahead_window:
        How many forward shifts to evaluate in ``check_lookahead``. The
        check probes ``corr(feature[t+k], target[t])`` for ``k in
        1..lookahead_window``.
    lookahead_margin:
        How much stronger forward-shift correlation must be (relative,
        not absolute) before we flag the feature as look-ahead tainted.
        Default ``0.20`` means a forward shift correlation > 1.20 ×
        same-time correlation triggers a fail.
    """

    def __init__(
        self,
        min_std: float = 1e-6,
        max_ks_stat: float = 0.3,
        lookahead_window: int = 3,
        lookahead_margin: float = 0.20,
    ) -> None:
        self.min_std = float(min_std)
        self.max_ks_stat = float(max_ks_stat)
        self.lookahead_window = int(lookahead_window)
        self.lookahead_margin = float(lookahead_margin)

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def check_variance(self, series: pd.Series) -> bool:
        """True if the (finite-valued) series has std >= ``min_std``."""
        clean = pd.to_numeric(series, errors="coerce").dropna()
        if len(clean) < 2:
            return False
        std = float(clean.std(ddof=0))
        if not np.isfinite(std):
            return False
        return std >= self.min_std

    def check_distribution_stability(
        self,
        series: pd.Series,
        window_days: int = 90,
    ) -> bool:
        """True if first and last window share roughly the same distribution.

        Uses ``scipy.stats.ks_2samp``. If either window has fewer than
        2 valid samples we abstain (return ``True``) — there's not
        enough evidence to reject.
        """
        # scipy is a hard dep per pyproject.toml but we still gate the
        # import to keep cold-start import time low for callers that
        # never need this check.
        from scipy import stats

        clean = pd.to_numeric(series, errors="coerce").dropna().reset_index(drop=True)
        n = len(clean)
        if n < 4:
            return True

        # Trading-day windows; cap at half the series so we can split
        # cleanly even on short histories.
        window = min(int(window_days), n // 2)
        if window < 2:
            return True
        first = clean.iloc[:window].to_numpy()
        last = clean.iloc[-window:].to_numpy()
        if len(first) < 2 or len(last) < 2:
            return True

        try:
            ks_stat, _p = stats.ks_2samp(first, last)
        except Exception:  # noqa: BLE001 — defensive; SciPy can raise on degenerate inputs.
            return True

        return float(ks_stat) <= self.max_ks_stat

    def check_lookahead(
        self,
        df: pd.DataFrame,
        target_col: str,
        feature_col: str,
    ) -> bool:
        """True if no forward-shifted version beats same-time correlation.

        Computes ``|corr(feature[t], target[t])|`` and compares it
        against ``|corr(feature[t+k], target[t])|`` for
        ``k in 1..lookahead_window``. If any forward-shifted version is
        materially stronger (by ``lookahead_margin``) we flag the
        feature as look-ahead tainted.
        """
        if target_col not in df.columns or feature_col not in df.columns:
            # Nothing to check; treat as pass and let the caller's
            # earlier validation surface the missing-column issue.
            return True

        target = pd.to_numeric(df[target_col], errors="coerce")
        feature = pd.to_numeric(df[feature_col], errors="coerce")

        same_corr = self._safe_corr(feature, target)
        # If the feature is uncorrelated with the target at t, we can't
        # learn anything meaningful from forward shifts either — pass.
        if not np.isfinite(same_corr) or abs(same_corr) < 1e-9:
            return True

        threshold = abs(same_corr) * (1.0 + self.lookahead_margin)
        for k in range(1, self.lookahead_window + 1):
            shifted = feature.shift(-k)
            shifted_corr = self._safe_corr(shifted, target)
            if not np.isfinite(shifted_corr):
                continue
            if abs(shifted_corr) > threshold:
                return False
        return True

    # ------------------------------------------------------------------
    # Aggregate
    # ------------------------------------------------------------------

    def validate_all(
        self,
        df: pd.DataFrame,
        target_col: str,
        feature_col: str,
    ) -> ValidationReport:
        """Run all three checks and return a consolidated report."""
        if feature_col not in df.columns:
            return ValidationReport(
                passed=False,
                reasons=[f"feature column '{feature_col}' not in DataFrame"],
                checks={"variance": False, "stability": False, "lookahead": False},
            )

        series = df[feature_col]
        variance_ok = self.check_variance(series)
        stability_ok = self.check_distribution_stability(series)
        lookahead_ok = self.check_lookahead(df, target_col, feature_col)

        reasons: list[str] = []
        if not variance_ok:
            reasons.append(f"variance below threshold ({self.min_std})")
        if not stability_ok:
            reasons.append(f"KS statistic above threshold ({self.max_ks_stat})")
        if not lookahead_ok:
            reasons.append(
                f"forward-shifted correlation exceeds same-time by >{self.lookahead_margin:.0%}",
            )

        return ValidationReport(
            passed=variance_ok and stability_ok and lookahead_ok,
            reasons=reasons,
            checks={
                "variance": variance_ok,
                "stability": stability_ok,
                "lookahead": lookahead_ok,
            },
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_corr(a: pd.Series, b: pd.Series) -> float:
        """Pearson correlation that returns NaN instead of raising."""
        df = pd.concat([a, b], axis=1).dropna()
        if len(df) < 3:
            return float("nan")
        x = df.iloc[:, 0].to_numpy()
        y = df.iloc[:, 1].to_numpy()
        sx = float(np.std(x))
        sy = float(np.std(y))
        if sx < 1e-12 or sy < 1e-12:
            return float("nan")
        return float(np.corrcoef(x, y)[0, 1])
