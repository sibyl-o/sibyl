"""Weather's observation rows are WRITTEN by this PR; no reader is cut over yet.

Decision on PR #2014 (2026-09-07, option c): land the recorder, keep every CRPS /
completeness / doctor reader on exactly the cohort it reads on main today, and
flip the readers in a SECOND PR once the observation cohort is measurable —
**n >= 100 settled observation events, or 30 days of accrual, whichever comes
first — then the operator decides.**

The observation rows carry the SAME `(model_id, model_version, domain)` tuple as
the decision rows — `_record_alpha_prediction` takes model_id from the trader's
config, not from the signal — so `strategy = 'weather_baseline'` and
`record_only = TRUE` (both persisted ledger columns) are the only discriminators.
The recorder must keep writing them, and until the cutover no reader here may
key on them. These pins make the cutover a conscious act: the PR that flips a
reader has to delete one of them.

The one reader change that DOES land is weather's stale-open window, and that is
a derivation from the live ledger, not a relaxation (see the comment beside
`STALE_OPEN_THRESHOLD_HOURS["weather"]`).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

#: The discriminator the cutover PR will key on. Pinned here as a string so a
#: rename in the recorder cannot silently strand the readers' future predicate.
_OBSERVATION_STRATEGY = "weather_baseline"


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
    """The readers stay on the decision-row cohort main reads today.

    Cutting the CRPS readers over now would zero the only existing weather
    series (~27 rows) for a population no live gate reads — a measurement
    regression under ADR-021/027, not honesty. The observation rows are
    excluded from every series until the cutover PR flips these readers.
    """

    @pytest.mark.parametrize("name", sorted(_reader_literals()))
    def test_no_reader_keys_on_the_observation_strategy_yet(self, name):
        sql = " ".join(_reader_literals()[name].split())
        assert _OBSERVATION_STRATEGY not in sql, (
            f"{name} keys on the observation cohort — that is the cutover PR's "
            "change, gated on n >= 100 settled observation events or 30 days"
        )

    @pytest.mark.parametrize(
        "name",
        [
            "scoreboard._CRPS_LEDGER_SELECT",
            "scoreboard._EVENT_PARTITION_SETTLED",
            "scoreboard._SCALAR_LEDGER_SELECT",
        ],
    )
    def test_the_scoreboard_cohort_reads_carry_no_record_only_predicate(self, name):
        """The completeness gate (`_partition_incomplete`) runs one line before
        the CRPS read and must count the same population its scorer reads;
        narrowing either one alone is the population asymmetry the cutover PR
        has to change on BOTH at once. Crypto's scalar read has BOTH row kinds
        and must keep reading both regardless."""
        assert "record_only" not in _reader_literals()[name]


class TestTheRecorderWritesWhatTheCutoverWillKeyOn:
    """The recorder → future-reader contract: the discriminators the cutover PR
    will filter on must be exactly what `build_observation_signals` stamps."""

    def test_observation_rows_carry_the_strategy_and_record_only_discriminators(self):
        from sibyl.domains.weather.baseline_observations import build_observation_signals

        seen = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)
        signals, funnel = build_observation_signals(
            contract_ids=["KXHIGHNY-26AUG27-B84.5"],
            probability_for=lambda cid: 0.43,
            quote_for=lambda cid: (40, 45, seen, 3.0),
            now=seen,
            snapshot_key="gen1",
        )
        assert funnel["recorded"] == 1
        (sig,) = signals
        assert sig.strategy == _OBSERVATION_STRATEGY
        assert sig.metadata["record_only"] is True
        assert sig.metadata["observation"] is True
        assert sig.quantity == 0
