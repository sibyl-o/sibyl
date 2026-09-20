"""`remediate_weather_from_venue.py` mass-UPDATEs the ledger, and had no tests.

The 7-leg panel on #2291 (2026-09-18) put it exactly: "the parser is well-guarded, the
script that mass-UPDATEs the ledger is guarded by nothing but rowcounts". It then listed
the mutations that survive, and each one below is a test. They run against the REAL SQL,
because a fake database that ignores the query text cannot fail any of them — the
predicates ARE the behaviour.

SAFETY, and it is the point of this file. `main(["--apply"])` rewrites EVERY weather row
in whatever database it is pointed at, and production is gmk. Three conditions must all
hold or the suite refuses:

    local host          gmk is remote.
    a `*_test` name     a dev box also carries a dev database.
    an empty ledger     no weather rows except this suite's own `KXTEST` seeds.

The third is the one that cannot be faked. "localhost" is a CLIENT endpoint, not a
locality proof — `ssh -L 5432:localhost:5432 gmk` looks local — and `_test` is a naming
convention, not a lifecycle guarantee. A real ledger is not empty, so the emptiness check
refuses a tunnel and a restored snapshot alike. An earlier revision of this file admitted
any local database when `CI=true`; that is how a suite meant to guard a destructive script
came to be the thing pointing it at production (panel round 2, 7/7).

They are re-proven immediately before EVERY run, not once at setup: `main()` opens its
own connection from the environment as it stands then, so an observation made at module
import says nothing about where the fifteenth `--apply` lands.

In CI the same conditions FAIL rather than skip — including "no database available",
which is the likeliest way to lose this coverage while leaving the job green.

`venue_determination` is append-only by trigger (ADR-031 §1.0), so seeded determinations
are left in place rather than the trigger disabled; every test uses a unique
`KXTEST<hex>` contract prefix, and ledger rows are deleted. The suite is marked `serial`:
two workers applying to one ledger would race.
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

pytestmark = pytest.mark.serial

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "remediate_weather_from_venue.py"
DOMAIN = "weather"
SETTLED_AT = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
SEED_PREFIX = "KXTEST"
OWNED_GEOMETRY_REASON = "weather geometry unverifiable: strike_type absent"
OWNED_404_REASON_PREFIX = "weather: venue returned HTTP 404"

# The vetted database, so `_run` can re-prove the target immediately before every write.
_VETTED: Any = None


def _mod() -> Any:
    name = "remediate_weather_from_venue"
    cached = sys.modules.get(name)
    # Trust the cache only if it is THIS file: a unit-test stub registered under the same
    # bare name would otherwise be executed in place of the script under test.
    if cached is not None and getattr(cached, "__file__", None) == str(SCRIPT):
        return cached
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        del sys.modules[name]  # never leave a half-executed module behind
        raise
    return module


def _in_ci() -> bool:
    """Both spellings. Widening this cannot admit a database — `_refuse` is only ever
    reached once the guard has already decided to refuse; this picks loud or quiet."""
    return any(os.environ.get(k, "").lower() == "true" for k in ("GITHUB_ACTIONS", "CI"))


def _refuse(reason: str) -> None:
    """Skip locally, FAIL in CI — a misconfigured CI must not silently lose the coverage."""
    if _in_ci():
        pytest.fail(f"CI must run this suite against a disposable database: {reason}")
    pytest.skip(reason)


def _vet(database: Any) -> None:
    """Prove the target is disposable, or refuse. Called at setup AND before every run.

    Checked at the point of no return, not once upstream of it: `main()` opens its own
    connection from the CURRENT environment, so a check that ran at module import proves
    nothing about where the fifteenth `--apply` will land.
    """
    config = database.config
    host = str(getattr(config, "host", "")).lower()
    name = str(getattr(config, "dbname", ""))
    where = f"{host}:{getattr(config, 'port', '?')}/{name}"
    if host not in {"localhost", "127.0.0.1", "::1"} or not name.endswith("_test"):
        _refuse(f"refusing to write to {where} — needs a LOCAL *_test database")
    if database.fetch_one("SELECT to_regclass('public.venue_determination')")[0] is None:
        _refuse(f"{name} is not migrated: venue_determination is missing (needs 069)")
    # The check a tunnel cannot pass: a real ledger is not empty.
    #
    # Its scope is deliberately EQUAL to the script's destructible surface — `--apply`
    # rewrites `domain = 'weather'` ledger rows, and this counts exactly those. If the
    # script ever writes another domain or another table, this query must grow with it.
    stray = database.fetch_one(
        "SELECT count(*) FROM alpha_event_ledger WHERE domain = %s AND contract_id NOT LIKE %s",
        (DOMAIN, f"{SEED_PREFIX}%"),
    )[0]
    if stray:
        _refuse(
            f"refusing to write to {where} — it holds {stray} weather ledger row(s) that are "
            "not this suite's seeds, and `--apply` rewrites every weather row it can see"
        )


@pytest.fixture(scope="module")
def db() -> Any:
    """A disposable local database, proven empty of real weather rows, or the suite refuses."""
    from sibyl.db import SibylDatabase

    try:
        database = SibylDatabase.from_env()
        database.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — any failure means "no database here"
        # `_refuse`, not `pytest.skip`: a CI database that is down or misconfigured is the
        # LIKELIEST way to lose this coverage, and skipping it leaves the job green — the
        # exact failure this suite exists to prevent, one `except` earlier.
        _refuse(f"no database available: {type(exc).__name__}: {exc}")

    _vet(database)
    # Seeds from a run that was killed before its teardown. The vet has just proven every
    # weather row here is one of ours, so this is within the surface already established
    # as disposable — and without it a crashed run leaves rows that every later `--apply`
    # picks up, which is how an exit code stops meaning anything locally.
    database.execute(
        "DELETE FROM alpha_event_ledger WHERE domain = %s AND contract_id LIKE %s",
        (DOMAIN, f"{SEED_PREFIX}%"),
    )
    global _VETTED
    _VETTED = database
    try:
        yield database
    finally:
        _VETTED = None


@pytest.fixture
def seeded(db: Any) -> Any:
    """Row factories scoped to one test, cleaned up afterwards."""
    prefix = f"{SEED_PREFIX}{uuid.uuid4().hex[:8].upper()}"
    # `alpha_event_ledger.model_id` is a FK into `model_registry`; other integration
    # tests register a `__itest_*` row of their own and drop it, so this does the same.
    model_id = f"__itest_wxremed_{uuid.uuid4().hex[:10]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, %s, 1, '/dev/null', 'candidate')",
        (model_id, DOMAIN),
    )

    class Seed:
        def ledger(
            self,
            suffix: str,
            *,
            outcome: bool | None,
            quarantined: bool = False,
            quarantine_reason: str | None = None,
            domain: str = DOMAIN,
            settled: bool = True,
            is_backtest: bool = False,
        ) -> tuple[str, str]:
            prediction_id = str(uuid.uuid4())
            contract_id = f"{prefix}-{suffix}"
            db.execute(
                """
                INSERT INTO alpha_event_ledger
                    (prediction_id, model_id, model_version, domain, contract_id,
                     predicted_prob, predicted_at, settled_at, outcome,
                     quarantined, quarantine_reason, is_backtest)
                VALUES (%s, %s, 1, %s, %s, 0.5, %s, %s, %s, %s, %s, %s)
                """,
                (
                    prediction_id,
                    model_id,
                    domain,
                    contract_id,
                    SETTLED_AT - timedelta(days=1),
                    SETTLED_AT if settled else None,
                    outcome,
                    quarantined,
                    quarantine_reason,
                    is_backtest,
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

        def canaries(self) -> dict[str, str]:
            """Rows the script must never touch, each with a DISAGREEING usable verdict.

            Without these, dropping `domain = %s`, `NOT is_backtest` or `settled_at IS NOT
            NULL` from the selections still passes every other test here.
            """
            out: dict[str, str] = {}
            for label, kwargs in (
                ("backtest", {"is_backtest": True}),
                ("unsettled", {"settled": False}),
                ("other_domain", {"domain": "crypto"}),
            ):
                pid, contract = self.ledger(f"CANARY-{label.upper()}", outcome=False, **kwargs)
                self.determination(contract, venue_result="yes")
                out[label] = pid
            return out

        def assert_canaries_untouched(self, canaries: dict[str, str]) -> None:
            for label, pid in canaries.items():
                row = self.row(pid)
                assert row["outcome"] is False, f"{label} canary was corrected: {row}"
                assert row["settle_reason"] is None, f"{label} canary was written: {row}"
                assert row["quarantined"] is False, f"{label} canary was quarantined: {row}"

    try:
        yield Seed()
    finally:
        # `venue_determination` is APPEND-ONLY: a trigger refuses DELETE ("ADR-031 §1.0").
        # That guarantee is the point of the table, so the rows seeded here are left in
        # place rather than the trigger disabled. Each test uses a unique contract prefix,
        # so they cannot collide with a later run.
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id LIKE %s", (f"{prefix}%",))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def _run(*argv: str) -> int:
    """Re-prove the target, then run the script against it.

    `main()` builds its own connection from the environment as it stands NOW, so the
    module-scoped vet is an upstream observation, not a guarantee about this call. A
    second check costs microseconds against a local database and closes the window in
    which anything — another process, a mutated `DB_*` — moved the target after setup.
    """
    assert _VETTED is not None, "_run() outside the `db` fixture: the target was never vetted"
    _vet(_VETTED)
    return int(_mod().main(list(argv)))


# --- the correction itself, both directions --------------------------------------------


def test_a_disagreeing_outcome_is_corrected_from_the_venue(seeded: Any) -> None:
    """The script's whole purpose: the venue settled YES, our ledger says NO."""
    prediction_id, contract_id = seeded.ledger("CORRECT", outcome=False)
    seeded.determination(contract_id, venue_result="yes")
    canaries = seeded.canaries()

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is True, row
    assert row["settle_reason"] == "venue_determination", row
    seeded.assert_canaries_untouched(canaries)


def test_a_true_outcome_the_venue_settled_no_is_corrected_down(seeded: Any) -> None:
    """The other direction. Every seed said "yes" before, so `SET outcome = TRUE` — a
    hardcode that ignores the venue entirely — passed the whole suite (panel round 2)."""
    prediction_id, contract_id = seeded.ledger("CORRECTDOWN", outcome=True)
    seeded.determination(contract_id, venue_result="no")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"a venue NO did not correct a ledger YES: {row}"
    assert row["settle_reason"] == "venue_determination", row


def test_a_dry_run_changes_nothing(seeded: Any) -> None:
    """The control: the same disagreement, no `--apply`, no write."""
    prediction_id, contract_id = seeded.ledger("DRYRUN", outcome=False)
    seeded.determination(contract_id, venue_result="yes")

    _run()
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, row
    assert row["settle_reason"] is None, row


def test_a_second_apply_changes_nothing_more(seeded: Any) -> None:
    """Idempotence. A remediation that keeps rewriting rows cannot be re-run safely."""
    prediction_id, contract_id = seeded.ledger("IDEMPOTENT", outcome=False)
    seeded.determination(contract_id, venue_result="yes")

    _run("--apply")
    first = seeded.row(prediction_id)
    _run("--apply")
    assert seeded.row(prediction_id) == first, "a second apply moved the row again"


# --- the mutations the panel said survive ----------------------------------------------


def test_a_quarantine_this_script_does_not_own_is_left_alone(seeded: Any) -> None:
    """`_UNQUARANTINE_SQL` is scoped by `quarantine_reason LIKE` to the two reasons this
    script writes. Un-scope it and it releases rows quarantined by the SETTLER for a
    different, still-true reason — in production, 166 `weather_settle:iem_delta_gt_3f`
    rows the run report claims were "correctly untouched". `unq += cur.rowcount` accepts
    any count, so only this test notices.
    """
    foreign_reason = "weather_settle:iem_delta_gt_3f"
    prediction_id, contract_id = seeded.ledger(
        "FOREIGN", outcome=True, quarantined=True, quarantine_reason=foreign_reason
    )
    seeded.determination(contract_id, venue_result="yes")  # usable, and it AGREES

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released a quarantine this script does not own: {row}"
    assert row["quarantine_reason"] == foreign_reason, row


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(OWNED_GEOMETRY_REASON, id="owned-geometry-prefix"),
        # The second owned prefix. Without it, deleting that entry from
        # `_OWNED_REASON_PREFIXES` leaves every 404-quarantined row stuck forever.
        pytest.param(f"{OWNED_404_REASON_PREFIX} for this ticker — gone", id="owned-404-prefix"),
    ],
)
def test_a_quarantine_this_script_owns_is_released(seeded: Any, reason: str) -> None:
    prediction_id, contract_id = seeded.ledger(
        "OWNED", outcome=True, quarantined=True, quarantine_reason=reason
    )
    seeded.determination(contract_id, venue_result="yes")
    # A bystander, quarantined by someone else, present WHILE a release actually runs.
    # `_UNQUARANTINE_SQL_APPLY` is `WHERE prediction_id = %s`; broaden it to `... OR TRUE`
    # and every quarantine in the ledger is cleared. The foreign-reason test cannot catch
    # that — it seeds nothing releasable, so the UPDATE never executes there at all.
    bystander_reason = "weather_settle:iem_delta_gt_3f"
    bystander_id, _ = seeded.ledger(
        "BYSTANDER", outcome=True, quarantined=True, quarantine_reason=bystander_reason
    )

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"kept a quarantine the venue just resolved: {row}"
    assert row["quarantine_reason"] is None, row

    bystander = seeded.row(bystander_id)
    assert bystander["quarantined"] is True, f"the release swept up a bystander: {bystander}"
    assert bystander["quarantine_reason"] == bystander_reason, bystander


def test_contradictory_determinations_resolve_nothing(seeded: Any) -> None:
    """`_UNQUARANTINE_SQL` excludes tickers whose usable determinations disagree
    (`count(DISTINCT lower(venue_result)) > 1`). Drop that and contradictory venue
    evidence releases a quarantine and picks a winner arbitrarily — for a script whose
    job is resolving ambiguity in a ledger, this is the guard most worth pinning.
    """
    prediction_id, contract_id = seeded.ledger(
        "CONTRADICTORY", outcome=True, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON
    )
    seeded.determination(contract_id, venue_result="yes")
    seeded.determination(contract_id, venue_result="no")

    # Exit 2 is the "a human must look at this" signal. It is assertable here only because
    # `_CONTRADICTORY_SQL` is scoped to tickers that still have an actionable ledger row:
    # `venue_determination` is append-only, so an unscoped probe would see every leftover
    # yes/no pair from every earlier run and pin this database at 2 forever.
    assert _run("--apply") == 2
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released on contradictory evidence: {row}"
    assert row["quarantine_reason"] == OWNED_GEOMETRY_REASON, row


def test_repeated_captures_of_one_verdict_are_not_a_contradiction(seeded: Any) -> None:
    """The predicate is `count(DISTINCT lower(venue_result)) > 1` — every word load-bearing.

    The capture path retries, so several rows carrying the SAME answer is the ORDINARY
    case, and the venue has answered both `yes` and `YES` (which is why `_BINARY_VERDICT`
    case-folds too). Mutate to `count(*) > 1`, or drop the `lower()`, and an ordinary
    re-fetched ticker becomes permanently contradictory: release declined and exit 2 on a
    healthy ledger. Both mutations survived while the only contradiction ever seeded was
    an unambiguous lowercase yes/no pair.
    """
    prediction_id, contract_id = seeded.ledger(
        "RETRIED", outcome=False, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON
    )
    seeded.determination(contract_id, venue_result="yes")
    seeded.determination(contract_id, venue_result="yes")  # the ordinary retry
    seeded.determination(contract_id, venue_result="YES")  # the venue's own case drift

    assert _run("--apply") == 0, "one verdict captured three times was read as a dispute"
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"declined to release on its own retries: {row}"
    assert row["outcome"] is True, row


@pytest.mark.parametrize(
    ("suffix", "kwargs"),
    [
        pytest.param("UNSETTLED", {"settled": False}, id="unsettled"),
        pytest.param("BACKTEST", {"is_backtest": True}, id="backtest"),
    ],
)
def test_a_row_the_release_query_cannot_reach_is_not_called_stuck(
    seeded: Any, suffix: str, kwargs: dict[str, Any]
) -> None:
    """ "Stuck" MEANS "`_UNQUARANTINE_SQL` should have released this and did not", so the
    invariant must filter on exactly what that query filters on.

    It did not. `_UNQUARANTINE_SQL` requires `settled_at IS NOT NULL` and `NOT
    is_backtest`; `_STUCK_INVARIANT_SQL` required neither. An unsettled or backtest row,
    quarantined under a reason this script owns, holding a usable verdict, was therefore
    counted stuck and could never be released — BROKEN (exit 1) on every future run, after
    that run's other writes had already committed, with no action able to clear it.

    The two queries are now exact complements, which is also why there is no positive
    stuck test: a row that satisfies the invariant is by construction a row the release
    query just released. Exit 1 is a tripwire for an internal contradiction, not a
    reachable behaviour.
    """
    # The script refuses a report with no settled rows at all, so give it real work.
    _, agreeing = seeded.ledger("AGREES", outcome=True)
    seeded.determination(agreeing, venue_result="yes")

    prediction_id, contract_id = seeded.ledger(
        suffix, outcome=True, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON, **kwargs
    )
    seeded.determination(contract_id, venue_result="yes")

    assert _run("--apply") == 0, "reported BROKEN over a row it is unable to release"
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released a row out of the query's scope: {row}"


def test_an_unverifiable_attachment_is_not_usable(seeded: Any) -> None:
    """`_USABLE` requires `attachment = 'confirmed'`. The column's only other legal value is
    `unverifiable`: the fetch succeeded but the venue's own ticker could not be matched to
    the one we asked about. Drop the clause and that answer is read as this contract's —
    the #2291-a defect. Production had 0 such rows, so the counts would not move and
    nothing but this test would show it.
    """
    prediction_id, contract_id = seeded.ledger("UNVERIFIABLE", outcome=False)
    seeded.determination(contract_id, venue_result="yes", attachment="unverifiable")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"corrected from an unconfirmed determination: {row}"
    assert row["settle_reason"] is None, row


def test_an_errored_fetch_is_not_usable(seeded: Any) -> None:
    """`_USABLE` also requires `fetch_error IS NULL`. Every other seed leaves it NULL, so
    dropping that clause passed the suite: a verdict recovered from a failed fetch would
    be read as the venue's answer."""
    prediction_id, contract_id = seeded.ledger("FETCHERROR", outcome=False)
    seeded.determination(contract_id, venue_result="yes", fetch_error="connection reset")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"corrected from an errored fetch: {row}"
    assert row["settle_reason"] is None, row


@pytest.mark.parametrize(
    ("http_status", "fetch_error"),
    [
        pytest.param(500, None, id="server-error"),
        pytest.param(403, None, id="forbidden"),
        pytest.param(429, None, id="rate-limited"),
        pytest.param(None, "timeout", id="no-status-at-all"),
    ],
)
def test_only_a_404_is_proven_gone(seeded: Any, http_status: int | None, fetch_error: str) -> None:
    """`_PROVEN_GONE_SQL` quarantines on `http_status = 404` — the venue SAYING the market
    is gone. Widen it to `>= 400`, `BETWEEN 400 AND 499`, `IS NOT NULL`, or add
    `OR fetch_error IS NOT NULL`, and the venue merely failing to answer quarantines a row
    whose outcome is fine: absence of a capture read as evidence of absence (#2291-b).
    """
    gone_id, gone_contract = seeded.ledger("GONE", outcome=True)
    seeded.determination(gone_contract, venue_result=None, http_status=404, venue_status="")
    broke_id, broke_contract = seeded.ledger("NOTGONE", outcome=True)
    seeded.determination(
        broke_contract,
        venue_result=None,
        http_status=http_status,
        fetch_error=fetch_error,
        venue_status="",
    )

    _run("--quarantine-proven-gone", "--apply")

    gone = seeded.row(gone_id)
    assert gone["quarantined"] is True, f"the venue said 404 and the row stands: {gone}"
    # The reason must be one the script's OWN release path recognises — it matches
    # `LIKE 'weather: venue returned HTTP 404%'`. A reason that merely mentions 404
    # ("market gone (404)") passes a substring check and is unreachable forever: the
    # reason-string bug of #2284, recreated one revision later.
    assert (gone["quarantine_reason"] or "").startswith(OWNED_404_REASON_PREFIX), gone

    broke = seeded.row(broke_id)
    assert broke["quarantined"] is False, (
        f"quarantined on {http_status}/{fetch_error} — the venue failed to answer, it did "
        f"not say the market is gone: {broke}"
    )


def test_a_404_with_a_later_usable_answer_is_not_gone(seeded: Any) -> None:
    """`_PROVEN_GONE_SQL` also requires NO usable determination. Both rows above lack one,
    so dropping that conjunct passed: an early 404 followed by a finalized answer — a real
    venue sequence — would quarantine a market the venue has since settled."""
    prediction_id, contract_id = seeded.ledger("GONETHENANSWERED", outcome=True)
    seeded.determination(contract_id, venue_result=None, http_status=404, venue_status="")
    seeded.determination(contract_id, venue_result="yes")

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"quarantined a market the venue answered: {row}"


def test_proven_gone_needs_its_flag(seeded: Any) -> None:
    """Without `--quarantine-proven-gone`, a 404 must not quarantine anything."""
    prediction_id, contract_id = seeded.ledger("FLAGLESS", outcome=True)
    seeded.determination(contract_id, venue_result=None, http_status=404, venue_status="")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"quarantined without the flag: {row}"
