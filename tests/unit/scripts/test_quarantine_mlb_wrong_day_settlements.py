"""Unit cover for the pure parts of the MLB wrong-day settlement quarantine.

The flagging semantics are SQL and are tested against a real server in
``tests/integration/test_quarantine_mlb_wrong_day_pg.py`` — a double taught the
shape of a query can only confirm the shape you taught it. What is pure here is
``classify()``: the decision about WHICH rows are contaminated, which is the only
thing standing between an operator and flagging the wrong rows out of
measurement.

The statsapi lookup is the only I/O ``classify`` performs and it is injected, so
every branch is driven without the network. Everything else — the ticker grammar,
the team-alias table, the ``ok``/``not_found``/``tied``/... verdicts — is the
REAL ``audit_mlb_settled_outcomes`` module, loaded by the script's own
``load_audit``. Faking that too would test this file's idea of a ticker rather
than the oracle both tools actually share.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SPEC_PATH = _ROOT / "scripts" / "quarantine_mlb_wrong_day_settlements.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("_q_mlb_wrong_day", _SPEC_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


script = _load()
audit = script.load_audit()


def _game(home_score: int, away_score: int) -> dict[str, Any]:
    """A statsapi game payload shaped the way ``_Schedule.find`` returns it."""
    return {"teams": {"home": {"score": home_score}, "away": {"score": away_score}}}


class _FakeSchedule:
    """Answers ``find`` from a table keyed on the audit's own lookup arguments.

    Mirrors ``_Schedule``'s real contract: ``(status, game)`` where anything but
    ``("ok", game)`` means no verdict, plus the ``failed_days`` set that tells an
    outage apart from a genuine absence.
    """

    def __init__(self, table: dict[tuple[str, str, str], tuple[str, Any]]) -> None:
        self._table = table
        self.failed_days: set[str] = set()
        self.ok_days: set[str] = set()

    def find(self, day: str, away: str, home: str) -> tuple[str, Any]:
        status, game = self._table.get((day, away, home), ("not_found", None))
        if status == "lookup_failed":
            self.failed_days.add(day)
        else:
            self.ok_days.add(day)
        return status, game


#: One real ticker from the live population, with its real 2026-07-28 result.
#: MIL 8 @ SFG 2 — the away side won, so ``-MIL`` settles TRUE. The ledger
#: recorded FALSE, which is the defect: the settler matched the PREVIOUS night's
#: game (2026-07-27, MIL 0 @ SFG 3) because the shifted row sat a day late.
_WRONG = "KXMLBGAME-26JUL282145MILSF-MIL"
_WRONG_KEY = ("2026-07-28", "MIL", "SFG")

#: Same grammar, same day, a row whose recorded outcome is RIGHT.
_RIGHT = "KXMLBGAME-26JUL282140BOSATH-ATH"
_RIGHT_KEY = ("2026-07-28", "BOS", "OAK")


def _row(pid: str, contract_id: str, outcome: Any, model: str = "mlb_v1", version: int = 1):
    return (pid, model, version, contract_id, outcome)


def test_a_recorded_outcome_that_disagrees_with_the_real_game_is_flagged():
    sched = _FakeSchedule({_WRONG_KEY: ("ok", _game(home_score=2, away_score=8))})
    out = script.classify([_row("p1", _WRONG, False)], audit, sched)

    assert out["to_flag"] == ["p1"]
    assert out["checked"] == 1
    assert out["per_model"]["mlb_v1 v1"] == {"scanned": 1, "checked": 1, "WRONG": 1}
    (detail,) = out["detail"]
    assert detail["true_winner"] == "MIL"
    assert detail["side"] == "MIL"
    assert detail["recorded_outcome"] is False
    # The UTC-day artifact's own signature: a 21:45 ET first pitch is the only
    # kind of game a day-shifted row can be wrong about.
    assert detail["late_start"] is True


def test_a_recorded_outcome_that_agrees_is_left_alone():
    """The population is the WRONG rows, not every row the audit could resolve."""
    sched = _FakeSchedule({_RIGHT_KEY: ("ok", _game(home_score=4, away_score=3))})
    # OAK (home) won 4-3, the contract is `-ATH` (= OAK), so TRUE is correct.
    out = script.classify([_row("p1", _RIGHT, True)], audit, sched)

    assert out["to_flag"] == []
    assert out["checked"] == 1
    assert out["per_model"]["mlb_v1 v1"]["WRONG"] == 0


#: The SAME game from the LOSING side's contract. Both tickers name the
#: 2026-07-28 MIL@SFG game; `-MIL` is the winner's side and `-SFG` the loser's.
_WRONG_LOSER_SIDE = "KXMLBGAME-26JUL282145MILSF-SF"


def test_a_correctly_recorded_LOSS_is_left_alone():
    """The `truth is False` half of the truth table — untested until panel round 4.

    Every other row in these suites has `truth is True` (the ticker's side won),
    so the whole suite proved "flag exactly the disagreements" on half the input
    space. Kimi Q1 named the exploit and it was RUN: changing

        if truth == recorded:      ->      if truth == recorded and recorded:

    left all 34 tests green while making every correctly-settled LOSING row fall
    through to `to_flag`. On the real ledger roughly half the rows record a loss,
    so that is a maximal over-flag — a pass that quarantines most of a domain and
    reports a plausible-looking count.

    This row is the discriminator: side SFG lost 2-8, the ledger correctly says
    FALSE, and it must not be flagged.
    """
    sched = _FakeSchedule({_WRONG_KEY: ("ok", _game(home_score=2, away_score=8))})
    out = script.classify([_row("p1", _WRONG_LOSER_SIDE, False)], audit, sched)

    assert out["to_flag"] == [], "a correctly-recorded LOSS was flagged"
    assert out["checked"] == 1
    assert out["per_model"]["mlb_v1 v1"]["WRONG"] == 0


def test_a_loss_recorded_as_a_win_IS_flagged():
    """The fourth quadrant: `truth is False`, `recorded is True` — a disagreement.

    Paired with the test above so that "not flagged" there is about the outcome
    matching, not about this ticker being unflaggable for some other reason.
    """
    sched = _FakeSchedule({_WRONG_KEY: ("ok", _game(home_score=2, away_score=8))})
    out = script.classify([_row("p1", _WRONG_LOSER_SIDE, True)], audit, sched)

    assert out["to_flag"] == ["p1"]
    (detail,) = out["detail"]
    assert detail["true_winner"] == "MIL"
    assert detail["side"] == "SFG"
    assert detail["recorded_outcome"] is True


#: An EARLY start (14:10 ET). Real, and from the live population: this is the one
#: contaminated contract in the 20 whose first pitch is before 20:00 ET.
_WRONG_EARLY = "KXMLBGAME-26JUL021410CINMIL-CIN"
_WRONG_EARLY_KEY = ("2026-07-02", "CIN", "MIL")


def test_an_EARLY_start_disagreement_is_flagged_too():
    """`late_start` is reported, never a predicate — and the data proves why.

    The UTC-day shift can only mis-file a game starting at/after 20:00 ET, so it
    is tempting to gate the population on that. Two of the twenty contaminated
    rows on gmk are this 14:10 ET contract: the shifted PREVIOUS night's game
    landed on THIS game's day and created a phantom doubleheader, and the harm
    reached an early game anyway. Gate the flag on `late_start` and those rows
    stay in measurement (panel round 4, GLM Issue 2).
    """
    sched = _FakeSchedule({_WRONG_EARLY_KEY: ("ok", _game(home_score=2, away_score=7))})
    out = script.classify([_row("p1", _WRONG_EARLY, False)], audit, sched)

    assert out["to_flag"] == ["p1"]
    (detail,) = out["detail"]
    assert detail["late_start"] is False, "the fixture no longer models an early start"
    assert detail["true_winner"] == "CIN"


def test_a_settled_row_with_a_NULL_outcome_is_unresolved_not_flagged():
    """NULL is not a recorded loss. `str(None).lower()` is `"none"`.

    The obvious coercion reads NULL as FALSE and flags the row whenever statsapi
    says the side won — quarantining an ABSENT measurement as a wrong one, which
    is the opposite of "this pass only flags what it can prove". `outcome` is
    nullable (`information_schema` on gmk: `outcome | boolean | is_nullable YES`)
    with 0 such settled rows today, so it is reachable and currently silent
    (panel round 4: Kimi F5, GLM Issue 4, DeepSeek Q4 — three legs).
    """
    sched = _FakeSchedule({_WRONG_KEY: ("ok", _game(home_score=2, away_score=8))})
    out = script.classify([_row("p1", _WRONG, None)], audit, sched)

    assert out["to_flag"] == [], "a row recording NO outcome was flagged as wrong"
    assert out["checked"] == 0, "a row with nothing to compare was counted as verified"
    assert out["unresolved"] == {"no_outcome": 1}


def test_the_winner_and_coercion_come_from_the_audit_not_a_local_copy():
    """The "one definition" claim, pinned rather than asserted.

    The script docstring says the two tools "cannot drift into disagreeing about
    which rows those are". That was FALSE until panel round 4 — the winner
    derivation and the outcome coercion were a second copy in the script. They
    are now the audit's own functions; this test fails if either is re-inlined.
    """
    assert hasattr(audit, "winner_of")
    assert hasattr(audit, "read_recorded_outcome")
    src = _SPEC_PATH.read_text()
    assert "audit.winner_of(" in src, "the winner derivation was re-inlined"
    assert "audit.read_recorded_outcome(" in src, "the outcome coercion was re-inlined"
    assert "str(outcome).lower()" not in src, (
        "the script carries its own copy of the audit's coercion again"
    )
    # And the audit's own contract, exercised rather than quoted.
    assert audit.read_recorded_outcome(None) is None
    assert audit.read_recorded_outcome("t") is True
    assert audit.read_recorded_outcome("f") is False


@pytest.mark.parametrize("recorded", ["t", "true", "1", "yes", "TRUE", True])
def test_a_truthy_outcome_in_any_driver_spelling_reads_as_TRUE(recorded):
    """The audit accepts every spelling a driver may return; so must this.

    Not cosmetic. Read `"t"` as falsey — the obvious `bool(outcome)` slip in the
    other direction is `str(outcome) == "True"` — and every correctly-settled row
    whose outcome is TRUE flips to WRONG. The pass would then flag most of the
    ledger, and the operator's only defence is a count that looks plausible.
    """
    sched = _FakeSchedule({_RIGHT_KEY: ("ok", _game(home_score=4, away_score=3))})
    out = script.classify([_row("p1", _RIGHT, recorded)], audit, sched)
    assert out["to_flag"] == [], f"{recorded!r} was not read as TRUE"


@pytest.mark.parametrize("recorded", ["f", "false", "0", "no", False])
def test_a_falsey_outcome_in_any_driver_spelling_reads_as_FALSE(recorded):
    sched = _FakeSchedule({_RIGHT_KEY: ("ok", _game(home_score=4, away_score=3))})
    out = script.classify([_row("p1", _RIGHT, recorded)], audit, sched)
    assert out["to_flag"] == ["p1"], f"{recorded!r} was not read as FALSE"


@pytest.mark.parametrize(
    "status", ["not_found", "ambiguous_doubleheader", "not_final", "tied", "no_score"]
)
def test_a_row_with_no_verdict_is_counted_and_never_flagged(status):
    """An unverifiable row is not evidence of correctness — and not of guilt either.

    Each of these means "we looked and could not decide". Flagging on a
    non-verdict would quarantine rows on the strength of a postponement or a
    doubleheader, which is a different defect with the same symptom.
    """
    sched = _FakeSchedule({_WRONG_KEY: (status, None)})
    out = script.classify([_row("p1", _WRONG, False)], audit, sched)

    assert out["to_flag"] == []
    assert out["checked"] == 0
    assert out["unresolved"] == {status: 1}
    # It is still SCANNED — the denominator must not shrink silently.
    assert out["per_model"]["mlb_v1 v1"]["scanned"] == 1
    assert out["per_model"]["mlb_v1 v1"]["checked"] == 0


def test_the_all_star_game_is_counted_apart_from_a_vocabulary_hole():
    """``non_team`` and ``unparsed`` are different facts and must not share a bucket.

    The All-Star Game uses league codes in the same ticker grammar, so it parses
    structurally and then fails every lookup. "We know what this is and it has no
    box score" is not "our team vocabulary has a hole" — the audit keeps them
    apart and this script inherits that, because the second one is a reason to
    go and look.
    """
    sched = _FakeSchedule({})
    out = script.classify([_row("p1", "KXMLBGAME-26JUL142000ALNL-AL", False)], audit, sched)

    assert out["to_flag"] == []
    assert out["unresolved"] == {"non_team": 1}
    assert "unparsed" not in out["unresolved"]


def test_an_unreadable_ticker_lands_in_unparsed_and_is_not_flagged():
    sched = _FakeSchedule({})
    out = script.classify([_row("p1", "KXMLBGAME-26JUL282145ZZZQQQ-ZZZ", False)], audit, sched)

    assert out["to_flag"] == []
    assert out["unresolved"] == {"unparsed": 1}


def test_a_failed_lookup_is_recorded_on_the_schedule_not_folded_into_not_found():
    """The outage signal has to survive ``classify`` for ``main`` to fail closed.

    ``lookup_failed`` counts like any other non-verdict here, but it ALSO marks
    ``sched.failed_days``, and that set is what ``main`` refuses on. Fold it into
    ``not_found`` and a total statsapi outage becomes "nothing was wrong".
    """
    sched = _FakeSchedule({_WRONG_KEY: ("lookup_failed", None)})
    out = script.classify([_row("p1", _WRONG, False)], audit, sched)

    assert out["to_flag"] == []
    assert out["unresolved"] == {"lookup_failed": 1}
    assert sched.failed_days == {"2026-07-28"}


def test_per_model_tallies_are_kept_apart():
    """Which model was scored on contaminated rows is the point of the exercise.

    ``mlb_20260712`` was REVOKED on 2026-08-08 by a pre-registered verdict
    computed over these rows, so a per-model split is not a presentation detail.
    """
    sched = _FakeSchedule(
        {
            _WRONG_KEY: ("ok", _game(home_score=2, away_score=8)),
            _RIGHT_KEY: ("ok", _game(home_score=4, away_score=3)),
        }
    )
    rows = [
        _row("p1", _WRONG, False, model="mlb_v1", version=1),
        _row("p2", _WRONG, False, model="mlb_20260712", version=0),
        _row("p3", _RIGHT, True, model="mlb_20260712", version=0),
    ]
    out = script.classify(rows, audit, sched)

    assert sorted(out["to_flag"]) == ["p1", "p2"]
    assert out["per_model"]["mlb_v1 v1"] == {"scanned": 1, "checked": 1, "WRONG": 1}
    assert out["per_model"]["mlb_20260712 v0"] == {"scanned": 2, "checked": 2, "WRONG": 1}


def test_the_reason_stamp_is_distinct_from_the_mlb_lookahead_passs():
    """Two passes over one domain must not share a reason-scoped restore key.

    ``quarantine_mlb_lookahead_rows.py`` already owns 709 MLB rows under its own
    stamp. ``--restore`` matches on ``quarantine_reason`` alone, so if these two
    strings were ever equal, restoring this pass would re-admit that one's rows
    as well — silently, and into the same scoreboard.

    The other pass's constant is LOADED, not transcribed. A local literal
    catches only this script's reason drifting into a collision; the hazard is
    symmetric, and the lookahead script is just as free to be edited (panel
    round 6, Kimi F6).
    """
    spec = importlib.util.spec_from_file_location(
        "_q_mlb_lookahead", _ROOT / "scripts" / "quarantine_mlb_lookahead_rows.py"
    )
    assert spec and spec.loader
    lookahead = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lookahead)

    # `getattr`, not attribute access: a RENAME would raise AttributeError before
    # the assert could report it, so the message would describe a path it never
    # takes (panel round 7, GLM and Kimi).
    other = getattr(lookahead, "_REASON", "")
    assert other, "the lookahead pass's reason constant moved or was renamed"
    assert script.REASON != other
    assert script.DOMAIN == "mlb"


def test_the_scan_excludes_already_quarantined_rows_before_the_network():
    """The guard belongs in the SELECT, not only in the UPDATE.

    A row another pass already excluded must not even be looked up: the lookup
    costs a statsapi request to decide something that changes nothing, and a
    verdict on it would let this script's reason overwrite a provenance it does
    not own.
    """
    assert "AND NOT COALESCE(quarantined, FALSE)" in script._SCAN  # noqa: SLF001
    assert "AND NOT COALESCE(quarantined, FALSE)" in script._FLAG  # noqa: SLF001
    # `settled_at IS NOT NULL`: an unsettled row has no outcome to be wrong.
    assert "settled_at IS NOT NULL" in script._SCAN  # noqa: SLF001
    # The legacy `KXMLB-{YY}-WIN-{TEAM}` form carries no date and no matchup.
    assert "KXMLBGAME-%%" in script._SCAN  # noqa: SLF001


def test_restore_is_scoped_to_this_passs_reason_and_nothing_else():
    """Restore must not be able to re-admit a row this script never flagged."""
    restore = script._RESTORE  # noqa: SLF001
    assert "WHERE quarantine_reason = %(reason)s" in restore
    assert "domain" not in restore, (
        "scoping restore by domain as well would strand rows flagged under an "
        "earlier domain spelling; the reason stamp is the exact record"
    )


def test_the_late_start_flag_is_2000_ET_and_INCLUSIVE():
    """`late_start` is REPORTED, and nothing pinned its boundary.

    The only assertions on it were at 21:45 (late) and 14:10 (early), so shifting
    `>= "2000"` to `>= "2100"` SURVIVED the complete 89-test suite (panel round 6,
    Kimi mutation 2). 20:00 ET is 00:00 UTC the next day — the exact shift
    `ingest_games.R` made — so a boundary free to drift makes the detail the
    operator reads understate the defect's signature.
    """
    sched = _FakeSchedule({_WRONG_KEY: ("ok", _game(home_score=2, away_score=8))})
    at_2000 = script.classify([_row("p1", "KXMLBGAME-26JUL282000MILSF-MIL", False)], audit, sched)
    at_1959 = script.classify([_row("p2", "KXMLBGAME-26JUL281959MILSF-MIL", False)], audit, sched)

    # Both are flagged either way — only the reported signature differs.
    assert at_2000["to_flag"] == ["p1"] and at_1959["to_flag"] == ["p2"]
    assert at_2000["detail"][0]["et_start"] == "2000"
    assert at_2000["detail"][0]["late_start"] is True, "20:00 ET must be INSIDE the boundary"
    assert at_1959["detail"][0]["late_start"] is False, "19:59 ET must be OUTSIDE it"
