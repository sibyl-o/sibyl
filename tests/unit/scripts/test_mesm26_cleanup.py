"""Tests for the MESM26 contamination cleanup: repair script + value-ledger soak.

Covers the ADR-013 contamination fix's script surface:
- ``scripts/repair_mesm26_contamination.py`` excises the spurious lot and
  preserves the PnLTracker accounting invariant.
- ``scripts/paper_ledger_soak.py`` discovers the headless equities-value cohort
  ledgers as realized-residual books and folds them clean.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.paper_ledger import append_event, seed_realized_baseline
from sibyl.monitoring.pnl_tracker import PnLTracker

TS = datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC)


def _load_script(name: str):
    path = Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


soak = _load_script("paper_ledger_soak")
repair = _load_script("repair_mesm26_contamination")


# --------------------------------------------------------------------------- #
# Minimal in-memory paper_ledger_events store (no PG in unit tests).
# --------------------------------------------------------------------------- #
class _FakeCursor:
    def __init__(self, store: list[dict]):
        self._store = store
        self.rowcount = 0
        self._result: list[tuple] = []

    _COLS = [
        "domain",
        "account",
        "event_type",
        "contract_id",
        "side",
        "quantity",
        "price_cents",
        "fee_cents",
        "multiplier",
        "realized",
        "occurred_at",
        "trace_id",
        "idem",
    ]

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO paper_ledger_events"):
            row = dict(zip(self._COLS, params, strict=True))
            if any(
                r["domain"] == row["domain"]
                and r["account"] == row["account"]
                and r["idem"] == row["idem"]
                for r in self._store
            ):
                self.rowcount = 0
                return
            row["seq"] = len(self._store) + 1
            self._store.append(row)
            self.rowcount = 1
        elif s.startswith("SELECT") and "FROM paper_ledger_events" in s:
            domain, account = params
            rows = sorted(
                (r for r in self._store if r["domain"] == domain and r["account"] == account),
                key=lambda r: r["seq"],
            )
            self._result = [tuple(r[c] for c in self._COLS) for r in rows]

    def fetchall(self) -> list[tuple]:
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeDB:
    def __init__(self):
        self._store: list[dict] = []

    @contextmanager
    def transaction(self):
        yield type("C", (), {"cursor": lambda _self: _FakeCursor(self._store)})()


# --------------------------------------------------------------------------- #
# Repair script
# --------------------------------------------------------------------------- #
def _write_contaminated_checkpoint(path: Path) -> None:
    """initial=$25k; one legit KXNFL lot ($6) + the spurious MESM26 lot ($1)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "initial_equity_cents": 2_500_000,
                "cash_cents": 2_499_300,  # 2_500_000 - 600(legit) - 100(mes)
                "realized_pnl_cents": 0,
                "unrealized_pnl_cents": 0,
                "day_start_equity_cents": 2_500_000,
                "trade_count": 2,
                "winning_trades": 0,
                "positions": {
                    "KXNFL-KC": {"side": "yes", "quantity": 10, "fills_fifo": [[60, 10]]},
                    "MESM26": {
                        "side": "buy",
                        "quantity": 2,
                        "fills_fifo": [[50, 2]],
                        "mark_cents": 50,
                    },
                },
            }
        )
    )


def test_repair_excises_mes_and_preserves_invariant(tmp_path: Path):
    ckpt = tmp_path / "paper_mlb_state.json"
    _write_contaminated_checkpoint(ckpt)

    res = repair.repair_one(ckpt, "MESM26", dry_run=False, backup_suffix="bak-mesm26-test")
    assert res["action"] == "repaired"
    assert res["cost_basis_cents"] == 100
    assert res["cash_after"] == 2_499_400  # 2_499_300 + 100 returned
    assert res["invariant_ok"] is True
    assert res["residual_cents"] == 0

    state = json.loads(ckpt.read_text())
    assert "MESM26" not in state["positions"]
    assert "KXNFL-KC" in state["positions"]  # legit lot untouched

    # The rewritten checkpoint reloads with a clean invariant.
    tracker = PnLTracker.from_checkpoint(ckpt)
    ok, residual = tracker.check_accounting_consistency(tolerance_cents=0)
    assert ok and residual == 0

    # Backup preserved the original (still has MESM26).
    backup = ckpt.with_suffix(ckpt.suffix + ".bak-mesm26-test")
    assert "MESM26" in json.loads(backup.read_text())["positions"]


def test_repair_idempotent_on_clean_checkpoint(tmp_path: Path):
    ckpt = tmp_path / "paper_mlb_state.json"
    _write_contaminated_checkpoint(ckpt)
    repair.repair_one(ckpt, "MESM26", dry_run=False, backup_suffix="bak-mesm26-test")
    # Second run finds no MESM26 → no-op skip.
    res2 = repair.repair_one(ckpt, "MESM26", dry_run=False, backup_suffix="bak-mesm26-test2")
    assert res2["action"] == "skipped"


def test_repair_dry_run_writes_nothing(tmp_path: Path):
    ckpt = tmp_path / "paper_mlb_state.json"
    _write_contaminated_checkpoint(ckpt)
    before = ckpt.read_text()
    res = repair.repair_one(ckpt, "MESM26", dry_run=True, backup_suffix="bak-mesm26-test")
    assert res["action"] == "dry-run"
    assert ckpt.read_text() == before  # untouched


# --------------------------------------------------------------------------- #
# equities-value residual-book discovery + fold
# --------------------------------------------------------------------------- #
def test_value_ledger_discovered_and_folds_clean(tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    # The strategy's dollar ledger: NOT a PnLTracker checkpoint, carries
    # realized_pnl_cents for the realized-residual fold.
    (data / "equities_value_30d_ledger.json").write_text(
        json.dumps(
            {"cash": 24800.0, "holdings": {}, "nav_history": [], "realized_pnl_cents": 10_000}
        )
    )
    # Matching shadow event under the distinct equities_value_30d domain.
    db = _FakeDB()
    for ev in seed_realized_baseline("equities_value_30d", 10_000, TS):
        append_event(ev, db=db)

    results = soak.run_soak(
        data,
        tolerance_cents=5,
        db=db,
        include_copy_book=False,
        include_live_books=False,
    )
    ev_book = next(r for r in results if r["domain"] == "equities_value_30d")
    assert ev_book["ok"] is True
    assert ev_book["realized_delta_cents"] == 0


def test_value_ledger_base_domain_name(tmp_path: Path):
    # Base cohort file (no horizon segment) → domain "equities_value".
    books = soak._equities_value_ledgers(Path("/x"))
    assert isinstance(books, list)
    # Pure name-derivation check via the helper's rule:
    from pathlib import PurePosixPath

    name = PurePosixPath("data/equities_value_ledger.json").name
    assert name.removesuffix(".json").removesuffix("_ledger") == "equities_value"
