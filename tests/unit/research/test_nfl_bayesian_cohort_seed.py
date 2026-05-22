"""Tests for NFL Bayesian cohort substrate (S4 / task #35).

Confirms:
  * The seeded tournament state includes `nfl_bayesian` as an active
    challenger with the correct model_id_filter.
  * NFLBayesianExpert loads from models/nfl_bayesian_v1/bayesian/posterior.json
    via TabularSingleExpertPredictor (the cohort-shadow loader path).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
TOURNAMENT_STATE = REPO_ROOT / "data" / "research" / "tournament_state_nfl.json"
POSTERIOR = REPO_ROOT / "models" / "nfl_bayesian_v1" / "bayesian" / "posterior.json"


def test_tournament_state_contains_nfl_bayesian() -> None:
    """The seed script (scripts/seed_nfl_cohort.py) registered nfl_bayesian."""
    assert TOURNAMENT_STATE.is_file(), (
        f"tournament state missing — run `uv run python scripts/seed_nfl_cohort.py`. "
        f"Path: {TOURNAMENT_STATE}"
    )
    state = json.loads(TOURNAMENT_STATE.read_text())
    challengers = state.get("challengers") or {}
    assert "nfl_bayesian" in challengers, (
        f"nfl_bayesian missing from tournament state. Active challengers: "
        f"{list(challengers.keys())}"
    )
    entry = challengers["nfl_bayesian"]
    assert entry.get("active") is True
    assert entry.get("model_id_filter") == "nfl_bayesian"
    assert entry.get("parent_model_id") == "nfl_v3"


def test_tournament_state_contains_xgb_cohort_members() -> None:
    """nfl_v3 + nfl_v4 round out the cohort alongside nfl_bayesian."""
    state = json.loads(TOURNAMENT_STATE.read_text())
    challengers = state.get("challengers") or {}
    assert "nfl_v3" in challengers
    assert "nfl_v4" in challengers


def test_posterior_artifact_present() -> None:
    """nfl_bayesian needs its brms posterior artifact for inference."""
    assert POSTERIOR.is_file(), (
        f"posterior artifact missing at {POSTERIOR} — re-train via "
        f"src/sibyl/domains/nfl/bayesian/train_nfl.R if needed."
    )
    payload = json.loads(POSTERIOR.read_text())
    # Sanity: posterior should have at least one of the expected fields.
    keys = set(payload.keys())
    assert keys, "posterior.json is empty"


def test_bayesian_predictor_loads_via_tabular_single_expert() -> None:
    """End-to-end loader check: TabularSingleExpertPredictor + NFLBayesianExpert
    successfully constructs against the shipped artifact. Proves the
    cohort-shadow loader path works without needing live game data."""
    pytest.importorskip("pandas")
    from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert
    from sibyl.domains.shared.tabular_single_expert import TabularSingleExpertPredictor

    predictor = TabularSingleExpertPredictor(
        model_id="nfl_bayesian_v1",
        domain="nfl",
        models_root=str(REPO_ROOT / "models"),
        model_kind="bayesian",
        bayesian_loader_cls=NFLBayesianExpert,
    )
    assert predictor.architecture == "bayesian"
    assert predictor.model_id == "nfl_bayesian_v1"
    # Loader returned a non-None model instance
    assert predictor._model is not None
