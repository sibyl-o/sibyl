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

    def test_unlabeled_doc_sharing_a_signed_number_fails_loud(self, tmp_path: Path) -> None:
        # Superseded contract: unlabeled used to silently count as draft;
        # the panel fold makes it an explicit "unknown" problem instead.
        _write(tmp_path, "a.md", "A13 — Widget-Lane Amendment", "SIGNED — operator")
        (tmp_path / "b.md").write_text("# A13 — Widget-Lane Amendment take two\n\nno status here\n")
        problems = scan(tmp_path)
        assert len(problems) == 1 and "NO" in problems[0] and "b.md" in problems[0]

    def test_classify_ignores_non_amendment_docs(self, tmp_path: Path) -> None:
        (tmp_path / "log.md").write_text("# Aug-19 campaign log — dated observations\n")
        assert classify(tmp_path / "log.md") is None


class TestRealCorpus:
    def test_live_preregistration_dir_is_collision_free(self) -> None:
        # The canary: this REDDENS the moment a future same-number signed
        # pair lands — which is the entire point of PREREG-FU-1.
        assert REPO_PREREG.is_dir()
        assert scan(REPO_PREREG) == []

    def test_decision_support_companions_are_not_registration_class(self) -> None:
        # Panel 2026-09-06 (#2066) feared the Status line's "A8 registration" /
        # "pre-registration" substrings would make the checker treat this
        # decision-support doc as the active A8 registration. The role gate is
        # the H1, not the Status prose — pin it against the real file.
        assert classify(REPO_PREREG / "2026-09-01-b2-b3-b4-adjudication.md") is None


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
        assert classify(tmp_path / "a.md") == ((9, None), "active")

    def test_blockquoted_superseded_banner_deactivates(self, tmp_path: Path) -> None:
        # The real #2103 banner shape: '> ⚠️ **SUPERSEDED — ...' after the H1.
        (tmp_path / "b.md").write_text(
            "# A9 — Criteria-Lane Amendment: p95 (DRAFT v2)\n\n"
            "> ⚠️ **SUPERSEDED — operator adjudication, 2026-09-05.** This\n"
            "> document lost the race; never cite it.\n\n"
            "**Status: SIGNED — operator, 2026-09-02.**\n"
        )
        assert classify(tmp_path / "b.md") == ((9, None), "inactive")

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
        assert classify(tmp_path / "c.md") == ((9, None), "active")


class TestPanelFolds:
    def test_all_caps_not_signed_is_draft_never_active(self, tmp_path: Path) -> None:
        # Panel HIGH: "NOT SIGNED" contains \bSIGNED\b — negation/draft must
        # be checked before active, case-insensitively.
        _write(
            tmp_path,
            "a.md",
            "A14 — Widget-Lane Amendment",
            "DRAFT — PROPOSED, NOT SIGNED, NOT IN FORCE",
        )
        assert classify(tmp_path / "a.md") == ((14, None), "draft")

    def test_unlabeled_registration_class_doc_fails_loud(self, tmp_path: Path) -> None:
        # Panel HIGH: unlabeled = draft hid misses in both directions; a
        # registration-class doc with no status declaration is now "unknown"
        # and scan() names it as a problem.
        (tmp_path / "a.md").write_text("# A15 — Widget-Lane Amendment\n\nprose only, no status.\n")
        assert classify(tmp_path / "a.md") == ((15, None), "unknown")
        problems = scan(tmp_path)
        assert len(problems) == 1 and "NO" in problems[0]

    def test_multi_number_h1_is_ambiguous_and_fails(self, tmp_path: Path) -> None:
        _write(tmp_path, "a.md", "A18 — Amendment to A17: updated calibration", "SIGNED — operator")
        _key, state = classify(tmp_path / "a.md")
        assert state == "ambiguous"
        problems = scan(tmp_path)
        assert len(problems) == 1 and "MULTIPLE amendment numbers" in problems[0]

    def test_inactive_token_on_continuation_of_signed_doc_stays_active(
        self, tmp_path: Path
    ) -> None:
        # Panel: "this amendment is not itself a pre-registration of
        # collection" on a signed doc's continuation must NOT deactivate it —
        # INACTIVE is trusted only on H1/opening lines.
        (tmp_path / "a.md").write_text(
            "# A16 — Widget-Lane Amendment\n\n"
            "**Status: SIGNED — operator, 2026-09-05; this amendment is\n"
            "not itself a pre-registration of any collection run.**\n"
        )
        assert classify(tmp_path / "a.md") == ((16, None), "active")

    def test_second_continuation_line_is_seen(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").write_text(
            "# A19 — Widget-Lane Amendment\n\n"
            "**Status: the operator recorded this document as\n"
            "carrying a full set of answers and it is hereby\n"
            "REGISTERED and in effect.**\n"
        )
        assert classify(tmp_path / "a.md") == ((19, None), "active")


class TestChildAmendments:
    def test_child_amendment_never_collides_with_its_base(self, tmp_path: Path) -> None:
        # The 2026-09-05 production false positive: "A9 Amendment 1"
        # (REGISTERED) beside the operative A9 base (REGISTERED) blocked
        # every open PR's lint job. A child's identity is (lane, ordinal).
        _write(tmp_path, "base.md", "A9 — Calibration study C4", "REGISTERED — operator-signed")
        (tmp_path / "amend1.md").write_text(
            "# A9 Amendment 1 — parallel corpus generation and a measured compute budget\n\n"
            "**Status: REGISTERED — operator-signed.**\n\n"
            "**Amends:** `base.md` — §6.1.6 only.\n"
        )
        assert classify(tmp_path / "amend1.md") == ((9, 1), "active")
        assert scan(tmp_path) == []

    def test_two_active_children_with_same_ordinal_collide(self, tmp_path: Path) -> None:
        for name, title in (("a.md", "parallel generation"), ("b.md", "budget raise")):
            (tmp_path / name).write_text(
                f"# A9 Amendment 1 — {title}\n\n**Status: SIGNED — operator.**\n\n"
                "**Amends:** `base.md`\n"
            )
        problems = scan(tmp_path)
        assert len(problems) == 1 and "Amendment 1" in problems[0] and "2 ACTIVE" in problems[0]

    def test_different_ordinals_do_not_collide(self, tmp_path: Path) -> None:
        for name, h1 in (("a.md", "A9 Amendment 1 — parallel"), ("b.md", "A9 Amendment 2 — other")):
            (tmp_path / name).write_text(
                f"# {h1}\n\n**Status: SIGNED — operator.**\n\n**Amends:** `base.md`\n"
            )
        assert scan(tmp_path) == []

    def test_prose_ordinal_without_amends_stays_base_and_collides(self, tmp_path: Path) -> None:
        # Panel HIGH (bypass direction a): a competing BASE registration
        # whose H1 merely mentions "amendment 2" must NOT escape the base
        # group — without a structural **Amends:** line it stays (lane, None).
        _write(tmp_path, "a.md", "A9 — Calibration study C4", "REGISTERED — operator-signed")
        _write(
            tmp_path,
            "b.md",
            "A9 — notes on amendment 2 rollout, a pre-registration",
            "SIGNED — operator",
        )
        problems = scan(tmp_path)
        assert len(problems) == 1 and "2 ACTIVE" in problems[0]

    def test_amends_without_ordinal_fails_loud(self, tmp_path: Path) -> None:
        # Panel HIGH (bypass direction b): an ordinal-less child must not
        # silently rejoin the base group (the original false positive) —
        # it is a named problem instead.
        (tmp_path / "a.md").write_text(
            "# A9 — revised budget amendment\n\n**Status: SIGNED — operator.**\n\n"
            "**Amends:** `base.md`\n"
        )
        problems = scan(tmp_path)
        assert len(problems) == 1 and "Amends" in problems[0]

    def test_verbatim_production_h1_is_a_clean_child(self, tmp_path: Path) -> None:
        # The exact shape that false-fired in production on 2026-09-05.
        (tmp_path / "amend.md").write_text(
            "# A9 Amendment 1 — parallel corpus generation and a measured compute budget\n\n"
            '**Status: REGISTERED — operator-signed ("sign it", 2026-09-05 14:52 ET).**\n\n'
            "**Amends:** `2026-09-02-a9-composition-tolerance-calibration.md` (#2093,\n"
            "the operative A9 registration) — §6.1.6 only.\n"
        )
        _write(
            tmp_path,
            "base.md",
            "A9 — Calibration study C4: the composition split-half tolerance",
            "REGISTERED — operator-signed",
        )
        assert classify(tmp_path / "amend.md") == ((9, 1), "active")
        assert scan(tmp_path) == []
