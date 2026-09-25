"""Tests for the shared TabularCohortShadowRunner (W5.2)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.shared.cohort_runner import (
    CohortNotReadyError,
    CohortRecordResult,
    TabularCohortShadowRunner,
    load_cohort_until_ready,
)


class _FakePrediction:
    def __init__(self, probability: float, model_id: str, architecture: str) -> None:
        self.probability = probability
        self.model_id = model_id
        self.architecture = architecture
        self.metadata = {
            "model_id": model_id,
            "architecture": architecture,
        }


class _FakeTabularPredictor:
    def __init__(self, *, model_id: str, architecture: str, prob: float) -> None:
        self.model_id = model_id
        self.architecture = architecture
        self._prob = prob

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        return _FakePrediction(self._prob, self.model_id, self.architecture)


class TestDomainStamping:
    """The runner stamps ``signal.domain`` from the constructor arg —
    this is the load-bearing differentiation between NFL/MLB/NHL/etc."""

    def test_domain_stamped_into_signal(self) -> None:
        p = _FakeTabularPredictor(model_id="mlb_v1", architecture="xgboost", prob=0.6)
        runner = TabularCohortShadowRunner(domain="mlb", predictors=[p])

        captured: list[Any] = []
        with patch.object(
            runner, "_write_decision", side_effect=lambda s: captured.append(s) or True
        ):
            runner.record_contract(
                contract_id="KXMLBGAME-X",
                features={"mlb_v1": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
                strategy="mlb_cohort_shadow",
            )

        assert len(captured) == 1
        assert captured[0].domain == "mlb"
        assert captured[0].strategy == "mlb_cohort_shadow"

    def test_distinct_domain_per_runner(self) -> None:
        nfl_p = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.6)
        nhl_p = _FakeTabularPredictor(model_id="nhl_v1", architecture="xgb", prob=0.55)
        nfl_runner = TabularCohortShadowRunner(domain="nfl", predictors=[nfl_p])
        nhl_runner = TabularCohortShadowRunner(domain="nhl", predictors=[nhl_p])

        nfl_sigs: list[Any] = []
        nhl_sigs: list[Any] = []
        with patch.object(
            nfl_runner, "_write_decision", side_effect=lambda s: nfl_sigs.append(s) or True
        ):
            with patch.object(
                nhl_runner, "_write_decision", side_effect=lambda s: nhl_sigs.append(s) or True
            ):
                nfl_runner.record_contract(
                    contract_id="KXNFLGAME-X",
                    features={"nfl_v3": {"a": 1.0}},
                    base_signal={"side": "yes", "price_cents": 45},
                    strategy="nfl_cohort_shadow",
                )
                nhl_runner.record_contract(
                    contract_id="KXNHLGAME-Y",
                    features={"nhl_v1": {"a": 1.0}},
                    base_signal={"side": "yes", "price_cents": 60},
                    strategy="nhl_cohort_shadow",
                )

        assert nfl_sigs[0].domain == "nfl"
        assert nhl_sigs[0].domain == "nhl"


class TestConstructionInvariants:
    def test_requires_at_least_one_predictor(self) -> None:
        with pytest.raises(ValueError, match="requires at least one predictor"):
            TabularCohortShadowRunner(domain="nfl", predictors=[])

    def test_rejects_duplicate_model_ids(self) -> None:
        p1 = _FakeTabularPredictor(model_id="dup", architecture="xgb", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="dup", architecture="bayesian", prob=0.6)
        with pytest.raises(ValueError, match="duplicate predictor model_id"):
            TabularCohortShadowRunner(domain="mlb", predictors=[p1, p2])

    def test_record_contract_returns_one_result_per_predictor(self) -> None:
        p1 = _FakeTabularPredictor(model_id="a", architecture="xgb", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="b", architecture="bayesian", prob=0.7)
        runner = TabularCohortShadowRunner(domain="nhl", predictors=[p1, p2])
        with patch.object(runner, "_write_decision", return_value=True):
            results = runner.record_contract(
                contract_id="X",
                features={"a": {"x": 1.0}, "b": {"x": 1.0}},
                base_signal={"side": "yes"},
                strategy="nhl_cohort_shadow",
            )
        assert len(results) == 2
        assert all(isinstance(r, CohortRecordResult) for r in results)
        assert all(r.recorded for r in results)


# ── load_cohort_until_ready — idle-instead-of-exit-0 (NFL flap 2026-06-04) ──


class TestLoadCohortUntilReady:
    """The entrypoint must idle in place (never exit-0) on a staging gap so a
    Restart=always unit doesn't restart-storm to start-limit-hit (§C3)."""

    def test_returns_immediately_when_ready(self, tmp_path) -> None:
        cfg = tmp_path / "c.toml"
        cfg.write_text("x = 1\n")
        slept: list[float] = []
        out = load_cohort_until_ready(
            config_path=cfg,
            attempt=lambda: ("config", ["p1", "p2"]),
            log=logging.getLogger("t"),
            sleeper=slept.append,
        )
        assert out == ("config", ["p1", "p2"])
        assert slept == []  # ready first try → never slept

    def test_idles_while_config_missing_then_self_heals(self, tmp_path) -> None:
        cfg = tmp_path / "c.toml"  # does NOT exist yet
        slept: list[float] = []

        def _sleeper(_s: float) -> None:
            slept.append(_s)
            if len(slept) == 2:  # operator "stages" the config mid-idle
                cfg.write_text("x = 1\n")

        out = load_cohort_until_ready(
            config_path=cfg,
            attempt=lambda: ("config", ["p1"]),
            log=logging.getLogger("t"),
            recheck_seconds=300,
            sleeper=_sleeper,
        )
        assert out == ("config", ["p1"])
        assert slept == [300, 300]  # idled twice, then config appeared

    def test_idles_while_predictors_empty(self, tmp_path) -> None:
        cfg = tmp_path / "c.toml"
        cfg.write_text("x = 1\n")
        calls = {"n": 0}
        slept: list[float] = []

        def _attempt():
            calls["n"] += 1
            return ("config", ["p1"]) if calls["n"] >= 3 else None  # empty twice

        out = load_cohort_until_ready(
            config_path=cfg,
            attempt=_attempt,
            log=logging.getLogger("t"),
            sleeper=slept.append,
        )
        assert out == ("config", ["p1"])
        assert len(slept) == 2  # idled until predictors loaded

    def test_max_attempts_bounds_the_idle(self, tmp_path) -> None:
        cfg = tmp_path / "c.toml"  # never staged
        with pytest.raises(CohortNotReadyError):
            load_cohort_until_ready(
                config_path=cfg,
                attempt=lambda: None,
                log=logging.getLogger("t"),
                sleeper=lambda _s: None,
                max_attempts=3,
            )

    def test_real_config_error_propagates(self, tmp_path) -> None:
        cfg = tmp_path / "c.toml"
        cfg.write_text("malformed\n")

        def _attempt():
            raise ValueError("bad toml")

        # A genuine config error must surface, not idle forever.
        with pytest.raises(ValueError, match="bad toml"):
            load_cohort_until_ready(
                config_path=cfg,
                attempt=_attempt,
                log=logging.getLogger("t"),
                sleeper=lambda _s: None,
            )


class _FakeAlphaLedger:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    def record_prediction(self, signal: Any, **kw: Any) -> str:
        self.calls.append((signal, kw))
        return "pred-id"


class TestAlphaLedgerMirror:
    """WS1 PR-3: cohort decisions mirror into alpha_event_ledger under the
    challenger's FULL (model_id, model_version) identity, record_only, fail-soft."""

    def _runner(self, ledger: Any, versions: dict[str, int]) -> TabularCohortShadowRunner:
        p = _FakeTabularPredictor(model_id="mlb_chal", architecture="xgboost", prob=0.61)
        return TabularCohortShadowRunner(
            domain="mlb",
            predictors=[p],
            alpha_ledger=ledger,
            model_versions=versions,
        )

    def _record(self, runner: TabularCohortShadowRunner) -> None:
        with patch.object(runner, "_write_decision", return_value=True):
            runner.record_contract(
                contract_id="KXMLBGAME-Y",
                features={"mlb_chal": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
                strategy="mlb_cohort_shadow",
            )

    def test_mirror_records_with_full_identity_record_only(self) -> None:
        ledger = _FakeAlphaLedger()
        runner = self._runner(ledger, {"mlb_chal": 3})
        self._record(runner)
        assert len(ledger.calls) == 1
        signal, kw = ledger.calls[0]
        assert kw.get("record_only") is True
        assert signal.metadata["model_id"] == "mlb_chal"
        assert signal.metadata["model_version"] == 3
        assert signal.metadata.get("prediction_id")  # provenance minted

    def test_mirror_rows_land_unknown_because_nothing_is_attested(self) -> None:
        """prob_convention (PR-1): the cohort mirror records the RAW P(home wins) under
        side='yes' with no forecast_prob and no declaration. On an away ticker that is
        P(this contract NO) (#2315's home frame), so it must never be labelled p_yes.
        Driven through the REAL ledger writer to the INSERT."""
        import re as _re

        from sibyl.learning.alpha_event_ledger import AlphaEventLedger

        class _Db:
            def __init__(self) -> None:
                self.rows: list[dict[str, Any]] = []

            def execute(self, query: str, params: Any = None) -> None:
                if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
                    m = _re.search(r"alpha_event_ledger\s*\((.*?)\)\s*VALUES", query, _re.S)
                    cols = [c.strip() for c in m.group(1).split(",")]
                    self.rows.append(dict(zip(cols, params, strict=True)))

        db = _Db()
        self._record(self._runner(AlphaEventLedger(db=db), {"mlb_chal": 3}))
        assert len(db.rows) == 1, "vacuous: the mirror wrote nothing"
        assert db.rows[0].get("prob_convention") == "unknown", db.rows[0]
        assert db.rows[0].get("prob_convention_basis") is None, db.rows[0]

    def test_mirror_skips_honestly_without_a_registry_version(self, monkeypatch) -> None:
        """No version → no fabricated identity; the row is skipped, never guessed."""

        class _EmptyRegistry:
            def get(self, model_id: str):  # noqa: ANN202
                return None

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: _EmptyRegistry())
        ledger = _FakeAlphaLedger()
        runner = self._runner(ledger, {})  # no injected versions → registry path
        self._record(runner)
        assert ledger.calls == []

    def test_mirror_failure_never_breaks_the_cycle(self) -> None:
        class _BoomLedger:
            def record_prediction(self, signal: Any, **kw: Any) -> str:
                raise OSError("pg down")

        runner = self._runner(_BoomLedger(), {"mlb_chal": 3})
        self._record(runner)  # must not raise
        assert runner.stats.rows_recorded == 1  # JSONL write still counted
