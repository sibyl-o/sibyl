"""The crypto determination capture's TRAIN mode (``sibyl.research.crypto_train_determinations``
and ``scripts/crypto_train_determinations.py``; tau 2026-10-29, option 3): the range rule, the
historical allowlist, the FILE store (``venue_determination``'s columns plus ``split_sha256``
and ``role``), the shared batch lock, the live-job watch, its own 429 trip file, and signing.
FAKES ONLY: no Kalshi, no gmk, no systemctl.

Market objects are the venue's bytes from the 2026-10-27 probe's ``historical_listing``
(``fixtures/crypto_backfill_probe_2026-10-27.json``), RE-DATED to a TRAIN day (2025-05-12,
event hour 12): the probe's event sits on the split's excluded day, which TRAIN mode refuses.
"""

from __future__ import annotations

import base64
import dataclasses
import fcntl
import importlib.util
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from sibyl.reality import determination_store as ds
from sibyl.research import crypto_backfill as cb
from sibyl.research import crypto_train_determinations as ctd
from sibyl.research import hunt_crypto_split as hcs

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "crypto_train_determinations.py"
_PROBE = Path(__file__).parent / "fixtures" / "crypto_backfill_probe_2026-10-27.json"
_M076_TEST = Path(__file__).parent / "test_migration_076_research_determination.py"

PROBE_EVENT_PART = "26JUL1517"
TRAIN_EVENT_PART = "25MAY1212"
EVENT = f"KXBTC-{TRAIN_EVENT_PART}"
DAY = "2025-05-12"
PROBE_DAY = "2026-07-15"


def _load(name: str, path: Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


script = _load("crypto_train_determinations_script", _SCRIPT)
bf = script.bf


def _markets() -> list[dict]:
    raw = json.dumps(json.loads(_PROBE.read_text())["historical_listing"]["markets"])
    # the event AND its dates (close_time and the rest): the screen reads both
    return json.loads(raw.replace(PROBE_EVENT_PART, TRAIN_EVENT_PART).replace(PROBE_DAY, DAY))


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any) -> None:
    """No real gmk path or reader: the capture's trip file default under a tmp dir, the
    watch's readers idle (each test of the watch passes its own)."""
    base = tmp_path_factory.mktemp("gmk")
    monkeypatch.setattr(bf, "DEFAULT_PEER_TRIP_FILE", base / "capture.429-TRIPPED")
    monkeypatch.setattr(bf.cap, "DEFAULT_TRIP_FILE", base / "capture.429-TRIPPED")
    monkeypatch.setattr(bf, "read_unit_state", lambda unit: "inactive")
    monkeypatch.setattr(bf, "read_timer_next", lambda timer: (True, None))
    monkeypatch.setattr(bf, "read_journal", lambda unit, cursor, since: ([], cursor))
    monkeypatch.setattr(bf, "read_lock_held", lambda path: False)


class _Resp:
    def __init__(self, status_code: int, body: object = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        return self._body


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class _Venue:
    """The historical listing: the re-dated event's markets (plus ``extra`` on its page),
    every other event none, and ``fail`` (event -> status); the two account reads."""

    def __init__(self, clock: _Clock | None = None, fail: dict[str, int] | None = None,
                 limits: Any = None, extra: list | None = None) -> None:  # fmt: skip
        self.extra = extra or []
        self.clock = clock or _Clock()
        self.fail = fail or {}
        self.sent: list[tuple[str, dict, float]] = []
        self.built = 0
        self.limits = limits

    def __call__(self, timeout_s: float) -> _Venue:
        self.built += 1
        return self

    def __enter__(self) -> _Venue:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str, headers: dict | None = None) -> _Resp:
        self.sent.append((url, dict(headers or {}), self.clock.t))
        path = urlsplit(url).path
        if path.endswith("/account/limits"):
            if self.limits is not None:
                return self.limits
            return _Resp(200, {"read": {"refill_rate": 200, "bucket_capacity": 600}})
        if path.endswith("/account/endpoint_costs"):
            return _Resp(200, {"default_cost": 10, "endpoint_costs": []})
        event = parse_qs(urlsplit(url).query)["event_ticker"][0]
        if event in self.fail:
            return _Resp(self.fail[event])
        page = [*_markets(), *self.extra] if event == EVENT else []
        return _Resp(200, {"cursor": "", "markets": page})


_HEALTHY = {"LoadState": "loaded", "ActiveState": "active", "ExecMainStatus": "0"}


def _main(base: Path, *extra: str, venue: _Venue | None = None, clock: _Clock | None = None,
          **kw: Any) -> tuple[int, _Venue]:  # fmt: skip
    clock = clock or (venue.clock if venue is not None else _Clock())
    venue = venue if venue is not None else _Venue(clock)
    argv = ["--train-range", f"{DAY}..{DAY}", "--data-base", str(base), *extra]
    rc = script.main(argv, client_factory=venue, systemctl_show=lambda u: dict(_HEALTHY),
                     sleep=clock.sleep, clock=clock.now, wall=lambda: 1.79e9 + clock.t,
                     **{"unit_state": lambda u: "inactive", **kw})  # fmt: skip
    return rc, venue


def _paths(base: Path) -> ctd.TrainPaths:
    return ctd.train_paths(base / hcs.load_crypto_split().train_root)


def _rows(base: Path) -> list[dict]:
    p = _paths(base).rows
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# ── the range ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("start", "end", "needle"), [
    ("2025-05-08", "2025-05-12", "precedes 2025-05-09"),  # the rule regime start
    ("2025-05-09", "2026-06-22", "after train_end 2026-06-21"),
    ("2025-05-13", "2025-05-12", "is after end"),
])  # fmt: skip
def test_the_range_rule(start: str, end: str, needle: str) -> None:
    split = hcs.load_crypto_split()
    why = ctd.train_range_problem(date.fromisoformat(start), date.fromisoformat(end), split,
                                  regime_start=script.RULE_REGIME_START)  # fmt: skip
    assert why is not None and needle in why


def test_the_range_bounds_are_inclusive() -> None:
    split = hcs.load_crypto_split()
    # the bound IS hunt_crypto's (#2756), never a second literal
    from sibyl.civil import Basis, civil_day
    from sibyl.research.hunt_crypto import CRYPTO_RULE_REGIME_START

    day = civil_day(CRYPTO_RULE_REGIME_START, Basis.KALSHI_ET)
    assert script.RULE_REGIME_START == day == date(2025, 5, 9)
    assert (
        "date(20" not in (_REPO / "src/sibyl/research/crypto_train_determinations.py").read_text()
    )
    rs = script.RULE_REGIME_START
    assert (
        ctd.train_range_problem(date(2025, 5, 9), split.train_end, split, regime_start=rs) is None
    )


def test_a_holdout_or_excluded_date_is_refused_even_if_train_end_moved() -> None:
    """Defensive: TRAIN ends before the holdout today, but the check never assumes it."""
    split = hcs.load_crypto_split()
    wide = dataclasses.replace(split, train_end=date(2026, 12, 31))
    rs = script.RULE_REGIME_START
    assert "inside the holdout" in (ctd.train_range_problem(
        date(2026, 6, 20), date(2026, 6, 23), wide, regime_start=rs) or "")  # fmt: skip
    ex = min(split.excluded_holdout_days)
    odd = dataclasses.replace(wide, holdout_start=date(2027, 1, 1), holdout_end=date(2027, 1, 2))
    assert "excluded day" in (ctd.train_range_problem(ex, ex, odd, regime_start=rs) or "")


def test_the_cli_refuses_a_bad_range_asking_nothing(tmp_path: Path, capsys) -> None:
    v = _Venue()
    rc = script.main(["--train-range", "2025-05-07..2025-05-08", "--data-base", str(tmp_path)],
                     client_factory=v)  # fmt: skip
    assert rc == script.EXIT_REFUSED and v.built == 0 and v.sent == []
    assert "precedes 2025-05-09" in capsys.readouterr().out


def test_a_day_is_its_48_hourly_events() -> None:
    evs = ctd.range_events(("KXBTC", "KXETH"), date(2025, 5, 12), date(2025, 5, 12))
    assert len(evs) == 48 and EVENT in evs
    assert all(re.fullmatch(r"KX(BTC|ETH)-25MAY12\d\d", e) for e in evs[:24] + evs[24:])


# ── the allowlist ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("url", "ok"), [
    (ctd.train_list_url(EVENT), True),
    (ctd.train_list_url(EVENT, "abc"), True),
    ("https://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=" + EVENT, False),
    (ctd.train_list_url(EVENT) + "&status=settled", False),
    ("https://api.elections.kalshi.com/trade-api/v2/historical/markets?limit=200", False),
    ("http://api.elections.kalshi.com/trade-api/v2/historical/markets?event_ticker=" + EVENT,
     False),
    ("https://example.com/trade-api/v2/historical/markets?event_ticker=" + EVENT, False),
    ("https://api.elections.kalshi.com/trade-api/v2/historical/markets/X?event_ticker=" + EVENT,
     False),
])  # fmt: skip
def test_the_train_allowlist_is_the_historical_listing_only(url: str, ok: bool) -> None:
    from sibyl.research import crypto_determinations as cd

    if ok:
        assert ctd.guard_train_url(url) == url
        cb.guard_signed_url(url)  # the signed session admits it too
    else:
        with pytest.raises(cd.ForbiddenRequest):
            ctd.guard_train_url(url)


# ── the file store ─────────────────────────────────────────────────────────────────────────


def test_the_row_columns_are_venue_determinations_plus_two() -> None:
    """The clone pin (tau): the column set is the PG table's, from the migrations' own DDL
    (069 + 070 + 073 + 074, as the 076 clone test reads it) AND from the store's INSERT, so a
    column added to the forward store fails here."""
    m076 = _load("test_migration_076_for_train", _M076_TEST)
    assert list(ctd.VD_COLUMNS) == list(m076._venue_columns_after_074())
    insert_cols = re.search(r"\((.*?)\)\s*VALUES", ds._insert_sql(ds.VENUE_TABLE), re.S)
    assert insert_cols is not None
    inserted = [c.strip() for c in insert_cols.group(1).split(",")]
    assert sorted(inserted) == sorted(set(ctd.VD_COLUMNS) - {"created_at"})  # the DB default
    assert ctd.TRAIN_COLUMNS == (*ctd.VD_COLUMNS, "split_sha256", "role")


def test_a_run_writes_train_rows_marks_the_event_and_reruns_ask_nothing(
    tmp_path: Path, capsys
) -> None:
    rc, v = _main(tmp_path)
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out
    split = hcs.load_crypto_split()
    rows = _rows(tmp_path)
    assert len(rows) == len(_markets()) == 9
    for r in rows:
        assert set(r) == set(ctd.TRAIN_COLUMNS)
        assert r["split_sha256"] == split.sha256 and r["role"] == "train"
        assert r["domain"] == "crypto" and r["requested_ticker"].startswith(EVENT + "-")
        assert r["venue_status"] == "finalized" and r["attachment"] == "confirmed"
    asked = {urlsplit(u).path for u, _, _ in v.sent}
    assert asked == {"/trade-api/v2/historical/markets"}  # only the historical listing
    assert len(v.sent) == 48  # one page per event of the day
    done = json.loads(_paths(tmp_path).complete.read_text().splitlines()[0])
    assert done["event"] == EVENT
    # a second run asks NOTHING: the event is complete and the 47 unlisted hours are terminal
    rc2, v2 = _main(tmp_path)
    assert rc2 == script.EXIT_OK and v2.sent == [] and len(_rows(tmp_path)) == 9
    unlisted = _paths(tmp_path).unlisted.read_text().splitlines()
    assert len(unlisted) == 47 and all(json.loads(x)["verdict"] == "unlisted" for x in unlisted)
    # --retry-unlisted asks those 47 again, and never re-marks them
    rc3, v3 = _main(tmp_path, "--retry-unlisted")
    assert rc3 == script.EXIT_OK and len(v3.sent) == 47
    assert len(_paths(tmp_path).unlisted.read_text().splitlines()) == 47


def test_the_rows_live_under_the_train_root_never_in_postgres(tmp_path: Path) -> None:
    _main(tmp_path)
    root = tmp_path / hcs.load_crypto_split().train_root
    assert _paths(tmp_path).root == root / "determinations"
    assert _paths(tmp_path).rows.exists()
    assert ctd.TrainDeterminationStore.table == "crypto_train_determination_files"


def test_a_train_root_resolving_into_the_holdout_is_refused(tmp_path: Path, capsys) -> None:
    split = hcs.load_crypto_split()
    (tmp_path / split.holdout_root).mkdir(parents=True)
    (tmp_path / split.train_root).mkdir(parents=True)
    (tmp_path / split.train_root / "determinations").symlink_to(tmp_path / split.holdout_root)
    rc, v = _main(tmp_path)
    assert rc == script.EXIT_REFUSED and v.sent == [] and "HOLDOUT" in capsys.readouterr().out


# ── one bulk job at a time ─────────────────────────────────────────────────────────────────


def test_the_backfills_batch_lock_holds_the_train_capture_off(tmp_path: Path, capsys) -> None:
    root = tmp_path / hcs.load_crypto_split().train_root
    root.mkdir(parents=True)
    assert bf.BATCH_LOCK_NAME == "backfill.lock"
    with open(root / bf.BATCH_LOCK_NAME, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # as a running backfill holds it
        rc, v = _main(tmp_path)
    assert rc == script.EXIT_LOCKED and v.sent == []
    assert "another bulk job holds" in capsys.readouterr().out


# ── the live-job watch ─────────────────────────────────────────────────────────────────────


def test_every_get_waits_on_the_watch_and_a_busy_capture_is_yielded_to(tmp_path: Path) -> None:
    states = iter(["active"] * 3 + ["inactive"] * 400)
    clock = _Clock()
    rc, v = _main(tmp_path, clock=clock, venue=_Venue(clock),
                  unit_state=lambda u: next(states))  # fmt: skip
    assert rc == script.EXIT_OK
    assert min(at for _, _, at in v.sent) >= 100.0 + 3 * 5.0 + 60.0  # nothing while busy


def test_a_peer_429_in_the_journal_stops_the_run_with_nothing_stored(
    tmp_path: Path, capsys
) -> None:
    line = "crypto-determinations EVENT-FAILURE event=KXBTC-26OCT2903 reason=HTTP 429"
    rc, v = _main(tmp_path, journal=lambda unit, cursor, since: (
        [(1, line)] if unit == bf.CAPTURE_UNIT else [], "c"))  # fmt: skip
    assert rc == script.EXIT_TRIPWIRE and v.sent == [] and _rows(tmp_path) == []
    assert "TRIPWIRE (mid-run)" in capsys.readouterr().out


def test_gets_are_at_least_one_second_apart(tmp_path: Path) -> None:
    _rc, v = _main(tmp_path)
    ats = [at for _, _, at in v.sent]
    assert min(b - a for a, b in zip(ats, ats[1:], strict=False)) >= 1.0
    rc, _ = _main(tmp_path / "x", "--throttle-s", "0.99")
    assert rc == script.EXIT_REFUSED


# ── its own 429 ────────────────────────────────────────────────────────────────────────────


def test_a_429_writes_only_its_own_trip_file_and_the_next_run_refuses(tmp_path: Path) -> None:
    rc, _ = _main(tmp_path, venue=_Venue(fail={EVENT: 429}))
    trip = _paths(tmp_path).trip
    assert rc == script.EXIT_RATE_LIMITED and "HTTP 429" in trip.read_text()
    assert not bf.cap.DEFAULT_TRIP_FILE.exists()  # never the forward capture's
    rc2, v2 = _main(tmp_path)
    assert rc2 == script.EXIT_TRIPWIRE and v2.sent == []


def test_no_recorder_reads_the_train_trip_file_and_the_backfill_does() -> None:
    """A batch job's 429 trips only itself (the 10-27 lesson): the recorders' registry never
    names it; the backfill (the other bulk job, same IP) adds it to its peers."""
    from sibyl.research.weather_v4.book_registry import load_registry

    for name, prof in load_registry().items():
        assert not [t for t in prof.peer_trip_files if t.name == ctd.TRIP_NAME], name
    src = (_REPO / "scripts" / "crypto_backfill.py").read_text()
    assert "train_trip = ctd.train_paths(router.train.root).trip" in src
    assert "peers = [DEFAULT_PEER_TRIP_FILE, train_trip, *(args.peer_trip_file or [])]" in src


# ── signed ─────────────────────────────────────────────────────────────────────────────────

KEY_ID = "kid-train-7a6b5c4d3e2f"


@pytest.fixture(scope="module")
def rsa_key() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key: Any) -> str:
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()  # fmt: skip


def _verifies(key: Any, headers: dict, path: str) -> bool:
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


def test_a_signed_run_checks_the_account_and_signs_every_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    rc, v = _main(tmp_path, "--signed")
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out
    paths = [urlsplit(u).path for u, _, _ in v.sent]
    assert paths[:2] == ["/trade-api/v2/account/limits", "/trade-api/v2/account/endpoint_costs"]
    for (_u, h, _), p in zip(v.sent, paths, strict=True):
        assert h["KALSHI-ACCESS-KEY"] == KEY_ID and _verifies(rsa_key, h, p)
    ats = [at for _, _, at in v.sent]
    assert min(b - a for a, b in zip(ats, ats[1:], strict=False)) >= 1.0
    for needle in (KEY_ID, KEY_ID[:8], "BEGIN", "PRIVATE KEY"):
        assert needle not in out


def test_a_signed_401_at_startup_is_an_auth_stop_in_its_own_trip_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any
) -> None:
    monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    rc, v = _main(tmp_path, "--signed", venue=_Venue(limits=_Resp(401)))
    assert rc == script.EXIT_AUTH and len(v.sent) == 1
    assert script.AUTH_TRIP_LINE in _paths(tmp_path).trip.read_text()


def test_a_dry_run_builds_no_client(tmp_path: Path, capsys) -> None:
    rc, v = _main(tmp_path, "--dry-run")
    assert rc == script.EXIT_OK and v.built == 0
    assert "planned_events=48" in capsys.readouterr().out


def test_the_backfills_own_429_file_stops_a_train_run(tmp_path: Path, capsys) -> None:
    root = tmp_path / hcs.load_crypto_split().train_root
    root.mkdir(parents=True)
    (root / bf.TRIP_FILE_NAME).write_text("2026-10-29T20:00:00+00:00 HTTP 429\n")
    rc, v = _main(tmp_path)
    assert rc == script.EXIT_TRIPWIRE and v.sent == []
    assert bf.TRIP_FILE_NAME in capsys.readouterr().out


def _vd(ticker: str, **kw: Any) -> Any:
    from datetime import UTC, datetime

    from sibyl.reality.kalshi_determination import VenueDetermination

    base = {"venue_ticker": ticker, "venue_result": "yes", "venue_status": "finalized",
            "venue_expiration_value": "1", "fetched_at": datetime.now(UTC), "http_status": 200,
            "fetch_error": None, "source_url": "u", "venue": "kalshi",
            "requested_ticker": ticker, "venue_settlement_value": "1",
            "venue_rules_primary": "r"}  # fmt: skip
    return VenueDetermination(**{**base, **kw})


@pytest.mark.parametrize(("kw", "final"), [
    ({}, True),
    ({"venue_status": "determined"}, False),  # a result that can still move
    ({"venue_result": ""}, False),  # no verdict yet
    ({"venue_ticker": "KXBTC-25MAY1212-T9"}, False),  # the venue echoed another ticker
    ({"fetch_error": "HTTP 500"}, False),
    ({"venue_status": "FINALIZED"}, True),  # lower(), as the SQL
])  # fmt: skip
def test_only_a_usable_finalized_row_is_final(tmp_path: Path, kw: dict, final: bool) -> None:
    store = ctd.TrainDeterminationStore(tmp_path / "rows.jsonl", split_sha256="s")
    summary = store.record_many([_vd("KXBTC-25MAY1212-T1", **kw)], domain="crypto")
    assert summary.n_recorded == 1
    assert (store.final_tickers() == {"KXBTC-25MAY1212-T1"}) is final
    assert (summary.terminal_tickers == {"KXBTC-25MAY1212-T1"}) is final


def test_a_failed_append_counts_every_row_failed_and_none_terminal(tmp_path: Path) -> None:
    (tmp_path / "rows.jsonl").mkdir()  # a directory where the file goes: the append fails
    store = ctd.TrainDeterminationStore(tmp_path / "rows.jsonl", split_sha256="s")
    s = store.record_many([_vd("KXBTC-25MAY1212-T1"), _vd("KXBTC-25MAY1212-T2")], domain="c")
    assert (s.n_failed, s.n_recorded, s.terminal_tickers) == (2, 0, set())


# ── #2757 review: the ANSWER is screened (a holdout-dated stray leaves nothing) ─────────────

#: tau's probe: a HOLDOUT-dated stray on the in-range event's page, with an outcome.
HOLDOUT_STRAY = {
    "ticker": "KXBTC-26JUL0112-B999", "event_ticker": "KXBTC-26JUL0112",
    "close_time": "2026-07-01T16:00:00Z", "status": "finalized", "result": "yes",
    "expiration_value": "123456.78", "settlement_value_dollars": "1.0000",
    "settlement_ts": "2026-07-01T16:05:00Z", "strike_type": "between",
}  # fmt: skip


def _in_range(**kw: Any) -> dict:
    m = dict(_markets()[0])
    m.update(kw)
    return m


@pytest.mark.parametrize("stray", [
    HOLDOUT_STRAY,
    # keyed under the event, but CLOSING in the holdout
    _in_range(close_time="2026-07-01T16:00:00Z", expiration_value="123456.78"),
    # keyed under the event by ticker, another event_ticker
    _in_range(event_ticker="KXBTC-26JUL0112", expiration_value="123456.78"),
    # a ticker naming another (holdout) event under this event_ticker
    _in_range(ticker="KXBTC-26JUL0112-B999", expiration_value="123456.78"),
    # a ticker naming ANOTHER IN-RANGE event (only the ticker prefix check sees it)
    _in_range(ticker="KXBTC-25MAY1213-T1", expiration_value="123456.78"),
    "not a market",
])  # fmt: skip
def test_a_stray_leaves_no_outcome_anywhere(tmp_path: Path, capsys, stray: Any) -> None:
    rc, _ = _main(tmp_path, venue=_Venue(extra=[stray]))
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out  # an event failure, never exit 6 (re-fetched forever)
    p = _paths(tmp_path)
    texts = {"stdout": out}
    for name in ("rows", "anomalies", "complete", "unlisted"):
        f = getattr(p, name)
        texts[name] = f.read_text() if f.exists() else ""
    for where, text in texts.items():
        for needle in ("26JUL01", "123456.78", "2026-07-01"):
            assert needle not in text, (where, needle)
    assert _rows(tmp_path) == []  # the whole event is refused: none of its markets stored
    assert EVENT not in texts["complete"]
    (line,) = [json.loads(x) for x in texts["anomalies"].splitlines()
               if json.loads(x)["event"] == EVENT]  # fmt: skip
    assert line["reason"] == ctd.SCREEN_REFUSAL and line["evidence"] == []
    assert f"EVENT-FAILURE event={EVENT} reason={ctd.SCREEN_REFUSAL}" in out


@pytest.mark.parametrize("url", [
    ctd.train_list_url(EVENT).replace("limit=200", "limit=100"),
    ctd.train_list_url(EVENT) + "&event_ticker=" + EVENT,  # a repeated key
    ctd.train_list_url("KXSOL-25MAY1212"),  # not an allowed series
    ctd.train_list_url("KXBTC-2025MAY1212"),  # not an event's shape
])  # fmt: skip
def test_the_train_allowlist_has_the_backfills_checks(url: str) -> None:
    from sibyl.research import crypto_determinations as cd

    with pytest.raises(cd.ForbiddenRequest):
        ctd.guard_train_url(url)


@pytest.mark.parametrize("close_time", [
    "9999-12-31T23:59:00-12:00",  # parses, then overflows converting to ET (tau, #2757)
    "0001-01-01T00:00:00+14:00",
])  # fmt: skip
def test_an_absurd_close_time_refuses_the_event_and_the_run_goes_on(
    tmp_path: Path, capsys, close_time: str
) -> None:
    rc, v = _main(tmp_path, venue=_Venue(extra=[_in_range(close_time=close_time)]))
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out  # no crash: refused, and every later event still asked
    assert len(v.sent) == 48 and _rows(tmp_path) == []
    assert f"EVENT-FAILURE event={EVENT} reason={ctd.SCREEN_REFUSAL}" in out
