"""The paper-config ↔ registry wiring check (#1764's standing trap).

The four-quadrant truth table is the contract; both failure quadrants are
states the repo has actually been in (2026-08-08 mlb_20260712 revocation).
"""

from __future__ import annotations

from sibyl.auditing.checks.models import (
    _MODEL_DIR_SENTINELS,
    evaluate_paper_registry_wiring,
)


class TestTruthTable:
    def test_sentinel_with_production_is_intact(self) -> None:
        ok, _ = evaluate_paper_registry_wiring("@production", True)
        assert ok

    def test_pin_with_production_is_the_severed_wire(self) -> None:
        """#1764: a successor promoted while the config stays pinned — the
        gate flip silently never reaches the daemon. The check must nag until
        the sentinel is restored."""
        ok, why = evaluate_paper_registry_wiring("models/mlb_20260712", True)
        assert not ok
        assert "@production" in why and "PINNED" in why

    def test_sentinel_without_production_is_the_crash_loop(self) -> None:
        """The 2026-08-08 near-miss: get_production()->None makes the sentinel
        unresolvable, and _resolve_model_dir raises on the next restart —
        stranding the open book whose settles run in-daemon."""
        ok, why = evaluate_paper_registry_wiring("@production", False)
        assert not ok
        assert "crash-loop" in why

    def test_pin_without_production_is_the_deliberate_state(self) -> None:
        """The post-revocation state the runbook execution left on purpose."""
        ok, _ = evaluate_paper_registry_wiring("models/mlb_20260712", False)
        assert ok

    def test_missing_model_dir_is_a_failure_not_a_pass(self) -> None:
        ok, _ = evaluate_paper_registry_wiring(None, True)
        assert not ok

    def test_every_sentinel_spelling_counts_as_following(self) -> None:
        for s in _MODEL_DIR_SENTINELS:
            ok, _ = evaluate_paper_registry_wiring(s, True)
            assert ok, s


def test_sentinel_set_matches_factory() -> None:
    """The KEEP-IN-SYNC contract, enforced by test rather than comment.

    The set is duplicated because auditing checks must stay import-light;
    this test is what makes the duplication safe.
    """
    from sibyl.cli.factory import _REGISTRY_MODEL_DIR_SENTINELS

    assert _MODEL_DIR_SENTINELS == _REGISTRY_MODEL_DIR_SENTINELS


class TestPaperActiveFallback:
    def test_paper_active_resolves_without_production(self) -> None:
        """@paper_active is a FALLBACK CHAIN (get_paper_active or
        get_production) — with a paper_active model set it resolves fine, and
        calling it a crash-loop would cry wolf at a daemon that starts."""
        ok, why = evaluate_paper_registry_wiring("@paper_active", False, True)
        assert ok, why

    def test_paper_active_with_neither_is_still_the_crash_loop(self) -> None:
        ok, why = evaluate_paper_registry_wiring("@paper_active", False, False)
        assert not ok
        assert "crash-loop" in why

    def test_production_sentinel_ignores_paper_active(self) -> None:
        """@production does NOT fall back to paper_active — a paper_active
        model must not silence the crash-loop verdict for it."""
        ok, _ = evaluate_paper_registry_wiring("@production", False, True)
        assert not ok


def test_parse_error_is_not_reported_as_missing_key() -> None:
    from sibyl.auditing.checks.models import _PARSE_ERROR

    ok, why = evaluate_paper_registry_wiring(_PARSE_ERROR, True)
    assert not ok
    assert "parse" in why.lower()


class TestFifthState:
    """Panel (Grok + Kimi, independently): a pin to a MISSING path crash-loops
    on restart exactly like an unresolvable sentinel — and the four-quadrant
    table green-lit it. The same failure mode #1764 guarded against, one
    artifact-GC away."""

    def test_pin_to_missing_path_fails_even_without_production(self) -> None:
        ok, why = evaluate_paper_registry_wiring("models/mlb_20260712", False, pin_exists=False)
        assert not ok
        assert "does not exist" in why

    def test_pin_that_exists_stays_the_deliberate_state(self) -> None:
        ok, _ = evaluate_paper_registry_wiring("models/mlb_20260712", False, pin_exists=True)
        assert ok

    def test_unknowable_existence_does_not_fail(self) -> None:
        """pin_exists=None = the caller could not check (off-host). Failing on
        unknowable state would make the check page on its own blindness."""
        ok, _ = evaluate_paper_registry_wiring("models/mlb_20260712", False, pin_exists=None)
        assert ok
