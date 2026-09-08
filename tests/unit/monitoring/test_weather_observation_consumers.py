"""Weather's observation rows are WRITTEN by this PR; the weather readers keep the
decision-row cohort.

Decision on PR #2014 (2026-09-07, option c): land the recorder, keep the CRPS /
completeness readers on exactly the cohort main reads today, and flip them in a
SECOND PR once the observation cohort is measurable — **n >= 100 settled
observation events, or 30 days of accrual, whichever comes first — then the
operator decides.**

The observation rows carry the SAME `(model_id, model_version, domain)` tuple as
the decision rows — `_record_alpha_prediction` takes model_id from the trader's
config, not from the signal — so `strategy = 'weather_baseline'` and
`record_only = TRUE` (both persisted ledger columns) are the only discriminators.
Main's readers filter only `is_backtest` / `quarantined`, so with an EMPTY reader
diff the weather series would read the UNION of both cohorts the moment an
observation row settled. Keeping the cohort pure therefore IS a reader change:
the weather reads exclude `record_only` rows (scoped so crypto — where EVERY row
is record_only — is byte-behaviour-unchanged). No reader keys on the strategy;
that is the cutover PR's predicate.

The literals are executed here by SQLite (stdlib; same predicate text — `COALESCE`,
`FILTER`, `NULLS LAST`) over a minimal `alpha_event_ledger`, so the split is
proven by a SQL engine rather than by a Python fake that would mirror the very
predicate under test. Postgres parity is the integration suite's job.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

import pytest

#: The discriminator the cutover PR will key on. Pinned here as a string so a
#: rename in the recorder cannot silently strand the readers' future predicate.
_OBSERVATION_STRATEGY = "weather_baseline"

_WEATHER = ("weather_v2", 2, "weather")
_CRYPTO = ("crypto_v16b", 1, "crypto")
_T0 = "2026-08-27T12:00:00+00:00"
_T1 = "2026-08-28T20:00:00+00:00"
_T2 = "2026-08-29T20:00:00+00:00"


class TestMeasurementHealth:
    def test_the_weather_stale_open_window_exceeds_its_settlement_latency(self):
        """Measured on the live ledger: p95 time-to-resolution is 304.7h, because
        the scanned universe spans a 7-day horizon. At 48h the check aged the
        majority of CORRECT rows and would have called it 'a settlement-stream
        drop' — a wrong number AND a wrong diagnosis."""
        from sibyl.monitoring.measurement_health import STALE_OPEN_THRESHOLD_HOURS

        assert STALE_OPEN_THRESHOLD_HOURS["weather"] > 304.7
        # The derived value, pinned: p95 304.7h + ~1d grace, rounded to 14d.
        assert STALE_OPEN_THRESHOLD_HOURS["weather"] == 336
        # the other domains are genuinely same-day and must stay tight
        assert STALE_OPEN_THRESHOLD_HOURS["mlb"] == 48
        assert STALE_OPEN_THRESHOLD_HOURS["nfl"] == 48
        assert STALE_OPEN_THRESHOLD_HOURS["nhl"] == 48


def _reader_literals() -> dict[str, str]:
    from sibyl.doctor.probes.ledger import _LEDGER_AGGREGATE_SQL
    from sibyl.monitoring.measurement_health import (
        _INCOMPLETE_EVENTS_SELECT,
        _LEDGER_HEALTH_SELECT,
    )
    from sibyl.monitoring.scoreboard import (
        _CRPS_LEDGER_SELECT,
        _EVENT_PARTITION_SETTLED,
        _SCALAR_LEDGER_SELECT,
    )

    return {
        "scoreboard._CRPS_LEDGER_SELECT": _CRPS_LEDGER_SELECT,
        "scoreboard._EVENT_PARTITION_SETTLED": _EVENT_PARTITION_SETTLED,
        "scoreboard._SCALAR_LEDGER_SELECT": _SCALAR_LEDGER_SELECT,
        "measurement_health._LEDGER_HEALTH_SELECT": _LEDGER_HEALTH_SELECT,
        "measurement_health._INCOMPLETE_EVENTS_SELECT": _INCOMPLETE_EVENTS_SELECT,
        "doctor.probes.ledger._LEDGER_AGGREGATE_SQL": _LEDGER_AGGREGATE_SQL,
    }


class TestReadersAreNotCutOver:
    """No reader keys on the observation STRATEGY yet — that is the cutover PR's
    predicate, gated on n >= 100 settled observation events or 30 days."""

    @pytest.mark.parametrize("name", sorted(_reader_literals()))
    def test_no_reader_keys_on_the_observation_strategy_yet(self, name):
        sql = " ".join(_reader_literals()[name].split())
        assert _OBSERVATION_STRATEGY not in sql, (
            f"{name} keys on the observation cohort — that is the cutover PR's "
            "change, gated on n >= 100 settled observation events or 30 days"
        )


# ── The weather readers executed over a real (SQLite) alpha_event_ledger ──────

_COLUMNS = (
    "model_id",
    "model_version",
    "domain",
    "contract_id",
    "event_ticker",
    "strategy",
    "record_only",
    "is_backtest",
    "quarantined",
    "predicted_prob",
    "outcome",
    "predicted_at",
    "settled_at",
    "horizon_bucket",
    "realized_value",
    "floor_strike",
    "cap_strike",
    "strike_type",
    "side",
    "market_price_cents",
    # Migration 066. This fixture is a MODEL of the real table, so a column the
    # readers select has to exist here or the literals cannot execute — which is
    # exactly how this file caught the approval-counter reads at rebase time,
    # where a textual auto-merge saw no conflict. Rows default to the migration's
    # own `NOT NULL DEFAULT 0`: none of them is an approval, and this file's
    # subject is cohort membership, not approvals.
    "approval_count",
)


def _row(
    identity: tuple[str, int, str],
    contract_id: str,
    *,
    event: str,
    settled: bool,
    record_only: bool | None = False,
    strategy: str = "directional",
    settled_at: str = _T1,
) -> dict[str, Any]:
    model_id, model_version, domain = identity
    return {
        "model_id": model_id,
        "model_version": model_version,
        "domain": domain,
        "contract_id": contract_id,
        "event_ticker": event,
        "strategy": strategy,
        "record_only": record_only,
        "is_backtest": False,
        "quarantined": False,
        "predicted_prob": 0.6,
        "outcome": True if settled else None,
        "predicted_at": _T0,
        "settled_at": settled_at if settled else None,
        "horizon_bucket": "all",
        "realized_value": 80.5 if settled else None,
        "floor_strike": None,
        "cap_strike": None,
        "strike_type": None,
        "side": "yes",
        "market_price_cents": 55,
        "approval_count": 0,
    }


def _observation(contract_id: str, *, event: str, settled: bool, settled_at: str = _T1):
    """What `build_observation_signals` → `_record_alpha_prediction` persists."""
    return _row(
        _WEATHER,
        contract_id,
        event=event,
        settled=settled,
        record_only=True,
        strategy=_OBSERVATION_STRATEGY,
        settled_at=settled_at,
    )


def _ledger(rows: list[dict[str, Any]]) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute(f"CREATE TABLE alpha_event_ledger ({', '.join(_COLUMNS)})")
    for r in rows:
        assert set(r) == set(_COLUMNS)
        con.execute(
            f"INSERT INTO alpha_event_ledger ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})",
            tuple(r.values()),
        )
    return con


def _run(con: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict]:
    # psycopg's ``%s`` placeholders → sqlite's ``?``; the literals carry no bare ``%``.
    assert "%" not in sql.replace("%s", "")
    return [dict(r) for r in con.execute(sql.replace("%s", "?"), params)]


# A weather event with a two-strike DECISION ladder (record_only NULL on one row,
# FALSE on the other — the pre-migration-054 and post-054 shapes of a decision row)
# and a five-strike OBSERVATION ladder over the same event under the same identity,
# one observation leg still OPEN; plus an observation-ONLY event; plus a crypto
# partition where — as in production — EVERY row is record_only, one leg open.
_E1 = "WX:HIGH:26AUG27:NY"
_E2 = "WX:HIGH:26AUG28:NY"
_C1 = "KXBTCD-26AUG27"


def _fixture_rows() -> list[dict[str, Any]]:
    decision = [
        {**_row(_WEATHER, "KXHIGHNY-26AUG27-B84.5", event=_E1, settled=True), "record_only": None},
        _row(_WEATHER, "KXHIGHNY-26AUG27-B86.5", event=_E1, settled=True, record_only=False),
    ]
    observations = [
        _observation(f"KXHIGHNY-26AUG27-B{s}", event=_E1, settled=True) for s in (80.5, 82.5, 84.5)
    ] + [
        _observation("KXHIGHNY-26AUG27-B86.5", event=_E1, settled=True),
        _observation("KXHIGHNY-26AUG27-B88.5", event=_E1, settled=False),
        # An observation-ONLY event, settled LATER than every decision row: it would
        # own the top recency slot if the ranking subquery saw it.
        _observation("KXHIGHNY-26AUG28-B84.5", event=_E2, settled=True, settled_at=_T2),
    ]
    crypto = [
        _row(_CRYPTO, f"{_C1}-B{k}", event=_C1, settled=True, record_only=True)
        for k in ("60000", "61000")
    ] + [_row(_CRYPTO, f"{_C1}-T62000", event=_C1, settled=False, record_only=True)]
    return decision + observations + crypto


@pytest.fixture
def ledger() -> sqlite3.Connection:
    con = _ledger(_fixture_rows())
    yield con
    con.close()


class TestWeatherReadersExcludeObservationRows:
    """A weather observation row (`record_only = TRUE`, `strategy = 'weather_baseline'`)
    does NOT enter the CRPS series or the completeness count; a decision row
    (`record_only` NULL or FALSE) does."""

    def test_crps_read_returns_only_the_decision_rows(self, ledger):
        from sibyl.monitoring.scoreboard import _CRPS_LEDGER_SELECT

        rows = _run(ledger, _CRPS_LEDGER_SELECT, (*_WEATHER, *_WEATHER, 10))
        assert sorted(r["contract_id"] for r in rows) == [
            "KXHIGHNY-26AUG27-B84.5",
            "KXHIGHNY-26AUG27-B86.5",
        ]
        # The observation-only event never enters the recency ranking either.
        assert {r["scalar_bracket_event_id"] for r in rows} == {_E1}
        # ... and the SELECT list still carries what the CRPS scorer parses.
        assert {"realized_value", "predicted_prob", "outcome"} <= set(rows[0])

    def test_completeness_gate_counts_the_decision_ladder_only(self, ledger):
        """Same population as the read: the open observation leg must NOT hold the
        fully-settled decision ladder in `partition incomplete` forever."""
        from sibyl.monitoring.scoreboard import _EVENT_PARTITION_SETTLED

        (row,) = _run(ledger, _EVENT_PARTITION_SETTLED, (_E1, *_WEATHER))
        assert (row["legs"], row["settled"]) == (2, 2)
        (row,) = _run(ledger, _EVENT_PARTITION_SETTLED, (_E2, *_WEATHER))
        assert (row["legs"], row["settled"]) == (0, 0)  # observation-only: fails open

    def test_health_incomplete_count_matches_the_gate(self, ledger):
        from sibyl.monitoring.measurement_health import _INCOMPLETE_EVENTS_SELECT

        by_domain = {
            r["domain"]: r["n_incomplete_events"] for r in _run(ledger, _INCOMPLETE_EVENTS_SELECT)
        }
        assert (
            by_domain.get("weather", 0) == 0
        )  # the open observation leg is not a partial partition
        assert by_domain["crypto"] == 1  # crypto's open record_only leg still is

    def test_a_settled_observation_row_alone_produces_no_cohort(self):
        """The first observation settlements land BEFORE any cutover: an
        observation-only ledger must read as empty, not as a 1-event series."""
        from sibyl.monitoring.scoreboard import _CRPS_LEDGER_SELECT, _EVENT_PARTITION_SETTLED

        con = _ledger([_observation("KXHIGHNY-26AUG28-B84.5", event=_E2, settled=True)])
        try:
            assert _run(con, _CRPS_LEDGER_SELECT, (*_WEATHER, *_WEATHER, 10)) == []
            (row,) = _run(con, _EVENT_PARTITION_SETTLED, (_E2, *_WEATHER))
            assert (row["legs"], row["settled"]) == (0, 0)
        finally:
            con.close()


class TestCryptoRecordOnlyRowsAreStillRead:
    """Every crypto ledger row is `record_only = TRUE` (crypto paper is observe-only,
    `LiveTrader._record_crypto_full_ladder`), so the crypto RPS path DEPENDS on
    record_only rows being present. The weather exclusion must not reach it."""

    def test_scalar_read_still_returns_every_record_only_bracket(self, ledger):
        from sibyl.monitoring.scoreboard import _SCALAR_LEDGER_SELECT

        rows = _run(ledger, _SCALAR_LEDGER_SELECT, (*_CRYPTO, *_CRYPTO, 10))
        assert len(rows) == 3  # 2 settled + the open leg the completeness gate waits on
        assert {r["scalar_bracket_event_id"] for r in rows} == {_C1}

    def test_partition_gate_still_counts_every_record_only_leg(self, ledger):
        from sibyl.monitoring.scoreboard import _EVENT_PARTITION_SETTLED

        (row,) = _run(ledger, _EVENT_PARTITION_SETTLED, (_C1, *_CRYPTO))
        assert (row["legs"], row["settled"]) == (3, 2)  # incomplete — as before

    def test_scalar_read_carries_no_record_only_predicate(self):
        from sibyl.monitoring.scoreboard import _SCALAR_LEDGER_SELECT

        assert "record_only" not in _SCALAR_LEDGER_SELECT


class TestTheRecorderWritesWhatTheReadersExclude:
    """The recorder → reader contract: the discriminators the readers (now) and the
    cutover PR (later) filter on must be exactly what `build_observation_signals`
    stamps."""

    def test_observation_rows_carry_the_strategy_and_record_only_discriminators(self):
        from sibyl.domains.weather.baseline_observations import (
            ObservedQuote,
            build_observation_signals,
        )

        seen = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)
        signals, funnel = build_observation_signals(
            contract_ids=["KXHIGHNY-26AUG27-B84.5"],
            probability_for=lambda cid: 0.43,
            quote_for=lambda cid: ObservedQuote(40, 45, seen, 3.0, "kalshi_live", True),
            now=seen,
            snapshot_key="t84.00s3.20-20260827T120000.000000",
        )
        assert funnel["recorded"] == 1
        (sig,) = signals
        assert sig.strategy == _OBSERVATION_STRATEGY
        assert sig.metadata["record_only"] is True
        assert sig.metadata["observation"] is True
        assert sig.quantity == 0
