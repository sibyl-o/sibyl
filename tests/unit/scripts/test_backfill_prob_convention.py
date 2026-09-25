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


def test_revert_refuses_anything_but_a_backfill_basis():
    for basis in ("writer:directional/weather.partition_cell_mass", "backfill:no_sha", ""):
        with pytest.raises(ValueError, match="refusing to revert"):
            bpc.revert(None, basis=basis)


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


_TS = r"'(\d{4}-\d{2}-\d{2}T[\d:.]+Z)'"


def test_every_adjudicated_time_boundary_is_the_tools_verbatim():
    """The boundaries ARE the measurement (journal/reflog-proven restarts, the fix-on-disk
    time). A boundary literal moved by an hour relabels real rows, and no sampled row sits
    exactly on it, so pin the literals against the oracle SQL, both directions. The only
    extras are the declared analysed-period ends, and the weather epoch, passed as a
    parameter."""
    q3 = set(re.findall(_TS, Q3.read_text()))
    tool = set(re.findall(_TS, " ".join(r.when for r in bpc.RULES)))
    periods = {
        "2026-08-30T00:00:00Z",  # crypto: last analysed row 08-29T12:40Z
        "2026-07-16T00:00:00Z",  # crypto directional: last row 07-15T21:05Z
        "2026-08-09T00:00:00Z",  # mlb: last row 08-08T12:23Z
        "2026-07-09T00:00:00Z",  # nfl_v4: last row 07-08T18:56Z
    }
    assert tool - periods == q3 - {"2026-09-20T16:28:15Z"}
    assert "2026-09-20T16:28:15Z" in q3  # the epoch is q3's weather boundary...
    assert bpc.WEATHER_EPOCH.isoformat().replace("+00:00", "Z") == "2026-09-20T16:28:15Z"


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
