"""Analyzer → LLMSignalSnapshot refresh pipeline (WS2-A PR-A1).

Closes the dark wire: the extractor has read 12 ``llm_*`` features off
``context["llm_signals"]`` since Phase 4 (``_llm_signal_features``), but
nothing ever produced that snapshot. This module is the producer:

    headlines (CryptoCompare, fail-soft [])
        → :class:`ClaudeNewsAnalyzer` (LLM when keyed, keyword fallback else)
        → :class:`NarrativeRegimeDetector`
        → :class:`LLMSignalSnapshot`  (the exact 12-field contract)

:class:`LLMSignalRefresher` is the ``refresh_fn`` for :class:`LLMSignalCache`
(``(asset) -> LLMSignalSnapshot``); it keeps per-asset previous state for the
two derivative fields (``social_momentum``, ``event_recency_hours``).

EARN-THROUGH-THE-GATE (never force-inject): producing the snapshot only makes
the extractor emit real values instead of NaN — the PRODUCTION model
(crypto_v16b) selects its frozen feature list, which excludes every ``llm_*``
column, so production predictions are bit-identical with the flag on or off.
Only a tournament challenger trained WITH these columns can consume them, and
it must win the gate to matter.

Rollout: everything here is behind ``SIBYL_CRYPTO_LLM_SIGNALS=1``
(default OFF). Costs are bounded by the cache's ``max_daily_cost_usd`` guard
and the analyzer's keyword fallback (zero-cost when no Anthropic key).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.llm_signals.narrative_regime import (
    NarrativeRegime,
    NarrativeRegimeDetector,
)
from sibyl.domains.crypto.llm_signals.news_analyzer import (
    _EVENT_TYPE_ORD,
    ClaudeNewsAnalyzer,
    NewsAnalysis,
)
from sibyl.domains.crypto.llm_signals.signal_cache import (
    LLMSignalCache,
    LLMSignalCacheConfig,
    LLMSignalSnapshot,
)
from sibyl.domains.crypto.llm_signals.snapshot_log import (
    DEFAULT_SNAPSHOT_LOG_PATH,
    persisting_refresh_fn,
)

logger = logging.getLogger(__name__)

# Recency saturates at one week — beyond that "hours since last event" carries
# no additional signal and unbounded growth would dominate normalization.
_RECENCY_CAP_HOURS = 168.0

LLM_SIGNALS_ENV = "SIBYL_CRYPTO_LLM_SIGNALS"


def build_snapshot(
    analysis: NewsAnalysis,
    regime: NarrativeRegime,
    *,
    prev: LLMSignalSnapshot | None = None,
    hours_since_last_event: float | None = None,
) -> LLMSignalSnapshot:
    """Map analyzer outputs onto the 12-field snapshot contract (pure).

    * ``event_*`` derive from ``analysis.structured_events``: count, max
      magnitude, and the ORDINAL of the highest-magnitude event's type
      (``_EVENT_TYPE_ORD`` — the same vocabulary the analyzer prompts with).
    * ``event_recency_hours`` is caller-supplied state (the refresher tracks
      when it last saw events); 0.0 both for "events right now" and for
      "never seen any" — matching the snapshot's neutral default.
    * ``social_momentum`` = current social sentiment − previous snapshot's
      (0.0 without a previous reading).
    """
    events = analysis.structured_events or []
    event_severity = max((float(e.magnitude) for e in events), default=0.0)
    if events:
        dominant = max(events, key=lambda e: float(e.magnitude))
        event_type_encoded = _EVENT_TYPE_ORD.get(dominant.event_type, 0)
        recency = 0.0
    else:
        event_type_encoded = 0
        # Panel consensus (5/5): "never seen an event" must NOT read as 0.0 —
        # that is "event happening NOW". No-history reads as the CAP
        # (semantically "no recent event"), so 0.0 strictly means fresh.
        recency = (
            _RECENCY_CAP_HOURS
            if hours_since_last_event is None
            else min(hours_since_last_event, _RECENCY_CAP_HOURS)
        )

    social = float(analysis.social_sentiment) if analysis.social_sentiment is not None else 0.0
    social_momentum = social - float(prev.social_sentiment) if prev is not None else 0.0

    return LLMSignalSnapshot(
        news_sentiment=float(analysis.sentiment_score),
        news_confidence=float(analysis.confidence),
        event_count=len(events),
        regime_risk_on=float(regime.risk_on),
        regime_risk_off=float(regime.risk_off),
        regime_regulatory_fear=float(regime.regulatory_fear),
        regime_neutral=float(regime.neutral),
        event_severity=event_severity,
        event_type_encoded=event_type_encoded,
        event_recency_hours=recency,
        social_sentiment=social,
        social_momentum=social_momentum,
    )


class LLMSignalRefresher:
    """The cache's ``refresh_fn``: ``(asset) -> LLMSignalSnapshot``.

    Holds per-asset state for the derivative fields. Fail-soft at every step —
    a failed headline fetch / analyzer call / classification returns the
    NEUTRAL snapshot (the extractor's 12 features then read as neutral, never
    stale garbage, and the cache's TTL keeps serving the last good snapshot
    until it expires).
    """

    # A previous snapshot older than this is NOT a valid momentum baseline —
    # after sustained refresh failures, "current − hours-old prev" would
    # inject a spurious momentum spike on recovery (panel GLM H3).
    _PREV_FRESH_SECONDS = 1800.0

    # Assets come from LLMSignalCacheConfig.assets (a small fixed list), so the
    # per-asset state dicts are bounded by construction. Single-writer: only
    # the cache's one refresh daemon calls __call__; get() never touches this
    # state — plain dicts are safe (GIL-atomic assignment).
    def __init__(
        self,
        *,
        news_analyzer: ClaudeNewsAnalyzer,
        regime_detector: NarrativeRegimeDetector,
        headline_fn: Callable[[str], list[str]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._news_analyzer = news_analyzer
        self._regime_detector = regime_detector
        self._headline_fn = headline_fn
        self._clock = clock  # monotonic: deltas immune to NTP wall-clock jumps
        self._prev: dict[str, tuple[float, LLMSignalSnapshot]] = {}
        self._last_event_ts: dict[str, float] = {}

    def __call__(self, asset: str) -> LLMSignalSnapshot:
        try:
            if not asset or not asset.replace("-", "").isalnum() or len(asset) > 12:
                # Defensive: the asset rides into an LLM prompt — never let a
                # malformed/adversarial symbol through (headlines are sanitized
                # by the analyzer; the symbol must be shaped like one).
                logger.warning("LLM signal refresh: rejecting malformed asset %r", asset)
                return LLMSignalSnapshot()
            headlines = self._headline_fn(asset)
            analysis = self._news_analyzer.analyze(headlines, asset=asset)
            regime = self._regime_detector.classify(analysis)
            now = self._clock()
            if analysis.structured_events:
                self._last_event_ts[asset] = now
            last_ts = self._last_event_ts.get(asset)
            hours_since = ((now - last_ts) / 3600.0) if last_ts is not None else None
            # Momentum baseline only if the previous snapshot is FRESH — a
            # prev stranded by refresh failures must not fabricate a spike.
            prev_entry = self._prev.get(asset)
            prev = None
            if prev_entry is not None and (now - prev_entry[0]) <= self._PREV_FRESH_SECONDS:
                prev = prev_entry[1]
            snapshot = build_snapshot(
                analysis,
                regime,
                prev=prev,
                hours_since_last_event=hours_since,
            )
            self._prev[asset] = (now, snapshot)
            return snapshot
        except Exception:  # noqa: BLE001
            logger.warning("LLM signal refresh failed for %s", asset, exc_info=True)
            return LLMSignalSnapshot()


def make_llm_signal_cache(
    config: dict[str, Any] | None = None,
) -> LLMSignalCache | None:
    """Env-gated constructor for the production wiring (plugin init).

    Returns ``None`` unless ``SIBYL_CRYPTO_LLM_SIGNALS=1`` — the plugin then
    skips injection entirely and the extractor's 12 ``llm_*`` features stay
    NaN, exactly today's behavior. When enabled:

    * the news analyzer runs LLM-backed iff ``ANTHROPIC_API_KEY`` is set,
      else its zero-cost keyword fallback (train==serve parity for
      fallback-trained challengers);
    * the cache's daily-cost guard + TTL come from ``LLMSignalCacheConfig``
      defaults unless overridden via ``config`` (the plugin's TOML dict).

    Never raises — any construction failure logs and returns ``None``.
    """
    try:
        if os.environ.get(LLM_SIGNALS_ENV) != "1":
            return None
        from sibyl.domains.crypto.data.news_sentiment import NewsSentimentAnalyzer
        from sibyl.domains.crypto.llm_signals.news_analyzer import NewsAnalyzerConfig

        cfg = config or {}
        analyzer = ClaudeNewsAnalyzer(
            NewsAnalyzerConfig(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        )
        detector = NarrativeRegimeDetector()
        fetcher = NewsSentimentAnalyzer()
        refresher = LLMSignalRefresher(
            news_analyzer=analyzer,
            regime_detector=detector,
            headline_fn=fetcher.fetch_headlines,
        )
        cache_cfg = LLMSignalCacheConfig(
            # TTL = 3× the refresh interval (panel consensus): with TTL ==
            # interval, every refresh's network latency opened a window where
            # get() served the neutral default — a periodic fabricated
            # signal-dropout, worse than briefly-stale data.
            ttl_seconds=float(cfg.get("llm_signals_ttl_seconds", 900.0)),
            refresh_interval_seconds=float(cfg.get("llm_signals_refresh_seconds", 300.0)),
            assets=list(cfg.get("llm_signals_assets", ["BTC", "ETH"])),
            max_daily_cost_usd=float(cfg.get("llm_signals_max_daily_cost_usd", 5.0)),
        )
        # WS2-A PR-A2: persist every served snapshot so a future challenger can
        # train on EXACTLY what was served (the #1363 skew fix). The decorator
        # wraps the pure refresher; one row per refresh cycle per asset (NOT per
        # get(), which re-serves the cached snapshot for the whole TTL). The
        # write is fail-soft — a disk failure degrades to "no accrual", never to
        # "no signal", so production trading is unaffected.
        snapshot_log_path = Path(
            cfg.get("llm_signals_snapshot_log_path", str(DEFAULT_SNAPSHOT_LOG_PATH))
        )
        persisting_refresher = persisting_refresh_fn(
            refresher,
            path=snapshot_log_path,
            llm_backed=analyzer._use_llm,  # noqa: SLF001 — provenance stamp
            ttl_seconds=cache_cfg.ttl_seconds,
        )
        cache = LLMSignalCache(cache_cfg, refresh_fn=persisting_refresher)
        logger.info(
            "LLM signal cache enabled (assets=%s, llm_backed=%s, snapshot_log=%s)",
            cache_cfg.assets,
            analyzer._use_llm,  # noqa: SLF001 — observability only
            snapshot_log_path,
        )
        return cache
    except Exception:  # noqa: BLE001
        logger.warning("LLM signal cache construction failed — disabled", exc_info=True)
        return None
