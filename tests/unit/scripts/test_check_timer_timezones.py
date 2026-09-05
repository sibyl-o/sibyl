"""The gate that stops timer #33.

The comments were already right. `sibyl-mtm-settle` says "21:45 UTC"; it fires
21:45 ET. Being right in prose is precisely what failed here, so a sweep without
a check is one more comment.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
