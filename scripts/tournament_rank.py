"""Rank A/B tournament variants and trip kill switches / promote winners.

Cron entrypoint (typically a nightly systemd timer):

    sibyl-tournament-rank.service  ->  python scripts/tournament_rank.py run

Pipeline
--------
1. Load ``configs/tournament.toml`` to get the canonical roster of variants.
2. Walk ``data/tournament/<name>/paper_state.json`` for any extra variant
   metadata (we tolerate it being missing — the rec queue is the source
   of truth for PnL).
3. Build per-variant stats via :func:`compute_leaderboard`.
4. Append a one-row JSONL record to ``data/tournament/leaderboard.jsonl``
   (audit trail of every ranking run).
5. Atomically write ``data/tournament/leaderboard_latest.json`` (consumed
   by the dashboard's ``/api/tournament`` endpoint).
6. For each variant whose 30d max_dd_pct exceeds ``--halt-dd-pct``
   (default 0.15), trip the kill switch via
   :func:`sibyl.monitoring.strategy_kill_switch.halt_file`.
7. For each variant that has beaten its domain's current ``production``
   model on 30d Sharpe by ≥ ``--promote-threshold-pct`` (default 5%) for
   ``--promote-consecutive-weeks`` (default 4) consecutive weekly ranks,
   call ``registry.promote(model_id, "shadow_production")``.

Idempotency: re-running on the same day appends another row to the
JSONL but the latest snapshot just gets overwritten. Promotions are
no-ops if the model is already at shadow_production / production.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

from sibyl.monitoring.recommendations import RecommendationQueue
from sibyl.monitoring.strategy_kill_switch import halt_file, is_halted
from sibyl.monitoring.tournament_leaderboard import (
    VariantStats,
    compute_leaderboard,
)

app = typer.Typer(help="Rank tournament variants + trip kill / promote winners.")


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOURNAMENT_TOML = REPO_ROOT / "configs" / "tournament.toml"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "tournament"


# --------------------------------------------------------------------- IO


def _load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Tournament config not found: {path}")
    with open(path, "rb") as f:
        return tomllib.load(f)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    tmp.replace(path)


def _atomic_append_jsonl(path: Path, row: dict[str, Any]) -> None:
    """Append-only JSONL with O_APPEND so concurrent writers don't tear."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, separators=(",", ":")) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


# ----------------------------------------------------------------- promotion


def _count_consecutive_wins(
    leaderboard_path: Path,
    *,
    variant_name: str,
    domain_production_model: str,
    threshold_pct: float,
    required_weeks: int,
    sharpe_field: str = "sharpe_30d",
) -> int:
    """Walk the most recent N rows of leaderboard.jsonl backwards.

    Returns the number of consecutive most-recent rows in which
    ``variant_name`` beat the variant whose ``model_id ==
    domain_production_model`` on ``sharpe_field`` by ≥ ``threshold_pct``.

    Stops counting at the first row that breaks the streak (or the first
    row where the production model is missing — we conservatively treat
    that as a non-win).
    """
    if not leaderboard_path.exists():
        return 0
    rows: list[dict[str, Any]] = []
    for line in leaderboard_path.read_text().splitlines()[-required_weeks * 8 :]:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    streak = 0
    for row in reversed(rows):
        rankings = {r["name"]: r for r in row.get("ranking", [])}
        cand = rankings.get(variant_name)
        if cand is None:
            break
        # Find the production-model variant in the same row.
        prod_row = None
        for r in row.get("ranking", []):
            if r.get("model_id") == domain_production_model:
                prod_row = r
                break
        if prod_row is None or prod_row["name"] == variant_name:
            break
        prod_sharpe = float(prod_row.get(sharpe_field, 0.0) or 0.0)
        cand_sharpe = float(cand.get(sharpe_field, 0.0) or 0.0)
        if prod_sharpe <= 0:
            # Avoid division by zero / dirty comparison; require absolute
            # improvement of at least threshold * |prod| or, if prod≤0,
            # any positive Sharpe at all.
            if cand_sharpe > threshold_pct:
                streak += 1
                continue
            break
        if cand_sharpe >= prod_sharpe * (1.0 + threshold_pct):
            streak += 1
        else:
            break
    return streak


# ----------------------------------------------------------------- core run


def _to_ranking_row(stats: dict[str, VariantStats]) -> list[dict[str, Any]]:
    """Stable, JSON-friendly list ordered by 30d Sharpe descending."""
    rows = [s.to_dict() for s in stats.values()]
    rows.sort(key=lambda r: (-r["sharpe_30d"], -r["realized_30d_cents"]))
    return rows


def _domain_production_models() -> dict[str, str]:
    """``{domain: production_model_id}`` — best-effort, never raises."""
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()
        out: dict[str, str] = {}
        for entry in registry.list_all():
            if entry.status == "production":
                out[entry.domain] = entry.model_id
        return out
    except Exception:  # noqa: BLE001 — never crash the cron on a registry read
        return {}


@app.command()
def run(
    config_path: Path = typer.Option(
        DEFAULT_TOURNAMENT_TOML, "--config", "-c", help="tournament.toml path"
    ),
    data_dir: Path = typer.Option(
        DEFAULT_DATA_DIR, "--data-dir", "-d", help="root of data/tournament/"
    ),
    halt_dd_pct: float = typer.Option(
        0.15,
        "--halt-dd-pct",
        help="30d max-DD threshold above which a variant is auto-halted.",
    ),
    promote_threshold_pct: float = typer.Option(
        0.05,
        "--promote-threshold-pct",
        help="Sharpe lift over current production required to count as a win.",
    ),
    promote_consecutive_weeks: int = typer.Option(
        4,
        "--promote-consecutive-weeks",
        help="Number of consecutive winning weeks before promoting to shadow_production.",
    ),
    bankroll_usd: float = typer.Option(
        100_000.0, "--bankroll-usd", help="Per-variant bankroll for Sharpe / DD scaling."
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Compute + print the ranking, but do not persist files, halt, or promote.",
    ),
) -> None:
    """Compute the leaderboard, persist it, trip kill, promote winners."""
    cfg = _load_config(config_path)
    queue = RecommendationQueue()
    stats = compute_leaderboard(cfg, queue, bankroll_usd=bankroll_usd)
    ranking = _to_ranking_row(stats)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    halted: list[dict[str, Any]] = []
    promoted: list[dict[str, Any]] = []
    domain_prod = _domain_production_models()

    # 1. Kill-switch trips.
    for r in ranking:
        if r["max_dd_pct"] > halt_dd_pct and not is_halted(r["name"]):
            reason = (
                f"tournament_dd={r['max_dd_pct'] * 100:.1f}% "
                f"> halt_threshold={halt_dd_pct * 100:.0f}% (30d window)"
            )
            if not dry_run:
                halt_file(r["name"], reason)
            halted.append({"name": r["name"], "reason": reason, "dry_run": dry_run})

    # 2. Promotion check — needs the historical leaderboard to be present.
    leaderboard_path = data_dir / "leaderboard.jsonl"
    snapshot_path = data_dir / "leaderboard_latest.json"
    for r in ranking:
        domain = r["domain"]
        prod_model_id = domain_prod.get(domain, "")
        # Skip the production model itself (would compare against itself).
        if not prod_model_id or r["model_id"] == prod_model_id:
            continue
        wins = _count_consecutive_wins(
            leaderboard_path,
            variant_name=r["name"],
            domain_production_model=prod_model_id,
            threshold_pct=promote_threshold_pct,
            required_weeks=promote_consecutive_weeks,
        )
        if wins + 1 >= promote_consecutive_weeks:
            # The +1 accounts for the in-flight rank (not yet on disk).
            cand_sharpe = r["sharpe_30d"]
            prod_row = next((x for x in ranking if x.get("model_id") == prod_model_id), None)
            prod_sharpe = (prod_row or {}).get("sharpe_30d", 0.0)
            beats = (
                cand_sharpe > prod_sharpe * (1.0 + promote_threshold_pct)
                if prod_sharpe > 0
                else cand_sharpe > promote_threshold_pct
            )
            if not beats:
                continue
            if not dry_run:
                try:
                    from sibyl.models.registry import ModelRegistry

                    ModelRegistry().promote(r["model_id"], "shadow_production")
                except Exception as exc:  # noqa: BLE001 — never crash the cron
                    promoted.append(
                        {
                            "name": r["name"],
                            "model_id": r["model_id"],
                            "error": str(exc),
                        }
                    )
                    continue
            promoted.append(
                {
                    "name": r["name"],
                    "model_id": r["model_id"],
                    "wins": wins + 1,
                    "dry_run": dry_run,
                }
            )

    # 3. Persistence (after halt/promote so the new row reflects them).
    record = {
        "ts": now,
        "halt_dd_pct": halt_dd_pct,
        "promote_threshold_pct": promote_threshold_pct,
        "ranking": ranking,
        "halted": halted,
        "promoted": promoted,
    }
    if not dry_run:
        _atomic_append_jsonl(leaderboard_path, record)
        _atomic_write_text(snapshot_path, json.dumps(record, indent=2) + "\n")

    # 4. Thompson-weighted lot allocation (SSL #3) — winners get more
    # lots next cycle. Uniform fallback is built into the consumer
    # helper, so a write failure here is non-fatal.
    if not dry_run:
        try:
            from sibyl.trading.tournament_bandit import update_allocation_weights

            update_allocation_weights(
                ranking,
                path=data_dir / "allocation_weights.json",
                ts=now,
            )
        except Exception as exc:  # noqa: BLE001 — never crash ranker
            typer.echo(f"warning: allocation_weights write failed: {exc}", err=True)

    typer.echo(f"ranked {len(ranking)} variant(s); halted={len(halted)} promoted={len(promoted)}")
    for r in ranking:
        typer.echo(
            f"  {r['name']:30s} domain={r['domain']:8s} sharpe_30d={r['sharpe_30d']:+.3f}"
            f"  dd_30d={r['max_dd_pct'] * 100:5.2f}%  fills={r['n_filled']}"
        )


@app.command()
def status(
    data_dir: Path = typer.Option(
        DEFAULT_DATA_DIR, "--data-dir", "-d", help="root of data/tournament/"
    ),
) -> None:
    """Print the most recent leaderboard snapshot."""
    snapshot_path = data_dir / "leaderboard_latest.json"
    if not snapshot_path.exists():
        typer.echo("no leaderboard yet")
        return
    payload = json.loads(snapshot_path.read_text())
    typer.echo(f"last_updated: {payload.get('ts', '')}")
    for r in payload.get("ranking", []):
        typer.echo(
            f"  {r['name']:30s} sharpe_30d={r['sharpe_30d']:+.3f}"
            f"  dd={r['max_dd_pct'] * 100:5.2f}%  fills={r['n_filled']}"
        )


def main() -> None:  # pragma: no cover
    try:
        app()
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
