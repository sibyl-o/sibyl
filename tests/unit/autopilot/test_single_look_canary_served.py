"""RSI S3c: the canary's graduation readiness reads what the weather book SERVES.

Until S3c ``_readiness`` hard-coded ``served = None``. It now reads the book's per-book
capability file (``domains/weather/theta_serving.py``), written by the book itself every
cycle: ``served`` is True only when a FRESH file names exactly the paper_active θ (model
id, version and digest), False when the book serves something else or holds (with the
book's own reason), and None when there is no file. ``ready`` needs ``served is True``.
The report stays read-only: nothing here acts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.autopilot import single_look_canary as slc
from sibyl.autopilot import weather_layer0
from sibyl.domains.weather import theta_serving as ts

from ..research.test_weather_challenger import _register, _setup
from ..research.test_weather_theta_serving import THETA, _parent

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
def served_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, Path]:
    """θ through the family's door, then experimental → shadow → paper_active by
    conditional transitions (so its paper_active entry is on record), the parent in
    production, and a Layer-0 round that beats it: every readiness check but ``served``."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    name = _register(wp, t, reg, tmp_path, *THETA).name
    reg.register(_parent())
    for expected, to in (
        ("experimental", "shadow_production"),
        ("shadow_production", "paper_active"),
    ):
        assert reg.transition(name, version=1, expected=expected, to=to, by="t")
    snapshot = weather_layer0.Layer0Snapshot(
        round_at=(NOW - timedelta(days=1)).isoformat(),
        predictor_digest=reg.get(name).metrics["config_hash"],
        n_events=40,
        shadow=0.81,
        prod=0.79,
    )
    monkeypatch.setattr(weather_layer0, "weather_layer0_snapshot", lambda *a, **kw: snapshot)
    path = tmp_path / "serving" / "paper_weather.json"
    monkeypatch.setattr(slc, "SERVING_CAPABILITY_PATH", path)
    return reg, name, path


def _book(reg: Any, path: Path, now: datetime = NOW) -> ts.ThetaServer:
    server = ts.ThetaServer(registry_factory=lambda: reg, capability_path=path, clock=lambda: now)
    server.maybe_reload()
    return server


def test_the_books_capability_file_round_trips_into_readiness(served_world) -> None:
    reg, name, path = served_world
    _book(reg, path)
    report = slc._readiness("weather", reg, reg.get(name), now=NOW)
    assert report["served"] is True, report["served_note"]
    assert report["production_is_parent"] is True and report["round"]["beats_parent"] is True
    assert report["ready"] is True


def test_with_no_capability_file_served_is_unknown_and_nothing_is_ready(served_world) -> None:
    reg, name, _path = served_world
    report = slc._readiness("weather", reg, reg.get(name), now=NOW)
    assert report["served"] is None and "no serving capability file" in report["served_note"]
    assert report["ready"] is False


def test_a_book_that_holds_is_not_serving_and_readiness_says_why(served_world) -> None:
    reg, name, path = served_world
    reg.register(_parent(status="deprecated"))
    reg.register(_parent(model_id="weather_v3"))
    _book(reg, path)
    report = slc._readiness("weather", reg, reg.get(name), now=NOW)
    assert report["served"] is False and "parent_rollover" in report["served_note"]
    assert report["ready"] is False


def test_a_stale_capability_file_is_not_serving(served_world) -> None:
    reg, name, path = served_world
    _book(reg, path, now=NOW - ts.CAPABILITY_MAX_AGE - timedelta(minutes=1))
    report = slc._readiness("weather", reg, reg.get(name), now=NOW)
    assert report["served"] is False and "stale" in report["served_note"]


def test_an_unreadable_capability_is_not_serving_and_never_raises(served_world) -> None:
    reg, name, path = served_world
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    report = slc._readiness("weather", reg, reg.get(name), now=NOW)
    assert report["served"] is False and "unreadable" in report["served_note"]
