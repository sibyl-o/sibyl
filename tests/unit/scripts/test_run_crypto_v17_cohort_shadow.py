"""Tests for scripts/run_crypto_v17_cohort_shadow.py — graceful-skip
behavior when individual predictors fail to load.

The 2026-05-25 fix (#22 / PR 3 of todo-cleanup) changed the eager
list-comprehension load to a try/except loop that skips predictors
with missing artifacts and continues with whatever DOES load. The
v17 cohort training pipeline ships .pt weights without the sibling
config.json that SingleExpertPredictor.load() expects, so every
predictor in the cohort raises FileNotFoundError at construction
time. Before the fix this took down the whole systemd unit in a
Restart=always crash loop.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "run_crypto_v17_cohort_shadow.py"


@pytest.fixture(scope="module")
def script_module():
    """Load the script as a module so tests can call _build_daemon directly."""
    spec = importlib.util.spec_from_file_location("run_crypto_v17_cohort_shadow", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub_config(tmp_path, predictors_spec):
    """Build a minimal CohortShadowConfig stand-in. Real one loads from
    TOML and validates more than the test cares about; for the
    graceful-skip pattern we only need .predictors, .models_root,
    .interval to exist."""
    cfg = MagicMock()
    cfg.predictors = predictors_spec
    cfg.models_root = str(tmp_path / "models")
    cfg.interval = "1h"
    cfg.decisions_path = str(tmp_path / "validator_decisions.jsonl")
    cfg.cycle_seconds = 60
    return cfg


def test_build_daemon_skips_predictors_with_missing_artifacts(script_module, tmp_path):
    """All-fail case: every SingleExpertPredictor raises FileNotFoundError,
    _build_daemon still returns successfully with an empty predictors list."""
    predictors_spec = [
        {"model_id": "crypto_tft_v17", "architecture": "tft"},
        {"model_id": "crypto_mamba_v17", "architecture": "mamba"},
    ]

    # Patch the imports inside _build_daemon. The function imports
    # them lazily at call time so we can intercept at the module path.
    with patch.dict(sys.modules, {}, clear=False):
        with (
            patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowConfig") as MockCfg,
            patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowDaemon") as MockDaemon,
            patch("sibyl.domains.crypto.data.price_service.CryptoPriceService"),
            patch("sibyl.domains.crypto.data.store.CryptoDataStore"),
            patch("sibyl.domains.crypto.features.extractor.CryptoFeatureExtractor"),
            patch("sibyl.domains.crypto.parser.CryptoContractParser"),
            patch(
                "sibyl.domains.crypto.single_expert_predictor.SingleExpertPredictor",
                side_effect=FileNotFoundError("config.json missing"),
            ),
        ):
            MockCfg.from_toml.return_value = _stub_config(tmp_path, predictors_spec)

            daemon, cfg = script_module._build_daemon(Path(tmp_path / "config.toml"), tmp_path)

            # Construction succeeded
            assert daemon is not None
            assert cfg is not None
            # Daemon constructed with EMPTY predictors list — the unit
            # stays "active (running)" instead of crash-looping.
            _, daemon_kwargs = MockDaemon.call_args
            assert daemon_kwargs["predictors"] == []


def test_build_daemon_keeps_loadable_predictors_and_skips_broken_ones(script_module, tmp_path):
    """Mixed-success case: 1 predictor loads, 2 fail. Daemon built with
    just the loadable one. The cohort scoring runs against partial
    coverage — better than zero coverage during a training gap."""
    predictors_spec = [
        {"model_id": "crypto_tft_v17", "architecture": "tft"},
        {"model_id": "crypto_kan_v17", "architecture": "kan"},
        {"model_id": "crypto_mamba_v17", "architecture": "mamba"},
    ]

    # Mock predictor: succeed for kan, FileNotFoundError for tft + mamba.
    def _selective_predictor(*, model_id, architecture, **kwargs):
        if architecture == "kan":
            p = MagicMock()
            p.model_id = model_id
            return p
        raise FileNotFoundError(f"{model_id}/{architecture}/config.json")

    with (
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowConfig") as MockCfg,
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowDaemon") as MockDaemon,
        patch("sibyl.domains.crypto.data.price_service.CryptoPriceService"),
        patch("sibyl.domains.crypto.data.store.CryptoDataStore"),
        patch("sibyl.domains.crypto.features.extractor.CryptoFeatureExtractor"),
        patch("sibyl.domains.crypto.parser.CryptoContractParser"),
        patch(
            "sibyl.domains.crypto.single_expert_predictor.SingleExpertPredictor",
            side_effect=_selective_predictor,
        ),
    ):
        MockCfg.from_toml.return_value = _stub_config(tmp_path, predictors_spec)

        daemon, _ = script_module._build_daemon(Path(tmp_path / "config.toml"), tmp_path)

        _, daemon_kwargs = MockDaemon.call_args
        assert len(daemon_kwargs["predictors"]) == 1
        assert daemon_kwargs["predictors"][0].model_id == "crypto_kan_v17"


def test_build_daemon_keeps_all_predictors_when_all_load(script_module, tmp_path):
    """Happy path: all predictors load. Daemon built with the full set.
    Regression guard so the graceful-skip change doesn't accidentally
    drop predictors in the case the training pipeline IS healthy."""
    predictors_spec = [
        {"model_id": "crypto_tft_v17", "architecture": "tft"},
        {"model_id": "crypto_kan_v17", "architecture": "kan"},
    ]

    def _always_succeeds(*, model_id, architecture, **kwargs):
        p = MagicMock()
        p.model_id = model_id
        return p

    with (
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowConfig") as MockCfg,
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowDaemon") as MockDaemon,
        patch("sibyl.domains.crypto.data.price_service.CryptoPriceService"),
        patch("sibyl.domains.crypto.data.store.CryptoDataStore"),
        patch("sibyl.domains.crypto.features.extractor.CryptoFeatureExtractor"),
        patch("sibyl.domains.crypto.parser.CryptoContractParser"),
        patch(
            "sibyl.domains.crypto.single_expert_predictor.SingleExpertPredictor",
            side_effect=_always_succeeds,
        ),
    ):
        MockCfg.from_toml.return_value = _stub_config(tmp_path, predictors_spec)

        _, _ = script_module._build_daemon(Path(tmp_path / "config.toml"), tmp_path)

        _, daemon_kwargs = MockDaemon.call_args
        assert len(daemon_kwargs["predictors"]) == 2
        loaded_ids = sorted(p.model_id for p in daemon_kwargs["predictors"])
        assert loaded_ids == ["crypto_kan_v17", "crypto_tft_v17"]


def test_build_daemon_torn_checkpoint_degrades_loudly(script_module, tmp_path, caplog):
    """CKPT-FU-3: a CheckpointIntegrityError (torn weights/config pair, the
    #2101 mixed-write window made loud) on ONE arch must not take the other
    four down — skip it, keep the survivors, and log at ERROR with the
    stable "TORN CHECKPOINT" signature so log review pages it."""
    import logging

    from sibyl.atomic_io import CheckpointIntegrityError

    predictors_spec = [
        {"model_id": "crypto_tft_v17", "architecture": "tft"},
        {"model_id": "crypto_kan_v17", "architecture": "kan"},
    ]

    def _selective_predictor(*, model_id, architecture, **kwargs):
        if architecture == "kan":
            p = MagicMock()
            p.model_id = model_id
            return p
        raise CheckpointIntegrityError(
            f"{architecture} checkpoint: weights_sha256 mismatch (mixed-write window)"
        )

    with (
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowConfig") as MockCfg,
        patch("sibyl.domains.crypto.cohort_shadow_daemon.CohortShadowDaemon") as MockDaemon,
        patch("sibyl.domains.crypto.data.price_service.CryptoPriceService"),
        patch("sibyl.domains.crypto.data.store.CryptoDataStore"),
        patch("sibyl.domains.crypto.features.extractor.CryptoFeatureExtractor"),
        patch("sibyl.domains.crypto.parser.CryptoContractParser"),
        patch(
            "sibyl.domains.crypto.single_expert_predictor.SingleExpertPredictor",
            side_effect=_selective_predictor,
        ),
        caplog.at_level(
            logging.WARNING
        ),  # WARNING too — the no-duplicate-WARNING assertion must be falsifiable
    ):
        MockCfg.from_toml.return_value = _stub_config(tmp_path, predictors_spec)

        daemon, _cfg = script_module._build_daemon(Path(tmp_path / "config.toml"), tmp_path)

        assert daemon is not None
        _, daemon_kwargs = MockDaemon.call_args
        survivors = [p.model_id for p in daemon_kwargs["predictors"]]
        assert survivors == ["crypto_kan_v17"]
        torn = [r for r in caplog.records if "TORN CHECKPOINT" in r.getMessage()]
        assert len(torn) == 1 and torn[0].levelno == logging.ERROR
        # Severity contract (panel): the torn path pages via ERROR and must
        # never ALSO take the generic WARNING skip path (double-log = double
        # page rules; WARNING-only = no page at all).
        tft_warnings = [
            r for r in caplog.records if r.levelno == logging.WARNING and "tft" in r.getMessage()
        ]
        assert tft_warnings == []
