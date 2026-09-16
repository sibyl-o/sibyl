"""Original official releases, not revised FRED proxies, define the outcome."""

from datetime import UTC, date, datetime

import httpx
import pytest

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


@pytest.mark.parametrize(
    "change,value",
    [("increased 0.2 percent", 0.2), ("declined 0.1 percent", -0.1), ("was unchanged", 0.0)],
)
def test_cpi_original_headline_not_annual_or_revised_index(change, value):
    from sibyl.domains.economics.data.official_releases import parse_cpi_release

    release = parse_cpi_release(cpi_html(change), CPI_URL, 2025, 7)
    assert release is not None
    assert release.value == value
    assert release.published_at == datetime(2025, 8, 12, 12, 30, tzinfo=UTC)
    assert release.source_url == CPI_URL
    assert len(release.content_sha256) == 64


@pytest.mark.parametrize(
    "bad",
    [
        cpi_html().replace("JULY 2025", "JUNE 2025"),
        cpi_html().replace("August 12, 2025", "August 13, 2025"),
        cpi_html().replace("seasonally adjusted", "not seasonally adjusted"),
        cpi_html("increased 2.7 percent over the last 12 months"),
        cpi_html("increased 0.234 percent"),
        "CORRECTED RELEASE " + cpi_html(),
        cpi_html() + cpi_html("increased 0.3 percent"),
    ],
)
def test_ambiguous_or_wrong_cpi_release_is_unknown(bad):
    from sibyl.domains.economics.data.official_releases import parse_cpi_release

    assert parse_cpi_release(bad, CPI_URL, 2025, 7) is None


@pytest.mark.parametrize(
    "url",
    [
        CPI_URL.replace("www.bls.gov", "bls.gov.example.com"),
        CPI_URL.replace("https:", "http:"),
        CPI_URL.replace("08122025", "09122025"),
    ],
)
def test_cpi_source_identity_is_validated(url):
    from sibyl.domains.economics.data.official_releases import parse_cpi_release

    assert parse_cpi_release(cpi_html(), url, 2025, 7) is None


@pytest.mark.parametrize(
    "action,amount,delta",
    [("lower", "1/4", -25), ("lower", "1/2", -50), ("raise", "3/4", 75), ("maintain", "", 0)],
)
def test_fed_policy_decision_excludes_dissent(action, amount, delta):
    from sibyl.domains.economics.data.official_releases import parse_fed_release

    release = parse_fed_release(fed_html(action, amount), FED_URL, date(2024, 9, 18))
    assert release is not None
    assert release.delta_bps == delta
    assert release.published_at == datetime(2024, 9, 18, 18, tzinfo=UTC)


@pytest.mark.parametrize(
    "bad",
    [
        fed_html().replace("September 18, 2024", "September 17, 2024"),
        fed_html().replace("the Committee decided", "one member preferred"),
        fed_html().replace("1/2 percentage", "0.123 percentage"),
        fed_html() + fed_html("raise", "1/4"),
        "CORRECTED RELEASE " + fed_html(),
    ],
)
def test_unverified_fed_statement_is_unknown(bad):
    from sibyl.domains.economics.data.official_releases import parse_fed_release

    assert parse_fed_release(bad, FED_URL, date(2024, 9, 18)) is None


def test_provider_finds_reference_period_and_caches_verified_source():
    from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider

    calls = []

    def respond(request):
        calls.append(str(request.url))
        content = cpi_html() if str(request.url) == CPI_URL else f'<a href="{CPI_URL}">release</a>'
        return httpx.Response(200, text=content)

    provider = OfficialReleaseProvider(client=httpx.Client(transport=httpx.MockTransport(respond)))
    first = provider.cpi(2025, 7)
    assert first is not None
    assert provider.cpi(2025, 7) is first
    assert len(calls) == 2


def test_missing_release_retries_after_failure_ttl():
    from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider

    clock = [0.0]
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(404 if len(calls) == 1 else 200, text=fed_html())

    provider = OfficialReleaseProvider(
        client=httpx.Client(transport=httpx.MockTransport(respond)), monotonic=lambda: clock[0]
    )
    assert provider.fed(date(2024, 9, 18)) is None
    assert provider.fed(date(2024, 9, 18)) is None
    assert len(calls) == 1
    clock[0] = 301
    assert provider.fed(date(2024, 9, 18)).delta_bps == -50


def test_provider_never_exposes_an_embargoed_release():
    from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider

    provider = OfficialReleaseProvider(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text=fed_html()))
        ),
        now=lambda: datetime(2024, 9, 18, 17, 59, tzinfo=UTC),
    )
    assert provider.fed(date(2024, 9, 18)) is None


@pytest.mark.parametrize(
    "clause",
    [
        "in July on a not seasonally adjusted basis.",
        "in July. The core index was seasonally adjusted.",
    ],
)
def test_cpi_monthly_seasonal_basis_must_belong_to_the_headline(clause):
    from sibyl.domains.economics.data.official_releases import parse_cpi_release

    html = cpi_html().replace(
        "on a seasonally adjusted basis in July, the Bureau reported today.", clause
    )
    assert parse_cpi_release(html, CPI_URL, 2025, 7) is None
