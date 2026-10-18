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

Phase E (Sibyl Ops Console) extends this with:

  * :func:`build_block_kit_digest` — converts the same structured digest
    into Slack Block Kit blocks (header / divider / sections / context).
  * :func:`llm_headline` — feeds the structured summary to the local 70B
    model (via ``sibyl.llm.factory.get_llm_client``) for a 6-bullet
    overnight summary, prepended at the top of the digest.
  * ``--coverage-days`` flag controls how many trailing days are
    aggregated (default 1 = yesterday; use 3 on Mondays for weekends).
  * ``--push-webhook`` now passes ``severity="info"`` so the digest
    routes to ``SLACK_CHANNEL_DIGEST`` (Phase C channel routing).

Usage::

    uv run python scripts/operator_brief.py run                       # stdout
    uv run python scripts/operator_brief.py run --date 2026-04-23     # specific date
    uv run python scripts/operator_brief.py run --push-webhook        # send + persist
    uv run python scripts/operator_brief.py run --coverage-days 3     # Monday weekend catch-up
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import typer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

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

# Slack Block Kit hard limits (per
# https://api.slack.com/reference/block-kit/blocks).
BLOCK_KIT_MAX_BLOCKS = 50
BLOCK_KIT_MAX_TEXT_CHARS = 3000  # mrkdwn ``text`` field; below the 4000 ceiling.


@dataclass
class Brief:
    """Structured operator brief.

    The Markdown renderer and the Block Kit renderer both consume this
    same structure so they cannot drift. ``llm_headline`` is a separate
    list of bullets prepended on top of the deterministic ``headline``.
    """

    date: str
    now: datetime
    headline: str
    sections: list[tuple[str, list[str]]] = field(default_factory=list)
    llm_headline: list[str] = field(default_factory=list)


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


# Post-flight outcomes the brief does not mention (#2592 panel row 1). Every
# other outcome is shown, including ok_after_retry:<first> (round 2, R2-1).
# Must equal overnight_log_review.POSTFLIGHT_QUIET_OUTCOMES (pinned by a test).
_QUIET_POSTFLIGHT_OUTCOMES = frozenset({"ok", "not_run"})


def _is_legacy_complete(summ: dict[str, Any], n_aborted: int) -> bool:
    """A pre-#2578 run_summary (no ``status``) that provably reviewed every unit.

    Nothing aborted and ``units_reviewed == units_total > 0``. A legacy row with
    aborts, or missing either count, still shows as ``status=unknown``.
    """
    if "status" in summ or n_aborted:
        return False
    total, reviewed = summ.get("units_total"), summ.get("units_reviewed")
    return isinstance(total, int) and total > 0 and reviewed == total


def _log_review_coverage(rows: list[dict[str, Any]], *, label: str = "") -> list[str]:
    """One line per run_summary of a log review that was not complete (#2578).

    A partial review exits 0, so the unit is no longer red; this line is where
    the not-reviewed count stays visible. ``label`` names the run (its date).
    A ``postflight_outcome`` other than ok / not_run is shown; rows written
    before that field existed fall back to ``postflight_reason``.
    """
    coverage: list[str] = []
    for summ in (r for r in rows if r.get("type") == "run_summary"):
        n_aborted = int(summ.get("units_aborted") or 0)
        if _is_legacy_complete(summ, n_aborted):
            continue
        status = summ.get("status") or "unknown"
        if n_aborted or status != "complete":
            postflight = summ.get("postflight_outcome") or summ.get("postflight_reason")
            loud_postflight = bool(postflight) and postflight not in _QUIET_POSTFLIGHT_OUTCOMES
            reasons_list = [str(x) for x in summ.get("aborted_reasons") or []]
            if not reasons_list and summ.get("failure_reason"):
                reasons_list = [str(summ["failure_reason"])]
            reasons = ",".join(reasons_list) or "none"
            extra = f", postflight={postflight}" if loud_postflight else ""
            coverage.append(
                f"**log review coverage{label}**: {n_aborted} of "
                f"{summ.get('units_total', '?')} unit(s) not reviewed "
                f"(status={status}, reasons={reasons}{extra})"
            )
    return coverage


def latest_log_review_coverage(data_dir: Path, now: datetime, dates: list[str]) -> list[str]:
    """Coverage of the run that wrote today's (UTC) report, when not in ``dates``.

    The brief covers yesterday's UTC files, but the log review writes today's
    UTC file the same morning. The brief does not race it: its unit is ordered
    ``After=`` the log review (deploy/systemd/sibyl-operator-brief.service:3),
    so a start queued while the review runs waits for the oneshot to finish.
    On a full-budget night the brief therefore arrives later than its 12:00Z
    timer: the soft budget ends about 12:20Z under EDT and 13:20Z under EST,
    the call in flight then finishes (run_batch checks the budget only between
    units; up to two 300s reads) and the post-flight runs, so up to about
    12:35Z / 13:35Z; the hard kill bounds it at about 12:50Z / 13:50Z. Without this, a
    partial run (exit 0, unit green) would first reach the brief ~27h after it
    ran.
    """
    from sibyl.civil import Basis, civil_day

    latest = civil_day(now, Basis.INTERNAL_UTC).isoformat()
    if latest in dates:
        return []
    rows = _read_jsonl(data_dir / "llm_reports" / f"log_review_{latest}.jsonl")
    return _log_review_coverage(rows, label=f" (latest run, {latest})")


def section_log_anomalies(data_dir: Path, date: str, *, limit: int = 5) -> list[str]:
    path = data_dir / "llm_reports" / f"log_review_{date}.jsonl"
    all_rows = _read_jsonl(path)
    rows = [r for r in all_rows if r.get("service") and r.get("service") != "__meta__"]
    # #2578: shown here, where a high anomaly score (which wins the headline)
    # cannot hide it.
    coverage = _log_review_coverage(all_rows, label=f" ({date})")
    if not rows:
        if coverage:
            return _bullet(coverage, "")
        return _bullet([], "no overnight log review (or no anomalies)")

    def _key(r: dict[str, Any]) -> int:
        try:
            return int(r.get("anomaly_score") or 0)
        except (TypeError, ValueError):
            return 0

    rows.sort(key=_key, reverse=True)
    out: list[str] = list(coverage)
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
        out.append(f"`{fill_id}` [{domain}] repeat={repeat}: {_truncate(str(rationale), 180)}")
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

    # An incomplete overnight scan must not read as an all-clear: aborted rows
    # carry anomaly_score=None, so score-only logic above never sees them.
    n_aborted = sum(1 for r in log_rows if r.get("aborted"))
    if n_aborted:
        return (
            f"Overnight log review INCOMPLETE — {n_aborted} unit(s) not reviewed; "
            "sections below cover only the reviewed prefix."
        )

    return "Nothing screaming overnight — review sections below."


# ---------------------------------------------------------------------------
# Markdown assembly
# ---------------------------------------------------------------------------


def build_brief_struct(
    *,
    date: str,
    data_dir: Path | None = None,
    now: datetime | None = None,
    coverage_days: int = 1,
) -> Brief:
    """Assemble the structured brief used by both renderers.

    ``coverage_days`` controls how many trailing dates are scanned for
    daily-keyed JSONL files (SEC alerts, fills, log review, debates,
    commit review, whale narratives, active-learner queries). Defaults
    to 1 (just ``date``); pass 3 on Mondays to cover the weekend.
    """
    data_dir = data_dir or _data_dir()
    now = now or datetime.now(UTC)

    dates = _coverage_dates(date, coverage_days)

    # Pre-load the few sources used for the headline so we don't re-read.
    sec_rows: list[dict[str, Any]] = []
    log_rows: list[dict[str, Any]] = []
    for d in dates:
        sec_rows.extend(_read_jsonl(data_dir / "research" / "alerts" / f"{d}.jsonl"))
        log_rows.extend(_read_jsonl(data_dir / "llm_reports" / f"log_review_{d}.jsonl"))
    log_rows = [r for r in log_rows if r.get("service") and r.get("service") != "__meta__"]
    audit_rows: list[dict[str, Any]] = []
    for cand in (data_dir / "audit_trail.jsonl", data_dir / "audit" / "trading_audit.jsonl"):
        if cand.exists():
            audit_rows.extend(_read_jsonl(cand))

    headline = build_headline(
        sec_rows=sec_rows,
        log_rows=log_rows,
        audit_rows=audit_rows,
    )

    # Sections (order is the contract).
    sections: list[tuple[str, list[str]]] = []
    sections.append(("Headline", [headline]))
    sections.append(("SEC Alerts", _multi_day(section_sec_alerts, data_dir, dates)))
    sections.append(("Notable Fills", _multi_day(section_fills, data_dir, dates)))
    sections.append(("Regime", section_regime(data_dir)))
    anomalies = _multi_day(section_log_anomalies, data_dir, dates)
    latest_coverage = latest_log_review_coverage(data_dir, now, dates)
    if latest_coverage:
        # Prepend, dropping nothing: an in-range day's "no overnight log review"
        # placeholder is still true of that day (#2592 panel row 9).
        anomalies = _bullet(latest_coverage, "") + anomalies
    sections.append(("Anomalies", anomalies))
    sections.append(("Top Debate Verdicts", _multi_day(section_debate_verdicts, data_dir, dates)))

    # Optional sections — only include when they have content.
    extras = [
        ("Commit Review", _multi_day(section_commit_review, data_dir, dates)),
        ("Whale Narratives", _multi_day(section_whales, data_dir, dates)),
        ("Tournament", section_tournament(data_dir)),
        ("Audit (24h)", section_audit(data_dir)),
    ]
    for header, lines in extras:
        if lines:
            sections.append((header, lines))

    sections.append(("This Week's PM Letter Excerpt", section_pm_letter(data_dir)))
    sections.append(("Open Questions", _multi_day(section_open_questions, data_dir, dates)))

    return Brief(date=date, now=now, headline=headline, sections=sections)


def _coverage_dates(date: str, coverage_days: int) -> list[str]:
    """Return ``coverage_days`` dates ending at (and including) ``date``."""
    coverage_days = max(1, int(coverage_days))
    try:
        end = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return [date]
    dates = [(end - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(coverage_days)]
    return list(reversed(dates))


def _multi_day(fn: Any, data_dir: Path, dates: list[str], **kwargs: Any) -> list[str]:
    """Combine per-date section output, dropping placeholder rows when at least
    one real bullet was produced. Best-effort: any date that yields a real
    bullet wins; only when every date produced placeholders do we keep one.
    """
    real: list[str] = []
    placeholders: list[str] = []
    for d in dates:
        try:
            lines = fn(data_dir, d, **kwargs)
        except TypeError:
            # Section function with no `date` param (defensive).
            lines = fn(data_dir, **kwargs)
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("- _") and stripped.endswith("_"):
                placeholders.append(line)
            else:
                real.append(line)
    if real:
        return real
    return placeholders[:1] if placeholders else []


def build_brief(
    *,
    date: str,
    data_dir: Path | None = None,
    now: datetime | None = None,
    coverage_days: int = 1,
) -> str:
    """Return the assembled Markdown brief."""
    brief = build_brief_struct(date=date, data_dir=data_dir, now=now, coverage_days=coverage_days)
    return render_markdown(brief)


def render_markdown(brief: Brief) -> str:
    """Render a :class:`Brief` to Markdown."""
    parts: list[str] = []
    parts.append(f"# Sibyl Operator Brief — {brief.date}")
    parts.append("")
    for header, lines in brief.sections:
        parts.append(f"## {header}")
        parts.extend(lines)
        parts.append("")

    parts.append(
        f"_Generated by Sibyl operator-brief at "
        f"{brief.now.strftime('%Y-%m-%dT%H:%M:%SZ')} UTC. "
        f"Sources: {SOURCE_COUNT} jobs aggregated._"
    )
    return "\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Block Kit rendering
# ---------------------------------------------------------------------------


def _operator_tz() -> Any:
    """Resolve the operator-local timezone, falling back to UTC."""
    name = os.environ.get("OPERATOR_TZ", "America/New_York").strip() or "America/New_York"
    if ZoneInfo is None:
        return UTC
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — fall back, never raise from a renderer.
        return UTC


def _local_date_str(date: str, tz: Any) -> str:
    """Format ``date`` with the day-of-week in the operator-local tz."""
    try:
        d = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=tz)
    except ValueError:
        return date
    # %a %b %d, %Y → "Fri Apr 24, 2026". Cross-platform safe (no %-d).
    return d.strftime("%a %b %d, %Y")


def _section_block(header: str, lines: list[str]) -> dict[str, Any]:
    """Build a single mrkdwn section block from ``(header, lines)``."""
    body = "\n".join(lines) if lines else "_no data_"
    text = f"*{header}*\n{body}"
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": text},
    }


def _chunk_text_for_section(header: str, lines: list[str]) -> list[dict[str, Any]]:
    """Split a section into multiple Block Kit blocks if its text exceeds
    ``BLOCK_KIT_MAX_TEXT_CHARS``. Continuation blocks repeat the header
    with a ``(cont.)`` marker so context isn't lost.
    """
    blocks: list[dict[str, Any]] = []
    if not lines:
        blocks.append(_section_block(header, []))
        return blocks

    # Try the simple case first.
    candidate = _section_block(header, lines)
    if len(candidate["text"]["text"]) <= BLOCK_KIT_MAX_TEXT_CHARS:
        return [candidate]

    # Greedy chunk by lines.
    current: list[str] = []
    label = header
    base_overhead = len(f"*{label}*\n")
    for line in lines:
        prospective_len = base_overhead + sum(len(x) + 1 for x in current) + len(line) + 1
        if current and prospective_len > BLOCK_KIT_MAX_TEXT_CHARS:
            blocks.append(_section_block(label, current))
            current = []
            label = f"{header} (cont.)"
            base_overhead = len(f"*{label}*\n")
        # If a single line is itself oversized, hard-truncate it.
        if len(line) > BLOCK_KIT_MAX_TEXT_CHARS - base_overhead:
            line = line[: BLOCK_KIT_MAX_TEXT_CHARS - base_overhead - 1] + "…"
        current.append(line)
    if current:
        blocks.append(_section_block(label, current))
    return blocks


def build_block_kit_digest(brief: Brief) -> list[dict[str, Any]]:
    """Convert a :class:`Brief` to Slack Block Kit blocks.

    Layout (per Phase E plan):

    1. (optional) LLM headline section block at the very top
    2. Header block — newspaper emoji + date in operator-local tz
    3. Headline section block
    4. Divider
    5. One section block per :attr:`Brief.sections` entry (chunked if
       the text would exceed the 3000-char mrkdwn limit)
    6. Divider
    7. Context block — generation timestamp + source count

    Slack hard-caps a message at 50 blocks; if the combined render would
    exceed that, trailing sections are dropped and a ``(truncated…)``
    marker is appended to the last section instead.
    """
    blocks: list[dict[str, Any]] = []

    # 1. LLM headline (optional).
    if brief.llm_headline:
        llm_text = "\n".join(brief.llm_headline)
        # Header for clarity in Slack.
        llm_section_text = f"*:robot_face: LLM Overnight Summary*\n{llm_text}"
        if len(llm_section_text) > BLOCK_KIT_MAX_TEXT_CHARS:
            llm_section_text = llm_section_text[: BLOCK_KIT_MAX_TEXT_CHARS - 1] + "…"
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": llm_section_text},
            }
        )

    # 2. Header block.
    tz = _operator_tz()
    local_date = _local_date_str(brief.date, tz)
    blocks.append(
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f":newspaper: Sibyl Operator Brief — {local_date}",
                "emoji": True,
            },
        }
    )

    # 3. Headline section.
    headline_text = brief.headline.strip() or "Nothing screaming overnight."
    if len(headline_text) > BLOCK_KIT_MAX_TEXT_CHARS:
        headline_text = headline_text[: BLOCK_KIT_MAX_TEXT_CHARS - 1] + "…"
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": headline_text},
        }
    )

    # 4. Divider.
    blocks.append({"type": "divider"})

    # 5. Sections (skip the synthesized "Headline" section since we
    # already rendered it as a top-level callout).
    section_blocks: list[dict[str, Any]] = []
    for header, lines in brief.sections:
        if header == "Headline":
            continue
        section_blocks.extend(_chunk_text_for_section(header, lines))

    # 6. Divider.
    # 7. Context block.
    context_text = (
        f"Generated by Sibyl operator-brief at "
        f"{brief.now.strftime('%Y-%m-%dT%H:%M:%SZ')} UTC. "
        f"Sources: {SOURCE_COUNT} jobs aggregated."
    )
    closing_blocks = [
        {"type": "divider"},
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": context_text},
            ],
        },
    ]

    # Apply the 50-block cap.
    overhead = len(blocks) + len(closing_blocks)
    available = BLOCK_KIT_MAX_BLOCKS - overhead
    if available < 0:
        # Pathological: no room even for closing blocks. Trim closing
        # but keep at least the head + one section, never raise.
        return (blocks + closing_blocks)[:BLOCK_KIT_MAX_BLOCKS]

    if len(section_blocks) > available:
        kept = section_blocks[: max(available - 1, 0)]
        # Append a marker block so the operator sees something was
        # truncated (counts toward `available`).
        marker = {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "_…(brief truncated; full markdown on disk at "
                    "`data/llm_reports/operator_brief_<date>.md`)_"
                ),
            },
        }
        section_blocks = kept + [marker] if available > 0 else []

    blocks.extend(section_blocks)
    blocks.extend(closing_blocks)
    return blocks


# ---------------------------------------------------------------------------
# LLM headline hook
# ---------------------------------------------------------------------------


def _structured_summary(brief: Brief) -> dict[str, Any]:
    """Compress a :class:`Brief` to a small dict suitable for an LLM prompt."""
    summary: dict[str, Any] = {
        "date": brief.date,
        "headline": brief.headline,
        "sections": [],
    }
    for header, lines in brief.sections:
        # Skip the synthesized headline section in the summary.
        if header == "Headline":
            continue
        # Trim each line and cap at 5 per section to keep the prompt small.
        cleaned = [ln.lstrip("- ").strip() for ln in lines if ln.strip()]
        summary["sections"].append({"header": header, "items": cleaned[:5]})
    return summary


def llm_headline(structured_summary: dict[str, Any]) -> str:
    """Return 6 short bullets summarizing the operator's overnight.

    Each bullet must cite which source it came from. Falls back to a
    deterministic ``"no LLM available"`` headline on any error.
    """
    fallback = "- _LLM headline unavailable; review sections below._"
    try:
        from sibyl.llm.factory import get_llm_client
    except ImportError:
        logger.info("sibyl.llm.factory unavailable; skipping LLM headline")
        return fallback

    sections_for_prompt = json.dumps(structured_summary.get("sections", []), default=str)
    prompt = (
        "You are Sibyl's morning operator briefing assistant. Below is a "
        "structured summary of overnight LLM/monitoring jobs. Produce "
        "EXACTLY 6 short bullets (one per line, dash-prefixed) summarizing "
        "the operator's overnight. Flag anything needing attention. Each "
        "bullet MUST cite the source it came from in parentheses (e.g. "
        "'(SEC alerts)', '(fill review)', '(debate league)'). Be terse.\n\n"
        f"Date: {structured_summary.get('date', '?')}\n"
        f"Deterministic headline: {structured_summary.get('headline', '')}\n"
        f"Sections (JSON): {sections_for_prompt}\n"
    )

    try:
        client = get_llm_client()
        resp = client.messages.create(
            model="claude-sonnet-4-5-20250929",
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort, never block the brief.
        logger.warning("LLM headline call failed: %s", exc)
        return fallback

    try:
        text = resp.content[0].text  # type: ignore[index, union-attr]
    except (AttributeError, IndexError, TypeError) as exc:
        logger.warning("LLM headline returned an unparseable response: %s", exc)
        return fallback

    text = (text or "").strip()
    if not text:
        return fallback
    return text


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


def push_to_webhook(
    markdown: str,
    *,
    notifier: Any | None = None,
    severity: str = "info",
) -> bool:
    """Send the brief via :class:`WebhookNotifier`. Returns True on success.

    ``severity`` is forwarded to :meth:`WebhookNotifier.notify_sync`. The
    default ``"info"`` routes to ``SLACK_CHANNEL_DIGEST`` when the env
    var is set (Phase C); otherwise the notifier falls through to its
    legacy single-URL behavior.
    """
    if notifier is None:
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier
        except ImportError as exc:
            logger.warning("WebhookNotifier import failed: %s", exc)
            return False
        notifier = WebhookNotifier.from_env()

    has_urls = bool(getattr(notifier.config, "urls", None))
    has_channel = bool(os.environ.get("SLACK_CHANNEL_DIGEST", "").strip()) and bool(
        os.environ.get("SLACK_BOT_TOKEN", "").strip()
    )
    if not has_urls and not has_channel:
        logger.info("no webhook URLs or SLACK_CHANNEL_DIGEST configured; skipping push")
        return False

    # Discord/Matrix bodies have a 2k-char-ish ceiling — chunk if needed.
    body = markdown
    if len(body) > 1900:
        body = body[:1850].rstrip() + "\n\n…(truncated; full brief on disk)"

    try:
        return bool(
            notifier.notify_sync(
                "system",
                body,
                {"source": "operator_brief"},
                severity=severity,
            )
        )
    except TypeError:
        # Older notifier signatures don't accept ``severity``. Fall back so
        # tests with stub notifiers continue to work, and warn so we know.
        logger.debug("notifier.notify_sync does not accept severity kwarg")
        try:
            return bool(notifier.notify_sync("system", body, {"source": "operator_brief"}))
        except Exception as exc:  # noqa: BLE001
            logger.warning("webhook push failed: %s", exc)
            return False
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
    coverage_days: int = typer.Option(
        1,
        "--coverage-days",
        help=(
            "How many trailing days of daily-keyed sources to aggregate. "
            "Default 1 (just --date); use 3 on Mondays to cover the weekend."
        ),
    ),
    no_llm_headline: bool = typer.Option(
        False,
        "--no-llm-headline",
        help="Skip the LLM headline call (deterministic-only mode).",
    ),
) -> None:
    """Build the daily operator brief and print/push it."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    date = date or _yesterday_utc()
    data_dir = data_dir or _data_dir()

    brief = build_brief_struct(date=date, data_dir=data_dir, coverage_days=coverage_days)

    if not no_llm_headline:
        try:
            text = llm_headline(_structured_summary(brief))
            brief.llm_headline = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
        except Exception as exc:  # noqa: BLE001 — never block the brief.
            logger.warning("LLM headline injection failed: %s", exc)

    markdown = render_markdown(brief)

    if not no_persist:
        out_path = write_brief(markdown, data_dir=data_dir, date=date)
        logger.info("wrote operator brief to %s", out_path)

    if push_webhook:
        ok = push_to_webhook(markdown, severity="info")
        logger.info("webhook push: %s", "ok" if ok else "skipped/failed")
    else:
        typer.echo(markdown)


if __name__ == "__main__":
    app()
