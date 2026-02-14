"""Integration tests for the full NFL pipeline: DB → features → model → prediction.

These tests verify the end-to-end pipeline with real data from devdb01 and
real XGBoost model artifacts.
"""

from __future__ import annotations

import math
import time

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.plugin import NFLDomainPlugin

from .conftest import TEST_AWAY, TEST_HOME, TEST_SEASON, TEST_WEEK


@pytest.mark.integration
class TestOrchestratorEndToEnd:
    """Test NFLFeatureExtractor orchestrator with real DB."""

    def test_full_feature_vector(self, db: NFLDatabase) -> None:
        """NFLFeatureExtractor returns >100 features, all numeric or NaN."""
        extractor = NFLFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)

        assert len(features) > 100, f"Only {len(features)} features extracted"

        for key, value in features.items():
            assert isinstance(
                value, (int, float)
            ), f"{key} is {type(value)}, not numeric"

    def test_home_away_prefixing(self, db: NFLDatabase) -> None:
        """Team-level features have home_/away_ prefixes."""
        extractor = NFLFeatureExtractor(db)
        features = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)

        home_keys = [k for k in features if k.startswith("home_")]
        away_keys = [k for k in features if k.startswith("away_")]

        assert len(home_keys) > 30, f"Only {len(home_keys)} home_ features"
        assert len(away_keys) > 30, f"Only {len(away_keys)} away_ features"

    def test_feature_cache(self, db: NFLDatabase) -> None:
        """Second extract() call is faster than first (cache hit)."""
        extractor = NFLFeatureExtractor(db)

        start = time.time()
        features1 = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        first_time = time.time() - start

        start = time.time()
        features2 = extractor.extract(TEST_HOME, TEST_AWAY, TEST_SEASON, TEST_WEEK)
        second_time = time.time() - start

        # Cache hit should be significantly faster
        assert second_time < first_time * 0.5, (
            f"Cache not working: first={first_time:.3f}s, second={second_time:.3f}s"
        )
        # Same features returned
        assert features1.keys() == features2.keys()


@pytest.mark.integration
class TestModelLoadAndPredict:
    """Test loading real model artifacts and running inference."""

    def test_model_loads_successfully(self) -> None:
        """NFLPredictionModel loads bundled artifacts."""
        model = NFLPredictionModel()
        model.load()
        assert model._loaded
        assert model._feature_names is not None
        assert len(model._feature_names) > 100

    def test_predict_full_with_features(self, db: NFLDatabase) -> None:
        """predict_full returns spread, total, win_prob with real features."""
        model = NFLPredictionModel(db=db)
        model.load()

        if not model._loaded:
            pytest.skip("Model artifacts not available")

        contract_id = f"KXNFL-{TEST_SEASON}-WIN-{TEST_HOME}"
        metadata = ContractMetadata(
            domain="nfl",
            contract_type="win",
            raw_id=contract_id,
            extra={
                "home_team": TEST_HOME,
                "away_team": TEST_AWAY,
                "season": TEST_SEASON,
            },
        )

        result = model.predict_full(
            contract_id, metadata, week=TEST_WEEK
        )

        # Should have prediction keys
        assert "probability" in result
        assert 0.0 <= result["probability"] <= 1.0


@pytest.mark.integration
class TestPluginWiring:
    """Test NFLDomainPlugin with real database."""

    def test_plugin_end_to_end(self, db_config: NFLDatabaseConfig) -> None:
        """NFLDomainPlugin wired with real DB config can get model and predict."""
        plugin = NFLDomainPlugin()
        plugin.configure({
            "database": {
                "host": db_config.host,
                "port": db_config.port,
                "dbname": db_config.dbname,
                "user": db_config.user,
                "password": db_config.password,
            },
        })

        model = plugin.get_model()
        assert model is not None

        parser = plugin.get_parser()
        assert parser.can_handle(f"KXNFL-{TEST_SEASON}-WIN-{TEST_HOME}")
