"""tests/unit/research/test_verdict_key_stability.py — keys must survive a re-run.

Found in PRODUCTION on the archive's first day. The first tournament round wrote
18 rows whose reason codes interpolate measured floats:

    mean_ic 0.4637 below baseline+delta (0.4637+0.0200)
    streak 0 below required 4

Those numbers move every round, so the idempotency key moved with them,
ON CONFLICT DO NOTHING never fired, and the next round would have duplicated all
18 — biasing precisely the base rate the archive exists to provide.

The prefix allowlist that was supposed to catch this had already missed four
families across two review rounds, because they are returned as tuples from
`is_auto_promotable` rather than written as `reason=f"..."`. Enumeration does not
scale; normalising the numbers out does.
"""

from __future__ import annotations

import pytest

from sibyl.research.tournament import Tournament

# Every reason string the tournament can actually emit, verbatim from source.
_REAL_REASONS = [
    "dsr_below_floor",
    "no_mean_ic",
    "lost_to_baseline",
    "auto:strict_gates",
    "backtest_gate_hold",
    "register_error",
    "already shadow_production (idempotent skip)",
    "mean_ic 0.4637 below baseline+delta (0.4637+0.0200)",
    "streak 0 below required 4",
    "DSR 0.1234 below floor 0.600",
    "backtest_gate_error: boom",
    "spec_error: boom",
    "registry.promote failed: boom",
    "adr005_gate:insufficient_dl_experts",
    "adr005_gate:eval_error: boom",
]


@pytest.mark.parametrize("reason", _REAL_REASONS)
def test_every_real_reason_produces_a_string_key(reason):
    assert isinstance(Tournament._stable_reason(reason), str)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # The four families found in production, all numeric.
        (
            "mean_ic 0.4637 below baseline+delta (0.4637+0.0200)",
            "mean_ic 0.5911 below baseline+delta (0.5911+0.0200)",
        ),
        ("streak 0 below required 4", "streak 2 below required 4"),
        ("DSR 0.1234 below floor 0.600", "DSR 0.9876 below floor 0.600"),
        # Exception-bearing families, already handled by the prefix rule.
        ("spec_error: conn 0x7f died", "spec_error: conn 0x9a died"),
        ("backtest_gate_error: boom", "backtest_gate_error: bang"),
        ("registry.promote failed: a", "registry.promote failed: b"),
        ("adr005_gate:eval_error: a", "adr005_gate:eval_error: b"),
    ],
)
def test_a_rerun_of_the_same_rule_keys_identically(first, second):
    """Same rejection RULE, different measured values -> ONE archived verdict."""
    assert Tournament._stable_reason(first) == Tournament._stable_reason(second)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("dsr_below_floor", "no_mean_ic"),
        ("streak 0 below required 4", "DSR 0.1 below floor 0.6"),
        ("mean_ic 0.1 below baseline+delta (0.1+0.02)", "streak 0 below required 4"),
        # Finite, stable ADR-005 hold reasons must stay distinct from each other
        # and from the eval_error variant.
        ("adr005_gate:insufficient_dl_experts", "adr005_gate:insufficient_diversity"),
        ("adr005_gate:insufficient_dl_experts", "adr005_gate:eval_error: boom"),
        ("spec_error: x", "register_error: x"),
    ],
)
def test_genuinely_different_rules_stay_distinct(a, b):
    """Normalisation must not collapse two different rejection rules into one."""
    assert Tournament._stable_reason(a) != Tournament._stable_reason(b)


def test_the_full_reason_is_still_recorded_verbatim(tmp_path):
    """Normalisation is for the KEY only; reason_code keeps every digit."""

    class _Db:
        def __init__(self):
            self.rows = []

        def execute_returning(self, q, p=None):
            self.rows.append(p)
            return (1,)

    from sibyl.research.tournament import AutoPromoteDecision

    t = Tournament(domain="equities", state_path=tmp_path / "s.json")
    t.state.challengers["c"] = {"name": "c", "active": True}
    db = _Db()
    detail = "mean_ic 0.4637 below baseline+delta (0.4637+0.0200)"
    t._record_verdicts([AutoPromoteDecision("c", None, False, detail)], [], _db=db)
    assert detail in [x for x in db.rows[0] if isinstance(x, str)]


def test_numbers_are_normalised_not_deleted():
    """Collapsing to a placeholder keeps the shape; deleting would fuse tokens."""
    key = Tournament._stable_reason("streak 0 below required 4")
    assert "streak" in key and "below required" in key
    assert "0" not in key and "4" not in key


@pytest.mark.parametrize(
    "reason",
    ["adr005_gate:insufficient_dl_experts", "adr005_gate_v2:x", "crypto_v16b_below_bar"],
)
def test_digits_inside_identifiers_are_preserved(reason):
    """Digits in a NAME are identity; only standalone tokens are measurements.

    A blanket \\d+ rewrite turns adr005_gate into adr#_gate, which would collide
    with a future adr006_gate and erase the v2 in adr005_gate_v2.
    """
    assert Tournament._stable_reason(reason) == reason


def test_two_adr_versions_would_not_collide():
    assert Tournament._stable_reason("adr005_gate:x") != Tournament._stable_reason("adr006_gate:x")
