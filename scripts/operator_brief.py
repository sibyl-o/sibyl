#!/usr/bin/env python3
"""Daily operator brief — single-message Discord/Matrix-friendly aggregator.

One morning summary across all the LLM/monitoring jobs Sibyl ships:

  * SEC scout alerts (``data/research/alerts/<date>.jsonl``)
  * Overnight fill review (``data/llm_reports/fill_rationale_<date>.jsonl``)
  * Overnight log review (``data/llm_reports/log_review_<date>.jsonl``)
  * Strategy debate league (``data/llm_reports/strategy_debate_<date>.jsonl``)
  * PR/commit reviewer (``data/llm_reports/commit_review_<date>.jsonl``)
  * On-chain whale narrator (``data/llm_reports/whale_narrative_<date>.jsonl``)
  * Regime state + recent flips (``data/regime/state.json`` + history)
  * Audit trail (kill switches, model promotions in last 24h)
  * Weekly PM letter — most recent excerpt
  * Tournament leaderboard
  * Active learner uncertainty queue (``data/active_learner/queries_<date>.jsonl``)

Every source is best-effort: a missing file becomes a placeholder line in
its section, never a hard error. The output is a single Markdown blob
written to ``data/llm_reports/operator_brief_<date>.md`` and (optionally)
posted via :class:`sibyl.monitoring.webhooks.WebhookNotifier`.

Usage::

    uv run python scripts/operator_brief.py run                       # stdout
    uv run python scripts/operator_brief.py run --date 2026-04-23     # specific date
    uv run python scripts/operator_brief.py run --push-webhook        # send + persist
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import typer

logger = logging.getLogger("sibyl.operator_brief")

# Make ``src/`` importable when run directly.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


app = typer.Typer(
    help="Daily operator brief — aggregates 24h of LLM/monitoring output.",
    no_args_is_help=True,
    add_completion=False,
)


# ---------------------------------------------------------------------------
# Tiny helpers
# ---------------------------------------------------------------------------


SOURCE_COUNT = 12  # number of distinct sources we attempt to aggregate


def _data_dir() -> Path:
    """Where to look for inputs. Honors ``SIBYL_DATA_DIR`` for tests."""
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _yesterday_utc(now: datetime | None = None) -> str:
    """Return yesterday's UTC date as ``YYYY-MM-DD``."""
    now = now or datetime.now(UTC)
    return (now - timedelta(days=1)).strftime("%Y-%m-%d")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file. Missing/unreadable files yield ``[]``."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return []
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None


def _truncate(text: str, max_chars: int = 240) -> str:
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _bullet(items: Iterable[str], placeholder: str) -> list[str]:
    """Return bullet-prefixed lines, falling back to a placeholder if empty."""
    lines = [f"- {it}" for it in items]
    if not lines:
        lines = [f"- _{placeholder}_"]
    return lines


# ---------------------------------------------------------------------------
# Section builders — each returns (header, [lines]). Always best-effort.
# ---------------------------------------------------------------------------


def section_sec_alerts(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "research" / "alerts" / f"{date}.jsonl"
    rows = _read_jsonl(path)
    if not rows:
        return _bullet([], "no SEC alerts (or scout did not run)")

    # Sort by anomaly_score desc (SEC scout payload schema).
    rows.sort(key=lambda r: int(r.get("anomaly_score") or 0), reverse=True)
    out: list[str] = []
    for row in rows[:limit]:
        ticker = row.get("ticker", "?")
        form = row.get("form_type", "?")
        score = row.get("anomaly_score", 0)
        llm = row.get("llm") or {}
        summary = llm.get("summary") or row.get("summary") or ""
        if isinstance(summary, dict):
            summary = summary.get("summary") or ""
        out.append(f"**{ticker}** {form} (score={score}): {_truncate(str(summary), 200)}")
    return _bullet(out, "no SEC alerts")


def section_fills(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "llm_reports" / f"fill_rationale_{date}.jsonl"
    rows = _read_jsonl(path)
    # Drop placeholder/_meta rows.
    rows = [r for r in rows if not r.get("_meta")]
    if not rows:
        return _bullet([], "no fill reviews available")

    # Decision quality 0-100 (from LLM). Surface the most concerning first.
    def _key(r: dict[str, Any]) -> int:
        try:
            return int(r.get("decision_quality") or 50)
        except (TypeError, ValueError):
            return 50

    rows.sort(key=_key)  # ascending — worst first
    out: list[str] = []
    for row in rows[:limit]:
        fill_id = row.get("fill_id") or "?"
        domain = row.get("domain") or "?"
        quality = row.get("decision_quality") or "?"
        rationale = row.get("rationale") or ""
        out.append(f"`{fill_id}` [{domain}] q={quality}: {_truncate(str(rationale), 180)}")
    return _bullet(out, "no fill reviews")


def section_log_anomalies(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "llm_reports" / f"log_review_{date}.jsonl"
    rows = _read_jsonl(path)
    rows = [r for r in rows if r.get("service") and r.get("service") != "__meta__"]
    if not rows:
        return _bullet([], "no overnight log review (or no anomalies)")

    def _key(r: dict[str, Any]) -> int:
        try:
            return int(r.get("anomaly_score") or 0)
        except (TypeError, ValueError):
            return 0

    rows.sort(key=_key, reverse=True)
    out: list[str] = []
    for row in rows[:limit]:
        service = row.get("service", "?")
        score = row.get("anomaly_score", 0)
        summary = row.get("summary") or ""
        out.append(f"**{service}** (score={score}): {_truncate(str(summary), 200)}")
    return _bullet(out, "no log anomalies")


def section_debate_verdicts(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "llm_reports" / f"strategy_debate_{date}.jsonl"
    rows = _read_jsonl(path)
    rows = [r for r in rows if not r.get("_meta")]
    if not rows:
        return _bullet([], "no strategy debates")

    # Use judge.verdict.would_repeat_score (lower = juicier). Fall back gracefully.
    def _score(r: dict[str, Any]) -> int:
        verdict = (r.get("judge") or {}).get("verdict") or {}
        try:
            return int(verdict.get("would_repeat_score") or 50)
        except (TypeError, ValueError):
            return 50

    rows.sort(key=_score)  # worst-rated trades first
    out: list[str] = []
    for row in rows[:limit]:
        fill_id = row.get("fill_id") or "?"
        domain = row.get("domain") or "?"
        verdict = (row.get("judge") or {}).get("verdict") or {}
        repeat = verdict.get("would_repeat_score", "?")
        rationale = verdict.get("rationale") or ""
        out.append(
            f"`{fill_id}` [{domain}] repeat={repeat}: {_truncate(str(rationale), 180)}"
        )
    return _bullet(out, "no debate verdicts")


def section_commit_review(data_dir: Path, date: str, *, limit: int = 3) -> list[str]:
    path = data_dir / "llm_reports" / f"commit_review_{date}.jsonl"
    rows = _read_jsonl(path)
    rows = [r for r in rows if not r.get("_meta")]
    if not rows:
        return []  # not part of every section ordering — caller decides

    def _key(r: dict[str, Any]) -> int:
        try:
            return int(r.get("risk_score") or 0)
        except (TypeError, ValueError):
            return 0

    rows.sort(key=_key, reverse=True)
    out: list[str] = []
    for row in rows[:limit]:
        sha = (row.get("sha") or "")[:8] or "?"
        score = row.get("risk_score", 0)
        summary = row.get("summary") or row.get("rationale") or ""
        out.append(f"`{sha}` risk={score}: {_truncate(str(summary), 180)}")
    return out


def section_whales(data_dir: Path, date: str, *, limit: int = 3) -> list[str]:
    path = data_dir / "llm_reports" / f"whale_narrative_{date}.jsonl"
    rows = _read_jsonl(path)
    rows = [r for r in rows if not r.get("_meta")]
    if not rows:
        return []

    rows.sort(key=lambda r: int(r.get("significance") or 0), reverse=True)
    out: list[str] = []
    for row in rows[:limit]:
        addr = row.get("address") or row.get("wallet") or "?"
        sig = row.get("significance", 0)
        narrative = row.get("narrative") or row.get("summary") or ""
        # Keep address short for one-liner readability.
        addr_short = addr if len(str(addr)) <= 14 else f"{str(addr)[:6]}…{str(addr)[-4:]}"
        out.append(f"`{addr_short}` sig={sig}: {_truncate(str(narrative), 180)}")
    return out


def section_regime(data_dir: Path, *, history_lookback: int = 7) -> list[str]:
    state_path = data_dir / "regime" / "state.json"
    history_path = data_dir / "regime" / "history.jsonl"

    state = _read_json(state_path)
    if state is None:
        # Try to surface flips even if state is missing.
        rows = _read_jsonl(history_path)
        if not rows:
            return _bullet([], "no regime data")
        state = rows[-1]

    # Compact one-line current state.
    parts: list[str] = []
    for key in (
        "vol_regime",
        "vol_percentile",
        "hurst_regime",
        "hmm_regime",
        "hmm_bull_prob",
        "recession_prob",
    ):
        if key in state and state[key] is not None:
            val = state[key]
            if isinstance(val, float):
                parts.append(f"{key}={val:.2f}")
            else:
                parts.append(f"{key}={val}")
    out: list[str] = []
    if parts:
        out.append("current: " + ", ".join(parts))

    # Flip detection: scan recent history for changes in vol_regime / hmm_regime.
    rows = _read_jsonl(history_path)
    if rows:
        recent = rows[-history_lookback:]
        flips = _count_flips(recent, ("vol_regime", "hmm_regime", "hurst_regime"))
        if flips:
            flip_str = ", ".join(f"{k}: {v} flip(s)" for k, v in flips.items())
            out.append(f"last {len(recent)} snapshots — {flip_str}")
        else:
            out.append(f"last {len(recent)} snapshots — stable")

    return _bullet(out, "no regime data")


def _count_flips(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> dict[str, int]:
    """Count value changes for each key across the row sequence."""
    counts: dict[str, int] = {}
    for key in keys:
        prev = None
        n = 0
        for row in rows:
            val = row.get(key)
            if val is None:
                continue
            if prev is not None and val != prev:
                n += 1
            prev = val
        if n > 0:
            counts[key] = n
    return counts


def section_audit(data_dir: Path, *, hours: int = 24, limit: int = 5) -> list[str]:
    """Pull kill-switch trips and model-promotion events from the last 24h."""
    candidates = [
        data_dir / "audit_trail.jsonl",
        data_dir / "audit" / "trading_audit.jsonl",
    ]
    rows: list[dict[str, Any]] = []
    for path in candidates:
        if path.exists():
            rows.extend(_read_jsonl(path))

    if not rows:
        return _bullet([], "no audit events")

    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    interesting: list[dict[str, Any]] = []
    for row in rows:
        ts_raw = row.get("timestamp") or row.get("ts") or row.get("created_at") or ""
        ts = _parse_iso(str(ts_raw))
        if ts is None or ts < cutoff:
            continue
        ev_type = str(row.get("event_type") or row.get("decision") or "").upper()
        if not ev_type:
            continue
        if any(k in ev_type for k in ("KILL", "PROMOT", "DEMOT", "OVERRIDE")):
            interesting.append(row)

    if not interesting:
        return _bullet([], "no kill switches or promotions in last 24h")

    out: list[str] = []
    for row in interesting[:limit]:
        ev_type = str(row.get("event_type") or row.get("decision") or "?")
        reason = (
            row.get("reason")
            or (row.get("fields") or {}).get("reason")
            or row.get("model_id")
            or ""
        )
        out.append(f"{ev_type}: {_truncate(str(reason), 180)}")
    return _bullet(out, "no audit events")


def _parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        # Allow trailing Z (Python <3.11 doesn't accept Z).
        s2 = s.replace("Z", "+00:00") if s.endswith("Z") else s
        dt = datetime.fromisoformat(s2)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def section_pm_letter(data_dir: Path, *, max_chars: int = 600) -> list[str]:
    letters_dir = data_dir / "llm_reports"
    if not letters_dir.exists():
        return _bullet([], "no PM letter found")

    candidates = sorted(letters_dir.glob("weekly_letter_*.md"))
    if not candidates:
        return _bullet([], "no PM letter found")

    latest = candidates[-1]
    try:
        text = latest.read_text(encoding="utf-8").strip()
    except OSError:
        return _bullet([], "no PM letter readable")

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    # Skip a leading title line if it looks like a markdown heading.
    excerpt = ""
    for para in paragraphs:
        if para.startswith("#"):
            continue
        excerpt = para
        break
    if not excerpt and paragraphs:
        excerpt = paragraphs[0]

    if not excerpt:
        return _bullet([], f"empty letter: {latest.name}")

    return [f"_From {latest.name}:_", "", _truncate(excerpt, max_chars)]


def section_open_questions(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "active_learner" / f"queries_{date}.jsonl"
    rows = _read_jsonl(path)
    if not rows:
        return _bullet([], "no open uncertainty queries")

    def _key(r: dict[str, Any]) -> float:
        try:
            return float(r.get("uncertainty_score") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    rows.sort(key=_key, reverse=True)
    out: list[str] = []
    for row in rows[:limit]:
        contract = row.get("contract") or row.get("contract_id") or "?"
        prob = row.get("predicted_prob")
        unc = row.get("uncertainty_score")
        prob_s = f"p={float(prob):.2f}" if isinstance(prob, (int, float)) else "p=?"
        unc_s = f"H={float(unc):.3f}" if isinstance(unc, (int, float)) else "H=?"
        out.append(f"`{contract}` ({prob_s}, {unc_s})")
    return _bullet(out, "no open questions")


def section_tournament(data_dir: Path, *, limit: int = 3) -> list[str]:
    """Best-effort tournament leaderboard summary."""
    candidates = [
        data_dir / "tournament" / "leaderboard_latest.json",
        data_dir / "tournament" / "leaderboard.jsonl",
    ]
    rows: list[dict[str, Any]] = []
    for path in candidates:
        if not path.exists():
            continue
        if path.suffix == ".json":
            doc = _read_json(path)
            if isinstance(doc, dict):
                # leaderboard_latest.json is { variant_name: {...stats} }
                rows = [{"name": k, **v} for k, v in doc.items() if isinstance(v, dict)]
            elif isinstance(doc, list):
                rows = [r for r in doc if isinstance(r, dict)]
            break
        # JSONL — take the last batch.
        rows = _read_jsonl(path)
        break

    if not rows:
        return _bullet([], "no tournament leaderboard")

    rows.sort(
        key=lambda r: int(r.get("realized_30d_cents") or r.get("pnl_cents") or 0),
        reverse=True,
    )
    out: list[str] = []
    for row in rows[:limit]:
        name = row.get("name") or row.get("variant") or "?"
        domain = row.get("domain") or "?"
        pnl = row.get("realized_30d_cents") or row.get("pnl_cents") or 0
        try:
            pnl_dollars = int(pnl) / 100.0
        except (TypeError, ValueError):
            pnl_dollars = 0.0
        sharpe = row.get("sharpe_30d") or row.get("sharpe") or 0
        try:
            sharpe_f = float(sharpe)
        except (TypeError, ValueError):
            sharpe_f = 0.0
        out.append(f"**{name}** [{domain}] 30d=${pnl_dollars:.2f} sharpe={sharpe_f:.2f}")
    return _bullet(out, "no tournament leaderboard")


# ---------------------------------------------------------------------------
# Headline — pick the single most-attention-worthy thing.
# ---------------------------------------------------------------------------


def build_headline(
    *,
    sec_rows: list[dict[str, Any]],
    log_rows: list[dict[str, Any]],
    audit_rows: list[dict[str, Any]],
) -> str:
    """One-line top-of-brief summary."""
    # Kill switches always win.
    for row in audit_rows:
        ev = str(row.get("event_type") or row.get("decision") or "").upper()
        if "KILL" in ev:
            reason = row.get("reason") or (row.get("fields") or {}).get("reason") or ""
            return f"Kill switch tripped: {_truncate(str(reason), 160)}"

    # Then highest scoring SEC alert.
    if sec_rows:
        top = max(sec_rows, key=lambda r: int(r.get("anomaly_score") or 0))
        score = int(top.get("anomaly_score") or 0)
        if score >= 70:
            ticker = top.get("ticker", "?")
            form = top.get("form_type", "?")
            return f"SEC alert: {ticker} {form} score={score}"

    # Then highest log anomaly.
    if log_rows:
        top = max(log_rows, key=lambda r: int(r.get("anomaly_score") or 0))
        score = int(top.get("anomaly_score") or 0)
        if score >= 70:
            service = top.get("service", "?")
            return f"Log anomaly: {service} score={score}"

    return "Nothing screaming overnight — review sections below."


# ---------------------------------------------------------------------------
# Markdown assembly
# ---------------------------------------------------------------------------


def build_brief(
    *,
    date: str,
    data_dir: Path | None = None,
    now: datetime | None = None,
) -> str:
    """Return the assembled Markdown brief."""
    data_dir = data_dir or _data_dir()
    now = now or datetime.now(UTC)

    # Pre-load the few sources used for the headline so we don't re-read.
    sec_rows = _read_jsonl(data_dir / "research" / "alerts" / f"{date}.jsonl")
    log_rows = _read_jsonl(data_dir / "llm_reports" / f"log_review_{date}.jsonl")
    log_rows = [r for r in log_rows if r.get("service") and r.get("service") != "__meta__"]
    audit_rows: list[dict[str, Any]] = []
    for cand in (data_dir / "audit_trail.jsonl", data_dir / "audit" / "trading_audit.jsonl"):
        if cand.exists():
            audit_rows.extend(_read_jsonl(cand))

    # Sections (order is the contract).
    sections: list[tuple[str, list[str]]] = []
    sections.append(("Headline", [build_headline(
        sec_rows=sec_rows, log_rows=log_rows, audit_rows=audit_rows,
    )]))
    sections.append(("SEC Alerts", section_sec_alerts(data_dir, date)))
    sections.append(("Notable Fills", section_fills(data_dir, date)))
    sections.append(("Regime", section_regime(data_dir)))
    sections.append(("Anomalies", section_log_anomalies(data_dir, date)))
    sections.append(("Top Debate Verdicts", section_debate_verdicts(data_dir, date)))

    # Optional sections — only include when they have content (commit / whale / tournament).
    extras = [
        ("Commit Review", section_commit_review(data_dir, date)),
        ("Whale Narratives", section_whales(data_dir, date)),
        ("Tournament", section_tournament(data_dir)),
        ("Audit (24h)", section_audit(data_dir)),
    ]
    for header, lines in extras:
        if lines:
            sections.append((header, lines))

    sections.append(("This Week's PM Letter Excerpt", section_pm_letter(data_dir)))
    sections.append(("Open Questions", section_open_questions(data_dir, date)))

    # Render.
    parts: list[str] = []
    parts.append(f"# Sibyl Operator Brief — {date}")
    parts.append("")
    for header, lines in sections:
        parts.append(f"## {header}")
        parts.extend(lines)
        parts.append("")

    parts.append(
        f"_Generated by Sibyl operator-brief at {now.strftime('%Y-%m-%dT%H:%M:%SZ')} "
        f"UTC. Sources: {SOURCE_COUNT} jobs aggregated._"
    )
    return "\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Output sinks
# ---------------------------------------------------------------------------


def write_brief(markdown: str, *, data_dir: Path, date: str) -> Path:
    """Persist the brief to ``data/llm_reports/operator_brief_<date>.md``."""
    out_dir = data_dir / "llm_reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"operator_brief_{date}.md"
    out_path.write_text(markdown, encoding="utf-8")
    return out_path


def push_to_webhook(markdown: str, *, notifier: Any | None = None) -> bool:
    """Send the brief via :class:`WebhookNotifier`. Returns True on success."""
    if notifier is None:
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier
        except ImportError as exc:
            logger.warning("WebhookNotifier import failed: %s", exc)
            return False
        notifier = WebhookNotifier.from_env()

    if not getattr(notifier.config, "urls", None):
        logger.info("no webhook URLs configured; skipping push")
        return False

    # Discord/Matrix bodies have a 2k-char-ish ceiling — chunk if needed.
    body = markdown
    if len(body) > 1900:
        body = body[:1850].rstrip() + "\n\n…(truncated; full brief on disk)"

    try:
        return bool(notifier.notify_sync("system", body, {"source": "operator_brief"}))
    except Exception as exc:  # noqa: BLE001
        logger.warning("webhook push failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@app.command("run")
def run(
    date: str | None = typer.Option(
        None,
        "--date",
        help="Brief date (YYYY-MM-DD). Defaults to yesterday in UTC.",
    ),
    push_webhook: bool = typer.Option(
        False,
        "--push-webhook",
        help="POST the brief to the configured WebhookNotifier; otherwise stdout.",
    ),
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Override data root (defaults to $SIBYL_DATA_DIR or 'data')."
    ),
    no_persist: bool = typer.Option(
        False, "--no-persist", help="Skip writing the markdown to disk (debug)."
    ),
) -> None:
    """Build the daily operator brief and print/push it."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    date = date or _yesterday_utc()
    data_dir = data_dir or _data_dir()

    markdown = build_brief(date=date, data_dir=data_dir)

    if not no_persist:
        out_path = write_brief(markdown, data_dir=data_dir, date=date)
        logger.info("wrote operator brief to %s", out_path)

    if push_webhook:
        ok = push_to_webhook(markdown)
        logger.info("webhook push: %s", "ok" if ok else "skipped/failed")
    else:
        typer.echo(markdown)


if __name__ == "__main__":
    app()
