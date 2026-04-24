"""Portfolio risk nightly scenario + VaR job.

Loads paper book positions from ``data/paper_*state*.json`` files,
runs ``PortfolioRiskAnalyzer.daily_report(...)`` (stress scenarios +
historical VaR), and writes per-scenario VaR/ES to
``data/risk/nightly_<YYYY-MM-DD>.parquet``.

Usage::

    uv run python scripts/risk_nightly.py run

Exit codes:
    0 — success (or no positions found → still writes an empty artifact)
    1 — unexpected error
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger(__name__)

app = typer.Typer(help="Portfolio risk nightly", no_args_is_help=True)


@app.callback()
def _root() -> None:
    """Portfolio risk nightly — see module docstring."""


def _data_dir() -> Path:
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _extract_positions(state: dict[str, Any], domain_hint: str) -> list[dict[str, Any]]:
    """Pull a list of {value_cents, domain} dicts out of a paper state blob.

    Tolerates multiple historical schemas used across sibyl:
      - {"positions": {contract_id: {"qty": n, "price_cents": p, ...}}}
      - {"positions": [{"value_cents": v, "domain": d}, ...]}
      - {"book": [{"qty": n, "avg_price_cents": p, ...}, ...]}
    """
    positions = state.get("positions") or state.get("book") or []
    out: list[dict[str, Any]] = []
    if isinstance(positions, dict):
        items = positions.items()
    elif isinstance(positions, list):
        items = [(None, p) for p in positions]
    else:
        return out

    for key, pos in items:
        if not isinstance(pos, dict):
            continue
        value = pos.get("value_cents")
        if value is None:
            qty = pos.get("qty") or pos.get("quantity") or pos.get("size") or 0
            price = (
                pos.get("price_cents")
                or pos.get("avg_price_cents")
                or pos.get("mark_cents")
                or pos.get("price")
                or 0
            )
            try:
                value = int(float(qty) * float(price))
            except (TypeError, ValueError):
                continue
        domain = pos.get("domain") or pos.get("asset_class") or domain_hint
        out.append({"value_cents": int(value), "domain": str(domain)})
    return out


def _load_all_positions(data_dir: Path) -> list[dict[str, Any]]:
    """Load and concatenate positions from every known paper-state file.

    Two source patterns are recognized:
      1. data/paper_state/*.json (future canonical layout)
      2. data/paper_*_state.json (current layout)
    """
    positions: list[dict[str, Any]] = []

    # Canonical subdirectory (if present)
    state_dir = data_dir / "paper_state"
    if state_dir.exists():
        for path in sorted(state_dir.glob("*.json")):
            try:
                blob = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("could not read %s: %s", path, exc)
                continue
            domain_hint = path.stem.replace("paper_", "").replace("_state", "")
            positions.extend(_extract_positions(blob, domain_hint))

    # Flat paper_*_state.json files in data_dir
    for path in sorted(data_dir.glob("paper_*_state.json")):
        try:
            blob = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("could not read %s: %s", path, exc)
            continue
        domain_hint = path.stem.replace("paper_", "").replace("_state", "")
        positions.extend(_extract_positions(blob, domain_hint))

    return positions


def _load_equity_series(data_dir: Path) -> list[float]:
    """Load an equity curve for historical VaR. Returns [] if unavailable."""
    candidates = [
        data_dir / "pnl_history.jsonl",
        data_dir / "equity_curve.jsonl",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            series: list[float] = []
            with path.open() as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    v = rec.get("equity_cents") or rec.get("equity") or rec.get("value_cents")
                    if v is not None:
                        series.append(float(v))
            if series:
                return series
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("could not read equity series at %s: %s", path, exc)
    return []


def run_nightly(
    *,
    data_dir: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Run the risk nightly rollup. Returns the artifact path."""
    from sibyl.monitoring.risk_analytics import PortfolioRiskAnalyzer

    data_dir = data_dir or _data_dir()
    now = now or datetime.now(UTC)
    date_str = now.strftime("%Y-%m-%d")

    positions = _load_all_positions(data_dir)
    equity_series = _load_equity_series(data_dir)

    analyzer = PortfolioRiskAnalyzer()
    report = analyzer.daily_report(positions, equity_series=equity_series or None)

    out_dir = data_dir / "risk"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"nightly_{date_str}.parquet"

    # Per-scenario table; include VaR as two "VaR" pseudo-scenarios so the
    # resulting parquet has a single per-row scenario schema.
    rows: list[dict[str, Any]] = []
    for s in report.scenarios:
        rows.append(
            {
                "date": date_str,
                "scenario": s.name,
                "loss_cents": int(s.loss_cents),
                "loss_pct": float(s.loss_pct),
                "reference_date": s.reference_date or "",
                "portfolio_value_cents": int(report.portfolio_value_cents),
                "position_count": int(report.position_count),
            }
        )
    rows.append(
        {
            "date": date_str,
            "scenario": "VaR_95",
            "loss_cents": int(report.var_95_cents),
            "loss_pct": 0.0,
            "reference_date": "",
            "portfolio_value_cents": int(report.portfolio_value_cents),
            "position_count": int(report.position_count),
        }
    )
    rows.append(
        {
            "date": date_str,
            "scenario": "VaR_99",
            "loss_cents": int(report.var_99_cents),
            "loss_pct": 0.0,
            "reference_date": "",
            "portfolio_value_cents": int(report.portfolio_value_cents),
            "position_count": int(report.position_count),
        }
    )

    _write_parquet(out_path, rows)
    logger.info(
        "risk nightly %s: positions=%d scenarios=%d var95=%d var99=%d → %s",
        date_str,
        report.position_count,
        len(report.scenarios),
        report.var_95_cents,
        report.var_99_cents,
        out_path,
    )
    return out_path


def _write_parquet(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write rows to parquet. Falls back to JSONL sidecar if pyarrow missing."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        logger.warning("pyarrow unavailable; writing JSONL sidecar")
        jsonl_path = path.with_suffix(".jsonl")
        with jsonl_path.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        return

    if not rows:
        table = pa.table({"date": pa.array([], type=pa.string())})
    else:
        cols: dict[str, list[Any]] = {k: [] for k in rows[0]}
        for r in rows:
            for k in cols:
                cols[k].append(r.get(k))
        table = pa.table(cols)
    pq.write_table(table, path)


@app.command("run")
def run() -> None:
    """Execute the nightly risk rollup."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        run_nightly()
    except Exception:
        logger.exception("risk_nightly failed")
        sys.exit(1)


if __name__ == "__main__":
    app()
