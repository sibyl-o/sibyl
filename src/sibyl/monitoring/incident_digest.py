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
from sibyl.monitoring.flywheel_velocity import RING_KEYS, compute_flywheel_velocity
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
# Data sources are repo-relative (the digest service's WorkingDirectory is the
# repo root on the deploy box; scripts/incident_digest.py passes the repo root
# explicitly so a stray cwd can't silently read the wrong tree).
_KALSHI_SETTLE_CACHE = Path("data/settled_crypto_results.jsonl")
_KALSHI_UNIT = "sibyl-paper-crypto.service"
_M2_RETURNS_DIR = Path("data/research/options_sleeve_returns")
_M2_CONTROL_STEM = "control_1n"
# Yardsticks, never members (mirrors write_options_sleeve_returns.py's
# CONTROL_MODEL_ID/BENCHMARK_MODEL_ID): excluded from the max-member count.
_M2_RESERVED_STEMS = frozenset({"control_1n", "benchmark_putwrite", "benchmark_putwrite_v2"})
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
_KILL_RECS_PATH = Path("data/research/kill_recommendations.json")
_OPTIONS_WRITER_STALE_H = 26.0  # daily writer + slack; older = the artifact stopped
_KSI_ARTIFACT_DIR = Path("data/kill_switch_investigations")
_RESOLVER_SIDECAR = Path("data/research/playbook_resolver_last.json")
_RV_SOAK_STATE = Path("data/research/crypto_rv_soak_score_state.json")
_RV_SOAK_EVENTS = Path("data/research/crypto_rv_soak_events.jsonl")
_RV_SOAK_TAKER_STALE_H = 0.75  # 3 missed 15-min cycles (panel: 2.0h hid 8 dead cycles)
_RV_SOAK_SCORER_STALE_H = 26.0  # daily scorer + slack; a frozen sidecar must not render OK
_RV_SOAK_BAD_VERDICTS = frozenset({"STOP", "ABORT", "HALT"})
_RESOLVER_STALE_H = 50.0  # daily resolver + weekend slack
_DISPATCH_LISTENER_UNIT = "sibyl-dispatch-listener.service"
_M4_SIDECAR_STALE_H = 48.0  # sidecar older than this must not render a current verdict
_DEAD_LIST_CAP = 10  # rendered dead-producer stems; the rest collapse to "+N more"
_SECTION_TEXT_CAP = 2800  # Slack section hard limit is 3000 — keep visible headroom
_TRUNCATED_SUFFIX = "…truncated"
# systemd ACTIVE-column states that count as "up" for the arms-down assertion —
# an arm stuck activating/reloading/deactivating is NOT arms-down.
_ARMS_UP_STATES = frozenset({"active", "activating", "reloading", "deactivating"})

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
    # Flywheel-velocity rollup (RSI item 2): ``{ring: metrics | {"error": ...}}``
    # from ``flywheel_velocity.compute_flywheel_velocity``. None = not populated
    # (old callers/tests keep the pre-velocity contract); a populated dict — even
    # one full of per-ring "error" entries — always renders a "Flywheel velocity"
    # section, so an unreadable ring is an explicit UNKNOWN, never a silent gap.
    flywheel_velocity: dict[str, Any] | None = None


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
    ``("not-found", None)`` = at least one scope ANSWERED, none found the unit,
    and no scope errored (a fact, not an error). ``(None, why)`` = no positive
    find AND some scope errored — a scope that could have known never answered,
    so reporting "not-found" would fabricate a fact. rc=0 with no parseable
    ``ActiveState`` is a scope ERROR (an empty answer is not an answer), never
    a ``"?"`` state.
    """
    errors: list[str] = []
    answered = 0
    for scope in (["--user"], []):
        label = "user" if scope else "system"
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
            answered += 1
            continue
        if not props.get("ActiveState"):
            errors.append(f"{label} scope: no ActiveState in systemctl output")
            continue
        active = props["ActiveState"]
        if active == "failed" and props.get("Result"):
            return f"failed (Result={props['Result']})", None
        sub = props.get("SubState") or ""
        return (f"{active} ({sub})" if sub else active), None
    if errors:  # no positive find + at least one scope never answered
        return None, "; ".join(errors)
    if answered:  # every scope that answered says not-found — a real fact
        return "not-found", None
    return None, "no scope answered"  # defensive: loop always errors or answers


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
        try:
            size: int | None = path.stat().st_size
        except OSError:
            size = None
        if size is None:
            out["error"] = f"{path.name} unstat-able"
        elif size == 0:
            # A fresh mtime on a ZERO-byte cache is not settlement flow — the
            # writer touched the file but captured nothing. UNKNOWN, never OK.
            out["error"] = "settle cache empty"
        else:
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


def _load_m4_clock(root: Path, as_of: datetime, run_cmd: CmdRunner) -> dict[str, Any]:
    """(c) M4: paired-game count + delta vs bound from the newest adr025 watch
    sidecar JSON (glob — basenames are gitignored), plus sibyl-paper-mlb state.
    The chosen sidecar's mtime age (hours) is recorded so the renderer can
    refuse to present a days-old delta as a current verdict."""
    out: dict[str, Any] = {
        "n_used": None,
        "n_target": None,
        "delta": None,
        "bound": None,
        "verdict": None,
        "source": None,
        "sidecar_age_h": None,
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
            out["sidecar_age_h"] = _mtime_age_h(p, as_of)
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
    no_rows: list[str] = []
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
        if not navs:
            # Zero parseable (date, nav) rows = a writer/schema defect, not
            # evidence of a flat NAV — flagging it DEAD would fabricate a fact.
            no_rows.append(stem)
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
    notes: list[str] = []
    if unreadable:
        notes.append(f"unreadable histories: {', '.join(unreadable)}")
    if no_rows:
        notes.append(f"no parseable rows: {', '.join(no_rows)}")
    if notes:
        out["error"] = "; ".join(notes)
    return out


def _load_options_writer_clock(root: Path, as_of: datetime) -> dict[str, Any]:
    """(g) Options measurement writer: ``kill_recommendations.json`` freshness +
    explicit non-evaluable verdicts (2026-08-05). The Aug-04 class: the writer
    crashed nightly for weeks while systemd logged "Finished" and the verdict
    artifact silently stopped — a writer that writes nothing counts as dead,
    and a non-evaluable arm blocks the campaign FALSIFIED branch (§5)."""
    out: dict[str, Any] = {
        "age_h": None,
        "non_evaluable": None,
        "n_strategies": None,
        "error": None,
    }
    p = root / _KILL_RECS_PATH
    if not p.exists():
        out["error"] = f"{p.name} missing"
        return out
    age_h = _mtime_age_h(p, as_of)
    if age_h is None:
        out["error"] = f"{p.name} unstat-able"
        return out
    out["age_h"] = round(age_h, 1)
    try:
        data = json.loads(p.read_text())
        strategies = data.get("strategies")
        if not isinstance(strategies, dict) or not strategies:
            # An empty/missing strategies map is NOT a healthy artifact — a
            # populated family writes 11 entries; zero means the writer is
            # broken in a new way (panel 2026-08-05: `or {}` rendered a fresh
            # `{}` as "OK — 0 arm verdicts").
            out["error"] = f"{p.name} has no strategies map"
            return out
        out["n_strategies"] = len(strategies)
        out["non_evaluable"] = sorted(
            stem for stem, v in strategies.items() if isinstance(v, dict) and v.get("non_evaluable")
        )
    except (OSError, ValueError):
        out["error"] = f"{p.name} unreadable/unparseable"
    return out


def _load_improvement_loop_clock(root: Path, as_of: datetime, run_cmd: CmdRunner) -> dict[str, Any]:
    """(h) Improvement-loop liveness (2026-08-05): the meta-loop's own
    dead-producer check. The dispatch chain went dark for 7 days with no
    watchdog line — the ADR-026 clocks covered trading producers but not the
    loop that improves the system. Three sub-sources, each UNKNOWN-never-OK:
    dispatch-listener ActiveState, newest investigator packet age, and the
    playbook resolver's sidecar age."""
    out: dict[str, Any] = {
        "dispatch_state": None,
        "dispatch_error": None,
        "ksi_newest_age_h": None,
        "ksi_error": None,
        "resolver_age_h": None,
        "resolver_error": None,
    }
    state, why = _unit_state(_DISPATCH_LISTENER_UNIT, run_cmd)
    out["dispatch_state"], out["dispatch_error"] = state, why
    art_dir = root / _KSI_ARTIFACT_DIR
    packets = sorted(art_dir.glob("*.json")) if art_dir.is_dir() else []
    if not packets:
        out["ksi_error"] = f"no packets under {_KSI_ARTIFACT_DIR}"
    else:
        ages = [a for a in (_mtime_age_h(p, as_of) for p in packets) if a is not None]
        if ages:
            # Quiet is legitimate here (no critical trips = no packets) — the
            # renderer reports the age as a FACT, it never alarms on it alone.
            out["ksi_newest_age_h"] = round(min(ages), 1)
        else:
            out["ksi_error"] = "packets unstat-able"
    sidecar = root / _RESOLVER_SIDECAR
    if not sidecar.exists():
        out["resolver_error"] = f"{sidecar.name} missing (resolver never ran)"
    else:
        age = _mtime_age_h(sidecar, as_of)
        if age is None:
            out["resolver_error"] = f"{sidecar.name} unstat-able"
        else:
            # Freshness alone is a liveness LIE (panel 2026-08-05): a resolver
            # that ran but could not see GitHub / write the store still bumps
            # the mtime. Validate the CONTENT — its own status field decides.
            try:
                side = json.loads(sidecar.read_text())
            except (OSError, ValueError):
                out["resolver_error"] = f"{sidecar.name} unparseable"
            else:
                status = str(side.get("status") or "")
                if status != "ok":
                    out["resolver_error"] = f"resolver status={status or 'missing'}"
                else:
                    out["resolver_age_h"] = round(age, 1)
                    out["resolver_succeeded"] = side.get("resolved_succeeded")
                    out["resolver_failed"] = side.get("resolved_failed")
    return out


def _load_rv_soak_clock(root: Path, as_of: datetime) -> dict[str, Any]:
    """(i) Crypto RV-soak accrual (2026-08-05): the soak ran ~2 weeks with the
    taker alive and n_v18=0 — every one of ~2.49M evaluated events failed some
    pre-registered gate (spread band 58%, bracket type 32%, ...). A soak that
    accrues nothing can never reach its GO decision, and nothing surfaced that.
    Sources: the scorer's state sidecar (n/verdict + its OWN mtime — a dead
    scorer with a live taker freezes n at a healthy-looking value, the same
    stall one component over) + the events-file mtime (taker liveness). Gate
    recalibration is an OPERATOR/protocol decision — this clock only makes the
    standstill visible. Ages are RAW here; the renderer rounds for display only
    (panel: threshold logic must never depend on display rounding)."""
    out: dict[str, Any] = {
        "n": None,
        "verdict": None,
        "taker_age_h": None,
        "scorer_age_h": None,
        "error": None,
    }
    state_p = root / _RV_SOAK_STATE
    if not state_p.exists():
        out["error"] = f"{state_p.name} missing"
        return out
    try:
        state = json.loads(state_p.read_text())
    except (OSError, ValueError):
        out["error"] = f"{state_p.name} unreadable/unparseable"
        return out
    if not isinstance(state, dict):
        out["error"] = f"{state_p.name} is not a JSON object"
        return out
    # n: a non-negative integer. bool is an int subclass (true would become
    # n=1); strings like "0" must coerce rather than mask a real stall as
    # UNKNOWN; negatives are corruption, never "accrued".
    n_raw = state.get("n")
    if isinstance(n_raw, bool):
        n_val = None
    else:
        try:
            n_val = int(float(n_raw)) if n_raw is not None else None
        except (TypeError, ValueError):
            n_val = None
    out["n"] = n_val if (n_val is None or n_val >= 0) else None
    out["verdict"] = str(state.get("verdict") or "") or None
    scorer_age = _mtime_age_h(state_p, as_of)
    if scorer_age is not None:
        out["scorer_age_h"] = max(scorer_age, 0.0)
    events_p = root / _RV_SOAK_EVENTS
    if events_p.exists():
        age = _mtime_age_h(events_p, as_of)
        if age is not None:
            out["taker_age_h"] = max(age, 0.0)
    if out["n"] is None:
        out["error"] = f"{state_p.name} has no usable n field"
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
        # Transitional states count as UP: an arm stuck "activating" (or
        # reloading/deactivating) is not arms-down — only truly-off is down.
        if len(cols) >= 3 and cols[2] in _ARMS_UP_STATES:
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
        "m4": _safe(lambda: _load_m4_clock(root, as_of, run_cmd)),
        # (d) Ops-settable snapshot field (set in /etc/sibyl/env; no code change
        # needed once the defects-2/3/4 extraction PRs are filed).
        "look_defects": str(env.get(_LOOK_DEFECTS_ENV, "") or _LOOK_DEFECTS_UNSET),
        "dead_producers": _safe(lambda: _load_dead_producer_clock(root, as_of)),
        "arms_down": _safe(lambda: _load_arms_down_clock(run_cmd)),
        "options_writer": _safe(lambda: _load_options_writer_clock(root, as_of)),
        "improvement_loop": _safe(lambda: _load_improvement_loop_clock(root, as_of, run_cmd)),
        "rv_soak": _safe(lambda: _load_rv_soak_clock(root, as_of)),
    }


def load_flywheel_velocity(as_of: datetime, *, db: Any | None = None) -> dict[str, Any]:
    """Populate the flywheel-velocity snapshot (RSI item 2). NEVER raises.

    ``compute_flywheel_velocity`` is already per-ring fail-soft; this wrapper
    additionally guards the top-level call (e.g. an unavailable connection pool)
    so a wholly-broken DB degrades every ring to an explicit UNKNOWN instead of
    taking the digest down — mirroring ``load_release_clocks``'s contract. The
    read is bounded, read-only SELECT-only, and never on any trading path."""
    try:
        return compute_flywheel_velocity(db if db is not None else get_db(), as_of)
    except Exception as exc:  # noqa: BLE001 — fail-soft by contract
        reason = f"velocity load failed: {exc!r:.160}"
        return {key: {"error": reason} for key in RING_KEYS}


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
    """Exact ActiveState match: the token before " (" must BE "active" —
    "activating" is a transition, not a running unit, and must not pass."""
    if not isinstance(state, str):
        return False
    return state.split(" (", 1)[0] == "active"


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
        unit_state = k.get("unit_state")
        if age > _KALSHI_STALL_H:
            verdict = f"STALLED (>{_KALSHI_STALL_H:.0f}h)"
        elif unit_state is None:
            # Unqueryable is NOT a fact — a fresh cache alone must never
            # render OK when the unit's state could not be established.
            verdict = "UNKNOWN (unit unqueryable)"
        elif unit_state != "not-found" and not _is_active(unit_state):
            verdict = "STALLED (unit not active)"
        else:
            # active — or the ANSWERED "not-found" fact (unit absent on this
            # host) with fresh data; the unit-bit shows the fact either way.
            verdict = "OK"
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
        sidecar_age = m4.get("sidecar_age_h")
        stale = isinstance(sidecar_age, int | float) and sidecar_age > _M4_SIDECAR_STALE_H
        if stale:
            # A days-old sidecar must not render a current OK/OVER BOUND.
            verdict = f"STALE (sidecar {sidecar_age}h old)"
        elif over:
            verdict = "OVER BOUND"
        elif m4.get("unit_state") is None:
            # Unqueryable unit (NOT the answered "not-found" fact) — never OK.
            verdict = "UNKNOWN (unit unqueryable)"
        else:
            verdict = "OK"
        age_bit = f"sidecar {sidecar_age}h old; " if isinstance(sidecar_age, int | float) else ""
        lines.append(
            f"• M4 MLB live-secondary: {verdict} — {n_used}/{n_target} paired; "
            f"{delta_bit}; {age_bit}{unit}"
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
            shown = [f"{_escape_mrkdwn(str(s))}: DEAD-PRODUCER" for s in dead[:_DEAD_LIST_CAP]]
            if len(dead) > _DEAD_LIST_CAP:
                shown.append(f"… +{len(dead) - _DEAD_LIST_CAP} more")
            flagged = ", ".join(shown)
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

    # (g) Options measurement writer (2026-08-05): verdict-artifact freshness +
    # explicit non-evaluable arms. STALLED/DEGRADED/UNKNOWN never render OK.
    ow = clocks.get("options_writer") or {}
    ow_age = ow.get("age_h")
    if ow_age is None:
        lines.append(f"• Options writer: UNKNOWN ({_sig(str(ow.get('error') or 'no data'))})")
    elif isinstance(ow_age, int | float) and ow_age > _OPTIONS_WRITER_STALE_H:
        # STALLED must not HIDE non-evaluable arms (panel 2026-08-05): when
        # both hold, show both — dropping the names under STALLED loses the
        # §5-blocking fact.
        ne_stalled = ow.get("non_evaluable") or []
        ne_bit = (
            " + DEGRADED ("
            + ", ".join(_escape_mrkdwn(str(s)) for s in ne_stalled[:_DEAD_LIST_CAP])
            + ")"
            if ne_stalled
            else ""
        )
        lines.append(
            f"• Options writer: STALLED{ne_bit} — kill verdicts {ow_age}h old "
            f"(> {_OPTIONS_WRITER_STALE_H:g}h; daily writer stopped)"
        )
    elif ow.get("non_evaluable") is None:
        lines.append(
            f"• Options writer: UNKNOWN (verdict payload unreadable) — artifact {ow_age}h old"
        )
    elif ow["non_evaluable"]:
        ne = ow["non_evaluable"]
        names = ", ".join(_escape_mrkdwn(str(s)) for s in ne[:_DEAD_LIST_CAP])
        lines.append(
            f"• Options writer: DEGRADED — {len(ne)} non-evaluable arm(s) "
            f"({names}); verdicts {ow_age}h old (blocks FALSIFIED branch per §5)"
        )
    else:
        lines.append(
            f"• Options writer: OK — {ow.get('n_strategies', 0)} arm verdicts, "
            f"{ow_age}h old, 0 non-evaluable"
        )

    # (h) Improvement loop (2026-08-05): dispatch listener + investigator
    # packets + playbook resolver. The dispatch chain going dark for 7 days
    # with no watchdog line is the class this covers. Quiet KSI is a FACT, not
    # an alarm (no critical trips = no packets); a stopped listener or a stale
    # resolver IS an alarm.
    il = clocks.get("improvement_loop") or {}
    il_bits: list[str] = []
    il_bad = False
    d_state = il.get("dispatch_state")
    if d_state is None:
        why = _sig(str(il.get("dispatch_error") or "no data"))
        il_bits.append(f"dispatch-listener UNKNOWN ({why})")
        il_bad = True
    elif not _is_active(d_state):
        il_bits.append(f"dispatch-listener {_escape_mrkdwn(str(d_state))} — DARK")
        il_bad = True
    else:
        il_bits.append("dispatch-listener active")
    ksi_age = il.get("ksi_newest_age_h")
    if ksi_age is None:
        il_bits.append(f"investigator packets: {_sig(str(il.get('ksi_error') or 'no data'))}")
    else:
        il_bits.append(f"newest investigation {ksi_age}h old")
    r_age = il.get("resolver_age_h")
    if r_age is None:
        il_bits.append(f"resolver UNKNOWN ({_sig(str(il.get('resolver_error') or 'no data'))})")
        il_bad = True
    elif isinstance(r_age, int | float) and r_age > _RESOLVER_STALE_H:
        il_bits.append(f"resolver STALE ({r_age}h > {_RESOLVER_STALE_H:g}h)")
        il_bad = True
    else:
        # Surface resolved counts (panel 2026-08-05): success crediting rests
        # on signature stability, so an anomalous rate must at least be
        # VISIBLE to the human reading the digest.
        rs, rf = il.get("resolver_succeeded"), il.get("resolver_failed")
        counts = f" ({rs}✓/{rf}✗)" if isinstance(rs, int) and isinstance(rf, int) else ""
        il_bits.append(f"resolver ran {r_age}h ago{counts}")
    verdict = "ATTENTION" if il_bad else "OK"
    lines.append(f"• Improvement loop: {verdict} — {'; '.join(il_bits)}")

    # (i) RV-soak accrual (2026-08-05): a taker that runs forever while
    # accruing n=0 can never reach its pre-registered GO decision. The status
    # token is a WORST-CONDITION ladder (panel: n>0 with a dead taker rendered
    # OK — accrual from last week plus a dead producer is not health): UNKNOWN
    # (unreadable) > ATTENTION (taker dead/stalled, scorer frozen, adverse
    # verdict, or n=0) > OK. 2026-08-06 root cause of the original n=0:
    # ``visible_depth_contracts`` had no producer, so the depth cap was
    # degenerate-zero and nothing could ever size — fixed in the soak script;
    # the clock stays cause-neutral and only keeps a standstill visible.
    rv = clocks.get("rv_soak") or {}
    rv_n = rv.get("n")
    if rv_n is None:
        lines.append(f"• RV soak: UNKNOWN ({_sig(str(rv.get('error') or 'no data'))})")
    else:
        problems: list[str] = []
        t_age = rv.get("taker_age_h")
        if not isinstance(t_age, int | float):
            taker_bit = "taker liveness unknown (no events file)"
            problems.append(taker_bit)
        elif t_age > _RV_SOAK_TAKER_STALE_H:
            taker_bit = f"taker STALLED ({t_age:.1f}h > {_RV_SOAK_TAKER_STALE_H:g}h)"
            problems.append(taker_bit)
        else:
            taker_bit = f"taker alive ({t_age:.1f}h)"
        s_age = rv.get("scorer_age_h")
        if isinstance(s_age, int | float) and s_age > _RV_SOAK_SCORER_STALE_H:
            problems.append(f"scorer frozen ({s_age:.1f}h > {_RV_SOAK_SCORER_STALE_H:g}h)")
        verdict_raw = str(rv.get("verdict") or "?")
        v = _escape_mrkdwn(verdict_raw)
        if verdict_raw.upper() in _RV_SOAK_BAD_VERDICTS:
            problems.append(f"verdict {v}")
        if rv_n == 0:
            problems.append("n=0 — no settled observations accrued")
        if problems:
            lines.append(f"• RV soak: ATTENTION — {'; '.join(problems)}; n={rv_n}; verdict {v}")
        else:
            lines.append(f"• RV soak: OK — n={rv_n} accrued, {taker_bit}; verdict {v}")

    return lines


def _fmt_hours(value: Any) -> str:
    """``2.0h`` for a real number, ``n/a`` for None — never fabricate a 0.0h age
    for a median/oldest that genuinely had no rows to compute from."""
    return f"{value}h" if isinstance(value, int | float) and not isinstance(value, bool) else "n/a"


def _flywheel_velocity_lines(velocity: Mapping[str, Any]) -> list[str]:
    """Render one line per flywheel ring: ``ring: key-number (raw counts)``.

    Pure — mirrors ``_release_clock_lines``. Contract: a ring that came back as
    ``{"error": ...}`` renders an explicit ``UNKNOWN (why)`` (redact→escape'd),
    never a fabricated zero-throughput line; healthy lines lead with the raw
    counts a reader can re-derive the funnel from (the doctor ``measured`` rule).
    """
    lines: list[str] = []

    def _ring(key: str) -> tuple[dict[str, Any], bool]:
        r = velocity.get(key)
        if isinstance(r, dict) and "error" not in r:
            return r, True
        why = r.get("error") if isinstance(r, dict) else "missing ring"
        return {"error": why or "no data"}, False

    # generation — research_queue throughput + open backlog age.
    g, ok = _ring("generation")
    if not ok:
        lines.append(f"• Generation: UNKNOWN ({_sig(str(g['error']))})")
    else:
        lines.append(
            "• Generation (research_queue): "
            f"{int(g.get('created_7d', 0))} created / {int(g.get('completed_7d', 0))} completed 7d "
            f"({int(g.get('created_30d', 0))}/{int(g.get('completed_30d', 0))} 30d); "
            f"{int(g.get('open_count', 0))} open, oldest {_fmt_hours(g.get('open_age_oldest_h'))}, "
            f"median {_fmt_hours(g.get('open_age_median_h'))}"
        )

    # evaluation — strategy_trials accrual + recency.
    e, ok = _ring("evaluation")
    if not ok:
        lines.append(f"• Evaluation: UNKNOWN ({_sig(str(e['error']))})")
    else:
        last = e.get("last_registered_age_h")
        last_bit = f"last {last}h ago" if isinstance(last, int | float) else "none recorded"
        r7, r30 = int(e.get("registered_7d", 0)), int(e.get("registered_30d", 0))
        ntot, ndom = int(e.get("n_trials_total", 0)), int(e.get("distinct_domains", 0))
        lines.append(
            "• Evaluation (strategy_trials): "
            f"{r7} trial(s)/7d, {r30}/30d — {ntot} total across {ndom} domain(s); {last_bit}"
        )

    # promotion — model_registry (UNKNOWN on JSON backend, by design).
    p, ok = _ring("promotion")
    if not ok:
        lines.append(f"• Promotion: UNKNOWN ({_sig(str(p['error']))})")
    else:
        tot = p.get("total_by_status") or {}
        prod, shadow = int(tot.get("production", 0)), int(tot.get("shadow_production", 0))
        paper, head = int(tot.get("paper_active", 0)), int(p.get("prod_shadow_updated_30d", 0))
        lines.append(
            "• Promotion (model_registry): "
            f"{head} prod/shadow updated 30d [proxy] — "
            f"totals prod {prod}, shadow {shadow}, paper {paper}"
        )

    # measurement — model_performance_series heartbeat.
    m, ok = _ring("measurement")
    if not ok:
        lines.append(f"• Measurement: UNKNOWN ({_sig(str(m['error']))})")
    else:
        stalest = m.get("stalest_domain")
        stale_bit = (
            f"; stalest {_escape_mrkdwn(str(stalest))} {_fmt_hours(m.get('stalest_age_h'))}"
            if stalest
            else ""
        )
        pts = int(m.get("total_points_7d", 0))
        recent, ndom = int(m.get("domains_with_recent", 0)), int(m.get("n_domains", 0))
        lines.append(
            "• Measurement (model_performance_series): "
            f"{pts} point(s)/7d across {recent}/{ndom} domain(s){stale_bit}"
        )

    # meta_loop — playbooks procedural memory.
    ml, ok = _ring("meta_loop")
    if not ok:
        lines.append(f"• Meta-loop: UNKNOWN ({_sig(str(ml['error']))})")
    else:
        lines.append(
            "• Meta-loop (playbooks): "
            f"{int(ml.get('active', 0))} active / {int(ml.get('deprecated', 0))} deprecated, "
            f"{int(ml.get('applied_ever', 0))} ever-applied; resolved "
            f"{int(ml.get('applications_succeeded_30d', 0))}✓/"
            f"{int(ml.get('applications_failed_30d', 0))}✗ 30d"
        )

    # dispatch — autodev throughput + completion time.
    d, ok = _ring("dispatch")
    if not ok:
        lines.append(f"• Dispatch: UNKNOWN ({_sig(str(d['error']))})")
    else:
        lines.append(
            "• Dispatch (dispatch_tasks): "
            f"{int(d.get('completed_7d', 0))}✓/{int(d.get('failed_7d', 0))}✗/"
            f"{int(d.get('cancelled_7d', 0))} cancelled 7d, "
            f"{int(d.get('queued', 0))} queued / {int(d.get('claimed', 0))} active; "
            f"median {_fmt_hours(d.get('completion_median_h'))}"
        )

    return lines


def _mrkdwn_section(header: str, lines: list[str]) -> dict[str, Any]:
    """A Slack ``section`` block of ``header`` + one line per entry, truncated
    VISIBLY below Slack's 3000-char hard limit (a rejected post is a silent
    watchdog outage). Shared by the release-clock and flywheel-velocity sections
    so their truncation behavior can never drift apart."""
    section = header + "\n" + "\n".join(lines)
    if len(section) > _SECTION_TEXT_CAP:
        section = section[: _SECTION_TEXT_CAP - len(_TRUNCATED_SUFFIX)] + _TRUNCATED_SUFFIX
    return {"type": "section", "text": {"type": "mrkdwn", "text": section}}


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
        blocks.append(
            _mrkdwn_section(
                "*Release clocks (ADR-026):*", _release_clock_lines(snap.release_clocks)
            )
        )
    # Flywheel velocity (RSI item 2), AFTER the release clocks. Appended whenever
    # populated — its own section is content, exactly like the clocks watchdog.
    # Empty-day suppression is unchanged: the real driver populates release_clocks
    # too, whose non-None value already defeats suppression above.
    if snap.flywheel_velocity is not None:
        blocks.append(
            _mrkdwn_section(
                "*Flywheel velocity:*", _flywheel_velocity_lines(snap.flywheel_velocity)
            )
        )
    return text, blocks
