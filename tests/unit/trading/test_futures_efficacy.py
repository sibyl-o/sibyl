"""Lever 2: futures-sleeve efficacy gate — returns derivation + PSR gate.

Mirrors tests/unit/research/test_strategy_tournament.py fixtures (the
``_edge_series`` helper + tmp_path json), since the gate reuses that module's
``_load_returns`` + ``probabilistic_sharpe_ratio``.
"""

from __future__ import annotations

import json
import math

from sibyl.trading.futures_efficacy import (
    futures_psr_passes,
    write_futures_returns,
)


def _edge_series(mean: float, std: float, n: int = 60) -> list[float]:
    """Deterministic daily returns with ~given mean/std (sinusoid dither).

    Mirror of tests/unit/research/test_strategy_tournament.py::_edge_series.
    """
    return [mean + std * math.sin(i * 1.3) for i in range(n)]


def _write_paper_futures_state(path, equities: list[int]) -> None:
    """Write a fake paper_futures_state.json with a pnl_history equity curve.

    Mirrors the checkpoint shape extract_returns_from_checkpoints reads:
    ``pnl_history`` is a list of ``{"ts": ..., "equity_cents": ...}`` (cents).
    One entry per UTC day so the daily aggregation keeps every point.
    """
    history = [
        {"ts": f"2026-01-{i + 1:02d}T00:00:00Z", "equity_cents": eq}
        for i, eq in enumerate(equities)
    ]
    path.write_text(json.dumps({"pnl_history": history}))


class TestWriteFuturesReturns:
    def test_write_returns_from_checkpoint(self, tmp_path) -> None:
        """A rising/falling pnl_history → futures_returns.json json array of
        the right length whose pct-changes match the equity curve."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        # Equity curve in cents: rises then dips → 4 pct-changes.
        equities = [1_000_000, 1_010_000, 1_020_100, 1_010_000, 1_030_000]
        _write_paper_futures_state(ckpt, equities)

        n = write_futures_returns(checkpoint_path=str(ckpt), out_path=str(out))

        assert n == len(equities) - 1
        written = json.loads(out.read_text())
        assert isinstance(written, list)
        assert len(written) == len(equities) - 1
        # Spot-check the pct-changes against the equity curve.
        expected = [equities[i + 1] / equities[i] - 1.0 for i in range(len(equities) - 1)]
        for got, exp in zip(written, expected, strict=True):
            assert math.isclose(got, exp, rel_tol=1e-9, abs_tol=1e-12)

    def test_missing_checkpoint_writes_empty_returns_zero(self, tmp_path) -> None:
        """No checkpoint → write [] and return 0 (fail-soft, never raises)."""
        out = tmp_path / "futures_returns.json"
        n = write_futures_returns(
            checkpoint_path=str(tmp_path / "does_not_exist.json"),
            out_path=str(out),
        )
        assert n == 0
        assert json.loads(out.read_text()) == []

    def test_single_point_history_writes_empty(self, tmp_path) -> None:
        """<2 equity points → can't form a return → [] and 0."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        _write_paper_futures_state(ckpt, [1_000_000])
        n = write_futures_returns(checkpoint_path=str(ckpt), out_path=str(out))
        assert n == 0
        assert json.loads(out.read_text()) == []


class TestFuturesPsrPasses:
    def test_psr_passes_strong_edge(self, tmp_path) -> None:
        """A strong positive edge over 60 returns → passes with PSR > 0.9."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.004, 0.004, n=60)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.5)
        assert passes is True
        assert psr is not None and psr > 0.9
        assert n == 60

    def test_psr_fails_too_few_returns(self, tmp_path) -> None:
        """10 returns < min_returns=30 → fail closed, psr None, n=10."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.004, 0.004, n=10)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.5)
        assert passes is False
        assert psr is None
        assert n == 10

    def test_psr_fails_zero_edge(self, tmp_path) -> None:
        """A ~zero-mean series scores PSR < 0.6 (the strategy_tournament
        zero-edge bound) → fails the gate (psr computed, not None).

        The deterministic sinusoid is not EXACTLY zero-Sharpe, so PSR lands
        just below the neutral region rather than below 0.5; we gate at the
        same 0.6 the tournament uses for its zero-edge case so this is an
        honest "no real edge → clamp" assertion."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.0, 0.01, n=60)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.6)
        assert passes is False
        assert psr is not None and psr < 0.6
        assert n == 60

    def test_missing_returns_file_fails_closed(self) -> None:
        """Nonexistent path → fail closed: (False, None, 0)."""
        passes, psr, n = futures_psr_passes(
            "/nonexistent/futures_returns.json", min_returns=30, min_psr=0.5
        )
        assert passes is False
        assert psr is None
        assert n == 0
