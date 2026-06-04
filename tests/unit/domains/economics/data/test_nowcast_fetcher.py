"""Tests for nowcast fetcher (GDPNow + CPI Nowcast)."""

from __future__ import annotations

import time

import pytest

from sibyl.domains.economics.data.nowcast_fetcher import NowcastData, NowcastFetcher


class TestNowcastData:
    def test_dataclass_creation(self):
        d = NowcastData(source="gdpnow", estimate=2.5, previous=2.3, as_of_date="2026-02-15")
        assert d.source == "gdpnow"
        assert d.estimate == 2.5
        assert d.previous == 2.3

    def test_defaults(self):
        d = NowcastData(source="cpinow", estimate=3.0)
        assert d.previous is None
        assert d.as_of_date == ""


class TestNowcastFetcher:
    @pytest.fixture
    def fetcher(self):
        return NowcastFetcher(cache_ttl_seconds=60)

    def test_cache_stores_result(self, fetcher):
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        cached = fetcher._check_cache("gdpnow")
        assert cached is not None
        assert cached.estimate == 2.5

    def test_cache_miss(self, fetcher):
        assert fetcher._check_cache("gdpnow") is None

    def test_cache_expiry(self):
        fetcher = NowcastFetcher(cache_ttl_seconds=0)  # Immediate expiry
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        # With 0s TTL, should expire immediately

        time.sleep(0.01)
        assert fetcher._check_cache("gdpnow") is None

    def test_clear_cache(self, fetcher):
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        fetcher.clear_cache()
        assert fetcher._check_cache("gdpnow") is None

    def test_get_all_returns_dict(self, fetcher):
        # Without network, should return empty dict
        result = fetcher.get_all()
        assert isinstance(result, dict)


_GDPNOW_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<item>
<pubDate>Thu, 28 May 2026 11:02:00 EST</pubDate>
<description>The GDPNow model estimate for real GDP growth (seasonally adjusted
annual rate) in the second quarter of 2026 is 3.8 percent on May 28, down from
4.3 percent on May 21.</description>
</item>
<item>
<pubDate>Thu, 21 May 2026 11:00:00 EST</pubDate>
<description>The GDPNow model estimate ... is 4.3 percent on May 21, up from 4.1
percent on May 16.</description>
</item>
</channel></rss>"""


class TestParseGDPNow:
    def test_parse_rss_latest_and_prior(self):
        result = NowcastFetcher._parse_gdpnow(_GDPNOW_RSS)
        assert result is not None
        assert result.estimate == 3.8  # latest item's "is X percent"
        assert result.previous == 4.3  # inline "down from Y percent"
        assert result.as_of_date == "2026-05-28"  # from RFC-822 pubDate
        assert result.source == "gdpnow"

    def test_parse_negative_nowcast(self):
        rss = _GDPNOW_RSS.replace("is 3.8 percent on May 28", "is -1.2 percent on May 28")
        result = NowcastFetcher._parse_gdpnow(rss)
        assert result is not None
        assert result.estimate == -1.2

    def test_parse_no_items(self):
        assert NowcastFetcher._parse_gdpnow("<rss><channel></channel></rss>") is None

    def test_parse_description_without_estimate(self):
        rss = "<rss><channel><item><description>no number here</description></item></channel></rss>"
        assert NowcastFetcher._parse_gdpnow(rss) is None

    def test_parse_invalid_xml(self):
        assert NowcastFetcher._parse_gdpnow("not xml at all <<<") is None

    def test_parse_non_string(self):
        assert NowcastFetcher._parse_gdpnow({"forecast": 2.5}) is None


def _cpi_chart(cpi_values: list[str], as_of: str = "2026-06-04 00:00") -> list:
    """Build a Cleveland-Fed webchart array fixture with one target month."""
    return [
        {
            "chart": {"_comment": as_of, "subcaption": "2026-6"},
            "dataset": [
                {"seriesname": "CPI Inflation", "data": [{"value": v} for v in cpi_values]},
                {"seriesname": "Core CPI Inflation", "data": [{"value": "2.83"}]},
            ],
        }
    ]


class TestParseCPINow:
    def test_parse_webchart_latest_and_prior(self):
        data = _cpi_chart(["4.00", "4.05", ""])  # trailing future day is empty
        result = NowcastFetcher._parse_cpinow(data)
        assert result is not None
        assert result.estimate == 4.05  # last NON-empty CPI value
        assert result.previous == 4.00
        assert result.as_of_date == "2026-06-04"
        assert result.source == "cpinow"

    def test_uses_last_target_month_element(self):
        older = _cpi_chart(["3.90"], as_of="2026-05-01 00:00")[0]
        current = _cpi_chart(["4.10"])[0]
        result = NowcastFetcher._parse_cpinow([older, current])
        assert result is not None
        assert result.estimate == 4.10  # data[-1] is the current month

    def test_parse_empty_list(self):
        assert NowcastFetcher._parse_cpinow([]) is None

    def test_parse_no_cpi_series(self):
        data = [
            {"chart": {"_comment": "x"}, "dataset": [{"seriesname": "PCE Inflation", "data": []}]}
        ]
        assert NowcastFetcher._parse_cpinow(data) is None

    def test_parse_all_empty_values(self):
        assert NowcastFetcher._parse_cpinow(_cpi_chart(["", ""])) is None

    def test_parse_non_list(self):
        assert NowcastFetcher._parse_cpinow({"cpiInflation": 3.1}) is None
