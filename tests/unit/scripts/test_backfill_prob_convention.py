"""The PR-2 backfill's rule set, pinned without a database (the real-PG half is
``tests/integration/test_backfill_prob_convention_pg.py``).

The rules may use identity and time only, and must be the ADJUDICATED table's rules: the
measurement's ``q3_classify.sql`` is the oracle, not this file. A rule set that drifts from
it labels rows nobody proved.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

SCRIPT = Path("scripts/backfill_prob_convention.py")
Q3 = Path("docs/process/2026-09-24-prob-convention/q3_classify.sql")
PERIOD_ENDS = Path("tests/fixtures/prob_convention/analysed_period_ends.json")


def _load():
    spec = importlib.util.spec_from_file_location("_backfill_prob_convention", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(mod)
    return mod


bpc = _load()

_VALUE_COLUMNS = (
    "predicted_prob",
    "market_price_cents",
    "edge_cents",
    "quote_bid_cents",
    "quote_ask_cents",
    "realized_value",
    "outcome",
)


@pytest.mark.parametrize("column", _VALUE_COLUMNS)
def test_no_rule_reads_a_value_column(column):
    """Identity and time only. A rule that reads the value (or the outcome) would be
    inferring the label from the data's own distribution."""
    for rule in bpc.RULES:
        assert column not in rule.when, (rule.name, column)
    for sql in (bpc.DRY_RUN_SQL, bpc.SAMPLES_SQL, bpc.APPLY_SQL):
        assert not re.search(rf"\b{column}\b", sql), column


def test_every_label_is_an_identity_label():
    assert {r.label for r in bpc.RULES} <= {"p_yes", "not_p_yes", "not_probability", "unknown"}


def test_rule_names_are_unique_and_basis_safe():
    names = [r.name for r in bpc.RULES]
    assert len(names) == len(set(names))
    for name in names:
        assert re.fullmatch(r"[a-z0-9_]+", name), name  # '|' and '@' are basis separators


def test_every_labelling_rule_is_the_adjudicated_tables_rule():
    """Drift lock to the oracle: each (rule, label) the tool can WRITE appears in the
    measurement's adjudicated q3 classification with the SAME label."""
    q3 = {rule: label for label, rule in re.findall(r"'(\w+)\|(\w+)'", Q3.read_text())}
    for rule in bpc.RULES:
        if rule.label == "unknown":
            continue
        assert rule.name in q3, f"{rule.name} is not in the adjudicated table"
        assert q3[rule.name] == rule.label, (rule.name, q3[rule.name], rule.label)


def test_the_weather_epoch_is_the_fitness_epoch():
    """tau's must-have: the p_yes boundary IS weather_fitness's epoch, by import."""
    from sibyl.research.weather_fitness import WEATHER_FITNESS_EPOCH_UTC

    assert bpc.WEATHER_EPOCH == WEATHER_FITNESS_EPOCH_UTC


def test_the_weather_rule_carries_the_name_the_rsi_keys_on():
    by_name = {r.name: r for r in bpc.RULES}
    rule = by_name["weather_cell_geometry_207ccb271_running"]
    assert rule.label == "p_yes"
    assert "%(weather_epoch)s" in rule.when and ">=" in rule.when
    assert by_name["weather_survival_not_cell"].label == "not_p_yes"


def test_the_proof_reaches_past_the_epoch():
    assert bpc.PROVEN_THROUGH > bpc.WEATHER_EPOCH


def test_apply_refuses_while_the_horizon_is_unset(monkeypatch):
    """tau: no run may GUESS the horizon. It is set at deploy time to 071's restart."""
    monkeypatch.setattr(bpc, "PROOF_HORIZON", None)
    with pytest.raises(SystemExit, match="PROOF_HORIZON is unset"):
        bpc.apply(None, sha="abc123def")


def test_apply_refuses_a_horizon_in_the_future(monkeypatch):
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(bpc, "PROOF_HORIZON", datetime.now(UTC) + timedelta(minutes=5))
    with pytest.raises(SystemExit, match="in the future"):
        bpc.apply(None, sha="abc123def")


def test_a_past_horizon_is_what_apply_uses(monkeypatch):
    monkeypatch.setattr(bpc, "PROOF_HORIZON", bpc.PROVEN_THROUGH)
    assert bpc.apply_horizon() == bpc.PROVEN_THROUGH


def test_the_dry_run_reports_against_the_proof_while_unset(monkeypatch):
    monkeypatch.setattr(bpc, "PROOF_HORIZON", None)
    assert bpc.dry_run_horizon() == bpc.PROVEN_THROUGH


def test_the_horizon_hold_precedes_every_rule():
    case = bpc.case_sql()
    assert case.index("beyond_proof_horizon") < min(case.index(f"|{r.name}'") for r in bpc.RULES)


def test_a_literal_percent_is_escaped_and_placeholders_are_not():
    assert "LIKE 'KXCPI-%%'" in bpc.DRY_RUN_SQL
    assert not re.search(r"%(?![%(])", bpc.DRY_RUN_SQL.replace("%%", ""))
    assert set(re.findall(r"%\((\w+)\)s", bpc.APPLY_SQL)) == {
        "domain", "start", "end", "horizon", "weather_epoch", "batch", "sha",
    }  # fmt: skip


def test_apply_only_ever_touches_unknown_rows():
    """Two guards, both required: the window selects 'unknown' rows, AND the UPDATE
    re-checks it (a row labelled between the SELECT and the UPDATE is not overwritten)."""
    assert "WHERE prob_convention = 'unknown'" in bpc.APPLY_SQL
    assert "AND a.prob_convention = 'unknown'" in bpc.APPLY_SQL
    assert "<> 'unknown'" in bpc.APPLY_SQL  # never writes an 'unknown' label with a basis


_W = "weather_cell_geometry_207ccb271_running"


@pytest.mark.parametrize(
    "basis",
    [
        "writer:directional/weather.partition_cell_mass",
        "writer:weather@abc123def",  # a writer basis carrying an '@' and a hex tail
        "writer:foo@bar",
        f"xbackfill:{_W}@abc123def",  # the prefix is anchored
        f" backfill:{_W}@abc123def",
        f"backfill:{_W}@abc123def\n",  # full match: no trailing newline
        "backfill:no_sha",
        "backfill:@abc123def",  # empty rule
        f"backfill:{_W}@",  # empty sha
        "backfill:not_a_rule@abc123def",  # unknown rule
        "backfill:crypto_post_close_validity@abc123def",  # a HOLD rule: never stamped
        f"backfill:{_W}@XYZ12345",  # non-hex sha
        f"backfill:{_W}@ABCDEF12",  # checkout_sha is lowercase
        f"backfill:{_W}@abc12",  # too short
        f"backfill:{_W}@abc123def@abc123def",
        "",
    ],
)
def test_revert_refuses_anything_but_a_backfill_basis(basis):
    """A FULL match against exactly the bases apply() can write. `"@" in basis` alone
    passed every refused basis of round 2, and `writer:foo@bar` was revertable with the
    prefix check dropped."""
    with pytest.raises(ValueError, match="refusing to revert"):
        bpc.revert(None, basis=basis)


def test_every_basis_apply_can_write_is_revertable():
    """MUST PASS: the refusal is not a blanket one. Every labelling rule, with a short and
    a full-length sha, is revertable."""
    for rule in bpc.RULES:
        if rule.label != "unknown":
            for sha in ("abc123def", "0" * 40):
                bpc.check_revertable(f"backfill:{rule.name}@{sha}")


@pytest.mark.parametrize("sha", ["testsha01", "ABC123DEF", "abc12", "abc123def\n", "g" * 9])
def test_apply_refuses_a_sha_that_would_stamp_an_unrevertable_basis(sha):
    """apply() and --revert-basis agree on what a sha is, so no row can carry a basis
    that the tool then refuses to revert. Refused before the horizon or the DB."""
    with pytest.raises(ValueError, match="sha"):
        bpc.apply(None, sha=sha)


_HEX = "0123456789abcdef" * 3


@pytest.mark.parametrize(("n", "ok"), [(6, False), (7, True), (40, True), (41, False)])
def test_the_sha_length_is_pinned_from_both_edges_on_both_sides(monkeypatch, n, ok):
    """7..40 lowercase hex: each edge pinned from BOTH sides (6 and 41 refused, 7 and 40
    accepted), on BOTH the writer (apply) and the reverter (check_revertable). They must
    agree, or a stamp could be written that --revert-basis refuses."""
    sha = (_HEX * 2)[:n]
    basis = f"backfill:{_W}@{sha}"
    monkeypatch.setattr(bpc, "PROOF_HORIZON", None)
    if ok:
        bpc.check_revertable(basis)
        with pytest.raises(SystemExit, match="PROOF_HORIZON is unset"):  # past the sha check
            bpc.apply(None, sha=sha)
    else:
        with pytest.raises(ValueError, match="refusing to revert"):
            bpc.check_revertable(basis)
        with pytest.raises(ValueError, match="sha"):
            bpc.apply(None, sha=sha)


def test_apply_accepts_a_revertable_sha(monkeypatch):
    """The accepted side: a checkout sha passes the sha check and reaches the horizon
    refusal (the horizon is unset here), not the sha refusal."""
    monkeypatch.setattr(bpc, "PROOF_HORIZON", None)
    with pytest.raises(SystemExit, match="PROOF_HORIZON is unset"):
        bpc.apply(None, sha="abc123def")


def test_apply_refuses_without_a_sha():
    with pytest.raises(ValueError, match="sha"):
        bpc.apply(None, sha="  ")


def test_the_rule_set_is_the_adjudicated_table_in_both_directions():
    """Every q3 row class is a tool rule and every tool rule is a q3 row class, with the
    same label. Hold rules included: dropping one (mlb_home_slot_pre_f92_mix was, once) keeps
    the row 'unknown' but misnames its class in the operator's report. Only the catch-alls
    differ: q3's UNCLASSIFIED, and the tool's beyond-horizon hold (q3 predates a horizon)."""
    q3 = {rule: label for label, rule in re.findall(r"'(\w+)\|(\w+)'", Q3.read_text())}
    q3.pop("UNCLASSIFIED", None)
    tool = {r.name: r.label for r in bpc.RULES}
    assert tool == q3


#: One q3 CASE arm per line: ``WHEN <condition> THEN '<label>|<rule>'``.
_Q3_ARM = re.compile(r"^\s*WHEN (.*) THEN '(\w+)\|(\w+)'\s*$", re.MULTILINE)
#: A time bound: comparator + literal. The comparator matters as much as the literal:
#: ``<`` -> ``<=`` moves a boundary by one tick, and no sampled row sits exactly on it.
_BOUND = re.compile(r"predicted_at\s*(<=|>=|<|>)\s*'(\d{4}-\d{2}-\d{2}T[\d:.]+Z)'")


def _q3_arms() -> list[tuple[str, str, str]]:
    """(condition, label, rule) per q3 WHEN arm, in q3's order, UNCLASSIFIED excluded."""
    arms = [(c, lab, rule) for c, lab, rule in _Q3_ARM.findall(Q3.read_text())]
    assert arms and all(rule != "UNCLASSIFIED" for _, _, rule in arms)  # ELSE, not a WHEN
    return arms


def _epoch_literal() -> str:
    return bpc.WEATHER_EPOCH.isoformat().replace("+00:00", "Z")


def _tool_bounds(rule) -> set[tuple[str, str]]:
    when = rule.when.replace("%(weather_epoch)s", f"'{_epoch_literal()}'")
    return set(_BOUND.findall(when))


def test_the_rule_order_is_q3s_when_order():
    """First match wins, so ORDER is part of the rule set. q3 states a rule in more than
    one consecutive arm where the tool ORs them (the two MLB frame rules); collapse those."""
    q3_order: list[str] = []
    for _cond, _label, rule in _q3_arms():
        if not q3_order or q3_order[-1] != rule:
            q3_order.append(rule)
    assert len(q3_order) == len(set(q3_order)), "a q3 rule is split across the order"
    assert [r.name for r in bpc.RULES] == q3_order


def test_each_rules_time_bounds_are_q3s_plus_its_declared_period_end():
    """Per rule, not a global set: a bound moved to ANOTHER rule, dropped from its rule, or
    given another comparator is caught. Expected = q3's bounds for the rule (union over its
    arms) plus the analysed-period end declared for it in the fixture, if any."""
    import json

    ends = json.loads(PERIOD_ENDS.read_text())["ends"]
    q3: dict[str, set[tuple[str, str]]] = {}
    for cond, _label, rule in _q3_arms():
        q3.setdefault(rule, set()).update(_BOUND.findall(cond))
    assert set(ends) <= set(q3), "a declared end names no q3 rule"
    for rule in bpc.RULES:
        expected = set(q3[rule.name])
        if rule.name in ends:
            expected.add(("<", ends[rule.name]["lt"]))
        assert _tool_bounds(rule) == expected, rule.name
    # the weather boundary is q3's, and its end is the epoch the p_yes rule starts at
    assert (">=", _epoch_literal()) in q3["weather_cell_geometry_207ccb271_running"]
    assert ends["weather_survival_not_cell"]["lt"] == _epoch_literal()


def test_every_declared_period_end_only_narrows_a_labelling_rule():
    """An end may only move rows TOWARD 'unknown': it belongs on a rule that writes a label."""
    import json

    ends = json.loads(PERIOD_ENDS.read_text())["ends"]
    labels = {r.name: r.label for r in bpc.RULES}
    assert all(labels[name] != "unknown" for name in ends)


def test_checkout_sha_refuses_a_modified_copy_of_itself(tmp_path, monkeypatch):
    """The stamped sha must describe the rules that ran: a locally edited rule set would
    stamp a sha whose rules are different."""
    import shutil
    import subprocess

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    copy = repo / "scripts" / SCRIPT.name
    shutil.copy(SCRIPT, copy)
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/opt/homebrew/bin"}  # fmt: skip
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)
    spec = importlib.util.spec_from_file_location("_bpc_copy", copy)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert re.fullmatch(r"[0-9a-f]{9}", mod.checkout_sha())  # clean: a sha
    copy.write_text(copy.read_text() + "\n# edited\n")
    with pytest.raises(SystemExit, match="is modified"):
        mod.checkout_sha()


class _RecordingDb:
    """A `SibylDatabase.transaction()` stand-in: records every statement per transaction
    and answers the span query with one day of one domain."""

    def __init__(self) -> None:
        self.transactions: list[list[str]] = []

    def transaction(self):
        import contextlib
        from datetime import UTC, datetime

        stmts: list[str] = []
        self.transactions.append(stmts)

        class _Cur:
            def __init__(self) -> None:
                self._rows: list = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                stmts.append(sql)
                t = datetime(2026, 9, 21, 12, tzinfo=UTC)
                self._rows = [("weather", t, t)] if "GROUP BY domain" in sql else []

            def fetchall(self):
                return self._rows

        class _Conn:
            def cursor(self):
                return _Cur()

        @contextlib.contextmanager
        def cm():
            yield _Conn()

        return cm()


def test_every_dry_run_transaction_is_read_only_before_anything_else():
    db = _RecordingDb()
    bpc.dry_run(db, samples=1)
    assert len(db.transactions) >= 2  # the span query + at least one window
    for stmts in db.transactions:
        assert stmts[0] == "SET TRANSACTION READ ONLY", stmts[:2]
        # APPLY_SQL opens with `WITH base AS (...)`, so search the whole statement
        assert not any(
            re.search(r"\b(UPDATE|INSERT INTO|DELETE FROM)\s+alpha_event_ledger", s) for s in stmts
        )


class _NoDb:
    """Stands in for ``SibylDatabase``: any use of it is a test failure."""

    @classmethod
    def from_env(cls):
        raise AssertionError("main() opened the database before refusing")


@pytest.fixture
def no_db_no_git(monkeypatch):
    import sibyl.db

    monkeypatch.setattr(sibyl.db, "SibylDatabase", _NoDb)
    monkeypatch.setattr(
        bpc, "checkout_sha", lambda: (_ for _ in ()).throw(AssertionError("git before refusal"))
    )


def test_main_refuses_apply_while_the_horizon_is_unset(monkeypatch, no_db_no_git):
    """Refused first: before git (a dirty operator checkout would otherwise answer first)
    and before the database."""
    monkeypatch.setattr(bpc, "PROOF_HORIZON", None)
    with pytest.raises(SystemExit) as exc:
        bpc.main(["--apply"])
    assert exc.value.code == (
        "refusing to apply: PROOF_HORIZON is unset. It is set to migration 071's deploy "
        "restart once the operator has deployed it (see the module docstring)"
    )


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "basis",
    ["writer:weather_baseline/cell_memo", "writer:weather@abc123def", "backfill:no_sha", ""],
)
def test_main_refuses_a_non_backfill_revert_even_as_a_dry_run(no_db_no_git, basis, apply):
    """A dry-run would otherwise COUNT a writer's rows as revertable."""
    with pytest.raises(SystemExit) as exc:
        bpc.main(["--revert-basis", basis, *(["--apply"] if apply else [])])
    assert exc.value.code == (f"refusing to revert {basis!r}: only a 'backfill:<rule>@<sha>' basis")


def test_batches_are_taken_in_a_fixed_order():
    """A re-run from the same state takes the same batches, and the real-PG race tests
    rely on the raced row being picked first. LIMIT without ORDER BY is the planner's
    choice; the order must be total (prediction_id breaks predicted_at ties)."""
    for sql in (bpc.APPLY_SQL, bpc.REVERT_SQL):
        assert "ORDER BY predicted_at, prediction_id  LIMIT %(batch)s" in sql
