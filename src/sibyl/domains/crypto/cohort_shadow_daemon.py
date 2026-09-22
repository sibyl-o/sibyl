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
  Since #2283 that fallback produces NO scored rows: its tickers carry no venue
  ``strike_type``, so ``parse_from_market`` refuses them and each is counted
  ``unparseable``. A cycle with no live scan is now visibly empty rather than
  quietly full of guessed directions.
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
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.base import ContractMetadata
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
from sibyl.domains.crypto.event_ladder import band_probabilities, event_boundaries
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

# FLAT-SWEEP tripwire (P0-1, 2026-07-15 — the #1352 degeneracy class, DL edition):
# a challenger whose raw P(S>boundary) is (near-)constant across an event's
# boundaries telescopes into a coherent-sum but DEGENERATE partition (betweens
# ≈ 0, mass piled wherever the constant lands). The threshold is deliberately
# TINY — it catches constants (the 0.5-fallback class: spread == 0 exactly) and
# numerically-flat sweeps, never a genuinely informative model (whose sweep
# spans a wide probability range across even a capped near-spot ladder). The
# check needs >= 2 distinct boundaries (a SINGLE-boundary event has spread 0 by
# construction and is legitimately scoreable; a 2-boundary constant already
# leaks a degenerate 3-bracket partition, so 2 is the honest minimum).
FLAT_SWEEP_EPS: float = 1e-3
_FLAT_SWEEP_MIN_BOUNDARIES: int = 2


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
    events_processed: int = 0  # scalar-bracket events run through the event-ladder
    coherence_violations: int = 0  # Σ isotonic violations across event×challenger ladders
    # #2298: event×challenger ladders whose recorded masses do not sum to 1 —
    # the markets were not a partition (a capped ladder with a gap between the
    # kept betweens and the tails is the common live shape). Independent of
    # coherence_violations: that one counts monotonicity breaks in the raw
    # sweep and is 0 for every such ladder.
    mass_violations: int = 0
    # P0-1 honesty counters (2026-07-15): the dead-stream tripwires. From
    # ~mid-June to 2026-07-15 the ladder path silently 0.5-filled boundaries
    # whose sequence failed to build, and the telescoping then manufactured
    # exact-0.0 between-bracket "forecasts" — identical across all 5
    # challengers because the fallback fired before any model ran. These
    # counters make that failure LOUD instead of invisible.
    boundaries_missing_seq: int = 0  # boundaries whose sequence was None (skipped events)
    events_skipped_incomplete: int = 0  # events skipped: >=1 boundary without a sequence
    flat_sweeps: int = 0  # challenger×event skips: P(S>boundary) flat across the ladder
    predict_failures: int = 0  # challenger×event skips: predict raised / non-finite prob
    ladder_boundary_mismatch: int = 0  # challenger×event skips: boundary-set drift (pipeline bug)
    spot_prices: dict[str, float] = field(default_factory=dict)
    errors_by_contract: dict[str, str] = field(default_factory=dict)


class CohortShadowDaemon:
    """End-to-end loop wiring the cohort runner to live data.

    Construction parameters are injected so unit tests can substitute mocks for
    the entire production stack. The CLI entrypoint at
    ``scripts/run_crypto_v17_cohort_shadow.py`` constructs the real versions.

    ``client_factory`` (``() -> KalshiClient``) enables the live bracket scan;
    without it (or with ``config.use_live_scan=False``) the daemon falls back to
    the synthetic ``generate_paper_contracts`` path for offline/CI use. The daemon
    builds a FRESH client per cycle from the factory and the scan wrapper closes
    it in-loop — never a persistent client (which would leak httpx pools across
    ``asyncio.run`` loops → "Event loop is closed").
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
        client_factory: Callable[[], KalshiClient] | None = None,
        data_store: Any = None,  # CryptoDataStore (typed Any to avoid heavy import)
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not predictors:
            # The cohort *config* must declare members (enforced by
            # CohortShadowConfig.from_toml), but their model artifacts may not
            # be trained yet. Honor the runner's documented contract: run no-op
            # cycles (unit stays active(running)) until training fills the gaps,
            # rather than raising → the runner returns 1 → systemd Restart=always
            # crash-loops into a start-limit-hit (2026-06-05 dashboard fix).
            logger.warning(
                "CohortShadowDaemon built with 0 loaded predictors — cycles "
                "will be no-ops until model artifacts are trained."
            )

        from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner

        # P0-1 (a): resolve the serving feature schema + EXCLUDE schema-divergent
        # members BEFORE the runner is built (the plain path fans out over the
        # runner's own predictor list, so exclusion must reach it too).
        self._feature_names, kept_predictors = self._resolve_serving_schema(
            extractor, list(predictors)
        )
        if runner is None:
            runner = CohortShadowRunner(
                predictors=kept_predictors,
                decisions_path=config.decisions_path,
            )
        self._runner = runner
        self._predictors = kept_predictors
        self._config = config
        self._price_service = price_service
        self._extractor = extractor
        self._parser = parser
        self._client_factory = client_factory
        self._data_store = data_store  # E10: optional supplementary-data source
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn
        self._max_lookback = max((p.lookback for p in kept_predictors), default=0)
        # Cached last-good scan: a transient Kalshi outage degrades to a stale
        # contract universe instead of recording zero decisions.
        self._last_markets: list[dict[str, Any]] = []

    @staticmethod
    def _resolve_serving_schema(
        extractor: Any, predictors: list[Any]
    ) -> tuple[list[str], list[Any]]:
        """Serve sequences on the MODELS' trained feature columns (P0-1 (a)).

        The daemon used to build sequences on ``extractor.feature_names()`` —
        the FULL, GROWING extractor set (223 by 2026-07). The models' input
        width is frozen at training time (106 ``feature_cols``), so once the
        extractor grew past it (~mid-June), EVERY ``predict()`` raised a
        width-mismatch — and the old 0.5 fallback silently converted that into
        the dead 0.0/0.5 stream (the identical-ECE postmortem). Train/serve
        parity requires the sequence be built on the exact ``feature_cols``
        (names AND order) the models trained on.

        Returns ``(feature_names, kept_predictors)``. All cohort members share
        one list by construction (one training pipeline). A member whose cols
        DIVERGE from the consensus is **EXCLUDED at startup** (panel: a
        same-width different-order divergence would not raise — the model would
        silently predict on WRONG features, which no runtime guard can catch).
        Falls back to the extractor list (with a loud warning) only when no
        predictor exposes ``feature_cols`` (test fakes, legacy artifacts) —
        width-mismatched models then fail per-event into ``predict_failures``,
        honest-or-empty.
        """

        def _cols_of(p: Any) -> list[str] | None:
            # Strict duck-typing: only a real list/tuple counts (injected test
            # doubles are MagicMocks whose attribute access auto-creates truthy
            # child mocks — those must fall through to the extractor fallback).
            pc = getattr(p, "feature_cols", None)
            if isinstance(pc, (list, tuple)):
                if not pc:
                    logger.warning(
                        "cohort: %s has EMPTY feature_cols (corrupt train_meta?) — "
                        "treated as legacy/no-cols",
                        getattr(p, "model_id", "?"),
                    )
                    return None
                return [str(c) for c in pc]
            return None

        with_cols = [(p, cols) for p in predictors if (cols := _cols_of(p)) is not None]
        if not with_cols:
            logger.warning(
                "cohort: NO predictor exposes feature_cols — falling back to the "
                "FULL extractor list (%d cols); a width-mismatched model will fail "
                "loudly per event (predict_failures), never stub",
                len(list(extractor.feature_names())),
            )
            return list(extractor.feature_names()), list(predictors)

        consensus = with_cols[0][1]
        kept: list[Any] = []
        for p in predictors:
            cols = _cols_of(p)
            if cols is not None and cols != consensus:
                diff = [c for c in cols if c not in consensus] or [
                    c for c in consensus if c not in cols
                ]
                logger.error(
                    "cohort: EXCLUDING %s — feature_cols diverge from the cohort "
                    "consensus (%d vs %d cols; e.g. %s). A same-width divergence "
                    "would silently feed WRONG features (no runtime guard can "
                    "catch that), so divergent members never serve.",
                    getattr(p, "model_id", "?"),
                    len(cols),
                    len(consensus),
                    diff[:5] or ["<order-only difference>"],
                )
                continue
            kept.append(p)

        try:
            available = set(extractor.feature_names())
            missing = [c for c in consensus if c not in available]
            if missing:
                logger.error(
                    "cohort: %d trained feature_cols missing from the live "
                    "extractor (will extract NaN-filled): %s",
                    len(missing),
                    missing[:8],
                )
        except Exception:  # noqa: BLE001 — advisory check only
            logger.debug("cohort: extractor.feature_names() unavailable", exc_info=True)
        return consensus, kept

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
        if self._client_factory is not None and self._config.use_live_scan:
            from sibyl.domains.crypto.bracket_scan import scan_crypto_bracket_markets_sync

            try:
                # Fresh client per cycle; the wrapper closes it inside the scan's
                # event loop, so no httpx pool survives to a later closed loop.
                markets = scan_crypto_bracket_markets_sync(
                    self._client_factory(),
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

    def _boundary_metadata(self, ref_meta: Any, boundary: float) -> ContractMetadata:
        """Threshold metadata at a boundary (for the P(S>boundary) sequence).

        Clones the event's asset/expiry from ``ref_meta`` and sets a single
        strike = ``boundary`` with ``price_above`` type, so the built sequence's
        moneyness is ``log(spot/boundary)`` — exactly the P(S>K) framing the
        challengers were trained on. The event-ladder then composes these into
        coherent band probabilities.
        """
        extra = dict(ref_meta.extra or {})
        extra["strike"] = boundary
        extra["direction"] = "above"
        for k in ("floor", "cap", "strike_type"):
            extra.pop(k, None)
        return ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id=f"{extra.get('asset', 'X')}-boundary-{boundary}",
            extra=extra,
        )

    def _process_event(
        self,
        markets: list[dict[str, Any]],
        spot: dict[str, float],
        now: datetime,
        result: CycleResult,
    ) -> None:
        """Event-ladder band probabilities for one scalar-bracket event.

        Build a max-lookback sequence at each distinct boundary (shared across
        challengers), then for each challenger compose its P(S>boundary) outputs
        into coherent per-bracket band probabilities and record one row per
        (bracket, challenger).
        """
        ref_meta = None
        for m in markets:
            ref_meta = self._parser.parse_from_market(m)
            if ref_meta is not None:
                break
        if ref_meta is None:
            for m in markets:
                result.errors_by_contract[m.get("ticker", "?")] = "unparseable"
            return
        asset = (ref_meta.extra or {}).get("asset") or "BTC"
        boundaries = event_boundaries(markets)
        if not boundaries:
            return
        prices = self._prices_for_metadata(asset)
        if prices is None or prices.empty:
            for m in markets:
                result.errors_by_contract[m.get("ticker", "?")] = "no_prices"
            return
        context = self._load_context(asset, now)

        # One sequence per boundary, built at max lookback and shared by all
        # challengers (the feature sequence is challenger-independent).
        seq_by_boundary: dict[float, Any] = {}
        for b in boundaries:
            seq_by_boundary[b] = build_contract_sequence(
                extractor=self._extractor,
                prices=prices,
                metadata=self._boundary_metadata(ref_meta, b),
                as_of=now,
                lookback=self._max_lookback,
                feature_names=self._feature_names,
                context=context,
            )

        # HONEST SKIP (P0-1 root-cause, 2026-07-15): a boundary without a sequence
        # used to fall back to p_above=0.5 INSIDE the ladder, and the telescoping
        # then manufactured exact-0.0 between-bracket "forecasts" (0.5 − 0.5) —
        # identical across every challenger because the fallback fired before any
        # model ran. From ~mid-June (real Kalshi ladders → far boundaries stopped
        # building sequences) this silently killed the whole cohort stream: 90.6%
        # of recorded probs were exactly 0.0 and 9.4% exactly 0.5, which is what
        # made the rolling-calibrator refits — and their ECE — byte-identical
        # across all 5 models. A partition with ANY fabricated boundary is not a
        # forecast; skip the whole event (honest-or-empty) and count LOUDLY.
        missing = [b for b, v in seq_by_boundary.items() if v is None]
        if missing:
            result.boundaries_missing_seq += len(missing)
            result.events_skipped_incomplete += 1
            for m in markets:
                result.errors_by_contract[m.get("ticker", "?")] = "incomplete_sequences"
            logger.warning(
                "cohort event %s: %d/%d boundaries have no sequence; event SKIPPED "
                "(honest-or-empty — never 0.5-fill a partition boundary)",
                markets[0].get("event_ticker") or ref_meta.raw_id,
                len(missing),
                len(boundaries),
            )
            return

        result.n_contracts_extracted += len(markets)
        result.events_processed += 1
        base_signal = self._base_signal_for(ref_meta.raw_id, ref_meta, spot)

        for predictor in self._predictors:
            # Evaluate the challenger's raw P(S>boundary) sweep UP FRONT (one
            # predict per boundary) so degeneracy is detectable before anything
            # is recorded. A predict failure skips the CHALLENGER for this event
            # — never a 0.5 stand-in (a stand-in inside a telescoping layer
            # fabricates forecasts; see the P0-1 postmortem).
            raws: dict[float, float] = {}
            failed = False
            for b in boundaries:
                try:
                    seq = seq_by_boundary[b]
                    prob = float(predictor.predict(seq[-predictor.lookback :]).probability)
                    # Finite+bounded guard (panel): float() passes NaN/inf without
                    # raising, and NaN comparisons are always False — a NaN would
                    # sail through the flat-sweep spread check into the ladder.
                    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
                        raise ValueError(f"non-finite/out-of-range prob {prob!r}")
                    raws[b] = prob
                except Exception:  # noqa: BLE001 — skip challenger, never stub
                    logger.warning(
                        "cohort event %s: %s predict failed at boundary %s; challenger SKIPPED",
                        markets[0].get("event_ticker") or ref_meta.raw_id,
                        getattr(predictor, "model_id", "?"),
                        b,
                        exc_info=True,
                    )
                    failed = True
                    break
            if failed:
                result.predict_failures += 1
                continue

            # FLAT-SWEEP TRIPWIRE (the #1352 degeneracy class, DL edition): if the
            # challenger's P(S>boundary) barely varies across the ladder, the
            # telescoped partition is coherent-sum but DEGENERATE (all mass piles
            # into whatever bucket the constant lands in; betweens ≈ 0). A model
            # that ignores the strike produces exactly this — skip it rather than
            # record plausible-looking garbage. Threshold is deliberately tiny
            # (constants + numerically-flat only); a genuinely informative model
            # sweeps a wide probability range across even a capped ladder.
            if len(raws) >= _FLAT_SWEEP_MIN_BOUNDARIES:
                spread = max(raws.values()) - min(raws.values())
                if spread < FLAT_SWEEP_EPS:
                    result.flat_sweeps += 1
                    logger.warning(
                        "cohort event %s: %s P(S>boundary) flat across %d boundaries "
                        "(spread=%.2e < %.0e); challenger SKIPPED (degenerate sweep)",
                        markets[0].get("event_ticker") or ref_meta.raw_id,
                        getattr(predictor, "model_id", "?"),
                        len(raws),
                        spread,
                        FLAT_SWEEP_EPS,
                    )
                    continue

            def _p_above(boundary: float, _raws: dict[float, float] = raws) -> float:
                # Pre-computed sweep only — a boundary the ladder asks for that we
                # did not pre-compute is a contract bug; KeyError → challenger skip
                # via the guard below, never a silent stub.
                return _raws[boundary]

            try:
                ladder = band_probabilities(markets, _p_above)
            except KeyError:
                # Distinct counter (panel): this is boundary-set DRIFT between
                # event_boundaries and the ladder's internal derivation — a data/
                # pipeline bug, NOT a model failure; conflating it with
                # predict_failures would hide the real root cause.
                result.ladder_boundary_mismatch += 1
                logger.warning(
                    "cohort event %s: ladder requested an un-swept boundary (drift "
                    "between event_boundaries and the ladder's internal set); "
                    "challenger %s SKIPPED — swept=%s",
                    markets[0].get("event_ticker") or ref_meta.raw_id,
                    getattr(predictor, "model_id", "?"),
                    sorted(raws),
                )
                continue
            # Coherence telemetry: how often this challenger's raw P(S>boundary)
            # broke monotonicity (a model-incoherence signal the isotonic step
            # corrected). Surfaced per cycle for the PR6 dashboard metric.
            result.coherence_violations += ladder.n_violations
            # Mass telemetry (#2298): a monotone sweep over a non-partition has
            # zero violations and any Σp; count that separately so the cohort
            # metric can no longer certify a 2.5-mass ladder as coherent.
            result.mass_violations += int(ladder.mass_violation)
            for m in markets:
                ticker = m.get("ticker") or m.get("contract_id")
                if ticker is None:
                    continue
                band_prob = ladder.probs.get(ticker)
                if band_prob is None:
                    continue
                rec = self._runner.record_known_prediction(
                    contract_id=ticker,
                    model_id=predictor.model_id,
                    probability=band_prob,
                    base_signal=base_signal,
                    extra_metadata={
                        "band_prob_method": "event_ladder",
                        "coherence_violations": ladder.n_violations,
                        "mass_violation": ladder.mass_violation,
                        "strike_type": m.get("strike_type"),
                        "floor": m.get("floor_strike"),
                        "cap": m.get("cap_strike"),
                    },
                )
                if rec.recorded:
                    result.n_rows_recorded += 1
                else:
                    result.n_rows_skipped += 1

    def _process_plain(
        self, market: dict[str, Any], spot: dict[str, float], now: datetime, result: CycleResult
    ) -> None:
        """Per-contract recording for geometry-less (synthetic/offline) markets."""
        ticker = market.get("ticker") or market.get("contract_id") or "?"
        try:
            cid, sequences, metadata = self._sequences_for_market(market, now)
        except Exception as exc:  # noqa: BLE001
            result.errors_by_contract[ticker] = f"extract:{type(exc).__name__}"
            logger.debug("cohort sequence build failed for %s: %s", ticker, exc, exc_info=True)
            return
        if cid is None:
            result.errors_by_contract[ticker] = "unparseable"
            return
        if not sequences:
            result.errors_by_contract[cid] = "no_sequence"
            return
        result.n_contracts_extracted += 1
        base_signal = self._base_signal_for(cid, metadata, spot)
        try:
            rows = self._runner.record_contract(
                contract_id=cid, sequences=sequences, base_signal=base_signal
            )
        except Exception as exc:  # noqa: BLE001 — never crash the loop
            result.errors_by_contract[cid] = f"runner:{type(exc).__name__}"
            logger.debug("cohort runner failed for %s: %s", cid, exc, exc_info=True)
            return
        recorded = sum(1 for r in rows if r.recorded)
        result.n_rows_recorded += recorded
        result.n_rows_skipped += len(rows) - recorded

    # ── main loop ───────────────────────────────────────────────────

    def cycle(self) -> CycleResult:
        """Run one full sweep: event-ladder for real brackets, per-contract for synthetic."""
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

        _bracket_types = ("greater", "less", "between")
        bracket_markets = [m for m in markets if m.get("strike_type") in _bracket_types]
        plain_markets = [m for m in markets if m.get("strike_type") not in _bracket_types]

        # Real scalar-bracket markets → coherent event-ladder band probabilities.
        by_event: dict[str, list[dict[str, Any]]] = {}
        for m in bracket_markets:
            by_event.setdefault(m.get("event_ticker") or m.get("ticker") or "", []).append(m)
        for ev_markets in by_event.values():
            try:
                self._process_event(ev_markets, spot, now, result)
            except Exception as exc:  # noqa: BLE001 — one event never crashes the cycle
                for m in ev_markets:
                    result.errors_by_contract[m.get("ticker", "?")] = f"event:{type(exc).__name__}"
                logger.debug("cohort event processing failed: %s", exc, exc_info=True)

        # Synthetic/offline markets (no geometry) → per-contract path.
        for market in plain_markets:
            self._process_plain(market, spot, now, result)

        return result

    def run_forever(self, *, max_cycles: int | None = None) -> int:
        """Sleep-loop wrapping :meth:`cycle`. Returns cycles completed."""
        n = 0
        while max_cycles is None or n < max_cycles:
            try:
                result = self.cycle()
                logger.info(
                    "cohort cycle %d: contracts=%d extracted=%d recorded=%d skipped=%d "
                    "events=%d coherence_violations=%d mass_violations=%d seq_missing=%d "
                    "ev_incomplete=%d flat_sweeps=%d predict_failures=%d",
                    n + 1,
                    result.n_contracts_seen,
                    result.n_contracts_extracted,
                    result.n_rows_recorded,
                    result.n_rows_skipped,
                    result.events_processed,
                    result.coherence_violations,
                    result.mass_violations,
                    result.boundaries_missing_seq,
                    result.events_skipped_incomplete,
                    result.flat_sweeps,
                    result.predict_failures,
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
