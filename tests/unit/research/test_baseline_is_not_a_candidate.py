"""tests/unit/research/test_baseline_is_not_a_candidate.py — the bar is not a hypothesis.

Found by reading the verdict archive after its first live tournament round. Every
IC rejection showed a challenger's IC exactly equal to its own bar:

    crypto_v16b_baseline  | mean_ic 0.5842 below baseline+delta (0.5842+0.0200)

The `*_baseline` entries exist to MEASURE the bar (`_measured_baseline_ic`), but
they also sit on the leaderboard, so `is_auto_promotable` evaluated them against
themselves: `x < x + 0.02`, tautologically true.

Three consequences, all fixed here:

1. The archive filled with phantom rejections that impersonate MARGINAL failures
   ("tied the bar, missed delta") — the kind that invites a wrong tuning response.
2. The baseline counted toward `n_active`, so DSR deflation and the Sidak
   correction were over-strict for every genuine challenger in the round. Its
   false-positive probability is zero, so it does not belong in a FWER family.
3. **A latent safety bug**: the correct outcome was held up by the SIGN OF A
   CONSTANT. With `ic_delta_required = 0`, `x < x + 0` is False, the baseline
   becomes ELIGIBLE, and the incumbent guard cannot catch it
   (`crypto_v16b_baseline` != `crypto_v16b`) — so production would be
   shadow-promoted under a second name, the exact failure that guard exists to
   prevent.
"""

from __future__ import annotations

import pytest

from sibyl.research.tournament import (
    BASELINE_REASON,
    AutoPromoteDecision,
    LeaderboardEntry,
    Tournament,
)


def _entry(name: str, ic: float, **over) -> LeaderboardEntry:
    kwargs = {
        "challenger_name": name,
        "mean_ic": ic,
        "std_ic": 0.01,
        "ic_ir": 5.0,
        "last_ic": ic,
        "n_rounds": 5,
        "consecutive_lead_rounds": 9,
        "deflated_sharpe": 0.99,
        "eligible_for_shadow_soak": True,
        "last_updated": "2026-08-29T00:00:00+00:00",
        "n_observations": 100,
    }
    kwargs.update(over)
    fields = set(LeaderboardEntry.__dataclass_fields__)
    return LeaderboardEntry(**{k: v for k, v in kwargs.items() if k in fields})


@pytest.fixture
def tournament(tmp_path):
    t = Tournament(domain="crypto", state_path=tmp_path / "s.json")
    t.state.challengers["crypto_v16b_baseline"] = {
        "name": "crypto_v16b_baseline",
        "parent_model_id": "crypto_v16b",
        "active": True,
    }
    t.state.challengers["cand_real"] = {
        "name": "cand_real",
        "parent_model_id": "crypto_v16b",
        "active": True,
    }
    return t


# ── role detection ────────────────────────────────────────────────


def test_explicit_role_marks_a_baseline(tournament):
    """Role is machine-readable; keying on a name string is how this bug survived."""
    assert Tournament._is_baseline("anything", {"role": "baseline"}) is True


def test_legacy_suffix_still_recognised(tournament):
    """The ~7 already-seeded rosters carry no role field and must keep working."""
    assert Tournament._is_baseline("crypto_v16b_baseline", {}) is True
    assert Tournament._is_baseline("crypto_v16b_baseline", None) is True


def test_a_real_challenger_is_not_a_baseline(tournament):
    assert Tournament._is_baseline("cand_real", {"parent_model_id": "crypto_v16b"}) is False


def test_explicit_non_baseline_role_overrides_the_suffix():
    """An explicit role must win, so a legitimately-named entry can opt out."""
    assert Tournament._is_baseline("weird_baseline", {"role": "challenger"}) is False


# ── the refusal is STRUCTURAL, not arithmetic ─────────────────────


def test_the_guard_lives_in_the_eligibility_predicate_not_the_caller(tournament):
    """PANEL-FOUND (7/7, blocking): the safety boundary was at one call site.

    `is_auto_promotable` is public and callable directly — by a subclass that
    reimplements the promotion loop, a dry-run tool, or any future caller. With
    the guard only in `auto_promote_eligible`, every one of those reopened the
    delta <= 0 hole. Enforced at the gate, they all inherit it.
    """
    ok, reason = tournament.is_auto_promotable(
        _entry("crypto_v16b_baseline", 0.5842), ic_delta_required=0.0
    )
    assert ok is False
    assert reason == BASELINE_REASON


def test_an_ambiguous_bar_fails_closed(tournament, caplog):
    """PANEL-FOUND: alphabetical tie-breaking silently set the bar for everyone.

    Two baselines on one roster means the threshold for every genuine challenger
    would be chosen by sort order — deterministic but meaningless. Refuse and
    fall back to the static constant instead.
    """
    import logging

    tournament.state.challengers["aaa_baseline"] = {"name": "aaa_baseline", "active": True}
    tournament.state.rounds.append(
        {
            "challenger_name": "aaa_baseline",
            "round_at": "2026-08-01",
            "ic": 0.99,
            "n_observations": 100,
            "n_tickers": 10,
        }
    )
    with caplog.at_level(logging.ERROR, logger="sibyl.research.tournament"):
        assert tournament._measured_baseline_ic() is None
    assert any("AMBIGUOUS" in r.message for r in caplog.records)


def test_the_refusal_key_is_stable_across_rounds(tournament):
    """A structural invariant is not a per-round verdict."""
    a = tournament._verdict_key(
        AutoPromoteDecision("crypto_v16b_baseline", None, False, BASELINE_REASON),
        _entry("crypto_v16b_baseline", 0.5, n_rounds=5),
        tournament.state.challengers["crypto_v16b_baseline"],
        "auto_promote",
    )
    b = tournament._verdict_key(
        AutoPromoteDecision("crypto_v16b_baseline", None, False, BASELINE_REASON),
        _entry("crypto_v16b_baseline", 0.5, n_rounds=99),
        tournament.state.challengers["crypto_v16b_baseline"],
        "auto_promote",
    )
    assert a == b


def test_a_real_rejection_key_still_varies_by_round(tournament):
    """The stable key must be narrow — a genuine verdict is per-round."""
    mk = lambda n: tournament._verdict_key(  # noqa: E731
        AutoPromoteDecision("cand_real", None, False, "no_mean_ic"),
        _entry("cand_real", 0.5, n_rounds=n),
        tournament.state.challengers["cand_real"],
        "auto_promote",
    )
    assert mk(5) != mk(6)


def test_baseline_is_refused_before_any_ic_comparison(tournament):
    """It must never reach is_auto_promotable, so no tautology can be printed."""
    decisions = tournament.auto_promote_eligible(
        [_entry("crypto_v16b_baseline", 0.5842)], registry=object()
    )
    assert len(decisions) == 1
    assert decisions[0].promoted is False
    assert decisions[0].reason == BASELINE_REASON
    assert "below baseline+delta" not in decisions[0].reason


@pytest.mark.parametrize("delta", [0.0, -0.01])
def test_baseline_stays_refused_even_when_delta_cannot_reject_it(tournament, delta):
    """THE SAFETY TEST.

    With delta <= 0 the old arithmetic (`x < x + delta`) no longer rejects the
    baseline, and the incumbent guard does not match it — production would have
    been shadow-promoted under a second name. The refusal must not depend on
    delta's sign.
    """
    decisions = tournament.auto_promote_eligible(
        [_entry("crypto_v16b_baseline", 0.5842)],
        registry=object(),
        ic_delta_required=delta,
    )
    assert decisions[0].promoted is False
    assert decisions[0].reason == BASELINE_REASON


def test_the_refusal_reason_is_not_a_failure_verdict():
    """A bar reading is telemetry, not failed research."""
    assert "fail" not in BASELINE_REASON.lower()
    assert "below" not in BASELINE_REASON.lower()


def test_the_refusal_is_archived_as_INSUFFICIENT_not_FAIL(tournament):
    """SELF-CAUGHT: refusing structurally but filing under FAIL only RELABELS
    the phantom failure.

    `recent_failures()` selects WHERE outcome IN ('FAIL','ABANDONED'), so a
    FAIL-filed bar reference would still reach the synthesizer's "already tried
    and failed" block — telling the model that production's own baseline is a
    dead idea.
    """

    class _Db:
        def __init__(self):
            self.rows = []

        def execute_returning(self, q, p=None):
            self.rows.append(p)
            return (1,)

    db = _Db()
    tournament.auto_promote_eligible(
        [_entry("crypto_v16b_baseline", 0.5842)], registry=object(), _verdict_db=db
    )
    outcomes = [x for x in db.rows[0] if x in ("PASS", "FAIL", "INSUFFICIENT", "ABANDONED")]
    assert outcomes == ["INSUFFICIENT"], outcomes


def test_a_genuine_rejection_is_still_archived_as_FAIL(tournament):
    """The INSUFFICIENT mapping must be narrow — only the bar reference."""

    class _Db:
        def __init__(self):
            self.rows = []

        def execute_returning(self, q, p=None):
            self.rows.append(p)
            return (1,)

    db = _Db()
    tournament.auto_promote_eligible(
        [_entry("cand_real", 0.0001)], registry=object(), _verdict_db=db
    )
    outcomes = [x for x in db.rows[0] if x in ("PASS", "FAIL", "INSUFFICIENT", "ABANDONED")]
    assert outcomes == ["FAIL"], outcomes


# ── multiple-testing count ────────────────────────────────────────


def test_baseline_excluded_from_the_sidak_trial_count(tournament):
    seen: list[int] = []
    original = tournament.is_auto_promotable

    def spy(entry, **kw):
        seen.append(kw.get("n_active"))
        return original(entry, **kw)

    tournament.is_auto_promotable = spy  # type: ignore[method-assign]
    board = [_entry("crypto_v16b_baseline", 0.5), _entry("cand_real", 0.9)]
    tournament.auto_promote_eligible(board, registry=object())
    # One genuine candidate on a 2-entry board -> n_active must be 1, not 2.
    assert seen and all(n == 1 for n in seen), seen


def test_baseline_excluded_from_the_dsr_trial_count(tournament):
    """The DSR site counts active challengers directly, not the leaderboard."""
    assert tournament._promotable_active_count() == 1


def test_count_never_drops_below_one(tournament):
    """A board of only baselines must still yield a valid trial count."""
    del tournament.state.challengers["cand_real"]
    assert tournament._promotable_active_count() >= 1


# ── baseline lookup is domain-scoped and deterministic ────────────


def test_multiple_baselines_are_resolved_deterministically(tournament, caplog):
    """Dict order must not decide which model defines the bar."""
    import logging

    tournament.state.challengers["aaa_baseline"] = {"name": "aaa_baseline", "active": True}
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        first = tournament._measured_baseline_ic()
        second = tournament._measured_baseline_ic()
    assert first == second
    assert any("baseline" in r.message.lower() for r in caplog.records)


def test_genuine_challengers_still_compared_against_the_measured_bar(tournament):
    """The bar itself was a real fix (hardcoded 0.75 vs measured ~0.51) — keep it."""
    tournament.state.rounds.append(
        {
            "challenger_name": "crypto_v16b_baseline",
            "round_at": "2026-08-01",
            "ic": 0.50,
            "n_observations": 100,
            "n_tickers": 10,
        }
    )
    assert tournament._baseline_reference_ic() == pytest.approx(0.50)


# ── panel round 2: blank role must not disable the safety net ─────


@pytest.mark.parametrize("role", ["", "   ", None])
def test_a_blank_role_falls_through_to_the_name_suffix(role):
    """PANEL-FOUND (7/7), and it fails in the DANGEROUS direction.

    The first revision keyed on `"role" in spec`, so `role: ""` read as
    "explicitly not a baseline" and disabled the suffix fallback entirely. A
    `*_baseline` entry with a blank role then became a candidate — and with
    `ic_delta_required <= 0` it is promotable, which is the exact hole this
    method exists to close. Blank is MISSING DATA, not an assertion.
    """
    assert Tournament._is_baseline("crypto_v16b_baseline", {"role": role}) is True


def test_a_non_empty_role_still_wins():
    """The deliberate opt-out must survive the fix above."""
    assert Tournament._is_baseline("weird_baseline", {"role": "challenger"}) is False
    assert Tournament._is_baseline("no_suffix", {"role": "Baseline"}) is True


@pytest.mark.parametrize("spec", [None, "not-a-dict", 42, []])
def test_a_non_dict_spec_never_raises(spec):
    """`_is_baseline` takes Any and is called on whatever the roster holds."""
    assert Tournament._is_baseline("crypto_v16b_baseline", spec) is True
    assert Tournament._is_baseline("cand_real", spec) is False


def test_a_blank_role_baseline_is_still_refused_at_the_gate(tournament):
    """The unit fix must actually reach the safety boundary."""
    tournament.state.challengers["crypto_v16b_baseline"]["role"] = ""
    ok, reason = tournament.is_auto_promotable(
        _entry("crypto_v16b_baseline", 0.5842), ic_delta_required=0.0
    )
    assert ok is False and reason == BASELINE_REASON
