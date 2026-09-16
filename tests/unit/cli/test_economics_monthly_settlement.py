"""Payrolls must use exact reference labels; CPI now requires the original release."""

from __future__ import annotations

import pandas as pd
import pytest

from sibyl.cli.factory import _make_economics_settler
from sibyl.domains.shared.macro_provider import MacroDataProvider


@pytest.mark.parametrize("timezone", [None, "UTC", "America/New_York"])
@pytest.mark.parametrize(
    "series,cid,values,want",
    [
        ("PAYEMS", "KXPAYROLLS-26JUL-T150000", [160000.0, 160100.0, 160600.0], 100.0),
    ],
)
def test_backlog_settlement_reads_reference_month(monkeypatch, series, cid, values, want, timezone):
    # The later month's print reverses the binary answer if release-date indexing is used.
    stamps = pd.to_datetime(["2026-06-01", "2026-07-01", "2026-08-01"], utc=timezone is not None)
    if timezone is not None:
        # FRED labels are carried at midnight UTC. A display-zone conversion
        # must not move a reference month to the previous calendar day.
        stamps = stamps.tz_convert(timezone)
    df = pd.DataFrame(
        {
            "timestamp": stamps,
            "value": values,
        }
    )
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {series: df})
    result = _make_economics_settler()({cid})
    assert len(result) == 1
    assert result[0][:2] == (cid, False)
    assert result[0][2] == pytest.approx(want)


@pytest.mark.parametrize("clock,zone", [("12:00", "UTC"), ("00:00", "America/New_York")])
@pytest.mark.parametrize(
    "series,cid",
    [
        ("PAYEMS", "KXPAYROLLS-26JUL-T150000"),
    ],
)
def test_shifted_reference_labels_remain_pending(monkeypatch, series, cid, clock, zone):
    # Local midnight and an intraday observation are not the ingest's UTC
    # midnight reference labels, even when stripping the zone yields July 1.
    stamps = pd.to_datetime([f"2026-06-01 {clock}", f"2026-07-01 {clock}"]).tz_localize(zone)
    df = pd.DataFrame({"timestamp": stamps, "value": [300.0, 301.0]})
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {series: df})
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})


@pytest.mark.parametrize("stamps", [["2026-06-01", "2026-07-01"], [0, 1]])
@pytest.mark.parametrize(
    "series,cid",
    [
        ("PAYEMS", "KXPAYROLLS-26JUL-T150000"),
    ],
)
def test_untyped_reference_labels_remain_pending(monkeypatch, series, cid, stamps):
    # Only the provider's typed datetime labels establish the UTC convention;
    # arbitrary strings/integers must not be guessed into settlement dates.
    df = pd.DataFrame({"timestamp": stamps, "value": [300.0, 301.0]})
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {series: df})
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})


@pytest.mark.parametrize("missing_date", ["2026-06-01", "2026-07-01"])
@pytest.mark.parametrize(
    "series,cid",
    [
        ("PAYEMS", "KXPAYROLLS-26JUL-T150000"),
    ],
)
def test_missing_reference_or_prior_month_remains_pending(monkeypatch, series, cid, missing_date):
    dates = ["2026-05-01", "2026-06-01", "2026-07-01", "2026-08-01"]
    df = pd.DataFrame({"timestamp": pd.to_datetime(dates), "value": [300.0, 301.0, 302.0, 303.0]})
    df = df[df.timestamp != pd.Timestamp(missing_date)]
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {series: df})
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_invalid_monthly_value_does_not_fabricate_outcome(monkeypatch, value):
    cid = "KXPAYROLLS-26JUL-T150000"
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-06-01", "2026-07-01"]),
            "value": [300.0, value],
        }
    )
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {"PAYEMS": df})
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})
