"""Tests for NHLCohortShadowDaemon (W5.3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.nhl.cohort_shadow_daemon import (
    NHLCohortShadowDaemon,
    NHLCohortShadowDaemonConfig,
)


class _FakeRunner:
    def __init__(self, model_ids: tuple[str, ...]) -> None:
        self.model_ids = model_ids
        self.calls: list[dict[str, Any]] = []

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict[str, Any],
        strategy: str = "nhl_cohort_shadow",
        orient: Any = None,  # #2338: the daemon now orients P(home) to each contract
    ) -> list[Any]:
        self.calls.append(
            {"contract_id": contract_id, "features": features, "base_signal": dict(base_signal)}
        )
        return []


def _sample_contracts() -> list[dict[str, Any]]:
    return [
        {
            "contract_id": "KXNHLGAME-2026-TOR-BOS-TOR",
            "is_home": True,
            "game": {
                "home_team": "TOR",
                "away_team": "BOS",
                "game_date": "2026-05-20",
                "season": 2026,
            },
            "price_cents": 58,
            "side": "yes",
            "edge_cents": 3,
        },
        {
            "contract_id": "KXNHLGAME-2026-EDM-FLA-EDM",
            "is_home": True,
            "game": {
                "home_team": "EDM",
                "away_team": "FLA",
                "game_date": "2026-05-20",
                "season": 2026,
            },
            "price_cents": 51,
            "side": "yes",
            "edge_cents": 1,
        },
    ]


def _make_daemon(
    *,
    model_ids: tuple[str, ...] = ("nhl_v1", "nhl_bayesian_v1"),
    contracts: list[dict[str, Any]] | None = None,
    extract: Any = None,
) -> tuple[NHLCohortShadowDaemon, _FakeRunner]:
    runner = _FakeRunner(model_ids)
    contracts = contracts if contracts is not None else _sample_contracts()
    extract_fn = extract or (lambda g: {"goalie_quality": 0.91, "rest_diff": 0.0})
    daemon = NHLCohortShadowDaemon(
        runner=runner,
        scan_contracts=lambda: contracts,
        extract_features=extract_fn,
        base_signal={"side": "yes"},
        cycle_seconds=60,
    )
    return daemon, runner


class TestCycle:
    def test_cycle_processes_every_contract(self) -> None:
        daemon, runner = _make_daemon()
        assert daemon.cycle() == 2
        assert len(runner.calls) == 2

    def test_features_dict_per_model(self) -> None:
        daemon, runner = _make_daemon(model_ids=("nhl_v1", "nhl_v2", "nhl_bayesian_v1"))
        daemon.cycle()
        for call in runner.calls:
            assert set(call["features"].keys()) == {"nhl_v1", "nhl_v2", "nhl_bayesian_v1"}

    def test_base_signal_threaded(self) -> None:
        daemon, runner = _make_daemon()
        daemon.cycle()
        assert runner.calls[0]["base_signal"]["price_cents"] == 58
        assert runner.calls[1]["base_signal"]["price_cents"] == 51

    def test_extract_failure_isolated(self) -> None:
        calls_made: list[str] = []

        def _extract(game: dict) -> dict[str, float]:
            calls_made.append(game["home_team"])
            if game["home_team"] == "EDM":
                raise RuntimeError("edm broken")
            return {"x": 0.5}

        daemon, runner = _make_daemon(extract=_extract)
        daemon.cycle()
        assert calls_made == ["TOR", "EDM"]
        assert len(runner.calls) == 1
        assert daemon.stats.extract_failures == 1

    def test_scan_failure_no_raise(self) -> None:
        def _boom() -> list[dict[str, Any]]:
            raise RuntimeError("scanner down")

        runner = _FakeRunner(("nhl_v1",))
        daemon = NHLCohortShadowDaemon(
            runner=runner,
            scan_contracts=_boom,
            extract_features=lambda g: {},
            cycle_seconds=60,
        )
        assert daemon.cycle() == 0
        assert daemon.stats.cycles_started == 1
        assert daemon.stats.cycles_succeeded == 0

    def test_malformed_row_skipped(self) -> None:
        bad = [
            {"contract_id": "OK", "game": {"home_team": "TOR"}, "is_home": True},
            {"game": {"home_team": "VGK"}},  # missing contract_id
            {"contract_id": "BAD", "game": "not-a-dict"},
        ]
        daemon, runner = _make_daemon(contracts=bad)
        daemon.cycle()
        assert len(runner.calls) == 1
        assert runner.calls[0]["contract_id"] == "OK"


class TestRunLoop:
    def test_max_cycles(self) -> None:
        daemon, _ = _make_daemon()
        with patch("time.sleep") as sleep:
            daemon.run_forever(max_cycles=3)
        assert daemon.stats.cycles_started == 3
        assert sleep.call_count == 3

    def test_stop_exits_loop(self) -> None:
        daemon, _ = _make_daemon()
        original = daemon.cycle

        def _cycle_then_stop() -> int:
            n = original()
            daemon.stop()
            return n

        with patch.object(daemon, "cycle", side_effect=_cycle_then_stop):
            with patch("time.sleep"):
                daemon.run_forever()
        assert daemon.stats.cycles_started == 1


class TestConfigFromToml:
    def test_loads_valid(self, tmp_path: Path) -> None:
        cfg = tmp_path / "nhl.toml"
        cfg.write_text(
            """
cohort_version = "v1"
models_root = "models"
decisions_path = "data/validator_decisions.jsonl"
cycle_seconds = 1800

[[predictors]]
model_id = "nhl_v1"
model_kind = "xgboost_binary"

[[predictors]]
model_id = "nhl_bayesian_v1"
model_kind = "bayesian"
"""
        )
        config = NHLCohortShadowDaemonConfig.from_toml(cfg)
        assert config.cohort_version == "v1"
        assert len(config.predictors) == 2

    def test_missing_required(self, tmp_path: Path) -> None:
        cfg = tmp_path / "broken.toml"
        cfg.write_text("cohort_version = 'v1'\n[[predictors]]\nmodel_id='x'\n")
        with pytest.raises(ValueError, match="missing required keys"):
            NHLCohortShadowDaemonConfig.from_toml(cfg)

    def test_empty_predictors(self, tmp_path: Path) -> None:
        cfg = tmp_path / "nopred.toml"
        cfg.write_text(
            """
cohort_version = "v1"
models_root = "models"
decisions_path = "x.jsonl"
cycle_seconds = 60
"""
        )
        with pytest.raises(ValueError, match=r"no \[\[predictors\]\]"):
            NHLCohortShadowDaemonConfig.from_toml(cfg)
