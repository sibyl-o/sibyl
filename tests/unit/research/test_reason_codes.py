"""#2005 — a rejection's identity is DECLARED, not inferred from display text.

The archive keys idempotency on the reason. That meant normalising a
human-readable f-string: a prefix allowlist plus a numeric-collapsing regex,
inferring identity from prose. The inference missed four families across three
review passes — `backtest_gate_error`; then the SIGN on mean_ic/ci_low and the
categorical tail of backtest_gate_hold; then `degenerate: pred_std` and the
ADR-016 posterior floor, found only by reading source. A fifth pass here turned
up `backtest_gate_pass`, `artifact_registered`, `artifact_already_registered`
and `skipped_ungated_domain`. Hand-enumeration does not converge.

`Reason` is a `str` subclass on purpose: every existing consumer — logs, the
reason_code column, `== BASELINE_REASON` comparisons — is untouched, so this is
not a breaking refactor of ~20 sites and their readers.
"""

from __future__ import annotations

from sibyl.research.tournament import Reason, ReasonCode, Tournament


def test_a_reason_is_a_real_string():
    """The back-compat promise. If this breaks, every consumer breaks."""
    r = Reason(ReasonCode.NO_MEAN_IC, "no_mean_ic")
    assert isinstance(r, str)
    assert r == "no_mean_ic"
    assert r.upper() == "NO_MEAN_IC"
    assert f"{r}!" == "no_mean_ic!"


def test_the_key_is_the_code_not_the_prose():
    """Same rule, wildly different measured values -> ONE key. No regex."""
    a = Reason(ReasonCode.MEAN_IC_BELOW_BAR, "mean_ic 0.4637 below baseline+delta (0.4637+0.0200)")
    b = Reason(ReasonCode.MEAN_IC_BELOW_BAR, "mean_ic -0.9911 below baseline+delta (-0.1+0.0200)")
    assert Tournament._stable_reason(a) == Tournament._stable_reason(b) == "mean_ic_below_bar"


def test_rewording_a_message_cannot_move_the_key():
    """The failure the enum exists to prevent: a copy edit silently reopening
    the duplicate window."""
    before = Reason(ReasonCode.STREAK_BELOW_REQUIRED, "streak 0 below required 4")
    after = Reason(ReasonCode.STREAK_BELOW_REQUIRED, "streak 0 under the required 4")
    assert Tournament._stable_reason(before) == Tournament._stable_reason(after)


def test_the_dsr_split_is_now_structural_not_argued():
    """'could not be computed' vs 'computed and too low' are different causal
    stories. Two review rounds argued about whether the normaliser preserved
    that; two codes settle it by construction.

    Drives the real SITE. An earlier version compared the two enum members,
    which is true BY DEFINITION and survives collapsing the emission site to a
    single code — it tested the enum, not the code that picks between them.
    Mutation proved it: forcing the site to always emit DSR_BELOW_FLOOR reddened
    nothing.
    """
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        t = Tournament(
            domain="equities",
            state_path=Path(d) / "s.json",
            baseline_ic=0.0,
            promotion_ic_delta=0.0,
        )
        t.state.challengers["c"] = {"name": "c", "active": True}

        class _Missing:
            challenger_name, mean_ic, n_rounds = "c", 0.9, 5
            consecutive_lead_rounds, pred_std = 99, None
            deflated_sharpe = None

        class _Low(_Missing):
            deflated_sharpe = 0.01

        _, missing = t.is_auto_promotable(_Missing(), streak_required=0)
        _, low = t.is_auto_promotable(_Low(), streak_required=0)
        assert missing.code == ReasonCode.DSR_UNCOMPUTABLE
        assert low.code == ReasonCode.DSR_BELOW_FLOOR


def test_every_code_is_distinct():
    """Two rules sharing a code would silently merge in the archive."""
    values = [c.value for c in ReasonCode]
    assert len(values) == len(set(values))


def test_legacy_strings_still_normalise():
    """Rows already in the archive, and any unconverted producer, must keep
    resolving — which is why the normaliser is KEPT rather than deleted."""
    assert Tournament._stable_reason("streak 0 below required 4") == "streak # below required #"
    assert Tournament._stable_reason("spec_error: boom") == "spec_error"


def test_the_emission_sites_actually_carry_codes():
    """A code declared but never attached is the 'value passed is not a value
    used' trap. Drive the real predicate."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        t = Tournament(domain="equities", state_path=Path(d) / "s.json")
        t.state.challengers["c"] = {"name": "c", "active": True}

        class _E:
            challenger_name, mean_ic, n_rounds = "c", None, 3
            consecutive_lead_rounds, deflated_sharpe, pred_std = 9, 0.99, None

        ok, reason = t.is_auto_promotable(_E())
        assert ok is False
        assert getattr(reason, "code", None) == ReasonCode.NO_MEAN_IC, (
            "the site must attach a code, not just return a string"
        )


# --- panel #2020: the two findings that survived verification ---------------


def test_reason_code_survives_to_the_key():
    """No string op may sit between emission and the key.

    A `.strip()`, `+`, slice or f-string anywhere on that path yields a plain
    `str`, drops `.code`, and the legacy normaliser then produces a DIFFERENT
    key for the same rule — forking the archive with no signal at all. No live
    path does this today; this is the guarantee that keeps it that way, rather
    than a comment asking nicely.
    """
    r = Reason(ReasonCode.DSR_BELOW_FLOOR, "DSR 0.100 below floor 0.500")
    assert Tournament._stable_reason(r) == "dsr_below_floor"
    # what the regression looks like, spelled out so the pin is unambiguous
    assert Tournament._stable_reason(r.strip()) == "DSR # below floor #"


def test_the_key_is_the_enum_value_not_its_repr():
    """`str()` on a plain Enum yields "ReasonCode.X". This value IS the archive
    key, so a base-class edit would silently re-key everything with no type
    error to catch it. `.value` is explicit and version-proof."""
    for code in ReasonCode:
        assert Tournament._stable_reason(Reason(code, "any detail")) == code.value


def test_two_codes_sharing_prose_collapse_in_a_set():
    """A DELIBERATE trap, pinned so it is discovered here and not in the archive.

    `==`/`hash` are `str`'s — which is exactly what makes `decision.reason ==
    BASELINE_REASON` keep working — so two different codes with the same detail
    text are one object to a `set`. Overriding `__eq__` would break the
    compatibility this class exists for. The rule is: key on `.code`, never on
    the `Reason`.
    """
    a = Reason(ReasonCode.DSR_BELOW_FLOOR, "same text")
    b = Reason(ReasonCode.DSR_UNCOMPUTABLE, "same text")
    assert a == b and len({a, b}) == 1  # the trap
    assert len({a.code, b.code}) == 2  # the way around it
