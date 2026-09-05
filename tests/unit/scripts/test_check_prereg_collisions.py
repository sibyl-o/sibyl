"""PREREG-FU-1: the registration-collision scan must catch the 2026-09-02
A9 class (two active same-number registrations) and must PASS the real
corpus as it stands after the #2103 supersession."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_prereg_collisions.py"
_spec = importlib.util.spec_from_file_location("check_prereg_collisions", _SCRIPT)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
classify, scan = _mod.classify, _mod.scan

REPO_PREREG = Path(__file__).resolve().parents[3] / "docs" / "preregistration"


def _write(d: Path, name: str, h1: str, status: str) -> None:
    (d / name).write_text(f"# {h1}\n\n**Status: {status}**\n\nbody\n")


class TestCollisionRules:
    def test_two_active_same_number_fails(self, tmp_path: Path) -> None:
        # The historic A9 shape: q90 doc REGISTERED + p95 doc SIGNED.
        _write(tmp_path, "a.md", "A9 — Calibration study C4: q90", "REGISTERED — operator-signed")
        _write(
            tmp_path, "b.md", "A9 — Criteria-Lane Amendment: p95", "SIGNED — operator, 2026-09-02"
        )
        problems = scan(tmp_path)
        assert len(problems) == 1 and "2 ACTIVE" in problems[0]

    def test_superseded_second_doc_passes(self, tmp_path: Path) -> None:
        # The post-#2103 shape: the loser carries SUPERSEDED.
        _write(tmp_path, "a.md", "A9 — Calibration study C4: q90", "REGISTERED — operator-signed")
        _write(
            tmp_path,
            "b.md",
            "A9 — Criteria-Lane Amendment: p95",
            "SUPERSEDED — operator adjudication",
        )
        assert scan(tmp_path) == []

    def test_active_plus_lingering_draft_fails(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.md", "A12 — Some-Lane Amendment", "SIGNED — operator")
        _write(tmp_path, "b.md", "A12 — Some-Lane Amendment (alt)", "DRAFT — proposed, NOT signed")
        problems = scan(tmp_path)
        assert len(problems) == 1 and "coexists" in problems[0]

    def test_voided_signature_is_inactive(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.md", "Re-gate pre-registration A8", "SIGNATURE VOID")
        assert scan(tmp_path) == []

    def test_companion_docs_excluded_by_role_and_disclaimer(self, tmp_path: Path) -> None:
        # "# A8 — path forward" has no registration-class word in the H1.
        (tmp_path / "plan.md").write_text(
            "# A8 — path forward after the review\n\n**Status:** PLAN. "
            "Not a pre-registration, not a signature.\n"
        )
        _write(tmp_path, "reg.md", "A8 — Instrument-Lane Amendment", "IN FORCE — v2 signed")
        assert scan(tmp_path) == []

    def test_unlabeled_head_counts_as_draft(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.md", "A13 — Widget-Lane Amendment", "SIGNED — operator")
        (tmp_path / "b.md").write_text("# A13 — Widget-Lane Amendment take two\n\nno status here\n")
        problems = scan(tmp_path)
        assert len(problems) == 1 and "coexists" in problems[0]

    def test_classify_ignores_non_amendment_docs(self, tmp_path: Path) -> None:
        (tmp_path / "log.md").write_text("# Aug-19 campaign log — dated observations\n")
        assert classify(tmp_path / "log.md") is None


class TestRealCorpus:
    def test_live_preregistration_dir_is_collision_free(self) -> None:
        # The canary: this REDDENS the moment a future same-number signed
        # pair lands — which is the entire point of PREREG-FU-1.
        assert REPO_PREREG.is_dir()
        assert scan(REPO_PREREG) == []


class TestNarrativeImmunity:
    def test_prose_mentions_of_other_docs_fates_do_not_deactivate(self, tmp_path: Path) -> None:
        # The null test's catch: "A8 is taken by the voided re-gate campaign"
        # in BODY prose must not flip a live registration to inactive —
        # status is read from declaration lines only.
        (tmp_path / "a.md").write_text(
            "# A9 — Calibration study C4\n\n"
            "**Status: REGISTERED — operator-signed.**\n\n"
            "The memo proposed A8; A8 is taken by the voided re-gate\n"
            "campaign, whose signature was superseded by nothing.\n"
        )
        assert classify(tmp_path / "a.md") == (9, "active")

    def test_blockquoted_superseded_banner_deactivates(self, tmp_path: Path) -> None:
        # The real #2103 banner shape: '> ⚠️ **SUPERSEDED — ...' after the H1.
        (tmp_path / "b.md").write_text(
            "# A9 — Criteria-Lane Amendment: p95 (DRAFT v2)\n\n"
            "> ⚠️ **SUPERSEDED — operator adjudication, 2026-09-05.** This\n"
            "> document lost the race; never cite it.\n\n"
            "**Status: SIGNED — operator, 2026-09-02.**\n"
        )
        assert classify(tmp_path / "b.md") == (9, "inactive")

    def test_status_flowing_into_narrative_without_blank_line(self, tmp_path: Path) -> None:
        # Second null-test catch: the status block runs WITHOUT a blank line
        # into **Numbering:** narrative mentioning "the voided re-gate
        # campaign" — a paragraph-greedy capture read that as inactive.
        (tmp_path / "c.md").write_text(
            "# A9 — Criteria-Lane Amendment: C4\n\n"
            "**Status: SIGNED — operator, 2026-09-02 (panel-reviewed F17; v2 is the\n"
            "adjudicated response). Zero collection calls until §5 completes.** v2\n"
            "incorporates the panel review.\n"
            "**Numbering:** the memo proposed A8; A8 is taken by the voided\n"
            "re-gate campaign (disqualified on identification).\n"
        )
        assert classify(tmp_path / "c.md") == (9, "active")
