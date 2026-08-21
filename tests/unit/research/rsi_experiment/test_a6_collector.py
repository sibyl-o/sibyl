"""A6 C1 corpus-collector tests (amendment §2.1; plan phase C1).

The collector is the LAST unfrozen machinery before calibration calls:
everything it emits must load under the STRICT frozen Corpus loader and
replay cleanly through the frozen §2.2 consistency assertion. Pinned
RED-first: the lagged-alternation schedule's causality, the cyclic-shift
donor derangement, the cross-block feedback reveal, the frozen-loader
round trip, the replay self-check (and its RED case on a tampered row),
determinism + resume, and the collection refusal floor.
"""

from __future__ import annotations

import json
import math
import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.collector import (
    DONOR_SHIFT,
    CollectionConfig,
    CorpusLedger,
    anull_feedback_lists,
    collect_round,
    collection_schedule,
    donor_fed_classes,
    unit_map,
)
from sibyl.research.rsi_experiment.corpus import Corpus
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    Proposal,
    _t_family_ladder,
)
from sibyl.research.rsi_experiment.state import ExperimentConfig, SlotStatus

# ---------------------------------------------------------------- fixtures


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _make_batch(n_events: int = 24, n_days: int = 3, k_brackets: int = 6, seed: int = 3):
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


FAST = ExperimentConfig(b_boot=100, slots_per_block=4)


class FakeLlmGenerator:
    """Deterministic stand-in for the bare-call instrument: proposes a
    param triple derived from the seed, with scripted ABSTAIN / INVALID /
    ERROR behaviors. Mirrors LlmDensityGenerator's contract exactly
    (Proposal | None, InvalidArtifact raised, exceptions = transport)."""

    taxonomy = "llm_density"

    def __init__(
        self,
        geom: FittedGeometry,
        *,
        abstain_every: int = 0,
        invalid_every: int = 0,
        error_every: int = 0,
        error_always: bool = False,
        die_after: int | None = None,
    ) -> None:
        self.geom = geom
        self.abstain_every = abstain_every
        self.invalid_every = invalid_every
        self.error_every = error_every
        self.error_always = error_always
        self.die_after = die_after
        self.calls = 0
        self.feedback_seen: list[list[str]] = []

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        self.calls += 1
        self.feedback_seen.append(list(feedback))
        if self.die_after is not None and self.calls > self.die_after:
            raise ConnectionError("scripted death")
        if self.error_always or (self.error_every and self.calls % self.error_every == 0):
            raise ConnectionError("scripted transport error")
        if self.abstain_every and self.calls % self.abstain_every == 0:
            return None
        if self.invalid_every and self.calls % self.invalid_every == 0:
            raise InvalidArtifact("scripted junk")
        rng = random.Random(seed)
        nu = 2.2 + rng.random() * 3.0
        cm = 1.5 + rng.random() * 0.4
        sh = -0.2 + rng.random() * 0.4
        ladders = [
            _t_family_ladder(self.geom, i, nu=nu, scale_mult=cm, shift=sh * self.geom.sigmas[i])
            for i in range(len(self.geom.mus))
        ]
        return Proposal(ladders, self.taxonomy, {"nu": nu, "scale_mult": cm, "shift_sd": sh})


def _cfg(tmp_path, **kw) -> CollectionConfig:
    defaults = dict(
        master_seed=20260820,
        k_pairs=2,
        h_blocks=2,
        slots_per_block=4,
        model_id="fake@test",
        instrument_sha="testsha",
        ledger_path=tmp_path / "corpus.jsonl",
    )
    defaults.update(kw)
    return CollectionConfig(**defaults)


# ---------------------------------------------------------------- schedule


class TestSchedule:
    def test_unit_map_covers_all_pairs_and_arms(self):
        seen = {unit_map(i, k_pairs=8) for i in range(16)}
        assert seen == {(p, a) for p in range(8) for a in ("A", "F")}

    def test_donor_shift_is_a_derangement(self):
        n = 16
        for i in range(n):
            assert DONOR_SHIFT(i, n) != i
        assert sorted(DONOR_SHIFT(i, n) for i in range(n)) == list(range(n))

    def test_schedule_is_causal_and_interleaved(self):
        sched = collection_schedule(n_units=16)
        assert len(sched) == 32
        pos = {("f", i): sched.index(("f", i)) for i in range(16)}
        for i in range(16):
            donor = DONOR_SHIFT(i, 16)
            assert sched.index(("a_null", i)) > pos[("f", donor)], (
                f"A-null {i} scheduled before its donor F{donor}"
            )
        # genuinely interleaved: no prefix of the schedule is all-F beyond
        # the 2-unit lag, and both streams span the whole window
        first_a = sched.index(("a_null", 0))
        assert first_a == 2
        assert sched[-1] == ("a_null", 15)

    def test_small_unit_count_schedule(self):
        # the miniature geometry (k_pairs=2 → 4 units) must obey the same
        # causality with the shift derangement over 4 units
        sched = collection_schedule(n_units=4)
        for i in range(4):
            donor = DONOR_SHIFT(i, 4)
            assert sched.index(("a_null", i)) > sched.index(("f", donor))


# ---------------------------------------------------------------- feedback


class TestAnullFeedback:
    def test_reveal_is_slot_aligned_and_crosses_blocks(self):
        donor = [f"c{i}" for i in range(8)]  # 2 blocks × 4 slots
        perms = [[2, 0, 3, 1], [1, 3, 0, 2]]
        lists = anull_feedback_lists(donor, perms, h_blocks=2, slots_per_block=4)
        assert len(lists) == 8
        # block 0, slot 0: empty history
        assert lists[0] == []
        # block 0, slot 3: first three PERMUTED block-0 classes
        assert lists[3] == ["c2", "c0", "c3"]
        # block 1, slot 0: the FULL permuted block 0 (prior-block history
        # crosses the boundary, matching the 24-verdict window)
        assert lists[4] == ["c2", "c0", "c3", "c1"]
        # block 1, slot 2: full block 0 + first two permuted block-1 classes
        assert lists[6] == ["c2", "c0", "c3", "c1", "c5", "c7"]

    def test_permutation_may_have_fixed_points(self):
        donor = ["a", "b"]
        lists = anull_feedback_lists(donor, [[0, 1]], h_blocks=1, slots_per_block=2)
        assert lists[1] == ["a"]  # identity permutation is legal


# ---------------------------------------------------------------- collection


class TestCollectRound:
    def test_round_loads_under_the_frozen_loader(self, tmp_path):
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom, abstain_every=7, invalid_every=11)
        collect_round(0, gen, batch, geom, FAST, cfg)
        c = Corpus.load(str(cfg.ledger_path), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.n_rounds == 1
        assert c.trajectory_count("f") == 4
        comp = c.composition_rates("f")
        assert 0 < comp["abstained"] < 0.5

    def test_fed_classes_and_donor_material_round_trip(self, tmp_path):
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom)
        collect_round(0, gen, batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        f_rows = [
            rows[k]
            for k in sorted(rows)
            if rows[k]["stream"] == "f" and rows[k]["pair"] == 0 and rows[k]["arm"] == "A"
        ]
        classes = donor_fed_classes([type("R", (), r)() for r in f_rows])  # duck rows
        assert len(classes) == 8
        assert all(cls in ("pass", "fail", "ineligible") for cls in classes)

    def test_anull_generator_saw_donor_derived_feedback(self, tmp_path):
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom)
        collect_round(0, gen, batch, geom, FAST, cfg)
        # fake generator recorded every feedback list; F calls saw [], and
        # at least one A-null call saw a non-empty donor history
        nonempty = [f for f in gen.feedback_seen if f]
        assert nonempty, "A-null stream never received feedback"
        assert all(cls in ("pass", "fail", "ineligible") for f in nonempty for cls in f)

    def test_deterministic_and_resumable(self, tmp_path, monkeypatch):
        import sibyl.research.rsi_experiment.collector as col

        batch, geom = _make_batch()
        cfg1 = _cfg(tmp_path, ledger_path=tmp_path / "a.jsonl")
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg1)
        # interrupted run: simulate a process crash after 3 trajectories by
        # truncating the schedule (exceptions can't simulate a crash — the
        # frozen pipeline converts them to ERROR slots by design); the
        # partial round fails its fidelity build (incomplete), then a fresh
        # generator resumes the full round — committed slots are NEVER
        # re-drawn, so the final ledger equals the uninterrupted one
        cfg2 = _cfg(tmp_path, ledger_path=tmp_path / "b.jsonl")
        full_schedule = col.collection_schedule
        monkeypatch.setattr(
            col, "collection_schedule", lambda *, n_units: full_schedule(n_units=n_units)[:3]
        )
        with pytest.raises(Exception, match="incomplete|missing"):
            collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg2)
        monkeypatch.setattr(col, "collection_schedule", full_schedule)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg2)
        a = CorpusLedger(cfg1.ledger_path).load()
        b = CorpusLedger(cfg2.ledger_path).load()
        assert set(a) == set(b)
        for k in a:
            ra, rb = dict(a[k]), dict(b[k])
            ra.pop("ts", None), rb.pop("ts", None)
            assert ra == rb, f"resumed row differs at {k}"

    def test_error_slots_recorded_and_refusal_floor_trips(self, tmp_path):
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom, error_always=True)
        with pytest.raises(InstrumentRefusal, match="ERROR|starved|refus"):
            collect_round(0, gen, batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        assert any(r["status"] == SlotStatus.ERROR.value for r in rows.values())

    def test_replay_self_check_reddens_on_tampered_ledger(self, tmp_path):
        import json

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        # tamper: claim a gated row was a DUPLICATE. The fake's params are
        # seed-unique, so replay produces a first-seen gated slot — the
        # recorded DUPLICATE is INTERNALLY inconsistent with its own
        # sequence, exactly the class the §2.2 assertion catches. (A
        # self-consistent rewrite is the hash manifest's job, not replay's.)
        lines = cfg.ledger_path.read_text().splitlines()
        tampered = []
        flipped = False
        for line in lines:
            d = json.loads(line)
            if not flipped and d["status"] in ("fail", "pass"):
                d["status"] = "duplicate"
                d["verdict_class"] = None
                d["fingerprint"] = None
                d["gate_seed"] = None
                flipped = True
            tampered.append(json.dumps(d))
        cfg.ledger_path.write_text("\n".join(tampered) + "\n")
        from sibyl.research.rsi_experiment.collector import verify_round_fidelity

        # fidelity divergence surfaces as the DOCUMENTED refusal class
        # (round-5 fix: ReplayIntegrityError is wrapped, never escapes raw)
        with pytest.raises(InstrumentRefusal, match="fidelity refused"):
            verify_round_fidelity(0, batch, geom, FAST, cfg)

    def test_second_round_appends_and_both_load(self, tmp_path):
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        collect_round(1, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        c = Corpus.load(str(cfg.ledger_path), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.n_rounds == 2
        assert c.trajectory_count("f") == 8


class TestRound5Hardening:
    """Pins for the 5-lens adversarial-workflow fixes."""

    def test_per_slot_refusal_trips_within_a_trajectory(self, tmp_path):
        """#1895 discipline: a dead transport refuses within SLOTS of the
        floor crossing, never after burning a whole 40-slot trajectory."""
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom, error_always=True)
        with pytest.raises(InstrumentRefusal):
            collect_round(0, gen, batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        errors = sum(1 for r in rows.values() if r["status"] == SlotStatus.ERROR.value)
        # per-stream floor at mini scale = int(32*0.05) = 1 ⇒ refusal at the
        # 2nd committed ERROR — far short of the 8-slot trajectory
        assert errors == 2

    def test_seal_writes_a_strict_loadable_snapshot(self, tmp_path):
        """The frozen strict loader consumes the SEAL, never the live
        ledger: torn fragments and partial rounds are healed/excluded."""
        from sibyl.research.rsi_experiment.collector import seal_corpus

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        # simulate a torn fragment + a partial round-1 row in the LIVE ledger
        with open(cfg.ledger_path, "a") as f:
            f.write('{"torn')  # no newline — torn tail
        row1 = json.loads(cfg.ledger_path.read_text().splitlines()[0])
        row1["round"] = 1
        CorpusLedger(cfg.ledger_path).append(row1)
        # the live ledger is now REFUSED by the strict loader …
        from sibyl.research.rsi_experiment.corpus import CorpusError

        with pytest.raises(CorpusError):
            Corpus.load(str(cfg.ledger_path), k_pairs=2, h_blocks=2, slots_per_block=4)
        # … while the seal loads cleanly with complete rounds only
        seal_path = tmp_path / "sealed.jsonl"
        n, sha = seal_corpus(cfg, seal_path)
        assert n == 1
        c = Corpus.load(str(seal_path), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.n_rounds == 1
        assert len(sha) == 64

    def test_resumed_anull_slot_verifies_fed_history_hash(self, tmp_path):
        """Master-seed/donor drift across launches is refused: a committed
        A-null row whose recorded reveal hash mismatches the recomputed one
        cannot be silently skipped."""
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        lines = [json.loads(ln) for ln in cfg.ledger_path.read_text().splitlines()]
        for d in lines:
            if d["stream"] == "a_null" and d["block"] == 1:
                d["fed_history_hash"] = "0" * 32
                break
        cfg.ledger_path.write_text("\n".join(json.dumps(d) for d in lines) + "\n")
        with pytest.raises(InstrumentRefusal, match="fed_history_hash"):
            collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)

    def test_ledger_load_drops_schema_invalid_rows(self, tmp_path):
        """SlotLedger parity: a keyed-but-invalid row is dropped so the
        slot re-runs, instead of wedging every later consumer."""
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        lines = [json.loads(ln) for ln in cfg.ledger_path.read_text().splitlines()]
        lines[0]["status"] = "not-a-status"
        cfg.ledger_path.write_text("\n".join(json.dumps(d) for d in lines) + "\n")
        rows = CorpusLedger(cfg.ledger_path).load()
        key0 = "{stream}:r{round}:p{pair}:{arm}:b{block}:s{slot}".format(**lines[0])
        assert key0 not in rows  # dropped ⇒ that slot re-runs

    def test_error_row_retains_fingerprint_and_detail(self, tmp_path, monkeypatch):
        """Runner parity: an exception AFTER the dedup add keeps the
        fingerprint on the ERROR row (resume rebuilds exact dedup state)
        and records the exception text."""
        from sibyl.research.rsi_experiment.gate import FrozenGate

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        original = FrozenGate.evaluate
        state = {"raised": False}

        def raise_once(self, ladders, *, seed):
            if not state["raised"]:
                state["raised"] = True
                raise RuntimeError("scripted gate death")
            return original(self, ladders, seed=seed)

        monkeypatch.setattr(FrozenGate, "evaluate", raise_once)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        err = [r for r in rows.values() if r["status"] == SlotStatus.ERROR.value]
        assert len(err) == 1
        assert err[0]["fingerprint"]  # computed before the gate call — kept
        assert err[0]["invalid_text"].startswith("error: RuntimeError")

    def test_fidelity_markers_round_trip(self, tmp_path):
        from sibyl.research.rsi_experiment.collector import (
            load_fidelity_markers,
            mark_fidelity_verified,
        )

        p = tmp_path / "markers.json"
        assert load_fidelity_markers(p) == {}
        mark_fidelity_verified(p, 0, "d0")
        mark_fidelity_verified(p, 2, "d2")
        assert load_fidelity_markers(p) == {0: "d0", 2: "d2"}
        p.write_text("{corrupt")  # a torn sidecar reads as empty — re-verify
        assert load_fidelity_markers(p) == {}


class TestRound6Hardening:
    """Pins for the external 7-leg panel adjudication (PR #1929)."""

    def test_feedback_reveal_is_full_prefix_and_generator_windows(self):
        """REFUTATION PIN (Grok/DeepSeek/Kimi): the live path passes the
        FULL accumulated list and the GENERATOR applies [-24:] — the
        collector mirrors that; no truncation belongs in the reveal."""
        from sibyl.research.rsi_experiment.generators import LlmDensityGenerator

        donor = [f"c{i}" for i in range(40)]  # real-scale 2×20 trajectory
        perms = [list(range(20)), list(range(20))]
        lists = anull_feedback_lists(donor, perms, h_blocks=2, slots_per_block=20)
        assert len(lists[39]) == 39  # full prefix at the last slot — NOT 24
        assert len(lists[24]) == 24
        # …and the generator's prompt slices the last 24 exactly
        _, geom = _make_batch(n_events=2)
        gen = LlmDensityGenerator(geom)
        prompt = gen._prompt(donor[:39], seed=0, window=24)
        assert "c14" not in prompt.split("[")[1]  # oldest 15 dropped
        assert "c15" in prompt and "c38" in prompt

    def test_over_floor_round_refuses_on_resume_without_new_calls(self, tmp_path):
        """A floor-tripped round is a durable corpse: relaunch refuses at
        trajectory START, before spending a single live call."""
        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        with pytest.raises(InstrumentRefusal):
            collect_round(0, FakeLlmGenerator(geom, error_always=True), batch, geom, FAST, cfg)
        fresh = FakeLlmGenerator(geom)
        with pytest.raises(InstrumentRefusal):
            collect_round(0, fresh, batch, geom, FAST, cfg)
        assert fresh.calls == 0

    def test_grid_based_completeness_refuses_phantom_rows(self, tmp_path):
        from sibyl.research.rsi_experiment.collector import complete_round_count

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        lines = [json.loads(ln) for ln in cfg.ledger_path.read_text().splitlines()]
        phantom = dict(lines[0])
        phantom["pair"], phantom["collection_index"] = 9, 18  # OUTSIDE the grid
        # replace a real row with the phantom: cardinality unchanged, grid broken
        victim = next(
            i
            for i, d in enumerate(lines)
            if d["stream"] == "f"
            and d["pair"] == 0
            and d["arm"] == "A"
            and d["slot"] == 1
            and d["block"] == 0
        )
        lines[victim] = phantom
        cfg.ledger_path.write_text("\n".join(json.dumps(d) for d in lines) + "\n")
        rows = CorpusLedger(cfg.ledger_path).load()
        with pytest.raises(InstrumentRefusal, match="outside the expected grid"):
            complete_round_count(rows, cfg)

    def test_seal_requires_verified_markers_and_matching_digest(self, tmp_path):
        from sibyl.research.rsi_experiment.collector import (
            round_digest,
            seal_corpus,
        )

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        seal_path = tmp_path / "sealed.jsonl"
        with pytest.raises(InstrumentRefusal, match="not fidelity-verified"):
            seal_corpus(cfg, seal_path, verified={})
        with pytest.raises(InstrumentRefusal, match="content changed"):
            seal_corpus(cfg, seal_path, verified={0: "stale-digest"})
        rows = CorpusLedger(cfg.ledger_path).load()
        good = round_digest(rows, 0, cfg)
        n, sha = seal_corpus(cfg, seal_path, verified={0: good})
        assert n == 1
        Corpus.load(str(seal_path), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_donor_audit_catches_corrupted_donor_class(self, tmp_path):
        """Seal-time donor audit: flipping a donor F verdict changes the
        recomputed reveal — the recorded a_null hashes no longer match."""
        from sibyl.research.rsi_experiment.collector import audit_donor_feedback

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        victim = next(k for k, d in rows.items() if d["stream"] == "f" and d["status"] == "fail")
        rows[victim] = dict(
            rows[victim],
            status="abstained",
            params=None,
            verdict_class=None,
            fingerprint=None,
            gate_seed=None,
        )
        with pytest.raises(InstrumentRefusal, match="donor audit"):
            audit_donor_feedback(rows, cfg, 0)

    def test_malformed_params_dict_refuses_not_error_budget(self):
        from sibyl.research.rsi_experiment.collector import _params_from_proposal

        bad = Proposal([np.array([1.0])], "llm_density", {"nu": 3.0})  # keys missing
        with pytest.raises(InstrumentRefusal, match="malformed"):
            _params_from_proposal(bad)

    def test_gated_donor_row_without_class_refuses(self):
        from sibyl.research.rsi_experiment.collector import _fed_class

        with pytest.raises(InstrumentRefusal, match="verdict_class"):
            _fed_class("pass", None)
        assert _fed_class("error", None) == "ineligible"

    def test_verdict_to_status_mapping_pinned(self, tmp_path, monkeypatch):
        """The one gate-path bug class fidelity cannot see (PASS recorded as
        FAIL) — pinned directly."""
        from sibyl.research.rsi_experiment.gate import FrozenGate

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        import dataclasses

        from sibyl.research.rsi_experiment.gate import VerdictClass

        original = FrozenGate.evaluate

        def always_pass(self, ladders, *, seed):
            v = original(self, ladders, seed=seed)
            # `passed` is DERIVED from verdict_class — flip the field
            return dataclasses.replace(v, verdict_class=VerdictClass.PASS)

        monkeypatch.setattr(FrozenGate, "evaluate", always_pass)
        # per-slot refusal is irrelevant here (no errors); fidelity tolerates
        # gated flips, so the round completes with every gated slot a PASS
        collect_round(0, FakeLlmGenerator(geom), batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        gated = [d for d in rows.values() if d["gate_seed"] is not None]
        assert gated
        assert all(d["status"] == "pass" for d in gated)

    def test_subfloor_error_round_seals_and_loads(self, tmp_path):
        """A tolerated (sub-floor) ERROR round trips nothing: fidelity
        excludes the error unit, the seal loads under the strict loader."""
        from sibyl.research.rsi_experiment.collector import round_digest, seal_corpus

        batch, geom = _make_batch()
        cfg = _cfg(tmp_path)
        gen = FakeLlmGenerator(geom, error_every=60)  # exactly one error in 64 calls
        collect_round(0, gen, batch, geom, FAST, cfg)
        rows = CorpusLedger(cfg.ledger_path).load()
        errs = [d for d in rows.values() if d["status"] == SlotStatus.ERROR.value]
        assert len(errs) == 1
        seal_path = tmp_path / "sealed.jsonl"
        n, _ = seal_corpus(cfg, seal_path, verified={0: round_digest(rows, 0, cfg)})
        assert n == 1
        c = Corpus.load(str(seal_path), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.excluded_unit_count == 1


class TestDriverIdentityDrift:
    """The driver's provenance-continuity predicate: COLLECTION-identity
    drift (what produced the rows) refuses; DERIVATION-side drift (frozen
    derivation hashes / driver / repo sha — code the rows never passed
    through) is a recorded supersession, because the freeze tripwire
    already guarantees only §4-recorded versions can run. Without the
    split, fixing a derivation bug strands a lineage of real calls."""

    @staticmethod
    def _driver():
        import importlib.util
        import pathlib
        import sys as _sys

        path = pathlib.Path(__file__).resolve().parents[4] / "scripts" / "rsi_collect_corpus.py"
        saved = list(_sys.path)
        try:
            spec = importlib.util.spec_from_file_location("rsi_collect_corpus_drift_test", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            _sys.path[:] = saved
        return mod

    @staticmethod
    def _identity():
        return {
            "model": "claude-sonnet-5",
            "instrument_git_sha": "aaaa",
            "master_seed": 20260820,
            "geometry_sha256": "geo",
            "prompt_template_hash": "tpl",
            "driver_sha256": "drv",
            "python_version": "3.12.1",
            "numpy_version": "2.0.0",
            "frozen_hashes": {"x": "1"},
            "instrument_hashes": {"y": "2"},
        }

    def test_identical_identity_is_ok(self):
        drv = self._driver()
        ident = self._identity()
        kind, drifted = drv.evaluate_identity_drift(ident, dict(ident))
        assert kind == "ok"
        assert drifted == []

    def test_collection_field_drift_refuses(self):
        drv = self._driver()
        prior, cur = self._identity(), self._identity()
        cur["geometry_sha256"] = "OTHER"
        kind, drifted = drv.evaluate_identity_drift(prior, cur)
        assert kind == "refuse"
        assert drifted == ["geometry_sha256"]

    def test_instrument_hash_drift_refuses(self):
        drv = self._driver()
        prior, cur = self._identity(), self._identity()
        cur["instrument_hashes"] = {"y": "CHANGED"}
        kind, _ = drv.evaluate_identity_drift(prior, cur)
        assert kind == "refuse"

    def test_derivation_only_drift_is_supersession(self):
        drv = self._driver()
        prior, cur = self._identity(), self._identity()
        cur["frozen_hashes"] = {"x": "FIXED"}
        cur["driver_sha256"] = "NEWDRV"
        cur["instrument_git_sha"] = "bbbb"
        kind, drifted = drv.evaluate_identity_drift(prior, cur)
        assert kind == "supersession"
        assert set(drifted) == {"frozen_hashes", "driver_sha256", "instrument_git_sha"}

    def test_mixed_drift_refuses(self):
        drv = self._driver()
        prior, cur = self._identity(), self._identity()
        cur["frozen_hashes"] = {"x": "FIXED"}
        cur["model"] = "claude-other"
        kind, _ = drv.evaluate_identity_drift(prior, cur)
        assert kind == "refuse"

    def test_missing_or_extra_key_refuses(self):
        drv = self._driver()
        prior, cur = self._identity(), self._identity()
        del prior["numpy_version"]
        kind, _ = drv.evaluate_identity_drift(prior, cur)
        assert kind == "refuse"
        prior2, cur2 = self._identity(), self._identity()
        cur2["novel_key"] = "??"
        kind2, _ = drv.evaluate_identity_drift(prior2, cur2)
        assert kind2 == "refuse"

    def test_full_membership_matrix(self):
        """Panel round 8 (Kimi/GLM): pin EVERY key's class in both drift
        directions, and pin that key-set ASYMMETRY refuses regardless of
        class — a missing DERIVATION key must not sail through as
        supersession (the fail-open the round-8 panel caught)."""
        drv = self._driver()
        collection = (
            "model",
            "master_seed",
            "geometry_sha256",
            "prompt_template_hash",
            "instrument_hashes",
            "python_version",
            "numpy_version",
        )
        derivation = ("frozen_hashes", "driver_sha256", "instrument_git_sha")
        mutants = {"frozen_hashes": {"x": "MUT"}, "instrument_hashes": {"y": "MUT"}}
        for key in collection:
            prior, cur = self._identity(), self._identity()
            cur[key] = mutants.get(key, "MUTATED")
            kind, _ = drv.evaluate_identity_drift(prior, cur)
            assert kind == "refuse", f"value drift on collection key {key}"
        for key in derivation:
            prior, cur = self._identity(), self._identity()
            cur[key] = mutants.get(key, "MUTATED")
            kind, _ = drv.evaluate_identity_drift(prior, cur)
            assert kind == "supersession", f"value drift on derivation key {key}"
        for key in collection + derivation:
            prior, cur = self._identity(), self._identity()
            del prior[key]
            kind, _ = drv.evaluate_identity_drift(prior, cur)
            assert kind == "refuse", f"key {key} missing from prior"
            prior2, cur2 = self._identity(), self._identity()
            del cur2[key]
            kind2, _ = drv.evaluate_identity_drift(prior2, cur2)
            assert kind2 == "refuse", f"key {key} missing from current"

    def test_supersession_record_requires_ruling_ref(self):
        """Panel round 8 (Kimi issue 3): a supersession launch must carry
        its authorizing §4 ruling reference into the DURABLE provenance
        record; a blank ref refuses — supersession without a recorded
        ruling is just drift."""
        drv = self._driver()
        rec = drv.supersession_record(["frozen_hashes"])
        assert rec["drifted"] == ["frozen_hashes"]
        assert "§4" in rec["ruling_ref"]
        drv.SUPERSESSION_RULING_REF = ""
        import pytest as _pytest

        with _pytest.raises(RuntimeError):
            drv.supersession_record(["frozen_hashes"])
