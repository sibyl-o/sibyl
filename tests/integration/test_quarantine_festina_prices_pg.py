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

#: Every seeded row settles here, comfortably after ``_EPOCH_FLOOR`` and before
#: the cutoff the scoreboard read is given, so settlement/epoch filtering never
#: confounds the quarantine assertion.
SETTLED_AT = datetime(2026, 9, 1, 20, 0, tzinfo=UTC)
PREDICTED_AT = datetime(2026, 8, 20, 14, 0, tzinfo=UTC)

_INSERT = (
    "INSERT INTO alpha_event_ledger ("
    "  prediction_id, model_id, model_version, domain, strategy, contract_id, "
    "  predicted_prob, predicted_at, market_price_cents, is_backtest, created_at, "
    "  settled_at, outcome, side_known"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)"
)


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
def seeded(db):
    """Seed one isolated model's rows and hand back its ids. Cleans up after."""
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
        # IN POPULATION — non-backtest, priced, written before the fix.
        for key in ("pop_a", "pop_b", "pop_c"):
            _row(key, strategy=script.STRATEGY, price=61, is_backtest=False, created_at=BEFORE)
        # OUT — written at/after the cutover, so the fixed resolver produced it.
        _row("post_fix", strategy=script.STRATEGY, price=62, is_backtest=False, created_at=AFTER)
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
        yield {"model_id": model_id, "version": version, "ids": ids}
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
        cid(k) for k in ("pop_a", "pop_b", "pop_c", "post_fix", "other_strategy", "null_price")
    }
    assert _scoreboard_contracts(db, model_id, version) == visible_before

    # ── DRY-RUN is the default and must write nothing ────────────────────────
    with caplog.at_level(logging.INFO, logger="quarantine_festina_prices"):
        caplog.clear()
        assert script.main([]) == 0
    assert all(not q for q, _ in _flags(db, model_id).values()), "dry-run flagged rows"
    reported = [r for r in caplog.records if str(r.msg).startswith("  TO FLAG:")]
    assert len(reported) == 1
    dry_run_count = int(reported[0].args[0])
    # The one way this pass can UNDER-quarantine is a cutover earlier than gmk's
    # actual deploy, leaving contaminated rows in measurement. That has to be a
    # loud line, not an absence: the `post_fix` row exists, so the warning fires.
    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warned, "rows sit at/after the cutover and nothing warned about them"
    assert "deploy" in (warned[0].msg % warned[0].args)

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

    # The count the operator approved in the dry-run is the count that was
    # written — the report and the write cannot describe different row sets.
    assert dry_run_count >= len(in_population)
    assert sum(1 for q, _ in flags.values() if q) == len(in_population)

    # The flagged rows are GONE from the real scoreboard read; every control row
    # is still there.
    after_flag = _scoreboard_contracts(db, model_id, version)
    assert after_flag == {cid(k) for k in ("post_fix", "other_strategy", "null_price")}

    # ── RE-RUN flags nothing new, and does not even rewrite the flagged rows ──
    before_rerun = _xmins(db, model_id)
    assert script.main(["--execute"]) == 0
    assert _xmins(db, model_id) == before_rerun, "a re-run rewrote rows it had already flagged"
    assert _flags(db, model_id) == flags

    # ── RESTORE re-admits them; the rows were readable throughout ────────────
    assert script.main(["--restore", "--execute"]) == 0
    assert all(not q and r is None for q, r in _flags(db, model_id).values())
    assert _scoreboard_contracts(db, model_id, version) == visible_before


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


def test_cutover_override_moves_the_boundary(db, seeded):
    """The post-fix row is only safe because of the cutover, not by accident."""
    model_id, ids = seeded["model_id"], seeded["ids"]
    later = (AFTER + timedelta(hours=1)).isoformat()

    assert script.main(["--execute", "--cutover", later]) == 0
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


def test_naive_cutover_is_refused_before_touching_the_database(db, seeded):
    model_id = seeded["model_id"]
    assert script.main(["--execute", "--cutover", "2026-09-11T12:41:56"]) == 2
    assert all(not q for q, _ in _flags(db, model_id).values())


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
