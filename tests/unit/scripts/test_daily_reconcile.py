"""Tests for scripts/daily_reconcile.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "daily_reconcile.py"
_spec = importlib.util.spec_from_file_location("daily_reconcile", _SCRIPT)
assert _spec is not None and _spec.loader is not None
daily_reconcile = importlib.util.module_from_spec(_spec)
sys.modules["daily_reconcile"] = daily_reconcile
_spec.loader.exec_module(daily_reconcile)


@pytest.fixture(autouse=True)
def _isolate_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect ``data/`` reads + writes to a tmp_path so the
    escalation check + history append never touch the repo's real data
    directory. Matches the SIBYL_DATA_DIR convention from
    decision_support._project_root."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "data"))


class TestReconcileTarget:
    def test_equities_alpaca_target_retired(self) -> None:
        # 2026-06-06: equities moved off Alpaca to Public.com (#680); the
        # legacy equities_alpaca target produced a permanent spurious
        # position-mismatch and is retired. DEFAULT_TARGETS is now empty.
        names = {t.name for t in daily_reconcile.DEFAULT_TARGETS}
        assert "equities_alpaca" not in names
        assert daily_reconcile.DEFAULT_TARGETS == ()

    def test_default_targets_have_required_fields(self) -> None:
        # Vacuous while empty, but pins the invariant for any future target.
        for t in daily_reconcile.DEFAULT_TARGETS:
            assert t.name
            assert t.config_path
            assert t.domain


class TestArgs:
    def test_config_without_domain_errors(self, capsys) -> None:
        rc = daily_reconcile.main(["--config", "x.toml"])
        assert rc == 2

    def test_domain_without_config_errors(self) -> None:
        rc = daily_reconcile.main(["--domain", "equities"])
        assert rc == 2


class TestReconcileOne:
    @pytest.mark.asyncio
    async def test_missing_config_returns_unclean(self, tmp_path: Path) -> None:
        target = daily_reconcile.ReconcileTarget(
            name="test",
            config_path=str(tmp_path / "missing.toml"),
            domain="equities",
        )
        name, clean, summary = await daily_reconcile.reconcile_one(target)
        assert name == "test"
        assert clean is False
        assert "config not found" in summary


class TestReconcileAll:
    # DEFAULT_TARGETS is empty post-retirement, so these drive an explicit
    # one-target tuple to exercise the reconcile_all accounting.
    _ONE_TARGET = (
        daily_reconcile.ReconcileTarget(name="t", config_path="x.toml", domain="equities"),
    )

    @pytest.mark.asyncio
    async def test_empty_default_targets_returns_zero(self) -> None:
        n = await daily_reconcile.reconcile_all(daily_reconcile.DEFAULT_TARGETS)
        assert n == 0

    @pytest.mark.asyncio
    async def test_all_clean_returns_zero(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(return_value=("t", True, "summary")),
        ):
            n = await daily_reconcile.reconcile_all(self._ONE_TARGET)
        assert n == 0

    @pytest.mark.asyncio
    async def test_one_unclean_increments(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(return_value=("t", False, "summary")),
        ):
            n = await daily_reconcile.reconcile_all(self._ONE_TARGET)
        assert n == 1

    @pytest.mark.asyncio
    async def test_exception_counted_as_mismatch(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(side_effect=RuntimeError("kaboom")),
        ):
            n = await daily_reconcile.reconcile_all(self._ONE_TARGET)
        # 1 target × 1 exception = 1 mismatch (not aborted)
        assert n == 1

    @pytest.mark.asyncio
    async def test_partial_failure_continues(self) -> None:
        targets = (
            daily_reconcile.ReconcileTarget(name="a", config_path="x", domain="eq"),
            daily_reconcile.ReconcileTarget(name="b", config_path="y", domain="eq"),
        )
        # First call raises, second returns clean
        results = [RuntimeError("kaboom"), ("b", True, "ok")]

        async def _one(target):
            v = results.pop(0)
            if isinstance(v, Exception):
                raise v
            return v

        with patch.object(daily_reconcile, "reconcile_one", new=_one):
            n = await daily_reconcile.reconcile_all(targets)
        assert n == 1


class TestEscalation:
    """Escalation: N consecutive non-clean rounds → halt file via halt_file."""

    def _seed_history(self, tmp_path: Path, target: str, outcomes: list[bool]) -> None:
        """Write ``outcomes`` (one True/False per row) to the per-target history."""
        path = tmp_path / "data" / "reconciliation" / target / "_history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            for i, clean in enumerate(outcomes):
                row = {
                    "date": f"2026-05-{10 + i:02d}",
                    "ts": f"2026-05-{10 + i:02d}T17:00:00+00:00",
                    "clean": clean,
                    "n_mismatches": 0 if clean else 3,
                    "balance_diff_cents": 0 if clean else 1500,
                }
                f.write(json.dumps(row) + "\n")

    def test_three_non_clean_triggers_halt(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._seed_history(tmp_path, "equities_alpaca", [False, False, False])
        halts: list[tuple[str, str]] = []

        def _fake_halt(strategy: str, reason: str) -> None:
            halts.append((strategy, reason))

        escalated = daily_reconcile._check_escalation("equities_alpaca", 3, halt_fn=_fake_halt)
        assert escalated is True
        assert halts == [("equities_alpaca", "reconciliation_escalation")]

    def test_two_non_clean_does_not_trigger(self, tmp_path: Path) -> None:
        self._seed_history(tmp_path, "equities_alpaca", [False, False])
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is False
        assert halts == []

    def test_recent_clean_breaks_streak(self, tmp_path: Path) -> None:
        # 2 fails followed by 1 clean — last 3 are [fail, fail, clean], not all-fail
        self._seed_history(tmp_path, "equities_alpaca", [False, False, True])
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is False
        assert halts == []

    def test_missing_history_does_not_trigger(self, tmp_path: Path) -> None:
        # No history file at all — fresh target, never reconciled
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "brand_new_target", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is False
        assert halts == []

    def _seed_history_empty(self, tmp_path: Path, target: str, n: int) -> None:
        """Seed ``n`` non-clean rows that ALL carry ``internal_empty=True``."""
        path = tmp_path / "data" / "reconciliation" / target / "_history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            for i in range(n):
                row = {
                    "date": f"2026-05-{10 + i:02d}",
                    "ts": f"2026-05-{10 + i:02d}T17:00:00+00:00",
                    "clean": False,
                    "n_mismatches": 9,
                    "balance_diff_cents": -8521885,
                    "internal_empty": True,
                }
                f.write(json.dumps(row) + "\n")

    def test_empty_internal_book_does_not_escalate(self, tmp_path: Path) -> None:
        """2026-05-28 guard: 3 consecutive non-clean rounds, but ALL had an
        empty internal book vs a populated exchange — the equities_alpaca
        `qty`/`quantity` regression pattern. MUST NOT halt.
        """
        self._seed_history_empty(tmp_path, "equities_alpaca", 3)
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is False
        assert halts == []

    def test_mixed_empty_and_real_still_escalates(self, tmp_path: Path) -> None:
        """If ANY of the recent rounds was a real (non-empty-book) mismatch,
        the guard does NOT apply — escalate as normal. Pins that the guard
        only suppresses the all-empty-book case, never a real drift.
        """
        path = tmp_path / "data" / "reconciliation" / "equities_alpaca" / "_history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"clean": False, "n_mismatches": 9, "internal_empty": True},
            {"clean": False, "n_mismatches": 2, "internal_empty": False},  # real drift
            {"clean": False, "n_mismatches": 9, "internal_empty": True},
        ]
        with path.open("w") as f:
            for i, r in enumerate(rows):
                r.update(
                    {
                        "date": f"2026-05-{10 + i:02d}",
                        "ts": f"2026-05-{10 + i:02d}T17:00:00+00:00",
                        "balance_diff_cents": 0,
                    }
                )
                f.write(json.dumps(r) + "\n")
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is True
        assert halts == [("equities_alpaca", "reconciliation_escalation")]

    def test_legacy_rows_without_internal_empty_field_still_escalate(self, tmp_path: Path) -> None:
        """Backward-compat: history rows written before the internal_empty
        field existed default to False → real drift → still escalate.
        (This is exactly what _seed_history produces.)
        """
        self._seed_history(tmp_path, "equities_alpaca", [False, False, False])
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is True
        assert halts == [("equities_alpaca", "reconciliation_escalation")]

    def _seed_history_rows(self, tmp_path: Path, target: str, rows: list[dict]) -> None:
        """Write fully-specified history rows (caller controls every field)."""
        path = tmp_path / "data" / "reconciliation" / target / "_history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            for i, r in enumerate(rows):
                base = {
                    "date": f"2026-05-{10 + i:02d}",
                    "ts": f"2026-05-{10 + i:02d}T17:00:00+00:00",
                }
                base.update(r)
                f.write(json.dumps(base) + "\n")

    def test_escalation_exempt_position_only_does_not_halt(self, tmp_path: Path) -> None:
        """2026-06-06 generalized guard: 3 consecutive non-clean rounds that are
        ALL position-only mismatches with the balance leg reconciling
        (escalation_exempt=True) MUST NOT auto-halt — covers the INVERSE
        direction (populated internal, empty exchange) that pinned
        equities_alpaca red, which the old internal_empty flag did NOT cover.
        """
        self._seed_history_rows(
            tmp_path,
            "equities_alpaca",
            [
                {
                    "clean": False,
                    "n_mismatches": 9,
                    "balance_diff_cents": 11202,
                    "escalation_exempt": True,
                }
            ]
            * 3,
        )
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is False
        assert halts == []

    def test_balance_divergence_still_escalates(self, tmp_path: Path) -> None:
        """A genuine equity/balance divergence is NOT exempt — must still halt,
        even if escalation_exempt happens to be False (it would be, since
        balance_clean is False). Guards against the guard masking real drift.
        """
        self._seed_history_rows(
            tmp_path,
            "equities_alpaca",
            [
                {
                    "clean": False,
                    "n_mismatches": 0,
                    "balance_diff_cents": 9_000_000,
                    "escalation_exempt": False,
                }
            ]
            * 3,
        )
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is True
        assert halts == [("equities_alpaca", "reconciliation_escalation")]

    def test_mixed_exempt_and_real_balance_drift_escalates(self, tmp_path: Path) -> None:
        """If even one of the recent rounds is a real (non-exempt) balance
        divergence, the guard does not apply — escalate."""
        self._seed_history_rows(
            tmp_path,
            "equities_alpaca",
            [
                {"clean": False, "n_mismatches": 9, "escalation_exempt": True},
                {
                    "clean": False,
                    "n_mismatches": 0,
                    "balance_diff_cents": 9_000_000,
                    "escalation_exempt": False,
                },
                {"clean": False, "n_mismatches": 9, "escalation_exempt": True},
            ],
        )
        halts: list[tuple[str, str]] = []
        escalated = daily_reconcile._check_escalation(
            "equities_alpaca", 3, halt_fn=lambda s, reason: halts.append((s, reason))
        )
        assert escalated is True

    def test_append_history_creates_row(self, tmp_path: Path) -> None:
        daily_reconcile._append_history(
            "equities_alpaca",
            clean=False,
            n_mismatches=2,
            balance_diff_cents=500,
            escalation_exempt=True,
        )
        path = tmp_path / "data" / "reconciliation" / "equities_alpaca" / "_history.jsonl"
        assert path.exists()
        lines = path.read_text().splitlines()
        assert len(lines) == 1
        row = json.loads(lines[0])
        assert row["clean"] is False
        assert row["n_mismatches"] == 2
        assert row["balance_diff_cents"] == 500
        assert row["escalation_exempt"] is True
        assert "date" in row and "ts" in row


class TestMain:
    def test_no_targets_returns_zero(self) -> None:
        with patch.object(daily_reconcile, "DEFAULT_TARGETS", ()):
            rc = daily_reconcile.main([])
        assert rc == 0

    # DEFAULT_TARGETS is empty post-retirement (main short-circuits to 0 on no
    # targets — see test_no_targets_returns_zero), so these patch in a target to
    # exercise the reconcile_all → return-code path.
    _ONE_TARGET = (
        daily_reconcile.ReconcileTarget(name="t", config_path="x.toml", domain="equities"),
    )

    def test_clean_returns_zero(self) -> None:
        async def _all_clean(_targets):
            return 0

        with (
            patch.object(daily_reconcile, "DEFAULT_TARGETS", self._ONE_TARGET),
            patch.object(daily_reconcile, "reconcile_all", new=_all_clean),
        ):
            rc = daily_reconcile.main([])
        assert rc == 0

    def test_mismatch_returns_the_detection_code(self) -> None:
        """42, not 1 — 1 is Python's uncaught-exception status and means BROKE."""

        async def _has_mismatch(_targets):
            return 1

        with (
            patch.object(daily_reconcile, "DEFAULT_TARGETS", self._ONE_TARGET),
            patch.object(daily_reconcile, "reconcile_all", new=_has_mismatch),
        ):
            rc = daily_reconcile.main([])
        assert rc == 42
