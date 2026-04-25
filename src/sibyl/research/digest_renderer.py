"""Render the daily research-loop digest as Telegram-ready Markdown.

Pure read-side: pulls last-24h ticket counts + recent outcomes from
:class:`ResearchQueue`, leaderboard from disk, and shadow/production
status from `models/registry.json`. No claude calls — this is a
summary of what the audit/hypothesis/tournament routines already
produced.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def render_digest(window_hours: int = 24, theme: str | None = None) -> str:
    """Render the digest as Markdown for Telegram.

    Designed to be < 4096 chars (Telegram message limit). High-severity
    audit findings and top-5 leaderboard entries are surfaced; the rest
    is summarized.

    Args:
        window_hours: lookback window for queue activity.
        theme: name of a chat-ops theme (``digest``, ``bloomberg``,
            ``alert``, ``compact``). Default ``digest`` — calm bullets
            with 📊 header prefix. Pass ``bloomberg`` for terminal
            density.
    """
    from sibyl.chat_ops.themes import get_theme
    from sibyl.research.queue import ResearchQueue

    th = get_theme(theme or "digest")

    out: list[str] = []
    out.append(th.header(f"Sibyl research digest — last {window_hours}h"))
    out.append("")

    q = ResearchQueue()
    try:
        stats = q.stats(window_hours=window_hours)
    except Exception as e:
        out.append(f"_queue stats unavailable: {type(e).__name__}: {e}_\n")
        stats = {}

    if stats:
        out.append(th.subheader("Queue activity"))
        for kind in sorted(stats):
            kind_stats = stats[kind]
            counts = ", ".join(f"{st}={n}" for st, n in sorted(kind_stats.items()))
            out.append(th.bullet(f"{th.code(kind)}: {counts}"))
        out.append("")
    else:
        out.append("_no queue activity_\n")

    # Recent audit findings
    audits: list = []
    try:
        audits = q.recent_outcomes(kind="AUDIT", hours=window_hours)
    except Exception:
        pass
    high_findings: list[tuple[int, dict]] = []
    pr_count = 0
    for t in audits:
        oc = t.outcome or {}
        for f in oc.get("findings", []) or []:
            if f.get("severity") == "HIGH":
                high_findings.append((t.ticket_id, f))
        if oc.get("pr_url"):
            pr_count += 1

    if audits:
        out.append(
            th.subheader(
                f"Audit: {len(audits)} ticket(s), {len(high_findings)} HIGH finding(s), "
                f"{pr_count} auto-PR(s)"
            )
        )
        for tid, f in high_findings[:5]:
            sev = f.get("severity", "?")
            risk = f.get("risk_class", "")
            file_ = f.get("file", "?")
            line_no = f.get("line")
            desc = f.get("description", "")[:120]
            loc = f"{file_}:{line_no}" if line_no else file_
            out.append(th.bullet(f"{sev} [{risk}] {th.code(loc)} — {desc} (ticket {tid})"))
        out.append("")

    # Hypothesis activity
    hypos: list = []
    try:
        hypos = q.recent_outcomes(kind="HYPOTHESIS", hours=window_hours)
    except Exception:
        pass
    if hypos:
        accepted = sum(
            len((t.outcome or {}).get("child_tournament_features", []) or []) for t in hypos
        )
        out.append(
            th.subheader(
                f"Hypothesis: {len(hypos)} paper(s) processed, "
                f"{accepted} new tournament candidate(s)"
            )
        )
        for t in hypos[:3]:
            oc = t.outcome or {}
            paper = (oc.get("paper_url") or "")[:60]
            children = oc.get("child_tournament_features", []) or []
            kids = ", ".join(children[:3]) if children else "(none accepted)"
            out.append(
                th.bullet(
                    f"ticket {t.ticket_id}: {paper}{'…' if len(paper) >= 60 else ''} → {kids}"
                )
            )
        out.append("")

    # Tournament leaderboard
    leaderboard_path = Path("data/research/tournament_leaderboard.json")
    if leaderboard_path.exists():
        try:
            board = json.loads(leaderboard_path.read_text())
            if board:
                out.append(th.subheader("Tournament leaderboard (top 5)"))
                for entry in board[:5]:
                    name = entry.get("challenger_name", "?")
                    mean_ic = entry.get("mean_ic")
                    dsr = entry.get("deflated_sharpe")
                    streak = entry.get("consecutive_lead_rounds", 0)
                    eligible = "✓" if entry.get("eligible_for_shadow_soak") else " "
                    ic_str = f"IC={mean_ic:.4f}" if mean_ic is not None else "IC=?"
                    dsr_str = f"DSR={dsr:.2f}" if dsr is not None else "DSR=?"
                    out.append(
                        th.bullet(
                            f"{eligible} {th.code(name)} — {ic_str}, {dsr_str}, streak={streak}"
                        )
                    )
                out.append("")
        except Exception as exc:
            out.append(f"_leaderboard parse error: {exc}_\n")

    # Production model status
    registry_path = Path("models/registry.json")
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text())
            shadow = [
                k
                for k, v in registry.items()
                if isinstance(v, dict) and v.get("status") == "shadow_production"
            ]
            prod = [
                k
                for k, v in registry.items()
                if isinstance(v, dict) and v.get("status") == "production"
            ]
            out.append(th.subheader(f"Models: {len(prod)} prod, {len(shadow)} in shadow soak"))
            if shadow:
                out.append(th.bullet(f"shadow: {', '.join(shadow[:5])}"))
            out.append("")
        except Exception:
            pass

    out.append(f"_generated {datetime.now(UTC).isoformat()}_")
    return "\n".join(out)


def render_json(window_hours: int = 24) -> str:
    """Structured JSON variant — useful for downstream automation."""
    from sibyl.research.queue import ResearchQueue

    q = ResearchQueue()
    stats: dict[str, Any] = {}
    try:
        stats = q.stats(window_hours=window_hours)
    except Exception as exc:
        stats = {"_error": f"{type(exc).__name__}: {exc}"}
    leaderboard_path = Path("data/research/tournament_leaderboard.json")
    leaderboard = json.loads(leaderboard_path.read_text()) if leaderboard_path.exists() else []
    return json.dumps(
        {
            "window_hours": window_hours,
            "generated_at": datetime.now(UTC).isoformat(),
            "queue_stats": stats,
            "leaderboard": leaderboard,
        },
        indent=2,
        default=str,
    )
