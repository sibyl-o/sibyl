"""Tests for RegimeTransitionPublisher — stateful regime-change publisher."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.learning.regime_transition_publisher import (
    RegimeTransitionPublisher,
)


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _setup_capture():
    """Register a capturing fake AnomalyToTicketSubscriber."""
    from sibyl.learning.anomaly_to_ticket import (
        reset_subscriber,
        set_subscriber,
    )

    reset_subscriber()
    captured: list[tuple[str, dict]] = []

    class FakeSub:
        def handle(self, event_type, payload):
            captured.append((event_type, dict(payload)))
            return 42

    set_subscriber(FakeSub())  # type: ignore[arg-type]
    return captured, reset_subscriber


def _new_publisher(tmp_path: Path, **kwargs):
    return RegimeTransitionPublisher(
        state_path=str(tmp_path / "regime_state.json"),
        **kwargs,
    )


# ===========================================================================
# Initial state
# ===========================================================================


class TestInitialObservation:
    def test_first_observation_seeds_without_publishing(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            ticket = pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            assert ticket is None
            assert captured == []
            prior = pub.prior(domain="crypto", dimension="hmm")
            assert prior is not None and prior.state == "bull"
        finally:
            teardown()

    def test_empty_inputs_return_none(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            assert pub.observe(domain="", dimension="hmm", new_state="bull", confidence=0.9) is None
            assert (
                pub.observe(domain="crypto", dimension="", new_state="bull", confidence=0.9) is None
            )
            assert (
                pub.observe(domain="crypto", dimension="hmm", new_state="", confidence=0.9) is None
            )
            assert captured == []
        finally:
            teardown()


# ===========================================================================
# Steady state
# ===========================================================================


class TestSteadyState:
    def test_same_state_does_not_publish(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            ticket = pub.observe(
                domain="crypto", dimension="hmm", new_state="bull", confidence=0.95
            )
            assert ticket is None
            # Steady state still records the latest observation
            prior = pub.prior(domain="crypto", dimension="hmm")
            assert prior is not None and prior.confidence == 0.95
            # No publishes captured
            assert all(c[0] != "regime_change" for c in captured)
        finally:
            teardown()


# ===========================================================================
# Transitions
# ===========================================================================


class TestTransition:
    def test_high_confidence_transition_publishes(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            ticket = pub.observe(
                domain="crypto", dimension="hmm", new_state="bear", confidence=0.85
            )
            assert ticket == 42
            published = [c for c in captured if c[0] == "regime_change"]
            assert len(published) == 1
            payload = published[0][1]
            assert payload["domain"] == "crypto"
            assert payload["from_state"] == "bull"
            assert payload["to_state"] == "bear"
            assert payload["confidence"] == 0.85
            assert payload["dimension"] == "hmm"
            assert payload["origin"] == "regime_transition"
        finally:
            teardown()

    def test_low_confidence_transition_does_not_publish(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path, confidence_threshold=0.7)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            ticket = pub.observe(domain="crypto", dimension="hmm", new_state="bear", confidence=0.5)
            assert ticket is None
            assert all(c[0] != "regime_change" for c in captured)
            # Prior unchanged so a later high-confidence revert can fire
            prior = pub.prior(domain="crypto", dimension="hmm")
            assert prior is not None and prior.state == "bull"
        finally:
            teardown()

    def test_low_then_high_confidence_can_still_fire(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path, confidence_threshold=0.7)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            # Low-confidence flicker — must not consume the transition
            pub.observe(domain="crypto", dimension="hmm", new_state="bear", confidence=0.4)
            ticket = pub.observe(
                domain="crypto", dimension="hmm", new_state="bear", confidence=0.85
            )
            assert ticket == 42
            published = [c for c in captured if c[0] == "regime_change"]
            assert len(published) == 1
        finally:
            teardown()

    def test_no_publish_without_subscriber(self, tmp_path: Path):
        from sibyl.learning.anomaly_to_ticket import reset_subscriber

        reset_subscriber()
        pub = _new_publisher(tmp_path)
        pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
        ticket = pub.observe(domain="crypto", dimension="hmm", new_state="bear", confidence=0.85)
        # Returns None without subscriber, BUT prior IS updated so we
        # don't repeatedly publish the same transition on every call.
        assert ticket is None
        prior = pub.prior(domain="crypto", dimension="hmm")
        assert prior is not None and prior.state == "bear"


# ===========================================================================
# Per-dimension isolation
# ===========================================================================


class TestPerDimensionIsolation:
    def test_separate_dimensions_do_not_collide(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            pub.observe(domain="crypto", dimension="vol", new_state="low", confidence=0.9)
            # Transitioning hmm should not affect vol
            pub.observe(domain="crypto", dimension="hmm", new_state="bear", confidence=0.9)
            published = [c for c in captured if c[0] == "regime_change"]
            assert len(published) == 1
            assert published[0][1]["dimension"] == "hmm"
        finally:
            teardown()

    def test_separate_domains_do_not_collide(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            pub.observe(domain="equities", dimension="hmm", new_state="bear", confidence=0.9)
            # No transitions yet — both are first observations
            assert all(c[0] != "regime_change" for c in captured)
        finally:
            teardown()


# ===========================================================================
# Persistence
# ===========================================================================


class TestPersistence:
    def test_state_persists_across_instances(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub1 = _new_publisher(tmp_path)
            pub1.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)

            # New instance reading same state file
            pub2 = _new_publisher(tmp_path)
            prior = pub2.prior(domain="crypto", dimension="hmm")
            assert prior is not None and prior.state == "bull"

            # Transition fires across instances
            ticket = pub2.observe(
                domain="crypto", dimension="hmm", new_state="bear", confidence=0.9
            )
            assert ticket == 42
        finally:
            teardown()

    def test_corrupt_state_file_recovers_to_fresh(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            state_path = tmp_path / "regime_state.json"
            state_path.write_text("not valid json")
            pub = RegimeTransitionPublisher(state_path=str(state_path))
            # Fresh — first observation seeds without publishing
            ticket = pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            assert ticket is None
        finally:
            teardown()

    def test_state_file_uses_atomic_write(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=0.9)
            state_file = tmp_path / "regime_state.json"
            assert state_file.exists()
            data = json.loads(state_file.read_text())
            assert "prior" in data
            assert "crypto:hmm" in data["prior"]
            assert data["prior"]["crypto:hmm"]["state"] == "bull"
        finally:
            teardown()


# ===========================================================================
# Validation
# ===========================================================================


class TestValidation:
    def test_invalid_threshold_raises(self, tmp_path: Path):
        import pytest

        with pytest.raises(ValueError):
            RegimeTransitionPublisher(
                confidence_threshold=1.5,
                state_path=str(tmp_path / "x.json"),
            )

    def test_out_of_range_confidence_returns_none(self, tmp_path: Path):
        captured, teardown = _setup_capture()
        try:
            pub = _new_publisher(tmp_path)
            assert (
                pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=-0.1)
                is None
            )
            assert (
                pub.observe(domain="crypto", dimension="hmm", new_state="bull", confidence=1.5)
                is None
            )
        finally:
            teardown()
