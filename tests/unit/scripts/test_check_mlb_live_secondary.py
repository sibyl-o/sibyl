"""Unit tests for scripts/check_mlb_live_secondary.py — the market-side
P(YES) conversion (ADR-025 look-1 amendment, operator sign-off 2026-07-15).

The conversion is the only side-aware arithmetic on the market-baseline path:
'yes' rows -> price/100, 'no' rows -> (100-price)/100, anything unusable -> None
(counted by the evaluator as n_no_market, never guessed).
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_mlb_live_secondary.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_mlb_live_secondary", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDb:
    def __init__(self, rows):
        self._rows = rows

    def fetch_all_dicts(self, _sql, _params):
        return self._rows


_TS = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)


def _row(mkt, side, side_known):
    return {
        "event_ticker": "KXMLBGAME-26JUL201410LAAMIN",
        "p": 0.7,
        "y": True,
        "predicted_at": _TS,
        "mkt": mkt,
        "side": side,
        "side_known": side_known,
    }


class TestMarketSideConversion:
    def test_yes_side_is_price_over_100(self):
        mod = _load_module()
        rows = mod._fetch_settled_rows_with_market(_FakeDb([_row(60, "yes", True)]), "mlb", "m", 1)
        assert rows[0][4] == 0.6

    def test_no_side_is_complement(self):
        mod = _load_module()
        rows = mod._fetch_settled_rows_with_market(_FakeDb([_row(40, "no", True)]), "mlb", "m", 1)
        assert rows[0][4] == 0.6

    def test_side_known_false_yields_none(self):
        mod = _load_module()
        rows = mod._fetch_settled_rows_with_market(_FakeDb([_row(60, "yes", False)]), "mlb", "m", 1)
        assert rows[0][4] is None

    def test_null_price_or_unknown_side_yields_none(self):
        mod = _load_module()
        db = _FakeDb([_row(None, "yes", True), _row(60, None, True), _row(60, "weird", True)])
        rows = mod._fetch_settled_rows_with_market(db, "mlb", "m", 1)
        assert [r[4] for r in rows] == [None, None, None]

    def test_uppercase_side_is_normalized(self):
        mod = _load_module()
        rows = mod._fetch_settled_rows_with_market(_FakeDb([_row(60, "YES", True)]), "mlb", "m", 1)
        assert rows[0][4] == 0.6
