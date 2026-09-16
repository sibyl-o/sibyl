"""Monthly settlements must use the contract's reference period, even on replay."""

from __future__ import annotations

import pandas as pd
import pytest

from sibyl.cli.factory import _make_economics_settler
from sibyl.domains.shared.macro_provider import MacroDataProvider


@pytest.mark.parametrize("timezone", [None, "UTC"])
@pytest.mark.parametrize(
    "series,cid,values,want",
    [
        ("CPIAUCSL", "KXCPI-26JUL-T0.3", [300.0, 300.3, 303.303], 0.1),
        ("PAYEMS", "KXPAYROLLS-26JUL-T150000", [160000.0, 160100.0, 160600.0], 100.0),
    ],
)
def test_backlog_settlement_reads_reference_month(monkeypatch, series, cid, values, want, timezone):
    # The later month's print reverses the binary answer if release-date indexing is used.
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-06-01", "2026-07-01", "2026-08-01"], utc=timezone == "UTC"
            ),
            "value": values,
        }
    )
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {series: df})
    result = _make_economics_settler()({cid})
    assert len(result) == 1
    assert result[0][:2] == (cid, False)
    assert result[0][2] == pytest.approx(want)


@pytest.mark.parametrize("missing_date", ["2026-06-01", "2026-07-01"])
@pytest.mark.parametrize(
    "series,cid",
    [
        ("CPIAUCSL", "KXCPI-26JUL-T0.3"),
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
    cid = "KXCPI-26JUL-T0.3"
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-06-01", "2026-07-01"]),
            "value": [300.0, value],
        }
    )
    monkeypatch.setattr(MacroDataProvider, "load", lambda _: {"CPIAUCSL": df})
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})
