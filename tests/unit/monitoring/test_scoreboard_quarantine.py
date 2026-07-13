"""migration-052 quarantine: scoreboard reads exclude flagged rows; the MLB
lookahead classifier flags predicted_at>=game_start and keeps genuine forecasts."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from sibyl.monitoring import scoreboard


def test_all_ledger_selects_exclude_quarantined():
    # Every row-scoring read of alpha_event_ledger must honor the quarantine flag,
    # or a flagged contaminated row would still poison the scoreboard.
    clause = "NOT COALESCE(quarantined, FALSE)"
    for name in (
        "_LEDGER_SELECT",
        "_DISTINCT_BINARY_KEYS_SELECT",
        "_SCALAR_LEDGER_SELECT",
        "_CRPS_LEDGER_SELECT",
    ):
        sql = getattr(scoreboard, name)
        assert clause in sql, f"{name} does not exclude quarantined rows"


def _load_quarantine_script():
    path = Path(__file__).resolve().parents[3] / "scripts" / "quarantine_mlb_lookahead_rows.py"
    spec = importlib.util.spec_from_file_location("_quarantine_script", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def test_classify_splits_lookahead_pregame_unparseable():
    mod = _load_quarantine_script()
    # KXMLBGAME-26JUL121410... = 2026-07-12 14:10 ET = 18:10 UTC start
    t = "KXMLBGAME-26JUL121410LAAMIN"
    rows = [
        {
            "prediction_id": "p1",
            "event_ticker": t,
            "contract_id": t,
            "predicted_at": _utc(2026, 7, 12, 12, 0),
        },  # pre-game
        {
            "prediction_id": "p2",
            "event_ticker": t,
            "contract_id": t,
            "predicted_at": _utc(2026, 7, 12, 19, 0),
        },  # lookahead
        {
            "prediction_id": "p3",
            "event_ticker": "KXMLBGAME-26JUN302140SFAZ",
            "contract_id": "x",
            "predicted_at": _utc(2026, 7, 12, 12, 0),
        },  # Jun-30 game predicted Jul-12 = lookahead
        {
            "prediction_id": "p4",
            "event_ticker": "GARBAGE",
            "contract_id": "GARBAGE",
            "predicted_at": _utc(2026, 7, 12, 12, 0),
        },  # unparseable
    ]
    to_quarantine, n_pregame, n_unparseable = mod.classify(rows)
    assert set(to_quarantine) == {"p2", "p3"}
    assert n_pregame == 1  # p1
    assert n_unparseable == 1  # p4


def test_classify_falls_back_to_contract_id_when_no_event_ticker():
    mod = _load_quarantine_script()
    t = "KXMLBGAME-26JUL121410LAAMIN"
    rows = [
        {
            "prediction_id": "p1",
            "event_ticker": None,
            "contract_id": t,
            "predicted_at": _utc(2026, 7, 12, 19, 0),
        },
    ]
    to_quarantine, _, n_unparseable = mod.classify(rows)
    assert to_quarantine == ["p1"] and n_unparseable == 0
