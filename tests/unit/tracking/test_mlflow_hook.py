"""Tests for sibyl.tracking.mlflow_hook.

Uses mlflow's local SQLite backend so the tests are hermetic. The whole
suite is skipped if mlflow is not importable (``pytest.importorskip``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

mlflow = pytest.importorskip("mlflow")  # noqa: F841 — importorskip side effect

from sibyl.tracking import log_walkforward_run  # noqa: E402


@pytest.fixture
def tracking_uri(tmp_path: Path) -> str:
    """SQLite backend for mlflow; unique per test via tmp_path."""
    db = tmp_path / "mlruns.db"
    return f"sqlite:///{db}"


def _payload(model_id: str, ic: float, sharpe: float, hit: float) -> dict:
    return {
        "model_id": model_id,
        "metrics": {"ic": ic, "sharpe": sharpe, "hit_rate": hit},
        "config": {"model_id": model_id, "n_features": 97},
    }


def test_log_walkforward_run_promote(tracking_uri: str) -> None:
    """A promotion run returns a non-empty run_id and logs metrics+tags."""
    import mlflow as _mlflow
    from mlflow.tracking import MlflowClient

    run_id = log_walkforward_run(
        domain="crypto",
        candidate=_payload("crypto_v17", ic=0.12, sharpe=1.4, hit=0.58),
        production=_payload("crypto_v16b", ic=0.10, sharpe=1.2, hit=0.55),
        decision="promoted_to_shadow",
        promoted_to="shadow_production",
        tracking_uri=tracking_uri,
    )
    assert run_id, "expected a non-empty run_id"

    _mlflow.set_tracking_uri(tracking_uri)
    client = MlflowClient()
    run = client.get_run(run_id)

    # Tags carry the decision + promotion target.
    assert run.data.tags.get("decision") == "promoted_to_shadow"
    assert run.data.tags.get("promoted_to") == "shadow_production"
    assert run.data.tags.get("domain") == "crypto"

    # Params include model ids + config hash.
    params = run.data.params
    assert params.get("candidate_model_id") == "crypto_v17"
    assert params.get("production_model_id") == "crypto_v16b"
    assert params.get("domain") == "crypto"
    assert params.get("config_hash"), "config_hash should be populated"

    # Metrics: candidate_* and production_* plus deltas.
    metrics = run.data.metrics
    assert metrics["candidate_ic"] == pytest.approx(0.12)
    assert metrics["candidate_sharpe"] == pytest.approx(1.4)
    assert metrics["candidate_hit_rate"] == pytest.approx(0.58)
    assert metrics["production_ic"] == pytest.approx(0.10)
    assert metrics["production_sharpe"] == pytest.approx(1.2)
    assert metrics["production_hit_rate"] == pytest.approx(0.55)
    assert metrics["IC_delta"] == pytest.approx(0.02, abs=1e-6)
    assert metrics["Sharpe_delta"] == pytest.approx(0.2, abs=1e-6)
    assert metrics["hit_rate_delta"] == pytest.approx(0.03, abs=1e-6)


def test_log_walkforward_run_rejected(tracking_uri: str) -> None:
    """A rejected run still logs, with decision=rejected and promoted_to=none."""
    run_id = log_walkforward_run(
        domain="equities",
        candidate=_payload("equities_v9", ic=0.09, sharpe=0.8, hit=0.51),
        production=_payload("equities_v7", ic=0.139, sharpe=1.1, hit=0.55),
        decision="rejected",
        promoted_to=None,
        tracking_uri=tracking_uri,
    )
    assert run_id

    import mlflow as _mlflow
    from mlflow.tracking import MlflowClient

    _mlflow.set_tracking_uri(tracking_uri)
    run = MlflowClient().get_run(run_id)
    assert run.data.tags.get("decision") == "rejected"
    assert run.data.tags.get("promoted_to") == "none"
    # Delta reflects regression.
    assert run.data.metrics["IC_delta"] == pytest.approx(0.09 - 0.139, abs=1e-6)


def test_log_walkforward_run_missing_production_metrics(tracking_uri: str) -> None:
    """When prod is empty (first deploy), metrics log only candidate side."""
    run_id = log_walkforward_run(
        domain="nhl",
        candidate=_payload("nhl_v1", ic=0.08, sharpe=0.9, hit=0.54),
        production={"model_id": "", "metrics": {}},
        decision="promoted_to_production",
        promoted_to="production",
        tracking_uri=tracking_uri,
    )
    assert run_id

    import mlflow as _mlflow
    from mlflow.tracking import MlflowClient

    _mlflow.set_tracking_uri(tracking_uri)
    run = MlflowClient().get_run(run_id)
    metrics = run.data.metrics
    assert "candidate_ic" in metrics
    # No prod metrics → no deltas.
    assert "IC_delta" not in metrics
    assert "Sharpe_delta" not in metrics
    assert "production_ic" not in metrics


def test_log_walkforward_run_missing_mlflow(monkeypatch, tracking_uri: str) -> None:
    """If mlflow import fails, the hook is a no-op returning ''."""
    import sibyl.tracking.mlflow_hook as hook

    # Reset warned-once guard so we can re-trip it.
    monkeypatch.setattr(hook, "_MISSING_MLFLOW_WARNED", False)

    # Simulate an ImportError path.
    def _raise(*_a, **_k):  # noqa: ANN001
        raise ImportError("no mlflow in this env")

    monkeypatch.setattr(hook, "_load_mlflow", lambda: None)

    run_id = hook.log_walkforward_run(
        domain="crypto",
        candidate=_payload("crypto_v18", 0.1, 1.0, 0.5),
        production=_payload("crypto_v17", 0.1, 1.0, 0.5),
        decision="rejected",
        promoted_to=None,
        tracking_uri=tracking_uri,
    )
    assert run_id == ""


def test_log_walkforward_run_swallows_internal_errors(
    monkeypatch, tracking_uri: str
) -> None:
    """Any exception inside the hook returns '' instead of raising."""
    import sibyl.tracking.mlflow_hook as hook

    class _Broken:
        def set_tracking_uri(self, *_a, **_k):  # noqa: ANN001
            raise RuntimeError("boom")

        def set_experiment(self, *_a, **_k):  # noqa: ANN001
            raise RuntimeError("boom")

    monkeypatch.setattr(hook, "_load_mlflow", lambda: _Broken())

    run_id = hook.log_walkforward_run(
        domain="crypto",
        candidate=_payload("crypto_v18", 0.1, 1.0, 0.5),
        production=_payload("crypto_v17", 0.1, 1.0, 0.5),
        decision="rejected",
        promoted_to=None,
        tracking_uri=tracking_uri,
    )
    assert run_id == ""


def test_config_hash_stable_across_calls() -> None:
    """_config_hash is deterministic for the same candidate."""
    from sibyl.tracking.mlflow_hook import _config_hash

    cand = _payload("crypto_v17", 0.1, 1.0, 0.5)
    assert _config_hash(cand) == _config_hash(cand)
    # A different model_id shifts the hash.
    assert _config_hash(cand) != _config_hash(_payload("crypto_v18", 0.1, 1.0, 0.5))
