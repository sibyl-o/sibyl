"""Thread-safe LLM signal cache with optional background refresh.

Stores :class:`LLMSignalSnapshot` per asset with TTL expiration.
Optionally runs a daemon thread that calls the refresh callback on a
configurable interval.

Design:
    - Thread-safe via :class:`threading.Lock`.
    - Background thread is a daemon (dies with the main process).
    - If the refresh callback fails, stale data is served until TTL expires,
      then ``LLMSignalSnapshot()`` (all-zero defaults) is returned.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMSignalSnapshot:
    """Structured LLM signal output for one asset.

    All-zero defaults represent a neutral / degraded state.
    """

    news_sentiment: float = 0.0  # Claude sentiment: -1 (bearish) to 1 (bullish)
    news_confidence: float = 0.0  # Claude's confidence in the signal: 0 to 1
    event_count: int = 0  # Number of significant events detected
    regime_risk_on: float = 0.0  # Binary-ish: risk-on narrative
    regime_risk_off: float = 0.0  # Binary-ish: risk-off narrative
    regime_regulatory_fear: float = 0.0  # Binary-ish: regulatory fear
    regime_neutral: float = 0.0  # Binary-ish: no strong narrative
    # Phase 4: event extraction
    event_severity: float = 0.0  # Max magnitude of recent events (0-1)
    event_type_encoded: int = 0  # Ordinal: dominant event type (0-7)
    event_recency_hours: float = 0.0  # Hours since last significant event
    # Phase 4: social sentiment LLM
    social_sentiment: float = 0.0  # Claude social media sentiment [-1, 1]
    social_momentum: float = 0.0  # Sentiment delta vs previous reading

    @property
    def is_default(self) -> bool:
        return self.news_sentiment == 0.0 and self.news_confidence == 0.0 and self.event_count == 0


@dataclass
class LLMSignalCacheConfig:
    """Configuration for :class:`LLMSignalCache`."""

    ttl_seconds: float = 300.0  # 5 minutes
    refresh_interval_seconds: float = 300.0  # 5 minutes
    assets: list[str] = field(default_factory=lambda: ["BTC", "ETH"])
    enabled: bool = True
    max_daily_cost_usd: float = 5.0  # Cost guard


class LLMSignalCache:
    """Thread-safe cache for LLM signal snapshots.

    Parameters
    ----------
    config : LLMSignalCacheConfig | None
        Tunable thresholds.
    refresh_fn : callable | None
        ``(asset: str) -> LLMSignalSnapshot``.  Called by the background
        thread to populate the cache.  If ``None``, no background refresh.
    """

    def __init__(
        self,
        config: LLMSignalCacheConfig | None = None,
        refresh_fn: Callable[..., LLMSignalSnapshot] | None = None,
    ) -> None:
        self._config = config or LLMSignalCacheConfig()
        self._refresh_fn = refresh_fn

        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, LLMSignalSnapshot]] = {}  # key → (timestamp, snapshot)
        self._daily_cost_usd: float = 0.0
        self._cost_reset_time: float = time.monotonic()

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def get(self, asset: str) -> LLMSignalSnapshot:
        """Return cached snapshot, or neutral defaults if expired/missing."""
        with self._lock:
            entry = self._cache.get(asset)
            if entry is None:
                return LLMSignalSnapshot()
            ts, snapshot = entry
            if time.monotonic() - ts > self._config.ttl_seconds:
                return LLMSignalSnapshot()
            return snapshot

    def set(self, asset: str, snapshot: LLMSignalSnapshot) -> None:
        """Manually set a snapshot (e.g. for testing or offline mode)."""
        with self._lock:
            self._cache[asset] = (time.monotonic(), snapshot)

    def start_background_refresh(self) -> None:
        """Launch a daemon thread that refreshes all assets periodically."""
        if self._thread is not None or self._refresh_fn is None:
            return
        if not self._config.enabled:
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._refresh_loop,
            daemon=True,
            name="llm-signal-refresh",
        )
        self._thread.start()
        logger.info(
            "LLM signal background refresh started (interval=%ds, assets=%s)",
            int(self._config.refresh_interval_seconds),
            self._config.assets,
        )

    def stop_background_refresh(self) -> None:
        """Signal the background thread to stop."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def record_cost(self, cost_usd: float) -> bool:
        """Record API cost.  Returns False if daily budget exceeded."""
        with self._lock:
            now = time.monotonic()
            if now - self._cost_reset_time > 86400:
                self._daily_cost_usd = 0.0
                self._cost_reset_time = now

            self._daily_cost_usd += cost_usd
            if self._daily_cost_usd > self._config.max_daily_cost_usd:
                logger.warning(
                    "LLM daily cost limit reached ($%.2f / $%.2f)",
                    self._daily_cost_usd,
                    self._config.max_daily_cost_usd,
                )
                return False
            return True

    @property
    def daily_cost_usd(self) -> float:
        return self._daily_cost_usd

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # -- Internals --------------------------------------------------------

    def _refresh_loop(self) -> None:
        """Background loop: refresh all assets, then sleep."""
        while not self._stop_event.is_set():
            for asset in self._config.assets:
                if self._stop_event.is_set():
                    return
                if self._daily_cost_usd >= self._config.max_daily_cost_usd:
                    break
                try:
                    assert self._refresh_fn is not None
                    snapshot = self._refresh_fn(asset)
                    self.set(asset, snapshot)
                except Exception:
                    logger.warning(
                        "LLM signal refresh failed for %s",
                        asset,
                        exc_info=True,
                    )
            self._stop_event.wait(timeout=self._config.refresh_interval_seconds)
