"""#2397 (R4 B9): the captured half of the venue-rules check.

Migration 074 keeps every capture's ``rules_primary``. ``VenueRulesCapturedProbe`` reads
them back and reports CRITICAL when one market was captured with two texts
(``rules_changed_in_market``), or a market settling after the snapshot names a station or
source other than the station table's (``captured_station_or_source``), or text the
table's parser cannot read (``captured_unparseable_rules``). The check not happening is
ERROR, never OK. Driven against a fake database answering the probe's own statement; its
SQL runs on Postgres in ``tests/integration/test_venue_rules_captured_pg.py``.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.doctor import all_probes, run_probes
from sibyl.doctor.probe import Severity
from sibyl.doctor.probes import venue_rules as vr
from sibyl.domains.weather import venue_stations as vs

NOW = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=7)
SNAPSHOT_DAY = date(2026, 9, 30)  # venue_rules_snapshot.json captured_at 2026-09-30T16:38:56Z

_FIXTURES = Path(__file__).resolve().parents[1] / "reality" / "fixtures"
_PAIR = json.loads((_FIXTURES / "kxhighchi_26aug13_26aug14.json").read_text())["responses"]


def _pair_text(role: str, ticker: str) -> str:
    (text,) = [
        m["rules_primary"] for m in _PAIR[role]["response"]["markets"] if m["ticker"] == ticker
    ]
    return text


#: The venue's own words. TWC today (the snapshot), the substitution's first TWC-era leg
#: (no space before the code) and the NWS-era leg before it.
CHI_TODAY = vs.load_snapshot()["series"]["KXHIGHCHI"]["rules_primary"]
CHI_26AUG14 = _pair_text("live_event_twc_era", "KXHIGHCHI-26AUG14-B80.5")
CHI_26AUG13 = _pair_text("live_event_nws_era", "KXHIGHCHI-26AUG13-B80.5")
CHI_ORD = CHI_TODAY.replace("(CLIMDW)", "(CLIORD)")
CHI_AVERAGE = CHI_TODAY.replace("maximum", "average")


def _row(ticker: str, rules: str | None, hours_ago: float = 1.0) -> dict:
    return {"ticker": ticker, "fetched_at": NOW - timedelta(hours=hours_ago), "rules": rules}


class _Db:
    def __init__(self, rows=(), raises: Exception | None = None):
        self.rows, self.raises, self.calls = list(rows), raises, []

    def fetch_all_dicts(self, query, params=None):
        self.calls.append((query, params))
        if self.raises is not None:
            raise self.raises
        return [dict(r) for r in self.rows]


def _probe(db) -> vr.VenueRulesCapturedProbe:
    return vr.VenueRulesCapturedProbe(db=db, clock=lambda: NOW)


def _result(rows=(), raises=None):
    (result,) = run_probes([_probe(_Db(rows, raises))])
    return result


def _critical(result):
    (c,) = [f for f in result.findings if f.severity == Severity.CRITICAL]
    return c


def _kinds(result, series="KXHIGHCHI"):
    return {d["kind"]: d for d in _critical(result).measured["drift"][series]}


POST = "KXHIGHCHI-26OCT02-B70.5"  # settles after the snapshot: checked against the table


# ── what it reads ──────────────────────────────────────────────────────────────────────


def test_it_reads_one_statement_for_the_last_seven_days_of_tickers():
    db = _Db([_row(POST, CHI_TODAY)])
    list(_probe(db).run())
    assert db.calls == [(vr.CAPTURED_ROWS_SQL, (SINCE,))]


def test_it_is_registered_and_runs_in_the_daily_digest():
    assert "venue_rules_captured" in {p.name for p in all_probes()}


def test_its_usability_predicate_is_the_stores_own():
    from sibyl.reality import determination_store as ds

    assert " ".join(vr.CAPTURED_USABLE_SQL.split()) == " ".join(ds._USABLE_SQL.split())


def test_it_never_imports_the_code_it_audits():
    # ADR-031: the instrument must not depend on the capture, the store or the parser.
    tree = ast.parse(Path(vr.__file__).read_text())
    imported = {
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert not {m for m in imported if m and m.startswith("sibyl.reality")}
    assert "sibyl.domains.weather.parser" not in imported


# ── OK, and the controls that pass on the broken code too ──────────────────────────────


def test_one_text_per_market_naming_the_tables_station_is_ok():
    rows = [_row(POST, CHI_TODAY, h) for h in (1, 2, 3, 4, 5)]
    result = _result(rows)
    (ok,) = result.findings
    assert ok.severity == Severity.OK
    assert ok.measured["tickers_with_rules"] == 1
    assert ok.measured["tickers_checked_against_the_table"] == 1


def test_control_an_nws_era_market_re_asked_today_is_not_drift():
    # 26AUG13 settled on NWS at "Chicago Midway, IL": history, not a substitution today.
    result = _result([_row("KXHIGHCHI-26AUG13-B80.5", CHI_26AUG13), _row(POST, CHI_TODAY)])
    assert result.severity == Severity.OK


def test_control_the_first_twc_era_spelling_before_the_snapshot_is_not_drift():
    result = _result([_row("KXHIGHCHI-26AUG14-B80.5", CHI_26AUG14), _row(POST, CHI_TODAY)])
    assert result.severity == Severity.OK


def test_the_no_space_spelling_after_the_snapshot_is_the_same_station():
    # Tau's ruling 4: the detector parses the exact text it exists to catch. Before the
    # parse took "Chicago(CLIMDW)", this was captured_unparseable_rules.
    result = _result([_row(POST, CHI_26AUG14)])
    assert result.severity == Severity.OK, result.findings


# ── CRITICAL: each kind, named ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("ticker", [POST, "KXHIGHCHI-26AUG13-B80.5"], ids=["post", "nws-era"])
def test_one_market_captured_with_two_texts_is_critical_in_any_era(ticker):
    old = CHI_26AUG13 if "AUG13" in ticker else CHI_TODAY
    new = old.replace("If the", "If  the")
    result = _result([_row(ticker, old, 30), _row(ticker, new, 1)])
    kinds = _kinds(result)
    assert kinds["rules_changed_in_market"]["tickers"] == [ticker]
    assert result.severity == Severity.CRITICAL


def test_a_post_snapshot_market_naming_another_station_is_critical():
    result = _result([_row(POST, CHI_ORD)])
    entry = _kinds(result)["captured_station_or_source"]
    assert entry["tickers"] == [POST]
    assert entry["expected"] == ("Chicago", "CLIMDW", "The Weather Company")
    assert entry["found"] == [["Chicago", "CLIORD", "The Weather Company"]]


def test_a_post_snapshot_market_naming_another_source_is_critical():
    text = CHI_TODAY.replace("The Weather Company", "the National Weather Service")
    entry = _kinds(_result([_row(POST, text)]))["captured_station_or_source"]
    assert entry["found"] == [["Chicago", "CLIMDW", "the National Weather Service"]]


def test_a_post_snapshot_market_with_unreadable_text_is_critical():
    # The NWS-era words on a market settling after the snapshot: no (CLIxxx) code to read.
    entry = _kinds(_result([_row(POST, CHI_26AUG13)]))["captured_unparseable_rules"]
    assert entry["tickers"] == [POST]


def test_a_text_change_that_keeps_the_station_is_still_a_change():
    kinds = _kinds(_result([_row(POST, CHI_TODAY, 30), _row(POST, CHI_AVERAGE, 1)]))
    assert set(kinds) == {"rules_changed_in_market"}


def test_the_finding_names_the_series_and_the_kind():
    finding = _critical(_result([_row(POST, CHI_ORD)]))
    assert "KXHIGHCHI" in finding.headline and "captured_station_or_source" in finding.headline
    assert finding.measured["drift_count"] == 1


@pytest.mark.parametrize(
    ("ticker", "flagged"),
    [
        ("KXHIGHCHI-26SEP30-B70.5", False),  # the snapshot's own day: not after it
        ("KXHIGHCHI-26OCT01-B70.5", True),  # the day after
    ],
)
def test_the_day_cut_is_strictly_after_the_snapshots_date(ticker, flagged):
    result = _result([_row(ticker, CHI_ORD)])
    assert (result.severity == Severity.CRITICAL) is flagged, result.findings


def test_a_series_outside_the_table_is_compared_with_itself_only():
    other = "KXLOWTCHI-26OCT02-B50.5"
    assert other.split("-")[0] not in vs.VENUE_STATIONS
    assert _result([_row(other, CHI_ORD)]).severity == Severity.OK
    flagged = _result([_row(other, CHI_ORD, 30), _row(other, CHI_TODAY, 1)])
    assert set(_kinds(flagged, "KXLOWTCHI")) == {"rules_changed_in_market"}


# ── ERROR: the check did not happen ────────────────────────────────────────────────────


def test_a_database_error_is_error_never_ok():
    # Includes the column being absent: migration 074 not applied.
    result = _result(raises=RuntimeError("column d.venue_rules_primary does not exist"))
    assert result.severity == Severity.ERROR
    assert result.findings == []


def test_the_first_run_after_deploy_before_a_capture_sweep_is_error():
    # Tau's condition 3: the window holds pre-074 captures only (no rules text yet). The
    # probe cannot check anything, so it says so; tau's deploy order runs one capture
    # sweep before enabling the timer.
    result = _result([_row(POST, None, h) for h in (1, 2, 3)])
    assert result.severity == Severity.ERROR
    assert "none carries rules text" in (result.error or "")


def test_an_empty_window_is_error_never_ok():
    result = _result([])
    assert result.severity == Severity.ERROR
    assert "no usable weather capture" in (result.error or "")


def test_a_capture_without_rules_after_its_series_carried_them_is_error():
    rows = [_row(POST, CHI_TODAY, 5), _row("KXHIGHCHI-26OCT03-B70.5", None, 1)]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert "KXHIGHCHI-26OCT03-B70.5" in (result.error or "")


def test_control_captures_without_rules_before_the_first_one_that_has_them_are_history():
    # Pre-074 rows of the same series, then the deploy: not a regression.
    rows = [_row("KXHIGHCHI-26OCT01-B70.5", None, 30), _row(POST, CHI_TODAY, 1)]
    assert _result(rows).severity == Severity.OK


def test_a_drift_already_proven_is_reported_before_the_error():
    rows = [_row(POST, CHI_ORD, 5), _row("KXHIGHCHI-26OCT03-B70.5", None, 1)]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert _kinds(result)["captured_station_or_source"]["tickers"] == [POST]


def test_a_table_series_ticker_with_no_readable_day_is_error():
    result = _result([_row("KXHIGHCHI-26FEB30-B70.5", CHI_TODAY)])
    assert result.severity == Severity.ERROR
    assert "no readable day" in (result.error or "")


# ── the probe's own day parse agrees with the weather parser's on the venue's tickers ──


def _fixture_tickers() -> set[str]:
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "ticker" and isinstance(v, str) and v.startswith("KXHIGH"):
                    found.add(v)
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for path in _FIXTURES.glob("kxhigh*.json"):
        walk(json.loads(path.read_text()))
    return found


def test_the_day_parse_agrees_with_target_day_end_on_every_fixture_ticker():
    from sibyl.domains.weather.parser import target_day_end

    tickers = _fixture_tickers()
    assert len(tickers) > 50, "the fixtures moved"
    for t in sorted(tickers):
        end = target_day_end(t)
        assert end is not None, t
        assert vr.ticker_day(t) == (end - timedelta(days=1)).date(), t


def test_an_impossible_or_missing_day_is_none_where_the_parser_raises_or_says_none():
    from sibyl.domains.weather.parser import target_day_end

    with pytest.raises(ValueError):
        target_day_end("KXHIGHDEN-26FEB30-B80.5")
    assert vr.ticker_day("KXHIGHDEN-26FEB30-B80.5") is None
    assert vr.ticker_day("KXHIGHDEN-26XYZ14-B80.5") is None
    assert vr.ticker_day("KXHIGHDEN") is None


# ── the bounds, each at its exact instant ──────────────────────────────────────────────


def _at(ticker: str, rules: str | None, at: datetime) -> dict:
    return {"ticker": ticker, "fetched_at": at, "rules": rules}


def test_a_capture_without_rules_at_the_first_rules_instant_is_not_a_regression():
    # "After the series' first capture that carried rules" is strict: the same instant is
    # not after it. A microsecond later is.
    first = NOW - timedelta(hours=5)
    same = [_at(POST, CHI_TODAY, first), _at("KXHIGHCHI-26OCT03-B70.5", None, first)]
    assert _result(same).severity == Severity.OK
    later = [
        _at(POST, CHI_TODAY, first),
        _at("KXHIGHCHI-26OCT03-B70.5", None, first + timedelta(microseconds=1)),
    ]
    assert _result(later).severity == Severity.ERROR


def test_the_window_starts_at_since_inclusive():
    # A capture exactly at the window's start is in it; one a microsecond earlier is not
    # (the statement returns it only as an older capture of a ticker seen in the window).
    assert _result([_at(POST, CHI_TODAY, SINCE)]).severity == Severity.OK
    before = _result([_at(POST, CHI_TODAY, SINCE - timedelta(microseconds=1))])
    assert before.severity == Severity.ERROR
    assert "no usable weather capture" in (before.error or "")


def test_the_series_first_rules_capture_is_the_earliest_whatever_the_row_order():
    # Rows arrive ordered by ticker, not time: the 26OCT03 capture with rules is EARLIER
    # than the 26OCT02 one, and a later capture without rules is a regression against it.
    rows = [
        _at("KXHIGHCHI-26OCT02-B70.5", CHI_TODAY, NOW - timedelta(hours=1)),
        _at("KXHIGHCHI-26OCT03-B70.5", CHI_TODAY, NOW - timedelta(hours=30)),
        _at("KXHIGHCHI-26OCT04-B70.5", None, NOW - timedelta(hours=10)),
    ]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert "KXHIGHCHI-26OCT04-B70.5" in (result.error or "")
