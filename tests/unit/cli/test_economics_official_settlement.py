"""Exercise the real factory settler against explicit original-release records."""

from datetime import UTC, date, datetime

import pandas as pd
import pytest

from sibyl.cli.factory import _make_economics_settler
from sibyl.domains.economics.data.official_releases import (
    CPIRelease,
    FedDecisionRelease,
    OfficialReleaseProvider,
)
from sibyl.domains.shared.macro_provider import MacroDataProvider


@pytest.fixture(autouse=True)
def known_historical_meeting(monkeypatch):
    # The operational calendar starts in 2025; this source fixture is the
    # documented September 2024 50bp decision, not a calendar-inference test.
    monkeypatch.setattr(
        "sibyl.cli.factory._fomc_meeting_for", lambda year, month: date(year, month, 18)
    )


@pytest.mark.parametrize("strike,expected", [(0.1, True), (0.2, False), (0.3, False)])
def test_cpi_uses_original_one_decimal_release_and_strict_strike(monkeypatch, strike, expected):
    release = CPIRelease(
        2025,
        7,
        0.2,
        datetime(2025, 8, 12, 12, 30, tzinfo=UTC),
        "https://www.bls.gov/news.release/archives/cpi_08122025.htm",
        "0" * 64,
    )
    monkeypatch.setattr(OfficialReleaseProvider, "cpi", lambda self, year, month: release)
    # An inconsistent revised FRED index must never override the original release.
    monkeypatch.setattr(
        MacroDataProvider,
        "load",
        lambda self: {
            "CPIAUCSL": pd.DataFrame(
                {"timestamp": pd.to_datetime(["2025-06-01", "2025-07-01"]), "value": [300.0, 303.0]}
            )
        },
    )
    cid = f"KXCPI-25JUL-T{strike}"
    assert _make_economics_settler()({cid}) == [(cid, expected, 0.2)]


def test_cpi_missing_original_does_not_settle_from_fred(monkeypatch):
    monkeypatch.setattr(OfficialReleaseProvider, "cpi", lambda *args: None)
    monkeypatch.setattr(
        MacroDataProvider,
        "load",
        lambda self: {
            "CPIAUCSL": pd.DataFrame(
                {"timestamp": pd.to_datetime(["2025-06-01", "2025-07-01"]), "value": [300.0, 303.0]}
            )
        },
    )
    cid = "KXCPI-25JUL-T0.2"
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})


@pytest.mark.parametrize(
    "delta,winner", [(0, "H0"), (25, "H25"), (50, "H26"), (-25, "C25"), (-50, "C26")]
)
def test_fed_target_range_partition_ignores_effective_rate(monkeypatch, delta, winner):
    release = FedDecisionRelease(
        date(2024, 9, 18),
        delta,
        datetime(2024, 9, 18, 18, tzinfo=UTC),
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm",
        "0" * 64,
    )
    calls = []

    def fed(self, meeting):
        calls.append(meeting)
        return release

    monkeypatch.setattr(OfficialReleaseProvider, "fed", fed)
    monkeypatch.setattr(
        MacroDataProvider, "load", lambda self: pytest.fail("Fed settlement must not read DFF")
    )
    cids = {f"KXFEDDECISION-24SEP-{suffix}" for suffix in ("H0", "H25", "H26", "C25", "C26")}
    result = _make_economics_settler()(cids)
    assert len(result) == 5
    assert {cid.rsplit("-", 1)[1] for cid, outcome, _ in result if outcome} == {winner}
    assert {value for _, _, value in result} == {float(delta)}
    assert calls == [date(2024, 9, 18)]


def test_source_failure_is_pending_without_losing_other_official_settlements(monkeypatch):
    monkeypatch.setattr(
        OfficialReleaseProvider, "cpi", lambda *args: (_ for _ in ()).throw(OSError("offline"))
    )
    release = FedDecisionRelease(
        date(2024, 9, 18),
        -50,
        datetime(2024, 9, 18, 18, tzinfo=UTC),
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm",
        "0" * 64,
    )
    monkeypatch.setattr(OfficialReleaseProvider, "fed", lambda *args: release)
    result = _make_economics_settler()({"KXCPI-25JUL-T0.2", "KXFEDDECISION-24SEP-C26"})
    assert result == [("KXFEDDECISION-24SEP-C26", True, -50.0)]
    assert result.pending == frozenset({"KXCPI-25JUL-T0.2"})


def test_mismatched_or_embargoed_official_record_stays_pending(monkeypatch):
    release = CPIRelease(
        2025,
        8,
        0.2,
        datetime(2025, 9, 12, 12, 30, tzinfo=UTC),
        "https://www.bls.gov/news.release/archives/cpi_09122025.htm",
        "0" * 64,
    )
    monkeypatch.setattr(OfficialReleaseProvider, "cpi", lambda *args: release)
    cid = "KXCPI-25JUL-T0.2"
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})
