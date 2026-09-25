"""Tests for NFLCohortShadowDaemon (W5.1-followup)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.nfl.cohort_shadow_daemon import (
    NFLCohortShadowDaemon,
    NFLCohortShadowDaemonConfig,
)

# ─────────────────────────────────────────────────────────────────────
# Fakes — duck-type the runner + scanner + extractor
# ─────────────────────────────────────────────────────────────────────


class _FakeRunner:
    """Captures record_contract calls for assertion."""

    def __init__(self, model_ids: tuple[str, ...]) -> None:
        self.model_ids = model_ids
        self.calls: list[dict[str, Any]] = []

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict[str, Any],
        strategy: str = "nfl_cohort_shadow",
        orient: Any = None,  # #2338: the daemon now orients P(home) to each contract
    ) -> list[Any]:
        self.calls.append(
            {
                "contract_id": contract_id,
                "features": features,
                "base_signal": dict(base_signal),
                "strategy": strategy,
            }
        )
        return []


def _make_daemon(
    *,
    model_ids: tuple[str, ...] = ("nfl_v3", "nfl_bayesian"),
    contracts: list[dict[str, Any]] | None = None,
    extract: Any = None,
) -> tuple[NFLCohortShadowDaemon, _FakeRunner]:
    runner = _FakeRunner(model_ids)
    contracts = contracts if contracts is not None else _sample_contracts()
    extract_fn = extract or (lambda h, a, s, w: {"home_elo": 1500.0, "spread": -3.0})
    daemon = NFLCohortShadowDaemon(
        runner=runner,
        scan_contracts=lambda: contracts,
        extract_features=extract_fn,
        base_signal={"side": "yes"},
        cycle_seconds=60,
    )
    return daemon, runner


def _sample_contracts() -> list[dict[str, Any]]:
    return [
        {
            "contract_id": "KXNFLGAME-2026-W7-KC-BUF-KC",
            "is_home": True,
            "home_team": "KC",
            "away_team": "BUF",
            "season": 2026,
            "week": 7,
            "price_cents": 45,
            "side": "yes",
            "edge_cents": 3,
        },
        {
            "contract_id": "KXNFLGAME-2026-W7-DAL-PHI-DAL",
            "is_home": True,
            "home_team": "DAL",
            "away_team": "PHI",
            "season": 2026,
            "week": 7,
            "price_cents": 52,
            "side": "yes",
            "edge_cents": 0,
        },
    ]


# ─────────────────────────────────────────────────────────────────────
# Single-cycle behavior
# ─────────────────────────────────────────────────────────────────────


class TestCycle:
    def test_cycle_processes_every_contract(self) -> None:
        daemon, runner = _make_daemon()
        n = daemon.cycle()
        assert n == 2
        assert len(runner.calls) == 2
        ids = sorted(c["contract_id"] for c in runner.calls)
        assert ids[0].startswith("KXNFLGAME-")

    def test_cycle_records_one_feature_dict_per_model(self) -> None:
        daemon, runner = _make_daemon(model_ids=("nfl_v3", "nfl_v4", "nfl_bayesian"))
        daemon.cycle()
        assert len(runner.calls) == 2
        for call in runner.calls:
            assert set(call["features"].keys()) == {"nfl_v3", "nfl_v4", "nfl_bayesian"}

    def test_cycle_threads_base_signal(self) -> None:
        daemon, runner = _make_daemon()
        daemon.cycle()
        # base_signal should propagate side/price_cents/edge_cents per contract
        assert runner.calls[0]["base_signal"]["price_cents"] == 45
        assert runner.calls[1]["base_signal"]["price_cents"] == 52

    def test_extract_failure_isolated_to_one_contract(self) -> None:
        calls_made: list[str] = []

        def _extract(h: str, a: str, s: int, w: int) -> dict[str, float]:
            calls_made.append(f"{h}-{a}")
            if h == "DAL":
                raise RuntimeError("dal extract broken")
            return {"home_elo": 1.0}

        daemon, runner = _make_daemon(extract=_extract)
        daemon.cycle()
        # Both extracts attempted, but only KC successfully recorded.
        assert calls_made == ["KC-BUF", "DAL-PHI"]
        assert len(runner.calls) == 1
        assert daemon.stats.extract_failures == 1

    def test_scan_failure_returns_zero_and_does_not_raise(self) -> None:
        def _boom() -> list[dict[str, Any]]:
            raise RuntimeError("scanner is down")

        runner = _FakeRunner(("nfl_v3",))
        daemon = NFLCohortShadowDaemon(
            runner=runner,
            scan_contracts=_boom,
            extract_features=lambda h, a, s, w: {},
            cycle_seconds=60,
        )
        # Must not raise; loop continues to next cycle.
        n = daemon.cycle()
        assert n == 0
        assert daemon.stats.cycles_started == 1
        # cycles_succeeded is NOT incremented when scanner blows up;
        # this lets the dashboard distinguish scan-failure cycles from
        # zero-contract cycles.
        assert daemon.stats.cycles_succeeded == 0

    def test_malformed_contract_row_skipped(self) -> None:
        bad = [
            {
                "contract_id": "OK",
                "home_team": "KC",
                "away_team": "BUF",
                "season": 2026,
                "week": 7,
                "is_home": True,
            },  # fmt: skip
            {"home_team": "DAL"},  # missing contract_id + season + week
        ]
        daemon, runner = _make_daemon(contracts=bad)
        daemon.cycle()
        # Only the well-formed row reaches the runner.
        assert len(runner.calls) == 1
        assert runner.calls[0]["contract_id"] == "OK"


# ─────────────────────────────────────────────────────────────────────
# run_forever loop control
# ─────────────────────────────────────────────────────────────────────


class TestRunLoop:
    def test_max_cycles_honored(self) -> None:
        daemon, runner = _make_daemon()
        with patch("time.sleep") as sleep:
            daemon.run_forever(max_cycles=3)
        assert daemon.stats.cycles_started == 3
        # 3 cycles = 3 sleeps
        assert sleep.call_count == 3

    def test_stop_exits_the_loop(self) -> None:
        daemon, runner = _make_daemon()

        original = daemon.cycle

        def _cycle_then_stop() -> int:
            n = original()
            daemon.stop()
            return n

        with patch.object(daemon, "cycle", side_effect=_cycle_then_stop):
            with patch("time.sleep"):
                daemon.run_forever()

        assert daemon.stats.cycles_started == 1


# ─────────────────────────────────────────────────────────────────────
# TOML config loader
# ─────────────────────────────────────────────────────────────────────


class TestConfigFromToml:
    def test_loads_valid_toml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "paper_nfl_cohort.toml"
        config_path.write_text(
            """
cohort_version = "v1"
models_root = "models"
decisions_path = "data/validator_decisions.jsonl"
cycle_seconds = 1800

[[predictors]]
model_id = "nfl_v3"
model_kind = "xgboost_binary"

[[predictors]]
model_id = "nfl_bayesian"
model_kind = "bayesian"

[base_signal]
side = "yes"
"""
        )
        config = NFLCohortShadowDaemonConfig.from_toml(config_path)
        assert config.cohort_version == "v1"
        assert config.cycle_seconds == 1800
        assert len(config.predictors) == 2
        assert config.predictors[0]["model_id"] == "nfl_v3"
        assert config.base_signal["side"] == "yes"

    def test_missing_required_keys_raises(self, tmp_path: Path) -> None:
        config_path = tmp_path / "broken.toml"
        config_path.write_text("cohort_version = 'v1'\n[[predictors]]\nmodel_id='x'\n")
        with pytest.raises(ValueError, match="missing required keys"):
            NFLCohortShadowDaemonConfig.from_toml(config_path)

    def test_empty_predictors_raises(self, tmp_path: Path) -> None:
        config_path = tmp_path / "no_preds.toml"
        config_path.write_text(
            """
cohort_version = "v1"
models_root = "models"
decisions_path = "x.jsonl"
cycle_seconds = 60
"""
        )
        with pytest.raises(ValueError, match="no \\[\\[predictors\\]\\] entries"):
            NFLCohortShadowDaemonConfig.from_toml(config_path)


class TestBuildPredictorsSkipsMissing:
    """build_predictors must not abort the whole cohort when ONE member's
    model dir is missing (gmk 2026-06-04: config listed ``nfl_bayesian`` but
    only ``nfl_bayesian_v1`` was on disk → FileNotFoundError aborted all three
    predictors → daemon exit-0 → Restart= storm → start-limit-hit).
    """

    def _config(self, models_root: Path) -> NFLCohortShadowDaemonConfig:
        return NFLCohortShadowDaemonConfig(
            cohort_version="v1",
            models_root=models_root,
            decisions_path=models_root / "decisions.jsonl",
            cycle_seconds=1800,
            predictors=(
                {"model_id": "nfl_v3", "model_kind": "xgboost_binary"},
                {"model_id": "nfl_bayesian", "model_kind": "bayesian"},
                {"model_id": "nfl_v4", "model_kind": "xgboost_binary"},
            ),
        )

    def test_missing_member_skipped_survivors_returned(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        cfg = self._config(tmp_path)

        def fake_ctor(*, model_id: str, **_kw: Any) -> Any:
            if model_id == "nfl_bayesian":
                raise FileNotFoundError(f"model dir not found: {tmp_path / model_id}")
            return SimpleNamespace(model_id=model_id)

        with patch(
            "sibyl.domains.shared.tabular_single_expert.TabularSingleExpertPredictor",
            side_effect=fake_ctor,
        ):
            preds = NFLCohortShadowDaemon.build_predictors(cfg)

        assert [p.model_id for p in preds] == ["nfl_v3", "nfl_v4"]

    def test_all_missing_returns_empty(self, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        with patch(
            "sibyl.domains.shared.tabular_single_expert.TabularSingleExpertPredictor",
            side_effect=FileNotFoundError("nope"),
        ):
            preds = NFLCohortShadowDaemon.build_predictors(cfg)
        assert preds == []

    def test_config_error_still_propagates(self, tmp_path: Path) -> None:
        """A genuine config bug (unknown kind) must NOT be silently skipped —
        only missing-model (FileNotFoundError) is recoverable.
        """
        cfg = self._config(tmp_path)
        with patch(
            "sibyl.domains.shared.tabular_single_expert.TabularSingleExpertPredictor",
            side_effect=KeyError("unknown model_kind"),
        ):
            with pytest.raises(KeyError):
                NFLCohortShadowDaemon.build_predictors(cfg)
