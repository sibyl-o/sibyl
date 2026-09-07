from __future__ import annotations

import asyncio
import importlib.util
import sys
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.series import load_series

SPEC = importlib.util.spec_from_file_location(
    "backfill_nfl_prop_history",
    Path(__file__).resolve().parents[3] / "scripts" / "backfill_nfl_prop_history.py",
)
mod = importlib.util.module_from_spec(SPEC)
# Register before exec: @dataclass on py3.13 resolves cls.__module__ via
# sys.modules, which is None (crashes _is_type) for an unregistered module —
# same fix already applied in test_capture_nfl_prop_ladders.py.
sys.modules["backfill_nfl_prop_history"] = mod
SPEC.loader.exec_module(mod)
SERIES = load_series()


def test_candles_to_snapshots_maps_close_prices_and_ts():
    t = parse_prop_ticker("KXNFLPASSYDS-25DEC07CHIGB-GBJLOVE10-250", SERIES)
    candles = [
        {
            "end_period_ts": 1765119600,
            "price": {"close_dollars": "0.3500"},
            "yes_bid": {"close_dollars": "0.3300"},
            "yes_ask": {"close_dollars": "0.3700"},
            "volume_fp": "12.5",
            "open_interest_fp": "40.0",
        }
    ]
    rows = mod.candles_to_snapshots(candles, ticker=t, gsis_id="00-0036264", status="finalized")
    assert len(rows) == 1
    r = rows[0]
    assert r.captured_at == datetime.fromtimestamp(1765119600, tz=UTC)
    # a candle has no capture lag: its close IS the observation instant (Ruling 31)
    assert r.observed_at == r.captured_at
    assert (r.yes_bid, r.yes_ask, r.last_price) == (33, 37, 35)
    assert r.volume == 12 and r.open_interest == 40 and r.source == "candlestick"
    assert r.gsis_id == "00-0036264" and r.floor_strike == 249.5


def test_candles_with_missing_side_are_kept_as_zero_not_dropped():
    t = parse_prop_ticker("KXNFLPASSYDS-25DEC07CHIGB-GBJLOVE10-250", SERIES)
    rows = mod.candles_to_snapshots(
        [{"end_period_ts": 1, "price": {}, "yes_bid": {}, "yes_ask": {"close_dollars": "0.9"}}],
        ticker=t,
        gsis_id=None,
        status="finalized",
    )
    assert (rows[0].yes_bid, rows[0].yes_ask) == (
        0,
        90,
    )  # one-sided quote is recorded; eligibility decides later


def test_market_to_result_scalar():
    m = {
        "ticker": "T",
        "event_ticker": "E",
        "result": "scalar",
        "expiration_value": "",
        "settlement_value": "0.3500",
        "close_time": "2026-08-27T23:00:00Z",
        "settlement_ts": "2026-08-28T03:09:21.13954Z",
    }
    r = mod.market_to_result(m)
    assert r.result == "scalar" and r.settlement_value == "0.3500"
    assert r.close_time == datetime(2026, 8, 27, 23, tzinfo=UTC)
    assert r.settled_at == datetime(2026, 8, 28, 3, 9, 21, 139540, tzinfo=UTC)


def test_ts_treats_naive_strings_as_utc():
    assert mod._ts("2026-08-27T23:00:00") == datetime(2026, 8, 27, 23, tzinfo=UTC)


# --- controller rulings: backfill_series -----------------------------------


class FakeDb:
    def __init__(self):
        self.snaps: list = []
        self.results: list = []
        self.unresolved: list = []


def _patch_writers(monkeypatch):
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_results", lambda d, rows: d.results.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: d.unresolved.append(a))


def test_backfill_series_empty_event_counts_and_writes_nothing(monkeypatch):
    """An event that lists but returns zero markets is the rotation signature —
    counted at WARNING, never treated as done."""
    _patch_writers(monkeypatch)
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[{"event_ticker": "KXNFLPASSYDS-26SEP10SFLAR"}])
    client.get_markets = AsyncMock(return_value=[])
    client.get_candlesticks = AsyncMock()
    db = FakeDb()
    done: set[str] = set()

    st = asyncio.run(
        mod.backfill_series(
            client,
            db,
            series_ticker="KXNFLPASSYDS",
            season=2026,
            series=SERIES,
            resolver=MagicMock(),
            done=done,
        )
    )

    assert st.events == 1 and st.empty_events == 1
    assert st.lost_events == 1 and st.archived_events == 0
    assert st.markets == 0 and st.candles == 0 and st.errors == 0
    assert db.snaps == [] and db.results == []
    client.get_candlesticks.assert_not_called()
    assert done == set()
    assert mod.exit_code(st) == 2


def _run_series(client, *, season=2026, archived=None, done=None, series_ticker="KXNFLREC"):
    return asyncio.run(
        mod.backfill_series(
            client,
            FakeDb(),
            series_ticker=series_ticker,
            season=season,
            series=SERIES,
            resolver=MagicMock(),
            done=done if done is not None else set(),
            archived=archived,
        )
    )


def _empty_market_client(*event_tickers: str) -> MagicMock:
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[{"event_ticker": t} for t in event_tickers])
    client.get_markets = AsyncMock(return_value=[])
    client.get_candlesticks = AsyncMock()
    return client


def test_backfill_series_other_season_events_are_never_fetched_and_exit_0(monkeypatch):
    """gmk 2026-09-01 and 09-07 (pre-season, --season 2026): KXNFLREC listed 161
    settled events, every one a 2025 game whose markets Kalshi had rotated out
    (events=161, markets=0, skipped=0) -> exit 2 -> a rotation page for a loss
    that never happened. The incident shape, end to end: counted apart, never
    fetched, exit 0."""
    _patch_writers(monkeypatch)
    client = _empty_market_client("KXNFLREC-25NOV30MINSEA", "KXNFLREC-25DEC25KCNYJ")

    st = _run_series(client)

    assert st.events == 2 and st.other_season_events == 2
    assert st.empty_events == 0 and st.lost_events == 0
    client.get_markets.assert_not_called()
    assert mod.exit_code(st) == 0


def test_backfill_series_in_season_lost_event_beside_other_season_stubs_is_the_signature(
    monkeypatch,
):
    """The other-season stub is classified apart; the in-season stub with nothing
    archived IS the rotation signature and still trips exit 2."""
    _patch_writers(monkeypatch)
    client = _empty_market_client("KXNFLREC-25NOV30MINSEA", "KXNFLREC-26SEP13MINSEA")

    st = _run_series(client)

    assert st.events == 2
    assert st.other_season_events == 1
    assert st.empty_events == 1 and st.lost_events == 1 and st.archived_events == 0
    client.get_markets.assert_called_once_with(event_ticker="KXNFLREC-26SEP13MINSEA")
    assert mod.exit_code(st) == 2


def test_backfill_series_archived_then_rotated_event_is_not_a_loss(monkeypatch):
    """The finished season's tail: every settled event of --season is a stub, but
    this script archived them all on earlier runs. Not a loss; without this the
    unit would page weekly from ~April until the --season bump."""
    _patch_writers(monkeypatch)
    client = _empty_market_client("KXNFLREC-26SEP13MINSEA", "KXNFLREC-26SEP20KCNYJ")

    st = _run_series(client, archived={"KXNFLREC-26SEP13MINSEA", "KXNFLREC-26SEP20KCNYJ"})

    assert st.empty_events == 2 and st.archived_events == 2 and st.lost_events == 0
    assert mod.exit_code(st) == 0


def test_backfill_series_unparseable_empty_event_stays_in_the_detection_pool(monkeypatch):
    """A ticker the grammar cannot classify is treated as in-season: the guard
    fails toward alarm, never away from it — and is counted apart so a venue
    grammar drift reads as itself in the stats line."""
    _patch_writers(monkeypatch)
    client = _empty_market_client("KXNFLREC-25XYZ30MINSEA")

    st = _run_series(client)

    assert st.other_season_events == 0 and st.unclassified_events == 1
    assert st.empty_events == 1 and st.lost_events == 1
    assert mod.exit_code(st) == 2


def test_backfill_series_archive_lookup_is_case_insensitive(monkeypatch):
    """Panel 2026-09-07 round 2 (6/7 legs): rows on disk carry the parser's
    uppercased event ticker; a lower-case listing must still match, or a fully
    archived event pages as LOST. The venue call keeps the raw value."""
    _patch_writers(monkeypatch)
    client = _empty_market_client("kxnflrec-26sep13minsea")

    st = _run_series(client, archived={"KXNFLREC-26SEP13MINSEA"})

    assert st.archived_events == 1 and st.lost_events == 0
    client.get_markets.assert_called_once_with(event_ticker="kxnflrec-26sep13minsea")
    assert mod.exit_code(st) == 0


def test_backfill_series_lost_event_beside_a_caught_up_market_still_trips(monkeypatch):
    """The incident a caught-up run used to mask: one in-season stub with nothing
    archived beside an in-season market already done. skipped > 0, and the loss
    still pages — through the real loop, not a hand-built stats object."""
    _patch_writers(monkeypatch)
    done_market = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    client = MagicMock()
    client.get_events = AsyncMock(
        return_value=[
            {"event_ticker": "KXNFLPASSYDS-26SEP10SFLAR"},  # has a market, already done
            {"event_ticker": "KXNFLPASSYDS-26SEP13KCNYJ"},  # stub, nothing archived
        ]
    )
    markets_by_event = {"KXNFLPASSYDS-26SEP10SFLAR": [{"ticker": done_market}]}
    client.get_markets = AsyncMock(
        side_effect=lambda event_ticker: markets_by_event.get(event_ticker, [])
    )
    client.get_candlesticks = AsyncMock()

    st = _run_series(client, series_ticker="KXNFLPASSYDS", done={done_market})

    assert st.skipped == 1 and st.candles == 0
    assert st.lost_events == 1 and st.archived_events == 0
    assert mod.exit_code(st) == 2


def test_backfill_series_mixed_archived_and_lost_stubs_pages_for_the_lost_one(monkeypatch):
    _patch_writers(monkeypatch)
    client = _empty_market_client("KXNFLREC-26SEP13MINSEA", "KXNFLREC-26SEP20KCNYJ")

    st = _run_series(client, archived={"KXNFLREC-26SEP13MINSEA"})

    assert st.empty_events == 2 and st.archived_events == 1 and st.lost_events == 1
    assert mod.exit_code(st) == 2


def test_exit_code_scopes_the_rotation_signature_to_the_requested_season():
    S = mod.BackfillStats
    # The 09-07 KXNFLREC shape — every listed event a last-season stub: nothing of
    # ours was lost, so no detection.
    assert mod.exit_code(S(events=161, other_season_events=161, candles=0, skipped=0)) == 0
    # ONE in-season event lost beside them IS the signature.
    assert (
        mod.exit_code(
            S(events=161, other_season_events=160, empty_events=1, lost_events=1, skipped=0)
        )
        == 2
    )
    # A lost event trips it even beside skipped (caught-up) and written markets — a
    # caught-up run cannot mask a loss.
    assert mod.exit_code(S(events=5, empty_events=1, lost_events=1, candles=40, skipped=3)) == 2
    # Archived-then-rotated stubs are not a loss (finished-season tail).
    assert mod.exit_code(S(events=3, empty_events=3, archived_events=3, candles=0, skipped=0)) == 0
    # The silent-run signature survives: in-season events, nothing written, nothing
    # skipped, nothing proven archived.
    assert mod.exit_code(S(events=3, candles=0, skipped=0)) == 2
    # Skipped still counts as work beside other-season stubs.
    assert mod.exit_code(S(events=2, other_season_events=1, candles=0, skipped=1)) == 0
    # Empty settled listing (a new series): nothing to detect.
    assert mod.exit_code(S()) == 0
    # Breakage still outranks everything.
    assert (
        mod.exit_code(
            S(events=161, other_season_events=161, lost_events=0, candles=0, skipped=0, errors=1)
        )
        == 1
    )
    assert mod.exit_code(S(events=1, empty_events=1, lost_events=1, errors=1)) == 1


def test_backfill_series_missing_open_time_errors_and_skips_candles(monkeypatch):
    """No datetime.now() fallback for open_time/close_time: missing/invalid ->
    errors += 1, logged, skipped — the ticker is never marked done."""
    _patch_writers(monkeypatch)
    ticker = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[{"event_ticker": "KXNFLPASSYDS-26SEP10SFLAR"}])
    client.get_markets = AsyncMock(
        return_value=[
            {
                "ticker": ticker,
                "event_ticker": "KXNFLPASSYDS-26SEP10SFLAR",
                "status": "finalized",
                "result": "",
                "close_time": "2026-09-10T20:00:00Z",
                # open_time deliberately absent
            }
        ]
    )
    client.get_candlesticks = AsyncMock()
    resolver = MagicMock()
    resolver.resolve = MagicMock(return_value="00-0037834")
    db = FakeDb()
    done: set[str] = set()

    st = asyncio.run(
        mod.backfill_series(
            client,
            db,
            series_ticker="KXNFLPASSYDS",
            season=2026,
            series=SERIES,
            resolver=resolver,
            done=done,
        )
    )

    assert st.errors == 1
    client.get_candlesticks.assert_not_called()
    assert ticker not in done
    assert db.snaps == [] and db.results == []


def test_backfill_series_marks_done_only_with_candles_and_settled_result(monkeypatch):
    """A market is added to `done` ONLY when candles were written AND
    result in {yes,no,scalar} AND the player resolved."""
    _patch_writers(monkeypatch)
    ticker = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[{"event_ticker": "KXNFLPASSYDS-26SEP10SFLAR"}])
    client.get_markets = AsyncMock(
        return_value=[
            {
                "ticker": ticker,
                "event_ticker": "KXNFLPASSYDS-26SEP10SFLAR",
                "status": "finalized",
                "result": "yes",
                "expiration_value": "",
                "settlement_value": "1.0000",
                "open_time": "2026-09-10T17:00:00Z",
                "close_time": "2026-09-10T20:00:00Z",
                "settlement_ts": "2026-09-10T20:05:00Z",
            }
        ]
    )
    client.get_candlesticks = AsyncMock(
        return_value=[
            {
                "end_period_ts": 1789000000,
                "price": {"close_dollars": "0.9800"},
                "yes_bid": {"close_dollars": "0.9700"},
                "yes_ask": {"close_dollars": "0.9900"},
                "volume_fp": "5.0",
                "open_interest_fp": "10.0",
            }
        ]
    )
    resolver = MagicMock()
    resolver.resolve = MagicMock(return_value="00-0037834")
    db = FakeDb()
    done: set[str] = set()

    st = asyncio.run(
        mod.backfill_series(
            client,
            db,
            series_ticker="KXNFLPASSYDS",
            season=2026,
            series=SERIES,
            resolver=resolver,
            done=done,
        )
    )

    assert st.candles == 1 and st.errors == 0 and st.no_candles == 0
    assert len(db.snaps) == 1 and db.snaps[0].gsis_id == "00-0037834"
    assert len(db.results) == 1 and db.results[0].result == "yes"
    assert ticker in done


# --- Ruling 16a: --resume keys on the backfill's OWN output ------------------


def test_exit_code_counts_skipped_as_work():
    """A caught-up --resume run writes zero candles because every market is already
    archived. Against HEAD that read as the exit-2 rotation signature every Tuesday."""
    assert mod.exit_code(mod.BackfillStats(events=3, candles=0, skipped=0)) == 2
    assert mod.exit_code(mod.BackfillStats(events=3, candles=0, skipped=3)) == 0
    assert mod.exit_code(mod.BackfillStats(events=3, candles=7, skipped=0)) == 0
    assert mod.exit_code(mod.BackfillStats(events=0, candles=0, skipped=0)) == 0


def test_exit_code_maps_api_errors_to_1_not_2():
    """1 = breakage, 2 = detection. An errored candlestick call is breakage, and
    folding it into the 2 made it read as the venue's rotation signature."""
    assert mod.exit_code(mod.BackfillStats(events=3, candles=9, skipped=0, errors=1)) == 1
    assert mod.exit_code(mod.BackfillStats(events=3, candles=0, skipped=0, errors=1)) == 1
    assert mod.exit_code(mod.BackfillStats(events=3, candles=0, skipped=0, errors=0)) == 2


def test_resume_done_set_reads_the_backfills_own_candlestick_output(monkeypatch):
    """The done-set must be `source='candlestick'` snapshot rows, never settlement
    results: the hourly capture's sweep writes a result within ~1h of settlement, so
    a result-keyed done-set skips every in-season market before this script runs."""
    ticker = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"

    class RecordingDb:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def fetch_all(self, query, params=None):
            self.queries.append(query)
            if "DISTINCT event_ticker" in query:
                # Lower-case on purpose: _main must hand backfill_series the
                # canonical (uppercased) form the archive lookup compares on.
                return [("kxnflpassyds-26sep10sflar",), (None,)]
            return [(ticker,)]

    db = RecordingDb()
    seen: dict[str, set[str]] = {}

    async def fake_backfill(
        client, d, *, series_ticker, season, series, resolver, done, archived=None
    ):
        seen["done"] = set(done)
        seen["archived"] = set(archived or ())
        return mod.BackfillStats(events=1, markets=1, skipped=1)

    client = MagicMock()
    client.close = AsyncMock()
    monkeypatch.setattr(mod, "SibylDatabase", SimpleNamespace(from_env=lambda: db))
    monkeypatch.setattr(mod, "KalshiAuth", SimpleNamespace(from_env=lambda: object()))
    monkeypatch.setattr(mod, "KalshiClient", lambda auth: client)
    monkeypatch.setattr(mod, "PlayerResolver", lambda d: MagicMock())
    monkeypatch.setattr(mod, "backfill_series", fake_backfill)

    code = asyncio.run(mod._main(Namespace(season=2026, series="KXNFLPASSYDS", resume=True)))

    assert code == 0  # skipped counts as work
    assert seen["done"] == {ticker}
    # Two reads of the archive: the done-set (tickers, gsis-filtered per Ruling 30)
    # and the archived-EVENT set (event tickers, deliberately NOT gsis-filtered) —
    # never the results table. The rows the second query returns must reach
    # backfill_series, uppercased.
    assert len(db.queries) == 2
    q_done = next(q for q in db.queries if "DISTINCT ticker" in q)
    assert "nfl_prop_ladder_snapshots" in q_done and "source = 'candlestick'" in q_done
    assert "gsis_id IS NOT NULL" in q_done
    q_arch = next(q for q in db.queries if "DISTINCT event_ticker" in q)
    assert "source = 'candlestick'" in q_arch and "gsis_id" not in q_arch
    assert all("nfl_prop_market_results" not in q for q in db.queries)
    assert seen["archived"] == {"KXNFLPASSYDS-26SEP10SFLAR"}


def test_resume_done_set_excludes_a_ticker_whose_player_never_resolved():
    """Ruling 30: an UNRESOLVED archived ticker must stay a candidate.

    Its own NULL-gsis_id candlestick rows marked it done forever, so the weekly re-run
    never retried it and the ladder stayed unjoinable for the scorer. Pinned as an
    exact substring: mutation (2026-08-30) — deleting `AND gsis_id IS NOT NULL`
    reddens this.
    """
    assert mod._RESUME_DONE_SQL == (
        "SELECT DISTINCT ticker FROM nfl_prop_ladder_snapshots "
        "WHERE source = 'candlestick' AND gsis_id IS NOT NULL"
    )


def test_main_reports_breakage_over_detection_across_series(monkeypatch):
    """max() would return 2 when one series erred (1) and another detected (2) —
    reporting a detection while the run was actually broken."""
    calls = iter(
        [
            mod.BackfillStats(events=2, candles=0, skipped=0, errors=0),  # -> 2
            mod.BackfillStats(events=2, candles=5, skipped=0, errors=3),  # -> 1
        ]
    )

    async def fake_backfill(client, d, **kw):
        return next(calls)

    client = MagicMock()
    client.close = AsyncMock()
    monkeypatch.setattr(mod, "SibylDatabase", SimpleNamespace(from_env=lambda: MagicMock()))
    monkeypatch.setattr(mod, "KalshiAuth", SimpleNamespace(from_env=lambda: object()))
    monkeypatch.setattr(mod, "KalshiClient", lambda auth: client)
    monkeypatch.setattr(mod, "PlayerResolver", lambda d: MagicMock())
    monkeypatch.setattr(mod, "backfill_series", fake_backfill)

    code = asyncio.run(mod._main(Namespace(season=2026, series="A,B", resume=False)))
    assert code == 1


def test_ts_accepts_an_int_epoch_as_well_as_an_iso_string():
    """parse_market_listing passes settlement_ts through untouched and the venue
    serves it BOTH ways — the client's own fixture uses an int epoch while the live
    API returns ISO. One shape unhandled is a ValueError inside the sweep."""
    assert mod._ts(1789999999) == datetime(2026, 9, 21, 14, 13, 19, tzinfo=UTC)
    assert mod._ts("2026-09-21T14:13:19Z") == datetime(2026, 9, 21, 14, 13, 19, tzinfo=UTC)
    assert mod._ts(1789999999.0) == datetime(2026, 9, 21, 14, 13, 19, tzinfo=UTC)
    assert mod._ts(0) is None and mod._ts("") is None and mod._ts(None) is None
