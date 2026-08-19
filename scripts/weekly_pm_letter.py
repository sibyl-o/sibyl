#!/usr/bin/env python3
"""Weekly PM letter — Saturday-morning 3-paragraph summary for the operator.

Aggregates the last 7 days of PnL by domain, regime changes, best /
worst fills, and notable alerts into a compact digest. Feeds that
digest to the local 70B with a prompt asking for a 3-paragraph
portfolio-manager letter. Output is a Markdown file under
``data/llm_reports/`` and optionally posted to a webhook.

Tokens/s is not a constraint.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("weekly_pm_letter")

app = typer.Typer(add_completion=False, help="Weekly portfolio-manager letter.")


PM_LETTER_PROMPT = """You are writing a weekly portfolio-manager letter to the Sibyl
operator covering the week ending {date}. Below is a structured digest
with per-domain PnL, regime changes, top and bottom fills, and notable
alerts. Produce a letter with exactly THREE paragraphs:

1. Performance summary (headline numbers, best/worst domains).
2. Key themes and regime context (what drove P&L, any drift or
   regime shifts worth noting).
3. Concerns and what to watch next week.

Write in concise, professional prose — no bullet points, no markdown
headers. Do not speculate about numbers not present in the digest.

Digest:
```
{digest}
```
"""


def _load_fill_rationale_rows(reports_dir: Path, since: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not reports_dir.exists():
        return rows
    for path in sorted(reports_dir.glob("fill_rationale_*.jsonl")):
        try:
            tag = path.stem.replace("fill_rationale_", "")
            d = datetime.strptime(tag, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if d < since:
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and not rec.get("_meta"):
                    rows.append(rec)
        except OSError:
            continue
    return rows


def _load_log_review_alerts(reports_dir: Path, since: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not reports_dir.exists():
        return rows
    for path in sorted(reports_dir.glob("log_review_*.jsonl")):
        try:
            tag = path.stem.replace("log_review_", "")
            d = datetime.strptime(tag, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if d < since:
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and int(rec.get("anomaly_score") or 0) >= 70:
                    rec["_date"] = tag
                    rows.append(rec)
        except OSError:
            continue
    return rows


def _summarize_pnl_by_domain(
    paper_dir: Path, *, since: datetime, now: datetime
) -> dict[str, dict[str, int]]:
    """Walk paper_*_state.json and extract {domain: {pnl_cents, trades}}."""
    summary: dict[str, dict[str, int]] = {}
    if not paper_dir.exists():
        return summary
    for path in sorted(paper_dir.glob("paper_*_state.json")):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        domain = path.stem.replace("paper_", "").replace("_state", "")
        realized = int(state.get("realized_pnl_cents") or 0)
        unrealized = int(state.get("unrealized_pnl_cents") or 0)
        trades = int(state.get("trade_count") or 0)
        history = state.get("pnl_history") or []
        # Week-over-week equity change using timestamps in window.
        start_eq: int | None = None
        end_eq: int | None = None
        for entry in history:
            if not isinstance(entry, dict):
                continue
            ts = entry.get("ts")
            if not isinstance(ts, str):
                continue
            try:
                ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            if ts_dt < since:
                continue
            eq = int(entry.get("equity_cents") or 0)
            if start_eq is None:
                start_eq = eq
            end_eq = eq
        weekly_change = (end_eq - start_eq) if (start_eq is not None and end_eq is not None) else 0
        summary[domain] = {
            "realized_pnl_cents": realized,
            "unrealized_pnl_cents": unrealized,
            "trade_count": trades,
            "weekly_equity_change_cents": weekly_change,
        }
    return summary


def build_digest(
    *,
    paper_dir: Path,
    reports_dir: Path,
    now: datetime,
    days: int = 7,
) -> dict[str, Any]:
    since = now - timedelta(days=days)
    pnl = _summarize_pnl_by_domain(paper_dir, since=since, now=now)
    fills = _load_fill_rationale_rows(reports_dir, since=since)
    alerts = _load_log_review_alerts(reports_dir, since=since)

    scored = [f for f in fills if isinstance(f.get("decision_quality"), (int, float))]
    scored.sort(key=lambda r: r.get("decision_quality", 0), reverse=True)
    best = scored[:3]
    worst = list(reversed(scored[-3:])) if len(scored) > 3 else []

    return {
        "window_start": since.isoformat(),
        "window_end": now.isoformat(),
        "pnl_by_domain": pnl,
        "fill_count": len(fills),
        "top_fills": best,
        "bottom_fills": worst,
        "notable_alerts": alerts[:10],
    }


def _make_claude_cli_client() -> Any:
    """Return a Claude CLI client used as an Ollama fallback."""
    from sibyl.claude_cli import Anthropic

    return Anthropic()


def _post_webhook(url: str, text: str) -> bool:
    try:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, json={"type": "sibyl.weekly_pm_letter", "text": text})
        return 200 <= resp.status_code < 300
    except Exception as exc:  # pragma: no cover
        logger.warning("webhook post failed: %s", exc)
        return False


def run_weekly_letter(
    *,
    paper_dir: Path = Path("data"),
    reports_dir: Path = Path("data/llm_reports"),
    output_dir: Path = Path("data/llm_reports"),
    webhook_url: str | None = None,
    days: int = 7,
    model: str = "claude-haiku-4-5-20251001",
    client: Any | None = None,
    now: datetime | None = None,
) -> Path:
    now = now or datetime.now(timezone.utc)
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = now.strftime("%Y-%m-%d")
    out_path = output_dir / f"weekly_letter_{date_tag}.md"

    digest = build_digest(paper_dir=paper_dir, reports_dir=reports_dir, now=now, days=days)

    # If there's literally nothing — no pnl data, no fills, no alerts —
    # write a stub letter and exit cleanly.
    if not digest["pnl_by_domain"] and digest["fill_count"] == 0 and not digest["notable_alerts"]:
        out_path.write_text(
            "# Sibyl Weekly PM Letter\n\n"
            f"*Week ending {date_tag}*\n\n"
            "No trading activity, fills, or alerts in the last "
            f"{days} days. No letter generated.\n",
            encoding="utf-8",
        )
        logger.info("no weekly data; wrote stub to %s", out_path)
        return out_path

    digest_text = json.dumps(digest, indent=2, default=str, sort_keys=True)
    prompt = PM_LETTER_PROMPT.format(date=date_tag, digest=digest_text)

    if client is None:
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()

    # Pre-flight: if Ollama is provably down or model is missing, fall back to
    # Claude CLI before the long read-timeout burns TimeoutStartSec budget.
    from sibyl.llm.local_client import OllamaClient, OllamaError

    if isinstance(client, OllamaClient):
        preflight = client.check_available(model=model)
        if preflight is not None:
            logger.warning(
                "ollama pre-flight failed (%s: %s) — falling back to Claude CLI",
                preflight.reason,
                preflight.message,
            )
            client = _make_claude_cli_client()

    try:
        resp = client.messages.create(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
    except OllamaError as exc:
        logger.warning(
            "ollama inference failed: %s — falling back to Claude CLI", exc
        )
        client = _make_claude_cli_client()
        resp = client.messages.create(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
    try:
        body = resp.content[0].text if resp.content else ""
    except (AttributeError, IndexError):
        body = ""
    if not body.strip():
        body = "(LLM returned empty response — please inspect the digest below.)"

    md = (
        "# Sibyl Weekly PM Letter\n\n"
        f"*Week ending {date_tag}*\n\n"
        f"{body}\n\n"
        "---\n\n"
        "## Supporting digest\n\n"
        f"```json\n{digest_text}\n```\n"
    )
    out_path.write_text(md, encoding="utf-8")

    webhook_url = webhook_url or os.environ.get("SIBYL_OPS_WEBHOOK_URL") or ""
    if webhook_url:
        _post_webhook(webhook_url, body)

    logger.info("wrote weekly letter to %s", out_path)
    return out_path


@app.command()
def main(
    paper_dir: Path = typer.Option(Path("data"), "--paper-dir"),
    reports_dir: Path = typer.Option(Path("data/llm_reports"), "--reports-dir"),
    output_dir: Path = typer.Option(Path("data/llm_reports"), "--output-dir"),
    webhook_url: str = typer.Option("", "--webhook-url"),
    days: int = typer.Option(7, "--days"),
    model: str = typer.Option("claude-haiku-4-5-20251001", "--model"),
) -> None:
    """Generate the weekly portfolio-manager letter."""
    out = run_weekly_letter(
        paper_dir=paper_dir,
        reports_dir=reports_dir,
        output_dir=output_dir,
        webhook_url=webhook_url or None,
        days=days,
        model=model,
    )
    typer.echo(str(out))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("weekly_pm_letter failed: %s", exc)
        sys.exit(1)
