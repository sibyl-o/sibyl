"""``DeterminationStore(table=...)`` (#2676, PM ruling B): the 20-series research capture
writes to its own table, so every existing reader of ``venue_determination`` stays
byte-identical.

Pinned here: the allowlist (exactly two names, anything else refused at construction), the
default (``venue_determination``, with every SQL statement the module holds unchanged from
the PR's parent head, byte for byte), the routing of the two statements a capture reaches
(the INSERT and ``finalized_capture_timing``'s read), and the name's blast radius (which
files under ``src/``, ``scripts/`` and ``tools/`` may name the research table at all).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

import sibyl.reality.determination_store as store_mod
from sibyl.reality.determination_store import DeterminationStore, finalized_capture_timing
from sibyl.reality.kalshi_determination import VenueDetermination

REPO = Path(__file__).resolve().parents[3]
RESEARCH = "weather_research_determination"
VENUE = "venue_determination"

#: sha256 of every module-level SQL string constant, rendered at 007344ca2 (the head this
#: fold sits on). The default path must emit exactly these bytes.
_HEAD_SQL_SHA256 = {
    "_CONFIRMED_SQL": "6dcd780aac973b47b11e096dca04f2e729f31d32767a9efaefa1f90740038bfe",
    "_DETERMINED_SQL": "d9b4963cc7b30c00e0de9846f77b6b6cbe1094655a0293b5820fff521589aab7",
    "_FINALIZED_CAPTURE_TIMING": "fe1917bd84de602aa0c8b59b0225ba23e76d3d3448dd319152ca1b992b01044f",
    "_FINALIZED_DUE_FOR_REASK": "0dc40638f040723bee9647ca6a24af25468450b55d9ebad77967d476e0969fcd",
    "_FINALIZED_SQL": "bd47eb73f3cc035a2f3c37f2f77b21f970a88c6f8a6f8d0a46e5ce77cf93d32c",
    "_FINAL_ROW_SQL": "29014e294978ffcfb846a8a0dc6e1405348f2d83255a694c4464e442945a2b9e",
    "_FIRST_FINALIZED_AT": "0c7a19dae3b45593ffbaa6847cef24fdc29434a280e9ca427a3238f39126088b",
    "_FIRST_FINALIZED_SQL": "07e0fce38063deeddea72d8cfa08e1c3d14b333f64fce4fd5f9b1e565ede2a6b",
    "_INSERT": "8557b971d81c5441380c1657ba1ba4a0830b8f05bea700f160f87923fd127f09",
    "_OUTSTANDING_REVIEW_START_SQL": "cd36f033623fdf85864ccfda6d69456a39a30fd4dc23458a070d00071458cf6c",
    "_OUTSTANDING_REVIEW_TIMING": "7df2fe0b9100d8da8d4e8eb0ef6f12afd029f978868f48ff1ea419aa51d3d6eb",
    "_REVIEW_DUE_FOR_REASK": "09b684fa6fe50f1ac169c578aeb40f699221ed134a089a46d61029116ce0902f",
    "_REVIEW_ROW_SQL": "b27a6347c3c7a1350b83539b5911a1de1ed131c8b3449b5a7a3332ce698a7345",
    "_REVIEW_SQL": "ee972f14259c682ade71715cfbe1dd6b7717d3de0b9c6dd46e8d941242acc726",
    "_UNCAPTURED_SETTLED": "3650069312f825c20cc66b088b231746e5db1a3a631798c37e0bc02f2b78a8e5",
    "_USABLE_SQL": "97bde0d6945090e5faa0d8c0bdfea0822d5885f0eac8b2cfae0d5780a00890dc",
    "_VERDICTS_FOR_TICKERS": "4989468101e4e4cf014dba669938e00244d0e152d78513e6cb640e14e8bb7c21",
    "_VERDICTS_FOR_TICKERS_AS_OF": "a9f59e18c377062d85eb460e72cc761f98ece3dcb7fe96d9b969c357744747c7",
}

#: The two statements a capture reaches, verbatim at 007344ca2.
_HEAD_INSERT = (
    "\nINSERT INTO venue_determination (\n    determination_id, venue_ticker, venue_result, "
    "venue_status,\n    venue_expiration_value,\n    fetched_at, http_status, fetch_error, "
    "source_url,\n    venue, requested_ticker, domain, attachment,\n    venue_settlement_value, "
    "venue_rules_primary\n) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)\n"
)
_HEAD_TIMING = (
    "\nSELECT d.requested_ticker AS ticker,\n       min(d.fetched_at) FILTER (WHERE \n"
    "    d.fetch_error IS NULL\n    AND d.attachment = 'confirmed'\n"
    "    AND d.venue_result IS NOT NULL\n    AND d.venue_result <> ''\n"
    " AND lower(d.venue_status) = 'finalized')\n           AS first_finalized_at,\n"
    "       max(d.fetched_at) AS last_capture_at\n  FROM venue_determination d\n"
    " WHERE d.requested_ticker = ANY(%s)\n   AND d.domain = %s\n GROUP BY d.requested_ticker\n"
    "HAVING min(d.fetched_at) FILTER (WHERE \n    d.fetch_error IS NULL\n"
    "    AND d.attachment = 'confirmed'\n    AND d.venue_result IS NOT NULL\n"
    "    AND d.venue_result <> ''\n AND lower(d.venue_status) = 'finalized') IS NOT NULL\n"
)


class _RecordingDb:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, query, params=None):
        self.sql.append(query)

    def fetch_all_dicts(self, query, params=None):
        self.sql.append(query)
        return []


def _det(ticker: str = "KXHIGHNY-26OCT21-T75") -> VenueDetermination:
    return VenueDetermination(
        requested_ticker=ticker,
        venue_ticker=ticker,
        venue_result="no",
        venue_status="finalized",
        fetched_at=datetime(2026, 10, 22, 12, 0, tzinfo=UTC),
        http_status=200,
        fetch_error=None,
        source_url="https://example.invalid",
    )


# ------------------------------------------------------------------- (4) the allowlist


def test_the_allowlist_is_exactly_the_two_tables():
    assert store_mod.DETERMINATION_TABLES == frozenset({VENUE, RESEARCH})


@pytest.mark.parametrize("table", [VENUE, RESEARCH])
def test_each_allowlisted_table_constructs(table):
    assert DeterminationStore(_RecordingDb(), table=table).table == table


@pytest.mark.parametrize(
    "bad",
    [
        "venue_determination; drop",
        "",
        "Venue_Determination",
        "WEATHER_RESEARCH_DETERMINATION",
        "venue_determination ",
        " weather_research_determination",
        '"venue_determination"',
        "public.venue_determination",
        "alpha_event_ledger",
        None,
        b"venue_determination",
    ],
)
def test_any_other_table_is_refused_at_construction(bad):
    with pytest.raises(ValueError):
        DeterminationStore(_RecordingDb(), table=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        finalized_capture_timing(["KXHIGHNY-26OCT21-T75"], domain="weather",
                                 db=_RecordingDb(), table=bad)  # type: ignore[arg-type]  # fmt: skip


# --------------------------------------------- (3) the default is byte-identical to head


def test_the_default_table_is_venue_determination():
    assert DeterminationStore(_RecordingDb()).table == "venue_determination"


@pytest.mark.parametrize("name", sorted(_HEAD_SQL_SHA256))
def test_every_module_sql_constant_is_unchanged_from_head(name):
    value = getattr(store_mod, name)
    assert hashlib.sha256(value.encode()).hexdigest() == _HEAD_SQL_SHA256[name], name


def test_the_default_store_emits_heads_insert_verbatim():
    db = _RecordingDb()
    assert DeterminationStore(db).record(_det(), domain="weather")
    assert db.sql == [_HEAD_INSERT]
    assert db.sql[0] is store_mod._INSERT  # the same object every existing pin compares to


def test_the_default_timing_read_emits_heads_select_verbatim():
    db = _RecordingDb()
    assert finalized_capture_timing(["KXHIGHNY-26OCT21-T75"], domain="weather", db=db) == {}
    assert db.sql == [_HEAD_TIMING]


# ---------------------------------------------------- routing of the research table


def test_the_research_store_inserts_only_into_the_research_table():
    db = _RecordingDb()
    assert DeterminationStore(db, table=RESEARCH).record(_det(), domain="weather")
    (sql,) = db.sql
    assert "INSERT INTO weather_research_determination (" in sql
    assert VENUE not in sql
    # the same statement otherwise: only the table name differs
    assert sql == _HEAD_INSERT.replace(VENUE, RESEARCH, 1)


def test_the_research_timing_read_reads_only_the_research_table():
    db = _RecordingDb()
    assert finalized_capture_timing(["T"], domain="weather", db=db, table=RESEARCH) == {}
    (sql,) = db.sql
    assert "FROM weather_research_determination d" in sql
    assert VENUE not in sql
    assert sql == _HEAD_TIMING.replace(VENUE, RESEARCH, 1)


# ----------------------------------------------------------- (2) the name's blast radius

_ALLOWED_NAMERS = {
    "src/sibyl/reality/determination_store.py",
    "src/sibyl/research/weather_v4/determinations.py",
    "scripts/weather_v4_capture_determinations.py",
    # a read-only X-of-N reader (#2761): its one SELECT runs inside BEGIN READ ONLY ...
    # ROLLBACK under default_transaction_read_only=on; it never writes the table
    "scripts/hunt/wx_venue_cli_xofn.py",
}


def _namers() -> set[str]:
    found: set[str] = set()
    for top in ("src", "scripts", "tools"):
        for path in (REPO / top).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            try:
                text = path.read_bytes().decode("utf-8", errors="ignore")
            except OSError:
                continue
            if RESEARCH in text:
                found.add(path.relative_to(REPO).as_posix())
    return found


def _allowed(rel: str) -> bool:
    if rel in _ALLOWED_NAMERS:
        return True
    p = Path(rel)
    # session 26's hunt SQL (empty today): scripts/hunt/sql/*.sql, that directory only
    return p.parent.as_posix() == "scripts/hunt/sql" and p.suffix == ".sql"


def test_only_the_capture_the_store_and_hunt_sql_name_the_research_table():
    namers = _namers()
    assert "src/sibyl/reality/determination_store.py" in namers, "the scan is not looking"
    assert sorted(n for n in namers if not _allowed(n)) == []


def test_the_store_names_the_research_table_only_in_its_allowlist():
    text = (REPO / "src/sibyl/reality/determination_store.py").read_text()
    assert text.count(RESEARCH) == 1
    (line,) = [ln for ln in text.splitlines() if RESEARCH in ln]
    assert "DETERMINATION_TABLES" in line or line.strip().startswith(f'"{RESEARCH}"')


def test_the_reask_and_reader_helpers_take_no_table():
    """Ruling B keeps every ledger-keyed and reader query venue-only: none of them can be
    pointed at the research table, because none of them accepts one."""
    import inspect

    for fn in (
        store_mod.uncaptured_settled_tickers,
        store_mod.finalized_due_for_reask,
        store_mod.review_due_for_reask,
        store_mod.outstanding_review_timing,
        store_mod.first_finalized_at,
        store_mod.venue_verdicts,
    ):
        assert "table" not in inspect.signature(fn).parameters, fn.__name__
