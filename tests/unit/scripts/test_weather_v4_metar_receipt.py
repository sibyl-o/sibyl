"""The METAR receipt daemon and its summary, against a fake feed only (no network, no gmk)."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from sibyl.research.weather_v4 import metar_receipt as mr

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # a dataclass resolves its module while executing
    spec.loader.exec_module(mod)
    return mod


daemon = _load("weather_v4_metar_receipt")
summary = _load("weather_v4_metar_receipt_summary")

T0 = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
MDW = "METAR KMDW 242153Z 16006KT 10SM SCT250 20/08 A3036 RMK AO2 SLP280 T02000078"
NYC = "SPECI KNYC 242158Z AUTO 00000KT 2SM BR 14/01 A3053 RMK AO2 T01390006"


class FakeTime:
    def __init__(self) -> None:
        self.wall, self.mono = T0.timestamp(), 0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += int(seconds * 1e9)


def _row(raw: str, receipt: str | None = None) -> dict[str, object]:
    return {"icaoId": raw.split()[1], "rawOb": raw, "receiptTime": receipt}


class Feed:
    """A scripted feed: one entry per request, a list of rows or an httpx.Response."""

    def __init__(self, script: list[object]) -> None:
        self.script, self.requests = list(script), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.script.pop(0) if self.script else []
        if isinstance(step, httpx.Response):
            return step
        return httpx.Response(200, json=step, headers={"date": "d", "age": "7"})


def _client(feed: Feed) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(feed))


def _rows(root: Path) -> list[dict[str, object]]:
    return [r for p in sorted(root.glob("*/receipts.jsonl")) for r in mr.read_rows(p)]


def _poll(feed: Feed, root: Path, ft: FakeTime, polls: int, step_s: float = 30):
    clock = mr.ReceiptClock(lambda: ft.wall, lambda: ft.mono)
    tracker, stats = mr.Tracker(seen=mr.load_seen(root, T0)), daemon.Stats()
    with _client(feed) as client:
        for _ in range(polls):
            daemon.poll_once(client, tracker, clock, root, stats)
            ft.advance(step_s)
    return stats


def test_one_request_per_poll_names_all_twenty_stations_and_the_user_agent(tmp_path) -> None:
    feed = Feed([[_row(MDW)]])
    _poll(feed, tmp_path, FakeTime(), 1)
    (req,) = feed.requests
    ids = req.url.params["ids"].split(",")
    assert len(ids) == 20 and "KMDW" in ids and "KNYC" in ids
    assert req.url.params["format"] == "json"
    assert req.headers["user-agent"] == mr.USER_AGENT
    assert "@" not in mr.USER_AGENT
    assert str(req.url).startswith(mr.AWC_URL)


def test_the_receipt_is_first_seen_and_never_later(tmp_path) -> None:
    ft = FakeTime()
    feed = Feed([[_row(MDW)], [_row(MDW), _row(NYC)], [_row(MDW), _row(NYC)]])
    _poll(feed, tmp_path, ft, 3)
    rows = {r["station"]: r for r in _rows(tmp_path)}
    assert len(_rows(tmp_path)) == 2
    assert rows["KMDW"]["receipt_utc"] == T0.isoformat()
    assert rows["KNYC"]["receipt_utc"] == (T0 + timedelta(seconds=30)).isoformat()
    assert (rows["KMDW"]["backfill"], rows["KNYC"]["backfill"]) == (True, False)
    assert rows["KMDW"]["poll"] == {"http_date": "d", "age": "7"}


def test_a_restart_records_nothing_twice(tmp_path) -> None:
    ft = FakeTime()
    _poll(Feed([[_row(MDW)]]), tmp_path, ft, 1)
    _poll(Feed([[_row(MDW), _row(NYC)]]), tmp_path, ft, 1)
    rows = _rows(tmp_path)
    assert [r["station"] for r in rows] == ["KMDW", "KNYC"]
    assert rows[1]["backfill"] is True  # first poll of the second run


def test_a_station_outside_the_twenty_is_not_recorded(tmp_path) -> None:
    _poll(
        Feed([[_row("METAR KORD 242151Z 16006KT 10SM CLR 20/08 A3036")]]), tmp_path, FakeTime(), 1
    )
    assert _rows(tmp_path) == []


def test_a_bad_row_is_counted_and_the_rest_recorded(tmp_path) -> None:
    stats = _poll(Feed([[{"rawOb": None}, _row(MDW)]]), tmp_path, FakeTime(), 1)
    assert (stats.bad, stats.new, len(_rows(tmp_path))) == (1, 1, 1)


def test_a_204_is_an_empty_poll(tmp_path) -> None:
    stats = _poll(Feed([httpx.Response(204)]), tmp_path, FakeTime(), 1)
    assert (stats.polls, stats.new) == (1, 0)


@pytest.mark.parametrize(
    "resp",
    [httpx.Response(429), httpx.Response(503), httpx.Response(400), httpx.Response(200, text="x")],
)
def test_a_non_200_or_non_json_raises_feed_error(resp: httpx.Response) -> None:
    with _client(Feed([resp])) as client, pytest.raises(daemon.FeedError):
        daemon.fetch(client, ["KMDW"])


def test_backoff_doubles_to_the_cap_honours_a_longer_retry_after_and_resets() -> None:
    b = daemon.Backoff()
    assert [b.fail() for _ in range(6)] == [60, 120, 240, 480, 900, 900]
    b.ok()
    assert b.fail(retry_after=300) == 300
    assert b.fail(retry_after=10) == 120
    assert b.fail(retry_after=99999) == daemon.RETRY_AFTER_CAP_S


def test_run_backs_off_on_a_429_using_retry_after_then_polls_again(tmp_path) -> None:
    feed = Feed([httpx.Response(429, headers={"retry-after": "600"}), [_row(MDW)]])
    waits: list[float] = []

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout or 0)
            if len(waits) == 2:
                self.set()
            return self.is_set()

    ft = FakeTime()
    with _client(feed) as client:
        stats = daemon.run(
            tmp_path, client, Stop(), mr.ReceiptClock(lambda: ft.wall, lambda: ft.mono)
        )
    assert waits == [600, mr.POLL_S]
    assert (stats.errors, stats.polls, stats.new) == (1, 1, 1)


def test_run_seeds_the_seen_set_from_the_files_so_a_restart_records_nothing_twice(tmp_path) -> None:
    ft = FakeTime()
    _poll(Feed([[_row(MDW)]]), tmp_path, ft, 1)

    class Once(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            self.set()
            return True

    with _client(Feed([[_row(MDW)]])) as client:
        stats = daemon.run(
            tmp_path, client, Once(), mr.ReceiptClock(lambda: ft.wall, lambda: ft.mono)
        )
    assert (stats.polls, stats.new, len(_rows(tmp_path))) == (1, 0, 1)


def test_run_exits_at_once_when_stopped(tmp_path) -> None:
    stop = threading.Event()
    stop.set()
    feed = Feed([])
    with _client(feed) as client:
        stats = daemon.run(tmp_path, client, stop)
    assert feed.requests == [] and stats.polls == 0


# --- the summary ---------------------------------------------------------------------------


def _write(root: Path, rows: list[dict[str, object]]) -> None:
    mr.append(root, rows)


def _rec(
    station: str, lag_s: float, feed_s: float | None, backfill: bool = False
) -> dict[str, object]:
    valid = T0
    return {
        "station": station,
        "raw": f"METAR {station} {lag_s}",
        "valid_utc": valid.isoformat(),
        "receipt_utc": (valid + timedelta(seconds=lag_s)).isoformat(),
        "feed_receipt_utc": None
        if feed_s is None
        else (valid + timedelta(seconds=feed_s)).isoformat(),
        "backfill": backfill,
    }


def test_the_summary_median_and_p90_per_station_without_backfill(tmp_path) -> None:
    rows = [_rec("KMDW", s, s - 40) for s in (100, 110, 120, 130, 140, 150, 160, 170, 180, 300)]
    rows += [_rec("KMDW", 5000, None, backfill=True), _rec("KNYC", 90, None)]
    _write(tmp_path, rows)
    out = summary.summarize(_rows(tmp_path))
    mdw = out["stations"]["KMDW"]
    assert out["backfill_excluded"] == 1 and mdw["n"] == 10
    assert mdw["receipt_lag_s"] == {"median": 145.0, "p90": 180.0, "n": 10}
    assert mdw["feed_lag_s"]["median"] == 105.0 and mdw["our_minus_feed_s"]["median"] == 40.0
    assert out["stations"]["KNYC"]["feed_lag_s"] is None


def test_the_summary_cli_reads_the_day_range(tmp_path, capsys) -> None:
    _write(tmp_path, [_rec("KMDW", 120, 60)])
    assert summary.main(["--root", str(tmp_path), "--since", "2026-10-24", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stations"]["KMDW"]["receipt_lag_s"]["median"] == 120.0
    assert summary.main(["--root", str(tmp_path), "--since", "2026-10-25"]) == 0
    assert "0 rows" in capsys.readouterr().out
