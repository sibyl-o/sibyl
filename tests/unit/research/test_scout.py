"""Tests for the research scout module."""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.research.scout import (
    ACCESS_FALLBACKS,
    ResearchScout,
    ScoutResult,
    SourceConfig,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_SAMPLE_TOML = textwrap.dedent("""\
    [scout]
    output_file = "research/scout-pending.md"
    state_file = "research/scout-state.json"

    [[sources]]
    name = "arxiv-qfin-pm"
    type = "arxiv"
    access_method = "webfetch_api"
    query = "cat:q-fin.PM AND (equity OR factor)"
    max_results = 5
    check_interval_days = 14
    domain_focus = ["equities"]

    [[sources]]
    name = "r-sportsbook"
    type = "reddit"
    access_method = "reddit_mcp"
    subreddit = "sportsbook"
    sort = "top"
    timeframe = "week"
    min_score = 50
    check_interval_days = 7
    domain_focus = ["nfl", "mlb", "nhl"]

    [[sources]]
    name = "aqr-research"
    type = "web"
    access_method = "webfetch"
    url = "https://www.aqr.com/Insights/Research"
    check_interval_days = 30
    domain_focus = ["equities"]

    [[sources]]
    name = "gh-xgboost"
    type = "github"
    access_method = "github_mcp"
    owner = "dmlc"
    repo = "xgboost"
    check_interval_days = 30
    domain_focus = ["infrastructure"]

    [[sources]]
    name = "hn-show"
    type = "hackernews"
    access_method = "hn_api"
    hn_feed = "showstories"
    query = "MCP OR OCaml"
    max_results = 30
    min_score = 20
    check_interval_days = 7
    domain_focus = ["infrastructure"]
""")


@pytest.fixture()
def scout_dir(tmp_path: Path) -> Path:
    """Create a temp directory with a sample TOML config."""
    cfg = tmp_path / "configs" / "research_sources.toml"
    cfg.parent.mkdir()
    cfg.write_text(_SAMPLE_TOML)
    # Create research dir for state/output
    (tmp_path / "research").mkdir()
    return tmp_path


@pytest.fixture()
def scout(scout_dir: Path) -> ResearchScout:
    cfg_path = scout_dir / "configs" / "research_sources.toml"
    s = ResearchScout(config_path=cfg_path)
    # Override output/state paths to use tmp_path
    s._scout_cfg["output_file"] = str(scout_dir / "research" / "scout-pending.md")
    s._scout_cfg["state_file"] = str(scout_dir / "research" / "scout-state.json")
    # Reset state since __init__ loaded from the default (real) path
    s._state = {}
    return s


# ---------------------------------------------------------------------------
# Config loading tests
# ---------------------------------------------------------------------------


class TestLoadConfig:
    def test_loads_all_sources(self, scout: ResearchScout):
        assert len(scout.sources) == 5

    def test_source_types(self, scout: ResearchScout):
        types = {s.type for s in scout.sources}
        assert types == {"arxiv", "reddit", "web", "github", "hackernews"}

    def test_arxiv_source_fields(self, scout: ResearchScout):
        arxiv = next(s for s in scout.sources if s.name == "arxiv-qfin-pm")
        assert arxiv.type == "arxiv"
        assert arxiv.access_method == "webfetch_api"
        assert "q-fin.PM" in arxiv.query
        assert arxiv.max_results == 5
        assert arxiv.check_interval_days == 14
        assert arxiv.domain_focus == ["equities"]

    def test_reddit_source_fields(self, scout: ResearchScout):
        reddit = next(s for s in scout.sources if s.name == "r-sportsbook")
        assert reddit.subreddit == "sportsbook"
        assert reddit.min_score == 50
        assert reddit.sort == "top"
        assert reddit.timeframe == "week"

    def test_web_source_fields(self, scout: ResearchScout):
        web = next(s for s in scout.sources if s.name == "aqr-research")
        assert web.url == "https://www.aqr.com/Insights/Research"

    def test_hackernews_source_fields(self, scout: ResearchScout):
        hn = next(s for s in scout.sources if s.name == "hn-show")
        assert hn.type == "hackernews"
        assert hn.access_method == "hn_api"
        assert hn.hn_feed == "showstories"
        assert "MCP" in hn.query
        assert hn.max_results == 30
        assert hn.min_score == 20
        assert hn.check_interval_days == 7

    def test_missing_config_loads_empty(self, tmp_path: Path):
        s = ResearchScout(config_path=tmp_path / "nonexistent.toml")
        assert s.sources == []


# ---------------------------------------------------------------------------
# Sources due tests
# ---------------------------------------------------------------------------


class TestSourcesDue:
    def test_all_due_on_first_run(self, scout: ResearchScout):
        """All sources are due when state file doesn't exist."""
        due = scout.sources_due()
        assert len(due) == 5

    def test_fresh_source_not_due(self, scout: ResearchScout):
        """Source checked recently should not be due."""
        scout._state["arxiv-qfin-pm"] = datetime.now(UTC).isoformat()
        due = scout.sources_due()
        due_names = {s.name for s in due}
        assert "arxiv-qfin-pm" not in due_names
        assert len(due) == 4  # reddit, web, github, and hackernews are still due

    def test_stale_source_is_due(self, scout: ResearchScout):
        """Source checked beyond its interval should be due."""
        old = datetime.now(UTC) - timedelta(days=60)
        scout._state["aqr-research"] = old.isoformat()
        due = scout.sources_due()
        due_names = {s.name for s in due}
        assert "aqr-research" in due_names


# ---------------------------------------------------------------------------
# Scanning tests
# ---------------------------------------------------------------------------


class TestScanArxiv:
    def test_arxiv_url_format(self, scout: ResearchScout):
        arxiv = next(s for s in scout.sources if s.name == "arxiv-qfin-pm")
        result = scout.scan_arxiv(arxiv)
        assert len(result.urls) == 1
        assert "export.arxiv.org/api/query" in result.urls[0]
        assert "max_results=5" in result.urls[0]
        assert result.error is None
        assert result.domain_focus == ["equities"]


class TestScanReddit:
    def test_reddit_result(self, scout: ResearchScout):
        reddit = next(s for s in scout.sources if s.name == "r-sportsbook")
        result = scout.scan_reddit(reddit)
        assert result.urls == ["r/sportsbook"]
        assert result.access_method == "reddit_mcp"
        assert result.error is None


class TestScanWeb:
    def test_web_result(self, scout: ResearchScout):
        web = next(s for s in scout.sources if s.name == "aqr-research")
        result = scout.scan_web(web)
        assert result.urls == ["https://www.aqr.com/Insights/Research"]
        assert result.access_method == "webfetch"
        assert result.error is None


class TestScanGithub:
    def test_github_result(self, scout: ResearchScout):
        gh = next(s for s in scout.sources if s.name == "gh-xgboost")
        result = scout.scan_github(gh)
        assert "github.com/dmlc/xgboost" in result.urls[0]
        assert result.access_method == "github_mcp"
        assert result.error is None
        assert result.domain_focus == ["infrastructure"]

    def test_github_missing_owner_repo(self, scout: ResearchScout):
        bad = SourceConfig(name="bad-gh", type="github", access_method="github_mcp")
        result = scout.scan_github(bad)
        assert result.error is not None
        assert "owner" in result.error


class TestScanHackernews:
    def test_hackernews_result(self, scout: ResearchScout):
        hn = next(s for s in scout.sources if s.name == "hn-show")
        result = scout.scan_hackernews(hn)
        assert "hacker-news.firebaseio.com" in result.urls[0]
        assert "showstories" in result.urls[0]
        assert result.access_method == "hn_api"
        assert result.error is None
        assert result.domain_focus == ["infrastructure"]

    def test_hackernews_title_includes_filter(self, scout: ResearchScout):
        hn = next(s for s in scout.sources if s.name == "hn-show")
        result = scout.scan_hackernews(hn)
        assert "filter:" in result.titles[0]
        assert "min score" in result.titles[0]

    def test_hackernews_invalid_feed(self, scout: ResearchScout):
        bad = SourceConfig(
            name="bad-hn",
            type="hackernews",
            access_method="hn_api",
            hn_feed="invalidfeed",
        )
        result = scout.scan_hackernews(bad)
        assert result.error is not None
        assert "invalidfeed" in result.error

    def test_hackernews_no_filter_no_score(self):
        """HN source with no query and no min_score should have simple title."""
        src = SourceConfig(
            name="hn-plain",
            type="hackernews",
            access_method="hn_api",
            hn_feed="topstories",
        )
        scout = ResearchScout.__new__(ResearchScout)
        result = scout.scan_hackernews(src)
        assert result.titles == ["HN topstories"]
        assert "filter:" not in result.titles[0]


class TestScanSource:
    def test_unknown_type(self, scout: ResearchScout):
        bad = SourceConfig(name="bad", type="unknown", access_method="none")
        result = scout.scan_source(bad)
        assert result.error is not None
        assert "Unknown source type" in result.error

    def test_dispatches_by_type(self, scout: ResearchScout):
        """scan_source dispatches correctly to type-specific handlers."""
        for src in scout.sources:
            result = scout.scan_source(src)
            assert result.error is None
            assert result.source == src.name


# ---------------------------------------------------------------------------
# State persistence tests
# ---------------------------------------------------------------------------


class TestStatePersistence:
    def test_save_load_roundtrip(self, scout: ResearchScout):
        scout._state["test-source"] = "2026-03-01T00:00:00+00:00"
        scout._save_state()

        # Load into a new scout
        scout2 = ResearchScout.__new__(ResearchScout)
        scout2.sources = []
        scout2._scout_cfg = scout._scout_cfg
        scout2._state = {}
        scout2._load_state()
        assert scout2._state["test-source"] == "2026-03-01T00:00:00+00:00"

    def test_sweep_updates_state(self, scout: ResearchScout):
        """Running a sweep should record timestamps for scanned sources."""
        results = scout.run_sweep()
        assert len(results) == 5
        for src in scout.sources:
            assert src.name in scout._state


# ---------------------------------------------------------------------------
# Output formatting tests
# ---------------------------------------------------------------------------


class TestFormatPending:
    def test_format_structure(self, scout: ResearchScout):
        results = [
            ScoutResult(
                source="test-src",
                access_method="webfetch",
                urls=["https://example.com"],
                titles=["Example Paper"],
                domain_focus=["equities"],
                fetched_at="2026-03-12T00:00:00+00:00",
            ),
        ]
        md = scout.format_pending(results)
        assert "# Research Scout" in md
        assert "## test-src" in md
        assert "**Domains**: equities" in md
        assert "[Example Paper](https://example.com)" in md

    def test_format_error_source(self, scout: ResearchScout):
        results = [
            ScoutResult(
                source="broken",
                access_method="webfetch",
                fetched_at="2026-03-12T00:00:00+00:00",
                error="Connection refused",
            ),
        ]
        md = scout.format_pending(results)
        assert "[ERROR]" in md
        assert "Connection refused" in md

    def test_write_pending(self, scout: ResearchScout):
        results = scout.run_sweep()
        out = scout.write_pending(results)
        assert out.exists()
        content = out.read_text()
        assert "# Research Scout" in content


# ---------------------------------------------------------------------------
# ArXiv XML parsing tests
# ---------------------------------------------------------------------------

_SAMPLE_ARXIV_XML = textwrap.dedent("""\
    <?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/1805.01104v7</id>
        <title>Empirical Asset Pricing via Machine Learning</title>
        <summary>We perform a comparative analysis of machine learning methods.</summary>
        <author><name>Shihao Gu</name></author>
        <author><name>Bryan Kelly</name></author>
        <author><name>Dacheng Xiu</name></author>
      </entry>
      <entry>
        <id>http://arxiv.org/abs/2305.19523v1</id>
        <title>Can LLMs Predict Stock Movements?</title>
        <summary>We study the ability of large language models.</summary>
        <author><name>Alejandro Lopez-Lira</name></author>
      </entry>
    </feed>
""")


class TestParseArxivXml:
    def test_parse_basic(self):
        papers = ResearchScout.parse_arxiv_xml(_SAMPLE_ARXIV_XML)
        assert len(papers) == 2

    def test_parse_fields(self):
        papers = ResearchScout.parse_arxiv_xml(_SAMPLE_ARXIV_XML)
        p = papers[0]
        assert p["title"] == "Empirical Asset Pricing via Machine Learning"
        assert "1805.01104" in p["url"]
        assert "comparative analysis" in p["summary"]

    def test_parse_arxiv_id(self):
        papers = ResearchScout.parse_arxiv_xml(_SAMPLE_ARXIV_XML)
        assert papers[0]["arxiv_id"] == "1805.01104"
        assert papers[1]["arxiv_id"] == "2305.19523"

    def test_parse_authors(self):
        papers = ResearchScout.parse_arxiv_xml(_SAMPLE_ARXIV_XML)
        assert papers[0]["authors"] == "Shihao Gu, Bryan Kelly, Dacheng Xiu"
        assert papers[1]["authors"] == "Alejandro Lopez-Lira"

    def test_version_stripped_from_id(self):
        """Version suffixes like v7 should be stripped from arxiv_id."""
        papers = ResearchScout.parse_arxiv_xml(_SAMPLE_ARXIV_XML)
        assert "v" not in papers[0]["arxiv_id"]

    def test_parse_empty(self):
        empty = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        papers = ResearchScout.parse_arxiv_xml(empty)
        assert papers == []

    def test_parse_malformed_xml(self):
        papers = ResearchScout.parse_arxiv_xml("not xml at all")
        assert papers == []

    def test_oversized_xml_rejected(self):
        huge = "x" * (11 * 1024 * 1024)
        papers = ResearchScout.parse_arxiv_xml(huge)
        assert papers == []


class TestBuildArxivUrls:
    def test_query_url(self):
        url = ResearchScout.build_arxiv_query_url("cat:q-fin.PM AND equity", max_results=15)
        assert "export.arxiv.org/api/query" in url
        assert "max_results=15" in url
        assert "sortBy=submittedDate" in url

    def test_id_url_single(self):
        url = ResearchScout.build_arxiv_id_url(["1805.01104"])
        assert "id_list=1805.01104" in url
        assert "max_results=1" in url

    def test_id_url_multiple(self):
        url = ResearchScout.build_arxiv_id_url(["1805.01104", "2305.19523"])
        assert "id_list=1805.01104,2305.19523" in url
        assert "max_results=2" in url


# ---------------------------------------------------------------------------
# Fallback chain tests
# ---------------------------------------------------------------------------


class TestAccessFallbacks:
    def test_all_methods_have_entry(self):
        """Every access_method in the TOML should have a fallback chain."""
        methods = {
            "webfetch_api",
            "reddit_mcp",
            "webfetch",
            "tavily_advanced",
            "firecrawl",
            "github_mcp",
            "hn_api",
        }
        for m in methods:
            assert m in ACCESS_FALLBACKS

    def test_chains_are_lists(self):
        for method, chain in ACCESS_FALLBACKS.items():
            assert isinstance(chain, list), f"{method} fallback is not a list"
