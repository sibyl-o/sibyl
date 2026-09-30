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
refused while a tunnel to an empty one is admitted. It refuses the DESTRUCTIVE case, not
every wrong case — and "admitted" is not "harmless": this suite then writes `KXTEST` rows
into that database's append-only `venue_determination`, which the ADR-031 trigger makes
undeletable. Fabricated venue evidence (`venue='kalshi'`, invented verdicts,
`source_url='https://example.invalid'`) in the one table the script treats as
authoritative, forever. Point this suite only at a database you can throw away. An earlier revision of this file admitted any local database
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


def _archive(ticker: str) -> str:
    """The URL a 404 FROM THE ARCHIVE is recorded at: the capture asks the archive after a
    live 404, so such a row means neither endpoint returned the market."""
    from sibyl.reality.kalshi_determination import ARCHIVE_MARKET_URL

    return ARCHIVE_MARKET_URL.format(ticker=ticker)


def _live(ticker: str) -> str:
    """The URL of a LIVE-only 404: a row from before the archive fallback."""
    from sibyl.reality.kalshi_determination import PUBLIC_MARKET_URL

    return PUBLIC_MARKET_URL.format(ticker=ticker)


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
    # wider: it counts backtest and unsettled weather rows the script will not write.
    #
    # It does NOT cover `venue_determination`, and that is a real gap rather than a scoping
    # choice: this SUITE writes that table on every seed, and so does the SCRIPT under
    # `--capture-missing --apply` (`_capture_missing` -> `DeterminationStore.record_many`).
    # No test passes that flag today, so the gap is latent — but an earlier revision of this
    # comment asserted the script never writes it, which was simply false. Extend this query
    # to `venue_determination` before any `--capture-missing` test is added.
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
            fetched_at: Any = SETTLED_AT,
            source_url: str = "https://example.invalid",
        ) -> None:
            db.execute(
                """
                INSERT INTO venue_determination
                    (determination_id, venue_ticker, requested_ticker, domain, venue,
                     venue_result, venue_status, fetched_at, http_status, fetch_error,
                     attachment, source_url)
                VALUES (%s, %s, %s, %s, 'kalshi', %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(uuid.uuid4()),
                    contract_id,
                    contract_id,
                    DOMAIN,
                    venue_result,
                    venue_status,
                    fetched_at,
                    http_status,
                    fetch_error,
                    attachment,
                    source_url,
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
    vets THAT. What remains is the gap between the two `from_env()` calls — `probe.close()`
    and `_mod()` do run in it, so it is not empty; what it contains is nothing that mutates
    `os.environ`, and no other thread or process in this test can. What NO config re-read
    can close is the endpoint moving underneath the string `localhost` (a tunnel dying and
    being replaced), which is why the emptiness check, not the host name, is load-bearing.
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

    Before this test every usable seed took the factory default `"finalized"`, and the only
    overrides paired `venue_status=""` with `venue_result=None` — which returns one branch
    earlier, at `no_usable_determination`. So the three-line gate could be DELETED and all
    19 cases still passed (panel round 4, named by three legs). This test is the seed that
    was missing: a usable binary verdict the venue has NOT finalized.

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


def test_the_newest_capture_wins_not_the_oldest(seeded: Any) -> None:
    """`_LEDGER_VS_VENUE_SQL` takes `DISTINCT ON ... ORDER BY fetched_at DESC`. Flip it to
    ASC and all 25 previous cases still passed, because every seed hardcoded one timestamp.

    The verdict cannot tell the orders apart — non-contradictory captures agree by
    definition. `venue_status` can: a ticker captured once while TRADING and again once
    FINALIZED has the stale row win under ASC, the finalized gate declines it, and the row
    is filed under `not_finalized:trading` and never corrected. A decline-path failure,
    which is why a suite that only asserts on written rows could not see it.
    """
    prediction_id, contract_id = seeded.ledger("NEWESTWINS", outcome=False)
    seeded.determination(
        contract_id,
        venue_result="yes",
        venue_status="trading",
        fetched_at=SETTLED_AT - timedelta(hours=6),
    )
    seeded.determination(contract_id, venue_result="yes", fetched_at=SETTLED_AT)

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is True, f"the stale trading capture outvoted the finalized one: {row}"
    assert row["settle_reason"] == "venue_determination", row


@pytest.mark.parametrize(
    ("verdict", "why"),
    [
        pytest.param("void", "a usable answer that is not a verdict", id="void"),
        pytest.param("pending", "the venue has not decided", id="pending"),
    ],
)
def test_a_usable_answer_that_is_not_a_verdict_decides_nothing(
    seeded: Any, verdict: str, why: str
) -> None:
    """`_USABLE` deliberately does NOT read the verdict — that is `_BINARY_VERDICT`'s job,
    and the split is the subject of the longest comment in the script.

    No seed had ever used a usable non-binary answer, so widening `_BINARY_VERDICT` to
    `IN ('yes','no','void')` passed all 25. Under that mutation `venue_outcome` is
    `('void' == 'yes')` = False, so every row on the ticker is "corrected" to NO and
    stamped `venue_determination` on the strength of a voided market — and an owned
    quarantine over it is released, returning an unresolved outcome to scoring.
    """
    prediction_id, contract_id = seeded.ledger(
        "NOTAVERDICT", outcome=True, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON
    )
    seeded.determination(contract_id, venue_result=verdict)

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is True, f"corrected from {verdict!r} — {why}: {row}"
    assert row["settle_reason"] is None, row
    assert row["quarantined"] is True, f"released on {verdict!r}, which settles nothing: {row}"


def test_a_verdict_the_venue_shouted_still_counts(seeded: Any) -> None:
    """`_BINARY_VERDICT` case-folds. The retry test seeds `yes, yes, YES`, so its two
    lowercase rows keep matching even with `lower()` removed — the mutation survives there.

    A ticker whose ONLY capture is `YES` is the case that exposes it: without the fold it
    matches no verdict, the row silently becomes `no_usable_determination`, and the venue's
    own answer is invisible. That is the scenario the comment on `_BINARY_VERDICT` names.
    """
    prediction_id, contract_id = seeded.ledger("SHOUTED", outcome=False)
    seeded.determination(contract_id, venue_result="YES")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is True, f"an uppercase YES was not read as a verdict: {row}"
    assert row["settle_reason"] == "venue_determination", row


def test_contradictory_evidence_does_not_correct_either(seeded: Any) -> None:
    """The sibling of `test_contradictory_determinations_resolve_nothing`, which pins only
    the RELEASE path and the exit code.

    The correction path is guarded by a separate `continue` in `main()` — replace it with
    `pass` and exit 2 is unchanged (`contradictory` is still non-empty) and release is
    unchanged (`_RELEASE_WHERE` keeps its `NOT EXISTS`), so that test stays green while
    `DISTINCT ON` silently picks a winner and rewrites a settled outcome from disputed
    evidence. `outcome=None` so `already_agrees` cannot mask it either way.
    """
    prediction_id, contract_id = seeded.ledger("CONTRACORRECT", outcome=None)
    seeded.determination(contract_id, venue_result="yes")
    seeded.determination(contract_id, venue_result="no")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["outcome"] is None, f"picked a winner from contradictory captures: {row}"
    assert row["settle_reason"] is None, row


def test_an_empty_weather_ledger_is_BROKEN_not_clean(seeded: Any) -> None:
    """`if not rows: return 1`. Change it to `return 0` and all 25 passed, because every
    test seeds at least one settled row.

    The distinction is the script's whole reason for existing: "could not measure" must not
    render as "nothing to correct". A wrong `DB_NAME`, a dropped domain scope or a bad
    filter all produce zero rows, and an operator reading exit 0 would take that as a clean
    ledger. `seeded` deliberately seeds nothing here.
    """
    assert _run("--apply") == 1, "an empty weather ledger reported a clean run"


def test_capture_missing_does_not_re_ask_about_a_404(seeded: Any, capsys: Any) -> None:
    """The dry-run half of `--capture-missing` needs no network: it is `len(fetch_all(
    _UNCAPTURED_SQL, ...))` and a print. Only the `--apply` half reaches Kalshi.

    So `_UNCAPTURED_SQL` is testable, and its second `NOT EXISTS` — skip tickers the venue
    already answered 404 for — is exactly "the loop this script exists to break" per
    `_capture_missing`'s own docstring. Dropping that clause survived all 25 tests.
    """
    _, uncaptured = seeded.ledger("NEVERASKED", outcome=True)  # no determination at all
    _, gone = seeded.ledger("ALREADY404", outcome=True)
    seeded.determination(
        gone, venue_result=None, http_status=404, venue_status="", source_url=_archive(gone)
    )
    _, answered = seeded.ledger("HASANSWER", outcome=True)
    seeded.determination(answered, venue_result="yes")

    _run("--capture-missing")  # no --apply: reports, never fetches
    out = capsys.readouterr().out
    assert "--capture-missing: 1 contract(s) have no usable finalized determination." in out, out


def test_a_determined_only_capture_is_asked_again_until_the_venue_finalizes(
    db: Any, seeded: Any, capsys: Any
) -> None:
    """#2325. A capture taken while Kalshi said `determined` has a result, so it used to
    count as coverage: the market was never asked again, never reached `finalized` here,
    and `main()`'s finalized-only correction gate stranded its rows (61 on gmk,
    2026-09-24). Both backfill paths must keep asking until the venue finalizes — the
    trader's `uncaptured_settled_tickers` and this script's `--capture-missing` — and
    must stop once it has.

    The controls matter as much as the case: a `finalized` capture, alone or after a
    `determined` one, is coverage, or every contract would be re-fetched forever."""
    from datetime import timedelta

    from sibyl.reality.determination_store import uncaptured_settled_tickers

    _, determined_only = seeded.ledger("DETERMINEDONLY", outcome=True)
    seeded.determination(determined_only, venue_result="no", venue_status="determined")
    _, finalized = seeded.ledger("FINALIZED", outcome=False)
    seeded.determination(finalized, venue_result="no", venue_status="finalized")
    _, both = seeded.ledger("DETERMINEDTHENFINAL", outcome=False)
    seeded.determination(both, venue_result="no", venue_status="determined")
    seeded.determination(
        both,
        venue_result="no",
        venue_status="finalized",
        fetched_at=SETTLED_AT + timedelta(hours=6),
    )
    # Case-folded, like the correction gate's `.lower()`.
    _, shouted = seeded.ledger("SHOUTEDFINAL", outcome=False)
    seeded.determination(shouted, venue_result="no", venue_status="FINALIZED")

    asked = uncaptured_settled_tickers(
        DOMAIN, since=SETTLED_AT - timedelta(days=1), limit=100_000, db=db
    )
    assert determined_only in asked
    for covered in (finalized, both, shouted):
        assert covered not in asked, covered

    _run("--capture-missing")  # no --apply: reports, never fetches
    out = capsys.readouterr().out
    assert "--capture-missing: 1 contract(s) have no usable finalized determination." in out, out


def test_venue_verdicts_reads_finality_from_postgres(db: Any, seeded: Any) -> None:
    """#2325, against the real query: finalized captures are the verdict; a verdict
    resting only on `determined` captures is decided AND reported unfinalized with its
    first capture time — which is what `settleable` measures the 24h cap from."""
    from datetime import timedelta

    from sibyl.reality.determination_store import (
        SETTLE_REASON_FINAL,
        SETTLE_REASON_UNFINALIZED,
        settleable,
        venue_verdicts,
    )

    t1 = SETTLED_AT
    t2 = SETTLED_AT + timedelta(hours=6)
    _, determined = seeded.ledger("DETONLY", outcome=None)
    seeded.determination(determined, venue_result="no", venue_status="determined", fetched_at=t2)
    seeded.determination(determined, venue_result="no", venue_status="determined", fetched_at=t1)
    _, restated = seeded.ledger("RESTATED", outcome=None)
    seeded.determination(restated, venue_result="yes", venue_status="determined", fetched_at=t1)
    seeded.determination(restated, venue_result="no", venue_status="finalized", fetched_at=t2)
    _, final = seeded.ledger("FINAL", outcome=None)
    seeded.determination(final, venue_result="YES", venue_status="Finalized", fetched_at=t1)
    _, shouted = seeded.ledger("SHOUTEDDET", outcome=None)
    seeded.determination(shouted, venue_result="yes", venue_status="Determined", fetched_at=t1)
    # The cap is for a market the venue has DETERMINED. A NULL or unexpected status is
    # not that, and must be withheld, never settled after 24h (#2326 round 1: OpenAI,
    # DeepSeek — `IS DISTINCT FROM 'finalized'` admitted both).
    _, nullstatus = seeded.ledger("NULLSTATUS", outcome=None)
    seeded.determination(nullstatus, venue_result="yes", venue_status=None, fetched_at=t1)
    _, openstatus = seeded.ledger("OPENSTATUS", outcome=None)
    seeded.determination(openstatus, venue_result="no", venue_status="open", fetched_at=t1)
    # A determined verdict beside a usable capture at ANOTHER status (#2326 round 2:
    # OpenAI, DeepSeek, Kimi). That capture is not the venue's settled word, so it
    # neither contradicts the verdict nor dates it — and the agreement check reads it the
    # same way (test_check_determination_agreement: TestTheCheckReadsStatusLikeTheSettler).
    _, mixed = seeded.ledger("MIXEDSTATUS", outcome=None)
    seeded.determination(mixed, venue_result="no", venue_status="open", fetched_at=t1)
    seeded.determination(mixed, venue_result="yes", venue_status="determined", fetched_at=t2)

    v = venue_verdicts(
        [determined, restated, final, shouted, nullstatus, openstatus, mixed], domain=DOMAIN, db=db
    )
    assert v.lookup_failed is False
    assert v.decided == {
        determined: False,
        restated: False,
        final: True,
        shouted: True,
        mixed: True,
    }
    assert v.contradictory == frozenset(), "a determined->finalized change is a restatement"
    assert v.unfinalized == {determined: t1, shouted: t1, mixed: t2}, (
        "first DETERMINED capture time — not the latest, and not another status's"
    )
    assert v.unreadable == frozenset({nullstatus, openstatus})

    assert settleable(v, final, now=t1) == (True, SETTLE_REASON_FINAL)
    assert settleable(v, restated, now=t2) == (False, SETTLE_REASON_FINAL)
    assert settleable(v, determined, now=t1 + timedelta(hours=23)) is None
    assert settleable(v, determined, now=t1 + timedelta(hours=24)) == (
        False,
        SETTLE_REASON_UNFINALIZED,
    )


def test_the_backfill_is_a_queue_least_recently_asked_first(db: Any, seeded: Any) -> None:
    """#2326 rounds 1-2. Every attempt writes a row and none of these satisfies the
    backfill's NOT EXISTS, so any FIXED order lets one kind wall off another behind the
    LIMIT: "never answered first" (round 1) put every rotated-out 404 ahead of every
    re-ask of a `determined` market (round 2, GLM). Ordered on the newest attempt, a
    ticker just asked goes to the back whatever it was answered; never-asked goes first;
    ties go to the newest settlement.

    The settlement times are chosen to DISAGREE with the queue: ordered by settlement
    alone, the 404 and the twice-asked market come first; keyed on the OLDEST attempt
    instead of the newest, the twice-asked market jumps the queue. Both orders were
    killed only by a SQL-text pin until this fixture made them reorder real rows."""
    from datetime import timedelta

    from sibyl.reality.determination_store import uncaptured_settled_tickers

    day = timedelta(days=1)
    _, never_old = seeded.ledger("NEVEROLD", outcome=True)
    _, never_new = seeded.ledger("NEVERNEW", outcome=True)
    _, reask = seeded.ledger("REASKDETERMINED", outcome=True)
    _, gone = seeded.ledger("ROTATEDOUT", outcome=True)
    _, twice = seeded.ledger("ASKEDTWICE", outcome=True)
    # The re-ask was asked LONG ago; the 404 recently; the twice-asked market long ago
    # AND most recently of all.
    seeded.determination(reask, venue_result="no", venue_status="determined", fetched_at=SETTLED_AT)
    seeded.determination(
        gone,
        venue_result=None,
        venue_status=None,
        http_status=404,
        fetch_error="HTTP 404",
        fetched_at=SETTLED_AT + 3 * day,
    )
    seeded.determination(
        twice, venue_result="yes", venue_status="determined", fetched_at=SETTLED_AT
    )
    seeded.determination(
        twice, venue_result="yes", venue_status="determined", fetched_at=SETTLED_AT + 4 * day
    )
    for contract_id, settled in ((never_new, 1), (gone, 2), (twice, 2)):
        db.execute(
            "UPDATE alpha_event_ledger SET settled_at = %s WHERE contract_id = %s",
            (SETTLED_AT + settled * day, contract_id),
        )
    since = SETTLED_AT - day
    assert uncaptured_settled_tickers(DOMAIN, since=since, limit=10, db=db) == [
        never_new,
        never_old,
        reask,
        gone,
        twice,
    ]
    assert uncaptured_settled_tickers(DOMAIN, since=since, limit=3, db=db) == [
        never_new,
        never_old,
        reask,
    ], "the 404 asked recently waits behind the re-ask asked long ago"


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
    seeded.determination(
        gone_contract,
        venue_result=None,
        http_status=404,
        venue_status="",
        source_url=_archive(gone_contract),
    )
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
    seeded.determination(
        contract_id,
        venue_result=None,
        http_status=404,
        venue_status="",
        source_url=_archive(contract_id),
    )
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
    seeded.determination(
        contract_id,
        venue_result=None,
        http_status=404,
        venue_status="",
        source_url=_archive(contract_id),
    )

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
    seeded.determination(
        contract_id,
        venue_result=None,
        http_status=404,
        venue_status="",
        source_url=_archive(contract_id),
    )

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, row
    assert row["quarantine_reason"] == foreign_reason, (
        f"restated a quarantine reason this script does not own: {row}"
    )


def test_proven_gone_needs_its_flag(seeded: Any) -> None:
    """Without `--quarantine-proven-gone`, a 404 must not quarantine anything."""
    prediction_id, contract_id = seeded.ledger("FLAGLESS", outcome=True)
    seeded.determination(
        contract_id,
        venue_result=None,
        http_status=404,
        venue_status="",
        source_url=_archive(contract_id),
    )

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"quarantined without the flag: {row}"


# ── the weather tournament's fitness function reads these same two tables ─────────
#
# `sibyl.research.weather_fitness` scores the weather incumbent against the venue's
# verdict. Its unit tests drive the logic through a fake database, which cannot see a
# dropped predicate; these run its two statements (`_COHORT_SQL`, `_EVENT_LEGS_SQL`)
# and the real `venue_verdicts` query against Postgres. It only READS, but it seeds
# through the same vetted, disposable database as the script above.
#
# One real event is scored. Every other seeded event is a CANARY for one filter: fully
# captured, exactly one YES, and inside every other filter — so if its filter were
# dropped it would be scored and `n_events` would move. The lookalike ticker pins that
# `…-26SEP221-B1.5` never joins the `…-26SEP22` ladder — held by the exact-event regroup,
# not the LIKE's `-` (which only bounds the fetch; see `_EVENT_LEGS_SQL`).
#
# Measured sweep (2026-09-24): dropping domain, strategy, record_only, quarantined,
# backtest, either window bound or the epoch each fails this test. Two deletions
# survive BY CONSTRUCTION and say so at the source: `settled_at IS NOT NULL` (implied
# by the window bounds) and the LIKE's `-` (the regroup does the joining).

FITNESS_AS_OF = "2026-09-24T00:30:00+00:00"


@pytest.fixture
def fitness_seed(db: Any, seeded: Any) -> Any:
    prefix = f"{SEED_PREFIX}{uuid.uuid4().hex[:8].upper()}"
    model_id = f"__itest_wxfit_{uuid.uuid4().hex[:10]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, %s, 1, '/dev/null', 'candidate')",
        (model_id, DOMAIN),
    )

    class FitnessSeed:
        def leg(
            self,
            tag: str,
            leg: str,
            *,
            city: str,
            target: str,
            p: float,
            verdict: str | None,
            in_cohort: bool = True,
            predicted_at: datetime | None = None,
            settled_at: datetime | None = datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
            record_only: bool = True,
            strategy: str = "weather_baseline",
            quarantined: bool = False,
            is_backtest: bool = False,
            domain: str = DOMAIN,
        ) -> str:
            contract_id = f"{prefix}{tag}-{leg}"
            if in_cohort:
                db.execute(
                    """
                    INSERT INTO alpha_event_ledger
                        (prediction_id, model_id, model_version, domain, contract_id,
                         predicted_prob, predicted_at, settled_at, outcome, quarantined,
                         is_backtest, strategy, record_only, side, event_ticker)
                    VALUES (%s, %s, 1, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, 'yes', %s)
                    """,
                    (
                        str(uuid.uuid4()),
                        model_id,
                        domain,
                        contract_id,
                        p,
                        predicted_at or datetime.fromisoformat(f"{target}T12:00:00+00:00"),
                        settled_at,
                        quarantined,
                        is_backtest,
                        strategy,
                        record_only,
                        f"WX:DAILY_HIGH:{target}:{city}",
                    ),
                )
            if verdict is not None:
                seeded.determination(contract_id, venue_result=verdict)
            return contract_id

        def event(self, tag: str, *, city: str, target: str = "2026-09-22", **kw: Any) -> None:
            """A two-leg canary ladder: one YES, one NO, both captured."""
            self.leg(tag, "B1.5", city=city, target=target, p=0.9, verdict="no", **kw)
            self.leg(tag, "T2", city=city, target=target, p=0.9, verdict="yes", **kw)

    try:
        yield FitnessSeed()
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id LIKE %s", (f"{prefix}%",))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (model_id,))


def test_the_fitness_statements_score_only_the_live_settled_record_only_cohort(
    db: Any, fitness_seed: Any
) -> None:
    from sibyl.research.weather_fitness import score_round_for_weather_venue

    s = fitness_seed
    # The one event that must be scored: every leg priced, one YES.
    s.leg("GOOD-26SEP22", "B67.5", city="NY", target="2026-09-22", p=0.2, verdict="no")
    s.leg("GOOD-26SEP22", "B69.5", city="NY", target="2026-09-22", p=0.3, verdict="no")
    s.leg("GOOD-26SEP22", "T70", city="NY", target="2026-09-22", p=0.6, verdict="yes")
    # Its YES leg (T70) is captured but was never PRICED, so it is found only through
    # `_EVENT_LEGS_SQL`. Without that fetch this event reads zero-YES and is dropped;
    # with it, T70 is scored as the rest of the ladder at 1 - 0.2 = 0.8, a YES cell.
    s.leg("SKIPPED-26SEP22", "B67.5", city="DFW", target="2026-09-22", p=0.1, verdict="no")
    s.leg("SKIPPED-26SEP22", "B69.5", city="DFW", target="2026-09-22", p=0.1, verdict="no")
    s.leg(
        "SKIPPED-26SEP22",
        "T70",
        city="DFW",
        target="2026-09-22",
        p=0.0,
        verdict="yes",
        in_cohort=False,
    )
    # A lookalike venue event sharing GOOD's prefix up to the date. If it ever joined
    # GOOD's ladder, GOOD would carry two YES and be excluded (n_events would drop to 0).
    s.leg(
        "GOOD-26SEP221",
        "B1.5",
        city="CHI",
        target="2026-09-21",
        p=0.5,
        verdict="yes",
        in_cohort=False,
    )

    s.event("NOTRECORDONLY-26SEP22", city="CHI", record_only=False)
    s.event("DIRECTIONAL-26SEP22", city="MIA", strategy="directional")
    s.event("QUARANTINED-26SEP22", city="DEN", quarantined=True)
    s.event("BACKTEST-26SEP22", city="LAX", is_backtest=True)
    s.event("UNSETTLED-26SEP22", city="PHX", settled_at=None)
    s.event("BEFOREWINDOW-26SEP22", city="SEA", settled_at=datetime(2026, 8, 20, tzinfo=UTC))
    s.event("AFTERWINDOW-26SEP22", city="MSP", settled_at=datetime(2026, 9, 24, 1, tzinfo=UTC))
    s.event("OTHERDOMAIN-26SEP22", city="BOS", domain="crypto")
    # Predicted before the #2289 epoch (16:28:15Z) but before ATL's 10:00 EDT cutoff (14Z).
    s.event(
        "PREEPOCH-26SEP20",
        city="ATL",
        target="2026-09-20",
        predicted_at=datetime(2026, 9, 20, 12, 0, tzinfo=UTC),
        settled_at=datetime(2026, 9, 21, 12, 0, tzinfo=UTC),
    )

    r = score_round_for_weather_venue(
        challenger_name="weather_v2_baseline", as_of=FITNESS_AS_OF, window_days=30, db=db
    )
    # Exactly two events: every canary below that leaked through a dropped filter
    # would make it three. A round's observations are its EVENTS (RSI PR-3a); its
    # cells, the six legs here, are reported as n_legs.
    assert "n_events=2 n_legs=6 " in r.notes, r.notes
    assert r.n_observations == 2, r.notes
    # The mean over events of each event's mean cell Brier. Both events have three
    # cells, so this also equals the old per-leg mean.
    good = (0.2**2 + 0.3**2 + 0.4**2) / 3
    skipped = (0.1**2 + 0.1**2 + 0.2**2) / 3
    assert r.ic == pytest.approx(1 - (good + skipped) / 2), r.notes
    assert "incomplete_pass_events=1 unpriced_legs=1" in r.notes, r.notes
    assert "event_not_exactly_one_yes" not in r.notes, r.notes


# ── the archive fallback (tau, round 2): a 404 means "gone" only from the ARCHIVE ──────
# The capture asks the archive after a live 404, so `http_status = 404` now means two
# things: at the archive's URL, neither endpoint returned the market; at the live URL, a
# row from before the fallback, which proves nothing about the archive.


def test_a_live_only_404_is_not_proven_gone_and_is_asked_again(
    db: Any, seeded: Any, capsys: Any
) -> None:
    """The 143 tickers the 2026-09-18 run captured are live-only 404s: not proven gone
    (not quarantined), and still asked about (--capture-missing counts them), while an
    archive 404 is both proven gone and excluded from the re-ask."""
    live_id, live_contract = seeded.ledger("LIVE404", outcome=True)
    seeded.determination(
        live_contract, venue_result=None, http_status=404, venue_status="",
        source_url=_live(live_contract),
    )  # fmt: skip
    arch_id, arch_contract = seeded.ledger("ARCH404", outcome=True)
    seeded.determination(
        arch_contract, venue_result=None, http_status=404, venue_status="",
        source_url=_archive(arch_contract),
    )  # fmt: skip

    _run("--capture-missing")  # no --apply: reports, never fetches
    out = capsys.readouterr().out
    assert "--capture-missing: 1 contract(s) have no usable finalized determination." in out, out
    # The exact set it would ask: the live-only ticker, never the archive-404 one.
    asked = {r[0] for r in db.fetch_all(_mod()._UNCAPTURED_SQL, (DOMAIN, DOMAIN, DOMAIN))}
    assert asked == {live_contract}, asked

    _run("--quarantine-proven-gone", "--apply")
    assert seeded.row(live_id)["quarantined"] is False, "a live-only 404 was read as gone"
    assert seeded.row(arch_id)["quarantined"] is True, "an archive 404 was not read as gone"


def test_no_release_merely_because_a_ticker_stopped_being_proven_gone(seeded: Any) -> None:
    """CONTROL. A row quarantined under the owned 404 reason on a LIVE-only 404: after the
    fallback its ticker is no longer 'proven gone', but release is decided by DATA, a
    usable binary verdict (`_RELEASE_WHERE`), so with none on record it stays quarantined."""
    reason = f"{OWNED_404_REASON_PREFIX} for this ticker — a captured lookup found no such market"
    prediction_id, contract_id = seeded.ledger(
        "STILLQ", outcome=True, quarantined=True, quarantine_reason=reason
    )
    seeded.determination(
        contract_id, venue_result=None, http_status=404, venue_status="",
        source_url=_live(contract_id),
    )  # fmt: skip

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, f"released without a verdict: {row}"
    assert row["quarantine_reason"] == reason, row


def test_the_new_quarantine_reason_is_owned_by_the_release_path(seeded: Any) -> None:
    """The reworded reason ("... neither the live endpoint nor the archive ...") starts
    with the owned 404 prefix, so a later usable verdict releases it."""
    prediction_id, contract_id = seeded.ledger(
        "NEWREASON", outcome=True, quarantined=True, quarantine_reason=_mod()._QUARANTINE_REASON
    )
    assert "neither the live endpoint nor the archive" in _mod()._QUARANTINE_REASON
    seeded.determination(contract_id, venue_result="yes")

    _run("--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is False, f"a verdict did not release the new reason: {row}"


def test_a_live_only_404_does_not_restate_a_geometry_reason(seeded: Any) -> None:
    """`_RESTATE_REASON_SQL` cites 404 evidence in the new reason ("neither the live endpoint
    nor the archive"), so a LIVE-only 404 (a row from before the archive fallback) is not
    that evidence: the geometry-era reason stays as it was, and the row stays quarantined."""
    prediction_id, contract_id = seeded.ledger(
        "NORESTATE", outcome=True, quarantined=True, quarantine_reason=OWNED_GEOMETRY_REASON
    )
    seeded.determination(
        contract_id, venue_result=None, http_status=404, venue_status="",
        source_url=_live(contract_id),
    )  # fmt: skip

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, row
    assert row["quarantine_reason"] == OWNED_GEOMETRY_REASON, f"restated on a live-only 404: {row}"


@pytest.mark.parametrize("later", ["void", "contradictory"])
def test_a_later_usable_capture_keeps_the_geometry_reason(seeded: Any, later: str) -> None:
    """The restated reason says "no usable determination exists". After an archive 404, a
    LATER usable capture makes that false: a non-binary verdict (void), or contradictory
    yes/no captures. The row keeps its geometry-era reason (and, having no settled binary
    verdict, stays quarantined): the restatement carries _PROVEN_GONE_SQL's guard."""
    prediction_id, contract_id = seeded.ledger(
        f"LATER{later.upper()}", outcome=True, quarantined=True,
        quarantine_reason=OWNED_GEOMETRY_REASON,
    )  # fmt: skip
    seeded.determination(
        contract_id, venue_result=None, http_status=404, venue_status="",
        source_url=_archive(contract_id),
    )  # fmt: skip
    if later == "void":
        seeded.determination(contract_id, venue_result="void")
    else:
        seeded.determination(contract_id, venue_result="yes")
        seeded.determination(contract_id, venue_result="no")

    _run("--quarantine-proven-gone", "--apply")
    row = seeded.row(prediction_id)
    assert row["quarantined"] is True, row
    assert row["quarantine_reason"] == OWNED_GEOMETRY_REASON, (
        f"restated despite a usable capture: {row}"
    )
