"""Load-time MCMC convergence-diagnostic warnings (roadmap B0).

The load-time Rhat check was tightened from >1.05 to >1.01 (matching the
export-side gate `converged = max_rhat <= 1.01`) and now names the offending
parameter when the artifact records it. It stays a structured WARNING, not a
hard load gate, so a marginal posterior surfaces without taking a domain
offline.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

from sibyl.learning.bayesian_expert import BayesianExpert

_LOGGER = "sibyl.learning.bayesian_expert"


def _expert_with_diagnostics(diagnostics: dict) -> BayesianExpert:
    rng = np.random.default_rng(0)
    return BayesianExpert(
        model_type="t",
        domain="test",
        n_draws=20,
        feature_names=["a", "b"],
        intercept_draws=rng.normal(0, 0.5, size=20),
        coef_draws=rng.normal(0, 1.0, size=(20, 2)),
        diagnostics=diagnostics,
    )


def test_rhat_above_1_01_warns_with_param(tmp_path: Path, caplog) -> None:
    expert = _expert_with_diagnostics({"rhat_max": 1.03, "rhat_max_param": "beta[2]"})
    expert.save(tmp_path / "m")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        BayesianExpert.load(tmp_path / "m")
    msgs = [r.getMessage() for r in caplog.records]
    assert any("Rhat" in m and "1.0300" in m and "beta[2]" in m for m in msgs), msgs


def test_rhat_at_1_005_is_silent(tmp_path: Path, caplog) -> None:
    # 1.005 is below the 1.01 threshold (and below the old 1.05) — no warning.
    expert = _expert_with_diagnostics({"rhat_max": 1.005, "ess_bulk_min": 800})
    expert.save(tmp_path / "m")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        BayesianExpert.load(tmp_path / "m")
    assert not any("Rhat" in r.getMessage() for r in caplog.records)


def test_rhat_1_02_warns_even_though_below_old_1_05(tmp_path: Path, caplog) -> None:
    # The whole point of the tightening: 1.02 was silent under the old 1.05
    # threshold and now surfaces.
    expert = _expert_with_diagnostics({"rhat_max": 1.02})
    expert.save(tmp_path / "m")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        BayesianExpert.load(tmp_path / "m")
    assert any("Rhat" in r.getMessage() and "1.0200" in r.getMessage() for r in caplog.records)
