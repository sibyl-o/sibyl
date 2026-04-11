"""Twitter KOL sentiment monitor — scrape → NLP → regime detect → IPC signals."""

from __future__ import annotations

import json
import logging
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)


# ── dataclasses ──────────────────────────────────────────────────────────


@dataclass
class KOLMonitorConfig:
    poll_interval_s: float = 900.0  # 15 min
    sentiment_shift_threshold: float = 0.5
    ipc_dir: str = IPC_BASE_DIR
    max_daily_llm_cost_usd: float = 5.0
    mirror_base_url: str = "https://twstalker.com"
    enabled: bool = True


@dataclass
class KOLProfile:
    handle: str
    name: str
    domain_focus: list[str] = field(default_factory=lambda: ["crypto", "economics"])
    weight: float = 1.0


@dataclass(frozen=True)
class KOLSentimentSnapshot:
    handle: str
    sentiment_score: float = 0.0  # -1 to 1
    confidence: float = 0.0
    regime: str = "neutral"  # bullish/bearish/neutral
    key_themes: tuple[str, ...] = ()
    n_tweets: int = 0
    scraped_at: str = ""


@dataclass
class KOLSignal:
    consensus_sentiment: float = 0.0
    consensus_confidence: float = 0.0
    bullish_count: int = 0
    bearish_count: int = 0
    regime_shift_detected: bool = False
    shift_direction: str = ""  # "" | "bullish" | "bearish"
    kol_snapshots: list[KOLSentimentSnapshot] = field(default_factory=list)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "consensus_sentiment": self.consensus_sentiment,
            "consensus_confidence": self.consensus_confidence,
            "bullish_count": self.bullish_count,
            "bearish_count": self.bearish_count,
            "regime_shift_detected": self.regime_shift_detected,
            "shift_direction": self.shift_direction,
            "kol_snapshots": [
                {
                    "handle": s.handle,
                    "sentiment_score": s.sentiment_score,
                    "confidence": s.confidence,
                    "regime": s.regime,
                    "key_themes": list(s.key_themes),
                    "n_tweets": s.n_tweets,
                    "scraped_at": s.scraped_at,
                }
                for s in self.kol_snapshots
            ],
            "updated_at": self.updated_at,
        }


DEFAULT_KOLS = [
    KOLProfile(
        handle="NoLimitGains",
        name="NoLimit",
        domain_focus=["crypto", "economics"],
        weight=1.0,
    ),
]


# ── keyword fallback ─────────────────────────────────────────────────────

_BULLISH_KW = frozenset(
    {
        "bull",
        "bullish",
        "long",
        "buy",
        "calls",
        "moon",
        "rally",
        "breakout",
        "higher",
        "pump",
        "rip",
        "accumulate",
        "bid",
        "support",
        "bottom",
    }
)
_BEARISH_KW = frozenset(
    {
        "bear",
        "bearish",
        "short",
        "sell",
        "puts",
        "crash",
        "dump",
        "breakdown",
        "lower",
        "drop",
        "collapse",
        "top",
        "resistance",
        "overvalued",
        "exit",
    }
)


def _keyword_sentiment(tweets: list[str]) -> tuple[float, float]:
    """Simple keyword-based sentiment as LLM fallback. Returns (score, confidence)."""
    if not tweets:
        return 0.0, 0.0
    bull = 0
    bear = 0
    for text in tweets:
        words = set(text.lower().split())
        bull += len(words & _BULLISH_KW)
        bear += len(words & _BEARISH_KW)
    total = bull + bear
    if total == 0:
        return 0.0, 0.0
    score = (bull - bear) / total  # -1 to 1
    confidence = min(total / (len(tweets) * 2), 1.0)
    return score, confidence


# ── monitor ──────────────────────────────────────────────────────────────


class TwitterKOLMonitor:
    """Monitor Twitter KOLs for sentiment and regime shifts."""

    def __init__(
        self,
        config: KOLMonitorConfig | None = None,
        kols: list[KOLProfile] | None = None,
        http_client: Any | None = None,
        news_analyzer: Any | None = None,
    ) -> None:
        self.config = config or KOLMonitorConfig()
        self.kols = kols or list(DEFAULT_KOLS)
        self._http = http_client
        self._analyzer = news_analyzer
        self._dedup: Any | None = None
        self._previous: dict[str, KOLSentimentSnapshot] = {}
        self._latest_signal: KOLSignal | None = None

    def _get_http(self) -> Any:
        if self._http is not None:
            return self._http
        import httpx

        self._http = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._http

    def _get_dedup(self) -> Any:
        if self._dedup is not None:
            return self._dedup
        try:
            from sibyl.domains.shared.news_dedup import JaccardDedup

            self._dedup = JaccardDedup(threshold=0.6)
        except ImportError:
            self._dedup = None
        return self._dedup

    # ── scraping ─────────────────────────────────────────────────────

    _TWEET_PATTERN = re.compile(
        r'<div[^>]*class="[^"]*tweet-content[^"]*"[^>]*>(.*?)</div>',
        re.DOTALL,
    )

    def _scrape_tweets(self, handle: str) -> list[str]:
        """Scrape recent tweets from TwStalker mirror."""
        url = f"{self.config.mirror_base_url}/{handle.lstrip('@')}"
        try:
            resp = self._get_http().get(url)
            resp.raise_for_status()
        except Exception:
            logger.warning("Failed to scrape %s", url)
            return []

        html = resp.text
        # Extract tweet text from HTML
        tweets: list[str] = []
        for match in self._TWEET_PATTERN.finditer(html):
            text = match.group(1).strip()
            # Strip HTML tags
            text = re.sub(r"<[^>]+>", "", text).strip()
            if text and len(text) > 10:
                tweets.append(text)

        # Fallback: try paragraph-based extraction
        if not tweets:
            for match in re.finditer(r"<p[^>]*>(.*?)</p>", html, re.DOTALL):
                text = re.sub(r"<[^>]+>", "", match.group(1)).strip()
                if text and len(text) > 20:
                    tweets.append(text)

        return tweets[:50]  # cap at 50 most recent

    def _dedup_tweets(self, tweets: list[str]) -> list[str]:
        """Remove near-duplicate tweets using Jaccard dedup."""
        dedup = self._get_dedup()
        if dedup is None:
            return tweets
        unique: list[str] = []
        for tweet in tweets:
            if not dedup.is_duplicate(tweet):
                unique.append(tweet)
        return unique

    # ── analysis ─────────────────────────────────────────────────────

    def _analyze_kol(self, profile: KOLProfile) -> KOLSentimentSnapshot:
        """Scrape + analyze a single KOL's recent tweets."""
        tweets = self._scrape_tweets(profile.handle)
        tweets = self._dedup_tweets(tweets)

        if not tweets:
            return KOLSentimentSnapshot(
                handle=profile.handle,
                scraped_at=datetime.now(UTC).isoformat(),
            )

        # Try LLM analysis first, fall back to keywords
        score, confidence, themes = 0.0, 0.0, ()
        if self._analyzer is not None:
            try:
                result = self._analyzer.analyze(tweets)
                if isinstance(result, dict):
                    score = float(result.get("sentiment", 0.0))
                    confidence = float(result.get("confidence", 0.0))
                    raw_themes = result.get("themes", ())
                    themes = tuple(raw_themes) if raw_themes else ()
            except Exception:
                logger.debug("LLM analysis failed for %s, using keywords", profile.handle)
                score, confidence = _keyword_sentiment(tweets)
        else:
            score, confidence = _keyword_sentiment(tweets)

        regime = self._classify_regime(score)

        return KOLSentimentSnapshot(
            handle=profile.handle,
            sentiment_score=score,
            confidence=confidence,
            regime=regime,
            key_themes=themes,
            n_tweets=len(tweets),
            scraped_at=datetime.now(UTC).isoformat(),
        )

    @staticmethod
    def _classify_regime(sentiment_score: float) -> str:
        """Map sentiment score to regime label."""
        if sentiment_score >= 0.3:
            return "bullish"
        elif sentiment_score <= -0.3:
            return "bearish"
        return "neutral"

    def _detect_shift(
        self,
        current: KOLSentimentSnapshot,
        previous: KOLSentimentSnapshot | None,
    ) -> bool:
        """Detect regime transition above threshold."""
        if previous is None:
            return False
        if current.regime == previous.regime:
            return False
        delta = abs(current.sentiment_score - previous.sentiment_score)
        return delta >= self.config.sentiment_shift_threshold

    def _compute_consensus(self, snapshots: list[KOLSentimentSnapshot]) -> KOLSignal:
        """Weighted average sentiment across all KOLs."""
        if not snapshots:
            return KOLSignal(updated_at=datetime.now(UTC).isoformat())

        # Build weight map
        weight_map = {k.handle: k.weight for k in self.kols}

        total_weight = 0.0
        weighted_sentiment = 0.0
        weighted_confidence = 0.0
        bullish = 0
        bearish = 0
        shift_detected = False
        shift_dir = ""

        for snap in snapshots:
            w = weight_map.get(snap.handle, 1.0)
            total_weight += w
            weighted_sentiment += snap.sentiment_score * w
            weighted_confidence += snap.confidence * w
            if snap.regime == "bullish":
                bullish += 1
            elif snap.regime == "bearish":
                bearish += 1

            # Check for shifts
            prev = self._previous.get(snap.handle)
            if self._detect_shift(snap, prev):
                shift_detected = True
                shift_dir = snap.regime

        if total_weight > 0:
            weighted_sentiment /= total_weight
            weighted_confidence /= total_weight

        return KOLSignal(
            consensus_sentiment=weighted_sentiment,
            consensus_confidence=weighted_confidence,
            bullish_count=bullish,
            bearish_count=bearish,
            regime_shift_detected=shift_detected,
            shift_direction=shift_dir,
            kol_snapshots=list(snapshots),
            updated_at=datetime.now(UTC).isoformat(),
        )

    # ── IPC ──────────────────────────────────────────────────────────

    def write_ipc(self, signal: KOLSignal) -> None:
        """Atomic write KOL signal to IPC directory."""
        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)
        target = ipc_dir / "kol_signals.json"

        data = signal.to_dict()
        # Atomic write via temp file
        try:
            fd = tempfile.NamedTemporaryFile(
                mode="w",
                dir=str(ipc_dir),
                suffix=".tmp",
                delete=False,
            )
            json.dump(data, fd, indent=2)
            fd.flush()
            fd.close()
            Path(fd.name).rename(target)
        except Exception:
            logger.exception("Failed to write KOL IPC signal")

    # ── features ─────────────────────────────────────────────────────

    def get_features(self) -> dict[str, float]:
        """Return 6-feature dict for extractor consumption."""
        if self._latest_signal is None:
            return {
                "kol_consensus_sentiment": float("nan"),
                "kol_consensus_confidence": float("nan"),
                "kol_bullish_ratio": float("nan"),
                "kol_regime_shift": float("nan"),
                "kol_shift_direction_enc": float("nan"),
                "kol_n_kols": float("nan"),
            }
        sig = self._latest_signal
        n_snaps = len(sig.kol_snapshots)
        bullish_ratio = sig.bullish_count / max(n_snaps, 1)
        # Encode shift direction: bullish=1, bearish=-1, none=0
        dir_enc = 0.0
        if sig.shift_direction == "bullish":
            dir_enc = 1.0
        elif sig.shift_direction == "bearish":
            dir_enc = -1.0

        return {
            "kol_consensus_sentiment": sig.consensus_sentiment,
            "kol_consensus_confidence": sig.consensus_confidence,
            "kol_bullish_ratio": bullish_ratio,
            "kol_regime_shift": 1.0 if sig.regime_shift_detected else 0.0,
            "kol_shift_direction_enc": dir_enc,
            "kol_n_kols": float(n_snaps),
        }

    # ── run ──────────────────────────────────────────────────────────

    def run_once(self) -> KOLSignal:
        """Single poll cycle: scrape → analyze → detect shifts → consensus → IPC."""
        snapshots: list[KOLSentimentSnapshot] = []
        for profile in self.kols:
            snap = self._analyze_kol(profile)
            snapshots.append(snap)

        signal = self._compute_consensus(snapshots)

        # Update previous state for shift detection
        for snap in snapshots:
            self._previous[snap.handle] = snap

        self._latest_signal = signal
        self.write_ipc(signal)
        return signal

    async def run(self) -> None:
        """Main async loop at poll_interval_s."""
        import asyncio

        logger.info(
            "KOL monitor starting (poll=%.0fs, %d KOLs)",
            self.config.poll_interval_s,
            len(self.kols),
        )
        while True:
            try:
                self.run_once()
            except Exception:
                logger.exception("KOL monitor poll failed")
            await asyncio.sleep(self.config.poll_interval_s)
