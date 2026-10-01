"""#2394 round 3 (R3-REG-1): R2 never certifies a verdict the venue put under OUTCOME REVIEW.

``docs/adr/026-r2-weather.sql`` is run on real PostgreSQL, statement by statement, with
its two psql variables bound to a fixed look, and its output goes through the scorecard's
own parser and classifier (``sibyl.research.weather_r2``). The rows go into a throwaway
schema holding copies of ``alpha_event_ledger`` and ``venue_determination`` (the same
``_schema()`` as ``test_finalized_reask_pg.py``), dropped afterwards, so nothing lands in
the shared tables.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from .test_finalized_reask_pg import NOW, _schema
from .test_live_gate_decisions_pg import _SchemaDb

pytestmark = pytest.mark.integration

_R2_SQL = Path(__file__).resolve().parents[2] / "docs" / "adr" / "026-r2-weather.sql"
_EVENTS = 60  # R2_MIN_EVENTS, on 7 settle dates (R2_MIN_DATES): the floor, exactly
_SETTLED = NOW - timedelta(days=2)  # the reviewed row's settlement
_REVIEW = _SETTLED + timedelta(hours=1)  # its first review capture


def _csv(value: object) -> str:
    return "" if value is None else str(value)


def _run_r2(sdb: _SchemaDb, look: datetime) -> str:
    """The SQL file's output as ``psql --csv`` prints it: each statement's header, then
    its rows. The statements after the ``\\gset`` one, with ``:'look'`` and
    ``:'window_start'`` bound to the values that statement would have set."""
    text = _R2_SQL.read_text()
    body = text.split("\\gset", 1)[1]
    body = body.replace(":'look'", f"'{look.isoformat()}'").replace(
        ":'window_start'", f"'{(look - timedelta(days=30)).isoformat()}'"
    )
    statements = [s for s in re.split(r";\s*\n", body) if re.search(r"(?m)^\s*(WITH|SELECT)", s)]
    assert len(statements) == 6, len(statements)  # look_utc, floor, R2a, R2b, R2c, R2d
    out: list[str] = []
    with sdb.transaction() as conn, conn.cursor() as cur:
        for stmt in statements:
            cur.execute(stmt)
            out.append(",".join(d.name for d in cur.description))
            out.extend(",".join(_csv(v) for v in row) for row in cur.fetchall())
    return "\n".join(out) + "\n"


_LEDGER = (
    "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
    "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
    "settle_reason, is_backtest) VALUES (%s, 'weather_v2', 2, 'weather', %s, 0.5, %s, %s, "
    "TRUE, FALSE, %s, FALSE)"
)
_CAPTURE = (
    "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
    "domain, venue, venue_result, venue_status, fetched_at, http_status, fetch_error, "
    "attachment, source_url) VALUES (%s, %s, %s, %s, 'kalshi', %s, %s, %s, 200, %s, %s, "
    "'https://example.invalid')"
)


def _rows(sdb: _SchemaDb, ledger: list[tuple], captures: list[tuple]) -> None:
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.executemany(
            _LEDGER,
            [(str(uuid.uuid4()), c, at - timedelta(days=1), at, why) for c, at, why in ledger],
        )
        cur.executemany(
            _CAPTURE,
            [
                (str(uuid.uuid4()), c, c, domain, result, status, at, err, attachment)
                for c, at, status, result, err, attachment, domain in captures
            ],
        )


def _cap(at: datetime, status: str, result: str, err: str | None = None,
         attachment: str = "confirmed", domain: str = "weather") -> tuple:  # fmt: skip
    return (at, status, result, err, attachment, domain)


_H = timedelta(hours=1)


@pytest.mark.parametrize(
    "reason", [None, "venue_determination"], ids=["derived-row-R2c", "inherited-row-R2a"]
)
@pytest.mark.parametrize(
    ("after", "passes"),
    [
        ((_cap(_REVIEW, "disputed", ""),), False),
        ((_cap(_REVIEW, "amended", ""),), False),
        ((_cap(_REVIEW, "disputed", ""), _cap(_REVIEW + 19 * _H, "finalized", "")), False),
        ((_cap(_REVIEW, "disputed", ""), _cap(_REVIEW + 19 * _H, "finalized", "yes")), True),
        ((_cap(_REVIEW, "disputed", ""), _cap(_REVIEW, "finalized", "yes")), False),
        ((_cap(_REVIEW, "disputed", ""), _cap(_REVIEW + 19 * _H, "determined", "yes")), False),
        ((_cap(_REVIEW, "disputed", ""), _cap(_REVIEW + 19 * _H, "finalized", "yes"),
          _cap(_REVIEW + 29 * _H, "disputed", "")), False),
        ((_cap(_REVIEW, "disputed", "", err="503"),), True),
        ((_cap(_REVIEW, "disputed", "", attachment="unverifiable"),), True),
        ((_cap(NOW + _H, "disputed", ""),), True),
        ((_cap(_REVIEW, "disputed", "", domain="crypto"),), True),
    ],
    ids=[
        "open-review",
        "open-amended",
        "released-empty",
        "CONTROL-later-usable-finalized-yes",
        "finalized-at-the-reviews-instant",
        "a-later-determined-yes-releases-nothing",
        "re-reviewed-after-a-release",
        "CONTROL-a-failed-fetch-is-no-review",
        "CONTROL-an-unverifiable-capture-is-no-review",
        "CONTROL-a-review-after-the-look",
        "CONTROL-another-domains-review",
    ],
)  # fmt: skip
def test_a_reviewed_verdict_is_never_certified_by_r2(reason, after, passes) -> None:
    """60 one-rung events on 7 settle dates, each settled YES and finalized YES by the
    venue: R2 passes on them alone. One more event's rung, settled YES, was finalized YES
    before the captures under test. While a review is open (``disputed`` or ``amended``),
    or was released by an empty finalized result, by a finalized capture at the review's
    own instant or by a ``determined`` one, or was re-opened after a release, the
    pre-review YES is no verdict: R2 FAILs (R2c ``no_usable_capture`` for a derived row,
    R2a ``unverifiable`` for an inherited one). CONTROLS: a later usable finalized YES
    passes; a failed fetch, an unverifiable capture, a review captured after the look and
    another domain's capture are no review (R2 reads weather's captures alone)."""
    from sibyl.research.weather_r2 import classify_r2, parse_r2_csv

    ledger: list[tuple] = []
    captures: list[tuple] = []
    for i in range(_EVENTS):
        contract = f"KXR2T-E{i:03d}-B75"
        settled = NOW - timedelta(days=1 + i % 7, hours=1)
        ledger.append((contract, settled, None if i % 2 else "venue_determination"))
        captures.append((contract, *_cap(settled - 2 * _H, "finalized", "yes")))
    reviewed = "KXR2T-REV-B75"
    ledger.append((reviewed, _SETTLED, reason))
    captures.append((reviewed, *_cap(_SETTLED - 2 * _H, "finalized", "yes")))
    captures.extend((reviewed, *c) for c in after)
    with _schema() as sdb:
        _rows(sdb, ledger, captures)
        values = parse_r2_csv(_run_r2(sdb, NOW))
    status, detail, parsed = classify_r2(values)
    assert parsed, detail
    assert (status == "PASS") is passes, detail
    held = "R2c_no_usable_capture" if reason is None else "R2a_unverifiable"
    assert values[held] == ("0" if passes else "1"), values
