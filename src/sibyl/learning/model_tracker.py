"""Per-model performance tracker — domain-keyed metrics with Beta posteriors.

Tracks prediction accuracy, Brier score, and P&L per domain.  Each domain
maintains a Beta(alpha, beta) posterior on model accuracy, enabling Bayesian
estimates even with small sample sizes.
"""

from __future__ import annotations

import json
import logging
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.learning.local_effect_store import LocalEffectStore
    from sibyl.learning.settlement_delivery_context import SettlementDeliveryContext

from sibyl.atomic_io import atomic_write_text
from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class DomainMetrics:
    """Per-domain accumulated metrics."""

    domain: str
    n_predictions: int = 0
    n_correct: int = 0
    brier_sum: float = 0.0  # sum of (predicted - outcome)^2
    realized_pnl_cents: int = 0
    alpha: float = 5.0  # Beta posterior (prior_strength + wins)
    beta: float = 5.0  # Beta posterior (prior_strength + losses)


class PerModelTracker:
    """Track prediction performance per domain. SettlementSubscriber.

    Optional ``persist_path`` causes state to be loaded at construction
    and saved after each ``on_settlement`` so the rolling Brier /
    accuracy survives process restarts. Without ``persist_path`` the
    tracker is in-memory only (legacy behavior preserved).
    """

    def __init__(
        self,
        alert_manager: object | None = None,
        accuracy_alert_threshold: float = 0.40,
        min_predictions_for_alert: int = 20,
        prior_strength: float = 5.0,
        *,
        persist_path: Path | str | None = None,
        effect_store: LocalEffectStore | None = None,
        effect_owner: str | None = None,
    ) -> None:
        self._alert_manager = alert_manager
        self._accuracy_alert_threshold = accuracy_alert_threshold
        self._min_predictions_for_alert = min_predictions_for_alert
        self._prior_strength = prior_strength
        self._domains: dict[str, DomainMetrics] = {}
        # Seen-set of settlement identities already folded into the metrics,
        # keyed "contract_id|settled_at" (HIGH-2 fix). This tracker subscribes
        # to PgEventBus, which on start() REPLAYS the last 24h of sibyl_events;
        # combined with monotonic `+=` accumulation and per-settlement persist,
        # every restart double-counted the replayed window into realized_pnl /
        # Brier / accuracy, compounding forever and biasing the portfolio
        # allocator. Deduping by settlement identity makes on_settlement
        # idempotent across replays + retries.
        self._seen: set[str] = set()
        self._persist_path: Path | None = Path(persist_path) if persist_path else None
        self._hydrate_failed = False
        self._effect_store = effect_store
        self._effect_owner = effect_owner
        if effect_store is not None:
            if not effect_owner or self._persist_path is None:
                raise ValueError("managed tracker requires explicit owner and legacy path")
            effect_store.register_owner(effect_owner, self._persist_path)
            logger.warning("PerModelTracker owner=%s status=%s", effect_owner, self.delivery_status)
            return
        if self._persist_path is not None and self._persist_path.exists():
            try:
                hydrated = PerModelTracker.load(self._persist_path)
                self._domains = hydrated._domains
                self._seen = hydrated._seen
                logger.info(
                    "PerModelTracker hydrated from %s (%d domains, %d seen)",
                    self._persist_path,
                    len(self._domains),
                    len(self._seen),
                )
            except Exception:
                self._hydrate_failed = True
                logger.warning(
                    "PerModelTracker hydrate failed, starting empty",
                    exc_info=True,
                )

    @staticmethod
    def _settlement_key(event: SettlementEvent) -> str:
        """Stable identity for a settlement: contract + settle time.

        Mirrors the dedup key PgEventBus's docstring tells counting
        subscribers to use. ``settled_at`` is rendered via isoformat so the
        key round-trips through JSON persistence unchanged.
        """
        settled = getattr(event, "settled_at", None)
        settled_s = settled.isoformat() if settled is not None else ""
        return f"{event.contract_id}|{settled_s}"

    # -- SettlementSubscriber protocol ------------------------------------

    def _adopt_managed_claim(self) -> None:
        if self._effect_store is not None or self._persist_path is None:
            return
        from sibyl.learning.local_effect_store import LocalEffectStore

        path = self._persist_path.resolve()
        store_path = path.parent / "effects.sqlite"
        owners = LocalEffectStore.inspect_owners(store_path)
        for owner, metadata in owners.items():
            if metadata["legacy_path"] == str(path):
                self._effect_store = LocalEffectStore(store_path)
                self._effect_owner = owner
                logger.warning("PerModelTracker joined managed owner=%s", owner)
                return

    @property
    def delivery_status(self) -> str:
        self._adopt_managed_claim()
        if self._effect_store is None:
            return "legacy_at_least_once"
        assert self._effect_owner is not None
        return self._effect_store.status(self._effect_owner)

    def _refresh_managed(self) -> None:
        self._adopt_managed_claim()
        if self._effect_store is not None:
            assert self._effect_owner is not None
            hydrated = self.from_state(self._effect_store.read_state(self._effect_owner))
            self._domains = hydrated._domains

    def on_settlement_delivery(
        self, event: SettlementEvent, context: SettlementDeliveryContext
    ) -> bool:
        self._adopt_managed_claim()
        if self._effect_store is None:
            return self.on_settlement_durable(event)
        assert self._effect_owner is not None
        if context.target_id != "model-tracker/v1" or context.channel != "settlement":
            raise ValueError("unexpected managed tracker target/channel")

        applied_here = False

        def fold(state: dict[str, Any]) -> dict[str, Any]:
            nonlocal applied_here
            applied_here = True
            candidate = self.from_state(state)
            # Canonical operation receipts supersede weak contract/time dedup.
            candidate._seen.clear()
            candidate.on_settlement(event)
            candidate._seen.clear()
            return candidate.to_state()

        state = self._effect_store.apply(self._effect_owner, context, fold)
        self._domains = self.from_state(state)._domains
        if applied_here and event.prob_yes is not None:
            self._maybe_alert(self._domains[event.domain or "unknown"])
        return True

    def on_settlement_durable(self, event: SettlementEvent) -> bool:
        """Complete only after metrics and the existing seen key are saved.

        Single-writer file semantics only: this does not strengthen the legacy
        contract/time identity or arbitrate multiple books sharing one path.
        Alerts remain advisory and are excluded from completion.
        """
        self._adopt_managed_claim()
        if self._effect_store is not None:
            raise RuntimeError("managed tracker requires canonical delivery context")
        if self._persist_path is None:
            return False
        if self._hydrate_failed:
            # Never overwrite unreadable history with the legacy empty fallback.
            hydrated = self.load(self._persist_path)
            self._domains, self._seen = hydrated._domains, hydrated._seen
            self._hydrate_failed = False
        candidate = copy(self)
        candidate._domains = deepcopy(self._domains)
        candidate._seen = set(self._seen)
        candidate._persist_path = None
        candidate._alert_manager = None
        already_seen = self._settlement_key(event) in self._seen
        candidate.on_settlement(event)
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        candidate.save(self._persist_path)
        self._domains, self._seen = candidate._domains, candidate._seen
        if not already_seen and event.prob_yes is not None:
            self._maybe_alert(self._domains[event.domain or "unknown"])
        return True

    def on_settlement(self, event: SettlementEvent) -> None:
        self._adopt_managed_claim()
        if self._effect_store is not None:
            raise RuntimeError("managed tracker requires canonical delivery context")
        # Idempotency guard (HIGH-2): skip a settlement already folded in.
        # PgEventBus replays the last 24h on start(), so without this the
        # same settlement is counted once per restart.
        key = self._settlement_key(event)
        if key in self._seen:
            logger.debug("PerModelTracker: duplicate settlement %s ignored", key)
            return
        self._seen.add(key)

        domain = event.domain or "unknown"
        metrics = self._domains.get(domain)
        if metrics is None:
            metrics = DomainMetrics(
                domain=domain,
                alpha=self._prior_strength,
                beta=self._prior_strength,
            )
            self._domains[domain] = metrics

        # MONEY FIRST, unconditionally. side_known=False events are published
        # precisely so counting subscribers (this one, by name — audit MEDIUM-3
        # 2026-05-30) still fold their realized P&L; an early return above this
        # line would silently reintroduce that undercount.
        metrics.realized_pnl_cents += event.realized_pnl_cents

        # YES-space or skip THE PROB STATS ONLY (#1682): predicted_prob is
        # side-relative while outcome is YES-space — raw pairing corrupted
        # Brier/accuracy on every NO trade. prob_yes is None when the side is
        # unknown; the row still counted money above, it just can't score.
        p_yes = event.prob_yes
        if p_yes is None:
            return
        # n_predictions is the ACCURACY denominator (n_correct/n_predictions in
        # the alert path). A side-unknown row can never score n_correct, so
        # counting it here would bias measured accuracy DOWN and could
        # false-fire the accuracy alert. Money above is unconditional; scoring
        # stats — denominator included — only for scoreable rows.
        metrics.n_predictions += 1
        metrics.brier_sum += (p_yes - float(event.outcome)) ** 2

        # Determine correctness: predicted >0.5 and outcome True, or <0.5 and False
        predicted_yes = p_yes >= 0.5
        if predicted_yes == event.outcome:
            metrics.n_correct += 1
            metrics.alpha += 1
        else:
            metrics.beta += 1

        self._maybe_alert(metrics)

        # Persist after every settlement so restarts don't lose
        # accumulated rolling state. Best-effort — never crash the bus.
        if self._persist_path is not None:
            try:
                self._persist_path.parent.mkdir(parents=True, exist_ok=True)
                self.save(self._persist_path)
            except OSError:
                logger.debug(
                    "PerModelTracker persist failed",
                    exc_info=True,
                )

    def _maybe_alert(self, metrics: DomainMetrics) -> None:
        domain = metrics.domain
        if (
            self._alert_manager is not None
            and metrics.n_predictions >= self._min_predictions_for_alert
        ):
            acc = metrics.n_correct / metrics.n_predictions
            if acc < self._accuracy_alert_threshold:
                try:
                    self._alert_manager.send_alert(  # type: ignore[attr-defined]
                        f"Low accuracy for {domain}: {acc:.1%} "
                        f"({metrics.n_correct}/{metrics.n_predictions})",
                        level="warning",
                    )
                except Exception:
                    logger.debug("Alert manager call failed for %s", domain)

    # -- Query methods ----------------------------------------------------

    def get_metrics(self, domain: str) -> DomainMetrics | None:
        self._refresh_managed()
        return self._domains.get(domain)

    def all_metrics(self) -> dict[str, DomainMetrics]:
        self._refresh_managed()
        return dict(self._domains)

    def brier_score(self, domain: str) -> float:
        self._refresh_managed()
        metrics = self._domains.get(domain)
        if metrics is None or metrics.n_predictions == 0:
            return 0.0
        return metrics.brier_sum / metrics.n_predictions

    def accuracy(self, domain: str) -> float:
        self._refresh_managed()
        metrics = self._domains.get(domain)
        if metrics is None or metrics.n_predictions == 0:
            return 0.0
        return metrics.n_correct / metrics.n_predictions

    # -- Persistence ------------------------------------------------------

    def to_state(self) -> dict[str, Any]:
        return {
            "accuracy_alert_threshold": self._accuracy_alert_threshold,
            "min_predictions_for_alert": self._min_predictions_for_alert,
            "prior_strength": self._prior_strength,
            # Persist the seen-set so the dedup guard survives restarts —
            # otherwise the first post-restart replay re-counts everything.
            "seen": sorted(self._seen),
            "domains": {
                name: {
                    "domain": m.domain,
                    "n_predictions": m.n_predictions,
                    "n_correct": m.n_correct,
                    "brier_sum": m.brier_sum,
                    "realized_pnl_cents": m.realized_pnl_cents,
                    "alpha": m.alpha,
                    "beta": m.beta,
                }
                for name, m in self._domains.items()
            },
        }

    def save(self, path: Path) -> None:
        if self._effect_store is not None:
            raise RuntimeError("managed tracker cannot write anonymous JSON state")
        from sibyl.learning.local_effect_store import LocalEffectStore, ownership_lock

        path = path.resolve()
        with ownership_lock(path):
            owners = LocalEffectStore.inspect_owners(path.parent / "effects.sqlite")
            if any(row["legacy_path"] == str(path) for row in owners.values()):
                raise RuntimeError("managed owner cannot accept anonymous JSON state")
            atomic_write_text(path, json.dumps(self.to_state(), indent=2))

    @classmethod
    def load(cls, path: Path) -> PerModelTracker:
        from sibyl.learning.local_effect_store import LocalEffectStore

        path = path.resolve()
        store_path = path.parent / "effects.sqlite"
        for owner, row in LocalEffectStore.inspect_owners(store_path).items():
            if row["legacy_path"] == str(path):
                tracker = cls(
                    persist_path=path,
                    effect_store=LocalEffectStore(store_path),
                    effect_owner=owner,
                )
                tracker._refresh_managed()
                return tracker
        return cls.from_state(json.loads(path.read_text()))

    @classmethod
    def from_state(cls, data: dict[str, Any]) -> PerModelTracker:
        tracker = cls(
            accuracy_alert_threshold=data.get("accuracy_alert_threshold", 0.40),
            min_predictions_for_alert=data.get("min_predictions_for_alert", 20),
            prior_strength=data.get("prior_strength", 5.0),
        )
        tracker._seen = set(data.get("seen", []))
        for name, m_data in data.get("domains", {}).items():
            tracker._domains[name] = DomainMetrics(
                domain=m_data["domain"],
                n_predictions=m_data["n_predictions"],
                n_correct=m_data["n_correct"],
                brier_sum=m_data["brier_sum"],
                realized_pnl_cents=m_data["realized_pnl_cents"],
                alpha=m_data["alpha"],
                beta=m_data["beta"],
            )
        return tracker
