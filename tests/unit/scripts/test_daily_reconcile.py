"""Tests for scripts/daily_reconcile.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "daily_reconcile.py"
_spec = importlib.util.spec_from_file_location("daily_reconcile", _SCRIPT)
assert _spec is not None and _spec.loader is not None
daily_reconcile = importlib.util.module_from_spec(_spec)
sys.modules["daily_reconcile"] = daily_reconcile
_spec.loader.exec_module(daily_reconcile)


class TestReconcileTarget:
    def test_default_targets_nonempty(self) -> None:
        assert len(daily_reconcile.DEFAULT_TARGETS) >= 1

    def test_default_targets_have_required_fields(self) -> None:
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
    @pytest.mark.asyncio
    async def test_all_clean_returns_zero(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(return_value=("equities_alpaca", True, "summary")),
        ):
            n = await daily_reconcile.reconcile_all(daily_reconcile.DEFAULT_TARGETS)
        assert n == 0

    @pytest.mark.asyncio
    async def test_one_unclean_increments(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(return_value=("equities_alpaca", False, "summary")),
        ):
            n = await daily_reconcile.reconcile_all(daily_reconcile.DEFAULT_TARGETS)
        assert n == 1

    @pytest.mark.asyncio
    async def test_exception_counted_as_mismatch(self) -> None:
        with patch.object(
            daily_reconcile,
            "reconcile_one",
            new=AsyncMock(side_effect=RuntimeError("kaboom")),
        ):
            n = await daily_reconcile.reconcile_all(daily_reconcile.DEFAULT_TARGETS)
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


class TestMain:
    def test_no_targets_returns_zero(self) -> None:
        with patch.object(daily_reconcile, "DEFAULT_TARGETS", ()):
            rc = daily_reconcile.main([])
        assert rc == 0

    def test_clean_returns_zero(self) -> None:
        async def _all_clean(_targets):
            return 0

        with patch.object(daily_reconcile, "reconcile_all", new=_all_clean):
            rc = daily_reconcile.main([])
        assert rc == 0

    def test_mismatch_returns_one(self) -> None:
        async def _has_mismatch(_targets):
            return 1

        with patch.object(daily_reconcile, "reconcile_all", new=_has_mismatch):
            rc = daily_reconcile.main([])
        assert rc == 1
