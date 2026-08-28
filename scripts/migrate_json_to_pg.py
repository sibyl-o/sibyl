"""One-time migration: JSON files -> PostgreSQL.

Moves model registry, research registry, paper trading state, and
allocation state from flat JSON files into the tables defined by
migrations/versions/003_registries_and_state.py.

Usage:
    uv run python scripts/migrate_json_to_pg.py
    uv run python scripts/migrate_json_to_pg.py --dry-run
    uv run python scripts/migrate_json_to_pg.py --verify
    uv run python scripts/migrate_json_to_pg.py --reverse
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg2.extras
from rich.console import Console
from rich.table import Table

from sibyl.db import get_db

console = Console()

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ── Helpers ──────────────────────────────────────────────────────────


def _load_json(path: Path) -> dict[str, Any] | None:
    """Load a JSON file, returning None with a warning if missing/corrupt."""
    if not path.exists():
        console.print(f"  [yellow]SKIP[/yellow] {path.relative_to(PROJECT_ROOT)} (not found)")
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        console.print(f"  [red]ERROR[/red] {path.relative_to(PROJECT_ROOT)}: {exc}")
        return None


def _write_json(path: Path, data: Any) -> None:
    """Write pretty-printed JSON to a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")
    console.print(f"  [green]WROTE[/green] {path.relative_to(PROJECT_ROOT)}")


def _ts(val: str | None) -> str | None:
    """Pass through timestamp strings (psycopg2 handles ISO-8601)."""
    return val if val else None


def _jb(val: Any) -> psycopg2.extras.Json | None:
    """Wrap a Python object for insertion into a JSONB column."""
    if val is None:
        return None
    return psycopg2.extras.Json(val)


def _int_or_none(val: Any) -> int | None:
    """Coerce to int, returning None for non-numeric values."""
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _priority(val: Any) -> int:
    """Coerce a research-item priority to the 1-5 range the DB CHECK allows.

    Handles the two shapes seen in the JSON registry: plain ints (1-5, where 5
    is the lowest 'backlog' tier) and ``"P1"``-``"P4"`` strings. Unparseable
    values default to 3 (mid). Clamped to 1-5 defensively.
    """
    if isinstance(val, str):
        val = val.strip().lstrip("Pp")
    try:
        p = int(val)
    except (ValueError, TypeError):
        return 3
    return max(1, min(5, p))


def _state_id_from_filename(filename: str) -> str:
    """Derive state_id from filename: paper_economics_state.json -> economics."""
    m = re.match(r"paper_(.+)_state\.json$", filename)
    return m.group(1) if m else filename.replace(".json", "")


def _domain_from_state_id(state_id: str) -> str:
    """Best-effort domain from state_id.

    Maps compound names like 'mm_economics' -> 'economics',
    'weather_fx' -> 'weather', 'harvester' -> 'crypto'.
    """
    mapping = {
        "economics": "economics",
        "mm_economics": "economics",
        "crypto": "crypto",
        "harvester": "crypto",
        "mlb": "mlb",
        "nhl": "nhl",
        "weather_fx": "weather",
        "vrp": "crypto",
        "nfl": "nfl",
    }
    return mapping.get(state_id, state_id.split("_")[0])


# ── Model Registry ──────────────────────────────────────────────────


def migrate_models(models_dir: Path, *, dry_run: bool) -> int:
    """Migrate models/registry.json -> model_registry table."""
    console.rule("[bold]Model Registry[/bold]")
    path = models_dir / "registry.json"
    data = _load_json(path)
    if data is None:
        return 0

    count = len(data)
    console.print(f"  Found [cyan]{count}[/cyan] models in {path.relative_to(PROJECT_ROOT)}")
    if dry_run:
        for mid in data:
            console.print(f"    [dim]would upsert[/dim] {mid}")
        return count

    db = get_db()
    with db.transaction() as conn:
        with conn.cursor() as cur:
            for model_id, m in data.items():
                cur.execute(
                    """
                    INSERT INTO model_registry (
                        model_id, domain, version, path, status,
                        trained_at, registered_at, n_features, features,
                        n_features_original, assets, val_year, n_train, n_val,
                        metrics, platt, feature_importance, hyperparams,
                        model_size_bytes, description, parent_version, tags
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (model_id) DO UPDATE SET
                        domain              = EXCLUDED.domain,
                        version             = EXCLUDED.version,
                        path                = EXCLUDED.path,
                        status              = EXCLUDED.status,
                        trained_at          = EXCLUDED.trained_at,
                        registered_at       = EXCLUDED.registered_at,
                        n_features          = EXCLUDED.n_features,
                        features            = EXCLUDED.features,
                        n_features_original = EXCLUDED.n_features_original,
                        assets              = EXCLUDED.assets,
                        val_year            = EXCLUDED.val_year,
                        n_train             = EXCLUDED.n_train,
                        n_val               = EXCLUDED.n_val,
                        metrics             = EXCLUDED.metrics,
                        platt               = EXCLUDED.platt,
                        feature_importance  = EXCLUDED.feature_importance,
                        hyperparams         = EXCLUDED.hyperparams,
                        model_size_bytes    = EXCLUDED.model_size_bytes,
                        description         = EXCLUDED.description,
                        parent_version      = EXCLUDED.parent_version,
                        tags                = EXCLUDED.tags
                    """,
                    (
                        model_id,
                        m.get("domain", ""),
                        _int_or_none(m.get("version")) or 0,
                        m.get("path", ""),
                        m.get("status", "experimental"),
                        _ts(m.get("trained_at")),
                        _ts(m.get("registered_at")) or datetime.now(timezone.utc).isoformat(),
                        _int_or_none(m.get("n_features")) or 0,
                        _jb(m.get("features") or []),
                        _int_or_none(m.get("n_features_original")),
                        _jb(m.get("assets") or []),
                        _int_or_none(m.get("val_year")),
                        _int_or_none(m.get("n_train")),
                        _int_or_none(m.get("n_val")),
                        _jb(m.get("metrics") or {}),
                        _jb(m.get("platt")),
                        _jb(m.get("feature_importance")),
                        _jb(m.get("hyperparams")),
                        _int_or_none(m.get("model_size_bytes")) or 0,
                        m.get("description", ""),
                        m.get("parent_version"),
                        _jb(m.get("tags") or []),
                    ),
                )
    console.print(f"  [green]OK[/green] Upserted {count} models")
    return count


def export_models(models_dir: Path) -> int:
    """Export model_registry table -> models/registry.json."""
    console.rule("[bold]Model Registry (reverse)[/bold]")
    db = get_db()
    rows = db.fetch_all_dicts("SELECT * FROM model_registry ORDER BY model_id")
    if not rows:
        console.print("  [yellow]No rows[/yellow] in model_registry")
        return 0

    out: dict[str, Any] = {}
    for r in rows:
        mid = r["model_id"]
        out[mid] = {
            "domain": r["domain"],
            "version": r["version"],
            "path": r["path"],
            "status": r["status"],
            "trained_at": r["trained_at"].isoformat() if r["trained_at"] else None,
            "registered_at": r["registered_at"].isoformat() if r["registered_at"] else None,
            "n_features": r["n_features"],
            "features": r["features"],
            "n_features_original": r["n_features_original"],
            "assets": r["assets"],
            "val_year": r["val_year"],
            "n_train": r["n_train"],
            "n_val": r["n_val"],
            "metrics": r["metrics"] or {},
            "platt": r["platt"],
            "feature_importance": r["feature_importance"],
            "hyperparams": r["hyperparams"],
            "model_size_bytes": r["model_size_bytes"],
            "description": r["description"],
            "parent_version": r["parent_version"],
            "tags": r.get("tags") or [],
        }
    _write_json(models_dir / "registry.json", out)
    console.print(f"  [green]OK[/green] Exported {len(out)} models")
    return len(out)


# ── Research Registry ────────────────────────────────────────────────


def migrate_research(research_dir: Path, *, dry_run: bool) -> int:
    """Migrate research/index.json + categories/*.json -> research_registry."""
    console.rule("[bold]Research Registry[/bold]")
    index_path = research_dir / "index.json"
    index = _load_json(index_path)
    if index is None:
        return 0

    categories = index.get("categories", {})
    total = 0
    items: dict[str, dict[str, Any]] = {}

    for cat_name, cat_file in categories.items():
        cat_path = research_dir / "categories" / cat_file
        cat_data = _load_json(cat_path)
        if cat_data is None:
            continue
        for item_id, item in cat_data.items():
            item["category"] = item.get("category", cat_name)
            items[item_id] = item

    total = len(items)
    console.print(
        f"  Found [cyan]{total}[/cyan] research items across "
        f"[cyan]{len(categories)}[/cyan] categories"
    )
    if dry_run:
        for iid in list(items)[:10]:
            console.print(f"    [dim]would upsert[/dim] {iid}")
        if total > 10:
            console.print(f"    [dim]... and {total - 10} more[/dim]")
        return total

    db = get_db()
    with db.transaction() as conn:
        with conn.cursor() as cur:
            for item_id, item in items.items():
                # implemented_in_session is INTEGER in schema but string in
                # data ("B5", "Phase6", etc.).  Store NULL for non-numeric.
                session_val = _int_or_none(item.get("implemented_in_session"))
                cur.execute(
                    """
                    INSERT INTO research_registry (
                        item_id, title, category, status, priority,
                        effort, ev_impact, papers, code_targets,
                        depends_on, blocks, new_deps, domains,
                        notes_file, proposed_at, evaluated_at,
                        implemented_at, implemented_in_session, benchmark
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s
                    )
                    ON CONFLICT (item_id) DO UPDATE SET
                        title                   = EXCLUDED.title,
                        category                = EXCLUDED.category,
                        status                  = EXCLUDED.status,
                        priority                = EXCLUDED.priority,
                        effort                  = EXCLUDED.effort,
                        ev_impact               = EXCLUDED.ev_impact,
                        papers                  = EXCLUDED.papers,
                        code_targets            = EXCLUDED.code_targets,
                        depends_on              = EXCLUDED.depends_on,
                        blocks                  = EXCLUDED.blocks,
                        new_deps                = EXCLUDED.new_deps,
                        domains                 = EXCLUDED.domains,
                        notes_file              = EXCLUDED.notes_file,
                        proposed_at             = EXCLUDED.proposed_at,
                        evaluated_at            = EXCLUDED.evaluated_at,
                        implemented_at          = EXCLUDED.implemented_at,
                        implemented_in_session  = EXCLUDED.implemented_in_session,
                        benchmark               = EXCLUDED.benchmark
                    """,
                    (
                        item_id,
                        item.get("title", ""),
                        item.get("category", ""),
                        item.get("status", "proposed"),
                        _priority(item.get("priority")),
                        item.get("effort", "medium"),
                        item.get("ev_impact", "moderate"),
                        _jb(item.get("papers") or []),
                        _jb(item.get("code_targets") or []),
                        _jb(item.get("depends_on") or []),
                        _jb(item.get("blocks") or []),
                        _jb(item.get("new_deps") or []),
                        _jb(item.get("domains") or []),
                        item.get("notes_file") or "",  # coerce null -> '' (NOT NULL col)
                        _ts(item.get("proposed_at")),
                        _ts(item.get("evaluated_at")),
                        _ts(item.get("implemented_at")),
                        session_val,
                        _jb(item.get("benchmark")),
                    ),
                )
    console.print(f"  [green]OK[/green] Upserted {total} research items")
    return total


def export_research(research_dir: Path) -> int:
    """Export research_registry table -> research/index.json + categories/*.json."""
    console.rule("[bold]Research Registry (reverse)[/bold]")
    db = get_db()
    rows = db.fetch_all_dicts("SELECT * FROM research_registry ORDER BY item_id")
    if not rows:
        console.print("  [yellow]No rows[/yellow] in research_registry")
        return 0

    # Group by category
    categories: dict[str, dict[str, Any]] = {}
    for r in rows:
        cat = r["category"]
        if cat not in categories:
            categories[cat] = {}
        item: dict[str, Any] = {
            "title": r["title"],
            "category": r["category"],
            "status": r["status"],
            "priority": r["priority"],
            "effort": r["effort"],
            "ev_impact": r["ev_impact"],
            "papers": r["papers"] or [],
            "code_targets": r["code_targets"] or [],
            "depends_on": r["depends_on"] or [],
            "blocks": r["blocks"] or [],
            "new_deps": r["new_deps"] or [],
            "domains": r["domains"] or [],
            "notes_file": r["notes_file"],
            "proposed_at": r["proposed_at"].isoformat() if r["proposed_at"] else None,
            "evaluated_at": r["evaluated_at"].isoformat() if r["evaluated_at"] else None,
            "implemented_at": r["implemented_at"].isoformat() if r["implemented_at"] else None,
            "implemented_in_session": r["implemented_in_session"],
            "benchmark": r["benchmark"],
        }
        categories[cat][r["item_id"]] = item

    # Write category files
    cat_dir = research_dir / "categories"
    cat_dir.mkdir(parents=True, exist_ok=True)
    index_cats: dict[str, str] = {}
    for cat_name, cat_items in sorted(categories.items()):
        filename = f"{cat_name}.json"
        index_cats[cat_name] = filename
        _write_json(cat_dir / filename, cat_items)

    # Write index
    stats: dict[str, int] = {"total": len(rows)}
    for status in ("implemented", "proposed", "superseded", "evaluating", "rejected", "deferred"):
        cnt = sum(1 for r in rows if r["status"] == status)
        if cnt:
            stats[status] = cnt
    _write_json(research_dir / "index.json", {"categories": index_cats, "stats": stats})
    console.print(
        f"  [green]OK[/green] Exported {len(rows)} research items across {len(categories)} categories"
    )
    return len(rows)


# ── Paper Trading State ──────────────────────────────────────────────


def migrate_paper_state(data_dir: Path, *, dry_run: bool) -> int:
    """Migrate data/paper_*_state.json -> paper_trading_state + child tables."""
    console.rule("[bold]Paper Trading State[/bold]")
    state_files = sorted(data_dir.glob("paper_*_state.json"))
    if not state_files:
        console.print("  [yellow]No paper state files found[/yellow]")
        return 0

    console.print(f"  Found [cyan]{len(state_files)}[/cyan] paper state files")
    total_positions = 0
    total_pnl = 0
    total_orders = 0

    for sf in state_files:
        data = _load_json(sf)
        if data is None:
            continue

        state_id = _state_id_from_filename(sf.name)
        domain = _domain_from_state_id(state_id)
        positions = data.get("positions") or {}
        pnl_history = data.get("pnl_history") or []
        tracked_orders = data.get("tracked_orders") or []

        n_pos = len(positions)
        n_pnl = len(pnl_history)
        n_ord = len(tracked_orders)
        total_positions += n_pos
        total_pnl += n_pnl
        total_orders += n_ord

        console.print(
            f"  [bold]{state_id}[/bold] ({domain}): "
            f"{n_pos} positions, {n_pnl} pnl snapshots, {n_ord} tracked orders"
        )

        if dry_run:
            continue

        db = get_db()
        with db.transaction() as conn:
            with conn.cursor() as cur:
                # Upsert state row
                cur.execute(
                    """
                    INSERT INTO paper_trading_state (
                        state_id, domain, initial_equity_cents, cash_cents,
                        realized_pnl_cents, unrealized_pnl_cents,
                        day_start_equity_cents, trade_count, winning_trades,
                        start_time, kill_switch, drawdown, extras
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (state_id) DO UPDATE SET
                        domain                  = EXCLUDED.domain,
                        initial_equity_cents    = EXCLUDED.initial_equity_cents,
                        cash_cents              = EXCLUDED.cash_cents,
                        realized_pnl_cents      = EXCLUDED.realized_pnl_cents,
                        unrealized_pnl_cents    = EXCLUDED.unrealized_pnl_cents,
                        day_start_equity_cents  = EXCLUDED.day_start_equity_cents,
                        trade_count             = EXCLUDED.trade_count,
                        winning_trades          = EXCLUDED.winning_trades,
                        start_time              = EXCLUDED.start_time,
                        kill_switch             = EXCLUDED.kill_switch,
                        drawdown                = EXCLUDED.drawdown,
                        extras                  = EXCLUDED.extras
                    """,
                    (
                        state_id,
                        domain,
                        _int_or_none(data.get("initial_equity_cents")) or 0,
                        _int_or_none(data.get("cash_cents")),
                        _int_or_none(data.get("realized_pnl_cents")) or 0,
                        _int_or_none(data.get("unrealized_pnl_cents")) or 0,
                        _int_or_none(data.get("day_start_equity_cents")),
                        _int_or_none(data.get("trade_count")) or 0,
                        _int_or_none(data.get("winning_trades")) or 0,
                        _ts(data.get("start_time")),
                        _jb(data.get("kill_switch") or {}),
                        _jb(data.get("drawdown") or {}),
                        _jb(
                            {
                                k: v
                                for k, v in data.items()
                                if k
                                not in {
                                    "initial_equity_cents",
                                    "cash_cents",
                                    "realized_pnl_cents",
                                    "unrealized_pnl_cents",
                                    "day_start_equity_cents",
                                    "trade_count",
                                    "winning_trades",
                                    "positions",
                                    "pnl_history",
                                    "kill_switch",
                                    "drawdown",
                                    "tracked_orders",
                                    "start_time",
                                }
                            }
                        ),
                    ),
                )

                # Positions: delete-then-insert for this state_id
                cur.execute(
                    "DELETE FROM paper_trading_positions WHERE state_id = %s",
                    (state_id,),
                )
                for contract_id, pos in positions.items():
                    if not isinstance(pos, dict):
                        # Defensive: some legacy/malformed paper states (observed in
                        # copy_trader) store a bare scalar where a position dict is
                        # expected. Skip it rather than abort the whole migration —
                        # the model + research registries have already committed by now.
                        console.print(
                            f"  [yellow]SKIP[/yellow] {state_id}/{contract_id}: "
                            f"non-dict position ({type(pos).__name__})"
                        )
                        continue
                    # Compute avg_price from fills_fifo if not explicit
                    avg_price = _int_or_none(pos.get("avg_price"))
                    if avg_price is None:
                        fills = pos.get("fills_fifo") or []
                        if fills:
                            total_cost = sum(f[0] * f[1] for f in fills)
                            total_qty = sum(f[1] for f in fills)
                            avg_price = round(total_cost / total_qty) if total_qty else None

                    # Store extra position fields in extras
                    extras = {
                        k: v
                        for k, v in pos.items()
                        if k
                        not in {
                            "side",
                            "quantity",
                            "fills_fifo",
                            "avg_price",
                            "entry_time",
                            "ticker",
                        }
                    }

                    cur.execute(
                        """
                        INSERT INTO paper_trading_positions (
                            state_id, contract_id, side, quantity,
                            avg_price, entry_time, fills_fifo, extras
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            state_id,
                            contract_id,
                            pos.get("side", "yes"),
                            _int_or_none(pos.get("quantity")) or 0,
                            avg_price,
                            _ts(pos.get("entry_time")),
                            _jb(pos.get("fills_fifo") or []),
                            _jb(extras) if extras else _jb({}),
                        ),
                    )

                # PnL history: delete old rows then batch-insert
                cur.execute(
                    "DELETE FROM paper_pnl_history WHERE state_id = %s",
                    (state_id,),
                )
                if pnl_history:
                    psycopg2.extras.execute_values(
                        cur,
                        """
                        INSERT INTO paper_pnl_history (state_id, ts, equity_cents)
                        VALUES %s
                        """,
                        [(state_id, entry["ts"], entry["equity_cents"]) for entry in pnl_history],
                        page_size=500,
                    )

                # Tracked orders: delete-then-insert
                cur.execute(
                    "DELETE FROM paper_tracked_orders WHERE state_id = %s",
                    (state_id,),
                )
                for order in tracked_orders:
                    cur.execute(
                        """
                        INSERT INTO paper_tracked_orders (
                            state_id, order_id, contract_id, side,
                            price_cents, quantity, edge_cents, model_prob,
                            strategy, status, submitted_at, attempts
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            state_id,
                            order.get("order_id", ""),
                            order.get("contract_id", order.get("ticker", "")),
                            order.get("side", "yes"),
                            _int_or_none(order.get("price_cents")) or 0,
                            _int_or_none(order.get("quantity")) or 0,
                            _int_or_none(order.get("edge_cents")),
                            order.get("model_prob"),
                            order.get("strategy"),
                            order.get("status", "open"),
                            _ts(order.get("submitted_at") or order.get("timestamp")),
                            _int_or_none(order.get("attempts")) or 1,
                        ),
                    )

    if not dry_run:
        console.print(
            f"  [green]OK[/green] Migrated {len(state_files)} states, "
            f"{total_positions} positions, {total_pnl} pnl snapshots, "
            f"{total_orders} tracked orders"
        )
    return len(state_files)


def export_paper_state(data_dir: Path) -> int:
    """Export paper_trading_state + child tables -> data/paper_*_state.json."""
    console.rule("[bold]Paper Trading State (reverse)[/bold]")
    db = get_db()
    states = db.fetch_all_dicts("SELECT * FROM paper_trading_state ORDER BY state_id")
    if not states:
        console.print("  [yellow]No rows[/yellow] in paper_trading_state")
        return 0

    for st in states:
        state_id = st["state_id"]

        # Fetch child rows
        positions = db.fetch_all_dicts(
            "SELECT * FROM paper_trading_positions WHERE state_id = %s ORDER BY contract_id",
            (state_id,),
        )
        pnl_rows = db.fetch_all_dicts(
            "SELECT ts, equity_cents FROM paper_pnl_history WHERE state_id = %s ORDER BY ts",
            (state_id,),
        )
        orders = db.fetch_all_dicts(
            "SELECT * FROM paper_tracked_orders WHERE state_id = %s ORDER BY submitted_at",
            (state_id,),
        )

        # Reconstruct positions dict
        pos_dict: dict[str, Any] = {}
        for p in positions:
            extras = p.get("extras") or {}
            entry: dict[str, Any] = {
                "side": p["side"],
                "quantity": p["quantity"],
                "fills_fifo": p["fills_fifo"] or [],
            }
            if p["avg_price"] is not None:
                entry["avg_price"] = p["avg_price"]
            if p["entry_time"] is not None:
                entry["entry_time"] = p["entry_time"].isoformat()
            entry.update(extras)
            pos_dict[p["contract_id"]] = entry

        # Build output
        out: dict[str, Any] = {
            "initial_equity_cents": st["initial_equity_cents"],
            "realized_pnl_cents": st["realized_pnl_cents"],
            "unrealized_pnl_cents": st["unrealized_pnl_cents"],
            "trade_count": st["trade_count"],
            "winning_trades": st["winning_trades"],
            "positions": pos_dict,
            "pnl_history": [
                {
                    "ts": r["ts"].isoformat(),
                    "equity_cents": r["equity_cents"],
                }
                for r in pnl_rows
            ],
            "kill_switch": st["kill_switch"] or {},
            "drawdown": st["drawdown"] or {},
            "tracked_orders": [
                {
                    "order_id": o["order_id"],
                    "contract_id": o["contract_id"],
                    "side": o["side"],
                    "price_cents": o["price_cents"],
                    "quantity": o["quantity"],
                    "edge_cents": o["edge_cents"],
                    "model_prob": o["model_prob"],
                    "strategy": o["strategy"],
                    "status": o["status"],
                    "submitted_at": o["submitted_at"].isoformat() if o["submitted_at"] else None,
                    "attempts": o["attempts"],
                }
                for o in orders
            ],
        }

        # Add optional fields from the state row
        if st["cash_cents"] is not None:
            out["cash_cents"] = st["cash_cents"]
        if st["day_start_equity_cents"] is not None:
            out["day_start_equity_cents"] = st["day_start_equity_cents"]
        if st["start_time"] is not None:
            out["start_time"] = st["start_time"].isoformat()

        # Merge extras back
        extras = st.get("extras") or {}
        out.update(extras)

        filename = f"paper_{state_id}_state.json"
        _write_json(data_dir / filename, out)

    console.print(f"  [green]OK[/green] Exported {len(states)} paper trading states")
    return len(states)


# ── Allocation State ─────────────────────────────────────────────────


def migrate_allocation(data_dir: Path, *, dry_run: bool) -> int:
    """Migrate data/allocation.json -> allocation_state table."""
    console.rule("[bold]Allocation State[/bold]")
    path = data_dir / "allocation.json"
    data = _load_json(path)
    if data is None:
        return 0

    console.print(f"  Found allocation state in {path.relative_to(PROJECT_ROOT)}")
    domains = data.get("domains", data.get("domain_allocations", {}))
    console.print(
        f"  Bankroll: {data.get('total_bankroll_cents', 0):,} cents, "
        f"Domains: {list(domains.keys())}"
    )

    if dry_run:
        console.print("    [dim]would upsert[/dim] allocation_state (id=1)")
        return 1

    db = get_db()
    with db.transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO allocation_state (
                    id, updated_at, total_bankroll_cents,
                    correlation_regime, exposure_factor,
                    vol_target_leverage, domain_allocations
                ) VALUES (1, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    updated_at              = EXCLUDED.updated_at,
                    total_bankroll_cents    = EXCLUDED.total_bankroll_cents,
                    correlation_regime      = EXCLUDED.correlation_regime,
                    exposure_factor         = EXCLUDED.exposure_factor,
                    vol_target_leverage     = EXCLUDED.vol_target_leverage,
                    domain_allocations      = EXCLUDED.domain_allocations
                """,
                (
                    _ts(data.get("updated_at")) or datetime.now(timezone.utc).isoformat(),
                    _int_or_none(data.get("total_bankroll_cents")) or 0,
                    _int_or_none(data.get("correlation_regime")) or -1,
                    data.get("exposure_factor", 1.0),
                    data.get("vol_target_leverage", 1.0),
                    _jb(domains),
                ),
            )
    console.print("  [green]OK[/green] Upserted allocation state")
    return 1


def export_allocation(data_dir: Path) -> int:
    """Export allocation_state table -> data/allocation.json."""
    console.rule("[bold]Allocation State (reverse)[/bold]")
    db = get_db()
    row = db.fetch_one_dict("SELECT * FROM allocation_state WHERE id = 1")
    if not row:
        console.print("  [yellow]No rows[/yellow] in allocation_state")
        return 0

    out = {
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        "total_bankroll_cents": row["total_bankroll_cents"],
        "correlation_regime": row["correlation_regime"],
        "exposure_factor": row["exposure_factor"],
        "vol_target_leverage": row["vol_target_leverage"],
        "domains": row["domain_allocations"] or {},
    }
    _write_json(data_dir / "allocation.json", out)
    console.print("  [green]OK[/green] Exported allocation state")
    return 1


# ── Verification ─────────────────────────────────────────────────────


def verify(
    models_dir: Path,
    research_dir: Path,
    data_dir: Path,
) -> bool:
    """Compare PG row counts with source file counts."""
    console.rule("[bold]Verification[/bold]")
    db = get_db()
    all_pass = True

    table = Table(title="Migration Verification")
    table.add_column("Table", style="cyan")
    table.add_column("PG Rows", justify="right")
    table.add_column("JSON Count", justify="right")
    table.add_column("Status")

    # Models
    pg_count = db.fetch_one("SELECT count(*) FROM model_registry")
    pg_models = pg_count[0] if pg_count else 0
    registry = _load_json(models_dir / "registry.json")
    json_models = len(registry) if registry else 0
    ok = pg_models == json_models
    if not ok:
        all_pass = False
    table.add_row(
        "model_registry",
        str(pg_models),
        str(json_models),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # Research
    pg_count = db.fetch_one("SELECT count(*) FROM research_registry")
    pg_research = pg_count[0] if pg_count else 0
    index = _load_json(research_dir / "index.json")
    json_research = 0
    if index:
        for _cat_name, cat_file in index.get("categories", {}).items():
            cat_data = _load_json(research_dir / "categories" / cat_file)
            if cat_data:
                json_research += len(cat_data)
    ok = pg_research == json_research
    if not ok:
        all_pass = False
    table.add_row(
        "research_registry",
        str(pg_research),
        str(json_research),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # Paper trading state
    pg_count = db.fetch_one("SELECT count(*) FROM paper_trading_state")
    pg_states = pg_count[0] if pg_count else 0
    json_states = len(list(data_dir.glob("paper_*_state.json")))
    ok = pg_states == json_states
    if not ok:
        all_pass = False
    table.add_row(
        "paper_trading_state",
        str(pg_states),
        str(json_states),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # Paper positions
    pg_count = db.fetch_one("SELECT count(*) FROM paper_trading_positions")
    pg_pos = pg_count[0] if pg_count else 0
    json_pos = 0
    for sf in data_dir.glob("paper_*_state.json"):
        d = _load_json(sf)
        if d:
            json_pos += len(d.get("positions") or {})
    ok = pg_pos == json_pos
    if not ok:
        all_pass = False
    table.add_row(
        "paper_trading_positions",
        str(pg_pos),
        str(json_pos),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # PnL history
    pg_count = db.fetch_one("SELECT count(*) FROM paper_pnl_history")
    pg_pnl = pg_count[0] if pg_count else 0
    json_pnl = 0
    for sf in data_dir.glob("paper_*_state.json"):
        d = _load_json(sf)
        if d:
            json_pnl += len(d.get("pnl_history") or [])
    ok = pg_pnl == json_pnl
    if not ok:
        all_pass = False
    table.add_row(
        "paper_pnl_history",
        str(pg_pnl),
        str(json_pnl),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # Tracked orders
    pg_count = db.fetch_one("SELECT count(*) FROM paper_tracked_orders")
    pg_ord = pg_count[0] if pg_count else 0
    json_ord = 0
    for sf in data_dir.glob("paper_*_state.json"):
        d = _load_json(sf)
        if d:
            json_ord += len(d.get("tracked_orders") or [])
    ok = pg_ord == json_ord
    if not ok:
        all_pass = False
    table.add_row(
        "paper_tracked_orders",
        str(pg_ord),
        str(json_ord),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    # Allocation
    pg_count = db.fetch_one("SELECT count(*) FROM allocation_state")
    pg_alloc = pg_count[0] if pg_count else 0
    json_alloc = 1 if (data_dir / "allocation.json").exists() else 0
    ok = pg_alloc == json_alloc
    if not ok:
        all_pass = False
    table.add_row(
        "allocation_state",
        str(pg_alloc),
        str(json_alloc),
        "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
    )

    console.print(table)
    if all_pass:
        console.print("\n[bold green]All checks passed.[/bold green]")
    else:
        console.print("\n[bold red]Some checks failed — review counts above.[/bold red]")
    return all_pass


# ── Main ─────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate Sibyl JSON state files to PostgreSQL.",
    )
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=PROJECT_ROOT / "models",
        help="Path to models directory (default: models/)",
    )
    parser.add_argument(
        "--research-dir",
        type=Path,
        default=PROJECT_ROOT / "research",
        help="Path to research directory (default: research/)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=PROJECT_ROOT / "data",
        help="Path to data directory (default: data/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be migrated without writing to DB",
    )
    parser.add_argument(
        "--reverse",
        action="store_true",
        help="Export from PG back to JSON files",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="After migration, compare PG row counts with JSON source counts",
    )
    args = parser.parse_args()

    console.print("[bold]Sibyl JSON -> PostgreSQL Migration[/bold]\n")

    if args.dry_run:
        console.print("[yellow]DRY RUN — no database writes will occur[/yellow]\n")

    if args.reverse:
        console.print("[yellow]REVERSE MODE — exporting PG -> JSON[/yellow]\n")
        export_models(args.models_dir)
        export_research(args.research_dir)
        export_paper_state(args.data_dir)
        export_allocation(args.data_dir)
        console.print("\n[bold green]Reverse export complete.[/bold green]")
        return

    # Forward migration
    totals: dict[str, int] = {}
    try:
        totals["models"] = migrate_models(args.models_dir, dry_run=args.dry_run)
        totals["research"] = migrate_research(args.research_dir, dry_run=args.dry_run)
        totals["paper_states"] = migrate_paper_state(args.data_dir, dry_run=args.dry_run)
        totals["allocation"] = migrate_allocation(args.data_dir, dry_run=args.dry_run)
    except psycopg2.Error as exc:
        console.print(f"\n[bold red]Database error:[/bold red] {exc}")
        console.print("[dim]Ensure PostgreSQL is running and migration 003 has been applied.[/dim]")
        sys.exit(1)

    console.print()
    action = "Would migrate" if args.dry_run else "Migrated"
    summary = Table(title=f"Migration Summary ({action})")
    summary.add_column("Section", style="cyan")
    summary.add_column("Count", justify="right")
    for section, count in totals.items():
        summary.add_row(section, str(count))
    console.print(summary)

    if args.verify and not args.dry_run:
        console.print()
        ok = verify(args.models_dir, args.research_dir, args.data_dir)
        if not ok:
            sys.exit(1)

    console.print("\n[bold green]Done.[/bold green]")


if __name__ == "__main__":
    main()
