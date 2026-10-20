"""Real PostgreSQL for ``nfl_prop_market_terms`` (migration 075), each test in its OWN SCHEMA.

The unit tests pin the upsert's SQL text; only a server can show what ON CONFLICT actually
does with it. So ``capture_once`` is driven here with the REAL ``write_terms`` against a
fresh schema holding a table built from 075's own DDL constant (not a copy of it), and the
rows are read back. ``write_snapshots`` / ``write_unresolved`` are replaced by sinks: their
tables are not in the schema, and they are not what is under test.

The market bodies are constructed (no NFL prop bytes have been captured yet); the rules
strings are short stand-ins, and only their identity matters to the table.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
import types
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.nfl_props.series import load_series
from sibyl.domains.nfl_props.store import rules_sha256

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_migration_075():
    """075's module, for its DDL constant. The test venv may lack alembic (the migration
    imports ``op`` at module scope and never calls it at import), so a stub stands in only
    while the module loads, and only when the real package is absent."""
    stubbed = False
    try:
        import alembic  # noqa: F401
    except ImportError:
        stub = types.ModuleType("alembic")
        stub.op = MagicMock()  # type: ignore[attr-defined]
        sys.modules["alembic"] = stub
        stubbed = True
    try:
        return _load(
            "_m075_itest", ROOT / "migrations" / "versions" / "075_nfl_prop_market_terms.py"
        )
    finally:
        if stubbed:
            sys.modules.pop("alembic", None)


cap = _load("_capture_terms_itest", ROOT / "scripts" / "capture_nfl_prop_ladders.py")
m075 = _load_migration_075()

T1 = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
EV = "KXNFLPASSYDS-26SEP10SFLAR"
RP = "If Brock Purdy records 350+ passing yards, then the market resolves to Yes."
RS = "Stats are official as provided by the league."


@contextlib.contextmanager
def _isolated_db(monkeypatch):
    """A fresh schema with 075's table; PGOPTIONS points the capture's pool at it. Each
    cleanup step runs in its own try, and a cleanup failure is re-raised (a leak is loud)."""
    from sibyl.db import SibylDatabase

    base = inst = schema = None
    try:
        try:
            base = SibylDatabase.from_env()
            base.fetch_one("SELECT 1")
        except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
            pytest.skip(f"devdb unavailable: {exc}")
        name = f"terms_itest_{uuid.uuid4().hex[:12]}"
        base.execute(f"CREATE SCHEMA {name}")
        schema = name
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
        inst = SibylDatabase.from_env()
        assert inst.fetch_one("SELECT current_schema()")[0] == schema
        inst.execute(m075.NFL_PROP_MARKET_TERMS_DDL)
        yield inst
    finally:
        errors: list[BaseException] = []
        if inst is not None:
            try:
                inst.close()
            except Exception as exc:  # noqa: BLE001 — collected, re-raised below
                errors.append(exc)
        if schema is not None:
            try:
                base.execute(f"DROP SCHEMA {schema} CASCADE")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if base is not None:
            try:
                base.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            raise RuntimeError(f"isolated-db teardown failed: {errors!r}") from errors[0]


def _market(rp=RP, rs=RS) -> dict:
    return {
        "ticker": T1,
        "event_ticker": EV,
        "status": "active",
        "yes_bid": 8,
        "yes_ask": 9,
        "yes_bid_size": 20,
        "yes_ask_size": 500,
        "last_price": 8,
        "volume": 10,
        "open_interest": 9,
        "strike_type": "greater",
        "floor_strike": 349.5,
        "rules_primary": rp,
        "rules_secondary": rs,
    }


def _run(monkeypatch, db, market: dict, read_at: datetime):
    monkeypatch.setattr(cap, "write_snapshots", lambda d, rows: len(rows))
    monkeypatch.setattr(cap, "write_unresolved", lambda d, *a: None)
    client = MagicMock()
    client.get_markets = AsyncMock(
        side_effect=lambda *, series_ticker, status=None, **kw: (
            [dict(market)] if series_ticker == "KXNFLPASSYDS" else []
        )
    )
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834"
    return asyncio.run(
        cap.capture_once(
            client,
            db,
            series=load_series(),
            season=2026,
            now=read_at,
            resolver=resolver,
            clock=lambda: read_at,
        )
    )


def _rows(db):
    return db.fetch_all_dicts(
        "SELECT ticker, event_ticker, rules_primary, rules_secondary, rules_sha256, "
        "observed_at, last_seen_at FROM nfl_prop_market_terms ORDER BY observed_at"
    )


T0 = datetime(2026, 9, 8, 15, 7, 31, tzinfo=UTC)
T1_AT = datetime(2026, 9, 8, 16, 7, 33, tzinfo=UTC)


def test_the_same_text_twice_is_one_row_last_seen_advanced_observed_kept(monkeypatch):
    with _isolated_db(monkeypatch) as db:
        assert _run(monkeypatch, db, _market(), T0).terms_written == 1
        assert _run(monkeypatch, db, _market(), T1_AT).terms_written == 1
        (row,) = _rows(db)
        assert (row["ticker"], row["event_ticker"]) == (T1, EV)
        assert (row["rules_primary"], row["rules_secondary"]) == (RP, RS)
        assert row["rules_sha256"] == rules_sha256(RP, RS)
        assert (row["observed_at"], row["last_seen_at"]) == (T0, T1_AT)
        # a late-arriving OLDER read never moves last_seen_at backwards (GREATEST)
        _run(monkeypatch, db, _market(), T0)
        (row,) = _rows(db)
        assert (row["observed_at"], row["last_seen_at"]) == (T0, T1_AT)


def test_a_changed_text_is_a_second_row_and_the_first_is_untouched(monkeypatch):
    with _isolated_db(monkeypatch) as db:
        _run(monkeypatch, db, _market(), T0)
        _run(monkeypatch, db, _market(rs=RS + " Amended."), T1_AT)
        first, second = _rows(db)
        assert (first["rules_secondary"], first["observed_at"], first["last_seen_at"]) == (
            RS,
            T0,
            T0,
        )
        assert (second["rules_secondary"], second["observed_at"]) == (RS + " Amended.", T1_AT)
        assert first["rules_primary"] == second["rules_primary"] == RP


def test_null_and_empty_are_distinct_versions_and_stored_as_sent(monkeypatch):
    with _isolated_db(monkeypatch) as db:
        _run(monkeypatch, db, _market(rs=None), T0)
        _run(monkeypatch, db, _market(rs=""), T1_AT)
        first, second = _rows(db)
        assert first["rules_secondary"] is None and second["rules_secondary"] == ""
