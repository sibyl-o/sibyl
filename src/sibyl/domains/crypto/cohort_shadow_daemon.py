"""Daemon that loops the v17 cohort shadow runner against live crypto contracts.

Phase 3b of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

Phase 3a (PR #166) shipped ``CohortShadowRunner`` — the orchestration
that runs 5 ``SingleExpertPredictor`` instances against one contract +
pre-computed feature sequences and writes 5 rows to
``validator_decisions.jsonl``. This module wires the runner into an
end-to-end loop: discover today's paper contracts, extract features
per contract via the production extractor, accumulate them in a shared
``FeatureHistoryBuffer``, build per-predictor sequences, fan out to
the runner, sleep, repeat.

Architecture (per the Phase 3 design memo):

  * **Option B** — daemon runs in its own process, not as a hook into
    the production crypto paper trader. A cohort crash never poisons
    production; restart is independent.
  * **Option 2-ii** — daemon calls ``generate_paper_contracts`` itself
    instead of reading from a shared queue. Pure-function path, zero
    coupling to production.
  * Feature accumulation goes through ``FeatureHistoryBuffer`` (PR
    #168, extracted from ``CryptoPredictionModel``) so production and
    cohort share one accumulator class. Sequence-build math is
    deduplicated by definition.

Process model:
  ``run_forever()`` is a sleep-loop wrapping ``cycle()``. Each cycle:
    1. Snapshot spot prices via ``CryptoPriceService.get_prices(asset, 1)``.
    2. Generate today's paper contracts via ``generate_paper_contracts``.
    3. For each contract: parse → ContractMetadata → extract features →
       buffer.append → build per-predictor sequences → runner.record_contract.
    4. Sleep ``cycle_seconds``.

Each cycle is independent — there is no per-cycle state besides the
feature history buffer. Restart-safety: the buffer is in-memory; a
restart starts cold (cohort members show n=0 for the first ~lookback
cycles, then come online).

Failure isolation:
  * Per-contract failures (parse, extract) are caught + logged; the
    next contract still runs.
  * Per-cycle failures (price service, generate_paper_contracts)
    surface as logged errors; the loop continues into the next cycle.
  * The runner already handles per-predictor failures
    (Phase 3a) — one architecture crashing doesn't silence the rest.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.feature_history import FeatureHistoryBuffer

if TYPE_CHECKING:
    from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.domains.crypto.single_expert_predictor import (
        SingleExpertPredictor,
    )

logger = logging.getLogger(__name__)


# E10 — metric lists mirror sample_generation.py + the production
# CryptoPredictionModel. Keeping them here as private constants makes
# the cohort daemon's feature space match the trainer's without
# introducing a cross-module import for what is essentially a data
# inventory. Update both lists together when adding a new metric.
_MACRO_SERIES: tuple[str, ...] = ("VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF")
_ONCHAIN_METRICS: tuple[str, ...] = ("hash-rate", "mempool-size", "n-transactions")
_COINMETRICS_METRICS: tuple[str, ...] = (
    "AdrActCnt",
    "NVTAdj",
    "CapRealUSD",
    "CapMVRVCur",
    "SplyActPct",
)
_EXCHANGE_FLOW_METRICS: tuple[str, ...] = (
    "exchange_reserve",
    "exchange_inflow",
    "exchange_outflow",
    "exchange_netflow",
    "miner_outflow",
)


# How many OHLCV bars to fetch per asset per cycle. Has to cover the
# extractor's longest internal lookback comfortably; 200 is what the
# production trader uses today.
DEFAULT_PRICE_LOOKBACK_BARS: int = 200


@dataclass
class CohortShadowConfig:
    """Parsed view of ``configs/paper_crypto_v17_cohort.toml``.

    Construction via :meth:`from_toml`. Direct construction is the test
    path — passing the fields explicitly keeps the daemon's unit tests
    decoupled from disk I/O.
    """

    cohort_version: str
    models_root: Path
    decisions_path: Path
    assets: tuple[str, ...]
    interval: str
    cycle_seconds: int
    predictors: tuple[dict[str, str], ...]  # [{model_id, architecture}, ...]
    base_signal: dict[str, Any]
    price_lookback_bars: int = DEFAULT_PRICE_LOOKBACK_BARS

    @classmethod
    def from_toml(cls, path: str | Path) -> CohortShadowConfig:
        """Load + parse a paper_crypto_v17_cohort.toml file.

        Strict-mode: missing required keys raise. Optional keys
        (``price_lookback_bars``) fall back to module defaults.
        """
        # tomllib is stdlib on Python 3.11+; we use 3.13.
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
        )


@dataclass
class CycleResult:
    """Per-cycle summary surfaced for logging + tests."""

    n_contracts_seen: int = 0
    n_contracts_extracted: int = 0
    n_rows_recorded: int = 0
    n_rows_skipped: int = 0
    buffer_size: int = 0
    spot_prices: dict[str, float] = field(default_factory=dict)
    errors_by_contract: dict[str, str] = field(default_factory=dict)


class CohortShadowDaemon:
    """End-to-end loop wiring the cohort runner to live data.

    Construction parameters are injected so unit tests can substitute
    mocks for the entire production stack without touching parquet
    files or instantiating PyTorch models. The CLI entrypoint at
    ``scripts/run_crypto_v17_cohort_shadow.py`` constructs the real
    versions of each dependency from a config TOML.

    Buffer sizing: ``FeatureHistoryBuffer.maxlen`` defaults to the
    largest predictor lookback the daemon owns. WaveNet's lookback of
    60 wins under the standard v17 cohort, so the buffer needs ≥60
    entries before WaveNet can score; the other four cohort members
    score once the buffer reaches 30. The ``CohortShadowRunner`` skips
    a predictor cleanly when its sequence is missing, so warmup is
    safe — partial-cohort cycles still emit rows for the architectures
    whose lookback has been reached.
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
        buffer: FeatureHistoryBuffer | None = None,
        data_store: Any = None,  # CryptoDataStore (typed Any to avoid heavy import)
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not predictors:
            raise ValueError("CohortShadowDaemon requires at least one predictor")

        # Buffer capacity = longest predictor lookback (so all
        # architectures can build a sequence once warmup completes).
        # Callers that want a different sizing can pass an explicit
        # buffer; default mirrors the cohort's worst-case need.
        # NOTE: ``is None`` check (not truthiness) because an empty
        # FeatureHistoryBuffer is falsy by design (len()==0) — using
        # ``buffer or default`` would silently discard a caller-provided
        # empty buffer at construction time.
        if buffer is None:
            max_lookback = max(p.lookback for p in predictors)
            buffer = FeatureHistoryBuffer(maxlen=max_lookback)
        self._buffer = buffer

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
        self._data_store = data_store  # E10: optional supplementary-data source
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn
        # Feature_names captured eagerly so per-cycle dispatch is fast.
        # Coupled to the extractor instance's declared schema at boot;
        # if the extractor's feature set changes mid-process the daemon
        # would need a restart (matching production's behavior).
        self._feature_names: list[str] = list(extractor.feature_names())

    # ── snapshots + helpers ─────────────────────────────────────────

    def _snapshot_spot(self) -> dict[str, float]:
        """Mirror of ``factory.py``'s spot-collection loop.

        Empty dict when the price service has no data yet (cold-start
        before any ingest has populated parquet) — the daemon logs a
        warning and skips the cycle, the loop continues.
        """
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

    def _list_contracts(self, spot: dict[str, float]) -> list[str]:
        """Reuse production's ``generate_paper_contracts`` path."""
        from sibyl.domains.crypto.contract_generator import generate_paper_contracts

        if not spot:
            return []
        try:
            return list(generate_paper_contracts(spot))
        except Exception:  # noqa: BLE001
            logger.warning("generate_paper_contracts failed", exc_info=True)
            return []

    def _prices_for_metadata(self, asset: str) -> Any:
        """Fetch the OHLCV window the extractor needs for feature math."""
        return self._price_service.get_prices(
            asset,
            lookback_bars=self._config.price_lookback_bars,
        )

    def _load_context(self, asset: str, as_of: datetime) -> dict[str, Any]:
        """Build the supplementary-data context dict (E10).

        Loads the 8 highest-impact optional feature inputs the production
        ``CryptoPredictionModel`` passes to ``extractor.extract(...)``.
        Each loader filters by ``end=as_of`` for point-in-time
        correctness. Returns an empty dict when ``data_store is None``
        so the daemon stays usable with the legacy 3-arg call.

        Keys: ``funding_rates``, ``open_interest``, ``macro``,
        ``fear_greed``, ``coinmetrics_data``, ``exchange_flow_data``,
        ``onchain_data``, ``options_chain``. Each loader's failure is
        logged at DEBUG and swallowed — a missing parquet shouldn't
        kill the whole cycle; the extractor NaN-fills the missing
        slice. Plan item E10.
        """
        if self._data_store is None:
            return {}
        ctx: dict[str, Any] = {}

        def _try(key: str, fn: Callable[[], Any]) -> None:
            try:
                ctx[key] = fn()
            except Exception:  # noqa: BLE001
                logger.debug("E10 context load failed for %s/%s", asset, key, exc_info=True)

        store = self._data_store
        _try("funding_rates", lambda: store.load_funding_rates(asset, end=as_of))
        _try("open_interest", lambda: store.load_open_interest(asset, end=as_of))
        _try("fear_greed", lambda: store.load_fear_greed(end=as_of))
        _try("options_chain", lambda: store.load_options_chain(asset, end=as_of))

        # Per-metric loaders need the metric-name dim. Mirror the
        # ``sample_generation.py`` lists so train + inference see the
        # same key set. Each loader returns a (possibly-empty)
        # DataFrame; empty entries are dropped so the extractor's
        # ``key in dict`` checks behave as in production.
        def _load_dict(
            loader: Callable[[str, str], Any], metrics: tuple[str, ...]
        ) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for m in metrics:
                try:
                    df = loader(asset, m)
                except Exception:  # noqa: BLE001
                    logger.debug("E10 dict-load failed %s/%s", m, asset, exc_info=True)
                    continue
                if df is not None and not df.empty:
                    out[m] = df
            return out

        def _load_macro() -> dict[str, Any]:
            out: dict[str, Any] = {}
            for sid in _MACRO_SERIES:
                try:
                    df = store.load_macro(sid, end=as_of)
                except Exception:  # noqa: BLE001
                    logger.debug("E10 macro load failed %s", sid, exc_info=True)
                    continue
                if df is not None and not df.empty:
                    out[sid] = df
            return out

        def _load_onchain() -> dict[str, Any]:
            out: dict[str, Any] = {}
            for m in _ONCHAIN_METRICS:
                try:
                    df = store.load_onchain(m, end=as_of)
                except Exception:  # noqa: BLE001
                    logger.debug("E10 onchain load failed %s", m, exc_info=True)
                    continue
                if df is not None and not df.empty:
                    out[m] = df
            return out

        _try("macro", _load_macro)
        _try("onchain_data", _load_onchain)
        _try(
            "coinmetrics_data",
            lambda: _load_dict(
                lambda a, mt: store.load_coinmetrics(a, mt, end=as_of), _COINMETRICS_METRICS
            ),
        )
        _try(
            "exchange_flow_data",
            lambda: _load_dict(
                lambda a, mt: store.load_exchange_flow(a, mt, end=as_of),
                _EXCHANGE_FLOW_METRICS,
            ),
        )
        return ctx

    def _extract_features(
        self,
        contract_id: str,
        as_of: datetime,
    ) -> dict[str, float] | None:
        """Parse + extract for one contract. None on parse/extract failure."""
        metadata = self._parser.parse(contract_id)
        if metadata is None:
            logger.debug("parser could not handle %s; skipping", contract_id)
            return None
        asset = (metadata.extra or {}).get("asset") or "BTC"
        prices = self._prices_for_metadata(asset)
        if prices.empty:
            logger.debug("no price data for %s; skipping", asset)
            return None
        # E10: full feature parity. When ``data_store`` is wired the
        # supplementary loaders contribute funding/OI/macro/fear-greed/
        # on-chain/exchange-flow context the production extractor uses.
        # When unset, ``_load_context`` returns an empty dict and the
        # extractor's NaN-fill path keeps backward compatibility.
        context = self._load_context(asset, as_of)
        return self._extractor.extract(prices=prices, metadata=metadata, as_of=as_of, **context)

    def _build_sequences(self) -> dict[str, Any]:
        """One feature sequence per predictor, indexed by model_id.

        A predictor whose lookback exceeds buffer length is silently
        omitted from the dict — the runner reports it as
        ``recorded=False, reason="no_sequence"`` and continues.
        """
        sequences: dict[str, Any] = {}
        for predictor in self._predictors:
            seq = self._buffer.build_sequence(
                feature_names=self._feature_names,
                lookback=predictor.lookback,
            )
            if seq is not None:
                sequences[predictor.model_id] = seq
        return sequences

    def _base_signal(self, contract_id: str, spot: dict[str, float]) -> dict[str, Any]:
        """Merge config-provided base_signal with per-contract context.

        ``model_prob`` is intentionally NOT set here — the runner
        overrides it with each predictor's actual probability.
        """
        base: dict[str, Any] = dict(self._config.base_signal)
        # Asset spot price isn't a Signal field but operators inspecting
        # the ledger may find it useful; squirrel it into metadata.
        metadata = dict(base.get("metadata") or {})
        meta_asset = self._parser.parse(contract_id)
        if meta_asset is not None:
            asset = (meta_asset.extra or {}).get("asset")
            if asset and asset.upper() in spot:
                metadata["spot_price"] = spot[asset.upper()]
        base["metadata"] = metadata
        return base

    # ── main loop ───────────────────────────────────────────────────

    def cycle(self) -> CycleResult:
        """Run one full sweep over today's paper contracts."""
        result = CycleResult()
        now = self._now_fn()
        spot = self._snapshot_spot()
        result.spot_prices = dict(spot)
        if not spot:
            logger.warning("cohort cycle: no spot prices; skipping")
            return result

        contracts = self._list_contracts(spot)
        result.n_contracts_seen = len(contracts)
        if not contracts:
            return result

        for cid in contracts:
            try:
                features = self._extract_features(cid, now)
            except Exception as exc:  # noqa: BLE001
                result.errors_by_contract[cid] = f"extract:{type(exc).__name__}"
                logger.debug("cohort extract failed for %s: %s", cid, exc, exc_info=True)
                continue
            if features is None:
                result.errors_by_contract[cid] = "no_features"
                continue

            self._buffer.append(features)
            result.n_contracts_extracted += 1

            sequences = self._build_sequences()
            base_signal = self._base_signal(cid, spot)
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

        result.buffer_size = len(self._buffer)
        return result

    def run_forever(self, *, max_cycles: int | None = None) -> int:
        """Sleep-loop wrapping :meth:`cycle`.

        ``max_cycles`` is an integration-test escape hatch; in
        production the daemon runs indefinitely until SIGTERM.
        Returns the number of cycles completed (mostly useful for tests).
        """
        n = 0
        while max_cycles is None or n < max_cycles:
            try:
                result = self.cycle()
                logger.info(
                    "cohort cycle %d: contracts=%d extracted=%d recorded=%d skipped=%d buffer=%d",
                    n + 1,
                    result.n_contracts_seen,
                    result.n_contracts_extracted,
                    result.n_rows_recorded,
                    result.n_rows_skipped,
                    result.buffer_size,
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
