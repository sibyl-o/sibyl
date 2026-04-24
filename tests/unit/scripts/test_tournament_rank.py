"""Tests for scripts/tournament_rank.py — ranking, kill switch, promotion."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation

# Import the module by path (scripts/ isn't a package).
_MOD_PATH = Path(__file__).resolve().parents[3] / "scripts" / "tournament_rank.py"
_spec = importlib.util.spec_from_file_location("tournament_rank", _MOD_PATH)
assert _spec and _spec.loader
tournament_rank = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tournament_rank)  # type: ignore[union-attr]


cli = CliRunner()


# ----------------------------------------------------------------- fixtures


@pytest.fixture()
def tournament_toml(tmp_path: Path) -> Path:
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.crypto]]
name = "crypto_baseline"
model_id = "crypto_v16b"

[[variants.crypto]]
name = "crypto_challenger"
model_id = "crypto_v17x"
"""
    )
    return toml


@pytest.fixture()
def rec_queue_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ALL ``RecommendationQueue()`` instances to a test-local dir.

    DEFAULT_QUEUE_DIR and the __init__ default are both frozen at class
    definition time, so patching the module-level constant is not enough.
    We patch the default on the class itself so bare-constructor calls
    inside ``compute_leaderboard`` pick up our test dir.
    """
    qdir = tmp_path / "rec"
    qdir.mkdir(parents=True, exist_ok=True)
    from sibyl.monitoring import recommendations as recs_mod

    monkeypatch.setattr(recs_mod, "DEFAULT_QUEUE_DIR", qdir, raising=True)

    original_init = recs_mod.RecommendationQueue.__init__

    def patched_init(self, queue_dir=qdir):  # type: ignore[no-untyped-def]
        original_init(self, queue_dir)

    monkeypatch.setattr(recs_mod.RecommendationQueue, "__init__", patched_init)
    return qdir


def _fill(q: RecommendationQueue, *, strategy: str, pnl: int, ts: datetime) -> None:
    """Write a filled rec directly (bypassing .append which rewrites updated_at)."""
    import json as _json
    from dataclasses import asdict as _asdict

    s = ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rec = TradeRecommendation(
        request_id=f"rec-{strategy}-{ts.timestamp()}-{pnl}",
        strategy=strategy,
        ticker="BTC",
        side="BUY",
        qty=1.0,
        est_price=100.0,
        est_notional_usd=100.0,
        reason="test",
        confidence=0.7,
        risk_cents=100,
        status="filled",
        realized_pnl_cents=pnl,
        created_at=s,
        updated_at=s,
        expires_at=s,
    )
    q._path.parent.mkdir(parents=True, exist_ok=True)
    with open(q._path, "a") as f:
        f.write(_json.dumps(_asdict(rec), separators=(",", ":")) + "\n")


# -------------------------------------------------------------------- tests


def test_run_writes_snapshot_and_appends_jsonl(
    tmp_path: Path, tournament_toml: Path, rec_queue_dir: Path
) -> None:
    """`tournament_rank run` writes both the snapshot + JSONL audit file."""
    q = RecommendationQueue(queue_dir=rec_queue_dir)
    now = datetime.now(UTC)
    _fill(q, strategy="crypto_baseline", pnl=100, ts=now - timedelta(days=1))
    _fill(q, strategy="crypto_baseline", pnl=50, ts=now - timedelta(days=2))

    data_dir = tmp_path / "data" / "tournament"
    result = cli.invoke(
        tournament_rank.app,
        [
            "run",
            "--config",
            str(tournament_toml),
            "--data-dir",
            str(data_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    snap = json.loads((data_dir / "leaderboard_latest.json").read_text())
    assert any(r["name"] == "crypto_baseline" for r in snap["ranking"])
    jsonl_lines = (data_dir / "leaderboard.jsonl").read_text().splitlines()
    assert len(jsonl_lines) == 1
    assert json.loads(jsonl_lines[0])["ranking"][0]["domain"] == "crypto"


def test_dry_run_does_not_persist(
    tmp_path: Path, tournament_toml: Path, rec_queue_dir: Path
) -> None:
    """--dry-run skips all file writes, halt_file calls, and promotions."""
    data_dir = tmp_path / "data" / "tournament"
    result = cli.invoke(
        tournament_rank.app,
        [
            "run",
            "--config",
            str(tournament_toml),
            "--data-dir",
            str(data_dir),
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert not (data_dir / "leaderboard_latest.json").exists()
    assert not (data_dir / "leaderboard.jsonl").exists()


def test_kill_switch_trips_on_excess_dd(
    tmp_path: Path, tournament_toml: Path, rec_queue_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Variant with DD > halt_dd_pct triggers a halt_file write."""
    q = RecommendationQueue(queue_dir=rec_queue_dir)
    now = datetime.now(UTC)
    # Sequence: +50, -200 on a $1 bankroll => 250 cents drop / 1 * 100 = 2.5 => huge DD.
    _fill(q, strategy="crypto_baseline", pnl=50, ts=now - timedelta(days=2))
    _fill(q, strategy="crypto_baseline", pnl=-200, ts=now - timedelta(days=1))

    halted: list[tuple[str, str]] = []

    def fake_halt(name: str, reason: str) -> None:
        halted.append((name, reason))

    monkeypatch.setattr(tournament_rank, "halt_file", fake_halt)
    monkeypatch.setattr(tournament_rank, "is_halted", lambda _name: False)

    data_dir = tmp_path / "data" / "tournament"
    result = cli.invoke(
        tournament_rank.app,
        [
            "run",
            "--config",
            str(tournament_toml),
            "--data-dir",
            str(data_dir),
            "--halt-dd-pct",
            "0.0001",  # Trigger on any non-zero DD.
            "--bankroll-usd",
            "1.0",  # Scale up DD.
        ],
    )
    assert result.exit_code == 0, result.output
    assert any(name == "crypto_baseline" for name, _ in halted)


def test_promotion_triggers_after_consecutive_winning_weeks(
    tmp_path: Path, tournament_toml: Path, rec_queue_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 prior weeks of wins + an in-flight win => promote_consecutive_weeks=4 triggers."""
    data_dir = tmp_path / "data" / "tournament"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Seed 3 historical rows where crypto_challenger beats crypto_baseline on Sharpe.
    leaderboard_path = data_dir / "leaderboard.jsonl"
    with open(leaderboard_path, "w") as f:
        for i in range(3):
            row = {
                "ts": f"2026-04-{10 + i:02d}T05:30:00.000000Z",
                "ranking": [
                    {
                        "name": "crypto_challenger",
                        "domain": "crypto",
                        "model_id": "crypto_v17x",
                        "sharpe_30d": 2.0,
                        "realized_30d_cents": 500,
                        "max_dd_pct": 0.0,
                        "n_filled": 10,
                    },
                    {
                        "name": "crypto_baseline",
                        "domain": "crypto",
                        "model_id": "crypto_v16b",
                        "sharpe_30d": 1.0,
                        "realized_30d_cents": 200,
                        "max_dd_pct": 0.0,
                        "n_filled": 10,
                    },
                ],
            }
            f.write(json.dumps(row) + "\n")

    # Current-run fills: make challenger's 30d Sharpe exceed baseline's by > 5%.
    q = RecommendationQueue(queue_dir=rec_queue_dir)
    now = datetime.now(UTC)
    for i, pnl in enumerate([100, 110, 90, 105, 95, 120, 80, 115]):
        _fill(q, strategy="crypto_challenger", pnl=pnl, ts=now - timedelta(days=i + 1))
    for i, pnl in enumerate([10, 5, 20, 8, -30, 15, 0, 5]):
        _fill(q, strategy="crypto_baseline", pnl=pnl, ts=now - timedelta(days=i + 1))

    # Stub domain_production_models so it reports crypto_v16b as the prod model.
    monkeypatch.setattr(
        tournament_rank, "_domain_production_models", lambda: {"crypto": "crypto_v16b"}
    )

    promote_calls: list[tuple[str, str]] = []

    class FakeRegistry:
        def promote(self, model_id: str, status: str) -> None:
            promote_calls.append((model_id, status))

    with patch.object(tournament_rank, "_count_consecutive_wins", return_value=3):
        with patch("sibyl.models.registry.ModelRegistry", return_value=FakeRegistry()):
            result = cli.invoke(
                tournament_rank.app,
                [
                    "run",
                    "--config",
                    str(tournament_toml),
                    "--data-dir",
                    str(data_dir),
                    "--halt-dd-pct",
                    "1.0",  # Don't trip kill switch in this test.
                ],
            )
    assert result.exit_code == 0, result.output
    assert ("crypto_v17x", "shadow_production") in promote_calls


def test_atomic_writes_do_not_leave_tmp_files(
    tmp_path: Path, tournament_toml: Path, rec_queue_dir: Path
) -> None:
    """After a successful run, no .tmp sibling files remain."""
    data_dir = tmp_path / "data" / "tournament"
    result = cli.invoke(
        tournament_rank.app,
        [
            "run",
            "--config",
            str(tournament_toml),
            "--data-dir",
            str(data_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    leftover = list(data_dir.glob("*.tmp"))
    assert leftover == []
