"""The ledger probe is tested against the numbers from the incident it exists for.

On 2026-07-31 the crypto market baseline was inverted for ~99% of its rows:
1,049,102 settled ``side='no'`` against 10,165 ``side='yes'``, with
``market_price_cents`` read as P(YES) throughout. The regression test that
matters here is not "the code runs" — it is that THOSE COUNTS produce a finding
loud enough to stop someone from trusting the baseline.

Everything runs against a fake DB. There is no database on a dev laptop and none
in CI's unit lane, and a test that only passes on gmk is not a test.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.doctor.probe import Finding, Probe, Severity, SkipProbe
from sibyl.doctor.probes.ledger import (
    _EXPECTED_DOMAINS,
    DomainStats,
    LedgerProbe,
    _staleness_sort_key,
    ineligible_severity,
    no_side_fraction,
    parse_domain_row,
    staleness_severity,
)

NOW = datetime(2026, 7, 31, 12, 0, tzinfo=UTC)

# Mirrors the probe's own list; a test that hard-codes its own copy would keep
# passing if a domain plugin were added and the probe never taught about it.
EXPECTED = _EXPECTED_DOMAINS


def _row(domain: str, **overrides):
    """One aggregate row, defaulting to a healthy domain.

    Defaults are deliberately clean so each test states only the one fact it is
    about, and a finding that fires must have fired on that fact.
    """
    row = {
        "domain": domain,
        "db_now": NOW,
        "settled_rows": 1000,
        "side_no_rows": 500,
        "side_yes_rows": 500,
        "side_null_rows": 0,
        "side_unrecognized_rows": 0,
        "placeholder_price_rows": 0,
        "null_price_rows": 0,
        "newest_settled_at": NOW - timedelta(hours=1),
    }
    row.update(overrides)
    return row


def _crypto_incident_row(**overrides):
    """The live gmk cohort as measured on 2026-07-31."""
    return _row(
        "crypto",
        settled_rows=1_059_267,
        side_no_rows=1_049_102,
        side_yes_rows=10_165,
        **overrides,
    )


class FakeDB:
    """Stands in for SibylDatabase, recording every statement it is asked to run.

    Recording is not incidental: the read-only and aggregate-only rules are
    contract, so the tests assert on the SQL that actually executed rather than
    on a promise in a docstring.
    """

    def __init__(self, rows=None, *, table_present=True, raises=None):
        self.rows = rows if rows is not None else []
        self.table_present = table_present
        self.raises = raises
        self.queries: list[str] = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append(query)
        if self.raises is not None:
            raise self.raises
        if "to_regclass" in query:
            return [{"table_present": self.table_present}]
        return self.rows


def _all_domains(domain: str | None = None, **overrides):
    """Rows for all 7 expected domains, optionally overriding one of them.

    Used wherever a test is about something OTHER than absence: a fake holding
    one domain legitimately trips the "6 of 7 domains have 0 settled rows" WARN,
    which would then mask the severity the test is actually asserting.
    """
    rows = [_row(d) for d in EXPECTED]
    if domain is not None:
        rows = [_row(d, **overrides) if d == domain else _row(d) for d in EXPECTED]
    return rows


def _by_measured_key(findings: list[Finding], key: str) -> Finding:
    """Select a finding by a key only that check publishes.

    Structural rather than substring selection: a headline is prose that varies
    with severity, so matching on it makes tests fail for the wrong reasons.
    """
    matches = [f for f in findings if key in f.measured]
    assert matches, f"no finding publishing {key!r} in {[f.headline for f in findings]}"
    return matches[0]


def _find(findings: list[Finding], token: str) -> Finding:
    """Pick the one finding whose headline or inferred names ``token``."""
    matches = [f for f in findings if token in f.headline or token in (f.inferred or "")]
    assert matches, f"no finding mentioning {token!r} in {[f.headline for f in findings]}"
    return matches[0]


def _skew(findings: list[Finding]) -> Finding:
    matches = [f for f in findings if any(k.endswith("_side_no_rows") for k in f.measured)]
    assert matches, f"no side-skew finding in {[f.headline for f in findings]}"
    return matches[0]


def _placeholder(findings: list[Finding]) -> Finding:
    return _by_measured_key(findings, "placeholder_price_rows_total")


def _nulls(findings: list[Finding]) -> Finding:
    return _by_measured_key(findings, "null_price_rows_total")


def _freshness(findings: list[Finding]) -> Finding:
    return _by_measured_key(findings, "db_now")


class TestSkipsWhenItCannotRunHere:
    """A skip is "not here", never "all clear" — so each of these must RAISE."""

    def test_skips_when_database_is_unreachable(self):
        probe = LedgerProbe(db=FakeDB(raises=OSError("could not connect to server")))
        with pytest.raises(SkipProbe, match="database unreachable"):
            probe.run()

    def test_skips_when_sibyl_db_cannot_be_imported(self, monkeypatch):
        """The dev-laptop default path: no psycopg2, no configuration, no DB."""
        monkeypatch.setitem(sys.modules, "sibyl.db", None)
        with pytest.raises(SkipProbe, match="sibyl.db is unavailable"):
            LedgerProbe().run()

    def test_skips_when_get_db_raises(self, monkeypatch):
        # psycopg2 lives in an optional extra, so `sibyl.db` is not importable in
        # a minimal venv. Skip rather than error there — this test is about the
        # unconfigured-DB path, and the missing-import path is covered above.
        sibyl_db = pytest.importorskip("sibyl.db")
        monkeypatch.setattr(
            sibyl_db, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("no DB_HOST"))
        )
        with pytest.raises(SkipProbe, match="no database configured"):
            LedgerProbe().run()

    def test_skips_when_the_table_does_not_exist(self):
        probe = LedgerProbe(db=FakeDB(table_present=False))
        with pytest.raises(SkipProbe, match="does not exist"):
            probe.run()

    def test_skip_is_raised_eagerly_not_at_iteration(self):
        """run() must not be a generator.

        A generator would defer the raise until something iterated it, so a
        caller doing `probe.run()` inside a try would see the skip escape
        somewhere else entirely.
        """
        probe = LedgerProbe(db=FakeDB(table_present=False))
        with pytest.raises(SkipProbe):
            probe.run()  # no list() around it


class TestNeverSilentlyClear:
    def test_empty_ledger_warns_rather_than_returning_nothing(self):
        """Zero findings would render as "checked, all clear" for a ledger that
        cannot support a single number."""
        findings = LedgerProbe(db=FakeDB(rows=[])).run()
        assert len(findings) == 1
        assert findings[0].severity is Severity.WARN
        assert findings[0].measured["settled_rows_total"] == 0

    def test_every_check_emits_a_finding_on_a_healthy_ledger(self):
        rows = [
            _row(d) for d in ("crypto", "economics", "equities", "mlb", "nfl", "nhl", "weather")
        ]
        findings = LedgerProbe(db=FakeDB(rows=rows)).run()
        # 5 since 2026-08-29: the shadow-masking check joins the four originals.
        assert len(findings) == 5
        assert all(f.measured for f in findings)


class TestSideSkew:
    def test_the_2026_07_31_crypto_cohort_is_reported_with_both_operands(self):
        findings = LedgerProbe(db=FakeDB(rows=[_crypto_incident_row()])).run()
        skew = _skew(findings)

        # Raw counts, not a ratio, in `measured` — the ratio is only allowed to
        # be stated because these are here.
        assert skew.measured["crypto_side_no_rows"] == 1_049_102
        assert skew.measured["crypto_side_yes_rows"] == 10_165
        assert "1,049,102" in skew.headline and "10,165" in skew.headline

        # And the conclusion a reader needs, under its own label.
        assert "99.0% NO-side" in skew.inferred
        assert "inverted" in skew.inferred

    def test_the_derived_percentage_never_appears_without_its_operands(self):
        """The design rule, asserted directly: a rate in `inferred` obliges both
        of its inputs to be in `measured`."""
        findings = LedgerProbe(db=FakeDB(rows=[_crypto_incident_row()])).run()
        skew = _skew(findings)
        assert "%" in skew.inferred
        assert "%" not in skew.headline
        numerator = skew.measured["crypto_side_no_rows"]
        denominator = numerator + skew.measured["crypto_side_yes_rows"]
        assert f"{numerator / denominator * 100:.1f}% NO-side" in skew.inferred

    def test_a_balanced_ledger_is_a_note_not_a_warn(self):
        findings = LedgerProbe(db=FakeDB(rows=[_row("mlb")])).run()
        skew = _skew(findings)
        assert skew.severity is Severity.NOTE
        assert "no domain is skewed past 90%" in skew.inferred

    def test_heavy_skew_alone_is_a_note(self):
        """A 99:1 split is a fact about the strategy mix; it is the consumer that
        turns it into a bug. NOTE is the honest severity."""
        findings = LedgerProbe(db=FakeDB(rows=[_crypto_incident_row()])).run()
        assert _skew(findings).severity is Severity.NOTE

    def test_null_sides_escalate_to_warn(self):
        rows = [_crypto_incident_row(side_null_rows=512)]
        skew = _skew(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert skew.severity is Severity.WARN
        assert skew.measured["crypto_side_null_rows"] == 512
        assert "fails closed" in skew.inferred
        assert "no usable side" in skew.headline

    def test_unrecognized_sides_escalate_the_same_way(self):
        """The converter rejects an unknown token exactly as it rejects NULL, so
        measuring them to different standards would misreport one."""
        rows = [_row("crypto", side_unrecognized_rows=7)]
        skew = _skew(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert skew.severity is Severity.WARN
        assert skew.measured["crypto_side_unrecognized_rows"] == 7

    def test_domains_with_unusable_sides_are_ordered_first(self):
        rows = [_row("mlb"), _row("crypto", side_null_rows=3)]
        skew = _skew(LedgerProbe(db=FakeDB(rows=rows)).run())
        keys = list(skew.measured)
        assert keys.index("crypto_settled_rows") < keys.index("mlb_settled_rows")


class TestUnscoreablePrices:
    def test_placeholder_share_past_the_threshold_warns(self):
        rows = [_row("crypto", settled_rows=1000, placeholder_price_rows=300)]
        finding = _placeholder(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert finding.severity is Severity.WARN
        assert finding.measured["crypto_placeholder_price_rows"] == 300
        assert finding.measured["crypto_settled_rows"] == 1000
        assert finding.measured["placeholder_sentinel_cents"] == 50
        assert "30.0%" in finding.inferred

    def test_a_small_placeholder_share_is_only_a_note(self):
        """4.9% was the live figure on the S1 skill map — real, but not enough to
        call the baseline unscoreable."""
        rows = [_row("crypto", settled_rows=1000, placeholder_price_rows=49)]
        finding = _placeholder(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert finding.severity is Severity.NOTE
        assert "4.9%" in finding.inferred

    def test_no_placeholders_is_ok_and_still_says_what_it_checked(self):
        finding = _placeholder(LedgerProbe(db=FakeDB(rows=[_row("nfl")])).run())
        assert finding.severity is Severity.OK
        assert finding.measured["placeholder_price_rows_total"] == 0
        assert "no settled row" in finding.headline

    def test_null_prices_are_counted_separately_from_placeholders(self):
        rows = [_row("weather", settled_rows=800, null_price_rows=400)]
        findings = LedgerProbe(db=FakeDB(rows=rows)).run()
        nulls = _nulls(findings)
        assert nulls.severity is Severity.WARN
        assert nulls.measured["weather_null_price_rows"] == 400
        assert "50.0%" in nulls.inferred
        # The placeholder check is unaffected; the two are distinct cohorts.
        assert _placeholder(findings).severity is Severity.OK

    def test_the_worst_domain_leads(self):
        rows = [
            _row("mlb", settled_rows=1000, placeholder_price_rows=10),
            _row("crypto", settled_rows=1000, placeholder_price_rows=900),
        ]
        finding = _placeholder(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert finding.headline.startswith("crypto:")
        assert finding.measured["placeholder_price_rows_total"] == 910


class TestFreshness:
    def test_a_stale_domain_warns_with_its_timestamps_shown(self):
        stale = NOW - timedelta(days=40)
        rows = _all_domains("nfl", newest_settled_at=stale)
        finding = _freshness(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert finding.severity is Severity.WARN
        # Both operands of the age, published raw.
        assert finding.measured["nfl_newest_settled_at"] == stale.isoformat()
        assert finding.measured["db_now"] == NOW.isoformat()
        # The age itself is derived, so it lives only in `inferred`.
        assert "nfl 40.0d" in finding.inferred
        assert "40.0d" not in finding.headline
        # Stalest first: the ordering is the triage.
        assert finding.headline.startswith("nfl last settled")

    def test_a_few_days_is_a_note_because_sports_settle_weekly(self):
        rows = _all_domains("mlb", newest_settled_at=NOW - timedelta(days=5))
        assert _freshness(LedgerProbe(db=FakeDB(rows=rows)).run()).severity is Severity.NOTE

    def test_a_fresh_ledger_is_ok(self):
        assert _freshness(LedgerProbe(db=FakeDB(rows=_all_domains())).run()).severity is Severity.OK

    def test_a_domain_absent_from_the_aggregate_is_reported_not_skipped(self):
        """A domain with zero settled rows produces no GROUP BY row. If the check
        only looked at returned rows it would pass by asking about nothing."""
        findings = LedgerProbe(db=FakeDB(rows=[_row("crypto")])).run()
        finding = _freshness(findings)
        assert finding.severity is Severity.WARN
        assert (
            finding.headline
            == "6 of 7 domains have 0 settled rows: economics, equities, mlb, nfl, nhl, weather"
        )
        assert "nfl" in finding.measured["domains_with_zero_settled_rows"]
        assert "crypto" not in finding.measured["domains_with_zero_settled_rows"]
        assert "computed on nothing" in finding.inferred

    def test_age_is_omitted_rather_than_guessed_when_clocks_are_incomparable(self):
        """A naive timestamp against an aware one must not yield an invented age."""
        rows = _all_domains("crypto", newest_settled_at=datetime(2026, 7, 30, 12, 0))
        finding = _freshness(LedgerProbe(db=FakeDB(rows=rows)).run())
        assert "crypto age-not-computable" in finding.inferred
        # It still publishes the raw timestamp it could not subtract.
        assert finding.measured["crypto_newest_settled_at"] == "2026-07-30T12:00:00"


class TestQueryDiscipline:
    def test_every_statement_is_a_read(self):
        db = FakeDB(rows=[_row("crypto")])
        LedgerProbe(db=db).run()
        assert db.queries
        for query in db.queries:
            assert query.strip().upper().startswith("SELECT")
            for verb in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE"):
                assert verb not in query.upper()

    def test_the_ledger_query_aggregates_and_never_selects_rows(self):
        """>1M rows: the result set must be one row per domain, capped."""
        db = FakeDB(rows=[_row("crypto")])
        LedgerProbe(db=db).run()
        ledger_sql = [q for q in db.queries if "alpha_event_ledger" in q and "to_regclass" not in q]
        assert len(ledger_sql) == 1, "the whole census must be one pass over the table"
        sql = ledger_sql[0]
        assert "GROUP BY domain" in sql
        assert "COUNT(*)" in sql
        assert "LIMIT" in sql
        assert "COALESCE(is_backtest, FALSE) = FALSE" in sql

    def test_the_population_filter_is_published_in_every_finding(self):
        """A count is meaningless without the cohort it counted."""
        findings = LedgerProbe(db=FakeDB(rows=[_row("crypto")])).run()
        for finding in findings:
            assert "settled_at IS NOT NULL" in finding.measured["population_filter"]

    def test_truncation_is_reported_rather_than_hidden(self):
        rows = [_row(f"junk{i}") for i in range(50)]
        findings = LedgerProbe(db=FakeDB(rows=rows)).run()
        finding = _find(findings, "row cap")
        assert finding.measured["domain_rows_returned"] == 50
        assert finding.measured["domain_row_limit"] == 50


class TestPureHelpers:
    """Classification split out from I/O so the live numbers pin without a DB."""

    def test_no_side_fraction_excludes_unusable_sides_from_the_denominator(self):
        stats = DomainStats(
            domain="crypto",
            settled_rows=1_059_267,
            side_no_rows=1_049_102,
            side_yes_rows=10_165,
            side_null_rows=999,
            side_unrecognized_rows=0,
            placeholder_price_rows=0,
            null_price_rows=0,
        )
        assert no_side_fraction(stats) == pytest.approx(1_049_102 / 1_059_267, abs=1e-6)
        assert stats.side_unusable_rows == 999

    def test_no_side_fraction_is_none_when_nothing_is_known(self):
        stats = DomainStats("x", 5, 0, 0, 5, 0, 0, 0)
        assert no_side_fraction(stats) is None

    @pytest.mark.parametrize(
        ("bad", "total", "expected"),
        [
            (0, 1000, Severity.OK),
            (1, 1000, Severity.NOTE),
            (249, 1000, Severity.NOTE),
            (250, 1000, Severity.WARN),
            (1000, 1000, Severity.WARN),
            (5, 0, Severity.NOTE),
        ],
    )
    def test_ineligible_severity_thresholds(self, bad, total, expected):
        assert ineligible_severity(bad, total) is expected

    @pytest.mark.parametrize(
        ("age_days", "expected"),
        [
            (0.0, Severity.OK),
            (2.9, Severity.OK),
            (3.0, Severity.NOTE),
            (13.9, Severity.NOTE),
            (14.0, Severity.WARN),
            (None, Severity.WARN),
        ],
    )
    def test_staleness_thresholds(self, age_days, expected):
        assert staleness_severity(age_days) is expected

    def test_an_incomputable_age_sorts_last_even_against_a_future_timestamp(self):
        """A clock-skewed row yields a NEGATIVE age. The "unknown" sentinel must
        still sort behind it, so it can never be mistaken for the stalest domain."""
        assert _staleness_sort_key(40.0) < _staleness_sort_key(1.0)
        assert _staleness_sort_key(-5.0) < _staleness_sort_key(None)
        assert _staleness_sort_key(40.0) < _staleness_sort_key(None)

    def test_missing_counts_coerce_to_zero_rather_than_crashing(self):
        """A diagnostic must not be the thing that raises during an incident."""
        stats = parse_domain_row({"domain": "crypto"})
        assert stats.settled_rows == 0
        assert stats.side_no_rows == 0
        assert stats.newest_settled_at is None


class TestProbeContract:
    def test_conforms_to_the_probe_protocol(self):
        assert isinstance(LedgerProbe(), Probe)

    def test_constructing_the_probe_touches_no_socket(self):
        """`sibyl doctor` builds every probe at import; only run() may connect."""
        probe = LedgerProbe()
        assert probe.name == "ledger"
        assert probe._db is None

    def test_every_finding_names_this_probe(self):
        findings = LedgerProbe(db=FakeDB(rows=[_row("crypto")])).run()
        assert {f.probe for f in findings} == {"ledger"}

    def test_every_finding_carries_a_remedy(self):
        """A finding an operator cannot act on is noise at 3am."""
        findings = LedgerProbe(db=FakeDB(rows=[_crypto_incident_row()])).run()
        assert all(f.remedy for f in findings)


# ── shadow-masked freshness (2026-08-29) ─────────────────────────────────────
#
# Crypto's REAL production stopped 2026-07-15 and its shadow forecaster kept
# emitting for six more weeks. Row counts, settlement freshness and 1,590
# scoreboard series all stayed green on shadow output alone, so the domain that
# looked healthiest in the system had been dead for six weeks.
#
# nfl died loudly — zero rows, immediately visible. Crypto died INVISIBLY. The
# probe could not tell the difference, because it never asked which rows were
# record_only.


def _dom(name, *, settled, real, newest, newest_real):
    return DomainStats(
        name,
        settled,
        0,
        0,
        settled,
        0,
        0,
        0,
        newest_settled_at=newest,
        real_rows=real,
        newest_real_settled_at=newest_real,
    )


def test_a_domain_fresh_only_on_shadow_rows_is_not_fresh():
    """The crypto case, exactly: settlements arriving today, but the newest
    REAL one six weeks old."""
    now = datetime(2026, 8, 29, tzinfo=UTC)
    f = LedgerProbe()._shadow_masking_finding(
        [
            _dom(
                "crypto",
                settled=1_850_000,
                real=29_260,
                newest=datetime(2026, 8, 28, tzinfo=UTC),
                newest_real=datetime(2026, 7, 15, tzinfo=UTC),
            ),
            _dom(
                "weather",
                settled=4_500,
                real=4_500,
                newest=datetime(2026, 8, 28, tzinfo=UTC),
                newest_real=datetime(2026, 8, 28, tzinfo=UTC),
            ),
        ],
        now,
    )
    assert f.severity is not Severity.OK
    assert "crypto" in f.headline
    assert "weather" not in f.headline
    assert f.measured["crypto_real_rows"] == 29_260
    assert f.measured["crypto_shadow_rows"] == 1_850_000 - 29_260


def test_a_domain_with_no_shadow_gap_passes():
    now = datetime(2026, 8, 29, tzinfo=UTC)
    f = LedgerProbe()._shadow_masking_finding(
        [
            _dom(
                "weather",
                settled=4_500,
                real=4_500,
                newest=datetime(2026, 8, 28, tzinfo=UTC),
                newest_real=datetime(2026, 8, 28, tzinfo=UTC),
            )
        ],
        now,
    )
    assert f.severity is Severity.OK


def test_a_domain_that_is_entirely_shadow_by_design_is_named_not_hidden():
    """equities writes record_only BY DESIGN — zero real rows ever. That is a
    different statement from 'it stopped', and the verdict must distinguish
    them rather than reporting the same thing for both."""
    now = datetime(2026, 8, 29, tzinfo=UTC)
    f = LedgerProbe()._shadow_masking_finding(
        [
            _dom(
                "equities",
                settled=1_210,
                real=0,
                newest=datetime(2026, 8, 25, tzinfo=UTC),
                newest_real=None,
            )
        ],
        now,
    )
    assert f.severity is not Severity.OK
    assert "equities" in f.headline
    assert "never" in f.inferred.lower()


def test_the_finding_carries_both_timestamps_it_compared():
    """A verdict must publish the numbers it divided."""
    now = datetime(2026, 8, 29, tzinfo=UTC)
    f = LedgerProbe()._shadow_masking_finding(
        [
            _dom(
                "crypto",
                settled=100,
                real=10,
                newest=datetime(2026, 8, 28, tzinfo=UTC),
                newest_real=datetime(2026, 7, 15, tzinfo=UTC),
            )
        ],
        now,
    )
    assert "2026-08-28" in str(f.measured["crypto_newest_settled_at"])
    assert "2026-07-15" in str(f.measured["crypto_newest_real_settled_at"])


def test_the_shadow_check_is_actually_WIRED_into_the_probe_run():
    """A finding nobody calls is the defect this whole workstream keeps finding.
    Assert the run assembles it, not merely that it exists."""
    import inspect as _inspect

    src = _inspect.getsource(LedgerProbe.run)
    assert "_shadow_masking_finding" in src


def test_parse_domain_row_carries_the_real_row_census():
    """Mutation testing found this gap: setting `real_rows=0` in the row mapper
    broke no test, so the parser could silently drop the column the whole check
    depends on and everything would still be green."""
    row = {
        "domain": "crypto",
        "settled_rows": 100,
        "side_no_rows": 90,
        "side_yes_rows": 10,
        "side_null_rows": 0,
        "side_unrecognized_rows": 0,
        "placeholder_price_rows": 0,
        "null_price_rows": 0,
        "newest_settled_at": datetime(2026, 8, 28, tzinfo=UTC),
        "real_rows": 7,
        "newest_real_settled_at": datetime(2026, 7, 15, tzinfo=UTC),
    }
    s = parse_domain_row(row)
    assert s.real_rows == 7
    assert s.newest_real_settled_at == datetime(2026, 7, 15, tzinfo=UTC)


def test_the_census_sql_actually_selects_the_real_row_columns():
    """And the SQL must emit them, or the mapper reads a key that is never there."""
    from sibyl.doctor.probes.ledger import _LEDGER_AGGREGATE_SQL

    # assert the FILTER, not just the alias — `0 AS real_rows` satisfies an
    # alias check while measuring nothing, which mutation testing demonstrated.
    sql = " ".join(_LEDGER_AGGREGATE_SQL.split())
    # "Real" means NOT A SHADOW, which is not the same as "not record_only".
    # Weather's unselected baseline writes record_only rows that ARE the primary
    # measurement cohort; classifying them as shadow would let
    # `newest_real_settled_at` age on any stretch where nothing cleared
    # min_edge_cents, and page CRITICAL for a book working normally.
    _REAL = "COALESCE(record_only, FALSE) = FALSE OR strategy = 'weather_baseline'"
    assert f"COUNT(*) FILTER ( WHERE {_REAL} ) AS real_rows" in sql
    assert f"MAX(settled_at) FILTER ( WHERE {_REAL} ) AS newest_real_settled_at" in sql
