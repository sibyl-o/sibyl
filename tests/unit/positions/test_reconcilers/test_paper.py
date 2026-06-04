"""Tests for PaperStateReconciler — reads paper_*_state.json into the ledger."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.positions.reconcilers.paper import (
    PaperStateReconciler,
    _basis_from_fills,
    _normalize_side,
    _parse_state_file,
)


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    """Lay out a minimal paper-state directory tree for the reconciler."""
    (tmp_path / "paper_economics_state.json").write_text(
        json.dumps(
            {
                "initial_equity_cents": 1_000_000,
                "positions": {
                    "KXCPI-26MAY-T3.0": {
                        "side": "yes",
                        "quantity": 37,
                        "fills_fifo": [[55, 37]],
                    },
                    "KXFEDDECISION-26JUL-H25": {
                        "side": "no",
                        "quantity": 10,
                        "fills_fifo": [[40, 5], [42, 5]],
                    },
                    "BAD-NO-SIDE": {"quantity": 5, "fills_fifo": [[10, 5]]},
                    "BAD-SIDE-MAYBE": {"side": "maybe", "quantity": 5, "fills_fifo": [[10, 5]]},
                },
            }
        )
    )
    # A second still-registered book (nhl) to exercise multi-book reconcile.
    # (paper_equities_state.json was retired 2026-06-04 as an orphan zombie book.)
    (tmp_path / "paper_nhl_state.json").write_text(
        json.dumps(
            {
                "positions": {
                    "KXNHLGAME-26JUN09CARVGK-VGK": {
                        "side": "yes",
                        "quantity": 10,
                        "fills_fifo": [[46, 10]],
                    },
                }
            }
        )
    )
    return tmp_path


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    # Default: no pre-existing ledger rows → orphan-close pass is a no-op.
    led.snapshot.return_value = []
    return led


# ── helper coverage ───────────────────────────────────────────────────


class TestHelpers:
    def test_basis_from_fills_sums_price_times_qty(self) -> None:
        assert _basis_from_fills([[55, 37]]) == 55 * 37
        assert _basis_from_fills([[40, 5], [42, 5]]) == 40 * 5 + 42 * 5

    def test_basis_from_fills_ignores_bad_shapes(self) -> None:
        assert _basis_from_fills([[55], [42, 5], "junk", [50, "x"]]) == 42 * 5

    def test_normalize_side_uppercases_known(self) -> None:
        assert _normalize_side("yes") == "YES"
        assert _normalize_side("Buy") == "BUY"
        assert _normalize_side("LONG") == "LONG"

    def test_normalize_side_rejects_unknown(self) -> None:
        assert _normalize_side("maybe") is None
        assert _normalize_side("") is None
        assert _normalize_side(123) is None  # type: ignore[arg-type]


# ── _parse_state_file ─────────────────────────────────────────────────


class TestParseStateFile:
    def test_parses_valid_positions(self, state_dir: Path) -> None:
        out = _parse_state_file(state_dir / "paper_economics_state.json")
        ids = [p.contract_id for p in out]
        # BAD-NO-SIDE and BAD-SIDE-MAYBE skipped.
        assert "KXCPI-26MAY-T3.0" in ids
        assert "KXFEDDECISION-26JUL-H25" in ids
        assert "BAD-NO-SIDE" not in ids
        assert "BAD-SIDE-MAYBE" not in ids

    def test_basis_correct_for_multi_fill(self, state_dir: Path) -> None:
        out = _parse_state_file(state_dir / "paper_economics_state.json")
        feddec = next(p for p in out if p.contract_id == "KXFEDDECISION-26JUL-H25")
        assert feddec.basis_cents == 40 * 5 + 42 * 5
        assert feddec.side == "NO"
        assert feddec.qty == 10

    def test_extras_carry_fills_through(self, state_dir: Path) -> None:
        out = _parse_state_file(state_dir / "paper_economics_state.json")
        cpi = next(p for p in out if p.contract_id == "KXCPI-26MAY-T3.0")
        assert cpi.extras["fills_fifo"] == [[55, 37]]


# ── PaperStateReconciler.reconcile ────────────────────────────────────


class TestReconcile:
    def test_writes_each_position_via_upsert_and_apply_broker(
        self, state_dir: Path, fake_ledger: MagicMock
    ) -> None:
        rec = PaperStateReconciler(data_dir=state_dir, ledger=fake_ledger)
        result = rec.reconcile()

        # Two valid economics positions + one nhl position = 3 rows seen.
        assert result.rows_seen == 3
        assert result.rows_updated == 3
        assert result.errors == []
        assert result.ok is True

        # Both writes per row: upsert + apply_broker_truth.
        assert fake_ledger.upsert.call_count == 3
        assert fake_ledger.apply_broker_truth.call_count == 3

    def test_account_naming_paper_prefix(self, state_dir: Path, fake_ledger: MagicMock) -> None:
        rec = PaperStateReconciler(data_dir=state_dir, ledger=fake_ledger)
        rec.reconcile()
        # Inspect one upsert call — account should be "paper:<domain>".
        accounts = {call.kwargs["account"] for call in fake_ledger.upsert.call_args_list}
        assert "paper:economics" in accounts
        assert "paper:nhl" in accounts

    def test_missing_state_file_is_silent(self, tmp_path: Path, fake_ledger: MagicMock) -> None:
        # No state files in tmp_path → reconciler runs cleanly with 0 rows.
        rec = PaperStateReconciler(data_dir=tmp_path, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.rows_seen == 0
        assert result.errors == []

    def test_no_marks_means_no_apply_mark(self, state_dir: Path, fake_ledger: MagicMock) -> None:
        # The default fixtures carry no mark_cents → apply_mark is never called
        # (positions stay unmarked, ledger renders "—" for value).
        PaperStateReconciler(data_dir=state_dir, ledger=fake_ledger).reconcile()
        assert fake_ledger.apply_mark.call_count == 0

    def test_orphan_ledger_rows_are_zeroed(self, tmp_path: Path, fake_ledger: MagicMock) -> None:
        # The crypto state file self-prunes: an expired bracket vanishes from the
        # file rather than being written as a quantity:0 close, so its ledger row
        # would freeze open forever. The reconciler must zero any open ledger row
        # the file no longer reports (the 96 expired KXBTC-26JUN0407 brackets bug).
        from types import SimpleNamespace

        # File reports only the live bracket B.
        (tmp_path / "paper_crypto_state.json").write_text(
            json.dumps(
                {
                    "positions": {
                        "KXBTC-26JUN0416-B63750": {
                            "side": "yes",
                            "quantity": 100,
                            "fills_fifo": [[47, 100]],
                        }
                    }
                }
            )
        )
        # Ledger still has an expired orphan A plus the live B. The orphan pass
        # only reads .contract_id/.side, so a lightweight stub suffices.
        a = SimpleNamespace(contract_id="KXBTC-26JUN0407-B62150", side="NO")  # orphan
        b = SimpleNamespace(contract_id="KXBTC-26JUN0416-B63750", side="YES")  # present
        fake_ledger.snapshot.return_value = [a, b]

        result = PaperStateReconciler(data_dir=tmp_path, ledger=fake_ledger).reconcile()

        assert result.rows_orphaned == 1
        # The orphan A was upserted to local_qty=0 and broker-truthed to 0.
        zero_upserts = [
            c
            for c in fake_ledger.upsert.call_args_list
            if c.kwargs.get("contract_id") == "KXBTC-26JUN0407-B62150"
        ]
        assert len(zero_upserts) == 1
        assert zero_upserts[0].kwargs["local_qty"] == 0
        zero_broker = [
            c
            for c in fake_ledger.apply_broker_truth.call_args_list
            if c.kwargs.get("contract_id") == "KXBTC-26JUN0407-B62150"
        ]
        assert len(zero_broker) == 1
        assert zero_broker[0].kwargs["broker_qty"] == 0

    def test_missing_file_does_not_orphan_close(
        self, tmp_path: Path, fake_ledger: MagicMock
    ) -> None:
        # A transiently-missing state file must be a no-op, never a mass-close —
        # even if the ledger has open rows for that account.
        from types import SimpleNamespace

        fake_ledger.snapshot.return_value = [
            SimpleNamespace(contract_id="KXBTC-26JUN0416-B63750", side="YES")
        ]
        # No paper_*_state.json files at all in tmp_path.
        result = PaperStateReconciler(data_dir=tmp_path, ledger=fake_ledger).reconcile()
        assert result.rows_orphaned == 0
        fake_ledger.upsert.assert_not_called()


class TestMarkToMarket:
    def test_mark_carried_to_ledger_when_priced(
        self, tmp_path: Path, fake_ledger: MagicMock
    ) -> None:
        (tmp_path / "paper_economics_state.json").write_text(
            json.dumps(
                {
                    "positions": {
                        "KXCPI-26MAY-T3.0": {
                            "side": "yes",
                            "quantity": 37,
                            "fills_fifo": [[55, 37]],
                            "mark_cents": 62,
                        },
                        "UNPRICED": {"side": "no", "quantity": 5, "fills_fifo": [[40, 5]]},
                    }
                }
            )
        )
        PaperStateReconciler(data_dir=tmp_path, ledger=fake_ledger).reconcile()
        # Only the priced position is marked.
        assert fake_ledger.apply_mark.call_count == 1
        call = fake_ledger.apply_mark.call_args
        assert call.kwargs["contract_id"] == "KXCPI-26MAY-T3.0"
        assert call.kwargs["mark_cents"] == 62
        assert call.kwargs["account"] == "paper:economics"

    def test_parse_extracts_mark_rejecting_zero(self, tmp_path: Path) -> None:
        from sibyl.positions.reconcilers.paper import _parse_state_file

        p = tmp_path / "paper_x_state.json"
        p.write_text(
            json.dumps(
                {
                    "positions": {
                        "A": {
                            "side": "yes",
                            "quantity": 1,
                            "fills_fifo": [[50, 1]],
                            "mark_cents": 70,
                        },
                        "B": {"side": "yes", "quantity": 1, "fills_fifo": [[50, 1]]},
                        "C": {
                            "side": "yes",
                            "quantity": 1,
                            "fills_fifo": [[50, 1]],
                            "mark_cents": 0,
                        },
                    }
                }
            )
        )
        parsed = {pp.contract_id: pp for pp in _parse_state_file(p)}
        assert parsed["A"].mark_cents == 70
        assert parsed["B"].mark_cents is None
        assert parsed["C"].mark_cents is None  # 0 is not a usable mark

    def test_malformed_json_recorded_as_error(self, tmp_path: Path, fake_ledger: MagicMock) -> None:
        (tmp_path / "paper_nhl_state.json").write_text("{{not json")
        rec = PaperStateReconciler(data_dir=tmp_path, ledger=fake_ledger)
        result = rec.reconcile()
        assert any("paper_nhl_state.json" in e for e in result.errors)
        assert result.ok is False

    def test_ledger_exception_does_not_abort_run(
        self, state_dir: Path, fake_ledger: MagicMock
    ) -> None:
        # First upsert blows up; reconciler should record the error and keep going.
        fake_ledger.upsert.side_effect = [RuntimeError("db down"), 0, 0]
        rec = PaperStateReconciler(data_dir=state_dir, ledger=fake_ledger)
        result = rec.reconcile()
        assert len(result.errors) == 1
        # The other 2 rows still went through.
        assert result.rows_updated >= 1

    def test_reconciler_result_duration_nonnegative(
        self, state_dir: Path, fake_ledger: MagicMock
    ) -> None:
        rec = PaperStateReconciler(data_dir=state_dir, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.duration_s >= 0
        d = result.to_dict()
        assert d["reconciler_name"] == "paper-state"
        assert d["ok"] in (True, False)
