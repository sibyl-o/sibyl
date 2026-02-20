# B1: Bayesian Calibration + ADWIN Drift Detection — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add online Bayesian calibration and ADWIN drift detection to Sibyl's live trading pipeline, with a settlement event bus connecting them.

**Architecture:** Domain-agnostic `src/sibyl/learning/` module with SettlementBus (pub/sub), BayesianCalibrationTracker (Beta posteriors per bucket), CalibrationDriftDetector (ADWIN from River), and DriftGate risk layer (0.5x scaling). All 5 domains get calibration; drift gates into the existing risk chain.

**Tech Stack:** Python 3.12, River (ADWIN), XGBoost (existing), pytest, pytest-anyio

**Design doc:** `docs/plans/2026-02-20-bayesian-learning-b1-design.md`

**Test command:** `uv run pytest tests/ -o "addopts=" -q`

---

## Task 1: Add River Dependency

**Files:**
- Modify: `pyproject.toml:21` (add river to dependencies)

**Step 1: Add `river>=0.21` to dependencies**

In `pyproject.toml`, the `dependencies` list ends at line 21 with `"pyarrow>=23.0.0",`. Add `river` after it:

```toml
    "pyarrow>=23.0.0",
    "river>=0.21",
]
```

**Step 2: Install and verify**

Run: `cd /home/dro/rice/sibyl && uv sync`
Expected: river installs successfully

Run: `uv run python -c "from river.drift import ADWIN; print('ADWIN available')"`
Expected: `ADWIN available`

**Step 3: Commit**

```bash
git add pyproject.toml uv.lock
git commit -m "Add river dependency for ADWIN drift detection"
```

---

## Task 2: Settlement Bus

**Files:**
- Create: `src/sibyl/learning/__init__.py`
- Create: `src/sibyl/learning/settlement_bus.py`
- Create: `tests/unit/learning/__init__.py`
- Create: `tests/unit/learning/test_settlement_bus.py`

**Step 1: Write failing tests for SettlementBus**

Create `tests/unit/learning/__init__.py` (empty) and `tests/unit/learning/test_settlement_bus.py`:

```python
"""Tests for settlement event bus — pub/sub for settlement outcomes."""

from __future__ import annotations

from datetime import datetime, UTC

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


def _event(
    predicted_prob: float = 0.65,
    outcome: bool = True,
    domain: str = "crypto",
) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestSettlementEvent:
    def test_event_is_immutable(self):
        event = _event()
        assert event.predicted_prob == 0.65
        assert event.outcome is True
        # frozen dataclass — mutation raises
        try:
            event.predicted_prob = 0.5  # type: ignore[misc]
            assert False, "Should have raised"
        except AttributeError:
            pass

    def test_event_fields(self):
        event = _event(predicted_prob=0.4, outcome=False, domain="nfl")
        assert event.domain == "nfl"
        assert event.outcome is False
        assert event.predicted_prob == 0.4
        assert event.side == "YES"
        assert event.realized_pnl_cents == 500


class TestSettlementBus:
    def test_publish_delivers_to_subscriber(self):
        bus = SettlementBus()
        received: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(received))
        bus.publish(_event())
        assert len(received) == 1
        assert received[0].contract_id == "TEST-01"

    def test_publish_delivers_to_multiple_subscribers(self):
        bus = SettlementBus()
        received_a: list[SettlementEvent] = []
        received_b: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(received_a))
        bus.subscribe(_ListSubscriber(received_b))
        bus.publish(_event())
        assert len(received_a) == 1
        assert len(received_b) == 1

    def test_publish_no_subscribers_is_noop(self):
        bus = SettlementBus()
        bus.publish(_event())  # should not raise

    def test_subscriber_exception_does_not_block_others(self):
        bus = SettlementBus()
        received: list[SettlementEvent] = []
        bus.subscribe(_ExplodingSubscriber())
        bus.subscribe(_ListSubscriber(received))
        bus.publish(_event())
        assert len(received) == 1  # second subscriber still got the event

    def test_subscriber_count(self):
        bus = SettlementBus()
        assert bus.subscriber_count == 0
        bus.subscribe(_ListSubscriber([]))
        assert bus.subscriber_count == 1


class _ListSubscriber:
    """Test subscriber that appends events to a list."""
    def __init__(self, store: list[SettlementEvent]):
        self._store = store

    def on_settlement(self, event: SettlementEvent) -> None:
        self._store.append(event)


class _ExplodingSubscriber:
    """Test subscriber that always raises."""
    def on_settlement(self, event: SettlementEvent) -> None:
        raise RuntimeError("boom")
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/learning/test_settlement_bus.py -v -o "addopts="`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.learning'`

**Step 3: Implement SettlementBus**

Create `src/sibyl/learning/__init__.py`:

```python
"""Online learning: Bayesian calibration, drift detection, settlement bus."""
```

Create `src/sibyl/learning/settlement_bus.py`:

```python
"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettlementEvent:
    """Immutable record of a settled contract outcome."""

    contract_id: str
    predicted_prob: float
    outcome: bool
    realized_pnl_cents: int
    side: str
    domain: str
    settled_at: datetime


@runtime_checkable
class SettlementSubscriber(Protocol):
    """Any object with an ``on_settlement`` method."""

    def on_settlement(self, event: SettlementEvent) -> None: ...


class SettlementBus:
    """Publish settlement events to registered subscribers."""

    def __init__(self) -> None:
        self._subscribers: list[SettlementSubscriber] = []

    def subscribe(self, subscriber: SettlementSubscriber) -> None:
        self._subscribers.append(subscriber)

    def publish(self, event: SettlementEvent) -> None:
        for sub in self._subscribers:
            try:
                sub.on_settlement(event)
            except Exception:
                logger.exception(
                    "Subscriber %s failed on %s",
                    type(sub).__name__,
                    event.contract_id,
                )

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/learning/test_settlement_bus.py -v -o "addopts="`
Expected: 7 passed

**Step 5: Commit**

```bash
git add src/sibyl/learning/__init__.py src/sibyl/learning/settlement_bus.py \
        tests/unit/learning/__init__.py tests/unit/learning/test_settlement_bus.py
git commit -m "Add SettlementBus pub/sub for settlement events"
```

---

## Task 3: Bayesian Calibration Tracker

**Files:**
- Create: `src/sibyl/learning/calibration.py`
- Create: `tests/unit/learning/test_calibration.py`

**Step 1: Write failing tests**

Create `tests/unit/learning/test_calibration.py`:

```python
"""Tests for BayesianCalibrationTracker — per-bucket Beta posteriors."""

from __future__ import annotations

import json
from datetime import datetime, UTC
from pathlib import Path

from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.settlement_bus import SettlementEvent


def _event(predicted_prob: float = 0.65, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


class TestBetaUpdates:
    def test_initial_state_is_uniform_prior(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        assert tracker.n_updates == 0
        # All buckets start as Beta(2, 2) → posterior mean = 0.5
        for i in range(10):
            assert tracker.buckets[i]["alpha"] == 2.0
            assert tracker.buckets[i]["beta"] == 2.0

    def test_positive_outcome_increments_alpha(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        bucket_6 = tracker.buckets[6]  # 0.65 → bucket 6
        assert bucket_6["alpha"] == 3.0
        assert bucket_6["beta"] == 2.0

    def test_negative_outcome_increments_beta(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        bucket_6 = tracker.buckets[6]
        assert bucket_6["alpha"] == 2.0
        assert bucket_6["beta"] == 3.0

    def test_update_count_tracks_settlements(self):
        tracker = BayesianCalibrationTracker()
        tracker.on_settlement(_event())
        tracker.on_settlement(_event())
        tracker.on_settlement(_event())
        assert tracker.n_updates == 3

    def test_prob_1_0_maps_to_last_bucket(self):
        tracker = BayesianCalibrationTracker(n_buckets=10)
        tracker.on_settlement(_event(predicted_prob=1.0, outcome=True))
        assert tracker.buckets[9]["alpha"] == 3.0  # last bucket, not out of range

    def test_prob_0_0_maps_to_first_bucket(self):
        tracker = BayesianCalibrationTracker(n_buckets=10)
        tracker.on_settlement(_event(predicted_prob=0.0, outcome=False))
        assert tracker.buckets[0]["beta"] == 3.0


class TestAdjustedProb:
    def test_returns_raw_prob_when_insufficient_observations(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, min_observations=10)
        # Only 5 observations in bucket 6
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        # Should return raw_prob, not posterior mean
        assert tracker.adjusted_prob(0.65) == 0.65

    def test_returns_posterior_mean_when_sufficient_observations(self):
        tracker = BayesianCalibrationTracker(
            n_buckets=10, prior_strength=2.0, min_observations=10,
        )
        # 8 wins + 4 losses = 12 real observations in bucket 6
        for _ in range(8):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(4):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        # Posterior: Beta(2+8, 2+4) = Beta(10, 6) → mean = 10/16 = 0.625
        adjusted = tracker.adjusted_prob(0.65)
        assert abs(adjusted - 0.625) < 1e-6

    def test_well_calibrated_model_preserves_probs(self):
        tracker = BayesianCalibrationTracker(
            n_buckets=10, prior_strength=2.0, min_observations=10,
        )
        # 65% win rate in the 0.6-0.7 bucket (well-calibrated)
        for _ in range(65):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(35):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))
        adjusted = tracker.adjusted_prob(0.65)
        # Posterior mean should be close to 0.65
        assert abs(adjusted - 0.65) < 0.02


class TestECE:
    def test_ece_is_zero_for_perfect_calibration(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0)
        # Put 50 observations in bucket 5 (0.5-0.6), all outcomes 50/50
        for _ in range(25):
            tracker.on_settlement(_event(predicted_prob=0.55, outcome=True))
            tracker.on_settlement(_event(predicted_prob=0.55, outcome=False))
        ece = tracker.ece()
        assert ece < 0.05  # near-zero with some prior noise

    def test_ece_increases_with_miscalibration(self):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=0.0)
        # Model says 0.9 but only 50% win → badly miscalibrated
        for _ in range(50):
            tracker.on_settlement(_event(predicted_prob=0.95, outcome=True))
            tracker.on_settlement(_event(predicted_prob=0.95, outcome=False))
        ece = tracker.ece()
        assert ece > 0.2  # substantial miscalibration


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        tracker = BayesianCalibrationTracker(n_buckets=10, prior_strength=2.0)
        for _ in range(15):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.65, outcome=False))

        save_path = tmp_path / "calibration_state.json"
        tracker.save(save_path)
        assert save_path.exists()

        loaded = BayesianCalibrationTracker.load(save_path)
        assert loaded.n_updates == tracker.n_updates
        assert loaded.buckets[6]["alpha"] == tracker.buckets[6]["alpha"]
        assert loaded.buckets[6]["beta"] == tracker.buckets[6]["beta"]
        assert loaded.adjusted_prob(0.65) == tracker.adjusted_prob(0.65)

    def test_save_produces_valid_json(self, tmp_path: Path):
        tracker = BayesianCalibrationTracker()
        tracker.on_settlement(_event())
        save_path = tmp_path / "calibration_state.json"
        tracker.save(save_path)
        data = json.loads(save_path.read_text())
        assert "buckets" in data
        assert "n_updates" in data
        assert "n_buckets" in data
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/learning/test_calibration.py -v -o "addopts="`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.learning.calibration'`

**Step 3: Implement BayesianCalibrationTracker**

Create `src/sibyl/learning/calibration.py`:

```python
"""Bayesian calibration tracker — per-bucket Beta posteriors for online adjustment.

Each probability decile maintains an independent Beta(alpha, beta) posterior.
On each settlement, the relevant bucket's alpha (win) or beta (loss) is
incremented.  ``adjusted_prob`` returns the posterior mean once enough real
observations accumulate; below the threshold it returns the model's raw
probability unchanged.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class BayesianCalibrationTracker:
    """Per-bucket Beta posteriors for online calibration adjustment."""

    def __init__(
        self,
        n_buckets: int = 10,
        prior_strength: float = 2.0,
        min_observations: int = 10,
    ) -> None:
        self.n_buckets = n_buckets
        self._prior_strength = prior_strength
        self._min_observations = min_observations
        self.buckets: dict[int, dict[str, float]] = {
            i: {"alpha": prior_strength, "beta": prior_strength}
            for i in range(n_buckets)
        }
        self.n_updates: int = 0

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        bucket = self._bucket_for(event.predicted_prob)
        if event.outcome:
            self.buckets[bucket]["alpha"] += 1
        else:
            self.buckets[bucket]["beta"] += 1
        self.n_updates += 1

    # -- Inference --------------------------------------------------------

    def adjusted_prob(self, raw_prob: float) -> float:
        """Posterior mean for this bucket, or *raw_prob* if data is sparse."""
        bucket = self._bucket_for(raw_prob)
        a = self.buckets[bucket]["alpha"]
        b = self.buckets[bucket]["beta"]
        real_obs = (a - self._prior_strength) + (b - self._prior_strength)
        if real_obs < self._min_observations:
            return raw_prob
        return a / (a + b)

    # -- Metrics ----------------------------------------------------------

    def ece(self) -> float:
        """Expected Calibration Error across all buckets with observations."""
        total_weight = 0.0
        weighted_error = 0.0
        for i, params in self.buckets.items():
            a, b = params["alpha"], params["beta"]
            n = a + b - 2 * self._prior_strength
            if n <= 0:
                continue
            bucket_midpoint = (i + 0.5) / self.n_buckets
            posterior_mean = a / (a + b)
            weighted_error += n * abs(posterior_mean - bucket_midpoint)
            total_weight += n
        if total_weight == 0:
            return 0.0
        return weighted_error / total_weight

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "n_buckets": self.n_buckets,
            "prior_strength": self._prior_strength,
            "min_observations": self._min_observations,
            "buckets": {str(k): v for k, v in self.buckets.items()},
            "n_updates": self.n_updates,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> BayesianCalibrationTracker:
        data = json.loads(path.read_text())
        tracker = cls(
            n_buckets=data["n_buckets"],
            prior_strength=data["prior_strength"],
            min_observations=data.get("min_observations", 10),
        )
        tracker.buckets = {int(k): v for k, v in data["buckets"].items()}
        tracker.n_updates = data["n_updates"]
        return tracker

    # -- Internal ---------------------------------------------------------

    def _bucket_for(self, prob: float) -> int:
        return min(int(prob * self.n_buckets), self.n_buckets - 1)
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/learning/test_calibration.py -v -o "addopts="`
Expected: All passed

**Step 5: Commit**

```bash
git add src/sibyl/learning/calibration.py tests/unit/learning/test_calibration.py
git commit -m "Add BayesianCalibrationTracker with Beta posteriors"
```

---

## Task 4: ADWIN Drift Detector

**Files:**
- Create: `src/sibyl/learning/drift_detector.py`
- Create: `tests/unit/learning/test_drift_detector.py`

**Step 1: Write failing tests**

Create `tests/unit/learning/test_drift_detector.py`:

```python
"""Tests for CalibrationDriftDetector — ADWIN-based drift detection."""

from __future__ import annotations

import json
from datetime import datetime, UTC
from pathlib import Path

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.settlement_bus import SettlementEvent


def _event(predicted_prob: float = 0.65, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


class TestInitialState:
    def test_not_drifting_initially(self):
        detector = CalibrationDriftDetector()
        assert not detector.is_drifting

    def test_scale_factor_is_1_when_not_drifting(self):
        detector = CalibrationDriftDetector(scale_factor=0.5)
        assert detector.scale_factor == 1.0

    def test_zero_updates_initially(self):
        detector = CalibrationDriftDetector()
        assert detector.n_updates == 0


class TestStableStream:
    def test_no_drift_on_well_calibrated_stream(self):
        detector = CalibrationDriftDetector(delta=0.002)
        # Feed 200 well-calibrated settlements: ~65% win rate at prob=0.65
        import random
        rng = random.Random(42)
        for _ in range(200):
            outcome = rng.random() < 0.65
            detector.on_settlement(_event(predicted_prob=0.65, outcome=outcome))
        assert not detector.is_drifting
        assert detector.n_updates == 200


class TestDriftDetection:
    def test_detects_drift_on_sudden_error_increase(self):
        detector = CalibrationDriftDetector(delta=0.01)  # more sensitive for test
        # Phase 1: 100 well-calibrated (low error)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        # Phase 2: 100 badly miscalibrated (high error — model says 0.95 but always loses)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        assert detector.is_drifting
        assert detector.drift_count >= 1

    def test_scale_factor_drops_when_drifting(self):
        detector = CalibrationDriftDetector(delta=0.01, scale_factor=0.5)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        if detector.is_drifting:
            assert detector.scale_factor == 0.5


class TestUpdateCounting:
    def test_counts_all_updates(self):
        detector = CalibrationDriftDetector()
        for _ in range(50):
            detector.on_settlement(_event())
        assert detector.n_updates == 50


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        detector = CalibrationDriftDetector(delta=0.002, scale_factor=0.5)
        for _ in range(20):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))

        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        assert save_path.exists()

        loaded = CalibrationDriftDetector.load(save_path)
        assert loaded.n_updates == detector.n_updates
        assert loaded.drift_count == detector.drift_count
        assert loaded._delta == detector._delta
        assert loaded._scale_factor == detector._scale_factor

    def test_save_produces_valid_json(self, tmp_path: Path):
        detector = CalibrationDriftDetector()
        detector.on_settlement(_event())
        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        data = json.loads(save_path.read_text())
        assert "delta" in data
        assert "scale_factor" in data
        assert "n_updates" in data
        assert "drift_count" in data
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/learning/test_drift_detector.py -v -o "addopts="`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.learning.drift_detector'`

**Step 3: Implement CalibrationDriftDetector**

Create `src/sibyl/learning/drift_detector.py`:

```python
"""Calibration drift detector — ADWIN-based distribution shift monitor.

Feeds absolute prediction error ``|predicted_prob - outcome|`` into River's
ADWIN algorithm.  When the error stream's mean shifts upward, ``is_drifting``
becomes True and ``scale_factor`` drops to the configured value (default 0.5).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from river.drift import ADWIN

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class CalibrationDriftDetector:
    """ADWIN-based drift detector for calibration error streams."""

    def __init__(self, delta: float = 0.002, scale_factor: float = 0.5) -> None:
        self._delta = delta
        self._scale_factor = scale_factor
        self._adwin = ADWIN(delta=delta)
        self._is_drifting = False
        self._drift_count = 0
        self._n_updates = 0

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        error = abs(event.predicted_prob - float(event.outcome))
        in_drift = self._adwin.update(error)
        if in_drift is True:
            if not self._is_drifting:
                self._drift_count += 1
                logger.warning(
                    "ADWIN drift detected after %d updates (drift episode #%d)",
                    self._n_updates + 1,
                    self._drift_count,
                )
            self._is_drifting = True
        else:
            self._is_drifting = False
        self._n_updates += 1

    # -- Properties -------------------------------------------------------

    @property
    def is_drifting(self) -> bool:
        return self._is_drifting

    @property
    def scale_factor(self) -> float:
        return self._scale_factor if self._is_drifting else 1.0

    @property
    def drift_count(self) -> int:
        return self._drift_count

    @property
    def n_updates(self) -> int:
        return self._n_updates

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "delta": self._delta,
            "scale_factor": self._scale_factor,
            "is_drifting": self._is_drifting,
            "drift_count": self._drift_count,
            "n_updates": self._n_updates,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> CalibrationDriftDetector:
        data = json.loads(path.read_text())
        detector = cls(
            delta=data["delta"],
            scale_factor=data["scale_factor"],
        )
        detector._is_drifting = data.get("is_drifting", False)
        detector._drift_count = data.get("drift_count", 0)
        detector._n_updates = data.get("n_updates", 0)
        return detector
```

Note on persistence: ADWIN internal state (adaptive window) is NOT serialized — it resets on load. This is acceptable because:
- The detector rebuilds sensitivity within ~50 settlements
- Persisting River internals is fragile across library versions
- The `n_updates` and `drift_count` counters ARE persisted for monitoring continuity

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/learning/test_drift_detector.py -v -o "addopts="`
Expected: All passed

**Step 5: Commit**

```bash
git add src/sibyl/learning/drift_detector.py tests/unit/learning/test_drift_detector.py
git commit -m "Add CalibrationDriftDetector with ADWIN from River"
```

---

## Task 5: Drift Gate Risk Layer

**Files:**
- Create: `src/sibyl/risk/drift_gate.py`
- Create: `tests/unit/risk/test_drift_gate.py`

**Step 1: Write failing tests**

Create `tests/unit/risk/test_drift_gate.py`:

```python
"""Tests for DriftGate risk layer — scales positions when drift detected."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.monitoring.alert_manager import AlertLevel
from sibyl.risk.drift_gate import DriftGate, DriftGateResult
from sibyl.trading.signal import Signal
from sibyl.markets.base import Side


def _signal() -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


class TestNoDrift:
    def test_approved_with_scale_1(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.is_drifting is False

    def test_reason_is_no_drift(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.reason == "no_drift"


class TestDriftActive:
    def test_approved_but_scaled(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 0.5
        assert result.is_drifting is True

    def test_fires_alert_once_per_episode(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        alert_mgr = MagicMock()
        gate = DriftGate(detector=detector, alert_manager=alert_mgr)

        gate.check(_signal())
        gate.check(_signal())

        # Alert fired exactly once (not per check)
        assert alert_mgr.alert.call_count == 1
        call_args = alert_mgr.alert.call_args
        assert call_args[0][0] == AlertLevel.WARNING
        assert "Drift" in call_args[0][1]

    def test_alert_resets_when_drift_clears(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        alert_mgr = MagicMock()
        gate = DriftGate(detector=detector, alert_manager=alert_mgr)

        # Drift active
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate.check(_signal())
        assert alert_mgr.alert.call_count == 1

        # Drift clears
        detector.is_drifting = False
        gate.check(_signal())

        # Drift active again — should fire alert again
        detector.is_drifting = True
        gate.check(_signal())
        assert alert_mgr.alert.call_count == 2

    def test_no_alert_manager_does_not_raise(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector, alert_manager=None)
        result = gate.check(_signal())  # should not raise
        assert result.is_drifting is True
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/risk/test_drift_gate.py -v -o "addopts="`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.risk.drift_gate'`

**Step 3: Implement DriftGate**

Create `src/sibyl/risk/drift_gate.py`:

```python
"""Drift gate risk layer — scales position sizes when calibration drift is detected.

Unlike FeatureHealth and KillSwitch which fully block signals, the DriftGate
always approves but reduces quantity via ``scale``.  The RiskManager applies
this scale factor to the signal's quantity before passing it to
PositionLimitChecker.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.monitoring.alert_manager import AlertLevel, AlertManager
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class DriftGateResult:
    """Result from drift gate check."""

    approved: bool
    scale: float
    is_drifting: bool
    reason: str


class DriftGate:
    """Risk layer that scales position sizes when calibration drift is detected."""

    def __init__(
        self,
        detector: CalibrationDriftDetector,
        alert_manager: AlertManager | None = None,
    ) -> None:
        self._detector = detector
        self._alert_manager = alert_manager
        self._alerted = False

    def check(self, signal: Signal) -> DriftGateResult:
        if not self._detector.is_drifting:
            self._alerted = False
            return DriftGateResult(
                approved=True,
                scale=1.0,
                is_drifting=False,
                reason="no_drift",
            )

        if not self._alerted and self._alert_manager:
            self._alert_manager.alert(
                AlertLevel.WARNING,
                "Calibration Drift",
                f"ADWIN detected calibration drift after "
                f"{self._detector._n_updates} settlements — "
                f"scaling positions to {self._detector.scale_factor:.0%}",
            )
            self._alerted = True

        return DriftGateResult(
            approved=True,
            scale=self._detector.scale_factor,
            is_drifting=True,
            reason="drift_detected_scaling_applied",
        )
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/risk/test_drift_gate.py -v -o "addopts="`
Expected: All passed

**Step 5: Commit**

```bash
git add src/sibyl/risk/drift_gate.py tests/unit/risk/test_drift_gate.py
git commit -m "Add DriftGate risk layer for calibration drift scaling"
```

---

## Task 6: RiskManager Integration

**Files:**
- Modify: `src/sibyl/risk/risk_manager.py:47-62` (RiskManagerConfig — add field)
- Modify: `src/sibyl/risk/risk_manager.py:97-131` (RiskManager.__init__ — accept drift_gate)
- Modify: `src/sibyl/risk/risk_manager.py:160-224` (check_signal — add drift gate layer)
- Modify: `tests/unit/risk/test_risk_manager.py` (add drift gate tests)

**Step 1: Write failing tests**

Append to `tests/unit/risk/test_risk_manager.py`. These tests exercise the new drift gate layer within the full risk manager:

```python
# --- Add these imports at the top of the file ---
from unittest.mock import MagicMock
from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.risk.drift_gate import DriftGate

# --- Add this new test class ---
class TestDriftGateLayer:
    """Drift gate scales signal quantity when drift is active."""

    def test_no_drift_passes_full_quantity(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        rm = RiskManager(
            bankroll_cents=100_000,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 10

    def test_drift_active_scales_quantity(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        rm = RiskManager(
            bankroll_cents=100_000,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 5  # 10 * 0.5

    def test_drift_gate_disabled_via_config(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        config = RiskManagerConfig(enforce_drift_gate=False)
        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 10  # no scaling — gate disabled

    def test_no_drift_gate_provided_is_fine(self):
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        result = rm.check_signal(_signal(), features=_healthy_features(), positions=[])
        assert result.approved  # works without drift gate (backward-compatible)
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/risk/test_risk_manager.py::TestDriftGateLayer -v -o "addopts="`
Expected: FAIL — `TypeError: RiskManager.__init__() got an unexpected keyword argument 'drift_gate'`

**Step 3: Modify RiskManager**

In `src/sibyl/risk/risk_manager.py`:

a) Add `enforce_drift_gate` to `RiskManagerConfig` (after line 61):
```python
    enforce_drift_gate: bool = True
```

b) Add imports at top of file:
```python
from sibyl.risk.drift_gate import DriftGate, DriftGateResult
```

c) Add `drift_gate` parameter to `RiskManager.__init__` (after `feature_groups` param):
```python
    drift_gate: DriftGate | None = None,
```

And store it:
```python
    self._drift_gate = drift_gate
```

d) Add drift gate check in `check_signal()`, between kill switch (line ~195) and position limits (line ~197). Insert:

```python
        # Drift gate: scale quantity if calibration drift detected
        if self.config.enforce_drift_gate and self._drift_gate is not None:
            drift_result = self._drift_gate.check(signal)
            if drift_result.is_drifting:
                working_signal = copy.copy(signal)
                working_signal.quantity = max(1, int(working_signal.quantity * drift_result.scale))
```

Note: the `working_signal = copy.copy(signal)` line may already exist before position limits — check the exact code flow and ensure the copy happens before this scaling, not after. The drift scaling must happen on `working_signal` before it reaches position limits.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/risk/test_risk_manager.py -v -o "addopts="`
Expected: All passed (both old and new tests)

**Step 5: Commit**

```bash
git add src/sibyl/risk/risk_manager.py tests/unit/risk/test_risk_manager.py
git commit -m "Integrate DriftGate into RiskManager layer chain"
```

---

## Task 7: LiveTrader Integration

**Files:**
- Modify: `src/sibyl/execution/live_trader.py:76-109` (__init__ — accept settlement_bus)
- Modify: `src/sibyl/execution/live_trader.py:589-648` (_settle_expired — publish events)
- Modify: `src/sibyl/execution/live_trader.py:152-196` (stop — save learning state)
- Modify: `tests/unit/execution/test_live_trader.py` (add settlement bus tests)

**Step 1: Write failing tests**

Add to `tests/unit/execution/test_live_trader.py`. Use the existing `_make_trader` factory pattern in that file. The test needs to verify that settlement events are published to the bus:

```python
# --- Add these imports ---
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent

# --- Add test class ---
class TestSettlementBusIntegration:
    """SettlementBus receives events when contracts settle."""

    @pytest.mark.anyio
    async def test_settlement_publishes_event(self):
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())

        trader, mocks = _make_trader(
            contract_ids=["TEST-01"],
            settlement_bus=bus,
        )
        # Simulate a settlement
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = ["TEST-01"]
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        assert received[0].contract_id == "TEST-01"
        assert received[0].predicted_prob == 0.65
        assert received[0].outcome is True

    @pytest.mark.anyio
    async def test_no_bus_does_not_raise(self):
        trader, mocks = _make_trader(contract_ids=["TEST-01"])
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65, "confidence": 0.8, "side": "YES",
            "price_cents": 50, "edge_cents": 5, "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = ["TEST-01"]
        mocks["pnl_tracker"].settle_contract.return_value = 500
        trader._settle_expired()  # should not raise
```

**Step 2: Run to verify they fail**

Run: `uv run pytest tests/unit/execution/test_live_trader.py::TestSettlementBusIntegration -v -o "addopts="`
Expected: FAIL — `_make_trader() got unexpected keyword argument 'settlement_bus'` or similar

**Step 3: Modify LiveTrader**

a) Add import at top of `live_trader.py`:
```python
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
```

b) Add `settlement_bus` parameter to `__init__` (after `signal_registry` param at line 89):
```python
    settlement_bus: SettlementBus | None = None,
```

Store it:
```python
    self._settlement_bus = settlement_bus
```

c) In `_settle_expired()`, after the `trade_logger.log_settlement(...)` block (around line 632), add:
```python
            if self._settlement_bus:
                from datetime import datetime, UTC
                self._settlement_bus.publish(
                    SettlementEvent(
                        contract_id=contract_id,
                        predicted_prob=sig_data.get("model_prob", 0.5),
                        outcome=favorable,
                        realized_pnl_cents=pnl,
                        side=sig_data.get("side", ""),
                        domain=self._config.domain if hasattr(self._config, "domain") else "",
                        settled_at=datetime.now(UTC),
                    )
                )
```

d) Update `_make_trader` in the test file to accept and pass `settlement_bus`:
```python
def _make_trader(..., settlement_bus=None) -> tuple[LiveTrader, dict]:
    ...
    trader = LiveTrader(..., settlement_bus=settlement_bus)
    ...
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/execution/test_live_trader.py -v -o "addopts="`
Expected: All passed (both old and new)

**Step 5: Commit**

```bash
git add src/sibyl/execution/live_trader.py tests/unit/execution/test_live_trader.py
git commit -m "Wire SettlementBus into LiveTrader settlement flow"
```

---

## Task 8: Domain Model Integration (Calibration in Predict Paths)

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py:53-71,163-217` (add calibration_tracker)
- Modify: `src/sibyl/domains/nfl/model.py` (add calibration_tracker)
- Modify: `src/sibyl/domains/mlb/model.py` (add calibration_tracker)
- Modify: `src/sibyl/domains/nhl/model.py` (add calibration_tracker)
- Modify: `src/sibyl/domains/economics/model.py` (add calibration_tracker)

All 5 domains get the same pattern: accept an optional `calibration_tracker` and call `adjusted_prob()` after their existing probability computation.

**Step 1: Write failing tests for crypto model**

Add to `tests/unit/domains/crypto/test_model.py` (or the equivalent test file). Use a mock calibration tracker:

```python
from unittest.mock import MagicMock
from sibyl.learning.calibration import BayesianCalibrationTracker

class TestCalibrationIntegration:
    def test_predict_uses_calibration_tracker_when_set(self):
        model = CryptoPredictionModel(model_dir="models/crypto_v6")
        model.load()
        tracker = MagicMock(spec=BayesianCalibrationTracker)
        tracker.adjusted_prob.return_value = 0.70
        model.calibration_tracker = tracker

        # The model should call tracker.adjusted_prob() during prediction
        # and use its return value
        # (exact test depends on the model's predict interface)
        ...

    def test_predict_works_without_calibration_tracker(self):
        model = CryptoPredictionModel(model_dir="models/crypto_v6")
        model.load()
        # No tracker set — should work exactly as before
        ...
```

Note: The exact test structure depends on how the domain model's `predict()` is currently tested. Match the existing test pattern. The key assertion is: when `calibration_tracker` is set, `adjusted_prob()` is called with the post-Platt probability.

**Step 2: Modify crypto model**

In `src/sibyl/domains/crypto/model.py`:

a) Add attribute in `__init__` (after `self._platt` at line 71):
```python
    self.calibration_tracker: BayesianCalibrationTracker | None = None
```

b) In `_predict_ml()`, after Platt calibration (line 207) and before contract_type inversion (line 209), add:
```python
    if self.calibration_tracker is not None:
        prob = self.calibration_tracker.adjusted_prob(prob)
```

The chain becomes: raw XGBoost → Platt → Bayesian adjustment → contract_type inversion → clamp.

**Step 3: Apply same pattern to NFL, MLB, NHL, Economics models**

Each domain model gets:
- `self.calibration_tracker: BayesianCalibrationTracker | None = None` in `__init__`
- `if self.calibration_tracker is not None: prob = self.calibration_tracker.adjusted_prob(prob)` after their probability computation, before final clamping

For NFL (`domains/nfl/model.py`): insert after `prob = self._contract_probability(...)` at line ~190.
For MLB, NHL: find the equivalent probability computation line and insert after it.
For Economics: find where the prediction probability is computed and insert after it.

**Step 4: Run all domain tests**

Run: `uv run pytest tests/unit/domains/ -v -o "addopts="`
Expected: All passed

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/model.py src/sibyl/domains/nfl/model.py \
        src/sibyl/domains/mlb/model.py src/sibyl/domains/nhl/model.py \
        src/sibyl/domains/economics/model.py \
        tests/unit/domains/
git commit -m "Add optional Bayesian calibration to all domain models"
```

---

## Task 9: Full Test Suite Verification

**Step 1: Run entire test suite**

Run: `uv run pytest tests/ -o "addopts=" -q`
Expected: All tests pass (should be ~1700+ including new tests)

**Step 2: Verify new test count**

Run: `uv run pytest tests/unit/learning/ tests/unit/risk/test_drift_gate.py -v -o "addopts=" --co -q`
Expected: Lists all new tests (should be ~30-35 new tests across 4 files)

**Step 3: Final commit if any fixes were needed**

```bash
git add -A
git commit -m "Fix integration issues from full test suite run"
```

---

## Task 10: Update Memory and Docs

**Step 1: Update MEMORY.md**

Update the Sibyl section with new module info:
- Add `learning/` to key modules list
- Update test count
- Note River dependency
- Note B1 status as complete

**Step 2: Update research registry**

Mark `drift-detection` and `beta-calibration` research items as "implemented" in the research registry if one exists at `src/sibyl/research/registry.json`.

**Step 3: Commit**

```bash
git add -A
git commit -m "Update docs and memory for B1 completion"
```
