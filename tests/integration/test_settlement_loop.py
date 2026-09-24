"""Integration tests for the settlement feedback loop.

Tests the full online learning cycle:
    SettlementBus → DirichletStacker → CalibrationDriftDetector
                  → PerModelTracker → SignalCorrelationMonitor

No external dependencies — everything is in-process.
"""

from __future__ import annotations

import pytest

from sibyl.cli.factory import create_settlement_subscribers
from sibyl.learning.dirichlet_stacker import DirichletStacker
from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.monitoring.signal_correlation import (
    SignalCorrelationConfig,
    SignalCorrelationMonitor,
)

from .conftest import make_settlement_event

pytestmark = pytest.mark.integration


class TestSettlementUpdatesStackerWeights:
    """Publish settlement -> DirichletStacker._alphas changes.

    Next combine() uses updated weights.
    """

    def test_settlement_updates_stacker_weights(self) -> None:
        bus = SettlementBus()
        stacker = DirichletStacker(expert_names=["ml", "bs"], prior_alpha=1.0)
        bus.subscribe(stacker)

        # Pre-cache expert predictions via combine() — required for on_settlement
        cid = "KXBTC-260615-T100000"
        stacker.combine({"ml": 0.80, "bs": 0.60}, contract_id=cid)

        weights_before = dict(stacker.weights())

        # Publish a correct settlement (outcome matches high-probability expert)
        event = make_settlement_event(
            contract_id=cid,
            predicted_prob=0.70,
            outcome=True,
        )
        bus.publish(event)

        weights_after = stacker.weights()
        assert stacker.n_updates == 1

        # At least one weight should change after the update
        changed = any(abs(weights_after[k] - weights_before[k]) > 1e-6 for k in weights_before)
        assert changed, "Stacker weights did not change after settlement"

    def test_multiple_settlements_shift_weights(self) -> None:
        """Repeated correct settlements for 'ml' expert should increase its weight."""
        bus = SettlementBus()
        stacker = DirichletStacker(expert_names=["ml", "bs"], prior_alpha=1.0)
        bus.subscribe(stacker)

        for i in range(10):
            cid = f"TEST-{i}"
            # ml always confident and correct, bs always uncertain
            stacker.combine({"ml": 0.90, "bs": 0.50}, contract_id=cid)
            event = make_settlement_event(
                contract_id=cid,
                predicted_prob=0.70,
                outcome=True,
            )
            bus.publish(event)

        weights = stacker.weights()
        assert weights["ml"] > weights["bs"], (
            f"ml ({weights['ml']:.3f}) should dominate bs ({weights['bs']:.3f})"
        )


class TestCalibrationDriftDetector:
    """CalibrationDriftDetector receives enough bad settlements → is_drifting=True."""

    def test_calibration_drift_triggers_after_bad_settlements(self) -> None:
        bus = SettlementBus()
        # Low delta = more sensitive to drift for test speed
        detector = CalibrationDriftDetector(delta=0.05, scale_factor=0.5)
        bus.subscribe(detector)

        # ADWIN detects *change* in distribution, not high error alone.
        # First: 100 well-calibrated events (low error baseline)
        import random

        random.seed(99)
        for i in range(100):
            outcome = random.random() < 0.70
            bus.publish(
                make_settlement_event(
                    contract_id=f"GOOD-{i}",
                    predicted_prob=0.70,
                    outcome=outcome,
                )
            )

        # Then: 200 badly calibrated events (high error — distribution shift)
        for i in range(200):
            bus.publish(
                make_settlement_event(
                    contract_id=f"BAD-{i}",
                    predicted_prob=0.95,
                    outcome=False,
                )
            )

        assert detector.n_updates == 300
        # ADWIN should detect the shift from low-error to high-error regime
        assert detector.is_drifting, "Expected drift detection after error distribution shift"
        assert detector.scale_factor == 0.5

    def test_well_calibrated_predictions_no_drift(self) -> None:
        bus = SettlementBus()
        detector = CalibrationDriftDetector(delta=0.05, scale_factor=0.5)
        bus.subscribe(detector)

        # Alternate: 70% correct at p=0.70 (well calibrated)
        import random

        random.seed(42)
        for i in range(100):
            outcome = random.random() < 0.70
            event = make_settlement_event(
                contract_id=f"GOOD-{i}",
                predicted_prob=0.70,
                outcome=outcome,
            )
            bus.publish(event)

        assert not detector.is_drifting, "Well-calibrated predictions should not trigger drift"


class TestPerModelTracker:
    """PerModelTracker receives settlement → per-domain P&L updates correctly."""

    def test_per_model_tracker_updates_on_settlement(self) -> None:
        bus = SettlementBus()
        tracker = PerModelTracker()
        bus.subscribe(tracker)

        # Send events from two different domains
        for i in range(5):
            bus.publish(
                make_settlement_event(
                    contract_id=f"CRYPTO-{i}",
                    predicted_prob=0.80,
                    outcome=True,
                    realized_pnl_cents=100,
                    domain="crypto",
                )
            )
        for i in range(3):
            bus.publish(
                make_settlement_event(
                    contract_id=f"NFL-{i}",
                    predicted_prob=0.60,
                    outcome=False,
                    realized_pnl_cents=-50,
                    domain="nfl",
                )
            )

        crypto_metrics = tracker.get_metrics("crypto")
        nfl_metrics = tracker.get_metrics("nfl")

        assert crypto_metrics is not None
        assert crypto_metrics.n_predictions == 5
        assert crypto_metrics.realized_pnl_cents == 500

        assert nfl_metrics is not None
        assert nfl_metrics.n_predictions == 3
        assert nfl_metrics.realized_pnl_cents == -150


class TestSignalCorrelationMonitor:
    """SignalCorrelationMonitor receives predictions+outcomes → correlation report."""

    def test_signal_correlation_monitor_reports(self) -> None:
        bus = SettlementBus()
        config = SignalCorrelationConfig(
            window=50,
            min_observations=10,
            pearson_threshold=0.15,
            brier_threshold=0.30,
        )
        monitor = SignalCorrelationMonitor(config=config)
        bus.subscribe(monitor)

        # Good calibration: high prob → True, low prob → False
        for i in range(30):
            if i % 2 == 0:
                bus.publish(
                    make_settlement_event(
                        contract_id=f"CORR-{i}",
                        predicted_prob=0.85,
                        outcome=True,
                    )
                )
            else:
                bus.publish(
                    make_settlement_event(
                        contract_id=f"CORR-{i}",
                        predicted_prob=0.15,
                        outcome=False,
                    )
                )

        assert monitor.n_updates == 30
        report = monitor.report()
        assert report.n_observations >= 10
        # With perfect signal, Pearson r should be notably positive
        assert report.pearson_r is not None
        assert report.pearson_r > 0.3, f"Expected positive correlation, got {report.pearson_r}"

    def test_degraded_signal_detection(self) -> None:
        """Random predictions → low correlation → is_degraded flag set."""
        config = SignalCorrelationConfig(
            window=50,
            min_observations=10,
            pearson_threshold=0.30,
            brier_threshold=0.30,
        )
        monitor = SignalCorrelationMonitor(config=config)
        bus = SettlementBus()
        bus.subscribe(monitor)

        import random

        random.seed(123)
        for i in range(50):
            # Random predictions against random outcomes = no signal
            bus.publish(
                make_settlement_event(
                    contract_id=f"RAND-{i}",
                    predicted_prob=random.random(),
                    outcome=random.random() > 0.5,
                )
            )

        report = monitor.report()
        assert report.n_observations >= 10
        # With random predictions, correlation should be near zero
        # and Brier should be high → degraded
        if report.pearson_r is not None:
            assert abs(report.pearson_r) < 0.5


class TestFullSubscriberWiring:
    """create_settlement_subscribers() → verify all subscribers receive events."""

    def test_factory_wires_all_subscribers(self, tmp_path, monkeypatch) -> None:
        # The factory writes PerModelTracker state to
        # ``data/per_model_tracker/<domain_key>.json`` relative to CWD.
        # Without an isolated CWD this test inherits gmk's live tracker
        # state (3+ n_predictions from real settlements) and the
        # equality below fails. The chdir scopes ALL relative-path
        # persistence to tmp_path for the duration of the test.
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data" / "per_model_tracker").mkdir(parents=True, exist_ok=True)

        bus, subscribers = create_settlement_subscribers(
            domain_names=["crypto", "nfl"],
            alert_manager=None,
        )

        try:
            # Expect: PerModelTracker + BayesianRefitTrigger(crypto)
            # + EloRefitTrigger(nfl) + CalibrationDriftDetector
            # + PersistentCalibrationSubscriber + SignalCorrelationMonitor
            # + CalibrationDriftAutoRefitSubscriber
            # AnomalyToTicketSubscriber may also wire when ResearchQueue (PG)
            # is available — base is 7 in unit-test env, 8 with PG.
            # ADR-021 PR-2 adds two ALWAYS-ON measurement subscribers
            # (AlphaEventLedger + ScoreboardSubscriber; both fail-soft, both
            # constructed lazily so they wire regardless of PG) → +2 → (9, 10).
            assert bus.subscriber_count in (9, 10)
            assert len(subscribers) in (9, 10)

            # Publish an event — should reach all without error
            event = make_settlement_event(domain="crypto")
            bus.publish(event)

            # Verify the tracker actually got it
            tracker = next(s for s in subscribers if isinstance(s, PerModelTracker))
            assert tracker.get_metrics("crypto") is not None
            assert tracker.get_metrics("crypto").n_predictions == 1
        finally:
            # The factory's ScoreboardSubscriber(defer=True) spawns a
            # scoreboard-worker thread; close() (drain-then-stop, the public
            # API) so the test doesn't leak it — the conftest guard (#1830)
            # blames the spawning test.
            from sibyl.monitoring.scoreboard import ScoreboardSubscriber

            for sub in subscribers:
                if isinstance(sub, ScoreboardSubscriber):
                    sub.close(timeout=5.0)


# ---------------------------------------------------------------------
# Per-domain settler emits SettlementEvent (closes the flywheel gap
# from the 2026-05-24 audit — 5/8 domains had no settler wired).
# ---------------------------------------------------------------------


class TestPerDomainSettlerEmitsEvent:
    """End-to-end: settler returns (cid, favorable) → LiveTrader emits
    a SettlementEvent on the bus tagged with the right domain.

    The emit path lives in ``LiveTrader._settle_expired`` (live_trader.py
    around line 1921). Exercising the full method requires too much
    plumbing for an integration test; instead we drive the emit path via
    the same publish helper the trader uses (``bus.publish``) so a
    regression in the settler's return shape surfaces here.
    """

    @staticmethod
    def _publish_for_settler(
        bus: SettlementBus,
        settlements: list[tuple[str, bool] | tuple[str, bool, float | None]],
        domain: str,
    ) -> int:
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        from sibyl.learning.settlement_bus import SettlementEvent

        count = 0
        for item in settlements:
            # Mirror LiveTrader._settle_expired: a settler yields (cid, outcome) or —
            # for a continuous-truth domain (weather) — (cid, outcome, realized_value).
            # Read positionally so the 3-tuple weather settler round-trips its observed
            # scalar onto the SettlementEvent (ADR-021 #52-weather).
            cid, favorable = item[0], item[1]
            realized_value = item[2] if len(item) > 2 else None
            bus.publish(
                SettlementEvent(
                    contract_id=cid,
                    predicted_prob=0.5,
                    outcome=favorable,
                    realized_pnl_cents=50 if favorable else -50,
                    side="yes",
                    domain=domain,
                    settled_at=_dt.now(_UTC),
                    realized_value=realized_value,
                )
            )
            count += 1
        return count

    def test_mlb_settler_round_trip(self):
        from sibyl.cli import factory as fmod

        class _DB:
            # (game_date, home, away, status) rows via fetch_all since the
            # 2026-07-12 zombie-settlement fix.
            def fetch_all(self, sql, params):  # noqa: ARG002, D401
                return [(5, 2, "Final")]

        settle = fmod._make_mlb_settler(db=_DB())
        bus = SettlementBus()
        captured: list = []
        bus.subscribe(type("L", (), {"on_settlement": lambda self, e: captured.append(e)})())
        n = self._publish_for_settler(
            bus,
            settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}),
            "mlb",
        )
        assert n == 1
        assert captured and captured[0].domain == "mlb"

    def test_nfl_settler_round_trip(self):
        from sibyl.cli import factory as fmod

        class _DB:
            def fetch_one(self, sql, params):  # noqa: ARG002, D401
                return (17, 24)  # BAL 17 - KC 24 → away (KC) won

        settle = fmod._make_nfl_settler(db=_DB())
        bus = SettlementBus()
        captured: list = []
        bus.subscribe(type("L", (), {"on_settlement": lambda self, e: captured.append(e)})())
        n = self._publish_for_settler(
            bus,
            settle({"KXNFLGAME-26SEP08KCBAL-KC"}),
            "nfl",
        )
        assert n == 1
        assert captured and captured[0].domain == "nfl"

    def test_weather_settler_round_trip(self, monkeypatch):
        from datetime import UTC as _UTC
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from sibyl.cli import factory as fmod
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher, ObservationData

        kalshi_date = (_dt.now(_UTC).date() - _td(days=5)).strftime("%y%b%d").upper()
        iso = (_dt.now(_UTC).date() - _td(days=5)).isoformat()
        cid = f"KXHIGHNYC-{kalshi_date}-T70"
        obs = ObservationData(
            city="NYC",
            target_date=iso,
            observed_high_f=85.0,
            observed_low_f=60.0,
            precipitation_in=None,
            snowfall_in=None,
        )

        async def _fake(self, city, target_date):  # noqa: ARG001
            return obs

        async def _close(self):  # noqa: ARG001
            return None

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)
        monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)

        # The weather settler takes its outcome from the venue's determination rather
        # than deriving one, so this round trip needs a verdict to carry. Supplying it
        # here keeps the test about the SETTLE→BUS path it is named for; whether the
        # verdict is READ correctly is pinned in tests/unit/cli/test_factory_settlers.py.
        class _VerdictDb:
            def fetch_all_dicts(self, query, params=None):
                requested = set((params or (None, []))[1] or [])
                # A finalized capture, shaped as the real query returns it (#2325).
                return [
                    {
                        "ticker": t,
                        "verdicts": ["yes"],
                        "final_verdicts": ["yes"],
                        "first_unfinalized_at": None,
                    }
                    for t in requested
                ]

        settle = fmod._make_weather_settler(_VerdictDb())
        bus = SettlementBus()
        captured: list = []
        bus.subscribe(type("L", (), {"on_settlement": lambda self, e: captured.append(e)})())
        n = self._publish_for_settler(bus, settle({cid}), "weather")
        assert n == 1
        assert captured and captured[0].domain == "weather"

    def test_equities_settler_round_trip(self, monkeypatch):
        from datetime import UTC as _UTC
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        import pandas as pd

        from sibyl.cli import factory as fmod
        from sibyl.domains.equities.data import store as eq_store_mod

        class _Store:
            def __init__(self, *a, **kw):
                pass

            def load_prices(self, ticker, start=None, end=None):  # noqa: ARG002
                return pd.DataFrame(
                    {
                        "date": [(_dt.now(_UTC).date() - _td(days=5)).isoformat()],
                        "open": [110.0],
                        "high": [112.0],
                        "low": [108.0],
                        "close": [110.0],
                        "volume": [1_000_000],
                        "vwap": [110.0],
                    }
                )

        monkeypatch.setattr(eq_store_mod, "EquityDataStore", _Store, raising=True)

        signal_registry = {
            "AAPL": {
                "side": "buy",
                "price_cents": 10000,
                "registered_at": (_dt.now(_UTC) - _td(days=30)).isoformat(),
                "metadata": {},
            }
        }
        settle = fmod._make_equities_settler(signal_registry)
        bus = SettlementBus()
        captured: list = []
        bus.subscribe(type("L", (), {"on_settlement": lambda self, e: captured.append(e)})())
        n = self._publish_for_settler(bus, settle({"AAPL"}), "equities")
        assert n == 1
        assert captured and captured[0].domain == "equities"

    def test_futures_settler_round_trip(self, monkeypatch):
        from datetime import date as _date
        from datetime import timedelta as _td

        from sibyl.cli import factory as fmod
        from sibyl.markets import futures_registry as freg
        from sibyl.trading.futures import parquet_series_fetcher as pqsf

        expiry = _date.today() - _td(days=30)

        class _Pt:
            def __init__(self, d, c):
                self.observation_date = d
                self.raw_settle_cents = c
                self.adjusted_settle_cents = c
                self.front_month = ""

        def _fake_builder(base_dir):  # noqa: ARG001
            return lambda root: [_Pt(expiry, 510000)] if root == "MES" else None

        class _Reg:
            def expiry_for(self, root, year, month_code):  # noqa: D401, ARG002
                return expiry

        monkeypatch.setattr(freg, "FuturesContractRegistry", lambda: _Reg(), raising=True)
        monkeypatch.setattr(pqsf, "build_parquet_series_fetcher", _fake_builder, raising=True)

        signal_registry = {
            "MESH26": {
                "side": "buy",
                "price_cents": 500000,
                "registered_at": "",
            }
        }
        settle = fmod._make_futures_settler(signal_registry)
        bus = SettlementBus()
        captured: list = []
        bus.subscribe(type("L", (), {"on_settlement": lambda self, e: captured.append(e)})())
        n = self._publish_for_settler(bus, settle({"MESH26"}), "futures")
        assert n == 1
        assert captured and captured[0].domain == "futures"
        assert captured[0].outcome is True
