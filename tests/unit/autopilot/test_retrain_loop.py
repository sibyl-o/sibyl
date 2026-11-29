"""Tests for the walk-forward retraining autopilot."""

from __future__ import annotations

import json
import logging
import math
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.autopilot.retrain_loop import (
    _VALID_DOMAINS,
    AutopilotConfig,
    _append_audit,
    _backtest_metrics_from_result,
    _cumulative_trials_for_domain,
    _run_equities_walk_forward,
    _run_walk_forward,
    _shadow_age_weeks,
    _tighten_n_trials_with_cumulative,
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


@pytest.fixture(autouse=True)
def _admit_offline_gate_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase-2: ``run_once`` now runs the crypto offline directional-skill gate
    before promoting to shadow. These promotion-flow tests predate the gate and
    use fake candidate paths with no OOS artifact (which would fail-close and
    block promotion). Admit by default so they exercise the promotion DECISION in
    isolation; the gate's own block/pass/exception behavior is covered by
    ``test_retrain_loop_offline_gate.py``. A test may re-patch to block."""
    from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda model_dir: OfflineGateVerdict(True, "test:admit", 4, 0.05, 0.03),
    )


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

    # Candidate wins — but dry_run → no promote. Crypto is now under the
    # fail-closed DSR gate, so the candidate must carry valid DSR inputs.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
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

    # Crypto is now under the fail-closed DSR gate (ADR-021 P0c follow-up):
    # the candidate must carry valid DSR inputs (n_observations + n_trials).
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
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


def test_equities_walk_forward_emits_dsr_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-021 P0c: the equities walk-forward emits n_observations
    (= rebalance periods), n_trials (= 1), and threads the trainer's
    real CPCV pbo from metrics.json."""

    class _FakeResult:
        sharpe_ratio = 1.3
        hit_rate = 0.58
        information_ratio = 0.9
        annualized_return = 0.12
        annualized_vol = 0.1
        max_drawdown = 0.08
        excess_return = 0.05
        tracking_error = 0.04
        n_periods = 9

    class _FakeBacktester:
        def __init__(self, *a, **k) -> None:  # noqa: ANN002, ANN003
            pass

        def run(self, *, start: str, end: str) -> _FakeResult:  # noqa: ARG002
            return _FakeResult()

    import sibyl.domains.equities.backtest as bt_mod

    monkeypatch.setattr(bt_mod, "EquityBacktester", _FakeBacktester)
    # Trainer's real CPCV pbo lands in metrics.json — thread it through.
    model_dir = tmp_path / "equities_v8"
    model_dir.mkdir()
    (model_dir / "metrics.json").write_text(json.dumps({"pbo": 0.31, "ic": 0.14}))

    metrics = _run_equities_walk_forward(str(model_dir), 252)
    assert metrics["n_observations"] == 9.0
    # HELD at 1 (panel, PR #1635): the DSR branch is deliberately advisory until
    # n_observations is informative or sr_zero gains its dispersion term. The PBO
    # fail-closed gate still bites, so this is not the pre-PR advisory-by-accident.
    assert metrics["n_trials"] == 1.0
    # The Sharpe reaching the gate is PER-REBALANCE-PERIOD, matching
    # n_observations' units; the backtester's ANNUALIZED number is preserved
    # separately for the operator. See the units test below.
    assert metrics["sharpe"] == pytest.approx(1.3 / math.sqrt(365.25 / 63))
    assert metrics["sharpe_annualized"] == 1.3
    assert metrics["pbo"] == 0.31


def _fake_equities_backtester(monkeypatch: pytest.MonkeyPatch, sharpe_ratio: float, n_periods: int):
    """Patch EquityBacktester with a stub returning a fixed annualized Sharpe."""

    class _FakeResult:
        pass

    result = _FakeResult()
    result.sharpe_ratio = sharpe_ratio
    result.hit_rate = 0.58
    result.information_ratio = 0.9
    result.annualized_return = 0.12
    result.annualized_vol = 0.1
    result.max_drawdown = 0.08
    result.excess_return = 0.05
    result.tracking_error = 0.04
    result.n_periods = n_periods

    class _FakeBacktester:
        def __init__(self, *a, **k) -> None:  # noqa: ANN002, ANN003
            pass

        def run(self, *, start: str, end: str):  # noqa: ARG002, ANN201
            return result

    import sibyl.domains.equities.backtest as bt_mod

    monkeypatch.setattr(bt_mod, "EquityBacktester", _FakeBacktester)


def test_equities_dsr_sharpe_and_n_observations_share_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bailey-LdP's DSR needs the Sharpe and the observation count in the SAME
    per-observation units. ``EquityBacktester._compute_metrics`` returns an
    ANNUALIZED Sharpe (excess annual return / annual vol, with
    ``periods_per_year = 365.25 / rebalance_frequency_days``) while
    ``n_observations`` counts REBALANCE PERIODS — a ~2.4x inflation at the
    quarterly (63d) cadence the autopilot runs. Round-trip the exact inverse.
    """
    model_dir = tmp_path / "equities_v9"
    model_dir.mkdir()

    # A per-period Sharpe of exactly 1.0, annualized by the backtester's own
    # convention, must come back out of the emitter as exactly 1.0.
    periods_per_year = 365.25 / 63  # BacktestConfig(rebalance_frequency_days=63)
    per_period = 1.0
    _fake_equities_backtester(
        monkeypatch, sharpe_ratio=per_period * math.sqrt(periods_per_year), n_periods=4
    )

    metrics = _run_equities_walk_forward(str(model_dir), 252)
    assert metrics["sharpe"] == pytest.approx(per_period)
    # And the annualized figure is not lost — it stays for the operator.
    assert metrics["sharpe_annualized"] == pytest.approx(per_period * math.sqrt(periods_per_year))
    assert metrics["sharpe_annualization_factor"] == pytest.approx(math.sqrt(periods_per_year))
    # n_observations is in the same (per-rebalance-period) units as the Sharpe.
    assert metrics["n_observations"] == 4.0


def test_equities_dsr_sharpe_deflation_is_not_rubber_stamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Net effect of the units fix, measured through the real gate.

    A 1.3 ANNUALIZED Sharpe over 4 quarterly rebalances used to be certified
    (DSR 0.951 pre-2026-08-01 with n_trials=1; 0.607 with the n_trials=2 floor
    alone). In honest per-period units it is 0.54, and the DSR collapses below
    the 0.5 threshold — the two corrections push in OPPOSITE directions and the
    units one dominates.
    """
    from sibyl.autopilot.overfitting_gate import check_overfitting

    model_dir = tmp_path / "equities_v9b"
    model_dir.mkdir()
    _fake_equities_backtester(monkeypatch, sharpe_ratio=1.3, n_periods=4)

    metrics = _run_equities_walk_forward(str(model_dir), 252)
    # The leniency was an ANNUALIZED Sharpe paired with a per-period n.
    # Assert the correction at the METRIC level: the DSR branch itself is
    # deliberately advisory at n_trials=1, so a verdict assertion would test
    # the held policy rather than the arithmetic fix.
    ann = metrics["sharpe_annualized"]
    factor = metrics["sharpe_annualization_factor"]
    assert factor > 1.0, "quarterly rebalance must annualize by >1"
    assert metrics["sharpe"] == pytest.approx(ann / factor), (
        "sharpe fed to the DSR must be PER-PERIOD, matching n_observations"
    )
    assert metrics["sharpe"] < ann, "per-period Sharpe must be the smaller one"

    # And prove the correction WOULD bite once the policy is armed: the same
    # metrics at n_trials=2 reject, where the annualized value passed.
    armed = check_overfitting(cand_metrics=dict(metrics, n_trials=2.0), require_dsr_inputs=True)
    assert armed.dsr is not None
    assert armed.dsr < 0.5, f"annualized-Sharpe leniency survives (DSR={armed.dsr})"
    # Pin the arithmetic so a future change to either half is visible in the diff.
    # 0.1876 is the measured value with BOTH corrections in force (per-period
    # Sharpe + n_trials=2); the held policy is what keeps it out of the live gate.
    assert armed.dsr == pytest.approx(0.1876, abs=1e-3)


def test_equities_dsr_names_measurement_starvation_out_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """At the autopilot's own defaults n_observations is ~4 (252d window / 63d
    rebalance). No deflation can certify skill from 4 returns, so the REJECT an
    operator sees is about the SAMPLE, not selection bias. The run must say so
    rather than letting the gate's "selection bias" wording stand alone.
    """
    model_dir = tmp_path / "equities_starved"
    model_dir.mkdir()
    _fake_equities_backtester(monkeypatch, sharpe_ratio=1.3, n_periods=4)

    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        _run_equities_walk_forward(str(model_dir), 252)
    assert "MEASUREMENT-STARVED" in caplog.text
    assert "n_observations=4" in caplog.text


def test_equities_dsr_starvation_warning_is_silent_when_observations_suffice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The tripwire must not cry wolf — a well-observed backtest logs nothing."""
    model_dir = tmp_path / "equities_observed"
    model_dir.mkdir()
    _fake_equities_backtester(monkeypatch, sharpe_ratio=1.3, n_periods=40)

    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        _run_equities_walk_forward(str(model_dir), 2520)
    assert "MEASUREMENT-STARVED" not in caplog.text


def test_run_once_equities_fails_closed_without_dsr_inputs(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """ADR-021 P0c: an equities candidate that beats production on the
    canary metrics but emits no DSR inputs (n_observations / n_trials)
    must be REJECTED — the autopilot can no longer rubber-stamp a Sharpe
    it cannot deflate."""
    tmp_registry.register(
        _entry("equities_v7", "equities", 7, tmp_path / "equities_v7", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("equities_v8", "equities", 8, tmp_path / "equities_v8"))
        return _make_completed(returncode=0, stdout="equities_v8 trained")

    # Candidate wins canary (ic + sharpe + hit_rate) but carries NO DSR inputs.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60},
        ]
    )

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "equities",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "rejected"
    assert "overfitting" in outcome.reason and "fail-closed" in outcome.reason
    cand = tmp_registry.get("equities_v8")
    assert cand is not None and cand.status == "deprecated"


def test_run_once_equities_promotes_with_valid_dsr_inputs(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """ADR-021 P0c: with valid DSR inputs present, the equities gate
    decides on merit — a strong, statistically-supported candidate
    promotes."""
    tmp_registry.register(
        _entry("equities_v7", "equities", 7, tmp_path / "equities_v7", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("equities_v8", "equities", 8, tmp_path / "equities_v8"))
        return _make_completed(returncode=0, stdout="equities_v8 trained")

    # A promotable equities candidate must now carry the trainer's PASSING PBO
    # verdict (models the artifact `sibyl train equities --pbo` produces).
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 252, "n_trials": 2},
            {
                "ic": 0.12,
                "sharpe": 1.30,
                "hit_rate": 0.60,
                "n_observations": 252,
                "n_trials": 2,
                "pbo": 0.2,
                "pbo_n_splits": 15,
                "pbo_gate_passed": True,
                "pbo_gate_reason": "PBO 0.200 < 0.50 over 15 folds.",
            },
        ]
    )

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "equities",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "promoted_to_shadow"
    assert tmp_registry.get_shadow_production("equities").model_id == "equities_v8"


# ---------------------------------------------------------------------------
# ADR-021 P0c follow-up: crypto under the fail-closed DSR gate
# ---------------------------------------------------------------------------


class _FakeLiveResult:
    """Stand-in for ``LiveBacktestResult`` exposing the ``summary()`` shape
    ``_backtest_metrics_from_result`` reads."""

    def __init__(
        self,
        *,
        sharpe: float = 1.2,
        win_rate: float = 0.55,
        signals_generated: int = 100,
        signals_approved: int = 40,
        days_traded: int = 180,
    ) -> None:
        self._summary = {
            "sharpe_ratio": sharpe,
            "win_rate": win_rate,
            "signals_generated": signals_generated,
            "signals_approved": signals_approved,
            "days_traded": days_traded,
        }

    def summary(self) -> dict:
        return dict(self._summary)


def test_backtest_metrics_from_result_emits_dsr_inputs() -> None:
    """The crypto/generic extractor emits n_observations (= days_traded)
    and n_trials (= 1) alongside the Sharpe so the gate can deflate it."""
    metrics = _backtest_metrics_from_result(_FakeLiveResult(sharpe=1.4, days_traded=176))
    assert metrics["sharpe"] == 1.4
    assert metrics["n_observations"] == 176.0
    assert metrics["n_trials"] == 1.0
    # ic proxy = approved / generated
    assert metrics["ic"] == pytest.approx(0.4)


def test_backtest_metrics_from_result_degenerate_days_traded() -> None:
    """A near-empty backtest (days_traded < 2) emits n_observations < 2,
    which the fail-closed gate rejects (DSR uncomputable). The extractor
    itself never crashes."""
    metrics = _backtest_metrics_from_result(_FakeLiveResult(sharpe=0.0, days_traded=1))
    assert metrics["n_observations"] == 1.0
    assert metrics["n_trials"] == 1.0


def test_backtest_metrics_from_result_none_returns_empty() -> None:
    assert _backtest_metrics_from_result(None) == {}


# ---------------------------------------------------------------------------
# OPS #2146: walk-forward wall-clock budget → fail-soft NO_BASELINE
# ---------------------------------------------------------------------------


class _StubBacktester:
    """Async backtester stub whose ``run()`` returns a result with a
    caller-chosen ``timed_out`` flag and ``summary()`` shape."""

    def __init__(self, config, *, timed_out: bool) -> None:  # noqa: ANN001
        self._config = config
        self._timed_out = timed_out

    async def run(self):
        from sibyl.backtesting.walk_forward_live import LiveBacktestResult

        return LiveBacktestResult(
            sharpe_ratio=1.2,
            win_rate=0.55,
            signals_generated=100,
            signals_approved=40,
            days_traded=180,
            timed_out=self._timed_out,
        )


def test_run_walk_forward_raises_timeout_on_truncation(monkeypatch) -> None:
    """A timed-out crypto backtest raises TimeoutError (never compares on a
    truncated partial run) so run_once can record the distinct
    ``backtest_timeout`` decision — and the budget it was given is threaded
    onto the LiveBacktestConfig."""
    captured: dict[str, object] = {}

    def _factory(config):  # noqa: ANN001
        captured["max_runtime_seconds"] = config.max_runtime_seconds
        return _StubBacktester(config, timed_out=True)

    monkeypatch.setattr("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester", _factory)

    with pytest.raises(TimeoutError, match="crypto walk-forward backtest exceeded"):
        _run_walk_forward(
            domain="crypto",
            model_dir="models/crypto_v16b",
            backtest_window_days=180,
            backtest_timeout_seconds=1800,
        )
    assert captured["max_runtime_seconds"] == 1800


def test_run_once_records_backtest_timeout_and_leaves_registry(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A backtest budget breach is a clean per-domain skip: distinct
    ``backtest_timeout`` decision, production untouched, candidate not
    deprecated, audit trail written — the sweep continues to other domains
    (ported from PR #1208)."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    def _raise_timeout(*a: object, **k: object) -> dict[str, float]:
        raise TimeoutError("crypto walk-forward backtest exceeded its 1800s wall-clock budget")

    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=_raise_timeout,
    )

    assert outcome.decision == "backtest_timeout"
    assert "wall-clock budget" in (outcome.reason or "")
    # Production preserved; candidate left experimental (NOT deprecated) —
    # retried next weekly run.
    assert tmp_registry.get_production("crypto").model_id == "crypto_v1"
    cand = tmp_registry.get("crypto_v2")
    assert cand is not None
    assert cand.status == "experimental"
    # Audit trail recorded the skip so the operator can find starved domains.
    last = json.loads(audit_path.read_text().splitlines()[-1])
    assert last["decision"] == "backtest_timeout"


def test_run_walk_forward_passes_metrics_when_not_timed_out(monkeypatch) -> None:
    """The happy path is unchanged: a completed backtest still yields metrics."""
    monkeypatch.setattr(
        "sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester",
        lambda config: _StubBacktester(config, timed_out=False),
    )

    metrics = _run_walk_forward(
        domain="crypto",
        model_dir="models/crypto_v16b",
        backtest_window_days=180,
        backtest_timeout_seconds=1800,
    )
    assert metrics != {}
    assert metrics["sharpe"] == 1.2
    assert metrics["n_observations"] == 180.0


def test_run_walk_forward_disables_budget_when_zero(monkeypatch) -> None:
    """``backtest_timeout_seconds <= 0`` maps to no budget (None), preserving
    the historical unbounded behaviour."""
    captured: dict[str, object] = {}

    def _factory(config):  # noqa: ANN001
        captured["max_runtime_seconds"] = config.max_runtime_seconds
        return _StubBacktester(config, timed_out=False)

    monkeypatch.setattr("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester", _factory)

    _run_walk_forward(
        domain="crypto",
        model_dir="models/crypto_v16b",
        backtest_window_days=180,
        backtest_timeout_seconds=0,
    )
    assert captured["max_runtime_seconds"] is None


# ---------------------------------------------------------------------------
# OPS #2306: the per-sport dispatchers (mlb/nhl/nfl) were unbounded — an
# unbounded per-fold retraining sweep blew the retrain systemd budget and
# SIGTERM'd the whole run. They now thread the SAME `backtest_timeout_seconds`
# budget into their fold loops and re-raise TimeoutError (never swallow it to
# NO_BASELINE) so run_once records the distinct `backtest_timeout` decision.
# ---------------------------------------------------------------------------


class _StubSportBacktester:
    """Sport walk-forward backtester stub: captures the threaded wall-clock
    budget and returns an empty (→ NO_BASELINE) report."""

    last_budget: object = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def run(self, *, train_start: int, max_runtime_seconds: object = None, **kw: object):
        _StubSportBacktester.last_budget = max_runtime_seconds
        from sibyl.backtesting.winprob import WinProbReport

        return WinProbReport(season_reports=[])


class _TimeoutSportBacktester:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def run(self, **kwargs: object):
        raise TimeoutError(
            "walk-forward backtest exceeded its 1800s wall-clock budget after 1 completed fold(s)"
        )


@pytest.mark.parametrize(
    ("domain", "bt_path", "db_path", "train_start"),
    [
        (
            "mlb",
            "sibyl.domains.mlb.backtest.MLBBacktester",
            "sibyl.domains.mlb.db.MLBDatabase",
            2021,
        ),
        (
            "nhl",
            "sibyl.domains.nhl.backtest.NHLBacktester",
            "sibyl.domains.nhl.db.NHLDatabase",
            2022,
        ),
        (
            "nfl",
            "sibyl.domains.nfl.backtest.NFLBacktester",
            "sibyl.domains.nfl.db.NFLDatabase",
            2022,
        ),
    ],
)
def test_sport_walk_forward_threads_budget(
    monkeypatch, domain: str, bt_path: str, db_path: str, train_start: int
) -> None:
    """Each sport dispatcher threads `backtest_timeout_seconds` into its
    backtester's run() so the fold loop is bounded (OPS #2306)."""
    _StubSportBacktester.last_budget = None
    monkeypatch.setattr(bt_path, _StubSportBacktester)
    monkeypatch.setattr(db_path, lambda *a, **k: None)
    if domain == "nfl":
        # NFL builds NFLDatabase(NFLDatabaseConfig.from_env()).
        monkeypatch.setattr("sibyl.domains.nfl.db.NFLDatabaseConfig", MagicMock())

    _run_walk_forward(
        domain=domain,
        model_dir=f"models/{domain}_vX",
        backtest_window_days=180,
        backtest_timeout_seconds=1234,
    )
    assert _StubSportBacktester.last_budget == 1234


@pytest.mark.parametrize(
    ("domain", "bt_path", "db_path"),
    [
        ("mlb", "sibyl.domains.mlb.backtest.MLBBacktester", "sibyl.domains.mlb.db.MLBDatabase"),
        ("nhl", "sibyl.domains.nhl.backtest.NHLBacktester", "sibyl.domains.nhl.db.NHLDatabase"),
        ("nfl", "sibyl.domains.nfl.backtest.NFLBacktester", "sibyl.domains.nfl.db.NFLDatabase"),
    ],
)
def test_sport_walk_forward_reraises_timeout(
    monkeypatch, domain: str, bt_path: str, db_path: str
) -> None:
    """A budget breach must propagate as TimeoutError (→ `backtest_timeout`),
    NOT get swallowed to NO_BASELINE by the dispatcher's fail-soft guard."""
    monkeypatch.setattr(bt_path, _TimeoutSportBacktester)
    monkeypatch.setattr(db_path, lambda *a, **k: None)
    if domain == "nfl":
        monkeypatch.setattr("sibyl.domains.nfl.db.NFLDatabaseConfig", MagicMock())

    with pytest.raises(TimeoutError, match="wall-clock budget"):
        _run_walk_forward(
            domain=domain,
            model_dir=f"models/{domain}_vX",
            backtest_window_days=180,
            backtest_timeout_seconds=1800,
        )


def test_mlb_walk_forward_failsoft_preserved_on_non_timeout(monkeypatch) -> None:
    """The MLB/NHL dispatchers still fail soft to {} (NO_BASELINE) on a REAL
    backtest error — only TimeoutError is special-cased to propagate."""

    class _BoomBacktester:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def run(self, **kw: object):
            raise ValueError("mlb_games query failed")

    monkeypatch.setattr("sibyl.domains.mlb.backtest.MLBBacktester", _BoomBacktester)
    monkeypatch.setattr("sibyl.domains.mlb.db.MLBDatabase", lambda *a, **k: None)

    metrics = _run_walk_forward(
        domain="mlb",
        model_dir="models/mlb_vX",
        backtest_window_days=180,
        backtest_timeout_seconds=1800,
    )
    assert metrics == {}


def test_config_default_backtest_timeout_seconds() -> None:
    cfg = AutopilotConfig()
    assert cfg.backtest_timeout_seconds == 1800
    assert cfg.for_domain("crypto").backtest_timeout_seconds == 1800


def test_config_parses_backtest_timeout_seconds(tmp_path: Path) -> None:
    toml = tmp_path / "autopilot.toml"
    toml.write_text(
        "[defaults]\n"
        "backtest_timeout_seconds = 900\n"
        "[domains.crypto]\n"
        "backtest_timeout_seconds = 1200\n"
        "[domains.nfl]\n"
        "min_improvement_pct = 0.05\n"
    )
    cfg = AutopilotConfig.load(toml)
    assert cfg.backtest_timeout_seconds == 900
    # explicit per-domain override wins
    assert cfg.for_domain("crypto").backtest_timeout_seconds == 1200
    # a listed domain with no override inherits the [defaults] value
    assert cfg.for_domain("nfl").backtest_timeout_seconds == 900
    # an unlisted domain also inherits the default
    assert cfg.for_domain("weather").backtest_timeout_seconds == 900


def test_run_once_crypto_fails_closed_without_dsr_inputs(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """ADR-021 P0c follow-up: a crypto candidate that beats production on
    the canary metrics but emits NO DSR inputs (n_observations / n_trials)
    must be REJECTED — closing the same unvalidated-Sharpe loophole #1113
    closed for equities, now for crypto."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # Candidate wins canary (ic + sharpe + hit_rate) but carries NO DSR inputs.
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
    assert outcome.decision == "rejected"
    assert "overfitting" in outcome.reason and "fail-closed" in outcome.reason
    cand = tmp_registry.get("crypto_v2")
    assert cand is not None and cand.status == "deprecated"


def test_run_once_crypto_fails_closed_on_degenerate_inputs(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A degenerate backtest (n_observations < 2) → DSR uncomputable →
    candidate REJECTED, never crashes the retrain loop."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # Candidate wins canary, supplies n_trials but n_observations = 1 (degenerate).
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 1, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60, "n_observations": 1, "n_trials": 1},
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
    assert "fail-closed" in outcome.reason
    assert tmp_registry.get("crypto_v2").status == "deprecated"


def test_run_once_crypto_promotes_with_valid_dsr_inputs(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """With valid, non-degenerate DSR inputs and a strong Sharpe, the
    crypto gate decides on merit and promotes — the fail-closed flag does
    not block genuinely promotable candidates (no collateral)."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # n_trials=1 → DSR reduces to PSR; a clearly-positive Sharpe over 180
    # observations clears DSR >= 0.5.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.30, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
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


def test_run_once_crypto_blocked_by_offline_gate(
    tmp_registry: ModelRegistry,
    audit_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: a crypto candidate that WOULD promote on merit (strong
    Sharpe/DSR) is BLOCKED when the Phase-2 offline directional-skill gate does
    not admit — proving the pre-check is wired into run_once BEFORE the shadow
    promotion and deprecates the candidate instead."""
    from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # Same merit-passing metrics as the promote test above.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.30, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
        ]
    )
    # Override the autouse admit fixture: the offline gate BLOCKS this candidate.
    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda model_dir: OfflineGateVerdict(
            False, "offline_gate:BLOCK:lost_to_naive", 4, -0.02, -0.05
        ),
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
    assert "offline_gate" in outcome.reason
    assert tmp_registry.get("crypto_v2").status == "deprecated"


def test_run_once_crypto_rejects_negative_sharpe_via_dsr(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A crypto candidate that wins the (weak) ic/hit_rate proxies but has
    a NEGATIVE backtest Sharpe is now rejected by the DSR floor — the rigor
    the audit asked for. (With n_trials=1, DSR >= 0.5 ⟺ Sharpe >= 0.)"""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    # Candidate beats prod on ic + hit_rate (2 canary wins); Sharpe is a tie
    # on the canary (prod omits it) but the candidate's negative Sharpe fails
    # the DSR floor. Prod must omit Sharpe so the canary regression hard-block
    # (which would fire first on a sharpe drop) does not pre-empt the DSR gate.
    bt_vals = iter(
        [
            {"ic": 0.10, "hit_rate": 0.50},
            {"ic": 0.12, "sharpe": -0.5, "hit_rate": 0.56, "n_observations": 180, "n_trials": 1},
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
    assert "DSR" in outcome.reason
    assert tmp_registry.get("crypto_v2").status == "deprecated"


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


# ---------------------------------------------------------------------------
# ADR-021 PR-C: Layer-1 live-settled confirmation in canary + pre-registration
# ---------------------------------------------------------------------------


def _fake_live_conf(passed: bool, reason: str = "x"):  # noqa: ANN202
    from sibyl.autopilot.live_confirmation import (
        FAIL_DEGRADATION,
        PASS_NON_INFERIORITY,
        LiveConfirmation,
    )

    return LiveConfirmation(
        domain="equities",
        challenger_id="eq_v8c",
        challenger_version=8,
        incumbent_id="eq_v7",
        incumbent_version=7,
        metric_kind="rank_ic",
        verdict=PASS_NON_INFERIORITY if passed else FAIL_DEGRADATION,
        stage="non_inferiority",
        passed=passed,
        pre_registered=True,
        n_matched=15,
        n_dropped_universe_mismatch=0,
        mismatch_frac=0.0,
        mean_delta=0.0,
        delta_ci_low=-0.005 if passed else -0.02,
        delta_ci_high=0.01,
        low_sample=False,
        min_n=12,
        superiority_n=26,
        reason=reason,
    )


def _soaked_shadow_registry(tmp_registry: ModelRegistry, tmp_path: Path) -> None:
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


def test_canary_advisory_annotates_but_keeps_canary_promote(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Advisory (default): a FAILING live verdict does NOT block a canary winner."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(min_shadow_weeks=4, canary_metric="ic", audit_path=str(audit_path))

    def lookup(domain, model_id, metric):  # noqa: ANN001
        return 0.12 if model_id == "eq_v8c" else 0.1  # shadow beats prod

    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=False),
    )
    assert result["decision"] == "promoted"  # advisory cannot block
    assert result["live_gate_mode"] == "advisory"
    assert result["live_confirmation"]["passed"] is False
    assert "advisory" in result["reason"]
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"


def test_canary_mandatory_fails_closed_when_live_confirmation_unavailable(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Fail-closed (ADR-021 #20): under mandatory, an equities canary-pass whose live
    confirmation could NOT be computed (None = _compute_live_confirmation's fail-soft
    error path) must HOLD — never fall through to a backtest promote. Otherwise binding
    the gate is silently defeated by any transient DB/compute error."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )

    def lookup(domain, model_id, metric):  # noqa: ANN001
        return 0.12 if model_id == "eq_v8c" else 0.1  # shadow beats prod → canary pass

    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
        live_confirmation_fn=lambda **kw: None,  # confirmation UNAVAILABLE (error path)
    )
    assert result["decision"] == "hold"  # fail-closed, NOT promoted
    assert "fail-closed" in result["reason"].lower() or "BLOCK" in result["reason"]
    assert tmp_registry.get_production("equities").model_id == "eq_v7"  # unchanged


def test_canary_mandatory_blocks_canary_winner_on_failing_live(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Mandatory: a FAILING live verdict turns a canary-pass into a hold."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )

    def lookup(domain, model_id, metric):  # noqa: ANN001
        return 0.12 if model_id == "eq_v8c" else 0.1  # shadow beats prod

    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=False),
    )
    assert result["decision"] == "hold"
    assert "LIVE-GATE BLOCK" in result["reason"]
    # NOT promoted — production unchanged.
    assert tmp_registry.get_production("equities").model_id == "eq_v7"


def test_canary_mandatory_two_hop_via_paper_active_when_live_passes(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """WS1 PR-2 contract: a shadow that PASSES the live confirm advances to
    paper_active (run 1) and graduates to production on the NEXT run — never
    both hops in one tick (the paper_active dwell is real)."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )

    def lookup(domain, model_id, metric):  # noqa: ANN001
        return 0.12 if model_id == "eq_v8c" else 0.1

    # Run 1: Edge A — shadow → paper_active, production untouched.
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=True),
    )
    assert result["decision"] == "paper_active_advanced"
    assert tmp_registry.get("eq_v8c").status == "paper_active"
    assert tmp_registry.get_production("equities").model_id == "eq_v7"

    # Run 2: graduation — paper_active → production via the legacy Layer 0+1.
    result2 = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lookup,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=True),
    )
    assert result2["decision"] == "promoted"
    assert result2["source_tier"] == "paper_active"
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"


# ── WS1 PR-2: paper_active confirm / demotion edges ─────────────────────


def _fake_insufficient_conf():  # noqa: ANN202
    """An INSUFFICIENT verdict (data gap) — must NEVER demote."""
    from dataclasses import replace

    from sibyl.autopilot.live_confirmation import INSUFFICIENT

    return replace(_fake_live_conf(passed=False), verdict=INSUFFICIENT, stage="insufficient")


def _soaked_paper_active_registry(tmp_registry: ModelRegistry, tmp_path: Path) -> None:
    old_ts = (datetime.now(UTC) - timedelta(days=8 * 7)).isoformat()
    tmp_registry.register(_entry("eq_v7", "equities", 7, tmp_path / "eq_v7", status="production"))
    tmp_registry.register(
        _entry(
            "eq_v8c",
            "equities",
            8,
            tmp_path / "eq_v8c",
            status="paper_active",
            registered_at=old_ts,
        )
    )


def test_canary_demotes_failing_paper_active_to_deprecated_always(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Panel-mandated damping: a confirm-refuted paper_active is DEPRECATED,
    never sent back to shadow (which invited advance→demote oscillation)."""
    _soaked_paper_active_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.1,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=False),  # fail_degradation
    )
    assert result["decision"] == "paper_active_demoted"
    assert result["demoted_to"] == "deprecated"
    assert tmp_registry.get("eq_v8c").status == "deprecated"
    assert tmp_registry.get_production("equities").model_id == "eq_v7"  # untouched


def test_canary_demotes_failing_paper_active_to_deprecated_when_shadow_occupied(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A newer challenger holds the shadow slot — the failed paper_active must
    NOT clobber it (promote()'s sweep would deprecate the newer challenger)."""
    _soaked_paper_active_registry(tmp_registry, tmp_path)
    old_ts = (datetime.now(UTC) - timedelta(days=8 * 7)).isoformat()
    tmp_registry.register(
        _entry(
            "eq_v9",
            "equities",
            9,
            tmp_path / "eq_v9",
            status="shadow_production",
            registered_at=old_ts,
        )
    )
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.1,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=False),
    )
    assert result["decision"] == "paper_active_demoted"
    assert result["demoted_to"] == "deprecated"
    assert tmp_registry.get("eq_v8c").status == "deprecated"
    assert tmp_registry.get("eq_v9").status == "shadow_production"  # newer challenger safe


def test_canary_insufficient_never_demotes_paper_active(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """INSUFFICIENT = data gap, not degradation evidence — fail-closed KEEP."""
    _soaked_paper_active_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.12 if m == "eq_v8c" else 0.1,
        live_confirmation_fn=lambda **kw: _fake_insufficient_conf(),
    )
    # Not demoted; graduation attempt runs and mandatory mode holds (lc not passed).
    assert result["decision"] == "hold"
    assert tmp_registry.get("eq_v8c").status == "paper_active"


def test_canary_deferred_domain_keeps_exact_legacy_flow(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A domain whose paired confirm is deferred (insufficient_*) must keep the
    EXACT pre-WS1 flow: advisory mode + canary-beats promotes shadow straight
    to production (no paper_active detour, no new strictness)."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="advisory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.12 if m == "eq_v8c" else 0.1,
        live_confirmation_fn=lambda **kw: _fake_insufficient_conf(),
    )
    assert result["decision"] == "promoted"  # legacy advisory behavior, unchanged
    assert result["source_tier"] == "shadow_production"
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"


def test_canary_paper_active_priority_one_mutation_per_run(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """With BOTH a paper_active and a shadow present, the run handles the
    paper_active (graduation) and leaves the shadow untouched — one registry
    mutation per run."""
    _soaked_paper_active_registry(tmp_registry, tmp_path)
    old_ts = (datetime.now(UTC) - timedelta(days=8 * 7)).isoformat()
    tmp_registry.register(
        _entry(
            "eq_v9",
            "equities",
            9,
            tmp_path / "eq_v9",
            status="shadow_production",
            registered_at=old_ts,
        )
    )
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.12 if m == "eq_v8c" else 0.1,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=True),
    )
    assert result["decision"] == "promoted"
    assert result["source_tier"] == "paper_active"
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"
    assert tmp_registry.get("eq_v9").status == "shadow_production"  # untouched this run


def test_canary_edge_a_fail_verdict_advisory_keeps_legacy_promote(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """GLM pin: Edge A's failing confirm is REUSED for Layer 1, and advisory
    mode NEVER reads the verdict for the promote decision — a canary-beating
    shadow with a fail_* confirm still promotes in advisory mode, exactly as
    the legacy fresh-compute path did."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="advisory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.12 if m == "eq_v8c" else 0.1,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=False),  # fail_degradation
    )
    assert result["decision"] == "promoted"  # advisory annotates, never blocks
    assert result["source_tier"] == "shadow_production"
    assert tmp_registry.get_production("equities").model_id == "eq_v8c"


def test_canary_metricless_shadow_holds_never_advances(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Stranding fix (panel): a shadow with NO canary metric holds exactly as
    legacy — even with a PASSING confirm it must not advance to paper_active
    (a metricless paper_active could never graduate and would block the tier)."""
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: None if m == "eq_v8c" else 0.1,  # shadow metric missing
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=True),
    )
    assert result["decision"] == "hold"
    assert "Cannot compare" in result["reason"]
    assert tmp_registry.get("eq_v8c").status == "shadow_production"  # NOT advanced


def test_canary_edge_a_respects_dry_run(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    _soaked_shadow_registry(tmp_registry, tmp_path)
    cfg = AutopilotConfig(
        min_shadow_weeks=4,
        canary_metric="ic",
        audit_path=str(audit_path),
        live_gate_mode="mandatory",
        dry_run=True,
    )
    result = canary_check(
        "equities",
        cfg,
        tmp_registry,
        metric_lookup=lambda d, m, c: 0.1,
        live_confirmation_fn=lambda **kw: _fake_live_conf(passed=True),
    )
    assert result["decision"] == "paper_active_advanced"
    assert tmp_registry.get("eq_v8c").status == "shadow_production"  # dry run — no mutation


class _CaptureDb:
    """Captures the pre-registration INSERT the autopilot fires on shadow promote."""

    def __init__(self) -> None:
        self.inserts: list[tuple] = []

    def execute_returning(self, query, params=None):  # noqa: ANN001
        self.inserts.append(params)
        return (len(self.inserts),)


def test_run_once_equities_pre_registers_trial_on_shadow_promotion(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Promoting an equities candidate to shadow writes a pre-registration with the
    FROZEN incumbent (= current production)."""
    tmp_registry.register(
        _entry("equities_v7", "equities", 7, tmp_path / "equities_v7", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("equities_v8", "equities", 8, tmp_path / "equities_v8"))
        return _make_completed(returncode=0, stdout="equities_v8 trained")

    # A promotable equities candidate must now carry the trainer's PASSING PBO
    # verdict (models the artifact `sibyl train equities --pbo` produces).
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 252, "n_trials": 2},
            {
                "ic": 0.12,
                "sharpe": 1.30,
                "hit_rate": 0.60,
                "n_observations": 252,
                "n_trials": 2,
                "pbo": 0.2,
                "pbo_n_splits": 15,
                "pbo_gate_passed": True,
                "pbo_gate_reason": "PBO 0.200 < 0.50 over 15 folds.",
            },
        ]
    )
    db = _CaptureDb()
    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "equities",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
        db=db,
    )
    assert outcome.decision == "promoted_to_shadow"
    assert len(db.inserts) == 1
    params = db.inserts[0]
    # (model_id, version, domain, metric_kind, min_n, sup_n, eps, margin, mmf, inc_id, inc_v)
    assert params[0] == "equities_v8"
    assert params[2] == "equities"
    # The prereg keys on the COMPOSITE metric_kind (ADR-021 #20) — it MUST match the
    # persist + paired-read key or a challenger/incumbent silently fail to join.
    assert params[3] == "composite_rank_ic"
    assert params[9] == "equities_v7"  # frozen incumbent
    assert params[10] == 7


def test_run_once_crypto_pre_registers_live_trial(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Crypto is live-gated (ADR-021 parity): its retrain-loop shadow flip freezes a
    trial too — keyed on the live-gate RPS metric (Task 2), incumbent = current
    production."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
        ]
    )
    db = _CaptureDb()
    cfg = AutopilotConfig(audit_path=str(audit_path))
    outcome = run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
        db=db,
    )
    assert outcome.decision == "promoted_to_shadow"
    assert len(db.inserts) == 1
    params = db.inserts[0]
    assert params[0] == "crypto_v2"
    assert params[2] == "crypto"
    assert params[3] == "rps"  # the live-gate quantity (Task 2), frozen into the trial
    assert params[9] == "crypto_v1"  # frozen incumbent = current production
    assert params[10] == 1


def test_invalid_live_gate_mode_raises() -> None:
    import pytest as _pytest

    with _pytest.raises(ValueError):
        AutopilotConfig(live_gate_mode="bogus").for_domain("equities")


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


# ── F11.nfl + F11.partial-domains dispatch (audit 2026-05-21) ───────


class TestNFLDispatch:
    """F11.nfl: domain=nfl dispatches to NFLBacktester. Metric mapping:
    hit_rate ← win_accuracy, ic ← Brier skill score; no sharpe (NFL
    backtester doesn't track portfolio PnL)."""

    def test_nfl_dispatches_to_nfl_backtester(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        # Pre-import so the ``patch("sibyl.domains.nfl.db.…")`` lookups
        # can resolve `db` as an attribute of `sibyl.domains.nfl`
        # (Python 3.13 stricter about submodule attribute resolution
        # after importing the parent package alone).
        import sibyl.domains.nfl.backtest  # noqa: F401
        import sibyl.domains.nfl.db  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        preds = [
            SimpleNamespace(predicted_win_prob=0.7, home_won=True),
            SimpleNamespace(predicted_win_prob=0.3, home_won=False),
            SimpleNamespace(predicted_win_prob=0.6, home_won=True),
            SimpleNamespace(predicted_win_prob=0.7, home_won=False),  # wrong
        ]
        sr1 = SimpleNamespace(predictions=preds[:2])
        sr2 = SimpleNamespace(predictions=preds[2:])
        mock_report = SimpleNamespace(season_reports=[sr1, sr2])

        mock_backtester = MagicMock()
        mock_backtester.run.return_value = mock_report

        with (
            patch(
                "sibyl.domains.nfl.backtest.NFLBacktester",
                return_value=mock_backtester,
            ) as mock_cls,
            patch("sibyl.domains.nfl.db.NFLDatabaseConfig.from_env"),
            patch("sibyl.domains.nfl.db.NFLDatabase"),
            patch("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester") as mock_generic,
        ):
            metrics = _run_walk_forward(
                domain="nfl",
                model_dir="models/nfl_v3",
                backtest_window_days=90,
            )

        mock_cls.assert_called_once()
        mock_backtester.run.assert_called_once()
        mock_generic.assert_not_called()

        assert metrics["hit_rate"] == 0.75
        # brier_sum = 0.09+0.09+0.16+0.49 = 0.83; brier=0.2075; skill=0.17
        assert abs(metrics["ic"] - 0.17) < 0.01
        assert "sharpe" not in metrics

    def test_nfl_empty_report_returns_empty(self) -> None:
        from types import SimpleNamespace

        from sibyl.autopilot.retrain_loop import _nfl_metrics_from_report

        assert _nfl_metrics_from_report(SimpleNamespace(season_reports=[])) == {}
        sr_empty = SimpleNamespace(predictions=[])
        assert _nfl_metrics_from_report(SimpleNamespace(season_reports=[sr_empty])) == {}
        assert _nfl_metrics_from_report(None) == {}


class TestPartialDomainsDispatch:
    """F11 partial: weather is the only remaining domain without a backtester —
    it logs a clear 'not implemented' warning and returns {} (gate → NO_BASELINE).
    nhl/mlb/economics now dispatch to real backtesters (see TestNHL/MLB/EconDispatch)."""

    @pytest.mark.parametrize("domain", ["weather"])
    def test_partial_domains_return_empty_with_warning(
        self, domain: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from sibyl.autopilot.retrain_loop import _run_walk_forward

        caplog.set_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop")
        metrics = _run_walk_forward(
            domain=domain,
            model_dir="models/x",
            backtest_window_days=30,
        )
        assert metrics == {}
        msgs = [r.getMessage() for r in caplog.records]
        assert any(
            f"F11 partial: per-domain backtester dispatch for {domain!r} not yet implemented" in m
            for m in msgs
        )

    def test_weather_does_not_invoke_generic_backtester(self) -> None:
        """The remaining partial domain must NOT fall through to the generic
        loader (which would produce all-zero metrics — the failure mode
        F11 is meant to surface)."""
        from unittest.mock import patch

        from sibyl.autopilot.retrain_loop import _run_walk_forward

        with patch("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester") as mock_generic:
            _run_walk_forward(
                domain="weather",
                model_dir="models/x",
                backtest_window_days=30,
            )
        mock_generic.assert_not_called()


class TestNHLDispatch:
    """F11.nhl: domain=nhl dispatches to NHLBacktester (postgres nhl_games),
    win-prob metrics (hit_rate ← directional accuracy, ic ← Brier skill)."""

    def test_nhl_dispatches_to_nhl_backtester(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        import sibyl.domains.nhl.backtest  # noqa: F401
        import sibyl.domains.nhl.db  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        preds = [
            SimpleNamespace(predicted_win_prob=0.7, home_won=True),
            SimpleNamespace(predicted_win_prob=0.3, home_won=False),
            SimpleNamespace(predicted_win_prob=0.6, home_won=True),
            SimpleNamespace(predicted_win_prob=0.7, home_won=False),  # wrong
        ]
        sr = SimpleNamespace(predictions=preds)
        mock_report = SimpleNamespace(season_reports=[sr])
        mock_backtester = MagicMock()
        mock_backtester.run.return_value = mock_report

        with (
            patch(
                "sibyl.domains.nhl.backtest.NHLBacktester",
                return_value=mock_backtester,
            ) as mock_cls,
            patch("sibyl.domains.nhl.db.NHLDatabase"),
            patch("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester") as mock_generic,
        ):
            metrics = _run_walk_forward(
                domain="nhl", model_dir="models/nhl_v1", backtest_window_days=90
            )

        mock_cls.assert_called_once()
        mock_backtester.run.assert_called_once()
        mock_generic.assert_not_called()
        assert metrics["hit_rate"] == 0.75
        # brier_sum = 0.09+0.09+0.16+0.49 = 0.83; brier=0.2075; skill=0.17
        assert abs(metrics["ic"] - 0.17) < 0.01

    def test_nhl_backtest_failure_is_fail_soft(self) -> None:
        """A backtester error must degrade to {} (NO_BASELINE), not crash."""
        from unittest.mock import patch

        import sibyl.domains.nhl.db  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        with patch("sibyl.domains.nhl.db.NHLDatabase", side_effect=RuntimeError("no db")):
            metrics = _run_walk_forward(
                domain="nhl", model_dir="models/nhl_v1", backtest_window_days=90
            )
        assert metrics == {}


class TestMLBDispatch:
    """F11.mlb: domain=mlb dispatches to MLBBacktester (postgres mlb_games)."""

    def test_mlb_dispatches_to_mlb_backtester(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        import sibyl.domains.mlb.backtest  # noqa: F401
        import sibyl.domains.mlb.db  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        preds = [
            SimpleNamespace(predicted_win_prob=0.8, home_won=True),
            SimpleNamespace(predicted_win_prob=0.4, home_won=False),
        ]
        mock_report = SimpleNamespace(season_reports=[SimpleNamespace(predictions=preds)])
        mock_backtester = MagicMock()
        mock_backtester.run.return_value = mock_report

        with (
            patch(
                "sibyl.domains.mlb.backtest.MLBBacktester",
                return_value=mock_backtester,
            ) as mock_cls,
            patch("sibyl.domains.mlb.db.MLBDatabase"),
            patch("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester") as mock_generic,
        ):
            metrics = _run_walk_forward(
                domain="mlb", model_dir="models/mlb_v2", backtest_window_days=90
            )

        mock_cls.assert_called_once()
        mock_backtester.run.assert_called_once()
        mock_generic.assert_not_called()
        assert metrics["hit_rate"] == 1.0  # both correct


class TestEconomicsDispatch:
    """F11.economics: domain=economics dispatches to EconomicsBacktester
    (FOMC/CPI/GDP/payrolls event history); hit_rate ← accuracy, ic ← Brier skill."""

    def test_economics_dispatches_to_economics_backtester(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        import sibyl.domains.economics.backtest  # noqa: F401
        import sibyl.domains.economics.model  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        mock_result = SimpleNamespace(n_events=12, accuracy=0.75, brier_score=0.20)
        mock_backtester = MagicMock()
        mock_backtester.run.return_value = mock_result

        with (
            patch(
                "sibyl.domains.economics.backtest.EconomicsBacktester",
                return_value=mock_backtester,
            ) as mock_bt_cls,
            patch("sibyl.domains.economics.model.EconomicsPredictionModel"),
            patch("sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester") as mock_generic,
        ):
            mock_bt_cls.generate_fed_events.return_value = []
            mock_bt_cls.generate_cpi_events.return_value = []
            mock_bt_cls.generate_gdp_events.return_value = []
            mock_bt_cls.generate_payrolls_events.return_value = []
            metrics = _run_walk_forward(
                domain="economics", model_dir="models/economics_v3", backtest_window_days=30
            )

        mock_backtester.run.assert_called_once()
        mock_generic.assert_not_called()
        assert metrics["hit_rate"] == 0.75
        assert abs(metrics["ic"] - (1.0 - 0.20 / 0.25)) < 1e-9  # 1 - 0.8 = 0.2

    def test_economics_zero_events_returns_empty(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        import sibyl.domains.economics.backtest  # noqa: F401
        import sibyl.domains.economics.model  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        mock_backtester = MagicMock()
        mock_backtester.run.return_value = SimpleNamespace(
            n_events=0, accuracy=0.0, brier_score=0.0
        )

        with (
            patch(
                "sibyl.domains.economics.backtest.EconomicsBacktester",
                return_value=mock_backtester,
            ) as mock_bt_cls,
            patch("sibyl.domains.economics.model.EconomicsPredictionModel"),
        ):
            mock_bt_cls.generate_fed_events.return_value = []
            mock_bt_cls.generate_cpi_events.return_value = []
            mock_bt_cls.generate_gdp_events.return_value = []
            mock_bt_cls.generate_payrolls_events.return_value = []
            metrics = _run_walk_forward(
                domain="economics", model_dir="models/economics_v3", backtest_window_days=30
            )
        assert metrics == {}

    def test_economics_threads_model_dir_into_model(self) -> None:
        """P0-2 regression: the evaluator MUST construct the model with the
        model_dir it was given — that dir holds the Bayesian posterior (the
        entire weekly-retrain artifact). The pre-fix default-construction
        scored the SAME rule-based model for prod AND candidate → identical
        metrics → certain rejection → posterior frozen for months."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        import sibyl.domains.economics.backtest  # noqa: F401
        import sibyl.domains.economics.model  # noqa: F401
        from sibyl.autopilot.retrain_loop import _run_walk_forward

        mock_backtester = MagicMock()
        mock_backtester.run.return_value = SimpleNamespace(
            n_events=4, accuracy=0.5, brier_score=0.25
        )

        with (
            patch(
                "sibyl.domains.economics.backtest.EconomicsBacktester",
                return_value=mock_backtester,
            ) as mock_bt_cls,
            patch("sibyl.domains.economics.model.EconomicsPredictionModel") as mock_model_cls,
        ):
            mock_bt_cls.generate_fed_events.return_value = []
            mock_bt_cls.generate_cpi_events.return_value = []
            mock_bt_cls.generate_gdp_events.return_value = []
            mock_bt_cls.generate_payrolls_events.return_value = []
            _run_walk_forward(
                domain="economics",
                model_dir="models/economics_bayesian_20260726_0230",
                backtest_window_days=30,
            )

        mock_model_cls.assert_called_once_with(model_dir="models/economics_bayesian_20260726_0230")


class TestEconomicsCandidateOutputDir:
    """P0-2: economics candidates must train into a DURABLE dated models/ dir
    (its trainer honors --output; a tempdir candidate dies on reboot — gmk /tmp
    is tmpfs — and a promoted one would leave production pointing at a vanished
    path). The dir name keeps the ``_bayesian`` token so the registry scanner's
    domain inference (split on "_bayesian") resolves to "economics"."""

    def test_economics_output_dir_is_dated_models_dir(
        self, tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)  # the trainer mkdirs output_dir relative to cwd
        captured: dict = {}

        def fake_runner(cmd, **kwargs):  # noqa: ANN001
            captured["cmd"] = list(cmd)
            return _make_completed(returncode=1, stderr="stop here — cmd captured")

        cfg = AutopilotConfig(audit_path=str(audit_path))
        outcome = run_once("economics", cfg, tmp_registry, train_runner=fake_runner)

        assert outcome.decision == "train_failed"  # deliberate short-circuit
        out_flag = captured["cmd"][captured["cmd"].index("--output") + 1]
        assert out_flag.startswith(str(Path("models") / "economics_bayesian_"))
        assert "tmp" not in out_flag.split("/")[0]

    def test_non_economics_domains_keep_tempdir(
        self, tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        captured: dict = {}

        def fake_runner(cmd, **kwargs):  # noqa: ANN001
            captured["cmd"] = list(cmd)
            return _make_completed(returncode=1, stderr="stop here")

        cfg = AutopilotConfig(audit_path=str(audit_path))
        run_once("nfl", cfg, tmp_registry, train_runner=fake_runner, season_check=lambda *_: None)
        out_flag = captured["cmd"][captured["cmd"].index("--output") + 1]
        assert "sibyl_autopilot_nfl_" in out_flag


# ---------------------------------------------------------------------------
# §3 Leaderboard-based canary lookup
# ---------------------------------------------------------------------------


class TestLeaderboardCanaryLookup:
    """The 2026-05-23 publisher fix tags recs with the variant name
    (``equities_v8c_shadow``), not the model id (``equities_v8c``). The
    StrategyAttribution lookup keyed by model_id therefore returns nothing.
    The leaderboard fallback (data/tournament/leaderboard_latest.json) is
    the canonical per-model rollup post-fix.
    """

    def _write_leaderboard(self, tmp_path: Path, rows: list[dict]) -> None:
        out = tmp_path / "data" / "tournament" / "leaderboard_latest.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"ranking": rows}))

    def test_leaderboard_metric_resolves_sharpe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.autopilot.retrain_loop import _leaderboard_metric

        monkeypatch.chdir(tmp_path)
        self._write_leaderboard(
            tmp_path,
            [
                {
                    "name": "equities_v8c_shadow",
                    "domain": "equities",
                    "model_id": "equities_v8c",
                    "sharpe_30d": 1.42,
                    "n_filled": 20,
                    "wins_30d": 14,
                }
            ],
        )

        sharpe = _leaderboard_metric("equities", "equities_v8c", "sharpe")
        assert sharpe == pytest.approx(1.42)
        hit_rate = _leaderboard_metric("equities", "equities_v8c", "hit_rate")
        assert hit_rate == pytest.approx(14 / 20)
        # IC is intentionally not in the variant leaderboard.
        assert _leaderboard_metric("equities", "equities_v8c", "ic") is None

    def test_leaderboard_metric_missing_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.autopilot.retrain_loop import _leaderboard_metric

        monkeypatch.chdir(tmp_path)
        # No file written → None
        assert _leaderboard_metric("equities", "equities_v8c", "sharpe") is None
        # File present but no matching row
        self._write_leaderboard(
            tmp_path,
            [
                {
                    "name": "crypto_baseline",
                    "domain": "crypto",
                    "model_id": "crypto_v16b",
                    "sharpe_30d": 0.7,
                    "n_filled": 10,
                    "wins_30d": 5,
                }
            ],
        )
        assert _leaderboard_metric("equities", "equities_v8c", "sharpe") is None

    def test_attribution_proxy_prefers_leaderboard_over_metrics_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Leaderboard wins over metrics.json when both are present."""
        from sibyl.autopilot.retrain_loop import _attribution_proxy_metric

        monkeypatch.chdir(tmp_path)
        self._write_leaderboard(
            tmp_path,
            [
                {
                    "name": "equities_v8c_shadow",
                    "domain": "equities",
                    "model_id": "equities_v8c",
                    "sharpe_30d": 1.42,
                    "n_filled": 20,
                    "wins_30d": 14,
                }
            ],
        )
        # Also write a metrics.json with a different sharpe — should be ignored.
        mp = tmp_path / "models" / "equities_v8c"
        mp.mkdir(parents=True)
        (mp / "metrics.json").write_text(json.dumps({"sharpe": 0.05}))

        sharpe = _attribution_proxy_metric("equities", "equities_v8c", "sharpe")
        assert sharpe == pytest.approx(1.42)

    def test_attribution_proxy_falls_back_to_metrics_json_when_no_leaderboard(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sibyl.autopilot.retrain_loop import _attribution_proxy_metric

        monkeypatch.chdir(tmp_path)
        # Force the rec-queue lookup into a tmp dir so we don't read whatever
        # the real repo's data/recommendations contains.
        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "sibyl_data"))
        mp = tmp_path / "models" / "equities_v8c"
        mp.mkdir(parents=True)
        (mp / "metrics.json").write_text(json.dumps({"sharpe": 0.42}))

        sharpe = _attribution_proxy_metric("equities", "equities_v8c", "sharpe")
        assert sharpe == pytest.approx(0.42)


# ---------------------------------------------------------------------------
# eval-newest mode (flywheel audit #5): evaluate the model the domain's own
# retrain cadence already produced instead of training a duplicate.
# ---------------------------------------------------------------------------


def _newest_cfg(audit_path: Path) -> AutopilotConfig:
    from sibyl.autopilot.retrain_loop import _DomainConfig

    cfg = AutopilotConfig(audit_path=str(audit_path))
    cfg.domains["crypto"] = _DomainConfig(evaluate_newest=True)
    return cfg


def test_evaluate_newest_skips_training_and_evaluates_freshest(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )
    # Two on-freshness experimentals; the newer one must be picked.
    tmp_registry.register(
        _entry(
            "crypto_20260610_0000",
            "crypto",
            2,
            tmp_path / "c_a",
            registered_at="2026-06-10T00:00:00+00:00",
        )
    )
    tmp_registry.register(
        _entry(
            "crypto_20260610_0600",
            "crypto",
            3,
            tmp_path / "c_b",
            registered_at="2026-06-10T06:00:00+00:00",
        )
    )

    train_called = {"n": 0}

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        train_called["n"] += 1
        return _make_completed(returncode=0)

    # Crypto under the fail-closed DSR gate → candidate carries DSR inputs.
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.1, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
        ]
    )
    outcome = run_once(
        "crypto",
        _newest_cfg(audit_path),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert train_called["n"] == 0  # NO duplicate training
    assert outcome.candidate_model_id == "crypto_20260610_0600"  # newest
    assert outcome.decision == "promoted_to_shadow"


def test_evaluate_newest_no_candidate_when_only_prod_and_shadow(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )
    tmp_registry.register(
        _entry("crypto_v0", "crypto", 0, tmp_path / "crypto_v0", status="shadow_production")
    )
    outcome = run_once(
        "crypto",
        _newest_cfg(audit_path),
        tmp_registry,
        train_runner=lambda *a, **k: _make_completed(returncode=1),
        backtest_runner=lambda *a, **k: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_candidate"


def test_evaluate_newest_skips_deprecated_candidates(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )
    tmp_registry.register(
        _entry(
            "crypto_old",
            "crypto",
            2,
            tmp_path / "c_old",
            status="deprecated",
            registered_at="2026-06-10T09:00:00+00:00",
        )
    )
    tmp_registry.register(
        _entry(
            "crypto_fresh",
            "crypto",
            3,
            tmp_path / "c_fresh",
            registered_at="2026-06-10T06:00:00+00:00",
        )
    )
    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
            {"ic": 0.08, "sharpe": 0.7, "hit_rate": 0.5},
        ]
    )
    outcome = run_once(
        "crypto",
        _newest_cfg(audit_path),
        tmp_registry,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    # Picks the non-deprecated one even though the deprecated is newer.
    assert outcome.candidate_model_id == "crypto_fresh"


def test_default_domain_still_trains(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A domain without evaluate_newest keeps the train-own-candidate path."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )
    train_called = {"n": 0}

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        train_called["n"] += 1
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 trained")

    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
            {"ic": 0.12, "sharpe": 1.1, "hit_rate": 0.6},
        ]
    )
    run_once(
        "crypto",
        AutopilotConfig(audit_path=str(audit_path)),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert train_called["n"] == 1  # trained its own candidate


# ---------------------------------------------------------------------------
# Task #35: cumulative_trials → DSR/PBO n_trials (multiple-testing honesty)
# ---------------------------------------------------------------------------


def _write_tournament_state(path: Path, cumulative_trials: int) -> None:
    """Write a minimal TournamentState JSON with the given cumulative count."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "challengers": {},
                "rounds": [],
                "schema_version": 1,
                "cumulative_trials": cumulative_trials,
            }
        )
    )


def test_cumulative_trials_for_domain_reads_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup reads cumulative_trials straight from the tournament JSON."""
    import sibyl.research.tournament as trn

    state_file = tmp_path / "tournament_state_crypto.json"
    _write_tournament_state(state_file, 37)
    monkeypatch.setattr(trn, "default_state_path", lambda domain: state_file)
    assert _cumulative_trials_for_domain("crypto") == 37


def test_cumulative_trials_for_domain_missing_file_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No state file (count defaults to 0) → None (so the caller keeps the default)."""
    import sibyl.research.tournament as trn

    monkeypatch.setattr(trn, "default_state_path", lambda domain: tmp_path / "absent.json")
    assert _cumulative_trials_for_domain("crypto") is None


def test_cumulative_trials_for_domain_failsoft_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising lookup is swallowed and returns None — the gate must never crash."""
    import sibyl.research.tournament as trn

    def _boom(_domain: str) -> Path:
        raise RuntimeError("state path blew up")

    monkeypatch.setattr(trn, "default_state_path", _boom)
    assert _cumulative_trials_for_domain("equities") is None


def test_tighten_n_trials_raises_to_cumulative(monkeypatch: pytest.MonkeyPatch) -> None:
    """When cumulative > per-gate floor, n_trials is raised (a tightening)."""
    import sibyl.autopilot.retrain_loop as rl

    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: 200)
    out = _tighten_n_trials_with_cumulative(
        "equities", {"sharpe": 1.0, "n_observations": 252.0, "n_trials": 1.0}
    )
    assert out["n_trials"] == 200.0
    # Other inputs are preserved unchanged.
    assert out["sharpe"] == 1.0 and out["n_observations"] == 252.0


def test_tighten_n_trials_never_lowers(monkeypatch: pytest.MonkeyPatch) -> None:
    """cumulative < existing n_trials → keep existing (max(), never a loosening)."""
    import sibyl.autopilot.retrain_loop as rl

    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: 3)
    out = _tighten_n_trials_with_cumulative("equities", {"n_trials": 50.0})
    assert out["n_trials"] == 50.0


def test_tighten_n_trials_noop_without_dsr_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A domain that emits no n_trials (sports) is left untouched."""
    import sibyl.autopilot.retrain_loop as rl

    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: 500)
    metrics = {"ic": 0.1, "hit_rate": 0.6}
    out = _tighten_n_trials_with_cumulative("nfl", metrics)
    assert "n_trials" not in out
    assert out is metrics  # returned unchanged (same object)


def test_tighten_n_trials_failsoft_keeps_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No tournament state (lookup None) → the per-gate default is preserved."""
    import sibyl.autopilot.retrain_loop as rl

    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: None)
    out = _tighten_n_trials_with_cumulative("crypto", {"n_trials": 1.0})
    assert out["n_trials"] == 1.0


def _borderline_bt_iter():
    """prod/cand metrics where the candidate clears the canary gate (ic + hit
    wins, sharpe tie) and has a strong-at-n_trials=1 Sharpe that the DSR
    deflation can flip to a rejection once n_trials inflates."""
    return iter(
        [
            {"ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 1.0, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
        ]
    )


def test_run_once_promotes_borderline_when_few_trials(
    tmp_registry: ModelRegistry,
    audit_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Baseline: with no cumulative trials (n_trials stays 1) the candidate
    clears the DSR gate and is promoted. Pairs with the rejection test below."""
    import sibyl.autopilot.retrain_loop as rl

    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 ok")

    # Fail-soft: no tournament state → n_trials stays at the per-gate floor of 1.
    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: None)
    bt_vals = _borderline_bt_iter()
    outcome = run_once(
        "crypto",
        AutopilotConfig(audit_path=str(audit_path)),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "promoted_to_shadow"
    assert outcome.cand_metrics["n_trials"] == 1.0


def test_run_once_rejects_borderline_when_many_cumulative_trials(
    tmp_registry: ModelRegistry,
    audit_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SAME borderline candidate that promotes at n_trials=1 is REJECTED
    once the tournament's cumulative_trials inflates the DSR deflation — the
    multiple-testing tightening biting (Task #35)."""
    import sibyl.autopilot.retrain_loop as rl

    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 ok")

    # 500 challengers tested for the domain → a far higher DSR bar to clear.
    monkeypatch.setattr(rl, "_cumulative_trials_for_domain", lambda _d: 500)
    bt_vals = _borderline_bt_iter()
    outcome = run_once(
        "crypto",
        AutopilotConfig(audit_path=str(audit_path)),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "rejected"
    assert "overfitting" in outcome.reason.lower()
    # The audit log records the tightened n_trials the gate actually used.
    assert outcome.cand_metrics["n_trials"] == 500.0
    # And the candidate was deprecated, not left dangling.
    assert tmp_registry.get_shadow_production("crypto") is None


def test_select_newest_candidate_excludes_paper_active(tmp_registry, tmp_path):
    """WS1: an active ``paper_active`` model must NOT be re-selected as a fresh
    retrain/eval candidate — else the loop would overwrite a self-proving model
    mid-soak. Registers a newer paper_active + an older experimental; the picker
    must skip the (newer) paper_active and return the experimental."""
    from sibyl.autopilot.retrain_loop import _NON_CANDIDATE_STATUSES, _select_newest_candidate

    assert "paper_active" in _NON_CANDIDATE_STATUSES

    tmp_registry.register(
        _entry(
            "crypto_pa",
            "crypto",
            6,
            tmp_path / "crypto_pa",
            status="paper_active",
            registered_at="2026-07-17T00:00:00+00:00",  # newer
        )
    )
    tmp_registry.register(
        _entry(
            "crypto_exp",
            "crypto",
            7,
            tmp_path / "crypto_exp",
            status="experimental",
            registered_at="2026-07-16T00:00:00+00:00",  # older
        )
    )

    picked = _select_newest_candidate("crypto", tmp_registry)
    assert picked is not None
    assert picked.model_id == "crypto_exp"  # paper_active excluded despite being newer


# ---------------------------------------------------------------------------
# Promotion-gate blocker: arm the equities PBO gate + give the trainer-side
# ``pbo_gate_passed`` verdict a consumer (2026-08-01).
# ---------------------------------------------------------------------------


def _fake_equity_backtester(monkeypatch: pytest.MonkeyPatch, *, n_periods: int = 9) -> None:
    """Patch ``EquityBacktester`` so ``_run_equities_walk_forward`` runs offline."""

    class _FakeResult:
        sharpe_ratio = 1.3
        hit_rate = 0.58
        information_ratio = 0.9
        annualized_return = 0.12
        annualized_vol = 0.1
        max_drawdown = 0.08
        excess_return = 0.05
        tracking_error = 0.04

    _FakeResult.n_periods = n_periods  # type: ignore[attr-defined]

    class _FakeBacktester:
        def __init__(self, *a, **k) -> None:  # noqa: ANN002, ANN003
            pass

        def run(self, *, start: str, end: str) -> _FakeResult:  # noqa: ARG002
            return _FakeResult()

    import sibyl.domains.equities.backtest as bt_mod

    monkeypatch.setattr(bt_mod, "EquityBacktester", _FakeBacktester)


def _write_equities_metadata(model_dir: Path, metrics: dict) -> None:
    """Write the artifact shape the equities trainer ACTUALLY produces.

    ``EquitiesModelTrainer._save_artifacts`` writes ``metadata.json`` with the
    metrics NESTED under ``["metrics"]`` — it never writes ``metrics.json``
    (that is the crypto trainer's shape).
    """
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "metadata.json").write_text(json.dumps({"domain": "equities", "metrics": metrics}))


def test_equities_n_trials_is_held_at_one_pending_informative_observations() -> None:
    """The DSR branch is DELIBERATELY advisory for equities (panel, PR #1635).

    ``check_overfitting`` only hard-gates PBO at ``n_trials > 1``, so raising this
    floor arms the DSR. It is held at 1 because the units fix (per-period Sharpe
    against per-period n) and this tightening are different KINDS of change:
    the first corrects a wrong NUMBER, the second tightens a POLICY. Together
    they take the repo's fixture Sharpe of 1.3 annualized from DSR 0.9513 to
    0.1876 — freezing equities auto-promotion — and at n_observations ~ 4 nothing
    could distinguish "correctly rejected" from "rejected because starved".

    This is NOT a regression to the old advisory-by-accident state: the PBO
    fail-closed gate still bites, so insufficient evidence continues to block.
    Raise above 1 once n_observations >= 20, or once `deflated_sharpe_ratio`
    gains the cross-trial dispersion term.
    """
    from sibyl.autopilot.retrain_loop import _EQUITIES_DSR_N_TRIALS

    assert _EQUITIES_DSR_N_TRIALS == 1


def test_the_pbo_gate_still_bites_even_with_the_dsr_advisory() -> None:
    """The safety this change must NOT give back.

    Holding n_trials at 1 makes the DSR advisory, but a vacuous PBO — null, or
    resting on too few scorable folds — must still block. If this fails, the
    hold has silently restored the pre-PR state.
    """
    from sibyl.autopilot.overfitting_gate import PBO_VERDICT_KEY, pbo_verdict_reason

    # A FAILED trainer verdict blocks regardless of `require`.
    assert pbo_verdict_reason({PBO_VERDICT_KEY: False}) is not None
    # An ABSENT verdict blocks when required — the fail-closed case that catches
    # the artifacts already on disk carrying a vacuous PBO.
    assert pbo_verdict_reason({}, require=True) is not None
    # An uninterpretable verdict is not treated as a pass.
    assert pbo_verdict_reason({PBO_VERDICT_KEY: "maybe"}) is not None
    # A genuine PASS still promotes — the over-correction guard.
    assert pbo_verdict_reason({PBO_VERDICT_KEY: True}) is None


def test_equities_walk_forward_reads_the_trainer_verdict_from_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The equities artifact is ``metadata.json`` (metrics nested), not ``metrics.json``.

    Reading only ``metrics.json`` meant the trainer's real CPCV ``pbo``, its
    ``pbo_n_splits`` witness AND its ``pbo_gate_passed`` verdict never reached
    the gate for a single equities candidate.
    """
    _fake_equity_backtester(monkeypatch)
    model_dir = tmp_path / "equities_v8"
    _write_equities_metadata(
        model_dir,
        {
            "rank_ic": 0.14,
            "pbo": 0.31,
            "pbo_n_splits": 15,
            "pbo_gate_passed": True,
            "pbo_gate_reason": "PBO 0.310 < 0.50 over 15 folds.",
        },
    )

    metrics = _run_equities_walk_forward(str(model_dir), 252)

    assert metrics["pbo"] == 0.31
    assert metrics["pbo_n_splits"] == 15
    assert metrics["pbo_gate_passed"] is True
    assert "0.310" in str(metrics["pbo_gate_reason"])


def test_equities_walk_forward_threads_a_null_pbo_and_failed_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CPCV run that scored no folds writes ``pbo: null`` + a FAILED verdict.

    Float coercion used to DROP both (``float(None)`` raises; the reason is a
    string), erasing every trace of the unmeasurable run.
    """
    _fake_equity_backtester(monkeypatch)
    model_dir = tmp_path / "equities_v9"
    _write_equities_metadata(
        model_dir,
        {
            "pbo": None,
            "pbo_n_splits": 0,
            "pbo_gate_passed": False,
            "pbo_gate_reason": "PBO GATE FAILED (no evidence): CPCV scored 0 fold(s)",
        },
    )

    metrics = _run_equities_walk_forward(str(model_dir), 252)

    assert "pbo" in metrics and metrics["pbo"] is None
    assert metrics["pbo_gate_passed"] is False
    assert "no evidence" in str(metrics["pbo_gate_reason"])


def test_equities_train_command_requests_pbo() -> None:
    """The autopilot must ASK for the statistic it then fail-closes on.

    ``sibyl train equities`` computes no PBO by default
    (``EquitiesTrainerConfig.compute_pbo = False``), so without ``--pbo`` the
    verdict the gate requires could never exist.
    """
    from sibyl.autopilot.retrain_loop import _resolve_train_command

    cmd = _resolve_train_command("equities", Path("/tmp/out"))
    assert "--pbo" in cmd
    # Not imposed on domains whose trainers write no verdict.
    assert "--pbo" not in _resolve_train_command("nfl", Path("/tmp/out"))


def _equities_bt_pair(cand_extra: dict) -> object:
    """prod/cand metric pair where the candidate cleanly wins the canary gate."""
    return iter(
        [
            {
                "ic": 0.10,
                "sharpe": 2.0,
                "hit_rate": 0.55,
                "n_observations": 252,
                "n_trials": 2,
            },
            {
                "ic": 0.12,
                "sharpe": 2.4,
                "hit_rate": 0.60,
                "n_observations": 252,
                "n_trials": 2,
                **cand_extra,
            },
        ]
    )


def _run_equities_once(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path, cand_extra: dict
):
    tmp_registry.register(
        _entry("equities_v7", "equities", 7, tmp_path / "equities_v7", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("equities_v8", "equities", 8, tmp_path / "equities_v8"))
        return _make_completed(returncode=0, stdout="equities_v8 trained")

    bt_vals = _equities_bt_pair(cand_extra)
    return run_once(
        "equities",
        AutopilotConfig(audit_path=str(audit_path)),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )


def test_run_once_equities_blocked_by_failed_trainer_pbo_gate(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """A trainer-side PBO FAIL must block promotion — the verdict needs a consumer.

    The raw ``pbo``/``pbo_n_splits`` here sail through every PRE-EXISTING check
    (0.2 < 0.5 over 15 real folds), so the trainer verdict is the only thing
    that can reject this candidate.
    """
    outcome = _run_equities_once(
        tmp_registry,
        audit_path,
        tmp_path,
        {
            "pbo": 0.2,
            "pbo_n_splits": 15,
            "pbo_gate_passed": False,
            "pbo_gate_reason": "PBO GATE FAILED: trainer-side threshold breach",
        },
    )
    assert outcome.decision == "rejected"
    assert "pbo_gate_passed" in outcome.reason
    assert tmp_registry.get_shadow_production("equities") is None


def test_run_once_equities_blocked_when_trainer_verdict_missing(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Fail-closed: a MISSING ``pbo_gate_passed`` must not read as a pass."""
    outcome = _run_equities_once(
        tmp_registry, audit_path, tmp_path, {"pbo": 0.2, "pbo_n_splits": 15}
    )
    assert outcome.decision == "rejected"
    assert "pbo_gate_passed" in outcome.reason
    assert tmp_registry.get_shadow_production("equities") is None


def test_run_once_equities_promotes_with_passing_trainer_pbo_gate(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Over-correction guard: a clean, MEASURED, passing candidate still promotes."""
    outcome = _run_equities_once(
        tmp_registry,
        audit_path,
        tmp_path,
        {
            "pbo": 0.2,
            "pbo_n_splits": 15,
            "pbo_gate_passed": True,
            "pbo_gate_reason": "PBO 0.200 < 0.50 over 15 folds.",
        },
    )
    assert outcome.decision == "promoted_to_shadow"
    shadow = tmp_registry.get_shadow_production("equities")
    assert shadow is not None and shadow.model_id == "equities_v8"


def test_run_once_crypto_unaffected_by_the_equities_verdict_requirement(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """The crypto trainer writes no ``pbo_gate_passed`` — requiring one there
    would block every crypto candidate. The requirement is equities-scoped."""
    tmp_registry.register(
        _entry("crypto_v1", "crypto", 1, tmp_path / "crypto_v1", status="production")
    )

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        tmp_registry.register(_entry("crypto_v2", "crypto", 2, tmp_path / "crypto_v2"))
        return _make_completed(returncode=0, stdout="crypto_v2 ok")

    bt_vals = iter(
        [
            {"ic": 0.10, "sharpe": 2.0, "hit_rate": 0.55, "n_observations": 180, "n_trials": 1},
            {"ic": 0.12, "sharpe": 2.4, "hit_rate": 0.60, "n_observations": 180, "n_trials": 1},
        ]
    )
    outcome = run_once(
        "crypto",
        AutopilotConfig(audit_path=str(audit_path)),
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *a, **k: next(bt_vals),
    )
    assert outcome.decision == "promoted_to_shadow"


def test_read_trainer_metrics_preserves_non_numeric_values(tmp_path: Path) -> None:
    """The reader the PBO verdict travels through must not float-coerce.

    ``_read_metrics_json`` maps every value through ``float()`` and silently
    DROPS what fails — a null ``pbo`` and the ``pbo_gate_reason`` string both
    vanish, which is exactly how a failed run reached the gate looking clean.
    """
    from sibyl.autopilot.retrain_loop import _read_metrics_json, _read_trainer_metrics

    model_dir = tmp_path / "equities_vX"
    _write_equities_metadata(
        model_dir,
        {"pbo": None, "pbo_gate_passed": False, "pbo_gate_reason": "no evidence", "ic": 0.1},
    )

    lossless = _read_trainer_metrics(model_dir)
    assert lossless["pbo"] is None
    assert lossless["pbo_gate_passed"] is False
    assert lossless["pbo_gate_reason"] == "no evidence"
    assert lossless["ic"] == 0.1

    # The legacy float-only reader is unchanged for its numeric callers.
    (model_dir / "metrics.json").write_text(json.dumps({"ic": 0.1, "note": "hi"}))
    numeric = _read_metrics_json(model_dir / "metrics.json")
    assert numeric == {"ic": 0.1}


# ---------------------------------------------------------------------------
# OPS #2967 — train_timeout_seconds wired from config into run_once
# ---------------------------------------------------------------------------


def test_train_timeout_seconds_loaded_from_toml(tmp_path: Path) -> None:
    """AutopilotConfig.load() parses train_timeout_seconds from TOML."""
    toml = tmp_path / "ap.toml"
    toml.write_text(
        "[defaults]\ntrain_timeout_seconds = 900\n\n[domains.equities]\ntrain_timeout_seconds = 1800\n"
    )
    cfg = AutopilotConfig.load(toml)
    assert cfg.train_timeout_seconds == 900
    assert cfg.for_domain("equities").train_timeout_seconds == 1800
    # A domain without an override inherits the default.
    assert cfg.for_domain("nfl").train_timeout_seconds == 900


def test_run_once_uses_config_train_timeout(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """run_once passes domain_cfg.train_timeout_seconds to the training subprocess.

    Without this, each domain defaults to 21600s (6h), and the 7-domain sweep
    can exceed the 12h systemd TimeoutStartSec (OPS #2967).
    """
    recorded: list[int] = []

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        recorded.append(kwargs.get("timeout", -1))
        tmp_registry.register(_entry("crypto_v99", "crypto", 99, tmp_path / "crypto_v99"))
        return _make_completed(returncode=0, stdout="crypto_v99 ok")

    cfg = AutopilotConfig(train_timeout_seconds=900, audit_path=str(audit_path))
    run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *_: {},
    )
    assert recorded == [900], f"Expected timeout=900, got {recorded}"


def test_train_timeout_seconds_defaults_to_none_and_inherits_kwarg(
    tmp_registry: ModelRegistry, audit_path: Path, tmp_path: Path
) -> None:
    """Omitting the key means INHERIT run_once's timeout_seconds kwarg — not 0, not 3600.

    ``None`` is the sentinel: a config that says nothing about training budget
    must not silently override a caller that passed one explicitly.
    """
    cfg = AutopilotConfig(audit_path=str(audit_path))
    assert cfg.train_timeout_seconds is None
    assert cfg.for_domain("crypto").train_timeout_seconds is None

    recorded: list[int] = []

    def fake_runner(cmd, **kwargs):  # noqa: ANN001
        recorded.append(kwargs.get("timeout", -1))
        tmp_registry.register(_entry("crypto_v99", "crypto", 99, tmp_path / "crypto_v99"))
        return _make_completed(returncode=0, stdout="crypto_v99 ok")

    run_once(
        "crypto",
        cfg,
        tmp_registry,
        train_runner=fake_runner,
        backtest_runner=lambda *_: {},
        timeout_seconds=1234,
    )
    assert recorded == [1234], f"Expected the kwarg to be inherited, got {recorded}"


def test_train_timeout_seconds_zero_rejected_at_load(tmp_path: Path) -> None:
    """0 is REJECTED at config load — it must never silently mean "no cap"."""
    toml = tmp_path / "ap.toml"
    toml.write_text("[defaults]\ntrain_timeout_seconds = 0\n")
    with pytest.raises(ValueError, match="train_timeout_seconds must be > 0"):
        AutopilotConfig.load(toml)


def test_train_timeout_seconds_negative_rejected_at_load(tmp_path: Path) -> None:
    """Negatives are rejected at config load, same as 0."""
    toml = tmp_path / "ap.toml"
    toml.write_text("[defaults]\ntrain_timeout_seconds = -1\n")
    with pytest.raises(ValueError, match="train_timeout_seconds must be > 0"):
        AutopilotConfig.load(toml)


def test_train_timeout_seconds_zero_rejected_in_domain_override(tmp_path: Path) -> None:
    """A per-domain 0 is rejected too, and the error names the offending section."""
    toml = tmp_path / "ap.toml"
    toml.write_text(
        "[defaults]\ntrain_timeout_seconds = 900\n\n[domains.nfl]\ntrain_timeout_seconds = 0\n"
    )
    with pytest.raises(ValueError, match=r"\[domains\.nfl\].*train_timeout_seconds must be > 0"):
        AutopilotConfig.load(toml)


def test_shipped_autopilot_toml_train_caps_fit_the_systemd_budget() -> None:
    """The shipped config's per-domain caps must hold the arithmetic in its own comment.

    Regression guard for the OPS #2967 hole: nfl/mlb/nhl/weather originally had
    NO override, so they inherited [defaults] 3600 and the sweep's expected
    total was ~12.2h against a 12h TimeoutStartSec — the comment claimed 10.2h.
    """
    cfg = AutopilotConfig.load(Path(__file__).parents[3] / "configs" / "autopilot.toml")
    caps = {d: cfg.for_domain(d).train_timeout_seconds for d in ("nfl", "mlb", "nhl", "weather")}
    assert caps == {"nfl": 1800, "mlb": 1800, "nhl": 1800, "weather": 1800}
    assert cfg.for_domain("equities").train_timeout_seconds == 7200
    assert cfg.for_domain("economics").train_timeout_seconds == 3600

    backtest = {d: cfg.for_domain(d).backtest_timeout_seconds for d in _VALID_DOMAINS}
    assert set(backtest.values()) == {1800}, backtest

    # Expected budget, as documented in configs/autopilot.toml (2 backtests per
    # domain: candidate + production baseline; crypto trains nothing).
    expected = (
        4 * (1800 + 2 * 1800)  # nfl/mlb/nhl/weather = 21600
        + 2 * 1800  # crypto: evaluate_newest, no train = 3600
        + (3600 + 2 * 60)  # economics ~= 3720
        + (7200 + 2 * 300)  # equities ~= 7800
    )
    assert expected == 36720
    assert expected < 43200, "expected sweep budget must stay under TimeoutStartSec=43200"
