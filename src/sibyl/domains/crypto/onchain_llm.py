"""LLM interpretation of on-chain transaction patterns.

Feeds whale movements, exchange flows, and network health metrics
to Claude Haiku for structured sentiment analysis.

Budget: ~$0.005/call x 24/day = $3.60/month.

Requires: ``anthropic>=0.40``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class OnChainLLMConfig:
    """Configuration for :class:`OnChainLLMAnalyzer`."""

    llm_model: str = "claude-haiku-4-5-20251001"
    cache_ttl_seconds: float = 3600.0  # 1 hour
    max_retries: int = 2


@dataclass
class OnChainSignal:
    """Structured output from on-chain LLM analysis."""

    sentiment: float = 0.0  # -1 (distribution) to 1 (accumulation)
    confidence: float = 0.0  # 0-1
    classification: str = "neutral"  # "accumulation", "distribution", "neutral"
    reasoning: str = ""
    cached: bool = False


class OnChainLLMAnalyzer:
    """LLM-powered on-chain metrics interpreter.

    Feeds whale movements, exchange flows, and network health metrics
    to Claude Haiku for structured sentiment analysis.  Results are
    cached per-query with configurable TTL.

    Parameters
    ----------
    config : OnChainLLMConfig | None
        LLM model, cache TTL, retry settings.
    """

    def __init__(self, config: OnChainLLMConfig | None = None) -> None:
        self._config = config or OnChainLLMConfig()
        self._cache: dict[str, tuple[float, OnChainSignal]] = {}
        self._client: Any = None  # Shared Anthropic client (created lazily)

    @property
    def config(self) -> OnChainLLMConfig:
        return self._config

    # -- Core LLM call -------------------------------------------------------

    def _llm_analyze(self, prompt: str, cache_key: str) -> OnChainSignal:
        """Send analysis prompt to Claude with caching.

        Parameters
        ----------
        prompt : str
            Full prompt to send to Claude.
        cache_key : str
            Hash-based cache key for deduplication.

        Returns
        -------
        OnChainSignal
            Structured sentiment analysis.
        """
        # Check cache
        if cache_key in self._cache:
            ts, sig = self._cache[cache_key]
            if time.monotonic() - ts < self._config.cache_ttl_seconds:
                sig.cached = True
                return sig

        try:
            if self._client is None:
                import anthropic

                self._client = anthropic.Anthropic()
            msg = self._client.messages.create(
                model=self._config.llm_model,
                max_tokens=300,
                messages=[{"role": "user", "content": prompt}],
            )
            text_block = next((b for b in msg.content if hasattr(b, "text")), None)
            text = text_block.text.strip() if text_block else ""
            # Handle potential markdown code fences
            if text.startswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

            data = json.loads(text)
            signal = OnChainSignal(
                sentiment=max(-1.0, min(1.0, float(data.get("sentiment", 0.0)))),
                confidence=max(0.0, min(1.0, float(data.get("confidence", 0.0)))),
                classification=data.get("classification", "neutral"),
                reasoning=data.get("reasoning", ""),
            )
        except ImportError:
            signal = OnChainSignal(reasoning="anthropic not installed")
        except Exception:
            logger.debug("On-chain LLM analysis failed", exc_info=True)
            signal = OnChainSignal(reasoning="analysis failed")

        self._cache[cache_key] = (time.monotonic(), signal)
        # Bounded cache — evict oldest TTL-expired entries when > 1000 keys.
        # Previously unbounded; 24/7 service slowly leaked memory on cache misses.
        if len(self._cache) > 1000:
            now = time.monotonic()
            ttl = self._config.cache_ttl_seconds
            self._cache = {
                k: v for k, v in self._cache.items()
                if now - v[0] < ttl
            }
        return signal

    # -- Analysis methods ----------------------------------------------------

    def analyze_whale_movements(
        self,
        metrics: dict[str, Any],
    ) -> OnChainSignal:
        """Analyze whale transaction patterns.

        Parameters
        ----------
        metrics : dict[str, Any]
            Keys: ``large_tx_count``, ``whale_balance_change``,
            ``exchange_deposits``.

        Returns
        -------
        OnChainSignal
            Sentiment analysis of whale activity.
        """
        prompt = (
            "Analyze these whale movement metrics for Bitcoin:\n"
            f"- Large transaction count (>$100K): "
            f"{metrics.get('large_tx_count', 'N/A')}\n"
            f"- Whale wallet balance change (24h): "
            f"{metrics.get('whale_balance_change', 'N/A')}\n"
            f"- Exchange deposit volume: "
            f"{metrics.get('exchange_deposits', 'N/A')}\n\n"
            'Return JSON: {"sentiment": float -1 to 1, '
            '"confidence": float 0-1, '
            '"classification": "accumulation"|"distribution"|"neutral", '
            '"reasoning": "1 sentence"}\n'
            "Return ONLY valid JSON."
        )
        key = hashlib.md5(json.dumps(metrics, sort_keys=True, default=str).encode()).hexdigest()
        return self._llm_analyze(prompt, f"whale_{key}")

    def analyze_exchange_flows(
        self,
        inflow: float,
        outflow: float,
        net_flow: float = 0.0,
        reserve_change: float = 0.0,
    ) -> OnChainSignal:
        """Analyze exchange inflow/outflow patterns.

        Parameters
        ----------
        inflow : float
            Exchange inflow in USD (24h).
        outflow : float
            Exchange outflow in USD (24h).
        net_flow : float
            Net flow (inflow - outflow).
        reserve_change : float
            Fractional change in exchange reserves.

        Returns
        -------
        OnChainSignal
            Sentiment analysis of exchange flows.
        """
        prompt = (
            "Analyze Bitcoin exchange flow data:\n"
            f"- Exchange inflow (24h): ${inflow:,.0f}\n"
            f"- Exchange outflow (24h): ${outflow:,.0f}\n"
            f"- Net flow: ${net_flow:,.0f}\n"
            f"- Reserve change: {reserve_change:+.2%}\n\n"
            "Positive net flow = more going to exchanges "
            "(potential selling pressure).\n"
            "Negative = withdrawing (potential accumulation).\n\n"
            'Return JSON: {"sentiment": float -1 to 1, '
            '"confidence": float 0-1, '
            '"classification": "accumulation"|"distribution"|"neutral", '
            '"reasoning": "1 sentence"}\n'
            "Return ONLY valid JSON."
        )
        key = hashlib.md5(f"{inflow}:{outflow}:{net_flow}".encode()).hexdigest()
        return self._llm_analyze(prompt, f"flow_{key}")

    def analyze_network_health(
        self,
        hashrate: float = 0.0,
        active_addresses: int = 0,
        mempool_size: int = 0,
        avg_fee: float = 0.0,
    ) -> OnChainSignal:
        """Analyze network health metrics.

        Parameters
        ----------
        hashrate : float
            Network hashrate in EH/s.
        active_addresses : int
            Number of active addresses in 24h.
        mempool_size : int
            Number of transactions in the mempool.
        avg_fee : float
            Average transaction fee in USD.

        Returns
        -------
        OnChainSignal
            Sentiment analysis of network health.
        """
        prompt = (
            "Analyze Bitcoin network health:\n"
            f"- Hashrate: {hashrate:.1f} EH/s\n"
            f"- Active addresses (24h): {active_addresses:,}\n"
            f"- Mempool size: {mempool_size:,} transactions\n"
            f"- Average fee: ${avg_fee:.2f}\n\n"
            'Return JSON: {"sentiment": float -1 to 1, '
            '"confidence": float 0-1, '
            '"classification": "accumulation"|"distribution"|"neutral", '
            '"reasoning": "1 sentence"}\n'
            "Return ONLY valid JSON."
        )
        key = hashlib.md5(f"{hashrate}:{active_addresses}".encode()).hexdigest()
        return self._llm_analyze(prompt, f"health_{key}")

    # -- Feature extraction --------------------------------------------------

    def extract_features(
        self,
        on_chain_data: dict[str, Any],
    ) -> dict[str, float]:
        """Extract all on-chain LLM features from raw metrics.

        Calls all three analysis methods and combines results into
        a flat feature dict.

        Parameters
        ----------
        on_chain_data : dict[str, Any]
            Raw on-chain metrics.  Expected keys: ``whale_metrics``
            (dict), ``exchange_inflow``, ``exchange_outflow``,
            ``net_flow``, ``hashrate``, ``active_addresses``.

        Returns
        -------
        dict[str, float]
            Feature dict with keys: ``onchain_sentiment``,
            ``whale_activity_score``, ``exchange_flow_signal``,
            ``network_health_score``.
        """
        # Whale analysis
        whale = self.analyze_whale_movements(on_chain_data.get("whale_metrics", {}))

        # Exchange flow
        flow = self.analyze_exchange_flows(
            inflow=on_chain_data.get("exchange_inflow", 0),
            outflow=on_chain_data.get("exchange_outflow", 0),
            net_flow=on_chain_data.get("net_flow", 0),
        )

        # Network health
        health = self.analyze_network_health(
            hashrate=on_chain_data.get("hashrate", 0),
            active_addresses=on_chain_data.get("active_addresses", 0),
        )

        # Combine signals
        sentiment = (whale.sentiment + flow.sentiment + health.sentiment) / 3.0

        flow_signal = 0
        if flow.classification == "accumulation":
            flow_signal = 1
        elif flow.classification == "distribution":
            flow_signal = -1

        return {
            "onchain_sentiment": sentiment,
            "whale_activity_score": (whale.sentiment + 1) / 2,  # Normalize to 0-1
            "exchange_flow_signal": float(flow_signal),
            "network_health_score": (health.sentiment + 1) / 2,  # Normalize to 0-1
        }
