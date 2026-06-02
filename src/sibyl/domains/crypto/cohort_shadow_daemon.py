"""Daemon that loops the v17 cohort shadow runner against live crypto contracts.

Phase 3b of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``), reworked by the
crypto bracket-mis-spec remediation (2026-06-02).

``CohortShadowRunner`` (Phase 3a, PR #166) runs 5 ``SingleExpertPredictor``
instances against one contract + pre-computed feature sequences and writes 5
rows to ``validator_decisions.jsonl``. This module wires the runner into an
end-to-end loop.

What the remediation changed
----------------------------
* **Source** — the daemon now discovers contracts via a LIVE Kalshi scan
  (:mod:`sibyl.domains.crypto.bracket_scan`) so it sees real scalar-bracket
  markets carrying ``strike_type``/``floor_strike``/``cap_strike``, instead of
  synthesising single-threshold tickers via ``generate_paper_contracts`` (which
  mislabelled every between-bracket as ``price_below``). The synthetic path
  remains the offline/CI fallback (``use_live_scan=False``), and a cached
  last-good scan keeps the cohort alive across a transient Kalshi outage.
* **Sequences** — each contract's ``(lookback, n_features)`` sequence is now
  built per-contract from OHLCV history via
  :func:`sibyl.domains.crypto.sequence_builder.build_contract_sequence`, instead
  of the shared ``FeatureHistoryBuffer`` (which appended one dict *per contract*
  and produced cross-contract-mixed sequences that overflowed at a live-scan
  universe). The SAME builder is used by the Phase-B retrain → train/serve
  parity.
* **Metadata** — ``parse_from_market`` overlays authoritative bracket geometry,
  so the experts see ``price_between`` + floor/cap rather than a string-guessed
  ``price_below``.

Process model:
  ``run_forever()`` is a sleep-loop wrapping ``cycle()``. Each cycle:
    1. Snapshot spot prices via ``CryptoPriceService.get_prices(asset, 1)``.
    2. Scan today's bracket ladder (live, cached fallback, or synthetic).
    3. For each market: ``parse_from_market`` → build per-contract sequence →
       ``runner.record_contract``.
    4. Sleep ``cycle_seconds``.

Failure isolation: per-contract failures (parse, extract, runner) are caught +
logged; the next contract still runs. Per-cycle failures (price service, scan)
surface as logged errors; the loop continues into the next cycle.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.data.store_loaders import (
    COINMETRICS_METRICS as _COINMETRICS_METRICS,
)
from sibyl.domains.crypto.data.store_loaders import (
    EXCHANGE_FLOW_METRICS as _EXCHANGE_FLOW_METRICS,
)
from sibyl.domains.crypto.data.store_loaders import (
    MACRO_SERIES as _MACRO_SERIES,
)
from sibyl.domains.crypto.data.store_loaders import (
    ONCHAIN_METRICS as _ONCHAIN_METRICS,
)
from sibyl.domains.crypto.data.store_loaders import (
    load_supplementary_context as _load_supplementary_context,
)
from sibyl.domains.crypto.sequence_builder import build_contract_sequence

if TYPE_CHECKING:
    from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.domains.crypto.single_expert_predictor import (
        SingleExpertPredictor,
    )
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

# The five _* aliases above are re-exported on this module for tests
# that reference ``csd._MACRO_SERIES`` etc. directly.
__all__ = [
    "CohortShadowConfig",
    "CohortShadowDaemon",
    "CycleResult",
    "_COINMETRICS_METRICS",
    "_EXCHANGE_FLOW_METRICS",
    "_MACRO_SERIES",
    "_ONCHAIN_METRICS",
    "_load_supplementary_context",
]


# Extractor internal-lookback headroom: the earliest bar in a sequence needs a
# price window long enough for the extractor's longest rolling feature. The
# production trader fetches 200 bars; we fetch lookback + this so even the first
# sequence step has full history.
PRICE_HEADROOM_BARS: int = 200
DEFAULT_PRICE_LOOKBACK_BARS: int = 200


@dataclass
class CohortShadowConfig:
    """Parsed view of ``configs/paper_crypto_v17_cohort.toml``."""

    cohort_version: str
    models_root: Path
    decisions_path: Path
    assets: tuple[str, ...]
    interval: str
    cycle_seconds: int
    predictors: tuple[dict[str, str], ...]  # [{model_id, architecture}, ...]
    base_signal: dict[str, Any]
    price_lookback_bars: int = DEFAULT_PRICE_LOOKBACK_BARS
    # Bracket-remediation knobs:
    use_live_scan: bool = False  # production sets True; CI/offline keeps synthetic
    cap_between: int = 8  # between-brackets per asset (nearest spot) — caps volume

    @classmethod
    def from_toml(cls, path: str | Path) -> CohortShadowConfig:
        """Load + parse a paper_crypto_v17_cohort.toml file."""
        import tomllib

        path = Path(path)
        with path.open("rb") as fh:
            data = tomllib.load(fh)

        required = ("cohort_version", "decisions_path", "models_root", "cycle_seconds")
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"cohort config {path} missing required keys: {missing}")

        predictors = data.get("predictors") or []
        if not predictors:
            raise ValueError(
                f"cohort config {path} has no [[predictors]] entries; at least one is required"
            )

        return cls(
            cohort_version=str(data["cohort_version"]),
            models_root=Path(data["models_root"]),
            decisions_path=Path(data["decisions_path"]),
            assets=tuple(data.get("assets") or ("BTC", "ETH")),
            interval=str(data.get("interval") or "1h"),
            cycle_seconds=int(data["cycle_seconds"]),
            predictors=tuple(
                {"model_id": str(p["model_id"]), "architecture": str(p["architecture"])}
                for p in predictors
            ),
            base_signal=dict(data.get("base_signal") or {}),
            price_lookback_bars=int(data.get("price_lookback_bars") or DEFAULT_PRICE_LOOKBACK_BARS),
            use_live_scan=bool(data.get("use_live_scan", False)),
            cap_between=int(data.get("cap_between") or 8),
        )


@dataclass
class CycleResult:
    """Per-cycle summary surfaced for logging + tests."""

    n_contracts_seen: int = 0
    n_contracts_extracted: int = 0
    n_rows_recorded: int = 0
    n_rows_skipped: int = 0
    buffer_size: int = 0  # retained field name for log/back-compat (0 = N/A)
    spot_prices: dict[str, float] = field(default_factory=dict)
    errors_by_contract: dict[str, str] = field(default_factory=dict)


class CohortShadowDaemon:
    """End-to-end loop wiring the cohort runner to live data.

    Construction parameters are injected so unit tests can substitute mocks for
    the entire production stack. The CLI entrypoint at
    ``scripts/run_crypto_v17_cohort_shadow.py`` constructs the real versions.

    ``scan_client`` (a ``KalshiClient``) enables the live bracket scan; without
    it (or with ``config.use_live_scan=False``) the daemon falls back to the
    synthetic ``generate_paper_contracts`` path for offline/CI use.
    """

    def __init__(
        self,
        *,
        config: CohortShadowConfig,
        price_service: CryptoPriceService,
        extractor: CryptoFeatureExtractor,
        parser: CryptoContractParser,
        predictors: list[SingleExpertPredictor],
        runner: CohortShadowRunner | None = None,
        scan_client: KalshiClient | None = None,
        data_store: Any = None,  # CryptoDataStore (typed Any to avoid heavy import)
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not predictors:
            raise ValueError("CohortShadowDaemon requires at least one predictor")

        from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner

        if runner is None:
            runner = CohortShadowRunner(
                predictors=predictors,
                decisions_path=config.decisions_path,
            )
        self._runner = runner
        self._predictors = list(predictors)
        self._config = config
        self._price_service = price_service
        self._extractor = extractor
        self._parser = parser
        self._scan_client = scan_client
        self._data_store = data_store  # E10: optional supplementary-data source
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn
        self._max_lookback = max(p.lookback for p in predictors)
        # Cached last-good scan: a transient Kalshi outage degrades to a stale
        # contract universe instead of recording zero decisions.
        self._last_markets: list[dict[str, Any]] = []
        # Feature_names captured eagerly so per-cycle dispatch is fast.
        self._feature_names: list[str] = list(extractor.feature_names())

    # ── snapshots + helpers ─────────────────────────────────────────

    def _snapshot_spot(self) -> dict[str, float]:
        """Snapshot latest spot per asset. Empty dict ⇒ caller skips the cycle."""
        spot: dict[str, float] = {}
        for asset in self._config.assets:
            try:
                prices = self._price_service.get_prices(asset, lookback_bars=1)
            except Exception:  # noqa: BLE001
                logger.warning("price_service.get_prices(%s) failed", asset, exc_info=True)
                continue
            if not prices.empty:
                spot[asset.upper()] = float(prices["close"].iloc[-1])
        return spot

    def _list_markets(self, spot: dict[str, float]) -> list[dict[str, Any]]:
        """Discover today's bracket markets.

        Live Kalshi scan when enabled (cached fallback on failure/empty);
        otherwise the synthetic ``generate_paper_contracts`` path wrapped as
        geometry-less market dicts for offline/CI.
        """
        if self._scan_client is not None and self._config.use_live_scan:
            from sibyl.domains.crypto.bracket_scan import scan_crypto_bracket_markets_sync

            try:
                markets = scan_crypto_bracket_markets_sync(
                    self._scan_client,
                    self._config.assets,
                    spot,
                    cap_between=self._config.cap_between,
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "cohort live scan failed; using cached %d markets",
                    len(self._last_markets),
                    exc_info=True,
                )
                return list(self._last_markets)
            if markets:
                self._last_markets = markets
                return markets
            logger.warning(
                "cohort live scan returned 0 markets; using cached %d",
                len(self._last_markets),
            )
            return list(self._last_markets)

        # Offline/CI fallback: synthetic single-threshold tickers (no geometry).
        from sibyl.domains.crypto.bracket_scan import markets_to_synthetic
        from sibyl.domains.crypto.contract_generator import generate_paper_contracts

        if not spot:
            return list(self._last_markets)
        try:
            markets = markets_to_synthetic(list(generate_paper_contracts(spot)))
            if markets:
                self._last_markets = markets
            return markets
        except Exception:  # noqa: BLE001
            logger.warning("generate_paper_contracts failed", exc_info=True)
            return list(self._last_markets)

    def _prices_for_metadata(self, asset: str) -> Any:
        """Fetch enough OHLCV history to build the full sequence.

        Needs ``max_lookback`` sequence bars PLUS the extractor's internal
        rolling headroom so even the earliest sequence step has full history.
        """
        bars = self._max_lookback + max(self._config.price_lookback_bars, PRICE_HEADROOM_BARS)
        return self._price_service.get_prices(asset, lookback_bars=bars)

    def _load_context(self, asset: str, as_of: datetime) -> dict[str, Any]:
        """Supplementary-data context dict (E10), shared with the paper trader."""
        return _load_supplementary_context(self._data_store, asset, as_of)

    def _sequences_for_market(
        self, market: dict[str, Any], now: datetime
    ) -> tuple[str | None, dict[str, Any], Any]:
        """Parse a scanned market → per-contract sequences for each predictor.

        Returns ``(contract_id, {model_id: (lookback, n_features)}, metadata)``.
        The max-lookback sequence is built once and sliced per predictor.
        """
        metadata = self._parser.parse_from_market(market)
        if metadata is None:
            return None, {}, None
        cid = market.get("ticker") or market.get("contract_id") or metadata.raw_id
        asset = (metadata.extra or {}).get("asset") or "BTC"
        prices = self._prices_for_metadata(asset)
        if prices is None or prices.empty:
            return cid, {}, metadata
        context = self._load_context(asset, now)
        seq_max = build_contract_sequence(
            extractor=self._extractor,
            prices=prices,
            metadata=metadata,
            as_of=now,
            lookback=self._max_lookback,
            feature_names=self._feature_names,
            context=context,
        )
        if seq_max is None:
            return cid, {}, metadata
        sequences = {p.model_id: seq_max[-p.lookback :] for p in self._predictors}
        return cid, sequences, metadata

    def _base_signal_for(
        self, contract_id: str, metadata: Any, spot: dict[str, float]
    ) -> dict[str, Any]:
        """Config base_signal merged with per-contract context.

        ``model_prob`` is intentionally NOT set — the runner overrides it with
        each predictor's actual probability. Bracket geometry is squirrelled into
        metadata for the ledger so settlement/audit can read floor/cap.
        """
        base: dict[str, Any] = dict(self._config.base_signal)
        meta_dict = dict(base.get("metadata") or {})
        extra = (getattr(metadata, "extra", None) or {}) if metadata is not None else {}
        asset = extra.get("asset")
        if asset and asset.upper() in spot:
            meta_dict["spot_price"] = spot[asset.upper()]
        # Persist bracket geometry so the settlement poller + tournament can
        # distinguish a between-bracket outcome from a threshold one.
        for key in ("strike_type", "floor", "cap"):
            if extra.get(key) is not None:
                meta_dict[key] = extra[key]
        base["metadata"] = meta_dict
        return base

    # ── main loop ───────────────────────────────────────────────────

    def cycle(self) -> CycleResult:
        """Run one full sweep over today's bracket ladder."""
        result = CycleResult()
        now = self._now_fn()
        spot = self._snapshot_spot()
        result.spot_prices = dict(spot)
        if not spot:
            logger.warning("cohort cycle: no spot prices; skipping")
            return result

        markets = self._list_markets(spot)
        result.n_contracts_seen = len(markets)
        if not markets:
            return result

        for market in markets:
            ticker = market.get("ticker") or market.get("contract_id") or "?"
            try:
                cid, sequences, metadata = self._sequences_for_market(market, now)
            except Exception as exc:  # noqa: BLE001
                result.errors_by_contract[ticker] = f"extract:{type(exc).__name__}"
                logger.debug("cohort sequence build failed for %s: %s", ticker, exc, exc_info=True)
                continue
            if cid is None:
                result.errors_by_contract[ticker] = "unparseable"
                continue
            if not sequences:
                result.errors_by_contract[cid] = "no_sequence"
                continue

            result.n_contracts_extracted += 1
            base_signal = self._base_signal_for(cid, metadata, spot)
            try:
                rows = self._runner.record_contract(
                    contract_id=cid,
                    sequences=sequences,
                    base_signal=base_signal,
                )
            except Exception as exc:  # noqa: BLE001 — never crash the loop
                result.errors_by_contract[cid] = f"runner:{type(exc).__name__}"
                logger.debug("cohort runner failed for %s: %s", cid, exc, exc_info=True)
                continue

            recorded = sum(1 for r in rows if r.recorded)
            result.n_rows_recorded += recorded
            result.n_rows_skipped += len(rows) - recorded

        return result

    def run_forever(self, *, max_cycles: int | None = None) -> int:
        """Sleep-loop wrapping :meth:`cycle`. Returns cycles completed."""
        n = 0
        while max_cycles is None or n < max_cycles:
            try:
                result = self.cycle()
                logger.info(
                    "cohort cycle %d: contracts=%d extracted=%d recorded=%d skipped=%d",
                    n + 1,
                    result.n_contracts_seen,
                    result.n_contracts_extracted,
                    result.n_rows_recorded,
                    result.n_rows_skipped,
                )
            except KeyboardInterrupt:
                logger.info("cohort daemon received SIGINT; stopping")
                break
            except Exception:  # noqa: BLE001
                logger.warning("cohort cycle raised; continuing", exc_info=True)
            n += 1
            if max_cycles is not None and n >= max_cycles:
                break
            self._sleep_fn(self._config.cycle_seconds)
        return n
