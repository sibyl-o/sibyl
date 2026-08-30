"""Readers must not misread weather's unselected observation cohort.

The observation rows carry the SAME `(model_id, model_version, domain)` tuple as
the decision rows — `_record_alpha_prediction` takes model_id from the trader's
config, not from the signal — so every query keyed on that tuple sees both kinds.
`record_only` and `strategy` are the only discriminators, and four readers had
neither. Each of these pins one of them.

Found by adversarial verification of the recorder, not by any failing test: the
producer was correct in isolation and every consumer was correct before it
existed.
"""

from __future__ import annotations


class TestDoctorLedgerProbe:
    """The probe exists to compute a side-skew statistic (the 2026-07-31 inverted
    baseline incident). Observations are uniformly side='yes' by construction."""

    def _sql(self) -> str:
        from sibyl.doctor.probes.ledger import _LEDGER_AGGREGATE_SQL

        return " ".join(_LEDGER_AGGREGATE_SQL.split())

    def test_the_side_split_excludes_observations(self):
        """Counting them dilutes a genuine NO-skew toward zero and hides it from
        the _HEAVY_SKEW_FRACTION detector — the probe masking its own subject."""
        sql = self._sql()
        for alias in ("side_no_rows", "side_yes_rows", "side_null_rows"):
            head = sql[: sql.index(f"AS {alias}")]
            clause = head[head.rindex("COUNT(*) FILTER") :]
            assert "NOT strategy = 'weather_baseline'" in clause, alias

    def test_the_placeholder_price_check_excludes_observations(self):
        """50c is the 'paper daemon had no quote' sentinel. An observation on a
        49/51 book mids to exactly 50 while carrying a validated two-sided quote,
        so counting it is a false positive in the unscoreable-price finding."""
        sql = self._sql()
        head = sql[: sql.index("AS placeholder_price_rows")]
        clause = head[head.rindex("COUNT(*) FILTER") :]
        assert "NOT strategy = 'weather_baseline'" in clause

    def test_observations_count_as_REAL_not_as_shadow(self):
        """`record_only` means 'shadow' to this probe. Weather's observations are
        the PRIMARY cohort — classifying them as shadow lets newest_real_settled_at
        age on any stretch where nothing cleared min_edge_cents, and the probe
        pages CRITICAL for a book that is working normally."""
        sql = self._sql()
        assert "COALESCE(record_only, FALSE) = FALSE OR strategy = 'weather_baseline'" in sql


class TestMeasurementHealth:
    def test_the_weather_stale_open_window_exceeds_its_settlement_latency(self):
        """Measured on the live ledger: p95 time-to-resolution is 304.7h, because
        the scanned universe spans a 7-day horizon. At 48h the check aged the
        majority of CORRECT rows and would have called it 'a settlement-stream
        drop' — a wrong number AND a wrong diagnosis."""
        from sibyl.monitoring.measurement_health import STALE_OPEN_THRESHOLD_HOURS

        assert STALE_OPEN_THRESHOLD_HOURS["weather"] > 304.7
        # the other domains are genuinely same-day and must stay tight
        assert STALE_OPEN_THRESHOLD_HOURS["mlb"] == 48
        assert STALE_OPEN_THRESHOLD_HOURS["nfl"] == 48

    def test_the_cardinality_guard_counts_what_the_series_counts(self):
        """The weather CRPS series is computed over observations only. A guard
        measuring against the union compares to a strictly larger denominator and
        goes SLACK — failing in the direction that detects nothing."""
        from sibyl.monitoring.measurement_health import (
            _INCOMPLETE_EVENTS_SELECT,
            _LEDGER_HEALTH_SELECT,
        )

        for sql in (_LEDGER_HEALTH_SELECT, _INCOMPLETE_EVENTS_SELECT):
            assert "domain <> 'weather' OR strategy = 'weather_baseline'" in sql

    def test_other_domains_are_not_narrowed(self):
        """The predicate must be weather-scoped: narrowing every domain to a
        strategy that only weather writes would empty the guard everywhere."""
        from sibyl.monitoring.measurement_health import _LEDGER_HEALTH_SELECT

        assert "domain <> 'weather'" in _LEDGER_HEALTH_SELECT


class TestScoreboardPopulations:
    def test_the_crps_gate_and_scorer_read_the_same_population(self):
        """`_partition_incomplete` runs one line before the CRPS read. Counting
        decision legs there lets a single unsettled decision leg block an event
        whose observation ladder is fully settled — and those are exactly the
        events that traded."""
        from sibyl.monitoring.scoreboard import (
            _CRPS_LEDGER_SELECT,
            _EVENT_PARTITION_SETTLED_OBSERVATIONS,
        )

        assert "COALESCE(record_only, FALSE) = TRUE" in _CRPS_LEDGER_SELECT
        assert "COALESCE(record_only, FALSE) = TRUE" in _EVENT_PARTITION_SETTLED_OBSERVATIONS

    def test_crypto_scalar_reads_are_untouched(self):
        """Crypto has BOTH row kinds and its scorer reads both, so narrowing its
        gate would silently shrink a working series."""
        from sibyl.monitoring.scoreboard import _EVENT_PARTITION_SETTLED, _SCALAR_LEDGER_SELECT

        assert "record_only" not in _SCALAR_LEDGER_SELECT
        assert "record_only" not in _EVENT_PARTITION_SETTLED
