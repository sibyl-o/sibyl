#!/usr/bin/env python3
"""Edge scanner service — writes contract edges to IPC for OCaml execution.

This is the Phase 2 version of paper_edge_harvester.py. Instead of
executing paper trades directly, it scans contracts, computes edges,
and writes them to /tmp/sibyl-dx/contract_edges.json for OCaml's
EdgeHarvester strategy to consume and execute.

Python is the ML brain (feature extraction + model inference).
OCaml is the execution engine (risk gates + order placement).

Usage:
    uv run python scripts/edge_scanner_service.py
    uv run python scripts/edge_scanner_service.py --once
    uv run python scripts/edge_scanner_service.py --arb  # Enable cross-exchange arb scanning
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("edge_scanner")


# Import cost model from the harvester
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from paper_edge_harvester import (  # noqa: E402
    SPOT_GATED_CRYPTO_ASSETS,
    DomainAdapter,
    _load_config,
    kalshi_rt_cost_cents,
    poly_rt_cost_cents,
)


class EdgeScannerService:
    """Scans contracts and writes edges to IPC for OCaml consumption."""

    def __init__(
        self,
        config: dict,
        *,
        arb_enabled: bool = False,
        shadow: bool = False,
    ) -> None:
        self._raw = config
        trader = config.get("trader", {})
        self._poll_interval = trader.get("poll_interval_seconds", 30)
        self._auto_discover = trader.get("auto_discover_contracts", True)
        self._refresh_interval = trader.get(
            "contract_refresh_interval_seconds",
            1800.0,
        )

        # Per-contract prediction-RESULT cache (perf). domain.predict() runs the
        # full ML stack (XGBoost on 170+ features + BS baseline + a fresh BAW
        # American-option solver). Without this, the whole Kalshi universe
        # (~830 contracts) is re-priced every cycle even when the mid is
        # unchanged. Keyed on (domain, ticker, mid quantized to the nearest
        # cent) so a tiny tick is a hit but a real price move re-prices; TTL
        # bounds staleness. 0/absent disables. NOTE: distinct from each
        # DomainAdapter's `_ctx_cache` (macro/options-chain CONTEXT, cleared
        # per cycle) — this is the expensive model OUTPUT.
        strategy = config.get("strategy", {}).get("directional", {})
        self._pred_cache_seconds = float(
            strategy.get("prediction_cache_seconds", 300) or 0,
        )
        self._pred_cache_max_entries = int(
            strategy.get("prediction_cache_max_entries", 500),
        )
        # (domain_name, ticker, mid_bucket) -> (expires_monotonic, prediction)
        self._pred_cache: dict[tuple[str, str, int], tuple[float, dict]] = {}

        self._running = True
        self._cycle_count = 0
        self._arb_enabled = arb_enabled
        self._shadow = shadow
        self._shadow_log: Any = None
        self._domains: list[DomainAdapter] = []
        self._client: Any = None
        self._bridge: Any = None
        self._poly_scanner: Any = None
        # httpx.AsyncClient owner (crypto spot ingest) — closed in
        # _close_components so Restart=always doesn't leak a pool per restart.
        self._price_fetcher: Any = None

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info("Signal %d, shutting down", signum)
        self._running = False

    async def _init_components(self) -> None:
        from sibyl.ipc.bridge import DXBridge

        # Kalshi client is optional — Deribit-only mode doesn't need it
        try:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient, KalshiClientConfig

            auth = KalshiAuth.from_env()
            self._client = KalshiClient(
                auth=auth,
                config=KalshiClientConfig(timeout_seconds=10.0),
            )
            logger.info("Kalshi client initialized")
        except (ValueError, Exception) as exc:
            logger.warning("Kalshi client unavailable: %s", exc)
            self._client = None

        self._bridge = DXBridge()
        logger.info("IPC bridge initialized")

        domains_cfg = self._raw.get("domains", {})

        if domains_cfg.get("crypto", {}).get("enabled", False):
            adapter = await self._init_crypto(domains_cfg["crypto"])
            if adapter:
                self._domains.append(adapter)

        if domains_cfg.get("economics", {}).get("enabled", False):
            adapter = await self._init_economics(domains_cfg["economics"])
            if adapter:
                self._domains.append(adapter)

        if self._auto_discover:
            for domain in self._domains:
                await domain.discover_contracts()

    async def _init_crypto(self, cfg: dict) -> DomainAdapter | None:
        try:
            from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
            from sibyl.domains.crypto.data.price_service import CryptoPriceService
            from sibyl.domains.crypto.data.store import CryptoDataStore
            from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
            from sibyl.domains.crypto.model import CryptoPredictionModel
            from sibyl.domains.crypto.parser import CryptoContractParser
            from sibyl.domains.crypto.plugin import CryptoDomainPlugin

            model_dir = cfg.get("model_dir", "models/crypto_v11")
            data_dir = cfg.get("data_dir", "data/crypto")
            interval = cfg.get("price_interval", "1h")
            alloc = cfg.get("allocation_pct", 0.60)

            store = CryptoDataStore(data_dir)
            # `fetcher=` is load-bearing and was MISSING (2026-08-01). This
            # daemon runs for days under Restart=always; with no fetcher and no
            # refresh() it priced the ENTIRE Kalshi crypto universe off the one
            # bar the parquet held at startup, then wrote those edges to
            # /tmp/sibyl-dx/contract_edges.json for OCaml to EXECUTE. Nothing
            # else ingests 1h bars at an hourly cadence, so a fetcher-less
            # refresh() would find nothing new and the gate below would hold the
            # scanner silent forever. See run_crypto_rv_soak.py for the
            # same-day, same-class fix on the soak daemon.
            self._price_fetcher = CryptoDataFetcher()
            price_service = CryptoPriceService(
                store, fetcher=self._price_fetcher, interval=interval
            )
            price_service.preload(list(SPOT_GATED_CRYPTO_ASSETS))

            model = CryptoPredictionModel(model_dir=model_dir, interval=interval)
            parser = CryptoContractParser()
            plugin = CryptoDomainPlugin(
                model_dir=model_dir,
                config=cfg,
                price_service=price_service,
            )
            scanner = CryptoMarketScanner(self._client)

            return DomainAdapter(
                "crypto",
                scanner,
                model,
                plugin,
                parser,
                alloc,
                price_service=price_service,
                spot_assets=SPOT_GATED_CRYPTO_ASSETS,
            )
        except Exception:
            logger.warning("Failed to init crypto", exc_info=True)
            return None

    async def _init_economics(self, cfg: dict) -> DomainAdapter | None:
        try:
            from sibyl.domains.economics.market_scanner import EconomicsMarketScanner
            from sibyl.domains.economics.model import EconomicsPredictionModel
            from sibyl.domains.economics.parser import EconomicsContractParser
            from sibyl.domains.economics.plugin import EconomicsDomainPlugin
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            model_dir = cfg.get("model_dir", "models/economics_bayesian_v3")
            data_dir = cfg.get("data_dir", "data/crypto")
            alloc = cfg.get("allocation_pct", 0.30)

            parser = EconomicsContractParser()
            scanner = EconomicsMarketScanner(self._client, parser)
            model = EconomicsPredictionModel(model_dir=model_dir)
            macro_provider = MacroDataProvider(data_dir=data_dir)
            macro = macro_provider.load()
            plugin = EconomicsDomainPlugin(
                model_dir=model_dir,
                config=cfg,
                macro_data=macro,
            )

            return DomainAdapter("economics", scanner, model, plugin, parser, alloc)
        except Exception:
            logger.warning("Failed to init economics", exc_info=True)
            return None

    async def _init_polymarket(self) -> None:
        """Initialize Polymarket crypto scanner for arb detection."""
        try:
            from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanner

            self._poly_scanner = PolymarketCryptoScanner()
            logger.info("Polymarket crypto scanner initialized for arb scanning")
        except Exception:
            logger.warning("Failed to init Polymarket scanner", exc_info=True)
            self._arb_enabled = False

    async def _close_components(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._poly_scanner is not None:
            await self._poly_scanner.close()
        if self._price_fetcher is not None:
            await self._price_fetcher.close()

    async def _fetch_market(self, ticker: str) -> dict[str, Any] | None:
        try:
            md = await self._client.get_market_data(ticker)
            return {
                "ticker": md.contract_id or ticker,
                "yes_bid": md.yes_bid_cents,
                "yes_ask": md.yes_ask_cents,
                "last_price": md.last_price_cents,
                "volume": md.volume_24h,
                "open_interest": md.open_interest,
                "mid": md.mid_cents,
                "spread": md.spread_cents,
            }
        except Exception:
            return None

    def _cached_predict(
        self, domain: DomainAdapter, ticker: str, mid_cents: float
    ) -> dict[str, Any] | None:
        """Run domain.predict(), reusing a recent result when the mid is stable.

        The cache key quantizes ``mid_cents`` to the nearest cent so sub-cent
        ticks reuse the prior prediction but a real price move re-prices. A
        non-positive ``prediction_cache_seconds`` disables caching entirely
        (always recompute). The cache is per-process and bounded: expired
        entries are dropped on access and the whole map is size-capped.
        """
        if self._pred_cache_seconds <= 0:
            return domain.predict(ticker)

        now = time.monotonic()
        bucket = int(round(mid_cents))
        key = (domain.name, ticker, bucket)

        entry = self._pred_cache.get(key)
        if entry is not None:
            expires, cached = entry
            if now < expires:
                return cached
            # Stale — drop it.
            del self._pred_cache[key]

        pred = domain.predict(ticker)
        if pred is not None:
            self._evict_pred_cache(now)
            self._pred_cache[key] = (now + self._pred_cache_seconds, pred)
        return pred

    def _evict_pred_cache(self, now: float) -> None:
        """Bound the prediction cache: drop expired entries, then size-cap."""
        expired = [k for k, (exp, _) in self._pred_cache.items() if exp <= now]
        for k in expired:
            del self._pred_cache[k]
        # Size cap (insertion-ordered FIFO) — evict oldest until under the cap,
        # leaving room for the entry about to be inserted.
        max_entries = self._pred_cache_max_entries
        while len(self._pred_cache) >= max_entries and self._pred_cache:
            oldest = next(iter(self._pred_cache))
            del self._pred_cache[oldest]

    async def _scan_cycle(self) -> int:
        """Single scan cycle. Returns number of edges written."""
        from sibyl.ipc.message import ContractEdge

        # Periodic re-discovery
        if self._auto_discover:
            for domain in self._domains:
                elapsed = time.monotonic() - domain._last_discovery
                if elapsed >= self._refresh_interval:
                    await domain.discover_contracts()

        edges: list[ContractEdge] = []

        # Clear per-cycle context caches so each cycle gets fresh data
        # but avoids redundant HTTP calls within the same cycle.
        for domain in self._domains:
            domain.clear_ctx_cache()

        for domain in self._domains:
            # Move the spot cache forward, then find out which assets are still
            # priceable this cycle. An edge computed from a frozen spot is
            # fabricated — and OCaml's EdgeHarvester executes what we write.
            fresh_assets = await domain.refresh_spot_assets()

            for ticker in domain._contract_cache:
                mkt = await self._fetch_market(ticker)
                if mkt is None:
                    continue
                if mkt["yes_bid"] == 0 and mkt["yes_ask"] == 0 and mkt["last_price"] == 0:
                    continue

                if not domain.spot_is_usable(ticker, fresh_assets):
                    continue

                mid_cents = mkt["mid"] if mkt["mid"] > 0 else float(mkt["last_price"])
                if mid_cents <= 0:
                    continue

                # Result cache keyed on the quantized mid (see _cached_predict).
                pred = self._cached_predict(domain, ticker, mid_cents)
                if pred is None:
                    continue

                # Respect hard stop from model (e.g., crypto ML unavailable).
                # Fail-closed: if should_trade is explicitly False, block.
                if pred.get("should_trade") is False:
                    logger.debug(
                        "Skipping %s: model returned should_trade=False",
                        ticker,
                    )
                    continue

                model_prob = pred["probability"]
                model_cents = model_prob * 100.0

                gross_edge = model_cents - mid_cents
                rt_cost = kalshi_rt_cost_cents(mid_cents)
                net_edge = abs(gross_edge) - rt_cost

                # Kelly sizing
                if gross_edge > 0:
                    entry_price = mkt["yes_ask"]
                    p = model_prob
                else:
                    entry_price = 100 - mkt["yes_bid"]
                    p = 1.0 - model_prob

                if 0 < entry_price < 100:
                    price_frac = entry_price / 100.0
                    b = min(
                        (1.0 - price_frac) / price_frac, 100.0
                    )  # cap for stability at extreme prices
                    if b > 0:
                        kelly = max(0, (p * b - (1 - p)) / b)
                        kelly = min(kelly, 0.10)  # cap
                    else:
                        kelly = 0.0
                else:
                    kelly = 0.0

                # Don't write edges with no exploitable edge or zero sizing
                if net_edge <= 0 or kelly <= 0:
                    continue

                edge = ContractEdge(
                    contract_id=ticker,
                    domain=domain.name,
                    exchange="kalshi",
                    model_prob_cents=int(round(model_cents)),
                    market_mid_cents=int(round(mid_cents)),
                    yes_bid_cents=mkt["yes_bid"],
                    yes_ask_cents=mkt["yes_ask"],
                    gross_edge_cents=int(round(gross_edge)),
                    rt_cost_cents=int(round(rt_cost)),
                    net_edge_cents=int(round(net_edge)),
                    kelly_fraction=round(kelly, 4),
                    confidence=pred.get("confidence", 0),
                    model_source=pred.get("model_type", domain.name),
                    volume_24h=mkt.get("volume", 0),
                    open_interest=mkt.get("open_interest", 0),
                )
                edges.append(edge)

        self._cycle_count += 1

        if self._shadow:
            # Shadow mode: log predictions to JSONL, don't write to IPC
            self._log_shadow_predictions(edges)
            logger.info("shadow: %d edges logged (not written to IPC)", len(edges))
        else:
            self._bridge.write_edges(edges, scan_cycle=self._cycle_count)
        self._bridge.write_heartbeat()

        return len(edges)

    async def _scan_arb_cycle(self) -> int:
        """Scan for cross-exchange arb opportunities. Returns count written."""
        from sibyl.domains.crypto.contract_matcher import ContractMatcher
        from sibyl.domains.crypto.parser import CryptoContractParser
        from sibyl.ipc.message import ArbOpportunity

        if self._poly_scanner is None:
            return 0

        # 1. Get Polymarket markets
        try:
            poly_summary = await self._poly_scanner.scan()
            poly_markets = poly_summary.markets
        except Exception:
            logger.warning("Polymarket scan failed", exc_info=True)
            return 0

        if not poly_markets:
            return 0

        # 2. Get Kalshi crypto markets with metadata + prices
        parser = CryptoContractParser()
        kalshi_markets = []
        crypto_domain = next(
            (d for d in self._domains if d.name == "crypto"),
            None,
        )
        if crypto_domain is None:
            return 0

        for ticker in crypto_domain._contract_cache:
            mkt = await self._fetch_market(ticker)
            if mkt is None:
                continue
            metadata = parser.parse(ticker)
            if metadata is None:
                continue
            # Use mid as the YES price for matching
            yes_cents = mkt["yes_bid"] if mkt["yes_bid"] > 0 else mkt.get("last_price", 0)
            kalshi_markets.append((ticker, metadata, yes_cents))

        # 3. Match contracts across exchanges
        matcher = ContractMatcher()
        matched = matcher.match(kalshi_markets, poly_markets)

        # 4. Compute bidirectional arb for each match
        arb_opps: list[ArbOpportunity] = []
        for m in matched:
            # Look up full Kalshi orderbook for bid/ask
            k_mkt = await self._fetch_market(m.kalshi_ticker)
            if k_mkt is None:
                continue

            k_bid = k_mkt["yes_bid"]
            k_ask = k_mkt["yes_ask"]

            # Poly prices: find the matching scan result
            poly_result = next(
                (
                    p
                    for p in poly_markets
                    if p.token_id_yes == m.polymarket_token_id
                    or p.token_id_no == m.polymarket_token_id
                ),
                None,
            )
            if poly_result is None:
                continue

            p_bid = poly_result.yes_price_cents  # best bid for YES
            p_ask = poly_result.yes_price_cents  # using mid (no separate bid/ask from Gamma)

            if m.inverted:
                # Kalshi below ↔ Poly NO
                p_bid = 100 - poly_result.yes_price_cents
                p_ask = p_bid  # Gamma gives mid only

            # Direction A: buy Kalshi YES at ask, sell Poly YES at bid
            gross_a = p_bid - k_ask
            if gross_a > 0:
                cost_a = kalshi_rt_cost_cents(k_ask) + poly_rt_cost_cents(p_bid)
                net_a = gross_a - int(round(cost_a))
                if net_a > 0:
                    arb_opps.append(
                        ArbOpportunity(
                            pair_id=f"{m.kalshi_ticker}::{m.polymarket_token_id}",
                            kalshi_ticker=m.kalshi_ticker,
                            polymarket_token_id=m.polymarket_token_id,
                            kalshi_yes_bid=k_bid,
                            kalshi_yes_ask=k_ask,
                            poly_yes_bid=p_bid,
                            poly_yes_ask=p_ask,
                            direction="buy_kalshi_sell_poly",
                            gross_arb_cents=gross_a,
                            net_arb_cents=net_a,
                            max_quantity=10,
                        )
                    )

            # Direction B: sell Kalshi YES at bid, buy Poly YES at ask
            gross_b = k_bid - p_ask
            if gross_b > 0:
                cost_b = kalshi_rt_cost_cents(k_bid) + poly_rt_cost_cents(p_ask)
                net_b = gross_b - int(round(cost_b))
                if net_b > 0:
                    arb_opps.append(
                        ArbOpportunity(
                            pair_id=f"{m.kalshi_ticker}::{m.polymarket_token_id}",
                            kalshi_ticker=m.kalshi_ticker,
                            polymarket_token_id=m.polymarket_token_id,
                            kalshi_yes_bid=k_bid,
                            kalshi_yes_ask=k_ask,
                            poly_yes_bid=p_bid,
                            poly_yes_ask=p_ask,
                            direction="sell_kalshi_buy_poly",
                            gross_arb_cents=gross_b,
                            net_arb_cents=net_b,
                            max_quantity=10,
                        )
                    )

        self._bridge.write_arb_opportunities(arb_opps, scan_cycle=self._cycle_count)

        if arb_opps:
            logger.info(
                "Arb scan: %d matched pairs, %d profitable opportunities",
                len(matched),
                len(arb_opps),
            )
        return len(arb_opps)

    async def _scan_deribit_cycle(self) -> int:
        """Scan Deribit options chain for vol arb edges. Returns count written."""
        import json
        from pathlib import Path

        from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher
        from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

        fetcher = OptionsFetcher()
        calc = OptionsImpliedCalculator()
        deribit_edges: list[dict] = []

        # Same spot gate as the Kalshi path. The Deribit *spot* here comes from
        # the live chain, but `model_prob` below is produced by the crypto model
        # off the price service's cached bars — so a frozen cache fabricates the
        # model-vs-implied DIVERGENCE just as surely as it fabricates an edge.
        crypto_domain = next((d for d in self._domains if d.name == "crypto"), None)
        fresh_assets: frozenset[str] = frozenset()
        if crypto_domain is not None:
            fresh_assets = await crypto_domain.refresh_spot_assets()

        try:
            for asset in ["BTC", "ETH"]:
                if crypto_domain is not None and asset not in fresh_assets:
                    logger.warning(
                        "deribit scan: skipping %s — crypto spot is stale, the "
                        "model-vs-implied divergence would be fabricated",
                        asset,
                    )
                    continue

                summaries = await fetcher.fetch_options_summary(asset)
                if not summaries:
                    continue

                # Get spot price from the first summary
                spots = [s.underlying_price for s in summaries if s.underlying_price > 0]
                if not spots:
                    continue
                spot = spots[0]

                # Get model directional forecast (use crypto domain if available)
                model_prob = 0.5  # Neutral default
                for domain in self._domains:
                    if domain.name == "crypto":
                        try:
                            # Use directional forecast from the model
                            from sibyl.domains.base import ContractMetadata

                            meta = ContractMetadata(
                                contract_id=f"{asset}-SPOT-UP",
                                contract_type="price_above",
                                extra={"asset": asset, "strike": spot},
                            )
                            ctx = domain.plugin.get_prediction_context(meta)
                            pred = domain.model.predict_full(f"{asset}-SPOT-UP", meta, **ctx)
                            model_prob = pred.get("probability", 0.5)
                        except Exception:
                            logger.debug("Model prediction failed for %s", asset, exc_info=True)
                        break

                # Scan strikes for divergences: model prob vs options-implied
                strikes = sorted({s.strike for s in summaries})
                for strike in strikes:
                    if strike <= 0:
                        continue

                    # Get options-implied probability for this strike
                    strike_summaries = [s for s in summaries if abs(s.strike - strike) < 1]
                    try:
                        result = calc.implied_prob(
                            spot=spot,
                            target=strike,
                            chain_summaries=strike_summaries,
                            days_to_expiry=7,  # Default horizon
                        )
                        if result.n_methods == 0:
                            continue

                        options_prob = result.consensus
                        divergence = abs(model_prob - options_prob)

                        if divergence > 0.05:  # 5% minimum divergence
                            direction = "long" if model_prob > options_prob else "short"
                            deribit_edges.append(
                                {
                                    "asset": asset,
                                    "strike": strike,
                                    "spot": spot,
                                    "model_prob": round(model_prob, 4),
                                    "options_prob": round(options_prob, 4),
                                    "divergence_pct": round(divergence * 100, 2),
                                    "direction": direction,
                                    "n_methods": result.n_methods,
                                    "scan_cycle": self._cycle_count,
                                }
                            )
                    except Exception:
                        continue

            # Write to IPC
            ipc_path = Path(self._bridge.base_dir) / "deribit_edges.json"
            ipc_path.write_text(json.dumps(deribit_edges, indent=2))
            logger.info("Deribit scan: %d vol arb edges written", len(deribit_edges))
        except Exception:
            logger.exception("Deribit scan failed")
        finally:
            await fetcher.close()

        return len(deribit_edges)

    async def _run_async(self, *, once: bool = False, deribit: bool = False) -> None:
        await self._init_components()

        if self._arb_enabled:
            await self._init_polymarket()

        if not self._domains and not deribit:
            logger.error("No domains initialized and Deribit mode not enabled")
            return

        logger.info(
            "Edge Scanner Service started (poll=%ds, domains=%s, arb=%s, deribit=%s, ipc=%s)",
            self._poll_interval,
            [d.name for d in self._domains],
            self._arb_enabled,
            deribit,
            self._bridge.base_dir,
        )

        try:
            while self._running:
                try:
                    n_edges = await self._scan_cycle()
                    arb_msg = ""
                    if self._arb_enabled:
                        n_arbs = await self._scan_arb_cycle()
                        arb_msg = f", {n_arbs} arb opps"
                    deribit_msg = ""
                    if deribit:
                        n_deribit = await self._scan_deribit_cycle()
                        deribit_msg = f", {n_deribit} deribit edges"
                    logger.info(
                        "Cycle %d: %d edges%s%s written to IPC",
                        self._cycle_count,
                        n_edges,
                        arb_msg,
                        deribit_msg,
                    )
                except Exception:
                    logger.exception("Scan cycle failed")

                if once:
                    break

                await asyncio.sleep(self._poll_interval)
        finally:
            logger.info("Shutting down")
            await self._close_components()

    def _log_shadow_predictions(self, edges: list) -> None:
        """Append edge predictions to JSONL file for walk-forward validation."""
        import json as _json
        from pathlib import Path

        shadow_path = Path("data/shadow_predictions.jsonl")
        shadow_path.parent.mkdir(parents=True, exist_ok=True)

        if self._shadow_log is None:
            self._shadow_log = open(shadow_path, "a")  # noqa: SIM115
            logger.info("Shadow predictions logging to %s", shadow_path)

        for edge in edges:
            record = {
                "timestamp": time.time(),
                "scan_cycle": self._cycle_count,
                "contract_id": edge.contract_id,
                "domain": edge.domain,
                "exchange": edge.exchange,
                "model_prob_cents": edge.model_prob_cents,
                "market_mid_cents": edge.market_mid_cents,
                "gross_edge_cents": edge.gross_edge_cents,
                "net_edge_cents": edge.net_edge_cents,
                "kelly_fraction": edge.kelly_fraction,
                "model_source": edge.model_source,
                "confidence": edge.confidence,
            }
            self._shadow_log.write(_json.dumps(record) + "\n")
        self._shadow_log.flush()

    def run(self, *, once: bool = False, deribit: bool = False) -> None:
        asyncio.run(self._run_async(once=once, deribit=deribit))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Edge scanner service (writes IPC for OCaml)",
    )
    parser.add_argument(
        "--config",
        default="configs/paper_harvester.toml",
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--arb",
        action="store_true",
        help="Enable cross-exchange arb scanning (Phase 3)",
    )
    parser.add_argument(
        "--deribit",
        action="store_true",
        help="Enable Deribit vol arb scanning (writes deribit_edges.json to IPC)",
    )
    parser.add_argument(
        "--shadow",
        action="store_true",
        help="Shadow mode: log predictions to data/shadow_predictions.jsonl, don't write to IPC",
    )
    args = parser.parse_args()

    config = _load_config(args.config)
    service = EdgeScannerService(config, arb_enabled=args.arb, shadow=args.shadow)
    service.run(once=args.once, deribit=args.deribit)


if __name__ == "__main__":
    main()
