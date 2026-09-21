"""Set membership leaves the signature for the ledger-drift and frozen-book families.

Same defect B-4 closed for the two unit-liveness families, still live on two
more. A member name is alphabetic, so no volatile-token rule in
``template_reason`` could reach it, and the member list was part of the
signature: one book joining the failing set minted a NEW signature, hence a NEW
GitHub issue, for what is one continuing incident.

Measured on the live issue set before the fix
(``gh issue list --repo sibyl-o/sibyl --label incident --state all --limit 1000``,
2026-09-16):

* ``ledger_drift`` — 7 issues across 6 distinct book sets (#2224, #2198, #2102,
  #1799, #1678, #1552, #1516). One real incident.
* frozen-book ``system`` — 12 issues across 2 distinct book sets (#2193, #2136,
  #2098, #1894, #1867, #1837, #1768, #1736, #1709, #1671, #1532, #1500). One
  real incident.

Every REASON fixture below is a verbatim ``payload->>'message'`` from the gmk
incidents table (``docker exec sibyl-db-1 psql -U sibyl -d sibyl``), not a
reconstruction — the templated issue title is lossy and would not exercise the
parse.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.incident_signature import (
    canonical_liveness,
    canonical_membership_free,
    compute_signature,
    template_reason,
)

# incidents 7377 / 7094 / 6490 / 5534 / 5188 / 4936 on gmk.
LEDGER_DRIFT_REASONS = [
    "paper-ledger shadow fold MISMATCH on 3 book(s): equities_252d(Δcash=0c,Δreal=18901c), "
    "futures(Δcash=5130c,Δreal=116c), vrp(Δcash=0c,Δreal=-177c)",
    "paper-ledger shadow fold MISMATCH on 2 book(s): equities_252d(Δcash=0c,Δreal=17044c), "
    "vrp(Δcash=0c,Δreal=-177c)",
    "paper-ledger shadow fold MISMATCH on 1 book(s): equities_252d(Δcash=0c,Δreal=15566c)",
    "paper-ledger shadow fold MISMATCH on 1 book(s): equities_252d(Δcash=0c,Δreal=-2854c)",
    "paper-ledger shadow fold MISMATCH on 1 book(s): weather_ensemble(Δcash=-29900c,Δreal=-982c)",
    "paper-ledger shadow fold MISMATCH on 1 book(s): equities(Δcash=0c,Δreal=500c)",
]

# incidents 7062 / 6623 / 6345 / 5687 / 5632 on gmk.
FROZEN_BOOK_REASONS = [
    "2 paper book(s) FROZEN (no equity movement in 3d):\n"
    "- mm_economics: 1 distinct equity over 4115 pts\n"
    "- nhl: 1 distinct equity over 4319 pts",
    "3 paper book(s) FROZEN (no equity movement in 3d):\n"
    "- mm_economics: 1 distinct equity over 4121 pts\n"
    "- nhl: 1 distinct equity over 4319 pts\n"
    "- vrp: 1 distinct equity over 863 pts",
    "2 paper book(s) FROZEN (no equity movement in 3d):\n"
    "- mm_economics: 1 distinct equity over 4150 pts\n"
    "- nhl: 1 distinct equity over 4320 pts",
    "3 paper book(s) FROZEN (no equity movement in 3d):\n"
    "- mm_economics: 1 distinct equity over 4240 pts\n"
    "- nhl: 1 distinct equity over 4322 pts\n"
    "- vrp: 1 distinct equity over 871 pts",
]


# ── the defect: a member joining the set must not mint a new signature ──


def test_every_live_ledger_drift_book_set_collapses_to_one_signature():
    """The 6 distinct live book sets, through the real ``template_reason``
    entrypoint (which is what ``compute_signature`` hashes)."""
    assert {template_reason(r) for r in LEDGER_DRIFT_REASONS} == {
        "paper-ledger shadow fold mismatch books=*"
    }


def test_every_live_frozen_book_set_collapses_to_one_signature():
    assert {template_reason(r) for r in FROZEN_BOOK_REASONS} == {"paper books frozen=*"}


def test_a_book_joining_a_failing_ledger_set_does_not_fork_the_signature():
    """The mechanism stated directly: same incident, one more member."""
    two, _ = compute_signature("ledger_drift", None, None, LEDGER_DRIFT_REASONS[1])
    three, _ = compute_signature("ledger_drift", None, None, LEDGER_DRIFT_REASONS[0])
    assert two == three


def test_a_book_joining_a_frozen_set_does_not_fork_the_signature():
    two, _ = compute_signature("system", None, None, FROZEN_BOOK_REASONS[0])
    three, _ = compute_signature("system", None, None, FROZEN_BOOK_REASONS[1])
    assert two == three


def test_a_book_leaving_the_set_does_not_fork_it_either():
    """Churn is symmetric — #2198 (2 books) came AFTER sets that held other
    members, so shrinking must collapse as well as growing."""
    grown, _ = compute_signature("ledger_drift", None, None, LEDGER_DRIFT_REASONS[0])
    shrunk, _ = compute_signature("ledger_drift", None, None, LEDGER_DRIFT_REASONS[2])
    assert grown == shrunk


# ── membership is moved, never dropped ──────────────────────────────────


def test_ledger_membership_survives_in_detail_not_in_the_key():
    key, detail = canonical_membership_free(LEDGER_DRIFT_REASONS[0])
    assert key == "paper-ledger shadow fold mismatch books=*"
    assert detail == "books=equities_252d,futures,vrp"


def test_frozen_membership_survives_in_detail_not_in_the_key():
    key, detail = canonical_membership_free(FROZEN_BOOK_REASONS[1])
    assert key == "paper books frozen=*"
    assert detail == "frozen_books=mm_economics,nhl,vrp"


def test_detail_itself_is_sorted_and_deduped():
    """Assert the DETAIL, not the hash. The next test asserts hash equality, but
    the key is a fixed wildcard — ordering cannot fork it whatever the detail
    does, so that test is not evidence about sorting. Replacing `sorted(...)`
    with `list(...)` in `_ledger_drift_family` survived a mutation run against
    the whole monitoring suite until this assertion existed."""
    _, ledger = canonical_membership_free(
        "paper-ledger shadow fold MISMATCH on 3 book(s): vrp(Δcash=1c,Δreal=2c), "
        "futures(Δcash=3c,Δreal=4c), VRP(Δcash=5c,Δreal=6c)"
    )
    assert ledger == "books=futures,vrp"  # sorted, deduped, lowercased
    _, frozen = canonical_membership_free(
        "3 paper book(s) FROZEN (no equity movement in 3d):\n"
        "- vrp: 1 distinct equity over 10 pts\n"
        "- mm_economics: 1 distinct equity over 20 pts\n"
        "- NHL: 1 distinct equity over 30 pts"
    )
    assert frozen == "frozen_books=mm_economics,nhl,vrp"


def test_the_frozen_family_self_gates_when_called_directly():
    """Its line rule is just "any ``- name:`` bullet", so without its own prefix
    check a direct caller gets ``paper books frozen=*`` back for any bulleted
    text. Panel round 2, 2026-09-16 — confirmed by calling it directly before the
    gate was added: ``_frozen_books_family("triage notes\n- kraken: look")``
    returned ``('paper books frozen=*', 'frozen_books=kraken')``."""
    from sibyl.monitoring.incident_signature import _frozen_books_family

    assert _frozen_books_family("triage notes\n- kraken: look\n- binance: look") is None
    assert _frozen_books_family(FROZEN_BOOK_REASONS[0]) is not None


def test_every_live_book_name_fits_the_shared_charset():
    """Turn the comment on ``_BOOK_NAME_PATTERN`` into an assertion. Recognition
    of both families is DATA-dependent: a book name holding a character outside
    the charset silently collapses members (panel round 2 — confirmed,
    ``sports/nhl(a=1), league/nhl(b=2)`` parses to ``books=nhl``, two books as
    one) or drops the family entirely. Names are the live set on gmk,
    ``ls /home/sibyl/sibyl/data/paper_*_state.json``, 2026-09-16."""
    import re

    from sibyl.monitoring.incident_signature import _BOOK_NAME_PATTERN

    live_books = [
        "copy_trader",
        "crypto",
        "economics",
        "equities",
        "equities_30d",
        "equities_60d",
        "equities_90d",
        "equities_120d",
        "equities_250d",
        "equities_252d",
        "futures",
        "futures_commodity",
        "harvester",
        "mlb",
        "mm_economics",
        "nhl",
        "vrp",
        "weather_ensemble",
    ]
    unmatched = [b for b in live_books if not re.fullmatch(_BOOK_NAME_PATTERN, b)]
    assert unmatched == []


def test_a_hyphenated_or_dotted_book_name_is_captured_whole_by_both_families():
    """One charset (`_BOOK_NAME_PATTERN`), shared. The ledger regex used to be
    the narrower of the two, so `mm-economics` matched only its `economics`
    tail: the name was truncated in `detail` AND `mm-economics` collided with
    `fx-economics` onto one member. No live book carries a hyphen today (every
    `data/paper_*_state.json` name is `[a-z0-9_]`), so this pins the latent
    case, and pins that the two regexes agree."""
    _, ledger = canonical_membership_free(
        "paper-ledger shadow fold MISMATCH on 3 book(s): mm-economics(Δcash=1c,Δreal=2c), "
        "fx-economics(Δcash=3c,Δreal=4c), eq.core(Δcash=5c,Δreal=6c)"
    )
    assert ledger == "books=eq.core,fx-economics,mm-economics"
    _, frozen = canonical_membership_free(
        "2 paper book(s) FROZEN (no equity movement in 3d):\n"
        "- mm-economics: 1 distinct equity over 10 pts\n"
        "- eq.core: 1 distinct equity over 20 pts"
    )
    assert frozen == "frozen_books=eq.core,mm-economics"


def test_ordering_cannot_fork_the_signature():
    a, _ = compute_signature(
        "ledger_drift",
        None,
        None,
        "paper-ledger shadow fold MISMATCH on 2 book(s): vrp(Δcash=1c,Δreal=2c), "
        "futures(Δcash=3c,Δreal=4c)",
    )
    b, _ = compute_signature(
        "ledger_drift",
        None,
        None,
        "paper-ledger shadow fold MISMATCH on 2 book(s): futures(Δcash=3c,Δreal=4c), "
        "vrp(Δcash=1c,Δreal=2c)",
    )
    assert a == b


# ── what must STILL fork ────────────────────────────────────────────────


def test_shadow_and_canonical_folds_stay_distinct_incidents():
    """Membership is the volatile part; the fold's MODE is not. A shadow
    mismatch means the fold is not trusted yet (warning); once
    SIBYL_PAPER_LEDGER_CANONICAL=1 the fold IS the money source-of-truth and a
    mismatch is a books-disagree fault (critical). Collapsing them would
    coalesce the graduation onto the pre-existing shadow incident."""
    shadow = template_reason(
        "paper-ledger shadow fold MISMATCH on 1 book(s): equities(Δcash=0c,Δreal=500c)"
    )
    canonical = template_reason(
        "paper-ledger CANONICAL fold MISMATCH on 1 book(s): equities(Δcash=0c,Δreal=500c)"
    )
    assert shadow == "paper-ledger shadow fold mismatch books=*"
    assert canonical == "paper-ledger canonical fold mismatch books=*"
    assert shadow != canonical


def test_reseed_refusal_is_a_different_ledger_drift_condition_and_is_untouched():
    """``factory._notify_reseed_refused`` also emits ``ledger_drift``, and its
    fork is DELIBERATE (its own docstring): "some books drifted" and "book X was
    REFUSED re-baselining, go look" are different conditions with different
    responses, and only the second is scoped to a book an operator can act on.
    The anchored prefix must not swallow it."""
    reason = (
        "paper-ledger REFUSED to re-baseline book=vrp: drifted again (cash 12c, realized 3c) "
        "after 2 prior re-seed(s) in 48h. The log is left drifted and INTACT so the evidence "
        "survives — the live emitter for this book is dropping events and needs investigation."
    )
    assert canonical_membership_free(reason) is None
    templated = template_reason(reason)
    assert "books=*" not in templated
    assert "book=vrp" in templated  # the book an operator must act on is KEPT


@pytest.mark.parametrize(
    "reason",
    [
        # Claims the frozen-book prefix, enumerates nothing: the rewrite is
        # destructive, so it must fall through rather than collapse.
        "0 paper book(s) FROZEN (no equity movement in 3d):",
        # Claims the ledger prefix, names no book.
        "paper-ledger shadow fold MISMATCH on 0 book(s):",
        # Merely QUOTES one of these alerts inside free text (a digest/summary
        # alert) — not anchored at the start, so not this family.
        "weekly audit: saw '2 paper book(s) FROZEN (no equity movement in 3d)' yesterday",
        "digest: paper-ledger shadow fold MISMATCH on 1 book(s): equities(Δcash=0c) was seen",
    ],
)
def test_lookalikes_are_not_swallowed_by_either_family(reason):
    assert canonical_membership_free(reason) is None


def test_paper_daemon_watchdog_family_is_not_captured_by_the_ledger_prefix():
    """``paper daemon(s) not active`` keeps its own set key (it is keyed on the
    unit set, unchanged by this PR) and must not be reached by the new
    ``paper-ledger`` prefix."""
    assert (
        template_reason("paper daemon(s) not active: sibyl-paper-mlb=activating")
        == "paper daemons down: units=sibyl-paper-mlb"
    )


# ── regression: the two families B-4 already fixed are unchanged ────────

# Verbatim from tests/unit/monitoring/test_incident_signature_liveness.py, which
# took them verbatim from the live flood (#2044/#2043/#2034/#1987 CRITICAL,
# #2023/#2002/#1936 WARNING). Duplicated deliberately: this file asserts that
# folding four families onto one dispatch table left those two byte-identical,
# so it must not import its expectations from the file under regression.
LIVENESS_CRITICAL_REASON = (
    "unit liveness failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,"
    "sibyl-pipeline-audit.service"
)
LIVENESS_WARNING_REASON = (
    "unit liveness: 3 warning finding(s), 2 triggering system-scope timer "
    "sibyl-borg-restore-drill-external.timer last fired 40h ago (threshold 30h) user-scope "
    "timer sibyl-mlb-odds"
)


def test_liveness_critical_family_unchanged():
    assert template_reason(LIVENESS_CRITICAL_REASON) == "unit liveness failed_units=*"
    assert canonical_membership_free(LIVENESS_CRITICAL_REASON) == (
        "unit liveness failed_units=*",
        "failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,"
        "sibyl-pipeline-audit.service",
    )


def test_liveness_warning_family_unchanged():
    assert template_reason(LIVENESS_WARNING_REASON) == "unit liveness warnings=*"
    key, detail = canonical_membership_free(LIVENESS_WARNING_REASON)
    assert key == "unit liveness warnings=*"
    assert "sibyl-borg-restore-drill-external.timer" in detail


def test_liveness_warning_is_matched_before_the_broader_liveness_prefix():
    """The dispatch table is first-match-wins, so the WARNING prefix (strictly
    contained in the CRITICAL one) must be listed first. Reverse the order and
    this reason takes the CRITICAL branch, finds no ``.service`` token, returns
    None, and forks on its timer name again — the exact B-4 defect."""
    assert canonical_membership_free(LIVENESS_WARNING_REASON)[0] == "unit liveness warnings=*"


def test_canonical_liveness_still_answers_only_for_liveness_alerts():
    """``parse_liveness_signature`` (the supersede sweep's inverse) pairs with
    the liveness shapes ONLY. A caller asking "is this a liveness alert?" must
    not be answered yes by a ledger-drift or frozen-book alert now that all four
    share one dispatch table."""
    assert canonical_liveness(LIVENESS_CRITICAL_REASON) is not None
    assert canonical_liveness(LIVENESS_WARNING_REASON) is not None
    assert canonical_liveness(LEDGER_DRIFT_REASONS[0]) is None
    assert canonical_liveness(FROZEN_BOOK_REASONS[0]) is None


def test_the_generic_path_still_case_folds():
    """Panel-found surviving mutation (2026-09-16): dropping `.lower()` from
    `template_reason`'s final line left the ENTIRE monitoring suite green —
    every fixture that reaches the generic path was already lowercase, and every
    mixed-case fixture (`MISMATCH`, `FROZEN`, `REFUSED`) returns a family-key
    constant before that line. `event_type` and the message are free-text
    AlertManager titles under fail-open ingress, so case-folding is what stops
    `Drawdown` and `drawdown` being two incidents."""
    upper, _ = compute_signature(
        "risk_breach", "crypto", "kraken", "Drawdown -8.1% (equity: $92000)"
    )
    lower, _ = compute_signature(
        "risk_breach", "crypto", "kraken", "drawdown -8.1% (equity: $92000)"
    )
    assert upper == lower


def test_a_bare_liveness_prefix_with_no_unit_does_not_join_the_family():
    """Second panel-found surviving mutation: replacing
    `_liveness_critical_family`'s `if not services: return None` with a bare
    family-key return was green across the whole monitoring suite. That guard is
    what stops a message claiming the `unit liveness` prefix while enumerating
    nothing from collapsing onto the fleet's busiest incident — the rewrite is
    destructive, so it must only fire on a real enumeration."""
    reason = "unit liveness sweep completed, nothing to report"
    assert canonical_membership_free(reason) is None
    assert template_reason(reason) == "unit liveness sweep completed, nothing to report"


def test_unrelated_signatures_are_byte_identical_through_compute_signature():
    """Pin a real risk_breach-style (hash, debug) pair: routing four families
    through one table must not perturb a message that is none of them. The hash
    is the same literal test_incident_signature_liveness.py pinned for B-4."""
    h, dbg = compute_signature("risk_breach", "crypto", "kraken", "drawdown -8.1% (equity: $92000)")
    assert dbg == "risk_breach|crypto|kraken|drawdown <n> (equity: $<n>)"
    assert h == "0ad74ee5e90bb7821c8c1e3ae818b1a733e90412"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
