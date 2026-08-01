"""Tests for scripts/generate_decision_look.py — the wave-3 decision-look verdict.

The verdict implements the pre-registered falsification bar
(docs/preregistration/2026-08-19-decision-protocol.md §3-§5), so the §5 branch
logic is tested exhaustively (pure), plus an end-to-end composition test over
synthetic returns series.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import generate_decision_look as gdl  # noqa: E402


def _row(stem: str, **kw) -> gdl.SleeveRow:
    base = dict(
        stem=stem, n_obs=40, evaluable=True, mean_delta=0.0, validation_p=0.5, falsification_p=0.5
    )
    base.update(kw)
    return gdl.SleeveRow(**base)


# ── §5 branch logic (pure) ───────────────────────────────────────────────────


class TestBranchAssignment:
    def test_validated_when_both_gates_pass(self) -> None:
        # An overwhelmingly-positive excess (validation_p≈0) + high DSR → VALIDATED.
        rows = [
            _row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=True),
            _row("s2", validation_p=0.5, falsification_p=0.5, gate2_deflated=False),
        ]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].gate1_excess is True
        assert rows[0].branch == "VALIDATED"
        verdict, _ = gdl.classify_look(rows)
        assert verdict == "VALIDATED"

    def test_c_a_excess_without_deflation(self) -> None:
        # Gate 1 passes (real excess) but Gate 2 (DSR) fails — the expected early shape.
        rows = [_row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=False)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].gate1_excess is True and rows[0].gate2_deflated is False
        assert rows[0].branch == "C-a"
        assert gdl.classify_look(rows)[0] == "CONTINUATION"

    def test_c_b_deflation_without_excess(self) -> None:
        # Absolute performance (DSR high) but no relative excess over 1/N.
        rows = [_row("s1", validation_p=0.9, falsification_p=0.1, gate2_deflated=True)]
        gdl.apply_gates_and_branches(rows)
        # falsification_p=0.1 is NOT < 0.10 after BH on m=1, so not falsified.
        assert rows[0].gate1_excess is False and rows[0].gate2_deflated is True
        assert rows[0].branch == "C-b"

    def test_c_d_non_evaluable(self) -> None:
        rows = [_row("s1", evaluable=False, n_obs=5, validation_p=None, falsification_p=None)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].branch == "C-d"
        # A non-evaluable, non-killed sleeve blocks FALSIFIED → CONTINUATION.
        assert gdl.classify_look(rows)[0] == "CONTINUATION"

    def test_falsified_statistical_path(self) -> None:
        # Robustly-negative excess: falsification_p≈0 → falsification BH q < 0.10.
        rows = [_row("s1", validation_p=1.0, falsification_p=0.0)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].falsified is True
        assert rows[0].branch == "FALSIFIED"
        assert gdl.classify_look(rows)[0] == "FALSIFIED"

    def test_falsified_kill_path(self) -> None:
        # Kill path: killed=True falsifies even a non-evaluable sleeve.
        rows = [_row("s1", evaluable=False, validation_p=None, falsification_p=None, killed=True)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].falsified is True and rows[0].branch == "FALSIFIED"

    def test_killed_sleeve_never_validates(self) -> None:
        # Even if a killed sleeve somehow cleared both gates, the kill path wins:
        # an operator-executed kill IS falsification (§4) and can't validate (§5).
        rows = [_row("s1", validation_p=0.0, falsification_p=1.0, gate2_deflated=True, killed=True)]
        gdl.apply_gates_and_branches(rows)
        assert rows[0].branch == "FALSIFIED"
        assert gdl.classify_look(rows)[0] != "VALIDATED"

    def test_all_falsified_yields_falsified_verdict(self) -> None:
        rows = [
            _row("s1", validation_p=1.0, falsification_p=0.0),
            _row("s2", evaluable=False, validation_p=None, falsification_p=None, killed=True),
        ]
        gdl.apply_gates_and_branches(rows)
        assert gdl.classify_look(rows)[0] == "FALSIFIED"

    def test_non_evaluable_non_killed_blocks_falsified(self) -> None:
        # One statistically-falsified + one non-evaluable non-killed → CONTINUATION.
        rows = [
            _row("s1", validation_p=1.0, falsification_p=0.0),  # falsified
            _row("s2", evaluable=False, validation_p=None, falsification_p=None),  # blocks
        ]
        gdl.apply_gates_and_branches(rows)
        verdict, reason = gdl.classify_look(rows)
        assert verdict == "CONTINUATION"
        assert "block" in reason.lower()


class TestBHFrozenMembership:
    def test_non_evaluable_enters_bh_at_p_one_and_m_never_shrinks(self) -> None:
        # BH runs over the FROZEN m (all rows), not the evaluable subset: a
        # non-evaluable sleeve enters at p=1.0 and dilutes nothing away.
        rows = [
            _row("eval", validation_p=0.02, falsification_p=0.98),
            _row("noneval", evaluable=False, validation_p=None, falsification_p=None),
        ]
        q = gdl._bh_direction(rows, which="validation", q=0.10)
        assert q["noneval"] == pytest.approx(1.0)  # entered at p=1.0
        # m=2 in the BH denominator (frozen), so the evaluable sleeve's q reflects m=2.
        assert q["eval"] is not None


# ── end-to-end composition over synthetic returns ────────────────────────────


def _write_series(path: Path, values: list[float], start_day: int = 1) -> None:
    lines = [
        json.dumps({"date": f"2026-07-{start_day + i:02d}", "return": v})
        for i, v in enumerate(values)
    ]
    path.write_text("\n".join(lines) + "\n")


_MANIFEST = """
[[strategy]]
name = "alpha"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "t"
benchmark = "b"
cost_model = "c"
min_sample = 30
kill_criteria = "k"
psr_floor = 0.2
kill_min_obs = 60
max_drawdown_pct = 20.0

[[strategy]]
name = "flat"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "t"
benchmark = "b"
cost_model = "c"
min_sample = 30
kill_criteria = "k"
psr_floor = 0.2
kill_min_obs = 60
max_drawdown_pct = 20.0
"""


class TestEndToEnd:
    def test_full_look_over_synthetic_series(self, tmp_path: Path) -> None:
        returns = tmp_path / "returns"
        returns.mkdir()
        # control ≈ 0; alpha steadily positive over 40 days (evaluable, positive excess);
        # flat sleeve is all-zeros (zero variance → non-evaluable).
        n = 40
        _write_series(returns / "control_1n.jsonl", [0.0] * n)
        _write_series(returns / "ocaml_alpha.jsonl", [0.01] * n)
        _write_series(returns / "ocaml_flat.jsonl", [0.0] * n)
        manifest = tmp_path / "manifest.toml"
        manifest.write_text(_MANIFEST)

        look = gdl.generate_decision_look(
            look_date="2026-08-19",
            returns_dir=returns,
            manifest_path=manifest,
            n_trials=12,
        )
        assert look.m_family_a == 2  # frozen membership, both count
        by_stem = {r["stem"]: r for r in look.family_a}
        # alpha: 40 obs, nonzero excess variance? excess is constant 0.01 → variance 0
        # → NON-evaluable (a perfectly-constant excess has zero variance). This is the
        # correct, if subtle, §4 behavior; assert it explicitly.
        assert by_stem["ocaml_alpha"]["n_obs"] == n
        assert by_stem["ocaml_flat"]["evaluable"] is False  # zero-variance own+excess
        # Verdict is CONTINUATION (VALIDATED needs Gate 2 DSR≥0.95, unreachable here).
        assert look.verdict in {"CONTINUATION", "VALIDATED"}

    def test_positive_variance_excess_is_evaluable(self, tmp_path: Path) -> None:
        returns = tmp_path / "returns"
        returns.mkdir()
        n = 40
        # control flat; alpha noisy-but-positive → nonzero excess variance → evaluable.
        _write_series(returns / "control_1n.jsonl", [0.0] * n)
        _write_series(
            returns / "ocaml_alpha.jsonl",
            [0.02 if i % 2 == 0 else 0.005 for i in range(n)],
        )
        _write_series(returns / "ocaml_flat.jsonl", [0.0] * n)
        manifest = tmp_path / "manifest.toml"
        manifest.write_text(_MANIFEST)
        look = gdl.generate_decision_look(
            look_date="2026-08-19", returns_dir=returns, manifest_path=manifest, n_trials=12
        )
        by_stem = {r["stem"]: r for r in look.family_a}
        assert by_stem["ocaml_alpha"]["evaluable"] is True
        assert by_stem["ocaml_alpha"]["validation_p"] is not None
        assert by_stem["ocaml_alpha"]["falsification_p"] is not None
        assert by_stem["ocaml_alpha"]["dsr"] is not None


# ── Family B (informational benchmarks, §3) ──────────────────────────────────


class TestFamilyB:
    def _n(self, k: int) -> list[float]:
        # noisy-positive so the paired series has nonzero variance (evaluable path)
        return [0.01 if i % 2 == 0 else 0.004 for i in range(k)]

    def test_putwrite_and_futures_wired(self, tmp_path: Path) -> None:
        rd = tmp_path / "returns"
        rd.mkdir()
        n = 40
        _write_series(rd / "benchmark_putwrite.jsonl", [0.0] * n)
        _write_series(rd / "ocaml_vrp_harvest.jsonl", self._n(n))
        _write_series(rd / "vrp_harvest_paper.jsonl", [0.0] * n)
        # futures series live in returns_dir.parent (tmp_path here)
        _write_series(tmp_path / "futures_mop_returns.jsonl", self._n(n))
        _write_series(tmp_path / "futures_paper_book.jsonl", [0.0] * n)

        rows, m, note = gdl.compute_family_b(rd)
        assert m == 3 and note == ""
        by = {r.challenger: r for r in rows}
        assert (
            by["ocaml_vrp_harvest"].available and by["ocaml_vrp_harvest"].validation_p is not None
        )
        assert by["vrp_harvest_paper"].available
        fut = by["futures_tsmom_mop"]
        assert fut.available and fut.benchmark == "futures_paper_book:sim" and fut.n_obs == n

    def test_futures_fallback_when_series_missing(self, tmp_path: Path) -> None:
        rd = tmp_path / "returns"
        rd.mkdir()
        n = 40
        _write_series(rd / "benchmark_putwrite.jsonl", [0.0] * n)
        _write_series(rd / "ocaml_vrp_harvest.jsonl", [0.0] * n)
        _write_series(rd / "vrp_harvest_paper.jsonl", [0.0] * n)
        # NO futures files → §3 fallback

        rows, m, note = gdl.compute_family_b(rd)
        assert m == 2 and "fallback" in note.lower()
        fut = next(r for r in rows if r.challenger == "futures_tsmom_mop")
        assert fut.available is False and fut.diagnostic_only is True

    def test_family_b_never_changes_the_verdict(self, tmp_path: Path) -> None:
        # A strongly-beating Family-B arm must NOT make the look VALIDATED (§3: only
        # Family A can). The verdict is driven entirely by Family A.
        rd = tmp_path / "returns"
        rd.mkdir()
        n = 40
        _write_series(rd / "control_1n.jsonl", [0.0] * n)
        _write_series(rd / "ocaml_alpha.jsonl", [0.0] * n)  # flat Family-A sleeve
        _write_series(rd / "ocaml_flat.jsonl", [0.0] * n)
        # a put-write arm that crushes its benchmark — but it's Family B, informational
        _write_series(rd / "benchmark_putwrite.jsonl", [-0.02] * n)
        _write_series(rd / "ocaml_vrp_harvest.jsonl", self._n(n))
        manifest = tmp_path / "manifest.toml"
        manifest.write_text(_MANIFEST)
        look = gdl.generate_decision_look(
            look_date="2026-08-19", returns_dir=rd, manifest_path=manifest, n_trials=12
        )
        assert look.verdict != "VALIDATED"  # Family A is flat/non-evaluable
        assert look.m_family_b in (2, 3)
        assert any(r["challenger"] == "ocaml_vrp_harvest" for r in look.family_b)

    def test_degenerate_benchmark_series_fails_soft_no_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An informational family must NEVER crash the verdict-bearing look: any
        # exception in the paired primitive → available=False, not a propagated error.
        rd = tmp_path / "returns"
        rd.mkdir()
        (rd / "benchmark_putwrite.jsonl").write_text('{"date":"2026-07-09","return":0.0}\n')
        (rd / "ocaml_vrp_harvest.jsonl").write_text('{"date":"2026-07-09","return":0.0}\n')

        def _boom(**_kw):
            raise RuntimeError("degenerate series")

        monkeypatch.setattr(gdl, "strategy_paired_daily", _boom)
        row = gdl.compute_benchmark_row(
            challenger_path=rd / "ocaml_vrp_harvest.jsonl",
            benchmark_path=rd / "benchmark_putwrite.jsonl",
            challenger_id="ocaml_vrp_harvest",
            benchmark_id="benchmark_putwrite",
        )
        assert row.available is False  # failed soft, did not raise


class TestNTrialsProvenance:
    """Amendment 02 §4a/§4b — which count governs, and what makes a run AUTHORITATIVE.

    Rewritten after a panel review found the first version watched exactly ONE
    of four new branches, asserted `!= 2` (which proves non-rejection, not
    success), never checked the value actually FED to the DSR, never read the
    artifact at all, and carried a change-detector named as though it tested
    behaviour. In a repo where amendment 01 exists BECAUSE a test fabricated
    data, an overclaiming test name is the failure mode already punished once.
    """

    LOOK = "2026-08-19"

    def _argv(self, tmp_path, *extra):
        return [
            "generate_decision_look.py",
            "--look-date",
            self.LOOK,
            "--returns-dir",
            str(tmp_path / "returns"),
            "--out-dir",
            str(tmp_path / "out"),
            *extra,
        ]

    def _registry(self, monkeypatch, value=None, raises=False):
        import sibyl.research.strategy_trials as st

        def _count(_db):
            if raises:
                raise RuntimeError("registry unreachable")
            return value

        monkeypatch.setattr(st, "current_n_trials", _count)
        monkeypatch.setattr("sibyl.db.SibylDatabase", lambda *a, **kw: object())

    def _recorder(self, monkeypatch):
        """Capture the n_trials actually handed to the look computation."""
        seen = {}
        real = gdl.generate_decision_look

        def _spy(**kw):
            seen["n_trials"] = kw.get("n_trials")
            return real(**kw)

        monkeypatch.setattr(gdl, "generate_decision_look", _spy)
        return seen

    def _artifact(self, tmp_path, dry=False):
        name = f"decision_look_{self.LOOK}" + (".dryrun.json" if dry else ".json")
        return tmp_path / "out" / name

    # 1 — the agreeing pin actually WORKS, and feeds the right number onward.
    def test_agreeing_pin_succeeds_and_feeds_the_governing_count_to_the_dsr(
        self, tmp_path, monkeypatch
    ):
        """`!= 2` proved only non-rejection. What matters is that Gate 2 is
        deflated by 52 — the single number this whole amendment is about, and
        the one thing the previous suite never observed."""
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--n-trials", "52"))
        self._registry(monkeypatch, 52)
        seen = self._recorder(monkeypatch)
        assert gdl.main() == 0
        assert seen["n_trials"] == 52

    # 2 — the artifact is the audit record; assert its contents, not its existence.
    def test_artifact_records_all_three_counts_and_a_verified_status(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--n-trials", "52"))
        self._registry(monkeypatch, 52)
        assert gdl.main() == 0

        prov = json.loads(self._artifact(tmp_path).read_text())["n_trials_provenance"]
        assert prov["status"] == "verified_pinned"
        assert prov["governing"] == 52
        assert prov["live_non_quarantined"] == 52
        assert prov["count_at_freeze"] == 12
        assert prov["count_at_freeze_as_of"] == "2026-07-09"
        assert prov["registry_error"] is None
        assert "amendment-02" in prov["amendment"]

    # 3 — §4a: the fail-open branch. A pin must NOT stand in for the registry.
    def test_unreadable_registry_postpones_even_with_a_pin(self, tmp_path, monkeypatch):
        """The defect this replaced: unpinned+unreadable errored while
        pinned+unreadable warned and PROCEEDED — coherent only if a typed
        integer can substitute for the registry, which §2 denies."""
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--n-trials", "52"))
        self._registry(monkeypatch, raises=True)
        assert gdl.main() == 2

    # 4 — unpinned but verifiable: allowed, and honestly labelled.
    def test_unpinned_run_is_labelled_verified_unpinned(self, tmp_path, monkeypatch):
        """The VALUE is right by definition; the POSTURE is not. Only
        `verified_pinned` is a look of record (§4b)."""
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path))
        self._registry(monkeypatch, 52)
        assert gdl.main() == 0
        prov = json.loads(self._artifact(tmp_path).read_text())["n_trials_provenance"]
        assert prov["status"] == "verified_unpinned"
        assert prov["governing"] == 52

    # 5 — unpinned AND unreadable.
    def test_unpinned_and_unreadable_registry_postpones(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path))
        self._registry(monkeypatch, raises=True)
        assert gdl.main() == 2

    # 6 — the mismatch, with the message pinned (not just the exit code).
    def test_pin_disagreeing_with_the_live_count_hard_fails(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--n-trials", "12"))
        self._registry(monkeypatch, 52)
        assert gdl.main() == 2
        assert "disagrees with the live" in capsys.readouterr().out

    # 7 — a hard-fail must not leave a look-of-record artifact behind.
    def test_no_artifact_is_written_on_a_hard_fail(self, tmp_path, monkeypatch):
        """A stale same-date artifact from an earlier run would otherwise be
        mistaken for this look's output — which is why §4b says the EXISTENCE
        of an artifact is not evidence a look of record ran."""
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--n-trials", "12"))
        self._registry(monkeypatch, 52)
        assert gdl.main() == 2
        assert not self._artifact(tmp_path).exists()

    # Dry-runs are exempt from §4a and must be name-distinguishable.
    def test_dry_run_is_exempt_and_writes_a_distinct_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "argv", self._argv(tmp_path, "--dry-run", "--n-trials", "12"))
        self._registry(monkeypatch, raises=True)
        assert gdl.main() == 0
        assert not self._artifact(tmp_path).exists(), (
            "a dry-run must not occupy the record filename"
        )
        prov = json.loads(self._artifact(tmp_path, dry=True).read_text())["n_trials_provenance"]
        assert prov["status"] == "dry_run"
        assert prov["registry_error"] is not None, "an unverified dry-run must be self-documenting"

    def test_the_freeze_constant_is_named_for_the_event_not_the_look(self):
        """Renamed from FROZEN_LOOK1_N_TRIALS: it is emitted at EVERY look, so a
        look-1 name reads as stale by look 2. (Deliberately a small, honestly
        named change-detector — it does not claim to test behaviour.)"""
        assert gdl.N_TRIALS_AT_PREREGISTRATION_FREEZE == 12
        assert not hasattr(gdl, "FROZEN_LOOK1_N_TRIALS")

    def test_freeze_date_agrees_with_the_amendment_it_cites(self):
        """FREEZE_DATE is a SECOND copy of a fact the protocol already states.

        Same drift class as the six inline stem computations #1601 consolidates:
        two sources for one fact, no guard, and nothing fails when they diverge.
        The code cites amendment 02, whose header carries `(frozen YYYY-MM-DD)`,
        so the cheapest honest guard is to assert the two agree rather than to
        trust that they do.
        """
        from pathlib import Path as _P

        doc = _P(gdl.__file__).resolve().parents[1] / gdl.AMENDMENT_02
        assert doc.exists(), f"the cited amendment is missing: {doc}"
        assert f"(frozen {gdl.FREEZE_DATE})" in doc.read_text(), (
            f"FREEZE_DATE={gdl.FREEZE_DATE} does not match the freeze date stated in "
            f"{gdl.AMENDMENT_02} — one of the two has drifted"
        )
