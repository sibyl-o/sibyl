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
import sys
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

# Explicit override for the snapshot writer-id (a systemd unit may pin one).
WRITER_ID_ENV = "SIBYL_LLM_SNAPSHOT_WRITER_ID"


def _resolve_writer_id() -> str:
    """Identify which paper process is writing snapshot rows.

    Every crypto paper writer shares one ``data/crypto/llm_signal_snapshots.jsonl``
    under the common WorkingDirectory — production ``sibyl-paper-crypto`` plus
    the tournament ``crypto_*`` configs and the v17-cohort shadow — so their rows
    commingle. The writer-id tags each row so a training run can isolate exactly
    one process's served sequence (production's, for the same-tick train==serve
    join) instead of the several-times-redundant union.

    Resolution order:
      1. ``SIBYL_LLM_SNAPSHOT_WRITER_ID`` env — an explicit pin wins.
      2. the ``--config`` path's stem — every writer is launched
         ``sibyl run --paper --config <path>`` and the stem uniquely names it
         (``paper-crypto`` vs ``crypto_aggressive``/…), stable across restarts.
      3. ``"unknown"`` — a fallback that never raises; an unattributed row is
         still a valid, honest row.

    Fail-soft: any unexpected error resolving the id degrades to ``"unknown"``
    rather than propagating into the (otherwise fail-soft) cache constructor.
    """
    try:
        pinned = os.environ.get(WRITER_ID_ENV, "").strip()
        if pinned:
            return pinned
        argv = sys.argv or []
        for i, tok in enumerate(argv):
            if tok == "--config" and i + 1 < len(argv):
                return Path(argv[i + 1]).stem
            if tok.startswith("--config="):
                return Path(tok.split("=", 1)[1]).stem
        return "unknown"
    except Exception:  # noqa: BLE001 — provenance is best-effort, never fatal
        return "unknown"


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
        from sibyl.domains.crypto.data.news_sentiment import (
            NewsSentimentAnalyzer,
            NewsSentimentConfig,
        )
        from sibyl.domains.crypto.llm_signals.news_analyzer import NewsAnalyzerConfig

        cfg = config or {}
        analyzer = ClaudeNewsAnalyzer(
            NewsAnalyzerConfig(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        )
        detector = NarrativeRegimeDetector()
        # The CryptoCompare News v2 endpoint 401s unauthenticated — WITHOUT a key
        # every fetch_headlines() returns [], the analyzer short-circuits to the
        # neutral all-zero snapshot, and the accrual log fills with degenerate
        # rows a challenger can't learn from (a tree never splits on a constant).
        # So the key is what makes the 12 llm_* features carry real signal.
        # .strip() defends against a trailing newline in /etc/sibyl/env (a
        # whitespace-padded key still 401s — the silent-degeneration trap).
        cryptocompare_key = os.environ.get("CRYPTOCOMPARE_API_KEY", "").strip()
        if not cryptocompare_key:
            # Loud, not silent: an empty key reproduces EXACTLY the degenerate
            # all-zero accrual this wiring exists to end (the flag looks healthy
            # while the challenger's training set fills with a constant). Warn so
            # the missing key surfaces in the journal instead of as dead features.
            logger.warning(
                "CRYPTOCOMPARE_API_KEY empty/unset — news fetch will 401 and the "
                "12 llm_* features accrue as degenerate all-zero rows a challenger "
                "cannot learn from. Set the key in /etc/sibyl/env to light them up."
            )
        fetcher = NewsSentimentAnalyzer(NewsSentimentConfig(api_key=cryptocompare_key))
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
        writer_id = _resolve_writer_id()
        persisting_refresher = persisting_refresh_fn(
            refresher,
            path=snapshot_log_path,
            writer_id=writer_id,
            llm_backed=analyzer._use_llm,  # noqa: SLF001 — provenance stamp
            ttl_seconds=cache_cfg.ttl_seconds,
            # v3 provenance (#1442): stamp whether the backing news fetch was a
            # rate-limited body so the training join can exclude those rows.
            # getattr-safe: an injected/test fetcher without the probe degrades
            # to "unknown" provenance, never to a dead cache construction.
            rate_limited_fn=getattr(fetcher, "last_fetch_rate_limited", None),
        )
        cache = LLMSignalCache(cache_cfg, refresh_fn=persisting_refresher)
        logger.info(
            "LLM signal cache enabled (assets=%s, llm_backed=%s, writer_id=%s, snapshot_log=%s)",
            cache_cfg.assets,
            analyzer._use_llm,  # noqa: SLF001 — observability only
            writer_id,
            snapshot_log_path,
        )
        return cache
    except Exception:  # noqa: BLE001
        logger.warning("LLM signal cache construction failed — disabled", exc_info=True)
        return None
