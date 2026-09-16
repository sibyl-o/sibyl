"""Frozen FeatureStore recipes are part of a sports model's serving contract."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.feature_store import FeatureStore, FeatureStoreConfig


@pytest.fixture
def store(tmp_path):
    return FeatureStore(FeatureStoreConfig(store_dir=str(tmp_path / "features")))


def register(store, name, formula, domain="nfl", tags=None):
    return store.register(
        name,
        pd.DataFrame({name: [0.0]}),
        domain=domain,
        description="offline parity fixture",
        tags=tags or ["adopted"],
        formula=formula,
    )


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_frozen_pointwise_formulas_match_batch_and_single_game(store, domain):
    from sibyl.domains.shared.sports_artifacts import inject_sports_features, materialize_features

    register(store, "strength", "ratio(home, away)", domain)
    register(store, "shifted", "strength + 2", domain)
    frame = pd.DataFrame({"home": [3.0, 7.0], "away": [2.0, 4.0]}, index=["g2", "g8"])
    trained, recipes = inject_sports_features(frame, domain=domain, store=store)
    assert list(trained.columns) == ["home", "away", "strength", "shifted"]
    register(store, "strength", "home * 100", domain)
    artifact = {"adopted_features": json.loads(json.dumps(recipes))}
    for game_id, row in frame.iterrows():
        served = materialize_features(row.to_dict(), ["shifted"], artifact)
        assert served["shifted"] == pytest.approx(trained.loc[game_id, "shifted"])
    assert recipes[0]["version"] == 1


@pytest.mark.parametrize(
    "formula",
    ["rolling_mean(home, 2)", "pct_change(home, 1)", "z_score(home, 2)", "clip(home, away, 10)"],
)
def test_formulas_with_no_single_game_contract_are_not_trained(store, formula):
    from sibyl.domains.shared.sports_artifacts import inject_sports_features

    register(store, "unsupported", formula)
    out, recipes = inject_sports_features(
        pd.DataFrame({"home": [1.0, 3.0], "away": [1.0, 2.0]}), domain="nfl", store=store
    )
    assert "unsupported" not in out
    assert recipes == []


def test_latest_definition_is_pinned_and_deprecated_latest_does_not_resurrect(store):
    from sibyl.domains.shared.sports_artifacts import inject_sports_features

    register(store, "a", "home + 1")
    register(store, "a", "home + 2")
    register(store, "dead", "home + 1")
    register(store, "dead", "home + 3", tags=["adopted", "deprecated"])
    out, recipes = inject_sports_features(pd.DataFrame({"home": [3.0]}), domain="nfl", store=store)
    assert out.a.iloc[0] == 5.0
    assert recipes[0]["version"] == 2
    assert "dead" not in out


def test_missing_trained_definition_refuses_even_below_starvation_threshold():
    from sibyl.domains.shared.sports_artifacts import materialize_features

    with pytest.raises(ValueError, match="missing.*adopted"):
        materialize_features({"a": 1.0, "b": 2.0, "c": 3.0}, ["a", "b", "c", "adopted"], None)


def test_nullable_present_features_remain_missing_values():
    from sibyl.domains.shared.sports_artifacts import materialize_features

    result = materialize_features({"a": None, "b": np.nan}, ["a", "b"], None)
    assert result["a"] is None
    assert np.isnan(result["b"])
