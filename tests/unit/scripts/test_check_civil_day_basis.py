"""The civil-day gate's own null test.

This repo's convention: a new gate must simulate its own null. The precedent is
sharp — a temporal provider that always returned QUIET scored 100% on a backtest
over an all-off-season window, and the first timer lint went green over the very
state its own PR created. A gate that cannot be shown to FIRE is a gate that
reports clean for free.

So every shape the checker claims to catch appears below as a fixture that must
produce a finding, and every shape it must NOT catch appears as one that must
not. The baseline pins today's tree, which means the pinned shapes alone can
never demonstrate the rules work — several of them (the date-only ``strftime``,
``tz_localize(None)``, the wrong-order SQL cast) are exactly the ones an earlier
version of the checker could not see.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_civil_day_basis.py"
_spec = importlib.util.spec_from_file_location("check_civil_day_basis", _SCRIPT)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
# Registered BEFORE exec: `dataclasses` resolves a field's type through
# `sys.modules[cls.__module__]`, so a module holding a @dataclass and loaded only
# by spec raises AttributeError on None during class creation.
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)


def _tree(tmp_path: Path, source: str, *, baseline: str | None = None) -> Path:
    root = tmp_path
    (root / "src" / "sibyl").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "src" / "sibyl" / "m.py").write_text(source)
    if baseline is not None:
        (root / "scripts" / "civil_baseline.txt").write_text(baseline)
    return root


def _rules(root: Path) -> list[str]:
    findings, broken = gate.scan(root)
    assert broken == [], broken
    return [f.rule for f in findings]


class TestTheGateFires:
    """The null corpus. Each of these MUST produce a finding."""

    @pytest.mark.parametrize(
        ("source", "rule"),
        [
            ("import datetime as d\nx = d.date.today()\n", "date.today"),
            ("import datetime as d\nx = d.datetime.utcnow()\n", "datetime.utcnow"),
            ("x = some_instant.date()\n", ".date()"),
            # the gkx shape: an ALREADY-HELD value coarsened, not an inline now()
            ("as_of = get_as_of()\ny = as_of.date()\n", ".date()"),
            # the kill switch's daily-loss day: no .date(), no SQL, tz arg present
            (
                'import datetime as d\nx = d.datetime.now(d.UTC).strftime("%Y-%m-%d")\n',
                "date-only strftime",
            ),
            ("x = ts.isoformat()[:10]\n", "isoformat()[:10]"),
            ("x = df.ts.dt.tz_localize(None)\n", "tz_localize(None)"),
            ("x = df.ts.dt.date\n", ".dt.date"),
            ('q = "SELECT created_at::date FROM t"\n', "sql ::date"),
            ('q = "SELECT * FROM t WHERE d = CURRENT_DATE"\n', "sql CURRENT_DATE"),
            ("q = \"SELECT date_trunc('day', settled_at) FROM t\"\n", "sql date_trunc('day')"),
        ],
    )
    def test_each_shape_produces_its_finding(self, tmp_path, source, rule):
        assert rule in _rules(_tree(tmp_path, source)), (
            f"the gate did not fire on {source!r}; it would report this tree clean"
        )

    def test_the_kill_switch_shape_is_caught_because_ruff_cannot(self, tmp_path):
        """``datetime.now(UTC).strftime("%Y-%m-%d")`` passes ruff's DTZ rules (a tz
        argument is present), has no ``.date()`` and no SQL. It is how the daily
        loss window comes to reset at 20:00 ET, mid-slate."""
        src = 'import datetime as d\n_day = d.datetime.now(d.UTC).strftime("%Y-%m-%d")\n'
        assert "date-only strftime" in _rules(_tree(tmp_path, src))


class TestTheGateDoesNotCryWolf:
    @pytest.mark.parametrize(
        "source",
        [
            # the CORRECT SQL form: zone conversion inside the parens the cast applies to
            "q = \"SELECT (created_at AT TIME ZONE 'America/New_York')::date FROM t\"\n",
            # an instant format, not a day
            'import datetime as d\nx = d.datetime.now(d.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")\n',
            # a real tz conversion, not a strip
            'x = df.ts.dt.tz_convert("America/New_York")\n',
            # a plain attribute named date on something that is not a .dt accessor
            "x = row.date\n",
        ],
    )
    def test_correct_code_produces_no_finding(self, tmp_path, source):
        assert _rules(_tree(tmp_path, source)) == [], source


class TestTheSqlCheckIsPerCoercionNotPerStatement:
    """The first timer lint went green because one zone token anywhere in the text
    blessed the whole thing. That failure mode is reproduced here as a test."""

    def test_a_zone_elsewhere_in_the_statement_does_not_bless_a_bare_cast(self, tmp_path):
        src = (
            'q = """SELECT created_at::date,\n'
            "       kickoff AT TIME ZONE 'America/New_York'\n"
            'FROM t"""\n'
        )
        assert "sql ::date" in _rules(_tree(tmp_path, src)), (
            "a statement-wide token test would pass this; created_at::date is "
            "still resolved in the session timezone"
        )

    def test_the_wrong_order_still_fires(self, tmp_path):
        """``x::date AT TIME ZONE 'z'`` applies the zone AFTER the instant was
        discarded, so it is not the correct form even though both tokens appear."""
        src = "q = \"SELECT created_at::date AT TIME ZONE 'America/New_York' FROM t\"\n"
        assert "sql ::date" in _rules(_tree(tmp_path, src))


class TestTheRatchet:
    BASE_HEADER = "# baseline\n"

    def test_a_new_site_fails_the_gate(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n", baseline=self.BASE_HEADER)
        assert gate.main(["--root", str(root)]) == 2

    def test_TWO_new_sites_still_report_rather_than_raise(self, tmp_path):
        """One new site never compares two `Finding`s, so `sorted(...)` over a
        one-element list cannot see that the type has no ordering. Merging
        `origin/main` into this branch brought three new sites at once and the
        gate died with `TypeError: '<' not supported between instances of
        'Finding' and 'Finding'` — a fail-closed crash, but one that prints a
        traceback instead of the file:line an operator has to fix, and exits 1
        where the contract says a detection is 2. Every test above stops at one.
        """
        root = _tree(tmp_path, "x = a.date()\n", baseline=self.BASE_HEADER)
        (root / "src" / "sibyl" / "n.py").write_text("y = b.date()\n")
        assert gate.main(["--root", str(root)]) == 2

    def test_a_recorded_site_passes(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n")
        findings, _ = gate.scan(root)
        (root / "scripts" / "civil_baseline.txt").write_text(
            self.BASE_HEADER + "\n".join(f.fingerprint for f in findings) + "\n"
        )
        assert gate.main(["--root", str(root)]) == 0

    def test_a_retired_site_is_reported_but_does_not_fail(self, tmp_path):
        """With hundreds of recorded sites, failing on every refactor would train
        people to avoid the files. The ratchet still holds because a site that is
        CHANGED rather than removed reappears under a new fingerprint and fails as
        new — proven by the next test."""
        root = _tree(tmp_path, "x = 1\n", baseline=self.BASE_HEADER + "deadbeefdeadbeef\n")
        assert gate.main(["--root", str(root)]) == 0

    def test_rewording_a_site_does_not_launder_it_out_of_the_baseline(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n")
        findings, _ = gate.scan(root)
        (root / "scripts" / "civil_baseline.txt").write_text(
            self.BASE_HEADER + "\n".join(f.fingerprint for f in findings) + "\n"
        )
        assert gate.main(["--root", str(root)]) == 0
        # same defect, different text — must NOT inherit the old entry
        (root / "src" / "sibyl" / "m.py").write_text("y = b.date()\n")
        assert gate.main(["--root", str(root)]) == 2

    def test_identity_is_content_not_line(self, tmp_path):
        """Adding a docstring above a recorded site must not disturb it, or every
        unrelated PR touching a waived file goes red."""
        root = _tree(tmp_path, "x = a.date()\n")
        before, _ = gate.scan(root)
        (root / "src" / "sibyl" / "m.py").write_text('"""New docstring."""\n\n\nx = a.date()\n')
        after, _ = gate.scan(root)
        assert before[0].fingerprint == after[0].fingerprint
        assert before[0].line != after[0].line

    def test_a_past_deadline_with_sites_remaining_fails(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n")
        findings, _ = gate.scan(root)
        base = "# until:.date()=2020-01-01\n" + "\n".join(f.fingerprint for f in findings) + "\n"
        (root / "scripts" / "civil_baseline.txt").write_text(base)
        assert gate.main(["--root", str(root), "--today", "2026-09-07"]) == 2

    def test_a_future_deadline_does_not_fail(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n")
        findings, _ = gate.scan(root)
        base = "# until:.date()=2099-01-01\n" + "\n".join(f.fingerprint for f in findings) + "\n"
        (root / "scripts" / "civil_baseline.txt").write_text(base)
        assert gate.main(["--root", str(root), "--today", "2026-09-07"]) == 0


class TestABrokenGateIsNotACleanOne:
    def test_a_missing_scan_root_is_BROKEN(self, tmp_path):
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "civil_baseline.txt").write_text("#\n")
        assert gate.main(["--root", str(tmp_path)]) == 1

    def test_a_missing_baseline_is_BROKEN_not_clean(self, tmp_path):
        root = _tree(tmp_path, "x = 1\n")
        assert gate.main(["--root", str(root)]) == 1


class TestTheEmittedBaselineRoundTrips:
    def test_emitting_then_checking_is_clean(self, tmp_path, capsys):
        root = _tree(tmp_path, "import datetime as d\nx = d.date.today()\ny = a.date()\n")
        assert gate.main(["--root", str(root), "--emit-baseline"]) == 0
        (root / "scripts" / "civil_baseline.txt").write_text(capsys.readouterr().out)
        assert gate.main(["--root", str(root)]) == 0

    def test_the_emitted_header_records_per_rule_counts(self, tmp_path, capsys):
        root = _tree(tmp_path, "x = a.date()\ny = b.date()\n")
        gate.main(["--root", str(root), "--emit-baseline"])
        assert "# count:.date()=2" in capsys.readouterr().out


class TestFingerprintShape:
    def test_the_rule_is_part_of_the_identity(self):
        a = gate.Finding("p", 1, "rule-a", "d", "same text")
        b = gate.Finding("p", 1, "rule-b", "d", "same text")
        assert a.fingerprint != b.fingerprint

    def test_the_line_number_is_not(self):
        a = gate.Finding("one.py", 1, "r", "d", "x = a.date()")
        b = gate.Finding("one.py", 99, "r", "d", "x = a.date()")
        assert a.fingerprint == b.fingerprint

    def test_the_path_IS(self):
        """An earlier version of this file asserted the opposite, and it was
        wrong. With identity as text alone, pasting an already-recorded line into
        a new file reproduces an existing fingerprint and the gate stays green —
        the smallest change that adds an unnamed derivation was a copy-paste."""
        a = gate.Finding("one.py", 1, "r", "d", "x = a.date()")
        b = gate.Finding("two.py", 1, "r", "d", "x = a.date()")
        assert a.fingerprint != b.fingerprint

    def test_dates_in_the_baseline_header_parse(self, tmp_path):
        (tmp_path / "scripts").mkdir(parents=True)
        (tmp_path / "scripts" / "civil_baseline.txt").write_text(
            "# until:.date()=2027-01-01\nabc\n"
        )
        fps, untils, counts, missing = gate._load_baseline(tmp_path)
        assert missing == [] and fps == {"abc"}
        assert untils[".date()"] == dt.date(2027, 1, 1)

    def test_counts_in_the_baseline_header_parse(self, tmp_path):
        (tmp_path / "scripts").mkdir(parents=True)
        (tmp_path / "scripts" / "civil_baseline.txt").write_text("# count:.date()=226\nabc\n")
        _fps, _u, counts, missing = gate._load_baseline(tmp_path)
        assert missing == [] and counts[".date()"] == 226


class TestTheCopyPasteLeak:
    """Panel review, five of seven legs, independently: the ratchet was monotonic
    in the set of distinct line TEXTS, which is not what it claims to bound."""

    def test_pasting_a_recorded_line_into_a_new_file_fails(self, tmp_path):
        root = _tree(tmp_path, "x = a.date()\n")
        findings, _ = gate.scan(root)
        (root / "scripts" / "civil_baseline.txt").write_text(
            "# b\n" + "\n".join(f.fingerprint for f in findings) + "\n"
        )
        assert gate.main(["--root", str(root)]) == 0
        # verbatim copy, new file — used to reproduce an existing fingerprint
        (root / "src" / "sibyl" / "pasted.py").write_text("x = a.date()\n")
        assert gate.main(["--root", str(root)]) == 2

    def test_a_second_identical_line_in_the_SAME_file_is_caught_by_count(self, tmp_path):
        """Two identical lines in one file still share a fingerprint — path and
        text are equal — so identity alone cannot bound them. The per-rule count
        is what does."""
        root = _tree(tmp_path, "x = a.date()\n")
        gate.main(["--root", str(root), "--emit-baseline"])
        findings, _ = gate.scan(root)
        (root / "scripts" / "civil_baseline.txt").write_text(
            "# count:.date()=1\n" + "\n".join({f.fingerprint for f in findings}) + "\n"
        )
        assert gate.main(["--root", str(root)]) == 0
        (root / "src" / "sibyl" / "m.py").write_text("x = a.date()\nx = a.date()\n")
        assert gate.main(["--root", str(root)]) == 2, (
            "two identical lines share one fingerprint; only the count can see the second"
        )


class TestTheSqlSpellingsThatWouldBecomeTheDodge:
    def test_CAST_AS_date_is_caught(self, tmp_path):
        """If only `::date` is blocked, `CAST(x AS date)` becomes the idiom people
        reach for to get past the gate, with the defect fully intact."""
        src = 'q = "SELECT CAST(created_at AS date) FROM t"\n'
        assert "sql CAST AS date" in _rules(_tree(tmp_path, src))

    def test_a_zoned_CAST_is_not_flagged(self, tmp_path):
        src = "q = \"SELECT CAST(created_at AT TIME ZONE 'America/New_York' AS date) FROM t\"\n"
        assert _rules(_tree(tmp_path, src)) == []

    def test_a_bare_zone_name_counts_as_zoned(self, tmp_path):
        """`'UTC'` has no slash. Requiring one flagged the compliant form the
        contract itself recommends for INTERNAL_UTC, which would have taught
        people that baselining is how you handle UTC."""
        src = "q = \"SELECT (created_at AT TIME ZONE 'UTC')::date FROM t\"\n"
        assert _rules(_tree(tmp_path, src)) == []


class TestTheDateOnlyFormatsThatWereMissed:
    @pytest.mark.parametrize("fmt", ["%F", "%D", "%x", "%Y-%j"])
    def test_other_date_only_formats_fire(self, tmp_path, fmt):
        """`%F` IS `%Y-%m-%d`. `%j` is the day of the YEAR — a date field that the
        clock-token list wrongly excused."""
        src = f'import datetime as d\nx = d.datetime.now(d.UTC).strftime("{fmt}")\n'
        assert "date-only strftime" in _rules(_tree(tmp_path, src)), fmt

    def test_a_real_instant_format_still_does_not_fire(self, tmp_path):
        src = 'import datetime as d\nx = d.datetime.now(d.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")\n'
        assert _rules(_tree(tmp_path, src)) == []
