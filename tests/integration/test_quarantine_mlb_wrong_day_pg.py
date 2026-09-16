"""Real Postgres for the MLB wrong-day settlement quarantine.

WHY A REAL SERVER. The properties that matter are properties of SQL against a
live planner: that flagging really removes a row from ``scoreboard._LEDGER_SELECT``
(imported here verbatim rather than restated), that ``AND NOT COALESCE(quarantined,
FALSE)`` really makes a second pass a no-op, and that a row another pass already
owns really keeps its own provenance.

WHAT IS FAKED, AND WHAT IS NOT. Only the statsapi lookup. ``main()`` is driven end
to end, and the ticker grammar (``parse_ticker``, ``is_non_team_ticker``), the
team-alias table, the winner derivation (``winner_of``) and the outcome coercion
(``read_recorded_outcome``) are the REAL ``audit_mlb_settled_outcomes`` module —
the shared oracle whose whole purpose is that this script and the audit cannot
disagree about which rows are wrong. Faking the oracle would test this file's
idea of a ticker.

That sentence was an OVERCLAIM until panel round 4: the winner derivation and the
coercion were a second copy inside the quarantine script, so the two tools could
drift on exactly the question the sentence says they cannot. They were lifted
into the audit; the list above is now exhaustive, and
``test_the_winner_and_coercion_come_from_the_audit_not_a_local_copy`` fails if
either is re-inlined. What remains local to the script, correctly, is the
decision to ACT on a disagreement.
"""

from __future__ import annotations

import importlib.util
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.scoreboard import _EPOCH_FLOOR, _LEDGER_SELECT

pytestmark = pytest.mark.integration

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "quarantine_mlb_wrong_day_settlements.py"
)


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("_q_mlb_wrong_day_integ", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


script = _load_script()
audit = script.load_audit()

SETTLED_AT = datetime(2026, 9, 1, 20, 0, tzinfo=UTC)
PREDICTED_AT = datetime(2026, 8, 20, 14, 0, tzinfo=UTC)

#: Real tickers from the live gmk population, with their real results.
#: MIL 8 @ SFG 2 on 2026-07-28 — the away side won, so `-MIL` settles TRUE.
WRONG_TICKER = "KXMLBGAME-26JUL282145MILSF-MIL"
WRONG_KEY = ("2026-07-28", "MIL", "SFG")
#: OAK 4, BOS 3 on 2026-07-28 — the home side won, so `-ATH` (= OAK) settles TRUE.
RIGHT_TICKER = "KXMLBGAME-26JUL282140BOSATH-ATH"
RIGHT_KEY = ("2026-07-28", "BOS", "OAK")
#: The LOSING side of the same BOS@OAK game — BOS lost 3-4, so `-BOS` settles
#: FALSE. This is the `truth is False` half of the truth table, which nothing in
#: either suite covered until panel round 4: `if truth == recorded and recorded:`
#: left all 34 tests green while flagging every correctly-recorded loss.
LOSS_TICKER = "KXMLBGAME-26JUL282140BOSATH-BOS"
#: The losing side of the MIL@SFG game, used for the settled-but-NULL-outcome row.
NULL_TICKER = "KXMLBGAME-26JUL282145MILSF-SF"

_FOREIGN_REASON = "predicted_at>=game_start (MLB lookahead, migration 052)"

_INSERT = (
    "INSERT INTO alpha_event_ledger ("
    "  prediction_id, model_id, model_version, domain, strategy, contract_id, "
    "  predicted_prob, predicted_at, market_price_cents, is_backtest, created_at, "
    "  settled_at, outcome, side_known"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)"
)

#: Columns a quarantine pass must leave byte-identical. ``_flags`` reads only the
#: two columns the pass is allowed to write, so it cannot see collateral damage,
#: and ``xmin`` only catches a REWRITE on a second run, never a wrong ``SET`` on
#: the first. Appending e.g. ``, outcome = NULL`` to ``_FLAG`` turns a reversible
#: quarantine into a husk that ``--restore`` happily re-admits.
_PRESERVED_COLUMNS = (
    "outcome",
    "settled_at",
    "predicted_at",
    "predicted_prob",
    "market_price_cents",
    "contract_id",
    "is_backtest",
)


def _game(home_score: int, away_score: int) -> dict[str, Any]:
    return {"teams": {"home": {"score": home_score}, "away": {"score": away_score}}}


class _FakeSchedule:
    """The audit's ``_Schedule`` contract, without the network."""

    def __init__(
        self,
        table: dict[tuple[str, str, str], tuple[str, Any]],
        fail: set[str] | None = None,
    ) -> None:
        self._table = table
        self._fail = fail or set()
        self.failed_days: set[str] = set()
        self.ok_days: set[str] = set()

    def find(self, day: str, away: str, home: str) -> tuple[str, Any]:
        if day in self._fail:
            self.failed_days.add(day)
            return "lookup_failed", None
        self.ok_days.add(day)
        status, game = self._table.get((day, away, home), ("not_found", None))
        return status, game


def _install_schedule(monkeypatch, table, fail: set[str] | None = None) -> _FakeSchedule:
    """Make ``main()`` use a faked lookup while keeping the REAL oracle.

    ``main`` calls ``load_audit()`` itself, so the seam is there rather than on
    the already-imported module object: ``load_audit`` re-executes the audit on
    every call, and patching the copy this file imported would not reach the copy
    ``main`` builds. The shim delegates every attribute to the real module and
    substitutes only ``_Schedule``.
    """
    sched = _FakeSchedule(table, fail)

    class _Shim:
        def __getattr__(self, name):
            return getattr(audit, name)

        def _Schedule(self):  # noqa: N802 — mirrors the audit's class name
            return sched

    monkeypatch.setattr(script, "load_audit", lambda: _Shim())
    return sched


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {exc}")
    try:
        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb unavailable: {exc}")
    if (
        inst.fetch_one(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'alpha_event_ledger' AND column_name = 'quarantined'"
        )[0]
        == 0
    ):
        pytest.skip("migration 052 not applied on the dev DB")
    return inst


def _stamped_ids(db) -> list[str]:
    return [
        str(r["prediction_id"])
        for r in db.fetch_all_dicts(
            "SELECT prediction_id FROM alpha_event_ledger WHERE quarantine_reason = %s",
            (script.REASON,),
        )
    ]


def _restore_suite_baseline(db, pre_stamped: list[str]) -> None:
    """Reconcile this script's stamp against the pre-suite snapshot, both ways.

    Same shape, and the same reasoning, as the festina suite's teardown. The
    script's writes are TABLE-GLOBAL — neither ``main(["--execute"])`` nor
    ``main(["--restore", "--execute"])`` takes a model scope — while the seeded
    rows are namespaced by ``model_id``. So deleting the seed rows does not undo
    a pass, and a test body's ``--restore --execute`` clears a real operator's
    pass as a side effect. Clearing alone cannot repair the second case: after
    the restore, nothing carries the reason a clear would match on. Only the
    captured snapshot still knows those rows existed.
    """
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = FALSE, quarantine_reason = NULL "
        "WHERE quarantine_reason = %s AND prediction_id <> ALL(%s::uuid[])",
        (script.REASON, pre_stamped),
    )
    if pre_stamped:
        db.execute(
            "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
            "WHERE prediction_id = ANY(%s::uuid[]) "
            "AND quarantine_reason IS NULL AND NOT COALESCE(quarantined, FALSE)",
            (script.REASON, pre_stamped),
        )


@pytest.fixture
def seeded(db):
    """Seed one isolated MLB model's rows and hand back its ids.

    Teardown reconciles the reason stamp against a pre-suite snapshot in both
    directions and only then deletes the seed rows, nested so a failure in the
    reconcile cannot leak them.
    """
    model_id = f"__itest_mlbday_{uuid.uuid4().hex[:10]}"
    version = 3
    ids: dict[str, str] = {}
    minute = iter(range(1, 99))

    def _row(key: str, *, contract_id: str, outcome, settled=SETTLED_AT, domain="mlb"):
        pid = str(uuid.uuid4())
        ids[key] = pid
        # Every row needs its OWN `predicted_at`: the ledger carries a unique
        # constraint on (model_id, model_version, contract_id, predicted_at), so
        # the real repeated-prediction shape — gmk holds four rows for a single
        # MLB contract — is four DIFFERENT prediction instants.
        predicted_at = PREDICTED_AT + timedelta(minutes=next(minute))
        db.execute(
            _INSERT,
            (
                pid, model_id, version, domain, "sports_ml", contract_id,
                0.5, predicted_at, 55, False, predicted_at, settled, outcome,
            ),
        )  # fmt: skip

    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'mlb', %s, '/tmp/mlb-wrong-day-integ', 'candidate') "
        "ON CONFLICT (model_id) DO NOTHING",
        (model_id, version),
    )
    pre_stamped = _stamped_ids(db)
    try:
        # IN POPULATION — settled, KXMLBGAME, and the recorded outcome disagrees
        # with the real game (MIL won 8-2, so `-MIL` should be TRUE).
        _row("wrong_a", contract_id=WRONG_TICKER, outcome=False)
        _row("wrong_b", contract_id=WRONG_TICKER, outcome=False)
        # OUT — recorded correctly (OAK won 4-3, `-ATH` is TRUE).
        _row("right", contract_id=RIGHT_TICKER, outcome=True)
        # OUT — correctly recorded LOSS (BOS lost 3-4, `-BOS` is FALSE). The
        # `truth is False` control: without it the suite proves "flag exactly the
        # disagreements" on only half the truth table.
        _row("correct_loss", contract_id=LOSS_TICKER, outcome=False)
        # OUT — SETTLED but records NO outcome. `outcome` is nullable
        # (`information_schema` on gmk: `outcome | boolean | is_nullable YES`).
        # It must reach the scan and land in `no_outcome`, NOT be filtered out of
        # the scan and not be read as a recorded loss.
        _row("null_outcome", contract_id=NULL_TICKER, outcome=None)
        # OUT — never settled, so there is no outcome to be wrong.
        _row("unsettled", contract_id=WRONG_TICKER, outcome=None, settled=None)
        # OUT — the legacy form carries no date and no matchup.
        _row("legacy", contract_id="KXMLB-26-WIN-MIL", outcome=False)
        # OUT — a different domain entirely.
        _row("other_domain", contract_id=WRONG_TICKER, outcome=False, domain="nhl")
        yield {"model_id": model_id, "version": version, "ids": ids}
    finally:
        try:
            _restore_suite_baseline(db, pre_stamped)
        finally:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def _flags(db, model_id: str) -> dict[str, tuple[bool, str | None]]:
    rows = db.fetch_all_dicts(
        "SELECT prediction_id, COALESCE(quarantined, FALSE) AS q, quarantine_reason "
        "FROM alpha_event_ledger WHERE model_id = %s",
        (model_id,),
    )
    return {str(r["prediction_id"]): (bool(r["q"]), r["quarantine_reason"]) for r in rows}


def _columns(db, model_id: str) -> dict[str, tuple]:
    cols = ", ".join(_PRESERVED_COLUMNS)
    rows = db.fetch_all_dicts(
        f"SELECT prediction_id, {cols} FROM alpha_event_ledger WHERE model_id = %s",
        (model_id,),
    )
    return {str(r["prediction_id"]): tuple(r[c] for c in _PRESERVED_COLUMNS) for r in rows}


def _xmins(db, model_id: str) -> dict[str, str]:
    """Per-row ``xmin`` — the transaction that last WROTE each row version.

    An UPDATE always produces a new row version, even when every column it sets
    already holds that value. This is what makes "a re-run flags nothing new" a
    real assertion rather than a tautology over column values.
    """
    rows = db.fetch_all_dicts(
        "SELECT prediction_id, xmin::text AS xmin FROM alpha_event_ledger WHERE model_id = %s",
        (model_id,),
    )
    return {str(r["prediction_id"]): str(r["xmin"]) for r in rows}


def _scoreboard_contracts(db, model_id: str, version: int) -> list[str]:
    rows = db.fetch_all_dicts(
        _LEDGER_SELECT, (model_id, version, "mlb", _EPOCH_FLOOR, _EPOCH_FLOOR)
    )
    return [str(r["contract_id"]) for r in rows]


_OK_TABLE = {
    WRONG_KEY: ("ok", _game(home_score=2, away_score=8)),
    RIGHT_KEY: ("ok", _game(home_score=4, away_score=3)),
}


def test_quarantine_excludes_from_scoreboard_and_restore_readmits(db, seeded, monkeypatch, caplog):
    model_id, version, ids = seeded["model_id"], seeded["version"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)
    in_population = {ids["wrong_a"], ids["wrong_b"]}

    # `_LEDGER_SELECT` is `DISTINCT ON (contract_id) ... ORDER BY contract_id,
    # predicted_at ASC`, so it shows the EARLIEST row per contract and the two
    # `wrong_*` rows collapse to one entry.
    before = _scoreboard_contracts(db, model_id, version)
    assert sorted(before) == sorted(
        [WRONG_TICKER, RIGHT_TICKER, LOSS_TICKER, NULL_TICKER, "KXMLB-26-WIN-MIL"]
    )
    columns_before = _columns(db, model_id)

    # ── DRY-RUN is the default and must write nothing ────────────────────────
    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main([]) == 0
    assert all(not q for q, _ in _flags(db, model_id).values()), "dry-run flagged rows"
    reported = [r for r in caplog.records if str(r.msg).startswith("  TO FLAG")]
    assert len(reported) == 1
    assert int(reported[0].args[0]) >= len(in_population)

    # ── EXECUTE ──────────────────────────────────────────────────────────────
    assert script.main(["--execute"]) == 0
    flags = _flags(db, model_id)
    for pid, (quarantined, reason) in flags.items():
        if pid in in_population:
            assert quarantined, "a wrong-day row was not flagged"
            assert reason == script.REASON
        else:
            assert not quarantined, "a row outside the population was flagged"
            assert reason is None

    # NOT ONE measurement column moved.
    assert _columns(db, model_id) == columns_before, "the flag pass changed a measurement column"

    # The flagged rows are GONE from the real scoreboard read; the controls stay.
    # Both rows of the contaminated contract are gone. Flagging only the one the
    # scoreboard happened to show would have promoted the OTHER contaminated row
    # into view — `DISTINCT ON` picks a survivor, it does not drop the contract.
    after = _scoreboard_contracts(db, model_id, version)
    assert sorted(after) == sorted([RIGHT_TICKER, LOSS_TICKER, NULL_TICKER, "KXMLB-26-WIN-MIL"])

    # ── RE-RUN flags nothing new and does not even rewrite the flagged rows ──
    before_rerun = _xmins(db, model_id)
    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--execute"]) == 0
    assert _xmins(db, model_id) == before_rerun, "a re-run rewrote rows it had already flagged"
    assert _flags(db, model_id) == flags
    rerun = [r for r in caplog.records if str(r.msg).startswith("  TO FLAG")]
    assert len(rerun) == 1
    assert int(rerun[0].args[0]) == 0, "a re-run found rows to flag — the scan is not idempotent"

    # ── RESTORE re-admits them; the rows were readable throughout ────────────
    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q and r is None for q, r in _flags(db, model_id).values())
    assert sorted(_scoreboard_contracts(db, model_id, version)) == sorted(before)
    assert _columns(db, model_id) == columns_before, "the restore pass changed a measurement column"


def test_a_statsapi_outage_refuses_and_writes_nothing(db, seeded, monkeypatch, caplog):
    """Fail closed. A partial pass is worse than none.

    The rows that resolved would be flagged, the rest would stay in measurement,
    and the operator would read a count that looks like the whole population.
    That is an outage wearing a measurement's clothes — the same failure the
    audit's own BROKEN exit exists to prevent.
    """
    model_id = seeded["model_id"]
    _install_schedule(monkeypatch, _OK_TABLE, fail={"2026-07-28"})
    before = _flags(db, model_id)
    xmins_before = _xmins(db, model_id)

    with caplog.at_level(logging.ERROR, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--execute"]) == 1

    assert _flags(db, model_id) == before, "a refused run wrote to the database"
    assert _xmins(db, model_id) == xmins_before, "a refused run touched a row version"
    assert any("REFUSING" in str(r.msg) for r in caplog.records), (
        "the refusal must be loud — an operator reading INFO would see a clean run"
    )
    assert any("2026-07-28" in (r.msg % r.args) for r in caplog.records), (
        "the refusal must name the days it could not resolve"
    )


def test_a_partial_outage_refuses_rather_than_flagging_what_resolved(db, monkeypatch, caplog):
    """The sharp case: SOME days resolve and the wrong-day rows are among them.

    A pass that wrote here would look entirely successful — it flags real
    contaminated rows and reports a real count — while silently leaving every
    row from the unreachable day in measurement.
    """
    model_id = f"__itest_mlbday_partial_{uuid.uuid4().hex[:8]}"
    pre_stamped = _stamped_ids(db)
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'mlb', 1, '/tmp/mlb-wrong-day-partial', 'candidate') "
            "ON CONFLICT (model_id) DO NOTHING",
            (model_id,),
        )
        resolvable, unreachable = str(uuid.uuid4()), str(uuid.uuid4())
        for pid, cid in (
            (resolvable, WRONG_TICKER),
            (unreachable, "KXMLBGAME-26JUL292140BOSATH-ATH"),
        ):
            db.execute(
                _INSERT,
                (
                    pid, model_id, 1, "mlb", "sports_ml", cid,
                    0.5, PREDICTED_AT, 55, False, PREDICTED_AT, SETTLED_AT, False,
                ),
            )  # fmt: skip

        _install_schedule(monkeypatch, _OK_TABLE, fail={"2026-07-29"})
        with caplog.at_level(logging.ERROR, logger="quarantine_mlb_wrong_day"):
            caplog.clear()
            assert script.main(["--execute"]) == 1

        flags = _flags(db, model_id)
        assert flags[resolvable] == (False, None), (
            "a row that DID resolve was flagged while another day was unreachable — "
            "the pass must be all or nothing"
        )
        assert flags[unreachable] == (False, None)
        assert any("REFUSING" in str(r.msg) for r in caplog.records)
    finally:
        try:
            _restore_suite_baseline(db, pre_stamped)
        finally:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def test_another_passes_quarantine_is_not_restamped_or_restored(db, seeded, monkeypatch):
    """A row already quarantined by the MLB LOOKAHEAD pass keeps ITS provenance.

    709 MLB rows on gmk carry that stamp today. The two passes are different
    defects over the same domain, and ``--restore`` is reason-scoped, so this one
    must neither re-stamp those rows nor re-admit them.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s::uuid",
        (_FOREIGN_REASON, ids["wrong_a"]),
    )

    assert script.main(["--execute"]) == 0
    flags = _flags(db, model_id)
    assert flags[ids["wrong_a"]] == (True, _FOREIGN_REASON), (
        "this pass overwrote another pass's provenance"
    )
    assert flags[ids["wrong_b"]] == (True, script.REASON)

    # ...and restore leaves the foreign row exactly where it was.
    assert script.main(["--restore", "--execute"]) == 0
    after = _flags(db, model_id)
    assert after[ids["wrong_a"]] == (True, _FOREIGN_REASON), (
        "restore re-admitted a row flagged by the MLB lookahead pass"
    )
    assert after[ids["wrong_b"]] == (False, None)

    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = FALSE, quarantine_reason = NULL "
        "WHERE prediction_id = %s::uuid",
        (ids["wrong_a"],),
    )


def test_restore_without_execute_re_admits_nothing(db, seeded, monkeypatch):
    """``--restore`` alone reports; it must not silently undo the quarantine.

    The asymmetric risk: a flag that fails to apply shows up in the next
    dry-run's count, but a restore that applies when the operator only asked for
    a report puts contaminated rows back into measurement and says nothing a
    reader would tell apart from the report they wanted.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)
    assert script.main(["--execute"]) == 0
    flagged = _flags(db, model_id)
    assert flagged[ids["wrong_a"]] == (True, script.REASON)

    assert script.main(["--restore"]) == 0
    assert _flags(db, model_id) == flagged, "a dry-run restore re-admitted rows"

    # The paired positive, so the assertion above is about the missing flag
    # rather than a restore that never works at all.
    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q and r is None for q, r in _flags(db, model_id).values())


def test_an_unverifiable_row_is_reported_and_left_in_measurement(db, seeded, monkeypatch, caplog):
    """A non-verdict must be loud, and must not be flagged.

    Flagging on "we could not decide" would quarantine rows on the strength of a
    postponement or a doubleheader — a different defect with the same symptom.
    Staying silent about them would let the operator read the flagged count as
    the whole contaminated population.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    # The wrong-day day resolves; the RIGHT ticker's matchup does not.
    _install_schedule(monkeypatch, {WRONG_KEY: _OK_TABLE[WRONG_KEY]})

    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--execute"]) == 0

    flags = _flags(db, model_id)
    assert flags[ids["right"]] == (False, None), "an unverifiable row was flagged"
    assert flags[ids["wrong_a"]] == (True, script.REASON)
    messages = [r.msg % r.args for r in caplog.records]
    assert any("not_found" in m for m in messages), "the unresolved reason was not reported"
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("LEFT IN MEASUREMENT" in w for w in warned), (
        "rows were left unverified and nothing WARNED that they stay in measurement — an "
        "operator reading the flagged count alone would take it for the whole population"
    )

    assert script.main(["--restore", "--execute"]) == 0


def test_a_scan_that_describes_a_different_set_than_the_write_is_loud(
    db, seeded, monkeypatch, caplog
):
    """The approval model is "the operator reads a count, then runs the write".

    Those are separate statements, and for a hand-run tool they are separate
    INVOCATIONS minutes apart, so no transaction can span the gap that matters.
    Detection is the honest closure — and an undetected divergence means the
    operator approved one set and a different one was written.

    Induced the honest way: a write whose predicate the scan does not share,
    which is exactly what a concurrent change looks like from inside one run.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)

    # One of the two wrong-day rows is already quarantined by another pass. The
    # scan (which excludes it) and the write agree — so first make them disagree
    # by giving the write a guard the scan's population does not have.
    monkeypatch.setattr(
        script,
        "_FLAG",
        "UPDATE alpha_event_ledger "
        "SET quarantined = TRUE, quarantine_reason = %(reason)s "
        "WHERE prediction_id = ANY(%(ids)s::uuid[]) "
        "AND NOT COALESCE(quarantined, FALSE) "
        "AND contract_id = 'NEVER-MATCHES'",
    )
    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--execute"]) == 0
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(w.startswith("MISMATCH:") for w in warned), (
        "the scan identified rows the write did not flag and nothing said so"
    )
    # The warning REPORTS; it does not repair. Nothing was flagged.
    assert all(not q for q, _ in _flags(db, model_id).values())
    assert ids["wrong_a"] in _flags(db, model_id)


def test_a_restore_scan_that_describes_a_different_set_than_the_write_is_loud(
    db, seeded, monkeypatch, caplog
):
    """The restore path has the same scan/write split as the flag path.

    ``restored != n`` is the only detector on a restore that under-delivers, and
    a restore that silently under-delivers leaves contaminated rows excluded
    while the operator reads a success line.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)
    assert script.main(["--execute"]) == 0

    # A row quarantined by a DIFFERENT pass. The broadened scan below counts it;
    # `_RESTORE` is reason-scoped and correctly refuses to touch it — so the scan
    # and the write genuinely describe different sets, which is the condition
    # the warning exists to report.
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s::uuid",
        (_FOREIGN_REASON, ids["right"]),
    )
    monkeypatch.setattr(
        script,
        "_COUNT_RESTORABLE",
        "SELECT count(*) AS n FROM alpha_event_ledger WHERE quarantine_reason IS NOT NULL",
    )
    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--restore", "--execute"]) == 0
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(w.startswith("restore: scan counted") for w in warned), (
        "the restore scan counted rows the write did not clear and nothing said so"
    )
    assert _flags(db, model_id)[ids["right"]] == (True, _FOREIGN_REASON), (
        "restore cleared a row belonging to another pass"
    )

    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = FALSE, quarantine_reason = NULL "
        "WHERE prediction_id = %s::uuid",
        (ids["right"],),
    )


def test_the_pass_discloses_the_series_points_it_does_not_purge(db, seeded, monkeypatch, caplog):
    """This pass deliberately does NOT purge ``model_performance_series``.

    ``quarantine_mlb_lookahead_rows.py`` purges the whole MLB domain, because
    every row it examined was contaminated. Here a few dozen rows of 1,283 are,
    so a domain purge would destroy points built overwhelmingly from correct
    rows. That makes the un-purged points a real, surviving gap — a score
    already computed from a flagged row outlives this pass — and a gap the
    operator is not TOLD about is indistinguishable from one that does not
    exist.
    """
    model_id, version = seeded["model_id"], seeded["version"]
    _install_schedule(monkeypatch, _OK_TABLE)
    db.execute(
        "INSERT INTO model_performance_series "
        "(model_id, model_version, domain, horizon_bucket, window_days, "
        " n_observations, metric_kind, window_anchor) "
        "VALUES (%s, %s, 'mlb', 'game', 30, 1, 'binary', %s)",
        (model_id, version, SETTLED_AT),
    )
    try:
        with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
            caplog.clear()
            assert script.main(["--execute"]) == 0
        reported = [r for r in caplog.records if "model_performance_series points" in str(r.msg)]
        assert len(reported) == 1
        assert int(reported[0].args[1]) >= 1
        warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("forward guard on the READS" in w for w in warned), (
            "series points survive this pass and nothing warned that they do"
        )
        assert script.main(["--restore", "--execute"]) == 0
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (model_id,))


def test_a_settled_row_with_a_NULL_outcome_reaches_the_scan_and_is_reported(
    db, seeded, monkeypatch, caplog
):
    """It must be SCANNED, bucketed as ``no_outcome``, and never flagged.

    Two distinct failures are pinned here, and they point opposite ways.

    Filtering it out of ``_SCAN`` (adding ``AND outcome IS NOT NULL``) is
    fail-open and silent: the row leaves the denominator entirely, so a settled
    row whose outcome was never written is neither flagged nor reported, and the
    operator's count looks complete (panel round 4, DeepSeek Q1 — that mutation
    survived the previous suite).

    Reading it as a recorded FALSE is fail-open the other way: `str(None).lower()`
    is `"none"`, so the row is flagged whenever statsapi says the side won —
    quarantining an ABSENT measurement as a wrong one.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)

    with caplog.at_level(logging.INFO, logger="quarantine_mlb_wrong_day"):
        caplog.clear()
        assert script.main(["--execute"]) == 0

    assert _flags(db, model_id)[ids["null_outcome"]] == (False, None), (
        "a settled row that records NO outcome was flagged as wrong"
    )
    messages = [r.msg % r.args for r in caplog.records]
    assert any("no_outcome" in m for m in messages), (
        "the settled NULL-outcome row never reached the scan, or was not reported — "
        "it must stay in the denominator and be named"
    )
    assert script.main(["--restore", "--execute"]) == 0


def test_a_correctly_recorded_loss_is_not_flagged(db, seeded, monkeypatch):
    """The `truth is False` control, end to end through ``main()``.

    `BOS` lost 3-4 and the ledger correctly says FALSE. Every other seeded row
    has `truth is True`, so without this one the suite cannot tell "flag the
    disagreements" from "flag the rows recording FALSE".
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    _install_schedule(monkeypatch, _OK_TABLE)

    assert script.main(["--execute"]) == 0
    assert _flags(db, model_id)[ids["correct_loss"]] == (False, None), (
        "a correctly-recorded LOSS was quarantined"
    )
    assert _flags(db, model_id)[ids["wrong_a"]] == (True, script.REASON)
    assert script.main(["--restore", "--execute"]) == 0
