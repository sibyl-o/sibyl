"""Loader for the brms sector-pooled alpha posterior (workstream-4).

The R trainer (``bayesian/train_pooled_alpha.R``) fits a hierarchical
partial-pooling model — ``alpha_resid ~ 1 + (1|sector) + (1|sector:ticker)`` —
that shrinks noisy single-name idiosyncratic forward-alpha estimates toward
their sector mean, then exports per-ticker posterior ``mean``/``sd`` to JSON.
This loader replays that JSON in pure Python (no R at inference, ADR-008) and
exposes ``.get(ticker) -> (mean, confidence)`` for the value-portfolio rank-space
tilt (``value_portfolio._apply_pooled_alpha_tilt``).

``confidence`` is a ``[0, 1]`` credibility that the pooled alpha has a consistent
sign (``1 - exp(-|mean|/sd)``), so a WIDE or missing posterior yields ~0 →
zero tilt → v7 selection is unchanged. Fail-soft: a missing/corrupt artifact
loads as an empty posterior (every ``.get`` returns ``None``).
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

logger = logging.getLogger(__name__)


class PooledAlphaPosterior:
    """Per-ticker sector-pooled alpha posterior, keyed by ticker."""

    def __init__(self, by_ticker: dict[str, dict[str, float]]) -> None:
        self._by_ticker = by_ticker

    @classmethod
    def load(cls, path: str | Path) -> PooledAlphaPosterior:
        """Load the R-exported posterior JSON. Missing/corrupt → empty (no tilt)."""
        try:
            data = json.loads(Path(path).read_text())
        except Exception:  # noqa: BLE001 — missing artifact off-gmk is normal
            logger.info("pooled-alpha posterior unavailable at %s", path)
            return cls({})
        by_ticker: dict[str, dict[str, float]] = {}
        for ticker, v in (data.get("tickers") or {}).items():
            try:
                by_ticker[str(ticker)] = {"mean": float(v["mean"]), "sd": float(v["sd"])}
            except (KeyError, TypeError, ValueError):
                continue
        return cls(by_ticker)

    def get(self, ticker: str) -> tuple[float, float] | None:
        """``(posterior_mean, confidence)`` for a ticker, or ``None``.

        ``confidence ∈ [0, 1]`` rises as the posterior mean is far from 0 relative
        to its sd; a wide/degenerate posterior → ~0 → the tilt leaves the name's
        rank unchanged.
        """
        v = self._by_ticker.get(ticker)
        if v is None:
            return None
        mean, sd = v["mean"], v["sd"]
        if not (math.isfinite(mean) and math.isfinite(sd)) or sd <= 0:
            return None
        z = abs(mean) / sd
        confidence = 1.0 - math.exp(-z)
        return (mean, confidence)

    def __len__(self) -> int:
        return len(self._by_ticker)
