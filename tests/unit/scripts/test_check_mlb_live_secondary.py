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
    def __init__(self, rows, one=None):
        self._rows = rows
        self._one = one  # for fetch_one_dict (nhl game_start lookup)

    def fetch_all_dicts(self, _sql, _params):
        return self._rows

    def fetch_one_dict(self, _sql, _params):
        return self._one


_TS = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)


def _row(mkt, side, side_known):
    return {
        "event_ticker": "KXMLBGAME-26JUL201410LAAMIN",
        "contract_id": "KXMLBGAME-26JUL201410LAAMIN-LAA",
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

    def test_contract_id_is_sixth_element(self):
        # the NHL resolver reads contract_id (the bare event_ticker can't parse)
        mod = _load_module()
        rows = mod._fetch_settled_rows_with_market(_FakeDb([_row(60, "yes", True)]), "mlb", "m", 1)
        assert rows[0][5] == "KXMLBGAME-26JUL201410LAAMIN-LAA"


def _select_output_keys(sql: str) -> set[str]:
    """The result-dict keys a SELECT actually produces (alias-aware).

    ``predicted_prob AS p`` yields ``p`` (what the row-dict carries), a bare
    ``contract_id`` yields ``contract_id``. Case-insensitive FROM split so a
    reformatted query can't dodge the pin.
    """
    import re

    select_part = re.split(r"\bFROM\b", sql, maxsplit=1, flags=re.IGNORECASE)[0]
    select_part = re.sub(r"^\s*SELECT\s+", "", select_part.strip(), flags=re.IGNORECASE)
    keys: set[str] = set()
    for col in select_part.split(","):
        col = col.strip()
        if not col:
            continue
        m = re.search(r"\bAS\s+(\w+)\s*$", col, flags=re.IGNORECASE)
        keys.add(m.group(1) if m else col.split(".")[-1].strip())
    return keys


class _SchemaStrictDb(_FakeDb):
    """FakeDb that returns ONLY the keys the issued SELECT actually produces.

    Regression class for the 2026-07-18 look-1 outage (KeyError:
    'contract_id'): the plain fakes return prefabricated dicts carrying every
    key regardless of the SQL, so a SELECT that omits a column the row-loop
    reads passes unit tests and explodes only in prod. This fake mimics the
    real driver — the row dict contains exactly the SELECT's output columns
    (aliases applied) — so row consumption itself becomes the schema pin.
    """

    def fetch_all_dicts(self, sql, _params):
        keys = _select_output_keys(sql)
        return [{k: v for k, v in r.items() if k in keys} for r in self._rows]


class TestSqlSelectsWhatCodeReads:
    """Run each fetcher against schema-strict rows: if its SELECT omits any
    key its row-loop reads, the fetcher itself raises KeyError right here —
    the exact prod failure mode, now reproduced in-unit."""

    def test_market_fetcher_consumes_only_selected_columns(self):
        mod = _load_module()
        db = _SchemaStrictDb([_row(60, "yes", True)])
        rows = mod._fetch_settled_rows_with_market(db, "mlb", "m", 1)
        assert rows[0][4] == 0.6  # market conversion still works under strict schema
        assert rows[0][5] == "KXMLBGAME-26JUL201410LAAMIN-LAA"  # the outage column

    def test_plain_fetcher_consumes_only_selected_columns(self):
        mod = _load_module()
        db = _SchemaStrictDb([_row(60, "yes", True)])
        rows = mod._fetch_settled_rows(db, "mlb", "m", 1)
        assert rows[0][5] == "KXMLBGAME-26JUL201410LAAMIN-LAA"

    def test_strict_db_reproduces_the_outage_on_a_dropped_column(self):
        """Meta-pin: prove the strict fake actually catches the drift class —
        a SELECT without contract_id must raise KeyError, as prod did."""
        import pytest

        mod = _load_module()

        class _RegressedDb(_SchemaStrictDb):
            def fetch_all_dicts(self, sql, _params):
                # Simulate the pre-fix SELECT (contract_id omitted).
                return super().fetch_all_dicts(sql.replace(", contract_id ", " "), _params)

        with pytest.raises(KeyError, match="contract_id"):
            mod._fetch_settled_rows_with_market(
                _RegressedDb([_row(60, "yes", True)]), "mlb", "m", 1
            )


class TestDomainResolverDispatch:
    """`_game_start_resolver` picks the NHL DB-backed resolver for nhl and the
    MLB default (None) otherwise; `_reduce` threads it into the reduction."""

    def test_mlb_uses_default_resolver(self):
        mod = _load_module()
        assert mod._game_start_resolver(_FakeDb([]), "mlb") is None

    def test_nhl_builds_db_backed_resolver(self):
        mod = _load_module()
        gs = datetime(2026, 10, 7, 23, 10, tzinfo=UTC)
        db = _FakeDb([], one={"game_start_utc": gs})
        resolver = mod._game_start_resolver(db, "nhl")
        assert resolver is not None
        # resolves from the FULL contract_id (away=TOR home=MTL), not event_ticker
        assert resolver("KXNHLGAME-26OCT07TORMTL", "KXNHLGAME-26OCT07TORMTL-TOR") == gs

    def test_reduce_none_resolver_is_mlb_default(self):
        mod = _load_module()
        raw = [("KXMLBGAME-26JUL121410LAAMIN", 0.6, True, datetime(2026, 7, 12, 12, 0, tzinfo=UTC))]
        events, _, _ = mod._reduce(raw, None)
        assert len(events) == 1  # MLB ticker parsed by the default

    def test_reduce_nhl_resolver_uses_contract_id(self):
        mod = _load_module()
        gs = datetime(2026, 10, 7, 23, 10, tzinfo=UTC)
        db = _FakeDb([], one={"game_start_utc": gs})
        resolver = mod._game_start_resolver(db, "nhl")
        raw = [
            (
                "KXNHLGAME-26OCT07TORMTL",
                0.6,
                True,
                datetime(2026, 10, 7, 20, 0, tzinfo=UTC),  # pre-game
                0.55,
                "KXNHLGAME-26OCT07TORMTL-TOR",
            )
        ]
        events, n_nf, n_unp = mod._reduce(raw, resolver)
        assert len(events) == 1 and n_nf == 0 and n_unp == 0
        assert events[0].game_start == gs
