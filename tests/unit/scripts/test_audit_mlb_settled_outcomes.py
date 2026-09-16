"""The MLB settled-outcome audit must never report a clean run it did not measure.

This audit exists to answer one question — how many settled ledger outcomes are
actually wrong — and every defect it can have is the same defect: it finishes,
prints a number, and exits 0 having verified less than it appears to have. Panel
review 2026-09-11 found four instances, all of which are pinned here:

* a statsapi outage made every row ``not_found``, so ``checked`` was 0,
  ``total_wrong`` was 0, and the summary read "wrong: 0 of N settled" on a clean
  exit — an outage wearing a measurement's clothes;
* the All-Star Game incremented ``unparsed``, the bucket whose whole job is to
  expose a team-vocabulary hole, while two comments claimed it was "reported
  separately";
* a tie was scored as an away win, minting a false ``DISAGREE``;
* a live or suspended game's partial score was treated as final.

The script itself is read-only: no test here touches a database or the network.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "audit_mlb_settled_outcomes.py"
_spec = importlib.util.spec_from_file_location("audit_mlb_settled_outcomes", _SCRIPT)
assert _spec and _spec.loader
audit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = audit
_spec.loader.exec_module(audit)

# Bound once, before any monkeypatching, so the fake can always build a real one.
_REAL_SCHEDULE = audit._Schedule


def _game(
    away_id: int,
    home_id: int,
    day: str,
    *,
    away_score: int | None = 1,
    home_score: int | None = 2,
    state: str = "Final",
) -> dict[str, Any]:
    return {
        "officialDate": day,
        "status": {"abstractGameState": state},
        "teams": {
            "away": {"team": {"id": away_id}, "score": away_score},
            "home": {"team": {"id": home_id}, "score": home_score},
        },
    }


def _FakeSchedule(days: dict[str, list[dict[str, Any]]], fail: set[str] | None = None) -> Any:
    """A REAL `_Schedule` with only its day lookup stubbed.

    Deliberately not a subclass overriding `find`: `find` is the logic under test
    (status, tie and lookup-failure handling), so it must be the genuine article.
    Only the network call is replaced.
    """
    failing = fail or set()
    # `_REAL_SCHEDULE`, not `audit._Schedule`: the `drive` fixture monkeypatches the
    # module attribute to this very factory, so reading it back here would recurse.
    sched = _REAL_SCHEDULE(pause=0.0)

    def games_on(day: str) -> list[dict[str, Any]]:
        if day in failing:
            sched.failed_days.add(day)
            return []
        sched.ok_days.add(day)
        return days.get(day, [])

    sched.games_on = games_on  # type: ignore[method-assign]
    return sched


class TestTheAllStarGameGetsItsOwnBucket:
    """ "Known, named, and box-score-less" and "our vocabulary has a hole" are
    different facts. Sharing a bucket is what let a missing `AZ` alias hide."""

    @pytest.mark.parametrize("blob", ["ALNL", "NLAL"])
    def test_all_star_is_recognised_as_non_team(self, blob):
        assert audit.is_non_team_ticker(f"KXMLBGAME-26JUL142000{blob}-AL") is True

    def test_a_real_matchup_is_not_non_team(self):
        assert audit.is_non_team_ticker("KXMLBGAME-26AUG052140DETSEA-DET") is False

    def test_an_unknown_team_code_is_not_laundered_as_non_team(self):
        """A vocabulary gap must stay visible as `unparsed`, not be absorbed."""
        assert audit.is_non_team_ticker("KXMLBGAME-26AUG052140XXXYYY-XXX") is False
        assert audit.parse_ticker("KXMLBGAME-26AUG052140XXXYYY-XXX") is None


class TestTickerParsing:
    def test_the_ticker_date_is_the_ET_day_and_both_teams_resolve(self):
        p = audit.parse_ticker("KXMLBGAME-26AUG052140DETSEA-DET")
        assert p == {
            "date": "2026-08-05",
            "et_hhmm": "2140",
            "away": "DET",
            "home": "SEA",
            "side": "DET",
        }

    def test_kalshi_aliases_are_canonicalised(self):
        """`AZ` was missing on the first run and every Arizona game left the
        denominator without ever being counted wrong."""
        p = audit.parse_ticker("KXMLBGAME-26JUN011840AZSD-AZ")
        assert p is not None
        assert (p["away"], p["home"], p["side"]) == ("ARI", "SDP", "ARI")

    def test_a_split_is_rejected_unless_both_halves_are_teams(self):
        assert audit._split_blob("DETZZZ", "DET") is None


class TestOnlyACompletedGameCanDecideASettlement:
    def test_a_final_game_resolves(self):
        s = _FakeSchedule({"2026-08-05": [_game(116, 136, "2026-08-05")]})
        status, g = s.find("2026-08-05", "DET", "SEA")
        assert status == "ok" and g is not None

    def test_a_live_game_is_not_scored_from_its_partial_score(self):
        s = _FakeSchedule({"2026-08-05": [_game(116, 136, "2026-08-05", state="Live")]})
        assert s.find("2026-08-05", "DET", "SEA") == ("not_final", None)

    def test_a_tie_decides_nothing_and_is_never_an_away_win(self):
        """`home if home > away else away` silently scored a tie as an away win
        and reported a DISAGREE for it."""
        s = _FakeSchedule(
            {"2026-08-05": [_game(116, 136, "2026-08-05", away_score=3, home_score=3)]}
        )
        assert s.find("2026-08-05", "DET", "SEA") == ("tied", None)

    def test_a_doubleheader_is_reported_not_guessed(self):
        s = _FakeSchedule(
            {
                "2026-08-05": [
                    _game(116, 136, "2026-08-05"),
                    _game(116, 136, "2026-08-05"),
                ]
            }
        )
        assert s.find("2026-08-05", "DET", "SEA") == ("ambiguous_doubleheader", None)


class TestAFailedLookupIsNotAnAbsence:
    """The sharp case: `games_on` caches `[]` on a network error, so without a
    distinct status every row becomes `not_found`, `checked` stays 0, and the
    script reports "wrong: 0" and exits clean having verified nothing."""

    def test_a_failed_day_is_distinguished_from_a_genuinely_empty_day(self):
        s = _FakeSchedule({}, fail={"2026-08-05"})
        assert s.find("2026-08-05", "DET", "SEA") == ("lookup_failed", None)

    def test_a_genuinely_empty_day_is_still_not_found(self):
        s = _FakeSchedule({"2026-08-05": []})
        assert s.find("2026-08-05", "DET", "SEA") == ("not_found", None)


class TestTheExitContractIsDocumented:
    """Panel review split on whether 2-on-findings is right; it is kept, so it
    must at least be stated where a caller will look."""

    def test_the_docstring_states_every_exit_code(self):
        doc = audit.__doc__ or ""
        assert "Exit codes" in doc
        for code in ("0", "1", "2"):
            assert f"\n    {code}  " in doc, f"exit code {code} is not documented"

    def test_strict_is_a_real_flag_not_just_a_comment(self):
        """The comment describing `--strict` shipped review before the flag did."""
        src = _SCRIPT.read_text()
        assert '"--strict"' in src, "--strict is described in a comment but not defined"


class _FakeDB:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetch_all(self, *_a: Any, **_k: Any) -> list[tuple[Any, ...]]:
        return self._rows


# away=DET(116) @ home=SEA(136), home wins 2-1 -> the DET side settles False.
_DET_AT_SEA = "KXMLBGAME-26AUG052140DETSEA-DET"
_UNREADABLE = "KXMLBGAME-26AUG052140XXXYYY-XXX"


@pytest.fixture
def drive(monkeypatch):
    """Run the real `main()` end to end with the DB and the network stubbed.

    The exit codes are the whole contract of this script, and asserting that the
    docstring *describes* them is not the same as asserting `main` *returns*
    them — a BROKEN branch placed after an unconditional return would satisfy
    the prose test and nothing else.
    """

    def _run(rows, days, *, fail=None, argv=None):
        import sibyl.db as sdb

        monkeypatch.setattr(
            sdb.SibylDatabase, "from_env", classmethod(lambda cls: _FakeDB(rows)), raising=False
        )
        monkeypatch.setattr(audit, "_Schedule", lambda *a, **k: _FakeSchedule(days, fail))
        return audit.main(argv or [])

    return _run


class TestMainReturnsTheCodesItDocuments:
    def test_all_outcomes_agree_exits_0(self, drive):
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, "f")],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
        )
        assert rc == 0

    def test_a_disagreement_exits_2(self, drive):
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, "t")],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
        )
        assert rc == 2

    def test_a_total_outage_exits_BROKEN_not_clean(self, drive):
        """The fail-open this fold exists to close.

        Before, a total outage made every row `not_found`, left `checked` at 0
        and `total_wrong` at 0, printed "wrong: 0 of N settled" and returned 0 —
        an outage that reads as a clean bill of health. It must be BROKEN.
        """
        rc = drive([("mlb_v1", "1", _DET_AT_SEA, "f")], {}, fail={"2026-08-05"})
        assert rc == 1

    def test_a_PARTIAL_outage_exits_BROKEN_even_though_some_rows_verified(self, drive):
        """The discriminating case, and the reason the test above is not enough.

        With every lookup failing, `total_checked` is 0 and the empty-denominator
        branch returns 1 anyway — so a run that deletes the lookup-failure branch
        entirely still passes that test. Verified: removing the branch left the
        whole file green until this case existed.

        Here one day resolves and agrees while the other fails. Without the
        lookup-failure branch the script would see checked=1, wrong=0 and return
        0 — a clean audit over a ledger half of which was never examined.
        """
        rc = drive(
            [
                ("mlb_v1", "1", _DET_AT_SEA, "f"),
                ("mlb_v1", "1", "KXMLBGAME-26AUG062140DETSEA-DET", "f"),
            ],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
            fail={"2026-08-06"},
        )
        assert rc == 1

    def test_an_empty_ledger_exits_BROKEN(self, drive):
        assert drive([], {}) == 1

    def test_an_unreadable_ticker_is_tolerated_by_default(self, drive):
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, "f"), ("mlb_v1", "1", _UNREADABLE, "f")],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
        )
        assert rc == 0

    def test_an_unreadable_ticker_exits_BROKEN_under_strict(self, drive):
        """A team code we do not know drops that franchise out of the
        denominator without ever being counted wrong — the `AZ` failure."""
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, "f"), ("mlb_v1", "1", _UNREADABLE, "f")],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
            argv=["--strict"],
        )
        assert rc == 1

    def test_the_all_star_game_does_not_trip_strict(self, drive):
        """`non_team` is a classified bucket, not a vocabulary hole; if the two
        shared a counter the All-Star Game alone would fail every strict run."""
        rc = drive(
            [
                ("mlb_v1", "1", _DET_AT_SEA, "f"),
                ("mlb_v1", "1", "KXMLBGAME-26JUL142000ALNL-AL", "f"),
            ],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
            argv=["--strict"],
        )
        assert rc == 0


class TestASettledRowThatRecordsNoOutcomeIsNotAVerdict:
    """`outcome` is nullable, and NULL is not a recorded loss.

    `str(None).lower()` is `"none"`, which is not in the truthy set, so the
    obvious coercion silently turns "this row records no outcome" into "this row
    records a loss". For an ORACLE that is wrong in both directions: a DISAGREE
    minted against a contract whose result was never written when the side won,
    and a phantom AGREE — a row counted as VERIFIED — when it lost. The second is
    the worse one, because it inflates the denominator the disagreement rate is
    quoted against.

    `read_recorded_outcome` returns None for NULL and `main()` buckets it as
    `no_outcome`. Panel round 5 (Grok, GLM, Kimi — three legs independently)
    found that branch had ZERO coverage: deleting its `continue`, or moving
    `checked += 1` above it, left all 85 tests green. Both are pinned here.

    `quarantine_mlb_wrong_day_settlements.py` shares these functions and its own
    suite pins the same property on its side; this is the oracle half.
    """

    def test_read_recorded_outcome_separates_NULL_from_false(self):
        assert audit.read_recorded_outcome(None) is None
        assert audit.read_recorded_outcome(False) is False
        assert audit.read_recorded_outcome("f") is False
        assert audit.read_recorded_outcome("t") is True

    def test_a_NULL_outcome_row_exits_BROKEN_on_an_empty_denominator(self, drive):
        """The side WON. Reading NULL as False would mint a DISAGREE (exit 2)."""
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, None)],
            {"2026-08-05": [_game(116, 136, "2026-08-05", away_score=5, home_score=1)]},
        )
        assert rc == 1, (
            "a NULL-outcome row was scored. Exit 2 means it was read as a recorded "
            "loss and called a disagreement; exit 0 would mean it was counted as "
            "verified. It is neither — nothing was checked, so the audit is BROKEN "
            "on an empty denominator, which is the honest answer."
        )

    def test_a_NULL_outcome_row_is_not_counted_as_an_AGREEMENT(self, drive, capsys):
        """The side LOST. Reading NULL as False would make this a phantom AGREE.

        This is the direction the earlier comment missed, and the one a
        `checked += 1` above the branch would reintroduce: the row would be
        counted as verified while contributing no verdict.
        """
        rc = drive(
            [("mlb_v1", "1", _DET_AT_SEA, None)],
            {"2026-08-05": [_game(116, 136, "2026-08-05", away_score=1, home_score=5)]},
        )
        out = capsys.readouterr().out
        assert rc == 1, "a NULL-outcome row was counted as a clean, verified agreement"
        # `checked` must stay 0 — the row produced no verdict in either direction.
        header_row = [ln for ln in out.splitlines() if ln.startswith("mlb_v1 v1")]
        assert len(header_row) == 1
        assert header_row[0].split()[2] == "1", f"settled column moved: {header_row[0]!r}"
        assert header_row[0].split()[3] == "0", (
            f"a NULL-outcome row was counted in `checked`: {header_row[0]!r}"
        )

    def test_the_no_outcome_bucket_is_printed_not_silently_incremented(self, drive, capsys):
        """A bucket that increments with no output is a count nobody can read."""
        drive(
            [("mlb_v1", "1", _DET_AT_SEA, None)],
            {"2026-08-05": [_game(116, 136, "2026-08-05")]},
        )
        out = capsys.readouterr().out
        # The WHOLE LINE, not a substring of the output. Three versions of this
        # assertion in three rounds: `X in out or "no_outcome" in out` (the
        # second disjunct subsumed the first, so the column check was dead — and
        # the literal it guarded was already wrong, one space short of the
        # `{reason:<24}` the breakdown prints); then `f"..." in out`, which a
        # count of 10 or 11 also satisfies (panel round 7, OpenAI and GLM). A
        # line-exact match is the only form that pins the bucket name, the
        # column width AND the count.
        assert f"  {'no_outcome':<24} 1" in out.splitlines(), (
            "the NULL-outcome row was bucketed but the breakdown line the "
            f"operator reads is not there — drop `no_outcome` from that tuple, "
            f"reformat the row, or miscount it, and this reddens: {out!r}"
        )


class TestTheReportedNumbersAreNotFreeToDrift:
    """The columns an operator reads are as load-bearing as the flag decision.

    Panel round 6 named three mutations that SURVIVED the complete 89-test suite
    because nothing asserted a printed number, and all three understate harm in
    the direction that matters: the defect's own signature stops being counted
    (`late` / `WRONG@late`), the unmeasured tail reads as zero (the ceiling
    collapsed onto its floor), and an unreadable ticker becomes a silent guess
    (`_split_blob`'s uniqueness rule). Each is RED here.
    """

    #: FIVE rows, and the shape matters more than the count. All four
    #: late x wrong cells are occupied and one row is unresolvable, so every
    #: printed counter takes a DIFFERENT value from its neighbours:
    #:
    #:   20:00 wrong   late,  WRONG   <- the boundary itself, INCLUSIVE
    #:   20:01 agree   late,  agree   <- decouples `late` from `WRONG@late`
    #:   19:58 wrong   early, WRONG   <- decouples `WRONG` from `WRONG@late`
    #:   19:59 agree   early, agree   <- one minute under the boundary
    #:   14:10 -       unresolvable   <- makes `unresolved` and the ceiling > 0
    #:
    #: The first draft of this test used only the first and fourth rows, so
    #: `WRONG`, `WRONG@late` and `late` were all 1 and THREE mutations survived
    #: it — transposing the `WRONG@late` and `late` columns in the printed row,
    #: hard-coding `unresolved = 0`, and computing `late` from the disagreement
    #: instead of the start time (panel round 7: GLM, Kimi and Grok, each
    #: independently, and the transposition was RUN and did survive). A fixture
    #: whose counters are equal cannot tell them apart.
    _AT_2000_WRONG = "KXMLBGAME-26AUG052000DETSEA-DET"
    _AT_2001_AGREE = "KXMLBGAME-26AUG052001DETSEA-DET"
    _AT_1958_WRONG = "KXMLBGAME-26AUG051958DETSEA-DET"
    _AT_1959_AGREE = "KXMLBGAME-26AUG051959DETSEA-DET"
    _UNRESOLVABLE = "KXMLBGAME-26AUG061410DETSEA-DET"

    #: DET @ SEA, home wins 2-1, so the `-DET` side settles FALSE: "f" agrees
    #: and "t" is a disagreement.
    _ROWS = [
        ("mlb_v1", "1", _AT_2000_WRONG, "t"),
        ("mlb_v1", "1", _AT_2001_AGREE, "f"),
        ("mlb_v1", "1", _AT_1958_WRONG, "t"),
        ("mlb_v1", "1", _AT_1959_AGREE, "f"),
        ("mlb_v1", "1", _UNRESOLVABLE, "f"),
    ]
    _DAYS = {"2026-08-05": [_game(116, 136, "2026-08-05")]}

    def test_the_late_boundary_is_2000_ET_and_INCLUSIVE(self, drive, capsys):
        """Shift it to 21:00 and every 20:00-20:59 game stops counting as late.

        Verified before this test existed: `late = p["et_hhmm"] >= "2100"` left
        all 89 tests green (panel round 6, Kimi mutation 1).
        """
        rc = drive(list(self._ROWS), dict(self._DAYS))
        out = capsys.readouterr().out
        (row,) = [ln for ln in out.splitlines() if ln.startswith("mlb_v1 v1")]
        assert rc == 2
        # settled, checked, agree, WRONG, WRONG@late, late, unresolved — seven
        # values, five distinct, no two counters that a transposition could swap
        # without moving the vector.
        assert row.split()[2:] == ["5", "4", "2", "2", "1", "2", "1"], (
            f"the late boundary or the counters moved: {row!r}"
        )

    def test_the_reported_rate_is_a_RANGE_and_both_ends_are_computed(self, drive, capsys):
        """Floor 40%, ceiling 60% — and neither end is 0, so neither can be faked.

        Three mutations survived the first draft of this test, which asserted
        `floor 0.0%, ceiling 50.0%` on a fixture with ZERO wrong rows: `lo = 0.0`
        (a floor that counts nothing reads correct when nothing is wrong),
        dropping `total_wrong` from the ceiling, and rewriting the trailing
        sentence. All three were RUN and all three survived (panel round 7:
        OpenAI, DeepSeek, Kimi, Grok and Gemini between them). A range pinned at
        one degenerate point is not a pinned range.

        Here 2 of 5 rows are wrong and 1 of 5 is unverifiable, so floor and
        ceiling are different non-zero numbers and the sentence that tells the
        operator what the ceiling MEANS is part of the assertion.
        """
        rc = drive(list(self._ROWS), dict(self._DAYS))
        out = capsys.readouterr().out
        assert rc == 2
        assert (
            "wrong: 2 of 5 settled  (floor 40.0%, ceiling 60.0% "
            "if every unverifiable row is also wrong)" in out
        ), f"the reported range moved: {out!r}"

    def test_an_AMBIGUOUS_split_is_refused_rather_than_guessed(self, monkeypatch):
        """Two valid readings of one blob must yield None, not the first hit.

        Today's vocabulary admits no ambiguity: every concatenation of two of the
        30 team codes and 8 aliases was enumerated and none has two valid splits
        (measured 2026-09-16). That is exactly why the rule was unpinned — and
        why `return hits[0] if hits else None` survived all 89 tests (panel round
        6, DeepSeek). The alias table is itself evidence the vocabulary changes
        (Oakland became ATH), so the rule guards the NEXT vocabulary, and a test
        for it has to state one.

        `ABMAB` under `{AB, ABM, MAB}` splits two ways with the same side: cut 2
        gives `AB|MAB`, cut 3 gives `ABM|AB`, and `AB` is a half of both.
        """
        monkeypatch.setattr(audit, "_KNOWN", {"AB", "ABM", "MAB"})
        assert audit._split_blob("ABMAB", "AB") is None, "an ambiguous blob was guessed"
        # Not vacuous: the same vocabulary resolves a UNIQUE split normally.
        assert audit._split_blob("ABMAB", "ABM") == ("ABM", "AB")
