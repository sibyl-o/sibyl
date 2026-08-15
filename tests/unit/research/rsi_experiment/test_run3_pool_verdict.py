"""Run-3 replay-for-persistence tooling (2026-08-15 protocol).

Covers the three pieces the protocol froze BEFORE any attempt-3 artifact was
read: (1) the shard driver persists the full ``WorldSuiteResult`` (the pooled
slope-CI's input) alongside the canary artifact; (2) ``rsi_pool_verdict``
computes the BINDING pooled verdict — A5-5.4 acceptance bands (including the
98% exposure cap the sweep froze but nothing coded) BEFORE any criterion,
then ``WorldSuiteResult.verdict`` at design n; (3) the replay identity check
is field-exact and hard-fails on any divergence.
"""

from __future__ import annotations

import importlib.util
import pathlib
import pickle

import pytest

from sibyl.research.rsi_experiment.canary import CANARY_H, CANARY_K
from sibyl.research.rsi_experiment.nulls import (
    NullCalibrationArtifact,
    WorldSuiteResult,
    machinery_seed,
)
from sibyl.research.rsi_experiment.state import ExperimentConfig

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[4] / "scripts"


def _load_script(name: str):
    import sys

    spec = importlib.util.spec_from_file_location(f"{name}_under_test", _SCRIPTS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # dataclass creation inside the module resolves annotations through
    # sys.modules[cls.__module__] — register before exec or @dataclass raises
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _artifact(
    cfg: ExperimentConfig,
    shard: int,
    n_shards: int,
    *,
    reps: int = 5,
    gated_frac: float = 0.9,
) -> NullCalibrationArtifact:
    slots_per_rep = CANARY_K * 2 * CANARY_H * cfg.slots_per_block
    gated = [int(slots_per_rep * gated_frac)] * reps
    return NullCalibrationArtifact(
        config_hash=cfg.config_hash(),
        world="incumbent_generated",
        n_replicates=reps,
        k_pairs=CANARY_K,
        h_blocks=CANARY_H,
        max_armblock_pass_counts=[1.0] * reps,
        pooled_per_event_deltas=[0.0, 0.1],
        gated_slots=sum(gated),
        expected_slots=slots_per_rep * reps,
        gated_per_replicate=gated,
        shard_index=shard,
        n_shards=n_shards,
        inv_symmetric_passes=1,
        replicates_with_gate_pass=1,
        geometry_sha256="a" * 64,
        slot_level_passes=2,
        machinery_seeds=[
            machinery_seed(base_seed=1000 * shard, world="incumbent_generated", rep_index=i)
            for i in range(reps)
        ],
    )


def _result(
    cfg: ExperimentConfig,
    shard: int,
    n_shards: int,
    *,
    reps: int = 5,
    false_promotions: int = 0,
    rule_rejections: int = 0,
    slope: float = 0.0,
    gated_frac: float = 0.9,
) -> WorldSuiteResult:
    art = _artifact(cfg, shard, n_shards, reps=reps, gated_frac=gated_frac)
    res = WorldSuiteResult(world="incumbent_generated", n_replicates=reps)
    res.false_promotions = false_promotions
    res.rule_rejections = rule_rejections
    res.replicates_with_gate_pass = art.replicates_with_gate_pass
    res.promotion_count_reported = art.slot_level_passes
    # small spread so the CI has a nonzero SE and covers zero when slope==0
    res.slope_deltas = [slope + (0.001 if i % 2 else -0.001) for i in range(reps)]
    res.artifact = art
    return res


def _write_shard_files(dirpath: pathlib.Path, results: list[WorldSuiteResult]) -> None:
    dirpath.mkdir(parents=True, exist_ok=True)
    for res in results:
        s = res.artifact.shard_index
        with open(dirpath / f"rsi_canary_null_{s}.artifact.pkl", "wb") as f:
            pickle.dump(res.artifact, f)
        with open(dirpath / f"rsi_canary_null_{s}.result.pkl", "wb") as f:
            pickle.dump(res, f)


# ─────────────────────── shard-driver persistence ───────────────────────────


class TestShardPersistence:
    @pytest.fixture(scope="class")
    def shard_script(self):
        return _load_script("rsi_canary_null_shard")

    def test_persist_outputs_writes_result_with_slopes_and_counters(self, shard_script, tmp_path):
        cfg = ExperimentConfig()
        res = _result(cfg, 3, 12, false_promotions=1, rule_rejections=2, slope=0.5)
        res.artifact.shard_index = None  # driver stamps these
        res.artifact.n_shards = None
        res.artifact.geometry_sha256 = None

        shard_script.persist_outputs(
            res, shard=3, nshards=12, geometry_sha="b" * 64, out_dir=tmp_path
        )

        with open(tmp_path / "rsi_canary_null_3.artifact.pkl", "rb") as f:
            art = pickle.load(f)
        assert art.shard_index == 3 and art.n_shards == 12
        assert art.geometry_sha256 == "b" * 64
        with open(tmp_path / "rsi_canary_null_3.result.pkl", "rb") as f:
            loaded = pickle.load(f)
        # the pooled slope-CI's input survives the process now
        assert loaded.slope_deltas == res.slope_deltas
        assert loaded.false_promotions == 1
        assert loaded.rule_rejections == 2
        assert loaded.artifact.shard_index == 3
        assert loaded.artifact.geometry_sha256 == "b" * 64

    def test_out_dir_env_override_for_replay(self, shard_script, monkeypatch, tmp_path):
        # replay writes to its own directory; attempt-3 files are never touched
        monkeypatch.setenv("RSI_RUN3_OUT_DIR", str(tmp_path / "replay"))
        assert shard_script.resolve_out_dir() == tmp_path / "replay"
        monkeypatch.delenv("RSI_RUN3_OUT_DIR")
        assert shard_script.resolve_out_dir() == shard_script.ARTIFACT_DIR


# ─────────────────────── pooled binding verdict ──────────────────────────────


class TestPooledVerdict:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def test_healthy_pool_passes_and_sums_counters(self, tool, tmp_path):
        # NB: the ceiling scales as (4·n)//200 = 0 at n=10, so "healthy" at
        # this test scale means ZERO decision firings — the sum is pinned
        # through replicates_with_gate_pass instead.
        cfg = ExperimentConfig()
        _write_shard_files(tmp_path, [_result(cfg, 0, 2), _result(cfg, 1, 2)])
        report = tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)
        assert report.ok is True
        assert report.result.false_promotions == 0
        assert report.result.rule_rejections == 0
        assert report.result.n_replicates == 10
        assert report.result.replicates_with_gate_pass == 2
        assert len(report.result.slope_deltas) == 10
        assert "DECISION-level false promotions 0/10" in report.detail

    def test_decision_ceiling_fails_pooled_verdict(self, tool, tmp_path):
        # ceiling scales as (4 * n) // 200 → 0 at n=10, so one shard carrying
        # 1 firing... would pass at k=... use enough firings to exceed at any
        # scale: 5 firings in 10 reps exceeds every k ≤ 4-of-200 scaling.
        cfg = ExperimentConfig()
        _write_shard_files(
            tmp_path,
            [_result(cfg, 0, 2, false_promotions=3), _result(cfg, 1, 2, false_promotions=2)],
        )
        report = tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)
        assert report.ok is False
        assert "false promotions 5/10" in report.detail

    def test_exposure_cap_voids_before_any_criterion(self, tool, tmp_path):
        # ≥98% pooled gating = eligibility bypass (sweep §9): the run is VOID
        # and no criterion is read — even one that would obviously fail.
        cfg = ExperimentConfig()
        _write_shard_files(
            tmp_path,
            [
                _result(cfg, 0, 2, gated_frac=0.99, false_promotions=9),
                _result(cfg, 1, 2, gated_frac=0.99, false_promotions=9),
            ],
        )
        with pytest.raises(RuntimeError, match="VOID.*98%"):
            tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)

    def test_result_artifact_must_match_standalone_artifact(self, tool, tmp_path):
        # a result pickle from one generation paired with an artifact pickle
        # from another must refuse — the two files travel as a unit
        cfg = ExperimentConfig()
        r0, r1 = _result(cfg, 0, 2), _result(cfg, 1, 2)
        _write_shard_files(tmp_path, [r0, r1])
        r0.artifact.slot_level_passes += 1  # mutate AFTER standalone write
        with open(tmp_path / "rsi_canary_null_0.result.pkl", "wb") as f:
            pickle.dump(r0, f)
        with pytest.raises(RuntimeError, match="shard 0.*mismatch"):
            tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)


# ─────────────────────── replay identity check ───────────────────────────────


class TestReplayIdentity:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def test_identical_dirs_verify(self, tool, tmp_path):
        cfg = ExperimentConfig()
        results = [_result(cfg, 0, 2), _result(cfg, 1, 2)]
        _write_shard_files(tmp_path / "attempt3", results)
        _write_shard_files(tmp_path / "replay", results)
        tool.verify_replay_identity(tmp_path / "replay", tmp_path / "attempt3")  # no raise

    def test_single_float_divergence_hard_fails(self, tool, tmp_path):
        cfg = ExperimentConfig()
        base = [_result(cfg, 0, 2), _result(cfg, 1, 2)]
        _write_shard_files(tmp_path / "attempt3", base)
        diverged = [_result(cfg, 0, 2), _result(cfg, 1, 2)]
        diverged[1].artifact.pooled_per_event_deltas[0] += 1e-12  # floats are EXACT
        _write_shard_files(tmp_path / "replay", diverged)
        with pytest.raises(RuntimeError, match="DIVERGED.*shard 1"):
            tool.verify_replay_identity(tmp_path / "replay", tmp_path / "attempt3")

    def test_missing_attempt_artifact_hard_fails(self, tool, tmp_path):
        cfg = ExperimentConfig()
        _write_shard_files(tmp_path / "attempt3", [_result(cfg, 0, 2)])
        _write_shard_files(tmp_path / "replay", [_result(cfg, 0, 2), _result(cfg, 1, 2)])
        with pytest.raises(RuntimeError, match="shard 1"):
            tool.verify_replay_identity(tmp_path / "replay", tmp_path / "attempt3")


# ─────────────────────── stdout counter cross-check ──────────────────────────


class TestStdoutCrossCheck:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def test_parses_real_summary_line_format(self, tool):
        line = "CANARY-NULL SHARD 7: reps=17 decision_false_promo=1 gate_pass_reps=3 mirror_rej=0"
        parsed = tool.parse_shard_summary(line + "\nartifact saved\n")
        assert parsed == {
            "shard": 7,
            "reps": 17,
            "decision_false_promo": 1,
            "gate_pass_reps": 3,
            "mirror_rej": 0,
        }

    def test_counter_mismatch_vs_stdout_is_a_divergence(self, tool, tmp_path):
        cfg = ExperimentConfig()
        res = _result(cfg, 0, 1, false_promotions=1)
        _write_shard_files(tmp_path / "replay", [res])
        out = tmp_path / "attempt3"
        out.mkdir()
        (out / "shard_0.out").write_text(
            "CANARY-NULL SHARD 0: reps=5 decision_false_promo=0 gate_pass_reps=1 mirror_rej=0\n"
        )
        with pytest.raises(RuntimeError, match="DIVERGED.*shard 0.*decision_false_promo"):
            tool.crosscheck_stdout_counters(tmp_path / "replay", out)

    def test_matching_counters_pass(self, tool, tmp_path):
        cfg = ExperimentConfig()
        res = _result(cfg, 0, 1, false_promotions=1, rule_rejections=2)
        _write_shard_files(tmp_path / "replay", [res])
        out = tmp_path / "attempt3"
        out.mkdir()
        (out / "shard_0.out").write_text(
            "CANARY-NULL SHARD 0: reps=5 decision_false_promo=1 gate_pass_reps=1 mirror_rej=2\n"
        )
        tool.crosscheck_stdout_counters(tmp_path / "replay", out)  # no raise
