#!/usr/bin/env python3
"""Overnight fill review — LLM critique of yesterday's paper-trading fills.

Runs at 05:30 UTC on the GMK box. Scans ``data/paper_*_state.json`` for
fills (``pnl_history`` transitions + ``positions`` churn) that occurred
within the last 24h, pairs each with the model prediction / signal
context where available, and asks the local 70B to rate the decision
quality on a 0-100 scale with a brief rationale.

Output: ``data/llm_reports/fill_rationale_{date}.jsonl`` — one JSONL
row per fill.

Tokens/s is not a constraint — runs while the operator is asleep.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("overnight_fill_review")

app = typer.Typer(add_completion=False, help="Overnight LLM fill-decision critique.")


FILL_REVIEW_PROMPT = """You are a trading desk reviewer looking at a paper-trading fill from
the Sibyl system. Given the trade context below, rate the DECISION
QUALITY on a 0-100 scale (0 = clearly bad decision, 100 = textbook-good)
and flag any anomalies (over-sized position, ignored signal, stale data,
correlated-bet trap, etc.).

Return ONLY a single JSON object:
{{
  "fill_id": "{fill_id}",
  "decision_quality": <integer 0-100>,
  "rationale": "<one to two sentences>",
  "anomalies": ["<flag 1>", "<flag 2>"]
}}

Trade context:
{context}
"""


def _iter_paper_state_files(paper_dir: Path) -> list[Path]:
    """Locate paper_*_state.json files under ``paper_dir``."""
    if not paper_dir.exists():
        return []
    return sorted(paper_dir.glob("paper_*_state.json"))


def _extract_fills_from_state(
    state: dict[str, Any], *, domain: str, since: datetime
) -> list[dict[str, Any]]:
    """Pull fill-like records out of a paper-state dict.

    Paper-state schemas differ per domain but typically expose one of:
      - ``fills`` — explicit list
      - ``trade_log`` — explicit list
      - ``tracked_orders`` — pending orders, only count those whose
        status transitioned to filled
    Any record with a ``ts`` / ``timestamp`` / ``filled_at`` newer than
    ``since`` is returned.
    """
    raw_lists: list[list[dict[str, Any]]] = []
    for key in ("fills", "trade_log", "closed_trades"):
        val = state.get(key)
        if isinstance(val, list):
            raw_lists.append(val)

    tracked = state.get("tracked_orders")
    if isinstance(tracked, list):
        filled = [
            o
            for o in tracked
            if isinstance(o, dict) and str(o.get("status", "")).lower() == "filled"
        ]
        if filled:
            raw_lists.append(filled)

    out: list[dict[str, Any]] = []
    for rows in raw_lists:
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts_raw = (
                row.get("ts") or row.get("timestamp") or row.get("filled_at") or row.get("time")
            )
            ts_dt = _parse_ts(ts_raw)
            if ts_dt is None or ts_dt < since:
                continue
            enriched = dict(row)
            enriched.setdefault("_domain", domain)
            enriched.setdefault("_ts", ts_dt.isoformat())
            out.append(enriched)
    return out


def _parse_ts(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


def _build_context(fill: dict[str, Any]) -> str:
    """Render a fill dict into a short human-readable context block.

    Pretty-prints JSON (truncated) so the LLM sees structure but the
    prompt stays bounded.
    """
    dump = json.dumps(fill, default=str, sort_keys=True, indent=2)
    if len(dump) > 4000:
        dump = dump[:4000] + "\n... [truncated]"
    return dump


def _fill_id(fill: dict[str, Any], idx: int) -> str:
    for key in ("order_id", "fill_id", "request_id", "id"):
        val = fill.get(key)
        if val:
            return str(val)
    return f"fill-{idx}"


def run_fill_review(
    *,
    paper_dir: Path = Path("data"),
    output_dir: Path = Path("data/llm_reports"),
    hours: int = 24,
    model: str = "claude-haiku-4-5-20251001",
    client: Any | None = None,
    now: datetime | None = None,
) -> Path:
    """Entry point. Returns path to the written JSONL report."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = now.strftime("%Y-%m-%d")
    out_path = output_dir / f"fill_rationale_{date_tag}.jsonl"

    all_fills: list[dict[str, Any]] = []
    for state_file in _iter_paper_state_files(paper_dir):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("skipping %s: %s", state_file.name, exc)
            continue
        domain = state_file.stem.replace("paper_", "").replace("_state", "")
        fills = _extract_fills_from_state(state, domain=domain, since=since)
        all_fills.extend(fills)

    if not all_fills:
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "_meta": True,
                        "note": "no fills in window",
                        "since": since.isoformat(),
                        "date": date_tag,
                    }
                )
                + "\n"
            )
        logger.info("no fills in last %dh; wrote placeholder %s", hours, out_path)
        return out_path

    from sibyl.llm.batch_jobs import run_batch

    items = [
        {"fill_id": _fill_id(f, i), "context": _build_context(f)} for i, f in enumerate(all_fills)
    ]
    results = run_batch(
        items=items,
        prompt_template=FILL_REVIEW_PROMPT,
        schema={"fill_id": str, "decision_quality": int, "rationale": str},
        model=model,
        client=client,
    )

    with out_path.open("w", encoding="utf-8") as fh:
        for fill, r in zip(all_fills, results):
            row: dict[str, Any] = {
                "fill_id": r.item.get("fill_id") if isinstance(r.item, dict) else None,
                "domain": fill.get("_domain"),
                "ts": fill.get("_ts"),
                "elapsed_s": round(r.elapsed_s, 2),
            }
            if r.parsed is not None:
                row.update(r.parsed)
            else:
                row["decision_quality"] = 0
                row["rationale"] = "LLM output did not parse as JSON"
                row["parse_error"] = True
            fh.write(json.dumps(row, default=str, sort_keys=True) + "\n")

    logger.info("wrote %d fill reviews to %s", len(results), out_path)
    return out_path


@app.command()
def main(
    paper_dir: Path = typer.Option(
        Path("data"), "--paper-dir", help="Directory with paper_*_state.json"
    ),
    output_dir: Path = typer.Option(Path("data/llm_reports"), "--output-dir"),
    hours: int = typer.Option(24, "--hours", help="Window size in hours"),
    model: str = typer.Option("claude-haiku-4-5-20251001", "--model"),
) -> None:
    """Review yesterday's paper-trading fills with the local LLM."""
    out = run_fill_review(paper_dir=paper_dir, output_dir=output_dir, hours=hours, model=model)
    typer.echo(str(out))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("overnight_fill_review failed: %s", exc)
        sys.exit(1)
