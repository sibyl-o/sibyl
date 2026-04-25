"""sibyl status sub-app — read-only Markdown summaries for Telegram.

OpenClaw (or any chat client) shells out ``sibyl status <topic>`` and
relays the Markdown back. All commands are deliberately FREE of side
effects and quick (<2s) so they respond snappily over Telegram.

Output is always Markdown < 4096 chars (Telegram message limit).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def _print_md(md: str) -> None:
    """Print Markdown to stdout. Caller (OpenClaw) relays it as-is."""
    print(md)


def _registry_path() -> Path:
    return Path("models/registry.json")


def _read_registry() -> dict:
    if not _registry_path().exists():
        return {}
    try:
        registry: dict = json.loads(_registry_path().read_text())
        return registry
    except Exception:
        return {}


def status_equity_impl(theme: str | None = None) -> None:
    """Show production model + shadow + last Festina conviction."""
    from sibyl.chat_ops.themes import get_theme

    th = get_theme(theme)
    out: list[str] = [th.header("Sibyl equity status"), ""]
    registry = _read_registry()
    prod_equities = [
        k
        for k, v in registry.items()
        if isinstance(v, dict) and v.get("status") == "production" and "equit" in k.lower()
    ]
    shadow = [
        k
        for k, v in registry.items()
        if isinstance(v, dict) and v.get("status") == "shadow_production"
    ]
    prod_label = th.code(prod_equities[0]) if prod_equities else th.pill("crit", "NONE")
    out.append(f"Production equities model: {prod_label}")
    if shadow:
        out.append(f"Shadow soak: {th.code(', '.join(shadow))}")
    out.append("")

    festina_path = Path("data/festina/equities_v7.json")
    if festina_path.exists():
        try:
            data = json.loads(festina_path.read_text())
            scores = data.get("scores", [])
            run_id = data.get("run_id", "?")
            run_at = data.get("run_at", "?")
            out.append(th.subheader(f"Last Festina run: {th.code(run_id)} at {run_at}"))
            if scores:
                top = sorted(scores, key=lambda s: -s.get("conviction", 0))[:5]
                out.append("Top-5 by conviction:")
                for s in top:
                    ticker = s.get("ticker", "?")
                    conv = s.get("conviction", 0)
                    verdict = s.get("verdict", "")
                    out.append(th.bullet(f"{th.code(ticker)} conviction={conv:.3f} {verdict}"))
        except Exception as e:
            out.append(f"_festina state parse error: {e}_")
    else:
        out.append("_no festina state on disk yet_")

    _print_md("\n".join(out))


def status_festina_impl(theme: str | None = None) -> None:
    """Show last Festina run + IC stats."""
    from sibyl.chat_ops.themes import get_theme

    th = get_theme(theme)
    out: list[str] = [th.header("Festina status"), ""]
    festina_path = Path("data/festina/equities_v7.json")
    if not festina_path.exists():
        out.append("_no Festina state on disk_")
        _print_md("\n".join(out))
        return
    try:
        data = json.loads(festina_path.read_text())
    except Exception as e:
        out.append(f"_festina state parse error: {e}_")
        _print_md("\n".join(out))
        return

    out.append(f"Last run: {th.code(data.get('run_id', '?'))} at {data.get('run_at', '?')}")
    out.append(f"Tickers scored: {data.get('n_tickers', '?')}")
    sources = data.get("source_weights", {})
    if sources:
        out.append(th.subheader("Source weights"))
        for src, w in sorted(sources.items(), key=lambda x: -x[1])[:10]:
            out.append(th.bullet(f"{th.code(src)}: {w:.3f}"))
    out.append("")

    # Festina source IC stats from PG (best-effort)
    try:
        from sibyl.db import get_db

        with get_db().get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT source, mean_ic, ic_ir, n_observations FROM festina_source_stats "
                "ORDER BY ic_ir DESC NULLS LAST LIMIT 5"
            )
            rows = cur.fetchall()
            if rows:
                out.append(th.subheader("Top sources by IC IR (last autofit)"))
                for src, mean_ic, ic_ir, n_obs in rows:
                    mic = f"{mean_ic:.4f}" if mean_ic is not None else "?"
                    iir = f"{ic_ir:.3f}" if ic_ir is not None else "?"
                    out.append(th.bullet(f"{th.code(src)} mean_ic={mic} IR={iir} n={n_obs}"))
    except Exception as e:
        out.append(f"_festina_source_stats unavailable: {type(e).__name__}_")

    _print_md("\n".join(out))


def status_risk_impl(theme: str | None = None) -> None:
    """Show kill_switch state + recent halt activity."""
    from sibyl.chat_ops.themes import get_theme

    # Risk page is alert-leaning by default — use 'alert' when caller
    # didn't specify so HALT messages get the loud treatment.
    th = get_theme(theme or "alert")
    out: list[str] = [th.header("Risk status"), ""]

    halt_file = Path("/tmp/sibyl-dx/halt.json")
    if halt_file.exists():
        try:
            halt = json.loads(halt_file.read_text())
            if halt.get("halted"):
                out.append(f"{th.pill('crit', 'HALTED')}: {halt.get('reason', '?')}")
                out.append(
                    th.bullet(f"source: {halt.get('source', '?')} at {halt.get('halted_at', '?')}")
                )
            else:
                out.append(
                    f"{th.pill('ok', 'CLEARED')} halt.json present but halted=false "
                    "(cleared, not yet removed)"
                )
        except Exception as e:
            out.append(f"_halt.json parse error: {e}_")
    else:
        out.append(f"{th.pill('ok', 'ARMED')} no halt sentinel — trading active")

    # Recent HALT chat-actions
    try:
        from sibyl.chat_ops.actions import ChatActions

        recent = ChatActions().list_recent(kind="HALT", limit=5)
        if recent:
            out.append("")
            out.append(th.subheader("Recent HALT actions"))
            for a in recent:
                age_min = (datetime.now(UTC) - a.requested_at).total_seconds() / 60
                reason = (a.payload or {}).get("reason", "?")[:40]
                out.append(th.bullet(f"#{a.action_id} {a.status} ({age_min:.0f}m ago): {reason}"))
    except Exception as e:
        out.append(f"_chat_actions unavailable: {type(e).__name__}_")

    _print_md("\n".join(out))


def status_research_impl(window_hours: int, theme: str | None = None) -> None:
    """Show research-loop digest. Reuses digest_renderer."""
    from sibyl.research.digest_renderer import render_digest

    _print_md(render_digest(window_hours=window_hours, theme=theme))


def status_models_impl(theme: str | None = None) -> None:
    """Show production + shadow + recent promotions."""
    from sibyl.chat_ops.themes import get_theme

    th = get_theme(theme)
    out: list[str] = [th.header("Models status"), ""]
    registry = _read_registry()
    if not registry:
        out.append("_registry not found or empty_")
        _print_md("\n".join(out))
        return
    by_status: dict[str, list[str]] = {}
    for k, v in registry.items():
        if not isinstance(v, dict):
            continue
        s = v.get("status", "unknown")
        by_status.setdefault(s, []).append(k)
    prod = by_status.get("production", [])
    shadow = by_status.get("shadow_production", [])
    exp = by_status.get("experimental", [])
    deprecated = by_status.get("deprecated", [])
    out.append(
        f"{th.code(str(len(prod)))} production · {th.code(str(len(shadow)))} shadow · "
        f"{th.code(str(len(exp)))} experimental · {th.code(str(len(deprecated)))} deprecated"
    )
    out.append("")
    out.append(th.subheader("Production"))
    for m in sorted(prod):
        out.append(th.bullet(th.code(m)))
    if shadow:
        out.append("")
        out.append(th.subheader("Shadow soak"))
        for m in sorted(shadow):
            out.append(th.bullet(th.code(m)))
    _print_md("\n".join(out))


def status_routines_impl(theme: str | None = None) -> None:
    """Show last fire time of each claude-routine (from log dir mtimes)."""
    from sibyl.chat_ops.themes import get_theme

    th = get_theme(theme)
    out: list[str] = [th.header("Claude-routines status"), ""]
    log_dir = Path(os.environ.get("CLAUDE_ROUTINES_LOG_DIR", "/home/sibyl/claude-routines/logs"))
    if not log_dir.exists():
        out.append(f"_log dir {log_dir} not found_")
        _print_md("\n".join(out))
        return

    # Group by routine prefix (strip date suffix)
    last_fire: dict[str, datetime] = {}
    for p in log_dir.iterdir():
        if not p.is_file() or not p.name.endswith(".log"):
            continue
        # Filenames are like "07-research-audit-2026-04-25T143000.log"
        # — strip from the date marker
        stem = p.stem
        for sep in ("-2026-", "-2027-", "-2025-"):
            if sep in stem:
                stem = stem.split(sep)[0]
                break
        mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC)
        if stem not in last_fire or mtime > last_fire[stem]:
            last_fire[stem] = mtime

    if not last_fire:
        out.append("_no routine logs found yet_")
        _print_md("\n".join(out))
        return

    now = datetime.now(UTC)
    for routine in sorted(last_fire.keys()):
        when = last_fire[routine]
        age_h = (now - when).total_seconds() / 3600
        out.append(th.bullet(f"{th.code(routine)} last fired {age_h:.1f}h ago"))
    _print_md("\n".join(out))
