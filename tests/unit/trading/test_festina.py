"""Unit tests for Festina conviction composite (ADR-002)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.trading.festina import (
    DEFAULT_WEIGHTS,
    ConvictionComposite,
    ConvictionScore,
    FestinaConfig,
    SignalValue,
    verdict_from_score,
)

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def make_signal(
    magnitude: float,
    *,
    source: str = "test",
    decay: float = 1.0,
    acceleration: float = 0.0,
    observed_at: datetime | None = None,
) -> SignalValue:
    return SignalValue(
        magnitude=magnitude,
        decay=decay,
        acceleration=acceleration,
        source=source,
        observed_at=observed_at or NOW,
    )


# ---------- SignalValue ----------


class TestSignalValue:
    def test_effective_is_magnitude_times_decay(self):
        s = make_signal(0.8, decay=0.5)
        assert s.effective == pytest.approx(0.4)

    def test_decay_from_age_fresh_reading(self):
        d = SignalValue.decay_from_age(NOW, half_life_days=7.0, now=NOW)
        assert d == pytest.approx(1.0)

    def test_decay_from_age_at_half_life(self):
        observed = NOW - timedelta(days=7)
        d = SignalValue.decay_from_age(observed, half_life_days=7.0, now=NOW)
        assert d == pytest.approx(0.5, abs=1e-9)

    def test_decay_from_age_two_half_lives(self):
        observed = NOW - timedelta(days=14)
        d = SignalValue.decay_from_age(observed, half_life_days=7.0, now=NOW)
        assert d == pytest.approx(0.25, abs=1e-9)

    def test_decay_from_age_future_timestamp_treated_as_fresh(self):
        future = NOW + timedelta(hours=1)
        d = SignalValue.decay_from_age(future, half_life_days=7.0, now=NOW)
        assert d == 1.0

    def test_decay_from_age_rejects_nonpositive_half_life(self):
        with pytest.raises(ValueError, match="half_life_days"):
            SignalValue.decay_from_age(NOW, half_life_days=0.0, now=NOW)

    def test_decay_from_age_rejects_naive_observed_at(self):
        naive = datetime(2026, 4, 18, 12, 0, 0)
        with pytest.raises(ValueError, match="timezone-aware"):
            SignalValue.decay_from_age(naive, half_life_days=7.0, now=NOW)

    def test_rejects_nan_magnitude(self):
        with pytest.raises(ValueError, match="magnitude"):
            SignalValue(
                magnitude=float("nan"),
                decay=1.0,
                acceleration=0.0,
                source="test",
                observed_at=NOW,
            )

    def test_rejects_inf_magnitude(self):
        with pytest.raises(ValueError, match="magnitude"):
            SignalValue(
                magnitude=float("inf"),
                decay=1.0,
                acceleration=0.0,
                source="test",
                observed_at=NOW,
            )

    def test_rejects_nan_acceleration(self):
        with pytest.raises(ValueError, match="acceleration"):
            SignalValue(
                magnitude=0.5,
                decay=1.0,
                acceleration=float("nan"),
                source="test",
                observed_at=NOW,
            )

    def test_rejects_decay_above_one(self):
        with pytest.raises(ValueError, match=r"decay must be in \[0, 1\]"):
            SignalValue(
                magnitude=0.5,
                decay=1.5,
                acceleration=0.0,
                source="test",
                observed_at=NOW,
            )

    def test_rejects_negative_decay(self):
        with pytest.raises(ValueError, match=r"decay must be in \[0, 1\]"):
            SignalValue(
                magnitude=0.5,
                decay=-0.1,
                acceleration=0.0,
                source="test",
                observed_at=NOW,
            )

    def test_rejects_naive_observed_at(self):
        with pytest.raises(ValueError, match="timezone-aware"):
            SignalValue(
                magnitude=0.5,
                decay=1.0,
                acceleration=0.0,
                source="test",
                observed_at=datetime(2026, 4, 18, 12, 0, 0),
            )


# ---------- FestinaConfig ----------


class TestFestinaConfig:
    def test_defaults_are_usable(self):
        cfg = FestinaConfig()
        assert cfg.missing_source_policy == "redistribute"
        assert cfg.min_sources == 3
        assert cfg.decay_halflife_days == 7.0
        assert set(cfg.weights) == set(DEFAULT_WEIGHTS)

    def test_rejects_bad_missing_policy(self):
        with pytest.raises(ValueError, match="missing_source_policy"):
            FestinaConfig(missing_source_policy="drop")

    def test_rejects_zero_min_sources(self):
        with pytest.raises(ValueError, match="min_sources"):
            FestinaConfig(min_sources=0)

    def test_rejects_nonpositive_half_life(self):
        with pytest.raises(ValueError, match="decay_halflife_days"):
            FestinaConfig(decay_halflife_days=0)

    def test_rejects_empty_weights(self):
        with pytest.raises(ValueError, match="weights must not be empty"):
            FestinaConfig(weights={})

    def test_rejects_negative_weight(self):
        with pytest.raises(ValueError, match="negative"):
            FestinaConfig(weights={"a": 1.0, "b": -0.1})

    def test_rejects_zero_sum_weights(self):
        with pytest.raises(ValueError, match="positive sum"):
            FestinaConfig(weights={"a": 0.0, "b": 0.0})

    def test_rejects_min_sources_above_n_weights(self):
        # Silent empty-result trap: min_sources > len(weights) makes score()
        # always return {}. Caught at config time instead of at runtime.
        with pytest.raises(ValueError, match="cannot exceed"):
            FestinaConfig(weights={"a": 0.5, "b": 0.5}, min_sources=3)


# ---------- ConvictionComposite ----------


class TestConvictionCompositeBasics:
    def test_default_weights_sum_to_unity_after_normalization(self):
        c = ConvictionComposite()
        assert sum(c.weights.values()) == pytest.approx(1.0)

    def test_default_weights_classmethod_returns_copy(self):
        w1 = ConvictionComposite.default_weights()
        w1["equities_v7"] = 999.0
        w2 = ConvictionComposite.default_weights()
        assert w2["equities_v7"] != 999.0

    def test_weights_property_sums_to_unity(self):
        c = ConvictionComposite(FestinaConfig(weights={"a": 3, "b": 1}, min_sources=1))
        assert sum(c.weights.values()) == pytest.approx(1.0)
        assert c.weights["a"] == pytest.approx(0.75)
        assert c.weights["b"] == pytest.approx(0.25)


class TestConvictionCompositeScore:
    def _full_sources(self, ticker: str, magnitude: float) -> dict[str, dict[str, SignalValue]]:
        """Every default source produces the same magnitude for `ticker`."""
        return {
            source: {ticker: make_signal(magnitude, source=source)} for source in DEFAULT_WEIGHTS
        }

    def test_single_ticker_all_sources_agree(self):
        c = ConvictionComposite()
        scores = c.score(self._full_sources("AAPL", 0.5), now=NOW)
        assert "AAPL" in scores
        s = scores["AAPL"]
        assert s.composite == pytest.approx(0.5)
        assert s.n_sources == len(DEFAULT_WEIGHTS)
        assert s.missing_sources == ()
        assert s.timestamp == NOW

    def test_by_source_contributions_sum_to_composite(self):
        c = ConvictionComposite()
        scores = c.score(self._full_sources("MSFT", 0.3), now=NOW)
        s = scores["MSFT"]
        assert sum(s.by_source.values()) == pytest.approx(s.composite)

    def test_dropped_below_min_sources(self):
        c = ConvictionComposite(FestinaConfig(min_sources=3))
        # Only 2 sources present -> dropped.
        sources = {
            "equities_v7": {"AAPL": make_signal(0.5)},
            "dark_pool": {"AAPL": make_signal(0.5)},
        }
        scores = c.score(sources, now=NOW)
        assert scores == {}

    def test_acceleration_blends_through(self):
        c = ConvictionComposite()
        sources = {
            source: {"AAPL": make_signal(0.5, source=source, acceleration=2.0)}
            for source in DEFAULT_WEIGHTS
        }
        scores = c.score(sources, now=NOW)
        assert scores["AAPL"].acceleration == pytest.approx(2.0)

    def test_unknown_sources_are_ignored(self, caplog):
        import logging

        c = ConvictionComposite()
        sources = self._full_sources("AAPL", 0.5)
        sources["bogus_source"] = {"AAPL": make_signal(999.0, source="bogus_source")}
        with caplog.at_level(logging.WARNING):
            scores = c.score(sources, now=NOW)
        assert scores["AAPL"].composite == pytest.approx(0.5)  # bogus ignored
        assert any("bogus_source" in rec.message for rec in caplog.records)

    def test_decay_reduces_contribution(self):
        c = ConvictionComposite(FestinaConfig(min_sources=1, weights={"a": 1.0}))
        sources = {"a": {"T": make_signal(1.0, source="a", decay=0.25)}}
        scores = c.score(sources, now=NOW)
        assert scores["T"].composite == pytest.approx(0.25)


class TestMissingSourcePolicy:
    def _partial(self, ticker: str, present: tuple[str, ...]) -> dict[str, dict[str, SignalValue]]:
        return {source: {ticker: make_signal(0.5, source=source)} for source in present}

    def test_redistribute_preserves_magnitude_level(self):
        c = ConvictionComposite(
            FestinaConfig(
                weights={"a": 0.5, "b": 0.3, "c": 0.2},
                missing_source_policy="redistribute",
                min_sources=1,
            )
        )
        scores = c.score(self._partial("T", ("a", "c")), now=NOW)
        # Both present signals have magnitude=0.5; after redistribution composite
        # stays at 0.5 (redistribution is exactly for this property).
        assert scores["T"].composite == pytest.approx(0.5)
        assert scores["T"].missing_sources == ("b",)

    def test_neutral_compresses_missing_sources(self):
        c = ConvictionComposite(
            FestinaConfig(
                weights={"a": 0.5, "b": 0.3, "c": 0.2},
                missing_source_policy="neutral",
                min_sources=1,
            )
        )
        scores = c.score(self._partial("T", ("a", "c")), now=NOW)
        # No redistribution: composite = 0.5*0.5 + 0.2*0.5 = 0.35.
        assert scores["T"].composite == pytest.approx(0.35)


# ---------- verdict_from_score ----------


def _score(composite: float, acceleration: float = 0.0) -> ConvictionScore:
    return ConvictionScore(
        ticker="T",
        composite=composite,
        by_source={},
        acceleration=acceleration,
        missing_sources=(),
        n_sources=3,
        timestamp=NOW,
    )


class TestVerdict:
    def test_strong_positive_is_hold(self):
        assert verdict_from_score(_score(0.5)) == "HOLD"

    def test_moderate_positive_is_watch(self):
        assert verdict_from_score(_score(0.05)) == "WATCH"

    def test_moderate_negative_is_trim(self):
        assert verdict_from_score(_score(-0.15)) == "TRIM"

    def test_deeply_negative_is_exit(self):
        assert verdict_from_score(_score(-0.5)) == "EXIT"

    def test_strong_downward_acceleration_drops_tier(self):
        # HOLD-grade composite, strongly negative acceleration -> WATCH.
        assert verdict_from_score(_score(0.5, acceleration=-1.5)) == "WATCH"

    def test_strong_upward_acceleration_raises_tier(self):
        # EXIT-grade composite, strongly positive acceleration -> TRIM.
        assert verdict_from_score(_score(-0.5, acceleration=1.5)) == "TRIM"

    def test_mild_acceleration_does_not_shift_tier(self):
        # Acceleration in [-1, 1] does not shift.
        assert verdict_from_score(_score(0.5, acceleration=0.9)) == "HOLD"
        assert verdict_from_score(_score(0.5, acceleration=-0.9)) == "HOLD"

    def test_exit_with_negative_acceleration_stays_exit(self):
        # Already at floor, cannot drop further.
        assert verdict_from_score(_score(-0.5, acceleration=-1.5)) == "EXIT"

    def test_hold_with_positive_acceleration_stays_hold(self):
        # Already at ceiling, cannot rise further.
        assert verdict_from_score(_score(0.5, acceleration=1.5)) == "HOLD"


class TestConvictionScoreSerialization:
    def test_to_dict_round_trips_through_json(self):
        import json

        s = ConvictionScore(
            ticker="AAPL",
            composite=0.42,
            by_source={"equities_v7": 0.3, "dark_pool": 0.12},
            acceleration=0.8,
            missing_sources=("insider", "fundamentals"),
            n_sources=5,
            timestamp=NOW,
        )
        d = s.to_dict()
        payload = json.dumps(d)
        back = json.loads(payload)
        assert back["ticker"] == "AAPL"
        assert back["composite"] == pytest.approx(0.42)
        assert back["missing_sources"] == ["fundamentals", "insider"] or back[
            "missing_sources"
        ] == ["insider", "fundamentals"]
        assert back["n_sources"] == 5
        # ISO 8601 string, parseable back to the same instant.
        assert datetime.fromisoformat(back["timestamp"]) == NOW

    def test_to_dict_copies_by_source(self):
        s = ConvictionScore(
            ticker="T",
            composite=0.1,
            by_source={"a": 0.1},
            acceleration=0.0,
            missing_sources=(),
            n_sources=1,
            timestamp=NOW,
        )
        d = s.to_dict()
        d["by_source"]["a"] = 999.0
        assert s.by_source["a"] == pytest.approx(0.1)
