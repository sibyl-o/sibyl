"""Real Postgres for the festina decision-price quarantine.

WHY A REAL SERVER. Every property that matters here is a property of SQL against
a live planner: that ``AND NOT COALESCE(quarantined, FALSE)`` really makes a
second pass a no-op, that ``quarantine_reason IS DISTINCT FROM`` really leaves
another pass's provenance alone, and — the load-bearing one — that a flagged row
really vanishes from ``scoreboard._LEDGER_SELECT``, which is imported here
verbatim rather than restated. A unit double taught the shape of these queries
could only ever confirm the shape it was taught (the lesson written up in
``tests/integration/test_reseed_quarantine_pg.py``).

The script's ``main()`` is driven end to end, not its helpers: a consumer never
driven is never tested.
"""

from __future__ import annotations

import importlib.util
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.monitoring.scoreboard import _EPOCH_FLOOR, _LEDGER_SELECT

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "quarantine_festina_decision_prices.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("_q_festina_prices_integ", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


script = _load_script()

CUTOVER = script.parse_cutover(script.FIX_MERGED_AT)
BEFORE = CUTOVER - timedelta(days=1)
AFTER = CUTOVER + timedelta(hours=1)

#: Every seeded row settles here, after BOTH lower bounds ``_LEDGER_SELECT``
#: takes (``settled_at >= %s`` and ``predicted_at >= %s``; the test passes
#: ``_EPOCH_FLOOR`` for each). The read has no UPPER bound at all — an earlier
#: version of this comment said "before the cutoff the scoreboard read is given",
#: which described a clause that does not exist (panel round 1, Kimi F2.1).
SETTLED_AT = datetime(2026, 9, 1, 20, 0, tzinfo=UTC)
PREDICTED_AT = datetime(2026, 8, 20, 14, 0, tzinfo=UTC)

#: Columns a quarantine pass must leave byte-identical. Nothing in the original
#: suite read any of them, so appending e.g. ``, market_price_cents = NULL`` to
#: ``_FLAG``'s SET clause passed every test — and that mutation turns a
#: reversible quarantine into a husk that ``--restore`` happily re-admits (panel
#: round 1, Kimi Q1/F5: the highest-value "name a mutation that survives").
_PRESERVED_COLUMNS = (
    "market_price_cents",
    "predicted_prob",
    "edge_cents",
    "outcome",
    "settled_at",
    "predicted_at",
    "is_backtest",
    "record_only",
    "contract_id",
)

#: The settled-in-population count, SPELLED OUT independently of the script.
#: The fixture's baseline must not be measured with the constant the assertion
#: is testing, or every predicate change moves both sides at once and the test
#: cannot fail. Keep this in sync BY HAND — the divergence is the signal.
_INDEPENDENT_SETTLED_COUNT = (
    "SELECT count(*) FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND strategy = %(strategy)s "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND market_price_cents IS NOT NULL "
    "AND created_at < %(cutover)s "
    "AND settled_at IS NOT NULL"
)

#: The script's settled-count REPORT line, matched by EXACT format string rather
#: than by substring. Two messages in that file both contain "settled row" and
#: "in this population" — the INFO report below and the post-write
#: ``model_performance_series`` WARNING — and the earlier substring needle
#: ``"settled rows in this population"`` distinguished them only by the accident
#: that one says ``rows`` and the other ``row(s)``. Grok read that as a broken
#: assertion in panel round 3; it was live, but "two strings this similar
#: separated by one character" is a readability trap either way. Exact equality
#: also pins the message text itself, so rewording either line reddens here
#: instead of silently detaching the assertion (round 3, A3).
_SETTLED_REPORT_MSG = "  settled rows in this population (series points may exist): %d"

_INSERT = (
    "INSERT INTO alpha_event_ledger ("
    "  prediction_id, model_id, model_version, domain, strategy, contract_id, "
    "  predicted_prob, predicted_at, market_price_cents, is_backtest, created_at, "
    "  settled_at, outcome, side_known"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)"
)


def _restore_suite_baseline(db, pre_stamped: list[str]) -> None:
    """Put the reason stamp back exactly as the suite found it — BOTH directions.

    The fixture teardown's actual mechanism, factored out so it is testable
    rather than merely asserted about — see
    ``test_the_teardown_undo_spares_a_stamp_that_predates_the_suite`` and
    ``test_teardown_re_stamps_an_operator_pass_a_test_body_cleared``.

    ``script.main(["--restore", "--execute"])`` cannot be used for this: it
    matches on ``quarantine_reason`` alone, and this suite's stamp is the same
    string as a real operator's by construction, so it would clear theirs too.

    TWO statements, because the suite moves rows in both directions and clearing
    alone covers only one of them (panel round 3, O1 — Kimi F1 and GLM F1, both
    HIGH, independently, both citing source):

    1. CLEAR the stamp from every row that carries it now and did not carry it
       before. That is what a test body's ``main(["--execute"])`` wrote, which
       is table-global and so reaches rows outside the fixture's own model.
    2. RE-STAMP every row that DID carry it before and is now completely clear.
       Six test bodies call ``main(["--restore", "--execute"])`` — they have to,
       it is the script's real behaviour — and each is table-global and
       reason-scoped, so on a database carrying a genuine operator pass they
       clear that pass too. Statement 1 is blind to this: the rows it would have
       to fix no longer carry the reason it matches on. Only the captured
       ``pre_stamped`` list still knows they existed.

    Step 2 re-stamps ONLY rows that are now completely clear. A ``pre_stamped``
    row that has since acquired a DIFFERENT reason belongs to whatever pass
    wrote it and is left alone.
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


def _stamped_ids(db) -> list[str]:
    """Every prediction_id currently carrying this script's reason stamp."""
    return [
        str(r["prediction_id"])
        for r in db.fetch_all_dicts(
            "SELECT prediction_id FROM alpha_event_ledger WHERE quarantine_reason = %s",
            (script.REASON,),
        )
    ]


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
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'alpha_event_ledger' "
            "AND column_name = 'quarantine_reason'"
        )
        is None
    ):
        pytest.skip("migration 052 not applied on this database — run `sibyl db migrate`")
    return inst


@pytest.fixture
def bystander(db):
    """One in-population row under a DIFFERENT model — the shared DB's stand-in.

    It exists to make the teardown contract testable. Set up BEFORE ``seeded``
    (which depends on it), so pytest tears it down AFTER — and its teardown
    asserts the row came back un-quarantined. Several tests deliberately end with
    the population still flagged, so if ``seeded``'s unconditional restore is
    ever removed this assertion fails: the property "these tests do not leave a
    table-global quarantine behind" stops being a comment and becomes a check.
    """
    model_id = f"__itest_festina_bystander_{uuid.uuid4().hex[:8]}"
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'equities', 1, '/tmp/festina-quarantine-bystander', 'candidate') "
        "ON CONFLICT (model_id) DO NOTHING",
        (model_id,),
    )
    db.execute(
        _INSERT,
        (
            pid,
            model_id,
            1,
            script.DOMAIN,
            script.STRATEGY,
            f"EQ:bystander:{pid[:8]}",
            0.5,
            PREDICTED_AT,
            71,
            False,
            BEFORE,
            SETTLED_AT,
            True,
        ),
    )
    try:
        yield pid
    finally:
        # Read the evidence, then ALWAYS clean up, then assert. An assert placed
        # before the deletes would leak this row on failure; one placed after
        # them without capturing the value first would report a row that no
        # longer exists (panel round 2, Grok LOW / Kimi LOW 3).
        row = db.fetch_one(
            "SELECT COALESCE(quarantined, FALSE), quarantine_reason FROM alpha_event_ledger "
            "WHERE prediction_id = %s::uuid",
            (pid,),
        )
        try:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))
        finally:
            assert row is not None and row[0] is False, (
                "the test left a row outside its own fixture quarantined — teardown did not "
                f"undo this script's table-global pass; observed {row!r}"
            )


@pytest.fixture
def seeded(db, bystander):
    """Seed one isolated model's rows and hand back its ids. Cleans up after.

    TEARDOWN IS TWO-PART, AND THE ORDER MATTERS. The script's writes are
    TABLE-GLOBAL — ``main(["--execute"])`` takes no model scope — while the seed
    rows are namespaced by ``model_id``. Deleting only the seed rows therefore
    does NOT undo the pass: any other equities-slate population row in a shared
    dev DB stays quarantined with this script's reason, and every later
    scoreboard/ledger integration test silently reads a smaller ledger. The
    happy path used to clean up only because each test happened to end with a
    restore; a failed assertion (or ^C) mid-test left the stamp behind (panel
    round 1, Grok #1 / GLM F2 / Kimi F6 — three legs, independently).

    THE UNDO IS SCOPED TO WHAT THIS SUITE CAUSED, not to the reason stamp.
    Round 1 fixed the leak by calling ``main(["--restore", "--execute"])`` here.
    That over-corrected: ``_RESTORE`` matches on ``quarantine_reason`` alone, so
    on any database where an OPERATOR has genuinely run this script, merely
    executing this suite would silently un-quarantine their whole pass — the
    exact failure the script exists to prevent, performed by its own tests
    (panel round 2: Grok HIGH, GLM F1, Kimi MEDIUM 1, DeepSeek, Gemini R4 —
    five legs). Reason-scoping cannot separate this suite's stamp from a real
    one, because they are the same string by construction.

    So the fixture records which rows ALREADY carried the stamp before it ran,
    and teardown reconciles against that snapshot in BOTH directions — clearing
    the stamp from rows outside the set, and putting it BACK on rows inside the
    set that a test body cleared. The seed deletes run in a nested ``finally``
    so a failure in the reconcile cannot leak rows.

    THE SECOND DIRECTION IS NOT DECORATION. Round 2 fixed teardown and this
    docstring then claimed the whole suite was safe. It was not: six test bodies
    call ``script.main(["--restore", "--execute"])`` directly, and that restore
    is table-global and reason-scoped, so on a database carrying a real operator
    pass those calls clear it mid-test. A teardown that only CLEARS cannot undo
    that — after the test body ran, nothing carries the stamp for it to match
    (panel round 3, O1 — the third time in this PR that the defect was the prose
    rather than the code). ``_restore_suite_baseline`` re-stamps the snapshot,
    so the property the sentence above asserts is now one the code performs.

    What is still NOT claimed: this reconciles the reason STAMP, not the whole
    table. Two concurrent runs of this suite against one database remain unsafe,
    because the script's flagging is table-global independently of anything here.
    """
    model_id = f"__itest_festina_{uuid.uuid4().hex[:10]}"
    version = 7
    ids: dict[str, str] = {}

    def _row(key: str, *, strategy: str, price, is_backtest: bool, created_at):
        pid = str(uuid.uuid4())
        ids[key] = pid
        db.execute(
            _INSERT,
            (
                pid,
                model_id,
                version,
                script.DOMAIN,
                strategy,
                f"EQ:{key}:{pid[:8]}",
                0.5,
                PREDICTED_AT,
                price,
                is_backtest,
                created_at,
                SETTLED_AT,
                True,
            ),
        )

    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'equities', %s, '/tmp/festina-quarantine-integ', 'candidate') "
        "ON CONFLICT (model_id) DO NOTHING",
        (model_id, version),
    )
    try:
        # How many rows the script would already flag WITHOUT this fixture. The
        # dry-run assertion is then exact (`== pre_existing + 3`) rather than
        # `>= 3`, which was satisfiable by a COUNT that had lost every predicate
        # (panel round 1, Grok #4 / Kimi Q1b).
        pre_existing = db.fetch_one(
            f"SELECT count(*) FROM alpha_event_ledger WHERE {script._POPULATION} "  # noqa: SLF001
            "AND NOT COALESCE(quarantined, FALSE)",
            script._params(CUTOVER),  # noqa: SLF001
        )[0]
        # Spelled out in full rather than reusing `script._COUNT_SETTLED_IN_POPULATION`.
        # Measuring the baseline with the very constant under test made the
        # assertion self-referential: re-adding the `quarantined` gate to that
        # query (the fail-open its inline comment calls load-bearing) moved both
        # sides of `== pre_existing_settled + 3` and survived the suite (panel
        # round 2, Kimi MEDIUM 2 / Gemini R1).
        pre_existing_settled = db.fetch_one(
            _INDEPENDENT_SETTLED_COUNT,
            script._params(CUTOVER),  # noqa: SLF001
        )[0]
        # Rows that ALREADY carry this script's stamp — a real operator pass, or
        # a leak from an earlier suite. Teardown must not clear these.
        pre_stamped = _stamped_ids(db)
        # IN POPULATION — non-backtest, priced, written before the fix.
        for key in ("pop_a", "pop_b", "pop_c"):
            _row(key, strategy=script.STRATEGY, price=61, is_backtest=False, created_at=BEFORE)
        # OUT — written at/after the cutover, so the fixed resolver produced it.
        _row("post_fix", strategy=script.STRATEGY, price=62, is_backtest=False, created_at=AFTER)
        # OUT — written EXACTLY at the cutover. The bound is `created_at <`, so
        # this row is on the preserved side by one microsecond. Without it, `<`
        # and `<=` are indistinguishable to this suite (panel round 1, DeepSeek
        # Q1 / GLM Q1 — two legs named this same surviving mutation).
        _row(
            "at_cutover", strategy=script.STRATEGY, price=65, is_backtest=False, created_at=CUTOVER
        )
        # OUT — a different strategy in the same domain never used this resolver.
        _row(
            "other_strategy", strategy="directional", price=63, is_backtest=False, created_at=BEFORE
        )
        # OUT — no decision price recorded, so there is no measurement to void.
        _row(
            "null_price", strategy=script.STRATEGY, price=None, is_backtest=False, created_at=BEFORE
        )
        # OUT — backtest rows are already outside every measurement read.
        _row("backtest", strategy=script.STRATEGY, price=64, is_backtest=True, created_at=BEFORE)
        yield {
            "model_id": model_id,
            "version": version,
            "ids": ids,
            "pre_existing": int(pre_existing),
            "pre_existing_settled": int(pre_existing_settled),
        }
    finally:
        try:
            # Reconcile the stamp against the pre-suite snapshot in BOTH
            # directions — table-global, like the writes it undoes. Runs whatever
            # the test did or failed to do. NOT
            # `script.main(["--restore", "--execute"])`: that clears a real
            # operator pass too (see the docstring).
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


def _scoreboard_contracts(db, model_id: str, version: int) -> set[str]:
    """Contract ids the REAL scoreboard read returns for this model."""
    rows = db.fetch_all_dicts(
        _LEDGER_SELECT,
        (model_id, version, script.DOMAIN, _EPOCH_FLOOR, _EPOCH_FLOOR),
    )
    return {str(r["contract_id"]) for r in rows}


def _columns(db, model_id: str) -> dict[str, tuple]:
    """Every measurement column the quarantine must leave untouched.

    ``_flags`` reads only the two columns the pass is allowed to write, so it
    cannot see collateral damage; ``xmin`` only catches a REWRITE on a second
    run, never a wrong ``SET`` on the first.
    """
    cols = ", ".join(_PRESERVED_COLUMNS)
    rows = db.fetch_all_dicts(
        f"SELECT prediction_id, {cols} FROM alpha_event_ledger WHERE model_id = %s",
        (model_id,),
    )
    return {str(r["prediction_id"]): tuple(r[c] for c in _PRESERVED_COLUMNS) for r in rows}


def _xmins(db, model_id: str) -> dict[str, str]:
    """Per-row xmin — the transaction that last WROTE each row version.

    An UPDATE always produces a new row version with a new xmin, even when every
    column it sets already holds that value. This is what makes "a re-run flags
    nothing new" a real assertion rather than a tautology: comparing column
    values alone cannot tell a skipped row from a re-written one.
    """
    rows = db.fetch_all_dicts(
        "SELECT prediction_id, xmin::text AS xmin FROM alpha_event_ledger WHERE model_id = %s",
        (model_id,),
    )
    return {str(r["prediction_id"]): str(r["xmin"]) for r in rows}


def test_quarantine_excludes_from_scoreboard_and_restore_readmits(db, seeded, caplog):
    model_id, version, ids = seeded["model_id"], seeded["version"], seeded["ids"]

    def cid(key: str) -> str:
        return f"EQ:{key}:{ids[key][:8]}"

    in_population = {ids["pop_a"], ids["pop_b"], ids["pop_c"]}
    # The backtest row is filtered by the scoreboard's own is_backtest clause, so
    # it is not expected here either before or after.
    visible_before = {
        cid(k)
        for k in (
            "pop_a",
            "pop_b",
            "pop_c",
            "post_fix",
            "at_cutover",
            "other_strategy",
            "null_price",
        )
    }
    assert _scoreboard_contracts(db, model_id, version) == visible_before
    columns_before = _columns(db, model_id)

    # ── DRY-RUN is the default and must write nothing ────────────────────────
    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main([]) == 0
    assert all(not q for q, _ in _flags(db, model_id).values()), "dry-run flagged rows"
    reported = [r for r in caplog.records if str(r.msg).startswith("  TO FLAG:")]
    assert len(reported) == 1
    dry_run_count = int(reported[0].args[0])
    # EXACT, not `>=`: the count the operator approves must describe this
    # fixture's three rows plus whatever the database already held, and nothing
    # else. A COUNT that had silently lost a predicate would fail here.
    assert dry_run_count == seeded["pre_existing"] + len(in_population)
    # The one way this pass can UNDER-quarantine is a cutover earlier than gmk's
    # actual deploy, leaving contaminated rows in measurement. That has to be a
    # loud line, not an absence: the `post_fix` row exists, so the warning fires.
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("deploy" in w for w in warned), (
        "rows sit at/after the cutover and nothing warned about them"
    )
    # ...and the OVER-inclusive warning must stay SILENT here. The default
    # cutover IS `FIX_MERGED_AT`, so `cutover > _MERGE_INSTANT` is false by one
    # boundary. Every other warning assertion in this file is a presence check,
    # which `>=` would satisfy just as well while making the recommended default
    # run warn every time (panel round 2, Grok MEDIUM / Kimi LOW 4).
    assert not any("LATER than the merge" in w for w in warned), (
        "the default cutover IS the merge instant — the over-inclusive warning must not fire"
    )

    # The settled count is MEASURED each run, not quoted from a dated note. Every
    # seeded in-population row carries `settled_at`, so the warning that the
    # no-purge rationale has lapsed must fire and must name the right number.
    settled_line = [r for r in caplog.records if str(r.msg) == _SETTLED_REPORT_MSG]
    assert len(settled_line) == 1
    dry_run_settled = int(settled_line[0].args[0])
    assert dry_run_settled == seeded["pre_existing_settled"] + len(in_population)
    assert any("no longer holds" in w for w in warned), (
        "settled rows in the population and nothing warned that the no-purge rationale lapsed"
    )

    # ── EXECUTE ──────────────────────────────────────────────────────────────
    assert script.main(["--execute"]) == 0
    flags = _flags(db, model_id)
    for pid, (quarantined, reason) in flags.items():
        if pid in in_population:
            assert quarantined, "an in-population row was not flagged"
            assert reason == script.REASON
        else:
            assert not quarantined, "a row outside the population was flagged"
            assert reason is None

    assert sum(1 for q, _ in flags.values() if q) == len(in_population)

    # NOT ONE measurement column moved. The pass is only allowed to write the two
    # columns `_flags` reads; anything else it touched would make the quarantine
    # irreversible in substance while `--restore` still reported success.
    assert _columns(db, model_id) == columns_before, "the flag pass changed a measurement column"

    # The flagged rows are GONE from the real scoreboard read; every control row
    # is still there.
    after_flag = _scoreboard_contracts(db, model_id, version)
    assert after_flag == {
        cid(k) for k in ("post_fix", "at_cutover", "other_strategy", "null_price")
    }

    # ── RE-RUN flags nothing new, and does not even rewrite the flagged rows ──
    before_rerun = _xmins(db, model_id)
    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main(["--execute"]) == 0
    assert _xmins(db, model_id) == before_rerun, "a re-run rewrote rows it had already flagged"
    assert _flags(db, model_id) == flags

    # The settled count is measured over the POPULATION and is deliberately NOT
    # gated on `quarantined` — a row flagged today may have produced a series
    # point yesterday, which is the case the operator must still see. The three
    # seeded rows are now flagged AND settled, so the count must be unchanged
    # from the dry-run. Gate that query on `quarantined` and this drops by three:
    # this pins the semantics with data instead of by quoting the constant
    # (panel round 2, Kimi MEDIUM 2 / Gemini R1).
    #
    # Compared against the DRY RUN'S OWN captured number, not against a
    # recomputation of the same expression. Both sides used to be pinned to
    # `pre_existing_settled + 3`, which made the comparison transitive rather
    # than direct: the SYMMETRIC mutation — gating the query on
    # `quarantined = TRUE` — logs exactly `len(in_population)` on the re-run and
    # satisfied that expression on any database where `pre_existing_settled` is
    # 0, which is the normal state of a clean dev DB (panel round 3, A2 — Kimi
    # F3, GLM Q10, Grok Q10). Anchoring to `dry_run_settled` makes the before/
    # after comparison the assertion, which is what the property actually is.
    rerun_settled = [r for r in caplog.records if str(r.msg) == _SETTLED_REPORT_MSG]
    assert len(rerun_settled) == 1
    assert int(rerun_settled[0].args[0]) == dry_run_settled, (
        "the settled count changed once the rows were flagged — it must not be gated on "
        "`quarantined`, or a flagged row's existing series points become invisible"
    )

    # ── RESTORE re-admits them; the rows were readable throughout ────────────
    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q and r is None for q, r in _flags(db, model_id).values())
    assert _scoreboard_contracts(db, model_id, version) == visible_before
    assert _columns(db, model_id) == columns_before, "the restore pass changed a measurement column"


def test_another_passes_quarantine_is_not_restamped_or_restored(db, seeded):
    """A row already quarantined by a different pass keeps ITS provenance."""
    model_id, ids = seeded["model_id"], seeded["ids"]
    foreign_reason = "predicted_at>=game_start (MLB lookahead, migration 052)"
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s::uuid",
        (foreign_reason, ids["pop_a"]),
    )

    assert script.main(["--execute"]) == 0
    flags = _flags(db, model_id)
    # Not re-stamped: the earlier pass's reason survives, so the record of WHY
    # that row left measurement is not overwritten by this one.
    assert flags[ids["pop_a"]] == (True, foreign_reason)
    assert flags[ids["pop_b"]] == (True, script.REASON)

    # Not restored either: --restore matches on this script's reason alone, so it
    # cannot silently re-admit a row some other pass excluded.
    assert script.main(["--restore", "--execute"]) == 0
    flags = _flags(db, model_id)
    assert flags[ids["pop_a"]] == (True, foreign_reason)
    assert flags[ids["pop_b"]] == (False, None)


def test_cutover_override_moves_the_boundary(db, seeded, caplog):
    """The post-fix row is only safe because of the cutover, not by accident."""
    model_id, ids = seeded["model_id"], seeded["ids"]
    later = (AFTER + timedelta(hours=1)).isoformat()

    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main(["--execute", "--cutover", later]) == 0
    # The OVER-inclusive direction has to warn too. Before panel round 1 only the
    # under-inclusive one did, while the docstring claimed "neither is silent".
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("LATER than the merge" in w for w in warned), (
        "a cutover past the merge flagged post-fix rows and nothing warned"
    )
    flags = _flags(db, model_id)
    # With the boundary moved past it, the previously-preserved row IS in the
    # population — proving the default run spared it by the time bound rather
    # than by some other clause doing the work.
    assert flags[ids["post_fix"]] == (True, script.REASON)
    # Still out: strategy, price and is_backtest exclusions do not move with it.
    assert flags[ids["other_strategy"]] == (False, None)
    assert flags[ids["null_price"]] == (False, None)
    assert flags[ids["backtest"]] == (False, None)

    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q for q, _ in _flags(db, model_id).values())


def test_a_scan_that_describes_a_different_set_than_the_write_is_loud(
    db, seeded, caplog, monkeypatch
):
    """The approval model is "the operator reads a count, then runs the write".

    The scan and the write are separate statements on separate connections, so
    they CAN describe different row sets. That divergence used to be an INFO
    line nobody checked. Induced here the honest way — by giving the scan a
    predicate the write does not share, which is exactly what a concurrent
    change looks like from inside one invocation.
    """
    model_id = seeded["model_id"]
    assert script.main(["--execute"]) == 0  # everything in-population now flagged

    # A scan that has lost the idempotency guard: it counts rows the write will
    # correctly skip. Same shape as "the population changed under us".
    monkeypatch.setattr(
        script,
        "_COUNT_TO_FLAG",
        "SELECT count(*) AS n, min(created_at), max(created_at) FROM alpha_event_ledger "
        f"WHERE {script._POPULATION}",  # noqa: SLF001
    )
    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main(["--execute"]) == 0
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(w.startswith("MISMATCH:") for w in warned), (
        "the scan counted rows the write did not flag and nothing said so"
    )
    # And the rows themselves are untouched — the warning reports, it does not repair.
    assert all(
        r == script.REASON
        for pid, (_q, r) in _flags(db, model_id).items()
        if pid in {seeded["ids"][k] for k in ("pop_a", "pop_b", "pop_c")}
    )


def test_a_restore_scan_that_describes_a_different_set_than_the_write_is_loud(
    db, seeded, caplog, monkeypatch
):
    """The restore path has the same scan/write split as the flag path.

    ``restored != n`` was added alongside the flag-path mismatch warning, but
    nothing asserted it — deleting or inverting it survived the whole suite
    (panel round 2, Grok LOW / Kimi LOW 1). Induced the same honest way as its
    sibling: a scan with a predicate the write does not share.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    assert script.main(["--execute"]) == 0

    # A row quarantined by a DIFFERENT pass. The broadened scan below counts it;
    # `_RESTORE` is reason-scoped and correctly refuses to touch it — so the scan
    # and the write genuinely describe different sets, which is the condition the
    # warning exists to report.
    foreign_reason = "predicted_at>=game_start (MLB lookahead, migration 052)"
    db.execute(
        "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
        "WHERE prediction_id = %s::uuid",
        (foreign_reason, ids["post_fix"]),
    )
    monkeypatch.setattr(
        script,
        "_COUNT_RESTORABLE",
        "SELECT count(*) AS n FROM alpha_event_ledger WHERE quarantine_reason IS NOT NULL",
    )
    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main(["--restore", "--execute"]) == 0
    warned = [r.msg % r.args for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(w.startswith("restore: scan counted") for w in warned), (
        "the restore scan counted rows the write did not un-flag and nothing said so"
    )
    # The warning reports; it does not repair. The other pass's row is still out.
    assert _flags(db, model_id)[ids["post_fix"]] == (True, foreign_reason)


def test_the_cutover_bound_is_exclusive_at_the_boundary(db, seeded):
    """A row written at EXACTLY the cutover is on the preserved side.

    `created_at < cutover`, not `<=`. Without a row sitting on the boundary the
    two are indistinguishable to every other test in this file, and the docstring
    that calls the cutover "the EARLIEST instant a corrected row can exist"
    depends on which one it is.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    assert script.main(["--execute"]) == 0
    flags = _flags(db, model_id)
    assert flags[ids["at_cutover"]] == (False, None), "a row AT the cutover was flagged"
    assert flags[ids["pop_a"]] == (True, script.REASON)

    # Move the boundary one microsecond past it and it IS in the population —
    # so the assertion above is about the `<` and not about some other clause.
    assert script.main(["--restore", "--execute"]) == 0
    later = (CUTOVER + timedelta(microseconds=1)).isoformat()
    assert script.main(["--execute", "--cutover", later]) == 0
    assert _flags(db, model_id)[ids["at_cutover"]] == (True, script.REASON)


def test_naive_cutover_is_refused_before_touching_the_database(db, seeded, monkeypatch):
    """Refused at parse time — before a connection is ever opened.

    The row-state assertion alone does not test this test's name: a script that
    connected, counted, and only then refused would leave the same zero rows
    changed. So `from_env` is made to raise; if the refusal did not precede it,
    `main()` would propagate that error instead of returning 2.
    """
    model_id = seeded["model_id"]

    import sibyl.db as _sibyl_db

    def _explode(*_a, **_k):
        raise AssertionError("from_env() reached — the naive cutover was not refused first")

    monkeypatch.setattr(_sibyl_db.SibylDatabase, "from_env", staticmethod(_explode))

    assert script.main(["--execute", "--cutover", "2026-09-11T12:41:56"]) == 2

    monkeypatch.undo()
    assert all(not q for q, _ in _flags(db, model_id).values())


def test_the_teardown_undo_spares_a_stamp_that_predates_the_suite(db):
    """The fixture teardown's mechanism, tested directly rather than asserted about.

    Round 1 closed a real leak (a failed test left this script's table-global
    stamp on a shared DB) by making teardown call
    ``main(["--restore", "--execute"])``. Round 2's highest-agreement finding was
    that the cure is worse: ``_RESTORE`` matches on ``quarantine_reason`` alone,
    and the suite's stamp is the same string as a real operator's, so merely
    RUNNING this suite would un-quarantine an operator's whole 1,816-row pass —
    the exact failure the script exists to prevent, performed by its own tests.

    This test is what distinguishes the two mechanisms: under the round-1
    teardown the operator row below comes back un-quarantined and the last
    assertion fails.

    EVERY mutating statement sits inside the ``try`` and the deletes are NESTED
    under the reconcile. Round 3 (five legs: Grok HIGH, Kimi F2, GLM #2,
    DeepSeek Q7, Gemini Q7) caught the previous shape doing the opposite of what
    it was written to validate: the inserts and the operator stamp ran before the
    ``try``, so a failure in any of them leaked a stamped row, and the ``finally``
    was sequential, so a raise inside the reconcile skipped the deletes entirely.
    """
    model_id = f"__itest_festina_teardown_{uuid.uuid4().hex[:8]}"
    operator_pid, suite_pid = str(uuid.uuid4()), str(uuid.uuid4())

    # READ-ONLY, and therefore safe outside the `try`: whatever stamp this
    # database already carried before the test wrote anything. It is also the
    # conservative value for `finally` if the setup below raises part-way — the
    # reconcile then restores the database to this, its true prior state.
    pre_stamped = _stamped_ids(db)

    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'equities', 1, '/tmp/festina-quarantine-teardown', 'candidate') "
            "ON CONFLICT (model_id) DO NOTHING",
            (model_id,),
        )
        for pid in (operator_pid, suite_pid):
            db.execute(
                _INSERT,
                (
                    pid, model_id, 1, script.DOMAIN, script.STRATEGY, f"EQ:teardown:{pid[:8]}",
                    0.5, PREDICTED_AT, 66, False, BEFORE, SETTLED_AT, True,
                ),
            )  # fmt: skip
        # The operator's pass — standing in for a real one already on disk.
        db.execute(
            "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
            "WHERE prediction_id = %s::uuid",
            (script.REASON, operator_pid),
        )
        pre_stamped = _stamped_ids(db)
        assert operator_pid in pre_stamped

        # The suite runs the script's table-global pass, stamping `suite_pid`.
        assert script.main(["--execute"]) == 0
        assert _flags(db, model_id)[suite_pid] == (True, script.REASON)

        # Teardown undoes exactly that, and nothing else.
        _restore_suite_baseline(db, pre_stamped)
        flags = _flags(db, model_id)
        assert flags[suite_pid] == (False, None), "teardown left the suite's own stamp behind"
        assert flags[operator_pid] == (True, script.REASON), (
            "teardown cleared a quarantine that predates the suite — an operator's pass "
            "must survive a test run"
        )
    finally:
        try:
            _restore_suite_baseline(db, pre_stamped)
        finally:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def test_the_teardown_reconcile_is_scoped_to_THIS_scripts_reason(db):
    """Neither statement may touch a row belonging to another quarantine pass.

    Two mutations survived the round-4 suite, both fail-open, both verified by
    running them (panel round 4: Kimi Q2, DeepSeek Q2):

    * drop ``quarantine_reason = %s`` from the CLEAR — every festina fixture
      teardown then un-quarantines the MLB lookahead pass's 709 rows on gmk and
      re-admits them to every scoreboard read, silently and permanently;
    * drop ``AND quarantine_reason IS NULL`` from the RE-STAMP — a ``pre_stamped``
      row that has since acquired a DIFFERENT reason gets this script's reason
      written over it, so this script's ``--restore`` would later clear a pass it
      does not own.

    Both were invisible because no festina test seeded a row carrying a foreign
    reason. This one does, in both positions.
    """
    model_id = f"__itest_festina_scope_{uuid.uuid4().hex[:8]}"
    foreign_pid, adopted_pid = str(uuid.uuid4()), str(uuid.uuid4())
    half_cleared_pid = str(uuid.uuid4())
    foreign_reason = "predicted_at>=game_start (MLB lookahead, migration 052)"

    pre_stamped = _stamped_ids(db)

    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'equities', 1, '/tmp/festina-quarantine-scope', 'candidate') "
            "ON CONFLICT (model_id) DO NOTHING",
            (model_id,),
        )
        for i, pid in enumerate((foreign_pid, adopted_pid, half_cleared_pid)):
            db.execute(
                _INSERT,
                (
                    pid, model_id, 1, script.DOMAIN, script.STRATEGY, f"EQ:scope:{pid[:8]}",
                    0.5, PREDICTED_AT + timedelta(minutes=i), 68, False, BEFORE,
                    SETTLED_AT, True,
                ),
            )  # fmt: skip
        # Both carry THIS script's stamp when the snapshot is taken...
        for pid in (adopted_pid, half_cleared_pid):
            db.execute(
                "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
                "WHERE prediction_id = %s::uuid",
                (script.REASON, pid),
            )
        pre_stamped = _stamped_ids(db)
        assert adopted_pid in pre_stamped
        assert half_cleared_pid in pre_stamped

        # ...and then a DIFFERENT pass takes it over, while `foreign_pid` has
        # belonged to that other pass all along and is not in the snapshot.
        for pid in (foreign_pid, adopted_pid):
            db.execute(
                "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
                "WHERE prediction_id = %s::uuid",
                (foreign_reason, pid),
            )
        # `half_cleared_pid` is left in the INCONSISTENT state the re-stamp's
        # `quarantine_reason IS NULL` clause exists for: not quarantined, but
        # still carrying a foreign reason. No code path in this repo produces it
        # — `_RESTORE` always clears both columns together — so it is reachable
        # only by a partial manual edit, which is exactly the case the script's
        # own mismatch warnings contemplate ("another pass, or a manual edit?").
        # Without this row, `AND quarantine_reason IS NULL` is redundant with
        # `AND NOT COALESCE(quarantined, FALSE)` and dropping it survives the
        # suite (panel round 4, DeepSeek Q2 — verified by running it).
        db.execute(
            "UPDATE alpha_event_ledger SET quarantined = FALSE, quarantine_reason = %s "
            "WHERE prediction_id = %s::uuid",
            (foreign_reason, half_cleared_pid),
        )

        _restore_suite_baseline(db, pre_stamped)

        flags = _flags(db, model_id)
        assert flags[foreign_pid] == (True, foreign_reason), (
            "the teardown CLEAR is not scoped to this script's reason — it un-quarantined "
            "a row belonging to another pass"
        )
        assert flags[adopted_pid] == (True, foreign_reason), (
            "the teardown RE-STAMP overwrote a provenance it does not own — a pre_stamped "
            "row that another pass has since taken over must be left alone"
        )
        assert flags[half_cleared_pid] == (False, foreign_reason), (
            "the teardown RE-STAMP adopted a row carrying another pass's reason — the "
            "`quarantine_reason IS NULL` clause is what keeps `NOT COALESCE(quarantined, "
            "FALSE)` from being the only guard"
        )
    finally:
        try:
            _restore_suite_baseline(db, pre_stamped)
        finally:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def test_teardown_re_stamps_an_operator_pass_a_test_body_cleared(db):
    """A test body's own ``--restore --execute`` must not survive the suite either.

    This is panel round 3's blocker (O1), turned into an executable property.
    Clearing alone is not enough: six test bodies in this file call
    ``script.main(["--restore", "--execute"])``, which is table-global and
    reason-scoped, so on a database carrying a genuine operator pass they clear
    that pass as a side effect. A teardown that only CLEARS cannot see the
    damage, because after the restore nothing carries the reason it matches on.

    So the fixture's snapshot has to be replayed in the other direction. Drop the
    re-stamp statement from ``_restore_suite_baseline`` and the final assertion
    here goes red while every other test in the file stays green.
    """
    model_id = f"__itest_festina_restamp_{uuid.uuid4().hex[:8]}"
    # TWO rows, not one. A real operator pass is 1,816 rows; with a single seeded
    # row `= ANY(...)` and a one-id match are indistinguishable, so a re-stamp
    # that only ever repairs the first id would pass (panel round 4, GLM Issue 3).
    operator_pids = [str(uuid.uuid4()), str(uuid.uuid4())]

    pre_stamped = _stamped_ids(db)

    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'equities', 1, '/tmp/festina-quarantine-restamp', 'candidate') "
            "ON CONFLICT (model_id) DO NOTHING",
            (model_id,),
        )
        for i, operator_pid in enumerate(operator_pids):
            db.execute(
                _INSERT,
                (
                    operator_pid, model_id, 1, script.DOMAIN, script.STRATEGY,
                    f"EQ:restamp:{operator_pid[:8]}",
                    0.5, PREDICTED_AT + timedelta(minutes=i), 67, False, BEFORE,
                    SETTLED_AT, True,
                ),
            )  # fmt: skip
            db.execute(
                "UPDATE alpha_event_ledger SET quarantined = TRUE, quarantine_reason = %s "
                "WHERE prediction_id = %s::uuid",
                (script.REASON, operator_pid),
            )
        pre_stamped = _stamped_ids(db)
        assert all(pid in pre_stamped for pid in operator_pids)

        # What six test bodies in this file do. It is the script's real behaviour
        # and has to be exercised — and it clears the operator's rows.
        assert script.main(["--restore", "--execute"]) == 0
        flags = _flags(db, model_id)
        assert all(flags[pid] == (False, None) for pid in operator_pids), (
            "the premise of this test is that a table-global restore DOES clear an "
            "operator row; if that stopped being true, this test proves nothing"
        )

        # Teardown puts them ALL back.
        _restore_suite_baseline(db, pre_stamped)
        flags = _flags(db, model_id)
        assert all(flags[pid] == (True, script.REASON) for pid in operator_pids), (
            "a test body's table-global --restore cleared an operator's pass and teardown "
            f"did not put every row back — observed {[flags[p] for p in operator_pids]!r}"
        )
    finally:
        try:
            _restore_suite_baseline(db, pre_stamped)
        finally:
            db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def test_restore_without_execute_re_admits_nothing(db, seeded):
    """``--restore`` alone reports; it must not silently undo the quarantine.

    The asymmetric risk: a flag that fails to apply is visible in the next
    dry-run's count, but a restore that applies when the operator only asked for
    a report puts 1,816 contaminated rows back into measurement and says nothing
    a reader would distinguish from the report they wanted.
    """
    model_id, ids = seeded["model_id"], seeded["ids"]
    assert script.main(["--execute"]) == 0
    flagged = _flags(db, model_id)
    assert flagged[ids["pop_a"]] == (True, script.REASON)

    assert script.main(["--restore"]) == 0
    assert _flags(db, model_id) == flagged, "a dry-run restore re-admitted rows"

    # And the paired positive: with --execute it really does clear them, so the
    # assertion above is about the missing flag rather than a restore that never
    # works at all.
    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q and r is None for q, r in _flags(db, model_id).values())
