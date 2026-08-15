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
        # The ceiling scales as (4 * n) // 200 = 0 at this n=10 test scale, so
        # ANY pooled firing count above zero must fail the verdict; 5 firings
        # also exceeds the k=4 ceiling at every accepted design n.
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


# ─────────────────── panel-hardening round (#1826 review) ────────────────────


class TestFailClosedBoundaries:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def _shard_with_gated(self, cfg, shard, n_shards, gated_list):
        res = _result(cfg, shard, n_shards, reps=len(gated_list))
        res.artifact.gated_per_replicate = list(gated_list)
        res.artifact.gated_slots = sum(gated_list)
        return res

    def test_exposure_exactly_at_cap_proceeds(self, tool, tmp_path):
        # A5-5.4 froze a CLOSED band [25%, 98%]: exactly 98.0% gated is INSIDE
        # the band and must proceed to the criteria (the sweep's '≥98%' prose
        # is the looser restatement; the kernel doc's band is the frozen one).
        cfg = ExperimentConfig()
        per = [628, 628, 628, 628, 624]  # sums 3136 = 0.98 × (5 × 640)
        _write_shard_files(
            tmp_path,
            [
                self._shard_with_gated(cfg, 0, 2, per),
                self._shard_with_gated(cfg, 1, 2, per),
            ],
        )
        report = tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)
        assert report.ok is True  # 6272/6400 == 0.98 exactly → inside the band

    def test_exposure_one_slot_above_cap_voids(self, tool, tmp_path):
        cfg = ExperimentConfig()
        per_hi = [629, 628, 628, 628, 624]  # 3137 → pooled 6273/6400 > 0.98
        per = [628, 628, 628, 628, 624]
        _write_shard_files(
            tmp_path,
            [
                self._shard_with_gated(cfg, 0, 2, per_hi),
                self._shard_with_gated(cfg, 1, 2, per),
            ],
        )
        with pytest.raises(RuntimeError, match="VOID"):
            tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)

    def test_zero_expected_slots_refuses_not_passes(self, tool):
        # a degenerate pooled artifact must not sail under the cap as 0.0
        art = _artifact(ExperimentConfig(), 0, 1)
        art.expected_slots = 0
        with pytest.raises(RuntimeError, match="expected_slots"):
            tool.assert_exposure_within_band(art)

    def test_duplicate_shard_alias_refused(self, tool, tmp_path):
        # 'rsi_canary_null_03' and 'rsi_canary_null_3' both parse to shard 3 —
        # a silent double-count of one shard's counters and slopes. Refuse.
        cfg = ExperimentConfig()
        res = _result(cfg, 3, 12)
        _write_shard_files(tmp_path, [res])
        import shutil as _sh

        _sh.copy(
            tmp_path / "rsi_canary_null_3.artifact.pkl",
            tmp_path / "rsi_canary_null_03.artifact.pkl",
        )
        with pytest.raises(RuntimeError, match="duplicate|collision|unrecognized"):
            tool.pooled_verdict(tmp_path, cfg, expected_total_reps=5)

    def test_result_slope_series_must_match_replicate_count(self, tool, tmp_path):
        # a result carrying 5 replicates but 4 slopes would silently hand the
        # pooled slope CI the wrong sample — refuse per shard.
        cfg = ExperimentConfig()
        r0, r1 = _result(cfg, 0, 2), _result(cfg, 1, 2)
        r0.slope_deltas = r0.slope_deltas[:-1]
        _write_shard_files(tmp_path, [r0, r1])
        with pytest.raises(RuntimeError, match="shard 0.*slope"):
            tool.pooled_verdict(tmp_path, cfg, expected_total_reps=10)


class TestStdoutCrossCheckHardening:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def test_two_summary_lines_refused(self, tool, tmp_path):
        # crash-rerun lane can append a second summary — first-match-wins would
        # silently check the aborted one; exactly one line is required.
        cfg = ExperimentConfig()
        _write_shard_files(tmp_path / "replay", [_result(cfg, 0, 1)])
        out = tmp_path / "attempt3"
        out.mkdir()
        line = "CANARY-NULL SHARD 0: reps=5 decision_false_promo=0 gate_pass_reps=1 mirror_rej=0\n"
        (out / "shard_0.out").write_text(line + line)
        with pytest.raises(RuntimeError, match="exactly one"):
            tool.crosscheck_stdout_counters(tmp_path / "replay", out)

    def test_shard_id_inside_file_must_match_filename(self, tool, tmp_path):
        cfg = ExperimentConfig()
        _write_shard_files(tmp_path / "replay", [_result(cfg, 0, 1)])
        out = tmp_path / "attempt3"
        out.mkdir()
        (out / "shard_0.out").write_text(
            "CANARY-NULL SHARD 7: reps=5 decision_false_promo=0 gate_pass_reps=1 mirror_rej=0\n"
        )
        with pytest.raises(RuntimeError, match="shard 0.*says shard 7|shard id"):
            tool.crosscheck_stdout_counters(tmp_path / "replay", out)

    def test_zero_result_pickles_is_not_verified(self, tool, tmp_path):
        (tmp_path / "replay").mkdir()
        (tmp_path / "attempt3").mkdir()
        with pytest.raises(RuntimeError, match="no result pickles"):
            tool.crosscheck_stdout_counters(tmp_path / "replay", tmp_path / "attempt3")


class TestIdentityAndCliHardening:
    @pytest.fixture(scope="class")
    def tool(self):
        return _load_script("rsi_pool_verdict")

    def test_empty_dirs_do_not_verify(self, tool, tmp_path):
        (tmp_path / "replay").mkdir()
        (tmp_path / "attempt3").mkdir()
        with pytest.raises(RuntimeError, match="no artifacts"):
            tool.verify_replay_identity(tmp_path / "replay", tmp_path / "attempt3")

    def test_main_requires_verify_against(self, tool, monkeypatch, tmp_path, capsys):
        # the binding path must be fail-closed BY CONSTRUCTION: without the
        # attempt-3 dir the identity + stdout steps cannot run, so main() must
        # refuse to PARSE (argparse 'required'), not merely stumble later on an
        # empty directory — the stderr assertion pins the refusal mechanism.
        monkeypatch.setattr("sys.argv", ["rsi_pool_verdict.py", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            tool.main()
        assert exc.value.code == 2
        assert "required" in capsys.readouterr().err

    def test_unexpected_exception_exits_2_not_traceback(self, tool, monkeypatch, tmp_path):
        # exit-code contract: 0 = PASS, 2 = FAIL/VOID/refusal. A corrupt pickle
        # must land in 2 (scripted adjudication), not a raw traceback exit 1.
        cfg = ExperimentConfig()
        replay = tmp_path / "replay"
        attempt = tmp_path / "attempt3"
        _write_shard_files(replay, [_result(cfg, 0, 1)])
        _write_shard_files(attempt, [_result(cfg, 0, 1)])
        (attempt / "shard_0.out").write_text(
            "CANARY-NULL SHARD 0: reps=5 decision_false_promo=0 gate_pass_reps=1 mirror_rej=0\n"
        )
        (replay / "rsi_canary_null_0.result.pkl").write_bytes(b"not a pickle")
        monkeypatch.setattr(
            "sys.argv",
            ["rsi_pool_verdict.py", str(replay), "--verify-against", str(attempt)],
        )
        with pytest.raises(SystemExit) as exc:
            tool.main()
        assert exc.value.code == 2


class TestShardDriverHardening:
    @pytest.fixture(scope="class")
    def shard_script(self):
        return _load_script("rsi_canary_null_shard")

    def test_persist_refuses_none_artifact(self, shard_script, tmp_path):
        cfg = ExperimentConfig()
        res = _result(cfg, 0, 1)
        res.artifact = None
        with pytest.raises(RuntimeError, match="no artifact"):
            shard_script.persist_outputs(
                res, shard=0, nshards=1, geometry_sha="c" * 64, out_dir=tmp_path
            )

    def test_empty_out_dir_env_is_unset(self, shard_script, monkeypatch):
        # Path("") is cwd — an empty env var must mean 'default', not 'here'
        monkeypatch.setenv("RSI_RUN3_OUT_DIR", "")
        assert shard_script.resolve_out_dir() == shard_script.ARTIFACT_DIR

    def test_geometry_expectation_mismatch_refuses(self, shard_script, monkeypatch):
        monkeypatch.setenv("RSI_RUN3_EXPECT_GEOMETRY_SHA", "d" * 64)
        with pytest.raises(RuntimeError, match="geometry.*mismatch|mismatch.*geometry"):
            shard_script.assert_expected_geometry("e" * 64)
        monkeypatch.setenv("RSI_RUN3_EXPECT_GEOMETRY_SHA", "e" * 64)
        shard_script.assert_expected_geometry("e" * 64)  # no raise
        monkeypatch.delenv("RSI_RUN3_EXPECT_GEOMETRY_SHA")
        shard_script.assert_expected_geometry("f" * 64)  # unset → no expectation
