"""Decision-support helpers — compose existing readers into actionable shapes.

The dashboard exposes raw state today (``halted: true``, ``$0``, lesson
counts) but operators need WHY (halt reason, layer that tripped) +
WHAT-TO-DO (recovery checklist, next action) + IMPACT (forecast, top
contributors). The system already records this information; it's just
spread across several stores. This module is the single place that
glues them together.

Design principles:
  * Pure functions — no I/O of its own. Every reader/repo is injected
    so the helpers are unit-testable without filesystem or PG fixtures.
  * Best-effort with explicit None — when data is missing, return an
    explicit ``None`` field rather than fabricating a zero. Hardcoded
    zeros (the ``realized_7d_cents=0`` class) hide "no data" as
    "flat book" and were the #1 finding in the 2026-04-30 dashboard
    audit.
  * Boundary-preserving — types stay close to what callers send back
    in JSON. Cents stay cents; ratios stay ratios.

Used by ``portal_routes.py`` to populate the new ``/api/portal/*``
decision-support endpoints (halts/active, positions, risk/exposure,
festina/movers, strategies/why-not-firing, models/health, etc.).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.cache import TTLCache

logger = logging.getLogger(__name__)


# ─── Halt context ────────────────────────────────────────────────────────


@dataclass
class HaltContext:
    """Why a strategy is halted + how to recover.

    Single dataclass returned by :func:`compute_halt_reason`, rendered
    by ``HaltCard`` on Live / Strategies / Settings pages.
    """

    strategy: str
    halted: bool
    halt_type: str  # "manual" | "auto" | "cutout" | "unknown"
    reason: str  # one-line headline (e.g. "PositionLimits: 105% / 100%")
    layer: str | None  # which risk layer tripped, if known
    halted_at: str | None  # ISO timestamp
    age_s: int | None
    halted_by: str | None  # operator handle if manual
    threshold: float | None
    current_value: float | None
    exceeded_pct: float | None  # 100 * (current / threshold - 1)
    recovery_checklist: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "halted": self.halted,
            "halt_type": self.halt_type,
            "reason": self.reason,
            "layer": self.layer,
            "halted_at": self.halted_at,
            "age_s": self.age_s,
            "halted_by": self.halted_by,
            "threshold": self.threshold,
            "current_value": self.current_value,
            "exceeded_pct": self.exceeded_pct,
            "recovery_checklist": self.recovery_checklist,
            "detail": self.detail,
        }


# Heuristic mapping from kill-switch reason strings to (layer, recovery hints).
# Reasons come from `KillSwitch._trigger(reason=...)` calls in src/sibyl/risk/
# kill_switch.py. Unknown reasons fall through to a generic checklist.
_REASON_TO_LAYER: dict[str, str] = {
    "daily_loss": "KillSwitch",
    "drawdown": "KillSwitch",
    "consecutive_errors": "KillSwitch",
    "velocity_losing_streak": "KillSwitch",
    "velocity_low_sharpe": "KillSwitch",
    "rolling_realized_loss": "KillSwitch",
    "ruin": "KillSwitch",  # equity at or below (1 - max_ruin_loss_pct) x bankroll
    "reconciliation_escalation": "KillSwitch",  # N consecutive critical recon rounds
    "auto_halt": "KillSwitch",  # paper-state-derived; reason text not available
    "manual": "Operator",
    "manual_halt_via_portal": "Operator",
    "operator_cleared_via_portal": "Operator",
}

_RECOVERY_HINTS: dict[str, list[str]] = {
    "daily_loss": [
        "wait for daily PnL to reset at UTC midnight",
        "verify no concentrated losses in a single ticker",
        "operator clear via Settings → halt overrides once cause understood",
    ],
    "drawdown": [
        "wait for equity recovery (or deposit additional capital)",
        "review last 5 fills for cause attribution",
        "operator clear via Settings only after drawdown < 50% of threshold",
    ],
    "consecutive_errors": [
        "check exchange connectivity (`sibyl status` + journalctl)",
        "verify auth credentials in /etc/sibyl/env haven't expired",
        "operator clear via Settings once 5min of clean errors observed",
    ],
    "velocity_losing_streak": [
        "review losing trades for common pattern (model/feature drift)",
        "check FeatureHealth + DriftGate audit findings",
        "operator clear after retrain or strategy halt-and-investigate",
    ],
    "rolling_realized_loss": [
        "review last 30d realized PnL by strategy",
        "consider strategy halt vs strategy retrain decision",
        "operator clear via Settings once cause addressed",
    ],
    "ruin": [
        "the book has lost max_ruin_loss_pct of its [risk] bankroll_cents: not a daily limit",
        "the daily paper reset will not clear it, and a rebase refuses it",
        "stop the unit, `sibyl kill-switches clear <book> --ruin`, start it: the boot "
        "re-checks equity, so a clear alone re-trips below the floor",
        "or recapitalize or retire the book; a weather book is never cleared by the CLI and "
        "re-seeds only through scripts/restate_paper_books_from_venue.py",
    ],
    "reconciliation_escalation": [
        # Fired by LiveTrader after N (default 3) consecutive reconciliation
        # rounds report critical discrepancies. value=consecutive_count,
        # threshold=reconciliation_escalation_threshold.
        "inspect ReconciliationReport for critical discrepancies (positions / balances vs broker)",
        "reconcile local state to broker (or restate broker if local is authoritative)",
        "verify the next reconciliation round runs clean before clearing",
        "operator clear via Settings once a clean recon round is observed",
    ],
    "auto_halt": [
        # Fallback list — used only when the PG `sibyl_events` join fails
        # (PG unreachable, or no `event_type='trip'` row found for the domain).
        # Successful joins yield a concrete reason key (e.g. "daily_loss") and
        # route through one of the specific recovery hints above.
        "look up most recent KILL_SWITCH event in audit trail for the trigger reason",
        "review paper state for daily_loss / drawdown / consecutive_errors patterns",
        "operator clear via Settings once cause understood",
    ],
    "manual": [
        "ack the halt — find the original /halt command in audit trail",
        "operator clear via Settings when ready to resume",
    ],
}

_DEFAULT_RECOVERY = [
    "investigate halt reason via audit trail (event_type=KILL_SWITCH)",
    "review recent risk findings via `sibyl audit pipeline`",
    "operator clear via Settings → halt overrides once cause understood",
]


def _project_root() -> Path:
    """Walk upward to find the project root (pyproject.toml present).

    Falls back to CWD if not found. Matches the pattern in
    ``strategy_kill_switch.py`` so halt files are read from the same
    place they're written.
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env).parent if Path(env).name == "data" else Path(env)
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent
        cur = cur.parent
    return Path.cwd()


def _halt_dir() -> Path:
    return _project_root() / "data" / "kill_switches"


def _read_halt_file(path: Path) -> dict[str, Any] | None:
    """Read a single ``{strategy}.halted`` file. Returns None on parse failure."""
    try:
        loaded = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("decision_support: failed to read halt file %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def _fetch_latest_trips_from_pg(domains: list[str]) -> dict[str, dict[str, Any]]:
    """Return ``{domain: payload}`` for the latest ``kill_switch/trip`` row per domain.

    PR #71 (`bcdc3f76`) wired ``KillSwitch._trigger`` → ``sibyl_events``
    (channel='kill_switch', event_type='trip') with a payload containing
    reason / value / threshold / equity / trace_id. This helper closes the
    read-side of the 2026-05-13 halt-panel split-brain (audit W2): when a
    paper-state file shows ``kill_switch.triggered=true`` but no
    ``.halted`` sidecar exists, the PG row carries the durable trigger
    reason — but ``list_active_halts`` was synthesizing ``reason="auto_halt"``
    because it never queried the table.

    Best-effort: returns an empty dict on any failure. The halts panel
    must never 500 on a transient PG hiccup; degrade to current behaviour.

    Case handling: ``sibyl_events.domain`` is the lowercase canonical key
    (``KillSwitch._domain`` is initialized lowercase), but paper-state
    strategy labels are Title-Cased (``Crypto`` / ``Economics`` / ``NHL``
    / ``MLB``). Inputs are lowercased for the query; the result dict is
    keyed by the lowercase domain. Callers normalize lookups via
    ``strategy.lower()``. PR #89 missed this and shipped a broken join.
    """
    if not domains:
        return {}
    norm_domains = [d.lower() for d in domains]
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        rows = db.fetch_all(
            """
            SELECT DISTINCT ON (domain)
                domain, payload, created_at
            FROM sibyl_events
            WHERE channel = 'kill_switch'
              AND event_type = 'trip'
              AND domain = ANY(%s)
            ORDER BY domain, created_at DESC
            """,
            (norm_domains,),
        )
    except Exception as exc:
        logger.warning("decision_support: PG trip lookup failed: %s", exc)
        return {}

    out: dict[str, dict[str, Any]] = {}
    for domain, payload, created_at in rows:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                continue
        if not isinstance(payload, dict):
            continue
        enriched = dict(payload)
        enriched["halted_at"] = (
            created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)
        )
        # Lowercase key to match the lowercased query input — callers
        # do `pg_trips.get(strategy.lower())`.
        out[str(domain).lower()] = enriched
    return out


def list_active_halts(
    *,
    paper_states: list[dict[str, Any]] | None = None,
) -> list[HaltContext]:
    """Return one :class:`HaltContext` per currently-halted strategy.

    Three sources, merged with halt-file reasons taking precedence:

    1. ``data/kill_switches/{strategy}.halted`` files — written by
       :func:`sibyl.monitoring.strategy_kill_switch.halt_file` from manual
       halt paths. Carry ``{strategy, halted_at, reason, cleared_at}``.
    2. Paper state files (``data/paper_*_state.json``) where
       ``kill_switch.triggered=True``. The in-memory ``KillSwitch.snapshot_state``
       persists only the bool, not the reason — so this source identifies
       *which* strategies are halted but not *why*.
    3. PG ``sibyl_events`` rows with ``channel='kill_switch', event_type='trip'``,
       written by ``KillSwitch._trigger`` since PR #71. Joined against
       source 2's tripped domains to recover the durable trigger reason,
       threshold, current value, and trace_id. The join closes the 2026-05-13
       halt-panel split-brain (audit W2).

    ``paper_states`` is injected for testability; in production, callers
    pass ``DashboardDataReader.read_paper_states()`` so we don't
    duplicate the file-discovery logic.
    """
    halt_dir = _halt_dir()
    now = datetime.now(UTC)
    out: list[HaltContext] = []
    seen: set[str] = set()  # strategy names already covered by halt files

    # --- source 1: halt files (preferred — they carry reason) ---
    if halt_dir.is_dir():
        for f in sorted(halt_dir.glob("*.halted")):
            data = _read_halt_file(f)
            if data is None:
                continue
            if data.get("cleared_at"):
                continue

            strategy = data.get("strategy") or f.stem.replace(".halted", "")
            reason = data.get("reason") or "unknown"
            halted_at = data.get("halted_at")
            age_s = _parse_age(halted_at, now)

            out.append(
                _build_halt_context(
                    strategy=strategy,
                    reason=reason,
                    halted_at=halted_at,
                    age_s=age_s,
                )
            )
            seen.add(strategy)

    # --- source 2 + 3: paper states joined to PG trip rows ---
    # Each tripped entry carries the CANONICAL domain (PG join key) and the
    # human LABEL (display name) separately. Keying the PG lookup on the
    # display label was the 2026-06-05 bug: the weather-ensemble label
    # "Weather (Ensemble)".lower() != PG domain "weather", so the join missed
    # and the panel showed a bare "auto_halt" with the paper-state mtime as a
    # bogus age. ``read_paper_states`` always sets both ``domain`` and
    # ``label`` from the book table (``books.BOOKS``); older callers that pass only a
    # label still work via the ``or label`` fallback (label.lower() == domain
    # for the simple sports/crypto cases).
    tripped: list[tuple[str, str, dict[str, Any]]] = [
        (
            (ps.get("domain") or ps.get("label") or "?"),  # join key (canonical)
            (ps.get("label") or ps.get("domain") or "?"),  # display name
            ps,
        )
        for ps in (paper_states or [])
        if ps.get("kill_switch_active")
    ]
    # Dedup against source-1 halt files by DISPLAY name (matches prior
    # behavior — halt-file strategy names align with labels); query PG by
    # canonical domain.
    # The copy trader's daily-loss cutout stops the book trading, so it is a halt (K1+K2
    # fold-2), listed as that cutout (halt_type "cutout"): never the RiskManager latch,
    # never an envelope breach, and never joined to a PG kill-switch trip row.
    from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

    for ps in paper_states or []:
        label = ps.get("label") or ps.get("domain") or "?"
        if ps.get("daily_loss_cutout") and not ps.get("kill_switch_active") and label not in seen:
            out.append(
                _build_halt_context(
                    strategy=label,
                    reason=DAILY_LOSS_CUTOUT_LABEL,
                    halted_at=None,
                    age_s=int(ps["state_age_s"])
                    if isinstance(ps.get("state_age_s"), (int, float))
                    else None,
                )
            )
            seen.add(label)
    unseen = [(dom, label) for dom, label, _ in tripped if label not in seen]
    pg_trips = _fetch_latest_trips_from_pg([dom for dom, _ in unseen])

    for domain, label, ps in tripped:
        if label in seen:
            continue

        # Paper-state mtime is the upper-bound for trigger time when no PG row exists.
        ps_age_s = (
            int(ps["state_age_s"]) if isinstance(ps.get("state_age_s"), (int, float)) else None
        )

        # PG stores lowercase canonical domain; join on it (not the label).
        trip = pg_trips.get(domain.lower())
        if trip:
            reason = trip.get("reason") or "auto_halt"
            halted_at = trip.get("halted_at")
            age_s = _parse_age(halted_at, now)
            if age_s is None:
                age_s = ps_age_s
            out.append(
                _build_halt_context(
                    strategy=label,
                    reason=reason,
                    halted_at=halted_at,
                    age_s=age_s,
                    threshold=trip.get("threshold"),
                    current_value=trip.get("value"),
                    trace_id=trip.get("trace_id"),
                )
            )
        else:
            # No PG row — fall back to the original auto_halt synthesis.
            out.append(
                _build_halt_context(
                    strategy=label,
                    reason="auto_halt",
                    halted_at=None,
                    age_s=ps_age_s,
                )
            )
    return out


def _parse_age(halted_at: str | None, now: datetime) -> int | None:
    if not halted_at:
        return None
    try:
        ts = datetime.fromisoformat(halted_at.replace("Z", "+00:00"))
        return int((now - ts).total_seconds())
    except (ValueError, TypeError):
        return None


def _build_halt_context(
    *,
    strategy: str,
    reason: str,
    halted_at: str | None,
    age_s: int | None,
    threshold: float | None = None,
    current_value: float | None = None,
    trace_id: str | None = None,
) -> HaltContext:
    """Compose a HaltContext from the minimum-known fields.

    Reason strings follow patterns the live trader writes:
      "manual: <free text>"          → halt_type=manual
      "manual_halt_via_portal"       → halt_type=manual (via dashboard)
      "daily_loss" | "drawdown" | …  → halt_type=auto
      Anything else                  → halt_type=unknown

    ``threshold`` / ``current_value`` / ``trace_id`` are populated when the
    halt was joined against a PG ``sibyl_events`` trip row (see
    :func:`_fetch_latest_trips_from_pg`). ``exceeded_pct`` is derived when
    both numerics are available.
    """
    reason_lower = reason.lower()
    if reason_lower.startswith("halted: daily-loss cutout"):
        halt_type = "cutout"  # the copy executor's own cutout, not a kill-switch trip
    elif reason_lower.startswith("manual") or "via_portal" in reason_lower:
        halt_type = "manual"
    elif any(reason_lower.startswith(k) for k in _REASON_TO_LAYER if k != "manual"):
        halt_type = "auto"
    else:
        halt_type = "unknown"

    layer_key = next((k for k in _REASON_TO_LAYER if reason_lower.startswith(k)), None)
    layer = (
        _REASON_TO_LAYER.get(layer_key, "Operator" if halt_type == "manual" else None)
        if layer_key
        else None
    )

    recovery = _RECOVERY_HINTS.get(layer_key) if layer_key else None
    if recovery is None:
        # Manual halts that didn't match a key; still helpful to suggest a
        # recovery path that mentions the audit trail.
        recovery = _RECOVERY_HINTS["manual"] if halt_type == "manual" else _DEFAULT_RECOVERY
    if halt_type == "cutout":
        recovery = [
            "The copy executor's daily-loss cutout does not reset at the UTC day roll and "
            "survives a restart: it stays until its persisted state is reset by hand.",
        ]

    halted_by = None
    # Free-text manual reasons typically encode operator like "manual: alice".
    if halt_type == "manual" and reason_lower.startswith("manual:"):
        tail = reason.split(":", 1)[1].strip()
        if tail:
            halted_by = tail.split()[0][:32]  # first token, capped

    exceeded_pct: float | None = None
    if threshold is not None and current_value is not None:
        try:
            t = float(threshold)
            v = float(current_value)
            if t != 0:
                exceeded_pct = 100.0 * (v / t - 1.0)
        except (TypeError, ValueError):
            exceeded_pct = None

    detail: dict[str, Any] = {}
    if trace_id:
        detail["trace_id"] = trace_id

    return HaltContext(
        strategy=strategy,
        halted=True,
        halt_type=halt_type,
        reason=reason,
        layer=layer,
        halted_at=halted_at,
        age_s=age_s,
        halted_by=halted_by,
        threshold=float(threshold) if threshold is not None else None,
        current_value=float(current_value) if current_value is not None else None,
        exceeded_pct=exceeded_pct,
        recovery_checklist=list(recovery),
        detail=detail,
    )


# ─── Failed systemd units ────────────────────────────────────────────────


@dataclass
class FailedUnit:
    """A sibyl-* systemd unit in the `failed` state — what + when + why.

    Audit R-P2-3. Surfaces boot-time check failures (sibyl-env-readable,
    sibyl-binary-smoketest from PR #95) + any other sibyl-* unit in the
    failed state on the dashboard, instead of forcing the operator to
    `journalctl --user -u <unit>` to find out why a unit died.
    """

    unit: str  # e.g. "sibyl-architect.service"
    scope: str  # "user" | "system"
    description: str  # systemd Description=
    result: str | None  # systemd Result= ("exit-code" | "timeout" | "signal" | "core-dump")
    exit_code: int | None  # ExecMainStatus when result=exit-code
    failed_at: str | None  # ISO timestamp from ExecMainExitTimestamp
    age_s: int | None  # seconds since failed_at, None if unparseable
    unit_type: str | None = None  # systemd Type= ("simple" | "oneshot" | ...), None if unread
    transient: bool | None = None  # systemd Transient= (a systemd-run unit; shown, not a kind)

    @property
    def kind(self) -> str | None:
        """``"batch"`` for a ``Type=oneshot`` unit, ``"service"`` for any other ``Type=``
        (a long-running ``systemd-run`` transient included: transience says how a unit was
        started, not that it is a job), None when ``Type=`` was unread (Live shows it as a
        service). By the unit's own ``Type=``, never its name (INC; the measured misfiling of
        Live's old name regex is in tests/unit/monitoring/test_failed_unit_kind.py)."""
        if self.unit_type == "oneshot":
            return "batch"
        return "service" if self.unit_type else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "scope": self.scope,
            "description": self.description,
            "result": self.result,
            "exit_code": self.exit_code,
            "failed_at": self.failed_at,
            "age_s": self.age_s,
            "unit_type": self.unit_type,
            "transient": self.transient,
            "kind": self.kind,
        }


def _parse_systemd_ts(ts_str: str | None) -> datetime | None:
    """A systemd timestamp printed with ``--timestamp=unix`` (``"@1791547295"``) as an aware UTC
    datetime, or None.

    ``_systemctl_show`` asks for that printing, so no zone abbreviation is ever read (INC-2: the
    default printing is the host's local time with an ambiguous abbreviation — gmk prints
    ``"Fri 2026-10-09 08:01:35 EDT"`` for 12:01:35 UTC — and reading it as UTC put every
    failed unit's age 4 h too old). Anything else, ``n/a`` and empty included, is None."""
    if not ts_str or not ts_str.startswith("@"):
        return None
    try:
        return datetime.fromtimestamp(int(ts_str[1:]), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _systemctl_show(unit: str, scope_args: list[str]) -> dict[str, str]:
    """Read five systemd properties for a failed unit (why, when, and its ``Type=`` and
    ``Transient=``, which classify it), timestamps printed as ``@<epoch>``
    (``--timestamp=unix``). Returns ``{}`` on any subprocess failure — caller treats as
    "context unavailable" and omits the optional fields."""
    try:
        res = subprocess.run(
            [
                "systemctl",
                *scope_args,
                "--timestamp=unix",
                "show",
                unit,
                "-p",
                "Result",
                "-p",
                "ExecMainStatus",
                "-p",
                "ExecMainExitTimestamp",
                "-p",
                "Type",
                "-p",
                "Transient",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


# Failed-unit state changes at most second-to-second and each uncached scan
# spawns two ``systemctl`` subprocesses at ``timeout=10`` (up to 20 s cold).
# A 15 s TTL bounds that worst case so a cold ``/api/portal/live`` miss never
# pays the subprocess ceiling. Singleton key — the scan has no parameters.
#
# TTLCache is not thread-safe, and ``scan_failed_units`` is now reached from
# ``asyncio.to_thread`` worker threads (the /api/portal/live composite runs its
# sub-reads in parallel, and the standalone /api/portal/units/failed route can
# fire concurrently). The lock guards the cache mutations; the slow subprocess
# scan runs OUTSIDE it so a cold miss never serialises other callers.
@dataclass(frozen=True)
class FailedUnitScan:
    """One scan of the failed sibyl-* units, and the scopes it could NOT list (INC-2): a
    scope whose ``systemctl list-units`` did not run is unread, never "no failures"."""

    units: list[FailedUnit]
    unread_scopes: tuple[str, ...]


_UNITS_CACHE: TTLCache[str, FailedUnitScan] = TTLCache(ttl_seconds=15.0)
_UNITS_LOCK = threading.Lock()


def _reset_units_cache() -> None:
    """Test helper — drop the failed-units cache."""
    with _UNITS_LOCK:
        _UNITS_CACHE.clear()


def scan_failed_units() -> FailedUnitScan:
    """The failed sibyl-* units and the scopes that could not be listed (15 s cached).

    Thin memoising wrapper over :func:`_scan_failed_units_uncached`; see there for the scan
    semantics. The cache bounds the cold-miss cost of the two ``systemctl`` subprocess calls.
    Thread-safe: the cache read/write are lock-guarded so concurrent ``to_thread`` callers
    cannot corrupt the (non-thread-safe) TTLCache.
    """
    with _UNITS_LOCK:
        hit = _UNITS_CACHE.get("all")
    if hit is not None:
        return hit
    scan = _scan_failed_units_uncached()
    with _UNITS_LOCK:
        _UNITS_CACHE.set("all", scan)
    return scan


def list_failed_units() -> list[FailedUnit]:
    """The failed sibyl-* units that could be listed. A reader that must tell "none failed"
    from "could not look" reads :func:`scan_failed_units` instead."""
    return scan_failed_units().units


def _scan_failed_units_uncached() -> FailedUnitScan:
    """All sibyl-* systemd units currently in the failed state, and the unread scopes.

    Scans both ``--user`` and system scope; merges results. Filters to
    units with the ``sibyl-`` prefix to keep noise out of the dashboard
    (system-scope failures from unrelated services like ``etckeeper`` are
    visible via ``systemctl --failed`` directly).

    A scope whose ``list-units`` is unavailable (no systemctl, off-host dev), times out or
    exits non-zero is recorded in ``unread_scopes`` (INC-2: it was skipped silently, so the
    dashboard read "no failed services" over a scan that never ran).
    """
    failures: list[FailedUnit] = []
    unread: list[str] = []
    for scope, scope_args in (("user", ["--user"]), ("system", [])):
        try:
            res = subprocess.run(
                [
                    "systemctl",
                    *scope_args,
                    "list-units",
                    "--failed",
                    "--no-pager",
                    "--no-legend",
                    "--plain",
                    "--type=service",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            unread.append(scope)
            continue
        if res.returncode != 0:
            unread.append(scope)
            continue
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            # systemctl --plain output: "UNIT LOAD ACTIVE SUB DESCRIPTION..."
            # split with maxsplit=4 keeps the description (which can
            # contain spaces) intact as the 5th field.
            parts = line.split(None, 4)
            if len(parts) < 5:
                continue
            unit = parts[0]
            if not unit.startswith("sibyl-"):
                continue
            description = parts[4]
            ctx = _systemctl_show(unit, scope_args)
            failed_at_dt = _parse_systemd_ts(ctx.get("ExecMainExitTimestamp"))
            age_s: int | None = None
            if failed_at_dt is not None:
                age_s = max(0, int((datetime.now(UTC) - failed_at_dt).total_seconds()))
            exit_code: int | None = None
            if ctx.get("ExecMainStatus") and ctx["ExecMainStatus"].lstrip("-").isdigit():
                exit_code = int(ctx["ExecMainStatus"])
            transient = {"yes": True, "no": False}.get(ctx.get("Transient", ""))
            failures.append(
                FailedUnit(
                    unit=unit,
                    scope=scope,
                    description=description,
                    result=ctx.get("Result") or None,
                    exit_code=exit_code,
                    failed_at=failed_at_dt.isoformat() if failed_at_dt else None,
                    age_s=age_s,
                    unit_type=ctx.get("Type") or None,
                    transient=transient,
                )
            )
    return FailedUnitScan(units=failures, unread_scopes=tuple(unread))
