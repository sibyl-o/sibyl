"""`remediate_weather_from_venue.py` mass-UPDATEs the ledger, and had no tests.

The 7-leg panel on #2291 (2026-09-18) put it exactly: "the parser is well-guarded, the
script that mass-UPDATEs the ledger is guarded by nothing but rowcounts". It then listed
the mutations that survive, and each one below is a test:

    delete the `LIKE` line from `_UNQUARANTINE_SQL`   un-quarantines rows this script does
                                                      not own (the 166 pre-existing
                                                      `weather_settle:*` rows). `unq +=
                                                      cur.rowcount` accepts any count, so
                                                      nothing catches it.
    `d.http_status = 404` -> `>= 400` / `IS NOT NULL` quarantines rows the venue merely
                                                      failed to serve, not rows it says
                                                      are gone.
    drop `AND d.attachment = 'confirmed'` from        reads a determination fetched for a
    `_USABLE`                                         DIFFERENT contract as this one's.

These run against the REAL SQL, because a fake database that ignores the query text
cannot fail any of them — the whole point is the predicates.

SAFETY. This suite writes. Production is gmk, so the fixture requires a LOCAL target and
gmk is therefore out of reach by construction; locally it additionally requires a `*_test`
database name, and CI's disposable service container is admitted by the CI flag. Pointed
at the dev database it refuses. Every ledger row it creates carries a per-test
`KXTEST<hex>` contract prefix and is deleted afterwards.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "remediate_weather_from_venue.py"
DOMAIN = "weather"
SETTLED_AT = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


def _mod() -> Any:
    name = "remediate_weather_from_venue"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def db() -> Any:
    """A disposable local database, or the suite skips.

    `main(["--apply"])` UPDATEs `alpha_event_ledger` for EVERY weather row in whatever
    database it is pointed at. Production is gmk and a dev box also carries a dev
    database, so the identity is checked here rather than trusted — see the conditions
    below. Run it with, e.g., `DB_NAME=sibyl_mac_test uv run pytest -m integration ...`.
    """
    from sibyl.db import SibylDatabase

    try:
        database = SibylDatabase.from_env()
        config = database.config
        database.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — any failure means "no database here"
        pytest.skip(f"no database available: {type(exc).__name__}: {exc}")

    host = str(getattr(config, "host", "")).lower()
    name = str(getattr(config, "dbname", ""))
    # Two conditions, and the FIRST is the one that matters: the target must be local, so
    # gmk — remote, and the only machine holding the real ledger — is out of reach here by
    # construction. Local alone is not enough, because a dev box also carries a dev
    # database, so a developer run additionally needs a `*_test` name. CI's integration job
    # is a throwaway service container (`DB_NAME: sibyl` on localhost, `alembic upgrade
    # heads`), so it is admitted by the CI flag rather than by its name — otherwise this
    # suite would skip in CI and pin nothing where it matters most.
    local = host in {"localhost", "127.0.0.1", "::1"}
    disposable = name.endswith("_test") or os.environ.get("CI", "").lower() == "true"
    if not (local and disposable):
        pytest.skip(
            f"refusing to write to {host}:{getattr(config, 'port', '?')}/{name} — "
            "this suite UPDATEs the ledger; it runs only against a local *_test database "
            "(or CI's disposable service container)"
        )
    if database.fetch_one("SELECT to_regclass('public.venue_determination')")[0] is None:
        pytest.skip(f"{name} is not migrated: venue_determination is missing (needs 069)")
    yield database


@pytest.fixture
def seeded(db: Any) -> Any:
    """Row factories scoped to one test, cleaned up afterwards."""
    prefix = f"KXTEST{uuid.uuid4().hex[:8].upper()}"
    # `alpha_event_ledger.model_id` is a FK into `model_registry`; other integration
    # tests register a `__itest_*` row of their own and drop it, so this does the same.
    model_id = f"__itest_wxremed_{uuid.uuid4().hex[:10]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, %s, 1, '/dev/null', 'candidate')",
        (model_id, DOMAIN),
    )

    class Seed:
        prefix = ""

        def ledger(
            self,
            suffix: str,
            *,
            outcome: bool,
            quarantined: bool = False,
            quarantine_reason: str | None = None,
        ) -> tuple[str, str]:
            prediction_id = str(uuid.uuid4())
            contract_id = f"{prefix}-{suffix}"
            db.execute(
                """
                INSERT INTO alpha_event_ledger
                    (prediction_id, model_id, model_version, domain, contract_id,
                     predicted_prob, predicted_at, settled_at, outcome,
                     quarantined, quarantine_reason, is_backtest)
                VALUES (%s, %s, 1, %s, %s, 0.5, %s, %s, %s, %s, %s, FALSE)
                """,
                (
                    prediction_id,
                    model_id,
                    DOMAIN,
                    contract_id,
                    SETTLED_AT - timedelta(days=1),
                    SETTLED_AT,
                    outcome,
                    quarantined,
                    quarantine_reason,
                ),
            )
            return prediction_id, contract_id

        def determination(
            self,
            contract_id: str,
            *,
            venue_result: str | None = "yes",
            attachment: str = "confirmed",  # the only other legal value is "unverifiable"
            http_status: int = 200,
            fetch_error: str | None = None,
            venue_status: str = "finalized",
        ) -> None:
            db.execute(
                """
                INSERT INTO venue_determination
                    (determination_id, venue_ticker, requested_ticker, domain, venue,
                     venue_result, venue_status, fetched_at, http_status, fetch_error,
                     attachment, source_url)
                VALUES (%s, %s, %s, %s, 'kalshi', %s, %s, %s, %s, %s, %s,
                        'https://example.invalid')
                """,
                (
                    str(uuid.uuid4()),
                    contract_id,
                    contract_id,
                    DOMAIN,
                    venue_result,
                    venue_status,
                    SETTLED_AT,
                    http_status,
                    fetch_error,
                    attachment,
                ),
            )

        def row(self, prediction_id: str) -> dict[str, Any]:
            rows = db.fetch_all_dicts(
                "SELECT outcome, quarantined, quarantine_reason, settle_reason "
                "FROM alpha_event_ledger WHERE prediction_id = %s",
                (prediction_id,),
            )
            assert rows, f"seeded row {prediction_id} vanished"
            return rows[0]

    seed = Seed()
    seed.prefix = prefix
    try:
        yield seed
    finally:
        # `venue_determination` is APPEND-ONLY: a trigger refuses DELETE ("ADR-031 §1.0").
        # That guarantee is the point of the table, so the rows seeded here are left in
        # place rather than the trigger disabled. Each test uses a unique contract prefix,
        # so they cannot collide with a later run.
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id LIKE %s", (f"{prefix}%",))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def _run(*argv: str) -> int:
    return int(_mod().main(list(argv)))


# --- the correction itself -------------------------------------------------------------


def test_a_disagreeing_outcome_is_corrected_from_the_venue(seeded: Any) -> None:
    """The script's whole purpose: the venue settled YES, our ledger says NO."""
    prediction_id, contract_id = seeded.ledger("CORRECT", outcome=False)
    seeded.determination(contract_id, venue_result="yes")

    assert _run("--apply") == 0
    row = seeded.row(prediction_id)
    assert row["outcome"] is True, row
    assert row["settle_reason"] == "venue_determination", row


def test_a_dry_run_changes_nothing(seeded: Any) -> None:
    """The control: the same disagreement, no `--apply`, no write."""
    prediction_id, contract_id = seeded.ledger("DRYRUN", outcome=False)
    seeded.determination(contract_id, venue_result="yes")

    _run()
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, row
    assert row["settle_reason"] is None, row


# --- the mutations the panel said survive ----------------------------------------------


def test_a_quarantine_this_script_does_not_own_is_left_alone(seeded: Any) -> None:
    """`_UNQUARANTINE_SQL` is scoped by `quarantine_reason LIKE` to the two reasons this
    script writes. Delete that line and it releases rows quarantined by the SETTLER for a
    different, still-true reason — in production, 166 `weather_settle:iem_delta_gt_3f`
    rows the run report claims were "correctly untouched". `unq += cur.rowcount` accepts
    any count, so only this test notices.
    """
    foreign_reason = "weather_settle:iem_delta_gt_3f"
    prediction_id, contract_id = seeded.ledger(
        "FOREIGN", outcome=True, quarantined=True, quarantine_reason=foreign_reason
    )
    seeded.determination(contract_id, venue_result="yes")  # usable, and it AGREES

    assert _run("--apply") == 0
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released a quarantine this script does not own: {row}"
    assert row["quarantine_reason"] == foreign_reason, row


def test_a_quarantine_this_script_owns_is_released(seeded: Any) -> None:
    """The other half: without it, scoping the LIKE to nothing would also pass."""
    prediction_id, contract_id = seeded.ledger(
        "OWNED",
        outcome=True,
        quarantined=True,
        quarantine_reason="weather geometry unverifiable: strike_type absent",
    )
    seeded.determination(contract_id, venue_result="yes")

    assert _run("--apply") == 0
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"kept a quarantine the venue just resolved: {row}"
    assert row["quarantine_reason"] is None, row


def test_an_unverifiable_attachment_is_not_usable(seeded: Any) -> None:
    """`_USABLE` requires `attachment = 'confirmed'`. The column's only other legal value is
    `unverifiable`: the fetch succeeded but the venue's own ticker could not be matched to
    the one we asked about. Drop the clause and that answer is read as this contract's —
    the #2291-a defect. Production had 0 such rows, so the counts would not move and
    nothing but this test would show it.
    """
    prediction_id, contract_id = seeded.ledger("UNVERIFIABLE", outcome=False)
    seeded.determination(contract_id, venue_result="yes", attachment="unverifiable")

    assert _run("--apply") == 0
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"corrected from an unconfirmed determination: {row}"
    assert row["settle_reason"] is None, row


def test_only_a_404_is_proven_gone(seeded: Any) -> None:
    """`_PROVEN_GONE_SQL` quarantines on `http_status = 404` — the venue SAYING the market
    is gone. Widen it to `>= 400` or `IS NOT NULL` and a 500, a timeout or a rate-limit
    (the venue failing to answer) quarantines a row whose outcome is fine: absence of a
    capture read as evidence of absence, which is the defect #2291-b.
    """
    gone_id, gone_contract = seeded.ledger("GONE", outcome=True)
    seeded.determination(gone_contract, venue_result=None, http_status=404, venue_status="")
    broke_id, broke_contract = seeded.ledger("SERVERERR", outcome=True)
    seeded.determination(broke_contract, venue_result=None, http_status=500, venue_status="")

    assert _run("--quarantine-proven-gone", "--apply") == 0

    gone = seeded.row(gone_id)
    assert gone["quarantined"] is True, f"the venue said 404 and the row stands: {gone}"
    assert "404" in (gone["quarantine_reason"] or ""), gone

    broke = seeded.row(broke_id)
    assert broke["quarantined"] is False, (
        f"quarantined on a 500 — the venue failed to answer, it did not say the market is "
        f"gone: {broke}"
    )
