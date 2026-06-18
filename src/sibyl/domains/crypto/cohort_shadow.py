"""Shadow runner that feeds v17 cohort predictions into the validator ledger.

Phase 3a of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

PR #158 wired the tournament to score per-challenger by filtering
``validator_outcomes.jsonl`` on ``model_id``. PR #163 (Phase 1) trained
+ registered the 5 cohort models. PR #164 (Phase 2) added
``SingleExpertPredictor`` for standalone per-architecture inference.
This module is the substrate that connects those pieces to the ledger:
given a contract + per-architecture feature sequences, run each of the
5 predictors and write 5 ``validator_decisions.jsonl`` rows — one per
cohort member, each tagged with its own ``model_id``. On settlement,
the existing :class:`ValidatorOutcomeRecorder` joins them and produces
5 ``validator_outcomes.jsonl`` rows the tournament leaderboard reads.

Scope (Phase 3a):
  * Pure runner — takes pre-computed feature sequences as input.
  * No CLI entrypoint, no systemd unit, no factory wiring.
  * The integration layer (how the runner gets contracts + feature
    sequences from the live paper trader) ships in Phase 3b.

The split is deliberate: Phase 3a is the small testable orchestration
piece; Phase 3b is the bigger architectural call (hook into the
production prediction loop vs build a parallel scanner) that benefits
from being its own review.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    import numpy as np

    from sibyl.domains.crypto.single_expert_predictor import (
        SingleExpertPredictor,
    )

logger = logging.getLogger(__name__)


def _rolling_recal_enabled() -> bool:
    """Whether the rolling recalibrator should change the EMITTED probability.

    Default OFF (shadow): the rolling-adjusted band prob is still recorded in the
    decision metadata for forward validation, but the emitted prob stays the
    static band prob, so the ledger keeps the static value (no refit feedback
    loop). An operator flips this only after a forward shadow lift is validated.
    """
    return os.getenv("SIBYL_CRYPTO_ROLLING_RECAL", "").strip().lower() in {"1", "true", "yes", "on"}


# Sentinel decision the cohort shadow writes into the ledger. Cohort
# predictions aren't validator decisions in the LiveTrader sense
# (no APPROVE/REJECT — there's no order to gate); the ledger schema
# accepts any string, and the tournament's binary-scorer only looks at
# signal_predicted_prob + actual_outcome_yes, not the decision string.
# Using a distinct value ("shadow_record") makes cohort rows trivially
# filterable in the JSONL and prevents them being mis-counted by the
# SSL summarizer that aggregates the real validator's APPROVE/REJECT
# win-rates.
COHORT_DECISION_TAG: str = "shadow_record"


@dataclass(frozen=True)
class CohortRecordResult:
    """One row's worth of result from :meth:`CohortShadowRunner.record_contract`.

    ``recorded`` is False when the wrapper raised or no sequence was
    supplied for that model_id. Callers can sum ``r.recorded`` per cycle
    for a dashboard counter.
    """

    model_id: str
    architecture: str
    probability: float | None
    recorded: bool
    reason: str = ""


@dataclass
class CohortShadowStats:
    """Mutable per-process counters surfaced for monitoring.

    Reset on process restart — these are observability stats, not a
    durable log (the durable log is the JSONL ledger itself).
    """

    contracts_processed: int = 0
    rows_recorded: int = 0
    rows_skipped: int = 0
    errors_by_model: dict[str, int] = field(default_factory=dict)


class CohortShadowRunner:
    """Orchestrate the 5 v17 cohort predictors against one contract.

    Construction is the load step — passing a list of pre-built
    :class:`SingleExpertPredictor` instances avoids re-loading model
    weights per contract. The runner caches them for the life of the
    process and looks up each by ``model_id``.

    Example::

        from sibyl.domains.crypto.single_expert_predictor import (
            SingleExpertPredictor,
        )
        from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner

        predictors = [
            SingleExpertPredictor(model_id="crypto_tft_v17"),
            SingleExpertPredictor(model_id="crypto_mamba_v17"),
            # ... 3 more ...
        ]
        runner = CohortShadowRunner(predictors=predictors)

        # Per cycle, for each current contract:
        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences={p.model_id: build_seq(p) for p in predictors},
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 0},
        )

    Thread-safety: ``record_contract`` is guarded by an internal lock
    so concurrent invocations from a scanner pool don't interleave
    writes to ``validator_decisions.jsonl`` (the underlying
    ``record_decision`` opens-and-appends per call).
    """

    def __init__(
        self,
        *,
        predictors: list[SingleExpertPredictor],
        decisions_path: str | Path | None = None,
    ) -> None:
        if not predictors:
            # 0 loaded predictors is a valid transient state (model artifacts
            # not yet trained) — record_contract simply writes no rows. Warn,
            # don't raise: raising here crash-looped the v17 cohort daemon into
            # a systemd start-limit-hit (2026-06-05 dashboard fix). The cohort
            # *config* still must declare members (CohortShadowConfig.from_toml).
            logger.warning(
                "CohortShadowRunner built with 0 predictors — record_contract "
                "will write no rows until model artifacts are trained."
            )
        # Index predictors by model_id for O(1) lookup. Reject duplicate
        # model_ids at construction — the ledger join key is model_id,
        # so two predictors with the same id would compete for the same
        # leaderboard row.
        index: dict[str, SingleExpertPredictor] = {}
        for p in predictors:
            if p.model_id in index:
                raise ValueError(
                    f"duplicate predictor model_id={p.model_id!r}; cohort runners "
                    "require unique ids (the tournament scoring keys off model_id)"
                )
            index[p.model_id] = p
        self._predictors: dict[str, SingleExpertPredictor] = index
        self._decisions_path = decisions_path
        self._lock = threading.Lock()
        self.stats = CohortShadowStats()

    # ── inspection ───────────────────────────────────────────────────

    @property
    def model_ids(self) -> tuple[str, ...]:
        return tuple(self._predictors.keys())

    @property
    def architectures(self) -> tuple[str, ...]:
        return tuple(p.architecture for p in self._predictors.values())

    # ── main API ─────────────────────────────────────────────────────

    def record_contract(
        self,
        *,
        contract_id: str,
        sequences: dict[str, np.ndarray],
        base_signal: dict[str, Any],
        domain: str = "crypto",
        strategy: str = "v17_cohort_shadow",
    ) -> list[CohortRecordResult]:
        """Run each predictor on its sequence and write one ledger row per.

        Parameters
        ----------
        contract_id
            Kalshi contract id; same field the production trader's
            decision rows use. The eventual ``ValidatorOutcomeRecorder``
            joins on this when a settlement event arrives.
        sequences
            Dict ``{model_id: feature_sequence}`` — the caller (Phase 3b)
            builds one sequence per predictor since lookbacks vary
            (TFT/Mamba/iTransformer/KAN: 30; WaveNet: 60). Missing keys
            mark that predictor as skipped (recorded=False, reason
            ``no_sequence``); extra keys are ignored.
        base_signal
            Shared signal fields the caller pre-computes: ``side``,
            ``price_cents``, ``edge_cents``. The runner clones these per
            predictor and overrides ``model_prob`` with the predictor's
            output. ``confidence``, ``quantity``, ``meta_prob`` default
            to neutral values — the cohort doesn't route orders, so
            sizing fields are nominal.
        domain
            Domain string for the synthetic Signal — used by
            ``ValidatorOutcomeRecorder`` to filter outcomes by domain.
            Defaults to ``"crypto"`` since this runner is crypto-only;
            future per-domain cohorts could parameterize this.
        strategy
            Free-text label written into the decision row's snapshot.
            Defaults to ``"v17_cohort_shadow"`` so the JSONL is grep-able
            even without the COHORT_DECISION_TAG filter.

        Returns
        -------
        list[CohortRecordResult]
            One result per predictor (always all of them), in the same
            order as ``self.model_ids``. Failures are reported via
            ``recorded=False`` + a ``reason`` string — the runner never
            raises on prediction failures, because a single architecture
            crashing must not silence the rest of the cohort.
        """
        results: list[CohortRecordResult] = []
        with self._lock:
            self.stats.contracts_processed += 1
            for model_id, predictor in self._predictors.items():
                arch = predictor.architecture
                seq = sequences.get(model_id)
                if seq is None:
                    self.stats.rows_skipped += 1
                    results.append(
                        CohortRecordResult(
                            model_id=model_id,
                            architecture=arch,
                            probability=None,
                            recorded=False,
                            reason="no_sequence",
                        )
                    )
                    continue
                try:
                    prediction = predictor.predict(seq)
                except Exception as exc:  # noqa: BLE001 — never poison the cycle
                    self.stats.errors_by_model[model_id] = (
                        self.stats.errors_by_model.get(model_id, 0) + 1
                    )
                    self.stats.rows_skipped += 1
                    logger.debug(
                        "cohort predict failed for %s on %s: %s",
                        model_id,
                        contract_id,
                        exc,
                        exc_info=True,
                    )
                    results.append(
                        CohortRecordResult(
                            model_id=model_id,
                            architecture=arch,
                            probability=None,
                            recorded=False,
                            reason=f"predict_failed:{type(exc).__name__}",
                        )
                    )
                    continue

                # NOTE: no rolling recalibration here. record_contract is the
                # synthetic / per-contract fallback (no live Kalshi brackets); its
                # synthetic contracts never settle, so they never feed
                # build_rolling_calibrator. The calibrator is trained ENTIRELY on the
                # event-ladder BAND probs recorded by record_known_prediction —
                # applying it to predict()'s raw P(YES) here would be a wrong-
                # distribution recalibration. Recal lives only at the band-prob
                # recording boundary (record_known_prediction).
                signal = self._build_synthetic_signal(
                    contract_id=contract_id,
                    base=base_signal,
                    prediction=prediction,
                    domain=domain,
                    strategy=strategy,
                )
                ok = self._write_decision(signal)
                if ok:
                    self.stats.rows_recorded += 1
                else:
                    self.stats.rows_skipped += 1
                results.append(
                    CohortRecordResult(
                        model_id=model_id,
                        architecture=arch,
                        probability=prediction.probability,
                        recorded=ok,
                        reason="" if ok else "ledger_write_failed",
                    )
                )
        return results

    def record_known_prediction(
        self,
        *,
        contract_id: str,
        model_id: str,
        probability: float,
        base_signal: dict[str, Any],
        extra_metadata: dict[str, Any] | None = None,
        domain: str = "crypto",
        strategy: str = "v17_cohort_shadow_ladder",
    ) -> CohortRecordResult:
        """Write one decision row for a PRE-COMPUTED probability.

        The event-ladder path derives a between-bracket's coherent band
        probability from the challenger's ``P(S>boundary)`` outputs across the
        whole event (see :mod:`sibyl.domains.crypto.event_ladder`), not from a
        single ``predictor.predict`` on one sequence. This records that band
        prob directly, still attributed to the challenger's ``model_id`` so the
        tournament's per-challenger scorer picks it up.
        """
        from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

        predictor = self._predictors.get(model_id)
        if predictor is None:
            return CohortRecordResult(
                model_id=model_id,
                architecture="",
                probability=None,
                recorded=False,
                reason="unknown_model",
            )
        meta: dict[str, Any] = {"model_id": model_id, "architecture": predictor.architecture}
        cohort_version = getattr(predictor, "_cohort_version", None)
        if isinstance(cohort_version, str) and cohort_version:
            meta["cohort_version"] = cohort_version
        if extra_metadata:
            meta.update(extra_metadata)
        # Rolling recalibration of the recorded BAND probability (the live path).
        emitted, rolling_meta = self._apply_rolling(predictor, float(probability))
        meta.update(rolling_meta)
        prediction = SingleExpertPrediction(
            probability=emitted,
            model_id=model_id,
            architecture=predictor.architecture,
            lookback=predictor.lookback,
            metadata=meta,
        )
        with self._lock:
            signal = self._build_synthetic_signal(
                contract_id=contract_id,
                base=base_signal,
                prediction=prediction,
                domain=domain,
                strategy=strategy,
            )
            ok = self._write_decision(signal)
            if ok:
                self.stats.rows_recorded += 1
            else:
                self.stats.rows_skipped += 1
        return CohortRecordResult(
            model_id=model_id,
            architecture=predictor.architecture,
            probability=emitted,
            recorded=ok,
            reason="" if ok else "ledger_write_failed",
        )

    # ── internals ────────────────────────────────────────────────────

    def _apply_rolling(
        self, predictor: SingleExpertPredictor, prob: float
    ) -> tuple[float, dict[str, Any]]:
        """Apply the per-model rolling recalibrator to a RECORDED BAND probability.

        Called only from ``record_known_prediction`` (the live event-ladder path):
        the recalibrator (``build_rolling_calibrator``) is trained on the band probs
        this path records and settles, so it recalibrates exactly the quantity that
        is scored. NOT applied on the synthetic ``record_contract`` path, whose raw
        P(YES) is a different distribution the calibrator never saw. Returns
        ``(emitted_prob, metadata_fields)``:

        - no sidecar tracker → ``(prob, {})`` (no-op).
        - shadow (flag off) → emit ``prob`` unchanged; record ``rolling_adjusted_prob``
          (what would be emitted) + ``rolling_recal_applied=False`` so a forward
          shadow can measure the lift from the ledger without changing behavior.
        - applied (flag on) → emit the recalibrated prob; also record
          ``calibrated_prob`` (the pre-rolling prob) so the refit buckets on the
          static value and never recalibrates-the-recalibrated (loop-safe).

        ``adjusted_prob`` returns its input for a sparse bucket, so this is a no-op
        until enough recent settlements accumulate (fail-closed).
        """
        tracker = getattr(predictor, "rolling_tracker", None)
        if tracker is None:
            return prob, {}
        rolling = max(0.0, min(1.0, float(tracker.adjusted_prob(prob))))
        meta: dict[str, Any] = {"rolling_adjusted_prob": rolling}
        if _rolling_recal_enabled():
            meta["rolling_recal_applied"] = True
            meta["calibrated_prob"] = float(prob)  # pre-rolling → loop-safe refit
            return rolling, meta
        meta["rolling_recal_applied"] = False
        return prob, meta

    def _build_synthetic_signal(
        self,
        *,
        contract_id: str,
        base: dict[str, Any],
        prediction: Any,
        domain: str,
        strategy: str,
    ) -> Signal:
        """Construct a Signal whose metadata carries ``model_id``.

        The Signal is synthetic — it never reaches a strategy /
        RiskManager / executor. Only the JSONL snapshot in
        ``record_decision`` consumes it. Defensible defaults keep the
        snapshot's other fields meaningful (e.g. ``model_prob`` reflects
        the wrapper's probability) so an operator inspecting the JSONL
        sees real cohort signal characteristics.
        """
        side = base.get("side") or Side.YES
        if isinstance(side, str):
            side = Side(side.lower())
        # metadata = base.metadata ∪ prediction.metadata. Splice via
        # stamp_signal_metadata so collisions favor the prediction
        # (model_id is the load-bearing key — never let a caller's stale
        # value override it).
        from sibyl.domains.crypto.single_expert_predictor import (
            stamp_signal_metadata,
        )

        meta = dict(base.get("metadata") or {})
        stamp_signal_metadata(meta, prediction)
        return Signal(
            contract_id=contract_id,
            side=side,
            quantity=int(base.get("quantity") or 0),
            price_cents=int(base.get("price_cents") or 0),
            edge_cents=int(base.get("edge_cents") or 0),
            model_prob=float(prediction.probability),
            confidence=float(base.get("confidence") or prediction.probability),
            strategy=strategy,
            domain=domain,
            meta_prob=float(base.get("meta_prob") or 1.0),
            metadata=meta,
        )

    def _write_decision(self, signal: Signal) -> bool:
        """Append one shadow_record row to the validator decisions ledger.

        Returns True on success. Errors are swallowed + logged at debug
        — the ledger is observability-grade; a flapping disk must not
        crash the cohort cycle.
        """
        try:
            # Import lazily so the runner doesn't pull in the validator
            # path at module-import time (tests that don't touch the
            # ledger can mock this method directly).
            from sibyl.trading.claude_signal_validator import (
                ClaudeValidationResult,
                ValidationDecision,
            )
            from sibyl.trading.validator_outcome_ledger import (
                DEFAULT_DECISIONS_PATH,
                record_decision,
            )

            shadow_result = ClaudeValidationResult(
                decision=ValidationDecision.APPROVE,  # placeholder; tag below disambiguates
                confidence=float(signal.model_prob),
                reasoning=COHORT_DECISION_TAG,
                from_cache=False,
                api_latency_ms=0.0,
            )
            record_decision(
                signal,
                shadow_result,
                decisions_path=self._decisions_path or DEFAULT_DECISIONS_PATH,
            )
            return True
        except Exception:  # noqa: BLE001
            logger.debug("cohort decision write failed", exc_info=True)
            return False
