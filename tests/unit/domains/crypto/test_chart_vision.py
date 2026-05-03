"""Tests for ChartPatternVLM — vision-language chart pattern recognition."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.chart_vision import (
    ChartAnalysis,
    ChartPatternVLM,
    ChartVisionConfig,
)

try:
    import matplotlib  # noqa: F401

    _has_matplotlib = True
except ImportError:
    _has_matplotlib = False

_needs_mpl = pytest.mark.skipif(not _has_matplotlib, reason="matplotlib not installed")


# =========================================================================
# Helpers
# =========================================================================


def _make_ohlcv_df(n: int = 60) -> pd.DataFrame:
    """Generate a simple synthetic OHLCV DataFrame."""
    rng = np.random.RandomState(42)
    close = 100.0 + np.cumsum(rng.randn(n) * 0.5)
    return pd.DataFrame(
        {
            "open": close - rng.rand(n) * 0.3,
            "high": close + rng.rand(n) * 0.5,
            "low": close - rng.rand(n) * 0.5,
            "close": close,
            "volume": rng.randint(1000, 10000, size=n).astype(float),
        }
    )


# =========================================================================
# ChartVisionConfig
# =========================================================================


class TestChartVisionConfig:
    def test_defaults(self) -> None:
        cfg = ChartVisionConfig()
        assert cfg.chart_width == 800
        assert cfg.chart_height == 400
        assert cfg.window == 50
        assert cfg.llm_model == "claude-haiku-4-5-20251001"
        assert cfg.cache_ttl_seconds == 14400.0


# =========================================================================
# ChartAnalysis
# =========================================================================


class TestChartAnalysis:
    def test_defaults(self) -> None:
        analysis = ChartAnalysis()
        assert analysis.pattern == "none"
        assert analysis.pattern_encoded == 0
        assert analysis.confidence == 0.0
        assert analysis.direction == 0
        assert analysis.support_level == 0.0
        assert analysis.resistance_level == 0.0
        assert analysis.description == ""
        assert analysis.cached is False


# =========================================================================
# PATTERN_MAP
# =========================================================================


class TestPatternMap:
    def test_completeness(self) -> None:
        """All patterns have unique integer codes."""
        vlm = ChartPatternVLM()
        codes = list(vlm.PATTERN_MAP.values())
        assert len(codes) == len(set(codes)), "Duplicate pattern codes"
        assert len(vlm.PATTERN_MAP) == 14

    def test_encoded_lookup(self) -> None:
        """PATTERN_MAP returns correct ints for known patterns."""
        pm = ChartPatternVLM.PATTERN_MAP
        assert pm["none"] == 0
        assert pm["head_and_shoulders"] == 1
        assert pm["double_top"] == 3
        assert pm["bull_flag"] == 7
        assert pm["breakout"] == 13


# =========================================================================
# render_chart
# =========================================================================


@_needs_mpl
class TestRenderChart:
    def test_returns_png_bytes(self) -> None:
        """Renders a chart and returns non-empty PNG bytes."""
        vlm = ChartPatternVLM(ChartVisionConfig(window=20))
        df = _make_ohlcv_df(30)
        png = vlm.render_chart(df, window=20)
        assert isinstance(png, bytes)
        assert len(png) > 100
        # PNG magic bytes
        assert png[:4] == b"\x89PNG"

    def test_render_uses_config_window(self) -> None:
        """When window=0, uses config default."""
        vlm = ChartPatternVLM(ChartVisionConfig(window=10))
        df = _make_ohlcv_df(30)
        png = vlm.render_chart(df, window=0)
        assert isinstance(png, bytes)
        assert len(png) > 0


# =========================================================================
# extract_features — cache
# =========================================================================


@_needs_mpl
class TestExtractFeaturesCache:
    def test_cache_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Second call with same data returns cached features."""
        vlm = ChartPatternVLM()

        # Mock analyze_chart to track calls
        call_count = 0

        def mock_analyze(png: bytes) -> ChartAnalysis:
            nonlocal call_count
            call_count += 1
            return ChartAnalysis(
                pattern="double_top",
                pattern_encoded=3,
                confidence=0.8,
                direction=-1,
            )

        monkeypatch.setattr(vlm, "analyze_chart", mock_analyze)

        df = _make_ohlcv_df(60)

        # First call
        f1 = vlm.extract_features(df)
        assert call_count == 1
        assert f1["chart_pattern_encoded"] == 3.0

        # Second call — same data, should use cache
        vlm.extract_features(df)
        assert call_count == 1  # Not called again

    def test_extract_features_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns dict with 3 expected keys."""
        vlm = ChartPatternVLM()
        monkeypatch.setattr(
            vlm,
            "analyze_chart",
            lambda png: ChartAnalysis(
                pattern="bull_flag",
                pattern_encoded=7,
                confidence=0.6,
                direction=1,
            ),
        )
        df = _make_ohlcv_df(60)
        features = vlm.extract_features(df)
        assert set(features.keys()) == {
            "chart_pattern_encoded",
            "chart_pattern_confidence",
            "chart_direction",
        }
        assert features["chart_pattern_encoded"] == 7.0
        assert features["chart_pattern_confidence"] == 0.6
        assert features["chart_direction"] == 1.0


# =========================================================================
# analyze_chart — no anthropic
# =========================================================================


class TestAnalyzeChartFallback:
    def test_no_claude_cli(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns default ChartAnalysis when sibyl.claude_cli can't import.

        The wrapper ships with sibyl itself so this fallback is normally
        unreachable — covered here for the degraded-install case.
        """
        vlm = ChartPatternVLM()

        import builtins

        real_import = builtins.__import__

        def mock_import(name: str, *args: object, **kwargs: object) -> object:
            # The migration switched from `import anthropic` to
            # `from sibyl import claude_cli as anthropic`. The fromlist
            # contains "claude_cli" when the latter form is used.
            fromlist = args[2] if len(args) >= 3 else kwargs.get("fromlist")
            if name == "sibyl" and fromlist and "claude_cli" in fromlist:
                raise ImportError("no claude_cli")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", mock_import)
        result = vlm.analyze_chart(b"fake png")
        assert result.description == "claude_cli unavailable"
        assert result.pattern == "none"
