"""NFL cohort shadow runner — sports companion to crypto's CohortShadowRunner.

W5.1 (2026-05-18) of the activation roadmap. Mirrors
``sibyl.domains.crypto.cohort_shadow.CohortShadowRunner`` but operates
on tabular sports features (dict[str, float]) instead of PyTorch
sequence tensors.

Per contract, runs N predictors (one per cohort member) and writes one
``validator_decisions.jsonl`` row per predictor with the per-row
``model_id`` stamped into metadata. On settlement, the existing
:class:`ValidatorOutcomeRecorder` joins them and emits per-challenger
rows the tournament leaderboard reads.

W5.2 will extract the orchestration plumbing (per-predictor failure
isolation, JSONL append) into ``domains/shared/cohort_runner.py`` so
MLB / NHL get the same wiring with ~50 lines of per-sport config.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    from sibyl.domains.shared.tabular_single_expert import (
        TabularSingleExpertPredictor,
    )

logger = logging.getLogger(__name__)


COHORT_DECISION_TAG: str = "shadow_record"
"""Reuse crypto's ledger tag — tournament scorer is domain-agnostic."""


@dataclass(frozen=True)
class NFLCohortRecordResult:
    """One row's worth of result from :meth:`NFLCohortShadowRunner.record_contract`."""

    model_id: str
    architecture: str
    probability: float | None
    recorded: bool
    reason: str = ""


@dataclass
class NFLCohortShadowStats:
    """Mutable per-process counters for monitoring."""

    contracts_processed: int = 0
    rows_recorded: int = 0
    rows_skipped: int = 0
    errors_by_model: dict[str, int] = field(default_factory=dict)


class NFLCohortShadowRunner:
    """Orchestrate N NFL cohort predictors against one contract.

    Construction is the load step — pass pre-built
    :class:`TabularSingleExpertPredictor` instances to avoid reloading
    weights per contract. The runner caches them for the life of the
    process and looks up each by ``model_id``.

    Thread-safety: ``record_contract`` is guarded by a lock so
    concurrent invocations from a scanner pool don't interleave writes
    to the validator decisions ledger.
    """

    def __init__(
        self,
        *,
        predictors: list[TabularSingleExpertPredictor],
        decisions_path: str | Path | None = None,
    ) -> None:
        if not predictors:
            raise ValueError("NFLCohortShadowRunner requires at least one predictor")
        index: dict[str, TabularSingleExpertPredictor] = {}
        for p in predictors:
            if p.model_id in index:
                raise ValueError(
                    f"duplicate predictor model_id={p.model_id!r}; cohort runners "
                    "require unique ids (the tournament scoring keys off model_id)"
                )
            index[p.model_id] = p
        self._predictors: dict[str, TabularSingleExpertPredictor] = index
        self._decisions_path = decisions_path
        self._lock = threading.Lock()
        self.stats = NFLCohortShadowStats()

    @property
    def model_ids(self) -> tuple[str, ...]:
        return tuple(self._predictors.keys())

    @property
    def architectures(self) -> tuple[str, ...]:
        return tuple(p.architecture for p in self._predictors.values())

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict[str, Any],
        strategy: str = "nfl_cohort_shadow",
    ) -> list[NFLCohortRecordResult]:
        """Run each predictor on its feature dict and write one ledger row per.

        Parameters
        ----------
        contract_id
            Kalshi NFL contract id (e.g. ``KXNFLGAME-2026-W7-KC-BUF-KC``).
        features
            Dict ``{model_id: feature_dict}``. Per-predictor feature
            sets may differ (Bayesian uses ~5 features, XGBoost uses
            ~400) — caller is responsible for assembling the right set
            per model. Missing keys mark that predictor as skipped.
        base_signal
            Shared signal fields: ``side``, ``price_cents``,
            ``edge_cents``. The runner clones these per predictor and
            overrides ``model_prob`` with the predictor's output.
        strategy
            Free-text strategy label written into the decision row.

        Returns
        -------
        list[NFLCohortRecordResult]
            One result per predictor (always all of them), in
            ``self.model_ids`` order. Per-predictor failures are
            isolated — never raise.
        """
        results: list[NFLCohortRecordResult] = []
        with self._lock:
            self.stats.contracts_processed += 1
            for model_id, predictor in self._predictors.items():
                arch = predictor.architecture
                feature_dict = features.get(model_id)
                if feature_dict is None:
                    self.stats.rows_skipped += 1
                    results.append(
                        NFLCohortRecordResult(
                            model_id=model_id,
                            architecture=arch,
                            probability=None,
                            recorded=False,
                            reason="no_features",
                        )
                    )
                    continue
                try:
                    prediction = predictor.predict(feature_dict)
                except Exception as exc:  # noqa: BLE001 — one model's failure must not silence the rest
                    self.stats.errors_by_model[model_id] = (
                        self.stats.errors_by_model.get(model_id, 0) + 1
                    )
                    self.stats.rows_skipped += 1
                    logger.debug(
                        "nfl cohort predict failed for %s on %s: %s",
                        model_id,
                        contract_id,
                        exc,
                        exc_info=True,
                    )
                    results.append(
                        NFLCohortRecordResult(
                            model_id=model_id,
                            architecture=arch,
                            probability=None,
                            recorded=False,
                            reason=f"predict_failed:{type(exc).__name__}",
                        )
                    )
                    continue

                signal = self._build_synthetic_signal(
                    contract_id=contract_id,
                    base=base_signal,
                    prediction=prediction,
                    strategy=strategy,
                )
                ok = self._write_decision(signal)
                if ok:
                    self.stats.rows_recorded += 1
                else:
                    self.stats.rows_skipped += 1
                results.append(
                    NFLCohortRecordResult(
                        model_id=model_id,
                        architecture=arch,
                        probability=prediction.probability,
                        recorded=ok,
                        reason="" if ok else "ledger_write_failed",
                    )
                )
        return results

    def _build_synthetic_signal(
        self,
        *,
        contract_id: str,
        base: dict[str, Any],
        prediction: Any,
        strategy: str,
    ) -> Signal:
        """Construct a Signal whose metadata carries ``model_id``.

        Synthetic — never reaches a strategy / RiskManager / executor.
        Only the JSONL snapshot in ``record_decision`` consumes it.
        """
        side = base.get("side") or Side.YES
        if isinstance(side, str):
            side = Side(side.lower())
        meta = dict(base.get("metadata") or {})
        # model_id is load-bearing for tournament scoring — never let a
        # caller's stale value override the predictor's stamp.
        meta.update(prediction.metadata)
        return Signal(
            contract_id=contract_id,
            side=side,
            quantity=int(base.get("quantity") or 0),
            price_cents=int(base.get("price_cents") or 0),
            edge_cents=int(base.get("edge_cents") or 0),
            model_prob=float(prediction.probability),
            confidence=float(base.get("confidence") or prediction.probability),
            strategy=strategy,
            domain="nfl",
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
            from sibyl.trading.claude_signal_validator import (
                ClaudeValidationResult,
                ValidationDecision,
            )
            from sibyl.trading.validator_outcome_ledger import (
                DEFAULT_DECISIONS_PATH,
                record_decision,
            )

            shadow_result = ClaudeValidationResult(
                decision=ValidationDecision.APPROVE,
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
            logger.debug("nfl cohort decision write failed", exc_info=True)
            return False
