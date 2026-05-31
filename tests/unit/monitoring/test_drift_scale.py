"""Tests for the PSI → Kelly-de-leverage mapping (roadmap B2)."""

from __future__ import annotations

import math

from sibyl.monitoring.drift_scale import drift_scale_for, drift_scale_from_psi


class _Feat:
    def __init__(self, psi: float) -> None:
        self.psi = psi


class _Result:
    """Minimal stand-in for PSIDriftResult (only top_drifting is used)."""

    def __init__(self, psis: list[float]) -> None:
        self._psis = sorted(psis, reverse=True)

    def top_drifting(self, n: int = 5) -> list[_Feat]:
        return [_Feat(p) for p in self._psis[:n]]


class TestDriftScaleFromPsi:
    def test_none_is_floor(self) -> None:
        assert drift_scale_from_psi(None) == 1.0

    def test_no_features_is_floor(self) -> None:
        assert drift_scale_from_psi(_Result([])) == 1.0

    def test_stable_psi_is_floor(self) -> None:
        # PSI <= 0.10 ("stable") → no inflation.
        assert drift_scale_from_psi(_Result([0.05, 0.02])) == 1.0
        assert drift_scale_from_psi(_Result([0.10])) == 1.0

    def test_significant_psi_is_cap(self) -> None:
        # PSI >= 0.25 ("significant") → full inflation.
        assert drift_scale_from_psi(_Result([0.25])) == 2.0
        assert drift_scale_from_psi(_Result([0.50])) == 2.0

    def test_midpoint_is_halfway(self) -> None:
        # PSI = 0.175 is the midpoint of [0.10, 0.25] → halfway to cap.
        s = drift_scale_from_psi(_Result([0.175]))
        assert s == 1.5

    def test_monotone_increasing(self) -> None:
        s1 = drift_scale_from_psi(_Result([0.12]))
        s2 = drift_scale_from_psi(_Result([0.18]))
        s3 = drift_scale_from_psi(_Result([0.24]))
        assert 1.0 < s1 < s2 < s3 <= 2.0

    def test_uses_max_psi(self) -> None:
        # top_drifting(1) → the largest PSI drives the scale.
        assert drift_scale_from_psi(_Result([0.02, 0.30, 0.05])) == 2.0

    def test_custom_floor_cap(self) -> None:
        assert drift_scale_from_psi(_Result([0.30]), floor=1.0, cap=3.0) == 3.0
        assert drift_scale_from_psi(_Result([0.05]), floor=1.0, cap=3.0) == 1.0

    def test_nan_is_floor(self) -> None:
        assert drift_scale_from_psi(_Result([math.nan])) == 1.0

    def test_malformed_result_is_floor(self) -> None:
        class _Bad:
            def top_drifting(self, n: int = 5):  # noqa: ANN001
                raise RuntimeError("boom")

        assert drift_scale_from_psi(_Bad()) == 1.0

    def test_object_without_top_drifting_is_floor(self) -> None:
        assert drift_scale_from_psi(object()) == 1.0


class _Monitor:
    """Stand-in for FeaturePSIMonitor: ``check`` returns a preset _Result or raises."""

    def __init__(self, result: _Result | None = None, *, raises: bool = False) -> None:
        self._result = result
        self._raises = raises
        self.seen: dict | None = None

    def check(self, features: dict) -> _Result:
        self.seen = features
        if self._raises:
            raise RuntimeError("boom")
        assert self._result is not None
        return self._result


class TestDriftScaleFor:
    """The shared predict_full emit helper (NFL/NHL/MLB/equities rollout)."""

    def test_none_monitor_is_noop(self) -> None:
        # No psi_reference.npz shipped → no monitor → exact Kelly no-op.
        assert drift_scale_for(None, {"a": 1.0}) == 1.0

    def test_empty_features_is_noop(self) -> None:
        assert drift_scale_for(_Monitor(_Result([0.9])), {}) == 1.0

    def test_drifting_features_inflate(self) -> None:
        assert drift_scale_for(_Monitor(_Result([0.30])), {"a": 1.0, "b": 2.0}) == 2.0

    def test_stable_features_are_floor(self) -> None:
        assert drift_scale_for(_Monitor(_Result([0.05])), {"a": 1.0}) == 1.0

    def test_check_raising_is_failsoft(self) -> None:
        assert drift_scale_for(_Monitor(raises=True), {"a": 1.0}) == 1.0

    def test_non_numeric_values_dropped(self) -> None:
        m = _Monitor(_Result([0.30]))
        drift_scale_for(m, {"a": 1.0, "b": None, "c": "x", "d": True, "e": 2})
        # None / str / bool dropped; only the genuine numerics reach check().
        assert m.seen == {"a": 1.0, "e": 2.0}

    def test_all_non_numeric_is_noop(self) -> None:
        assert drift_scale_for(_Monitor(_Result([0.30])), {"b": None, "c": "x"}) == 1.0
