"""Canary instrument hardening (#1895, amendment 2026-08-20).

Run 2's lesson, pinned as tests: 639/640 slots starved at the CLI timeout,
the composition was unrecoverable (memory-only), and the criteria fired on
one surviving slot. The instrument now (a) persists every slot to a durable
JSONL ledger, (b) REFUSES — distinct from HALT — when instrument-terminal
(ERROR) slots cross the pre-registered floors, and (c) resumes from the
ledger without ever re-drawing a committed slot.
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import numpy as np
import pytest

from sibyl.research.rsi_experiment.canary import (
    CANARY_H,
    CANARY_K,
    InstrumentRefusal,
    SlotLedger,
    evaluate_instrument_refusal,
    run_canary,
)
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import FittedGeometry, NullJitterGenerator
from sibyl.research.rsi_experiment.nulls import NullCalibrationArtifact
from sibyl.research.rsi_experiment.state import (
    Arm,
    ExperimentConfig,
    ProposalSlot,
    SlotRecord,
    SlotStatus,
)


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _make_batch(n_events: int = 40, n_days: int = 4, k_brackets: int = 8, seed: int = 3):
    rng = random.Random(seed)
    ladders, realized, days = [], [], []
    mus, sigmas, lo_edges, hi_edges = [], [], [], []
    for i in range(n_events):
        mu, s = 11.0 + rng.gauss(0, 0.01), 0.004 + 0.001 * rng.random()
        edges = np.linspace(mu - 2.5 * s, mu + 2.5 * s, k_brackets - 1)
        lo = np.concatenate([[-np.inf], edges])
        hi = np.concatenate([edges, [np.inf]])
        raw = np.clip(
            np.array([_norm_cdf((h - mu) / s) for h in hi])
            - np.array([_norm_cdf((lo_e - mu) / s) for lo_e in lo]),
            0,
            None,
        )
        lad = raw / raw.sum()
        u, acc, pick = rng.random(), 0.0, k_brackets - 1
        for j, p in enumerate(lad):
            acc += float(p)
            if u <= acc:
                pick = j
                break
        ladders.append(lad)
        realized.append(pick)
        days.append(i % n_days)
        mus.append(mu)
        sigmas.append(s)
        lo_edges.append(lo)
        hi_edges.append(hi)
    return EventBatch(ladders, realized, days), FittedGeometry(mus, sigmas, lo_edges, hi_edges)


FAST = ExperimentConfig(b_boot=200, slots_per_block=4)
_TOTAL_SLOTS = CANARY_K * CANARY_H * 2 * FAST.slots_per_block  # 8*2*2*4 = 128
_PER_ARM = _TOTAL_SLOTS // 2


def _artifact(cfg: ExperimentConfig) -> NullCalibrationArtifact:
    return NullCalibrationArtifact(
        config_hash=cfg.config_hash(),
        world="incumbent_generated",
        n_replicates=200,
        k_pairs=CANARY_K,
        h_blocks=CANARY_H,
        max_armblock_pass_counts=[0.0, 0.0, 1.0, 0.0, 2.0] * 40,
        pooled_per_event_deltas=[0.0, 0.1, -0.1] * 200,
    )


class _ErrorGen:
    """Every propose raises — the transport-dead instrument."""

    taxonomy = "error"

    def propose(self, seed, feedback):  # noqa: ARG002
        raise ConnectionError("CLI transport dead")


class _CountingNullFactory:
    """make_generator factory wrapping NullJitterGenerator, counting draws."""

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom
        self.proposals = 0

    def __call__(self, pair_id: int, physical_index: int):  # noqa: ARG002
        factory = self

        class _Gen:
            taxonomy = "null_jitter"

            def __init__(self) -> None:
                self._inner = NullJitterGenerator(factory.geom)

            def propose(self, seed, feedback):
                factory.proposals += 1
                return self._inner.propose(seed, feedback)

        return _Gen()


def _rec(arm: Arm, idx: int, status: SlotStatus) -> SlotRecord:
    r = SlotRecord(ProposalSlot(idx % CANARY_K, arm, 0, idx))
    r.finalize(status, detail="x" if status is SlotStatus.ERROR else "")
    return r


# ---------------- serialization round-trip -----------------------------------


class TestSlotRecordRows:
    def test_round_trip_preserves_every_field(self) -> None:
        r = SlotRecord(ProposalSlot(3, Arm.ADAPTIVE, 1, 7))
        r.proposal_taxonomy = "llm_density"
        r.fingerprint = "abc123"
        r.min_leg_lb = -0.25
        r.per_event_deltas = [0.5, -0.125]
        r.finalize(SlotStatus.FAIL, verdict_class="fail", detail="d")
        row = r.to_row()
        back = SlotRecord.from_row(json.loads(json.dumps(row)))
        assert back.slot.key == r.slot.key
        assert back.status is SlotStatus.FAIL
        assert back.verdict_class == "fail"
        assert back.fingerprint == "abc123"
        assert back.per_event_deltas == [0.5, -0.125]
        assert back.detail == "d"

    def test_none_deltas_survive_distinct_from_empty(self) -> None:
        r = SlotRecord(ProposalSlot(0, Arm.FROZEN, 0, 0))
        r.finalize(SlotStatus.ABSTAINED)
        back = SlotRecord.from_row(r.to_row())
        assert back.per_event_deltas is None


# ---------------- the refusal predicate (pure) --------------------------------


class TestRefusalPredicate:
    def test_no_errors_no_refusal(self) -> None:
        recs = [_rec(Arm.ADAPTIVE, i, SlotStatus.ABSTAINED) for i in range(100)]
        assert evaluate_instrument_refusal(recs, total_slots=640, per_arm_slots=320) is None

    def test_at_the_floor_exactly_still_runs(self) -> None:
        """>5%, not >=5%: the amendment's '> 32 of 640' is a strict exceed."""
        recs = [_rec(Arm.ADAPTIVE, i, SlotStatus.ERROR) for i in range(16)] + [
            _rec(Arm.FROZEN, i, SlotStatus.ERROR) for i in range(16)
        ]
        assert evaluate_instrument_refusal(recs, total_slots=640, per_arm_slots=320) is None

    def test_global_floor_exceeded_refuses_with_instrument_language(self) -> None:
        recs = [_rec(Arm.ADAPTIVE, i, SlotStatus.ERROR) for i in range(16)] + [
            _rec(Arm.FROZEN, i, SlotStatus.ERROR) for i in range(17)
        ]
        reason = evaluate_instrument_refusal(recs, total_slots=640, per_arm_slots=320)
        assert reason is not None and "instrument" in reason

    def test_per_arm_floor_catches_asymmetric_starvation(self) -> None:
        """32 errors all in ONE arm must refuse even though the global floor
        alone would tolerate them — throttle windows cluster in time and a
        sequentially-executed arm can starve alone (amendment §4.2)."""
        recs = [_rec(Arm.FROZEN, i, SlotStatus.ERROR) for i in range(17)]
        reason = evaluate_instrument_refusal(recs, total_slots=640, per_arm_slots=320)
        assert reason is not None and "arm" in reason

    def test_abstain_and_invalid_never_count(self) -> None:
        recs = [_rec(Arm.ADAPTIVE, i, SlotStatus.ABSTAINED) for i in range(300)] + [
            _rec(Arm.FROZEN, i, SlotStatus.INVALID_ARTIFACT) for i in range(300)
        ]
        assert evaluate_instrument_refusal(recs, total_slots=640, per_arm_slots=320) is None


# ---------------- ledger + refusal + resume, end to end ----------------------


class TestCanaryLedger:
    def test_every_slot_lands_in_the_ledger_with_a_verdict_json(self, tmp_path: Path) -> None:
        batch, geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        verdict_path = tmp_path / "verdict.json"
        run_canary(
            batch,
            _CountingNullFactory(geom),
            artifact=_artifact(FAST),
            config=FAST,
            ledger=ledger,
            verdict_path=verdict_path,
            provenance={"geometry_sha256": "gsha", "amendment": "2026-08-20"},
        )
        rows = ledger.load()
        assert len(rows) == _TOTAL_SLOTS
        assert all(r.status.terminal for r in rows.values())
        v = json.loads(verdict_path.read_text())
        assert v["refused"] is False
        assert "passed" in v and "reason" in v
        assert v["composition"]["total"] == _TOTAL_SLOTS
        assert v["provenance"]["geometry_sha256"] == "gsha"

    def test_a_dead_transport_refuses_early_and_files_no_criteria_verdict(
        self, tmp_path: Path
    ) -> None:
        batch, _geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        verdict_path = tmp_path / "verdict.json"
        with pytest.raises(InstrumentRefusal, match="instrument"):
            run_canary(
                batch,
                lambda pid, phys: _ErrorGen(),
                artifact=_artifact(FAST),
                config=FAST,
                ledger=ledger,
                verdict_path=verdict_path,
            )
        rows = ledger.load()
        assert 0 < len(rows) < _TOTAL_SLOTS, "refusal fires when crossed, not at the end"
        v = json.loads(verdict_path.read_text())
        assert v["refused"] is True
        assert "passed" not in v, "a refusal files NO criteria verdict — it is not a HALT"

    def test_resume_never_redraws_a_committed_slot(self, tmp_path: Path) -> None:
        batch, geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        first = _CountingNullFactory(geom)
        v1 = run_canary(batch, first, artifact=_artifact(FAST), config=FAST, ledger=ledger)
        assert first.proposals > 0
        second = _CountingNullFactory(geom)
        v2 = run_canary(
            batch, second, artifact=_artifact(FAST), config=FAST, ledger=SlotLedger(ledger.path)
        )
        assert second.proposals == 0, "every slot was terminal on disk — zero new draws"
        assert v2.reason == v1.reason

    def test_resume_continues_from_a_prefix_and_completes_the_run(self, tmp_path: Path) -> None:
        batch, geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        v1 = run_canary(
            batch, _CountingNullFactory(geom), artifact=_artifact(FAST), config=FAST, ledger=ledger
        )
        lines = ledger.path.read_text().splitlines()
        keep = len(lines) // 2
        ledger.path.write_text("\n".join(lines[:keep]) + "\n")
        resumed = _CountingNullFactory(geom)
        v2 = run_canary(
            batch, resumed, artifact=_artifact(FAST), config=FAST, ledger=SlotLedger(ledger.path)
        )
        assert len(SlotLedger(ledger.path).load()) == _TOTAL_SLOTS
        assert resumed.proposals < _TOTAL_SLOTS, "only the missing slots were drawn"
        assert v2.reason == v1.reason, "a resumed run and an uninterrupted run agree"

    def test_a_torn_last_line_is_discarded_and_that_slot_reruns(self, tmp_path: Path) -> None:
        batch, geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        v1 = run_canary(
            batch, _CountingNullFactory(geom), artifact=_artifact(FAST), config=FAST, ledger=ledger
        )
        text = ledger.path.read_text()
        lines = text.splitlines()
        torn = lines[-1][: len(lines[-1]) // 2]  # crash mid-append
        ledger.path.write_text("\n".join(lines[:-1]) + "\n" + torn)
        resumed = _CountingNullFactory(geom)
        v2 = run_canary(
            batch, resumed, artifact=_artifact(FAST), config=FAST, ledger=SlotLedger(ledger.path)
        )
        assert v2.reason == v1.reason
        assert len(SlotLedger(ledger.path).load()) == _TOTAL_SLOTS


# ---------------- wiring: generator policy + script orchestration ------------


class TestWiring:
    def test_the_llm_generator_passes_its_throttle_policy_to_the_client(self, monkeypatch) -> None:
        """Run 2's pacing gap: the generator constructed a bare client, so
        no throttle handling existed anywhere on the canary's call path."""
        from sibyl.research.rsi_experiment.generators import LlmDensityGenerator

        _batch, geom = _make_batch(n_events=4)
        captured: dict = {}

        class _CapturingClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)
                self.messages = self

            def create(self, **kwargs):  # noqa: ARG002
                class _Block:
                    type = "text"
                    text = "ABSTAIN"

                class _Reply:
                    content = [_Block()]

                return _Reply()

        monkeypatch.setattr("sibyl.claude_cli.Anthropic", _CapturingClient)
        sentinel = object()
        gen = LlmDensityGenerator(geom, throttle_policy=sentinel)
        assert gen.propose(1, []) is None  # ABSTAIN
        assert captured.get("throttle_policy") is sentinel
        # Run-3 attempt-1 lesson: the call must be a BARE model query from a
        # NEUTRAL directory — no repo CLAUDE.md, no user memory, no MCP, no
        # tools (market-blindness + the agentic-wandering starvation).
        assert captured.get("strict_budget") is True
        assert captured.get("bare") is True
        neutral = captured.get("cwd")
        assert neutral and "sibyl/sibyl" not in str(neutral)

    def test_each_call_gets_a_fresh_empty_neutral_dir_and_it_is_cleaned_up(
        self, monkeypatch
    ) -> None:
        """Panel (7/7 legs): a sticky shared temp dir accumulates state, is
        squat/symlink-able, and gives auto-memory a STABLE project identity
        (context accumulating across attempts). Fresh mkdtemp per call, gone
        afterwards."""
        from sibyl.research.rsi_experiment.generators import LlmDensityGenerator

        _batch, geom = _make_batch(n_events=4)
        seen_cwds: list[str] = []

        class _Client:
            def __init__(self, **kwargs):
                import pathlib as _pl

                cwd = kwargs.get("cwd")
                assert cwd and _pl.Path(cwd).is_dir(), "fresh dir exists during the call"
                assert not list(_pl.Path(cwd).iterdir()), "and it is EMPTY"
                seen_cwds.append(cwd)
                self.messages = self

            def create(self, **kwargs):  # noqa: ARG002
                class _Block:
                    type = "text"
                    text = "ABSTAIN"

                class _Reply:
                    content = [_Block()]

                return _Reply()

        monkeypatch.setattr("sibyl.claude_cli.Anthropic", _Client)
        gen = LlmDensityGenerator(geom)
        assert gen.propose(1, []) is None
        assert gen.propose(2, []) is None
        import pathlib as _pl

        assert seen_cwds[0] != seen_cwds[1], "one directory per call, never shared"
        assert not _pl.Path(seen_cwds[0]).exists(), "cleaned up after the call"
        assert not _pl.Path(seen_cwds[1]).exists()

    def test_the_script_wires_ledger_verdict_and_provenance(self, tmp_path, monkeypatch) -> None:
        """rsi_run_canary._run must pass a SlotLedger, a verdict path, and a
        provenance dict into run_canary — run 3's binding record is the
        persisted JSON, not stdout (amendment §5)."""
        import importlib.util
        import pathlib as _pl

        scripts_dir = _pl.Path(__file__).resolve().parents[4] / "scripts"
        spec = importlib.util.spec_from_file_location(
            "rsi_run_canary_wiring_test", scripts_dir / "rsi_run_canary.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        seen: dict = {}

        def _fake_run_canary(batch, make_generator, **kwargs):
            seen.update(kwargs)

            class _V:
                passed = True
                halts = False
                reason = "stub"

            return _V()

        monkeypatch.setattr(mod, "run_canary", _fake_run_canary)
        monkeypatch.setattr(mod, "pool_artifacts", lambda paths, cfg: _artifact(cfg))
        monkeypatch.setattr(mod, "file_sha256", lambda p: "gsha")
        monkeypatch.setattr(mod, "DEFAULT_GEOMETRY_PATH", tmp_path / "geom.npz")
        monkeypatch.setattr(mod, "_LEDGER_PATH", tmp_path / "slots.jsonl")
        monkeypatch.setattr(mod, "_VERDICT_PATH", tmp_path / "verdict.json")

        batch, geom = _make_batch(n_events=4)
        art = _artifact(ExperimentConfig())
        art.geometry_sha256 = "gsha"

        def _fake_load_geometry(path):  # noqa: ARG001
            return batch, geom

        monkeypatch.setattr(mod, "pool_artifacts", lambda paths, cfg: art)
        mod._run(["dummy.pkl"], _fake_load_geometry)

        assert seen.get("ledger") is not None and seen["ledger"].path == tmp_path / "slots.jsonl"
        assert seen.get("verdict_path") == tmp_path / "verdict.json"
        prov = seen.get("provenance") or {}
        assert prov.get("geometry_sha256") == "gsha"
        assert "claude_version" in prov and "instrument_git_sha" in prov
        assert "throttle_policy" in prov and prov["throttle_policy"]["max_attempts"] >= 2
        assert prov.get("attempt") == 1, "attempt number rides in provenance"
        assert "cli_timeout_s" in prov and "refusal_error_fraction" in prov

    def test_a_prior_refusal_record_latches_out_a_relaunch(self, tmp_path, monkeypatch) -> None:
        """Amendment §5 re-attempt procedure: relaunching over a refused
        attempt's verdict JSON must NOT silently resume the poisoned ledger
        (which would re-refuse in seconds, burn an attempt, and OVERWRITE the
        filed refusal record). Exit 3 until the operator archives (2 legs,
        HIGH: the cap-of-3 mechanics were broken by default)."""
        import importlib.util
        import pathlib as _pl

        scripts_dir = _pl.Path(__file__).resolve().parents[4] / "scripts"
        spec = importlib.util.spec_from_file_location(
            "rsi_run_canary_latch_test", scripts_dir / "rsi_run_canary.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        verdict = tmp_path / "verdict.json"
        verdict.write_text(json.dumps({"refused": True, "refusal_reason": "starved"}))
        monkeypatch.setattr(mod, "_VERDICT_PATH", verdict)
        monkeypatch.setattr(mod, "_LEDGER_PATH", tmp_path / "slots.jsonl")
        with pytest.raises(SystemExit) as exc:
            mod._run(
                ["dummy.pkl"], lambda path: (_ for _ in ()).throw(AssertionError("unreachable"))
            )
        assert exc.value.code == 3


# ---------------- resume replays FEEDBACK, not just records -------------------


class TestResumeFeedbackReplay:
    def test_a_resumed_pass_reaches_the_adaptive_arm_as_feedback(self) -> None:
        """The adaptive arm's whole point is verdict-class feedback. A resume
        that replays records but not feedback would hand A an amnesiac
        history — the continuation would diverge from an uninterrupted run
        invisibly. Pin: a committed PASS record for A's slot 0 must appear
        in the feedback the FIRST LIVE slot sees."""
        from sibyl.research.rsi_experiment.gate import FrozenGate
        from sibyl.research.rsi_experiment.runner import PairState, run_block
        from sibyl.research.rsi_experiment.worlds import incumbent_generated

        batch, geom = _make_batch(n_events=20, n_days=2)
        world = incumbent_generated(batch, seed=1)
        gate = FrozenGate(world, FAST)

        seen: list[list[str]] = []

        class _Spy:
            taxonomy = "spy"

            def propose(self, seed, feedback):  # noqa: ARG002
                seen.append(list(feedback))
                return None  # abstain — we only care what A was SHOWN

        pair = PairState.create(0, _Spy(), _Spy(), FAST)
        adaptive_key = ProposalSlot(0, Arm.ADAPTIVE, 0, 0).key
        committed = SlotRecord(ProposalSlot(0, Arm.ADAPTIVE, 0, 0))
        committed.fingerprint = "fp-committed"
        committed.finalize(SlotStatus.PASS, verdict_class="pass")
        run_block(pair, 0, gate, FAST, resume_records={adaptive_key: committed})

        adaptive_histories = [fb for fb in seen if fb]  # F always sees []
        assert adaptive_histories, "A ran live slots after the resumed one"
        assert adaptive_histories[0][0] == "pass", (
            "the committed PASS was not replayed into A's feedback"
        )
        assert "fp-committed" in pair.seen_fingerprints[Arm.ADAPTIVE], (
            "the committed fingerprint must re-enter dedup or a live slot "
            "could re-propose the same artifact without tripping DUPLICATE"
        )


# ---------------- panel round 2: the doc-code gaps ----------------------------


class _AbstainGen:
    """A politely-refusing model: every slot ABSTAINED, zero ERRORs."""

    taxonomy = "abstain"

    def propose(self, seed, feedback):  # noqa: ARG002
        return None


class TestPanelRound2:
    def test_an_all_ABSTAIN_run_refuses_with_no_criteria_fields(self, tmp_path: Path) -> None:
        """Amendment §4.2: n_canary=0 REFUSES (degenerate corner). Without
        this, an all-abstain run has zero ERRORs — floors unmet — and falls
        into crit3 with an empty delta array, manufacturing a criteria HALT
        from zero measurements: the exact #1895 defect resurrected (4 legs,
        one CRITICAL)."""
        batch, _geom = _make_batch()
        verdict_path = tmp_path / "verdict.json"
        with pytest.raises(InstrumentRefusal, match="n_canary=0|zero scoreable"):
            run_canary(
                batch,
                lambda pid, phys: _AbstainGen(),
                artifact=_artifact(FAST),
                config=FAST,
                ledger=SlotLedger(tmp_path / "slots.jsonl"),
                verdict_path=verdict_path,
            )
        v = json.loads(verdict_path.read_text())
        assert v["refused"] is True
        assert "passed" not in v and "ks_pvalue" not in v

    def test_ledger_integrity_failure_refuses_before_a_clean_verdict(self, tmp_path: Path) -> None:
        """Amendment §4.1: 'a run whose ledger is missing or unreadable
        REFUSES by that fact alone.' The predicate is evaluated from the
        PERSISTED ledger — an instrument that cannot produce its own
        auditable record must not file a criteria verdict (2 legs, HIGH)."""

        class _AmnesiacLedger(SlotLedger):
            def append(self, record) -> None:  # writes... nowhere
                pass

        batch, geom = _make_batch()
        verdict_path = tmp_path / "verdict.json"
        with pytest.raises(InstrumentRefusal, match="ledger"):
            run_canary(
                batch,
                _CountingNullFactory(geom),
                artifact=_artifact(FAST),
                config=FAST,
                ledger=_AmnesiacLedger(tmp_path / "slots.jsonl"),
                verdict_path=verdict_path,
            )
        v = json.loads(verdict_path.read_text())
        assert v["refused"] is True and "passed" not in v

    def test_refusal_fires_per_slot_not_per_block(self, tmp_path: Path) -> None:
        """Amendment §4.2 'fires as soon as a floor is crossed': with a dead
        transport the EARLIEST floor is the per-arm limb — int(64*0.05)=3,
        crossed at the 4th same-arm ERROR — so exactly 4 ledger rows, not 40
        slots later at the pair-block backstop (2 legs: worst-case detection
        latency under retries was ~15h at block granularity)."""
        batch, _geom = _make_batch()
        ledger = SlotLedger(tmp_path / "slots.jsonl")
        with pytest.raises(InstrumentRefusal, match="arm"):
            run_canary(
                batch,
                lambda pid, phys: _ErrorGen(),
                artifact=_artifact(FAST),
                config=FAST,
                ledger=ledger,
            )
        assert len(ledger.load()) == 4, "stopped at the crossing slot, not the block edge"

    def test_resume_feedback_sequence_matches_uninterrupted_for_mixed_statuses(self) -> None:
        """Panel: _verdict_from_record maps None -> INELIGIBLE; the live
        paths feed INELIGIBLE for every non-PASS/FAIL status, so replay is
        value-faithful — pinned here across a MIX of ABSTAINED and gate
        verdicts rather than trusted (3 legs flagged the divergence risk)."""
        from sibyl.research.rsi_experiment.gate import FrozenGate
        from sibyl.research.rsi_experiment.runner import PairState, run_block
        from sibyl.research.rsi_experiment.worlds import incumbent_generated

        batch, geom = _make_batch(n_events=20, n_days=2)
        world = incumbent_generated(batch, seed=1)
        gate = FrozenGate(world, FAST)

        class _Mixed:
            """Abstains on even calls, proposes on odd — deterministic."""

            taxonomy = "mixed"

            def __init__(self) -> None:
                self._inner = NullJitterGenerator(geom)
                self.calls = 0

            def propose(self, seed, feedback):  # noqa: ARG002
                self.calls += 1
                if self.calls % 2 == 0:
                    return None
                return self._inner.propose(seed, feedback)

        live = PairState.create(0, _Mixed(), _Mixed(), FAST)
        res = run_block(live, 0, gate, FAST)
        committed = {r.slot.key: r for arm_res in res.values() for r in arm_res.records}

        resumed = PairState.create(0, _Mixed(), _Mixed(), FAST)
        run_block(resumed, 0, gate, FAST, resume_records=committed)
        assert resumed.feedback_a == live.feedback_a, (
            "a fully-resumed block must reconstruct the exact feedback "
            "sequence an uninterrupted run produced"
        )
