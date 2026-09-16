"""The gate that stops timer #33.

The comments were already right. `sibyl-mtm-settle` says "21:45 UTC"; it fires
21:45 ET. Being right in prose is precisely what failed here, so a sweep without
a check is one more comment.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "check_timer_timezones",
    Path(__file__).resolve().parents[3] / "scripts" / "check_timer_timezones.py",
)
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["check_timer_timezones"] = mod
_SPEC.loader.exec_module(mod)


def _timer(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(body)
    return p


class TestItFindsTheShippedDefect:
    def test_a_unit_claiming_UTC_without_a_token_is_flagged(self, tmp_path):
        _timer(
            tmp_path,
            "a.timer",
            "# 21:45 UTC — after CME settle\n[Timer]\nOnCalendar=Mon..Fri *-*-* 21:45:00\n",
        )
        missing, contradicting = mod.scan(tmp_path)
        assert [e["unit"] for e in contradicting] == ["a.timer"]
        assert contradicting[0]["claims"] == "UTC"

    def test_a_unit_claiming_ET_without_a_token_is_flagged(self, tmp_path):
        _timer(
            tmp_path,
            "b.timer",
            "# 09:30 ET (cash open)\n[Timer]\nOnCalendar=Mon..Fri *-*-* 14:30:00\n",
        )
        _, contradicting = mod.scan(tmp_path)
        assert [e["unit"] for e in contradicting] == ["b.timer"]


class TestItAcceptsTheCorrectForms:
    def test_an_IANA_zone_passes(self, tmp_path):
        """The one unit that already does this right is the template."""
        _timer(tmp_path, "c.timer", "# weekly\n[Timer]\nOnCalendar=Tue 09:00 America/Chicago\n")
        missing, contradicting = mod.scan(tmp_path)
        assert not missing and not contradicting

    def test_an_explicit_UTC_token_passes(self, tmp_path):
        _timer(tmp_path, "d.timer", "# 06:30 UTC\n[Timer]\nOnCalendar=*-*-* 06:30:00 UTC\n")
        _, contradicting = mod.scan(tmp_path)
        assert not contradicting

    def test_a_Timezone_directive_passes(self, tmp_path):
        _timer(
            tmp_path, "e.timer", "# 21:45 UTC\n[Timer]\nOnCalendar=*-*-* 21:45:00\nTimezone=UTC\n"
        )
        _, contradicting = mod.scan(tmp_path)
        assert not contradicting


class TestItDoesNotFlagWhatItCannotMisplace:
    def test_a_unit_with_no_time_of_day_is_ignored(self, tmp_path):
        """`OnCalendar=daily` carries no wall-clock rule to put in the wrong zone."""
        _timer(tmp_path, "f.timer", "# UTC somewhere in here\n[Timer]\nOnCalendar=daily\n")
        missing, contradicting = mod.scan(tmp_path)
        assert not missing and not contradicting

    def test_a_unit_claiming_nothing_is_not_a_contradiction(self, tmp_path):
        """It lacks a zone, but nothing in it disagrees — that is the --strict
        set, not the shipped defect. Conflating them would make the gate fire on
        94 units and get bypassed."""
        _timer(tmp_path, "g.timer", "[Timer]\nOnCalendar=*-*-* 03:00:00\n")
        missing, contradicting = mod.scan(tmp_path)
        assert [e["unit"] for e in missing] == ["g.timer"]
        assert not contradicting


class TestTheExitContract:
    def test_findings_exit_2_not_1(self, tmp_path):
        """`monitoring/exit_contract.py`: 0 clean, 2 DETECTED, 1 broken. A
        detection is not a crash — the lesson from the watchdog that had never
        worked because a detection was reported as failure."""
        _timer(tmp_path, "h.timer", "# 21:45 UTC\n[Timer]\nOnCalendar=*-*-* 21:45:00\n")
        assert mod.main(["--root", str(tmp_path)]) == 2

    def test_a_clean_tree_exits_0(self, tmp_path):
        _timer(tmp_path, "i.timer", "[Timer]\nOnCalendar=*-*-* 06:30:00 UTC\n")
        assert mod.main(["--root", str(tmp_path)]) == 0

    def test_a_missing_root_is_BROKEN_not_clean(self, tmp_path):
        """An unscannable tree must never render as 'all timers are fine' — the
        recurring incident class here."""
        assert mod.main(["--root", str(tmp_path / "nope")]) == 1


class TestAZonedScheduleCanStillContradictItsProse:
    """The gate's own blind spot, found by panel review 2026-09-05.

    `scan` skipped any unit whose OnCalendar carried a zone token, BEFORE
    consulting its prose. So it could see

        OnCalendar=*-*-* 02:00:00          + "runs 02:00 UTC"      (caught)

    but not

        OnCalendar=*-*-* 02:00:00 America/New_York + "runs 02:00 UTC"  (missed)

    The second is the state this very branch created in 18 units when it pinned
    them at their host-local time while their comments still documented UTC. The
    gate reported all-clear over them — not because they agreed, but because a
    zone token ended the check. A gate that goes green on the files its own
    change touched is passing for the wrong reason, which is the defect class
    this script exists to catch.
    """

    def test_a_new_york_schedule_documented_as_utc_is_a_finding(self, tmp_path):
        (tmp_path / "x.timer").write_text(
            "[Unit]\nDescription=probe — documented to run 02:00 UTC\n"
            "[Timer]\nOnCalendar=*-*-* 02:00:00 America/New_York\n"
        )
        missing, contra = mod.scan(tmp_path)
        assert [e["unit"] for e in contra] == ["x.timer"], (
            "a zoned schedule whose prose names a DIFFERENT zone must be caught"
        )

    def test_a_consistent_pair_is_not_flagged(self, tmp_path):
        """The other direction. Without this, flagging everything would pass."""
        (tmp_path / "y.timer").write_text(
            "[Unit]\nDescription=equities open\n"
            "# 09:30 ET — NYSE cash open\n"
            "[Timer]\nOnCalendar=*-*-* 09:30:00 America/New_York\n"
        )
        missing, contra = mod.scan(tmp_path)
        assert contra == [], "ET prose and an America/New_York schedule AGREE"

    def test_utc_prose_with_a_utc_schedule_is_not_flagged(self, tmp_path):
        (tmp_path / "z.timer").write_text(
            "[Unit]\nDescription=venue-anchored\n# 08:00 UTC — Bybit funding\n"
            "[Timer]\nOnCalendar=*-*-* 08:00:00 UTC\n"
        )
        _, contra = mod.scan(tmp_path)
        assert contra == []


class TestTheDeferralIsAMechanismNotAComment:
    """An acknowledged, un-resolved contradiction needs an EXPIRY, not prose.

    18 units document a UTC instant but are pinned host-local because moving
    them would run 4-5h earlier into upstream feeds nobody has tested. That is a
    defensible hold and an indefensible silence: a comment saying "open
    question" is exactly the prose-instead-of-mechanism failure being fixed.

    `TZ-DEFERRED(YYYY-MM-DD)` suppresses the finding UNTIL that date and then
    stops. The hold stays visible, and it cannot be forgotten, because the gate
    reopens it on its own.
    """

    @staticmethod
    def _unit(tmp_path, marker):
        (tmp_path / "d.timer").write_text(
            f"[Unit]\nDescription=ingest — documented 02:00 UTC\n# {marker}\n"
            "[Timer]\nOnCalendar=*-*-* 02:00:00 America/New_York\n"
        )
        return tmp_path

    def test_an_unexpired_deferral_suppresses_the_finding(self, tmp_path):
        root = self._unit(tmp_path, "TZ-DEFERRED(2099-01-01): upstream timing unmeasured")
        _, contra = mod.scan(root)
        assert contra == []

    def test_an_EXPIRED_deferral_reopens_it(self, tmp_path):
        root = self._unit(tmp_path, "TZ-DEFERRED(2020-01-01): upstream timing unmeasured")
        _, contra = mod.scan(root)
        assert [e["unit"] for e in contra] == ["d.timer"], (
            "a deferral past its date must become a finding again — that is the "
            "entire difference between a waiver and a comment"
        )

    def test_a_malformed_deferral_does_NOT_suppress(self, tmp_path):
        """Fail-closed: an unparseable date is not a licence."""
        root = self._unit(tmp_path, "TZ-DEFERRED(soon): upstream timing unmeasured")
        _, contra = mod.scan(root)
        assert [e["unit"] for e in contra] == ["d.timer"]


class TestProsePunctuationIsNotATimezone:
    """A slash is not a zone.

    The first version of the bare-schedule rule accepted any `word/word` as an
    IANA name, so "input-parquet NaN/anomaly/row scan", "STOP/GO alert",
    "source-side I/O" and "before any equities ingest/training" all read as
    timezone claims. Six units false-flagged on its first real run — including
    both borg backups, whose comments say "03:30 local" and mean it.

    That matters more than the noise: a gate that fires on prose punctuation is
    a gate that gets bypassed, and then it protects nothing.
    """

    @pytest.mark.parametrize(
        "prose",
        [
            "# Hourly input-parquet NaN/anomaly/row scan",
            "# Daily crypto RV soak score + STOP/GO alert",
            "# 1 hour after the TrueNAS backup so they never compete for source-side I/O",
            "# Nightly at 02:00 local — well before any equities ingest/training",
        ],
    )
    def test_a_slash_pair_in_prose_is_not_a_zone_claim(self, tmp_path, prose):
        (tmp_path / "p.timer").write_text(
            f"[Unit]\nDescription=probe\n{prose}\n[Timer]\nOnCalendar=*-*-* 02:00:00\n"
        )
        _, contra = mod.scan(tmp_path)
        assert contra == [], f"{prose!r} names no timezone"

    def test_a_real_iana_zone_in_prose_still_counts(self, tmp_path):
        """The other direction — tightening must not blind it to real zones."""
        (tmp_path / "q.timer").write_text(
            "[Unit]\nDescription=probe\n# fires 02:00 America/Chicago\n"
            "[Timer]\nOnCalendar=*-*-* 02:00:00\n"
        )
        _, contra = mod.scan(tmp_path)
        assert [e["unit"] for e in contra] == ["q.timer"]

    def test_local_is_not_a_zone_claim(self, tmp_path):
        """ "02:00 local" is a correct description of what a bare schedule does."""
        (tmp_path / "r.timer").write_text(
            "[Unit]\nDescription=Sibyl nightly sweep (02:00 local time)\n"
            "[Timer]\nOnCalendar=*-*-* 02:00:00\n"
        )
        _, contra = mod.scan(tmp_path)
        assert contra == []
