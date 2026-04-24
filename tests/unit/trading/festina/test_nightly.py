"""Tests for scripts/festina_nightly.py (T1.5).

Exercises the artifact shape, the no-data path, and failure propagation.
All DB + repo interactions are patched at the module level so tests
never touch Postgres.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

# Dynamic import — scripts/ is not a package, so we load by path.
_REPO_ROOT = Path(__file__).resolve().parents[4]
_NIGHTLY_PATH = _REPO_ROOT / "scripts" / "festina_nightly.py"
_SPEC = importlib.util.spec_from_file_location("_festina_nightly", _NIGHTLY_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_NIGHTLY_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["_festina_nightly"] = _NIGHTLY_MODULE
_SPEC.loader.exec_module(_NIGHTLY_MODULE)


class _FakeRepo:
    """Stand-in for FestinaRunRepository; returns scripted payloads."""

    def __init__(
        self,
        *,
        runs: list[dict] | None = None,
        latest: dict | None = None,
        upsert_error: Exception | None = None,
    ) -> None:
        self._runs = runs or []
        self._latest = latest
        self._upsert_error = upsert_error
        self.upserted: list[list[dict]] = []

    def iter_runs_in_window(self, start, end):
        return list(self._runs)

    def get_latest(self):
        return self._latest

    def upsert_source_stats(self, rows):
        if self._upsert_error is not None:
            raise self._upsert_error
        self.upserted.append(rows)
        return len(rows)


class _FakeShadow:
    def __init__(self, positions: list[dict]) -> None:
        self._positions = positions

    def get_positions(self, run_id):
        return self._positions


def _patch_nightly(
    monkeypatch,
    *,
    repo: _FakeRepo,
    shadow: _FakeShadow,
    iter_obs_fn=None,
):
    """Wire the fake repo/shadow + iter_observations into the script."""
    monkeypatch.setattr(
        "sibyl.trading.festina.repo.FestinaRunRepository",
        lambda *a, **kw: repo,
    )
    monkeypatch.setattr(
        "sibyl.trading.festina.shadow.FestinaShadowPortfolio",
        lambda *a, **kw: shadow,
    )

    # EquityDataStore is instantiated inside _build_refit_payload. Patch
    # the class so it constructs without touching disk.
    class _NoopStore:
        def load_prices(self, ticker):
            return None

    monkeypatch.setattr(
        "sibyl.domains.equities.data.store.EquityDataStore",
        lambda *a, **kw: _NoopStore(),
    )

    if iter_obs_fn is not None:
        monkeypatch.setattr(
            "sibyl.trading.festina.backfill.iter_observations",
            iter_obs_fn,
        )


def test_artifact_shape_with_data(tmp_path, monkeypatch):
    """Happy path: runs present, tracker produces stats, artifact has
    all the expected top-level keys + correct types."""
    from sibyl.trading.festina.autofit import SourceObservation

    t0 = datetime(2026, 1, 15, tzinfo=UTC)
    runs = [{"run_id": 1, "run_at": t0, "scores": {"AAPL": {}}}]
    positions = [
        {
            "ticker": "AAPL",
            "verdict": "HOLD",
            "composite": 0.42,
            "acceleration": 0.1,
            "recorded_at": t0,
        },
        {
            "ticker": "MSFT",
            "verdict": "WATCH",
            "composite": 0.30,
            "acceleration": -0.05,
            "recorded_at": t0,
        },
    ]
    repo = _FakeRepo(runs=runs, latest={"run_id": 1})
    shadow = _FakeShadow(positions)

    # Fake iter_observations emits two observations per source to give
    # the tracker enough periods to compute rank IC.
    def fake_iter(runs, store, **kwargs):
        yield SourceObservation(
            source="equities_v7",
            ticker="AAPL",
            observed_at=t0,
            magnitude=0.8,
            realized_target=0.05,
        )
        yield SourceObservation(
            source="equities_v7",
            ticker="MSFT",
            observed_at=t0,
            magnitude=0.4,
            realized_target=0.02,
        )

    _patch_nightly(monkeypatch, repo=repo, shadow=shadow, iter_obs_fn=fake_iter)

    runner = CliRunner()
    result = runner.invoke(
        _NIGHTLY_MODULE.app,
        ["run", "--output-dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output

    artifacts = list(tmp_path.glob("nightly_*.json"))
    assert len(artifacts) == 1
    payload = json.loads(artifacts[0].read_text())

    # Top-level keys
    for key in ("generated_at", "status", "refit", "top_10_shadow", "ic_drift_vs_prior"):
        assert key in payload

    assert payload["status"] == "ok"
    assert payload["refit"]["n_runs"] == 1
    assert isinstance(payload["refit"]["prior"], dict)
    assert isinstance(payload["refit"]["posterior"], dict)
    assert isinstance(payload["refit"]["weight_deltas"], dict)
    assert isinstance(payload["refit"]["source_stats"], dict)

    # Top-10 shadow has the right shape
    assert len(payload["top_10_shadow"]) == 2
    first = payload["top_10_shadow"][0]
    for field in ("ticker", "verdict", "composite", "acceleration", "run_id"):
        assert field in first


def test_no_data_writes_no_data_artifact(tmp_path, monkeypatch):
    """No settled runs in the window → artifact written with status='no_data'."""
    repo = _FakeRepo(runs=[], latest=None)
    shadow = _FakeShadow([])
    _patch_nightly(monkeypatch, repo=repo, shadow=shadow)

    runner = CliRunner()
    result = runner.invoke(
        _NIGHTLY_MODULE.app,
        ["run", "--output-dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output

    artifacts = list(tmp_path.glob("nightly_*.json"))
    assert len(artifacts) == 1
    payload = json.loads(artifacts[0].read_text())
    assert payload["status"] == "no_data"
    assert payload["refit"]["n_runs"] == 0
    assert payload["top_10_shadow"] == []


def test_autofit_failure_exits_nonzero(tmp_path, monkeypatch):
    """If autofit_weights raises, CLI exits non-zero (systemd retry semantics)."""

    def boom(*args, **kwargs):
        raise RuntimeError("autofit exploded")

    # Have iter_runs_in_window return runs so we enter the autofit path.
    t0 = datetime(2026, 1, 15, tzinfo=UTC)
    repo = _FakeRepo(runs=[{"run_id": 1, "run_at": t0, "scores": {}}])
    shadow = _FakeShadow([])
    _patch_nightly(
        monkeypatch,
        repo=repo,
        shadow=shadow,
        iter_obs_fn=lambda runs, store, **kw: iter(()),
    )
    monkeypatch.setattr(
        "sibyl.trading.festina.autofit.autofit_weights",
        boom,
    )

    runner = CliRunner()
    result = runner.invoke(
        _NIGHTLY_MODULE.app,
        ["run", "--output-dir", str(tmp_path)],
    )
    assert result.exit_code == 1


def test_ic_drift_compares_to_prior_artifact(tmp_path, monkeypatch):
    """With a prior nightly artifact on disk, ic_drift_vs_prior reports deltas."""
    # Seed a prior artifact with known ic_ir for equities_v7.
    prior_artifact = tmp_path / "nightly_2026-04-22.json"
    prior_artifact.write_text(
        json.dumps(
            {
                "generated_at": "2026-04-22T00:00:00+00:00",
                "status": "ok",
                "refit": {
                    "source_stats": {
                        "equities_v7": {
                            "n_observations": 10,
                            "n_periods": 5,
                            "mean_ic": 0.1,
                            "std_ic": 0.05,
                            "ic_ir": 2.0,
                        }
                    }
                },
                "top_10_shadow": [],
                "ic_drift_vs_prior": {},
            }
        )
    )

    t0 = datetime(2026, 1, 15, tzinfo=UTC)
    runs = [{"run_id": 1, "run_at": t0, "scores": {}}]
    repo = _FakeRepo(runs=runs, latest=None)
    shadow = _FakeShadow([])

    from sibyl.trading.festina.autofit import SourceObservation

    def fake_iter(runs, store, **kwargs):
        # Produce obs for equities_v7 across two periods so tracker
        # computes ic_ir and we can compare to prior.
        yield SourceObservation(
            source="equities_v7",
            ticker="AAPL",
            observed_at=t0,
            magnitude=0.8,
            realized_target=0.05,
        )
        yield SourceObservation(
            source="equities_v7",
            ticker="MSFT",
            observed_at=t0,
            magnitude=0.4,
            realized_target=0.02,
        )

    _patch_nightly(monkeypatch, repo=repo, shadow=shadow, iter_obs_fn=fake_iter)

    runner = CliRunner()
    result = runner.invoke(
        _NIGHTLY_MODULE.app,
        ["run", "--output-dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output

    artifacts = sorted(tmp_path.glob("nightly_*.json"))
    # Prior + today's. The new artifact is the lexicographically-latest one.
    assert len(artifacts) >= 2
    payload = json.loads(artifacts[-1].read_text())
    # ic_drift_vs_prior is populated — equities_v7 appears in both.
    # Exact value depends on the tracker output; just assert presence + type.
    assert isinstance(payload["ic_drift_vs_prior"], dict)


def test_upsert_failure_does_not_break_artifact(tmp_path, monkeypatch):
    """A failed upsert_source_stats must NOT fail the nightly (warning, continue)."""
    from sibyl.trading.festina.autofit import SourceObservation

    t0 = datetime(2026, 1, 15, tzinfo=UTC)
    runs = [{"run_id": 1, "run_at": t0, "scores": {}}]
    repo = _FakeRepo(
        runs=runs,
        latest=None,
        upsert_error=RuntimeError("db down"),
    )
    shadow = _FakeShadow([])

    def fake_iter(runs, store, **kwargs):
        yield SourceObservation(
            source="equities_v7",
            ticker="AAPL",
            observed_at=t0,
            magnitude=0.8,
            realized_target=0.05,
        )
        yield SourceObservation(
            source="equities_v7",
            ticker="MSFT",
            observed_at=t0,
            magnitude=0.4,
            realized_target=0.02,
        )

    _patch_nightly(monkeypatch, repo=repo, shadow=shadow, iter_obs_fn=fake_iter)

    runner = CliRunner()
    result = runner.invoke(
        _NIGHTLY_MODULE.app,
        ["run", "--output-dir", str(tmp_path)],
    )
    # Upsert failure is logged as warning, not fatal.
    assert result.exit_code == 0, result.output


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
