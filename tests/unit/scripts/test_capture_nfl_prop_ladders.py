from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sibyl.domains.nfl_props.series import load_series
from sibyl.exchanges.kalshi.client import ContractNotFoundError

SPEC = importlib.util.spec_from_file_location(
    "capture_nfl_prop_ladders",
    Path(__file__).resolve().parents[3] / "scripts" / "capture_nfl_prop_ladders.py",
)
mod = importlib.util.module_from_spec(SPEC)
# Register before exec: @dataclass on py3.13 resolves cls.__module__ via
# sys.modules, which is None (crashes _is_type) for an unregistered module —
# same fix already applied in test_ci_fail_dispatch.py / test_killswitch_event_dispatch.py.
sys.modules["capture_nfl_prop_ladders"] = mod
SPEC.loader.exec_module(mod)


def _mkt(ticker, event, bid, ask, bsz=20, asz=500, status="active"):
    return {
        "ticker": ticker,
        "event_ticker": event,
        "status": status,
        "yes_bid": bid,
        "yes_ask": ask,
        "yes_bid_size": bsz,
        "yes_ask_size": asz,
        "last_price": bid,
        "volume": 10,
        "open_interest": 9,
        "strike_type": "greater",
        "floor_strike": 349.5,
        "market_type": "binary",
        "title": "",
        "expiry": None,
    }


class FakeDb:
    def __init__(self):
        self.snaps, self.unresolved = [], []


def test_capture_once_writes_parsed_resolved_rungs(monkeypatch):
    series = load_series()
    client = MagicMock()

    async def _markets(*, series_ticker, status=None, **kw):
        if series_ticker == "KXNFLPASSYDS":
            return [
                _mkt("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9),
                _mkt(
                    "KXNFLPASSYDS-26SEP10SFLAR-SFZZUNKNOWN99-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9
                ),
            ]
        return []

    client.get_markets = AsyncMock(side_effect=_markets)
    db = FakeDb()
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: d.unresolved.append(a))
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834" if t.surname == "PURDY" else None
    resolver.last_reason = "no_match"

    stats = asyncio.run(
        mod.capture_once(
            client,
            db,
            series=series,
            season=2026,
            now=datetime(2026, 9, 8, 15, tzinfo=UTC),
            resolver=resolver,
        )
    )
    assert stats.markets == 2 and stats.written == 2 and stats.unresolved == 1
    assert {s.gsis_id for s in db.snaps} == {
        "00-0037834",
        None,
    }  # unresolved rows are STILL recorded
    assert db.snaps[0].source == "live" and db.snaps[0].yes_ask_size == 500
    assert db.unresolved[0][:3] == (2026, "SF", "SFZZUNKNOWN99")


def test_capture_writes_a_row_when_the_venue_sends_a_null_quote(monkeypatch):
    """The venue sends the KEY with a null VALUE for an untraded rung, so
    ``int(m.get("yes_bid", 0))`` was ``int(None)`` — a TypeError that killed the whole
    hour's capture over one dead strike. Mutation (2026-08-30): restoring the dict
    default raises TypeError here."""
    series = load_series()
    m = _mkt("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9)
    m.update(yes_bid=None, yes_ask=None, yes_bid_size=None, last_price=None, open_interest=None)
    client = MagicMock()
    client.get_markets = AsyncMock(
        side_effect=lambda *, series_ticker, status=None, **kw: (
            [m] if series_ticker == "KXNFLPASSYDS" else []
        )
    )
    db = FakeDb()
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: None)
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834"

    stats = asyncio.run(
        mod.capture_once(
            client,
            db,
            series=series,
            season=2026,
            now=datetime(2026, 9, 8, 15, 42, 7, tzinfo=UTC),
            resolver=resolver,
        )
    )

    assert stats.written == 1
    row = db.snaps[0]
    assert (row.yes_bid, row.yes_ask, row.yes_bid_size, row.last_price, row.open_interest) == (
        0,
        0,
        0,
        0,
        0,
    )
    assert row.yes_ask_size == 500 and row.volume == 10  # the real values are untouched


def test_exit_code_2_when_nothing_listed_or_nothing_written():
    C = mod.CaptureStats
    assert mod.exit_code(C(markets=5, written=0, unparsed=5), in_season=True) == 2
    assert mod.exit_code(C(markets=5, written=5, unparsed=0), in_season=True) == 0
    assert mod.exit_code(C(markets=0, written=0), in_season=True) == 2  # empty slate in season


def test_empty_slate_is_a_detection_only_in_season(caplog):
    """Ruling 32: the hourly timer would otherwise page ~4,000 times Feb-Aug.

    Mutation (2026-08-30): ignoring ``in_season`` (returning 2 on markets == 0) makes
    the off-season case return 2 and this test reddens.
    """
    C = mod.CaptureStats
    assert mod.exit_code(C(markets=0, written=0), in_season=True) == 2
    with caplog.at_level(logging.WARNING, logger="nfl_props.capture"):
        assert mod.exit_code(C(markets=0, written=0), in_season=False) == 0
    assert any("off-season, not a detection" in r.getMessage() for r in caplog.records)
    # listed-but-unwritten is drift no season explains — still 2 out of season
    assert mod.exit_code(C(markets=5, written=0), in_season=False) == 2


def test_in_season_asks_the_schedule_for_a_kickoff_within_seven_days():
    """The boundary comes from `games`, not a hard-coded month range — and an EMPTY
    schedule is can't-answer, not off-season (panel pass 2): [] for the 7-day window
    triggers a ±180-day probe; [] there too returns True (fail toward detection)."""
    now = datetime(2026, 2, 3, 12, tzinfo=UTC)
    seen: list = []

    class Db(FakeDb):
        def __init__(self, responses):
            super().__init__()
            self._responses = list(responses)

        def fetch_all_dicts(self, q, p=None):
            seen.append((q, p))
            return self._responses.pop(0)

    # a kickoff inside 7 days: one query, True
    assert mod._in_season(Db([[{"?column?": 1}]]), now) is True
    # no kickoff in 7 days but a real schedule around: genuinely off-season
    assert mod._in_season(Db([[], [{"?column?": 1}]]), now) is False
    # schedule empty in BOTH windows: can't answer — IN season, stays a detection
    assert mod._in_season(Db([[], []]), now) is True
    assert mod.IN_SEASON_LOOKAHEAD_DAYS == 7
    q, params = seen[0]
    assert q == "SELECT 1 FROM games WHERE kickoff BETWEEN %s AND %s LIMIT 1"
    assert params == (now, datetime(2026, 2, 10, 12, tzinfo=UTC))
    # the wide probe uses the SAME query shape with the ±180-day window
    q2, params2 = seen[2]
    assert q2 == q
    assert params2 == (datetime(2025, 8, 7, 12, tzinfo=UTC), datetime(2026, 8, 2, 12, tzinfo=UTC))


def test_exit_code_is_one_when_the_sweep_errored(monkeypatch):
    """Ruling 29: a sweep error is BREAKAGE (1) and outranks a clean-looking capture.

    Mutation (2026-08-30): dropping the ``sweep_errors`` branch from exit_code returns
    0 for the first case and 2 for the second, and this test reddens.
    """
    C = mod.CaptureStats
    assert mod.exit_code(C(markets=5, written=5, sweep_errors=1), in_season=True) == 1
    # ... and it outranks the DETECTION too — broken instrument beats empty slate
    assert mod.exit_code(C(markets=0, written=0, sweep_errors=3), in_season=True) == 1
    # ... and it is not silenced by the off-season branch either
    assert mod.exit_code(C(markets=0, written=0, sweep_errors=3), in_season=False) == 1
    assert mod.exit_code(C(markets=5, written=5, sweep_errors=0), in_season=True) == 0
    # the final `capture:` line is the dataclass repr, so the count is IN it
    assert "sweep_errors=2" in repr(mod.CaptureStats(sweep_errors=2))


def test_sweep_counts_an_unreadable_ticker_as_an_error(monkeypatch):
    """One ticker raises; the sweep keeps going for the others AND reports errors=1.

    Before this the blanket ``except Exception`` logged and dropped the failure, so a
    sweep that failed on every ticker still exited 0.
    """
    now = datetime(2026, 9, 14, 12, tzinfo=UTC)
    quiet = datetime(2026, 9, 14, tzinfo=UTC)
    rows = [
        {"ticker": "T-BOOM", "first_seen": quiet, "last_seen": now - timedelta(hours=4)},
        {"ticker": "T-OK", "first_seen": quiet, "last_seen": now - timedelta(hours=4)},
    ]
    db = _QuietDb(rows)

    async def _get_market(ticker):
        if ticker == "T-BOOM":
            raise RuntimeError("upstream 500")
        return {
            "ticker": "T-OK",
            "event_ticker": "E",
            "result": "yes",
            "expiration_value": "",
            "settlement_value": "1.0000",
            "settlement_ts": "2026-09-14T03:40:00Z",
            "close_time": "2026-09-14T00:35:00Z",
        }

    client = MagicMock()
    client.get_market = AsyncMock(side_effect=_get_market)
    monkeypatch.setattr(mod, "write_results", lambda d, rows_: len(rows_))

    sweep = asyncio.run(mod.sweep_results(client, db, now=now))

    assert sweep.errors == 1
    assert sweep.written == 1 and sweep.rotated_out == 0  # the healthy ticker still landed
    assert (
        mod.exit_code(
            mod.CaptureStats(markets=2, written=2, sweep_errors=sweep.errors), in_season=True
        )
        == 1
    )


def test_captured_at_is_truncated_to_the_hour(monkeypatch):
    """A manual re-run inside the same hour must CONFLICT (idempotent), not duplicate."""
    series = load_series()
    client = MagicMock()
    client.get_markets = AsyncMock(
        side_effect=lambda *, series_ticker, status=None, **kw: (
            [_mkt("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9)]
            if series_ticker == "KXNFLPASSYDS"
            else []
        )
    )
    db = FakeDb()
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: None)
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834"
    asyncio.run(
        mod.capture_once(
            client,
            db,
            series=series,
            season=2026,
            now=datetime(2026, 9, 8, 15, 42, 7, tzinfo=UTC),
            resolver=resolver,
            clock=lambda: datetime(2026, 9, 8, 15, 42, 9, tzinfo=UTC),
        )
    )
    assert db.snaps[0].captured_at == datetime(2026, 9, 8, 15, 0, 0, tzinfo=UTC)
    # ... but observed_at keeps the REAL per-read instant (Ruling 31 + pass 2): the
    # :07 timer's quote must not pass a 15:00 anchor cutoff via its bucket, and a
    # slow run must not stamp a late read with the run-START time either.
    assert db.snaps[0].observed_at == datetime(2026, 9, 8, 15, 42, 9, tzinfo=UTC)


def test_observed_at_is_sampled_per_response_not_per_run(monkeypatch):
    """Panel pass 2: two series read at different instants carry DIFFERENT
    observed_at stamps; run-start stamping would pin both to the first tick."""
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: None)
    ticks = [
        datetime(2026, 9, 8, 15, 42, 8, tzinfo=UTC),
        datetime(2026, 9, 8, 15, 45, 1, tzinfo=UTC),
    ]
    series = {
        "KXNFLPASSYDS": mod.PropSeries("KXNFLPASSYDS", "passing_yards", "yards", (2026,)),
        "KXNFLRECYDS": mod.PropSeries("KXNFLRECYDS", "receiving_yards", "yards", (2026,)),
    }
    m1 = _mkt("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", "KXNFLPASSYDS-26SEP10SFLAR", 40, 44)
    m2 = _mkt("KXNFLRECYDS-26SEP10SFLAR-SFDSAMUEL1-80", "KXNFLRECYDS-26SEP10SFLAR", 30, 34)
    client = MagicMock()
    client.get_markets = AsyncMock(side_effect=[[m1], [m2]])
    db = FakeDb()
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834"
    asyncio.run(
        mod.capture_once(
            client,
            db,
            series=series,
            season=2026,
            now=datetime(2026, 9, 8, 15, 42, 7, tzinfo=UTC),
            resolver=resolver,
            clock=lambda: ticks.pop(0),
        )
    )
    stamps = sorted(r.observed_at for r in db.snaps)
    assert stamps == [
        datetime(2026, 9, 8, 15, 42, 8, tzinfo=UTC),
        datetime(2026, 9, 8, 15, 45, 1, tzinfo=UTC),
    ]


def test_sweep_results_fetches_closed_unresolved_tickers(monkeypatch):
    class Db(FakeDb):
        def fetch_all_dicts(self, q, p=None):
            return [
                {
                    "ticker": "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
                    "first_seen": datetime(2026, 9, 1, tzinfo=UTC),
                }
            ]

    client = MagicMock()
    client.get_market = AsyncMock(
        return_value={
            "ticker": "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
            "event_ticker": "KXNFLPASSYDS-26SEP10SFLAR",
            "result": "no",
            "expiration_value": "",
            "settlement_value": "0.0000",
            "settlement_ts": "2026-09-11T03:40:00Z",
            "close_time": "2026-09-13T00:35:00Z",
            "status": "finalized",
        }
    )
    written = []
    monkeypatch.setattr(mod, "write_results", lambda d, rows: written.extend(rows) or len(rows))
    n = asyncio.run(mod.sweep_results(client, Db(), now=datetime(2026, 9, 14, tzinfo=UTC)))
    assert (
        n.written == 1
        and n.rotated_out == 0
        and written[0].result == "no"
        and written[0].settled_at == datetime(2026, 9, 11, 3, 40, tzinfo=UTC)
    )


def test_sweep_results_skips_unsettled_and_warns_at_45_days(monkeypatch, caplog):
    class Db(FakeDb):
        def fetch_all_dicts(self, q, p=None):
            return [{"ticker": "T-OLD", "first_seen": datetime(2026, 7, 20, tzinfo=UTC)}]

    client = MagicMock()
    client.get_market = AsyncMock(
        return_value={"ticker": "T-OLD", "event_ticker": "E", "result": "", "status": "closed"}
    )
    monkeypatch.setattr(mod, "write_results", lambda d, rows: len(rows))
    n = asyncio.run(mod.sweep_results(client, Db(), now=datetime(2026, 9, 14, tzinfo=UTC)))
    assert n.written == 0 and n.rotated_out == 0 and "45 days" in caplog.text


# --- Ruling 18: the sweep is gated on QUIET tickers --------------------------


class _QuietDb(FakeDb):
    """Applies the cutoff the way PG's HAVING clause would, using the passed param."""

    def __init__(self, rows):
        super().__init__()
        self._rows = rows
        self.params = None

    def fetch_all_dicts(self, q, p=None):
        assert "HAVING MAX(s.captured_at) < %s" in q
        assert "s.source = 'live'" in q
        self.params = p
        cutoff = p[0]
        return [r for r in self._rows if r["last_seen"] < cutoff]


def test_sweep_only_polls_tickers_quiet_for_three_hours(monkeypatch):
    """An OPEN market is still in every hourly capture, so polling it can only return
    the empty result it already has. Only a ticker that dropped off the open list is
    swept — the difference between ~5-10k get_market calls an hour and a handful."""
    now = datetime(2026, 9, 14, 12, tzinfo=UTC)
    rows = [
        {  # still open: captured 1h ago
            "ticker": "T-OPEN",
            "first_seen": datetime(2026, 9, 14, tzinfo=UTC),
            "last_seen": now - timedelta(hours=1),
        },
        {  # quiet: last seen 4h ago -> closed
            "ticker": "T-QUIET",
            "first_seen": datetime(2026, 9, 14, tzinfo=UTC),
            "last_seen": now - timedelta(hours=4),
        },
    ]
    db = _QuietDb(rows)
    client = MagicMock()
    client.get_market = AsyncMock(
        return_value={
            "ticker": "T-QUIET",
            "event_ticker": "E",
            "result": "yes",
            "expiration_value": "",
            "settlement_value": "1.0000",
            "settlement_ts": "2026-09-14T03:40:00Z",
            "close_time": "2026-09-14T00:35:00Z",
        }
    )
    written = []
    monkeypatch.setattr(mod, "write_results", lambda d, rows_: written.extend(rows_) or len(rows_))

    n = asyncio.run(mod.sweep_results(client, db, now=now))

    assert mod.SWEEP_QUIET_HOURS == 3
    assert db.params == (now - timedelta(hours=3),)
    assert client.get_market.await_count == 1
    assert client.get_market.await_args.args == ("T-QUIET",)
    assert n.written == 1 and n.rotated_out == 0
    assert [w.ticker for w in written] == ["T-QUIET"]


# --- Ruling 19: a 404 is a TERMINAL state, not an hourly retry ---------------


def test_sweep_writes_a_terminal_rotated_out_row_on_404(monkeypatch, caplog):
    """Kalshi rotates settled markets out ~2-3 months after settlement. Before this,
    the 404 hit the blanket `except Exception`, logged ERROR and was retried every
    hour forever — and the archive never recorded what became of the ticker."""
    now = datetime(2026, 9, 14, 12, tzinfo=UTC)

    class Db(FakeDb):
        def fetch_all_dicts(self, q, p=None):
            return [
                {
                    "ticker": "T-GONE",
                    "first_seen": datetime(2026, 6, 1, tzinfo=UTC),
                    "last_seen": datetime(2026, 6, 2, tzinfo=UTC),
                }
            ]

    client = MagicMock()
    client.get_market = AsyncMock(side_effect=ContractNotFoundError("Not found: /markets/T-GONE"))
    written = []
    monkeypatch.setattr(mod, "write_results", lambda d, rows_: written.extend(rows_) or len(rows_))

    with caplog.at_level(logging.WARNING, logger="nfl_props.capture"):
        sweep = asyncio.run(mod.sweep_results(client, Db(), now=now))

    assert mod.ROTATED_OUT == "rotated_out"
    assert sweep.rotated_out == 1 and sweep.written == 1
    assert len(written) == 1
    row = written[0]
    assert row.ticker == "T-GONE" and row.result == "rotated_out"
    assert row.settled_at is None and row.settlement_value is None and row.close_time is None
    assert "T-GONE" in caplog.text and "rotated out" in caplog.text
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)  # terminal, not an error


def test_parse_ts_accepts_an_int_epoch_as_well_as_an_iso_string():
    """The live API returns ISO (what the fixtures copy); the Kalshi client's own
    fixture uses an int epoch. Both must parse — see test_backfill's twin."""
    assert mod._parse_ts(1789999999) == datetime(2026, 9, 21, 14, 13, 19, tzinfo=UTC)
    assert mod._parse_ts("2026-09-21T14:13:19Z") == datetime(2026, 9, 21, 14, 13, 19, tzinfo=UTC)
    assert mod._parse_ts(0) is None and mod._parse_ts(None) is None


def test_main_builds_its_own_client_from_env_with_nothing_injected(monkeypatch):
    """Spec §10: one capture test with NO injected client, resolving credentials the
    way the systemd unit does. Every other test hands `capture_once` a fake client, so
    none of them can tell whether the `KalshiClient(KalshiAuth.from_env())` wiring in
    `_main` still exists. Credentials here are TESTONLY placeholders."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
    monkeypatch.setenv("KALSHI_KEY_ID", "TESTONLY_key_id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem)

    recorded: dict[str, object] = {}

    class _RecordingClient:
        def __init__(self, auth):
            recorded["auth"] = auth

        async def close(self):
            recorded["closed"] = True

    monkeypatch.setattr(mod, "KalshiClient", _RecordingClient)
    monkeypatch.setattr(mod, "SibylDatabase", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "PlayerResolver", lambda db: MagicMock())
    monkeypatch.setattr(
        mod, "capture_once", AsyncMock(return_value=mod.CaptureStats(markets=4, written=4))
    )
    monkeypatch.setattr(mod, "sweep_results", AsyncMock(return_value=mod.SweepStats(written=1)))

    code = asyncio.run(mod._main(Namespace(season=2026, status="open")))

    assert code == 0
    assert recorded["closed"] is True
    assert recorded["auth"].key_id == "TESTONLY_key_id"  # KalshiAuth.from_env() really ran


def test_main_asks_the_schedule_only_when_the_slate_is_empty(monkeypatch):
    """The wire, not just the helper: _main must consult _in_season on an empty slate
    (and must NOT spend a query when markets were listed)."""
    monkeypatch.setattr(mod, "KalshiClient", lambda auth: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(mod, "KalshiAuth", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "SibylDatabase", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "PlayerResolver", lambda db: MagicMock())
    monkeypatch.setattr(mod, "sweep_results", AsyncMock(return_value=mod.SweepStats()))
    asked: list[bool] = []
    monkeypatch.setattr(mod, "_in_season", lambda db, now: asked.append(True) or False)

    monkeypatch.setattr(mod, "capture_once", AsyncMock(return_value=mod.CaptureStats()))
    assert asyncio.run(mod._main(Namespace(season=2026, status="open"))) == 0  # off-season
    assert asked == [True]

    monkeypatch.setattr(
        mod, "capture_once", AsyncMock(return_value=mod.CaptureStats(markets=4, written=4))
    )
    assert asyncio.run(mod._main(Namespace(season=2026, status="open"))) == 0
    assert asked == [True]  # not asked again — markets were listed


def test_main_folds_sweep_errors_into_the_exit_code(monkeypatch, caplog):
    """The counter is only worth having if _main actually reads it (Ruling 29).

    Mutation (2026-08-30): dropping ``stats.sweep_errors = sweep.errors`` from _main
    returns 0 here and this test reddens — the wire, not just the counter.
    """
    monkeypatch.setattr(mod, "KalshiClient", lambda auth: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(mod, "KalshiAuth", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "SibylDatabase", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "PlayerResolver", lambda db: MagicMock())
    monkeypatch.setattr(
        mod, "capture_once", AsyncMock(return_value=mod.CaptureStats(markets=4, written=4))
    )
    monkeypatch.setattr(
        mod, "sweep_results", AsyncMock(return_value=mod.SweepStats(written=0, errors=2))
    )

    with caplog.at_level(logging.INFO, logger="nfl_props.capture"):
        code = asyncio.run(mod._main(Namespace(season=2026, status="open")))

    assert code == 1
    assert any("sweep_errors=2" in r.getMessage() for r in caplog.records)


# ── rules text → nfl_prop_market_terms (migration 075) ───────────────────────────────────

_T1 = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
_T2 = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-300"
_EV = "KXNFLPASSYDS-26SEP10SFLAR"
_RP = "If Brock Purdy records 350+ passing yards in the game, then the market resolves to Yes."
_RS = "Stats are official as provided by the league."


def _terms_capture(monkeypatch, markets, *, terms_writer=None, read_at=None):
    """capture_once over one series, recording the write ORDER and the get_markets kwargs."""
    events: list = []
    seen_kw: list = []

    async def _markets(*, series_ticker, status=None, **kw):
        seen_kw.append(kw)
        return [dict(m) for m in markets] if series_ticker == "KXNFLPASSYDS" else []

    client = MagicMock()
    client.get_markets = AsyncMock(side_effect=_markets)
    db = FakeDb()
    db.terms = []

    def _snaps(d, rows):
        events.append("snapshots")
        d.snaps.extend(rows)
        return len(rows)

    def _terms(d, rows):
        events.append("terms")
        d.terms.extend(rows)
        return len(rows)

    monkeypatch.setattr(mod, "write_snapshots", _snaps)
    monkeypatch.setattr(mod, "write_terms", terms_writer or _terms)
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: None)
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834"
    stamp = read_at or datetime(2026, 9, 8, 15, 7, 31, tzinfo=UTC)
    stats = asyncio.run(
        mod.capture_once(
            client,
            db,
            series=load_series(),
            season=2026,
            now=datetime(2026, 9, 8, 15, 7, 30, tzinfo=UTC),
            resolver=resolver,
            clock=lambda: stamp,
        )
    )
    return stats, db, events, seen_kw


def _rules_mkt(ticker, rp=_RP, rs=_RS):
    m = _mkt(ticker, _EV, 8, 9)
    m.update(rules_primary=rp, rules_secondary=rs)
    return m


def test_the_results_sweep_does_not_ask_for_rules_text(monkeypatch):
    """Decided, not forgotten: every swept ticker was first seen on the OPEN listing,
    which recorded its terms every hour it was listed. The sweep reads closed markets for
    their verdict only, so it keeps the default listing (no ``with_rules``)."""

    class Db(FakeDb):
        def fetch_all_dicts(self, q, p=None):
            return [{"ticker": _T1, "first_seen": datetime(2026, 9, 1, tzinfo=UTC)}]

    client = MagicMock()
    client.get_market = AsyncMock(return_value={"ticker": _T1, "result": ""})
    monkeypatch.setattr(mod, "write_results", lambda d, rows: len(rows))
    asyncio.run(mod.sweep_results(client, Db(), now=datetime(2026, 9, 14, tzinfo=UTC)))
    assert client.get_market.await_args.args == (_T1,)
    assert client.get_market.await_args.kwargs == {}


def test_capture_requests_rules_and_writes_terms_after_snapshots(monkeypatch):
    stats, db, events, seen_kw = _terms_capture(monkeypatch, [_rules_mkt(_T1)])
    assert seen_kw and all(kw.get("with_rules") is True for kw in seen_kw)
    assert events == ["snapshots", "terms"]  # the snapshots commit FIRST
    (row,) = db.terms
    assert (row.ticker, row.event_ticker, row.rules_primary, row.rules_secondary) == (
        _T1,
        _EV,
        _RP,
        _RS,
    )
    # the response read time, not the hour bucket and not the run start
    assert row.observed_at == datetime(2026, 9, 8, 15, 7, 31, tzinfo=UTC)
    assert (stats.terms_written, stats.terms_missing, stats.terms_failed) == (1, 0, 0)
    assert stats.written == 1


def test_a_market_with_neither_rules_field_writes_no_terms_row_and_is_counted(monkeypatch):
    stats, db, _, _ = _terms_capture(
        monkeypatch, [_rules_mkt(_T1, rp=None, rs=None), _rules_mkt(_T2, rp=None, rs="")]
    )
    # (None, None) is skipped; (None, "") is the venue saying something, and is kept
    assert [r.ticker for r in db.terms] == [_T2]
    assert (stats.terms_written, stats.terms_missing, stats.terms_failed) == (1, 1, 0)
    assert stats.written == 2  # the snapshot of the text-less market is still written


def test_a_failing_terms_write_leaves_the_snapshots_written_and_is_counted(monkeypatch, caplog):
    def boom(d, rows):
        raise RuntimeError('relation "nfl_prop_market_terms" does not exist')

    with caplog.at_level(logging.ERROR, logger="nfl_props.capture"):
        stats, db, events, _ = _terms_capture(
            monkeypatch, [_rules_mkt(_T1), _rules_mkt(_T2)], terms_writer=boom
        )
    assert events == ["snapshots"]
    assert [s.ticker for s in db.snaps] == [_T1, _T2] and stats.written == 2
    assert (stats.terms_written, stats.terms_failed) == (0, 2)
    assert any("terms write failed" in r.getMessage() for r in caplog.records)
    assert mod.exit_code(stats, in_season=True) == 0  # non-fatal by design


# A fake that models the table's identity, so "twice" and "changed" can be driven through
# capture_once with no database. It applies the semantics the SQL is PINNED to (one row per
# (ticker, rules_sha256); a repeat moves last_seen_at forward and nothing else): see
# tests/unit/domains/nfl_props/test_store.py for the SQL pin, and
# tests/integration/domains/nfl_props/test_market_terms_pg.py for the same two cases on a
# real PostgreSQL, where the ON CONFLICT clause itself is what runs.
class _TermsTable:
    def __init__(self):
        self.rows: dict[tuple[str, str], dict] = {}

    def write(self, d, rows):
        from sibyl.domains.nfl_props.store import rules_sha256

        for r in rows:
            key = (r.ticker, rules_sha256(r.rules_primary, r.rules_secondary))
            if key in self.rows:
                cur = self.rows[key]
                cur["last_seen_at"] = max(cur["last_seen_at"], r.observed_at)
            else:
                self.rows[key] = {
                    "rules_primary": r.rules_primary,
                    "rules_secondary": r.rules_secondary,
                    "observed_at": r.observed_at,
                    "last_seen_at": r.observed_at,
                }
        return len(rows)


def test_the_same_text_twice_is_one_row_with_last_seen_advanced(monkeypatch):
    table = _TermsTable()
    t0 = datetime(2026, 9, 8, 15, 7, 31, tzinfo=UTC)
    t1 = datetime(2026, 9, 8, 16, 7, 33, tzinfo=UTC)
    _terms_capture(monkeypatch, [_rules_mkt(_T1)], terms_writer=table.write, read_at=t0)
    _terms_capture(monkeypatch, [_rules_mkt(_T1)], terms_writer=table.write, read_at=t1)
    (row,) = table.rows.values()
    assert (row["observed_at"], row["last_seen_at"]) == (t0, t1)


def test_a_changed_text_is_a_second_row(monkeypatch):
    table = _TermsTable()
    t0 = datetime(2026, 9, 8, 15, 7, 31, tzinfo=UTC)
    t1 = datetime(2026, 9, 8, 16, 7, 33, tzinfo=UTC)
    _terms_capture(monkeypatch, [_rules_mkt(_T1)], terms_writer=table.write, read_at=t0)
    _terms_capture(
        monkeypatch, [_rules_mkt(_T1, rs=_RS + " Amended.")], terms_writer=table.write, read_at=t1
    )
    assert sorted((r["rules_secondary"], r["observed_at"]) for r in table.rows.values()) == [
        (_RS, t0),
        (_RS + " Amended.", t1),
    ]
