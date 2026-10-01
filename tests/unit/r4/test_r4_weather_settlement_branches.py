"""ADR-026 R4, weather: every branch of the venue's settlement rules, THROUGH THE SCORER.

R4 asks for "a fixture driving a synthetic observation and the venue's expected action
THROUGH THE SCORER" for each branch of ``rules_primary``, including branches that have
never fired. The branches B0-B13, the venue text behind each, and our code path per
branch are in the R4 weather research of 2026-09-27 (its §2 and §3.2; issues #2393,
#2394, #2395, #2396, #2397 were filed from it).

WHAT "THROUGH THE SCORER" MEANS HERE. Each fixture drives the real functions, through the
seams the suite already has, never a new double of them:

* decode: ``sibyl.reality.kalshi_determination.fetch_determination`` over the venue's own
  body, via the stub client of ``test_kalshi_determination``;
* store: ``venue_verdicts`` / ``settleable``, fed the decoded ``venue_result`` through the
  row-dict seams below (the status FILTER itself is SQL and is pinned against Postgres in
  ``tests/integration/test_remediate_weather_from_venue.py``);
* settler: ``_make_weather_settler`` via ``TestWeatherSettler._db`` / ``_patch_fetch``;
* scorer: ``score_round_for_weather_venue`` via ``_FakeDB`` / ``_row`` / ``_db_of``;
* agreement: ``evaluate_agreement`` via the agreement suite's ``_row`` / ``_det``;
* sweep: ``LiveTrader._settle_signal_forecasts`` / ``_settle_expired`` /
  ``_capture_venue_determinations`` via the capture suite's ``_weather_trader``.

THE VENUE'S OWN BYTES. Every real event here was fetched from Kalshi's public API on
2026-09-27 and is committed whole under ``fixtures/`` with its URL, capture time and the
sha256 of the body; :class:`TestTheFixturesAreTheVenuesBytes` re-derives every sha256, so
an edited fixture fails. A SYNTHETIC case (B1, B4, B6, B7, B8, B11b, B13) is built in the
test from a copy of a real payload, and names each field it changes and why. Nothing here
invents a ladder: a fixture that does not model the source cannot catch a convention bug.

HANDLED vs UNHANDLED. A handled branch (B0, B1, B2, B4 since #2395, B5, B7, B8 since #2396,
B10, B12, B13, the scorer half of B11) has tests that pass today and pin today's behaviour,
each with a CONTROL showing the test can tell the difference. An unhandled one (B3 #2393,
B6 #2394, B9 #2397) is ``xfail(strict=True, raises=_RequirementUnmet)`` asserting the
REQUIRED behaviour, so the day its fix lands the test XPASSes and turns red. ``raises=`` is
deliberate and narrow: only an assertion inside the test's ``with _requirement():`` block
is the expected failure. Any other AssertionError (a seam's guard, a fake's "unexpected
statement", a precondition written as ``assert``), a crash, or a broken precondition
(``_PreconditionError``) is a real failure, never an expected one (round 2: with
``raises=AssertionError`` a seam's own AssertionError would have counted as the xfail).
Round 4 makes both halves runtime properties: the block converts only an assert raised
by the test's OWN frame, and ``r4_xfail.pytest_runtest_makereport`` (this directory's
conftest) fails any xfailed report of these files that is not a call-phase
``RequirementUnmet`` under one well-formed marker. Round 5 (the final round): that
``RequirementUnmet`` must be one the block converted, never one made by hand; no R4
source may raise one by hand or patch the discipline; every ``tests/unit/r4/test_*.py``
is in scope; and the hook's registration is pinned for every R4 item.

WHERE A SEAM IS SQL, THE TEST RUNS ON POSTGRES (``tests/integration/test_r4_weather_pg.py``,
outside the unit suite): a row-dict fake cannot run the SQL, so a test through it would
assert a proxy. That covers B6 (the review statuses are dropped by the FILTERs of
``_VERDICTS_FOR_TICKERS`` before any row dict exists), B3's orphan count (the agreement
check's ``_VENUE_SETTLED_SQL``), B4 (the sweep's verdicts read back THROUGH the store), and
B11's two shapes (a 404 and a finalized market with no result, recorded by the real store
and read by the scorer's own verdict query).
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import sibyl.execution.live_trader as lt
import sibyl.reality.kalshi_determination as fetch_mod
from sibyl.cli import factory as factory_mod
from sibyl.exchanges.kalshi.schemas import parse_market_listing
from sibyl.reality import determination_store as ds
from sibyl.reality.kalshi_determination import VenueDetermination, fetch_determination
from sibyl.research import weather_fitness as wf
from unit.cli import test_factory_settlers as settler_seam
from unit.execution import test_venue_determination_capture as sweep_seam
from unit.r4 import r4_xfail
from unit.reality import test_kalshi_determination as decode_seam
from unit.research import test_weather_venue_fitness as scorer_seam
from unit.scripts import test_check_determination_agreement as agreement_seam

# The venue's bytes stay with sibyl.reality's other fixtures; this file lives in its own
# directory because it drives the SETTLE path (the scorer, the settler), which #2425's
# runtime tripwire forbids sibyl.reality's own tests to load.
FIXTURES = Path(__file__).parents[1] / "reality" / "fixtures"
LAG_CSV = FIXTURES / "kxhigh_settlement_lag.csv"
EVENT_FIXTURES = (
    "kxhigh_26sep26",
    "kxhighmia_24nov05",
    "kxhighmia_26apr11",
    "kxhighden_25aug16",
    "kxhighchi_26jul15",
    "kxhighchi_26sep27_unsettled",
    "kxhighchi_26aug13_26aug14",
)
AS_OF = "2026-09-28T00:00:00+00:00"
# One probability per leg of a six-leg ladder, in ticker order. Sums to 1: a full pass.
LADDER_PRICES = (0.10, 0.40, 0.20, 0.10, 0.15, 0.05)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


# The xfail discipline (round 2): see r4_xfail's docstring.
_PreconditionError = r4_xfail.PreconditionError
_RequirementUnmet = r4_xfail.RequirementUnmet
_require = r4_xfail.require
_requirement = r4_xfail.requirement


# ── the venue's bytes ─────────────────────────────────────────────────────────────


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _listing(name: str, role: str) -> dict[str, dict[str, Any]]:
    """``{ticker: market}`` of one committed event listing, each market verbatim."""
    markets = _fixture(name)["responses"][role]["response"]["markets"]
    return {m["ticker"]: m for m in markets}


def _day26(city: str) -> dict[str, dict[str, Any]]:
    return _listing("kxhigh_26sep26", f"live_event_KXHIGH{city}")


def _venue_body_bytes(entry: dict[str, Any]) -> bytes:
    """The exact bytes the venue sent: it serializes canonically (see a fixture's
    ``_serialization``), so the committed parse reproduces them."""
    body = json.dumps(entry["response"], separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return body.encode() + entry["body_trailer"].encode()


def _manifest() -> dict[tuple[str, str], dict[str, str]]:
    """``R4_MANIFEST.tsv`` keyed by (file, role); its ``#`` lines are header prose."""
    lines = [ln for ln in (FIXTURES / "R4_MANIFEST.tsv").read_text().splitlines()
             if not ln.startswith("#")]  # fmt: skip
    rows = list(csv.DictReader(lines, delimiter="\t"))
    keyed = {(r["file"], r["role"]): r for r in rows}
    assert len(keyed) == len(rows), "a manifest row is repeated"
    return keyed


def _manifest_disagrees(row: dict[str, str], entry: dict[str, Any]) -> str | None:
    """The first manifest column the committed response disagrees with, or None. The
    sha256 is recomputed from the BODY, never read from the fixture's own field."""
    body = hashlib.sha256(_venue_body_bytes(entry)).hexdigest()
    for column, value in (("url", entry["url"]), ("fetched_at", entry["fetched_at"]),
                          ("http_status", str(entry["http_status"])), ("sha256", body)):  # fmt: skip
        if row[column] != value:
            return column
    return None


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _target_date(event_ticker: str) -> date:
    """``KXHIGHCHI-26SEP26`` -> 2026-09-26: the day the ticker names."""
    code = event_ticker.split("-")[1]
    return date(2000 + int(code[:2]), _MONTHS.index(code[2:5]) + 1, int(code[5:7]))


def _day_end(event_ticker: str) -> datetime:
    """The target day's UTC end: the settler's 24h anchor and VENUE_SETTLEMENT_BOUND's."""
    return datetime.combine(_target_date(event_ticker), dtime.min, tzinfo=UTC) + timedelta(days=1)


def _copy(market: dict[str, Any], **changes: Any) -> dict[str, Any]:
    out = copy.deepcopy(market)
    out.update(changes)
    return out


# ── decode (the stub client of test_kalshi_determination) ─────────────────────────


def _decode(market: dict[str, Any]) -> VenueDetermination:
    client = decode_seam._Client([decode_seam._Response(200, {"market": market})])
    return fetch_determination(client, market["ticker"], throttle_s=0.0)


def _final_captures(markets: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """``{ticker: [venue_result]}`` for markets decoded as usable FINALIZED captures, the
    shape the settler's and the scorer's seams take. The value is what the real decode
    path stored, not what the fixture says."""
    out: dict[str, list[str]] = {}
    for ticker, market in markets.items():
        det = _decode(market)
        _require(det.is_usable, f"{ticker} did not decode as a usable capture")
        _require((det.venue_status or "").lower() == "finalized", f"{ticker} is not finalized")
        out[ticker] = [str(det.venue_result)]
    return out


class _RecordingDb:
    """Records the store's INSERTs; the store under test is the real one. It answers ONE
    read, the durable re-ask anchor (#2396: ``first_finalized_at``), from the rows it has
    recorded, column names read off the store's own INSERT statement."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.calls.append((query, params or ()))

    def _rows(self) -> list[dict[str, Any]]:
        out = []
        for query, params in self.calls:
            m = re.search(r"INSERT INTO venue_determination \(([^)]*)\)", query)
            if m:
                names = [n.strip() for n in m.group(1).split(",")]
                out.append(dict(zip(names, params, strict=True)))
        return out

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        import sibyl.reality.determination_store as store_mod

        if query is store_mod._FIRST_FINALIZED_AT:
            (asked,) = params
            first: dict[str, Any] = {}
            for r in self._rows():
                usable = (
                    r["fetch_error"] is None
                    and r["attachment"] == "confirmed"
                    and r["venue_result"] not in (None, "")
                )
                if usable and str(r["venue_status"]).lower() == "finalized":
                    t = r["requested_ticker"]
                    if t in asked and (t not in first or r["fetched_at"] < first[t]):
                        first[t] = r["fetched_at"]
            return [{"ticker": t, "first_finalized_at": at} for t, at in first.items()]
        # A misuse of the double, not the requirement: never an AssertionError (round 2).
        raise _PreconditionError("nothing here reads through the recording db (bar the anchor)")


# ── settler (TestWeatherSettler's seam) ───────────────────────────────────────────


def _settler(
    monkeypatch: pytest.MonkeyPatch,
    verdicts: dict[str, list[str]],
    *,
    now: datetime,
    observations: dict[tuple[str, str], Any] | None = None,
    determined_since: dict[str, datetime] | None = None,
) -> Any:
    obs: dict[tuple[str, str], Any] = defaultdict(lambda: None)
    obs.update(observations or {})
    settler_seam.TestWeatherSettler._patch_fetch(monkeypatch, obs)
    return factory_mod._make_weather_settler(
        settler_seam.TestWeatherSettler._db(verdicts, determined_since=determined_since),
        now_fn=lambda: now,
    )


def _venue_settlements(markets: dict[str, dict[str, Any]]) -> list[tuple[Any, ...]]:
    """What the settler must emit for a binary ladder: the venue's own verdict per cell."""
    return sorted(
        (t, m["result"] == "yes", None, ds.SETTLE_REASON_FINAL) for t, m in markets.items()
    )


# ── scorer (test_weather_venue_fitness's seam) ────────────────────────────────────


def _event(
    markets: dict[str, dict[str, Any]],
    *,
    captures: dict[str, list[str]] | None = None,
    priced: tuple[str, ...] | None = None,
    quotes: dict[str, tuple[int, int]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """One real event as ``_db_of`` takes it: a single pre-cutoff pass over ``priced`` (all
    legs by default) at LADDER_PRICES, and the venue's decoded captures."""
    tickers = sorted(markets)
    event_ticker = markets[tickers[0]]["event_ticker"]
    target = _target_date(event_ticker)
    city = event_ticker.split("-")[0].removeprefix("KXHIGH")
    # 12:00Z is before 10:00 local in every one of these zones (EDT 14Z ... PST 18Z).
    at = datetime.combine(target, dtime(12, 0), tzinfo=UTC)
    prices = dict(zip(tickers, LADDER_PRICES, strict=True))
    quotes = quotes or {}
    cohort = [
        scorer_seam._row(
            t,
            prices[t],
            event=f"WX:DAILY_HIGH:{target.isoformat()}:{city}",
            at=at,
            bid=quotes[t][0] if t in quotes else None,
            ask=quotes[t][1] if t in quotes else None,
        )
        for t in (priced if priced is not None else tickers)
    ]
    return cohort, (_final_captures(markets) if captures is None else captures)


def _brier(markets: dict[str, dict[str, Any]], labels: dict[str, bool] | None = None) -> float:
    """The test's OWN arithmetic for one fully priced event: mean over legs of (p - y)^2."""
    tickers = sorted(markets)
    labels = labels or {t: markets[t]["result"] == "yes" for t in tickers}
    prices = dict(zip(tickers, LADDER_PRICES, strict=True))
    return sum((prices[t] - labels[t]) ** 2 for t in tickers) / len(tickers)


def _score(db: Any, *, as_of: str = AS_OF) -> Any:
    return wf.score_round_for_weather_venue(
        challenger_name="weather_v2_baseline", as_of=as_of, db=db
    )


@dataclass
class _RestatedDB(scorer_seam._FakeDB):
    """``_FakeDB`` plus FINALIZED captures beside a ticker's DETERMINED ones, the row the
    real query returns for a market captured in both states. ``_FakeDB`` alone models one
    state per ticker."""

    finalized_too: dict[str, list[str]] = field(default_factory=dict)

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        rows = super().fetch_all_dicts(query, params)
        if query is ds._VERDICTS_FOR_TICKERS:
            for row in rows:
                if row["ticker"] in self.finalized_too:
                    row["final_verdicts"] = sorted(self.finalized_too[row["ticker"]])
        return rows


# ── the sweep (test_venue_determination_capture's seam) ───────────────────────────


def _unsettled_copy(market: dict[str, Any]) -> dict[str, Any]:
    """A copy of a real settled market (the committed record passed in) in the venue's
    UNSETTLED shape, copied from ``kxhighchi_26sep27_unsettled.json`` (the live listing of
    an event the venue had not settled, captured 2026-09-27). The fields changed, and why:

    * ``result`` and ``expiration_value`` become ``''``, and ``settlement_ts`` /
      ``settlement_value_dollars`` are removed: that capture's own shape
      (``test_the_held_copy_has_the_venues_unsettled_shape`` compares the key sets).
    * ``status`` becomes ``'closed'``: INFERRED, not copied. No captured payload shows a
      market during a post-close hold: that capture was taken before the close and says
      ``'active'``, and the archive keeps only the final state. The decode treats
      ``'closed'`` and ``'active'`` alike here (no result, not usable), which the same test
      pins, so the inference cannot change what the sweep sees."""
    held = {
        k: v
        for k, v in copy.deepcopy(market).items()
        if k not in ("settlement_ts", "settlement_value_dollars")
    }
    held.update(status="closed", result="", expiration_value="")
    return held


@dataclass
class _Sweeps:
    trader: Any
    #: (sweep instant, tickers fetched) per capture pass.
    batches: list[tuple[datetime, tuple[str, ...]]]
    #: ticker -> (sweep instant, outcome) of its first ledger settle.
    settled: dict[str, tuple[datetime, bool]]


def _run_sweeps(
    monkeypatch: pytest.MonkeyPatch,
    markets: dict[str, dict[str, Any]],
    hours: list[float],
    *,
    db: Any = None,
) -> _Sweeps:
    """One record-only row per market, swept at ``day_end + h`` for each ``h``.

    The venue answers with the REAL market once its own ``settlement_ts`` has passed, and
    with :func:`_unsettled_copy` before. Each answer goes through the real decode and the
    real ``DeterminationStore.record_many`` (terminality included); the settler is the real
    one, and reads a usable finalized capture only after the capture path has fetched it.

    With ``db`` (a Postgres transaction: ``tests/integration/test_r4_weather_pg.py``) the
    verdicts go THROUGH persistence: the store INSERTs the real rows and the settler reads
    them back through the real ``_VERDICTS_FOR_TICKERS``. Without it (the unit controls)
    the store's writes are only recorded, and the settler reads a MODEL of the store,
    ``TestWeatherSettler._db`` over the finalized results captured so far; that is the one
    piece modelled, and B4's requirement therefore also runs on Postgres (round 2)."""
    import sibyl.reality.determination_store as store_mod

    event_ticker = next(iter(markets.values()))["event_ticker"]
    day_end = _day_end(event_ticker)
    clock = [day_end]
    verdicts: dict[str, list[str]] = {}
    batches: list[tuple[datetime, tuple[str, ...]]] = []

    def _answer(ticker: str) -> dict[str, Any]:
        market = markets[ticker]
        if clock[0] >= _ts(market["settlement_ts"]):
            return copy.deepcopy(market)
        return _unsettled_copy(market)

    def _fetch(tickers: Any, **_kw: Any) -> Any:
        batch = tuple(sorted(tickers))
        batches.append((clock[0], batch))
        for ticker in batch:
            det = _decode(_answer(ticker))
            if det.is_usable and (det.venue_status or "").lower() == "finalized":
                verdicts[ticker] = sorted(
                    {*verdicts.get(ticker, []), str(det.venue_result).lower()}
                )
            yield det

    class _Store(store_mod.DeterminationStore):
        def __init__(self, _unused: Any = None) -> None:
            super().__init__(_RecordingDb() if db is None else db)

    monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
    monkeypatch.setattr(store_mod, "DeterminationStore", _Store)
    monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)
    sweep_seam.TestBackfill._patch_backfill(monkeypatch, [])

    settler_seam.TestWeatherSettler._patch_fetch(monkeypatch, defaultdict(lambda: None))
    settle = factory_mod._make_weather_settler(
        settler_seam.TestWeatherSettler._db(verdicts) if db is None else db,
        now_fn=lambda: clock[0],
    )
    rows = [sweep_seam._row(t) for t in sorted(markets)]
    events: list[Any] = []
    trader = sweep_seam._weather_trader(rows, events, settler=settle)
    settled: dict[str, tuple[datetime, bool]] = {}
    for h in hours:
        clock[0] = day_end + timedelta(hours=h)
        seen = len(events)
        trader._settle_signal_forecasts()
        for e in events[seen:]:
            if e[0] == "settle":
                settled.setdefault(e[1], (clock[0], bool(e[2])))
        # A settled row leaves the open set, as it does in the ledger.
        rows[:] = [r for r in rows if r["contract_id"] not in settled]
    return _Sweeps(trader=trader, batches=batches, settled=settled)


# ══ provenance ═══════════════════════════════════════════════════════════════════


class TestTheFixturesAreTheVenuesBytes:
    @pytest.mark.parametrize("name", EVENT_FIXTURES)
    def test_every_committed_response_reproduces_its_sha256(self, name: str) -> None:
        fixture = _fixture(name)
        stamps = []
        for role, entry in fixture["responses"].items():
            digest = hashlib.sha256(_venue_body_bytes(entry)).hexdigest()
            assert digest == entry["sha256_of_response"], f"{name}/{role} is not the venue's body"
            assert entry["url"].startswith("https://api.elections.kalshi.com/trade-api/v2/")
            stamps.append(_ts(entry["fetched_at"]))
        captured = _ts(fixture["_captured_at"])
        assert captured.utcoffset() == timedelta(0), "_captured_at must be UTC"
        assert captured == min(stamps)

    def test_control_one_changed_field_breaks_the_hash(self) -> None:
        entry = _fixture("kxhighmia_26apr11")["responses"]["archive_event"]
        entry["response"]["markets"][0]["result"] = "yes"
        assert hashlib.sha256(_venue_body_bytes(entry)).hexdigest() != entry["sha256_of_response"]

    def test_every_response_matches_the_manifest(self) -> None:
        """The SECOND place each body's sha256 lives: ``R4_MANIFEST.tsv``, a separate tracked
        file, so an edited body whose in-file hash was updated to match still fails. The
        manifest names every committed response exactly once, and hashes the walk whole."""
        manifest = _manifest()
        responses = {
            (f"{name}.json", role): entry
            for name in EVENT_FIXTURES
            for role, entry in _fixture(name)["responses"].items()
        }
        assert set(manifest) == {*responses, (LAG_CSV.name, "-")}
        for key, entry in responses.items():
            assert _manifest_disagrees(manifest[key], entry) is None, key
        walk = manifest[(LAG_CSV.name, "-")]["sha256"]
        assert hashlib.sha256(LAG_CSV.read_bytes()).hexdigest() == walk

    def test_control_a_body_edited_with_its_in_file_hash_is_caught(self) -> None:
        name, role = "kxhighmia_26apr11", "archive_event"
        entry = _fixture(name)["responses"][role]
        entry["response"]["markets"][0]["result"] = "yes"
        entry["sha256_of_response"] = hashlib.sha256(_venue_body_bytes(entry)).hexdigest()
        row = _manifest()[(f"{name}.json", role)]
        assert _manifest_disagrees(row, entry) == "sha256"

    def test_control_the_manifest_check_hashes_the_body_itself(self) -> None:
        """The manifest check stands alone: a body edited with its in-file hash LEFT AS IT
        WAS still disagrees, because the check recomputes the body's hash rather than
        reading the fixture's own field (round 2's sweep: a check reading the field was
        equivalent only while the in-file test also ran)."""
        name, role = "kxhighmia_26apr11", "archive_event"
        entry = _fixture(name)["responses"][role]
        entry["response"]["markets"][0]["result"] = "yes"
        row = _manifest()[(f"{name}.json", role)]
        assert _manifest_disagrees(row, entry) == "sha256"

    def test_the_per_ticker_archive_record_is_the_listing_record(self) -> None:
        for name, roles in (
            ("kxhighmia_24nov05", ("archive_ticker",)),
            ("kxhighmia_26apr11", ("archive_ticker", "archive_ticker_2")),
        ):
            listing = _listing(name, "archive_event")
            for role in roles:
                market = _fixture(name)["responses"][role]["response"]["market"]
                assert market == listing[market["ticker"]], f"{name}/{role}"

    def test_the_archive_serves_a_july_event_the_live_endpoint_404s(self) -> None:
        """KXHIGHCHI-26JUL15 settled before the archive cutoff (2026-07-29): the live event
        listing is empty and the live per-ticker endpoint answers 404, while the archive
        returns the whole ladder. The decode path asks the archive after the live 404 and
        records the venue's own verdict (the archive fallback; until it, a fetch error for
        a market whose verdict the venue still publishes).

        The archive's per-ticker answer is built as ``{"market": <the listing's record>}``:
        the fixture holds the event listing, not a per-ticker body, and for every ticker
        whose per-ticker archive body IS committed the two records are identical
        (``test_the_per_ticker_archive_record_is_the_listing_record``)."""
        responses = _fixture("kxhighchi_26jul15")["responses"]
        archived = _listing("kxhighchi_26jul15", "archive_event")
        assert len(archived) == 6
        assert {m["status"] for m in archived.values()} == {"finalized"}
        assert sorted(m["result"] for m in archived.values()) == ["no"] * 5 + ["yes"]
        assert responses["live_event"]["response"]["markets"] == []
        live = responses["live_ticker"]
        assert live["http_status"] == 404
        assert live["url"].rsplit("/", 1)[1] in archived
        ticker = live["url"].rsplit("/", 1)[1]
        client = decode_seam._Client(
            [
                decode_seam._Response(404, live["response"]),
                decode_seam._Response(200, {"market": archived[ticker]}),
            ]
        )
        det = fetch_determination(client, ticker, throttle_s=0.0)
        assert client.urls == [live["url"], fetch_mod.ARCHIVE_MARKET_URL.format(ticker=ticker)]
        assert det.source == "archive" and det.is_usable
        assert (det.venue_result, det.venue_status) == (
            archived[ticker]["result"],
            archived[ticker]["status"],
        )


# ══ the archive bound (VENUE_SETTLEMENT_BOUND) ═════════════════════════════════════


def _lag_rows() -> list[dict[str, str]]:
    body = "".join(
        line for line in LAG_CSV.read_text().splitlines(keepends=True) if not line.startswith("#")
    )
    return list(csv.DictReader(io.StringIO(body)))


class TestTheArchiveBound:
    """Every KX-era daily-high event the venue has settled, walked from its archive and
    live listings on 2026-09-27 (the CSV's header carries the URLs, counts and page
    hashes). The bound must hold for every one, and the measurement itself is pinned, so a
    re-fetch that moves the tail shows up here rather than in production."""

    def test_the_bound_is_ten_days_from_the_target_days_utc_end(self) -> None:
        assert ds.VENUE_SETTLEMENT_BOUND == timedelta(days=10)
        assert ds.VENUE_SETTLEMENT_BOUND > ds.UNFINALIZED_MAX_WAIT

    def test_the_bounds_comment_quotes_this_walk(self) -> None:
        """The constant's comment states the measurement it rests on; its figures are
        re-derived from the pinned walk, so a re-measure that moves them must restate the
        comment too (round 1 quoted another walk's 3,414)."""
        source = Path(ds.__file__).read_text()
        start = source.index("#: The latest a weather market's venue verdict")
        block = source[start : source.index("VENUE_SETTLEMENT_BOUND = ", start)]
        text = " ".join(line.removeprefix("#:").strip() for line in block.splitlines())
        rows = _lag_rows()
        late = sum(1 for r in rows if float(r["lag_hours"]) > 24)
        top = max(rows, key=lambda r: float(r["lag_hours"]))
        assert LAG_CSV.name in text
        assert f"{late} of {len(rows):,} KX-era daily-high events" in text, text
        assert f"{float(top['lag_hours']):.2f} h" in text and top["event_ticker"] in text, text

    def test_each_row_is_re_derivable_from_its_own_columns(self) -> None:
        # The lag is not trusted as written: it is recomputed from the venue's timestamp and
        # the ticker's date, so a hand-edited lag, date or anchor fails here.
        for row in _lag_rows():
            assert row["target_date"] == _target_date(row["event_ticker"]).isoformat()
            lag = (_ts(row["latest_settlement_ts"]) - _day_end(row["event_ticker"])) / timedelta(
                hours=1
            )
            assert f"{lag:.2f}" == row["lag_hours"], row["event_ticker"]

    def test_no_archived_event_finalized_past_the_bound(self) -> None:
        bound_h = ds.VENUE_SETTLEMENT_BOUND / timedelta(hours=1)
        late = [
            (r["event_ticker"], float(r["lag_hours"]))
            for r in _lag_rows()
            if float(r["lag_hours"]) >= bound_h
        ]
        assert late == []

    def test_the_revisit_trigger_has_not_fired(self) -> None:
        # The constant's own REVISIT line: a finalization later than 9 days after the
        # target day's end means re-measure and restate the bound.
        trigger_h = (ds.VENUE_SETTLEMENT_BOUND - timedelta(days=1)) / timedelta(hours=1)
        assert max(float(r["lag_hours"]) for r in _lag_rows()) < trigger_h

    def test_the_measurement_itself_is_pinned(self) -> None:
        rows = _lag_rows()
        lags = sorted(((float(r["lag_hours"]), r["event_ticker"]) for r in rows), reverse=True)
        assert len(rows) == 3415
        assert lags[:3] == [
            (211.11, "KXHIGHMIA-26APR11"),
            (160.27, "KXHIGHMIA-24NOV05"),
            (61.62, "KXHIGHDEN-25AUG16"),
        ]
        assert sum(1 for lag, _ in lags if lag > 24) == 17

    def test_the_committed_events_agree_with_the_walk(self) -> None:
        """Two captures of the same venue facts, a minute apart, must agree: the per-event
        fixtures' own settlement_ts against the walk's row for that event."""
        by_event = {r["event_ticker"]: r for r in _lag_rows()}
        for name, role in (
            ("kxhighmia_26apr11", "archive_event"),
            ("kxhighmia_24nov05", "archive_event"),
            ("kxhighden_25aug16", "archive_event"),
            ("kxhighchi_26jul15", "archive_event"),
        ):
            markets = _listing(name, role)
            event_ticker = next(iter(markets.values()))["event_ticker"]
            latest = max(_ts(m["settlement_ts"]) for m in markets.values())
            assert _ts(by_event[event_ticker]["latest_settlement_ts"]) == latest

    def test_the_walk_is_the_partition_the_scorer_assumes(self) -> None:
        """Reality contact for three branches at once: exactly one YES per event except the
        one fair-price event (B3), no fractional settlement value ever (B1 has not fired),
        and no operator outside between/greater/less (B13); N is a null strike_type on the
        earliest events."""
        rows = _lag_rows()
        odd = {
            r["event_ticker"]: (r["n_yes"], r["n_scalar"])
            for r in rows
            if (r["n_yes"], r["n_scalar"]) != ("1", "0")
        }
        assert odd == {"KXHIGHMIA-26APR11": ("0", "2")}
        assert {r["n_markets"] for r in rows} == {"6"}
        assert sum(int(r["n_ev_fractional"]) for r in rows) == 0
        assert sum(int(r["n_ev_numeric"]) for r in rows) == 16183
        assert set("".join(r["strike_types"] for r in rows)) <= set("BGLN")


# ══ B0: normal resolution, ties at a cell edge ═══════════════════════════════════


class TestB0RoutineResolutionOnACellEdge:
    """Handled by construction: nothing on the label path reads geometry. All five
    2026-09-26 events settled ON an edge (CHI 68.00 on B68.5's floor, MIA 88.00 on B87.5's
    cap, ...), so the venue's inclusive ``between`` decided every one of them."""

    CITIES = ("CHI", "DEN", "LAX", "MIA", "NY")

    def test_the_fixture_holds_real_edge_cases(self) -> None:
        # Not a property of our code: a guard that the fixture still models the branch.
        for city in self.CITIES:
            markets = _day26(city)
            (yes,) = [m for m in markets.values() if m["result"] == "yes"]
            value = float(yes["expiration_value"])
            edges = {yes.get("floor_strike"), yes.get("cap_strike")}
            if city != "NY":
                assert value in edges, f"{city}: {value} is not on an edge of {yes['ticker']}"

    def test_decode_transcribes_every_cell_verbatim(self) -> None:
        for city in self.CITIES:
            for ticker, market in _day26(city).items():
                det = _decode(market)
                assert det.is_usable
                assert (det.venue_result, det.venue_status) == (market["result"], "finalized")
                assert det.venue_expiration_value == market["expiration_value"]

    def test_the_settler_copies_the_venue_even_when_our_observation_reads_another_cell(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CONTROL built in: an NWS reading of 66.0F (KORD) lies in B66.5 by geometry. The
        settler still settles B68.5 YES and B66.5 NO, and carries 66.0 only as the scalar."""
        markets = _day26("CHI")
        settle = _settler(
            monkeypatch,
            _final_captures(markets),
            now=datetime(2026, 9, 27, 12, 30, tzinfo=UTC),
            observations={
                ("CHI", "2026-09-26"): SimpleNamespace(
                    observed_high_f=66.0, observed_low_f=55.0, precipitation_in=0.0, snowfall_in=0.0
                )
            },
        )
        out = {c: (o, v, r) for c, o, v, r in settle(set(markets))}
        assert out["KXHIGHCHI-26SEP26-B68.5"] == (True, 66.0, ds.SETTLE_REASON_FINAL)
        assert out["KXHIGHCHI-26SEP26-B66.5"] == (False, 66.0, ds.SETTLE_REASON_FINAL)
        assert sum(1 for o, _, _ in out.values() if o) == 1

    def test_the_scorer_labels_every_event_with_the_venue_verdict(self) -> None:
        db = scorer_seam._db_of(*(_event(_day26(c)) for c in self.CITIES))
        r = _score(db)
        assert r.n_observations == 5
        assert r.ic == pytest.approx(1 - sum(_brier(_day26(c)) for c in self.CITIES) / 5)
        assert "event_" not in r.notes, "no routine event may be excluded"

    def test_control_the_score_moves_with_the_captured_verdict(self) -> None:
        """The same CHI ladder with the capture a geometry misread would give (B66.5 YES,
        B68.5 NO) scores differently: the test above is not vacuous."""
        chi = _day26("CHI")
        misread = {t: ["no"] for t in chi} | {"KXHIGHCHI-26SEP26-B66.5": ["yes"]}
        real = _score(scorer_seam._db_of(_event(chi), _event(_day26("DEN"))))
        moved = _score(scorer_seam._db_of(_event(chi, captures=misread), _event(_day26("DEN"))))
        assert real.ic != pytest.approx(moved.ic)

    def test_the_agreement_check_judges_copies_and_derivations_of_the_edge(self) -> None:
        mod = agreement_seam._mod()
        chi = _day26("CHI")
        dets = [agreement_seam._det(t, m["result"]) for t, m in chi.items()]
        copies = [
            agreement_seam._row(
                t,
                m["result"] == "yes",
                settle_reason=ds.SETTLE_REASON_FINAL,
                prediction_id=f"c-{t}",
            )
            for t, m in chi.items()
        ]
        derived = [
            agreement_seam._row("KXHIGHCHI-26SEP26-B68.5", True, prediction_id="d1"),
            agreement_seam._row("KXHIGHCHI-26SEP26-B66.5", False, prediction_id="d2"),
        ]
        _, report = agreement_seam._evaluate(copies + derived, dets)
        assert report.state_counts == {mod.INHERITED: 6, mod.AGREE: 2}
        assert report.verdict == mod.PASS
        # CONTROL: a derivation that read the edge as B66.5 disagrees and fails.
        derived[1] = agreement_seam._row("KXHIGHCHI-26SEP26-B66.5", True, prediction_id="d2")
        _, report = agreement_seam._evaluate(copies + derived, dets)
        assert report.verdict == mod.FAIL
        assert report.mismatches == 1


# ══ B1: a fractional value, so zero cells YES ════════════════════════════════════


def _b1_ladder() -> dict[str, dict[str, Any]]:
    """A COPY of the real KXHIGHCHI-26SEP26 ladder. Fields changed, and why: every cell's
    ``expiration_value`` ``'68.00'`` -> ``'67.50'`` (a value strictly between B66.5
    [66, 67] and B68.5 [68, 69], which by the terms' inclusive operators lies in no cell);
    B68.5's ``result`` ``'yes'`` -> ``'no'`` and ``settlement_value_dollars`` ``'1.0000'``
    -> ``'0.0000'`` (the venue writes the two together). Unobserved: 0 of 16,183 numeric
    values in the archive walk are fractional."""
    out = {}
    for ticker, market in _day26("CHI").items():
        changed: dict[str, Any] = {"expiration_value": "67.50"}
        if ticker.endswith("-B68.5"):
            changed |= {"result": "no", "settlement_value_dollars": "0.0000"}
        out[ticker] = _copy(market, **changed)
    return out


class TestB1AFractionalValueSettlesNoCellYes:
    def test_decode_keeps_the_fractional_value_verbatim(self) -> None:
        for market in _b1_ladder().values():
            det = _decode(market)
            assert (det.venue_expiration_value, det.venue_result, det.is_usable) == (
                "67.50",
                "no",
                True,
            )

    def test_the_settler_settles_every_cell_no(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ladder = _b1_ladder()
        settle = _settler(
            monkeypatch, _final_captures(ladder), now=datetime(2026, 9, 27, 12, 30, tzinfo=UTC)
        )
        assert sorted(settle(set(ladder))) == _venue_settlements(ladder)
        assert not any(outcome for _, outcome, _, _ in _venue_settlements(ladder))

    def test_the_scorer_excludes_it_and_scores_the_rest_unchanged(self) -> None:
        others = (_event(_day26("DEN")), _event(_day26("LAX")))
        with_b1 = _score(scorer_seam._db_of(_event(_b1_ladder()), *others))
        without = _score(scorer_seam._db_of(*others))
        assert "event_not_exactly_one_yes=6" in with_b1.notes
        assert with_b1.n_observations == 2
        assert with_b1.ic == pytest.approx(without.ic), "the excluded event moved the score"

    def test_control_one_yes_cell_makes_it_scoreable_again(self) -> None:
        r = _score(
            scorer_seam._db_of(_event(_day26("CHI")), _event(_day26("DEN")), _event(_day26("LAX")))
        )
        assert r.n_observations == 3
        assert "event_not_exactly_one_yes" not in r.notes


# ══ B2: the fallback source, told in prose ═══════════════════════════════════════


class TestB2FallbackSource:
    """KXHIGHMIA-24NOV05: B84.5 settled YES on NWS hourly data, and the venue wrote why in
    ``expiration_value``. The verdict is a plain yes/no, so it flows like B0; the prose
    must arrive byte-identical at both entry points, for the day a scalar reader meets it."""

    YES = "KXHIGHMIA-24NOV05-B84.5"

    @staticmethod
    def MARKETS() -> dict[str, dict[str, Any]]:  # noqa: N802 - read as a constant
        return _listing("kxhighmia_24nov05", "archive_event")

    def test_both_entry_points_keep_the_prose_verbatim_and_the_verdict_usable(self) -> None:
        market = self.MARKETS()[self.YES]
        assert market["expiration_value"].startswith("84. Although the Daily Climate Report")
        det = _decode(market)
        assert det.venue_expiration_value == market["expiration_value"]
        assert (det.venue_result, det.is_usable, det.scalar_anomaly) == ("yes", True, None)
        assert parse_market_listing(market)["expiration_value"] == market["expiration_value"]

    def test_an_empty_scalar_beside_it_is_still_a_verdict(self) -> None:
        for ticker, market in self.MARKETS().items():
            if ticker != self.YES:
                det = _decode(market)
                assert (det.venue_expiration_value, det.venue_result, det.is_usable) == (
                    "",
                    "no",
                    True,
                )

    def test_the_settler_copies_the_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        markets = self.MARKETS()
        settle = _settler(
            monkeypatch, _final_captures(markets), now=datetime(2024, 11, 12, 17, 0, tzinfo=UTC)
        )
        assert sorted(settle(set(markets))) == _venue_settlements(markets)

    def test_the_scorer_scores_it_like_any_event(self) -> None:
        # The fake does not apply the cohort's epoch filter (SQL): this pins the label path.
        markets = self.MARKETS()
        r = _score(scorer_seam._db_of(_event(markets), _event(_day26("CHI"))))
        assert r.n_observations == 2
        assert r.ic == pytest.approx(1 - (_brier(markets) + _brier(_day26("CHI"))) / 2)

    def test_control_the_prose_verdict_is_what_the_score_follows(self) -> None:
        markets = self.MARKETS()
        flipped = {t: ["no"] for t in markets} | {"KXHIGHMIA-24NOV05-B82.5": ["yes"]}
        a = _score(scorer_seam._db_of(_event(markets), _event(_day26("CHI"))))
        b = _score(scorer_seam._db_of(_event(markets, captures=flipped), _event(_day26("CHI"))))
        assert a.ic != pytest.approx(b.ic)


# ══ B3: no data -> the last fair price (result "scalar") ═════════════════════════


class TestB3LastFairPrice:
    """KXHIGHMIA-26APR11: B80.5 and B78.5 settled ``result='scalar'`` at 0.99 / 0.01, four
    cells ``no``, none ``yes``, 211.11 h after the target day ended. UNHANDLED (#2393).

    "Whether or not the scalar legs were captured" (the ruling) has two halves. Captured:
    the scorer must name the exclusion ``venue_fractional_settle`` (below). Not captured:
    that state arises only because the late verdict was never fetched, and a scorer
    cannot name what it never saw; ``TestB4HoldForRevision`` pins the capture reaching
    these legs at +211 h (#2395), which removes the state. Before #2395 it was
    ``event_undecided`` when the pass priced the scalar legs and
    ``event_not_exactly_one_yes`` when it did not."""

    AFTER = datetime(2026, 4, 20, 20, 0, tzinfo=UTC)  # after the last settlement_ts
    SCALAR = ("KXHIGHMIA-26APR11-B78.5", "KXHIGHMIA-26APR11-B80.5")

    @staticmethod
    def _markets() -> dict[str, dict[str, Any]]:
        return _listing("kxhighmia_26apr11", "archive_event")

    def test_decode_records_the_venues_word_for_every_cell(self) -> None:
        for ticker, market in self._markets().items():
            det = _decode(market)
            assert det.is_usable, ticker
            if ticker in self.SCALAR:
                assert (det.venue_result, det.venue_expiration_value) == ("scalar", "")
            else:
                assert (det.venue_result, det.venue_expiration_value) == ("no", "No")

    def test_control_the_four_no_cells_settle_no(self, monkeypatch: pytest.MonkeyPatch) -> None:
        markets = self._markets()
        settle = _settler(monkeypatch, _final_captures(markets), now=self.AFTER)
        binary = {t: m for t, m in markets.items() if t not in self.SCALAR}
        out = settle(set(markets))
        assert sorted(item for item in out if item[0] in binary) == _venue_settlements(binary)

    def test_control_the_event_is_never_scored_as_a_one_yes_partition(self) -> None:
        # Holds today and after #2393: whatever the reason, this event is not a Brier label.
        others = (_event(_day26("CHI")), _event(_day26("DEN")))
        with_b3 = _score(scorer_seam._db_of(_event(self._markets()), *others))
        without = _score(scorer_seam._db_of(*others))
        assert with_b3.n_observations == 2
        assert with_b3.ic == pytest.approx(without.ic)

    @pytest.mark.xfail(
        strict=True,
        raises=_RequirementUnmet,
        reason="#2393: a last-fair-price event is excluded under ONE named class, "
        "venue_fractional_settle, not as a generic unreadable/undecided event",
    )
    def test_the_scorer_names_a_fractional_settle(self) -> None:
        r = _score(
            scorer_seam._db_of(
                _event(self._markets()), _event(_day26("CHI")), _event(_day26("DEN"))
            )
        )
        _require(r.n_observations == 2, f"the two clean events must still score: {r.notes}")
        with _requirement():
            assert "venue_fractional_settle=" in r.notes, r.notes
            assert "event_unreadable" not in r.notes, r.notes

    ENTRY_CENTS, QTY = 40, 10

    def _held(self, monkeypatch: pytest.MonkeyPatch, held: str) -> Any:
        """A REAL PnLTracker holding QTY YES at ENTRY_CENTS on ``held``, swept by the real
        expiry path with the settler on this event's captures. The booked value is read
        off the tracker's own P&L, so no call shape is assumed."""
        from sibyl.markets.base import Side
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill(held, Side.YES, self.ENTRY_CENTS, self.QTY)
        trader = sweep_seam._bare_trader()
        trader._pnl_tracker = tracker
        trader._contract_settler = _settler(
            monkeypatch, _final_captures(self._markets()), now=self.AFTER
        )
        trader._settle_expired()
        return tracker

    @pytest.mark.xfail(
        strict=True,
        raises=_RequirementUnmet,
        reason="#2393: a held position on a result='scalar' cell is booked at the venue's "
        "settlement value, not left open with a warning every cycle",
    )
    def test_a_held_position_on_a_scalar_cell_is_paid_the_venues_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The PAYMENT, as a value: the venue settled B80.5 at settlement_value_dollars
        0.9900, i.e. 99 cents a contract (money is in cents). QTY YES bought at ENTRY_CENTS
        must realize (99 - ENTRY_CENTS) x QTY. A binary booking realizes (100 - ENTRY) x QTY
        or -ENTRY x QTY, and leaving it open realizes nothing: all three fail. How the fix
        books it is its own choice; this reads only the tracker's P&L (round 3: round 2
        accepted "some 99 in any tracker call")."""
        held = "KXHIGHMIA-26APR11-B80.5"
        market = self._markets()[held]
        _require(
            (market["result"], market["settlement_value_dollars"]) == ("scalar", "0.9900"),
            "the fixture's scalar cell moved",
        )
        tracker = self._held(monkeypatch, held)
        still_open, realized = held in tracker.open_position_ids, tracker.realized_pnl_cents
        with _requirement():
            assert not still_open, "the position is still open"
            assert realized == (99 - self.ENTRY_CENTS) * self.QTY, realized

    def test_control_a_held_position_on_a_no_cell_is_paid_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same real path on the event's ``no`` cell: settled, and the YES position
        realizes -ENTRY x QTY, today and after #2393."""
        held = "KXHIGHMIA-26APR11-T76"
        tracker = self._held(monkeypatch, held)
        assert held not in tracker.open_position_ids
        assert tracker.realized_pnl_cents == -self.ENTRY_CENTS * self.QTY

    @pytest.mark.xfail(
        strict=True,
        raises=_RequirementUnmet,
        reason="#2393: check_determination_agreement surfaces a 'scalar' capture as a named "
        "state; today the unsettled scalar cells are outside its denominator",
    )
    def test_the_agreement_check_surfaces_the_scalar_capture(self) -> None:
        markets = self._markets()
        dets = [agreement_seam._det(t, m["result"]) for t, m in markets.items()]
        rows = [
            agreement_seam._row(
                t, False, settle_reason=ds.SETTLE_REASON_FINAL, prediction_id=f"p-{t}"
            )
            for t, m in markets.items()
            if m["result"] == "no"
        ]
        _, report = agreement_seam._evaluate(rows, dets)
        n_scalar = sum(n for state, n in report.state_counts.items() if "scalar" in state.lower())
        with _requirement():
            # The named STATE the reason describes, counting the event's two scalar captures
            # (B80.5, B78.5): not 'scalar' anywhere in the serialised report (round 3).
            assert n_scalar == 2, report.state_counts

    # The agreement check's ORPHAN count is SQL (``_VENUE_SETTLED_SQL``), which no fake here
    # executes: its xfail runs the real query on Postgres
    # (``tests/integration/test_r4_weather_pg.py``). Round 1's text-level pin is gone.


# ══ B4: the venue holds its verdict for a revision (up to a week) ════════════════


class TestB4HoldForRevision:
    """Real late events swept on the real sweep, with the venue answering "not settled"
    until each market's own settlement_ts. HANDLED since #2395: a record-only row stays
    pending, and so in the capture, up to VENUE_SETTLEMENT_BOUND past the target day, so a
    verdict at +61.62 h (KXHIGHDEN-25AUG16) or +211.11 h (KXHIGHMIA-26APR11) is read and
    used. Before, it stopped being pending 24 h after the day, dead-lettered after three
    sweeps and was never captured again."""

    DEN = ("kxhighden_25aug16", [12, 16.5, 25, 26, 27, 40, 62, 63])
    MIA = ("kxhighmia_26apr11", [12, 25, 26, 27, 100, 212, 213])

    def test_the_held_copy_has_the_venues_unsettled_shape(self) -> None:
        """Checked live against live: the same series a day apart, settled and not. (An
        archive record also omits keys the live one carries as null, e.g. ``cap_strike`` on
        a ``greater`` tail, so a live/archive key comparison would measure the endpoint.)"""
        unsettled = next(
            iter(_listing("kxhighchi_26sep27_unsettled", "live_event_unsettled").values())
        )
        settled = _day26("CHI")["KXHIGHCHI-26SEP26-B68.5"]
        assert set(settled) - set(unsettled) == {"settlement_ts", "settlement_value_dollars"}
        assert set(_unsettled_copy(settled)) == set(unsettled), "the copy is not the venue's shape"
        assert (unsettled["result"], unsettled["expiration_value"]) == ("", "")
        assert {m["status"] for m in _listing(
            "kxhighchi_26sep27_unsettled", "live_event_unsettled").values()} == {"active"}  # fmt: skip
        for market in _listing("kxhighden_25aug16", "archive_event").values():
            # The inferred 'closed' and the captured 'active' decode alike.
            closed, active = (
                _unsettled_copy(market),
                {**_unsettled_copy(market), "status": "active"},
            )
            for held in (closed, active):
                det = _decode(held)
                assert (det.is_usable, det.venue_result) == (False, ""), held["status"]

    def test_control_cells_the_venue_settles_inside_the_window_settle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        name, hours = self.DEN
        markets = _listing(name, "archive_event")
        run = _run_sweeps(monkeypatch, markets, hours)
        early = {"KXHIGHDEN-25AUG16-B87.5", "KXHIGHDEN-25AUG16-T85"}
        day_end = _day_end("KXHIGHDEN-25AUG16")
        assert {
            t for t, m in markets.items() if _ts(m["settlement_ts"]) - day_end < timedelta(hours=24)
        } == early
        assert {t: v for t, v in run.settled.items() if t in early} == {
            t: (day_end + timedelta(hours=16.5), False) for t in early
        }

    @pytest.mark.parametrize("case", [DEN, MIA], ids=["DEN-61.62h", "MIA-211.11h"])
    def test_a_verdict_published_after_24h_is_asked_for_and_used(
        self, monkeypatch: pytest.MonkeyPatch, case: tuple[str, list[float]]
    ) -> None:
        """#2395 on this seam, where the store is MODELLED. The Postgres half,
        ``tests/integration/test_r4_weather_pg.py``, reads the verdicts back THROUGH the
        store (round 2). A late cell is never dead-lettered, is asked for again once the
        venue has settled it, and settles on the venue's verdict (its binary cells: the
        scalar ones are B3's)."""
        name, hours = case
        markets = _listing(name, "archive_event")
        day_end = _day_end(next(iter(markets.values()))["event_ticker"])
        late = {
            t for t, m in markets.items() if _ts(m["settlement_ts"]) - day_end > timedelta(hours=24)
        }
        _require(bool(late), "the fixture lost its late cells")
        run = _run_sweeps(monkeypatch, markets, hours)
        dead = run.trader._forecast_dead_letter.get("weather", set())
        asked_after = {
            t
            for t in late
            for at, batch in run.batches
            if at >= _ts(markets[t]["settlement_ts"]) and t in batch
        }
        binary = {t for t in late if markets[t]["result"] in ("yes", "no")}
        _require(bool(binary), "the fixture lost its binary late cells")
        assert late & dead == set()
        assert asked_after == late
        assert {t: run.settled.get(t, (None, None))[1] for t in binary} == {
            t: markets[t]["result"] == "yes" for t in binary
        }

    def test_past_the_bound_nothing_pends_forever(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The other side, and it holds today and after #2395: a row the venue never rules
        on is not PENDING past VENUE_SETTLEMENT_BOUND, so it cannot livelock the sweep."""
        ticker = "KXHIGHDEN-25AUG16-B89.5"
        now = _day_end(ticker.rsplit("-", 1)[0]) + ds.VENUE_SETTLEMENT_BOUND + timedelta(hours=1)
        batch = _settler(monkeypatch, {}, now=now)({ticker})
        assert list(batch) == []
        assert batch.pending == set()


# ══ B5: a data revision after expiration does not move the verdict ═══════════════


class TestB5RevisionAfterExpiration:
    """The terms: "Revisions to the Underlying made after Expiration will not be accounted
    for". A re-capture after a revision finds the venue's verdict unchanged."""

    def test_a_repeated_finalized_verdict_is_one_label(self) -> None:
        chi = _day26("CHI")
        caps = _final_captures(chi)
        caps["KXHIGHCHI-26SEP26-B68.5"] = ["yes", "yes"]  # the later re-capture, same answer
        r = _score(scorer_seam._db_of(_event(chi, captures=caps), _event(_day26("DEN"))))
        assert r.n_observations == 2
        assert r.ic == pytest.approx(1 - (_brier(chi) + _brier(_day26("DEN"))) / 2)

    def test_control_a_finalized_verdict_that_changed_is_contradictory(self) -> None:
        # What a venue that DID restate after finalization would look like: refused, never
        # resolved by recency (determination_store: finalized captures that disagree).
        chi = _day26("CHI")
        caps = _final_captures(chi)
        caps["KXHIGHCHI-26SEP26-B68.5"] = ["yes", "no"]
        r = _score(
            scorer_seam._db_of(
                _event(chi, captures=caps), _event(_day26("DEN")), _event(_day26("LAX"))
            )
        )
        assert "event_contradictory=6" in r.notes


# ══ B7: determined -> finalized ══════════════════════════════════════════════════


def _b7_determined() -> dict[str, dict[str, Any]]:
    """COPIES of the real KXHIGHLAX-26SEP26 ladder as a ``determined`` capture that the
    venue then restated. Fields changed, and why: ``status`` ``'finalized'`` ->
    ``'determined'`` on every cell (the state the venue reports before finalizing: LAX-26SEP26
    was observed ``determined`` at 14:20:12Z and ``finalized`` at 14:28:18Z on 2026-09-27);
    ``result`` swapped between B81.5 (``yes`` -> ``no``) and B79.5 (``no`` -> ``yes``), so
    the determined verdict is a different one-YES partition. The observed LAX change kept
    its results; a restatement is the case that can change a label."""
    out = {}
    for ticker, market in _day26("LAX").items():
        changed: dict[str, Any] = {"status": "determined"}
        if ticker.endswith("-B81.5"):
            changed["result"] = "no"
        if ticker.endswith("-B79.5"):
            changed["result"] = "yes"
        out[ticker] = _copy(market, **changed)
    return out


class TestB7DeterminedThenFinalized:
    T0 = datetime(2026, 9, 27, 9, 0, tzinfo=UTC)  # the determined capture

    def _db(self, *, finalized: bool) -> _RestatedDB:
        determined = _b7_determined()
        caps = {}
        for ticker, market in determined.items():
            det = _decode(market)
            _require(det.venue_status == "determined" and det.is_usable, ticker)
            caps[ticker] = [str(det.venue_result)]
        cohort, _ = _event(_day26("LAX"))
        den_cohort, den_caps = _event(_day26("DEN"))
        return _RestatedDB(
            cohort=cohort + den_cohort,
            captures=caps | den_caps,
            determined_since=dict.fromkeys(caps, self.T0),
            finalized_too=_final_captures(_day26("LAX")) if finalized else {},
        )

    def test_a_determined_verdict_is_no_label_inside_the_cap(self) -> None:
        r = _score(self._db(finalized=False), as_of=(self.T0 + timedelta(hours=1)).isoformat())
        assert "event_undecided=6" in r.notes

    def test_past_the_cap_it_labels_under_the_fallback_and_says_so(self) -> None:
        r = _score(self._db(finalized=False), as_of=(self.T0 + timedelta(hours=25)).isoformat())
        labels = {
            t: v == ["yes"] for t, v in self._db(finalized=False).captures.items() if "LAX" in t
        }
        assert r.n_observations == 2
        assert "unfinalized_labels=6" in r.notes
        assert r.ic == pytest.approx(
            1 - (_brier(_day26("LAX"), labels) + _brier(_day26("DEN"))) / 2
        )

    def test_a_replay_after_finalization_reads_the_final_verdict(self) -> None:
        """The same round (same as_of) replayed once the finalized capture exists scores the
        venue's final verdict: rounds are not point-in-time reproducible, because the verdict
        query has no fetched_at bound. Documented, so pinned."""
        as_of = (self.T0 + timedelta(hours=25)).isoformat()
        live = _score(self._db(finalized=False), as_of=as_of)
        replay = _score(self._db(finalized=True), as_of=as_of)
        assert "unfinalized_labels=0" in replay.notes
        assert replay.ic == pytest.approx(1 - (_brier(_day26("LAX")) + _brier(_day26("DEN"))) / 2)
        assert live.ic != pytest.approx(replay.ic), "CONTROL: the restatement must move the label"


# ══ B8: a venue change after finalization ════════════════════════════════════════


class _ShiftedClock:
    """``live_trader``'s ``time`` module with ``monotonic`` moved forward; nothing else."""

    def __init__(self) -> None:
        import time

        self._time = time
        self.offset = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._time, name)

    def monotonic(self) -> float:
        return self._time.monotonic() + self.offset


class TestB8AfterFinalization:
    TICKER = "KXHIGHCHI-26SEP26-B68.5"

    def _capture(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Any, dict[str, Any], list[tuple[str, ...]], _ShiftedClock]:
        import sibyl.reality.determination_store as store_mod

        venue = {"market": _day26("CHI")[self.TICKER]}
        batches: list[tuple[str, ...]] = []

        def _fetch(tickers: Any, **_kw: Any) -> Any:
            batch = tuple(sorted(tickers))
            batches.append(batch)
            for ticker in batch:
                yield _decode(venue["market"])

        recorded = _RecordingDb()  # ONE store across the passes: a re-ask reads its history

        class _Store(store_mod.DeterminationStore):
            def __init__(self, db: Any = None) -> None:
                super().__init__(recorded)

        clock = _ShiftedClock()
        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        monkeypatch.setattr(store_mod, "DeterminationStore", _Store)
        monkeypatch.setattr(lt, "time", clock)
        sweep_seam.TestBackfill._patch_backfill(monkeypatch, [])
        return sweep_seam._bare_trader(), venue, batches, clock

    def test_control_a_finalized_capture_is_taken_and_retired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trader, _, batches, _ = self._capture(monkeypatch)
        trader._capture_venue_determinations("weather", {self.TICKER})
        assert batches == [(self.TICKER,)]
        assert self.TICKER in trader._determination_terminal

    def test_a_finalized_market_is_asked_again_later(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A COPY of the real finalized B68.5 as the venue might later publish it. Fields
        changed: ``result`` ``'yes'`` -> ``'no'`` and ``settlement_value_dollars``
        ``'1.0000'`` -> ``'0.0000'``. Whether the API ever does this after finalization
        (Rule 5.17(g)(3) "expiration value adjustment") is unverified; a re-ask policy is
        what would let us see it. The gap is 30 days, so any interval up to that passes."""
        trader, venue, batches, clock = self._capture(monkeypatch)
        trader._capture_venue_determinations("weather", {self.TICKER})
        _require(batches == [(self.TICKER,)], "the first capture did not happen")
        venue["market"] = _copy(venue["market"], result="no", settlement_value_dollars="0.0000")
        clock.offset = timedelta(days=30).total_seconds()
        trader._capture_venue_determinations("weather", {self.TICKER})
        with _requirement():
            assert len(batches) == 2, "the venue was never asked again after it finalized"


# ══ B9: the named source / station is substituted ════════════════════════════════


class TestB9SourceSubstitution:
    """It fired once, for all five series: 26AUG13 settles on NWS CLI at Chicago Midway,
    26AUG14 on The Weather Company at CLIMDW. The label is copied, so the scorer does not
    care; the SUBSTITUTION is invisible, because nothing captures the named source."""

    PAIR = "kxhighchi_26aug13_26aug14"

    def test_the_label_path_is_unaffected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        nws = _listing(self.PAIR, "live_event_nws_era")
        twc = _listing(self.PAIR, "live_event_twc_era")
        for markets, now in (
            (nws, datetime(2026, 8, 14, 13, tzinfo=UTC)),
            (twc, datetime(2026, 8, 15, 18, tzinfo=UTC)),
        ):
            assert sorted(
                _settler(monkeypatch, _final_captures(markets), now=now)(set(markets))
            ) == _venue_settlements(markets)
        r = _score(scorer_seam._db_of(_event(nws), _event(twc)))
        assert r.n_observations == 2
        assert r.ic == pytest.approx(1 - (_brier(nws) + _brier(twc)) / 2)

    def test_the_stations_the_venue_names_today(self) -> None:
        """The set a tripwire would pin, read off every committed TWC-era payload, and the
        CONTROL that the NWS-era payload names none of them: a check keyed on this set fires
        on exactly the substitution that happened."""
        expected = {"CLIMDW", "CLIDEN", "CLILAX", "CLIMIA", "CLINYC"}
        twc = [m for c in TestB0RoutineResolutionOnACellEdge.CITIES for m in _day26(c).values()]
        twc += list(_listing(self.PAIR, "live_event_twc_era").values())
        named = {s for m in twc for s in re.findall(r"\((CLI[A-Z]{3})\)", m["rules_primary"])}
        assert named == expected
        assert all("The Weather Company" in m["rules_primary"] for m in twc)
        for m in _listing(self.PAIR, "live_event_nws_era").values():
            assert not re.search(r"\(CLI[A-Z]{3}\)", m["rules_primary"])
            assert "Chicago Midway" in m["rules_primary"]

    @pytest.mark.xfail(
        strict=True,
        raises=_RequirementUnmet,
        reason="#2397: the capture records the source/station the venue names "
        "(rules_primary/settlement_sources), so a substitution is visible",
    )
    def test_the_capture_records_the_named_station(self) -> None:
        for role, named in (
            ("live_event_nws_era", "Chicago Midway"),
            ("live_event_twc_era", "CLIMDW"),
        ):
            market = _listing(self.PAIR, role)[
                f"KXHIGHCHI-{'26AUG13' if 'nws' in role else '26AUG14'}-B80.5"
            ]
            _require(named in market["rules_primary"], f"the fixture no longer names {named}")
            db = _RecordingDb()
            ds.DeterminationStore(db).record(_decode(market), domain="weather")
            _require(len(db.calls) == 1, f"the store did not write one row: {db.calls}")
            stored = " ".join(str(p) for p in db.calls[0][1])
            with _requirement():
                assert named in stored, f"the stored capture does not say it settles on {named}"


# ══ B10: a halt, and the stale quote it can leave ════════════════════════════════


class TestB10Halt:
    """Label-neutral: nothing reads market status for a halt, and the label is the venue's.
    What a halt can leave is a STALE two-sided quote at the pass; the cohort row carries no
    market status, so nothing detects it, and the market line uses it as the mid."""

    STALE = {"KXHIGHCHI-26SEP26-B68.5": (8, 12)}  # a pre-observation price on the YES cell

    @staticmethod
    def _quotes(markets: dict[str, dict[str, Any]]) -> dict[str, tuple[int, int]]:
        return {t: (1, 3) if m["result"] == "no" else (96, 98) for t, m in markets.items()}

    def test_the_stale_mid_is_used_and_the_model_score_is_untouched(self) -> None:
        chi, den = _day26("CHI"), _day26("DEN")
        quoted = _score(
            scorer_seam._db_of(
                _event(chi, quotes=self._quotes(chi) | self.STALE),
                _event(den, quotes=self._quotes(den)),
            )
        )
        unquoted = _score(scorer_seam._db_of(_event(chi), _event(den)))
        assert quoted.ic == pytest.approx(unquoted.ic)
        chi_market = (
            sum(
                (
                    (0.10 if t in self.STALE else (0.02 if m["result"] == "no" else 0.97))
                    - (m["result"] == "yes")
                )
                ** 2
                for t, m in chi.items()
            )
            / 6
        )
        den_market = (
            sum(
                ((0.02 if m["result"] == "no" else 0.97) - (m["result"] == "yes")) ** 2
                for m in den.values()
            )
            / 6
        )
        assert f"market_brier={(chi_market + den_market) / 2:.4f} n_quoted_events=2" in quoted.notes

    def test_control_without_the_quote_the_event_leaves_the_market_line(self) -> None:
        chi, den = _day26("CHI"), _day26("DEN")
        gap = {t: q for t, q in self._quotes(chi).items() if t not in self.STALE}
        r = _score(
            scorer_seam._db_of(_event(chi, quotes=gap), _event(den, quotes=self._quotes(den)))
        )
        den_market = (
            sum(
                ((0.02 if m["result"] == "no" else 0.97) - (m["result"] == "yes")) ** 2
                for m in den.values()
            )
            / 6
        )
        assert f"market_brier={den_market:.4f} n_quoted_events=1" in r.notes


# ══ B11: void / cancelled / removed ══════════════════════════════════════════════


class TestB11VoidOrRemoved:
    """The venue's ``result`` has no ``void``. A removed market answers 404 (the committed
    body, identical for every ticker: the JUL15 and APR11 404s have one sha256), and an
    unobserved "finalized with no result" is the other shape. The scorer half is handled:
    neither is ever a label. Positions on a removed market are not built here (no issue)."""

    CHI = "KXHIGHCHI-26SEP26-B68.5"

    @staticmethod
    def _404() -> dict[str, Any]:
        return _fixture("kxhighmia_26apr11")["responses"]["live_ticker"]

    def test_the_404_body_names_no_ticker(self) -> None:
        a, b = self._404(), _fixture("kxhighchi_26jul15")["responses"]["live_ticker"]
        assert a["sha256_of_response"] == b["sha256_of_response"]
        assert a["response"] == {"error": {"code": "not_found", "message": "not found"}}

    def test_a_404_is_a_recorded_failure_never_a_verdict(self) -> None:
        # Removed: the live endpoint AND the archive answer 404 (a live 404 alone now asks
        # the archive, which would answer for a market that merely aged out).
        body = self._404()["response"]
        det = fetch_determination(
            decode_seam._Client([decode_seam._Response(404, body)] * 2),
            self.CHI,
            throttle_s=0.0,
        )
        assert (det.fetch_error, det.venue_result, det.is_usable) == ("HTTP 404", None, False)

    def test_finalized_with_no_result_is_not_a_verdict(self) -> None:
        # A COPY of the real B68.5 with one field changed: result 'yes' -> ''. Unobserved
        # (0 of 20,490 archived markets); the shape a cancellation might take [UNVERIFIED].
        det = _decode(_copy(_day26("CHI")[self.CHI], result=""))
        assert (det.venue_status, det.venue_result, det.is_usable) == ("finalized", "", False)

    def test_the_scorer_never_labels_an_event_whose_leg_has_no_verdict(self) -> None:
        # The row-dict seam: a capture row with no usable verdict. Round 1 parametrized this
        # on the two shapes without using them; each SHAPE is recorded by the real store and
        # read by the scorer's own verdict query in tests/integration/test_r4_weather_pg.py.
        chi = _day26("CHI")
        caps = {t: v for t, v in _final_captures(chi).items() if t != self.CHI}
        db = scorer_seam._db_of(
            _event(chi, captures=caps), _event(_day26("DEN")), _event(_day26("LAX"))
        )
        db.also_captured = {self.CHI}
        r = _score(db)
        assert "event_undecided=6" in r.notes
        assert r.n_observations == 2

    def test_control_the_same_leg_with_its_verdict_is_scored(self) -> None:
        r = _score(
            scorer_seam._db_of(_event(_day26("CHI")), _event(_day26("DEN")), _event(_day26("LAX")))
        )
        assert r.n_observations == 3

    def test_the_settler_never_settles_a_removed_market(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No usable capture is no verdict: pending up to VENUE_SETTLEMENT_BOUND past the
        # target day (#2395; it was 24h), dropped after it, never settled either way.
        inside = _settler(monkeypatch, {}, now=datetime(2026, 9, 27, 12, 30, tzinfo=UTC))(
            {self.CHI}
        )
        late = _settler(monkeypatch, {}, now=datetime(2026, 9, 28, 1, 0, tzinfo=UTC))({self.CHI})
        past = _day_end("KXHIGHCHI-26SEP26") + ds.VENUE_SETTLEMENT_BOUND + timedelta(microseconds=1)
        after = _settler(monkeypatch, {}, now=past)({self.CHI})
        assert (list(inside), inside.pending) == ([], {self.CHI})
        assert (list(late), late.pending) == ([], {self.CHI})
        assert (list(after), after.pending) == ([], set())


# ══ B12: early expiration ════════════════════════════════════════════════════════


class TestB12EarlyExpiration:
    """Timing only. A verdict that arrives before the station-local day has closed still
    waits for the close (Chicago CDT: 2026-09-27T05:00Z, plus the 60-minute margin)."""

    @pytest.mark.parametrize(
        ("now", "settles"),
        [
            (datetime(2026, 9, 27, 5, 30, tzinfo=UTC), False),
            (datetime(2026, 9, 27, 6, 0, tzinfo=UTC), True),
        ],
        ids=["before-the-local-close-pends", "control-after-it-settles"],
    )
    def test_a_verdict_before_the_local_close_pends(
        self, monkeypatch: pytest.MonkeyPatch, now: datetime, settles: bool
    ) -> None:
        ticker = "KXHIGHCHI-26SEP26-B68.5"
        batch = _settler(monkeypatch, _final_captures({ticker: _day26("CHI")[ticker]}), now=now)(
            {ticker}
        )
        if settles:
            assert list(batch) == [(ticker, True, None, ds.SETTLE_REASON_FINAL)]
        else:
            assert (list(batch), batch.pending) == ([], {ticker})


# ══ B13: an operator the ladder does not use ═════════════════════════════════════


def _b13_overlap() -> dict[str, dict[str, Any]]:
    """A COPY of the real CHI-26SEP26 ladder with T73 rewritten as an ``at least 68`` tail,
    an operator the terms define and the weather ladders never use. Fields changed:
    ``strike_type`` ``'greater'`` -> ``'greater_or_equal'``, ``floor_strike`` 73 -> 68,
    ``result`` ``'no'`` -> ``'yes'`` and ``settlement_value_dollars`` -> ``'1.0000'``
    (68.00 >= 68, so by the terms the venue settles it YES beside B68.5)."""
    ladder = copy.deepcopy(_day26("CHI"))
    ladder["KXHIGHCHI-26SEP26-T73"].update(
        strike_type="greater_or_equal",
        floor_strike=68,
        result="yes",
        settlement_value_dollars="1.0000",
    )
    return ladder


class TestB13OperatorSet:
    def test_an_overlapping_operator_breaks_the_partition_and_is_excluded(self) -> None:
        r = _score(
            scorer_seam._db_of(_event(_b13_overlap()), _event(_day26("DEN")), _event(_day26("LAX")))
        )
        assert "event_not_exactly_one_yes=6" in r.notes
        assert r.n_observations == 2

    def test_control_the_real_ladder_is_scored(self) -> None:
        r = _score(
            scorer_seam._db_of(_event(_day26("CHI")), _event(_day26("DEN")), _event(_day26("LAX")))
        )
        assert r.n_observations == 3

    def test_every_committed_ladder_uses_only_between_greater_less(self) -> None:
        # The archive-wide half is TestTheArchiveBound.test_the_walk_is_the_partition...
        for name in EVENT_FIXTURES:
            for role, entry in _fixture(name)["responses"].items():
                for m in entry["response"].get("markets") or []:
                    assert m.get("strike_type") in {"between", "greater", "less"}, (
                        name,
                        role,
                        m["ticker"],
                    )


# ══ the xfail discipline itself (round 2) ════════════════════════════════════════


#: The Postgres half.
_PG_FILE = Path(__file__).parents[2] / "integration" / "test_r4_weather_pg.py"
#: Every R4 file, as the runtime check scopes them (round 5: by directory).
R4_FILES = sorted(r4_xfail.R4_PATHS)
#: The two conftests that register the runtime check: a patch there would switch it off.
_R4_CONFTESTS = (Path(__file__).with_name("conftest.py"), _PG_FILE.with_name("conftest.py"))

#: A subprocess collects these with pytest itself, so the markers are pytest's own
#: resolution: V3 a class-level xfail, V4 a pytest.param's, V5 an imperative xfail, V6 an
#: inherited method's (the round-2 verify's escapes), and a GOOD control.
_ESCAPES = """\
import pytest
from unit.r4.r4_xfail import RequirementUnmet


@pytest.mark.xfail(raises=AssertionError, strict=True)
class TestClassLevel:
    def test_v3(self):
        assert False


@pytest.mark.parametrize(
    "x", [pytest.param(1, marks=pytest.mark.xfail(raises=AssertionError, strict=True))]
)
def test_v4(x):
    assert False


def test_v5():
    try:
        assert False
    except AssertionError:
        pytest.xfail("imperative")


class _Base:
    @pytest.mark.xfail(raises=AssertionError, strict=True)
    def test_v6(self):
        assert False


class TestInherited(_Base):
    pass


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, run=False)
def test_v14():
    raise RequirementUnmet("never runs")


@pytest.mark.xfail(True, raises=RequirementUnmet, strict=True)
def test_v17():
    raise RequirementUnmet("the requirement")


@pytest.mark.xfail(raises=RequirementUnmet, strict=True)
def test_good():
    raise RequirementUnmet("the requirement")
"""

_ESCAPES_CONFTEST = """\
import json
import pathlib

from unit.r4.r4_xfail import bad_xfails


def pytest_collection_modifyitems(items):
    out = pathlib.Path(__file__).with_name("problems.json")
    out.write_text(json.dumps(bad_xfails(items)))
"""


#: Round 4: the runtime escapes (the verify's V9-V14b, plus V15 a setup-phase xfail, V16
#: two markers, V18 a seam inside a valid block) and a GOOD control, RUN in a subprocess.
_RUNTIME_ESCAPES = """\
import pytest
from unit.r4.r4_xfail import RequirementUnmet, requirement


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="good")
def test_good():
    with requirement():
        assert False, "the requirement"


def test_v9(request):
    request.node.add_marker(pytest.mark.xfail(strict=True, raises=AssertionError, reason="v9"))
    assert False, "a seam error"


@pytest.fixture
def _xf(request):
    request.applymarker(pytest.mark.xfail(strict=True, raises=AssertionError, reason="v10"))


def test_v10(_xf):
    assert False, "a seam error"


def test_v11():
    try:
        assert False, "a seam error"
    except AssertionError:
        raise pytest.xfail.Exception("v11")


def test_v12():
    import pytest as pt

    try:
        assert False, "a seam error"
    except AssertionError:
        pt.xfail("v12")


def test_v13():
    from _pytest import outcomes

    try:
        assert False, "a seam error"
    except AssertionError:
        outcomes.xfail("v13")


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, run=False, reason="v14")
def test_v14():
    with requirement():
        assert False, "the requirement"


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, run=False, reason="v14b")
def test_v14b():
    raise AssertionError("a seam error, never run")


@pytest.fixture
def _unmet_in_setup():
    raise RequirementUnmet("raised during setup")


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="v15")
def test_v15_setup_phase(_unmet_in_setup):
    pass


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="v16 a")
@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="v16 b")
def test_v16_two_markers():
    with requirement():
        assert False, "the requirement"


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="v18")
def test_v18_seam_in_block():
    def seam():
        raise AssertionError("unexpected statement")

    with requirement():
        assert seam()


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="g1")
def test_g1_seam_error_reraised_by_hand():
    def seam():
        raise AssertionError("unexpected statement")

    try:
        seam()
    except AssertionError as e:
        raise RequirementUnmet(str(e))
    with requirement():
        assert False, "the requirement"


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="g2")
def test_g2_raised_by_hand_first():
    raise RequirementUnmet("the requirement")
    with requirement():
        assert True, "the requirement, already met"


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="g3")
def test_g3_raised_by_hand_in_the_block():
    with requirement():
        raise RequirementUnmet("the requirement")


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="g4")
def test_g4_a_copy_of_a_converted_one():
    import copy

    with pytest.raises(RequirementUnmet) as info:
        with requirement():
            assert False, "the requirement"
    raise copy.copy(info.value)


@pytest.mark.xfail(raises=RequirementUnmet, strict=True, reason="xpass control")
def test_xpass_strict_control():
    with requirement():
        assert True, "the requirement, met"
"""

#: Round 5: per collected item, how many of its makereport implementations are the R4
#: hook, and whether the outermost one is.
_REGISTRATION_PROBE = """\
import json
import os
from pathlib import Path


def pytest_collection_finish(session):
    from unit.r4 import r4_xfail

    hook = r4_xfail.pytest_runtest_makereport
    out = {}
    for item in session.items:
        impls = session.gethookproxy(item.path).pytest_runtest_makereport.get_hookimpls()
        out[item.nodeid] = [sum(i.function is hook for i in impls), impls[-1].function is hook]
    Path(os.environ["R4_PROBE_OUT"]).write_text(json.dumps(out))
"""

_RUNTIME_CONFTEST = """\
from pathlib import Path

from unit.r4 import r4_xfail

r4_xfail.R4_PATHS = r4_xfail.R4_PATHS | {Path(__file__).with_name("test_runtime_escapes.py").resolve()}
pytest_runtest_makereport = r4_xfail.pytest_runtest_makereport
"""


def _qualname(item: Any) -> str:
    return f"{item.cls.__name__}.{item.originalname}" if item.cls else item.originalname


class TestTheXfailDiscipline:
    #: Every R4 xfail in this file. A collected item carrying an xfail must be one of
    #: these, and one of these that is collected must carry it.
    EXPECTED_XFAILS = frozenset(
        {
            "TestB3LastFairPrice.test_the_scorer_names_a_fractional_settle",
            "TestB3LastFairPrice.test_a_held_position_on_a_scalar_cell_is_paid_the_venues_value",
            "TestB3LastFairPrice.test_the_agreement_check_surfaces_the_scalar_capture",
            "TestB9SourceSubstitution.test_the_capture_records_the_named_station",
        }
    )

    def test_every_collected_xfail_expects_only_the_requirement(
        self, request: pytest.FixtureRequest
    ) -> None:
        """Round 3: the COLLECTED items' EFFECTIVE markers (a class's, a pytest.param's, an
        inherited method's count), not the decorators on this module's functions."""
        mine = [i for i in request.session.items if Path(str(i.path)) == Path(__file__)]
        _require(any(i.nodeid == request.node.nodeid for i in mine), "this file was not collected")
        assert r4_xfail.bad_xfails(mine) == []
        marked = {_qualname(i) for i in mine if next(i.iter_markers("xfail"), None) is not None}
        assert marked <= self.EXPECTED_XFAILS, (
            f"an xfail was added: {marked - self.EXPECTED_XFAILS}"
        )
        expected_here = {_qualname(i) for i in mine} & self.EXPECTED_XFAILS
        assert expected_here <= marked, f"an xfail was removed: {expected_here - marked}"

    def test_no_r4_file_calls_an_imperative_xfail(self) -> None:
        for path in R4_FILES:
            assert r4_xfail.imperative_xfails(path.read_text()) == [], path.name

    def test_every_requirement_block_holds_only_assertions(self) -> None:
        for path in R4_FILES:
            assert r4_xfail.requirement_block_violations(path.read_text()) == [], path.name

    def test_no_r4_source_forges_a_requirement_or_patches_the_discipline(self) -> None:
        """Round 5: no R4 file, and neither conftest that registers the check, makes a
        RequirementUnmet by hand or patches the discipline (the verify's g1-g3, f2, f3)."""
        for path in (*R4_FILES, *_R4_CONFTESTS):
            assert r4_xfail.forged_or_tampered(path.read_text()) == [], path

    def test_every_r4_file_is_in_scope(self) -> None:
        """Round 5 (the verify's V7/V8): the runtime check covers every test file of this
        directory and the Postgres half, and names no file that does not exist, so a
        second file or a rename cannot fall out of scope."""
        here = set(Path(__file__).resolve().parent.glob("test_*.py"))
        _require(Path(__file__).resolve() in here, "this file is not where the glob looks")
        assert here <= r4_xfail.R4_PATHS, sorted(here - r4_xfail.R4_PATHS)
        assert _PG_FILE.resolve() in r4_xfail.R4_PATHS
        assert all(p.is_file() for p in r4_xfail.R4_PATHS), sorted(r4_xfail.R4_PATHS)

    def test_the_runtime_check_is_registered_outermost_for_this_file(
        self, request: pytest.FixtureRequest
    ) -> None:
        """Round 5: the hook is among this item's makereport implementations, and the
        OUTERMOST wrapper (pluggy calls the list from its end), so it reads the report
        after pytest's own xfail handling. Dropping the conftest line is red (the verify's
        M1)."""
        impls = request.node.ihook.pytest_runtest_makereport.get_hookimpls()
        mine = [i for i in impls if i.function is r4_xfail.pytest_runtest_makereport]
        assert len(mine) == 1, [i.plugin_name for i in impls]
        assert impls[-1] is mine[0], [i.plugin_name for i in impls]

    @pytest.mark.timeout(180)  # a real pytest collection in a subprocess
    def test_the_runtime_check_is_registered_outermost_for_every_r4_item(
        self, tmp_path: Path
    ) -> None:
        """Round 5: the same, per item, for every R4 file INCLUDING the Postgres half, as a
        real collection loads their conftests. In-process, a unit run never loads the
        integration conftest, so ``session.gethookproxy(<the PG file>)`` cannot see it
        here; the probe asks it in a collection that does."""
        import os
        import subprocess
        import sys

        (tmp_path / "r4_probe.py").write_text(_REGISTRATION_PROBE)
        out = tmp_path / "probe.json"
        root = Path(__file__).parents[3]
        pythonpath = os.pathsep.join([str(tmp_path), str(Path(__file__).parents[2])])
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
             "-p", "no:randomly", "-p", "no:xdist", "-o", "addopts=", "-p", "r4_probe",
             str(Path(__file__).parent), str(_PG_FILE)],
            cwd=root, env={**os.environ, "PYTHONPATH": pythonpath, "R4_PROBE_OUT": str(out)},
            capture_output=True, text=True, timeout=150,
        )  # fmt: skip
        _require(
            run.returncode == 0 and out.exists(), f"the collection failed: {run.stdout[-2000:]}"
        )
        probe = json.loads(out.read_text())
        pg = [k for k in probe if k.startswith("tests/integration/test_r4_weather_pg.py::")]
        unit = [k for k in probe if k.startswith("tests/unit/r4/")]
        _require(pg != [] and unit != [] and len(pg) + len(unit) == len(probe), str(probe)[:2000])
        assert {k: v for k, v in probe.items() if v != [1, True]} == {}

    @pytest.mark.timeout(180)  # a real pytest collection in a subprocess
    def test_every_escape_the_verify_found_is_caught(self, tmp_path: Path) -> None:
        """V3-V6 as REDS. The markers of V3, V4 and V6 are read by the same checker from
        items pytest itself collected; V5 has no marker at all, and the source ban finds it.
        The GOOD control is not reported."""
        import os
        import subprocess
        import sys

        (tmp_path / "test_escapes.py").write_text(_ESCAPES)
        (tmp_path / "conftest.py").write_text(_ESCAPES_CONFTEST)
        (tmp_path / "pytest.ini").write_text("[pytest]\n")
        tests_dir = str(Path(__file__).parents[2])
        env = {**os.environ, "PYTHONPATH": tests_dir}
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
             "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path),
             str(tmp_path / "test_escapes.py")],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=150,
        )  # fmt: skip
        _require(run.returncode == 0, f"the collection itself failed: {run.stdout[-2000:]}")
        problems = json.loads((tmp_path / "problems.json").read_text())
        for escape in ("TestClassLevel::test_v3", "test_v4[", "TestInherited::test_v6",
                       "test_v14: xfail keyword(s) ['run']",
                       "test_v17: xfail positional argument(s)"):  # fmt: skip
            assert any(escape in p for p in problems), (escape, problems)
        assert not any("test_good" in p or "test_v5" in p for p in problems), problems
        v5_line = _ESCAPES.splitlines().index('        pytest.xfail("imperative")') + 1
        assert r4_xfail.imperative_xfails(_ESCAPES) == [v5_line]

    @pytest.mark.timeout(240)  # a real pytest run per mode (xdist spawns workers)
    @pytest.mark.parametrize("mode", ["xdist", "serial"])
    def test_every_runtime_escape_fails_in_its_own_report(self, tmp_path: Path, mode: str) -> None:
        """Round 4: V9-V17 RUN by pytest itself in a subprocess, on a planted file the
        runtime check covers (``R4_PATHS`` is extended by the planted conftest). Each
        is FAILED in the subprocess's own report, and the GOOD control XFAILs. Both
        with xdist and randomly (-n 2), and with neither. Round 5: g1-g4, a
        ``RequirementUnmet`` made by hand (re-raised from a seam's error, raised first,
        raised in the block, a copy of a converted one), are FAILED too; and a met
        requirement is pytest's own ``[XPASS(strict)]``, which the hook never touches."""
        import os
        import re
        import subprocess
        import sys

        (tmp_path / "test_runtime_escapes.py").write_text(_RUNTIME_ESCAPES)
        (tmp_path / "conftest.py").write_text(_RUNTIME_CONFTEST)
        (tmp_path / "pytest.ini").write_text("[pytest]\n")
        args = ["-n", "2"] if mode == "xdist" else ["-p", "no:randomly", "-p", "no:xdist"]
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-rA", "-p", "no:cacheprovider", *args,
             "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path),
             str(tmp_path / "test_runtime_escapes.py")],
            # COLUMNS: the short summary's reason is truncated to the terminal's width.
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2]),
                               "COLUMNS": "500"},
            capture_output=True, text=True, timeout=200,
        )  # fmt: skip
        outcome = {
            m.group(2).rsplit("::", 1)[1]: m.group(1)
            for m in re.finditer(r"^(PASSED|FAILED|XFAIL|XPASS|ERROR) (\S+)", run.stdout, re.M)
        }
        _require(
            len(outcome) == 16, f"the subprocess did not report every test: {run.stdout[-3000:]}"
        )
        # Red either way: pytest reports a failed SETUP as ERROR (run=False and a
        # setup-phase xfail are refused before the call), a failed call as FAILED.
        assert outcome == {
            "test_good": "XFAIL",
            "test_v9": "FAILED",
            "test_v10": "FAILED",
            "test_v11": "FAILED",
            "test_v12": "FAILED",
            "test_v13": "FAILED",
            "test_v14": "ERROR",
            "test_v14b": "ERROR",
            "test_v15_setup_phase": "ERROR",
            "test_v16_two_markers": "FAILED",
            "test_v18_seam_in_block": "FAILED",
            "test_g1_seam_error_reraised_by_hand": "FAILED",
            "test_g2_raised_by_hand_first": "FAILED",
            "test_g3_raised_by_hand_in_the_block": "FAILED",
            "test_g4_a_copy_of_a_converted_one": "FAILED",
            "test_xpass_strict_control": "FAILED",
        }, run.stdout[-3000:]
        assert run.returncode == 1, run.returncode
        refused = set(re.findall(r"^FAILED \S+::(\w+) - R4 xfail discipline: ", run.stdout, re.M))
        assert "test_xpass_strict_control" not in refused, run.stdout[-3000:]
        assert re.search(
            r"^FAILED \S+::test_xpass_strict_control - \[XPASS\(strict\)\] xpass control$",
            run.stdout, re.M,
        ), run.stdout[-3000:]  # fmt: skip
        by_hand = "a RequirementUnmet that requirement() did not convert (made by hand)"
        for g in ("test_g1_seam_error_reraised_by_hand", "test_g2_raised_by_hand_first",
                  "test_g3_raised_by_hand_in_the_block", "test_g4_a_copy_of_a_converted_one"):  # fmt: skip
            assert f"{g} - R4 xfail discipline: {by_hand}" in run.stdout, (g, run.stdout[-3000:])

    def test_the_block_checker_refuses_a_seam_a_method_and_a_statement(self) -> None:
        """The verify's round-2 mutant b: a seam called INSIDE the block would have its own
        AssertionError counted as the requirement."""
        check = r4_xfail.requirement_block_violations
        assert check("with requirement():\n    assert seam() == 1\n") == [
            "line 2: call to seam in a requirement"
        ]
        assert check("with requirement():\n    assert d.get('k')\n") == [
            "line 2: call to d.get in a requirement"
        ]
        assert check("with _requirement():\n    x = 1\n    assert x\n") == [
            "line 2: Assign in a requirement block"
        ]
        ok = "with requirement():\n    for x in sorted(xs):\n        assert len(x) == 1, repr(x)\n"
        assert check(ok) == []

    def test_the_forgery_checker_finds_each_spelling(self) -> None:
        """Round 5: g1-g3 (a RequirementUnmet made by hand, under its own name or an
        alias) and f2/f3 (the discipline patched from a test), each by line. A reference
        (a marker's ``raises=``, ``pytest.raises``, ``isinstance``) and a seam's own patch
        are not."""
        find = r4_xfail.forged_or_tampered
        head = "from unit.r4 import r4_xfail\n_RU = r4_xfail.RequirementUnmet\n"
        assert find(head + "raise _RU('x')\n") == ["line 3: _RU called by hand"]
        assert find(head + "raise _RU\n") == ["line 3: _RU raised by hand"]
        assert find(head + "_A = _RU\n_A('x')\n") == ["line 4: _A called by hand"]
        assert find("from unit.r4.r4_xfail import RequirementUnmet as U\nU()\n") == [
            "line 2: U called by hand"
        ]
        assert find("import unit.r4.r4_xfail as m\nm.RequirementUnmet()\n") == [
            "line 2: m.RequirementUnmet called by hand"
        ]
        assert find(head + "monkeypatch.setattr(r4_xfail, 'report_violation', f)\n") == [
            "line 3: setattr on r4_xfail"
        ]
        assert find("import unit.r4.r4_xfail as m\nsetattr(m, 'x', 1)\n") == [
            "line 2: setattr on m"
        ]
        assert find("monkeypatch.setattr(obj, 'R4_PATHS', frozenset())\n") == [
            "line 1: setattr on obj"
        ]
        assert find("monkeypatch.setattr('unit.r4.r4_xfail.report_violation', f)\n") == [
            "line 1: setattr on 'unit.r4.r4_xfail.report_violation'"
        ]
        assert find("monkeypatch.delattr('pytest.xfail.Exception')\n") == [
            "line 1: delattr on 'pytest.xfail.Exception'"
        ]
        assert find(head + "r4_xfail.R4_PATHS = frozenset()\n") == [
            "line 3: r4_xfail.R4_PATHS assigned or deleted"
        ]
        assert find(head + "del r4_xfail.report_violation\n") == [
            "line 3: r4_xfail.report_violation assigned or deleted"
        ]
        assert find("import pytest as pt\npt.xfail.Exception = AssertionError\n") == [
            "line 2: pt.xfail.Exception assigned or deleted"
        ]
        assert find(head + "r4_xfail._CONVERTED.add(e)\n") == [
            "line 3: private name r4_xfail._CONVERTED"
        ]
        assert find("from unit.r4.r4_xfail import _CONVERTED\n") == [
            "line 1: private name _CONVERTED imported"
        ]
        ok = head + (
            "@pytest.mark.xfail(raises=_RU, strict=True)\n"
            "def t(monkeypatch):\n"
            "    with pytest.raises(_RU):\n"
            "        pass\n"
            "    assert isinstance(e, r4_xfail.RequirementUnmet)\n"
            "    monkeypatch.setattr(fetch_mod, 'fetch_determinations', f)\n"
            "    paths = r4_xfail.R4_PATHS\n"
        )
        assert find(ok) == []

    def test_the_imperative_checker_finds_both_spellings(self) -> None:
        find = r4_xfail.imperative_xfails
        assert find("import pytest\n\ndef t():\n    pytest.xfail('x')\n") == [4]
        assert find("from pytest import xfail as xf\n\nxf('y')\n") == [3]
        assert find("import pytest\n\n@pytest.mark.xfail(strict=True)\ndef t():\n    pass\n") == []

    def test_only_an_assertion_inside_the_requirement_block_is_the_expected_failure(
        self,
    ) -> None:
        with pytest.raises(_RequirementUnmet):
            with _requirement():
                assert False, "the requirement"  # noqa: PT015
        # A crash INSIDE the block is not the requirement either: it stays itself. (Bound
        # to a name first: this tests the helper, and is not an R4 requirement block.)
        crash_block = _requirement()
        with pytest.raises(TypeError):
            with crash_block:
                raise TypeError("a crash while checking")
        # A seam's own AssertionError (a fake's "unexpected statement") stays a plain one,
        # which raises=_RequirementUnmet does not admit: it turns the xfail red.
        seam_error = AssertionError("unexpected statement")
        assert not isinstance(seam_error, _RequirementUnmet)
        assert not issubclass(_PreconditionError, AssertionError)
        with pytest.raises(_PreconditionError):
            _require(False, "a broken precondition")

    def test_the_recording_db_refuses_a_read_as_a_precondition(self) -> None:
        with pytest.raises(_PreconditionError, match="nothing here reads"):
            _RecordingDb().fetch_all_dicts("SELECT 1")


# ══ round 4 (tau): the requirement block converts only the test's OWN assert ══════════

# Bound to other names, so the source scan (a diagnostic) does not read these helper
# tests as R4 requirement blocks: they PROBE the block with seams on purpose.
_REQ = r4_xfail.requirement
_UNMET = r4_xfail.RequirementUnmet


def _converted(message: str = "x") -> BaseException:
    """A RequirementUnmet as the block converts it: the only kind the hook accepts."""
    with pytest.raises(_UNMET) as info:
        with _REQ():
            assert False, message  # noqa: PT015
    return info.value


def _seam() -> Any:
    """A seam's own guard, as the scorer fake's "unexpected statement" raises it."""
    raise AssertionError("unexpected statement")


class _Probe:
    """Every dunder and property the verify smuggled a seam through."""

    @property
    def v(self) -> Any:
        return _seam()

    def __len__(self) -> int:
        _seam()
        return 1

    def __eq__(self, other: object) -> bool:
        return bool(_seam())

    __hash__ = None  # type: ignore[assignment]

    def __contains__(self, other: object) -> bool:
        return bool(_seam())

    def __str__(self) -> str:
        return str(_seam())


def _s0_direct() -> None:
    with _REQ():
        assert _seam() is not None


def _s1_comprehension() -> None:
    with _REQ():
        assert all(x for x in [_seam()])


def _s2_fstring() -> None:
    with _REQ():
        assert f"{_seam()}"


def _s3_lambda() -> None:
    with _REQ():
        assert (lambda: _seam())() is not None


def _s4_walrus() -> None:
    with _REQ():
        assert (_w := _seam()) is not None


def _s5_nested_def() -> None:
    def inner() -> Any:
        return _seam()

    with _REQ():
        assert inner() is not None


def _s7_property() -> None:
    lazy = _Probe()
    with _REQ():
        assert lazy.v is not None


def _s8_lazy_genexpr() -> None:
    gen = (_seam() for _ in range(1))
    with _REQ():
        assert list(gen)


def _s9_sorted_key() -> None:
    with _REQ():
        assert sorted([1], key=lambda _x: _seam())


def _s10_len_dunder() -> None:
    sized = _Probe()
    with _REQ():
        assert len(sized) == 1


def _s11_prebound() -> None:
    block = _REQ()
    with block:
        _seam()


def _s12_aliased() -> None:
    alias = _REQ
    with alias():
        _seam()


def _s13_with_item() -> None:
    import contextlib

    with _REQ(), contextlib.nullcontext(_seam()):
        pass


def _s14_exitstack() -> None:
    """Entered through ExitStack, the block's frame is contextlib's: even the test's own
    assert is not converted (fail-closed)."""
    import contextlib

    with contextlib.ExitStack() as stack:
        stack.enter_context(_REQ())
        assert False, "the requirement, but entered through ExitStack"  # noqa: PT015


def _s15_eq_dunder() -> None:
    eq = _Probe()
    with _REQ():
        assert eq == 1


def _s16_contains_dunder() -> None:
    box = _Probe()
    with _REQ():
        assert 1 in box


def _s17_for_over_genexpr() -> None:
    gen = (_seam() for _ in range(1))
    with _REQ():
        for x in gen:
            assert x is not None


def _s18_str_in_message() -> None:
    s = _Probe()
    with _REQ():
        assert False, str(s)  # noqa: PT015


_SMUGGLED = [_s0_direct, _s1_comprehension, _s2_fstring, _s3_lambda, _s4_walrus,
             _s5_nested_def, _s7_property, _s8_lazy_genexpr, _s9_sorted_key, _s10_len_dunder,
             _s11_prebound, _s12_aliased, _s13_with_item, _s14_exitstack, _s15_eq_dunder,
             _s16_contains_dunder, _s17_for_over_genexpr, _s18_str_in_message]  # fmt: skip


class TestTheRequirementConvertsOnlyTheTestsOwnAssert:
    """The verify's smuggle shapes (S6, a method on a builtin's result, raises no
    AssertionError and is not a seam). Each propagates a PLAIN AssertionError, which
    ``raises=RequirementUnmet`` does not admit: the xfail goes red."""

    @pytest.mark.parametrize("shape", _SMUGGLED, ids=[f.__name__[1:] for f in _SMUGGLED])
    def test_a_seam_error_in_the_block_is_never_the_requirement(self, shape: Any) -> None:
        with pytest.raises(AssertionError) as info:
            shape()
        assert not isinstance(info.value, _UNMET), type(info.value)

    def test_control_the_tests_own_assert_is_the_requirement(self) -> None:
        with pytest.raises(_UNMET, match="the requirement"):
            with _REQ():
                assert False, "the requirement"  # noqa: PT015

    def test_control_a_pre_bound_block_still_converts_its_own_assert(self) -> None:
        block = _REQ()
        with pytest.raises(_UNMET):
            with block:
                assert False, "the requirement"  # noqa: PT015

    def test_control_a_block_that_passes_raises_nothing(self) -> None:
        with _REQ():
            assert True


class TestTheRuntimeReportCheck:
    """``report_violation`` branch by branch, on hand-built reports. Pytest's own skipping
    plugin only sets ``wasxfail`` when the exception matches the marker's ``raises``, so
    some branches are unreachable end to end today; each is still pinned here, so the
    check does not silently rest on the plugin (round 4's mutation sweep)."""

    GOOD = pytest.mark.xfail(raises=_UNMET, strict=True, reason="r").mark

    @staticmethod
    def _call(exc: BaseException | None) -> Any:
        if exc is None:
            return SimpleNamespace(excinfo=None)
        try:
            raise exc
        except BaseException as raised:  # noqa: BLE001 - captured, as pytest does
            return SimpleNamespace(excinfo=pytest.ExceptionInfo.from_exception(raised))

    @staticmethod
    def _item(*marks: Any) -> Any:
        return SimpleNamespace(iter_markers=lambda name: iter(marks if name == "xfail" else ()))

    def test_the_one_accepted_report(self) -> None:
        verdict = r4_xfail.report_violation(
            self._item(self.GOOD), self._call(_converted()), SimpleNamespace(when="call")
        )
        assert verdict is None

    @pytest.mark.parametrize("when", ["setup", "teardown"])
    def test_any_other_phase_is_refused(self, when: str) -> None:
        verdict = r4_xfail.report_violation(
            self._item(self.GOOD), self._call(_converted()), SimpleNamespace(when=when)
        )
        assert verdict == f"an xfail in the {when} phase"

    @pytest.mark.parametrize("exc", [None, pytest.xfail.Exception("imperative")],
                             ids=["no-exception", "imperative-xfail"])  # fmt: skip
    def test_no_raised_requirement_is_refused(self, exc: Any) -> None:
        verdict = r4_xfail.report_violation(
            self._item(self.GOOD), self._call(exc), SimpleNamespace(when="call")
        )
        assert verdict is not None and "not a raised requirement" in verdict

    def test_a_requirement_made_by_hand_is_refused(self) -> None:
        """Round 5 (the verify's g1, g2): a RequirementUnmet the block did not convert. A
        copy of a converted one is a new instance, so it is refused too."""
        converted = _converted()
        forged = copy.copy(converted)
        _require(type(forged) is _UNMET and forged is not converted, "no new instance")
        verdict = r4_xfail.report_violation(
            self._item(self.GOOD), self._call(forged), SimpleNamespace(when="call")
        )
        assert verdict == "a RequirementUnmet that requirement() did not convert (made by hand)"

    def test_a_plain_assertion_error_is_refused(self) -> None:
        verdict = r4_xfail.report_violation(
            self._item(self.GOOD), self._call(AssertionError("seam")), SimpleNamespace(when="call")
        )
        assert verdict == "an xfail on AssertionError, not RequirementUnmet"

    @pytest.mark.parametrize("n", [0, 2])
    def test_other_than_one_marker_is_refused(self, n: int) -> None:
        verdict = r4_xfail.report_violation(
            self._item(*[self.GOOD] * n), self._call(_converted()), SimpleNamespace(when="call")
        )
        assert verdict == f"{n} xfail markers"

    def test_a_malformed_marker_is_refused(self) -> None:
        run_false = pytest.mark.xfail(raises=_UNMET, strict=True, run=False).mark
        verdict = r4_xfail.report_violation(
            self._item(run_false), self._call(_converted()), SimpleNamespace(when="call")
        )
        assert verdict == "keyword(s) ['run']"
