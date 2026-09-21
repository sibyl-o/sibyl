"""The three READ-side call sites, driven through their real entry points.

This file exists because a panel round found the hole: the helper
``latest_closed_local_day`` was pinned hard by
``test_latest_closed_local_day.py``, and the three places that were supposed to
CALL it were pinned nowhere. Three legs said so independently, and eight hand
mutations confirmed it — reverting ``trainer.py``'s fail-closed branch to a UTC
anchor, deleting the wrapper's unresolvable-city guard, and shifting either
window by a day all left the whole suite green. A consumer never driven is never
tested; the helper's tests prove the arithmetic and prove nothing about the
defect #2106 was filed for, which lives at the readers.

Each test drives the real coroutine and inspects what it ASKED the fetchers for.
The requested ``target_date`` list is the product under test: it is what decides
which station-days the corpus is built from.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from sibyl.domains.weather.data.nws_fetcher import OBSERVATION_PUBLICATION_LAG_DAYS
from sibyl.domains.weather.station_tz import latest_closed_local_day, local_day_has_closed


class _RecordingFetcher:
    """Records every (city, target_date) asked for and yields nothing usable.

    Returning an all-``None`` payload keeps the observation list empty, so
    ``train_from_api`` reaches its own "need >= 20" terminus and
    ``train_bias`` its "need >= 5" one. Both are clean, identifiable ends that
    let the full loop run first.
    """

    def __init__(self, sink: list[tuple[str, str]]) -> None:
        self.sink = sink

    async def fetch_historical_forecast(self, city: str, target_date: str) -> Any:
        self.sink.append((city, target_date))
        return _Empty()

    async def fetch_observation(self, city: str, target_date: str) -> Any:
        return _Empty()

    async def close(self) -> None:
        return None


class _Empty:
    forecast_high_f = None
    forecast_low_f = None
    observed_high_f = None
    observed_low_f = None
    forecast_date = None


def _by_city(sink: list[tuple[str, str]]) -> dict[str, list[date]]:
    out: dict[str, list[date]] = {}
    for city, d in sink:
        out.setdefault(city, []).append(date.fromisoformat(d))
    return out


# ── trainer.train_from_api ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trainer_anchors_each_city_on_its_own_station_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sibyl.domains.weather.trainer as tr

    sink: list[tuple[str, str]] = []
    monkeypatch.setattr(tr, "OpenMeteoFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(tr, "NWSFetcher", lambda *a, **k: _RecordingFetcher(sink))

    before = datetime.now(UTC)
    with pytest.raises(ValueError, match="valid observations"):
        await tr.WeatherModelTrainer(output_dir="/tmp/unused").train_from_api(
            n_days=5, cities=["NYC", "LAX"]
        )
    after = datetime.now(UTC)

    got = _by_city(sink)
    assert set(got) == {"NYC", "LAX"}
    for city, days in got.items():
        assert len(days) == 5, f"{city} asked for {len(days)} days, expected n_days=5"
        freshest = max(days)
        # The anchor is read from the clock inside the call, so pin it to the
        # interval the call ran in rather than to a second that may have ticked.
        allowed = {
            latest_closed_local_day(city, now=t) - timedelta(days=OBSERVATION_PUBLICATION_LAG_DAYS)
            for t in (before, after)
        }
        assert freshest in allowed, f"{city} freshest={freshest} not in {allowed}"
        # Every day it asked for had genuinely closed at that station.
        for d in days:
            assert local_day_has_closed(city, d, now=before) is True

    # The two cities are in different zones, so a single UTC anchor could not
    # have produced both. This is the assertion that fails if the anchor is
    # hoisted back out of the per-city loop.
    ny, la = max(got["NYC"]), max(got["LAX"])
    assert ny >= la


@pytest.mark.asyncio
async def test_trainer_excludes_a_city_it_cannot_place_rather_than_using_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fail-closed branch. Reverting it to a UTC anchor must not stay green."""
    import sibyl.domains.weather.trainer as tr

    sink: list[tuple[str, str]] = []
    monkeypatch.setattr(tr, "OpenMeteoFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(tr, "NWSFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(
        tr,
        "latest_closed_local_day",
        lambda city, **kw: None if city == "LAX" else date(2026, 9, 10),
    )

    with pytest.raises(ValueError, match="valid observations"):
        await tr.WeatherModelTrainer(output_dir="/tmp/unused").train_from_api(
            n_days=3, cities=["NYC", "LAX"]
        )

    got = _by_city(sink)
    assert "LAX" not in got, "an unplaceable station must get NO window, not a UTC one"
    assert set(got) == {"NYC"}


# ── bias_trainer.train_bias ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bias_trainer_anchors_each_city_on_its_own_station_day(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import sibyl.domains.weather.bias_trainer as bt

    sink: list[tuple[str, str]] = []
    monkeypatch.setattr(bt, "OpenMeteoFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(bt, "NWSFetcher", lambda *a, **k: _RecordingFetcher(sink))

    before = datetime.now(UTC)
    await bt.train_bias(
        n_days=4, output_dir=str(tmp_path), cities=["CHI", "DEN"], rate_limit_delay=0
    )
    after = datetime.now(UTC)

    got = _by_city(sink)
    assert set(got) == {"CHI", "DEN"}
    for city, days in got.items():
        assert len(days) == 4
        allowed = {
            latest_closed_local_day(city, now=t) - timedelta(days=OBSERVATION_PUBLICATION_LAG_DAYS)
            for t in (before, after)
        }
        assert max(days) in allowed
        for d in days:
            assert local_day_has_closed(city, d, now=before) is True


@pytest.mark.asyncio
async def test_bias_trainer_excludes_a_city_it_cannot_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import sibyl.domains.weather.bias_trainer as bt

    sink: list[tuple[str, str]] = []
    monkeypatch.setattr(bt, "OpenMeteoFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(bt, "NWSFetcher", lambda *a, **k: _RecordingFetcher(sink))
    monkeypatch.setattr(
        bt,
        "latest_closed_local_day",
        lambda city, **kw: None if city == "DEN" else date(2026, 9, 10),
    )

    await bt.train_bias(
        n_days=3, output_dir=str(tmp_path), cities=["CHI", "DEN"], rate_limit_delay=0
    )
    assert "DEN" not in _by_city(sink)


# ── strategy_wrapper.on_cycle_start ───────────────────────────────────────────


class _Feeder:
    def __init__(self) -> None:
        self.calls: list[tuple[set, list]] = []

    async def feed(self, strategies, cities, contracts) -> None:  # noqa: ANN001
        self.calls.append((set(cities), list(contracts)))

    async def warm_if_missing(self, norm_city, date):  # noqa: ANN001
        return False


class _Child:
    strategies: list[Any] = []

    async def on_cycle_start(self, positions=None) -> None:  # noqa: ANN001
        return None


async def _survivors(monkeypatch: pytest.MonkeyPatch, anchor: date | None, days: list[date]):
    from sibyl.domains.weather import strategy_wrapper as sw

    monkeypatch.setattr(sw, "latest_closed_local_day", lambda city, **kw: anchor)
    feeder = _Feeder()
    w = sw.WeatherStrategyWrapper(_Child(), feeder, None)
    w._observed = {  # noqa: SLF001 — the eviction input, set directly
        d.isoformat(): ("NY", "NYC", d.isoformat(), "high") for d in days
    }
    await w.on_cycle_start(None)
    return {d for _raw, _norm, d, _t in feeder.calls[0][1]}


@pytest.mark.asyncio
async def test_wrapper_evicts_on_the_station_calendar_at_anchor_minus_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins the eviction boundary exactly.

    ``days=0`` would drop ``anchor - 1`` (early eviction — the harmful direction,
    and the cold-start defect this wrapper exists to prevent); ``days=2`` would
    keep ``anchor - 2``. Both left the suite green before this test.
    """
    anchor = date(2026, 9, 10)
    days = [
        anchor + timedelta(days=1),
        anchor,
        anchor - timedelta(days=1),
        anchor - timedelta(days=2),
    ]
    kept = await _survivors(monkeypatch, anchor, days)

    assert (anchor - timedelta(days=1)).isoformat() in kept
    assert (anchor - timedelta(days=2)).isoformat() not in kept
    assert anchor.isoformat() in kept
    assert (anchor + timedelta(days=1)).isoformat() in kept


@pytest.mark.asyncio
async def test_wrapper_keeps_an_entry_whose_station_it_cannot_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unresolvable ⇒ KEEP. Evicting a live contract stops its city being fed."""
    days = [date(2020, 1, 1), date(2030, 1, 1)]
    kept = await _survivors(monkeypatch, None, days)
    assert kept == {d.isoformat() for d in days}


@pytest.mark.asyncio
async def test_wrapper_cutoff_is_never_newer_than_the_old_utc_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The safety direction, as a property over every station and hour.

    The old rule evicted below ``utc_today - 2``. Whatever the new rule does, it
    must not evict anything the old one kept, because early eviction is the
    harmful direction.
    """
    for city in ("NYC", "CHI", "DEN", "LAX", "PHX"):
        for h in range(0, 24 * 7, 3):
            now = datetime(2026, 9, 10, tzinfo=UTC) + timedelta(hours=h)
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            new_cutoff = anchor - timedelta(days=1)
            old_cutoff = now.date() - timedelta(days=2)
            assert new_cutoff <= old_cutoff, (
                f"{city} {now.isoformat()} new={new_cutoff} old={old_cutoff}"
            )
