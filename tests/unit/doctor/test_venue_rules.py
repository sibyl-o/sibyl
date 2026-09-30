"""R4 (V4_DESIGN.md §3): the venue-rules reality-contact probe.

Driven against a fake venue built from the committed snapshot, so no test touches the
network. Every drift the venue could make (a station code, the source text, the series'
settlement source, the city phrase, the rules' wording, a new or a removed series, text we
cannot read) is CRITICAL. A market roll (a new day or a new strike) is not drift. A
response the probe cannot trust (a missing or malformed collection, a listing too small to
hold the snapshot) is an INSTRUMENT failure, ERROR, never "every series removed".
"""

from __future__ import annotations

import copy
import json
import re
import urllib.error

import pytest

from sibyl.doctor import all_probes, run_probes
from sibyl.doctor.probe import Severity
from sibyl.doctor.probes import venue_rules as vr
from sibyl.domains.weather import venue_stations as vs

SNAPSHOT = vs.load_snapshot()
_NY_RULES = SNAPSHOT["series"]["KXHIGHNY"]["rules_primary"]


def _other_leg(text: str) -> str:
    """The same event's tail leg: a different strike phrase, the same rules."""
    return re.sub(r"between -?\d+-\d+°", "less than 60°", text)


_PHRASE = re.compile(r"\bis (?:between (-?\d+)-(-?\d+)|less than (-?\d+)|greater than (-?\d+))°")


def _leg(ticker, text, **fields):
    """A market as the venue serves it: its strike fields agree with its own text (as for all
    10,560 archived TRAIN legs), unless a test overrides them."""
    m = {"ticker": ticker, "rules_primary": text}
    p = _PHRASE.search(text or "")
    if p and p.group(1) is not None:
        m |= {"strike_type": "between", "floor_strike": int(p.group(1)), "cap_strike": int(p.group(2))}  # fmt: skip
    elif p and p.group(3) is not None:
        m |= {"strike_type": "less", "cap_strike": int(p.group(3))}
    elif p:
        m |= {"strike_type": "greater", "floor_strike": int(p.group(4))}
    return m | fields


def _venue(
    *,
    rules=None,
    markets=None,
    sources=None,
    closed=(),
    closed_rules=None,
    absent=(),
    opened=(),
    extra=None,
    frequency="daily",
    listing_body=None,
    markets_body=None,
    strikes=None,
):
    """A fake public API.

    ``rules`` overrides a series' rules on every open leg; ``markets`` gives a series'
    open legs' texts outright; ``closed`` series are listed with no open market (their
    newest market of any status reads ``closed_rules``); ``absent`` series are not listed
    at all; ``opened`` known-inactive series gain an open market; ``extra`` adds whole
    series; ``listing_body`` / ``markets_body`` replace a raw response.
    """
    rules, markets, sources = rules or {}, markets or {}, sources or {}
    closed_rules, extra, markets_body = closed_rules or {}, extra or {}, markets_body or {}
    strikes = strikes or {}  # series -> {leg index: overriding strike fields}
    active = {
        s: dict(r) for s, r in SNAPSHOT["series"].items() if s not in closed and s not in absent
    }
    for s in opened:
        active[s] = {"sample_market": f"{s}-26OCT01-T80", "rules_primary": _NY_RULES, "settlement_sources": ["The Weather Company"]}  # fmt: skip
    active.update(extra)
    listing = [
        {
            "ticker": s,
            "frequency": frequency,
            "settlement_sources": [{"name": n} for n in sources.get(s, r["settlement_sources"])],
        }
        for s, r in active.items()
    ]
    listing += [
        {
            "ticker": s,
            "frequency": frequency,
            "settlement_sources": [
                {"name": n}
                for n in sources.get(s, SNAPSHOT["series"].get(s, {}).get("settlement_sources", []))
            ],
        }
        for s in [
            *SNAPSHOT["inactive_daily_high_series"],
            *SNAPSHOT["inactive_other_high_series"]["series"],
            *closed,
        ]
        if s not in active
    ]
    calls: list[str] = []

    def fetch(url: str) -> dict:
        calls.append(url)
        if "/series?" in url:
            return copy.deepcopy(listing_body) if listing_body is not None else {"series": listing}
        ticker = url.split("series_ticker=")[1].split("&")[0]
        if "status=open" in url:
            if ticker in markets_body:
                return copy.deepcopy(markets_body[ticker])
            if ticker not in active:
                return {"markets": []}
            if ticker in markets:
                texts = markets[ticker]
            else:
                text = rules.get(ticker, active[ticker]["rules_primary"])
                texts = [text, _other_leg(text)]
            return {
                "markets": [
                    _leg(
                        f"{active[ticker]['sample_market']}-{i}",
                        t,
                        **strikes.get(ticker, {}).get(i, {}),
                    )  # fmt: skip
                    for i, t in enumerate(texts)
                ]
            }
        # any status: a listed series with nothing open. Only markets that closed after the
        # snapshot was captured can show a drift since it; the older one must be ignored.
        if ticker in closed:
            text = closed_rules.get(ticker, SNAPSHOT["series"][ticker]["rules_primary"])
            old = "If the highest temperature recorded at Nowhere (CLIXYZ) is 70°, per the NWS."
            return {
                "markets": [
                    _leg(f"{ticker}-26AUG01-T70", old, close_time="2026-08-02T04:59:00Z"),
                    _leg(f"{ticker}-26OCT01-T70", text, close_time="2026-10-02T04:59:00Z"),
                ]
            }
        return {"markets": []}

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def _run(fetch, **kw):
    return list(vr.VenueRulesProbe(fetch_json=fetch, pause_s=0.0, **kw).run())


def _result(fetch, **kw):
    (result,) = run_probes([vr.VenueRulesProbe(fetch_json=fetch, pause_s=0.0, **kw)])
    return result


def _at(findings, severity):
    return [f for f in findings if f.severity == severity]


def _critical(findings):
    return _at(findings, Severity.CRITICAL)


def _kinds(finding, series):
    """Every drift kind reported for ``series`` (a series can drift in more than one way)."""
    return {d["kind"] for d in finding.measured["drift"][series]}


def _entry(finding, series, kind):
    (d,) = [d for d in finding.measured["drift"][series] if d["kind"] == kind]
    return d


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch):
    monkeypatch.setattr(vr.time, "sleep", lambda s: None)


def test_an_unchanged_venue_is_ok():
    findings = _run(_venue())
    assert _critical(findings) == []
    (ok,) = findings
    assert ok.severity == Severity.OK
    assert ok.measured["series_checked"] == 24


def _rules(series, old, new):
    text = SNAPSHOT["series"][series]["rules_primary"]
    assert old in text, (series, old)
    return {series: text.replace(old, new)}


_NEW = {"sample_market": "KXHIGHTXYZ-26OCT01-T80", "rules_primary": _NY_RULES, "settlement_sources": ["The Weather Company"]}  # fmt: skip
_DRIFTS = [
    (
        "KXHIGHCHI",
        "station_or_source",
        lambda: _venue(rules=_rules("KXHIGHCHI", "(CLIMDW)", "(CLIORD)")),
    ),  # fmt: skip
    (
        "KXHIGHNY",
        "station_or_source",
        lambda: _venue(
            rules=_rules("KXHIGHNY", "The Weather Company", "the National Weather Service")
        ),
    ),  # fmt: skip
    (
        "KXHIGHDEN",
        "station_or_source",
        lambda: _venue(rules=_rules("KXHIGHDEN", "recorded at Denver", "recorded at Denver Intl")),
    ),  # fmt: skip
    (
        "KXHIGHLAX",
        "settlement_sources",
        lambda: _venue(sources={"KXHIGHLAX": ["National Weather Service"]}),
    ),  # fmt: skip
    (
        "KXHIGHMIA",
        "unparseable_rules",
        lambda: _venue(rules={"KXHIGHMIA": "The market resolves on the high temperature."}),
    ),  # fmt: skip
    # R5: event identity outside the two parsed phrases.
    (
        "KXHIGHCHI",
        "rules_wording_changed",
        lambda: _venue(rules=_rules("KXHIGHCHI", "maximum temperature", "average temperature")),
    ),  # fmt: skip
    (
        "KXHIGHNY",
        "rules_wording_changed",
        lambda: _venue(rules=_rules("KXHIGHNY", "° fahrenheit", "° celsius")),
    ),  # fmt: skip
    ("KXHIGHTBOS", "removed_series", lambda: _venue(absent=("KXHIGHTBOS",))),
    ("KXHIGHTEGLL", "new_series", lambda: _venue(opened=("KXHIGHTEGLL",))),
    ("KXHIGHTXYZ", "new_series", lambda: _venue(extra={"KXHIGHTXYZ": _NEW})),
    # An alternate name outside the KXHIGH prefix (a legacy shell, oracle 2026-09-30) reopening.
    ("KXDENHIGH", "new_series", lambda: _venue(opened=("KXDENHIGH",))),
]


@pytest.mark.parametrize(("series", "kind", "venue"), _DRIFTS)
def test_every_drift_is_critical_and_named_by_kind(series, kind, venue):
    crit = _critical(_run(venue()))
    assert len(crit) == 1
    assert crit[0].measured["drift_count"] == 1
    assert _kinds(crit[0], series) == {kind}
    assert series in crit[0].headline


def test_the_critical_names_the_series_and_both_values():
    (crit,) = _critical(_run(_venue(rules=_rules("KXHIGHCHI", "(CLIMDW)", "(CLIORD)"))))
    assert "KXHIGHCHI" in crit.headline
    assert "CLIMDW" in crit.headline and "CLIORD" in crit.headline
    assert _entry(crit, "KXHIGHCHI", "station_or_source")["expected"][1] == "CLIMDW"
    assert _entry(crit, "KXHIGHCHI", "station_or_source")["found"][1] == "CLIORD"


@pytest.mark.parametrize(
    "roll",
    [
        ("for Oct 1, 2026", "for Oct 2, 2026"),
        ("for Oct 1, 2026", "for September 30, 2026"),
        ("between 75-76°", "greater than 82°"),
        ("between 75-76°", "less than 61°"),
    ],
)
def test_a_market_roll_is_not_drift(roll):
    # Must-survive control: every open leg is read; its day and strike move daily.
    fetch = _venue(rules=_rules("KXHIGHNY", *roll))
    assert _critical(_run(fetch)) == []


def test_non_daily_and_low_series_are_not_its_business():
    # Must-survive control: only daily HIGH series are compared.
    fetch = _venue()

    def with_noise(url):
        # Both noise series trade: only the daily-HIGH filter keeps them out.
        if "series_ticker=KXHIGHNYW&" in url or "series_ticker=KXLOWTNYC&" in url:
            return {"markets": [{"ticker": "X-26OCT01-T80", "rules_primary": _NY_RULES}]}
        out = fetch(url)
        if "/series?" in url:
            out = copy.deepcopy(out)
            out["series"] += [
                {"ticker": "KXHIGHNYW", "frequency": "weekly", "settlement_sources": []},
                {"ticker": "KXLOWTNYC", "frequency": "daily", "settlement_sources": []},
            ]
        return out

    assert _critical(_run(with_noise)) == []


def test_a_fetch_failure_is_an_error_never_a_pass():
    def broken(url):
        raise OSError("venue unreachable")

    assert _result(broken).severity == Severity.ERROR


def test_it_runs_in_the_daily_digest():
    assert "venue_rules" in {p.name for p in all_probes()}


_N_DAILY_HIGH = (
    len(SNAPSHOT["series"])
    + len(SNAPSHOT["inactive_daily_high_series"])
    + len(SNAPSHOT["inactive_other_high_series"]["series"])
)


def test_the_request_budget_is_one_listing_plus_one_per_daily_high_series():
    fetch = _venue()
    _run(fetch)
    assert len(fetch.calls) == 1 + _N_DAILY_HIGH


def test_every_open_leg_is_asked_for_in_one_request():
    fetch = _venue()
    _run(fetch)
    (chi,) = [u for u in fetch.calls if "series_ticker=KXHIGHCHI&" in u]
    assert "status=open" in chi and "limit=100" in chi


def test_the_default_client_is_unauthenticated_and_paced(monkeypatch):
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"series": []}'

    def fake_urlopen(req, timeout):
        seen.append(req)
        return _Resp()

    monkeypatch.setattr(vr.urllib.request, "urlopen", fake_urlopen)
    vr._fetch_json_public("https://api.elections.kalshi.com/trade-api/v2/series?category=x")
    (req,) = seen
    assert not any(k.lower() == "authorization" for k in req.headers)
    assert vr.VenueRulesProbe().pause_s >= 1.2


def test_importing_the_probe_does_not_load_the_weather_domain():
    # `sibyl/cli/__init__.py` imports the doctor at every CLI start, including
    # `sibyl run --paper`. The weather package's __init__ loads the model, so the probe
    # reads the table lazily, inside run().
    import subprocess
    import sys

    code = (
        "import sys, sibyl.doctor.probes.venue_rules\n"
        "print(any(m == 'sibyl.domains.weather' or m.startswith('sibyl.domains.weather.') "
        "for m in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_requests_are_paced_by_pause_s(monkeypatch):
    slept = []
    monkeypatch.setattr(vr.time, "sleep", slept.append)
    fetch = _venue()
    list(vr.VenueRulesProbe(fetch_json=fetch, pause_s=0.5).run())
    assert slept == [0.5] * (len(fetch.calls) - 1)


def test_a_paginated_listing_is_read_to_the_end():
    fetch = _venue()

    def paged(url):
        if "/series?" in url:
            series = fetch(url)["series"]
            half = len(series) // 2
            if "cursor=" in url:
                return {"series": series[half:]}
            return {"series": series[:half], "cursor": "page2"}
        return fetch(url)

    findings = _run(paged)
    assert _critical(findings) == []
    assert findings[0].measured["daily_high_series_listed"] == _N_DAILY_HIGH


# ── R1: a response the probe cannot trust is an instrument failure, never absence ──


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"series": None},
        {"series": "KXHIGHCHI"},
        {"series": [], "cursor": "next"},  # a cursor on an empty page
        # Below the snapshot, and otherwise well-formed: only the floor can refuse it.
        {
            "series": [
                {
                    "ticker": "KXHIGHCHI",
                    "frequency": "daily",
                    "settlement_sources": [{"name": "The Weather Company"}],
                }
            ]
        },
    ],
    ids=["empty", "null", "not-a-list", "cursor-on-empty-page", "fewer-than-the-snapshot"],
)
def test_an_untrustworthy_listing_is_error_not_every_series_removed(body):
    result = _result(_venue(listing_body=body))
    assert result.error is not None
    assert _critical(result.findings) == []


@pytest.mark.parametrize(
    "body", [{}, {"markets": None}, {"markets": "x"}], ids=["empty", "null", "not-a-list"]
)
def test_an_untrustworthy_markets_page_is_error_not_a_closed_series(body):
    result = _result(_venue(markets_body={"KXHIGHCHI": body}))
    assert result.error is not None
    assert _critical(result.findings) == []
    assert _at(result.findings, Severity.WARN) == []


# ── R2: listed with nothing open is not removed ──────────────────────────────────────


def test_a_listed_series_with_no_open_market_is_a_warning_and_its_rules_are_still_read():
    fetch = _venue(closed=("KXHIGHTBOS",))
    findings = _run(fetch)
    assert _critical(findings) == []
    (warn,) = _at(findings, Severity.WARN)
    assert _kinds(warn, "KXHIGHTBOS") == {"no_open_market"}
    (newest,) = [u for u in fetch.calls if "series_ticker=KXHIGHTBOS&" in u and "status=" not in u]
    assert "limit=" in newest
    assert len(fetch.calls) == 1 + _N_DAILY_HIGH + 1


def test_a_station_drift_on_a_series_with_nothing_open_is_still_critical():
    text = SNAPSHOT["series"]["KXHIGHTBOS"]["rules_primary"]
    cli = re.search(r"\((CLI[A-Z]{3})\)", text).group(1)
    fetch = _venue(closed=("KXHIGHTBOS",), closed_rules={"KXHIGHTBOS": text.replace(cli, "CLIXXX")})
    findings = _run(fetch)
    (crit,) = _critical(findings)
    assert _kinds(crit, "KXHIGHTBOS") == {"station_or_source"}
    (warn,) = _at(findings, Severity.WARN)
    assert _kinds(warn, "KXHIGHTBOS") == {"no_open_market"}


# ── R3: a later failure never discards a drift already seen ──────────────────────────


def test_a_drift_seen_before_a_fetch_failure_is_kept():
    fetch = _venue(rules=_rules("KXHIGHCHI", "(CLIMDW)", "(CLIORD)"))

    def then_fail(url):
        if "series_ticker=KXHIGHNY&" in url:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return fetch(url)

    result = _result(then_fail)
    assert result.error is not None
    (crit,) = _critical(result.findings)
    assert _entry(crit, "KXHIGHCHI", "station_or_source")["found"][1] == "CLIORD"


# ── R4: every open leg is read, and any one of them can drift ────────────────────────


@pytest.mark.parametrize("order", ["changed-second", "changed-first"])
def test_one_changed_leg_among_several_is_critical_in_either_order(order):
    ok = SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
    changed = ok.replace("(CLIMDW)", "(CLIORD)")
    texts = [ok, _other_leg(changed)] if order == "changed-second" else [changed, _other_leg(ok)]
    (crit,) = _critical(_run(_venue(markets={"KXHIGHCHI": texts})))
    assert _kinds(crit, "KXHIGHCHI") == {"station_or_source"}


def test_an_unreadable_leg_among_several_is_critical():
    ok = SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
    (crit,) = _critical(_run(_venue(markets={"KXHIGHCHI": [ok, "Resolves on the high."]})))
    assert _kinds(crit, "KXHIGHCHI") == {"unparseable_rules"}


# ── R5: the rules' wording, with the day and the strike masked ───────────────────────


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("for Oct 1, 2026, is between 69-70° fahrenheit", "for Aug 14, 2026, is less than 76° fahrenheit"),
        ("for Oct 1, 2026, is between 69-70° fahrenheit", "for August 13, 2026, is greater than 83° fahrenheit"),
        ("for Oct 1, 2026, is between 69-70° fahrenheit", "for Oct 1, 2026, is between -3--2° fahrenheit"),
    ],
)  # fmt: skip
def test_the_template_masks_only_the_day_and_the_strike(a, b):
    base = SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
    assert a in base
    assert vs.rules_template(base) == vs.rules_template(base.replace(a, b))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("maximum temperature", "average temperature"),
        ("° fahrenheit", "° celsius"),
        ("then the market resolves to Yes", "then the market resolves to No"),
    ],
)
def test_the_template_keeps_every_other_word(old, new):
    base = SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
    assert vs.rules_template(base) != vs.rules_template(base.replace(old, new))


# ── R6: a bounded retry, then ERROR ──────────────────────────────────────────────────


def _flaky(fetch, series, failures):
    left = list(failures)

    def f(url):
        if f"series_ticker={series}&" in url and left:
            raise left.pop(0)
        return fetch(url)

    return f


def _http(code):
    return urllib.error.HTTPError("https://venue.test", code, "x", {}, None)


@pytest.mark.parametrize(
    "failures",
    [
        [urllib.error.URLError("down"), urllib.error.URLError("down")],
        [_http(503), _http(429)],
        [_http(500)],  # the bound itself
        [TimeoutError("timed out")],
    ],
    ids=["network", "5xx-then-429", "500", "timeout"],
)
def test_a_transient_failure_is_retried_with_backoff(monkeypatch, failures):
    slept = []
    monkeypatch.setattr(vr.time, "sleep", slept.append)
    findings = _run(_flaky(_venue(), "KXHIGHNY", failures))
    assert [f.severity for f in findings] == [Severity.OK]
    assert slept == list(vr.RETRY_BACKOFF_S[: len(failures)])


def test_retries_are_bounded_then_error():
    fetch = _flaky(_venue(), "KXHIGHNY", [_http(503)] * (len(vr.RETRY_BACKOFF_S) + 1))
    assert _result(fetch).error is not None


@pytest.mark.parametrize("code", [400, 403, 404])
def test_a_client_error_is_not_retried(code):
    calls = []
    base = _venue()

    def f(url):
        if "series_ticker=KXHIGHNY&" in url:
            calls.append(url)
            raise _http(code)
        return base(url)

    assert _result(f).error is not None
    assert len(calls) == 1


# ── R7, R8, R9 ───────────────────────────────────────────────────────────────────────


def test_settlement_sources_compare_as_a_set_of_names(monkeypatch, tmp_path):
    snap = copy.deepcopy(SNAPSHOT)
    snap["series"]["KXHIGHLAX"]["settlement_sources"] = ["NWS", "The Weather Company"]
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snap))
    monkeypatch.setattr(vs, "SNAPSHOT_PATH", path)
    # The venue's order is neither the snapshot's nor sorted, and carries an empty name.
    fetch = _venue(sources={"KXHIGHLAX": ["The Weather Company", "", "NWS"]})
    assert _critical(_run(fetch)) == []


@pytest.mark.parametrize(
    "entry",
    [
        {"ticker": "KXHIGHLAX", "frequency": "daily"},
        {"ticker": "KXHIGHLAX", "frequency": "daily", "settlement_sources": None},
        {"ticker": "KXHIGHLAX", "frequency": "daily", "settlement_sources": [{"url": "x"}]},
    ],
    ids=["missing", "null", "no-name"],
)
def test_unreadable_settlement_sources_are_error_not_drift(entry):
    fetch = _venue()

    def f(url):
        out = fetch(url)
        if "/series?" in url:
            out["series"] = [entry if s["ticker"] == "KXHIGHLAX" else s for s in out["series"]]
        return out

    result = _result(f)
    assert result.error is not None
    assert _critical(result.findings) == []


def test_the_frequency_match_ignores_case():
    findings = _run(_venue(frequency="Daily"))
    assert [f.severity for f in findings] == [Severity.OK]


def test_a_repeating_cursor_is_error_at_the_first_repeat():
    fetch = _venue()
    pages = []

    def loop(url):
        if "/series?" in url:
            pages.append(url)
            return {"series": fetch(url)["series"], "cursor": "again"}
        return fetch(url)

    assert _result(loop).error is not None
    assert len(pages) == 2  # not MAX_PAGES: the repeat itself is the failure


def test_a_cursor_on_an_empty_page_is_error_even_if_the_next_page_is_whole():
    fetch = _venue()

    def empty_then_whole(url):
        if "/series?" in url and "cursor=" not in url:
            return {"series": [], "cursor": "p2"}
        return fetch(url)

    assert _result(empty_then_whole).error is not None


def test_pagination_is_bounded():
    fetch = _venue()
    n = {"page": 0}

    def endless(url):
        if "/series?" in url:
            n["page"] += 1
            return {"series": fetch(url)["series"], "cursor": f"p{n['page']}"}
        return fetch(url)

    assert _result(endless).error is not None
    assert n["page"] == vr.MAX_PAGES


# ── U1: the run has a deadline the unit's timeout is sized from ──────────────────────


def test_a_run_past_its_deadline_is_error():
    clock = {"t": 0.0}

    def slow(url):
        clock["t"] += 60.0
        return _venue()(url)

    result = _result(slow, monotonic=lambda: clock["t"])
    assert result.error is not None
    assert clock["t"] <= vr.DEADLINE_S + 60.0


# ── round 2 (panel 2026-09-30, at 396dc12c0) ─────────────────────────────────────────


def test_q1_a_quiet_series_still_has_its_settlement_sources_compared():
    # The ADR-031 class: a paused series switches its settlement source.
    fetch = _venue(closed=("KXHIGHTBOS",), sources={"KXHIGHTBOS": ["National Weather Service"]})
    findings = _run(fetch)
    (crit,) = _critical(findings)
    assert _kinds(crit, "KXHIGHTBOS") == {"settlement_sources"}
    (warn,) = _at(findings, Severity.WARN)
    assert _kinds(warn, "KXHIGHTBOS") == {"no_open_market"}


def test_q1_a_series_that_drifts_twice_reports_both():
    fetch = _venue(
        rules=_rules("KXHIGHLAX", "The Weather Company", "the National Weather Service"),
        sources={"KXHIGHLAX": ["National Weather Service"]},
    )
    (crit,) = _critical(_run(fetch))
    assert _kinds(crit, "KXHIGHLAX") == {"settlement_sources", "station_or_source"}
    assert crit.measured["drift_count"] == 1


def test_q2_listing_proven_drift_survives_a_later_markets_failure():
    base = _venue(absent=("KXHIGHCHI",), sources={"KXHIGHAUS": ["NWS"]})

    def f(url):
        if "series_ticker=KXHIGHDEN&" in url:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return base(url)

    result = _result(f)
    assert result.error is not None
    (crit,) = _critical(result.findings)
    assert _kinds(crit, "KXHIGHCHI") == {"removed_series"}
    assert _kinds(crit, "KXHIGHAUS") == {"settlement_sources"}


def _paged(fetch, series, pages):
    """``series``' open-markets read served as ``pages`` (lists of legs), linked by cursors."""

    def f(url):
        if f"series_ticker={series}&" in url and "status=open" in url:
            i = int(url.split("cursor=p")[1]) if "cursor=" in url else 0
            body = {"markets": pages[i]}
            if i + 1 < len(pages):
                body["cursor"] = f"p{i + 1}"
            return body
        return fetch(url)

    return f


def test_q3_a_drifted_leg_on_a_second_markets_page_is_read():
    ok = SNAPSHOT["series"]["KXHIGHCHI"]["rules_primary"]
    bad = ok.replace("(CLIMDW)", "(CLIORD)")
    fetch = _paged(_venue(), "KXHIGHCHI", [[_leg("A", ok)] * 3, [_leg("B", bad)]])
    (crit,) = _critical(_run(fetch))
    assert _kinds(crit, "KXHIGHCHI") == {"station_or_source"}


@pytest.mark.parametrize(
    "body",
    [
        {"markets": [], "cursor": "x"},  # a cursor on an empty page is not a quiet series
        {"markets": [_leg("A", _NY_RULES)], "cursor": False},  # a cursor must be a string
    ],
    ids=["cursor-on-empty-page", "non-string-cursor"],
)
def test_q3_a_markets_page_is_walked_like_the_listing(body):
    result = _result(_venue(markets_body={"KXHIGHNY": body}))
    assert result.error is not None
    assert _at(result.findings, Severity.WARN) == []


def test_q3_a_cycling_markets_cursor_is_error():
    fetch = _venue()

    def f(url):
        if "series_ticker=KXHIGHNY&" in url and "status=open" in url:
            return {"markets": [_leg("A", _NY_RULES)], "cursor": "again"}
        return fetch(url)

    assert _result(f).error is not None


def test_q3_a_non_string_listing_cursor_is_error():
    fetch = _venue()

    def f(url):
        out = fetch(url)
        if "/series?" in url:
            out = {"series": out["series"], "cursor": False}
        return out

    assert _result(f).error is not None


_CAP = SNAPSHOT["captured_at"]  # 2026-09-30T16:38:56Z


def _quiet(newest):
    """KXHIGHTBOS listed with nothing open; its any-status read returns ``newest``."""
    fetch = _venue(closed=("KXHIGHTBOS",))

    def f(url):
        if "series_ticker=KXHIGHTBOS&" in url and "status=" not in url:
            return {"markets": newest}
        return fetch(url)

    return f


_BOS = SNAPSHOT["series"]["KXHIGHTBOS"]["rules_primary"]
_BOS_BAD = re.sub(r"\(CLI[A-Z]{3}\)", "(CLIXXX)", _BOS)


@pytest.mark.parametrize(
    ("close_time", "compared"),
    [
        ("2026-09-30T16:38:56Z", False),  # AT the capture: not after it
        ("2026-09-30T16:38:57Z", True),
        ("2026-09-30T12:38:56-04:00", False),  # the same instant, written with an offset
        ("2026-09-30T12:38:57-04:00", True),  # lexicographically "before" the capture
    ],
)
def test_q4_only_markets_closed_strictly_after_the_snapshot_are_compared(close_time, compared):
    findings = _run(_quiet([_leg("X", _BOS_BAD, close_time=close_time)]))
    assert bool(_critical(findings)) is compared
    assert SNAPSHOT["captured_at"] == _CAP == "2026-09-30T16:38:56Z"


@pytest.mark.parametrize("close_time", [None, "", "yesterday"], ids=["missing", "empty", "garbage"])
def test_q4_an_unreadable_close_time_is_error_not_a_skip(close_time):
    leg = _leg("X", _BOS)
    if close_time is not None:
        leg["close_time"] = close_time
    assert _result(_quiet([leg])).error is not None


def test_q4_old_markets_on_page_one_do_not_hide_a_drift_on_page_two():
    old = [_leg(f"O{i}", _BOS, close_time="2026-08-01T04:59:00Z") for i in range(3)]
    new = [_leg("N", _BOS_BAD, close_time="2026-10-02T04:59:00Z")]
    base = _venue(closed=("KXHIGHTBOS",))
    pages = [old, new]

    def f(url):
        if "series_ticker=KXHIGHTBOS&" in url and "status=" not in url:
            i = int(url.split("cursor=p")[1]) if "cursor=" in url else 0
            return {"markets": pages[i]} | ({"cursor": "p1"} if i == 0 else {})
        return base(url)

    (crit,) = _critical(_run(f))
    assert _kinds(crit, "KXHIGHTBOS") == {"station_or_source"}


def test_q4_a_quiet_series_with_nothing_closed_since_the_snapshot_says_so():
    findings = _run(_quiet([_leg("O", _BOS, close_time="2026-08-01T04:59:00Z")]))
    (warn,) = _at(findings, Severity.WARN)
    assert "no market closed since the snapshot" in warn.headline


def test_q6_retries_of_one_url_are_not_paced_again(monkeypatch):
    slept = []
    monkeypatch.setattr(vr.time, "sleep", slept.append)
    fetch = _flaky(_venue(), "KXHIGHNY", [urllib.error.URLError("down")])
    calls = []

    def counted(url):
        calls.append(url)
        return fetch(url)

    list(vr.VenueRulesProbe(fetch_json=counted, pause_s=0.5).run())
    distinct = len(set(calls))
    assert slept.count(0.5) == distinct - 1  # one pause per URL, none before a retry
    assert slept.count(vr.RETRY_BACKOFF_S[0]) == 1


@pytest.mark.parametrize(
    "entry",
    [
        {"ticker": "KXHIGHNY", "settlement_sources": [{"name": "The Weather Company"}]},  # no frequency
        {"ticker": "KXHIGHNY", "frequency": None, "settlement_sources": []},
        {"ticker": 7, "frequency": "daily", "settlement_sources": []},
    ],
    ids=["no-frequency", "null-frequency", "non-string-ticker"],
)  # fmt: skip
def test_q7_a_malformed_classification_is_error_not_a_removed_series(entry):
    # All 412 entries of the real listing (2026-09-30) carry a string ticker and frequency.
    fetch = _venue()

    def f(url):
        out = fetch(url)
        if "/series?" in url:
            out["series"] = [s for s in out["series"] if s["ticker"] != "KXHIGHNY"] + [entry]
        return out

    result = _result(f)
    assert result.error is not None
    assert _critical(result.findings) == []


def test_q8_duplicate_source_names_are_one_name():
    fetch = _venue(sources={"KXHIGHLAX": ["The Weather Company", "The Weather Company"]})
    assert _critical(_run(fetch)) == []


@pytest.mark.parametrize(
    "fields",
    [
        {"strike_type": "greater", "floor_strike": 60, "cap_strike": None},  # direction flipped
        {"strike_type": "less", "cap_strike": 61},  # the number moved
    ],
    ids=["direction", "number"],
)
def test_q9_a_leg_whose_text_disagrees_with_its_strike_fields_is_critical(fields):
    # The second leg reads "less than 60°"; its structured fields say otherwise.
    fetch = _venue(strikes={"KXHIGHNY": {1: fields}})
    (crit,) = _critical(_run(fetch))
    assert _kinds(crit, "KXHIGHNY") == {"rules_strike_mismatch"}


def test_q9_a_leg_with_no_strike_fields_is_error():
    fetch = _venue(strikes={"KXHIGHNY": {0: {"strike_type": None}}})
    assert _result(fetch).error is not None
