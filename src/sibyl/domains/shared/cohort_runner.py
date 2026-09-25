"""Domain-agnostic tabular cohort shadow runner.

W5.2 (2026-05-20) of the activation roadmap. Lifted the orchestration
plumbing out of ``sibyl.domains.nfl.cohort_shadow`` so MLB + NHL (and
any future tabular-feature domain) reuse it with ~50 lines of per-
sport config rather than a 250-line copy-paste.

Per contract, runs N :class:`TabularSingleExpertPredictor` instances
and writes one ``validator_decisions.jsonl`` row per predictor with
the per-row ``model_id`` stamped into metadata. On settlement, the
existing :class:`ValidatorOutcomeRecorder` joins them and emits per-
challenger rows the tournament leaderboard reads.

The single ``domain`` constructor arg controls the synthetic
:class:`Signal`'s ``domain`` field, which determines which domain's
tournament scorer attributes the validator outcome.

The crypto cohort uses its own (sequence-feature) runner at
``sibyl.domains.crypto.cohort_shadow.CohortShadowRunner``; that one
is not affected by this refactor.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    from sibyl.domains.shared.tabular_single_expert import (
        TabularSingleExpertPredictor,
    )

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class CohortNotReadyError(RuntimeError):
    """Raised by :func:`load_cohort_until_ready` only when ``max_attempts``
    is exhausted (a test bound). Production passes ``max_attempts=None`` and
    never sees this — it idles indefinitely instead."""


def load_cohort_until_ready(
    *,
    config_path: Path,
    attempt: Callable[[], _T | None],
    log: logging.Logger,
    recheck_seconds: int = 300,
    sleeper: Callable[[float], None] = time.sleep,
    max_attempts: int | None = None,
) -> _T:
    """Resolve a cohort's payload, idling IN PLACE (never exiting) until ready.

    ``attempt()`` returns the loaded payload (e.g. ``(config, predictors)``)
    when the cohort is ready, or a falsy value (``None`` / empty list) when it
    is not (config not staged, zero predictors loaded). It may raise for a
    genuine non-recoverable config error — that propagates so the unit
    surfaces a real failure instead of idling on a typo.

    **Why idle instead of exit-0?** The cohort systemd units are
    ``Restart=always`` (postmortem 2026-05-13 §C3: a daemon that exits 0 on a
    recoverable error must always-restart or it silently stays down). But a
    clean exit-0 under ``Restart=always`` restart-STORMS to ``start-limit-hit``
    (the NFL cohort flap, 2026-06-04). Staying alive + re-checking squares the
    circle: no storm, no silent-down, and it self-heals the instant the
    operator stages the config / trains the model — no manual restart needed.

    ``max_attempts`` bounds the loop for tests; production passes ``None``.
    """
    attempts = 0
    while True:
        if config_path.is_file():
            payload = attempt()
            if payload:
                return payload
            log.warning(
                "cohort not ready (no predictors loaded from %s) — idling, "
                "recheck in %ds (Restart=always-safe, no exit-0 storm)",
                config_path,
                recheck_seconds,
            )
        else:
            log.warning(
                "cohort config %s not staged — idling, recheck in %ds "
                "(Restart=always-safe, no exit-0 storm)",
                config_path,
                recheck_seconds,
            )
        attempts += 1
        if max_attempts is not None and attempts >= max_attempts:
            raise CohortNotReadyError(
                f"cohort not ready after {attempts} attempt(s) (config={config_path})"
            )
        sleeper(recheck_seconds)


COHORT_DECISION_TAG: str = "shadow_record"
"""Ledger tag distinguishing cohort rows from real validator approvals.

Reuses the crypto v17 cohort's tag — the tournament scorer is domain-
agnostic and only looks at ``signal.metadata['model_id']``, not at the
``reasoning`` string.
"""


def home_frame_orient(is_home: bool) -> Callable[[float], float]:
    """P(YES of THIS contract) from a game model's P(home wins) (#2338).

    A binary game lists TWO contracts, one per team; a sports win-probability model
    outputs ONE number for the game, P(home wins). The home team's contract settles YES
    with that probability, the away team's with its complement. This is the flip the
    live models apply: ``NFLModel`` (nfl/model.py, ``home_win_prob if is_home else 1.0 -
    home_win_prob``) and ``NHLModel._contract_probability`` (moneyline). MLB deliberately
    does NOT use it until #2315 flips ``MLBModel`` and the MLB cohort together.
    """
    if not isinstance(is_home, bool):
        raise TypeError(f"is_home must be a bool, got {is_home!r}")
    if is_home:
        return lambda p: p
    return lambda p: 1.0 - p


@dataclass(frozen=True)
class CohortRecordResult:
    """One row's worth of result from :meth:`TabularCohortShadowRunner.record_contract`.

    ``recorded`` is False when the wrapper raised or no features were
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
    """Mutable per-process counters for monitoring.

    Reset on process restart — these are observability stats, not a
    durable log (the durable log is the JSONL ledger itself).
    """

    contracts_processed: int = 0
    rows_recorded: int = 0
    rows_skipped: int = 0
    errors_by_model: dict[str, int] = field(default_factory=dict)


class TabularCohortShadowRunner:
    """Orchestrate N tabular predictors against one contract.

    Construction is the load step — pass pre-built
    :class:`TabularSingleExpertPredictor` instances to avoid reloading
    weights per contract. The runner caches them for the life of the
    process and looks up each by ``model_id``.

    The ``domain`` parameter stamps the synthetic :class:`Signal` so
    the tournament scorer attributes outcomes to the right domain's
    leaderboard (NFL / MLB / NHL / weather / etc.).

    Thread-safety: ``record_contract`` is guarded by a lock so
    concurrent invocations from a scanner pool don't interleave writes
    to the validator decisions ledger.

    Example::

        from sibyl.domains.shared.cohort_runner import TabularCohortShadowRunner
        from sibyl.domains.shared.tabular_single_expert import TabularSingleExpertPredictor
        from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert

        predictors = [
            TabularSingleExpertPredictor(model_id="nfl_v3", domain="nfl"),
            TabularSingleExpertPredictor(model_id="nfl_v4", domain="nfl"),
            TabularSingleExpertPredictor(
                model_id="nfl_bayesian",
                domain="nfl",
                bayesian_loader_cls=NFLBayesianExpert,
            ),
        ]
        runner = TabularCohortShadowRunner(domain="nfl", predictors=predictors)
        runner.record_contract(
            contract_id="KXNFLGAME-...",
            features={...},
            base_signal={"side": "yes", "price_cents": 45},
            strategy="nfl_cohort_shadow",
        )
    """

    def __init__(
        self,
        *,
        domain: str,
        predictors: list[TabularSingleExpertPredictor],
        decisions_path: str | Path | None = None,
        alpha_ledger: Any | None = None,
        model_versions: dict[str, int] | None = None,
    ) -> None:
        if not predictors:
            raise ValueError(
                f"TabularCohortShadowRunner({domain!r}) requires at least one predictor"
            )
        index: dict[str, TabularSingleExpertPredictor] = {}
        for p in predictors:
            if p.model_id in index:
                raise ValueError(
                    f"duplicate predictor model_id={p.model_id!r}; cohort runners "
                    "require unique ids (the tournament scoring keys off model_id)"
                )
            index[p.model_id] = p
        self.domain = domain
        self._predictors: dict[str, TabularSingleExpertPredictor] = index
        self._decisions_path = decisions_path
        self._lock = threading.Lock()
        self.stats = CohortShadowStats()
        # WS1 PR-3: alpha-ledger mirror. The validator JSONL keys challenger
        # rows on model_id ALONE — versionless, unusable for the binary live
        # gate's (model_id, model_version) pairing. Mirror each decision into
        # alpha_event_ledger as a record_only row under the challenger's FULL
        # identity so binary_paired_comparison_ledger can pair
        # challenger-vs-production per contract. Injectable for tests; lazily
        # constructed on first use otherwise. Fail-soft everywhere — the
        # mirror is measurement plumbing and must never break a cohort cycle.
        self._alpha_ledger = alpha_ledger
        self._alpha_ledger_failed = False
        self._alpha_ledger_write_failures = 0
        self._alpha_ledger_warned: set[str] = set()
        # VERSION-AT-CONSTRUCTION (panel: stale-version misattribution): the
        # daemon loads its model artifacts at startup, so the registry version
        # AT CONSTRUCTION is the version of the code actually predicting. A
        # mid-run registry bump (retrain) must NOT relabel this process's
        # rows — resolving lazily at mirror time would do exactly that.
        # Unresolvable at construction (no PG, unregistered id) → that
        # predictor's mirror is OFF for this process lifetime (skip honestly,
        # never fabricate an identity).
        self._model_versions: dict[str, int] = dict(model_versions or {})
        for mid in index:
            if mid in self._model_versions:
                continue
            try:
                from sibyl.models.registry import ModelRegistry

                entry = ModelRegistry().get(mid)
                if entry is not None:
                    self._model_versions[mid] = int(entry.version)
            except Exception:  # noqa: BLE001
                logger.debug("%s cohort: version resolution failed for %s", domain, mid)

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
        strategy: str,
        orient: Callable[[float], float] | None = None,
    ) -> list[CohortRecordResult]:
        """Run each predictor on its feature dict and write one ledger row per.

        ``orient`` maps each predictor's raw output to P(YES of THIS contract) before
        anything is recorded. The sports win-probability models output P(home wins) for
        the GAME, while a binary game lists TWO contracts; ``home_frame_orient(is_home)``
        is the flip their live models apply. ``None`` records the raw output unchanged
        (crypto, where the output already is the contract's probability).

        Parameters
        ----------
        contract_id
            Kalshi contract id (or any unique identifier the
            settlement pipeline keys off).
        features
            Dict ``{model_id: feature_dict}``. Per-predictor feature
            sets may differ (e.g. NFL: Bayesian uses ~5 features,
            XGBoost uses ~400) — caller is responsible for assembling
            the right set per model. Missing keys mark that predictor
            as skipped.
        base_signal
            Shared signal fields: ``side``, ``price_cents``,
            ``edge_cents``, optional ``confidence`` + ``quantity`` +
            ``meta_prob`` + ``metadata``. The runner clones these per
            predictor and overrides ``model_prob`` with the predictor's
            output.
        strategy
            Free-text strategy label written into the decision row
            (e.g. ``"nfl_cohort_shadow"``).

        Returns
        -------
        list[CohortRecordResult]
            One result per predictor (always all of them), in
            ``self.model_ids`` order. Per-predictor failures are
            isolated — never raise.
        """
        results: list[CohortRecordResult] = []
        with self._lock:
            self.stats.contracts_processed += 1
            for model_id, predictor in self._predictors.items():
                arch = predictor.architecture
                feature_dict = features.get(model_id)
                if feature_dict is None:
                    self.stats.rows_skipped += 1
                    results.append(
                        CohortRecordResult(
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
                except Exception as exc:  # noqa: BLE001
                    self.stats.errors_by_model[model_id] = (
                        self.stats.errors_by_model.get(model_id, 0) + 1
                    )
                    self.stats.rows_skipped += 1
                    logger.debug(
                        "%s cohort predict failed for %s on %s: %s",
                        self.domain,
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

                probability = float(prediction.probability)
                if orient is not None:
                    probability = orient(probability)
                signal = self._build_synthetic_signal(
                    contract_id=contract_id,
                    base=base_signal,
                    prediction=prediction,
                    probability=probability,
                    strategy=strategy,
                )
                ok = self._write_decision(signal)
                if ok:
                    self.stats.rows_recorded += 1
                    # WS1 PR-3: mirror into alpha_event_ledger under the
                    # challenger's full identity (fail-soft, record_only).
                    self._mirror_to_alpha_ledger(signal, model_id)
                else:
                    self.stats.rows_skipped += 1
                results.append(
                    CohortRecordResult(
                        model_id=model_id,
                        architecture=arch,
                        probability=probability,
                        recorded=ok,
                        reason="" if ok else "ledger_write_failed",
                    )
                )
        return results

    def _mirror_to_alpha_ledger(self, signal: Signal, model_id: str) -> None:
        """Mirror one cohort decision into ``alpha_event_ledger`` (WS1 PR-3).

        Stamps the challenger's FULL ``(model_id, model_version)`` identity via
        ``mint_signal_provenance`` and records a ``record_only`` row — the
        SIGNAL paradigm, never an executed fill — so the binary live gate can
        pair challenger-vs-production per contract. Fail-soft at every step:
        no registry version, no PG, any exception → skip silently (debug log);
        a broken mirror must never break the cohort cycle, and a missing
        version is skipped HONESTLY rather than fabricated (an unversioned row
        would be unpairable anyway). A failed ledger construction latches off
        so a PG-less host doesn't retry per contract.
        """
        if self._alpha_ledger_failed:
            return
        try:
            # Version was resolved AT CONSTRUCTION (never mid-run — a registry
            # bump after startup must not relabel this process's predictions).
            version = self._model_versions.get(model_id)
            if version is None:
                if model_id not in self._alpha_ledger_warned:
                    self._alpha_ledger_warned.add(model_id)
                    logger.warning(
                        "%s cohort: no registry version for %s at construction — "
                        "its alpha-ledger mirror is OFF this run (rows would be "
                        "unpairable); register the model + restart to enable",
                        self.domain,
                        model_id,
                    )
                return
            if self._alpha_ledger is None:
                from sibyl.learning.alpha_event_ledger import AlphaEventLedger

                self._alpha_ledger = AlphaEventLedger()
            from sibyl.learning.alpha_event_ledger import mint_signal_provenance

            mint_signal_provenance(signal, model_id=model_id, model_version=version)
            self._alpha_ledger.record_prediction(signal, record_only=True)
        except Exception:  # noqa: BLE001
            # Latch construction-class failures (no PG on this host); leave
            # per-row failures unlatch-ed so a transient blip self-heals — but
            # make them VISIBLE (panel: DEBUG-only = a silent multi-week gap
            # that wastes a trial window): first failure per model_id warns,
            # the counter feeds the runner's stats.
            self._alpha_ledger_write_failures += 1
            if self._alpha_ledger is None:
                self._alpha_ledger_failed = True
                logger.warning(
                    "%s cohort: alpha-ledger unavailable — mirror latched OFF "
                    "for this process (challenger rows will not accrue)",
                    self.domain,
                    exc_info=True,
                )
            elif model_id not in self._alpha_ledger_warned:
                self._alpha_ledger_warned.add(model_id)
                logger.warning(
                    "%s cohort alpha-ledger mirror write failed for %s "
                    "(failure #%d; further failures for this model log at debug)",
                    self.domain,
                    model_id,
                    self._alpha_ledger_write_failures,
                    exc_info=True,
                )
            else:
                logger.debug(
                    "%s cohort alpha-ledger mirror failed for %s",
                    self.domain,
                    model_id,
                    exc_info=True,
                )

    def _build_synthetic_signal(
        self,
        *,
        contract_id: str,
        base: dict[str, Any],
        prediction: Any,
        probability: float,
        strategy: str,
    ) -> Signal:
        """Construct a Signal whose metadata carries ``model_id``.

        Synthetic — never reaches a strategy / RiskManager / executor.
        Only the JSONL snapshot in ``record_decision`` consumes it.
        ``model_id`` is load-bearing for tournament scoring — caller-
        supplied metadata never overrides the predictor's stamp.
        """
        side = base.get("side") or Side.YES
        if isinstance(side, str):
            side = Side(side.lower())
        meta = dict(base.get("metadata") or {})
        meta.update(prediction.metadata)
        return Signal(
            contract_id=contract_id,
            side=side,
            quantity=int(base.get("quantity") or 0),
            price_cents=int(base.get("price_cents") or 0),
            edge_cents=int(base.get("edge_cents") or 0),
            model_prob=probability,
            confidence=float(base.get("confidence") or probability),
            strategy=strategy,
            domain=self.domain,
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
            logger.debug("%s cohort decision write failed", self.domain, exc_info=True)
            return False
