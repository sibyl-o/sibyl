"""Feature-vector starvation guard (2026-07-13 fake-confidence fix)."""

from __future__ import annotations

import numpy as np

from sibyl.domains.shared.starvation_guard import (
    STARVED_NAN_RATIO,
    feature_vector_nan_ratio,
    is_starved,
)


def test_all_nan_is_starved():
    starved, ratio = is_starved(np.full((1, 8), np.nan))
    assert starved and ratio == 1.0


def test_empty_vector_is_starved():
    # An empty vector is maximally starved, not maximally healthy.
    assert is_starved(np.array([[]])) == (True, 1.0)


def test_healthy_vector_passes():
    # 1/8 NaN = 0.125 < 0.30 floor → healthy (the current live-daemon regime,
    # measured at 0.07-0.11 on real games).
    x = np.array([[1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, np.nan]])
    starved, ratio = is_starved(x)
    assert not starved and abs(ratio - 0.125) < 1e-9


def test_exactly_at_threshold_is_not_starved():
    # Benefit of the doubt: a vector AT the threshold is not starved (strict >).
    n = 10
    k = int(round(STARVED_NAN_RATIO * n))  # 3 of 10 = 0.30
    x = np.array([[np.nan] * k + [1.0] * (n - k)])
    assert feature_vector_nan_ratio(x) == STARVED_NAN_RATIO
    assert is_starved(x)[0] is False


def test_above_threshold_is_starved():
    x = np.array([[np.nan, np.nan, np.nan, np.nan, 1.0]])  # 0.8
    assert is_starved(x)[0] is True


def test_non_numeric_fails_safe_to_starved():
    assert is_starved("garbage") == (True, 1.0)


def test_threshold_env_override_at_call_time(monkeypatch):
    # No-deploy rollback: setting the env to 1.0 disables the guard on the NEXT
    # call, with NO module reload — is_starved resolves the threshold live.
    import sibyl.domains.shared.starvation_guard as sg

    x = np.full((1, 4), np.nan)  # 100% NaN — starved under the 0.30 default
    assert sg.is_starved(x)[0] is True
    monkeypatch.setenv("SIBYL_MODEL_STARVED_NAN_RATIO", "1.0")
    # ratio 1.0 is not strictly > threshold 1.0 → not starved (guard disabled)
    assert sg.is_starved(x)[0] is False


def test_invalid_env_falls_back_to_default(monkeypatch):
    # A typo'd env value must NOT crash — falls back to the default threshold.
    import sibyl.domains.shared.starvation_guard as sg

    monkeypatch.setenv("SIBYL_MODEL_STARVED_NAN_RATIO", "not-a-number")
    assert sg._current_threshold() == sg._DEFAULT_STARVED_NAN_RATIO
    # guard still functions on the default (all-NaN is starved)
    assert sg.is_starved(np.full((1, 4), np.nan))[0] is True
