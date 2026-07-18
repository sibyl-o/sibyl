"""Tests for the A/B tournament leaderboard rollup."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation
from sibyl.monitoring.tournament_leaderboard import (
    VariantStats,
    compute_leaderboard,
)

# ----------------------------------------------------------------- helpers


def _q(tmp_path: Path) -> RecommendationQueue:
    return RecommendationQueue(queue_dir=tmp_path / "rec")


def _write_rec_raw(q: RecommendationQueue, rec: TradeRecommendation) -> None:
    """Bypass RecommendationQueue.append (which stamps updated_at=now)
    and write the rec directly to preserve the caller's timestamp.
    """
    line = json.dumps(asdict(rec), separators=(",", ":")) + "\n"
    q._path.parent.mkdir(parents=True, exist_ok=True)
    with open(q._path, "a") as f:
        f.write(line)


def _cfg() -> dict[str, Any]:
    return {
        "variants": {
            "crypto": [
                {"name": "crypto_baseline", "model_id": "crypto_v16b"},
                {"name": "crypto_aggressive", "model_id": "crypto_v16b"},
            ],
            "equities": [
                {"name": "equities_baseline", "model_id": "equities_v7"},
            ],
        }
    }


def _make_rec(
    *,
    strategy: str,
    status: str = "filled",
    pnl_cents: int = 0,
    updated_at: datetime,
    request_id: str | None = None,
) -> TradeRecommendation:
    ts = updated_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return TradeRecommendation(
        request_id=request_id or f"rec-{strategy}-{id(updated_at)}",
        strategy=strategy,
        ticker="BTC",
        side="BUY",
        qty=1.0,
        est_price=100.0,
        est_notional_usd=100.0,
        reason="test",
        confidence=0.7,
        risk_cents=100,
        status=status,  # type: ignore[arg-type]
        realized_pnl_cents=pnl_cents,
        created_at=ts,
        updated_at=ts,
        expires_at=(updated_at + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )


# --------------------------------------------------------------------- tests


def test_empty_queue_returns_declared_variants_with_zeros(tmp_path: Path) -> None:
    """No recs => every configured variant appears with zeroed stats."""
    out = compute_leaderboard(_cfg(), _q(tmp_path))
    assert set(out.keys()) == {"crypto_baseline", "crypto_aggressive", "equities_baseline"}
    for v in out.values():
        assert v.n_filled == 0
        assert v.realized_7d_cents == 0
        assert v.realized_30d_cents == 0
        assert v.sharpe_7d == 0.0
        assert v.sharpe_30d == 0.0
        assert v.max_dd_pct == 0.0
        assert v.last_fill_at == ""


def test_splits_by_variant(tmp_path: Path) -> None:
    """Recs with distinct strategy tags land in distinct variants."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=500,
            updated_at=now - timedelta(hours=1),
            request_id="r1",
        ),
    )
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_aggressive",
            pnl_cents=-300,
            updated_at=now - timedelta(hours=1),
            request_id="r2",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    assert out["crypto_baseline"].realized_7d_cents == 500
    assert out["crypto_aggressive"].realized_7d_cents == -300
    assert out["equities_baseline"].realized_7d_cents == 0


def test_rolling_windows_exclude_old_fills(tmp_path: Path) -> None:
    """A fill 45 days ago does NOT land in the 30d window."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=100,
            updated_at=now - timedelta(days=45),
            request_id="old",
        ),
    )
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=200,
            updated_at=now - timedelta(days=10),
            request_id="mid",
        ),
    )
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=50,
            updated_at=now - timedelta(days=2),
            request_id="new",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    v = out["crypto_baseline"]
    # 7d includes only the -2d fill (50).
    assert v.realized_7d_cents == 50
    # 30d includes both -10d (200) and -2d (50) = 250.
    assert v.realized_30d_cents == 250
    # n_filled is a total count (we don't bucket it by window — all 3 fills count).
    assert v.n_filled == 3


def test_status_counts_only_filled(tmp_path: Path) -> None:
    """Pending / rejected / expired recs do NOT affect realized stats."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            status="pending",
            pnl_cents=999,
            updated_at=now,
            request_id="p1",
        ),
    )
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            status="rejected",
            pnl_cents=999,
            updated_at=now,
            request_id="p2",
        ),
    )
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            status="filled",
            pnl_cents=42,
            updated_at=now - timedelta(hours=1),
            request_id="p3",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    v = out["crypto_baseline"]
    assert v.n_filled == 1
    assert v.realized_7d_cents == 42


def test_sharpe_30d_zero_when_fewer_than_two_fills(tmp_path: Path) -> None:
    """Single fill => variance is undefined => Sharpe must be 0."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=100,
            updated_at=now - timedelta(days=1),
            request_id="only",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    assert out["crypto_baseline"].sharpe_30d == 0.0
    assert out["crypto_baseline"].sharpe_7d == 0.0


def test_sharpe_30d_positive_on_consistent_gains(tmp_path: Path) -> None:
    """Many positive-mean returns with small variance => positive Sharpe."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    # 10 fills, positive mean, some dispersion.
    for i, pnl in enumerate([50, 60, 40, 55, 65, 45, 50, 70, 40, 55]):
        _write_rec_raw(
            q,
            _make_rec(
                strategy="crypto_baseline",
                pnl_cents=pnl,
                updated_at=now - timedelta(days=i + 1),
                request_id=f"f{i}",
            ),
        )
    out = compute_leaderboard(_cfg(), q, now=now, bankroll_usd=100_000.0)
    assert out["crypto_baseline"].sharpe_30d > 0
    assert out["crypto_baseline"].realized_30d_cents == sum(
        [50, 60, 40, 55, 65, 45, 50, 70, 40, 55]
    )


def test_to_dict_json_safe(tmp_path: Path) -> None:
    """VariantStats.to_dict round-trips through json.dumps."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="crypto_baseline",
            pnl_cents=10,
            updated_at=now - timedelta(hours=1),
            request_id="x",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    blob = json.dumps({k: v.to_dict() for k, v in out.items()})
    parsed = json.loads(blob)
    assert parsed["crypto_baseline"]["realized_7d_cents"] == 10
    assert parsed["crypto_baseline"]["domain"] == "crypto"
    assert parsed["crypto_baseline"]["model_id"] == "crypto_v16b"


def test_unknown_strategy_in_queue_dropped_silently(tmp_path: Path) -> None:
    """Recs with strategies absent from the roster don't appear."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    _write_rec_raw(
        q,
        _make_rec(
            strategy="not_in_config",
            pnl_cents=9_999_999,
            updated_at=now,
            request_id="ghost",
        ),
    )
    out = compute_leaderboard(_cfg(), q, now=now)
    assert "not_in_config" not in out
    # The declared variants are still present.
    assert "crypto_baseline" in out


def test_max_dd_pct_on_losing_streak(tmp_path: Path) -> None:
    """Cumulative PnL dropping from peak produces positive max_dd_pct."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    # +100, +100, -300 => peak=200, trough=-100 => DD=300 cents over $100k bankroll = 0.003%.
    for i, pnl in enumerate([100, 100, -300]):
        _write_rec_raw(
            q,
            _make_rec(
                strategy="crypto_baseline",
                pnl_cents=pnl,
                updated_at=now - timedelta(days=3 - i),
                request_id=f"dd{i}",
            ),
        )
    out = compute_leaderboard(_cfg(), q, now=now, bankroll_usd=100_000.0)
    v = out["crypto_baseline"]
    assert v.max_dd_pct > 0
    # 300 cents / (100_000 * 100) = 3e-5.
    assert v.max_dd_pct == pytest.approx(3e-5, rel=1e-3)


def test_accepts_variants_section_directly(tmp_path: Path) -> None:
    """Passing just the inner ``{"crypto": [...]}`` dict also works."""
    q = _q(tmp_path)
    raw = _cfg()["variants"]
    out = compute_leaderboard(raw, q)
    assert set(out.keys()) == {
        "crypto_baseline",
        "crypto_aggressive",
        "equities_baseline",
    }


def test_variant_stats_is_dataclass() -> None:
    """VariantStats is a plain dataclass — supports asdict."""
    v = VariantStats(name="x", domain="crypto", model_id="m")
    d = v.to_dict()
    assert d["name"] == "x"
    assert d["domain"] == "crypto"
    assert d["n_filled"] == 0


# ------------------------------------------------------- lot-mult normalization
# Task #104 (PR #1409 follow-up): the SHARPE ranking series is computed on
# unit-size ("shadow") PnL — per-fill realized cents divided by the Thompson
# lot multiplier the trader applied at signal time — so nightly multiplier
# changes cannot contaminate the posterior. Cents totals + max-DD stay
# BOOK-REAL (the halt gate trips on the actual book).


def _make_rec_mult(
    *, strategy: str, pnl_cents: int, updated_at: datetime, lot_mult: float, request_id: str
) -> TradeRecommendation:
    rec = _make_rec(
        strategy=strategy, pnl_cents=pnl_cents, updated_at=updated_at, request_id=request_id
    )
    rec.lot_mult = lot_mult
    return rec


def test_sharpe_is_scale_invariant_under_stamped_multipliers(tmp_path: Path) -> None:
    """Two variants with IDENTICAL unit-size skill, one scaled 2x with the
    multiplier stamped → identical Sharpe, 2x book cents."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    pnls = [100, -50, 120, 80, -30]
    for i, p in enumerate(pnls):
        ts = now - timedelta(days=i + 1)
        _write_rec_raw(
            q,
            _make_rec_mult(
                strategy="crypto_baseline",
                pnl_cents=p,
                updated_at=ts,
                lot_mult=1.0,
                request_id=f"base-{i}",
            ),
        )
        _write_rec_raw(
            q,
            _make_rec_mult(
                strategy="crypto_aggressive",
                pnl_cents=p * 2,
                updated_at=ts,
                lot_mult=2.0,
                request_id=f"aggr-{i}",
            ),
        )
    out = compute_leaderboard(_cfg(), q, now=now)
    base, aggr = out["crypto_baseline"], out["crypto_aggressive"]
    assert aggr.sharpe_30d == pytest.approx(base.sharpe_30d)  # ranking metric: unit-size
    assert aggr.realized_30d_cents == 2 * base.realized_30d_cents  # book metric: real


def test_mixed_multipliers_within_window_normalize_per_fill(tmp_path: Path) -> None:
    """The contamination #104 exists to kill: same unit skill, but the
    multiplier CHANGED mid-window (2.0 then 0.5). Normalized Sharpe must equal
    the constant-multiplier variant's; raw-cents Sharpe would not."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    unit = [100, -50, 120, 80, -30, 60]
    mults = [2.0, 2.0, 2.0, 0.5, 0.5, 0.5]  # regime change mid-window
    for i, (p, m) in enumerate(zip(unit, mults, strict=True)):
        ts = now - timedelta(days=i + 1)
        _write_rec_raw(
            q,
            _make_rec_mult(
                strategy="crypto_baseline",
                pnl_cents=p,
                updated_at=ts,
                lot_mult=1.0,
                request_id=f"base-{i}",
            ),
        )
        _write_rec_raw(
            q,
            _make_rec_mult(
                strategy="crypto_aggressive",
                pnl_cents=round(p * m),
                updated_at=ts,
                lot_mult=m,
                request_id=f"aggr-{i}",
            ),
        )
    out = compute_leaderboard(_cfg(), q, now=now)
    assert out["crypto_aggressive"].sharpe_30d == pytest.approx(out["crypto_baseline"].sharpe_30d)


def test_legacy_rows_without_lot_mult_default_to_unscaled(tmp_path: Path) -> None:
    """Rows persisted before the field existed load with lot_mult=1.0 (the
    field-tolerant loader) and rank exactly as before."""
    q = _q(tmp_path)
    now = datetime.now(UTC)
    rec = _make_rec(
        strategy="crypto_baseline",
        pnl_cents=100,
        updated_at=now - timedelta(days=1),
        request_id="legacy-1",
    )
    row = asdict(rec)
    del row["lot_mult"]  # simulate a pre-#104 JSONL line
    row["some_future_field"] = "ignored"  # and a POST-#104 unknown key (rollback tolerance)
    q._path.parent.mkdir(parents=True, exist_ok=True)
    with open(q._path, "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")
    state = q.current_state()
    assert state["legacy-1"].lot_mult == 1.0
    out = compute_leaderboard(_cfg(), q, now=now)
    assert out["crypto_baseline"].realized_30d_cents == 100


def test_rec_create_carries_lot_mult_and_guards_nonpositive() -> None:
    rec = TradeRecommendation.create(
        strategy="crypto_baseline",
        ticker="X",
        side="BUY",
        qty=2.0,
        est_price=1.0,
        reason="t",
        confidence=0.5,
        risk_cents=0,
        lot_mult=1.8,
    )
    assert rec.lot_mult == 1.8
    bad = TradeRecommendation.create(
        strategy="crypto_baseline",
        ticker="X",
        side="BUY",
        qty=2.0,
        est_price=1.0,
        reason="t",
        confidence=0.5,
        risk_cents=0,
        lot_mult=0.0,
    )
    assert bad.lot_mult == 1.0  # non-positive → unscaled, never a divide-by-zero
