"""Tests for the walk-forward retraining autopilot."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.autopilot.retrain_loop import (
    AutopilotConfig,
    _append_audit,
    _shadow_age_weeks,
    canary_check,
    run_once,
)
from sibyl.models.registry import ModelEntry, ModelRegistry

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_registry(tmp_path: Path) -> ModelRegistry:
    """Fresh JSON-backed registry in a tmp dir."""
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit_trail.jsonl"


def _entry(
    model_id: str,
    domain: str,
    version: int,
    path: Path,
    *,
    status: str = "experimental",
    registered_at: str | None = None,
    metrics: dict | None = None,
) -> ModelEntry:
    path.mkdir(parents=True, exist_ok=True)
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=version,
        path=str(path),
        status=status,
        trained_at=registered_at or datetime.now(UTC).isoformat(),
        registered_at=registered_at or datetime.now(UTC).isoformat(),
        n_features=10,
        metrics=metrics or {},
    )


def _make_completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["uv", "run", "sibyl", "train"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_run_once_no_production_promotes_candidate_directly(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """No existing production → candidate is registered as production."""

    # Fake trainer: just register a new model into the registry.
    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        new_entry = _entry("crypto_v99", "crypto", 99, tmp_path / "crypto_v99")
        tmp_registry.register(new_entry)
        return _make_completed(returncode=0, stdout="crypto_v99 trained OK")

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_production"
    assert outcome.candidate_model_id == "crypto_v99"
    # Registry mutation: candidate is now production.
    assert tmp_registry.get_production("crypto").model_id == "crypto_v99"
    # Audit trail has one entry.
    assert audit_path.exists()


def test_run_once_dry_run_does_not_mutate_registry(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """dry_run=True skips all registry mutations but still logs outcome."""
    # Start with an existing production.
    prod = _entry(
        "crypto_v1",
        "crypto",
        1,
        tmp_path / "crypto_v1",
        status="production",
        metrics={"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
    )
    tmp_registry.register(prod)

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 done")

    # Candidate wins — but dry_run → no promote.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},  # prod
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60},  # cand
        ]
    )

    cfg = AutopilotConfig(dry_run=True, audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "promoted_to_shadow"
    # Registry was NOT mutated — candidate stays experimental.
    cand = tmp_registry.get("crypto_v2")
    assert cand is not None
    assert cand.status == "experimental"
    assert tmp_registry.get_shadow_production("crypto") is None


def test_run_once_train_failed_records_outcome(
    tmp_registry: ModelRegistry, audit_path: Path
) -> None:
    """Subprocess non-zero rc → outcome='train_failed'."""

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        return _make_completed(returncode=1, stderr="BOOM")

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once("crypto", cfg, tmp_registry, train_runner=fake_runner)
    assert outcome.decision == "train_failed"
    assert "rc=1" in outcome.reason
    assert audit_path.exists()
    lines = [json.loads(ln) for ln in audit_path.read_text().splitlines()]
    assert lines[-1]["decision"] == "train_failed"


def test_run_once_promotes_winning_candidate_to_shadow(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Candidate beats production → shadow_production; deprecated on loss."""
    tmp_registry.register(
        _entry(
            "crypto_v1",
            "crypto",
            1,
            tmp_path / "crypto_v1",
            status="production",
        )
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 shipped")

    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60},
        ]
    )

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "promoted_to_shadow"
    assert tmp_registry.get_shadow_production("crypto").model_id == "crypto_v2"
    # Original production still production.
    assert tmp_registry.get_production("crypto").model_id == "crypto_v1"


def test_run_once_rejects_losing_candidate_and_deprecates(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    tmp_registry.register(
        _entry(
            "crypto_v1",
            "crypto",
            1,
            tmp_path / "crypto_v1",
            status="production",
        )
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # Candidate regresses on all metrics.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
            {"ic": 0.08, "sharpe": 0.7, "hit_rate": 0.50},
        ]
    )

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "rejected"
    cand = tmp_registry.get("crypto_v2")
    assert cand is not None
    assert cand.status == "deprecated"


def test_audit_trail_is_appended_per_call(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Multiple run_once invocations each write one JSONL line."""

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        # Each call registers a fresh candidate (new version).
        existing = [e for e in tmp_registry.list_all(domain="crypto")]
        v = len(existing) + 1
        tmp_registry.register(_entry(f"crypto_v{v}", "crypto", v, tmp_path / f"crypto_v{v}"))
        return _make_completed(returncode=0, stdout=f"crypto_v{v} ok")

    cfg = AutopilotConfig(audit_path=str(audit_path))
    run_once("crypto", cfg, tmp_registry, train_runner=fake_runner)
    run_once("crypto", cfg, tmp_registry, train_runner=fake_runner)

    lines = audit_path.read_text().splitlines()
    assert len(lines) == 2
    events = [json.loads(ln) for ln in lines]
    assert all(e["event"] == "autopilot_retrain" for e in events)


def test_canary_check_no_shadow(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    tmp_registry.register(_entry("eq_v7", "equities", 7, tmp_path / "eq_v7", status="production"))
    cfg = AutopilotConfig(audit_path=str(audit_path))
    result = canary_check("equities", cfg, tmp_registry)
    assert result["decision"] == "no_shadow"


def test_canary_check_promotes_after_min_weeks(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Shadow aged past min_shadow_weeks and beating prod metric → promoted."""
    old_ts = (datetime.now(UTC) - timedelta(days=5 * 7)).isoformat()

    tmp_registry.register(
        _entry(
            "eq_v7",
            "equities",
            7,
            tmp_path / "eq_v7",
            status="production",
            metrics={"ic": 0.1},
        )
    )
    tmp_registry.register(
        _entry(
            "eq_v8c",
            "equities",
            8,
            tmp_path / "eq_v8c",
            status="shadow_production",
            registered_at=old_ts,
            metrics={"ic": 0.12},
        )
    )

    cfg = AutopilotConfig(min_shadow_weeks=4, canary_metric="ic", audit_path=str(audit_path))

    def lookup(domain, model_id, metric):  # noqa: ANN001
        e = tmp_registry.get(model_id)
        return e.metrics.get(metric) if e else None

    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
    )
    assert result["decision"] == "promoted"
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"


def test_canary_check_holds_if_too_young(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Shadow < min_shadow_weeks old → hold."""
    young = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    tmp_registry.register(_entry("eq_v7", "equities", 7, tmp_path / "eq_v7", status="production"))
    tmp_registry.register(
        _entry(
            "eq_v8c",
            "equities",
            8,
            tmp_path / "eq_v8c",
            status="shadow_production",
            registered_at=young,
        )
    )
    cfg = AutopilotConfig(min_shadow_weeks=4, audit_path=str(audit_path))
    result = canary_check("equities", cfg, tmp_registry, metric_lookup=lambda *a: 0.1)
    assert result["decision"] == "hold"
    assert "only" in result["reason"]


def test_canary_check_holds_when_shadow_loses(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    old_ts = (datetime.now(UTC) - timedelta(days=8 * 7)).isoformat()
    tmp_registry.register(_entry("eq_v7", "equities", 7, tmp_path / "eq_v7", status="production"))
    tmp_registry.register(
        _entry(
            "eq_v8c",
            "equities",
            8,
            tmp_path / "eq_v8c",
            status="shadow_production",
            registered_at=old_ts,
        )
    )
    cfg = AutopilotConfig(min_shadow_weeks=4, canary_metric="ic", audit_path=str(audit_path))

    def lookup(domain, model_id, metric):  # noqa: ANN001
        # Shadow loses to prod on the canary metric.
        return 0.08 if model_id == "eq_v8c" else 0.1

    result = canary_check("equities", cfg, tmp_registry, metric_lookup=lookup)
    assert result["decision"] == "hold"
    assert tmp_registry.get_production("equities").model_id == "eq_v7"


def test_shadow_age_weeks_handles_missing_timestamp() -> None:
    e = _entry("x", "crypto", 1, Path("/tmp/x"))
    e.registered_at = ""
    e.trained_at = ""
    assert _shadow_age_weeks(e, datetime.now(UTC)) == 0.0


def test_autopilot_config_invalid_canary_metric_raises() -> None:
    with pytest.raises(ValueError):
        AutopilotConfig(canary_metric="winrate").for_domain("crypto")


def test_autopilot_config_load_from_file(tmp_path: Path) -> None:
    cfg_text = """
[defaults]
min_improvement_pct = 0.07
min_shadow_weeks = 5
canary_metric = "sharpe"

[domains.equities]
min_improvement_pct = 0.03
canary_metric = "ic"
"""
    cfg_path = tmp_path / "autopilot.toml"
    cfg_path.write_text(cfg_text)
    cfg = AutopilotConfig.load(cfg_path)
    assert cfg.min_improvement_pct == 0.07
    assert cfg.min_shadow_weeks == 5
    eq = cfg.for_domain("equities")
    assert eq.min_improvement_pct == 0.03
    assert eq.canary_metric == "ic"
    # Inherited from defaults.
    assert eq.min_shadow_weeks == 5


def test_append_audit_is_atomic_line_appends(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    _append_audit(audit, {"event": "a", "ts": "t1"})
    _append_audit(audit, {"event": "b", "ts": "t2"})
    lines = audit.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["event"] == "a"
    assert json.loads(lines[1])["event"] == "b"


# ── F11.equities: per-domain backtester dispatch (audit 2026-05-21) ─


class TestEquitiesDispatch:
    """F11.equities (audit 2026-05-21): _run_walk_forward must dispatch
    domain=equities to EquityBacktester (the generic loader doesn't know
    the fundamentals-parquet layout). Other domains stay on the generic
    WalkForwardLiveBacktester."""

    def test_equities_dispatches_to_equities_backtester(self) -> None:
        from unittest.mock import MagicMock, patch

        from sibyl.autopilot.retrain_loop import _run_walk_forward

        mock_result = MagicMock()
        mock_result.sharpe_ratio = 1.2
        mock_result.hit_rate = 0.55
        mock_result.information_ratio = 0.8

        mock_backtester = MagicMock()
        mock_backtester.run.return_value = mock_result

        with patch(
            "sibyl.domains.equities.backtest.EquityBacktester",
            return_value=mock_backtester,
        ) as mock_cls:
            with patch(
                "sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester"
            ) as mock_generic:
                metrics = _run_walk_forward(
                    domain="equities",
                    model_dir="models/equities_v7",
                    backtest_window_days=90,
                )

        mock_cls.assert_called_once()
        mock_backtester.run.assert_called_once()
        mock_generic.assert_not_called()
        assert metrics["sharpe"] == 1.2
        assert metrics["hit_rate"] == 0.55
        assert metrics["ic"] == 0.8

    def test_non_equities_uses_generic_backtester(self) -> None:
        from unittest.mock import MagicMock, patch

        from sibyl.autopilot.retrain_loop import _run_walk_forward

        with patch(
            "sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester"
        ) as mock_generic:
            mock_inst = MagicMock()
            mock_generic.return_value = mock_inst

            with patch(
                "sibyl.domains.equities.backtest.EquityBacktester"
            ) as mock_equities:
                with patch("asyncio.run", return_value=None):
                    _run_walk_forward(
                        domain="crypto",
                        model_dir="models/crypto_v16b",
                        backtest_window_days=30,
                    )

        mock_generic.assert_called_once()
        mock_equities.assert_not_called()

    def test_config_runner_overrides_dispatch(self) -> None:
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        calls: list[tuple] = []

        def runner(domain: str, model_dir: str, window: int) -> dict[str, float]:
            calls.append((domain, model_dir, window))
            return {"sharpe": 0.5, "hit_rate": 0.5, "ic": 0.05}

        result = _run_walk_forward(
            domain="equities",
            model_dir="models/x",
            backtest_window_days=30,
            config_runner=runner,
        )

        assert len(calls) == 1
        assert calls[0] == ("equities", "models/x", 30)
        assert result == {"sharpe": 0.5, "hit_rate": 0.5, "ic": 0.05}

    def test_equities_metrics_mapping_missing_fields_dropped(self) -> None:
        from sibyl.autopilot.retrain_loop import _equities_metrics_from_result

        class _PartialResult:
            sharpe_ratio = 1.5
            hit_rate = None
            information_ratio = 0.3

        metrics = _equities_metrics_from_result(_PartialResult())
        assert metrics["sharpe"] == 1.5
        assert "hit_rate" not in metrics  # None → dropped
        assert metrics["ic"] == 0.3

    def test_equities_metrics_mapping_none_result_returns_empty(self) -> None:
        from sibyl.autopilot.retrain_loop import _equities_metrics_from_result

        assert _equities_metrics_from_result(None) == {}
