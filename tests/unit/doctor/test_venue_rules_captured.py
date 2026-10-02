"""#2397 (R4 B9): the captured half of the venue-rules check.

Migration 074 keeps every capture's ``rules_primary``. ``VenueRulesCapturedProbe`` reads
them back and parses each into a contract IDENTITY (station and its code, the whole source
phrase, the metric, the strike, the unit):
- one market over time: CRITICAL ``rules_changed_in_market`` naming the term that moved;
  CRITICAL ``rules_changed_identity_unknown`` when a text's wording is unknown beside another;
  WARN ``rules_text_varied_in_market`` for any other text difference;
- against the station table, for markets on or after the snapshot's day, captures fetched
  at or after the snapshot's read only: CRITICAL ``captured_terms_differ`` (the climate
  code, the whole source phrase, the metric, the unit) / ``captured_unparseable_rules``;
- the day a text names against its ticker's: CRITICAL ``rules_day_not_ticker_day``;
- coverage: WARN, never OK, when nothing was checked against the table.
The check not happening is ERROR, never OK. Driven against a fake database answering the
probe's own statement; that statement runs on Postgres in
``tests/integration/test_venue_determination_rules_primary.py``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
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
)["series"]
_SNAPSHOT = vs.load_snapshot()


def _pair_text(role: str, ticker: str) -> str:
    (text,) = [
        m["rules_primary"] for m in _PAIR[role]["response"]["markets"] if m["ticker"] == ticker
    ]
    return text


#: The venue's own words. TWC today (the snapshot), the substitution's first TWC-era leg
#: (no space before the code) and the NWS-era leg before it.
CHI_TODAY = _SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
CHI_26AUG14 = _pair_text("live_event_twc_era", "KXHIGHCHI-26AUG14-B80.5")
CHI_26AUG13 = _pair_text("live_event_nws_era", "KXHIGHCHI-26AUG13-B80.5")
CHI_ORD = CHI_TODAY.replace("(CLIMDW)", "(CLIORD)")
CHI_AVERAGE = CHI_TODAY.replace("maximum", "average")
CHI_ACCU = CHI_TODAY.replace(
    "according to The Weather Company,", "according to The Weather Company, using AccuWeather,"
)
GARBLED = "If the temperature somewhere for Oct 2, 2026 is between 70-71° then pay out."


def _train_leg_with(word: str) -> str:
    """A real TRAIN-era leg spelling its month as ``word``."""
    for legs in _TRAIN.values():
        for leg in legs:
            if f"for {word} " in leg["rules_primary"]:
                return leg["rules_primary"]
    raise AssertionError(f"no train leg spells {word!r}")


_DAY_PHRASE = re.compile(r"\bfor (?P<mon>[A-Za-z]{3,9}) (?P<dd>\d{1,2}), (?P<yy>\d{4})")


def _redate(text: str | None, ticker: str) -> str | None:
    """The text naming ITS ticker's day, in the text's own style ("Oct 1" or "June 09"):
    the venue's texts do (10,560 of 10,560 TRAIN markets), so a fixture must too. A test of
    the day check passes ``as_is=True``."""
    day = vr.ticker_day(ticker)
    if text is None or day is None:
        return text

    def sub(m: re.Match[str]) -> str:
        mon = day.strftime("%B" if len(m["mon"]) > 3 else "%b")
        dd = f"{day.day:02d}" if m["dd"].startswith("0") else str(day.day)
        return f"for {mon} {dd}, {day.year}"

    return _DAY_PHRASE.sub(sub, text, count=1)


def _row(ticker: str, rules: str | None, hours_ago: float = 1.0, *, as_is: bool = False) -> dict:
    text = rules if as_is else _redate(rules, ticker)
    return {"ticker": ticker, "fetched_at": NOW - timedelta(hours=hours_ago), "rules": text}


def _at(ticker: str, rules: str | None, at: datetime, *, as_is: bool = False) -> dict:
    text = rules if as_is else _redate(rules, ticker)
    return {"ticker": ticker, "fetched_at": at, "rules": text}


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


def _read_at(monkeypatch, at: str) -> datetime:
    monkeypatch.setattr(vs, "load_snapshot", lambda: dict(_SNAPSHOT, captured_at=at))
    return datetime.fromisoformat(at.replace("Z", "+00:00"))


POST = "KXHIGHCHI-26OCT02-B70.5"  # settles after the snapshot: checked against the table


# ── what it reads ──────────────────────────────────────────────────────────────────────


def test_it_reads_one_statement_for_the_last_seven_days_of_tickers():
    db = _Db([_row(POST, CHI_TODAY)])
    list(_probe(db).run())
    assert db.calls == [(vr.CAPTURED_ROWS_SQL, (SINCE,))]


def test_it_is_registered_and_runs_in_the_daily_digest():
    assert "venue_rules_captured" in {p.name for p in all_probes()}


def test_it_reads_every_clean_capture_whatever_its_verdict_or_status():
    # Round 1, K1: an OPEN market's capture (result '', status 'active') carries its rules
    # text, and a mid-life edit is visible mostly while it is open. The clean predicate is
    # exactly the store's usability predicate without its two verdict clauses, and nothing
    # in the statement reads the verdict or the status (round 2, M4).
    from sibyl.reality import determination_store as ds

    clean = " ".join(vr.CAPTURED_CLEAN_SQL.split())
    assert clean == "d.fetch_error IS NULL AND d.attachment = 'confirmed'"
    assert " ".join(ds._USABLE_SQL.split()) == (
        f"{clean} AND d.venue_result IS NOT NULL AND d.venue_result <> ''"
    )
    assert "venue_result" not in vr.CAPTURED_ROWS_SQL
    assert "venue_status" not in vr.CAPTURED_ROWS_SQL


# ── the identity parse, on the venue's own words (round 2, M1) ─────────────────────────


def test_the_snapshots_texts_parse_to_the_tables_code_and_source():
    for series, row in _SNAPSHOT["series"].items():
        ident = vr.rules_identity(row["rules_primary"])
        assert ident is not None, series
        table = vs.VENUE_STATIONS[series]
        assert (ident.cli_code, ident.source, ident.metric, ident.unit) == (
            table.cli_code,
            table.source.casefold(),
            "max",
            "F",
        ), series


def test_the_train_sample_parses_to_exactly_one_identity_per_series():
    """The committed TRAIN sample (the NWS era: four wordings, "according to" or "as
    reported by", "at" or "in"): every leg parses, and with the strike masked each series
    is ONE identity. (The full TRAIN corpus, 10,560 markets in 20 series, gives the same:
    0 unparsed, 1 identity per series; measured for the PR, not committed.)"""
    for series, legs in _TRAIN.items():
        ids = [vr.rules_identity(leg["rules_primary"]) for leg in legs]
        assert None not in ids, series
        assert len({i._replace(strike="") for i in ids}) == 1, series


def test_both_eras_parse_to_their_whole_station_and_source():
    nws, twc = vr.rules_identity(CHI_26AUG13), vr.rules_identity(CHI_26AUG14)
    assert (nws.station, nws.cli_code, nws.source) == (
        "chicago midway, il",
        None,
        "the national weather service's climatological report (daily)",
    )
    assert (twc.station, twc.cli_code, twc.source) == (
        "chicago(climdw)",
        "CLIMDW",
        "the weather company",
    )
    assert vr.moved_fields([nws, twc]) == ["station", "source"]


def test_the_source_is_the_whole_phrase_not_its_first_comma():
    assert vr.rules_identity(CHI_ACCU).source == "the weather company, using accuweather"


def test_an_unknown_wording_is_none_never_a_guess():
    assert vr.rules_identity(GARBLED) is None
    assert vr.rules_identity("") is None and vr.rules_identity(None) is None


# ── ADR-031: what the probe depends on (round 1, K8; round 2, M3) ──────────────────────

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


def _loaders(tree: ast.AST) -> set[str]:
    """``import_module``, ``__import__`` and every local alias of importlib's
    import_module (``from importlib import import_module as load``)."""
    names = {"import_module", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            names |= {a.asname or a.name for a in node.names if a.name == "import_module"}
    return names


def _imports(source: str, module: str, is_package: bool) -> set[str]:
    """Every module ``source`` imports, by literal name: ``import a.b as c``, ``from a import
    b`` (``a.b`` when ``b`` is a module, else ``a``), relative forms, and literal calls of
    import_module (aliased too) and ``__import__``. ``from package import submodule``
    depends on the SUBMODULE, not on whatever the package's ``__init__`` imports."""
    out: set[str] = set()
    tree = ast.parse(source)
    loaders = _loaders(tree)
    package = module if is_package else module.rpartition(".")[0]
    for node in ast.walk(tree):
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
            if name in loaders and node.args:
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


def test_the_probes_import_statements_reach_none_of_the_code_it_audits():
    closure = _closure("sibyl.doctor.probes.venue_rules")
    audited = {m for m in closure if m.startswith(_AUDITED)}
    assert audited == set(), audited
    assert "sibyl.domains.weather.venue_stations" in closure
    assert "sibyl.civil" in closure


@pytest.mark.parametrize(
    "lines",
    [
        ["from sibyl import reality"],
        ["from sibyl.reality import determination_store"],
        ["import sibyl.reality.kalshi_determination as kd"],
        ["from sibyl.domains.weather import parser"],
        ["from sibyl.domains.weather.parser import target_day_end"],
        ["importlib.import_module('sibyl.reality.determination_store')"],
        ["__import__('sibyl.domains.weather.parser')"],
        ["from importlib import import_module as load", "load('sibyl.reality.store')"],
    ],
)
def test_the_closure_walk_sees_every_import_form(lines):
    body = "\n".join(f"    {line}" for line in lines)
    source = Path(vr.__file__).read_text() + f"\n\ndef _injected():\n{body}\n"
    closure = _closure("sibyl.doctor.probes.venue_rules", source)
    assert {m for m in closure if m.startswith(_AUDITED)}, lines


_SYS_MODULES_PROBE = """
import json, sys
from datetime import UTC, datetime, timedelta
from sibyl.doctor import run_probes
from sibyl.doctor.probes import venue_rules as vr
from sibyl.domains.weather import venue_stations as vs
now = datetime(2026, 10, 8, 12, tzinfo=UTC)
text = vs.load_snapshot()["series"]["KXHIGHCHI"]["rules_primary"]
row = {"ticker": "KXHIGHCHI-26OCT01-B69.5", "fetched_at": now - timedelta(hours=1), "rules": text}
class Db:
    def fetch_all_dicts(self, q, p=None):
        return [dict(row)]
(r,) = run_probes([vr.VenueRulesCapturedProbe(db=Db(), clock=lambda: now)])
audited = ("sibyl.reality", "sibyl.domains.weather.parser")
print(json.dumps({"severity": r.severity.label,
                  "loaded": sorted(m for m in sys.modules if m.startswith(audited))}))
"""


def test_what_running_the_probe_loads_stated_honestly():
    """Round 2, M3. Running the probe imports the station table, and Python runs the
    weather PACKAGE's ``__init__`` to reach it, which imports the weather model and with it
    ``sibyl.domains.weather.parser``. So the audited parser IS in the process. It is never
    called (the poison test below), and nothing from ``sibyl.reality`` is loaded at all."""
    out = subprocess.run(
        [sys.executable, "-c", _SYS_MODULES_PROBE],
        capture_output=True,
        text=True,
        check=True,
        cwd=_REPO,
        env={**os.environ, "PYTHONPATH": str(_REPO / "src")},
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["severity"] == "OK"
    assert got["loaded"] == ["sibyl.domains.weather.parser"]


def test_the_probe_reaches_its_verdicts_with_the_audited_code_poisoned(monkeypatch):
    """Round 2, M3: the parser's and the store's entry points raise, and every verdict the
    probe reaches is unchanged. Behaviour, not imports, is the independence claim."""
    import sibyl.domains.weather.parser as parser
    import sibyl.reality.determination_store as ds
    import sibyl.reality.kalshi_determination as kd

    def poison(*a, **k):
        raise AssertionError("the probe called the code it audits")

    cases = [
        [_row(POST, CHI_TODAY)],
        [_row(POST, CHI_ORD)],
        [_row(POST, CHI_TODAY, 30), _row(POST, CHI_AVERAGE, 1)],
        [_row(POST, CHI_TODAY, 30), _row(POST, CHI_TODAY + " ", 1)],
        [_row(POST, CHI_TODAY, 5), _row("KXHIGHCHI-26OCT03-B70.5", None, 1)],
    ]

    def verdicts():
        return [
            (r.severity, r.error, [f.headline for f in r.findings]) for r in map(_result, cases)
        ]

    clean = verdicts()
    for target, name in [
        (parser, "target_day_end"),
        (parser.WeatherContractParser, "parse"),
        (ds, "venue_verdicts"),
        (ds, "settlement_value_cents"),
        (ds.DeterminationStore, "record"),
        (kd, "fetch_determination"),
    ]:
        monkeypatch.setattr(target, name, poison)
    assert verdicts() == clean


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


def test_control_the_first_twc_era_spelling_re_captured_after_the_read_is_not_drift():
    # Round 2, M2's control: 26AUG14 is re-captured long after the snapshot was read, but
    # its day is before the cut, so its own (older) wording is never compared.
    result = _result([_row("KXHIGHCHI-26AUG14-B80.5", CHI_26AUG14), _row(POST, CHI_TODAY)])
    assert result.severity == Severity.OK


def test_the_no_space_spelling_after_the_snapshot_is_the_same_station():
    result = _result([_row(POST, CHI_26AUG14.replace("Aug 14", "Oct 2"))])
    assert result.severity == Severity.OK, result.findings


# ── one market over time (round 2, M1) ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ticker", "old", "new", "moved"),
    [
        (POST, CHI_TODAY, CHI_ORD, ["station"]),
        ("KXHIGHCHI-26AUG13-B80.5", CHI_26AUG13, CHI_26AUG14, ["station", "source"]),
        (POST, CHI_TODAY, CHI_AVERAGE, ["metric"]),
        (POST, CHI_TODAY, CHI_TODAY.replace("between 69-70", "between 71-72"), ["strike"]),
        (POST, CHI_TODAY, CHI_ACCU, ["source"]),
        (POST, CHI_TODAY, CHI_TODAY.replace("° fahrenheit", "° celsius"), ["unit"]),
        (
            "KXHIGHCHI-26AUG13-B80.5",
            CHI_26AUG13,
            CHI_26AUG13.replace("Chicago Midway, IL", "Chicago O'Hare, IL"),
            ["station"],
        ),
        (
            "KXHIGHCHI-26AUG13-B80.5",
            CHI_26AUG13,
            CHI_26AUG13.replace("Climatological Report (Daily)", "Daily Summary"),
            ["source"],
        ),
    ],
    ids=[
        "station-code",
        "nws-to-twc",
        "metric",
        "strike",
        "source-suffix",
        "celsius",
        "nws-station",
        "nws-source",
    ],
)
def test_a_moved_contract_term_in_one_market_is_critical_and_named(ticker, old, new, moved):
    result = _result([_row(ticker, old, 30), _row(ticker, new, 1), _row(POST, CHI_TODAY)])
    if ticker == POST:
        result = _result([_row(ticker, old, 30), _row(ticker, new, 1)])
    entry = _kinds(result)["rules_changed_in_market"]
    assert entry["tickers"] == [ticker]
    assert entry["moved"] == moved
    both = sorted({_redate(old, ticker), _redate(new, ticker)})
    assert entry["texts"][ticker] == both, "both texts travel with the finding"


@pytest.mark.parametrize(
    ("new", "spelling_only"),
    [
        (CHI_TODAY.replace("If the", "If  the"), True),
        (CHI_TODAY.replace("recorded at", "recorded at"), True),
        (CHI_TODAY + " ", True),
        (CHI_TODAY.replace("recorded at", "recorded in"), False),
        (CHI_TODAY.replace("maximum", "highest"), False),
        (CHI_TODAY.replace("Chicago (CLIMDW)", "Chicago Midway (CLIMDW)"), False),
    ],
    ids=["double-space", "nbsp", "trailing", "at-to-in", "maximum-to-highest", "respelt-city"],
)
def test_a_text_change_that_keeps_every_term_is_a_named_warning(new, spelling_only):
    result = _result([_row(POST, CHI_TODAY, 30), _row(POST, new, 1)])
    assert _at_severity(result, Severity.CRITICAL) == []
    assert _at_severity(result, Severity.OK) == [], "never an OK beside the warning"
    entry = _varied(result)
    assert entry["kind"] == "rules_text_varied_in_market"
    assert entry["tickers"] == [POST]
    assert entry["texts"][POST] == sorted({_redate(CHI_TODAY, POST), _redate(new, POST)})
    assert entry["spelling_only"] == [spelling_only]


def test_a_month_the_venue_spells_two_ways_is_a_warning_on_the_venues_own_text():
    june = _train_leg_with("June")
    jun = june.replace("for June ", "for Jun ")
    assert vr.rules_identity(june) == vr.rules_identity(jun) is not None
    other = "KXHIGHCHI-26JUN03-B80.5"  # before the cut: compared with itself only
    result = _result([_row(other, june, 30), _row(other, jun, 1), _row(POST, CHI_TODAY)])
    assert _at_severity(result, Severity.CRITICAL) == []
    assert _varied(result)["spelling_only"] == [False]


@pytest.mark.parametrize(
    "texts",
    [
        [CHI_TODAY, GARBLED],  # one parses, one does not
        [GARBLED, "Pay out if Chicago hits 70° on Oct 2, 2026."],  # two unknown wordings
    ],
    ids=["beside-a-parse", "two-unknown"],
)
def test_an_unknown_wording_beside_another_text_is_its_own_critical(texts):
    rows = [_row(POST, t, 30 - i) for i, t in enumerate(texts)]
    kinds = _kinds(_result(rows))
    assert "rules_changed_identity_unknown" in kinds
    assert "rules_changed_in_market" not in kinds, "None is never a moved station"
    assert kinds["rules_changed_identity_unknown"]["texts"][POST] == sorted(
        _redate(t, POST) for t in texts
    )


def test_two_unknown_wordings_that_differ_only_in_strike_and_day_are_a_warning():
    other = "KXLOWTCHI-26OCT02-B70.5"
    a = "Pay if the high for Oct 2, 2026 is between 70-71° somewhere."
    b = "Pay if the high for Oct 3, 2026 is between 72-73° somewhere."
    result = _result([_row(other, a, 30), _row(other, b, 1), _row(POST, CHI_TODAY)])
    assert _at_severity(result, Severity.CRITICAL) == []
    assert _varied(result, "KXLOWTCHI")["tickers"] == [other]


def test_a_no_break_space_never_moves_the_parsed_station():
    nbsp = CHI_TODAY.replace("Chicago (CLIMDW)", "Chicago (CLIMDW)")
    assert vr.rules_identity(nbsp) == vr.rules_identity(CHI_TODAY)
    assert _result([_row(POST, nbsp)]).severity == Severity.OK


# ── against the station table ──────────────────────────────────────────────────────────


def test_a_post_snapshot_market_naming_another_station_is_critical_with_its_text():
    entry = _kinds(_result([_row(POST, CHI_ORD)]))["captured_terms_differ"]
    assert entry["tickers"] == [POST]
    assert entry["expected"] == ["CLIMDW", "the weather company", "max", "F"]
    assert entry["found"] == [["CLIORD", "the weather company", "max", "F"]]
    assert entry["moved"] == ["station"]
    assert entry["texts"] == {POST: [_redate(CHI_ORD, POST)]}, "the raw text, not the key"


@pytest.mark.parametrize(
    "text",
    [CHI_ACCU, CHI_TODAY.replace("The Weather Company", "the National Weather Service")],
    ids=["punctuated-suffix", "another-source"],
)
def test_a_single_capture_naming_another_source_phrase_is_critical(text):
    # Round 2, M1: a reproduced OK on "The Weather Company, using AccuWeather".
    entry = _kinds(_result([_row(POST, text)]))["captured_terms_differ"]
    assert entry["moved"] == ["source"]


def test_an_nws_era_text_after_the_snapshot_names_another_station_and_source():
    entry = _kinds(_result([_row(POST, CHI_26AUG13)]))["captured_terms_differ"]
    assert entry["moved"] == ["station", "source"]


def test_a_post_snapshot_market_with_an_unknown_wording_is_critical():
    entry = _kinds(_result([_row(POST, GARBLED)]))["captured_unparseable_rules"]
    assert entry["tickers"] == [POST]
    assert entry["texts"] == {POST: [_redate(GARBLED, POST)]}


def test_a_city_respelt_around_the_same_code_is_not_a_move():
    respelt = CHI_TODAY.replace("Chicago (CLIMDW)", "Chicago Midway (CLIMDW)")
    assert _result([_row(POST, respelt)]).severity == Severity.OK


def test_the_finding_names_the_series_and_the_kind():
    finding = _critical(_result([_row(POST, CHI_ORD)]))
    assert "KXHIGHCHI" in finding.headline and "captured_terms_differ" in finding.headline
    assert finding.measured["drift_count"] == 1


# ── the table check is keyed to the read: target day AND capture time (round 2, M2) ────


@pytest.mark.parametrize(
    ("ticker", "flagged"),
    [
        ("KXHIGHCHI-26SEP29-B70.5", False),  # the day before the snapshot's: history
        ("KXHIGHCHI-26SEP30-B70.5", True),  # the snapshot's own day, captured after the read
    ],
)
def test_the_day_cut_includes_the_snapshots_own_day(ticker, flagged):
    result = _result([_row(ticker, CHI_ORD), _row(POST, CHI_TODAY)])
    assert (result.severity == Severity.CRITICAL) is flagged, result.findings


@pytest.mark.parametrize(("offset_s", "flagged"), [(-1, False), (0, True), (1, True)])
def test_only_captures_fetched_at_or_after_the_read_are_compared(monkeypatch, offset_s, flagged):
    """The same target day as the read, the capture one second either side of it: the
    table describes the venue from its read on, so an earlier capture is not compared."""
    read = _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    day = "KXHIGHCHI-26OCT05-B70.5"
    control = _row("KXHIGHCHI-26OCT06-B70.5", CHI_TODAY)  # after the moved read: OK
    rows = [_at(day, CHI_ORD, read + timedelta(seconds=offset_s)), control]
    assert _result(rows).severity == (Severity.CRITICAL if flagged else Severity.OK)


def test_a_market_captured_in_advance_is_compared_on_its_captures_after_the_read(monkeypatch):
    read = _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    ahead = "KXHIGHCHI-26OCT07-B70.5"
    control = _row("KXHIGHCHI-26OCT06-B70.5", CHI_TODAY)  # after the moved read: OK
    early_only = [_at(ahead, CHI_ORD, read - timedelta(hours=20)), control]
    assert _result(early_only).severity == Severity.OK
    later = [*early_only, _at(ahead, CHI_ORD, read + timedelta(hours=1))]
    assert _kinds(_result(later))["captured_terms_differ"]["tickers"] == [ahead]


def test_a_markets_captures_before_the_read_never_reach_the_table_check(monkeypatch):
    # One market, read at O'Hare before the snapshot and at Midway after it: the move is
    # seen in the market; the table check reads only the text captured since the read.
    read = _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    ahead = "KXHIGHCHI-26OCT07-B70.5"
    rows = [
        _at(ahead, CHI_ORD, read - timedelta(hours=3)),
        _at(ahead, CHI_TODAY, read + timedelta(hours=1)),
    ]
    assert set(_kinds(_result(rows))) == {"rules_changed_in_market"}


def test_a_series_outside_the_table_is_compared_with_itself_only():
    other = "KXLOWTCHI-26OCT02-B50.5"
    assert other.split("-")[0] not in vs.VENUE_STATIONS
    alone = _result([_row(other, CHI_ORD), _row(POST, CHI_TODAY)])
    assert alone.severity == Severity.OK
    flagged = _result([_row(other, CHI_ORD, 30), _row(other, CHI_TODAY, 1)])
    assert set(_kinds(flagged, "KXLOWTCHI")) == {"rules_changed_in_market"}


# ── a table update does not re-trip history (round 1, K5) ──────────────────────────────


def test_an_approved_move_re_captures_the_snapshot_so_old_markets_never_re_trip(monkeypatch):
    from dataclasses import replace

    table = dict(vs.VENUE_STATIONS)
    table["KXHIGHCHI"] = replace(table["KXHIGHCHI"], cli_code="CLIORD")
    _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    monkeypatch.setattr(vs, "VENUE_STATIONS", table)
    rows = [
        _row("KXHIGHCHI-26OCT03-B70.5", CHI_TODAY),  # Midway, before the move
        _row("KXHIGHCHI-26OCT06-B70.5", CHI_ORD),  # O'Hare, after it
    ]
    assert _result(rows).severity == Severity.OK
    _read_at(monkeypatch, _SNAPSHOT["captured_at"])
    assert _result(rows).severity == Severity.CRITICAL


def test_the_snapshots_texts_name_the_days_it_was_read_on():
    read_on = datetime.fromisoformat(_SNAPSHOT["captured_at"].replace("Z", "+00:00")).date()
    for series, row in _SNAPSHOT["series"].items():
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


def test_a_source_change_is_also_caught_by_the_network_wording_check():
    want = _SNAPSHOT["series"]["KXHIGHCHI"]
    across = vr.VenueRulesProbe._compare(vs, want, [{"ticker": POST, "rules_primary": CHI_ACCU}])
    assert across is not None and across["kind"] == "rules_wording_changed"


# ── coverage: a check over nothing is never OK (round 1, K7) ───────────────────────────


def test_train_era_texts_are_never_compared_with_the_twc_table():
    """Every TRAIN text names the NWS Climatological Report; the table (read 09-30) says
    The Weather Company for every series: the venue changed the SOURCE for all of them
    between Aug 1 and Sep 30. Replayed as captures fetched after the read, TRAIN markets
    (days May-Jul, before the cut) are compared only with themselves: no CRITICAL, and the
    coverage WARN says nothing was checked against the table."""
    rows = [_row(leg["ticker"], leg["rules_primary"]) for legs in _TRAIN.values() for leg in legs]
    assert {vr.rules_identity(r["rules"]).source for r in rows} == {
        "the national weather service's climatological report (daily)"
    }
    result = _result(rows)
    assert _at_severity(result, Severity.CRITICAL) == []
    (warn,) = _at_severity(result, Severity.WARN)
    assert warn.measured["tickers_checked_against_the_table"] == 0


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


def test_a_market_captured_only_before_the_read_is_not_counted_as_unchecked(monkeypatch):
    # Coverage counts a market only once it is captured SINCE the read: KXHIGHNY's only
    # post-cut market was read before the snapshot, so NY is neither checked nor missing.
    read = _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    ny = _SNAPSHOT["series"]["KXHIGHNY"]["rules_primary"]
    rows = [
        _at("KXHIGHNY-26OCT07-B70.5", ny, read - timedelta(hours=3)),
        _row("KXHIGHCHI-26OCT06-B70.5", CHI_TODAY),
    ]
    assert _result(rows).severity == Severity.OK


def test_a_table_series_with_captures_but_no_rules_text_is_named():
    ny = _SNAPSHOT["series"]["KXHIGHNY"]["rules_primary"]
    rows = [_row("KXHIGHNY-26OCT02-B70.5", ny), _row(POST, None)]
    result = _result(rows)
    assert result.severity == Severity.WARN
    (warn,) = _at_severity(result, Severity.WARN)
    assert "KXHIGHCHI" in warn.headline and warn.measured["unchecked_series"] == 1
    assert _at_severity(result, Severity.OK) == [], "never an OK beside it"


# ── a finding stays bounded (round 2, M5) ──────────────────────────────────────────────


def test_a_finding_names_every_market_and_bounds_its_texts():
    tickers = [f"KXHIGHCHI-26OCT{d:02d}-B70.5" for d in range(2, 27)]  # 25 markets
    entry = _kinds(_result([_row(t, CHI_ORD) for t in tickers]))["captured_terms_differ"]
    assert entry["tickers"] == tickers
    assert sum(len(v) for v in entry["texts"].values()) == 20
    assert entry["texts_omitted"] == 5


def test_a_long_text_is_clipped_in_the_finding():
    long = GARBLED + " " + "x" * 2000
    entry = _kinds(_result([_row(POST, long)]))["captured_unparseable_rules"]
    (shown,) = entry["texts"][POST]
    long = _redate(long, POST)
    assert shown == long[:500] + f"…[+{len(long) - 500} chars]"


@pytest.mark.parametrize(("extra", "clipped"), [(0, False), (1, True)])
def test_a_text_is_clipped_only_past_the_limit(extra, clipped):
    text = GARBLED + "x" * (500 - len(GARBLED) + extra)
    entry = _kinds(_result([_row(POST, text)]))["captured_unparseable_rules"]
    (shown,) = entry["texts"][POST]
    assert (shown != text) is clipped


def test_a_markets_second_text_is_kept_while_the_cap_has_room():
    # _add's merge branch: a market already listed gets its further texts until the cap.
    tickers = [f"KXHIGHCHI-26OCT{d:02d}-B70.5" for d in range(2, 11)]  # 9 markets, 1 text
    last = "KXHIGHCHI-26OCT11-B70.5"
    other = CHI_TODAY.replace("(CLIMDW)", "(CLIXYZ)")
    rows = [_row(t, CHI_ORD) for t in tickers] + [_row(last, CHI_ORD, 30), _row(last, other, 1)]
    entry = _kinds(_result(rows))["captured_terms_differ"]
    assert entry["texts"][last] == sorted([_redate(CHI_ORD, last), _redate(other, last)])


# ── ERROR: the check did not happen ────────────────────────────────────────────────────


def test_a_database_error_is_error_never_ok():
    result = _result(raises=RuntimeError("column d.venue_rules_primary does not exist"))
    assert result.severity == Severity.ERROR
    assert result.findings == []


def test_the_first_run_after_deploy_before_a_capture_sweep_is_error():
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
    rows = [
        _at(POST, CHI_TODAY, SINCE - timedelta(days=2)),
        _at("KXHIGHCHI-26OCT01-B70.5", None, SINCE - timedelta(days=1)),
        _at("KXHIGHCHI-26OCT01-B70.5", CHI_TODAY, NOW - timedelta(hours=1)),
    ]
    assert _result(rows).severity == Severity.OK
    fresh = [*rows, _at("KXHIGHCHI-26OCT03-B70.5", None, NOW - timedelta(minutes=5))]
    assert _result(fresh).severity == Severity.ERROR


def test_control_captures_without_rules_before_the_first_one_that_has_them_are_history():
    rows = [_row("KXHIGHCHI-26OCT01-B70.5", None, 30), _row(POST, CHI_TODAY, 1)]
    assert _result(rows).severity == Severity.OK


def test_a_drift_already_proven_is_reported_before_the_error():
    rows = [_row(POST, CHI_ORD, 5), _row("KXHIGHCHI-26OCT03-B70.5", None, 1)]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert _kinds(result)["captured_terms_differ"]["tickers"] == [POST]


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
    first = NOW - timedelta(hours=5)
    same = [_at(POST, CHI_TODAY, first), _at("KXHIGHCHI-26OCT03-B70.5", None, first)]
    assert _result(same).severity == Severity.OK
    later = [
        _at(POST, CHI_TODAY, first),
        _at("KXHIGHCHI-26OCT03-B70.5", None, first + timedelta(microseconds=1)),
    ]
    assert _result(later).severity == Severity.ERROR


def test_a_regression_counts_from_the_windows_first_instant():
    first = SINCE - timedelta(days=1)
    base = [_at(POST, CHI_TODAY, first), _at(POST, CHI_TODAY, NOW - timedelta(hours=1))]
    at_start = [*base, _at("KXHIGHCHI-26OCT03-B70.5", None, SINCE)]
    assert _result(at_start).severity == Severity.ERROR
    before = [*base, _at("KXHIGHCHI-26OCT03-B70.5", None, SINCE - timedelta(microseconds=1))]
    assert _result(before).severity == Severity.OK


def test_the_window_starts_at_since_inclusive():
    assert _result([_at(POST, CHI_TODAY, SINCE)]).severity == Severity.OK
    before = _result([_at(POST, CHI_TODAY, SINCE - timedelta(microseconds=1))])
    assert before.severity == Severity.ERROR
    assert "no clean weather capture" in (before.error or "")


def test_the_series_first_rules_capture_is_the_earliest_whatever_the_row_order():
    rows = [
        _at("KXHIGHCHI-26OCT02-B70.5", CHI_TODAY, NOW - timedelta(hours=1)),
        _at("KXHIGHCHI-26OCT03-B70.5", CHI_TODAY, NOW - timedelta(hours=30)),
        _at("KXHIGHCHI-26OCT04-B70.5", None, NOW - timedelta(hours=10)),
    ]
    result = _result(rows)
    assert result.severity == Severity.ERROR
    assert "KXHIGHCHI-26OCT04-B70.5" in (result.error or "")


# ── round 3: the table check covers every term; typography is spelling; the day ────────

TYPOGRAPHY = {
    "case": CHI_TODAY.replace("The Weather Company", "the Weather Company"),
    "curly-quoted-source": CHI_TODAY.replace(
        "according to The Weather Company", "according to “The Weather Company”"
    ),
    "zero-width-space": CHI_TODAY.replace("Weather Company", "Weather​ Company"),
    "space-before-degree": CHI_TODAY.replace("70°", "70 °"),
    "en-dash": CHI_TODAY.replace("69-70", "69–70"),
    "spaced-hyphen": CHI_TODAY.replace("69-70", "69 - 70"),
}


@pytest.mark.parametrize(
    ("text", "moved"),
    [
        (CHI_TODAY.replace("maximum", "average"), ["metric"]),
        (CHI_TODAY.replace("maximum", "minimum"), ["metric"]),
        (CHI_TODAY.replace("maximum", "mean"), ["metric"]),
        (CHI_TODAY.replace("° fahrenheit", "° celsius"), ["unit"]),
    ],
    ids=["average", "minimum", "mean", "celsius"],
)
def test_a_single_capture_with_another_metric_or_unit_than_the_snapshot_is_critical(text, moved):
    # Round 3: the table rows hold the station and source; the snapshot's own text holds
    # the metric and unit, ('max', 'F') for all 24 series.
    entry = _kinds(_result([_row(POST, text)]))["captured_terms_differ"]
    assert entry["moved"] == moved


@pytest.mark.parametrize("variant", list(TYPOGRAPHY), ids=list(TYPOGRAPHY))
def test_typography_is_spelling_in_a_market_and_against_the_table(variant):
    text = TYPOGRAPHY[variant]
    assert vr.rules_identity(text) == vr.rules_identity(CHI_TODAY)
    assert _result([_row(POST, text)]).severity == Severity.OK
    in_market = _result([_row(POST, CHI_TODAY, 30), _row(POST, text, 1)])
    assert _at_severity(in_market, Severity.CRITICAL) == []
    assert _varied(in_market)["tickers"] == [POST]


def test_a_curly_apostrophe_in_an_nws_source_is_spelling():
    curly = CHI_26AUG13.replace("Service's", "Service’s")
    assert vr.rules_identity(curly) == vr.rules_identity(CHI_26AUG13)


@pytest.mark.parametrize(
    ("variant", "kind"),
    [("case", None), ("zero-width-space", None), ("curly-quoted-source", "rules_wording_changed")],
    ids=["case", "zero-width-space", "curly-quoted-source"],
)
def test_the_network_half_reads_the_same_typography_as_the_same_station_and_source(variant, kind):
    """The halves agree on the station and the source. The network half's wording template
    keeps quote marks as words (it compares wording across a series), so a quoted source is
    a wording change there and spelling here; case and a zero-width space are neither."""
    want = _SNAPSHOT["series"]["KXHIGHCHI"]
    leg = {
        "ticker": POST,
        "rules_primary": TYPOGRAPHY[variant],
        "strike_type": "between",  # the leg's own fields, as the venue serves them
        "floor_strike": 69,
        "cap_strike": 70,
    }
    found = vr.VenueRulesProbe._compare(vs, want, [leg])
    assert (found or {}).get("kind") == kind, found


def test_a_strike_worded_otherwise_is_an_unknown_wording_not_a_moved_strike():
    other = CHI_TODAY.replace("between 69-70", "between 69 and 70")
    assert vr.rules_identity(other) is None
    kinds = _kinds(_result([_row(POST, CHI_TODAY, 30), _row(POST, other, 1)]))
    assert "rules_changed_identity_unknown" in kinds and "rules_changed_in_market" not in kinds


def test_the_strike_is_numbers_so_a_real_edit_stays_critical():
    moved = _kinds(
        _result([_row(POST, CHI_TODAY, 30), _row(POST, CHI_TODAY.replace("69-70", "70-71"), 1)])
    )["rules_changed_in_market"]["moved"]
    assert moved == ["strike"]


def test_a_text_naming_another_day_than_its_ticker_is_critical():
    # A single off-day capture: the text says Oct 1, the ticker Oct 2.
    entry = _kinds(_result([_row(POST, CHI_TODAY, as_is=True)]))["rules_day_not_ticker_day"]
    assert (entry["expected"], entry["found"], entry["tickers"]) == (
        "2026-10-02",
        ["2026-10-01"],
        [POST],
    )


def test_a_long_month_text_naming_another_day_is_critical():
    # The legacy series spell the month in full ("for June 09, 2026").
    june = _train_leg_with("June")
    ticker = "KXHIGHCHI-26JUN03-B80.5"
    text = _redate(june, "KXHIGHCHI-26JUN04-B80.5")  # names June 04 on a June 3 ticker
    entry = _kinds(_result([_row(ticker, text, as_is=True), _row(POST, CHI_TODAY)]))[
        "rules_day_not_ticker_day"
    ]
    assert entry["found"] == ["2026-06-04"]


def test_the_day_moving_inside_a_market_is_critical():
    oct1 = "KXHIGHCHI-26OCT01-B69.5"
    rows = [
        _row(oct1, CHI_TODAY, 30, as_is=True),  # names Oct 1: its own day
        _row(oct1, CHI_TODAY.replace("Oct 1", "Oct 2"), 1, as_is=True),
    ]
    entry = _kinds(_result(rows))["rules_day_not_ticker_day"]
    assert entry["found"] == ["2026-10-02"] and entry["tickers"] == [oct1]


def test_control_a_text_naming_its_tickers_day_is_not_flagged():
    oct1 = "KXHIGHCHI-26OCT01-B69.5"
    assert _result([_row(oct1, CHI_TODAY, as_is=True)]).severity == Severity.OK


# ── round 3: the read bound is an instant, whatever the offset a capture is written in ──


def test_the_read_bound_compares_instants_not_wall_clocks(monkeypatch):
    from datetime import timezone

    _read_at(monkeypatch, "2026-10-05T16:00:00Z")
    day = "KXHIGHCHI-26OCT05-B70.5"
    control = _row("KXHIGHCHI-26OCT06-B70.5", CHI_TODAY)
    # 12:30 at UTC-4 is 16:30Z: after the read, though its wall clock reads before 16:00.
    after = datetime(2026, 10, 5, 12, 30, tzinfo=timezone(timedelta(hours=-4)))
    assert _result([_at(day, CHI_ORD, after), control]).severity == Severity.CRITICAL
    # 17:00 at UTC+2 is 15:00Z: before the read, though its wall clock reads after 16:00.
    before = datetime(2026, 10, 5, 17, 0, tzinfo=timezone(timedelta(hours=2)))
    assert _result([_at(day, CHI_ORD, before), control]).severity == Severity.OK


# ── round 3: the poison test also walks the unknown-wording and coverage paths ──────────


def test_the_unknown_wording_and_coverage_paths_hold_with_the_audited_code_poisoned(monkeypatch):
    import sibyl.domains.weather.parser as parser
    import sibyl.reality.determination_store as ds

    def poison(*a, **k):
        raise AssertionError("the probe called the code it audits")

    cases = [
        [_row(POST, GARBLED)],  # captured_unparseable_rules
        [_row(POST, CHI_TODAY, 30), _row(POST, GARBLED, 1)],  # identity unknown
        [_row("KXHIGHCHI-26AUG13-B80.5", CHI_26AUG13)],  # coverage WARN
    ]

    def verdicts():
        return [
            (r.severity, r.error, [f.headline for f in r.findings]) for r in map(_result, cases)
        ]

    clean = verdicts()
    for target, name in [
        (parser, "target_day_end"),
        (parser.WeatherContractParser, "parse"),
        (ds, "venue_verdicts"),
        (ds.DeterminationStore, "record"),
    ]:
        monkeypatch.setattr(target, name, poison)
    assert verdicts() == clean
    assert [v[0] for v in clean] == [Severity.CRITICAL, Severity.CRITICAL, Severity.WARN]


# ── round 3: a finding keeps distinct texts, and stays bounded across series ────────────


def test_two_texts_that_clip_alike_are_both_kept():
    head = GARBLED + "x" * 600
    a, b = head + "a", head + "b"
    entry = _kinds(_result([_row(POST, a, 30), _row(POST, b, 1)]))["captured_unparseable_rules"]
    assert len(entry["texts"][POST]) == 2


def test_a_venue_wide_change_is_bounded_per_finding():
    series = ["KXHIGHCHI", "KXHIGHNY", "KXHIGHDEN", "KXHIGHLAX"]
    rows = []
    for s in series:
        text = _SNAPSHOT["series"][s]["rules_primary"]
        code = vs.VENUE_STATIONS[s].cli_code
        moved = text.replace(f"({code})", "(CLIXYZ)")
        rows += [_row(f"{s}-26OCT{d:02d}-B70.5", moved) for d in range(2, 22)]  # 20 each
    drift = _critical(_result(rows)).measured["drift"]
    stored = sum(len(v) for s in series for e in drift[s] for v in e["texts"].values())
    omitted = sum(e["texts_omitted"] for s in series for e in drift[s])
    assert (stored, omitted) == (60, 20)
    assert all(len(e["tickers"]) == 20 for s in series for e in drift[s]), "every market named"
