"""The TZ selection's own null test.

House rule (see ``test_check_civil_day_basis.py``): a new gate must be shown to
FIRE, because a gate that cannot fire reports clean for free. This one guards a
CI job whose failure mode is *silence* — if ``select_tz_sensitive_tests.py``
stops matching, the ``tz-utc`` job runs a handful of files, reports green,
and the second clock quietly stops existing. So the tests below drive
``--check`` into both of its failure modes and assert it exits non-zero, and
pin the token precision that decides what the leg runs at all.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "select_tz_sensitive_tests.py"
_spec = importlib.util.spec_from_file_location("select_tz_sensitive_tests", _SCRIPT)
assert _spec and _spec.loader
sel = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sel
_spec.loader.exec_module(sel)


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "unit"
    for name, body in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# What gets selected, and what must not.
# ---------------------------------------------------------------------------


class TestSelection:
    @pytest.mark.parametrize(
        "body",
        [
            "from sibyl.civil import civil_day\n",
            "x = Basis.KALSHI_ET\n",
            "a, b = day_bounds(d, basis)\n",
            "assert day_has_closed(d, basis, now=n)\n",
            "n = business_days_between(a, b, count=DayCount.NYSE)\n",
            "d = minus_business_days(d, 3, count=DayCount.WEEKDAY)\n",
            "tz = ZoneInfo('America/New_York')\n",
            "x = ts.astimezone(UTC)\n",
            "s = idx.tz_localize(None)\n",
            "s = idx.tz_convert('UTC')\n",
            "d = date.today()\n",
            "d = datetime.now()\n",
            "d = datetime.utcnow()\n",
            "d = datetime.fromtimestamp(ts)\n",
            "s = ts.strftime('%Y-%m-%d')\n",
            "sql = 'SELECT created_at::date FROM t'\n",
            "sql = 'SELECT CURRENT_DATE'\n",
            "sql = \"SELECT date_trunc('day', ts)\"\n",
        ],
    )
    def test_every_token_family_selects(self, tmp_path, body):
        root = _tree(tmp_path, {"test_x.py": body})
        assert [p.name for p in sel.selected(root)] == ["test_x.py"], (
            f"token family went unmatched, so this shape would silently drop out "
            f"of the tz-utc leg: {body!r}"
        )

    def test_a_file_with_no_time_vocabulary_is_not_selected(self, tmp_path):
        root = _tree(tmp_path, {"test_x.py": "def test_add():\n    assert 1 + 1 == 2\n"})
        assert sel.selected(root) == []

    def test_only_test_files_are_scanned(self, tmp_path):
        """`conftest.py` and helpers are not collected by pytest as test files,
        so selecting them would hand pytest a path that collects nothing."""
        root = _tree(tmp_path, {"conftest.py": "d = date.today()\n", "helper.py": "import x\n"})
        assert sel.selected(root) == []

    def test_word_boundaries_are_real(self, tmp_path):
        """The exact false positive found while writing this: prose mentioning
        ``local_day_has_closed`` must NOT pull a file in on ``day_has_closed``.

        Matching it would put a test with no time-basis vocabulary into the leg
        and, worse, make the anchor list look satisfied when it is not."""
        root = _tree(
            tmp_path,
            {"test_x.py": '"""...same principle as local_day_has_closed returning None."""\n'},
        )
        assert sel.selected(root) == []

    @pytest.mark.parametrize(
        "body",
        [
            # The alias the repo actually uses: sibyl/risk/kill_switch.py does
            # `from datetime import date as _date`. `\bdate\.today\(` does NOT
            # match this — `_` is a word character, so there is no boundary
            # before `date` — which would have excused the single most likely
            # spelling of the defect this whole leg exists for. Panel round 1.
            "d = _date.today()\n",
            "d = dt.now()\n",
            "d = dt.date.today()\n",
            "ts = time.localtime()\n",
        ],
    )
    def test_the_aliased_ambient_spellings_are_selected(self, tmp_path, body):
        root = _tree(tmp_path, {"test_x.py": body})
        assert [p.name for p in sel.selected(root)] == ["test_x.py"], (
            f"aliased ambient spelling escaped the selection: {body!r}"
        )

    @pytest.mark.parametrize(
        "body",
        [
            # SQL keywords are case-insensitive, so these are the SAME queries as
            # the upper/lower spellings the tokens are written in. Before the
            # `(?i)` fold none of them matched. Without this test, DELETING the
            # `(?i)` would be invisible: it changes zero files in today's tree,
            # so the selection count is identical with and without it and no
            # other assertion moves. (Panel round 4, DeepSeek — named as the
            # mutation the fold would still not catch.)
            "sql = 'SELECT current_date'\n",
            "sql = 'SELECT Current_Date'\n",
            "sql = \"SELECT DATE_TRUNC('day', ts)\"\n",
            "sql = 'SELECT created_at::DATE FROM t'\n",
        ],
    )
    def test_sql_tokens_are_case_insensitive(self, tmp_path, body):
        root = _tree(tmp_path, {"test_x.py": body})
        assert [p.name for p in sel.selected(root)] == ["test_x.py"], (
            f"SQL keyword case drift escaped the selection: {body!r}"
        )

    def test_reasons_explains_each_match(self, tmp_path):
        root = _tree(tmp_path, {"test_x.py": "d = date.today()\ntz = ZoneInfo('UTC')\n"})
        why = sel.reasons(sel.selected(root)[0])
        assert any("host-zone civil day" in w for w in why)
        assert "constructs a zone" in why


# ---------------------------------------------------------------------------
# The gate must FIRE. Both failure modes, driven.
# ---------------------------------------------------------------------------


class TestCheckFires:
    def test_check_fails_when_the_selection_collapses(self, tmp_path, monkeypatch, capsys):
        """A selection that shrank to nothing is the theatre failure mode."""
        root = _tree(tmp_path, {"test_x.py": "d = date.today()\n"})
        monkeypatch.setattr(sel, "TEST_ROOT", root)
        monkeypatch.setattr(sel, "ANCHORS", ())
        assert sel.main(["--check"]) == 1
        assert "collapsed" in capsys.readouterr().err

    def test_check_fails_when_an_anchor_stops_being_selected(self, tmp_path, monkeypatch, capsys):
        """A rename or a dropped token can remove exactly the file the leg
        exists for, while the count stays comfortably above the floor."""
        root = _tree(tmp_path, {f"test_{i}.py": "d = date.today()\n" for i in range(60)})
        monkeypatch.setattr(sel, "TEST_ROOT", root)
        monkeypatch.setattr(sel, "FLOOR", 1)
        monkeypatch.setattr(sel, "ANCHORS", ("tests/unit/test_host_clock_basis.py",))
        assert sel.main(["--check"]) == 1
        err = capsys.readouterr().err
        assert "anchor" in err and "test_host_clock_basis.py" in err

    def test_check_passes_on_the_real_tree(self, capsys):
        """And the null of the null: it is green right now, so a red is signal."""
        assert sel.main(["--check"]) == 0
        assert "OK" in capsys.readouterr().out


class TestTheRealSelection:
    def test_every_anchor_is_actually_selected(self):
        rel = {str(p.relative_to(sel.REPO)) for p in sel.selected()}
        assert set(sel.ANCHORS) <= rel

    def test_the_selection_clears_its_floor(self):
        assert len(sel.selected()) >= sel.FLOOR

    def test_the_floor_itself_cannot_be_quietly_lowered(self):
        """The fold hardened the floor's CONSUMERS but not the floor.

        ``FLOOR = 1`` satisfies the workflow's ``-lt 1`` guard, satisfies the
        count check, and satisfies ``test_the_selection_clears_its_floor`` — the
        tripwire is removed by a one-character diff with nothing red. So pin the
        number itself: it must stay meaningfully above the anchor count, which is
        the floor a selection of only-anchors would hit.

        This is a TRIPWIRE on a tripwire, not a ratchet. Lowering FLOOR
        deliberately (a remediation sprint that legitimately shrinks the
        selection) is a two-line diff — this constant and that one — and both
        lines are reviewable, which is the whole point. (Panel round 4, GLM.)
        """
        assert sel.FLOOR >= len(sel.ANCHORS) * 4, (
            f"FLOOR is {sel.FLOOR} against {len(sel.ANCHORS)} anchors — too close to the "
            "floor a selection of nothing-but-anchors would clear, so it has stopped "
            "being a tripwire. Lower it deliberately or not at all."
        )

    def test_the_host_clock_guard_is_in_the_selection(self):
        """The one file whose inputs run through the host zone. Without it the
        leg has nothing that can tell the two clocks apart."""
        rel = {str(p.relative_to(sel.REPO)) for p in sel.selected()}
        assert "tests/unit/test_host_clock_basis.py" in rel

    def test_default_output_is_one_path_per_line(self, capsys):
        """ci.yml reads this with ``mapfile -t tests < …``, so the output
        contract is exactly one repo-relative path per line.

        NOT ``$(cat …)`` — that spelling was the fail-open this job was
        rewritten to remove (an empty selection expands to nothing and pytest
        falls back to ``testpaths``), and a docstring still describing it would
        be advertising the shape the code deliberately does not use.

        The no-space assertion is belt-and-braces rather than load-bearing:
        ``mapfile`` splits on newlines only, so a path containing a space
        survives it intact. It is kept because any future consumer that reads
        this list with word splitting would break silently on one.
        """
        assert sel.main([]) == 0
        lines = capsys.readouterr().out.strip().splitlines()
        assert lines and all(line.startswith("tests/unit/") for line in lines)
        assert all(" " not in line for line in lines)
