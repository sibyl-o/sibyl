"""Tests for the advisory LLM self-consistency guard."""

from __future__ import annotations

import pytest

from sibyl.llm.self_consistency import (
    ConsistencyReport,
    SelfConsistencyConfig,
    consistency_report,
    run_self_consistency,
)


class TestConsistencyReport:
    def test_empty(self):
        r = consistency_report([], low_confidence_std=0.1)
        assert r == ConsistencyReport((), 0.0, 0.0, 0.0, 0, False)

    def test_single_value_has_zero_dispersion(self):
        r = consistency_report([0.7], low_confidence_std=0.1)
        assert r.n == 1
        assert r.stdev == 0.0
        assert r.spread == 0.0
        assert r.low_confidence is False

    def test_tight_cluster_is_high_confidence(self):
        r = consistency_report([0.70, 0.72, 0.69], low_confidence_std=0.15)
        assert r.low_confidence is False
        assert r.mean == pytest.approx(0.703, abs=0.01)

    def test_dispersed_samples_flag_low_confidence(self):
        r = consistency_report([0.2, 0.9, 0.5], low_confidence_std=0.15)
        assert r.low_confidence is True
        assert r.spread == pytest.approx(0.7)

    def test_threshold_is_strict_inequality(self):
        # stdev of [0.0, 0.4] is exactly 0.2 (population); threshold 0.2 → not flagged.
        r = consistency_report([0.0, 0.4], low_confidence_std=0.2)
        assert r.stdev == pytest.approx(0.2)
        assert r.low_confidence is False


class TestConfig:
    def test_default_is_disabled(self):
        cfg = SelfConsistencyConfig()
        assert cfg.k == 1
        assert cfg.enabled is False

    def test_k_gt_1_enables(self):
        assert SelfConsistencyConfig(k=3).enabled is True

    def test_from_env_default_dark(self, monkeypatch):
        monkeypatch.delenv("SIBYL_LLM_CONSISTENCY_K", raising=False)
        cfg = SelfConsistencyConfig.from_env()
        assert cfg.enabled is False

    def test_from_env_reads_k_temps_std(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_CONSISTENCY_K", "4")
        monkeypatch.setenv("SIBYL_LLM_CONSISTENCY_TEMPS", "0.3, 0.6, 0.9")
        monkeypatch.setenv("SIBYL_LLM_CONSISTENCY_STD", "0.25")
        cfg = SelfConsistencyConfig.from_env()
        assert cfg.k == 4
        assert cfg.temperatures == (0.3, 0.6, 0.9)
        assert cfg.low_confidence_std == 0.25

    def test_from_env_malformed_falls_back_to_dark_default(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_CONSISTENCY_K", "not-an-int")
        monkeypatch.setenv("SIBYL_LLM_CONSISTENCY_STD", "garbage")
        cfg = SelfConsistencyConfig.from_env()
        assert cfg.k == 1
        assert cfg.low_confidence_std == pytest.approx(0.15)


class TestRunSelfConsistency:
    def test_disabled_is_noop_and_does_not_resample(self):
        calls: list[float] = []

        def resample(t: float) -> float:
            calls.append(t)
            return 0.5

        out = run_self_consistency(0.7, resample, config=SelfConsistencyConfig(k=1), label="t")
        assert out is None
        assert calls == []  # resample never invoked when disabled

    def test_baseline_always_first_sample(self):
        report = run_self_consistency(
            0.8,
            lambda _t: 0.8,
            config=SelfConsistencyConfig(k=3, low_confidence_std=0.5),
            label="t",
        )
        assert report is not None
        assert report.n == 3
        assert report.values[0] == 0.8

    def test_none_resamples_are_dropped(self):
        report = run_self_consistency(
            0.6,
            lambda _t: None,  # every resample fails to parse
            config=SelfConsistencyConfig(k=4),
            label="t",
        )
        assert report is not None
        assert report.n == 1  # only the baseline survived

    def test_resample_exception_is_swallowed(self):
        def boom(_t: float) -> float:
            raise RuntimeError("LLM down")

        # Must not propagate — advisory guard never breaks the caller.
        report = run_self_consistency(0.6, boom, config=SelfConsistencyConfig(k=3), label="t")
        assert report is not None
        assert report.n == 1

    def test_temperatures_cycle_when_k_exceeds_tuple(self):
        seen: list[float] = []

        def resample(t: float) -> float:
            seen.append(t)
            return 0.5

        run_self_consistency(
            0.5,
            resample,
            config=SelfConsistencyConfig(k=4, temperatures=(0.4, 0.7)),
            label="t",
        )
        # k-1 == 3 extra samples; temps cycle 0.4, 0.7, 0.4
        assert seen == [0.4, 0.7, 0.4]

    def test_per_call_threshold_override(self):
        # Dispersed samples; a loose override should NOT flag, tight WOULD.
        loose = run_self_consistency(
            0.1,
            lambda _t: 0.9,
            config=SelfConsistencyConfig(k=2, low_confidence_std=0.01),
            label="t",
            low_confidence_std=0.9,
        )
        assert loose is not None
        assert loose.low_confidence is False
