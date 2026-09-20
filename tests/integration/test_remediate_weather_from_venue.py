"""`remediate_weather_from_venue.py` mass-UPDATEs the ledger, and had no tests.

The 7-leg panel on #2291 (2026-09-18) put it exactly: "the parser is well-guarded, the
script that mass-UPDATEs the ledger is guarded by nothing but rowcounts". It then listed
the mutations that survive, and each one below is a test. They run against the REAL SQL,
because a fake database that ignores the query text cannot fail any of them — the
predicates ARE the behaviour.

SAFETY, and it is the point of this file. `main(["--apply"])` mass-UPDATEs the weather
ledger of whatever database it is pointed at — corrections, quarantine releases, and
behind a flag quarantines and reason restatements — and production is gmk. Three
conditions must all hold or the suite refuses:

    local host          gmk is remote.
    a `*_test` name     a dev box also carries a dev database.
    an empty ledger     no weather rows except this suite's own `KXTEST` seeds.

The third is the strongest, and it is still not a locality proof. "localhost" is a CLIENT
endpoint — `ssh -L 5432:localhost:5432 gmk` looks local — and `_test` is a naming
convention, not a lifecycle guarantee. What emptiness actually buys is this: a database
with no weather rows has nothing for `--apply` to destroy, so a tunnel to a FULL ledger is
refused while a tunnel to an empty one is admitted and harmless. It refuses the dangerous
case, not every wrong case. An earlier revision of this file admitted any local database
when `CI=true`; that is how a suite meant to guard a destructive script came to be the
thing pointing it at production (panel round 2, 7/7).

All three are re-proven immediately before EVERY run — against the connection `main()` is
about to open, rebuilt from the current environment, NOT against the fixture's. Vetting
the fixture's object is what an earlier revision did while claiming to close the
"mutated `DB_*`" window: the one window in which re-reading a frozen config is guaranteed
to tell you nothing (panel round 4, 6/7). `test_a_target_swapped_after_setup_is_refused`
pins it.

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

# Set once the setup vet has passed. `_run` does NOT vet this object — it vets a freshly
# built one, because that is what `main()` will open. This only marks "the fixture ran".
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
    # A real ledger is not empty. This is what refuses a tunnel to a POPULATED database;
    # an empty one passes, and has nothing to lose (see the module docstring).
    #
    # Its scope is the script's destructible surface in `alpha_event_ledger`, and slightly
    # wider: it counts backtest and unsettled weather rows the script will not write. It
    # does NOT cover `venue_determination` or `model_registry`, which this SUITE writes
    # even though the script does not. If the script ever writes another domain or table,
    # this query must grow with it.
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
    """Vet the connection `main()` is ABOUT TO OPEN, then run it.

    `main()` calls `SibylDatabase.from_env()` itself, reading the environment as it stands
    at that moment. So vetting the fixture's connection proves nothing about this call:
    the fixture's object was built from the environment as it stood at module setup, and
    its `config` is frozen there. An earlier revision of this function did exactly that
    and its docstring claimed it closed the "mutated `DB_*`" window — the one window where
    re-checking the old object is guaranteed to tell you nothing (panel round 4, 6/7).

    So this builds the target the same way `main()` will, one line before it does, and
    vets THAT. The remaining window is the microseconds between the two `from_env()`
    calls, and nothing in this process runs in it.
    """
    assert _VETTED is not None, "_run() outside the `db` fixture: the setup vet never ran"
    from sibyl.db import SibylDatabase

    # Closed explicitly: every `SibylDatabase` lazily builds its OWN ThreadedConnectionPool
    # (`db.py:_get_pool`), so a probe per run would leak `min_connections` sockets per test
    # and eventually exhaust the server. `finally`, because `_vet` raises to refuse.
    probe = SibylDatabase.from_env()
    try:
        _vet(probe)
    finally:
        probe.close()
    return int(_mod().main(list(argv)))


# --- the guard itself ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("var", "value"),
    [
        pytest.param("DB_NAME", "sibyl", id="production-dbname"),
        pytest.param("DB_HOST", "gmk", id="production-host"),
    ],
)
def test_a_target_swapped_after_setup_is_refused(seeded: Any, monkeypatch: Any, var, value) -> None:
    """Move the target after the fixture vetted it, and the next run must refuse.

    This is the mutated-`DB_*` window. `SibylDatabaseConfig.from_env()` reads `os.getenv`
    and `SibylDatabase.from_env()` does not connect, so changing one variable is enough to
    aim `main()` somewhere else — and `main()` builds its own connection, so whatever the
    fixture proved at setup no longer describes the target.

    With `_run` vetting `_VETTED` (the previous revision), both cases pass the guard and
    the script writes to the swapped target. Vetting a freshly built `from_env()` is what
    makes this refuse. The values are the real production name and host.
    """
    prediction_id, contract_id = seeded.ledger("SWAPPED", outcome=False)
    seeded.determination(contract_id, venue_result="yes")
    monkeypatch.setenv(var, value)

    with pytest.raises(BaseException) as excinfo:  # noqa: PT011 — skip OR fail, per `_refuse`
        _run("--apply")
    assert "needs a LOCAL *_test database" in str(excinfo.value), excinfo.value

    monkeypatch.undo()
    assert seeded.row(prediction_id)["outcome"] is False, "the swapped target was written to"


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


def test_a_capture_the_venue_has_not_finalized_does_not_correct(seeded: Any) -> None:
    """`main()` gates on `venue_status == "finalized"`, and nothing pinned it.

    Every usable seed took the factory default `"finalized"`, and the only overrides pass
    `venue_status=""` together with `venue_result=None` — which returns one branch earlier,
    at `no_usable_determination`. So the three-line gate could be DELETED and all 19 cases
    still passed (panel round 4, named by three legs).

    What that allows is the failure this whole remediation exists to end: a `yes` captured
    while the market was still trading — a live guess, not a determination — rewriting a
    settled outcome.
    """
    prediction_id, contract_id = seeded.ledger("NOTFINAL", outcome=False)
    seeded.determination(contract_id, venue_result="yes", venue_status="trading")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"corrected from a capture the venue had not settled: {row}"
    assert row["settle_reason"] is None, row


def test_a_null_outcome_is_corrected_not_read_as_agreement(seeded: Any) -> None:
    """`outcome is not None and ...` guards the `already_agrees` branch, and nothing pinned it.

    `_settled_yes(None)` is False, so without that guard a NULL outcome "agrees" with every
    venue NO and is skipped — silently mislabelling as settled-and-correct exactly the rows
    most likely to be wrong. No seed used a NULL outcome before this one.
    """
    prediction_id, contract_id = seeded.ledger("NULLOUTCOME", outcome=None)
    seeded.determination(contract_id, venue_result="no")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is False, f"a NULL outcome was read as agreeing with a venue NO: {row}"
    assert row["settle_reason"] == "venue_determination", row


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
    rows the run report claims were "correctly untouched".

    The apply loop is now pinned to `rowcount == 1`, so a broadened UPDATE raises rather
    than reporting a swollen count as success — but that pin cannot fire here, because
    this test seeds nothing releasable and the loop never executes. The bystander in
    `test_a_quarantine_this_script_owns_is_released` covers that half.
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

    They are now one shared predicate, `_RELEASE_WHERE`, so this class of divergence is
    no longer writable. "Complement" was the wrong word: they are the same eligibility
    predicate, evaluated before and after the write.

    That is also why there is no positive stuck test — in a quiescent database a row
    satisfying the invariant is by construction a row the release query just released.
    Exit 1 is reachable in production, though, where a capture daemon can insert a usable
    verdict between the pre-transaction SELECT and the post-commit read; a re-run clears
    it. So "unreachable" is a property of a still database, not of the script.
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


def test_a_geometry_quarantine_with_404_evidence_is_restated(seeded: Any) -> None:
    """`_RESTATE_REASON_SQL` had no test at all — an entire bulk UPDATE, unexercised.

    It is the direct remediation of #2284's complaint: the first revision quarantined rows
    with a reason that ASSERTED the market was dropped without having asked. The venue has
    since answered 404, so the claim is now true; this restates the reason against that
    evidence. Every mutation of it survived all 19 cases (panel round 4, five legs).
    """
    prediction_id, contract_id = seeded.ledger(
        "RESTATE", outcome=True, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON
    )
    seeded.determination(contract_id, venue_result=None, http_status=404, venue_status="")

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released a row with no usable determination: {row}"
    assert (row["quarantine_reason"] or "").startswith(OWNED_404_REASON_PREFIX), (
        f"the reason still asserts instead of citing its 404 evidence: {row}"
    )


def test_the_restatement_does_not_reach_another_process_quarantine(seeded: Any) -> None:
    """The restatement is scoped by `LIKE 'weather geometry unverifiable%'`. Widen it to
    `AND TRUE` and this script overwrites the SETTLER's quarantine reason — a bulk UPDATE,
    unpinned by rowcount, silently taking ownership of another process's rows.

    The foreign-reason test cannot catch it: that test never passes
    `--quarantine-proven-gone`, so `_RESTATE_REASON_SQL` never executes there.
    """
    foreign_reason = "weather_settle:iem_delta_gt_3f"
    prediction_id, contract_id = seeded.ledger(
        "FOREIGN404", outcome=True, quarantined=True, quarantine_reason=foreign_reason
    )
    seeded.determination(contract_id, venue_result=None, http_status=404, venue_status="")

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, row
    assert row["quarantine_reason"] == foreign_reason, (
        f"restated a quarantine reason this script does not own: {row}"
    )


def test_proven_gone_needs_its_flag(seeded: Any) -> None:
    """Without `--quarantine-proven-gone`, a 404 must not quarantine anything."""
    prediction_id, contract_id = seeded.ledger("FLAGLESS", outcome=True)
    seeded.determination(contract_id, venue_result=None, http_status=404, venue_status="")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"quarantined without the flag: {row}"
