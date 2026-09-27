"""Scoped, TTL'd, control-plane-safe data-quality halt (#1080-A rewrite).

Replaces the original #1080 GLOBAL data_quality kill-switch. The original:
  - used a single UNSCOPED key — an equities-data fault blocked EVERY domain
    (crypto/nfl/mlb/nhl/weather/econ/futures), paper AND live;
  - blocked the CONTROL PLANE (`sibyl run` / `sibyl train`) — disabling the very
    tools needed to recover;
  - had NO TTL — if the clear-run failed, the halt latched indefinitely = a
    cross-domain dormant book, the system's #1 failure mode.

This halt is PER-DOMAIN (within a per-env namespace), gates ONLY signal approval
in RiskManager (never run/train/settlement/queue consumers), AUTO-EXPIRES via a
TTL so a missed clear can't hang the book, and honors an operator override env
var. The RiskManager reader is default-OFF / observe — see
``RiskManagerConfig.enforce_data_quality_halt``.

State: ``data/data_quality_halts/{env}__{domain}.halted`` — a JSON object
``{domain, env, reason, halted_at, expires_at}``. Existence + unexpired = halted.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 6 * 3600  # auto-expire: a missed clear-run cannot hang the book
_OVERRIDE_ENV = "SIBYL_DATA_QUALITY_OVERRIDE"  # =1 → is_halted always False (operator escape)
_UNSAFE = re.compile(r"[^a-z0-9]+")


def _slug(s: str) -> str:
    return _UNSAFE.sub("-", (s or "unknown").strip().lower()).strip("-") or "unknown"


def _halt_dir() -> Path:
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "data_quality_halts"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "data_quality_halts"
        cur = cur.parent
    return Path.cwd() / "data" / "data_quality_halts"


def _halt_path(domain: str, env: str) -> Path:
    return _halt_dir() / f"{_slug(env)}__{_slug(domain)}.halted"


def set_halt(
    domain: str, *, env: str = "paper", reason: str = "", ttl_s: float = DEFAULT_TTL_S
) -> bool:
    """Set/refresh a scoped data-quality halt.

    Returns True if NEWLY halted (was not already active), False if it refreshed
    an existing live halt — lets the caller alert-once and avoid re-trigger spam.
    """
    already = is_halted(domain, env=env, _check_override=False)
    now = datetime.now(UTC)
    payload = {
        "domain": domain,
        "env": env,
        "reason": reason,
        "halted_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_s)).isoformat(),
    }
    path = _halt_path(domain, env)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)  # atomic — a reader never sees a partial file
    except OSError:
        logger.warning("data_quality_halt: failed to write %s", path, exc_info=True)
        return False
    if not already:
        logger.warning(
            "data_quality halt SET domain=%s env=%s reason=%s ttl_s=%s", domain, env, reason, ttl_s
        )
    # Record the halt in the queryable audit trail (sibyl_events) on EVERY set — the
    # transition AND every refresh — so the promotion gate sees the halt's FULL active
    # span. set_halt is designed to be re-called to keep a halt alive (each refresh
    # advances halted_at/expires_at), so publishing only once would record a single
    # stale TTL-length span; a challenger scored on a LATER day of a long, repeatedly
    # refreshed halt would then overlap the real span but not the recorded one and
    # slip the veto (worst exactly when the halt is longest). Each event carries its
    # own [halted_at, expires_at]; ``was_halted_during`` ORs across them, so the union
    # of the refresh intervals reconstructs the true span. Best-effort — never blocks.
    _publish_halt_event(
        domain,
        env,
        "halt_started",
        {
            "reason": reason,
            "halted_at": payload["halted_at"],
            "expires_at": payload["expires_at"],
        },
    )
    return not already


def clear_halt(domain: str, *, env: str = "paper") -> bool:
    """Remove a scoped halt. Returns True if a halt file was removed."""
    path = _halt_path(domain, env)
    if path.exists():
        try:
            path.unlink()
            logger.info("data_quality halt CLEARED domain=%s env=%s", domain, env)
            _publish_halt_event(
                domain, env, "halt_cleared", {"cleared_at": datetime.now(UTC).isoformat()}
            )
            return True
        except OSError:
            logger.warning("data_quality_halt: failed to clear %s", path, exc_info=True)
    return False


def is_halted(domain: str, *, env: str = "paper", _check_override: bool = True) -> bool:
    """True iff a non-expired scoped halt exists and no operator override is set.

    Fails OPEN (not halted) on a missing/corrupt/expired file — a data-quality
    halt is a quality signal, not an account-safety stop, and failing closed here
    is what produces the indefinite dormant book this rewrite exists to prevent.
    """
    override = os.environ.get(_OVERRIDE_ENV, "").strip().lower()
    if _check_override and override in ("1", "true", "yes"):
        return False
    path = _halt_path(domain, env)
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text())
        expires_at = datetime.fromisoformat(data["expires_at"])
        if expires_at.tzinfo is None:  # legacy/naive timestamp → can't compare to UTC
            raise ValueError("naive expires_at")
    except (OSError, ValueError, KeyError, TypeError):
        # Atomic writes make partial files impossible, so a corrupt file here is a
        # real anomaly. Fail OPEN (a data-quality halt is a quality signal, not an
        # account stop — failing closed would dormant-book the domain) but log LOUDLY.
        logger.error(
            "data_quality_halt: corrupt halt file %s → treating as not halted", path, exc_info=True
        )
        return False
    if datetime.now(UTC) >= expires_at:
        try:  # TTL expired — a missed clear-run can't hang the book.
            path.unlink()
        except OSError:
            pass
        logger.info("data_quality halt EXPIRED (ttl) domain=%s env=%s", domain, env)
        return False
    return True


def active_halts() -> list[dict]:
    """All currently-active (non-expired) halts — for the dashboard/status."""
    out: list[dict] = []
    d = _halt_dir()
    if not d.exists():
        return out
    now = datetime.now(UTC)
    for p in sorted(d.glob("*.halted")):
        try:
            data = json.loads(p.read_text())
            if now < datetime.fromisoformat(data.get("expires_at", "")):
                out.append(data)
        except (OSError, ValueError, KeyError):
            continue
    return out


# ── Queryable halt-period audit trail (for the promotion gate) ───────────────
#
# The file-based halt above records only CURRENT state — clear_halt() deletes the
# file, so once cleared a halt period is unrecoverable. To let the Phase-2
# promotion gate refuse to confirm a challenger whose live-settled window overlapped
# a data-quality halt, set_halt()/clear_halt() also publish halt_started/halt_cleared
# events to the ``sibyl_events`` audit trail (channel="data_quality"). This is a
# FORWARD-ONLY history: halts that toggled before this shipped are not visible.

_DATA_QUALITY_CHANNEL = "data_quality"
# Query-scan floor for was_halted_during: a halt whose active span reaches into the
# eval window must have STARTED within this far before it. Sized WELL above any
# real halt duration (DEFAULT_TTL_S = 6h; there is no caller passing a multi-day
# ttl_s) so the bound is a performance guard, never a source of missed halts. If a
# genuinely long custom TTL is ever introduced, widen this rather than let it clip.
_HALT_LOOKBACK = timedelta(days=7)


def _publish_halt_event(domain: str, env: str, event_type: str, extra: dict[str, Any]) -> None:
    """Best-effort publish of a halt toggle to ``sibyl_events``.

    Lazy-imports the PG event bus so this module stays importable (and the
    file-based halt keeps working) without a database. The failure is swallowed —
    the audit trail is a side-channel; it must never block or fail the halt itself
    — but logged at WARNING, not debug: the routine "PG is down" case does NOT reach
    here (``_persist_event`` returns None + logs its own warning), so anything that
    lands in this except is genuinely unexpected (a signature/import bug), and a
    SYSTEMATIC failure here silently makes the promotion veto inert (no halt_started
    rows ever land ⇒ was_halted_during always False). This fires per set_halt (incl.
    refreshes), so a persistent bug logs at the halt's refresh cadence — an
    acceptable, self-limiting signal that the taint trail is broken.
    """
    try:
        from sibyl.learning.pg_event_bus import get_pg_event_bus

        bus = get_pg_event_bus()
        if bus is not None:
            bus.publish_data_quality_halt(
                domain=domain, env=env, event_type=event_type, extra=extra
            )
    except Exception:  # noqa: BLE001 — never let the audit side-channel break a halt
        logger.warning(
            "data_quality_halt: audit publish failed (non-fatal, but the promotion "
            "halt-taint veto depends on this trail)",
            exc_info=True,
        )


def _to_utc(value: Any) -> datetime | None:
    """Coerce a datetime or ISO-8601 string to a tz-aware UTC datetime (or None)."""
    if value is None:
        return None
    dt = value if isinstance(value, datetime) else None
    if dt is None:
        try:
            dt = datetime.fromisoformat(str(value))
        except (ValueError, TypeError):
            return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _halt_span(payload: dict[str, Any], created_at: Any) -> tuple[datetime, datetime] | None:
    """A halt_started event's active span ``[halted_at, expires_at]`` (falling back to the
    row's ``created_at`` for the start), or None when either end cannot be read."""
    h_start = _to_utc(payload.get("halted_at")) or _to_utc(created_at)
    h_end = _to_utc(payload.get("expires_at"))
    if h_start is None or h_end is None:
        return None
    return h_start, h_end


def _halt_started_overlaps(
    payload: dict[str, Any], created_at: Any, start: datetime, end: datetime
) -> bool:
    """True iff a halt_started event's active span overlaps ``[start, end]``.

    The span is ``[halted_at, expires_at]`` (falling back to the row's ``created_at``
    for the start). Using ``expires_at`` as the span end is deliberately CONSERVATIVE
    — a halt cleared early still counts as having tainted the window, which is the
    safe direction for a promotion gate. A span that cannot be read is no overlap here;
    a strict read raises on it instead (``was_halted_during``).
    """
    span = _halt_span(payload, created_at)
    if span is None:
        return False
    return span[0] <= end and span[1] >= start


class HaltHistoryUnreadable(RuntimeError):
    """The halt history could not be read, under ``was_halted_during(..., strict=True)``.

    A strict caller must never read "unknown" as "no halt": it gets this instead of False.
    """


def was_halted_during(
    db: Any,
    *,
    domain: str,
    start: datetime,
    end: datetime,
    env: str = "paper",
    strict: bool = False,
) -> bool:
    """True iff a data-quality halt for ``domain``/``env`` overlapped ``[start, end]``.

    Reads the ``sibyl_events`` audit trail (channel="data_quality", halt_started
    events). FORWARD-ONLY: only halts recorded after this feature shipped are visible
    — an empty trail returns False (no evidence of a halt), matching ``is_halted``'s
    fail-OPEN stance. Any query error also returns False (fail-open); the caller
    treats "no known halt" as "window is trustworthy".

    Best-effort by construction: during a persistent PG outage the halt trail is not
    written (``_persist_event`` degrades silently) AND this read fail-opens — so the
    taint veto is quietly disabled until PG recovers. That double-fail-open is the
    deliberate "never wedge the promotion loop on infra" tradeoff, not a bug.

    ``strict=True`` (the single-look live gate: its decision is FINAL, so a missed veto
    cannot be corrected by a later look) turns every way this read cannot KNOW into
    :class:`HaltHistoryUnreadable` instead of False: no DB handle, a query error, and a
    halt row whose payload cannot be parsed, is not a JSON object, or has no readable span
    (no start, from ``halted_at`` or ``created_at``, or no ``expires_at``). A readable halt
    that overlaps still answers True, whatever order the rows come back in (the query has
    no ORDER BY); an unreadable row raises only when no readable one overlaps. An empty
    trail is still False (no evidence of a halt is not an unreadable history). The default
    stays fail-open, except on a payload it cannot read as an object. Exactly:
    - a stored payload that is falsy (None, "", [], {}, 0, False) reads as an empty
      object: no span, so no halt (fail-open);
    - an unparseable string fails open, with a WARNING;
    - a stored truthy non-object (a non-empty list, a nonzero number, True), and a string
      that decodes to anything but an object (null, [], 0, false, "", a list, a number,
      true, a string), raise AttributeError.
    That predates S2'. The raise is never read as "no halt", and a test pins every case,
    so changing it is deliberate.
    """
    # No window is not a read fault, strict or not: the live gate asks only with one (at
    # look-1 its window is always set).
    if start is None or end is None:
        return False
    if db is None:
        if strict:
            raise HaltHistoryUnreadable("no DB handle to read the halt history")
        return False
    lo = start - _HALT_LOOKBACK  # scan floor >> any real halt duration (see _HALT_LOOKBACK)
    try:
        rows = db.fetch_all_dicts(
            "SELECT payload, created_at FROM sibyl_events "
            "WHERE channel = %s AND event_type = 'halt_started' AND domain = %s "
            "AND payload->>'env' = %s AND created_at >= %s AND created_at <= %s",
            (_DATA_QUALITY_CHANNEL, domain, env, lo, end),
        )
    except Exception as exc:  # noqa: BLE001 — a degraded PG must not block a promotion decision
        if strict:
            raise HaltHistoryUnreadable(
                f"sibyl_events halt query failed: {type(exc).__name__}: {exc}"
            ) from exc
        logger.warning("was_halted_during: sibyl_events query failed (fail-open)", exc_info=True)
        return False
    unreadable: str | None = None  # strict only: the first row this read could not interpret
    for r in rows or []:
        payload = r.get("payload") or {}
        if isinstance(payload, str):  # defensive: JSONB normally arrives as a dict
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                if strict:
                    unreadable = unreadable or f"unparseable halt_started payload for {domain}"
                    continue
                # A real halt row we can't parse would be silently treated as
                # non-overlapping (a missed veto) — surface it rather than hide it.
                logger.warning(
                    "was_halted_during: unparseable halt_started payload (treating as "
                    "no-overlap); domain=%s",
                    domain,
                )
                payload = {}
        if strict:
            if not isinstance(payload, dict):
                unreadable = unreadable or (
                    f"halt_started payload for {domain} is a {type(payload).__name__}, "
                    "not a JSON object"
                )
                continue
            if _halt_span(payload, r.get("created_at")) is None:
                unreadable = unreadable or (
                    f"halt_started row for {domain} has no readable span (a start from "
                    "halted_at or created_at, and an expires_at)"
                )
                continue
        if _halt_started_overlaps(payload, r.get("created_at"), start, end):
            return True
    if unreadable is not None:
        raise HaltHistoryUnreadable(unreadable)
    return False
