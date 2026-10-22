"""An inhibitor that names a referent must name one that resolves.

`.github/deselect-ttls.yaml` suppressed a test with "Tracked as F13 in
TODOS.md". Its checker validated the DATE and that a reason string was
non-empty — never the pointer. F13 resolved to a different, already-shipped
item, and the dangling reference survived two TTL expiries, because bumping the
deadline satisfied the only thing being checked.

The design decision these tests exist to protect is the CITATION MARKER. A bare
`\\b[A-Z]\\d+\\b` scan seems obviously right and is not: this repo's equities
quality screen discusses Piotroski components as `F5-F8`, and one of those
collides with an unrelated real `F8` in TODOS.md — so a naive checker reports
confident nonsense AND marks some of it resolved.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts/check_inhibitor_referents.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_inhibitor_referents", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # REGISTER BEFORE EXEC. `@dataclass` resolves its own module via
    # `sys.modules.get(cls.__module__).__dict__`, which is None for a module
    # loaded by path and never registered — so the import dies with a bare
    # AttributeError far from its cause.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()

_TODOS = """# TODOS
- [ ] **A1 — a real open item.** Root cause: something. Target: fix it.
- [x] **A2 — a shipped item.** Done.
"""


def _tree(tmp_path: Path, test_src: str, todos: str = _TODOS) -> Path:
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "TODOS.md").write_text(todos)
    (tmp_path / "tests" / "test_sample.py").write_text(test_src)
    return tmp_path


class TestResolution:
    def test_an_open_referent_passes(self, tmp_path: Path) -> None:
        root = _tree(
            tmp_path,
            'import pytest\n@pytest.mark.xfail(reason="blocked on todo:A1")\ndef test_x(): ...\n',
        )
        code, _ = mod.check(root)
        assert code == mod.EXIT_OK

    def test_a_SHIPPED_referent_is_detected(self, tmp_path: Path) -> None:
        """The F13 case: the item exists, but it is done — so the inhibitor outlived it."""
        root = _tree(
            tmp_path,
            'import pytest\n@pytest.mark.xfail(reason="blocked on todo:A2")\ndef test_x(): ...\n',
        )
        code, lines = mod.check(root)
        assert code == mod.EXIT_DETECTED
        assert any("is DONE" in ln and "remove this inhibitor" in ln for ln in lines)

    def test_an_ABSENT_referent_is_detected_differently(self, tmp_path: Path) -> None:
        """'Never existed' has a different fix from 'shipped'; do not collapse them."""
        root = _tree(
            tmp_path,
            'import pytest\n@pytest.mark.xfail(reason="blocked on todo:Z99")\ndef test_x(): ...\n',
        )
        code, lines = mod.check(root)
        assert code == mod.EXIT_DETECTED
        assert any("does not exist" in ln and "file the item" in ln for ln in lines)


class TestTheMarkerPreventsFalsePositives:
    def test_domain_vocabulary_is_not_a_citation(self, tmp_path: Path) -> None:
        """The bug a bare-code scan would have.

        Piotroski F-score components read exactly like tracking codes. An earlier
        bare-regex analysis reported F5-F8 as dangling referents and was wrong on
        every one of them.
        """
        root = _tree(
            tmp_path,
            "import pytest\n"
            '@pytest.mark.xfail(reason="Piotroski components F5-F8 unavailable; F1-F4 only")\n'
            "def test_x(): ...\n",
        )
        code, lines = mod.check(root)
        assert code == mod.EXIT_OK
        assert lines[0].startswith("0 declared citation")

    def test_a_bare_code_matching_an_UNRELATED_item_is_not_resolved(self, tmp_path: Path) -> None:
        """The nastier half: a bare scan would call this resolved and green.

        `A1` here is domain vocabulary, not a citation. It happens to match a
        real open item, so an inferring checker would silently vouch for it.
        """
        root = _tree(
            tmp_path,
            "import pytest\n"
            '@pytest.mark.xfail(reason="grade A1 steel fixture unavailable")\n'
            "def test_x(): ...\n",
        )
        code, lines = mod.check(root)
        assert code == mod.EXIT_OK
        assert lines[0].startswith("0 declared citation"), (
            "a bare code must not be counted as a citation at all — neither as "
            "dangling nor as resolved"
        )

    def test_the_marker_is_case_insensitive(self, tmp_path: Path) -> None:
        root = _tree(
            tmp_path,
            'import pytest\n@pytest.mark.xfail(reason="see TODOS:Z99")\ndef test_x(): ...\n',
        )
        assert mod.check(root)[0] == mod.EXIT_DETECTED


class TestTheCheckerRefusesRatherThanLying:
    def test_a_missing_todos_file_is_BROKEN(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        with pytest.raises(mod.CheckerBroken):
            mod.check(tmp_path)

    def test_an_unparseable_todos_grammar_is_BROKEN_not_all_dangling(self, tmp_path: Path) -> None:
        """If the id grammar drifts, every citation would look dangling.

        Reporting a whole-repo failure because the INDEX broke is the loudest
        possible wrong answer; refusing says which half is actually broken.
        """
        root = _tree(
            tmp_path,
            'import pytest\n@pytest.mark.xfail(reason="todo:A1")\ndef test_x(): ...\n',
            todos="# TODOS\n\nnothing in the expected item format\n",
        )
        with pytest.raises(mod.CheckerBroken):
            mod.check(root)


class TestTheIndexUnderstandsTheRealLedger:
    def test_F13_ITSELF_resolves(self) -> None:
        """The code the whole incident is named after must parse.

        `TODOS.md` records it as `- [x] **[F13 / F14] CI flake hardening**`. The
        first grammar required the id immediately after `**`, so `F13` was NOT
        IN INDEX — a correct `todo:F13` citation would have been reported "does
        not exist — file the item" when it is DONE and the right remedy is
        "remove the inhibitor". A false detection carrying the wrong instruction
        is worse than the vacuum it replaced.
        """
        open_ids, done_ids = mod.todos_index(_REPO / "TODOS.md")
        assert "F13" in done_ids, "F13 must resolve, and resolve as DONE"
        assert "F14" in done_ids, "both ids in `[F13 / F14]` count, not just the first"

    @pytest.mark.parametrize(
        "code,shape",
        [
            ("NFLP-12", "**[P2] NFLP-12** — a priority tag before the id"),
            ("GA-FU-1", "~~**GA-FU-1 …**~~ — struck through"),
            ("AD-1", "✓ #722 **AD-1 (P5) …** — prefixed with a checkmark and PR ref"),
            ("866-FU-1", "**866-FU-1 …** — a leading digit"),
        ],
    )
    def test_the_real_item_shapes_parse(self, code: str, shape: str) -> None:
        """Each of these is a real line in TODOS.md that the first grammar missed."""
        open_ids, done_ids = mod.todos_index(_REPO / "TODOS.md")
        assert code in (open_ids | done_ids), f"{code} unparseable — shape: {shape}"

    def test_it_parses_the_prefixed_id_families_this_repo_uses(self) -> None:
        """The first grammar missed 103 of 125 real ids across 11 prefixes.

        `PR-`, `NFLP-`, `PROD-`, `CON-OP-`, `AU-FOLLOWUP-` … A citation to one
        of those matched neither the citation pattern nor the index, so it was
        invisible: not resolved, not dangling, not counted.
        """
        open_ids, done_ids = mod.todos_index(_REPO / "TODOS.md")
        ids = open_ids | done_ids
        assert len(ids) > 100, f"index understands only {len(ids)} ids"
        assert any("-" in i for i in ids), "prefixed ids must parse"

    def test_a_PARTIAL_parse_is_broken_not_merely_sloppy(self, tmp_path: Path) -> None:
        """Refusing only at ZERO was the hole.

        A grammar that understands a minority of the ledger would report every
        citation to the rest as dangling — concluding absence from a truncated
        search, with a confident message attached.
        """
        (tmp_path / "tests").mkdir()
        lines = ["# TODOS"]
        lines += [f"- [ ] **VALID-{i}** an item." for i in range(2)]
        lines += [f"- [ ] no id at all, item {i}" for i in range(20)]
        (tmp_path / "TODOS.md").write_text("\n".join(lines) + "\n")
        with pytest.raises(mod.CheckerBroken, match="grammar has drifted"):
            mod.check(tmp_path)


class TestAgainstTheRealRepo:
    # Walks the whole repo by design, so scoping it would weaken it; it gets its
    # own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the
    # Mac: 3.6 s quiet, 11.6 s beside a concurrent pytest run. CI runners share
    # gmk's 16 cores with the production fleet, so a run there is several times
    # slower again: this test went past 60 s on #2623's non-domains-1. 5x the
    # loaded figure sits at about the 60 s that already failed, hence 180.
    @pytest.mark.timeout(180)
    def test_the_checker_runs_clean_on_this_repo(self) -> None:
        """Currently vacuous on DECLARED citations — nothing uses the marker yet.

        Pinned deliberately, with the undeclared count alongside it. Pinning
        only "0 declared citations" would assert the NULL, which makes the one
        thing this test cannot detect its own collector silently breaking: if
        the AST walk stops finding inhibitors, the declared count stays 0 and
        the test stays green. The undeclared count is a non-zero fact about the
        same walk, so it moves when the instrument does.
        """
        code, lines = mod.check(_REPO)
        assert code == mod.EXIT_OK
        assert lines[0].startswith("0 declared citation"), (
            "citations now exist — this test's 'vacuous pass' note is stale and "
            "the suite should assert their resolution instead"
        )
        # THE SUM, NOT THE UNDECLARED COUNT. Pinning `undeclared > 10` alone
        # would fire exactly when the audit's remediation SUCCEEDS: converting
        # the 16 legacy citations to `todo:` markers moves them from undeclared
        # to declared, reddening a test whose cheapest fix is to leave bare
        # tokens in place. That is the bump-the-date incentive, rebuilt inside
        # the checker written to kill it.
        #
        # The sum is invariant under adoption and moves only when the collector
        # itself breaks — which is the thing this assertion is actually for.
        sites = len(mod.collect(_REPO)) + mod.undeclared_tokens(_REPO)
        assert sites > 10, (
            f"only {sites} citation-or-token sites found; the AST walk has "
            "probably broken, since converting citations moves them between the "
            "two counts rather than removing them"
        )
