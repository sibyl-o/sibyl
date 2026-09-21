"""``expiration_value`` is OPAQUE VENUE TEXT, and both entry points must keep it so.

WHAT THIS PINS, AND WHY IT IS NOT A TAUTOLOGY
---------------------------------------------
Nothing in ``src/`` or ``scripts/`` converts ``expiration_value`` to a number today
(measured 2026-09-21 against the merge head: the only ``float()`` of it in the repo is
in a test that does its own arithmetic over a frozen fixture). So the hazard here is
not a live bug — it is the NEXT consumer. Scoring crypto off the venue's own scalar
means calling ``float()`` on this column, and the module docstring of
``kalshi_determination`` forbidding that is prose, which cannot fail.

These tests make it fail. They drive the two places the venue's bytes actually enter
the system — the reality decode path (``fetch_determination``) and the exchange
listing parser (``parse_market_listing``) — over a corpus of MEASURED venue values,
and assert every one arrives byte-identical. A future normalisation (``float()``,
``.replace(",", "")``, "reject anything non-numeric", "empty means 0.0") turns them
red at the point of the change rather than silently in a settlement number.

WHY THE CORPUS IS A FILE AND NOT A LIST OF LITERALS
---------------------------------------------------
Because it is an archive, not an invention. Kalshi rotates settled markets out after
~2-3 months; the four comma-bearing rows were reachable on 2026-09-21 and will not be
reachable for long. ``fixtures/expiration_value_venue_corpus.json`` carries their full
provenance, and :func:`test_the_corpus_still_models_the_source` refuses to let anyone
tidy it back into clean numerics — a fixture that models only well-formed input is
exactly what lets a bad parse land green.

THE MEASURED VALUE SPACE (2026-09-21, unauthenticated GET, HTTP 200 on every call)
----------------------------------------------------------------------------------
* crypto/weather scalars: ``'86056.89'``, ``'69.00'`` — clean, the common case
* **thousands separators**: ``'77,362.10'``, ``'79,604.96'``, ``'2,418.78'``,
  ``'2,427.94'`` — 4 of 12,846 settled KXBTC15M/KXETH15M markets (0.03%), and all
  four settled LATE (35m to 5h after close, against a normal ~8s), where the rest of
  that late tail is clean. The association is measured; "manual settlement" is the
  hypothesis for it and is NOT venue-documented. It matters because it fires on the
  anomalous settlements a reality-checking system most needs to read correctly.
* ``KXFED``: percent strings — ``'4.00%'``
* NFL props: the METRIC NAME — ``'passing_yards'``
* MLB/NFL game markets: the WINNING TEAM — ``'Milwaukee'``, ``'San Diego'``
* unsettled markets: ``''``

So this field is polymorphic free text whose meaning changes per series, not a number
that is occasionally formatted oddly. ``'Milwaukee'`` is not a malformed float, and
stripping separators unconditionally would be the wrong repair: it would manufacture a
number the venue never published. Empty and NULL mean "not settled / unknown" and must
never become ``0.0`` — a silent zero is a wrong settlement value, which is the defect
class this repo cares about most.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.exchanges.kalshi.schemas import parse_market_listing
from sibyl.reality.kalshi_determination import fetch_determination

CORPUS = Path(__file__).parent / "fixtures" / "expiration_value_venue_corpus.json"


def _corpus() -> list[dict]:
    return json.loads(CORPUS.read_text())["markets"]


def _ids(markets: list[dict]) -> list[str]:
    return [m["ticker"] for m in markets]


class _Response:
    def __init__(self, payload: object):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    def __init__(self, payload: object):
        self._payload = payload

    def get(self, url):  # noqa: ARG002 - the URL is not under test here
        return _Response(self._payload)


def _venue_body(market: dict) -> dict:
    """The shape the venue's single-market endpoint actually returns."""
    return {
        "market": {
            "ticker": market["ticker"],
            "result": market["result"],
            "status": market["status"],
            "expiration_value": market["expiration_value"],
            "close_time": market["close_time"],
            "settlement_ts": market["settlement_ts"],
        }
    }


@pytest.mark.parametrize("market", _corpus(), ids=_ids(_corpus()))
def test_the_decode_path_stores_the_venue_string_byte_identical(market: dict) -> None:
    """Whatever the venue sent is what gets stored — no coercion, no cleanup.

    This is the test a future ``float()`` in the decode path fails.
    """
    determination = fetch_determination(
        _Client(_venue_body(market)), market["ticker"], throttle_s=0.0
    )

    assert determination.venue_expiration_value == market["expiration_value"]
    assert isinstance(determination.venue_expiration_value, str)
    # A string the venue sent is never an anomaly, however strange it looks.
    assert determination.scalar_anomaly is None


@pytest.mark.parametrize("market", _corpus(), ids=_ids(_corpus()))
def test_the_listing_parser_passes_the_venue_string_through(market: dict) -> None:
    """``parse_market_listing`` floats the strikes and does NOT float this.

    The contrast is the point: ``floor_strike``/``cap_strike`` go through
    ``_opt_float`` in the same return dict, so passthrough here is a decision, not
    an oversight, and this test is what makes it a decision that can be violated.
    """
    parsed = parse_market_listing(
        {
            "ticker": market["ticker"],
            "event_ticker": market["ticker"].rsplit("-", 1)[0],
            "status": market["status"],
            "result": market["result"],
            "expiration_value": market["expiration_value"],
            "close_time": market["close_time"],
        }
    )

    assert parsed["expiration_value"] == market["expiration_value"]
    assert isinstance(parsed["expiration_value"], str)


def test_a_strange_scalar_never_destroys_the_verdict() -> None:
    """The comma rows still produce a usable capture.

    ``is_usable`` is a claim about the VERDICT. A settlement scalar the reader
    cannot parse is not a reason to throw away a ``result`` the venue populated —
    and these four rows are precisely the late settlements where the verdict is
    most worth having.
    """
    commas = [m for m in _corpus() if "," in (m["expiration_value"] or "")]
    assert commas, "the corpus lost its comma-bearing rows"

    for market in commas:
        determination = fetch_determination(
            _Client(_venue_body(market)), market["ticker"], throttle_s=0.0
        )
        assert determination.is_usable
        assert determination.venue_result == market["result"]


def test_the_corpus_still_models_the_source() -> None:
    """Fixture-integrity guard: the corpus must keep the shapes that hurt.

    Without this, a later "cleanup" could reduce the corpus to well-formed numerics
    and every assertion above would keep passing while defending nothing.
    """
    values = [m["expiration_value"] for m in _corpus()]

    assert any("," in v for v in values), "lost: thousands separators"
    assert any(v.endswith("%") for v in values), "lost: percent strings"
    assert any(v == "" for v in values), "lost: the unsettled empty string"
    assert any(v.replace("_", "").isalpha() for v in values), "lost: word-valued rows"

    unparseable = [v for v in values if not _parses_as_float(v)]
    assert len(unparseable) >= 8, (
        "the corpus no longer carries enough float()-rejecting venue values to be "
        f"evidence of anything; got {len(unparseable)}: {unparseable}"
    )


def _parses_as_float(value: str) -> bool:
    try:
        float(value)
    except ValueError:
        return False
    return True
