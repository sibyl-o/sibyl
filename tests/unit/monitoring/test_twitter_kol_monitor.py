"""Tests for TwitterKOLMonitor."""

from __future__ import annotations

import json
import math
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.twitter_kol_monitor import (
    DEFAULT_KOLS,
    KOLMonitorConfig,
    KOLProfile,
    KOLSentimentSnapshot,
    KOLSignal,
    TwitterKOLMonitor,
    _keyword_sentiment,
)

# ── dataclass tests ──────────────────────────────────────────────────────


class TestDataclasses:
    def test_config_defaults(self):
        cfg = KOLMonitorConfig()
        assert cfg.poll_interval_s == 900.0
        assert cfg.enabled is True
        assert cfg.mirror_base_url == "https://twstalker.com"

    def test_profile_defaults(self):
        p = KOLProfile(handle="test", name="Test")
        assert p.weight == 1.0
        assert p.domain_focus == ["crypto", "economics"]

    def test_snapshot_frozen(self):
        s = KOLSentimentSnapshot(handle="test")
        with pytest.raises(AttributeError):  # frozen=True
            s.handle = "other"  # type: ignore[misc]

    def test_signal_to_dict(self):
        snap = KOLSentimentSnapshot(handle="test", sentiment_score=0.5, regime="bullish")
        sig = KOLSignal(consensus_sentiment=0.5, kol_snapshots=[snap])
        d = sig.to_dict()
        assert d["consensus_sentiment"] == 0.5
        assert len(d["kol_snapshots"]) == 1
        assert d["kol_snapshots"][0]["handle"] == "test"

    def test_signal_to_dict_themes_serialized(self):
        snap = KOLSentimentSnapshot(handle="test", key_themes=("btc", "rally"))
        sig = KOLSignal(kol_snapshots=[snap])
        d = sig.to_dict()
        assert d["kol_snapshots"][0]["key_themes"] == ["btc", "rally"]

    def test_default_kols_has_nolimitgains(self):
        assert len(DEFAULT_KOLS) >= 1
        assert DEFAULT_KOLS[0].handle == "NoLimitGains"


# ── keyword sentiment ────────────────────────────────────────────────────


class TestKeywordSentiment:
    def test_bullish_tweets(self):
        score, conf = _keyword_sentiment(["going long BTC, bullish breakout"])
        assert score > 0
        assert conf > 0

    def test_bearish_tweets(self):
        score, conf = _keyword_sentiment(["crash incoming, sell everything, bearish"])
        assert score < 0

    def test_empty_tweets(self):
        score, conf = _keyword_sentiment([])
        assert score == 0.0
        assert conf == 0.0

    def test_neutral_tweets(self):
        score, conf = _keyword_sentiment(["the weather is nice today"])
        assert score == 0.0
        assert conf == 0.0

    def test_mixed_tweets(self):
        score, conf = _keyword_sentiment(["bull and bear cancel out"])
        # One bullish + one bearish keyword → net 0
        assert score == pytest.approx(0.0)


# ── scraping ─────────────────────────────────────────────────────────────


class TestScraping:
    def _make_monitor(self, http_client=None):
        return TwitterKOLMonitor(
            config=KOLMonitorConfig(),
            http_client=http_client,
        )

    def test_scrape_tweets_success(self):
        html = """
        <div class="tweet-content media-body">This is a test tweet about BTC going up</div>
        <div class="tweet-content media-body">Another tweet about the market rally today</div>
        """
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mon = self._make_monitor(http_client=mock_client)
        tweets = mon._scrape_tweets("NoLimitGains")
        assert len(tweets) >= 1
        mock_client.get.assert_called_once()

    def test_scrape_tweets_network_error(self):
        mock_client = MagicMock()
        mock_client.get.side_effect = Exception("Network error")
        mon = self._make_monitor(http_client=mock_client)
        tweets = mon._scrape_tweets("NoLimitGains")
        assert tweets == []

    def test_scrape_tweets_fallback_paragraphs(self):
        html = (
            '<p class="content">This is a longer paragraph tweet'
            " about markets and trading today</p>"
        )
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mon = self._make_monitor(http_client=mock_client)
        tweets = mon._scrape_tweets("test")
        assert len(tweets) >= 1

    def test_scrape_strips_at_prefix(self):
        mock_resp = MagicMock()
        mock_resp.text = '<div class="tweet-content">Hello world test tweet</div>'
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mon = self._make_monitor(http_client=mock_client)
        mon._scrape_tweets("@somehandle")
        url = mock_client.get.call_args[0][0]
        assert "/@" not in url
        assert "/somehandle" in url

    def test_scrape_caps_at_50(self):
        divs = "\n".join(
            f'<div class="tweet-content">Tweet number {i} is a reasonably long text</div>'
            for i in range(60)
        )
        mock_resp = MagicMock()
        mock_resp.text = divs
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mon = self._make_monitor(http_client=mock_client)
        tweets = mon._scrape_tweets("test")
        assert len(tweets) <= 50


# ── analysis ─────────────────────────────────────────────────────────────


class TestAnalysis:
    def test_classify_regime_bullish(self):
        assert TwitterKOLMonitor._classify_regime(0.5) == "bullish"

    def test_classify_regime_bearish(self):
        assert TwitterKOLMonitor._classify_regime(-0.5) == "bearish"

    def test_classify_regime_neutral(self):
        assert TwitterKOLMonitor._classify_regime(0.0) == "neutral"
        assert TwitterKOLMonitor._classify_regime(0.2) == "neutral"
        assert TwitterKOLMonitor._classify_regime(-0.2) == "neutral"

    def test_detect_shift_transition(self):
        mon = TwitterKOLMonitor()
        prev = KOLSentimentSnapshot(handle="x", sentiment_score=-0.5, regime="bearish")
        curr = KOLSentimentSnapshot(handle="x", sentiment_score=0.5, regime="bullish")
        assert mon._detect_shift(curr, prev) is True

    def test_detect_shift_same_regime(self):
        mon = TwitterKOLMonitor()
        prev = KOLSentimentSnapshot(handle="x", sentiment_score=0.4, regime="bullish")
        curr = KOLSentimentSnapshot(handle="x", sentiment_score=0.5, regime="bullish")
        assert mon._detect_shift(curr, prev) is False

    def test_detect_shift_no_previous(self):
        mon = TwitterKOLMonitor()
        curr = KOLSentimentSnapshot(handle="x", sentiment_score=0.5, regime="bullish")
        assert mon._detect_shift(curr, None) is False

    def test_detect_shift_below_threshold(self):
        mon = TwitterKOLMonitor(config=KOLMonitorConfig(sentiment_shift_threshold=0.8))
        prev = KOLSentimentSnapshot(handle="x", sentiment_score=-0.1, regime="neutral")
        curr = KOLSentimentSnapshot(handle="x", sentiment_score=0.5, regime="bullish")
        # Delta = 0.6 < threshold 0.8 → no shift
        assert mon._detect_shift(curr, prev) is False

    def test_analyze_kol_keyword_fallback(self):
        """No LLM analyzer → falls back to keyword sentiment."""
        html = (
            '<div class="tweet-content media-body">'
            "super bullish on BTC, going long, rally incoming</div>"
        )
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mon = TwitterKOLMonitor(http_client=mock_client)
        snap = mon._analyze_kol(KOLProfile(handle="test", name="Test"))
        assert snap.handle == "test"
        # Should be bullish from keywords
        assert snap.sentiment_score >= 0

    def test_analyze_kol_llm_analyzer(self):
        """LLM analyzer returns dict → used for scoring."""
        html = (
            '<div class="tweet-content media-body">BTC breakout confirmed with massive volume</div>'
        )
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        mock_analyzer = MagicMock()
        mock_analyzer.analyze.return_value = {
            "sentiment": 0.8,
            "confidence": 0.9,
            "themes": ["breakout", "volume"],
        }

        mon = TwitterKOLMonitor(http_client=mock_client, news_analyzer=mock_analyzer)
        snap = mon._analyze_kol(KOLProfile(handle="test", name="Test"))
        assert snap.sentiment_score == pytest.approx(0.8)
        assert snap.confidence == pytest.approx(0.9)
        assert snap.key_themes == ("breakout", "volume")

    def test_analyze_kol_empty_tweets(self):
        mock_client = MagicMock()
        mock_client.get.side_effect = Exception("fail")
        mon = TwitterKOLMonitor(http_client=mock_client)
        snap = mon._analyze_kol(KOLProfile(handle="test", name="Test"))
        assert snap.n_tweets == 0
        assert snap.sentiment_score == 0.0


# ── consensus ────────────────────────────────────────────────────────────


class TestConsensus:
    def test_consensus_single(self):
        mon = TwitterKOLMonitor()
        snaps = [
            KOLSentimentSnapshot(
                handle="NoLimitGains",
                sentiment_score=0.8,
                confidence=0.9,
                regime="bullish",
            )
        ]
        sig = mon._compute_consensus(snaps)
        assert sig.consensus_sentiment == pytest.approx(0.8)
        assert sig.bullish_count == 1
        assert sig.bearish_count == 0

    def test_consensus_multiple(self):
        mon = TwitterKOLMonitor(
            kols=[
                KOLProfile(handle="a", name="A", weight=1.0),
                KOLProfile(handle="b", name="B", weight=1.0),
            ]
        )
        snaps = [
            KOLSentimentSnapshot(
                handle="a",
                sentiment_score=0.8,
                confidence=0.9,
                regime="bullish",
            ),
            KOLSentimentSnapshot(
                handle="b",
                sentiment_score=-0.4,
                confidence=0.7,
                regime="bearish",
            ),
        ]
        sig = mon._compute_consensus(snaps)
        assert sig.consensus_sentiment == pytest.approx(0.2)
        assert sig.bullish_count == 1
        assert sig.bearish_count == 1

    def test_consensus_weighted(self):
        mon = TwitterKOLMonitor(
            kols=[
                KOLProfile(handle="a", name="A", weight=3.0),
                KOLProfile(handle="b", name="B", weight=1.0),
            ]
        )
        snaps = [
            KOLSentimentSnapshot(handle="a", sentiment_score=1.0, confidence=1.0, regime="bullish"),
            KOLSentimentSnapshot(
                handle="b", sentiment_score=-1.0, confidence=1.0, regime="bearish"
            ),
        ]
        sig = mon._compute_consensus(snaps)
        # (3*1 + 1*(-1)) / 4 = 0.5
        assert sig.consensus_sentiment == pytest.approx(0.5)

    def test_consensus_empty(self):
        mon = TwitterKOLMonitor()
        sig = mon._compute_consensus([])
        assert sig.consensus_sentiment == 0.0


# ── IPC ──────────────────────────────────────────────────────────────────


class TestIPC:
    def test_write_ipc_atomic(self, tmp_path):
        cfg = KOLMonitorConfig(ipc_dir=str(tmp_path))
        mon = TwitterKOLMonitor(config=cfg)
        sig = KOLSignal(consensus_sentiment=0.5, updated_at="2026-01-01T00:00:00")
        mon.write_ipc(sig)
        target = tmp_path / "kol_signals.json"
        assert target.exists()
        data = json.loads(target.read_text())
        assert data["consensus_sentiment"] == 0.5

    def test_write_ipc_creates_dir(self, tmp_path):
        subdir = tmp_path / "nested" / "ipc"
        cfg = KOLMonitorConfig(ipc_dir=str(subdir))
        mon = TwitterKOLMonitor(config=cfg)
        sig = KOLSignal(updated_at="2026-01-01T00:00:00")
        mon.write_ipc(sig)
        assert (subdir / "kol_signals.json").exists()


# ── features ─────────────────────────────────────────────────────────────


class TestFeatures:
    def test_get_features_all_keys(self):
        mon = TwitterKOLMonitor()
        snap = KOLSentimentSnapshot(
            handle="test",
            sentiment_score=0.5,
            confidence=0.8,
            regime="bullish",
        )
        mon._latest_signal = KOLSignal(
            consensus_sentiment=0.5,
            consensus_confidence=0.8,
            bullish_count=1,
            kol_snapshots=[snap],
        )
        feats = mon.get_features()
        assert len(feats) == 6
        assert "kol_consensus_sentiment" in feats
        assert "kol_consensus_confidence" in feats
        assert "kol_bullish_ratio" in feats
        assert "kol_regime_shift" in feats
        assert "kol_shift_direction_enc" in feats
        assert "kol_n_kols" in feats

    def test_get_features_default_nan(self):
        mon = TwitterKOLMonitor()
        feats = mon.get_features()
        for v in feats.values():
            assert math.isnan(v)

    def test_get_features_shift_direction_encoding(self):
        mon = TwitterKOLMonitor()
        mon._latest_signal = KOLSignal(
            shift_direction="bearish",
            regime_shift_detected=True,
            kol_snapshots=[KOLSentimentSnapshot(handle="x")],
        )
        feats = mon.get_features()
        assert feats["kol_shift_direction_enc"] == -1.0
        assert feats["kol_regime_shift"] == 1.0


# ── run_once ─────────────────────────────────────────────────────────────


class TestRunOnce:
    def test_run_once_full_cycle(self, tmp_path):
        html = (
            '<div class="tweet-content media-body">BTC is going to moon, super bullish rally</div>'
        )
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        cfg = KOLMonitorConfig(ipc_dir=str(tmp_path))
        mon = TwitterKOLMonitor(config=cfg, http_client=mock_client)
        sig = mon.run_once()

        assert sig.updated_at != ""
        assert len(sig.kol_snapshots) == 1
        # IPC file written
        assert (tmp_path / "kol_signals.json").exists()
        # Features available
        feats = mon.get_features()
        assert feats["kol_n_kols"] == 1.0

    def test_run_once_updates_previous(self, tmp_path):
        html = '<div class="tweet-content media-body">BTC bullish breakout confirmed rally</div>'
        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()
        mock_client = MagicMock()
        mock_client.get.return_value = mock_resp

        cfg = KOLMonitorConfig(ipc_dir=str(tmp_path))
        mon = TwitterKOLMonitor(config=cfg, http_client=mock_client)
        mon.run_once()

        # Previous should be populated
        assert "NoLimitGains" in mon._previous
