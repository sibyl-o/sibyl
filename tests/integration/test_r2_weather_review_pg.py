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
from unit.reality.venue_scalar_lexemes import ACCEPT as _ACCEPT
from unit.reality.venue_scalar_lexemes import REJECT as _REJECT

from .test_finalized_reask_pg import NOW, _schema
from .test_live_gate_decisions_pg import _SchemaDb

pytestmark = pytest.mark.integration

_R2_SQL = Path(__file__).resolve().parents[2] / "docs" / "adr" / "026-r2-weather.sql"
_EVENTS = 60  # R2_MIN_EVENTS, on 7 settle dates (R2_MIN_DATES): the floor, exactly
_SETTLED = NOW - timedelta(days=2)  # the reviewed row's settlement
_REVIEW = _SETTLED + timedelta(hours=1)  # its first review capture


def _csv(value: object) -> str:
    return "" if value is None else str(value)


def _run_r2(sdb: _SchemaDb, look: datetime, text: str | None = None) -> str:
    """The SQL file's output as ``psql --csv`` prints it: each statement's header, then
    its rows. The statements after the ``\\gset`` one, with ``:'look'`` and
    ``:'window_start'`` bound to the values that statement would have set. ``text``
    replaces the committed file's bytes (the measurement path below passes what it was
    handed)."""
    text = _R2_SQL.read_text() if text is None else text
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


# ══ The R2d venue-scalar cast is guarded (tau's narrow unfreeze, 2026-10-02) ════════════
#
# R2d's `v` CTE cast EVERY weather capture's venue_expiration_value before the look to
# numeric, with no window floor, and venue_determination is append-only. The venue has
# written prose there ('No' on KXHIGHMIA-26APR11's NO legs; '84. Although ...' on
# KXHIGHMIA-24NOV05-B84.5, both in the R4 fixtures), so ONE such capture from any date
# errored the statement: R2 UNMEASURED for every later round.

_SCALAR_LEDGER = (
    "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
    "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
    "settle_reason, is_backtest, realized_value) VALUES (%s, 'weather_v2', 2, 'weather', "
    "%s, 0.5, %s, %s, TRUE, FALSE, NULL, FALSE, %s)"
)
_SCALAR_CAPTURE = (
    "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
    "domain, venue, venue_result, venue_status, venue_expiration_value, fetched_at, "
    "http_status, fetch_error, attachment, source_url) VALUES (%s, %s, %s, 'weather', "
    "'kalshi', %s, 'finalized', %s, %s, 200, NULL, 'confirmed', 'https://example.invalid')"
)


def _scalar_population(sdb: _SchemaDb, prose: tuple[tuple[str, str, datetime], ...] = ()) -> None:
    """R2's floor (60 one-rung events on 7 settle dates, settled YES and finalized YES by
    the venue): R2 PASS. Each carries our realized value 70.0 and the venue's '70.00', so
    R2d compares 60 events, all equal. ``prose``: extra captures (ticker, value, at)."""
    ledger, captures = [], []
    for i in range(_EVENTS):
        contract = f"KXR2G-E{i:03d}-B70.5"
        settled = NOW - timedelta(days=1 + i % 7, hours=1)
        ledger.append((str(uuid.uuid4()), contract, settled - timedelta(days=1), settled, 70.0))
        captures.append((str(uuid.uuid4()), contract, contract, "yes", "70.00",
                         settled - 2 * _H))  # fmt: skip
    for ticker, value, at in prose:
        # a capture of one of the population's markets carries that market's own result
        # (yes); the venue's prose legs it was modelled on settled NO
        result = "yes" if ticker.startswith("KXR2G-") else "no"
        captures.append((str(uuid.uuid4()), ticker, ticker, result, value, at))
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.executemany(_SCALAR_LEDGER, ledger)
        cur.executemany(_SCALAR_CAPTURE, captures)


def _measure(sdb: _SchemaDb, monkeypatch: pytest.MonkeyPatch):
    """The REAL ``measure_r2``, its three commands answered here: git hands it the
    working tree's SQL bytes, and "psql" runs them on the throwaway schema at ``NOW``,
    exiting 3 with the server's error the way ``ON_ERROR_STOP=1`` does. Returns the
    measurement and the parsed output (empty when the query failed)."""
    from types import SimpleNamespace

    from sibyl.research import weather_r2 as W

    monkeypatch.delenv(W.DISABLE_ENV, raising=False)
    parsed: dict[str, str] = {}

    def _run(argv, *, input=None, **kw):  # noqa: A002 — subprocess.run's own keyword
        if argv[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(returncode=0, stdout="r2guard\n", stderr="")
        if argv[:2] == ["git", "show"]:
            return SimpleNamespace(returncode=0, stdout=_R2_SQL.read_bytes(), stderr=b"")
        try:
            out = _run_r2(sdb, NOW, input.decode())
        except Exception as exc:  # noqa: BLE001 — psql reports ANY server error this way
            return SimpleNamespace(returncode=3, stdout=b"", stderr=f"ERROR:  {exc}".encode())
        parsed.update(W.parse_r2_csv(out))
        return SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"")

    return W.measure_r2(Path(__file__).resolve().parents[2], run=_run), parsed


@pytest.mark.parametrize("value", ["No", "1e131072"], ids=["prose", "numeric-overflow"])
def test_a_prose_venue_scalar_from_any_date_never_leaves_r2_unmeasured(monkeypatch, value) -> None:
    """A value captured 400 days before the look, far outside every window. It was a
    statement error (``measure_r2`` -> None: G6 ``R2_UNMEASURED`` for every later round):
    ``'No'`` cannot be cast, and ``'1e131072'`` (round 1 F1, reproduced on gmk's PG 16.11)
    passed the first, UNBOUNDED grammar and still overflowed the cast. Now R2 is measured
    exactly as without it, and the value is COUNTED, visibly: ``venue_scalar_unparseable``
    = 1."""
    with _schema() as sdb:
        _scalar_population(
            sdb, prose=(("KXHIGHMIA-26APR11-T83", value, NOW - timedelta(days=400)),)
        )
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert parsed["R2d_venue_scalar_unparseable"] == "1"
    assert (parsed["R2d_events_with_venue_scalar"], parsed["R2d_equal_at_whole_units"]) == (
        "60",
        "60",
    )


def test_control_a_numeric_population_measures_as_before(monkeypatch) -> None:
    """CONTROL, green on the unguarded SQL too: numbers only. R2 PASS and R2d's 60 of 60."""
    with _schema() as sdb:
        _scalar_population(sdb)
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert (parsed["R2d_events_with_venue_scalar"], parsed["R2d_equal_at_whole_units"],
            parsed["R2d_no_realized_value"], parsed["R2d_ambiguous"]) == ("60", "60", "0", "0")  # fmt: skip


@pytest.mark.parametrize(
    "prose",
    [
        (("KXHIGHMIA-26APR11-T83", "No", NOW - timedelta(days=400)),),
        # on a window event's own ticker, beside its number: that number is still compared
        (("KXR2G-E000-B70.5", "No", NOW - timedelta(hours=1)),),
        (("KXHIGHMIA-24NOV05-B84.5",
          "84. Although the Daily Climate Report was not finalized for November 5th",
          NOW - timedelta(days=700)),
         ("KXHIGHMIA-26APR11-T76", " 70", NOW - timedelta(days=3)),
         ("KXHIGHMIA-26APR11-B76.5", "NaN", NOW - timedelta(days=3))),
    ],
    ids=["an-old-unrelated-no", "beside-a-window-events-number", "prose-padded-and-nan"],
)  # fmt: skip
def test_the_unparseable_count_is_informational(monkeypatch, prose) -> None:
    """tau's ruling: a prose value is legitimate venue behaviour and the count is its
    visibility; it never changes a status. The same rows with and without the prose:
    the measurement (status, detail) and every R2 key are identical, and only
    ``venue_scalar_unparseable`` moves, by exactly the prose rows."""
    with _schema() as sdb:
        _scalar_population(sdb)
        base, base_parsed = _measure(sdb, monkeypatch)
    with _schema() as sdb:
        _scalar_population(sdb, prose=prose)
        m, parsed = _measure(sdb, monkeypatch)
    assert (m.status, m.detail) == (base.status, base.detail) == ("PASS", base.detail)
    key = "R2d_venue_scalar_unparseable"
    assert (base_parsed[key], parsed[key]) == ("0", str(len(prose)))
    assert {k: v for k, v in parsed.items() if k not in (key, "look")} == {
        k: v for k, v in base_parsed.items() if k not in (key, "look")
    }


def test_the_count_reads_the_casts_own_scope(monkeypatch) -> None:
    """``venue_scalar_unparseable`` counts exactly what the cast would have read: weather
    captures before the look, error-free and confirmed. A prose capture after the look,
    in another domain, from a failed fetch or unverifiable is not counted; the one in
    scope (the CONTROL) is."""
    with _schema() as sdb:
        _scalar_population(sdb, prose=(("KXHIGHMIA-26APR11-T83", "No", NOW - timedelta(days=1)),))
        with sdb.transaction() as conn, conn.cursor() as cur:
            for ticker, domain, at, err, attachment in (
                ("KXHIGHMIA-26APR11-T76", "weather", NOW + _H, None, "confirmed"),
                ("KXHIGHMIA-26APR11-B82.5", "crypto", NOW - _H, None, "confirmed"),
                ("KXHIGHMIA-26APR11-B76.5", "weather", NOW - _H, "HTTP 503", "confirmed"),
                ("KXHIGHMIA-26APR11-T84", "weather", NOW - _H, None, "unverifiable"),
            ):
                cur.execute(
                    "INSERT INTO venue_determination (determination_id, venue_ticker, "
                    "requested_ticker, domain, venue, venue_result, venue_status, "
                    "venue_expiration_value, fetched_at, http_status, fetch_error, attachment, "
                    "source_url) VALUES (%s, %s, %s, %s, 'kalshi', 'no', 'finalized', 'No', %s, "
                    "200, %s, %s, 'https://example.invalid')",
                    (str(uuid.uuid4()), ticker, ticker, domain, at, err, attachment),
                )
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert parsed["R2d_venue_scalar_unparseable"] == "1"


# ── round 1 F2: the grammar, lexeme by lexeme, and the count's scope ──────────────────────

#: ``_ACCEPT`` / ``_REJECT``: the ONE lexeme table the R2d guard and #2464's twin share.

_LEX = "KXR2G-LEX-B70.5"  # one more WINDOW event, joined to the ledger, settled YES


def _with_window_scalar(sdb: _SchemaDb, value: str, captured: datetime | None = None) -> None:
    """A 61st window event whose ONLY venue scalar is ``value``, captured at ``captured``
    (default: 2 h before it settled, 3 days before the look); our realized value 70."""
    settled = NOW - timedelta(days=3)
    at = settled - 2 * _H if captured is None else captured
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            _SCALAR_LEDGER,
            (str(uuid.uuid4()), _LEX, settled - timedelta(days=1), settled, 70.0),
        )
        cur.execute(_SCALAR_CAPTURE, (str(uuid.uuid4()), _LEX, _LEX, "yes", value, at))


@pytest.mark.parametrize(
    ("value", "accepted"), [(v, True) for v in _ACCEPT] + [(v, False) for v in _REJECT]
)
def test_each_lexeme_is_compared_or_counted_never_an_error(monkeypatch, value, accepted) -> None:
    """Through the real ``measure_r2``, on a joined WINDOW event whose only venue scalar is
    ``value``. ACCEPTED: the event joins R2d's comparison (61 events), nothing is counted.
    REJECTED: the event leaves the comparison (60) and the value is counted; a padded
    ``' 70'`` too, deliberately, by the unpadded-finite policy (round 1 F3). Either way R2
    is measured: PASS."""
    with _schema() as sdb:
        _scalar_population(sdb)
        _with_window_scalar(sdb, value)
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert (parsed["R2d_events_with_venue_scalar"], parsed["R2d_venue_scalar_unparseable"]) == (
        ("61", "0") if accepted else ("60", "1")
    )


@pytest.mark.parametrize(
    ("captures", "counted"),
    [
        ((("KXT-EMPTY", "", NOW - _H),), 0),  # '' is "no value", never "unparseable"
        ((("KXT-AT-LOOK", "No", NOW),), 0),  # the cast reads strictly BEFORE the look
        ((("KXT-JUST-BEFORE", "No", NOW - timedelta(microseconds=1)),), 1),
        ((("KXT-TWICE", "No", NOW - _H), ("KXT-TWICE", "No", NOW - 2 * _H)), 2),  # captures
    ],
    ids=[
        "an-empty-string",
        "exactly-at-the-look",
        "CONTROL-a-microsecond-before",
        "two-on-one-ticker",
    ],
)
def test_the_count_scope_from_both_sides(monkeypatch, captures, counted) -> None:
    """The count reads the cast's own scope, pinned from both sides: an empty string is
    not counted; a capture AT the look is outside, a microsecond before it inside; and it
    counts CAPTURES, so two on one ticker are two."""
    with _schema() as sdb:
        _scalar_population(sdb, prose=captures)
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert parsed["R2d_venue_scalar_unparseable"] == str(counted)


def test_the_real_sql_puts_the_count_last() -> None:
    """The parsers read by name, and the scorecard test builds this layout itself; this
    pins the REAL statement's header: the count is the LAST R2d column."""
    with _schema() as sdb:
        out = _run_r2(sdb, NOW)
    headers = [ln for ln in out.splitlines() if ln.startswith("c,events_with_venue_scalar")]
    assert headers == [
        "c,events_with_venue_scalar,equal_at_whole_units,no_realized_value,ambiguous,"
        "venue_scalar_unparseable"
    ]


@pytest.mark.parametrize(
    ("captured", "compared"),
    [(NOW, "60"), (NOW - timedelta(microseconds=1), "61")],
    ids=["an-accepted-value-AT-the-look", "CONTROL-a-microsecond-before"],
)
def test_the_comparisons_look_boundary_from_the_accepted_side(
    monkeypatch, captured, compared
) -> None:
    """``v`` reads strictly BEFORE the look, as ``x`` does: an ACCEPTED value captured AT
    the look leaves the comparison's events unchanged (60), and nothing is counted; a
    microsecond before, it joins (61)."""
    with _schema() as sdb:
        _scalar_population(sdb)
        _with_window_scalar(sdb, "70", captured=captured)
        # the event's own verdict, captured well before the look with no scalar (''), so
        # only the SCALAR sits on the boundary and R2c keeps its usable verdict
        with sdb.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                _SCALAR_CAPTURE,
                (str(uuid.uuid4()), _LEX, _LEX, "yes", "", NOW - timedelta(days=3, hours=2)),
            )
        m, parsed = _measure(sdb, monkeypatch)
    assert m.status == "PASS", m.detail
    assert (parsed["R2d_events_with_venue_scalar"], parsed["R2d_venue_scalar_unparseable"]) == (
        compared,
        "0",
    )


def test_the_cast_and_the_count_read_one_pattern() -> None:
    """Regex drift: ``v``'s guard and ``x``'s count are the SAME pattern literal, byte for
    byte, one ``~`` and one ``!~``, so a value can never be both compared and counted, or
    neither."""
    sql = _R2_SQL.read_text()
    found = re.findall(r"venue_expiration_value (!?~) ('[^']*')", sql)
    assert sorted(op for op, _ in found) == ["!~", "~"], found
    assert found[0][1] == found[1][1], found
