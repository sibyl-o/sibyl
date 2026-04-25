#!/usr/bin/env python3
"""Active learner daily uncertainty queue.

Reads recent paper fills + their model predictions, computes the entropy
of each predicted P(class=1), takes the top-K most uncertain trades,
and writes a JSONL queue for operator labeling at::

    data/active_learner/queries_<YYYY-MM-DD>.jsonl

Each line:

.. code-block:: json

    {
      "trade_id": "...",
      "timestamp": "2026-04-24T...",
      "contract": "KXBTC-...",
      "predicted_prob": 0.51,
      "uncertainty_score": 0.6929,
      "operator_label": null
    }

Inputs (resolved in order, first hit wins):

1. ``--fills-path`` (CLI arg) — JSON or JSONL of fill records
2. ``$SIBYL_ACTIVE_LEARNER_FILLS`` env var
3. ``data/active_learner/inputs/recent_fills.jsonl`` (auto-discovered)

Each fill must contain ``trade_id``, ``timestamp``, ``contract``, and
``predicted_prob`` (float in [0, 1]). Fills missing any are skipped
with a logged warning.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger("sibyl.active_learner_daily")

# Make ``src/`` importable when run directly.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

app = typer.Typer(help="Active learner daily uncertainty queue.", no_args_is_help=True)


# ── data classes ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FillRecord:
    trade_id: str
    timestamp: str
    contract: str
    predicted_prob: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FillRecord | None":
        try:
            tid = str(raw["trade_id"])
            ts = str(raw.get("timestamp") or raw.get("ts") or "")
            contract = str(raw.get("contract") or raw.get("contract_id") or "")
            prob_raw = raw.get("predicted_prob")
            if prob_raw is None:
                prob_raw = raw.get("model_prob") or raw.get("p_hat")
            prob = float(prob_raw)
        except (KeyError, TypeError, ValueError):
            return None
        if not (0.0 <= prob <= 1.0):
            return None
        if not (tid and ts and contract):
            return None
        return cls(
            trade_id=tid,
            timestamp=ts,
            contract=contract,
            predicted_prob=prob,
        )


# ── IO helpers ──────────────────────────────────────────────────────────


def _load_fills(path: Path) -> list[FillRecord]:
    """Load fills from JSON list or JSONL. Skip + warn on malformed rows."""
    if not path.is_file():
        logger.warning("fills file %s missing", path)
        return []

    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []

    raw_records: list[dict[str, Any]] = []
    # Try JSON list first; fall back to JSONL.
    if text.lstrip().startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                raw_records = [r for r in data if isinstance(r, dict)]
        except json.JSONDecodeError as exc:
            logger.warning("failed to parse %s as JSON list: %s", path, exc)
            return []
    else:
        for i, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw_records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                logger.warning("skipping malformed line %d in %s: %s", i, path, exc)

    fills: list[FillRecord] = []
    for raw in raw_records:
        rec = FillRecord.from_dict(raw)
        if rec is None:
            logger.debug("skipping fill missing required fields: %r", raw)
            continue
        fills.append(rec)
    return fills


def _resolve_fills_path(cli_path: Path | None) -> Path:
    if cli_path is not None:
        return cli_path
    env = os.environ.get("SIBYL_ACTIVE_LEARNER_FILLS")
    if env:
        return Path(env)
    return REPO_ROOT / "data" / "active_learner" / "inputs" / "recent_fills.jsonl"


# ── core logic ──────────────────────────────────────────────────────────


def select_top_k_uncertain(fills: list[FillRecord], k: int) -> list[dict[str, Any]]:
    """Compute entropy of each fill's predicted_prob, return top-K queries.

    Pure function — no IO, easy to unit test.
    """
    if not fills:
        return []

    try:
        import numpy as np  # noqa: PLC0415

        from sibyl.learning.active_learning import ActiveLearner, ActiveLearnerConfig
    except ImportError as exc:  # pragma: no cover — env issue
        logger.error("active learner imports failed: %s", exc)
        return []

    probs = np.array([f.predicted_prob for f in fills], dtype=float)

    # min_uncertainty=0.0 so we never reject a fill just because it's
    # confident — top-K is the only filter on this path.
    learner = ActiveLearner(
        ActiveLearnerConfig(strategy="entropy", query_budget=k, min_uncertainty=0.0)
    )
    result = learner.query(probs, budget=k)

    out: list[dict[str, Any]] = []
    for idx, score in zip(result.indices, result.uncertainties, strict=True):
        f = fills[idx]
        out.append(
            {
                "trade_id": f.trade_id,
                "timestamp": f.timestamp,
                "contract": f.contract,
                "predicted_prob": f.predicted_prob,
                "uncertainty_score": float(score),
                "operator_label": None,
            }
        )
    return out


def write_queue(queries: list[dict[str, Any]], output_dir: Path, date: str) -> Path:
    """Atomic write of the JSONL query file. Returns the written path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"queries_{date}.jsonl"
    tmp = target.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for q in queries:
            fh.write(json.dumps(q) + "\n")
    tmp.replace(target)
    return target


def run_daily(
    fills_path: Path,
    output_dir: Path,
    top_k: int = 10,
    now: datetime | None = None,
) -> dict[str, Any]:
    """End-to-end pipeline. Returns a summary dict for stdout/journal."""
    fills = _load_fills(fills_path)
    queries = select_top_k_uncertain(fills, k=top_k)
    now = now or datetime.now(UTC)
    date_str = now.strftime("%Y-%m-%d")
    artifact = write_queue(queries, output_dir, date_str)
    return {
        "status": "ok",
        "fills_loaded": len(fills),
        "queries_written": len(queries),
        "top_k": top_k,
        "artifact": str(artifact),
        "date": date_str,
    }


# ── CLI ─────────────────────────────────────────────────────────────────


@app.command()
def run(
    fills_path: Path | None = typer.Option(
        None,
        "--fills-path",
        "-f",
        help="Override input fills file (JSON list or JSONL).",
    ),
    output_dir: Path = typer.Option(
        Path("data/active_learner"),
        "--output-dir",
        "-o",
        help="Directory to write queries_<date>.jsonl.",
    ),
    top_k: int = typer.Option(10, "--top-k", "-k", min=1, help="Top-K uncertain queries."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Daily uncertainty queue: read fills → entropy → top-K → JSONL."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    resolved = _resolve_fills_path(fills_path)
    summary = run_daily(resolved, output_dir, top_k=top_k)
    typer.echo(json.dumps(summary, indent=2))


if __name__ == "__main__":
    app()
