"""Exercise the real factory settler against explicit original-release records."""

from datetime import date

import httpx
import pandas as pd
import pytest

from sibyl.cli.factory import _make_economics_settler
from sibyl.domains.economics.data.official_releases import (
    OfficialReleaseProvider,
)
from sibyl.domains.shared.macro_provider import MacroDataProvider

CPI_URL = "https://www.bls.gov/news.release/archives/cpi_08122025.htm"
FED_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm"


def cpi_html(change="increased 0.2 percent"):
    # Minimal public-domain BLS release structure; monthly and annual values differ.
    return f"""<pre>Transmission of material in this release is embargoed until
    8:30 a.m. (ET) Tuesday, August 12, 2025
    CONSUMER PRICE INDEX - JULY 2025
    The Consumer Price Index for All Urban Consumers (CPI-U) {change}
    on a seasonally adjusted basis in July, the Bureau reported today.
    Over the last 12 months, the all items index increased 2.7 percent.</pre>"""


def fed_html(action="lower", amount="1/2"):
    clause = (
        "maintain the target range for the federal funds rate at 5-1/4 to 5-1/2 percent"
        if action == "maintain"
        else f"{action} the target range for the federal funds rate by {amount} percentage point"
    )
    return f"""<time>September 18, 2024</time><p>For release at 2:00 p.m. EDT</p>
    <p>In support of its goals, the Committee decided to {clause}.</p>
    <p>Voting against this action was one member, who preferred to lower the target
    range by 1/4 percentage point.</p>"""


@pytest.fixture(autouse=True)
def known_historical_meeting(monkeypatch, tmp_path):
    monkeypatch.setenv("SIBYL_ECONOMICS_RELEASE_ARCHIVE", str(tmp_path / "releases"))
    # The operational calendar starts in 2025; this source fixture is the
    # documented September 2024 50bp decision, not a calendar-inference test.
    monkeypatch.setattr(
        "sibyl.cli.factory._fomc_meeting_for", lambda year, month: date(year, month, 18)
    )


@pytest.mark.parametrize("strike,expected", [(0.1, True), (0.2, False), (0.3, False)])
def test_cpi_uses_original_one_decimal_release_and_strict_strike(monkeypatch, strike, expected):
    def fetch(url, **kwargs):
        html = cpi_html() if url == CPI_URL else f'<a href="{CPI_URL}">release</a>'
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fetch)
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
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        action = "maintain" if delta == 0 else "raise" if delta > 0 else "lower"
        html = fed_html(action, "1/4" if abs(delta) == 25 else "1/2")
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fetch)
    monkeypatch.setattr(
        MacroDataProvider, "load", lambda self: pytest.fail("Fed settlement must not read DFF")
    )
    cids = {f"KXFEDDECISION-24SEP-{suffix}" for suffix in ("H0", "H25", "H26", "C25", "C26")}
    result = _make_economics_settler()(cids)
    assert len(result) == 5
    assert {cid.rsplit("-", 1)[1] for cid, outcome, _ in result if outcome} == {winner}
    assert {value for _, _, value in result} == {float(delta)}
    assert calls == [
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm"
    ]


def test_source_failure_is_pending_without_losing_other_official_settlements(monkeypatch):
    monkeypatch.setattr(
        OfficialReleaseProvider, "cpi", lambda *args: (_ for _ in ()).throw(OSError("offline"))
    )
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kwargs: httpx.Response(
            200, text=fed_html(), request=httpx.Request("GET", url)
        ),
    )
    result = _make_economics_settler()({"KXCPI-25JUL-T0.2", "KXFEDDECISION-24SEP-C26"})
    assert result == [("KXFEDDECISION-24SEP-C26", True, -50.0)]
    assert result.pending == frozenset({"KXCPI-25JUL-T0.2"})


def test_mismatched_or_embargoed_official_record_stays_pending(monkeypatch):
    html = cpi_html().replace("JULY 2025", "AUGUST 2025")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kwargs: httpx.Response(
            200,
            text=html if url == CPI_URL else f'<a href="{CPI_URL}">release</a>',
            request=httpx.Request("GET", url),
        ),
    )
    cid = "KXCPI-25JUL-T0.2"
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})
