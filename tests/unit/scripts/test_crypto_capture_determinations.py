"""The crypto determination capture's command line and units (RECORDER_SCOPE G10): the
single-flight lock, the cross-tripwire refusal, the 429 trip file, exit codes, the import
allowlist, and the NOT-enabled user units. Fakes only: no Kalshi, no DB, no gmk, no systemctl.

Market objects are the venue's bytes from ``tests/unit/reality/fixtures/kxbtc_26aug2909.json``
(see ``tests/unit/research/test_crypto_determinations.py`` for their provenance)."""

from __future__ import annotations

import ast
import configparser
import copy
import importlib.util
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

_REPO = Path(__file__).resolve().parents[3]
_PATH = _REPO / "scripts" / "crypto_capture_determinations.py"
_MODULE = _REPO / "src" / "sibyl" / "research" / "crypto_determinations.py"
_UNITS = _REPO / "deploy" / "systemd-user"
_SERVICE = _UNITS / "sibyl-crypto-determinations.service"
_TIMER = _UNITS / "sibyl-crypto-determinations.timer"
_FIX = _REPO / "tests" / "unit" / "reality" / "fixtures" / "kxbtc_26aug2909.json"


class _LazyScript:
    """The script, loaded on first use, so a missing script FAILS each test."""

    _mod: object = None

    def __getattr__(self, name: str) -> object:
        if _LazyScript._mod is None:
            spec = importlib.util.spec_from_file_location("crypto_capture_determinations", _PATH)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            _LazyScript._mod = mod
        return getattr(_LazyScript._mod, name)


cap_mod = _LazyScript()

#: 2026-08-29 14:00Z: KXBTC-26AUG2909 (close 13:00Z, the fixture's close_time) is past.
NOW = datetime(2026, 8, 29, 14, 0, tzinfo=UTC)
EVENT = "KXBTC-26AUG2909"


def _markets() -> list[dict]:
    raw = json.loads(_FIX.read_text())
    return [copy.deepcopy(v["market"]) for v in raw["markets"].values()]


class _Resp:
    def __init__(self, status_code: int, body: object = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        return self._body


class _Venue:
    """Answers the fixture event with its four markets, every other event with no markets,
    and ``status`` for the events in ``fail``."""

    def __init__(self, fail: dict[str, int] | None = None, markets: list | None = None) -> None:
        self.fail = fail or {}
        self.markets = _markets() if markets is None else markets
        self.urls: list[str] = []
        self.built = 0

    def __call__(self, timeout_s: float) -> _Venue:
        self.built += 1
        return self

    def __enter__(self) -> _Venue:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str) -> _Resp:
        self.urls.append(url)
        event = parse_qs(urlsplit(url).query)["event_ticker"][0]
        if event in self.fail:
            return _Resp(self.fail[event])
        return _Resp(200, {"cursor": "", "markets": self.markets if event == EVENT else []})


class _Db:
    def __init__(self) -> None:
        self.rows: list[tuple] = []

    def execute(self, query, params=None):
        self.rows.append(params)

    def fetch_all_dicts(self, query, params=None):
        return []


def _show(state: dict[str, dict[str, str]]):
    """A fake ``systemctl --user show`` runner: ``state[unit]`` is its properties."""
    calls: list[str] = []

    def run(unit: str) -> dict[str, str] | None:
        calls.append(unit)
        return state.get(unit, {"LoadState": "not-found", "ActiveState": "inactive",
                                "ExecMainStatus": "0"})  # fmt: skip

    run.calls = calls  # type: ignore[attr-defined]
    return run


_HEALTHY = {"LoadState": "loaded", "ActiveState": "active", "ExecMainStatus": "0"}
_TRIPPED = {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"}


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "--since", "2026-08-29T12:30:00+00:00",
        "--lock-path", str(tmp_path / "lock"),
        "--trip-file", str(tmp_path / "TRIPPED"),
        "--anomaly-log", str(tmp_path / "anomalies.jsonl"),
        "--complete-log", str(tmp_path / "complete.jsonl"),
        *extra,
    ]  # fmt: skip


#: The venue fixture's event (08-29) predates the committed split's forward_start; these
#: fakes-only tests move the FORWARD ONLY floor below it. The floor's own tests below run
#: on the default (the committed split).
_FIXTURE_FLOOR = datetime(2026, 8, 1, tzinfo=UTC)


def _main(tmp_path, *extra, venue=None, db=None, show=None, floor=_FIXTURE_FLOOR, args=None):
    return cap_mod.main(
        args if args is not None else _args(tmp_path, *extra),
        now=NOW,
        db=db if db is not None else _Db(),
        client_factory=venue if venue is not None else _Venue(),
        systemctl_show=show if show is not None else _show({}),
        sleep=lambda s: None,
        floor=floor,
    )


# ─────────────────────────────────────────────────────────────── FORWARD ONLY (tau 10-29)


def _since_args(tmp_path: Path, since: str) -> list[str]:
    return ["--since", since, *_args(tmp_path)[2:], "--dry-run"]


def test_the_default_floor_is_forward_start_midnight_et():
    from sibyl.research.hunt_crypto_split import load_crypto_split

    d = load_crypto_split().forward_start
    got = cap_mod.forward_floor()
    assert got.date() == d and (got.hour, got.minute, got.second) == (0, 0, 0)
    assert got.utcoffset() is not None and got.tzname() in ("EDT", "EST")


@pytest.mark.parametrize(
    "since",
    [
        "2026-10-20T00:00:00+00:00",  # the old docstring example: 20:00 ET on 10-19 (holdout)
        "2026-10-20T03:59:59+00:00",  # one second before 00:00 EDT on 10-20
    ],
)
def test_a_since_before_forward_start_midnight_et_refuses_and_asks_nothing(tmp_path, capsys, since):
    venue = _Venue()
    rc = _main(tmp_path, venue=venue, floor=None, args=_since_args(tmp_path, since))
    assert rc == cap_mod.EXIT_REFUSED
    assert "precedes forward_start" in capsys.readouterr().out
    assert venue.urls == [] and venue.built == 0


@pytest.mark.parametrize("since", ["2026-10-20T00:00:00-04:00", "2026-10-20T04:00:00+00:00"])
def test_a_since_at_forward_start_midnight_et_plans(tmp_path, capsys, since):
    """Must-survive control: exactly 00:00 ET on forward_start (the docstring example)."""
    now = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)
    rc = cap_mod.main(_since_args(tmp_path, since), now=now, db=_Db(),
                      client_factory=_Venue(), systemctl_show=_show({}),
                      sleep=lambda s: None)  # fmt: skip
    out = capsys.readouterr().out
    assert rc == cap_mod.EXIT_OK and "PLAN since=" in out, out


def test_a_lookback_reaching_before_forward_start_refuses(tmp_path, capsys):
    now = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)  # 48 h back is 10-19 (holdout)
    argv = ["--lookback-hours", "48", *_args(tmp_path)[2:], "--dry-run"]
    rc = cap_mod.main(argv, now=now, db=_Db(), client_factory=_Venue(),
                      systemctl_show=_show({}), sleep=lambda s: None)  # fmt: skip
    assert rc == cap_mod.EXIT_REFUSED
    assert "precedes forward_start" in capsys.readouterr().out


def test_the_docstring_example_is_on_the_floor():
    text = _PATH.read_text()
    (since,) = re.findall(r"--since (\S+) --dry-run", text)
    assert datetime.fromisoformat(since) == cap_mod.forward_floor()


# ───────────────────────────────────────────────────────────────────────── exit codes


def test_a_clean_run_records_the_event_and_exits_ok(tmp_path, capsys):
    venue, db = _Venue(), _Db()
    rc = _main(tmp_path, venue=venue, db=db)
    assert rc == cap_mod.EXIT_OK
    # 13:00Z (09 EDT) only: 14:00Z closes at NOW, inside the margin
    assert [parse_qs(urlsplit(u).query)["event_ticker"][0] for u in venue.urls] == [
        EVENT, "KXETH-26AUG2909"
    ]  # fmt: skip
    # four BTC markets and nothing else: NO completion row, NO event-failure row (the ETH
    # event listed no markets: that is one line in the anomaly log, PM ruling 4)
    assert len(db.rows) == 4
    assert all(str(p[10]).startswith(EVENT + "-") for p in db.rows)
    (fail,) = (tmp_path / "anomalies.jsonl").read_text().splitlines()
    rec = json.loads(fail)
    assert (rec["event"], rec["reason"], rec["kind"]) == (
        "KXETH-26AUG2909", cap_mod.cd.NO_MARKETS, cap_mod.cd.KIND_EVENT
    )  # fmt: skip
    # the completion marker is the capture's own JSONL, one line for the one complete event
    (line,) = (tmp_path / "complete.jsonl").read_text().splitlines()
    rec = json.loads(line)
    assert (rec["event"], rec["verdict"]) == (EVENT, cap_mod.cd.PARTITION_OK)
    out = capsys.readouterr().out
    assert "crypto-determinations PLAN" in out and "crypto-determinations SUMMARY" in out
    assert "crypto-determinations EVENT-FAILURE event=KXETH-26AUG2909" in out


def test_dry_run_asks_nothing(tmp_path):
    venue, db = _Venue(), _Db()
    assert _main(tmp_path, "--dry-run", venue=venue, db=db) == cap_mod.EXIT_OK
    assert venue.urls == [] and venue.built == 0 and db.rows == []


def test_include_sol_adds_kxsol(tmp_path):
    venue = _Venue()
    _main(tmp_path, "--include-sol", venue=venue)
    asked = {parse_qs(urlsplit(u).query)["event_ticker"][0] for u in venue.urls}
    assert "KXSOL-26AUG2909" in asked


def test_an_anomalous_partition_exits_anomaly_and_is_logged(tmp_path, capsys):
    ms = _markets()
    for m in ms:
        m["result"] = "no"  # DERIVED: zero YES
    rc = _main(tmp_path, venue=_Venue(markets=ms))
    assert rc == cap_mod.EXIT_ANOMALY
    lines = (tmp_path / "anomalies.jsonl").read_text().splitlines()
    rec = json.loads(lines[0])
    assert rec["event"] == EVENT and "0 of 4" in rec["reason"]
    assert {e["strike_type"] for e in rec["evidence"]} == {"less", "between", "greater"}
    assert "crypto-determinations ANOMALY" in capsys.readouterr().out


def test_a_429_writes_the_trip_file_and_every_later_run_refuses(tmp_path):
    venue = _Venue(fail={EVENT: 429})
    assert _main(tmp_path, venue=venue) == cap_mod.EXIT_RATE_LIMITED
    assert (tmp_path / "TRIPPED").exists()
    assert len(venue.urls) == 1
    again = _Venue()
    assert _main(tmp_path, venue=again) == cap_mod.EXIT_TRIPWIRE
    assert again.urls == [] and again.built == 0


def test_the_trip_file_the_capture_writes_is_the_one_the_recorders_stop_on(tmp_path):
    """Round trip (#2706): the bytes the capture writes on a 429 are what both recorders'
    predicate stops on, with the 429 instant parsed (not ``<unparsed: …>``)."""
    from sibyl.research.weather_v4 import book_registry as bk

    assert _main(tmp_path, venue=_Venue(fail={EVENT: 429})) == cap_mod.EXIT_RATE_LIMITED
    ts = bk.trip_file_429((tmp_path / "TRIPPED").read_text(encoding="utf-8"))
    assert ts is not None and not ts.startswith("<unparsed")
    assert datetime.fromisoformat(ts).tzinfo is not None


def test_refuses_while_a_recorder_is_tripped(tmp_path):
    unit = cap_mod.DEFAULT_TRIPWIRE_UNITS[0]
    venue, db = _Venue(), _Db()
    rc = _main(tmp_path, venue=venue, db=db, show=_show({unit: _TRIPPED}))
    assert rc == cap_mod.EXIT_TRIPWIRE and venue.urls == [] and db.rows == []


def test_a_named_second_recorder_is_checked_too(tmp_path):
    venue = _Venue()
    show = _show({"sibyl-crypto-kalshi-book-recorder.service": _TRIPPED})
    rc = _main(tmp_path, "--tripwire-unit", cap_mod.DEFAULT_TRIPWIRE_UNITS[0],
               "--tripwire-unit", "sibyl-crypto-kalshi-book-recorder.service",
               venue=venue, show=show)  # fmt: skip
    assert rc == cap_mod.EXIT_TRIPWIRE and venue.urls == []


def test_a_healthy_or_restarting_recorder_does_not_block(tmp_path):
    unit = cap_mod.DEFAULT_TRIPWIRE_UNITS[0]
    for state in (_HEALTHY, {"LoadState": "loaded", "ActiveState": "activating",
                             "ExecMainStatus": "1"}):  # fmt: skip
        assert _main(tmp_path, show=_show({unit: state})) == cap_mod.EXIT_OK


def test_an_unreadable_recorder_state_fails_closed(tmp_path):
    venue = _Venue()

    def show(unit):
        return None

    assert _main(tmp_path, venue=venue, show=show) == cap_mod.EXIT_TRIPWIRE
    assert venue.urls == []


def test_the_recorder_state_parser():
    assert cap_mod.recorder_tripped(_TRIPPED) is True
    assert cap_mod.recorder_tripped(_HEALTHY) is False
    assert cap_mod.recorder_tripped({"LoadState": "not-found", "ActiveState": "inactive",
                                     "ExecMainStatus": "0"}) is False  # fmt: skip
    assert cap_mod.recorder_tripped({"ActiveState": "failed"}) is None
    assert cap_mod.parse_show("LoadState=loaded\nActiveState=failed\nExecMainStatus=3\n") == {
        "LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"
    }  # fmt: skip


# ── #2706: the crypto recorder is a tripwire unit too ─────────────────────────────────────

_WEATHER_UNIT = "sibyl-v4-kalshi-book-recorder.service"
_CRYPTO_UNIT = "sibyl-crypto-kalshi-book-recorder.service"


def test_the_default_tripwire_units_are_both_recorders():
    assert cap_mod.DEFAULT_TRIPWIRE_UNITS == (_WEATHER_UNIT, _CRYPTO_UNIT)
    for unit in cap_mod.DEFAULT_TRIPWIRE_UNITS:
        assert (_UNITS / unit).is_file(), unit  # a real unit file, the systemctl name


def test_refuses_before_any_request_while_the_crypto_recorder_is_tripped(tmp_path, capsys):
    venue, db = _Venue(), _Db()
    show = _show({_WEATHER_UNIT: _HEALTHY,
                  _CRYPTO_UNIT: {"LoadState": "loaded", "ActiveState": "inactive",
                                 "ExecMainStatus": "3"}})  # fmt: skip
    assert _main(tmp_path, venue=venue, db=db, show=show) == cap_mod.EXIT_TRIPWIRE
    assert venue.urls == [] and venue.built == 0 and db.rows == []
    assert f"{_CRYPTO_UNIT} is stopped by its tripwire" in capsys.readouterr().out
    assert show.calls == [_WEATHER_UNIT, _CRYPTO_UNIT]


@pytest.mark.parametrize(
    "state",
    [
        _HEALTHY,  # the crypto recorder running
        # the crypto PROBE ended normally (--max-runtime/--max-bytes: exit 0, Restart=no)
        {"LoadState": "loaded", "ActiveState": "inactive", "ExecMainStatus": "0"},
        # a config error (exit 2) is not its tripwire
        {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "2"},
        # never installed on this host
        {"LoadState": "not-found", "ActiveState": "inactive", "ExecMainStatus": "0"},
        # the daily byte cap (exit 4): a volume limit, not a venue tripwire
        {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "4"},
        # a YIELD to a weather stop (exit 5), with weather since fixed (e2's flag 2, #2712)
        {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "5"},
    ],
)
def test_a_running_or_normally_ended_crypto_recorder_does_not_block(tmp_path, state):
    venue = _Venue()
    show = _show({_WEATHER_UNIT: _HEALTHY, _CRYPTO_UNIT: state})
    assert _main(tmp_path, venue=venue, show=show) == cap_mod.EXIT_OK
    assert venue.urls  # it asked
    assert show.calls == [_WEATHER_UNIT, _CRYPTO_UNIT]


def test_a_yielded_crypto_recorder_still_leaves_the_capture_blocked_by_weathers_own_stop(
    tmp_path, capsys
):
    """While weather is down at its own 3 the capture refuses, and it names weather."""
    venue = _Venue()
    show = _show({_WEATHER_UNIT: _TRIPPED,
                  _CRYPTO_UNIT: {"LoadState": "loaded", "ActiveState": "failed",
                                 "ExecMainStatus": "5"}})  # fmt: skip
    assert _main(tmp_path, venue=venue, show=show) == cap_mod.EXIT_TRIPWIRE
    assert venue.urls == []
    out = capsys.readouterr().out
    assert f"{_WEATHER_UNIT} is stopped by its tripwire" in out
    assert f"{_CRYPTO_UNIT} is stopped" not in out


def test_the_blocking_status_is_the_recorders_own_stop_and_no_other_stop_code():
    from sibyl.research.weather_v4 import book_recorder as br

    assert cap_mod.RECORDER_TRIPPED_STATUS == str(br.OwnVenueStop.exit_code) == "3"
    assert br.STOP_EXIT_CODES - {br.OwnVenueStop.exit_code} == {4, 5, 6, 7}
    for code in sorted(br.STOP_EXIT_CODES - {br.OwnVenueStop.exit_code}):
        state = {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": str(code)}
        assert cap_mod.recorder_tripped(state) is False, code


def test_an_unreadable_crypto_recorder_state_fails_closed(tmp_path):
    venue = _Venue()

    def show(unit):
        return _HEALTHY if unit == _WEATHER_UNIT else None

    assert _main(tmp_path, venue=venue, show=show) == cap_mod.EXIT_TRIPWIRE
    assert venue.urls == []


def test_a_failed_store_lookup_is_broken_and_asks_nothing(tmp_path):
    class _Broken(_Db):
        def fetch_all_dicts(self, query, params=None):
            raise RuntimeError("down")

    venue = _Venue()
    assert _main(tmp_path, venue=venue, db=_Broken()) == cap_mod.EXIT_BROKEN
    assert venue.urls == []


def test_a_failed_completion_marker_is_broken_and_the_event_stays_open(tmp_path):
    # The event's market rows landed but its marker append did not: the event stays open
    # (asked again next run) and the run says so, never a clean exit.
    (tmp_path / "a_file").write_text("")
    bad = str(tmp_path / "a_file" / "complete.jsonl")
    db = _Db()
    assert _main(tmp_path, "--complete-log", bad, venue=_Venue(), db=db) == cap_mod.EXIT_BROKEN
    assert len(db.rows) == 4
    again = _Venue()
    _main(tmp_path, venue=again)
    assert EVENT in {parse_qs(urlsplit(u).query)["event_ticker"][0] for u in again.urls}


def test_a_second_run_does_not_ask_or_re_mark_a_completed_event(tmp_path):
    assert _main(tmp_path, venue=_Venue()) == cap_mod.EXIT_OK
    again = _Venue()
    assert _main(tmp_path, venue=again) == cap_mod.EXIT_OK
    assert EVENT not in {parse_qs(urlsplit(u).query)["event_ticker"][0] for u in again.urls}
    assert len((tmp_path / "complete.jsonl").read_text().splitlines()) == 1
    # the unlisted ETH event is asked again but its anomaly line is not written again
    assert len((tmp_path / "anomalies.jsonl").read_text().splitlines()) == 1


def test_a_truncated_event_is_an_anomaly_every_run_but_logged_once(tmp_path, capsys):
    class _Endless(_Venue):
        def get(self, url):
            self.urls.append(url)
            return _Resp(200, {"cursor": f"c{len(self.urls)}", "markets": _markets()[:1]})

    db = _Db()
    for _ in range(2):
        assert _main(tmp_path, venue=_Endless(), db=db) == cap_mod.EXIT_ANOMALY
    assert db.rows == []
    lines = (tmp_path / "anomalies.jsonl").read_text().splitlines()
    assert sorted(json.loads(x)["event"] for x in lines) == [EVENT, "KXETH-26AUG2909"]


def test_a_corrupt_middle_line_in_the_anomaly_log_is_broken_and_asks_nothing(tmp_path, capsys):
    good = json.dumps({"event": "KXSOL-26AUG2909", "reason": "x", "kind": "event"})
    (tmp_path / "anomalies.jsonl").write_text(f"{good}\n{{oops\n{good}\n")
    venue = _Venue()
    assert _main(tmp_path, venue=venue) == cap_mod.EXIT_BROKEN
    assert venue.urls == [] and "BROKEN" in capsys.readouterr().out


def test_a_failed_anomaly_append_is_broken(tmp_path):
    (tmp_path / "a_file").write_text("")
    bad = str(tmp_path / "a_file" / "anomalies.jsonl")
    assert _main(tmp_path, "--anomaly-log", bad, venue=_Venue()) == cap_mod.EXIT_BROKEN


def _zero_yes() -> list[dict]:
    """DERIVED: the venue partition with its one YES flipped to ``no`` (a finalized anomaly)."""
    ms = _markets()
    for m in ms:
        m["result"] = "no"
    return ms


def _lines(path: Path, event: str = EVENT) -> list[dict]:
    if not path.exists():
        return []
    return [r for r in map(json.loads, path.read_text().splitlines()) if r["event"] == event]


def _asked(venue: _Venue) -> set[str]:
    return {parse_qs(urlsplit(u).query)["event_ticker"][0] for u in venue.urls}


def test_a_failed_anomaly_append_leaves_the_anomalous_event_unmarked(tmp_path):
    # Review 3 finding B (PR #2704): the completion line was written BEFORE the anomaly line,
    # so a failed anomaly append marked an anomalous partition done with its anomaly lost.
    # The anomaly line comes first; when it cannot be written the event stays open.
    (tmp_path / "a_file").write_text("")
    bad = str(tmp_path / "a_file" / "anomalies.jsonl")
    rc = _main(tmp_path, "--anomaly-log", bad, venue=_Venue(markets=_zero_yes()))
    assert rc == cap_mod.EXIT_BROKEN
    assert _lines(tmp_path / "complete.jsonl") == []
    # the next run (the log writable again) asks it again, records the anomaly, then marks it
    again = _Venue(markets=_zero_yes())
    assert _main(tmp_path, venue=again) == cap_mod.EXIT_ANOMALY
    assert EVENT in _asked(again)
    (anomaly,) = _lines(tmp_path / "anomalies.jsonl")
    assert anomaly["kind"] == cap_mod.cd.KIND_PARTITION and "0 of 4" in anomaly["reason"]
    (done,) = _lines(tmp_path / "complete.jsonl")
    assert done["verdict"] == cap_mod.cd.PARTITION_ANOMALOUS


def test_a_kill_between_the_anomaly_line_and_the_mark_is_healed_by_the_next_run(
    tmp_path, monkeypatch
):
    # The run dies after the anomaly line landed and before the completion line: the next
    # run asks the event again, writes NO second anomaly line (deduped), and marks it.
    class _Killed(BaseException):
        pass

    def killed(self, event, verdict, *settlement):
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(cap_mod.cd.CompletionLog, "mark", killed)
        with pytest.raises(_Killed):
            _main(tmp_path, venue=_Venue(markets=_zero_yes()))
    assert len(_lines(tmp_path / "anomalies.jsonl")) == 1
    assert _lines(tmp_path / "complete.jsonl") == []
    again = _Venue(markets=_zero_yes())
    assert _main(tmp_path, venue=again) == cap_mod.EXIT_ANOMALY
    assert EVENT in _asked(again)
    assert len(_lines(tmp_path / "anomalies.jsonl")) == 1
    (done,) = _lines(tmp_path / "complete.jsonl")
    assert done["verdict"] == cap_mod.cd.PARTITION_ANOMALOUS


def test_an_unreadable_completion_log_is_broken_and_asks_nothing(tmp_path):
    (tmp_path / "a_dir").mkdir()
    venue = _Venue()
    rc = _main(tmp_path, "--complete-log", str(tmp_path / "a_dir"), venue=venue)
    assert rc == cap_mod.EXIT_BROKEN and venue.urls == []


def test_a_corrupt_middle_line_in_the_completion_log_is_broken_and_asks_nothing(tmp_path, capsys):
    good = json.dumps({"completed_at": "t", "event": "KXSOL-26AUG2909", "verdict": "ok"})
    (tmp_path / "complete.jsonl").write_text(f"{good}\nnot json\n{good}\n")
    venue = _Venue()
    assert _main(tmp_path, venue=venue) == cap_mod.EXIT_BROKEN
    assert venue.urls == [] and venue.built == 0
    out = capsys.readouterr().out
    assert "BROKEN" in out and "line 2" in out


def test_a_torn_last_line_in_the_completion_log_is_not_broken(tmp_path):
    (tmp_path / "complete.jsonl").write_text('{"event": "KXBTC-26AUG29')
    venue = _Venue()
    assert _main(tmp_path, venue=venue) == cap_mod.EXIT_OK
    assert EVENT in {parse_qs(urlsplit(u).query)["event_ticker"][0] for u in venue.urls}
    (line,) = (tmp_path / "complete.jsonl").read_text().splitlines()
    assert json.loads(line)["event"] == EVENT


def test_the_default_completion_log_sits_beside_the_anomaly_log():
    assert cap_mod.DEFAULT_COMPLETE_LOG.parent == cap_mod.DEFAULT_ANOMALY_LOG.parent
    assert cap_mod.DEFAULT_COMPLETE_LOG.name.endswith(".jsonl")


def test_more_events_than_the_cap_is_refused(tmp_path):
    venue = _Venue()
    assert _main(tmp_path, "--cap", "1", venue=venue) == cap_mod.EXIT_REFUSED
    assert venue.urls == []


def test_a_throttle_below_the_floor_is_refused(tmp_path):
    assert _main(tmp_path, "--throttle-s", "0.01") == cap_mod.EXIT_REFUSED


def test_the_lock_is_single_flight(tmp_path):
    with cap_mod.single_flight(tmp_path / "lock"):
        venue = _Venue()
        assert _main(tmp_path, venue=venue) == cap_mod.EXIT_LOCKED
        assert venue.urls == []


# ─────────────────────────────────────────────────────────────────── import allowlist

_ALLOWED_SIBYL = {
    "sibyl.civil",
    "sibyl.reality.determination_store",
    "sibyl.reality.kalshi_determination",
    "sibyl.research",
    # the backfill's GET-only signer and session, for --signed (dro 2026-10-29)
    "sibyl.research.crypto_backfill",
    "sibyl.research.crypto_determinations",
    "sibyl.research.hunt_crypto_split",  # FORWARD ONLY: the committed split's forward_start
}


def _is_module(parent: str, name: str) -> bool:
    try:
        return importlib.util.find_spec(f"{parent}.{name}") is not None
    except ModuleNotFoundError:  # the parent is a plain module: ``name`` is an attribute
        return False


def _sibyl_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.split(".")[0] == "sibyl"}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] == "sibyl":
                found.add(node.module)
                # ``from sibyl.research import X`` imports the SUBMODULE X when one exists: it
                # is recorded whether or not it is allowlisted (the old walk recorded only
                # allowlisted names, so any new submodule import slipped through)
                found |= {
                    f"{node.module}.{a.name}" for a in node.names if _is_module(node.module, a.name)
                }
    return found


@pytest.mark.parametrize("path", [_PATH, _MODULE], ids=["script", "module"])
def test_imports_only_the_allowlisted_sibyl_modules(path):
    imported = _sibyl_imports(path)
    assert imported, "the walk found nothing: it is not looking at the file"
    assert imported <= _ALLOWED_SIBYL, sorted(imported - _ALLOWED_SIBYL)


def test_a_fresh_interpreter_loads_no_exchange_or_order_module():
    import subprocess

    probe = (
        "import json, sys, importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('s', {str(_PATH)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.startswith('sibyl.'))))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=_REPO, capture_output=True, text=True, check=True
    )
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    assert "sibyl.research.crypto_determinations" in loaded
    for banned in ("sibyl.exchanges", "sibyl.execution", "sibyl.trading", "sibyl.domains"):
        assert not [m for m in loaded if m == banned or m.startswith(banned + ".")], banned


def test_no_exchange_client_signer_or_key_is_reachable():
    """No trading client, and no signing HERE: a --signed run signs only through the
    backfill's GET-only ``cb.GetSigner``/``cb.SignedGetSession`` (pinned by the backfill's own
    tests and by the signed tests below)."""
    for path in (_PATH, _MODULE):
        text = path.read_text()
        for needle in ("sibyl.exchanges", "KALSHI_API_KEY", "private_key", "sign("):
            assert needle not in text, (path.name, needle)


# ─────────────────────────────────────────────────────────────────────────── the units


def _ini(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment,method-assign]
    cp.read_string(path.read_text())
    return cp


def test_service_is_a_guarded_oneshot_with_no_install_section():
    text = _SERVICE.read_text()
    svc = _ini(_SERVICE)
    assert svc["Service"]["Type"] == "oneshot"
    # configparser keeps only the LAST of a repeated key, so read every
    # ExecStartPre= line: the zombie guard runs first, then the PG wait.
    pres = [ln.split("=", 1)[1] for ln in text.splitlines() if ln.startswith("ExecStartPre=")]
    assert "ZOMBIE GUARD" in pres[0]
    assert pres[1].endswith("scripts/wait_for_pg.py")
    assert svc["Service"]["WorkingDirectory"] == "/home/sibyl/sibyl"
    assert "EnvironmentFile" in svc["Service"]
    exec_start = svc["Service"]["ExecStart"]
    assert "scripts/crypto_capture_determinations.py" in exec_start
    assert "--lookback-hours" in exec_start
    assert "--dry-run" not in exec_start and "--include-sol" not in exec_start
    assert "Restart" not in svc["Service"]
    assert not re.search(r"^\[Install\]", text, re.MULTILINE)


def test_timer_fires_hourly_in_utc_after_the_margin_and_is_persistent():
    timer = _ini(_TIMER)
    assert timer["Timer"]["OnCalendar"] == "*-*-* *:35:00 UTC"
    assert timer["Timer"]["Persistent"] == "true"
    assert timer["Timer"]["Unit"] == _SERVICE.name
    # 35 minutes past the hour is after the default margin past the close
    assert cap_mod.DEFAULT_MARGIN_MIN < 35


# ─────────────────────────────────────────── --signed (dro 2026-10-29, "Yes, sign it")

KEY_ID = "kid-capture-5e4d3c2b1a09"  # a test key ID; it must never reach any output


@pytest.fixture(scope="module")
def rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key) -> str:
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()  # fmt: skip


def _verifies(key, headers: dict, path: str) -> bool:
    import base64

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    msg = f"{headers['KALSHI-ACCESS-TIMESTAMP']}GET{path}".encode()
    try:
        key.public_key().verify(
            base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]), msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )  # fmt: skip
    except InvalidSignature:
        return False
    return True


_BASIC = {"usage_tier": "basic", "read": {"refill_rate": 200, "bucket_capacity": 600},
          "write": {"refill_rate": 100, "bucket_capacity": 100}, "grants": []}  # fmt: skip
_COSTS = {"default_cost": 10, "endpoint_costs": [
    {"method": "GET", "path": "/trade-api/v2/cfbenchmarks", "cost": 50}]}  # fmt: skip


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class _SignedVenue(_Venue):
    """The venue for a signed run: records each GET's headers and instant, answers the two
    account reads, and ``fail`` (event -> status) on market GETs."""

    def __init__(self, clock: _Clock, *, limits=None, costs=None, **kw) -> None:
        super().__init__(**kw)
        self.clock, self.sent, self.at = clock, [], []
        self.limits = _BASIC if limits is None else limits
        self.costs = _COSTS if costs is None else costs

    def get(self, url: str, headers: dict | None = None) -> _Resp:
        self.sent.append((url, dict(headers or {})))
        self.at.append(self.clock.t)
        path = urlsplit(url).path
        for name, body in (("limits", self.limits), ("endpoint_costs", self.costs)):
            if path.endswith(f"/account/{name}"):
                self.urls.append(url)
                return body if isinstance(body, _Resp) else _Resp(200, body)
        return super().get(url)


def _signed(tmp_path, monkeypatch, rsa_key, *extra, venue=None, clock=None, key=True):
    clock = clock or _Clock()
    if key:
        monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
        monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    else:
        monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
        monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    venue = venue if venue is not None else _SignedVenue(clock)
    rc = cap_mod.main(_args(tmp_path, "--signed", *extra), now=NOW, db=_Db(),
                      client_factory=venue, systemctl_show=_show({}), sleep=clock.sleep,
                      clock=clock.now, floor=_FIXTURE_FLOOR)  # fmt: skip
    return rc, venue


def _no_key_in(text: str, rsa_key) -> None:
    pem = _pem(rsa_key)
    for needle in (KEY_ID, KEY_ID[:8], "BEGIN", "PRIVATE KEY", pem.splitlines()[1][:24]):
        assert needle not in text, needle


def test_a_signed_run_signs_every_get_checks_the_account_first_and_records_the_same_rows(
    tmp_path, monkeypatch, rsa_key, capsys
):
    pub_db = _Db()
    assert cap_mod.main(_args(tmp_path / "pub"), now=NOW, db=pub_db, client_factory=_Venue(),
                        systemctl_show=_show({}), sleep=lambda s: None,
                        floor=_FIXTURE_FLOOR) == 0  # fmt: skip
    capsys.readouterr()
    clock = _Clock()
    db = _Db()
    venue = _SignedVenue(clock)
    monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    rc = cap_mod.main(_args(tmp_path, "--signed"), now=NOW, db=db, client_factory=venue,
                      systemctl_show=_show({}), sleep=clock.sleep, clock=clock.now,
                      floor=_FIXTURE_FLOOR)  # fmt: skip
    out = capsys.readouterr()
    assert rc == cap_mod.EXIT_OK, out.out
    paths = [urlsplit(u).path for u, _ in venue.sent]
    assert paths[:2] == ["/trade-api/v2/account/limits", "/trade-api/v2/account/endpoint_costs"]
    assert set(paths[2:]) == {"/trade-api/v2/markets"} and len(paths) > 3
    for (url, headers), path in zip(venue.sent, paths, strict=True):
        assert headers["KALSHI-ACCESS-KEY"] == KEY_ID and _verifies(rsa_key, headers, path)
    # signing changes nothing the venue's verdict puts in a row (ticker, side, status, value);
    # each row's id and capture instant are its own
    assert [r[1:5] for r in db.rows] == [r[1:5] for r in pub_db.rows] and db.rows
    assert "signed=True auth_refused=False" in out.out
    _no_key_in(out.out + out.err, rsa_key)


def test_every_signed_get_is_at_least_one_second_apart(tmp_path, monkeypatch, rsa_key):
    rc, venue = _signed(tmp_path, monkeypatch, rsa_key)
    assert rc == cap_mod.EXIT_OK
    gaps = [b - a for a, b in zip(venue.at, venue.at[1:], strict=False)]
    assert gaps and min(gaps) >= 1.0  # the account reads included
    assert cap_mod.SIGNED_MIN_GAP_S == 1.0


@pytest.mark.parametrize(("throttle", "refused"), [("0.99", True), ("1.0", False), ("2", False)])
def test_a_signed_run_refuses_a_gap_under_one_second(
    tmp_path, monkeypatch, rsa_key, capsys, throttle, refused
):
    rc, venue = _signed(tmp_path, monkeypatch, rsa_key, "--throttle-s", throttle)
    if refused:
        assert rc == cap_mod.EXIT_REFUSED and venue.sent == [] and venue.built == 0
        assert "at most 1 GET a second" in capsys.readouterr().out
    else:
        assert rc == cap_mod.EXIT_OK


def test_an_unsigned_run_keeps_its_own_floor_and_default(tmp_path):
    args = cap_mod._parser().parse_args(_args(tmp_path))
    assert args.throttle_s is None and args.signed is False  # resolved in main()
    assert _main(tmp_path, "--throttle-s", "0.15") == cap_mod.EXIT_OK


@pytest.mark.parametrize(("limits", "costs", "needle"), [
    ({"read": {"refill_rate": 100}}, None, "refill_rate 100 < 200"),
    (None, {"default_cost": 10, "endpoint_costs": [
        {"method": "GET", "path": "/trade-api/v2/markets", "cost": 20}]}, "fail closed"),
])  # fmt: skip
def test_a_failed_account_check_refuses_and_asks_no_market(
    tmp_path, monkeypatch, rsa_key, capsys, limits, costs, needle
):
    clock = _Clock()
    venue = _SignedVenue(clock, limits=limits, costs=costs)
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key, venue=venue, clock=clock)
    out = capsys.readouterr().out
    assert rc == cap_mod.EXIT_ACCOUNT_CHECK == 11 and needle in out  # LOUD, distinct
    assert all("/account/" in u for u, _ in venue.sent)
    assert not (tmp_path / "TRIPPED").exists()
    lines = _lines(tmp_path / "anomalies.jsonl", event="startup")
    assert [x["kind"] for x in lines] == ["startup"] and needle in lines[0]["reason"]
    # the next hourly run meets the same refusal: one line, not one per run
    _signed(tmp_path, monkeypatch, rsa_key, venue=_SignedVenue(_Clock(), limits=limits,
                                                               costs=costs))  # fmt: skip
    assert len(_lines(tmp_path / "anomalies.jsonl", event="startup")) == 1


def _trip_text(tmp_path) -> str:
    return (tmp_path / "TRIPPED").read_text()


def test_a_refused_key_at_startup_stops_and_writes_an_auth_line(
    tmp_path, monkeypatch, rsa_key, capsys
):
    from sibyl.research.weather_v4 import book_registry as bk

    clock = _Clock()
    venue = _SignedVenue(clock, limits=_Resp(401))
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key, venue=venue, clock=clock)
    out = capsys.readouterr()
    assert rc == cap_mod.EXIT_AUTH == 10
    assert [urlsplit(u).path for u, _ in venue.sent] == ["/trade-api/v2/account/limits"]
    text = _trip_text(tmp_path)
    assert cap_mod.AUTH_TRIP_LINE in text
    assert bk.trip_file_429(text) is None  # the recorders never read it as a peer 429
    _no_key_in(out.out + out.err, rsa_key)
    # and every later run refuses on the file, asking nothing
    rc2, v2 = _signed(tmp_path, monkeypatch, rsa_key)
    assert rc2 == cap_mod.EXIT_TRIPWIRE and v2.sent == []


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_mid_run_stops_at_once(tmp_path, monkeypatch, rsa_key, capsys, status):
    clock = _Clock()
    venue = _SignedVenue(clock, fail={EVENT: status})
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key, venue=venue, clock=clock)
    out = capsys.readouterr()
    assert rc == cap_mod.EXIT_AUTH
    asked = [parse_qs(urlsplit(u).query)["event_ticker"][0]
             for u, _ in venue.sent if "/markets" in u]  # fmt: skip
    assert asked[-1] == EVENT  # nothing asked after the refusal
    assert "auth_refused=True" in out.out and cap_mod.AUTH_TRIP_LINE in _trip_text(tmp_path)
    _no_key_in(out.out + out.err, rsa_key)


def test_an_unsigned_401_is_still_an_event_failure_the_run_moves_past(tmp_path):
    venue = _Venue(fail={EVENT: 401})
    rc = _main(tmp_path, venue=venue)
    assert rc == cap_mod.EXIT_OK and not (tmp_path / "TRIPPED").exists()


def test_a_signed_run_with_no_key_refuses_before_any_request(
    tmp_path, monkeypatch, rsa_key, capsys
):
    rc, venue = _signed(tmp_path, monkeypatch, rsa_key, key=False)
    assert rc == cap_mod.EXIT_REFUSED and venue.built == 0 and venue.sent == []
    assert "KALSHI_KEY_ID is not set" in capsys.readouterr().out


def test_a_signed_dry_run_asks_nothing_and_needs_no_key(tmp_path, monkeypatch, rsa_key):
    rc, venue = _signed(tmp_path, monkeypatch, rsa_key, "--dry-run", key=False)
    assert rc == cap_mod.EXIT_OK and venue.built == 0


def test_the_unit_runs_signed():
    exec_start = _ini(_SERVICE)["Service"]["ExecStart"]
    assert "--signed" in exec_start and "--throttle-s" not in exec_start


@pytest.mark.parametrize("which", ["limits", "costs"])
def test_a_429_on_a_startup_account_read_trips_like_any_429(
    tmp_path, monkeypatch, rsa_key, capsys, which
):
    """tau, #2752: a 429 there was a refusal (exit 2) with no trip file, so the backfill's
    watch never saw it."""
    from sibyl.research.weather_v4 import book_registry as bk

    clock = _Clock()
    venue = _SignedVenue(clock, **{which: _Resp(429)})
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key, venue=venue, clock=clock)
    out = capsys.readouterr().out
    assert rc == cap_mod.EXIT_RATE_LIMITED
    assert f"{cap_mod._TAG} {cap_mod.STARTUP_429_LINE}: " in out
    assert bk.trip_file_429(_trip_text(tmp_path)) is not None  # the recorders DO stop on it
    assert all("/account/" in u for u, _ in venue.sent)
    _no_key_in(out, rsa_key)


def test_a_network_error_in_the_startup_check_is_recorded_not_a_traceback(
    tmp_path, monkeypatch, rsa_key, capsys
):
    class Down(_SignedVenue):
        def get(self, url: str, headers: dict | None = None) -> _Resp:
            raise ConnectionError("down")

    clock = _Clock()
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key, venue=Down(clock), clock=clock)
    out = capsys.readouterr()
    assert rc == cap_mod.EXIT_BREAKER and "STARTUP-FAILURE" in out.out
    assert "Traceback" not in out.err and not (tmp_path / "TRIPPED").exists()
    (line,) = _lines(tmp_path / "anomalies.jsonl", event="startup")
    assert line["reason"].endswith("network error: ConnectionError")


def test_signed_with_include_sol_is_refused_before_any_request(
    tmp_path, monkeypatch, rsa_key, capsys
):
    rc, venue = _signed(tmp_path, monkeypatch, rsa_key, "--include-sol")
    assert rc == cap_mod.EXIT_REFUSED and venue.built == 0 and venue.sent == []
    assert "refuses KXSOL" in capsys.readouterr().out


@pytest.mark.parametrize("err", [ZeroDivisionError("a code bug"), KeyError("x")])
def test_a_code_bug_in_the_startup_check_crashes_with_its_traceback(
    tmp_path, monkeypatch, rsa_key, err
):
    """tau, #2752: only a transport failure is recorded as a network error (exit 3)."""
    from sibyl.research import crypto_backfill as cb

    def bug(*a, **k):
        raise err

    monkeypatch.setattr(cb, "account_problem", bug)
    with pytest.raises(type(err)):
        _signed(tmp_path, monkeypatch, rsa_key)
    assert _lines(tmp_path / "anomalies.jsonl", event="startup") == []


def test_an_httpx_timeout_in_the_startup_check_is_recorded(tmp_path, monkeypatch, rsa_key, capsys):
    import httpx

    from sibyl.research import crypto_backfill as cb

    def timeout(*a, **k):
        raise httpx.ConnectTimeout("slow")

    monkeypatch.setattr(cb, "account_problem", timeout)
    rc, _ = _signed(tmp_path, monkeypatch, rsa_key)
    assert rc == cap_mod.EXIT_BREAKER and "network error: ConnectTimeout" in capsys.readouterr().out
