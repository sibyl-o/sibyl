"""Vision-language model chart pattern recognition.

Renders OHLCV data as candlestick charts, feeds to Claude vision API
for pattern detection (head-and-shoulders, double-top, flags, etc.).

Budget: ~$0.02/chart x 2 assets x 6/day = $7.20/month.

Requires: ``anthropic>=0.40``, ``matplotlib>=3.5``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

try:
    import pandas as pd  # type: ignore[import-untyped]
except ImportError:
    pd = None  # type: ignore[assignment]


@dataclass
class ChartVisionConfig:
    """Configuration for :class:`ChartPatternVLM`."""

    chart_width: int = 800
    chart_height: int = 400
    window: int = 50  # OHLCV bars to render
    llm_model: str = "claude-haiku-4-5-20251001"
    cache_ttl_seconds: float = 14400.0  # 4 hours


@dataclass
class ChartAnalysis:
    """Structured output from chart pattern analysis."""

    pattern: str = "none"  # e.g. "head_and_shoulders", "double_top"
    pattern_encoded: int = 0  # Integer encoding from PATTERN_MAP
    confidence: float = 0.0  # 0-1
    direction: int = 0  # -1 (bearish), 0 (neutral), 1 (bullish)
    support_level: float = 0.0
    resistance_level: float = 0.0
    description: str = ""
    cached: bool = False


class ChartPatternVLM:
    """Vision-language model pipeline for chart pattern recognition.

    Renders OHLCV data as a candlestick+volume chart image, then
    sends it to Claude's vision API for technical pattern detection.

    Parameters
    ----------
    config : ChartVisionConfig | None
        Chart dimensions, LLM model, cache TTL.
    """

    PATTERN_MAP: dict[str, int] = {
        "none": 0,
        "head_and_shoulders": 1,
        "inverse_head_and_shoulders": 2,
        "double_top": 3,
        "double_bottom": 4,
        "ascending_triangle": 5,
        "descending_triangle": 6,
        "bull_flag": 7,
        "bear_flag": 8,
        "rising_wedge": 9,
        "falling_wedge": 10,
        "channel_up": 11,
        "channel_down": 12,
        "breakout": 13,
    }

    def __init__(self, config: ChartVisionConfig | None = None) -> None:
        self._config = config or ChartVisionConfig()
        self._cache: dict[str, tuple[float, ChartAnalysis]] = {}
        self._client: Any = None  # Shared Anthropic client (created lazily)

    @property
    def config(self) -> ChartVisionConfig:
        return self._config

    # -- Rendering -----------------------------------------------------------

    def render_chart(self, ohlcv_df: Any, window: int = 0) -> bytes:
        """Render candlestick + volume chart as PNG bytes.

        Uses matplotlib with Agg backend (no display required).

        Parameters
        ----------
        ohlcv_df : DataFrame
            Must have columns: ``open``, ``high``, ``low``, ``close``,
            ``volume``.
        window : int
            Number of bars to render (0 = use config default).

        Returns
        -------
        bytes
            PNG image data.
        """
        import matplotlib  # type: ignore[import-untyped]

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # type: ignore[import-untyped]
        from matplotlib.patches import Rectangle  # type: ignore[import-untyped]

        window = window or self._config.window
        df = ohlcv_df.tail(window).reset_index(drop=True)

        fig, (ax1, ax2) = plt.subplots(
            2,
            1,
            figsize=(
                self._config.chart_width / 100,
                self._config.chart_height / 100,
            ),
            gridspec_kw={"height_ratios": [3, 1]},
            sharex=True,
        )

        # Candlestick chart
        for i, row in df.iterrows():
            color = "green" if row["close"] >= row["open"] else "red"
            body_low = min(row["open"], row["close"])
            body_high = max(row["open"], row["close"])
            ax1.add_patch(
                Rectangle(
                    (i - 0.3, body_low),
                    0.6,
                    max(body_high - body_low, 0.001),  # Avoid zero-height
                    facecolor=color,
                    edgecolor=color,
                )
            )
            # Wick
            ax1.plot(
                [i, i],
                [row["low"], row["high"]],
                color=color,
                linewidth=0.5,
            )

        ax1.set_xlim(-1, len(df))
        ax1.set_ylim(df["low"].min() * 0.99, df["high"].max() * 1.01)
        ax1.set_ylabel("Price")
        ax1.grid(True, alpha=0.3)

        # Volume bars
        colors = ["green" if c >= o else "red" for o, c in zip(df["open"], df["close"])]
        ax2.bar(range(len(df)), df["volume"], color=colors, alpha=0.7)
        ax2.set_ylabel("Volume")
        ax2.grid(True, alpha=0.3)

        plt.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=100, bbox_inches="tight")
        plt.close(fig)
        buf.seek(0)
        return buf.read()

    # -- Analysis ------------------------------------------------------------

    def analyze_chart(self, png_bytes: bytes) -> ChartAnalysis:
        """Send chart image to Claude vision API for pattern analysis.

        Parameters
        ----------
        png_bytes : bytes
            PNG image data of a candlestick chart.

        Returns
        -------
        ChartAnalysis
            Detected pattern, confidence, direction, and levels.
        """
        try:
            # CLI-routed via sibyl.claude_cli; see src/sibyl/claude_cli.py.
            # The wrapper ships with sibyl so this import is normally
            # infallible — the except branch only triggers in degraded
            # installs where sibyl itself is broken.
            from sibyl import claude_cli as anthropic
        except ImportError:
            return ChartAnalysis(description="claude_cli unavailable")

        try:
            if self._client is None:
                self._client = anthropic.Anthropic()
            b64 = base64.b64encode(png_bytes).decode()

            patterns_list = ", ".join(self.PATTERN_MAP.keys())

            msg = self._client.messages.create(
                model=self._config.llm_model,
                max_tokens=300,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": b64,
                                },
                            },
                            {
                                "type": "text",
                                "text": (
                                    "Analyze this candlestick chart for "
                                    "technical patterns.\n"
                                    "Return JSON with these fields:\n"
                                    f"- pattern: string (one of: {patterns_list})\n"
                                    "- confidence: float 0-1\n"
                                    "- direction: int (-1=bearish, 0=neutral, "
                                    "1=bullish)\n"
                                    "- support_level: float (estimated support "
                                    "price)\n"
                                    "- resistance_level: float (estimated "
                                    "resistance price)\n"
                                    "- description: string (1-2 sentence "
                                    "description)\n\n"
                                    "Return ONLY valid JSON."
                                ),
                            },
                        ],
                    }
                ],
            )

            text_block = next((b for b in msg.content if hasattr(b, "text")), None)
            text = text_block.text.strip() if text_block else ""
            # Handle potential markdown code fences
            if text.startswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

            data = json.loads(text)
            pattern = data.get("pattern", "none")
            return ChartAnalysis(
                pattern=pattern,
                pattern_encoded=self.PATTERN_MAP.get(pattern, 0),
                confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
                direction=max(-1, min(1, int(data.get("direction", 0)))),
                support_level=float(data.get("support_level", 0.0)),
                resistance_level=float(data.get("resistance_level", 0.0)),
                description=data.get("description", ""),
            )
        except Exception:
            logger.debug("Chart analysis failed", exc_info=True)
            return ChartAnalysis()

    # -- Feature extraction --------------------------------------------------

    def extract_features(self, ohlcv_df: Any) -> dict[str, float]:
        """Full pipeline: render -> analyze -> extract features.

        Results are cached by the hash of recent close prices.

        Parameters
        ----------
        ohlcv_df : DataFrame
            Must have columns: ``open``, ``high``, ``low``, ``close``,
            ``volume``.

        Returns
        -------
        dict[str, float]
            Feature dict with keys ``chart_pattern_encoded``,
            ``chart_pattern_confidence``, ``chart_direction``.
        """
        # Cache key from last N close prices
        closes = ohlcv_df["close"].tail(self._config.window).values
        cache_key = hashlib.md5(np.asarray(closes).tobytes()).hexdigest()

        if cache_key in self._cache:
            ts, analysis = self._cache[cache_key]
            if time.monotonic() - ts < self._config.cache_ttl_seconds:
                analysis.cached = True
                return {
                    "chart_pattern_encoded": float(analysis.pattern_encoded),
                    "chart_pattern_confidence": analysis.confidence,
                    "chart_direction": float(analysis.direction),
                }

        png = self.render_chart(ohlcv_df)
        analysis = self.analyze_chart(png)
        self._cache[cache_key] = (time.monotonic(), analysis)
        # Bounded cache — evict TTL-expired entries when > 500 keys.
        if len(self._cache) > 500:
            now = time.monotonic()
            ttl = self._config.cache_ttl_seconds
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < ttl}

        return {
            "chart_pattern_encoded": float(analysis.pattern_encoded),
            "chart_pattern_confidence": analysis.confidence,
            "chart_direction": float(analysis.direction),
        }
