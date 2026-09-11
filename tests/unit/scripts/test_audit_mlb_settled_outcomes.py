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
    sched = audit._Schedule(pause=0.0)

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
