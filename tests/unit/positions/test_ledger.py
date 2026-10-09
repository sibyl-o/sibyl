"""Unit tests for PositionsLedger — the unified position truth source."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.ledger import (
    VALID_BROKERS,
    VALID_SIDES,
    Position,
    PositionsLedger,
)


def _row(
    *,
    id: int = 1,
    domain: str = "equities",
    account: str = "paper:equities",
    broker: str = "paper",
    contract_id: str = "AAPL",
    side: str = "BUY",
    local_qty: int = 10,
    local_basis_cents: int = 18500,
    local_source: str = "paper_equities.py",
    broker_qty: int | None = None,
    broker_basis_cents: int | None = None,
    broker_reconciled_ts: datetime | None = None,
    drift_qty: int = 0,
    drift_cents: int = 0,
    version: int = 0,
    extras: dict | None = None,
) -> tuple:
    """Build a SELECT row tuple matching the order of ``ledger._COLUMNS``."""
    ts = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
    return (
        id,
        domain,
        account,
        broker,
        contract_id,
        side,
        local_qty,
        local_basis_cents,
        ts,
        local_source,
        broker_qty,
        broker_basis_cents,
        broker_reconciled_ts,
        drift_qty,
        drift_cents,
        version,
        extras if extras is not None else {},
        ts,
    )


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    return db, cur


@pytest.fixture
def ledger(fake_db, monkeypatch):
    db, _cur = fake_db
    monkeypatch.setattr("sibyl.positions.ledger.get_db", lambda: db)
    return PositionsLedger()


# ── Position dataclass ─────────────────────────────────────────────────


class TestPositionDataclass:
    def test_from_row_dict_extras(self) -> None:
        row = _row(extras={"alpaca_asset_id": "abc-123"})
        pos = Position.from_row(row)
        assert pos.id == 1
        assert pos.domain == "equities"
        assert pos.contract_id == "AAPL"
        assert pos.local_qty == 10
        assert pos.extras == {"alpaca_asset_id": "abc-123"}

    def test_from_row_string_extras_parsed_as_json(self) -> None:
        row = _row(extras=json.dumps({"market_id": "0xfoo"}))
        pos = Position.from_row(row)
        assert pos.extras == {"market_id": "0xfoo"}

    def test_to_dict_isoformats_timestamps(self) -> None:
        row = _row(broker_reconciled_ts=datetime(2026, 5, 4, 13, 0, 0, tzinfo=UTC))
        pos = Position.from_row(row)
        d = pos.to_dict()
        assert d["broker_reconciled_ts"] == "2026-05-04T13:00:00+00:00"
        assert d["local_updated_ts"] == "2026-05-04T12:00:00+00:00"

    def test_to_dict_handles_none_timestamps(self) -> None:
        row = _row(broker_reconciled_ts=None)
        pos = Position.from_row(row)
        assert pos.to_dict()["broker_reconciled_ts"] is None


# ── upsert ─────────────────────────────────────────────────────────────


class TestUpsert:
    def test_inserts_new_row_returns_version(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (0,)
        v = ledger.upsert(
            domain="equities",
            account="paper:equities",
            broker="paper",
            contract_id="AAPL",
            side="BUY",
            local_qty=10,
            local_basis_cents=18500,
            source="paper_equities.py",
        )
        assert v == 0
        # SQL invoked once.
        assert cur.execute.call_count == 1
        sql = cur.execute.call_args.args[0]
        assert "INSERT INTO positions_ledger" in sql
        assert "ON CONFLICT (account, contract_id, side)" in sql
        assert "version = positions_ledger.version + 1" in sql

    def test_extras_merged_via_jsonb_concat(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (1,)
        ledger.upsert(
            domain="crypto",
            account="paper:crypto",
            broker="kalshi",
            contract_id="KX-FOO",
            side="YES",
            local_qty=37,
            local_basis_cents=2035,
            source="paper_crypto.py",
            extras={"event_ticker": "KXFOO"},
        )
        sql = cur.execute.call_args.args[0]
        # The MERGE-style update reads existing extras and ||-merges new ones,
        # so a future writer adding a different key doesn't clobber the first.
        assert "extras = positions_ledger.extras || EXCLUDED.extras" in sql

    def test_unknown_broker_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="unknown broker"):
            ledger.upsert(
                domain="equities",
                account="paper:equities",
                broker="binance",  # not in VALID_BROKERS
                contract_id="AAPL",
                side="BUY",
                local_qty=10,
                local_basis_cents=18500,
                source="x",
            )

    def test_ibkr_broker_now_valid(self, ledger, fake_db) -> None:
        # ibkr was added to VALID_BROKERS in migration 016 (Stream 5).
        # Smoke-test that the ledger no longer rejects it.
        _db, cur = fake_db
        cur.fetchone.return_value = (1,)
        ledger.upsert(
            domain="equities",
            account="live:equities-ibkr",
            broker="ibkr",
            contract_id="AAPL",
            side="BUY",
            local_qty=10,
            local_basis_cents=18500,
            source="ibkr",
        )

    def test_unknown_side_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="unknown side"):
            ledger.upsert(
                domain="equities",
                account="paper:equities",
                broker="paper",
                contract_id="AAPL",
                side="MAYBE",  # not in VALID_SIDES
                local_qty=10,
                local_basis_cents=18500,
                source="x",
            )

    def test_negative_qty_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="local_qty must be >= 0"):
            ledger.upsert(
                domain="equities",
                account="paper:equities",
                broker="paper",
                contract_id="AAPL",
                side="BUY",
                local_qty=-1,
                local_basis_cents=0,
                source="x",
            )

    def test_empty_source_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="source must be non-empty"):
            ledger.upsert(
                domain="equities",
                account="paper:equities",
                broker="paper",
                contract_id="AAPL",
                side="BUY",
                local_qty=10,
                local_basis_cents=18500,
                source="",
            )


# ── upsert CAS (expected_version) — D13 ─────────────────────────────────


class TestUpsertCAS:
    """Optimistic-concurrency path: upsert(expected_version=...) → (ok, version)."""

    def _cas(self, ledger, *, expected_version=2):
        return ledger.upsert(
            domain="equities",
            account="paper:equities",
            broker="paper",
            contract_id="AAPL",
            side="BUY",
            local_qty=10,
            local_basis_cents=18500,
            source="strategy.py",
            expected_version=expected_version,
        )

    def test_default_path_unchanged_returns_int(self, ledger, fake_db) -> None:
        """No expected_version → plain int return, single execute, no WHERE."""
        _db, cur = fake_db
        cur.fetchone.return_value = (3,)
        v = ledger.upsert(
            domain="equities",
            account="paper:equities",
            broker="paper",
            contract_id="AAPL",
            side="BUY",
            local_qty=10,
            local_basis_cents=18500,
            source="strategy.py",
        )
        assert v == 3
        assert cur.execute.call_count == 1
        assert "positions_ledger.version = %s" not in cur.execute.call_args.args[0]

    def test_cas_success_returns_true_and_new_version(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (3,)  # UPDATE matched, RETURNING bumped version
        assert self._cas(ledger) == (True, 3)

    def test_cas_failure_returns_false_and_current_version(self, ledger, fake_db) -> None:
        """version moved on → UPDATE matches nothing → fallback SELECT reports it."""
        _db, cur = fake_db
        cur.fetchone.side_effect = [None, (5,)]  # RETURNING None, then SELECT version
        assert self._cas(ledger) == (False, 5)
        assert cur.execute.call_count == 2  # UPSERT + fallback SELECT

    def test_cas_failure_row_vanished_returns_minus_one(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.side_effect = [None, None]  # both gone
        assert self._cas(ledger) == (False, -1)

    def test_cas_sql_has_version_predicate_and_param_last(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (3,)
        self._cas(ledger, expected_version=7)
        sql = cur.execute.call_args_list[0].args[0]
        params = cur.execute.call_args_list[0].args[1]
        assert "WHERE positions_ledger.version = %s" in sql
        assert "ON CONFLICT (account, contract_id, side) DO UPDATE" in sql
        assert params[-1] == 7  # expected_version appended last
        assert len(params) == 10  # 9 base params + expected_version


# ── apply_broker_truth ─────────────────────────────────────────────────


class TestApplyBrokerTruth:
    def test_returns_true_when_row_updated(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        ok = ledger.apply_broker_truth(
            account="live:equities-alpaca",
            contract_id="AAPL",
            side="BUY",
            broker_qty=10,
            broker_basis_cents=18500,
        )
        assert ok is True

    def test_returns_false_when_no_row(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 0
        ok = ledger.apply_broker_truth(
            account="live:equities-alpaca",
            contract_id="UNKNOWN",
            side="BUY",
            broker_qty=10,
            broker_basis_cents=18500,
        )
        assert ok is False

    def test_uses_explicit_ts_when_provided(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        ts = datetime(2026, 5, 4, 13, 0, 0, tzinfo=UTC)
        ledger.apply_broker_truth(
            account="x",
            contract_id="y",
            side="BUY",
            broker_qty=1,
            broker_basis_cents=100,
            ts=ts,
        )
        # ts is the third positional in the param tuple (broker_qty, basis, ts, account, ...)
        params = cur.execute.call_args.args[1]
        assert params[2] == ts

    def test_negative_broker_qty_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="broker_qty must be >= 0"):
            ledger.apply_broker_truth(
                account="x",
                contract_id="y",
                side="BUY",
                broker_qty=-1,
                broker_basis_cents=0,
            )

    def test_unknown_side_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="unknown side"):
            ledger.apply_broker_truth(
                account="x",
                contract_id="y",
                side="ZZZ",
                broker_qty=1,
                broker_basis_cents=100,
            )


# ── reads ──────────────────────────────────────────────────────────────


class TestReads:
    def test_get_returns_position_when_found(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = _row()
        pos = ledger.get(account="paper:equities", contract_id="AAPL", side="BUY")
        assert pos is not None
        assert pos.contract_id == "AAPL"

    def test_get_returns_none_when_missing(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = None
        pos = ledger.get(account="paper:equities", contract_id="MISSING", side="BUY")
        assert pos is None

    def test_snapshot_filters_by_domain(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = [_row(domain="crypto")]
        rows = ledger.snapshot(domain="crypto")
        assert len(rows) == 1
        assert rows[0].domain == "crypto"
        sql = cur.execute.call_args.args[0]
        assert "domain = %s" in sql

    def test_snapshot_open_only_default(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = []
        ledger.snapshot()
        sql = cur.execute.call_args.args[0]
        assert "(local_qty > 0 OR broker_qty > 0)" in sql

    def test_snapshot_open_only_false_omits_clause(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = []
        ledger.snapshot(open_only=False)
        sql = cur.execute.call_args.args[0]
        assert "local_qty > 0" not in sql

    def test_drift_rows_uses_abs(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = [_row(drift_qty=2, drift_cents=400)]
        rows = ledger.drift_rows(threshold_qty=1, threshold_cents=100)
        assert len(rows) == 1
        sql = cur.execute.call_args.args[0]
        assert "ABS(drift_qty) > %s" in sql
        assert "ABS(drift_cents) > %s" in sql

    def test_drift_rows_orders_by_severity(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = []
        ledger.drift_rows()
        sql = cur.execute.call_args.args[0]
        # Largest cents-drift first, then qty-drift as tiebreak.
        assert "ORDER BY ABS(drift_cents) DESC" in sql


# ── close ──────────────────────────────────────────────────────────────


class TestClose:
    def test_close_zeroes_qty_and_basis(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (1,)
        ledger.close(
            domain="equities",
            account="paper:equities",
            broker="paper",
            contract_id="AAPL",
            side="BUY",
            source="paper_equities.py",
        )
        # close() delegates to upsert() with qty=0, basis=0.
        params = cur.execute.call_args.args[1]
        # params order: domain, account, broker, contract, side, qty, basis, source, extras
        assert params[5] == 0  # local_qty
        assert params[6] == 0  # local_basis_cents


# ── reassign_account (2026-07-17 RC-1 legacy-prefix adoption) ──────────


class TestReassignAccount:
    OLD = "live:equities-alpaca"
    NEW = "broker-paper:equities-alpaca"

    # Statement order inside the one transaction (merge-gate hardening):
    # 0 = advisory lock, 1 = scar DELETE, 2 = guarded move, 3 = collision close.
    _COLLIDED = ("AAPL", "BUY", 5, 92500, 5, 92500)

    def test_lock_serializes_adoption(self, ledger, fake_db) -> None:
        """Merge-gate A: a manual positions_reconcile.py run can overlap the
        10-min timer; two racing opposite-direction adoptions could each zero
        the other's source rows. The transaction takes pg_advisory_xact_lock
        FIRST so cross-direction adoption serializes."""
        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.return_value = []
        ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        lock_sql, lock_params = cur.execute.call_args_list[0].args
        assert "pg_advisory_xact_lock" in lock_sql
        assert "hashtext" in lock_sql
        assert lock_params == ("sibyl-alpaca-adoption",)

    def test_scar_delete_runs_before_the_move(self, ledger, fake_db) -> None:
        """Merge-gate B: an all-zero collision scar under the TARGET key
        satisfies the bare NOT EXISTS on a flip-back and BLOCKS the move —
        the real source rows then fall through to the close and get zeroed.
        Scars carry no money; delete them under BOTH accounts first."""
        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.return_value = []
        ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        scar_sql, scar_params = cur.execute.call_args_list[1].args
        assert "DELETE FROM positions_ledger" in scar_sql
        # All four money columns must be zero for a row to count as a scar.
        assert "local_qty = 0" in scar_sql
        assert "local_basis_cents = 0" in scar_sql
        assert "COALESCE(broker_qty, 0) = 0" in scar_sql
        assert "COALESCE(broker_basis_cents, 0) = 0" in scar_sql
        assert scar_params == (self.OLD, self.NEW)

    def test_scar_delete_spares_a_row_closed_as_absent_at_broker(self, ledger, fake_db) -> None:
        """#2508 fold: a reconciler's absent close is all-zero too, but its stamp is the
        only record of the pre-close values. Only a row whose ``absent_at_broker`` is
        missing or JSON null is a scar."""
        from sibyl.positions.reconcilers.base import ABSENT_REASON

        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.return_value = []
        ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        scar_sql, _ = cur.execute.call_args_list[1].args
        assert f"COALESCE(jsonb_typeof(extras -> '{ABSENT_REASON}'), 'null') = 'null'" in scar_sql

    def test_moves_rows_and_reports_counts(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 2
        cur.fetchall.side_effect = [[self._COLLIDED], []]  # the close, then nothing held
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (2, 1, [])
        move_sql, move_params = cur.execute.call_args_list[2].args
        assert "UPDATE positions_ledger" in move_sql
        # Collision guard: the move must never violate UNIQUE(account,
        # contract_id, side) — rows with a counterpart under the new key
        # are excluded and handled by the close statement instead.
        assert "NOT EXISTS" in move_sql
        assert move_params == (self.NEW, self.OLD, self.NEW)

    def test_collision_rows_are_closed_not_merged(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.side_effect = [[self._COLLIDED], []]
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (0, 1, [])
        close_sql, close_params = cur.execute.call_args_list[3].args
        # Quantities from two eras must never be summed — the legacy
        # duplicate is zeroed in place under its old key.
        assert "local_qty = 0" in close_sql
        assert "broker_qty = 0" in close_sql
        assert close_params == (self.OLD, self.NEW)  # NEW: the held-collision guard

    def test_collision_close_returns_pre_zero_values(self, ledger, fake_db, caplog) -> None:
        """Merge-gate D: history must be reconstructable from logs — the close
        RETURNS the pre-zero amounts (via the prev CTE snapshot; a bare
        RETURNING on UPDATE yields the NEW values, i.e. zeros) and the
        collision warning logs them."""
        import logging

        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.side_effect = [[self._COLLIDED], []]
        with caplog.at_level(logging.WARNING, logger="sibyl.positions.ledger"):
            ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        close_sql, _ = cur.execute.call_args_list[3].args
        assert "WITH prev AS" in close_sql
        assert "FOR UPDATE" in close_sql
        for col in (
            "prev.contract_id",
            "prev.side",
            "prev.local_qty",
            "prev.local_basis_cents",
            "prev.broker_qty",
            "prev.broker_basis_cents",
        ):
            assert col in close_sql
        warnings = [r.getMessage() for r in caplog.records if "collision" in r.getMessage()]
        assert warnings and "92500" in warnings[0] and "AAPL" in warnings[0]

    def test_close_skips_already_zeroed_rows(self, ledger, fake_db) -> None:
        # Idempotence: previously-closed history rows under the old key must
        # not be re-closed (and re-warned) every reconcile cycle.
        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.return_value = []
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (0, 0, [])
        close_sql, _ = cur.execute.call_args_list[3].args
        assert "<> 0" in close_sql

    def test_same_account_is_a_noop(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.OLD) == (0, 0, [])
        cur.execute.assert_not_called()


# ── enum sanity ────────────────────────────────────────────────────────


class TestEnums:
    def test_valid_brokers_match_migration_check_constraint(self) -> None:
        # Migration 014 + 016 (ibkr) + 030 (public) declare CHECK (broker IN (...))
        # — keep in sync.
        assert VALID_BROKERS == {
            "alpaca",
            "kalshi",
            "polymarket",
            "kraken",
            "bybit",
            "paper",
            "ibkr",
            "public",
        }

    def test_valid_sides_match_migration_check_constraint(self) -> None:
        assert VALID_SIDES == {"YES", "NO", "BUY", "SELL", "LONG", "SHORT"}


# ── merge_extras (#2508: the absent-at-broker stamp) ───────────────────


class TestMergeExtras:
    def test_merges_jsonb_and_bumps_version_only(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        stamp = {"absent_at_broker": {"reason": "absent_at_broker"}}
        assert ledger.merge_extras(account="live:public", contract_id="SKHYV", side="BUY",
                                   extras=stamp)  # fmt: skip
        sql, params = cur.execute.call_args.args
        sets = sql.split("SET", 1)[1].split("WHERE", 1)[0]
        assert "extras = positions_ledger.extras || %s::jsonb" in sets
        assert "version = positions_ledger.version + 1" in sets
        # an annotation: quantities, basis and local_updated_ts are not touched
        for col in ("local_qty", "local_basis_cents", "broker_qty", "local_updated_ts", "mark"):
            assert col not in sets
        assert json.loads(params[0]) == stamp
        assert params[1:] == ("live:public", "SKHYV", "BUY")

    def test_missing_row_returns_false(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 0
        assert not ledger.merge_extras(account="a", contract_id="c", side="BUY", extras={})

    def test_with_expected_version_it_is_a_compare_and_set(self, ledger, fake_db) -> None:
        """#2508 fold: a stamp never lands on a row another writer touched since the read."""
        _db, cur = fake_db
        cur.rowcount = 0
        assert not ledger.merge_extras(account="live:public", contract_id="SKHYV", side="BUY",
                                       extras={}, expected_version=7)  # fmt: skip
        sql, params = cur.execute.call_args.args
        assert "AND version = %s" in sql.split("WHERE", 1)[1]
        assert params[1:] == ("live:public", "SKHYV", "BUY", 7)


# ── close_absent (#2508 fold: the close is ONE statement, version-gated) ───


class TestCloseAbsent:
    def _close(self, ledger, **over):
        kw = dict(account="live:public", contract_id="SKHYV", side="BUY", source="public",
                  extras={"absent_at_broker": {"reason": "absent_at_broker"}},
                  ts=datetime(2026, 10, 9, 19, 0, tzinfo=UTC), expected_version=3)  # fmt: skip
        return ledger.close_absent(**{**kw, **over})

    def test_one_statement_zeroes_both_halves_stamps_and_gates_on_version(
        self, ledger, fake_db
    ) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        assert self._close(ledger)
        assert cur.execute.call_count == 1  # no state with one half closed
        sql, params = cur.execute.call_args.args
        sets, where = sql.split("SET", 1)[1].split("WHERE", 1)
        for col in ("local_qty = 0", "local_basis_cents = 0", "broker_qty = 0",
                    "broker_basis_cents = 0", "broker_reconciled_ts = %s",
                    "extras = positions_ledger.extras || %s::jsonb",
                    "version = positions_ledger.version + 1"):  # fmt: skip
            assert col in sets
        assert "mark" not in sets  # the last-known mark is kept
        assert "AND version = %s" in where
        assert params[0] == "public" and json.loads(params[2]) == {
            "absent_at_broker": {"reason": "absent_at_broker"}
        }
        assert params[3:] == ("live:public", "SKHYV", "BUY", 3)

    def test_a_moved_version_closes_nothing(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 0
        assert not self._close(ledger)

    def test_validates_side_and_source(self, ledger) -> None:
        with pytest.raises(ValueError):
            self._close(ledger, side="LONGX")
        with pytest.raises(ValueError):
            self._close(ledger, source="")


class TestHasRows:
    def test_reads_any_row_under_the_account(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchone.return_value = (True,)
        assert ledger.has_rows(account="live:equities-alpaca")
        sql, params = cur.execute.call_args.args
        assert "EXISTS" in sql and params == ("live:equities-alpaca",)
        cur.fetchone.return_value = (False,)
        assert not ledger.has_rows(account="live:equities-alpaca")


# ── round-2 fold (#2508): a stamped target holds the collision; the window read ──


class TestAdoptionHeldCollision:
    OLD = "live:equities-alpaca"
    NEW = "broker-paper:equities-alpaca"

    def test_a_collision_against_a_stamped_target_is_held_and_logged_with_both_ids(
        self, ledger, fake_db, caplog
    ) -> None:
        """An OPEN legacy row whose target row carries an ``absent_at_broker`` stamp is not
        zeroed: the collision close excludes it, and an ERROR names both ids. Statement 4
        reads those held pairs, which are returned (the real SQL runs on PG in
        tests/integration/test_positions_ledger_absent_pg.py)."""
        import logging

        from sibyl.positions.reconcilers.base import ABSENT_REASON

        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.side_effect = [[], [(77, 1207288, "ADBE", "BUY", 2, 2)]]
        with caplog.at_level(logging.ERROR, logger="sibyl.positions.ledger"):
            assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (
                0,
                0,
                [(77, 1207288, "ADBE", "BUY")],  # returned, for the caller's run error
            )
        close_sql, close_params = cur.execute.call_args_list[3].args
        guard = f"jsonb_typeof(t.extras -> '{ABSENT_REASON}') = 'object'"
        assert "NOT EXISTS" in close_sql.split("FOR UPDATE")[0] and guard in close_sql
        assert close_params == (self.OLD, self.NEW)
        held_sql, held_params = cur.execute.call_args_list[4].args
        assert guard in held_sql and held_params == (self.NEW, self.OLD)
        (err,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        msg = err.getMessage()
        assert "77" in msg and "1207288" in msg and "ADBE/BUY" in msg

    def test_nothing_held_logs_nothing(self, ledger, fake_db, caplog) -> None:
        import logging

        _db, cur = fake_db
        cur.rowcount = 0
        cur.fetchall.return_value = []
        with caplog.at_level(logging.ERROR, logger="sibyl.positions.ledger"):
            ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        assert not [r for r in caplog.records if r.levelno == logging.ERROR]


class TestAbsentCloseTimes:
    def test_reads_the_closed_at_of_every_stamp_under_the_account(self, ledger, fake_db) -> None:
        from sibyl.positions.reconcilers.base import ABSENT_REASON

        _db, cur = fake_db
        cur.fetchall.return_value = [("2026-10-09T19:00:00+00:00",)]
        assert ledger.absent_close_times(account="live:public") == ["2026-10-09T19:00:00+00:00"]
        sql, params = cur.execute.call_args.args
        select, where = sql.split("FROM positions_ledger", 1)
        assert (
            select.split("SELECT", 1)[1].strip() == f"extras -> '{ABSENT_REASON}' ->> 'closed_at'"
        )
        assert f"extras -> '{ABSENT_REASON}' ->> 'closed_at' IS NOT NULL" in where
        assert "account = %s" in where and params == ("live:public",)
