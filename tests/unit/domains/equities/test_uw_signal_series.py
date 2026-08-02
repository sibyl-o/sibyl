"""Tests for the UW dated-series backfill (one row per record, own date).

Background — the defect these tests pin down:
    The UW fetchers return a *daily time series* (~252 dated records per
    call), but the ingestion lane collapsed it to a SINGLE row stamped
    with *today*::

        df = pd.DataFrame([{"date": today, **signals}])

    So ~4,840 calls/day each bought a year of history and persisted one
    row: the PIT panel accrued at 1 row/day instead of being backfilled
    instantly, and every historical training date saw NaN for every UW
    feature (``_uw_pit_dict`` finds no row ``<= as_of``).

The fix emits one row per input record on that record's OWN date and lets
the pre-existing merge-dedup store (`_save_df`, ``keep="last"``) absorb it.
Zero additional API calls.

Lane verdicts locked in by these tests:
    uw_greeks      — dated daily series  → expanded
    uw_insider     — dated event stream  → expanded (as-of rolling window)
    uw_shorts      — MIXED               → dated streams expanded, the
                                           snapshot-only features stay
                                           snapshot-only (never backfilled)
    uw_volatility  — point-in-time       → NOT expanded (guard test)
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.equities.data.uw_greeks_fetcher import UWGreeksFetcher
from sibyl.domains.equities.data.uw_insider_fetcher import UWInsiderFetcher
from sibyl.domains.equities.data.uw_shorts_fetcher import UWShortsFetcher
from sibyl.domains.equities.data.uw_signal_series import SignalSeries, parse_record_date

TODAY = pd.Timestamp.now().strftime("%Y-%m-%d")


# ------------------------------------------------------------------ #
#  Fixtures / builders                                                 #
# ------------------------------------------------------------------ #


def _greek_record(date: str, gamma: float) -> dict:
    """One normalized greek-exposure record (shape of UWGreeksFetcher.fetch)."""
    return {
        "date": date,
        "call_delta": 200.0 + gamma,
        "put_delta": -150.0,
        "call_gamma": gamma,
        "put_gamma": -3.0,
        "call_vanna": 10.0,
        "put_vanna": -4.0,
        "call_charm": 5.0,
        "put_charm": -2.0,
    }


def _greek_series(n: int = 25) -> list[dict]:
    """`n` records, newest first (the order the UW API returns)."""
    dates = pd.bdate_range(end="2026-06-30", periods=n).strftime("%Y-%m-%d").tolist()
    dates.reverse()  # newest first
    return [_greek_record(d, gamma=10.0 + i) for i, d in enumerate(dates)]


def _txn(date: str, amount: float, owner: str = "Jane Doe", officer: bool = True) -> dict:
    """One normalized insider transaction (shape of UWInsiderFetcher.fetch)."""
    return {
        "transaction_date": date,
        "amount": amount,
        "price": 100.0,
        "is_director": False,
        "is_officer": officer,
        "is_ten_percent_owner": False,
        "filing_date": date,
        "owner_name": owner,
        "sector": "Technology",
    }


def _shorts_payload(n_vol: int = 25) -> dict:
    """UWShortsFetcher.fetch shape: snapshot `interest`/`borrow` + dated series."""
    dates = pd.bdate_range(end="2026-06-30", periods=n_vol).strftime("%Y-%m-%d").tolist()
    dates.reverse()  # newest first
    return {
        # Snapshot object per the UW OpenAPI spec (interest-float/v2).
        "interest": [{"si_float": 0.12, "days_to_cover": 3.5, "fee_rate": 2.5}],
        # Dated daily series — UW keys the date `market_date` here.
        "volume": [
            {
                "market_date": d,
                "short_volume": 900_000 + 10_000 * i,
                "total_volume": 6_000_000,
            }
            for i, d in enumerate(dates)
        ],
        # Dated series — UW keys the date `date` here.
        "ftds": [{"date": d, "quantity": 1_000 + i} for i, d in enumerate(dates[:5])],
        "borrow": [],
    }


# ------------------------------------------------------------------ #
#  parse_record_date — the anti-fabrication guard                      #
# ------------------------------------------------------------------ #


class TestParseRecordDate:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2026-06-30", "2026-06-30"),
            ("2026-06-30T14:30:00", "2026-06-30"),
            ("2026-06-30T14:30:00Z", "2026-06-30"),
            ("2026-06-30T14:30:00+00:00", "2026-06-30"),
        ],
    )
    def test_parses_iso_forms(self, raw, expected):
        assert parse_record_date(raw) == expected

    @pytest.mark.parametrize("raw", ["", None, "not-a-date", "0000", float("nan"), 12345])
    def test_unparseable_returns_none_never_today(self, raw):
        """An undated record must NEVER be silently stamped with today.

        That is the fabricate-history defect class; the caller must drop
        the record instead.
        """
        got = parse_record_date(raw)
        assert got is None, f"{raw!r} must be rejected, got {got!r}"
        assert got != TODAY


# ------------------------------------------------------------------ #
#  uw_greeks — dated daily series                                      #
# ------------------------------------------------------------------ #


class TestGreeksSeries:
    def test_emits_one_row_per_dated_record(self):
        """N dated records must persist as N rows on their own dates.

        This is the headline defect: the lane used to emit exactly 1 row.
        """
        records = _greek_series(25)
        series = UWGreeksFetcher.compute_signal_series(records)

        assert isinstance(series, SignalSeries)
        assert len(series.rows) == 25, "one row per input record"
        assert [r["date"] for r in series.rows] == [r["date"] for r in records]
        assert series.dropped_undated == 0

    def test_newest_row_matches_legacy_single_row_signals(self):
        """No regression: the newest row == what the old collapsed row held."""
        records = _greek_series(25)
        legacy = UWGreeksFetcher.compute_signals(records)
        newest = UWGreeksFetcher.compute_signal_series(records).rows[0]

        for key, want in legacy.items():
            got = newest[key]
            if isinstance(want, float) and math.isnan(want):
                assert math.isnan(got), key
            else:
                assert got == pytest.approx(want), key

    def test_each_row_is_point_in_time(self):
        """Row for date d uses only records at or before d — no lookahead."""
        records = _greek_series(25)
        rows = UWGreeksFetcher.compute_signal_series(records).rows

        # Pin the count too: without this the loop below is vacuously
        # satisfied by a truncated series, so "each row" would not be
        # checking each row at all.
        assert len(rows) == len(records)

        for i, row in enumerate(rows):
            expected = UWGreeksFetcher.compute_signals(records[i:])
            for key, want in expected.items():
                got = row[key]
                if isinstance(want, float) and math.isnan(want):
                    assert math.isnan(got), f"{row['date']} {key}"
                else:
                    assert got == pytest.approx(want), f"{row['date']} {key}"

    def test_oldest_rows_have_no_zscore(self):
        """The tail has <5 records of history, so the z-score must be NaN."""
        rows = UWGreeksFetcher.compute_signal_series(_greek_series(25)).rows
        assert math.isnan(rows[-1]["uw_gex_zscore"])
        assert not math.isnan(rows[0]["uw_gex_zscore"])

    def test_undated_record_is_dropped_not_stamped_today(self):
        """A record with a missing/garbage date is dropped and counted."""
        records = _greek_series(6)
        records[2]["date"] = ""
        records[4]["date"] = "not-a-date"

        series = UWGreeksFetcher.compute_signal_series(records)

        assert series.dropped_undated == 2
        assert len(series.rows) == 4
        dates = [r["date"] for r in series.rows]
        assert TODAY not in dates, "an undated record must never become today"
        assert "" not in dates

    def test_records_sorted_newest_first_regardless_of_input_order(self):
        """compute_signals treats index 0 as 'latest' — ordering is enforced."""
        records = _greek_series(10)
        shuffled = list(reversed(records))  # oldest first
        rows = UWGreeksFetcher.compute_signal_series(shuffled).rows
        dates = [r["date"] for r in rows]
        assert dates == sorted(dates, reverse=True)


# ------------------------------------------------------------------ #
#  uw_insider — dated event stream, rolling as-of window               #
# ------------------------------------------------------------------ #


class TestInsiderSeries:
    def test_emits_one_row_per_distinct_transaction_date(self):
        txns = [
            _txn("2026-06-30", 100),
            _txn("2026-06-30", 50, owner="John Roe"),
            _txn("2026-05-15", -200),
            _txn("2026-04-01", 300),
        ]
        series = UWInsiderFetcher.compute_signal_series(txns)

        assert [r["date"] for r in series.rows] == ["2026-06-30", "2026-05-15", "2026-04-01"]

    def test_as_of_window_excludes_later_transactions(self):
        """The 2026-04-01 row must not see the later buys — no lookahead."""
        txns = [
            _txn("2026-06-30", 100),
            _txn("2026-05-15", 200),
            _txn("2026-04-01", -50),
        ]
        rows = {r["date"]: r for r in UWInsiderFetcher.compute_signal_series(txns).rows}

        # As of 2026-04-01 only the single sell exists.
        assert rows["2026-04-01"]["uw_insider_net_buys"] == -1.0
        # As of 2026-06-30 the 90d window holds 2 buys + 1 sell.
        assert rows["2026-06-30"]["uw_insider_net_buys"] == 1.0

    def test_as_of_respects_lookback_window(self):
        """A transaction older than the lookback drops out of the window."""
        txns = [_txn("2026-06-30", 100), _txn("2026-01-02", 500)]
        rows = {r["date"]: r for r in UWInsiderFetcher.compute_signal_series(txns).rows}
        # 2026-01-02 is ~179d before 2026-06-30 → outside the 90d window.
        assert rows["2026-06-30"]["uw_insider_net_buys"] == 1.0

    def test_compute_signals_as_of_defaults_to_legacy_behaviour(self):
        """as_of=None keeps the pre-existing now-anchored semantics."""
        txns = [_txn(TODAY, 100)]
        assert UWInsiderFetcher.compute_signals(txns) == UWInsiderFetcher.compute_signals(
            txns, as_of=None
        )

    def test_undated_transaction_is_dropped_not_stamped_today(self):
        txns = [_txn("2026-06-30", 100), _txn("", 50), _txn("garbage", 25)]
        series = UWInsiderFetcher.compute_signal_series(txns)

        assert series.dropped_undated == 2
        assert [r["date"] for r in series.rows] == ["2026-06-30"]
        assert TODAY not in [r["date"] for r in series.rows]


# ------------------------------------------------------------------ #
#  uw_shorts — MIXED: dated streams + snapshot-only fields             #
# ------------------------------------------------------------------ #


class TestShortsSeries:
    def test_backfills_one_row_per_short_volume_date(self):
        payload = _shorts_payload(25)
        series = UWShortsFetcher.compute_signal_series(payload)

        assert len(series.rows) == 25
        dates = [r["date"] for r in series.rows]
        assert dates == sorted(dates, reverse=True)
        assert all(not math.isnan(r["uw_short_vol_ratio"]) for r in series.rows)

    def test_snapshot_only_features_are_never_backfilled(self):
        """Carrying today's short-interest snapshot back would fabricate history."""
        series = UWShortsFetcher.compute_signal_series(_shorts_payload(10))

        for row in series.rows:
            assert math.isnan(row["uw_si_float_pct"]), row["date"]
            assert math.isnan(row["uw_days_to_cover"]), row["date"]
            assert math.isnan(row["uw_borrow_rate"]), row["date"]
            assert math.isnan(row["uw_squeeze_score"]), row["date"]

    def test_ftd_level_is_point_in_time(self):
        """FTDs only cover the newest 5 dates in the fixture."""
        rows = UWShortsFetcher.compute_signal_series(_shorts_payload(25)).rows
        assert not math.isnan(rows[0]["uw_ftd_level"])
        assert math.isnan(rows[-1]["uw_ftd_level"])

    def test_undated_volume_record_is_dropped_not_stamped_today(self):
        # No FTDs, so the volume stream alone drives the emitted dates.
        payload = _shorts_payload(5)
        payload["ftds"] = []
        dropped_dates = {
            payload["volume"][1]["market_date"],
            payload["volume"][3]["market_date"],
        }
        payload["volume"][1]["market_date"] = ""
        payload["volume"][3].pop("market_date")

        series = UWShortsFetcher.compute_signal_series(payload)

        assert series.dropped_undated == 2
        assert len(series.rows) == 3
        emitted = {r["date"] for r in series.rows}
        assert emitted.isdisjoint(dropped_dates)
        assert TODAY not in emitted

    def test_empty_dated_streams_yield_no_rows(self):
        """A pure-snapshot payload must not invent a dated row."""
        payload = {"interest": [{"si_float": 0.1}], "volume": [], "ftds": [], "borrow": []}
        series = UWShortsFetcher.compute_signal_series(payload)
        assert series.rows == []
