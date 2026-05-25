"""Tests for `/api/portal/crypto-experts` (Batch 3f).

Surfaces per-expert state for the v17 crypto cohort. Aggregates three
sources (registry / tournament state / validator outcomes); each
sub-source must soft-fail to empty fields so the cohort always
renders.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "research").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


def _write_registry(project_root: Path, entries: dict) -> None:
    (project_root / "models" / "registry.json").write_text(json.dumps(entries))


_COHORT_REGISTRY = {
    "crypto_tft_v17": {
        "domain": "crypto",
        "status": "experimental",
        "trained_at": "2026-05-23T01:55:20Z",
        "n_features": 214,
        "metrics": {"brier": 0.108, "auc": 0.93, "accuracy": 0.84},
    },
    "crypto_mamba_v17": {
        "domain": "crypto",
        "status": "experimental",
        "trained_at": "2026-05-23T02:10:00Z",
        "n_features": 214,
        "metrics": {"brier": 0.111, "auc": 0.92, "accuracy": 0.83},
    },
    "crypto_v16b": {
        "domain": "crypto",
        "status": "production",
        "trained_at": "2026-04-15T10:00:00Z",
        "n_features": 170,
        "metrics": {"brier": 0.099, "auc": 0.95, "accuracy": 0.85},
    },
    # Sentinel — must NOT appear in cohort output (no _v17 suffix
    # and not v16b).
    "equities_v7": {
        "domain": "equities",
        "status": "production",
        "trained_at": "2026-05-10T00:00:00Z",
    },
    # Sentinel — "crypto_v17" itself is the ensemble pointer, not a
    # cohort member, and is excluded by the filter.
    "crypto_v17": {
        "domain": "crypto",
        "status": "experimental",
        "trained_at": "2026-05-23T03:00:00Z",
    },
}


# ───────────────────── registry path ──────────────────────


class TestRegistryRead:
    def test_status_when_registry_missing(self, client) -> None:
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        assert body["status"] == "registry_missing"
        assert body["experts"] == []

    def test_cohort_filter_keeps_v17_and_v16b(self, client, project_root: Path) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        assert body["status"] == "ok"
        ids = {e["model_id"] for e in body["experts"]}
        # Cohort: 2 v17 architectures + v16b baseline. Equities ignored.
        # `crypto_v17` (ensemble pointer) excluded by the filter.
        assert ids == {"crypto_tft_v17", "crypto_mamba_v17", "crypto_v16b"}

    def test_architecture_extracted_from_model_id(self, client, project_root: Path) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        archs = {e["model_id"]: e["architecture"] for e in body["experts"]}
        assert archs["crypto_tft_v17"] == "tft"
        assert archs["crypto_mamba_v17"] == "mamba"
        # v16b baseline: not _v17 → reports xgboost (per the heuristic).
        assert archs["crypto_v16b"] == "xgboost"

    def test_val_metrics_surfaced(self, client, project_root: Path) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        tft = next(e for e in body["experts"] if e["model_id"] == "crypto_tft_v17")
        assert tft["val_brier"] == pytest.approx(0.108)
        assert tft["val_auc"] == pytest.approx(0.93)
        assert tft["val_accuracy"] == pytest.approx(0.84)


# ───────────────────── tournament path ──────────────────────


class TestTournamentMerge:
    def test_tournament_metrics_populate_when_state_file_present(
        self, client, project_root: Path
    ) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        (project_root / "data" / "research" / "tournament_state_crypto.json").write_text(
            json.dumps(
                {
                    "leaderboard": [
                        {
                            "challenger_name": "crypto_tft_v17",
                            "mean_ic": 0.123,
                            "last_ic": 0.131,
                            "consecutive_lead_rounds": 3,
                            "n_rounds": 12,
                        }
                    ]
                }
            )
        )
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        assert body["tournament_populated"] is True
        tft = next(e for e in body["experts"] if e["model_id"] == "crypto_tft_v17")
        assert tft["tournament_mean_ic"] == pytest.approx(0.123)
        assert tft["tournament_last_ic"] == pytest.approx(0.131)
        assert tft["tournament_consecutive_lead_rounds"] == 3
        # Experts without a leaderboard entry still appear.
        mamba = next(e for e in body["experts"] if e["model_id"] == "crypto_mamba_v17")
        assert mamba["tournament_mean_ic"] is None

    def test_corrupt_tournament_state_falls_through(self, client, project_root: Path) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        (project_root / "data" / "research" / "tournament_state_crypto.json").write_text("not json")
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        # Endpoint must not raise — cohort still rendered, tournament
        # fields just empty.
        assert body["status"] == "ok"
        assert body["tournament_populated"] is False


# ───────────────────── signal path ──────────────────────


class TestSignalMerge:
    def test_last_signal_direction_from_validator_outcomes(
        self, client, project_root: Path
    ) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        # Two rows for crypto_tft_v17; the second (newer at end of file)
        # is the one that should win because reverse-iteration takes
        # the last entry first.
        rows = [
            json.dumps(
                {
                    "model_id": "crypto_tft_v17",
                    "signal_predicted_prob": 0.30,
                    "settled_at": "2026-05-24T12:00:00Z",
                }
            ),
            json.dumps(
                {
                    "model_id": "crypto_tft_v17",
                    "signal_predicted_prob": 0.72,
                    "settled_at": "2026-05-25T08:00:00Z",
                }
            ),
        ]
        (project_root / "data" / "validator_outcomes.jsonl").write_text("\n".join(rows) + "\n")
        resp = client.get("/api/portal/crypto-experts")
        body = resp.json()
        assert body["signals_populated"] is True
        tft = next(e for e in body["experts"] if e["model_id"] == "crypto_tft_v17")
        assert tft["last_signal_direction"] == "long"  # 0.72 > 0.55
        assert tft["last_signal_prob"] == pytest.approx(0.72)
        assert tft["last_signal_at"] == "2026-05-25T08:00:00Z"

    @pytest.mark.parametrize(
        "prob, expected",
        [
            (0.30, "short"),
            (0.50, "neutral"),
            (0.55, "neutral"),
            (0.60, "long"),
        ],
    )
    def test_direction_thresholds(
        self, client, project_root: Path, prob: float, expected: str
    ) -> None:
        _write_registry(project_root, _COHORT_REGISTRY)
        (project_root / "data" / "validator_outcomes.jsonl").write_text(
            json.dumps({"model_id": "crypto_mamba_v17", "signal_predicted_prob": prob}) + "\n"
        )
        resp = client.get("/api/portal/crypto-experts")
        mamba = next(e for e in resp.json()["experts"] if e["model_id"] == "crypto_mamba_v17")
        assert mamba["last_signal_direction"] == expected
