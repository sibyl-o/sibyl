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

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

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
    assert "COUNT(*) FILTER (WHERE COALESCE(record_only, FALSE) = FALSE) AS real_rows" in sql
    assert (
        "MAX(settled_at) FILTER ( WHERE COALESCE(record_only, FALSE) = FALSE ) AS newest_real_settled_at"
        in sql
    )


# ── the record_only cutover: a CRITICAL that could never clear (2026-09-08) ───
#
# PR #1998 read `record_only = FALSE` as "a decision path acted" and reported
# crypto as STALLED-since-2026-07-15 at CRITICAL. Crypto's production had not
# stopped. Commit d296a1358 (2026-07-14, PR #1353) made
# `_record_crypto_full_ladders` the single writer of the crypto partition and
# tagged EVERY crypto row `record_only = True`, because crypto paper is
# observe-only and every row is therefore a forecast. The book kept trading
# through it — paper_ledger_events holds 1,902 crypto fills / 166,772 contracts
# over 2026-08-05..08-29.
#
# So `newest_real_settled_at` is frozen at 2026-07-15 forever, its age only
# grows, and the CRITICAL was unclearable by construction. PR #2072 routes
# doctor CRITICALs into the incident queue.
#
# The tests below fail on the pre-fix probe. Each one is mutation-verified.

from sibyl.doctor.probes.ledger import (  # noqa: E402
    LIVE,
    NEVER_REAL,
    RETIRED,
    RETIREMENT_UNKNOWN,
    SILENT,
    STALLED,
    UNMEASURABLE,
    ProductionCensus,
    Retirement,
    _decommission_aware,
    _resolve_production_census,
    classify_liveness,
    liveness_severity,
)

#: The live gmk cohort, `sibyl doctor run` / alpha_event_ledger, 2026-09-08.
LIVE_DB_NOW = datetime(2026, 9, 8, 16, 11, 50, 159868, tzinfo=UTC)
LIVE_COHORT = {
    "crypto": dict(
        settled=1_872_369,
        real=29_006,
        newest=datetime(2026, 8, 29, 12, 59, 20, 570999, tzinfo=UTC),
        newest_real=datetime(2026, 7, 15, 21, 59, 38, 357662, tzinfo=UTC),
    ),
    "economics": dict(
        settled=820,
        real=820,
        newest=datetime(2026, 8, 8, 13, 50, 52, 438181, tzinfo=UTC),
        newest_real=datetime(2026, 8, 8, 13, 50, 52, 438181, tzinfo=UTC),
    ),
    "mlb": dict(
        settled=1_283,
        real=1_283,
        newest=datetime(2026, 8, 11, 2, 12, 19, 512427, tzinfo=UTC),
        newest_real=datetime(2026, 8, 11, 2, 12, 19, 512427, tzinfo=UTC),
    ),
    "weather": dict(
        settled=5_355,
        real=5_346,
        newest=datetime(2026, 9, 8, 0, 11, 19, 65844, tzinfo=UTC),
        newest_real=datetime(2026, 9, 8, 0, 5, 45, 335078, tzinfo=UTC),
    ),
}


#: `get_production(domain)` on gmk, 2026-09-08, SIBYL_REGISTRY_BACKEND=pg. Six
#: of seven resolve; mlb's `mlb_20260712` was REVOKED 2026-08-08 after failing
#: its pre-registered ADR-025 look-1 verdict, and mlb has 58 registry entries
#: with none at `production`.
LIVE_REGISTRY = {
    "crypto": "crypto_v16b",
    "economics": "economics_bayesian_v3",
    "equities": "equities_v7",
    "mlb": None,
    "nfl": "nfl_lf4_20260711",
    "nhl": "nhl_honest_20260711",
    "weather": "weather_v2",
}


class FakeRegistry:
    """Stands in for ModelRegistry, recording which domains were asked about.

    Returns an object with a ``model_id`` rather than a bare string, because
    that is the shape ``ModelRegistry.get_production`` returns and a fake that
    does not model the API cannot catch a caller that misreads it.
    """

    def __init__(self, models=None, *, raises=None, backend="pg"):
        self._models = dict(models or {})
        self._raises = raises
        self._backend = backend
        self.asked: list[str] = []

    def get_production(self, domain):
        self.asked.append(domain)
        if self._raises is not None:
            raise self._raises
        model_id = self._models.get(domain)
        return SimpleNamespace(model_id=model_id, domain=domain) if model_id else None


def _live_stats():
    return [_dom(name, **kwargs) for name, kwargs in LIVE_COHORT.items()]


def _live_census():
    """The registry half of the live cohort, through the real resolver."""
    return _resolve_production_census(EXPECTED, FakeRegistry(LIVE_REGISTRY))


def _headline_group(finding: Finding, token: str) -> str:
    """The headline segment naming one verdict, or "" if it has none.

    Reads the RENDERED headline rather than an internal, because the headline is
    what a human acts on — a classifier returning the right token into prose
    that says something else is still a wrong report.
    """
    for part in finding.headline.split("; "):
        if f") {token.upper()}: " in part:
            return part
    return ""


class TestRecordingModeIsNotLiveness:
    """`record_only` is a recording-mode flag. Once it is constant for a domain
    it carries no liveness information, and the honest report says so."""

    def test_the_crypto_cutover_is_not_reported_as_a_stall(self):
        """THE DEFECT. Real rows frozen since the 2026-07-14 writer change,
        record-only rows still arriving. The pre-fix probe called this CRITICAL
        stalled; that asserts a death which did not happen."""
        f = LedgerProbe()._shadow_masking_finding(_live_stats(), LIVE_DB_NOW)
        assert "crypto" in _headline_group(f, UNMEASURABLE)
        # and crypto is in NEITHER critical group — that is the whole fix
        assert "crypto" not in _headline_group(f, SILENT)
        assert "crypto" not in _headline_group(f, STALLED)
        assert liveness_severity(UNMEASURABLE) is Severity.WARN
        assert liveness_severity(UNMEASURABLE) < Severity.CRITICAL

    def test_the_verdict_never_hardens_as_the_frozen_real_row_ages(self):
        """THE UNCLEARABILITY, stated directly. No crypto row will ever be
        written with record_only=FALSE again, so its real age only grows. A
        verdict that worsens with that age is unclearable by construction."""
        for extra_days in (0, 30, 365, 3650):
            verdict = classify_liveness(
                real_rows=29_006,
                settled_rows=1_872_369,
                real_age_days=54.8 + extra_days,  # crypto's real age on 2026-09-08
                any_age_days=0.5,  # record-only rows still arriving today
            )
            assert verdict == UNMEASURABLE, extra_days
            assert liveness_severity(verdict) < Severity.CRITICAL, extra_days

    def test_unmeasurable_differs_from_healthy_in_severity_and_in_text(self):
        healthy = LedgerProbe()._shadow_masking_finding(
            [_dom("weather", **LIVE_COHORT["weather"])], LIVE_DB_NOW
        )
        unmeasurable = LedgerProbe()._shadow_masking_finding(
            [_dom("crypto", **LIVE_COHORT["crypto"])], LIVE_DB_NOW
        )
        assert healthy.severity is Severity.OK
        assert unmeasurable.severity is Severity.WARN
        assert healthy.severity is not unmeasurable.severity

        # TEXT, not just severity: a reader must not be able to mistake one for
        # the other, and must not be able to read "unmeasurable" as "fine".
        assert "CANNOT" in (unmeasurable.inferred or "")
        assert "recording-mode" in (unmeasurable.inferred or "").lower()
        assert "cannot" not in (healthy.inferred or "").lower()
        assert UNMEASURABLE.upper() in unmeasurable.headline
        assert UNMEASURABLE.upper() not in healthy.headline

    def test_the_liveness_rule_names_no_domain_and_so_has_nothing_to_expire(self):
        """A waiver that is only a reason string cannot fail. This fix carries no
        allowlist at all: the predicate is structural, re-derived from live
        timestamps every run, and it stops applying the instant the domain
        writes one real row — so there is no name to whitelist and no date to go
        stale."""
        import inspect as _inspect

        src = _inspect.getsource(classify_liveness)
        for domain in _EXPECTED_DOMAINS:
            assert domain not in src, f"{domain!r} hardcoded into the liveness rule"
        assert "domain" not in _inspect.signature(classify_liveness).parameters


class TestDeathIsStillDetected:
    """The fix must not be a suppression. A domain that is actually dead has to
    keep producing a CRITICAL from THIS check."""

    def test_a_domain_whose_rows_stop_altogether_is_critical(self):
        """The death signature: nothing of ANY kind arriving. This needs no flag
        at all, which is exactly why it survives the flag being useless."""
        dead = datetime(2026, 7, 20, tzinfo=UTC)  # 50d before LIVE_DB_NOW
        f = LedgerProbe()._shadow_masking_finding(
            [_dom("nhl", settled=4_200, real=4_200, newest=dead, newest_real=dead)],
            LIVE_DB_NOW,
        )
        assert f.severity is Severity.CRITICAL
        assert "nhl" in _headline_group(f, SILENT)
        assert "producer stopped" in (f.inferred or "")

    def test_death_is_detected_even_when_every_row_was_record_only(self):
        """The hardest case, and the point of the whole design: a domain that
        NEVER wrote a real row still gets a CRITICAL when it goes silent. The
        detector cannot be defeated by the flag being constant, because it does
        not consult the flag."""
        dead = datetime(2026, 7, 20, tzinfo=UTC)
        f = LedgerProbe()._shadow_masking_finding(
            [_dom("crypto", settled=1_872_369, real=0, newest=dead, newest_real=None)],
            LIVE_DB_NOW,
        )
        assert f.severity is Severity.CRITICAL
        assert "crypto" in _headline_group(f, SILENT)

    def test_a_domain_that_dies_while_its_shadow_keeps_running_is_still_critical(self):
        """The ORIGINAL hazard, kept. Real rows stopped 5 days ago while
        record-only rows arrive today: the flag still splits two live
        populations, so this genuinely is a stall and must not be softened into
        'unmeasurable'."""
        f = LedgerProbe()._shadow_masking_finding(
            [
                _dom(
                    "weather",
                    settled=500_000,
                    real=250_000,
                    newest=LIVE_DB_NOW - timedelta(hours=2),
                    newest_real=LIVE_DB_NOW - timedelta(days=5),
                )
            ],
            LIVE_DB_NOW,
        )
        assert f.severity is Severity.CRITICAL
        assert "weather" in _headline_group(f, STALLED)
        assert "this IS a stall" in (f.inferred or "")

    def test_the_stall_window_boundary_is_where_the_claim_expires(self):
        """Just inside the window the claim is supported; just outside it is
        not. Both directions, so a mutation to either side reddens."""
        common = dict(real_rows=10, settled_rows=1000, any_age_days=0.0)
        assert classify_liveness(real_age_days=29.9, **common) == STALLED
        assert classify_liveness(real_age_days=30.1, **common) == UNMEASURABLE

    def test_silence_outranks_a_shadow_gap(self):
        """A silent domain also has a stale real row. The measurement beats the
        inference: 'nothing is arriving' is observed, 'the real ones stopped' is
        read off a flag."""
        assert (
            classify_liveness(
                real_rows=10, settled_rows=1000, real_age_days=90.0, any_age_days=40.0
            )
            == SILENT
        )

    def test_never_having_written_a_real_row_is_still_its_own_verdict(self):
        """ "It never started" and "it stopped" stayed distinct through the
        rewrite — and neither of them is silence."""
        assert (
            classify_liveness(real_rows=0, settled_rows=1_210, real_age_days=None, any_age_days=4.0)
            == NEVER_REAL
        )
        assert liveness_severity(NEVER_REAL) is Severity.WARN

    def test_an_unrecognised_verdict_is_an_instrument_error_not_an_all_clear(self):
        """If the classifier and the reporter ever drift apart, that is the
        thermometer breaking — ERROR ranks above CRITICAL for exactly this."""
        assert liveness_severity("something_new") is Severity.ERROR
        assert liveness_severity("something_new") > Severity.CRITICAL


class TestAgainstTheLiveCohort:
    """Run the real 2026-09-08 gmk numbers through the real code path.

    Tests with injected collaborators prove the logic, never the wiring, and
    this defect was only visible because someone ran the probe for real.

    The registry state is part of "the real numbers": mlb's verdict depends on
    ``get_production("mlb")`` returning None on that same box, so the cohort
    carries :data:`LIVE_REGISTRY` alongside the ledger counts.
    """

    def test_the_live_cohort_verdicts(self):
        f = LedgerProbe()._shadow_masking_finding(_live_stats(), LIVE_DB_NOW, _live_census())

        # crypto: real frozen 2026-07-15 (55.8d), rows arriving to 08-29 (10.1d)
        assert "crypto" in _headline_group(f, UNMEASURABLE)
        # economics: newest settlement of ANY kind 2026-08-08 → 31.1d silent,
        # and economics_bayesian_v3 IS deployed, so that silence is a fault.
        assert "economics" in _headline_group(f, SILENT)
        # mlb: equally silent (28.6d), but no production model resolves — the
        # model was revoked 2026-08-08 and the rows stopped the same day.
        assert "mlb" in _headline_group(f, RETIRED)
        assert "mlb" not in _headline_group(f, SILENT)
        # weather: real settlement 6 minutes behind the newest → healthy
        assert "weather" not in f.headline
        assert (
            classify_liveness(
                real_rows=5_346,
                settled_rows=5_355,
                real_age_days=(LIVE_DB_NOW - LIVE_COHORT["weather"]["newest_real"]).days,
                any_age_days=(LIVE_DB_NOW - LIVE_COHORT["weather"]["newest"]).days,
            )
            == LIVE
        )

        assert f.severity is Severity.CRITICAL  # from economics alone now
        assert f.measured["crypto_real_rows"] == 29_006
        assert f.measured["crypto_shadow_rows"] == 1_872_369 - 29_006
        assert f.measured["crypto_shadow_rows"] == 1_843_363
        # The registry answer that decided mlb, published raw next to the counts.
        assert f.measured["mlb_production_model"] is None
        assert f.measured["economics_production_model"] == "economics_bayesian_v3"
        assert f.measured["registry_production_models_resolved"] == 6

    def test_one_inferred_chunk_per_flagged_domain(self):
        """`inferred` joins the per-domain verdicts with "; ", so no verdict may
        CONTAIN that separator. Caught by rendering the live cohort and reading
        it: three flagged domains produced five chunks, and two of them began
        mid-sentence."""
        f = LedgerProbe()._shadow_masking_finding(_live_stats(), LIVE_DB_NOW, _live_census())
        chunks = (f.inferred or "").split("; ")
        assert len(chunks) == 3, chunks  # crypto, economics, mlb — not weather
        for chunk in chunks:
            assert chunk.split(" ")[0] in LIVE_COHORT, (
                f"chunk does not open with a domain: {chunk!r}"
            )

    def test_the_live_cohort_run_through_the_whole_probe(self):
        """Not the helper — `run()`, so the wiring is exercised too.

        Including the registry wiring: with no registry injected this run reads
        the real ``ModelRegistry``, which on a dev laptop is the json backend
        with no ``models/registry.json`` — zero entries, every domain None. That
        must NOT retire all four domains, and the assertion below that mlb is
        RETIRED only holds because the live registry is passed in.
        """
        rows = [
            {
                "domain": name,
                "db_now": LIVE_DB_NOW,
                "settled_rows": kw["settled"],
                "side_no_rows": kw["settled"],
                "side_yes_rows": 0,
                "side_null_rows": 0,
                "side_unrecognized_rows": 0,
                "placeholder_price_rows": 0,
                "null_price_rows": 0,
                "newest_settled_at": kw["newest"],
                "real_rows": kw["real"],
                "newest_real_settled_at": kw["newest_real"],
            }
            for name, kw in LIVE_COHORT.items()
        ]
        findings = LedgerProbe(db=FakeDB(rows), registry=FakeRegistry(LIVE_REGISTRY)).run()
        liveness = _by_measured_key(findings, "record_only_window_days")
        assert "crypto" in _headline_group(liveness, UNMEASURABLE)
        assert "crypto" not in _headline_group(liveness, SILENT)
        assert "mlb" in _headline_group(liveness, RETIRED)
        assert "economics" in _headline_group(liveness, SILENT)
        assert liveness.severity is Severity.CRITICAL
        assert liveness.measured["registry_backend"] == "pg"


# ── a retired domain is not a dead one (2026-09-08, follow-up) ───────────────
#
# The fix above replaced crypto's unclearable CRITICAL with an honest
# `unmeasurable`, and its new `silent` verdict — nothing of ANY kind for 21d —
# immediately fired on mlb, whose silence is an OPERATOR DECISION.
#
# `mlb_20260712` was REVOKED 2026-08-08 after failing its pre-registered ADR-025
# look-1 verdict (Δ+0.0139 excess vs a +0.01 bar, Brier 0.2592 over a 0.25
# ceiling). `get_production("mlb")` returns None. mlb's last prediction is
# 2026-08-08 and its last settlement 2026-08-11 — it went quiet exactly when it
# was retired. Paging daily forever on that is the same failure mode the fix
# above exists to remove, traded from one domain to another.
#
# A fault claim needs a subject. Where the registry deploys nothing, there is no
# decision path to have stopped.

_DEAD = datetime(2026, 7, 20, tzinfo=UTC)  # 50d before LIVE_DB_NOW


def _census(**models):
    """A census from a registry answering exactly these domains."""
    return _resolve_production_census(tuple(models), FakeRegistry(models))


def _silent_domain(name="mlb"):
    """A domain whose rows stopped 50 days ago. Verdict depends only on the
    registry answer supplied alongside it."""
    return [_dom(name, settled=1_283, real=1_283, newest=_DEAD, newest_real=_DEAD)]


class TestARetiredDomainIsNotADeadOne:
    def test_a_domain_with_no_production_model_is_retired_not_critical(self):
        """THE DEFECT. mlb's live numbers, with mlb's live registry answer."""
        census = _census(mlb=None, nfl="nfl_lf4_20260711", weather="weather_v2")
        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW, census)

        assert "mlb" in _headline_group(f, RETIRED)
        assert "mlb" not in _headline_group(f, SILENT)
        assert f.severity is Severity.NOTE
        assert f.severity < Severity.CRITICAL

    def test_a_domain_WITH_a_production_model_that_goes_quiet_is_still_critical(self):
        """THE LOAD-BEARING ONE. The fix must not be a suppression: the only
        thing that changed for mlb is the registry answer, so the identical
        cohort with a model deployed must still page."""
        census = _census(mlb="mlb_20260712", nfl="nfl_lf4_20260711")
        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW, census)

        assert "mlb" in _headline_group(f, SILENT)
        assert "mlb" not in _headline_group(f, RETIRED)
        assert f.severity is Severity.CRITICAL
        assert "producer stopped" in (f.inferred or "")

    def test_a_registry_lookup_that_raises_is_not_read_as_a_retirement(self):
        """A lookup failure must never be the cheap way to make a dead producer
        look decommissioned. It reports LOUDER than the CRITICAL it replaced,
        per this module's rule that a broken instrument outranks a visible
        fire — you cannot rule the fire out."""
        census = _resolve_production_census(
            EXPECTED, FakeRegistry(raises=RuntimeError("could not connect to server"))
        )
        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW, census)

        assert "mlb" in _headline_group(f, RETIREMENT_UNKNOWN)
        assert "mlb" not in _headline_group(f, RETIRED)
        assert f.severity is Severity.ERROR
        assert f.severity > Severity.CRITICAL
        assert "could not connect to server" in (f.inferred or "")
        assert "neither retired nor healthy" in (f.inferred or "")

    def test_a_retired_domain_that_starts_predicting_again_stops_being_retired(self):
        """No state, no expiry to forget. `retired` is reachable only THROUGH
        the silence branch, so one arriving row un-retires the domain on the
        very next run — whatever the registry still says."""
        census = _census(mlb=None, nfl="nfl_lf4_20260711")
        resumed = [
            _dom(
                "mlb",
                settled=1_400,
                real=1_400,
                newest=LIVE_DB_NOW - timedelta(hours=3),
                newest_real=LIVE_DB_NOW - timedelta(hours=3),
            )
        ]
        f = LedgerProbe()._shadow_masking_finding(resumed, LIVE_DB_NOW, census)

        assert f.severity is Severity.OK
        assert "RETIRED" not in f.headline
        assert (
            classify_liveness(
                real_rows=1_400,
                settled_rows=1_400,
                real_age_days=0.125,
                any_age_days=0.125,
                retirement=Retirement.RETIRED,
            )
            == LIVE
        )

    def test_the_successor_promoting_re_arms_the_death_detector(self):
        """The other direction of the same property: the verdict tracks the
        registry, so a hardcoded {"mlb"} would have rotted here."""
        cohort = _silent_domain("mlb")
        retired = _census(mlb=None, nfl="nfl_lf4_20260711")
        promoted = _census(mlb="mlb_20260915", nfl="nfl_lf4_20260711")

        assert LedgerProbe()._shadow_masking_finding(cohort, LIVE_DB_NOW, retired).severity is (
            Severity.NOTE
        )
        assert LedgerProbe()._shadow_masking_finding(cohort, LIVE_DB_NOW, promoted).severity is (
            Severity.CRITICAL
        )

    def test_an_empty_registry_does_not_retire_every_domain_at_once(self):
        """THE REACHABLE TRAP. `ModelRegistry()` defaults to the json backend and
        `models/registry.json` is gitignored under ADR-011, so it ships with no
        checkout — it is absent from this repo's working trees right now — and a
        missing file loads as ZERO entries WITHOUT raising. Believing that would
        retire all seven domains and disarm the detector completely."""
        census = _resolve_production_census(EXPECTED, FakeRegistry({}))
        assert census.resolved == 0
        for domain in EXPECTED:
            assert census.retirement_for(domain) is Retirement.UNKNOWN

        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW, census)
        assert f.severity is Severity.ERROR
        assert "empty or misconfigured" in (f.inferred or "")

    def test_a_none_is_only_believed_from_a_registry_that_said_yes_elsewhere(self):
        """The corroboration rule stated directly, both sides."""
        assert _census(mlb=None).retirement_for("mlb") is Retirement.UNKNOWN
        assert _census(mlb=None, nfl="nfl_lf4").retirement_for("mlb") is Retirement.RETIRED

    def test_a_domain_the_registry_was_not_asked_about_is_unknown_not_retired(self):
        census = _census(nfl="nfl_lf4_20260711")
        assert "mlb" not in census.models
        assert census.retirement_for("mlb") is Retirement.UNKNOWN

    def test_a_stall_is_gated_on_retirement_too_since_it_asserts_the_same_fault(self):
        """`stalled` also claims a decision path stopped. Same subject problem."""
        common = dict(real_rows=250_000, settled_rows=500_000, real_age_days=5.0, any_age_days=0.0)
        assert classify_liveness(**common, retirement=Retirement.ACTIVE) == STALLED
        assert classify_liveness(**common, retirement=Retirement.RETIRED) == RETIRED
        assert classify_liveness(**common, retirement=Retirement.UNKNOWN) == RETIREMENT_UNKNOWN

    def test_an_unasked_registry_leaves_the_death_detector_armed(self):
        """The default. An unanswered question must not soften a CRITICAL, so a
        caller that forgets the census gets the loud answer, not the quiet one."""
        assert ProductionCensus.not_consulted().retirement_for("mlb") is Retirement.ACTIVE
        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW)
        assert f.severity is Severity.CRITICAL
        assert "mlb" in _headline_group(f, SILENT)

    def test_retired_is_visibly_distinct_from_healthy_and_from_silent(self):
        """Severity AND text: a reader must be able to tell WHY it is quiet."""
        retired = LedgerProbe()._shadow_masking_finding(
            _silent_domain("mlb"), LIVE_DB_NOW, _census(mlb=None, nfl="nfl_lf4")
        )
        silent = LedgerProbe()._shadow_masking_finding(
            _silent_domain("mlb"), LIVE_DB_NOW, _census(mlb="mlb_20260712", nfl="nfl_lf4")
        )
        healthy = LedgerProbe()._shadow_masking_finding(
            [_dom("weather", **LIVE_COHORT["weather"])], LIVE_DB_NOW, _live_census()
        )

        assert healthy.severity is Severity.OK
        assert retired.severity is Severity.NOTE
        assert silent.severity is Severity.CRITICAL

        assert "RETIRED" in retired.headline
        assert "RETIRED" not in silent.headline and "RETIRED" not in healthy.headline
        # The text must say WHY it is quiet, not merely that it is.
        assert "no production model" in (retired.inferred or "").lower()
        assert "expected consequence of the retirement" in (retired.inferred or "")
        assert "producer stopped" not in (retired.inferred or "")

    def test_retired_does_not_claim_nothing_is_running(self):
        """A paper config PINNED to an artifact path can still run a revoked
        model — /etc/sibyl/paper-mlb.toml is, deliberately, since 2026-08-08. The
        verdict says the REGISTRY deploys nothing, and leaves the stronger claim
        unmade."""
        f = LedgerProbe()._shadow_masking_finding(
            _silent_domain("mlb"), LIVE_DB_NOW, _census(mlb=None, nfl="nfl_lf4")
        )
        assert "NOT that nothing is running" in (f.inferred or "")

    def test_the_verdict_publishes_the_registry_answer_it_was_derived_from(self):
        f = LedgerProbe()._shadow_masking_finding(
            _silent_domain("mlb"), LIVE_DB_NOW, _census(mlb=None, nfl="nfl_lf4")
        )
        assert f.measured["mlb_production_model"] is None
        assert f.measured["registry_production_models_resolved"] == 1
        assert f.measured["registry_domains_queried"] == 2
        assert f.measured["registry_consulted"] is True

    def test_one_inferred_chunk_per_domain_survives_an_exception_message(self):
        """`inferred` joins on "; " and a raised exception's text is the one
        arbitrary string that reaches it. A driver error carrying that separator
        would split one verdict into fragments beginning mid-sentence — the
        defect 71ff6b43f fixed, one input later."""
        census = _resolve_production_census(
            EXPECTED, FakeRegistry(raises=RuntimeError("connection failed; retrying; gave up"))
        )
        f = LedgerProbe()._shadow_masking_finding(_silent_domain("mlb"), LIVE_DB_NOW, census)
        chunks = (f.inferred or "").split("; ")
        assert len(chunks) == 1, chunks
        assert chunks[0].startswith("mlb ")


class TestTheRetirementRuleCannotRot:
    def test_it_names_no_domain(self):
        """A waiver that is only a reason string cannot fail. There is no
        allowlist here at all — the answer comes from a live registry call."""
        import inspect as _inspect

        for fn in (
            _decommission_aware,
            ProductionCensus.retirement_for,
            _resolve_production_census,
        ):
            src = _inspect.getsource(fn)
            for domain in EXPECTED:
                assert domain not in src, f"{domain!r} hardcoded into {fn.__name__}"

    def test_the_registry_is_read_lazily_inside_run_not_at_import(self):
        """`sibyl/cli/__init__.py` imports the doctor package on every `sibyl`
        invocation, including `sibyl run --paper`. A diagnostic must never become
        an import-time dependency of the trading entrypoint — the reason
        `doctor/__init__.py` builds its probes lazily in the first place."""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, sibyl.doctor;"
                "from sibyl.doctor import LedgerProbe;"
                "LedgerProbe();"
                "print('sibyl.models.registry' in sys.modules)",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip() == "False", proc.stdout

    def test_constructing_the_probe_does_not_resolve_a_registry(self):
        assert LedgerProbe()._registry is None

    def test_run_actually_wires_the_census_in(self):
        """A predicate nobody calls is the defect this workstream keeps finding.
        Assert run() builds and passes it, not merely that it exists."""
        import inspect as _inspect

        src = _inspect.getsource(LedgerProbe.run)
        assert "_resolve_production_census" in src
        assert "_shadow_masking_finding(stats, db_now, census)" in src

    def test_run_asks_the_registry_about_every_expected_domain(self):
        """The corroboration denominator must not move with whichever domains
        happen to have settled rows today."""
        registry = FakeRegistry(LIVE_REGISTRY)
        LedgerProbe(db=FakeDB(rows=[_row("crypto")]), registry=registry).run()
        assert registry.asked == list(EXPECTED)


class TestFreshnessStillReportsARetiredDomain:
    """The retirement must not make a domain invisible — only un-alarming."""

    def test_a_retired_domains_staleness_is_still_reported_by_check_4(self):
        """`retired` withdraws the FAULT claim, not the domain. Its 40-day
        settlement gap is still a WARN here, so a retirement can never become
        invisible — only un-alarming."""
        rows = _all_domains("mlb", newest_settled_at=NOW - timedelta(days=40))
        findings = LedgerProbe(db=FakeDB(rows=rows), registry=FakeRegistry(LIVE_REGISTRY)).run()

        liveness = _by_measured_key(findings, "record_only_window_days")
        assert "mlb" in _headline_group(liveness, RETIRED)

        freshness = _freshness(findings)
        assert freshness.severity is Severity.WARN
        assert "mlb 40.0d" in freshness.inferred

    def test_zero_settled_rows_names_the_pre_settlement_case_it_cannot_rule_out(self):
        """nfl on 2026-09-08: 6,657 predictions, zero settlements, two days
        before the season's first kickoff. equities: oldest prediction 35d old
        against a 30d horizon. Neither is a fault, and this check cannot tell
        them from a dead producer — it has no per-domain horizon. It says so
        rather than implying the fault."""
        findings = LedgerProbe(
            db=FakeDB(rows=[_row("crypto")]), registry=FakeRegistry(LIVE_REGISTRY)
        ).run()
        finding = _freshness(findings)
        assert "computed on nothing" in finding.inferred  # the true part, kept
        assert "have not resolved yet" in finding.inferred
        assert "no per-domain settlement horizon" in finding.inferred
        assert "UNSETTLED" in finding.inferred
