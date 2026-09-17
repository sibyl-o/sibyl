"""Persistent per-domain Bayesian calibration subscriber.

Every domain model carries a ``BayesianCalibrationTracker`` attribute that
``predict()`` reads via ``adjusted_prob()`` — but nothing was calling
``on_settlement()`` on those trackers. So the posteriors never accumulated
live data: the trackers only reflected whatever was in the checkpoint at
load time (usually None).

This subscriber closes the loop:

- Routes each ``SettlementEvent`` to the matching domain's model, filtered
  by ``event.domain``.
- Lazily initializes the tracker if the model has ``calibration_tracker
  is None`` (only for domains whose model class actually declares the
  attribute).
- Forwards to ``tracker.on_settlement(event)``.
- Persists tracker state to ``data/calibration/{domain}.json`` after each
  update so the posteriors survive a process restart.

Legacy ``on_settlement`` persistence is best effort. The durable callback
saves a candidate before replacing live state and propagates persistence
failures to keep the delivery pending.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class PersistentCalibrationSubscriber:
    """Routes SettlementEvents to per-domain BayesianCalibrationTracker.

    Args:
        plugin_by_domain: Mapping from domain name to DomainPlugin. The
            plugin's ``get_model()`` is consulted; if the model has a
            ``calibration_tracker`` attribute that is None, it is
            initialized in place.
        data_dir: Base directory for tracker persistence files. One JSON
            per domain is written under ``{data_dir}/calibration/``.
    """

    def __init__(
        self,
        plugin_by_domain: dict[str, Any],
        data_dir: str | Path = "data",
    ) -> None:
        self._plugin_by_domain = plugin_by_domain
        self._data_dir = Path(data_dir) / "calibration"
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._load_failed: set[str] = set()
        self.durable_skips = {"unsupported_model": 0, "unknown_side": 0}
        # Hydrate trackers from disk if state exists.
        for domain, plugin in plugin_by_domain.items():
            self._ensure_tracker(domain, plugin)

    # -- SettlementSubscriber protocol -----------------------------------

    def on_settlement_durable(self, event: SettlementEvent) -> bool:
        """Persist candidate state before publishing it to the live model.

        No applied-event key exists here: a crash after save but before the bus
        receipt can repeat an update. Shared paths/model replacement identities
        also remain separate constraints, not solved by this completion adapter.
        """
        domain = event.domain
        plugin = self._plugin_by_domain.get(domain)
        if plugin is None:
            return False
        # Resolve directly: temporary loading failure must not become an
        # unsupported-model skip through _ensure_tracker's fail-soft behavior.
        model = plugin.get_model()
        if model is None:
            return False
        if not hasattr(model, "calibration_tracker"):
            self.durable_skips["unsupported_model"] += 1
            return True
        if event.prob_yes is None:
            self.durable_skips["unknown_side"] += 1
            return True
        path = self._data_dir / f"{domain}.json"
        tracker = model.calibration_tracker
        if domain in self._load_failed or tracker is None:
            tracker = BayesianCalibrationTracker.load(path) if path.exists() else None
            if tracker is None:
                if domain in self._load_failed:
                    return False
                tracker = BayesianCalibrationTracker()
        candidate = deepcopy(tracker)
        candidate.on_settlement(event)
        candidate.save(path)
        model.calibration_tracker = candidate
        self._load_failed.discard(domain)
        return True

    def on_settlement(self, event: SettlementEvent) -> None:
        domain = event.domain
        plugin = self._plugin_by_domain.get(domain)
        if plugin is None:
            return
        tracker = self._ensure_tracker(domain, plugin)
        if tracker is None:
            return
        tracker.on_settlement(event)
        self._persist(domain, tracker)

    # -- Internal --------------------------------------------------------

    def _ensure_tracker(self, domain: str, plugin: Any) -> BayesianCalibrationTracker | None:
        """Return the domain model's tracker, initializing if needed.

        Returns None if the model class doesn't declare calibration_tracker.
        """
        try:
            model = plugin.get_model()
        except Exception:
            logger.debug("calibration subscriber: %s.get_model() failed", domain, exc_info=True)
            return None
        if not hasattr(model, "calibration_tracker"):
            return None
        tracker: BayesianCalibrationTracker | None = model.calibration_tracker
        if tracker is None:
            # Try to load from disk first so restarts don't lose state.
            path = self._data_dir / f"{domain}.json"
            if path.exists():
                try:
                    tracker = BayesianCalibrationTracker.load(path)
                    logger.info(
                        "calibration tracker loaded from %s (%d updates)", path, tracker.n_updates
                    )
                except Exception:
                    self._load_failed.add(domain)
                    logger.warning("calibration tracker load failed for %s", domain, exc_info=True)
                    tracker = BayesianCalibrationTracker()
            else:
                tracker = BayesianCalibrationTracker()
            model.calibration_tracker = tracker
        return tracker

    def _persist(self, domain: str, tracker: BayesianCalibrationTracker) -> None:
        path = self._data_dir / f"{domain}.json"
        try:
            tracker.save(path)
        except Exception:
            logger.warning("calibration tracker persist failed for %s", domain, exc_info=True)
