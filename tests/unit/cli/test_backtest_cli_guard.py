"""Tests for the walk-forward CLI PG-backed-domain guard (B2)."""

from __future__ import annotations

import pytest
import typer

from sibyl.cli.backtest_cli import walk_forward_impl


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl", "economics"])
def test_walk_forward_cli_rejects_pg_domain(domain: str) -> None:
    """`sibyl walk-forward nfl` (no --data-dir) must exit cleanly, not run the
    parquet backtester and silently produce a zeroed result."""
    with pytest.raises(typer.Exit) as exc:
        walk_forward_impl(
            domain=domain,
            model_dir="models/x",
            start="2026-01-01",
            end="2026-02-01",
            capital=10_000,
            cost=1,
            data_dir="",
            min_edge=3,
            kelly_cap=0.25,
            rebalance_days=1,
        )
    assert exc.value.exit_code == 2


def test_walk_forward_cli_allows_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-PG domains are unaffected by the guard (they reach the backtester)."""
    captured: dict[str, object] = {}

    class _FakeResult:
        days_traded = 0
        total_trades = 0
        total_return_pct = 0.0
        annualized_return_pct = 0.0
        sharpe_ratio = 0.0
        max_drawdown_pct = 0.0
        initial_capital_cents = 10_000
        final_equity_cents = 10_000
        win_rate = 0.0
        signals_generated = 0
        signals_approved = 0
        signals_blocked = 0
        equity_curve: list = []

    class _FakeBacktester:
        def __init__(self, config: object) -> None:
            captured["domain"] = getattr(config, "domain", None)

        async def run(self) -> _FakeResult:
            return _FakeResult()

    monkeypatch.setattr(
        "sibyl.backtesting.walk_forward_live.WalkForwardLiveBacktester", _FakeBacktester
    )
    # Should not raise typer.Exit(2) — crypto is not PG-backed.
    walk_forward_impl(
        domain="crypto",
        model_dir="models/crypto_v16b",
        start="2026-01-01",
        end="2026-02-01",
        capital=10_000,
        cost=1,
        data_dir="",
        min_edge=3,
        kelly_cap=0.25,
        rebalance_days=1,
    )
    assert captured["domain"] == "crypto"
