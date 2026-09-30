"""R4 (V4_DESIGN.md §3): the venue-rules reality-contact probe.

Driven against a fake venue built from the committed snapshot, so no test touches the
network. Every drift the venue could make (a station code, the source text, the series'
settlement source, the city phrase, a new or a removed series, text we cannot read) is
CRITICAL. A market roll (a new day or a new strike) is not drift.
"""

from __future__ import annotations

import copy

import pytest

from sibyl.doctor import all_probes, run_probes
from sibyl.doctor.probe import Severity
from sibyl.doctor.probes import venue_rules as vr
from sibyl.domains.weather import venue_stations as vs

SNAPSHOT = vs.load_snapshot()


def _venue(*, rules=None, sources=None, closed=(), opened=(), extra=None):
    """A fake public API: ``rules``/``sources`` override per series, ``closed`` series have
    no open market, ``opened`` known-inactive series gain one, ``extra`` adds whole series."""
    rules = rules or {}
    sources = sources or {}
    extra = extra or {}
    active = {s: dict(r) for s, r in SNAPSHOT["series"].items() if s not in closed}
    for s in opened:
        active[s] = {"sample_market": f"{s}-26OCT01-T80", "rules_primary": SNAPSHOT["series"]["KXHIGHNY"]["rules_primary"], "settlement_sources": ["The Weather Company"]}  # fmt: skip
    active.update(extra)
    listing = [
        {
            "ticker": s,
            "frequency": "daily",
            "settlement_sources": [{"name": n} for n in sources.get(s, r["settlement_sources"])],
        }
        for s, r in active.items()
    ]
    listing += [
        {"ticker": s, "frequency": "daily", "settlement_sources": []}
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
            return {"series": listing}
        ticker = url.split("series_ticker=")[1].split("&")[0]
        if ticker in active:
            text = rules.get(ticker, active[ticker]["rules_primary"])
            return {"markets": [{"ticker": active[ticker]["sample_market"], "rules_primary": text}]}
        return {"markets": []}

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def _run(fetch):
    return list(vr.VenueRulesProbe(fetch_json=fetch, pause_s=0.0).run())


def _critical(findings):
    return [f for f in findings if f.severity == Severity.CRITICAL]


def test_an_unchanged_venue_is_ok():
    findings = _run(_venue())
    assert _critical(findings) == []
    (ok,) = findings
    assert ok.severity == Severity.OK
    assert ok.measured["series_checked"] == 24


def _rules(series, old, new):
    return {series: SNAPSHOT["series"][series]["rules_primary"].replace(old, new)}


_NY_RULES = SNAPSHOT["series"]["KXHIGHNY"]["rules_primary"]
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
    ("KXHIGHTBOS", "removed_series", lambda: _venue(closed=("KXHIGHTBOS",))),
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
    assert crit[0].measured["drift"][series]["kind"] == kind
    assert series in crit[0].headline


def test_the_critical_names_the_series_and_both_values():
    (crit,) = _critical(_run(_venue(rules=_rules("KXHIGHCHI", "(CLIMDW)", "(CLIORD)"))))
    assert "KXHIGHCHI" in crit.headline
    assert crit.measured["drift"]["KXHIGHCHI"]["expected"][1] == "CLIMDW"
    assert crit.measured["drift"]["KXHIGHCHI"]["found"][1] == "CLIORD"


@pytest.mark.parametrize(
    "roll",
    [
        ("for Oct 1, 2026", "for Oct 2, 2026"),
        ("between 75-76°", "greater than 82°"),
    ],
)
def test_a_market_roll_is_not_drift(roll):
    # Must-survive control: the probe reads one open market; its day and strike move daily.
    fetch = _venue(rules=_rules("KXHIGHNY", *roll))
    assert _critical(_run(fetch)) == []


def test_non_daily_and_low_series_are_not_its_business():
    # Must-survive control: only daily HIGH series are compared.
    fetch = _venue()
    listing_fetch = fetch

    def with_noise(url):
        # Both noise series trade: only the daily-HIGH filter keeps them out.
        if "series_ticker=KXHIGHNYW&" in url or "series_ticker=KXLOWTNYC&" in url:
            return {"markets": [{"ticker": "X-26OCT01-T80", "rules_primary": _NY_RULES}]}
        out = listing_fetch(url)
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

    (result,) = run_probes([vr.VenueRulesProbe(fetch_json=broken, pause_s=0.0)])
    assert result.severity == Severity.ERROR


def test_it_runs_in_the_daily_digest():
    assert "venue_rules" in {p.name for p in all_probes()}


def test_the_request_budget_is_one_listing_plus_one_per_daily_high_series():
    fetch = _venue()
    _run(fetch)
    n_daily_high = (
        len(SNAPSHOT["series"])
        + len(SNAPSHOT["inactive_daily_high_series"])
        + len(SNAPSHOT["inactive_other_high_series"]["series"])
    )
    assert len(fetch.calls) == 1 + n_daily_high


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
    assert findings[0].measured["daily_high_series_listed"] == 56
