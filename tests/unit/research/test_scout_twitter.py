"""Tests for Twitter source type in the research scout."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from sibyl.research.scout import ResearchScout, SourceConfig


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_TWITTER_TOML = textwrap.dedent("""\
    [scout]
    output_file = "research/scout-pending.md"
    state_file = "research/scout-state.json"

    [[sources]]
    name = "twitter-nolimitgains"
    type = "twitter"
    access_method = "twstalker"
    twitter_handle = "NoLimitGains"
    check_interval_days = 3
    domain_focus = ["crypto", "economics", "equities"]
""")


@pytest.fixture()
def twitter_scout(tmp_path: Path) -> ResearchScout:
    cfg = tmp_path / "configs" / "research_sources.toml"
    cfg.parent.mkdir()
    cfg.write_text(_TWITTER_TOML)
    (tmp_path / "research").mkdir()
    s = ResearchScout(config_path=cfg)
    s._scout_cfg["output_file"] = str(tmp_path / "research" / "scout-pending.md")
    s._scout_cfg["state_file"] = str(tmp_path / "research" / "scout-state.json")
    s._state = {}
    return s


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestScanTwitter:
    def test_scan_twitter_builds_twstalker_url(self, twitter_scout: ResearchScout):
        src = twitter_scout.sources[0]
        result = twitter_scout.scan_twitter(src)
        assert result.urls == ["https://twstalker.com/NoLimitGains"]
        assert result.titles == ["Twitter: @NoLimitGains"]
        assert result.error is None
        assert result.domain_focus == ["crypto", "economics", "equities"]

    def test_scan_twitter_strips_at_sign(self):
        src = SourceConfig(
            name="test-at",
            type="twitter",
            access_method="twstalker",
            twitter_handle="@NoLimitGains",
        )
        scout = ResearchScout.__new__(ResearchScout)
        result = scout.scan_twitter(src)
        assert result.urls == ["https://twstalker.com/NoLimitGains"]
        assert result.titles == ["Twitter: @NoLimitGains"]

    def test_scan_twitter_missing_handle_error(self):
        src = SourceConfig(
            name="bad-twitter",
            type="twitter",
            access_method="twstalker",
            twitter_handle="",
        )
        scout = ResearchScout.__new__(ResearchScout)
        result = scout.scan_twitter(src)
        assert result.error is not None
        assert "twitter_handle" in result.error

    def test_scan_source_dispatches_twitter(self, twitter_scout: ResearchScout):
        src = twitter_scout.sources[0]
        result = twitter_scout.scan_source(src)
        assert result.error is None
        assert result.source == "twitter-nolimitgains"
        assert "twstalker.com" in result.urls[0]

    def test_twitter_config_loading(self, twitter_scout: ResearchScout):
        assert len(twitter_scout.sources) == 1
        src = twitter_scout.sources[0]
        assert src.type == "twitter"
        assert src.access_method == "twstalker"
        assert src.twitter_handle == "NoLimitGains"
        assert src.check_interval_days == 3
        assert src.domain_focus == ["crypto", "economics", "equities"]
