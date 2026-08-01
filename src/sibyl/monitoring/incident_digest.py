"""Morning incident digest (P1c.1) — one Slack message replacing per-window
recurrence spam.

Pure builder + read-only loader. NEVER writes incident state; digest failures
must never route back through IncidentIngress (no alerting-about-alerting).
Schema coupling (read-only): incidents(severity, state, signature_debug,
occurrence_count, first_seen_at, last_seen_at, muted_until, last_escalated_at).

Honest-metrics-only: no closed-count (this system's honesty layer never
reports "resolved" as a quality signal — see incident_reconcile.py and
ADR-021's measurement-first framing). Every query below is bound to the same
``as_of`` so the digest describes one consistent instant, not a smear across
whenever each query happened to run.

Release-clock watchdog (ADR-026 v1.1 exit): ``load_release_clocks`` populates
``DigestSnapshot.release_clocks`` from ROW COUNTS / unit ``ActiveState`` /
file MTIMES only — never journal text (D10). Every sub-loader is individually
fail-soft: an unreadable source yields an explicit ``UNKNOWN (why)`` line,
NEVER a silent omission and NEVER a fabricated healthy line. When the clocks
are present the digest ALWAYS posts (a stalled accrual clock that nobody sees
for 16 days is the exact failure this section exists to prevent — empty-day
suppression applies only to the incident half, and only when no clocks were
loaded, preserving the pre-watchdog contract for old callers).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.db import get_db
from sibyl.monitoring.incident_redact import redact

# Same-package private reuse: `_escape_mrkdwn` is incident_slack's own mrkdwn
# escaper (used internally there too, e.g. for signature/domain text). This
# module must format the identical `signature_debug` text the same way, so it
# reuses that helper rather than forking a second copy that could drift.
from sibyl.monitoring.incident_slack import _escape_mrkdwn

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"
_TOP_N = 5
_SIG_CAP = 120

# --- Release-clock watchdog knobs (ADR-026 v1.1 exit) -----------------------
# Data sources are repo-relative (the digest service runs with
# WorkingDirectory=/home/sibyl/sibyl; scripts/incident_digest.py passes the
# repo root explicitly so a stray cwd can't silently read the wrong tree).
_KALSHI_SETTLE_CACHE = Path("data/settled_crypto_results.jsonl")
_KALSHI_UNIT = "sibyl-paper-crypto.service"
_M2_RETURNS_DIR = Path("data/research/options_sleeve_returns")
_M2_CONTROL_STEM = "control_1n"
# Yardsticks, never members (mirrors write_options_sleeve_returns.py's
# CONTROL_MODEL_ID/BENCHMARK_MODEL_ID): excluded from the max-member count.
_M2_RESERVED_STEMS = frozenset({"control_1n", "benchmark_putwrite"})
_M4_SIDECAR_DIR = Path("data/research")
# The adr025 watch timer's sidecar; watch_* basenames are gitignored so the
# newest is discovered by glob. adr025_mlb_look1_latest.json is the artifact
# scripts/adr025_mlb_look1_watch.py writes today — kept as a fallback so a
# deployment that never renamed to watch_* still surfaces the clock.
_M4_SIDECAR_GLOB = "watch_*.json"
_M4_SIDECAR_FALLBACK = "adr025_mlb_look1_latest.json"
_M4_UNIT = "sibyl-paper-mlb.service"
_M4_DEFAULT_BOUND = 0.01
_SLEEVES_DIR = Path("data/sleeves")
_OPTIONS_TRADE_LOG = Path("data/options_trades.jsonl")
_STRAT_UNIT_GLOB = "sibyl-strat@*"

_KALSHI_STALL_H = 24.0  # settle cache older than this = STALLED (real money)
_M2_FLOOR_ROWS = 30  # the pre-registered 30-row control floor
_M2_FROZEN_BDAYS = 2  # last control row older than this = FROZEN
_DEAD_PRODUCER_BDAYS = 5  # flat-NAV + no-trades window

_LOOK_DEFECTS_ENV = "SIBYL_RELEASE_LOOK_DEFECT_PRS"
_LOOK_DEFECTS_UNSET = "<not yet filed>"

# (rc, stdout, stderr) — injectable so tests never shell out.
CmdRunner = Callable[[list[str]], tuple[int, str, str]]


@dataclass(frozen=True)
class DigestSnapshot:
    as_of: datetime
    open_by_severity: dict[str, int]
    top_open: list[dict[str, Any]]
    opened_24h: int
    escalated_24h: int
    mutes_expiring: list[dict[str, Any]]
    # Release-clock watchdog. None = not populated (old callers/tests keep the
    # pre-watchdog contract, incl. empty-day suppression); a dict — even one
    # full of per-clock "error" entries — always renders a "Release clocks"
    # section, so an unreadable source is an explicit UNKNOWN line, never a
    # silent omission.
    release_clocks: dict[str, Any] | None = None


def load_snapshot(as_of: datetime) -> DigestSnapshot:
    """Single-transaction, read-only PG snapshot; every query bound to ``as_of``.

    Uses ``get_connection()`` (not ``transaction()``) so the connection is
    ALWAYS rolled back on exit regardless of outcome — this loader must never
    commit, matching the module's read-only contract.
    """
    db = get_db()
    with db.get_connection() as conn, conn.cursor() as cur:
        # SET LOCAL (not plain SET) scopes the timeout to this transaction —
        # the connection is pool-shared, so a bare SET would leak the 10s
        # timeout onto whatever the next borrower does with it.
        cur.execute("SET LOCAL statement_timeout = '10s'")

        cur.execute(
            f"SELECT severity, count(*) FROM incidents WHERE state IN {_ACTIVE_STATES} "
            "GROUP BY severity"
        )
        open_by_severity = {str(r[0]): int(r[1]) for r in cur.fetchall()}

        cur.execute(
            "SELECT signature_debug, severity, occurrence_count, first_seen_at, "
            "last_seen_at, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} "
            "ORDER BY occurrence_count DESC LIMIT %s",
            (_TOP_N,),
        )
        top_open = [
            {
                "signature_debug": r[0],
                "severity": r[1],
                "occurrence_count": int(r[2]),
                "first_seen_at": r[3],
                "last_seen_at": r[4],
                "muted_until": r[5],
            }
            for r in cur.fetchall()
        ]

        # Deliberately no state filter here or in escalated_24h below — these are
        # activity counts, not current-state counts, so a since-resolved incident
        # still counts as opened/escalated in the window.
        cur.execute(
            "SELECT count(*) FROM incidents WHERE first_seen_at >= %s",
            (as_of - timedelta(hours=24),),
        )
        opened_24h = int(cur.fetchone()[0])

        cur.execute(
            "SELECT count(*) FROM incidents WHERE last_escalated_at >= %s",
            (as_of - timedelta(hours=24),),
        )
        escalated_24h = int(cur.fetchone()[0])

        cur.execute(
            "SELECT signature_debug, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} AND muted_until >= %s AND muted_until < %s "
            "ORDER BY muted_until",
            (as_of, as_of + timedelta(hours=24)),
        )
        mutes_expiring = [{"signature_debug": r[0], "muted_until": r[1]} for r in cur.fetchall()]

    return DigestSnapshot(
        as_of=as_of,
        open_by_severity=open_by_severity,
        top_open=top_open,
        opened_24h=opened_24h,
        escalated_24h=escalated_24h,
        mutes_expiring=mutes_expiring,
    )


# --- Release-clock population (fail-soft, reads-never-mutates) ---------------


def _run_cmd(argv: list[str]) -> tuple[int, str, str]:
    """Default CmdRunner. Never raises — a missing/hung binary is (127, "", why)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:  # noqa: BLE001 — FileNotFoundError/TimeoutExpired/...
        return 127, "", f"{argv[0]}: {exc}"


def _unit_state(unit: str, run_cmd: CmdRunner = _run_cmd) -> tuple[str | None, str | None]:
    """(state, error) for a systemd unit, user scope first then system.

    ``state`` is derived ONLY from systemd's own ``LoadState``/``ActiveState``/
    ``SubState``/``Result`` properties (D10: never journal text).
    ``("not-found", None)`` = both scopes answered and neither has the unit (a
    fact, not an error); ``(None, why)`` = no scope could be queried at all.
    """
    errors: list[str] = []
    for scope in (["--user"], []):
        rc, out, err = run_cmd(
            [
                "systemctl",
                *scope,
                "show",
                unit,
                "-p",
                "LoadState,ActiveState,SubState,Result",
                "--no-pager",
            ]
        )
        if rc != 0:
            msg = (err or out or "").strip() or f"rc={rc}"
            errors.append(msg.splitlines()[0][:80])
            continue
        props: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                props[key] = value
        if props.get("LoadState") == "not-found":
            continue
        active = props.get("ActiveState") or "?"
        if active == "failed" and props.get("Result"):
            return f"failed (Result={props['Result']})", None
        sub = props.get("SubState") or ""
        return (f"{active} ({sub})" if sub else active), None
    if len(errors) == 2:  # neither scope could even be queried
        return None, "; ".join(errors)
    return "not-found", None


def _mtime_age_h(path: Path, as_of: datetime) -> float | None:
    """Hours between ``path``'s mtime and ``as_of``; None if unstat-able."""
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        return None
    return round((as_of - mtime).total_seconds() / 3600.0, 1)


def _jsonl_rows(path: Path) -> list[dict[str, Any]]:
    """Parse a JSONL file's dict rows; corrupt lines skipped (raises OSError up)."""
    rows: list[dict[str, Any]] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _business_days_between(d1: date, d2: date) -> int:
    """Business days from d1 to d2, exclusive of d1 / inclusive of d2 (weekends
    skipped) — same convention as trading/sleeves/returns_writer.py. 0 if d2<=d1."""
    days = 0
    while d1 < d2:
        d1 += timedelta(days=1)
        if d1.weekday() < 5:
            days += 1
    return days


def _minus_business_days(d: date, n: int) -> date:
    """The date ``n`` business days before ``d`` (weekends skipped)."""
    while n > 0:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def _load_kalshi_clock(root: Path, as_of: datetime, run_cmd: CmdRunner) -> dict[str, Any]:
    """(a) Real-money leg: settle-cache freshness (mtime — the cache rows are
    ``{contract_id, result}`` with no timestamp, so mtime IS the row-age
    signal) + sibyl-paper-crypto ActiveState."""
    path = root / _KALSHI_SETTLE_CACHE
    out: dict[str, Any] = {"age_h": None, "error": None}
    if path.exists():
        out["age_h"] = _mtime_age_h(path, as_of)
        if out["age_h"] is None:
            out["error"] = f"{path.name} unstat-able"
    else:
        out["error"] = f"{path.name} missing under {root / 'data'}"
    out["unit_state"], out["unit_error"] = _unit_state(_KALSHI_UNIT, run_cmd)
    return out


def _load_m2_clock(root: Path, as_of: datetime) -> dict[str, Any]:
    """(b) M2: control_1n row count vs the 30-row floor + last-row date, plus
    the max member-series row count (yardstick stems excluded)."""
    control = root / _M2_RETURNS_DIR / f"{_M2_CONTROL_STEM}.jsonl"
    out: dict[str, Any] = {
        "rows": None,
        "last_date": None,
        "frozen_bdays": None,
        "max_member_rows": None,
        "max_member_stem": None,
        "error": None,
    }
    if not control.exists():
        out["error"] = f"{control.name} missing under {control.parent}"
        return out
    try:
        rows = _jsonl_rows(control)
    except OSError as exc:
        out["error"] = f"{control.name} unreadable: {exc}"
        return out
    out["rows"] = len(rows)
    dates = sorted(str(r["date"]) for r in rows if r.get("date") is not None)
    if dates:
        out["last_date"] = dates[-1]
        try:
            out["frozen_bdays"] = _business_days_between(
                date.fromisoformat(dates[-1]), as_of.date()
            )
        except ValueError:
            out["frozen_bdays"] = None
    member_max, member_stem = None, None
    try:
        for p in sorted((root / _M2_RETURNS_DIR).glob("*.jsonl")):
            if p.stem in _M2_RESERVED_STEMS:
                continue
            n = len(_jsonl_rows(p))
            if member_max is None or n > member_max:
                member_max, member_stem = n, p.stem
    except OSError:
        member_max, member_stem = None, None
    out["max_member_rows"], out["max_member_stem"] = member_max, member_stem
    return out


def _load_m4_clock(root: Path, run_cmd: CmdRunner) -> dict[str, Any]:
    """(c) M4: paired-game count + delta vs bound from the newest adr025 watch
    sidecar JSON (glob — basenames are gitignored), plus sibyl-paper-mlb state."""
    out: dict[str, Any] = {
        "n_used": None,
        "n_target": None,
        "delta": None,
        "bound": None,
        "verdict": None,
        "source": None,
        "error": None,
    }
    sidecar_dir = root / _M4_SIDECAR_DIR
    candidates = sorted(
        sidecar_dir.glob(_M4_SIDECAR_GLOB), key=lambda p: p.stat().st_mtime, reverse=True
    )
    fallback = sidecar_dir / _M4_SIDECAR_FALLBACK
    if fallback.exists():
        candidates.append(fallback)  # after every watch_* — an explicit rename wins
    payload: dict[str, Any] | None = None
    for p in candidates:
        try:
            loaded = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(loaded, dict):
            payload, out["source"] = loaded, p.name
            break
    if payload is None:
        out["error"] = (
            f"no readable {_M4_SIDECAR_GLOB} / {_M4_SIDECAR_FALLBACK} sidecar under {sidecar_dir}"
        )
    else:
        out["n_used"] = payload.get("n_used")
        out["n_target"] = payload.get("n_target")
        out["delta"] = payload.get("delta")
        tol = payload.get("tolerance")
        out["bound"] = tol if isinstance(tol, int | float) else _M4_DEFAULT_BOUND
        out["verdict"] = payload.get("verdict")
    out["unit_state"], out["unit_error"] = _unit_state(_M4_UNIT, run_cmd)
    return out


def _load_dead_producer_clock(root: Path, as_of: datetime) -> dict[str, Any]:
    """(e) For each ``data/sleeves/history_*.jsonl``: zero NAV delta over the
    last 5 business days AND no new options_trades.jsonl entries (file mtime)
    in that window → DEAD-PRODUCER. Positions marked but never trading is
    exactly the failure that hid for 2 weeks."""
    out: dict[str, Any] = {"dead": None, "n_checked": 0, "trades_recent": None, "error": None}
    window_start = _minus_business_days(as_of.date(), _DEAD_PRODUCER_BDAYS)
    trade_log = root / _OPTIONS_TRADE_LOG
    if trade_log.exists():
        age_h = _mtime_age_h(trade_log, as_of)
        if age_h is None:
            out["error"] = f"{trade_log.name} unstat-able"
            return out
        mtime = as_of - timedelta(hours=age_h)
        out["trades_recent"] = mtime.date() > window_start
    else:
        out["trades_recent"] = False  # no trade log = definitively no new entries
    histories = sorted((root / _SLEEVES_DIR).glob("history_*.jsonl"))
    if not histories:
        out["error"] = f"no history_*.jsonl under {root / _SLEEVES_DIR}"
        return out
    dead: list[str] = []
    unreadable: list[str] = []
    for p in histories:
        stem = p.stem.removeprefix("history_")
        try:
            rows = _jsonl_rows(p)
        except OSError:
            unreadable.append(stem)
            continue
        out["n_checked"] += 1
        navs: list[tuple[date, int]] = []
        for r in rows:
            try:
                navs.append((date.fromisoformat(str(r["date"])), int(r["nav_cents"])))
            except (KeyError, TypeError, ValueError):
                continue
        navs.sort()
        # Baseline = last pre-window NAV, so a single in-window point that DID
        # move vs its predecessor is not misread as flat.
        window_navs = [nav for d, nav in navs if d > window_start]
        baseline = [nav for d, nav in navs if d <= window_start][-1:]
        flat = len(set(baseline + window_navs)) <= 1  # incl. no-points-at-all
        if flat and out["trades_recent"] is False:
            dead.append(stem)
    out["dead"] = dead
    if unreadable:
        out["error"] = f"unreadable histories: {', '.join(unreadable)}"
    return out


def _load_arms_down_clock(run_cmd: CmdRunner) -> dict[str, Any]:
    """(f) Arms-down assertion: count active ``sibyl-strat@*`` user units.
    Expected 0 while the dx fleet is decommissioned — any active is a red line."""
    out: dict[str, Any] = {"active": None, "error": None}
    rc, stdout, stderr = run_cmd(
        [
            "systemctl",
            "--user",
            "list-units",
            _STRAT_UNIT_GLOB,
            "--no-legend",
            "--plain",
            "--no-pager",
        ]
    )
    if rc != 0:
        msg = (stderr or stdout or "").strip() or f"rc={rc}"
        out["error"] = msg.splitlines()[0][:120]
        return out
    active: list[str] = []
    for line in stdout.splitlines():
        cols = line.split()
        if len(cols) >= 3 and cols[2] == "active":
            active.append(cols[0])
    out["active"] = active
    return out


def load_release_clocks(
    as_of: datetime,
    *,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    run_cmd: CmdRunner = _run_cmd,
) -> dict[str, Any]:
    """Populate the release-clock watchdog snapshot. NEVER raises.

    Each sub-loader is wrapped so one crashed source degrades to an explicit
    per-clock ``error`` entry (rendered UNKNOWN) while the others still report.
    Verdicts downstream derive only from row counts / unit ActiveState / file
    mtimes gathered here (D10) — the builder never re-reads the world.
    """
    root = Path.cwd() if root is None else root
    env = os.environ if env is None else env

    def _safe(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — fail-soft by contract
            return {"error": f"loader crashed: {exc!r:.120}"}

    return {
        "kalshi": _safe(lambda: _load_kalshi_clock(root, as_of, run_cmd)),
        "m2": _safe(lambda: _load_m2_clock(root, as_of)),
        "m4": _safe(lambda: _load_m4_clock(root, run_cmd)),
        # (d) Ops-settable snapshot field (set in /etc/sibyl/env; no code change
        # needed once the defects-2/3/4 extraction PRs are filed).
        "look_defects": str(env.get(_LOOK_DEFECTS_ENV, "") or _LOOK_DEFECTS_UNSET),
        "dead_producers": _safe(lambda: _load_dead_producer_clock(root, as_of)),
        "arms_down": _safe(lambda: _load_arms_down_clock(run_cmd)),
    }


def _sig(s: str) -> str:
    """Redact -> truncate(120) -> escape — must match SlackProjector's pipeline
    order (``incident_slack.py``'s title formatting), so the same signature
    text never renders differently across the two surfaces."""
    return _escape_mrkdwn(redact(s)[:_SIG_CAP])


def _fmt_ts(dt: datetime | None) -> str:
    """``07-26 01:00Z`` style compact timestamp; ``?`` guards a missing value
    (the loader's columns are NOT NULL today, but this builder must not trust
    that contract to avoid crashing on a future schema/backfill edge case)."""
    return dt.strftime("%m-%d %H:%MZ") if dt is not None else "?"


def _unit_bit(clock: Mapping[str, Any], unit: str) -> str:
    """``sibyl-paper-x active (running)`` / ``... UNKNOWN (why)`` fragment."""
    state = clock.get("unit_state")
    if state is None:
        why = clock.get("unit_error") or "systemctl unavailable"
        return f"{unit} UNKNOWN ({_sig(str(why))})"
    return f"{unit} {_escape_mrkdwn(str(state))}"


def _is_active(state: Any) -> bool:
    return isinstance(state, str) and state.startswith("active")


def _release_clock_lines(clocks: Mapping[str, Any]) -> list[str]:
    """Render the six release-clock lines. Pure — every verdict derives from
    the snapshot's row counts / ActiveState strings / mtime ages (D10).

    Contract: an unreadable source is an explicit ``UNKNOWN (why)`` — never a
    silent omission, never a fabricated healthy line — and ``UNKNOWN`` is
    textually distinct from ``OK`` (no line ever says both).
    """
    lines: list[str] = []

    # (a) FIRST — the real-money Kalshi leg: the only clock where a silent
    # stall costs actual capital.
    k = clocks.get("kalshi") or {}
    unit = _unit_bit(k, "sibyl-paper-crypto")
    age = k.get("age_h")
    if age is None:
        why = k.get("error") or "no data"
        lines.append(f"• Kalshi settle stream: UNKNOWN ({_sig(str(why))}); {unit}")
    else:
        stalled = age > _KALSHI_STALL_H or (
            k.get("unit_state") is not None and not _is_active(k.get("unit_state"))
        )
        verdict = f"STALLED (>{_KALSHI_STALL_H:.0f}h)" if age > _KALSHI_STALL_H else "OK"
        if stalled and age <= _KALSHI_STALL_H:
            verdict = "STALLED (unit not active)"
        lines.append(f"• Kalshi settle stream: {verdict} — settle cache {age}h old; {unit}")

    # (b) M2: control_1n row count vs the 30-row floor.
    m2 = clocks.get("m2") or {}
    if m2.get("rows") is None:
        lines.append(f"• M2 control_1n: UNKNOWN ({_sig(str(m2.get('error') or 'no data'))})")
    else:
        rows, last = m2["rows"], m2.get("last_date") or "?"
        frozen = (m2.get("frozen_bdays") or 0) > _M2_FROZEN_BDAYS
        if frozen:
            verdict = f"FROZEN since {last}"
        elif rows < _M2_FLOOR_ROWS:
            verdict = "BELOW FLOOR"
        else:
            verdict = "OK"
        member = (
            f"; max member {_escape_mrkdwn(str(m2['max_member_stem']))} "
            f"{m2['max_member_rows']} rows"
            if m2.get("max_member_rows") is not None
            else "; max member UNKNOWN (no member series readable)"
        )
        lines.append(
            f"• M2 control_1n: {verdict} — {rows}/{_M2_FLOOR_ROWS} rows, last {last}{member}"
        )

    # (c) M4: MLB live-secondary paired-game accrual vs the +0.01 bound.
    m4 = clocks.get("m4") or {}
    unit = _unit_bit(m4, "sibyl-paper-mlb")
    if m4.get("n_used") is None:
        # No sidecar OR a sidecar without the pre-registered n_used field —
        # both are UNKNOWN, never a fabricated "0/100" healthy-looking line.
        why = m4.get("error") or f"sidecar {m4.get('source') or '?'} lacks n_used"
        lines.append(f"• M4 MLB live-secondary: UNKNOWN ({_sig(str(why))}); {unit}")
    else:
        n_used = m4["n_used"]
        n_target = m4.get("n_target") or 100
        delta = m4.get("delta")
        raw_bound = m4.get("bound")
        bound = float(raw_bound) if isinstance(raw_bound, int | float) else _M4_DEFAULT_BOUND
        delta_bit = (
            f"delta {delta:+.4f} vs +{bound:.4f} bound"
            if isinstance(delta, int | float)
            else f"delta n/a vs +{bound:.4f} bound"
        )
        over = isinstance(delta, int | float) and delta > bound
        verdict = "OVER BOUND" if over else "OK"
        lines.append(
            f"• M4 MLB live-secondary: {verdict} — {n_used}/{n_target} paired; {delta_bit}; {unit}"
        )

    # (d) Look-integrity: the defects-2/3/4 extraction PR status placeholder
    # (ops-settable via SIBYL_RELEASE_LOOK_DEFECT_PRS).
    look = clocks.get("look_defects") or _LOOK_DEFECTS_UNSET
    lines.append(f"• Look-integrity: look-defect fixes (defects 2/3/4): {_sig(str(look))}")

    # (e) Dead-producer: flat NAV + no trades over the window.
    dp = clocks.get("dead_producers") or {}
    dead = dp.get("dead")
    if dead is None:
        lines.append(f"• Dead-producer: UNKNOWN ({_sig(str(dp.get('error') or 'no data'))})")
    else:
        suffix = f" [{_sig(str(dp['error']))}]" if dp.get("error") else ""
        if dead:
            flagged = ", ".join(f"{_escape_mrkdwn(str(s))}: DEAD-PRODUCER" for s in dead)
            lines.append(
                f"• Dead-producer: {flagged} (flat NAV + no trades, "
                f"last {_DEAD_PRODUCER_BDAYS} business days){suffix}"
            )
        else:
            lines.append(
                f"• Dead-producer: OK — none flagged ({dp.get('n_checked', 0)} "
                f"sleeve histories checked){suffix}"
            )

    # (f) Arms-down assertion: expected 0 while the dx fleet is decommissioned.
    ad = clocks.get("arms_down") or {}
    active = ad.get("active")
    if active is None:
        lines.append(f"• Arms-down: UNKNOWN ({_sig(str(ad.get('error') or 'no data'))})")
    elif active:
        names = ", ".join(_escape_mrkdwn(str(u)) for u in active)
        lines.append(
            f"• Arms-down: RED — {len(active)} sibyl-strat@ instance(s) ACTIVE "
            f"(expected 0 while dx fleet decommissioned): {names}"
        )
    else:
        lines.append("• Arms-down: OK — 0 sibyl-strat@ instances active (expected 0)")

    return lines


def build_digest(snap: DigestSnapshot) -> tuple[str, list[dict[str, Any]]] | None:
    """Build the Slack ``(text, blocks)`` payload, or ``None`` to suppress an
    empty day (nothing open, nothing new, nothing escalated, nothing muted
    expiring — genuinely nothing to report). When ``release_clocks`` is
    populated the digest ALWAYS posts: the watchdog's whole point is that a
    human sees the clocks daily, so the clocks section itself is content."""
    total_open = sum(snap.open_by_severity.values())
    if (
        snap.release_clocks is None
        and total_open == 0
        and snap.opened_24h == 0
        and snap.escalated_24h == 0
        and not snap.mutes_expiring
    ):
        return None  # empty-day suppression (pre-watchdog contract)

    sev_bits = (
        ", ".join(
            f"{snap.open_by_severity[s]} {s}"
            for s in ("critical", "warning", "info")
            if snap.open_by_severity.get(s)
        )
        or "none"
    )
    text = (
        f"Incident digest — {total_open} open ({sev_bits}); "
        f"{snap.opened_24h} opened, {snap.escalated_24h} escalation(s) in 24h"
    )

    lines: list[str] = []
    for row in snap.top_open:
        mark = " _(muted)_" if row["muted_until"] else ""
        age = f" (first {_fmt_ts(row['first_seen_at'])} → last {_fmt_ts(row['last_seen_at'])})"
        lines.append(
            f"• `{_sig(row['signature_debug'])}` — {row['severity']}, "
            f"occ {row['occurrence_count']}{mark}{age}"
        )
    if snap.mutes_expiring:
        lines.append(
            "*Mutes expiring today:* "
            + ", ".join(f"`{_sig(m['signature_debug'])}`" for m in snap.mutes_expiring)
        )

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{text}*"}},
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines) or "_no open incidents_"},
        },
    ]
    if snap.release_clocks is not None:
        clock_lines = _release_clock_lines(snap.release_clocks)
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Release clocks (ADR-026):*\n" + "\n".join(clock_lines),
                },
            }
        )
    return text, blocks
