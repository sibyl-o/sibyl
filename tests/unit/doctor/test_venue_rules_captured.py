"""#2397 (R4 B9): the captured half of the venue-rules check.

Migration 074 keeps every capture's ``rules_primary``. ``VenueRulesCapturedProbe`` reads
them back:
- one market over time: CRITICAL ``rules_changed_in_market`` when its PARSED station or
  source changed; WARN ``rules_text_varied_in_market`` for any other text difference;
- against the station table, for markets on or after the snapshot's day: CRITICAL
  ``captured_station_or_source`` / ``captured_unparseable_rules``;
- coverage: WARN, never OK, when nothing was checked against the table.
The check not happening is ERROR, never OK. Driven against a fake database answering the
probe's own statement; that statement runs on Postgres in
``tests/integration/test_venue_determination_rules_primary.py``.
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

_REPO = Path(__file__).resolve().parents[3]
_FIXTURES = Path(__file__).resolve().parents[1] / "reality" / "fixtures"
_PAIR = json.loads((_FIXTURES / "kxhighchi_26aug13_26aug14.json").read_text())["responses"]
_TRAIN = json.loads(
    (_REPO / "tests/unit/domains/weather/fixtures/venue_rules_train_sample.json").read_text()
)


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


def _train_leg_with(word: str) -> str:
    """A real TRAIN-era leg spelling its month as ``word`` (the venue writes both "Jun" and
    "June", "Jul" and "July": test_venue_stations.test_the_sample_spells_months_both_ways)."""
    for legs in (_TRAIN["series"] if "series" in _TRAIN else _TRAIN).values():
        for leg in legs:
            if f"for {word} " in leg["rules_primary"]:
                return leg["rules_primary"]
    raise AssertionError(f"no train leg spells {word!r}")


def _row(ticker: str, rules: str | None, hours_ago: float = 1.0) -> dict:
    return {"ticker": ticker, "fetched_at": NOW - timedelta(hours=hours_ago), "rules": rules}


def _at(ticker: str, rules: str | None, at: datetime) -> dict:
    return {"ticker": ticker, "fetched_at": at, "rules": rules}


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


def _at_severity(result, severity):
    return [f for f in result.findings if f.severity == severity]


def _critical(result):
    (c,) = _at_severity(result, Severity.CRITICAL)
    return c


def _kinds(result, series="KXHIGHCHI"):
    return {d["kind"]: d for d in _critical(result).measured["drift"][series]}


def _varied(result, series="KXHIGHCHI"):
    (w,) = [f for f in _at_severity(result, Severity.WARN) if "varied" in f.measured]
    (entry,) = w.measured["varied"][series]
    return entry


POST = "KXHIGHCHI-26OCT02-B70.5"  # settles after the snapshot: checked against the table


# ── what it reads ──────────────────────────────────────────────────────────────────────


def test_it_reads_one_statement_for_the_last_seven_days_of_tickers():
    db = _Db([_row(POST, CHI_TODAY)])
    list(_probe(db).run())
    assert db.calls == [(vr.CAPTURED_ROWS_SQL, (SINCE,))]


def test_it_is_registered_and_runs_in_the_daily_digest():
    assert "venue_rules_captured" in {p.name for p in all_probes()}


def test_it_reads_every_clean_capture_whatever_its_verdict():
    # Round 1, K1: an OPEN market's capture (result '') carries its rules text, and a
    # mid-life edit is visible mostly while it is open. The clean predicate is exactly the
    # store's usability predicate without its two verdict clauses.
    from sibyl.reality import determination_store as ds

    clean = " ".join(vr.CAPTURED_CLEAN_SQL.split())
    assert clean == "d.fetch_error IS NULL AND d.attachment = 'confirmed'"
    assert " ".join(ds._USABLE_SQL.split()) == (
        f"{clean} AND d.venue_result IS NOT NULL AND d.venue_result <> ''"
    )
    assert "venue_result" not in vr.CAPTURED_ROWS_SQL


# ── ADR-031: the probe's import closure (round 1, K8) ──────────────────────────────────

#: The code the probe audits: the capture, the store, and the weather parser whose target
#: day it re-derives on its own.
_AUDITED = ("sibyl.reality", "sibyl.domains.weather.parser")


def _module_file(module: str) -> Path | None:
    base = _REPO / "src" / Path(*module.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def _imports(source: str, module: str, is_package: bool) -> set[str]:
    """Every module ``source`` imports, by literal name: ``import a.b as c``, ``from a import
    b`` (``a.b`` when ``b`` is a module, else ``a``), relative forms, and literal
    ``importlib.import_module`` / ``__import__``. ``from package import submodule`` depends
    on the SUBMODULE, not on whatever the package's ``__init__`` happens to import."""
    out: set[str] = set()
    package = module if is_package else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            subs = {f"{base}.{a.name}" for a in node.names if _module_file(f"{base}.{a.name}")}
            out |= subs or {base}
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    out.add(arg.value)
    return out


def _closure(module: str, source: str | None = None) -> set[str]:
    seen: set[str] = set()
    todo = [(module, source)]
    while todo:
        name, text = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = _module_file(name)
        if text is None:
            if path is None:
                continue
            text = path.read_text()
        is_package = path is not None and path.name == "__init__.py"
        todo += [(m, None) for m in _imports(text, name, is_package) if m.startswith("sibyl")]
    return seen


def test_the_probes_import_closure_holds_none_of_the_code_it_audits():
    closure = _closure("sibyl.doctor.probes.venue_rules")
    audited = {m for m in closure if m.startswith(_AUDITED)}
    assert audited == set(), audited
    # What it DOES use, by design: the station table (and that table's parser), the civil
    # day basis, and the doctor's own framework.
    assert "sibyl.domains.weather.venue_stations" in closure
    assert "sibyl.civil" in closure


@pytest.mark.parametrize(
    "line",
    [
        "from sibyl import reality",
        "from sibyl.reality import determination_store",
        "import sibyl.reality.kalshi_determination as kd",
        "from sibyl.domains.weather import parser",
        "from sibyl.domains.weather.parser import target_day_end",
        "importlib.import_module('sibyl.reality.determination_store')",
        "__import__('sibyl.domains.weather.parser')",
    ],
)
def test_the_closure_walk_sees_every_import_form(line):
    # The round-1 test read ImportFrom.module only: `from sibyl import reality` and an
    # import_module call walked past it. Each form, injected into the probe's own source,
    # must surface an audited module.
    source = Path(vr.__file__).read_text() + f"\n\ndef _injected():\n    {line}\n"
    closure = _closure("sibyl.doctor.probes.venue_rules", source)
    assert {m for m in closure if m.startswith(_AUDITED)}, line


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


# ── one market over time: CRITICAL only when the station or source moved (round 1, K2) ──


@pytest.mark.parametrize(
    ("ticker", "old", "new"),
    [
        (POST, CHI_TODAY, CHI_ORD),  # a station swap after the snapshot
        ("KXHIGHCHI-26AUG13-B80.5", CHI_26AUG13, CHI_26AUG14),  # NWS -> TWC, the real texts
    ],
    ids=["station-swap", "nws-to-twc"],
)
def test_one_market_whose_station_or_source_moved_is_critical_in_any_era(ticker, old, new):
    result = _result([_row(ticker, old, 30), _row(ticker, new, 1)])
    entry = _kinds(result)["rules_changed_in_market"]
    assert entry["tickers"] == [ticker]
    assert entry["texts"][ticker] == sorted({old, new}), "both texts travel with the finding"


@pytest.mark.parametrize(
    ("new", "spelling_only"),
    [
        (CHI_TODAY.replace("If the", "If  the"), True),  # doubled space
        (CHI_TODAY.replace("recorded at", "recorded at"), True),  # a no-break space
        (CHI_TODAY + " ", True),  # trailing whitespace
        (CHI_AVERAGE, False),  # a wording change that keeps the station
    ],
    ids=["double-space", "nbsp", "trailing", "maximum-to-average"],
)
def test_any_other_text_change_in_a_market_is_a_named_warning_never_critical(new, spelling_only):
    result = _result([_row(POST, CHI_TODAY, 30), _row(POST, new, 1)])
    assert _at_severity(result, Severity.CRITICAL) == []
    entry = _varied(result)
    assert entry["kind"] == "rules_text_varied_in_market"
    assert entry["tickers"] == [POST]
    assert entry["texts"][POST] == sorted({CHI_TODAY, new})
    assert entry["spelling_only"] == [spelling_only]


def test_a_month_the_venue_spells_two_ways_is_a_warning_on_the_venues_own_text():
    june = _train_leg_with("June")
    jun = june.replace("for June ", "for Jun ")
    assert vs.parse_rules(june) == vs.parse_rules(jun)  # equal: the same station and source
    other = "KXHIGHCHI-26JUN03-B80.5"  # before the cut: compared with itself only
    result = _result([_row(other, june, 30), _row(other, jun, 1), _row(POST, CHI_TODAY)])
    assert _at_severity(result, Severity.CRITICAL) == []
    assert _varied(result)["spelling_only"] == [False]


def test_a_no_break_space_never_moves_the_parsed_station():
    nbsp = CHI_TODAY.replace("Chicago (CLIMDW)", "Chicago (CLIMDW)")
    assert vs.parse_rules(vr.normalised_rules(nbsp)) == vs.parse_rules(CHI_TODAY)
    assert _result([_row(POST, nbsp)]).severity == Severity.OK


# ── against the station table ──────────────────────────────────────────────────────────


def test_a_post_snapshot_market_naming_another_station_is_critical_with_its_text():
    result = _result([_row(POST, CHI_ORD)])
    entry = _kinds(result)["captured_station_or_source"]
    assert entry["tickers"] == [POST]
    assert entry["expected"] == ["Chicago", "CLIMDW", "The Weather Company"]
    assert entry["found"] == [["Chicago", "CLIORD", "The Weather Company"]]
    assert entry["texts"] == {POST: [CHI_ORD]}


def test_a_post_snapshot_market_naming_another_source_is_critical():
    text = CHI_TODAY.replace("The Weather Company", "the National Weather Service")
    entry = _kinds(_result([_row(POST, text)]))["captured_station_or_source"]
    assert entry["found"] == [["Chicago", "CLIMDW", "the National Weather Service"]]


def test_a_post_snapshot_market_with_unreadable_text_is_critical():
    # The NWS-era words on a market settling after the snapshot: no (CLIxxx) code to read.
    entry = _kinds(_result([_row(POST, CHI_26AUG13)]))["captured_unparseable_rules"]
    assert entry["tickers"] == [POST]
    assert entry["texts"] == {POST: [CHI_26AUG13]}


def test_a_finding_names_every_market_and_attaches_the_texts_of_the_first_ten():
    tickers = [f"KXHIGHCHI-26OCT{d:02d}-B70.5" for d in range(2, 14)]  # 12 markets
    entry = _kinds(_result([_row(t, CHI_ORD) for t in tickers]))["captured_station_or_source"]
    assert entry["tickers"] == tickers
    assert list(entry["texts"]) == tickers[:10]


def test_the_finding_names_the_series_and_the_kind():
    finding = _critical(_result([_row(POST, CHI_ORD)]))
    assert "KXHIGHCHI" in finding.headline and "captured_station_or_source" in finding.headline
    assert finding.measured["drift_count"] == 1


@pytest.mark.parametrize(
    ("ticker", "flagged"),
    [
        ("KXHIGHCHI-26SEP29-B70.5", False),  # the day before the snapshot's: history
        ("KXHIGHCHI-26SEP30-B70.5", True),  # the snapshot's own day: it closed after the read
    ],
)
def test_the_day_cut_includes_the_snapshots_own_day(ticker, flagged):
    # Round 1, K4: the network half compares a market that closed after the snapshot was
    # read; a daily market closes after its own day ends, so the snapshot's day is in.
    result = _result([_row(ticker, CHI_ORD), _row(POST, CHI_TODAY)])
    assert (result.severity == Severity.CRITICAL) is flagged, result.findings


def test_a_series_outside_the_table_is_compared_with_itself_only():
    other = "KXLOWTCHI-26OCT02-B50.5"
    assert other.split("-")[0] not in vs.VENUE_STATIONS
    alone = _result([_row(other, CHI_ORD), _row(POST, CHI_TODAY)])
    assert alone.severity == Severity.OK
    flagged = _result([_row(other, CHI_ORD, 30), _row(other, CHI_TODAY, 1)])
    assert set(_kinds(flagged, "KXLOWTCHI")) == {"rules_changed_in_market"}


# ── a table update does not re-trip history (round 1, K5) ──────────────────────────────


def test_an_approved_move_re_captures_the_snapshot_so_old_markets_never_re_trip(monkeypatch):
    """The venue moves Chicago to O'Hare from Oct 5; the reviewed PR re-captures the
    snapshot (captured_at Oct 5) and updates the table in one change. Markets of Oct 2-4,
    captured at Midway, fall before the new cut, so they are history, not drift."""
    from dataclasses import replace

    moved = dict(vs.load_snapshot(), captured_at="2026-10-05T16:00:00Z")
    table = dict(vs.VENUE_STATIONS)
    table["KXHIGHCHI"] = replace(table["KXHIGHCHI"], cli_code="CLIORD")
    monkeypatch.setattr(vs, "load_snapshot", lambda: moved)
    monkeypatch.setattr(vs, "VENUE_STATIONS", table)
    rows = [
        _row("KXHIGHCHI-26OCT03-B70.5", CHI_TODAY),  # Midway, before the move
        _row("KXHIGHCHI-26OCT06-B70.5", CHI_ORD),  # O'Hare, after it
    ]
    assert _result(rows).severity == Severity.OK
    # The control: the same rows against the OLD cut would re-trip the Midway market.
    monkeypatch.setattr(
        vs, "load_snapshot", lambda: dict(moved, captured_at="2026-09-30T16:38:56Z")
    )
    assert _result(rows).severity == Severity.CRITICAL


def test_the_snapshots_texts_name_the_days_it_was_read_on():
    """The cut is the snapshot's captured_at; the table is pinned to the snapshot's texts
    (test_venue_stations). Each series' text names a day within two days of the read, so
    a text edited without a new read (which would move the table but not the cut) fails
    here rather than re-tripping history."""
    snapshot = vs.load_snapshot()
    read_on = datetime.fromisoformat(snapshot["captured_at"].replace("Z", "+00:00")).date()
    for series, row in snapshot["series"].items():
        m = vs._DAY.search(row["rules_primary"])
        assert m is not None, series
        text_day = m.group(0)[len("for ") :]
        day = None
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                day = datetime.strptime(text_day, fmt).date()
            except ValueError:
                continue
        assert day is not None, (series, text_day)
        assert 0 <= (day - read_on).days <= 2, (series, day, read_on)


# ── the parse of the real texts (round 1, K6) ──────────────────────────────────────────


def test_both_eras_parse_to_full_distinct_sources():
    nws_source = vs._SOURCE.search(CHI_26AUG13).group("source")
    twc = vs.parse_rules(CHI_26AUG14)
    assert nws_source == "the National Weather Service's Climatological Report (Daily)"
    assert twc == ("Chicago", "CLIMDW", "The Weather Company")
    assert vs.parse_rules(CHI_26AUG13) is None  # no (CLIxxx) code in the NWS era: CRITICAL
    assert nws_source != twc[2]


def test_a_source_change_after_its_first_comma_is_caught_by_the_wording_check():
    """The KNOWN LIMIT of the parse: the source stops at the first comma or period, so
    "The Weather Company, using AccuWeather" parses as "The Weather Company". Such a
    change is still seen: within one market as a named WARN with both texts, and across
    the series by the network half's wording template (CRITICAL rules_wording_changed)."""
    edited = CHI_TODAY.replace(
        "according to The Weather Company,", "according to The Weather Company, using AccuWeather,"
    )
    assert vs.parse_rules(edited) == vs.parse_rules(CHI_TODAY)
    within = _result([_row(POST, CHI_TODAY, 30), _row(POST, edited, 1)])
    assert _varied(within)["spelling_only"] == [False]
    want = vs.load_snapshot()["series"]["KXHIGHCHI"]
    across = vr.VenueRulesProbe._compare(vs, want, [{"ticker": POST, "rules_primary": edited}])
    assert across is not None and across["kind"] == "rules_wording_changed"


# ── coverage: a check over nothing is never OK (round 1, K7) ───────────────────────────


def test_nothing_checked_against_the_table_is_a_warning_never_ok():
    rows = [
        _row("KXHIGHCHI-26AUG13-B80.5", CHI_26AUG13),
        _row("KXHIGHCHI-26AUG14-B80.5", CHI_26AUG14),
    ]
    result = _result(rows)
    assert result.severity == Severity.WARN
    (warn,) = _at_severity(result, Severity.WARN)
    assert warn.measured["tickers_checked_against_the_table"] == 0
    assert _at_severity(result, Severity.OK) == [], "never an OK beside it"


def test_a_table_series_with_captures_but_no_rules_text_is_named():
    # KXHIGHNY is checked; KXHIGHCHI's post-cut markets never carried rules (e.g. the venue
    # sent rules_primary as a non-string for that series), so its station was not tested.
    ny = vs.load_snapshot()["series"]["KXHIGHNY"]["rules_primary"]
    rows = [_row("KXHIGHNY-26OCT02-B70.5", ny), _row(POST, None)]
    result = _result(rows)
    assert result.severity == Severity.WARN
    (warn,) = _at_severity(result, Severity.WARN)
    assert "KXHIGHCHI" in warn.headline and warn.measured["unchecked_series"] == 1
    assert _at_severity(result, Severity.OK) == [], "never an OK beside it"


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
    assert "no clean weather capture" in (result.error or "")


def test_a_capture_without_rules_after_its_series_carried_them_is_error():
    rows = [_row(POST, CHI_TODAY, 5), _row("KXHIGHCHI-26OCT03-B70.5", None, 1)]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert "KXHIGHCHI-26OCT03-B70.5" in (result.error or "")
    assert "non-string" in (result.error or "") and "restart" in (result.error or "")


def test_a_transitional_null_outside_the_window_ages_out():
    # Round 1, K3: one NULL capture written by a stale daemon around the deploy must not
    # hold the probe in ERROR for weeks: it counts only while it is inside the window.
    rows = [
        _at(POST, CHI_TODAY, SINCE - timedelta(days=2)),
        _at("KXHIGHCHI-26OCT01-B70.5", None, SINCE - timedelta(days=1)),
        _at("KXHIGHCHI-26OCT01-B70.5", CHI_TODAY, NOW - timedelta(hours=1)),
    ]
    assert _result(rows).severity == Severity.OK
    fresh = [*rows, _at("KXHIGHCHI-26OCT03-B70.5", None, NOW - timedelta(minutes=5))]
    assert _result(fresh).severity == Severity.ERROR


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


def test_a_regression_counts_from_the_windows_first_instant():
    # K3's bound at its instant: a NULL exactly at the window's start counts; a microsecond
    # before it does not.
    first = SINCE - timedelta(days=1)
    base = [_at(POST, CHI_TODAY, first), _at(POST, CHI_TODAY, NOW - timedelta(hours=1))]
    at_start = [*base, _at("KXHIGHCHI-26OCT03-B70.5", None, SINCE)]
    assert _result(at_start).severity == Severity.ERROR
    before = [*base, _at("KXHIGHCHI-26OCT03-B70.5", None, SINCE - timedelta(microseconds=1))]
    assert _result(before).severity == Severity.OK


def test_the_window_starts_at_since_inclusive():
    # A capture exactly at the window's start is in it; one a microsecond earlier is not
    # (the statement returns it only as an older capture of a ticker seen in the window).
    assert _result([_at(POST, CHI_TODAY, SINCE)]).severity == Severity.OK
    before = _result([_at(POST, CHI_TODAY, SINCE - timedelta(microseconds=1))])
    assert before.severity == Severity.ERROR
    assert "no clean weather capture" in (before.error or "")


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
