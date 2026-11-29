"""Portal routes — page fragments, mutating endpoints, WebSocket bus.

Phase F (scope-amended). The operator wants ``sibyl.oldham.io`` to host a
Bloomberg-terminal-density ops portal that fronts the Grafana embeds and
every existing ``/api/*`` reader. This module owns:

* ``GET /pages/<name>`` — server-rendered HTML fragments per page
  (live, strategies, risk, models, markets, audit, chatops, synthesis,
  settings). Each is a self-contained chunk loaded by the shell either
  on initial render or via HTMX-style fetch.
* ``GET /api/audit-trail`` — filtered tail of the append-only audit
  trail (read-only).
* ``POST /api/llm/ask`` — wraps ``sibyl.monitoring.llm_nlq.answer``.
* ``POST /api/portal/halt-strategy`` (ADMIN)
* ``POST /api/portal/clear-killswitch`` (ADMIN)
* ``POST /api/portal/approve-rec`` (ADMIN)
* ``POST /api/portal/promote`` (ADMIN) — request a model PROMOTE
  via the chat-actions queue; user confirms via Telegram before the
  consumer applies the registry transition.
* ``GET /api/portal/workspaces`` (ANALYST) — list saved workspaces
* ``GET /api/portal/workspaces/{name}`` (ANALYST) — fetch state JSON
* ``PUT /api/portal/workspaces/{name}`` (ADMIN) — save/update
* ``DELETE /api/portal/workspaces/{name}`` (ADMIN) — delete
* ``GET /portal/widget/{widget_id}`` (ANALYST) — detached pop-out shell
* ``POST /api/portal/latency-stats`` (ANALYST) — widget render latency
  observations (logs JSONL + Prometheus histogram).
* ``WebSocket /ws/live`` — process-local event fan-out.

The module is import-light. FastAPI / Starlette types are imported
inside :func:`build_router` so importing the module never forces the
optional ``dashboard`` extra. Sibling agents own Grafana embed config
+ Cloudflare Access — we just emit URLs from the
``SIBYL_GRAFANA_PUBLIC_URL`` env var.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

# Strict charset for operator-supplied strategy names. Audit 2026-05-02
# C1 / W2 HIGH: the un-validated strategy field on /halt-strategy was
# part of a stored-XSS chain — the value flowed into audit.html via the
# DenseTable default-render path. Even with the table.js escapeHtml
# fix in place (defense in depth), strategy names should never contain
# characters that have no business in a strategy identifier (path
# separators, HTML-significant, control chars). Allows alphanumeric +
# underscore + hyphen + dot, length 1-64. Used by /halt-strategy and
# /clear-killswitch.
_STRATEGY_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

if TYPE_CHECKING:
    # Static-type-only imports. The actual symbols are hoisted into
    # module globals at runtime by `_register_websocket_routes` (see
    # below) so the optional FastAPI dependency stays lazy.
    from fastapi import WebSocket
    from starlette.websockets import WebSocketDisconnect

    from sibyl.monitoring.ops_dashboard import DashboardDataReader

logger = logging.getLogger(__name__)

#: v1.0 GA shipped: the ``v1.0.0`` tag's commit time (a test pins it to the tag). The
#: v1.0 release clock is history since.
V1_SHIPPED_TAG = "v1.0.0"
V1_SHIPPED_AT = "2026-06-15T14:31:33+00:00"


# ---------------------------------------------------------------------------
# Static assets — one canonical location relative to this module
# ---------------------------------------------------------------------------

PORTAL_DIR = Path(__file__).resolve().parent / "static" / "portal"
PAGES_DIR = PORTAL_DIR / "pages"

# Page name → fragment file. Keep this in lock-step with pages/.
PAGES = {
    # Recommended Actions — operator worklist (display-only). The equity
    # trades Festina would take from the latest conviction run, ranked by
    # conviction composite and diffed against live Public.com holdings into
    # BUY/ADD/TRIM/EXIT limit-order intents. Sits right under ★ Tomorrow.
    "recommendations": "recommendations.html",
    "live": "live.html",
    # Pulse — the "is Sibyl working?" flagship (2026-07-10 UX audit): honest
    # money (paper/live split + $0 live-confirmed alpha), the flywheel-skill
    # scoreboard, and triaged ops in one screen. Additive; landing stays /live.
    "pulse": "pulse.html",
    # RSI · weather v3 → v1.1.1: the G2 rounds, every family θ's streak and the round clock,
    # read through the gate's own functions (portal_routes_rsi.py; nav `g n`).
    "rsi": "rsi.html",
    "strategies": "strategies.html",
    "risk": "risk.html",
    "models": "models.html",
    "markets": "markets.html",
    "audit": "audit.html",
    "chatops": "chatops.html",
    "synthesis": "synthesis.html",
    "festina": "festina.html",
    "sports": "sports.html",
    "alpha-health": "alpha-health.html",
    # /tomorrow — operator decision surface (W1 of 2026-05-18 roadmap):
    # aggregator over opportunities + festina + halts + promotion-queue
    # + autonomous activity. Answers "what would I trade tomorrow?".
    "tomorrow": "tomorrow.html",
    # CI/CD panel slotted between Synthesis (architect) and Settings.
    # Surfaces the self-hosted GitHub Actions runner state via Grafana
    # iframes (workflow runs from grafana-github-datasource + log tail
    # from Loki/Promtail of /home/sibyl/gh-runner/_diag/).
    "cicd": "cicd.html",
    # PR-fleet view (Tier-1 audit, 2026-05-21). Operator-facing list of
    # open PRs with CI rollup, mergeable state, stacked-PR detection,
    # and a click-to-drill modal. Sits next to /cicd in the nav.
    "prs": "prs.html",
    # Paper-soak board — ADR-004 promotion gate progress. Pre-existed
    # without a PAGES entry, surfaced by 2026-05-21 audit.
    "paper-soak": "paper-soak.html",
    # Promotion verdict surface — ADR-021 PR-D. The operator decision surface for
    # /promote_from_shadow: per shadow challenger the combined backtest+live picture
    # + headline (BLOCK/ADVISE-HOLD/ADVISE-READY), the public challenger ledger, the
    # operator-override audit log, and the familywise-error heads-up. Display-only.
    "promotion": "promotion.html",
    # Unified paper-trading dashboard (2026-05-21 audit, Phase 2).
    # Aggregates per-book NAV / P&L / positions / soak verdict /
    # tournament leaderboard / validator progress / activity tape so
    # the operator has one page to answer "where am I and is it working?".
    "paper-trading": "paper-trading.html",
    # Futures page (audit 2026-05-24 §3a). ADR-003's parallel
    # production layer (ES/MES/NQ/MNQ TSMOM + equity-index beta
    # hedge) had no dashboard surface; this page aggregates open
    # positions, TSMOM signals, beta-hedge target, CME roll
    # calendar, and the allocation snapshot.
    "futures": "futures.html",
    "risk-lens": "risk-lens.html",
    "positions": "positions.html",
    "settings": "settings.html",
}


def _grafana_base() -> str:
    """Public Grafana base URL.

    Sibling agents wire Grafana behind Cloudflare Access and set this
    env var. We never bake a hostname in code — return ``""`` if unset
    so the front-end can render a 'Grafana not configured' placeholder.
    """
    return os.environ.get("SIBYL_GRAFANA_PUBLIC_URL", "").rstrip("/")


def _parse_timer_next(raw: Any) -> datetime | None:
    """Parse the ``next`` field from ``systemctl list-timers --output=json``.

    systemd emits ``next`` as **microseconds since the UNIX epoch** (an int) under
    ``--output=json`` — e.g. ``1780486800000000``. The old code fed that straight
    into ``datetime.fromisoformat()``, which raised ``ValueError`` for every timer
    and dropped them all, so the calendar's "timer fires" panel always showed 0.
    Handle the epoch-µs int (and numeric string), falling back to ISO for safety.
    2026-06-03 fix.
    """
    if isinstance(raw, bool):  # bool is an int subclass — exclude explicitly
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw / 1_000_000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(raw).strip()
    if not s or s in {"n/a", "-"}:
        return None
    if s.isdigit():  # numeric string → epoch-µs
        try:
            return datetime.fromtimestamp(int(s) / 1_000_000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def grafana_solo_url(
    *,
    dashboard_uid: str,
    panel_id: int,
    from_: str = "now-7d",
    to: str = "now",
    theme: str = "dark",
    extra: dict[str, str] | None = None,
) -> str:
    """Compose a ``/d-solo`` Grafana URL for an iframe embed.

    The pattern matches Grafana's solo-panel URL spec — sibling agent
    has Grafana auth-proxied through Cloudflare Access so the iframe
    just needs the URL.
    """
    base = _grafana_base()
    if not base:
        return ""
    qs = {
        "panelId": str(panel_id),
        "from": from_,
        "to": to,
        "theme": theme,
        "kiosk": "1",
    }
    if extra:
        qs.update(extra)
    parts = "&".join(f"{k}={v}" for k, v in qs.items())
    return f"{base}/d-solo/{dashboard_uid}?{parts}"


# ---------------------------------------------------------------------------
# WebSocket event bus — process-local pub/sub
# ---------------------------------------------------------------------------


@dataclass
class _Subscriber:
    queue: asyncio.Queue[dict[str, Any]]


class LiveEventBus:
    """Process-local event broadcaster for the portal.

    The bus is intentionally small: every connected ``/ws/live`` client
    has its own bounded queue, and ``publish`` fan-outs by enqueueing
    a copy. Backpressure is handled per-subscriber — if a subscriber
    queue overflows we drop the event for that subscriber but keep
    others healthy. This matches the audit finding that prior dashboards
    had no auto-reconnect / backpressure handling.

    Other sibyl modules can ``publish`` events into this bus (e.g.
    risk manager flips a kill switch). For now we expose a singleton
    so a thin shim from the rest of the app can grab it.
    """

    QUEUE_MAX = 64

    def __init__(self) -> None:
        self._subs: list[_Subscriber] = []
        self._lock = asyncio.Lock()

    async def subscribe(self) -> _Subscriber:
        sub = _Subscriber(queue=asyncio.Queue(maxsize=self.QUEUE_MAX))
        async with self._lock:
            self._subs.append(sub)
        return sub

    async def unsubscribe(self, sub: _Subscriber) -> None:
        async with self._lock:
            try:
                self._subs.remove(sub)
            except ValueError:
                pass

    async def publish(self, event: dict[str, Any]) -> None:
        """Fan-out an event to every subscriber.

        Adds an ``ts`` field with the publish time if not present.
        Drops events for subscribers whose queues are full (slow
        consumer); never blocks.
        """
        event = dict(event)
        event.setdefault("ts", datetime.now(UTC).isoformat(timespec="milliseconds"))
        async with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                # drop — slow consumer
                continue

    def publish_sync(self, event: dict[str, Any]) -> None:
        """Sync entry-point for code that runs inside an async route handler.

        Schedules :meth:`publish` on the running event loop. If no loop
        is running (e.g. unit-test thread) the call is silently dropped
        — the bus is best-effort, never a correctness boundary.
        """
        try:
            asyncio.get_running_loop().create_task(self.publish(event))
        except RuntimeError:
            # No running loop in this thread; drop the event.
            return

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)


_BUS: LiveEventBus | None = None


def get_event_bus() -> LiveEventBus:
    """Return the per-process singleton event bus, creating it on demand."""
    global _BUS
    if _BUS is None:
        _BUS = LiveEventBus()
    return _BUS


def reset_event_bus() -> None:
    """Drop the singleton (test-only)."""
    global _BUS
    _BUS = None


# Backfill cap on reconnect — keep one client's catch-up bounded so a
# long outage can't monopolise the WS for minutes. Audit 2026-05-02 H2.
_WS_BACKFILL_LIMIT = 200


async def _backfill_since(websocket: Any, since_id: int) -> int:
    """Stream ``sibyl_events`` rows with id > ``since_id`` to the client.

    Returns the highest event id sent so the caller can include it in the
    ``backfill_done`` marker. Best-effort: PG unavailable or the table
    missing both degrade to "0 events backfilled" silently.
    """
    db = _try_pg()
    if db is None:
        return since_id
    try:
        rows = db.fetch_all_dicts(
            "SELECT id, channel, event_type, payload "
            "FROM sibyl_events WHERE id > %s "
            "ORDER BY id ASC LIMIT %s",
            (since_id, _WS_BACKFILL_LIMIT),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("ws/live backfill query failed: %s", exc)
        return since_id

    last_id = since_id
    for row in rows:
        rid = int(row.get("id") or 0)
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                payload = {}
        # Mirror the live-event envelope so the client renders backfilled
        # rows with the same dispatcher path. Stamp _replay_id so the
        # client tracks the high-water mark across the disconnect window.
        envelope = {
            "event": row.get("event_type") or row.get("channel") or "settlement",
            "_replay_id": rid,
            **(payload if isinstance(payload, dict) else {}),
        }
        try:
            await asyncio.wait_for(websocket.send_json(envelope), timeout=10.0)
        except (TimeoutError, Exception) as exc:  # noqa: BLE001
            logger.warning("ws/live backfill send_json failed at id=%d: %s", rid, exc)
            return last_id
        last_id = rid
    return last_id


# ---------------------------------------------------------------------------
# Page fragments
# ---------------------------------------------------------------------------


_INLINE_SCRIPT_OPEN_RE = re.compile(r"<script>")

# W3-T1 ORIGIN-02: process-scoped fingerprint map {relative_url: ?v=<hash>}.
# Built lazily on first shell render; reset only on process restart (which is
# when code actually changes, so the fingerprints are always accurate).
# Keys are bare paths like "/static/js/portal.js"; values are the full URL
# with the version query param appended, e.g. "/static/js/portal.js?v=ab12cd34".
_STATIC_FINGERPRINT_CACHE: dict[str, str] = {}


def _compute_static_fingerprint(path: Path) -> str:
    """Return the first 8 hex chars of the SHA-256 of the file's content.

    The hash is content-derived, not time-derived, so it changes only when
    the file actually changes — safe for ``Cache-Control: immutable`` headers.
    """
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return digest[:8]
    except OSError:
        return "00000000"


def _build_fingerprint_map() -> dict[str, str]:
    """Walk PORTAL_DIR and build a {url_path: fingerprinted_url} map.

    Only fingerprints files referenced directly from index.html
    (CSS and JS).  The URL scheme mirrors how StaticFiles mounts PORTAL_DIR
    at ``/static``: PORTAL_DIR/js/portal.js → /static/js/portal.js.
    """
    fmap: dict[str, str] = {}
    for suffix in ("*.css", "*.js"):
        for fpath in PORTAL_DIR.rglob(suffix):
            # Compute the URL path: PORTAL_DIR maps to /static
            try:
                rel = fpath.relative_to(PORTAL_DIR)
            except ValueError:
                continue
            url = "/static/" + str(rel).replace("\\", "/")
            fhash = _compute_static_fingerprint(fpath)
            fmap[url] = f"{url}?v={fhash}"
    return fmap


# Regex that matches /static/... references in HTML attribute values
# (href="..." or src="...").  Stops at the quote boundary.
_STATIC_URL_RE = re.compile(r'(/static/[^\s"\'?#>]+)')


def _stamp_static_fingerprints(body: str) -> str:
    """Rewrite every /static/... URL in the shell HTML to carry a content version.

    W3-T1 ORIGIN-02: fingerprinted URLs let /static/* assets be served with
    ``Cache-Control: public, max-age=31536000, immutable``.  When a file
    changes, its hash changes → new URL → cache miss → fresh fetch.  The shell
    (``/``) is never cached, so it always renders with the current hashes; old
    immutable URLs are simply never requested again.

    The fingerprint map is process-scoped (built once, stable for a process
    lifetime).  This is correct because the process restarts on every deploy.
    """
    global _STATIC_FINGERPRINT_CACHE  # noqa: PLW0603
    if not _STATIC_FINGERPRINT_CACHE:
        _STATIC_FINGERPRINT_CACHE = _build_fingerprint_map()

    def _replace(m: re.Match[str]) -> str:
        url = m.group(1)
        return _STATIC_FINGERPRINT_CACHE.get(url, url)

    return _STATIC_URL_RE.sub(_replace, body)


def _reset_fingerprint_cache() -> None:
    """Clear the process-scoped fingerprint map.  Used by tests only."""
    global _STATIC_FINGERPRINT_CACHE  # noqa: PLW0603
    _STATIC_FINGERPRINT_CACHE = {}


def _stamp_csp_nonce(body: str) -> str:
    """Inject the per-process CSP nonce into every bare ``<script>`` tag.

    Audit 2026-05-02 C1: with ``'unsafe-inline'`` removed from the
    ``script-src`` directive, every inline script must carry a
    ``nonce`` attribute matching the response's CSP. All page fragments
    use the bare ``<script>...</script>`` form (no attributes), so a
    targeted regex is safe — anything more elaborate (``<script src=…>``
    or ``<script type=module>``) is left alone because external scripts
    don't need a nonce when ``'self'`` is in the directive.
    """
    from sibyl.monitoring.ops_dashboard import CSP_NONCE

    return _INLINE_SCRIPT_OPEN_RE.sub(f'<script nonce="{CSP_NONCE}">', body)


def _infer_architecture(model_id: str | None) -> str:
    """Heuristic: extract the DL architecture token from a model_id.

    The v17 cohort uses ``crypto_<arch>_v17`` (e.g. ``crypto_mamba_v17``).
    Production crypto is ``crypto_v16b`` — return "production" for those.
    Falls back to "other" for anything unrecognized so the dashboard
    column never shows "None".
    """
    if not model_id:
        return "unknown"
    known = ("tft", "mamba", "itransformer", "kan", "wavenet", "patchtst", "chronos")
    lowered = model_id.lower()
    for arch in known:
        if f"_{arch}_" in lowered or lowered.startswith(f"{arch}_") or lowered.endswith(f"_{arch}"):
            return arch
    if "v16" in lowered or "v15" in lowered:
        return "production"
    return "other"


def _read_page_fragment(name: str) -> str:
    """Read a page fragment file or return a generated stub.

    The returned HTML has the per-process CSP nonce stamped onto every
    inline ``<script>`` tag so the recreated script elements (portal.js
    walks fragment HTML and re-injects scripts into the shell DOM)
    execute under the shell's CSP.
    """
    fname = PAGES.get(name)
    if fname is None:
        return f"<div class='page-error'>unknown page '{name}'</div>"
    path = PAGES_DIR / fname
    if not path.is_file():
        return f"<div class='page-error'>page fragment missing: {fname} (expected at {path})</div>"
    try:
        body = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("portal_routes: page read failed: %s", exc)
        return f"<div class='page-error'>page read failed: {exc}</div>"
    return _stamp_csp_nonce(body)


def _read_index_html() -> str:
    """Read the shell HTML or fall back to a minimal scaffold.

    Used by ``GET /`` on the main app — we keep this reader colocated
    with the page logic so layout + routing stay in lock-step.

    Two rewrite passes are applied to the raw HTML (order matters):
    1. ``_stamp_static_fingerprints`` — rewrites ``/static/...`` URLs to
       carry a ``?v=<content-hash>`` version (W3-T1 ORIGIN-02).  Must run
       before the CSP-nonce pass so the nonce regex never sees URL text.
    2. ``_stamp_csp_nonce`` — adds a ``nonce`` attribute to bare
       ``<script>`` tags so they execute under the shell's CSP policy.

    The shell is served with ``Cache-Control: no-cache, must-revalidate``
    (set by ``_SecurityHeadersMiddleware``) so it is always re-fetched.
    This is the BUST POINT: whenever a static asset changes, the new hash
    appears here and the browser sees a new URL → cache miss → fresh fetch.
    The immutable cached assets at the old URLs are simply never requested.
    """
    path = PORTAL_DIR / "index.html"
    if path.is_file():
        try:
            raw = path.read_text(encoding="utf-8")
            # Pass 1: fingerprint /static/... URLs (content-hash ?v= suffix)
            raw = _stamp_static_fingerprints(raw)
            # Pass 2: inject CSP nonces into bare <script> tags
            return _stamp_csp_nonce(raw)
        except OSError as exc:
            logger.warning("portal_routes: index read failed: %s", exc)
    # Minimal scaffold — still server-renderable in case static file is gone.
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Sibyl Ops Portal</title></head>"
        "<body><div id='app'>Portal assets not built. Re-deploy.</div>"
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# Audit trail reader — used by /api/audit-trail
# ---------------------------------------------------------------------------


def _audit_path(project_root: Path) -> Path:
    """Resolve the canonical audit log file."""
    # The AuditTrail singleton writes to ``data/audit/trading_audit.jsonl``.
    return project_root / "data" / "audit" / "trading_audit.jsonl"


def read_audit_trail(
    project_root: Path,
    *,
    event_type: str | None = None,
    exclude_event_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    contract: str | None = None,
    strategy: str | None = None,
    limit: int = 200,
    overrides_only: bool = False,
) -> list[dict[str, Any]]:
    """Tail the audit JSONL with a column-filter pass.

    Returns most-recent first. Reads at most the last 50k lines to bound
    memory; the file is otherwise append-only and grows monotonically.
    Filters are case-sensitive substring matches against the JSON
    fields. ``overrides_only=True`` shortcuts to the
    ``OPERATOR_OVERRIDE`` event_type because that is the most-watched
    surface for compliance dashboards.
    """
    path = _audit_path(project_root)
    if not path.is_file():
        return []
    try:
        # Audit 2026-05-02 W3 H8: previous code did
        # `fh.readlines()[-50_000:]` which loaded the entire file into
        # memory before slicing. The audit JSONL is append-only and
        # grows monotonically — after 6 months at production volume
        # this is hundreds of MB read on every dashboard refresh.
        # Replaced with seek-from-EOF (mirrors the _tail_jsonl pattern
        # in ops_dashboard.py:437): for files >5 MB, seek to size-5 MB
        # and only decode that chunk; for small files, full read is
        # fine. 5 MB ≈ 25-30 k typical audit lines, generous for the
        # 50 k cap below.
        size = path.stat().st_size
        if size > 5_000_000:
            with path.open("rb") as bf:
                seek_pos = max(0, size - 5_000_000)
                bf.seek(seek_pos)
                chunk = bf.read().decode("utf-8", errors="replace")
                tail = chunk.splitlines()
                if seek_pos > 0:
                    tail = tail[1:]  # drop the partial first line
            tail = tail[-50_000:]
        else:
            with path.open("r", encoding="utf-8") as fh:
                tail = fh.readlines()[-50_000:]
    except OSError as exc:
        logger.warning("portal_routes: audit read failed: %s", exc)
        return []

    out: list[dict[str, Any]] = []
    et = event_type or ("OPERATOR_OVERRIDE" if overrides_only else None)

    for raw in reversed(tail):  # newest first
        if len(out) >= limit:
            break
        line = raw.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        # JSON-shaped non-dict lines (lists, scalars) parse but lack
        # .get — skip them so a single malformed line can't 500 the
        # entire audit page (Bug 1 in audit 2026-05-02 W5).
        if not isinstance(evt, dict):
            continue
        if et and evt.get("event_type") != et:
            continue
        if exclude_event_type and evt.get("event_type") == exclude_event_type:
            continue
        if start and evt.get("timestamp", "") < start:
            continue
        if end and evt.get("timestamp", "") > end:
            continue
        if contract and contract not in str(evt.get("contract_id", "")):
            continue
        if strategy and strategy not in str(evt.get("strategy", "")):
            continue
        out.append(evt)
    return out


# ---------------------------------------------------------------------------
# Audit trail summary — used by /api/audit-trail/summary
# ---------------------------------------------------------------------------
#
# The Audit page's summary tiles (OVERRIDES / KILL SWITCH / REJECTED / BLOCKED)
# were historically computed client-side over the last 500 audit rows. At
# production volume the live trail emits ~366 rows/min (≈87% MARKET_SNAPSHOT),
# so 500 rows ≈ 10 minutes — the tiles read ~0 even when the archives held
# real kill-switch trips (dashboard audit 2026-06-09, finding A1). This
# computes the counts server-side over an explicit rolling window, scanning
# BOTH the live ``trading_audit.jsonl`` (truncated nightly by
# ``scripts/rotate_audit_log.sh``) AND any ``archive/YYYY-MM-DD.jsonl.gz``
# whose rows overlap the window. Per-archive aggregates are memoized because
# archives are immutable once rotated.

# event_type → response tile key for the direct-count tiles.
_AUDIT_EVENT_TILES = {
    "OPERATOR_OVERRIDE": "overrides",
    "KILL_SWITCH": "kill_switches",
    "ORDER_REJECTED": "rejected_orders",
}

# Per-archive aggregate cache: resolved-path → {"sig": (mtime_ns, size), "counts": {...}}.
# Reused until the file's mtime/size changes (never, in normal operation).
_AUDIT_ARCHIVE_CACHE: dict[str, dict[str, Any]] = {}

_ARCHIVE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl\.gz$")
_AUDIT_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([hd])\s*$", re.IGNORECASE)
_AUDIT_WINDOW_MAX_S = 31 * 86400


def _reset_audit_summary_cache() -> None:
    """Drop the per-archive aggregate cache and the route-level TTL (tests only)."""
    _AUDIT_ARCHIVE_CACHE.clear()
    # _AUDIT_SUMMARY_CACHE is initialised after the _TTLCache import below;
    # we clear it lazily so this helper is safe to call before that point too.
    cache = globals().get("_AUDIT_SUMMARY_CACHE")
    if cache is not None:
        cache.clear()


def _parse_audit_window(window: str) -> int:
    """Parse a window like ``24h`` or ``7d`` into seconds (raises ValueError)."""
    m = _AUDIT_WINDOW_RE.match(window or "")
    if m is None:
        raise ValueError(f"invalid window {window!r}; expected e.g. '24h' or '7d'")
    secs = int(m.group(1)) * (3600 if m.group(2).lower() == "h" else 86400)
    if not 0 < secs <= _AUDIT_WINDOW_MAX_S:
        raise ValueError(f"window {window!r} out of range (max 31d)")
    return secs


def _risk_reason_prefix(reason: str) -> str:
    """Collapse a RISK_CHECK ``reason`` to a stable grouping key.

    Block reasons embed variable detail in a trailing parenthetical, e.g.
    ``"Liquidity block: spread_too_wide (12.3% > 5%)"``. We group on the text
    before that parenthetical so the high-cardinality numeric tails collapse
    into one bucket (the example becomes ``"Liquidity block: spread_too_wide"``).
    Reasons without a parenthetical are returned whole — they are already
    low-cardinality (e.g. ``"es_breach"``). The key is length-bounded so a
    pathological reason can't blow up the response.
    """
    head = (reason or "").split("(", 1)[0].strip().rstrip(",;:-").strip()
    return (head or "(no reason)")[:80]


def _new_audit_counts() -> dict[str, Any]:
    return {
        "total": 0,
        "by_event_type": {},
        "overrides": 0,
        "kill_switches": 0,
        "rejected_orders": 0,
        "blocked_risk_checks": 0,
        "blocked_by_reason": {},
        "min_ts": None,
        "max_ts": None,
    }


def _count_audit_event(counts: dict[str, Any], evt: dict[str, Any], ts: str) -> None:
    counts["total"] += 1
    et = evt.get("event_type") or "?"
    counts["by_event_type"][et] = counts["by_event_type"].get(et, 0) + 1
    tile = _AUDIT_EVENT_TILES.get(et)
    if tile is not None:
        counts[tile] += 1
    # A blocked risk check is a RISK_CHECK row with approved=false (written by
    # AuditTrail.log_risk_check). KillSwitch trips emit a companion such row.
    if et == "RISK_CHECK" and evt.get("approved") is False:
        counts["blocked_risk_checks"] += 1
        pfx = _risk_reason_prefix(str(evt.get("reason", "")))
        counts["blocked_by_reason"][pfx] = counts["blocked_by_reason"].get(pfx, 0) + 1
    if ts:
        if counts["min_ts"] is None or ts < counts["min_ts"]:
            counts["min_ts"] = ts
        if counts["max_ts"] is None or ts > counts["max_ts"]:
            counts["max_ts"] = ts


def _merge_audit_counts(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for key in ("total", "overrides", "kill_switches", "rejected_orders", "blocked_risk_checks"):
        dst[key] += src[key]
    for sub in ("by_event_type", "blocked_by_reason"):
        bucket = dst[sub]
        for k, v in src[sub].items():
            bucket[k] = bucket.get(k, 0) + v
    for key, better in (("min_ts", min), ("max_ts", max)):
        s = src[key]
        if s is None:
            continue
        d = dst[key]
        dst[key] = s if d is None else better(d, s)


def _scan_audit_lines(
    lines: Iterable[str], counts: dict[str, Any], *, cutoff_iso: str | None
) -> None:
    """Accumulate ``counts`` over JSONL ``lines``, keeping rows with ts >= cutoff.

    ISO-8601 UTC timestamps from the audit writer are fixed-width with a
    ``+00:00`` offset, so a lexicographic compare against ``cutoff_iso`` is a
    valid time compare (the same trick :func:`read_audit_trail` uses).
    """
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Non-dict JSON (lists/scalars) parse but lack .get — skip so one bad
        # line can't 500 the summary.
        if not isinstance(evt, dict):
            continue
        ts = str(evt.get("timestamp", ""))
        if cutoff_iso is not None and (not ts or ts < cutoff_iso):
            # No timestamp ⇒ can't be placed in the window; drop rather than
            # silently inflate the count.
            continue
        _count_audit_event(counts, evt, ts)


def _archive_full_counts(path: Path) -> dict[str, Any]:
    """Full (unfiltered) aggregate for an immutable gz archive, memoized."""
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return _new_audit_counts()
    key = str(path.resolve())
    cached = _AUDIT_ARCHIVE_CACHE.get(key)
    if cached is not None and cached["sig"] == sig:
        return cast("dict[str, Any]", cached["counts"])
    counts = _new_audit_counts()
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            _scan_audit_lines(fh, counts, cutoff_iso=None)
    except OSError as exc:
        logger.warning("portal_routes: audit archive read failed (%s): %s", path.name, exc)
        return _new_audit_counts()
    _AUDIT_ARCHIVE_CACHE[key] = {"sig": sig, "counts": counts}
    return counts


def summarize_audit_trail(
    project_root: Path,
    *,
    window_seconds: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Server-side audit counts over a rolling window, independent of row limit.

    Scans the live ``trading_audit.jsonl`` plus every overlapping
    ``archive/YYYY-MM-DD.jsonl.gz`` (per-archive aggregates are memoized — the
    files are immutable). Returns the tile counts the Audit page needs
    (overrides / kill switches / rejected orders / blocked risk checks), a
    per-event-type breakdown, and the blocked-reason grouping.
    """
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=window_seconds)
    cutoff_iso = cutoff.isoformat(timespec="microseconds")

    grand = _new_audit_counts()
    archives_scanned = 0

    # 1. Live file — scanned in full (NO 5 MB tail cap: that cap is the
    #    ~10-minute window bug this endpoint exists to fix). Bounded by nightly
    #    rotation, so it is one day of rows at most under normal operation.
    live = _audit_path(project_root)
    live_scanned = live.is_file()
    if live_scanned:
        try:
            with live.open("r", encoding="utf-8", errors="replace") as fh:
                _scan_audit_lines(fh, grand, cutoff_iso=cutoff_iso)
        except OSError as exc:
            logger.warning("portal_routes: audit live read failed: %s", exc)
            live_scanned = False

    # 2. Archives overlapping the window. The filename date is only a coarse
    #    pre-filter (a 2-day margin absorbs rotation/timezone slop); exact
    #    membership is decided by each row's timestamp and the per-archive
    #    [min_ts, max_ts] bounds, so a whole-day archive inside the window
    #    reuses the cached aggregate and only the straddling day is re-scanned.
    archive_dir = project_root / "data" / "audit" / "archive"
    if archive_dir.is_dir():
        floor_date = cutoff.date() - timedelta(days=2)
        for path in sorted(archive_dir.glob("*.jsonl.gz")):
            m = _ARCHIVE_NAME_RE.match(path.name)
            if m is None:
                continue
            try:
                file_date = date.fromisoformat(m.group(1))
            except ValueError:
                continue
            if file_date < floor_date:
                continue
            full = _archive_full_counts(path)
            if full["total"] == 0:
                continue
            max_ts, min_ts = full["max_ts"], full["min_ts"]
            if max_ts is not None and max_ts < cutoff_iso:
                continue  # entirely before the window
            archives_scanned += 1
            if min_ts is not None and min_ts >= cutoff_iso:
                _merge_audit_counts(grand, full)  # entirely inside — cache hit
                continue
            # Straddles the cutoff — re-scan this one day with the ts filter.
            partial = _new_audit_counts()
            try:
                with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                    _scan_audit_lines(fh, partial, cutoff_iso=cutoff_iso)
            except OSError as exc:
                logger.warning("portal_routes: audit archive read failed (%s): %s", path.name, exc)
                continue
            _merge_audit_counts(grand, partial)

    def _sorted_desc(d: dict[str, int]) -> dict[str, int]:
        return dict(sorted(d.items(), key=lambda kv: (-kv[1], kv[0])))

    covered = (
        [grand["min_ts"], grand["max_ts"]]
        if grand["min_ts"] is not None and grand["max_ts"] is not None
        else None
    )
    return {
        "window_seconds": window_seconds,
        "since": cutoff_iso,
        "until": now.isoformat(timespec="microseconds"),
        "total": grand["total"],
        "by_event_type": _sorted_desc(grand["by_event_type"]),
        "overrides": grand["overrides"],
        "kill_switches": grand["kill_switches"],
        "rejected_orders": grand["rejected_orders"],
        "blocked_risk_checks": grand["blocked_risk_checks"],
        "blocked_risk_checks_by_reason": _sorted_desc(grand["blocked_by_reason"]),
        "window_covered": covered,
        "archives_scanned": archives_scanned,
        "live_scanned": live_scanned,
    }


# ---------------------------------------------------------------------------
# Festina weights — cached read (audit 2026-05-02 H9)
# ---------------------------------------------------------------------------
#
# ``/api/portal/festina/details`` shells out to ``sibyl festina weights`` to
# read the configured priors / min-sources / halflife / policy. The weights
# config is loaded from TOML at CLI startup and is unchanged for the whole
# scheduled run, so the rendered table is effectively static. We cache it
# for 5 minutes and serve every request from the cache (with a non-blocking
# async subprocess on the cold path).

from sibyl.cache import TTLCache as _TTLCache  # noqa: E402
from sibyl.monitoring.cache_helpers import SingleFlightTTL as _SingleFlightTTL  # noqa: E402

_FESTINA_WEIGHTS_CACHE: _TTLCache[str, dict[str, Any]] = _TTLCache(ttl_seconds=300.0)

# Route-level TTL cache for /api/audit-trail/summary (audit-strip-blank-loading
# P2 fix).  Scanning the live trail + gz archives is blocking I/O that takes
# ~50–200 ms; the summary tiles don't need sub-second freshness (values change
# only when a kill-switch trips or an order is rejected).  Key: window string
# ("24h" / "7d") so the two UI toggles stay independent.  45 s TTL cuts the
# blank-strip wait to zero for the common case where the operator opens the page
# within a minute of the last poll, without hiding a kill-switch trip for long.
_AUDIT_SUMMARY_CACHE: _TTLCache[str, dict[str, Any]] = _TTLCache(ttl_seconds=45.0)


async def _read_festina_weights_cached(project_root: Path) -> dict[str, Any] | None:
    """Async wrapper around ``sibyl festina weights`` with 5-min TTL.

    Returns ``{"weights": [...], "min_sources": int, "halflife_days": float,
    "missing_source_policy": str}`` on success, ``None`` on failure (caller
    falls back to omitting the fields).
    """
    cache_key = str(project_root.resolve())
    cached = _FESTINA_WEIGHTS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    import asyncio as _asyncio
    import sys as _sys

    try:
        # ``python -m sibyl …`` resolves the entry point via the active
        # interpreter's ``sys.executable`` — no .venv path assumption.
        proc = await _asyncio.create_subprocess_exec(
            _sys.executable,
            "-m",
            "sibyl",
            "festina",
            "weights",
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.DEVNULL,
        )
        try:
            stdout_b, _ = await _asyncio.wait_for(proc.communicate(), timeout=5.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("festina-details: weights subprocess timed out")
            return None
        if proc.returncode != 0:
            return None
        out = stdout_b.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        logger.warning("festina-details: weights subprocess failed: %s", exc)
        return None

    weights: list[dict[str, Any]] = []
    parsed: dict[str, Any] = {
        "weights": weights,
        "min_sources": None,
        "halflife_days": None,
        "missing_source_policy": None,
        "min_conviction": None,
    }
    for line in out.splitlines():
        # Lines look like: │ accumulation │ 0.2000 │
        if "│" in line and line.count("│") >= 3:
            parts = [p.strip() for p in line.split("│")[1:-1]]
            if len(parts) >= 2:
                src, val = parts[0], parts[1]
                try:
                    weights.append({"source": src, "prior": float(val)})
                except ValueError:
                    pass
        if "min_sources=" in line:
            for tok in line.split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    if k == "min_sources":
                        try:
                            parsed["min_sources"] = int(v)
                        except ValueError:
                            pass
                    elif k == "halflife_days":
                        try:
                            parsed["halflife_days"] = float(v)
                        except ValueError:
                            pass
                    elif k == "policy":
                        parsed["missing_source_policy"] = v
                    elif k == "min_conviction":
                        try:
                            parsed["min_conviction"] = float(v)
                        except ValueError:
                            pass

    _FESTINA_WEIGHTS_CACHE.set(cache_key, parsed)
    return parsed


def _reset_festina_weights_cache() -> None:
    """Test helper — drop the cached weights so next call re-fetches."""
    _FESTINA_WEIGHTS_CACHE.clear()


# Composite IC trend window: the newest runs whose horizon has elapsed. The
# fetch bound covers it with room to spare — weekly runs leave ~13 inside a
# 90 d horizon. The series is the shadow-P&L card's own (90 d, SPY):
# ``festina_composite_stats`` is keyed (run_id, horizon_days, benchmark).
_FESTINA_TREND_LIMIT = 26
_FESTINA_TREND_FETCH = 104
_FESTINA_TREND_HORIZON = 90
_FESTINA_TREND_BENCHMARK = "SPY"


def _festina_elapsed_trend(
    rows: list[tuple[Any, ...]], now: datetime, limit: int = _FESTINA_TREND_LIMIT
) -> tuple[list[dict[str, Any]], int]:
    """``festina_composite_stats`` rows (newest first) → (elapsed trend, pending runs).

    A run is plotted once ``run_at <= now - horizon_days`` (its own horizon);
    newer runs are counted (distinct ``run_id``), not shown. ``mean_excess``
    is NOT NULL in the schema and an unmeasured run stores 0.0, so
    ``n_tickers == 0`` → None.
    """
    trend: list[dict[str, Any]] = []
    pending: set[Any] = set()
    for run_id, run_at, rank_ic, hit_rate, n_tickers, mean_excess, horizon_days in rows:
        if run_at is None or run_at > now - timedelta(days=int(horizon_days)):
            pending.add(run_id)
            continue
        if len(trend) >= limit:
            continue
        measured = bool(n_tickers)
        trend.append(
            {
                "run_id": run_id,
                "run_at": run_at.isoformat(),
                "rank_ic": float(rank_ic) if rank_ic is not None else None,
                "hit_rate": float(hit_rate) if hit_rate is not None else None,
                "n_tickers": n_tickers,
                "mean_excess": float(mean_excess) if measured and mean_excess is not None else None,
            }
        )
    return trend, len(pending)


def _festina_details_pg_queries(latest_run_id: Any) -> dict[str, Any]:
    """Synchronous helper — all PG reads for api_portal_festina_details.

    Extracted so the caller can offload this block to a threadpool worker
    via ``await asyncio.to_thread(_festina_details_pg_queries, run_id)``
    without blocking the event loop.  Returns a partial result dict whose
    keys are merged into the handler's ``result``; on failure returns an
    empty dict (caller keeps existing defaults).
    """
    partial: dict[str, Any] = {}
    try:
        # Honor the SAME PG-availability gate as the rest of the portal (``_try_pg``)
        # instead of a bare ``get_db()`` — so a unit test that patches ``_try_pg`` to
        # None (the documented isolation seam) actually keeps this block off the real
        # DB. Without this, a settled ``latest_run_id`` derived from a polluted devdb
        # made the conviction queries run despite the patch (test-isolation flake).
        db = _try_pg()
        if db is None:
            return partial
        with db.get_connection() as conn, conn.cursor() as cur:
            if latest_run_id is not None:
                # Verdict distribution
                cur.execute(
                    "SELECT verdict, count(*) FROM festina_shadow_positions "
                    "WHERE run_id = %s GROUP BY verdict",
                    (latest_run_id,),
                )
                partial["verdict_distribution"] = {r[0]: r[1] for r in cur.fetchall()}
                # Top 10 HOLDs by composite
                cur.execute(
                    "SELECT ticker, composite, acceleration FROM festina_shadow_positions "
                    "WHERE run_id = %s AND verdict = 'HOLD' "
                    "ORDER BY composite DESC LIMIT 10",
                    (latest_run_id,),
                )
                partial["top_holds"] = [
                    {"ticker": r[0], "composite": float(r[1]), "acceleration": float(r[2] or 0)}
                    for r in cur.fetchall()
                ]
                # Top 10 EXITs (most negative composites)
                cur.execute(
                    "SELECT ticker, composite, acceleration FROM festina_shadow_positions "
                    "WHERE run_id = %s AND verdict = 'EXIT' "
                    "ORDER BY composite ASC LIMIT 10",
                    (latest_run_id,),
                )
                partial["top_exits"] = [
                    {"ticker": r[0], "composite": float(r[1]), "acceleration": float(r[2] or 0)}
                    for r in cur.fetchall()
                ]

                # Top movers since last run — biggest composite deltas
                # vs the previous run. Empty list when no prior run exists.
                cur.execute(
                    "SELECT run_id FROM festina_runs "
                    "WHERE run_id < %s ORDER BY run_at DESC LIMIT 1",
                    (latest_run_id,),
                )
                prev_row = cur.fetchone()
                if prev_row:
                    prev_run_id = prev_row[0]
                    cur.execute(
                        "SELECT l.ticker, l.composite, p.composite, "
                        "       l.composite - p.composite AS delta, "
                        "       l.verdict, p.verdict "
                        "FROM festina_shadow_positions l "
                        "JOIN festina_shadow_positions p ON l.ticker = p.ticker "
                        "WHERE l.run_id = %s AND p.run_id = %s "
                        "ORDER BY abs(l.composite - p.composite) DESC LIMIT 10",
                        (latest_run_id, prev_run_id),
                    )
                    partial["top_movers"] = [
                        {
                            "ticker": r[0],
                            "composite_now": float(r[1]),
                            "composite_prev": float(r[2]),
                            "delta": float(r[3]),
                            "verdict_now": r[4],
                            "verdict_prev": r[5],
                            "verdict_changed": r[4] != r[5],
                        }
                        for r in cur.fetchall()
                    ]
                    partial["prev_run_id"] = prev_run_id
                else:
                    partial["top_movers"] = []
                    partial["prev_run_id"] = None

            # Source IC stats — most-recent row per source.
            cur.execute(
                "SELECT DISTINCT ON (source) "
                "source, n_observations, n_periods, mean_ic, std_ic, ic_ir, refit_at "
                "FROM festina_source_stats "
                "ORDER BY source, refit_at DESC NULLS LAST"
            )
            partial["source_stats"] = [
                {
                    "source": r[0],
                    "n_observations": r[1],
                    "n_periods": r[2],
                    "mean_ic": float(r[3]) if r[3] is not None else None,
                    "std_ic": float(r[4]) if r[4] is not None else None,
                    "ic_ir": float(r[5]) if r[5] is not None else None,
                    "refit_at": r[6].isoformat() if r[6] else None,
                }
                for r in cur.fetchall()
            ]

            # Composite IC trend — runs whose horizon has ELAPSED (#2515). The
            # newest 8 weekly runs span 49 days, inside the 90 d horizon, so
            # none of them can carry a measured IC.
            cur.execute(
                "SELECT run_id, run_at, rank_ic, hit_rate, n_tickers, mean_excess, horizon_days "
                "FROM festina_composite_stats WHERE horizon_days = %s AND benchmark = %s "
                "ORDER BY run_at DESC LIMIT %s",
                (_FESTINA_TREND_HORIZON, _FESTINA_TREND_BENCHMARK, _FESTINA_TREND_FETCH),
            )
            trend, pending_n = _festina_elapsed_trend(cur.fetchall(), datetime.now(UTC))
            partial["composite_trend"] = trend
            partial["composite_trend_pending_n"] = pending_n

            # Conviction distribution — all composites for the run,
            # bucketed into 20 bins from -1.0 to +1.0.
            if latest_run_id is not None:
                cur.execute(
                    "SELECT composite FROM festina_shadow_positions WHERE run_id = %s LIMIT 5000",
                    (latest_run_id,),
                )
                composites = [float(r[0]) for r in cur.fetchall() if r[0] is not None]
                _lo, _hi, _n_bins = -1.0, 1.0, 20
                _step = (_hi - _lo) / _n_bins
                _bins: dict[int, int] = {}
                for _c in composites:
                    _idx = int((_c - _lo) / _step)
                    _idx = max(0, min(_n_bins - 1, _idx))
                    _bins[_idx] = _bins.get(_idx, 0) + 1
                partial["conviction_distribution"] = [
                    {
                        "lo": round(_lo + i * _step, 4),
                        "hi": round(_lo + (i + 1) * _step, 4),
                        "count": _bins.get(i, 0),
                    }
                    for i in range(_n_bins)
                ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("festina-details: PG queries failed: %s", exc)
    return partial


async def _read_festina_details(reader: DashboardDataReader, project_root: Path) -> dict[str, Any]:
    """Assemble the comprehensive Festina-page state — ``/api/portal/festina/details``.

    Extracted (behavior-preserving) so the ``/api/portal/festina`` composite
    calls the SAME code path as the standalone route instead of re-implementing
    the whole assembly inline (the silent-drift trap a whole-branch review
    flagged). Output is byte-identical to the original standalone handler; both
    callers now share this one implementation.

    Steps:
      1. Latest run + staleness via ``reader.read_festina()``.
      2-5. Direct PG queries via ``_festina_details_pg_queries`` (offloaded to
         the threadpool so blocking psycopg2 I/O doesn't stall the event loop).
      6. Configured priors + ``min_conviction`` via the cached
         ``sibyl festina weights`` subprocess (priority: weights-cmd footer →
         ``AllocatorConfig()`` default), tagged in ``min_conviction_source``.
      7. Time-to-next-cadence (Tue 09:00 ET = 13:00 UTC).

    Async because it awaits ``asyncio.to_thread`` (PG) and the cached weights
    subprocess. Every sub-step is best-effort — any failure degrades that
    sub-section to empty rather than raising; the caller owns the outer
    try/except that turns a total failure into a section ``error`` key.
    """
    result: dict[str, Any] = {
        "latest": None,
        "staleness": None,
        "verdict_distribution": {},
        "top_holds": [],
        "top_exits": [],
        "source_stats": [],
        "composite_trend": [],
        "composite_trend_pending_n": None,
        "configured_weights": [],
        "next_cadence_utc": None,
        "next_cadence_in_seconds": None,
        "conviction_distribution": [],
        "min_conviction": None,
    }

    # 1. Latest run + staleness — reuse the existing reader path.
    try:
        base = reader.read_festina()
        result["latest"] = base.get("latest")
        result["staleness"] = base.get("staleness")
        result["override_rate_30d"] = base.get("override_rate_30d")
    except Exception as exc:  # noqa: BLE001
        logger.warning("festina-details: reader.read_festina failed: %s", exc)

    latest_run_id = (result.get("latest") or {}).get("run_id")

    # 2-5. Direct PG queries — offloaded to the threadpool so blocking
    # psycopg2 I/O doesn't stall the event loop. Logic lives in the
    # module-level ``_festina_details_pg_queries`` helper (sync, independently
    # testable).
    pg_partial = await asyncio.to_thread(_festina_details_pg_queries, latest_run_id)
    result.update(pg_partial)

    # 6. Configured priors — invoke ``sibyl festina weights`` (cached 5 min)
    # and parse the table output. Moved BEFORE the conviction block so
    # min_conviction can be sourced from the live config the executor uses
    # (the weights subprocess emits min_conviction= in its footer) rather than
    # the bare AllocatorConfig dataclass default.
    weights_payload = await _read_festina_weights_cached(project_root)
    if weights_payload is not None:
        result["configured_weights"] = weights_payload.get("weights", [])
        for k in ("min_sources", "halflife_days", "missing_source_policy"):
            if weights_payload.get(k) is not None:
                result[k] = weights_payload[k]

    # min_conviction gate for the conviction histogram — sourced from the live
    # config in priority order:
    #   (b) weights_payload["min_conviction"] — emitted by `sibyl festina
    #       weights` footer (AllocatorConfig().min_conviction), same constructor
    #       path the executor uses. Source tag: "allocator_config_from_weights_cmd".
    #   (c) AllocatorConfig() dataclass default as last resort. Source tag:
    #       "allocator_default".
    # Option (a) — a min_conviction recorded on the run row itself — is not yet
    # stored in festina_runs; if it ever is, prefer it over (b).
    _mc_from_weights = (
        weights_payload.get("min_conviction") if weights_payload is not None else None
    )
    if _mc_from_weights is not None:
        result["min_conviction"] = _mc_from_weights
        result["min_conviction_source"] = "allocator_config_from_weights_cmd"
    else:
        # Fall back to the dataclass default — same value the executor uses when
        # --min-conviction is not overridden. Marked approximate since we
        # couldn't confirm via the subprocess.
        try:
            from sibyl.trading.festina.allocator import AllocatorConfig as _AllocCfg

            result["min_conviction"] = _AllocCfg().min_conviction
        except Exception:  # noqa: BLE001
            result["min_conviction"] = 0.3  # documented default
        result["min_conviction_source"] = "allocator_default"

    # 7. Time-to-next-cadence — Festina runs Tue 09:00 ET = 13:00 UTC. When DST
    # shifts, the timer's OnCalendar still uses ET so 13:00 UTC during EDT,
    # 14:00 UTC during EST; approximate with 13:00 UTC since gmk lives in EDT
    # most of the year. When today is Tuesday and we're past 13:00 UTC, jump a
    # full week (days_ahead==0 would otherwise show today's already-past slot).
    now_utc = datetime.now(UTC)
    days_ahead = (1 - now_utc.weekday()) % 7  # 1 = Tuesday
    next_run = (now_utc + timedelta(days=days_ahead)).replace(
        hour=13, minute=0, second=0, microsecond=0
    )
    if days_ahead == 0 and next_run <= now_utc:
        next_run = next_run + timedelta(days=7)
    result["next_cadence_utc"] = next_run.isoformat()
    result["next_cadence_in_seconds"] = int((next_run - now_utc).total_seconds())

    return result


def _read_festina_shadow_pnl(
    horizon: int = 90,
    benchmark: str = "SPY",
    limit: int = 180,
) -> dict[str, Any]:
    """Synchronous body for ``/api/portal/festina/shadow-pnl``.

    Shared by the standalone route and the ``/api/portal/festina`` composite.
    Synchronous PG I/O — callers on the event loop must offload via
    ``asyncio.to_thread``.

    One ``series`` point per Festina run (``run_id``) of the composite cohort
    at ``horizon``: the newest ``limit`` runs with at least one matured row,
    oldest first. ``limit`` counts RUNS. It used to count per-ticker rows, so
    the newest matured run's ~300 tickers filled the whole window and the chart
    showed one run. Runs with no matured row yet are counted in
    ``pending_runs_n``, never plotted.

    Each point: ``n_rows`` (the run's rows), ``matured_n``, ``priced_n``
    (matured with a computed excess), ``pnl_cents`` (the run's weighted P&L,
    below), ``cumulative_pnl_cents``, ``mean_excess_return_pct`` (the unweighted
    mean over its priced tickers; None when none is priced), and ``net_n`` /
    ``net_pnl_cents`` / ``turnover_cost_cents`` over its rows that carry a net
    (None when ``net_n`` is 0). ``net_series`` repeats the runs with a net, with
    ``cumulative_net_cents``.

    Weight semantics: each row's ``hypothetical_pnl_cents`` is
    ``weight × excess × $10,000`` with HOLD/WATCH +1, TRIM −0.25, EXIT −1
    (``shadow_pnl.VERDICT_WEIGHTS``), so ``pnl_cents`` and
    ``cumulative_weighted_pnl_cents`` are verdict-WEIGHTED P&L, gross of cost.
    ``cumulative_excess_cents`` is the SAME number under its legacy name, kept
    for compatibility: it was never a sum of excess returns. ``profitable``
    reads it; ``cumulative_net_cents`` is net of the modeled cost over the rows
    that carry a net. ``cost_model`` names that cost: 5 bp of the position on
    each side, 10 bp round trip (``shadow_pnl.EQUITY_COST_BPS_PER_SIDE``, the
    equities paper book's ``round_trip_cost_bps``, which is per side).
    """
    from sibyl.trading.festina.shadow_pnl import EQUITY_COST_BPS_PER_SIDE

    cost_model = {
        "bps_per_side": EQUITY_COST_BPS_PER_SIDE,
        "round_trip_bps": 2 * EQUITY_COST_BPS_PER_SIDE,
        "basis": "equities paper book round_trip_cost_bps (charged per side)",
    }
    try:
        from sibyl.db import get_db
        from sibyl.trading.festina.shadow_pnl import COHORT_FESTINA, maturity_status

        db = get_db()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id,
                       min(entry_date),
                       count(*),
                       count(*) FILTER (WHERE matured),
                       count(*) FILTER (WHERE matured AND hypothetical_pnl_cents IS NOT NULL),
                       COALESCE(sum(hypothetical_pnl_cents) FILTER (WHERE matured), 0),
                       avg(excess_return_pct)
                           FILTER (WHERE matured AND hypothetical_pnl_cents IS NOT NULL),
                       count(*) FILTER (WHERE matured AND net_pnl_cents IS NOT NULL),
                       COALESCE(sum(net_pnl_cents) FILTER (WHERE matured), 0),
                       COALESCE(sum(turnover_cost_cents)
                           FILTER (WHERE matured AND net_pnl_cents IS NOT NULL), 0),
                       COALESCE(sum(hypothetical_pnl_cents)
                           FILTER (WHERE matured AND net_pnl_cents IS NOT NULL), 0)
                FROM festina_shadow_pnl
                WHERE cohort = %s AND horizon_days = %s
                GROUP BY run_id
                ORDER BY min(entry_date) DESC, run_id DESC
                """,
                (COHORT_FESTINA, horizon),
            )
            runs = cur.fetchall()
            # #2515: tell "accruing" from "the maturity sweep is not running".
            # Its own failure must not take the P&L series down with it.
            maturity: dict[str, Any]
            try:
                maturity = maturity_status(cur, now=datetime.now(UTC), horizon=horizon)
            except Exception as exc:  # noqa: BLE001
                logger.warning("festina shadow_pnl maturity status failed: %s", exc)
                maturity = {"state": "unknown", "error": _safe_error(exc), "matured_n": None}
    except Exception as exc:  # noqa: BLE001
        logger.warning("festina shadow_pnl read failed: %s", exc)
        return {
            "horizon_days": horizon,
            "benchmark": benchmark,
            "series": [],
            "net_series": [],
            "cumulative_excess_cents": 0,
            "cumulative_weighted_pnl_cents": 0,
            "cumulative_net_cents": 0,
            "cost_drag_pct": 0.0,
            "cost_model": cost_model,
            "profitable": None,
            "n_rows": 0,
            "n_runs": 0,
            "pending_runs_n": 0,
            "error": _safe_error(exc),
        }

    # Newest first from SQL: keep the runs with a matured row, cap at `limit`
    # runs, then plot oldest first.
    matured_runs = [r for r in runs if int(r[3] or 0) > 0]
    plotted = list(reversed(matured_runs[:limit]))
    series = []
    net_series = []
    running = 0
    running_net = 0
    gross_for_net = 0
    cost_for_net = 0
    priced_rows = 0
    for r in plotted:
        run_id, entry_date, n_rows, matured_n, priced_n, pnl, mean_excess = r[:7]
        net_n, net_pnl, cost, gross_net = int(r[7] or 0), int(r[8] or 0), int(r[9] or 0), r[10]
        pnl = int(pnl or 0)
        running += pnl
        priced_rows += int(priced_n or 0)
        entry_iso = entry_date.isoformat() if hasattr(entry_date, "isoformat") else str(entry_date)
        series.append(
            {
                "run_id": int(run_id),
                "entry_date": entry_iso,
                "n_rows": int(n_rows or 0),
                "matured_n": int(matured_n or 0),
                "priced_n": int(priced_n or 0),
                "pnl_cents": pnl,
                "cumulative_pnl_cents": running,
                "mean_excess_return_pct": (float(mean_excess) if mean_excess is not None else None),
                "net_n": net_n,
                "net_pnl_cents": net_pnl if net_n else None,
                "turnover_cost_cents": cost if net_n else None,
            }
        )
        if net_n:
            running_net += net_pnl
            gross_for_net += int(gross_net or 0)
            cost_for_net += cost
            net_series.append(
                {
                    "run_id": int(run_id),
                    "entry_date": entry_iso,
                    "net_n": net_n,
                    "net_pnl_cents": net_pnl,
                    "turnover_cost_cents": cost,
                    "cumulative_net_cents": running_net,
                }
            )
    cost_drag_pct = (cost_for_net / abs(gross_for_net) * 100.0) if gross_for_net else 0.0
    return {
        "horizon_days": horizon,
        "benchmark": benchmark,
        "series": series,
        "net_series": net_series,
        "cumulative_weighted_pnl_cents": running,
        "cumulative_excess_cents": running,
        "cumulative_net_cents": running_net,
        "cost_drag_pct": cost_drag_pct,
        "cost_model": cost_model,
        "profitable": (running > 0) if series else None,
        "n_rows": priced_rows,
        "n_runs": len(series),
        "pending_runs_n": len(runs) - len(matured_runs),
        "matured_n": maturity.pop("matured_n"),
        "maturity": maturity,
    }


# ---------------------------------------------------------------------------
# CI/CD page data — feeds the operator-facing /cicd panel without depending
# on Grafana being configured. Audit follow-up after Phase L.10 visual
# review: the Grafana iframes were empty until the operator manually
# installed grafana-github-datasource + Loki + Promtail, which made the
# page worthless on day 1. This helper backs a bare-Python data view
# (recent runs from `gh run list`, runner systemd status, log tail) so
# the page renders something useful immediately.
# ---------------------------------------------------------------------------

_CICD_CACHE: _TTLCache[str, dict[str, Any]] = _TTLCache(ttl_seconds=30.0)
# Per-run-id drill-down cache (job tree + failed-step excerpts). Separate
# TTL because the run-list overview rotates faster than a single run's
# outcome — once a run has completed, its drill data is stable for hours.
_CICD_RUN_CACHE: _TTLCache[int, dict[str, Any]] = _TTLCache(ttl_seconds=60.0)
# PR-fleet caches. PR list changes slower than runs (operator opens a
# new PR every ~hour at peak); 60s TTL is fine. Per-PR drill cached 60s.
# The list is single-flight (DB-16 PRS, prs-01): a plain TTL cache let every
# concurrent cold request shell out to gh on its own (a dogpile); now they share
# ONE fetch. The constant key is safe: the payload is role-invariant at the
# ANALYST floor and takes no query params (the SingleFlightTTL contract).
_PRS_CACHE = _SingleFlightTTL(ttl_seconds=60.0)
_PR_DETAIL_CACHE: _TTLCache[int, dict[str, Any]] = _TTLCache(ttl_seconds=60.0)
# main's required status checks (branch protection). They change only when CI is
# reshaped, so a 30 min TTL. Only a successful read is cached: a failure is retried
# on the next cold fetch of the list. Single-flight through its one caller,
# ``_load_prs_payload``, which runs inside ``_PRS_CACHE``'s flight.
_REQUIRED_CHECKS_CACHE: _TTLCache[str, dict[str, Any]] = _TTLCache(ttl_seconds=1800.0)

# Workflows that fire as side effects of CI events rather than operator
# intent. Excluded from the FAILS headline; UI-side toggle hides them
# from the recent-runs table by default. Since C1 (#2514) a run is tagged a
# dispatcher by its EVENT (``workflow_run``), not by this list: the list is the
# roster, pinned by test to the workflow files whose only trigger is workflow_run.
DISPATCHER_WORKFLOWS: frozenset[str] = frozenset(["CI Fail Dispatcher", "Notify red main"])

# The main builds: the workflows whose result on main IS "is main green?". The repo
# names them itself: .github/workflows/ci-fail-dispatch.yml triggers on
# ``workflow_run: workflows: ["CI", "Test"]``, and branch protection's required
# contexts span exactly these two. Pinned by test to that file's list, and to
# notify-red-main.yml's (which adds only Secret Canary, a non-push tripwire).
CI_MAIN_WORKFLOWS: frozenset[str] = frozenset(["CI", "Test"])

_CICD_IN_FLIGHT: frozenset[str] = frozenset(
    ["in_progress", "queued", "waiting", "requested", "pending"]
)
_CICD_PASS: frozenset[str] = frozenset(["success"])
# Anything else (cancelled, superseded, skipped, neutral, ...) decides nothing.
_CICD_FAIL: frozenset[str] = frozenset(["failure", "timed_out", "startup_failure"])


def _classify_cicd_run(run: dict[str, Any]) -> dict[str, bool]:
    """The ONE CI/CD run classifier (C1, #2514).

    ``_read_cicd_payload`` stamps these tags on every run, and every /cicd panel
    and the topbar dot read them; nothing re-derives "is this main CI?" itself.

    - ``is_ci_main``: a ``push`` run of a main build (``CI_MAIN_WORKFLOWS``) on
      ``main``. Only these decide ``ci_main``. A positive allowlist: a pull-request,
      scheduled or manual (``workflow_dispatch``, which can run at an old ref) run,
      or a row with no event, never decides "is main green?".
    - ``is_dispatcher``: ``event == "workflow_run"``, an echo of another run (CI
      Fail Dispatcher, Notify red main), never operator intent.
    - ``scheduled``: ``event == "schedule"`` (runner-census, Release Gate Sync,
      Nightly). Neither main CI nor a dispatcher.
    - ``skipped``: ``conclusion == "skipped"``. No job ran: not activity, never ok.
    """
    event = run.get("event")
    workflow = run.get("workflowName") or run.get("name") or ""
    return {
        "is_ci_main": (
            workflow in CI_MAIN_WORKFLOWS and run.get("headBranch") == "main" and event == "push"
        ),
        "is_dispatcher": event == "workflow_run",
        "scheduled": event == "schedule",
        "skipped": run.get("conclusion") == "skipped",
    }


def _cicd_run_ref(run: dict[str, Any]) -> dict[str, Any]:
    """The fields a verdict cites for one run."""
    keys = ("workflowName", "number", "databaseId", "event", "headBranch", "headSha")
    return {k: run.get(k) for k in (*keys, "status", "conclusion", "createdAt")}


def _cicd_run_label(run: dict[str, Any]) -> str:
    return f"{run.get('workflowName') or run.get('name')} #{run.get('number')}"


def _compute_ci_main_verdict(
    runs: list[dict[str, Any]], list_error: str | None = None
) -> dict[str, Any]:
    """ "Is main green?", computed ONCE on the server (C1, #2514).

    The /cicd hero and the topbar dot both render this, so they cannot disagree.
    For each main build (``CI_MAIN_WORKFLOWS``), over its ``is_ci_main`` runs newest
    first by ``createdAt``: its newest DECISIVE run (success, or a failing
    conclusion; a cancelled, superseded or skipped run decides nothing), and the
    newest run in flight that is newer than that. Then, first match wins:

    - ``unknown`` if ``gh run list`` failed;
    - ``red`` if either workflow's newest decisive run failed (cites those runs);
    - ``running`` if either has a run in flight newer than its newest decisive run;
    - ``unknown`` if either has no decisive main run in the window, never green;
    - ``green`` only when the newest decisive run of EACH succeeded (cites both).

    Scheduled jobs, dispatchers, manual dispatches and pull-request or branch runs
    never decide it. ``as_of`` is the newest createdAt of the evidence or, when a
    workflow is missing, of the main build that IS present; none on a gh failure.
    """
    ordered = sorted(runs, key=lambda r: _parse_iso(r.get("createdAt")) or 0.0, reverse=True)
    newest: dict[str, dict[str, Any] | None] = {}
    flying: dict[str, dict[str, Any] | None] = {}
    for wf in sorted(CI_MAIN_WORKFLOWS):
        newest[wf] = flying[wf] = None
        for r in ordered:
            if (r.get("workflowName") or r.get("name")) != wf:
                continue
            if not _classify_cicd_run(r)["is_ci_main"]:
                continue
            if r.get("status") in _CICD_IN_FLIGHT:
                if flying[wf] is None:
                    flying[wf] = r
            elif r.get("conclusion") in _CICD_PASS | _CICD_FAIL:
                newest[wf] = r
                break

    failing = [r for r in newest.values() if r is not None and r.get("conclusion") in _CICD_FAIL]
    in_flight = [r for r in flying.values() if r is not None]
    missing = [wf for wf, r in newest.items() if r is None]
    evidence: list[dict[str, Any]] = []
    fresh: list[dict[str, Any]] = []  # an unknown verdict's freshness, never its evidence
    if list_error:
        state, reason = "unknown", f"CI health cannot be read: {list_error}"
    elif failing:
        state, evidence = "red", failing
        reason = "; ".join(f"{r.get('conclusion')} · {_cicd_run_label(r)} on main" for r in failing)
    elif in_flight:
        state, evidence = "running", in_flight
        reason = ", ".join(_cicd_run_label(r) for r in in_flight) + " in flight on main"
    elif missing:
        # Nothing failed or is in flight, so a main build that IS present passed: it
        # decides nothing, but the reason names it and as_of keeps its freshness.
        state, fresh = "unknown", [r for r in newest.values() if r is not None]
        reason = "no completed main " + " or ".join(missing) + " run in the window"
        reason += "".join(f" · {_cicd_run_label(r)} passed" for r in fresh)
    else:
        state, evidence = "green", [r for r in newest.values() if r is not None]
        reason = " · ".join(_cicd_run_label(r) for r in evidence) + " passed on main"
    stamps = [r.get("createdAt") for r in (evidence or fresh)]
    return {
        "state": state,
        "reason": reason,
        "evidence": [_cicd_run_ref(r) for r in evidence],
        "as_of": max(stamps, key=lambda s: _parse_iso(s) or 0.0) if stamps else None,
        "list_error": list_error,
        "workflows": {
            wf: {
                "newest_completed": _cicd_run_ref(n) if (n := newest[wf]) is not None else None,
                "in_flight": _cicd_run_ref(f) if (f := flying[wf]) is not None else None,
            }
            for wf in newest
        },
    }


def _reset_cicd_cache() -> None:
    """Test helper — drop the cached CI/CD + PR payloads."""
    _CICD_CACHE.clear()
    _CICD_RUN_CACHE.clear()
    _PRS_CACHE.clear()
    _PR_DETAIL_CACHE.clear()
    _REQUIRED_CHECKS_CACHE.clear()


# CI/CD redesign 2026-05-20: small numeric helpers used to build the
# per-workflow rollups (sparklines + duration percentiles + 24h success
# rate) that feed the redesigned /cicd page. Kept inline so they ride
# the same TTL cache as the page payload — no separate import surface.


def _p95(values: list[float | int]) -> float | None:
    """Return p95 (nearest-rank) of a list of numbers; None if empty.

    Plain stdlib so test envs without numpy don't have to grow a dep.
    """
    if not values:
        return None
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    # Nearest-rank: p95 -> index ceil(0.95 * n) - 1, clamped.
    idx = max(0, min(len(xs) - 1, int(-(-len(xs) * 95 // 100)) - 1))
    return float(xs[idx])


def _parse_iso(s: str | None) -> float | None:
    """Parse a `gh`-style RFC3339 timestamp to epoch seconds; None on failure."""
    if not s:
        return None
    try:
        # gh emits "2026-05-20T18:58:13Z" — datetime.fromisoformat handles
        # Z since 3.11.
        from datetime import datetime

        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


# CI/CD Tier-1 audit rollups (2026-05-21):
#   - hourly buckets for the heatmap
#   - dispatcher-vs-real fails split
#   - compute-hours estimate from completed run durations
# All compute server-side so the frontend stays a thin renderer.


def _compute_hourly_buckets(runs: list[dict[str, Any]], now_epoch: float) -> list[dict[str, int]]:
    """Bucket runs by hour-ago (0..23). Returns 24 entries oldest-last.

    Each entry: ``{hour_ago, runs, success, fail, in_flight, skipped}``. Frontend
    reverses for left-to-right oldest-first reading. A ``skipped`` run (C1, #2514:
    mostly a dispatcher echo with nothing to do) ran no job, so it is counted on its
    own and never as activity: it cannot paint a cell ok.
    """
    buckets = [
        {"hour_ago": h, "runs": 0, "success": 0, "fail": 0, "in_flight": 0, "skipped": 0}
        for h in range(24)
    ]
    for r in runs:
        created = _parse_iso(r.get("createdAt"))
        if created is None:
            continue
        age_s = now_epoch - created
        h = int(age_s // 3600)
        if not (0 <= h < 24):
            continue
        b = buckets[h]
        if _classify_cicd_run(r)["skipped"]:
            b["skipped"] += 1
            continue
        b["runs"] += 1
        # The verdict's own sets, so an hour agrees with ci_main on in flight and
        # failed. ``cancelled`` still counts as fail here: a known follow-up (07-17).
        concl = r.get("conclusion")
        if r.get("status") in _CICD_IN_FLIGHT:
            b["in_flight"] += 1
        elif concl == "success":
            b["success"] += 1
        elif concl in _CICD_FAIL or concl == "cancelled":
            b["fail"] += 1
    return buckets


def _downsample_equity(pnl_history: list[Any], max_points: int = 50) -> list[int]:
    """Even-stride downsample of a book's equity series for a sparkline.

    Samples across the WHOLE history (not just the tail) so a move earlier in the
    day stays visible — the per-book Day P&L and its sparkline should agree. Flat
    books (a few distinct equity levels) render flat, as they should.
    """
    series = [
        int(h.get("equity_cents") or 0)
        for h in pnl_history
        if isinstance(h, dict) and h.get("equity_cents") is not None
    ]
    if len(series) <= max_points:
        return series
    step = len(series) / max_points
    out = [series[min(len(series) - 1, int(i * step))] for i in range(max_points)]
    # Always include the final point so the sparkline ends at current equity.
    out[-1] = series[-1]
    return out


def _compute_dispatcher_split(runs: list[dict[str, Any]], now_epoch: float) -> dict[str, int]:
    """Split 24h failure count into real-vs-dispatcher noise.

    Treats dispatcher runs (the classifier's ``is_dispatcher``: event
    ``workflow_run``, i.e. `CI Fail Dispatcher`, `Notify red main`) as
    infrastructure noise. The headline FAILS tile
    on /cicd shows only the ``real`` count; the subtitle surfaces
    ``dispatcher`` so operators can see (but not be mislead by) the
    feedback-loop volume.

    Only the verdict's failing conclusions (``_CICD_FAIL``: ``failure``,
    ``timed_out``, ``startup_failure``) count as failures. ``cancelled`` is the
    autonomous-dev-loop's concurrency auto-cancel (a newer push superseded the
    run) — working-as-designed, not a failure — and is surfaced separately so it
    doesn't inflate the headline (the "65% failure" false-red).
    """
    cutoff = now_epoch - 24 * 3600
    real = 0
    dispatcher = 0
    cancelled = 0
    for r in runs:
        if (_parse_iso(r.get("createdAt")) or 0) < cutoff:
            continue
        concl = r.get("conclusion")
        if concl == "cancelled":
            cancelled += 1
            continue
        if concl not in _CICD_FAIL:
            continue
        if _classify_cicd_run(r)["is_dispatcher"]:
            dispatcher += 1
        else:
            real += 1
    return {"real": real, "dispatcher": dispatcher, "cancelled": cancelled}


def _compute_cost_estimate(runs: list[dict[str, Any]]) -> dict[str, float | int]:
    """Sum of completed run durations over the window, plus a per-workflow
    breakdown. Treats each run as 1 runner-slot × duration; jobs-within-run
    parallelism would multiply this, but at run-level the figure is a
    lower-bound estimate of compute-hours used.
    """
    total_ms = 0
    n_completed = 0
    for r in runs:
        dur = r.get("durationMs")
        if dur is None or r.get("durationLive"):
            continue
        if not isinstance(dur, int | float) or dur < 0:
            continue
        total_ms += int(dur)
        n_completed += 1
    return {
        "total_runner_seconds": total_ms / 1000,
        "n_completed": n_completed,
        # Convenience field: assumes typical CI run uses ~5 parallel job
        # slots (post Tier-1 matrix collapse). Frontend uses this for the
        # tile headline; treat as a rough estimate, not billing-grade.
        "approx_slot_hours": (total_ms / 1000 / 3600) * 5,
    }


# ---------------------------------------------------------------------------
# Risk page time-series — derived from paper_*_state.json ``pnl_history``.
# Audit 2026-05-03 visual pass: the lower half of the Risk page was empty
# Grafana iframes; this helper backs an inline-SVG fallback so the page
# is useful even when Grafana isn't provisioned. Cached for 30s because
# pnl_history is appended to once per minute by the paper traders.
# ---------------------------------------------------------------------------

_RISK_SERIES_CACHE: _TTLCache[tuple[str, int], dict[str, Any]] = _TTLCache(ttl_seconds=30.0)


def _reset_risk_series_cache() -> None:
    """Test helper — drop the cached risk series."""
    _RISK_SERIES_CACHE.clear()


# ---------------------------------------------------------------------------
# Hot-endpoint TTL caches (perf Wave 1, 2026-06-20)
#
# /api/portal/portfolio/nav  — topbar polls every 5s with curve=false;
#   Live page polls with window_h=168 + curve=true.  Both calls hit 3
#   synchronous DB queries (read_paper_states, history, day_open_nav_cents).
#   Broker balances / the position ledger only change every ~10 min, so a
#   10s TTL captures the entire burst of tab-open polls from zero to warm.
#   Key: (curve, window_h) so the two call patterns never collide.
#
# /api/portal/worklist — aggregates 5 surfaces per call (risk-state,
#   recommendations, lessons, festina DB queries, research queue).  30s TTL.
#
# Festina-cohort maturity check — runs 2 DB queries that answer a question
#   that changes at most quarterly.  Decoupled into its own ~1h cache so the
#   worklist TTL can stay short without paying for the cohort query every 30s.
#   The cohort item is still included in every worklist response.
# ---------------------------------------------------------------------------

# Key: (curve: bool, window_h: int)
_NAV_CACHE: _TTLCache[tuple[bool, int], dict[str, Any]] = _TTLCache(ttl_seconds=10.0)

# Singleton key — worklist has no query params.
_WORKLIST_CACHE: _TTLCache[str, dict[str, Any]] = _TTLCache(ttl_seconds=30.0)

# Singleton key — cohort maturity answer changes ~quarterly.
_FESTINA_COHORT_CACHE: _TTLCache[str, dict[str, Any] | None] = _TTLCache(ttl_seconds=3600.0)


def _reset_nav_cache() -> None:
    """Test helper — drop the NAV cache."""
    _NAV_CACHE.clear()


def _reset_worklist_cache() -> None:
    """Test helper — drop the worklist cache (and the cohort sub-cache)."""
    _WORKLIST_CACHE.clear()
    _FESTINA_COHORT_CACHE.clear()


# /api/portal/live composite — 5s TTL + single-flight coalescing.
#
# The 12-section composite is read-only monitoring where seconds-stale is
# acceptable.  Memoising it collapses the page-load burst + 30s poll + every
# concurrent tab/operator into ONE origin computation per 5s window, and the
# parallel fan-out inside the loader bounds a cache-miss to ~max(sub-read)
# instead of the sum.  Role-blind key "live" is safe: the payload is
# role-invariant at a single Role.ANALYST floor with no query params (see the
# SingleFlightTTL contract).
_LIVE_COMPOSITE = _SingleFlightTTL(ttl_seconds=5.0)


def _reset_live_composite_cache() -> None:
    """Test helper — drop the /api/portal/live composite cache."""
    _LIVE_COMPOSITE.clear()


# /api/portal/measurement-health — 30s TTL + single-flight. ~6.5s uncached
# (ledger/series DB scan + per-book checkpoint reads); the invariants change on
# a settlement cadence, so 30s-stale is fine. Role-invariant, no query params →
# the constant "measurement-health" key is safe (SingleFlightTTL contract).
_MEASUREMENT_HEALTH_CACHE = _SingleFlightTTL(ttl_seconds=30.0)


def _reset_measurement_health_cache() -> None:
    """Test helper — drop the measurement-health cache."""
    _MEASUREMENT_HEALTH_CACHE.clear()


# /api/portal/crypto-flywheel — 5min TTL + single-flight. compute_flywheel_status
# runs the tournament scorer + iterates two JSONL ledgers = ~30s of BLOCKING CPU;
# the pulse page fires it on every load/poll. Uncached + on the event loop it
# froze the whole single-threaded dashboard for 30s at a time (collateral-slowing
# every other page). The funnel changes on a settlement cadence, so 5min-stale is
# fine; the recompute runs in a worker thread (never on the loop).
_CRYPTO_FLYWHEEL_CACHE = _SingleFlightTTL(ttl_seconds=300.0)


def _reset_crypto_flywheel_cache() -> None:
    """Test helper — drop the crypto-flywheel cache."""
    _CRYPTO_FLYWHEEL_CACHE.clear()


class _MeasurementHealthDegraded(Exception):
    """Carries a soft-fail measurement-health report that must NOT be cached.

    ``SingleFlightTTL`` only skips caching when the loader *raises*. A health
    endpoint that swallowed its own DB error into an ``{error}`` dict would let
    a transient blip be served for the full 30s TTL (masking recovery). The
    loader raises this instead so the degraded report is returned to the caller
    but never memoised — the next request retries.
    """

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__("measurement-health degraded")
        self.report = report


def _get_festina_cohort_item() -> dict[str, Any] | None:
    """Return a worklist item dict if a Festina cohort has matured, else None.

    Result is cached for ~1h because the underlying check (oldest festina_runs
    row vs. last refit_at) changes at most quarterly — recomputing it on every
    30s worklist poll wastes 2 DB round-trips 720× per hour.

    Returns None if the cohort check passes or PG is unavailable.
    """
    _COHORT_KEY = "v1"
    cached = _FESTINA_COHORT_CACHE.get(_COHORT_KEY)
    if cached is not None:
        # Sentinel: empty dict means "no item to surface".
        return cached if cached else None

    result: dict[str, Any] | None = None
    try:
        from datetime import UTC, datetime, timedelta

        from sibyl.db import get_db

        cutoff = datetime.now(UTC) - timedelta(days=90)
        with get_db().get_connection() as c, c.cursor() as cur:
            cur.execute(
                "SELECT run_id, run_at FROM festina_runs "
                "WHERE run_at <= %s ORDER BY run_at ASC LIMIT 1",
                (cutoff,),
            )
            oldest = cur.fetchone()
            if oldest:
                cur.execute("SELECT max(refit_at) FROM festina_source_stats")
                last_refit_row = cur.fetchone()
                last_refit = last_refit_row[0] if last_refit_row else None
                if last_refit is None or last_refit < oldest[1]:
                    result = {
                        "severity": "low",
                        "kind": "cohort",
                        "summary": (
                            f"festina cohort matured (run #{oldest[0]} from "
                            f"{oldest[1].date()}); backfill due"
                        ),
                        "action": "backfill",
                        "link": "festina",
                        "ts": oldest[1].isoformat(),
                    }
    except Exception as exc:  # noqa: BLE001
        import logging as _logging

        _logging.getLogger(__name__).warning("worklist: festina cohort read failed: %s", exc)
        # Don't cache on error — try again next call so a transient PG
        # hiccup doesn't suppress the cohort item for an hour.
        return None

    # Cache the result (empty dict = sentinel for "no item").
    _FESTINA_COHORT_CACHE.set(_COHORT_KEY, result if result is not None else {})
    return result


def _downsample(points: list[dict[str, Any]], max_n: int) -> list[dict[str, Any]]:
    """Stride-sample to at most ``max_n`` points, keeping first + last.

    LTTB would be prettier but adds a dependency; uniform stride is fine
    for a 200-point sparkline of an already-sparse equity series.
    """
    if len(points) <= max_n:
        return list(points)
    step = max(1, len(points) // (max_n - 1))
    out = points[::step]
    if out[-1] is not points[-1]:
        out.append(points[-1])
    return out


def _compute_drawdown(equities: list[float]) -> float:
    """Worst peak-to-trough drawdown as a positive fraction in [0, 1].

    Returns 0.0 for empty / single-point series. Operates on raw cents
    to avoid float-division precision loss across long series.

    Bounded by 1.0 (100%): a drawdown can never exceed a full peak-to-zero
    wipeout. The raw ``(peak - v) / peak`` only exceeds 1.0 when a paper
    book's ``equity_cents`` crossed BELOW zero (negative equity / margin
    debt) — e.g. a futures book that blew through its balance — in which
    case v < 0 makes the ratio > 1 and the risk page rendered an impossible
    ">100%" drawdown (observed -107.8% on the live "Drawdown by strategy"
    panel). Clamp here so the metric stays a valid percentage; the
    zero-crossing itself is not hidden — the equity-curve panel still plots
    the negative excursion and its (large, red) window delta.
    """
    if not equities:
        return 0.0
    peak = equities[0]
    worst = 0.0
    for v in equities:
        if v > peak:
            peak = v
        if peak > 0:
            dd = (peak - v) / peak
            if dd > worst:
                worst = dd
    return min(worst, 1.0)


def _compute_sortino(returns: list[float], periods_per_year: float = 252.0) -> float | None:
    """Annualised Sortino over a list of period returns.

    Thin wrapper over the shared ``return_stats.sortino_ratio`` (MEDIUM-2
    consolidation): standard target-downside-deviation form, annualized, with
    a 30-observation floor to avoid the small-N blow-up that made a 16-point
    series report Sortino=2008. Returns ``None`` (never inf) when undefined.
    """
    from sibyl.monitoring.return_stats import sortino_ratio

    return sortino_ratio(returns, periods_per_year=periods_per_year, min_obs=30)


def _risk_series_entry_from_points(
    strategy_name: str,
    points: list[dict[str, Any]],
    cutoff: datetime,
    mtime: float | None,
    now_epoch: float,
    *,
    writer_stopped: Callable[[float], bool],
) -> dict[str, Any] | None:
    """Window a ``[{ts, equity_cents}]`` series to ≥ ``cutoff`` and build one
    risk-page strategy entry (equity, drawdown, Sortino, downsampled points).

    Returns ``None`` when no in-window points survive so the caller drops the
    strategy. Shared by the paper-state loop and the equities-value-ledger loop
    in ``_compute_risk_series`` so both emit a byte-identical entry shape.

    ``dd_pct`` / ``window_max_dd_pct`` is the window's WORST drawdown: history, never
    the book's state (K1, risk-01: a 21-second mid-sweep dip read as BREACH).
    ``current_dd`` (a fraction) / ``current_dd_pct`` is where the book stands NOW:
    its last point against the window's peak.
    """
    windowed = _window_points(points, cutoff)
    if not windowed:
        return None
    from sibyl.monitoring.pnl_history import window_coverage

    # R1: what the window actually covers. A tracker keeps 10,000 samples (~6.9 d),
    # so a "30d" window over its history is usually only ~6.9 d of it; a book whose
    # writer stopped covers none of it (fold-1: its data ends before now).
    coverage = window_coverage(
        points, now_epoch - cutoff.timestamp(), now_epoch, writer_stopped=writer_stopped
    )

    equities = [float(p["equity_cents"]) for p in windowed]
    # Period returns for Sortino — equity_cents → fractional change vs the
    # prior sample. Skips zero-base anomalies.
    returns: list[float] = []
    for prev, curr in zip(equities, equities[1:]):
        if prev > 0:
            returns.append((curr - prev) / prev)
    sortino = _compute_sortino(returns)
    dd = _compute_drawdown(equities)
    peak = max(equities)
    current = (peak - equities[-1]) / peak if peak > 0 else 0.0
    return {
        "strategy": strategy_name,
        "equity_cents": int(equities[-1]),
        "first_equity_cents": int(equities[0]),
        "delta_cents": int(equities[-1] - equities[0]),
        "dd_pct": round(dd * 100.0, 2),
        "window_max_dd_pct": round(dd * 100.0, 2),
        "current_dd": current,
        "current_dd_pct": round(current * 100.0, 2),
        # A ratio NAMED for the window is null when the history cannot cover it (R1).
        "sortino_30d": (round(sortino, 3) if sortino is not None and coverage["covered"] else None),
        "coverage": coverage,
        "n_points": len(windowed),
        # Age of this strategy's source file (s); lets the page grey out
        # individual stale books rather than trusting a global as_of.
        "state_age_s": (round(now_epoch - mtime, 1) if mtime is not None else None),
        "points": _downsample(windowed, max_n=200),
    }


def _window_points(points: list[dict[str, Any]], cutoff: datetime) -> list[dict[str, Any]]:
    """The ``[{ts, equity_cents}]`` samples at or after ``cutoff`` (UTC ISO ``ts``)."""
    windowed: list[dict[str, Any]] = []
    for h in points:
        if not isinstance(h, dict):
            continue
        ts = h.get("ts") or h.get("timestamp")
        eq = h.get("equity_cents")
        if not isinstance(ts, str) or not isinstance(eq, (int, float)):
            continue
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=UTC)
        if t < cutoff:
            continue
        windowed.append({"ts": t.isoformat(), "equity_cents": int(eq)})
    return windowed


#: Envelope verdicts that ASSESSED the book (K1 fold): every other verdict leaves it
#: unassessed, and the hero never reads "all within" over an unassessed book.
_ASSESSED = frozenset({"breach", "warn", "ok"})


def _envelope(
    current: float | None,
    limit: float | None,
    triggered: bool | None,
    *,
    limit_known: bool = True,
) -> str:
    """One book's risk-envelope verdict (K1), from its CURRENT state only.

    ``breach``: its own kill switch is latched, or its current drawdown is at or past
    its configured limit; ``warn``: at or past half the limit; ``ok`` below that.
    ``unassessed``: its risk engine has a limit the dashboard cannot read
    (``limit_known`` False: ``books.dd_limit``'s unassessed sources);
    ``no-data``: no current drawdown (no state, or no samples and no kill-switch
    basis); ``no-limit``: no risk engine holds a limit (the script books).
    """
    if triggered:
        return "breach"
    if not limit_known:
        return "unassessed"
    if current is None:
        return "no-data"
    if limit is None:
        return "no-limit"
    if current >= limit:
        return "breach"
    if current >= limit / 2:
        return "warn"
    return "ok"


def _weekday_writer_stale(mtime: float, now_dt: datetime) -> bool:
    """:func:`sibyl.monitoring.books.weekday_writer_stale` (moved there in R1 fold-1, so
    the windowed metrics share the risk envelope's rule)."""
    from sibyl.monitoring.books import weekday_writer_stale

    return weekday_writer_stale(mtime, now_dt)


def _asof_aggregate(series: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """One venue's aggregate equity and underwater curve (K2).

    A forward-fill as-of join: at each sample time every book counts at its LAST
    known equity, so books sampled at offset timestamps never drop in and out of the
    sum (the old chart summed exact timestamps and reached -108%). A book enters the
    sum at its first sample.
    """
    events: list[tuple[datetime, int, int]] = []
    for i, points in enumerate(series):
        for p in points:
            events.append((datetime.fromisoformat(p["ts"]), i, int(p["equity_cents"])))
    events.sort(key=lambda e: (e[0], e[1]))
    last: dict[int, int] = {}
    out: list[dict[str, Any]] = []
    peak = 0
    j = 0
    while j < len(events):
        t = events[j][0]
        while j < len(events) and events[j][0] == t:
            last[events[j][1]] = events[j][2]
            j += 1
        total = sum(last.values())
        peak = max(peak, total)
        # Bounded at -100%, as _compute_drawdown is: only negative equity goes past it.
        dd = max((total - peak) / peak, -1.0) if peak > 0 else 0.0
        out.append({"ts": t.isoformat(), "equity_cents": total, "dd": dd})
    return out


def _downsample_keep_deepest(points: list[dict[str, Any]], max_n: int) -> list[dict[str, Any]]:
    """:func:`_downsample`, but the deepest drawdown point always survives, so the
    chart never hides its own worst dip."""
    out = _downsample(points, max_n)
    if not points:
        return out
    deepest = min(points, key=lambda p: p["dd"])
    if not any(p is deepest for p in out):
        out.append(deepest)
        out.sort(key=lambda p: p["ts"])
    return out


def _book_series_points(book: Any, raw: dict[str, Any]) -> list[dict[str, Any]]:
    """One book's ``[{ts, equity_cents}]`` series, by the book's parser (B1)."""
    from sibyl.monitoring.books import LEDGER, OCAML

    if book.parser == LEDGER:
        # nav_history rows are {date, ts, nav, cash, n_holdings}; nav is dollars.
        # Fall back to ``date`` for older rows that predate the ``ts`` field.
        nav_history = raw.get("nav_history") or []
        if not isinstance(nav_history, list):
            return []
        return [
            {"ts": h.get("ts") or h.get("date"), "equity_cents": round(float(h["nav"]) * 100)}
            for h in nav_history
            if isinstance(h, dict) and isinstance(h.get("nav"), (int, float))
        ]
    if book.parser == OCAML:
        tracker = raw.get("pnl_tracker_state") or {}
        history = tracker.get("pnl_history") if isinstance(tracker, dict) else None
    else:
        history = raw.get("pnl_history")
    return history if isinstance(history, list) else []


def _compute_risk_series(
    project_root: Path, *, days: int = 30, now: datetime | None = None
) -> dict[str, Any]:
    """Build the risk-page series payload from the book table (B1).

    One entry per live book of both venues (``books.enumerate_books``), never a
    filename glob: the old ``paper_*_state.json`` glob missed weather_v2, DX and v8c
    and named the value ledgers by their filename. A book that cannot be plotted is
    listed in ``absent`` with its reason (no checkpoint configured, state file
    missing, unreadable, no samples in the window): never silently dropped. 30s TTL
    cache so repeated polls don't re-read every book.

    K1: every book, plotted or absent, carries its risk ``envelope``
    (:func:`_envelope`): its CURRENT drawdown against the limit its own config
    declares (``books.dd_limit``), and its own kill switch's latch. The current
    drawdown is on the kill switch's OWN basis when the checkpoint carries one
    (``books.kill_switch_basis``: its peak, which a paper re-arm moves to current
    equity), else against the window's peak, labelled as such (``dd_basis``). The
    summary's ``envelope_status`` answers the hero's question, and reads ``ok`` only
    when every book with a risk engine was assessed (``partial`` otherwise, with the
    ``unassessed`` books and why); ``worst_dd_pct`` stays the window's worst drawdown,
    as history. The copy trader's daily-loss cutout is reported as such
    (``cutouts``), never as a breach.
    K2: ``aggregate`` is the forward-fill as-of underwater curve per venue (paper and
    broker-paper never summed), and ``summary.stale_books`` judges each book's state
    age against its own write cadence (``books.STALE_AFTER_S``; a once-a-session
    writer by the NYSE calendar), never the oldest file.
    """
    from sibyl.monitoring.books import (
        BROKER_PAPER,
        DAILY_LOSS_CUTOUT_LABEL,
        LATCH_STATE,
        LEDGER,
        NO_CHECKPOINT,
        NO_STATE_FILE,
        PAPER,
        STALE_AFTER_S,
        UNASSESSED_PREFIX,
        WEEKDAY_DAILY,
        LatchUnreadable,
        book_latch,
        daily_loss_cutout,
        dd_limit,
        enumerate_books,
        kill_switch_basis,
        own_latch,
        writer_stopped,
    )

    def _own_latch(book: Any, state_latch: bool | None) -> bool | None:
        """``own_latch``, unknown (None) where a ledger's checkpoint exists but cannot be
        read (#2589): the series claims no latch it could not read, and one book's
        checkpoint never takes the series down. The halt readers (C4, halts/active)
        read ``read_paper_states``, whose row for that book is unreadable."""
        try:
            return own_latch(book, data_root, state_latch)
        except LatchUnreadable:
            return None

    cache_key = (str(project_root.resolve()), days)
    cached = _RISK_SERIES_CACHE.get(cache_key)
    if cached is not None:
        return cached

    now_dt = now or datetime.now(UTC)
    cutoff = now_dt - timedelta(days=days)
    now_epoch = now_dt.timestamp()
    data_root = project_root / "data"
    window_basis = f"vs {days}d window peak"
    strategies_out: list[dict[str, Any]] = []
    absent: list[dict[str, Any]] = []
    stale_books: list[dict[str, Any]] = []
    cutouts: list[dict[str, Any]] = []
    risk_engine: dict[str, bool] = {}
    venue_series: dict[str, list[list[dict[str, Any]]]] = {PAPER: [], BROKER_PAPER: []}
    # Track each contributing state file's mtime so `as_of` reflects the data's
    # actual freshness (the OLDEST file) rather than wall-clock now — H7: the
    # risk page previously stamped `now` regardless of how stale the inputs were.
    mtimes: list[float] = []

    for book in enumerate_books():
        risk_engine[book.key] = book.risk_engine
        limit, limit_source = dd_limit(book, project_root)
        limit_known = not limit_source.startswith(UNASSESSED_PREFIX)
        ident = {
            "strategy": book.key,
            "label": book.label,
            "venue": book.venue,
            "challenger": book.challenger,
            "cadence": book.cadence,
            "limit_dd_pct": round(limit * 100.0, 2) if limit is not None else None,
            "limit_source": limit_source,
            # The limit's basis (fold-2 SHOULD): the book's --config file only; the
            # trader's load_config cascade (B1's DQ resolver) is not read for it.
            "limit_basis": "per its --config only (the load_config cascade is not read)"
            if limit is not None
            else None,
        }

        def _absent(
            reason: str,
            triggered: bool | None,
            *,
            ks_dd: float | None = None,
            cutout: bool | None = None,
            ident: dict[str, Any] = ident,
            limit: float | None = limit,
            limit_known: bool = limit_known,
        ) -> None:
            row = {
                **ident,
                # A latched book whose state is missing is still latched (K1 fold).
                "reason": f"latched ({reason})" if triggered else reason,
                "kill_switch_triggered": triggered,
                "daily_loss_cutout": cutout,
                "envelope": _envelope(ks_dd, limit, triggered, limit_known=limit_known),
            }
            if ks_dd is not None:
                row.update(
                    current_dd=ks_dd,
                    current_dd_pct=round(ks_dd * 100.0, 2),
                    dd_basis="kill_switch_peak",
                    dd_basis_label="vs its kill switch's peak",
                )
            absent.append(row)

        state_path = book.path(project_root)
        if state_path is None:
            _absent(NO_CHECKPOINT, _own_latch(book, None))
            continue
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _absent(NO_STATE_FILE, _own_latch(book, None))
            continue
        except (OSError, json.JSONDecodeError):
            _absent("state file unreadable", _own_latch(book, None))
            continue
        if not isinstance(raw, dict):
            _absent("state file unreadable", _own_latch(book, None))
            continue
        try:
            mtime = state_path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime is not None and writer_stopped(book.cadence, mtime, now_dt):
            weekday = book.cadence == WEEKDAY_DAILY
            stale_books.append(
                {
                    "strategy": book.key,
                    "age_s": round(now_epoch - mtime, 1),
                    "allowed_s": None if weekday else STALE_AFTER_S[book.cadence],
                    "rule": (
                        "an NYSE session day passed with no write"
                        if weekday
                        else "no write within its cadence"
                    ),
                }
            )
        triggered = _own_latch(book, book_latch(book, raw))
        cutout = daily_loss_cutout(raw)
        if cutout:
            cutouts.append({"strategy": book.key, "label": DAILY_LOSS_CUTOUT_LABEL})
        # A value ledger's LiveTrader is headless: its kill switch's equity is not the
        # ledger's NAV, so a ledger has no kill-switch basis (books.own_latch).
        basis = (
            kill_switch_basis(raw) if book.parser != LEDGER and book.latch == LATCH_STATE else None
        )
        ks_dd = max(0.0, (basis[0] - basis[1]) / basis[0]) if basis else None
        points = _book_series_points(book, raw)

        def _stopped(last: float, cadence: str = book.cadence) -> bool:
            return writer_stopped(cadence, last, now_dt)

        entry = _risk_series_entry_from_points(
            book.key, points, cutoff, mtime, now_epoch, writer_stopped=_stopped
        )
        if entry is None:
            _absent(f"no samples in the {days}d window", triggered, ks_dd=ks_dd, cutout=cutout)
            continue
        entry.update({k: v for k, v in ident.items() if k != "strategy"})
        if basis is not None and ks_dd is not None:
            entry.update(
                current_dd=ks_dd,
                current_dd_pct=round(ks_dd * 100.0, 2),
                dd_basis="kill_switch_peak",
                dd_basis_label="vs its kill switch's peak",
                ks_peak_equity_cents=basis[0],
            )
        else:
            entry.update(dd_basis="window_peak", dd_basis_label=window_basis)
        entry["kill_switch_triggered"] = triggered
        entry["daily_loss_cutout"] = cutout
        entry["envelope"] = _envelope(
            entry["current_dd"], limit, triggered, limit_known=limit_known
        )
        venue_series[book.venue].append(_window_points(points, cutoff))
        if mtime is not None:
            mtimes.append(mtime)
        strategies_out.append(entry)

    # Sort biggest book first so the chart shows meaningful series.
    strategies_out.sort(key=lambda s: s["equity_cents"], reverse=True)

    total_equity = sum(s["equity_cents"] for s in strategies_out)
    # Paper and broker-paper are never one number without their split (B1).
    by_venue: dict[str, int] = {}
    for s in strategies_out:
        by_venue[s["venue"]] = by_venue.get(s["venue"], 0) + s["equity_cents"]
    worst_dd = max((s["dd_pct"] for s in strategies_out), default=0.0)
    worst_current = max((s["current_dd_pct"] for s in strategies_out), default=0.0)
    best_sortino_vals = [s["sortino_30d"] for s in strategies_out if s["sortino_30d"] is not None]
    best_sortino = max(best_sortino_vals) if best_sortino_vals else None

    rows = strategies_out + absent
    verdicts = {r["strategy"]: r["envelope"] for r in rows}
    breaching = sorted(k for k, v in verdicts.items() if v == "breach")
    warning = sorted(k for k, v in verdicts.items() if v == "warn")
    n_assessed = sum(1 for v in verdicts.values() if v in _ASSESSED)
    # Unassessed: a book whose risk engine holds a limit and whose envelope was not
    # judged (no data, or a limit the dashboard cannot read). The script books have
    # no limit to judge: listed as no-limit, never as unassessed.
    unassessed = sorted(
        (
            {
                "strategy": r["strategy"],
                "envelope": r["envelope"],
                "reason": r["limit_source"].removeprefix(UNASSESSED_PREFIX)
                if r["envelope"] == "unassessed"
                else r.get("reason") or "no current drawdown",
            }
            for r in rows
            if r["envelope"] not in _ASSESSED and risk_engine.get(r["strategy"], True)
        ),
        key=lambda u: u["strategy"],
    )
    if breaching:
        envelope_status = "breach"
    elif warning:
        envelope_status = "warn"
    elif n_assessed and not unassessed:
        envelope_status = "ok"
    elif n_assessed:
        envelope_status = "partial"
    else:
        envelope_status = "no-data"
    stale_books.sort(key=lambda x: x["age_s"], reverse=True)

    # as_of = the OLDEST contributing file's mtime (the page is only as fresh as
    # its stalest input); data_age_s lets the front-end render an "as of <age>"
    # staleness badge. Falls back to now when no files contributed. Staleness is
    # JUDGED per book (summary.stale_books, K2): a once-a-weekday ledger is old by
    # design.
    oldest_mtime = min(mtimes) if mtimes else now_epoch
    payload = {
        "window_days": days,
        "as_of": datetime.fromtimestamp(oldest_mtime, UTC).isoformat(timespec="seconds"),
        "data_age_s": round(now_epoch - oldest_mtime, 1),
        "strategies": strategies_out,
        # Live books with no plottable series, each with its reason (B1).
        "absent": absent,
        # The underwater curves, one per venue, never summed together (K2).
        "aggregate": {
            venue: _downsample_keep_deepest(_asof_aggregate(series), max_n=400)
            for venue, series in venue_series.items()
        },
        "summary": {
            "n_strategies": len(strategies_out),
            "total_equity_cents": total_equity,
            "total_equity_cents_by_venue": by_venue,
            # The challenger books' share of that total (v8c: a running paper book).
            "total_equity_cents_challenger": sum(
                s["equity_cents"] for s in strategies_out if s.get("challenger")
            ),
            # History: the window's worst drawdown. Never the hero's verdict (K1).
            "worst_dd_pct": worst_dd,
            "worst_current_dd_pct": worst_current,
            "envelope_status": envelope_status,
            "breaching": breaching,
            "warning": warning,
            # "N of M assessed" (K1 fold): M is every live book.
            # M counts the books a limit can assess: the script books (no risk engine)
            # can never be assessed, so they are listed in no_limit, not in M (fold-2).
            "n_books": sum(1 for k in verdicts if risk_engine.get(k, True)),
            "n_assessed": n_assessed,
            "unassessed": unassessed,
            "no_limit": sorted(k for k, v in verdicts.items() if v == "no-limit"),
            "cutouts": cutouts,
            "stale_books": stale_books,
            "best_sortino_30d": round(best_sortino, 3) if best_sortino is not None else None,
        },
    }
    _RISK_SERIES_CACHE.set(cache_key, payload)
    return payload


async def _read_cicd_payload(project_root: Path | None = None) -> dict[str, Any]:
    """Bundle recent workflow runs + runner pool + log tail into one dict.

    All sub-reads tolerate failure independently — a missing runner
    directory or a `gh` CLI without auth still produces a populated
    response with the fields it could fetch. Cached for 30s so
    repeated polls don't spawn a dozen subprocesses per page load.

    2026-05-20 redesign: extends the payload with the missing GitHub
    Actions vocabulary (run number, attempt, duration, actor) and
    folds in per-runner pool health from ``data/runner_health.json``
    so the page can render an 8-cell runner grid instead of the
    legacy single hardcoded systemd tile. Also computes per-workflow
    sparkline + p95 duration server-side from a 100-run window.
    """
    cached = _CICD_CACHE.get("v1")
    if cached is not None:
        return cached

    import asyncio as _asyncio

    payload: dict[str, Any] = {
        "recent_runs": [],
        "runner_pool": {"runners": [], "active_count": 0, "total": 0},
        "workflow_stats": [],
        "log_tail": [],
        "errors": [],
    }

    # 1. Recent workflow runs via the gh CLI — works offline-from-Grafana
    # because gh stores its own token. Never blocks the loop > 5s.
    # Pull 100 runs (server-side for sparklines/p95); frontend slices
    # to the most-recent 20 for the table.
    #
    # 2026-05-20 fix: `--repo sibyl-o/sibyl` is explicit so the call works
    # regardless of the dashboard process's cwd (without it, gh's
    # repo-detection walks .git/ from cwd and errors if it lands at a
    # filesystem boundary). `attempt` removed from --json fields —
    # added in gh 2.50, but gmk has 2.46 (Debian stable) and any
    # unrecognized field errors out the whole call (rc=1).
    fields = (
        "status,conclusion,name,displayTitle,databaseId,createdAt,"
        "updatedAt,startedAt,headBranch,event,headSha,number,workflowName,"
        "workflowDatabaseId"
    )
    try:
        proc = await _asyncio.create_subprocess_exec(
            "gh",
            "run",
            "list",
            "--repo",
            "sibyl-o/sibyl",
            "--limit",
            "100",
            "--json",
            fields,
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await _asyncio.wait_for(proc.communicate(), timeout=8.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            payload["errors"].append("gh run list: timeout")
        else:
            if proc.returncode == 0:
                try:
                    payload["recent_runs"] = json.loads(out_b.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    payload["errors"].append(f"gh run list: bad JSON ({exc})")
            else:
                # Trim the "Available fields:" dump that gh emits on
                # field errors — it's 200+ chars of noise that wraps to
                # three lines in the widget body. Keep the first
                # sentence and a single-line excerpt.
                raw = err_b.decode("utf-8", errors="replace").strip()
                first = raw.split("\n", 1)[0][:160]
                payload["errors"].append(f"gh run list: rc={proc.returncode}: {first}")
    except FileNotFoundError:
        payload["errors"].append("gh CLI not installed")
    except Exception as exc:  # noqa: BLE001
        payload["errors"].append(f"gh run list: {type(exc).__name__}")
    # Every error so far is the run list's own: without it, "is main green?" is unknown.
    list_error: str | None = payload["errors"][-1] if payload["errors"] else None

    # 1b. Actor lookup — `gh run list --json` does NOT return the
    # triggering user (a known gap). Fetch from the REST endpoint and
    # join by databaseId. Best-effort: if gh is rate-limited or the
    # token lacks repo scope, just skip — the table column degrades
    # to "—" rather than 500.
    if payload["recent_runs"]:
        try:
            proc = await _asyncio.create_subprocess_exec(
                "gh",
                "api",
                "repos/sibyl-o/sibyl/actions/runs?per_page=100",
                "--jq",
                "[.workflow_runs[] | {id: .id, actor: .actor.login, "
                "runner_name: .runner_name, runner_group_name: .runner_group_name}]",
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.DEVNULL,
            )
            try:
                out_b, _ = await _asyncio.wait_for(proc.communicate(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
            else:
                if proc.returncode == 0 and out_b.strip():
                    try:
                        actor_rows = json.loads(out_b.decode("utf-8"))
                        actor_by_id = {row["id"]: row for row in actor_rows if "id" in row}
                        for run in payload["recent_runs"]:
                            row = actor_by_id.get(run.get("databaseId"))
                            if row:
                                run["actor"] = row.get("actor")
                                run["runner_name"] = row.get("runner_name")
                                run["runner_group_name"] = row.get("runner_group_name")
                    except (json.JSONDecodeError, KeyError):
                        payload["errors"].append("gh api actor join: bad JSON")
        except FileNotFoundError:
            pass  # gh missing already reported above
        except Exception as exc:  # noqa: BLE001
            payload["errors"].append(f"gh api actor: {type(exc).__name__}")

    # 1c. Compute durationMs server-side from startedAt/updatedAt so
    # the frontend doesn't have to redo date math. In-flight runs
    # (no updatedAt yet) get "running" duration = now - startedAt.
    import time as _time

    now_epoch = _time.time()
    for r in payload["recent_runs"]:
        started = _parse_iso(r.get("startedAt")) or _parse_iso(r.get("createdAt"))
        ended = _parse_iso(r.get("updatedAt"))
        if started is None:
            r["durationMs"] = None
        elif r.get("status") in ("in_progress", "queued"):
            r["durationMs"] = int((now_epoch - started) * 1000)
            r["durationLive"] = True
        elif ended is not None and ended >= started:
            r["durationMs"] = int((ended - started) * 1000)
        else:
            r["durationMs"] = None

    # 1d. C1 (#2514): the ONE classifier. Tag every run, then decide "is main
    # green?" once. The hero, the topbar dot and every panel read these instead
    # of choosing runs their own way (a scheduled job or a skipped dispatcher
    # echo is not main CI).
    for r in payload["recent_runs"]:
        r.update(_classify_cicd_run(r))
    payload["ci_main"] = _compute_ci_main_verdict(payload["recent_runs"], list_error)

    # 2. Runner pool — read the JSON written by ``runner_liveness.sh``
    # (sibyl-runner-liveness.timer @5min). Same source as
    # /api/portal/runners — folded here so the dashboard makes ONE
    # request per page load. Falls back to empty pool if the file is
    # missing or stale (e.g. mac dev box, fresh gmk install).
    if project_root is not None:
        try:
            health_path = project_root / "data" / "runner_health.json"
            if health_path.is_file():
                pool = json.loads(health_path.read_text())
                if isinstance(pool, dict):
                    payload["runner_pool"] = pool
        except (OSError, json.JSONDecodeError) as exc:
            payload["errors"].append(f"runner_health.json: {type(exc).__name__}")

    # 3. Workflow stats — group last-100 runs by workflowName, build a
    # 10-conclusion sparkline + p95 duration + 24h success rate per
    # workflow. Frontend renders these as unicode block sparklines
    # next to the runner grid; the cached payload survives 30s so
    # the rollup math runs at most twice a minute.
    runs_for_stats: list[dict[str, Any]] = payload["recent_runs"]
    if runs_for_stats:
        day_cutoff = now_epoch - 24 * 3600
        by_wf: dict[str, list[dict[str, Any]]] = {}
        for r in runs_for_stats:
            wf = r.get("workflowName") or r.get("name") or "(unknown)"
            by_wf.setdefault(wf, []).append(r)
        stats_out: list[dict[str, Any]] = []
        for wf, runs in by_wf.items():
            # Newest-first ordering matches gh's default — keep as-is
            # so the sparkline reads "most-recent on the right" when
            # the frontend reverses it.
            recent10 = runs[:10]
            completed_durations = [
                r["durationMs"]
                for r in runs
                if r.get("durationMs") is not None and not r.get("durationLive")
            ]
            last24 = [r for r in runs if (_parse_iso(r.get("createdAt")) or 0) >= day_cutoff]
            ok24 = sum(1 for r in last24 if r.get("conclusion") == "success")
            stats_out.append(
                {
                    "name": wf,
                    "recent_conclusions": [r.get("conclusion") for r in recent10],
                    "recent_durations_ms": [r.get("durationMs") for r in recent10],
                    "duration_p95_ms": _p95(completed_durations),
                    "runs_24h": len(last24),
                    "success_24h": ok24,
                    # Real failures only. `cancelled` is almost always a
                    # concurrency auto-cancel (a newer push superseded the run) —
                    # working-as-designed, NOT a failure. Counting it as fail made
                    # the dashboard read ~65% (11/17) when the true failure rate
                    # was a few percent. Surface cancellations separately. The
                    # failing set is the verdict's own (_CICD_FAIL, C1 #2514).
                    "fail_24h": sum(1 for r in last24 if r.get("conclusion") in _CICD_FAIL),
                    "cancelled_24h": sum(1 for r in last24 if r.get("conclusion") == "cancelled"),
                }
            )
        # Sort by 24h activity desc so the busiest workflows lead.
        stats_out.sort(key=lambda s: (-s["runs_24h"], s["name"]))
        payload["workflow_stats"] = stats_out

    # 3b. Tier-1 audit rollups (2026-05-21): hourly heatmap buckets,
    # dispatcher-vs-real fails split, compute-hours estimate. All three
    # are pure derivations from the runs list we already have — no extra
    # gh calls. Server-side compute keeps the frontend a thin renderer
    # and lets the unit-test surface be a deterministic integer compare.
    if runs_for_stats:
        payload["hourly_buckets"] = _compute_hourly_buckets(runs_for_stats, now_epoch)
        payload["dispatcher_split"] = _compute_dispatcher_split(runs_for_stats, now_epoch)
        payload["cost_estimate"] = _compute_cost_estimate(runs_for_stats)

    # 3c. Queue-wait sampling — the saturation signal we surfaced during
    # the 2026-05-20 investigation. Job-level queue (started_at -
    # created_at) is the actual indicator that the 7-runner pool is
    # CPU-bound; run-level queue is always ~0 because gh dispatches the
    # workflow trigger instantly. We sample up to 5 most-recent COMPLETED
    # runs, fetch their jobs in parallel via gh api, and aggregate.
    # Bounded to 5 to keep the worst-case wall-time additive to the
    # cached payload under 1.5s.
    completed = [
        r
        for r in runs_for_stats
        if r.get("conclusion") in ("success", "failure", "cancelled", "timed_out")
    ][:5]
    if completed:
        sample_ids = [int(r["databaseId"]) for r in completed if r.get("databaseId")]
        if sample_ids:
            queue_stats = await _sample_job_queue_waits(sample_ids)
            if queue_stats:
                payload["queue_stats"] = queue_stats

    # 4. Log tail — newest Runner_*.log file, last 30 lines. The runner
    # rotates these per day so reading the most-recently-modified one
    # is the live tail. Note: with the 8-runner pool each runner has
    # its own _diag dir; this tails the *primary* runner's log only,
    # since the per-runner drill-down lives in the modal.
    try:
        runner_dir = Path("/home/sibyl/gh-runner/_diag")
        if runner_dir.is_dir():
            candidates = sorted(
                runner_dir.glob("Runner_*.log"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                newest = candidates[0]
                # Cap the disk read at 32 KB so a 200MB file doesn't
                # block the route. tail -30 worth.
                size = newest.stat().st_size
                read_from = max(0, size - 32_768)
                with newest.open("rb") as fh:
                    fh.seek(read_from)
                    text = fh.read().decode("utf-8", errors="replace")
                lines = [line for line in text.splitlines() if line.strip()]
                payload["log_tail"] = lines[-30:]
                payload["log_file"] = newest.name
    except Exception as exc:  # noqa: BLE001
        payload["errors"].append(f"log_tail: {type(exc).__name__}")

    _CICD_CACHE.set("v1", payload)
    return payload


async def _sample_job_queue_waits(run_ids: list[int]) -> dict[str, Any] | None:
    """Sample job-level queue wait across N most-recent completed runs.

    For each run id, fetches its jobs list via gh api in parallel
    (asyncio.gather), computes per-job ``started_at - created_at``,
    aggregates median / p95 / max across all jobs across all sampled
    runs. The saturation signal surfaced during the 2026-05-20
    investigation: run-level queue is always near zero (gh dispatches
    instantly), but job-level queue can be 5-10 min when CPU is saturated.

    Returns None on total failure so the caller drops the key entirely
    (frontend handles a missing payload as "no samples").
    """
    import asyncio as _asyncio

    async def _fetch_jobs(run_id: int) -> list[dict[str, Any]]:
        try:
            proc = await _asyncio.create_subprocess_exec(
                "gh",
                "api",
                f"repos/sibyl-o/sibyl/actions/runs/{run_id}/jobs?per_page=100",
                "--jq",
                "[.jobs[] | {id, created_at, started_at}]",
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.DEVNULL,
            )
            try:
                out_b, _ = await _asyncio.wait_for(proc.communicate(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return []
            if proc.returncode != 0:
                return []
            try:
                parsed: list[dict[str, Any]] = json.loads(out_b.decode("utf-8"))
                return parsed
            except json.JSONDecodeError:
                return []
        except FileNotFoundError:
            return []
        except Exception:  # noqa: BLE001
            return []

    # Parallel fetch — ~5 gh api calls in flight together; cumulative
    # wall-time bounded by the slowest, typically <1s.
    jobs_per_run = await _asyncio.gather(*(_fetch_jobs(rid) for rid in run_ids))

    waits_s: list[float] = []
    oldest_created: float | None = None
    for jobs in jobs_per_run:
        for job in jobs:
            created = _parse_iso(job.get("created_at"))
            started = _parse_iso(job.get("started_at"))
            if created is None or started is None:
                continue
            if started < created:
                continue
            waits_s.append(started - created)
            if oldest_created is None or created < oldest_created:
                oldest_created = created

    if not waits_s:
        return None

    waits_sorted = sorted(waits_s)
    return {
        "median_s": waits_sorted[len(waits_sorted) // 2],
        "p95_s": _p95(waits_s),
        "max_s": waits_sorted[-1],
        "sampled_runs": len(run_ids),
        "sampled_jobs": len(waits_s),
        "oldest_sampled_at": oldest_created,
    }


_PRS_GH_REPO = "sibyl-o/sibyl"
# A check state that counts as passing, for the rollup and for a required check alike.
_PASSING_CHECK_STATES = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
# Every other state GitHub reports (CheckConclusionState, CheckStatusState, StatusState)
# is failing or in flight, so none falls through to "mixed". ACTION_REQUIRED, STALE and
# STARTUP_FAILURE block a merge like FAILURE does.
_FAILING_CHECK_STATES = frozenset(
    {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE"}
)
_PENDING_CHECK_STATES = frozenset(
    {"PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING", "REQUESTED"}
)
# mergeStateStatus values GitHub merges. BEHIND merges too unless the base requires an
# up-to-date branch (``strict``); BLOCKED, DIRTY, DRAFT and UNKNOWN never do.
_MERGEABLE_STATES = frozenset({"clean", "unstable", "has_hooks"})
# The head commit of each LISTED PR, one ``prN:pullRequest(number:N)`` alias apiece.
# ``gh pr list --json commits`` cannot serve this: it asks for 100 commits x 100
# authors per PR, and GitHub refuses that at --limit 100 ("1,000,000 possible nodes
# ... exceeds the maximum limit of 500,000", 2026-10-09). Nor can an unordered
# ``pullRequests(states:OPEN, first:100)``: it returns the OLDEST 100 while ``gh pr
# list --limit 100`` returns the newest 100 (both read live 10-09). ``commits(last: 1)``
# is the head commit (17 of 17 oids matched headRefOid that day).
_PR_HEAD_DATE_NODE = (
    "pr{n}:pullRequest(number:{n}){{number commits(last:1){{nodes{{commit{{committedDate}}}}}}}}"
)


class _GhReadError(Exception):
    """A gh read failed. ``reason`` is the operator-facing text we built: a label plus
    gh's first stderr line (at most 160 chars), the shape the /prs payload has always
    reported — never an arbitrary exception's ``str()``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _prs_gh_json(argv: list[str], label: str, *, timeout: float = 10.0) -> Any:
    """Run ``gh <argv>`` and return its stdout parsed as JSON; raise ``_GhReadError``."""
    import asyncio as _asyncio

    try:
        proc = await _asyncio.create_subprocess_exec(
            "gh",
            *argv,
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise _GhReadError("gh CLI not installed") from None
    try:
        out_b, err_b = await _asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise _GhReadError(f"{label}: timeout") from None
    if proc.returncode != 0:
        raw = err_b.decode("utf-8", errors="replace").strip()
        first = raw.split("\n", 1)[0][:160]
        raise _GhReadError(f"{label}: rc={proc.returncode}: {first}")
    try:
        return json.loads(out_b.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise _GhReadError(f"{label}: bad JSON ({exc})") from None


async def _load_required_checks() -> dict[str, Any]:
    """main's required status checks from branch protection: ``{contexts, strict}``.

    The body carries both ``contexts`` (names) and ``checks`` (``{context, app_id}``);
    the set is their union, sorted, matched by name only (app_id is not compared).
    ``strict`` (a branch must be up to date to merge) is None unless a boolean."""
    label = "gh api required_status_checks"
    data = await _prs_gh_json(
        ["api", f"repos/{_PRS_GH_REPO}/branches/main/protection/required_status_checks"],
        label,
    )
    if not isinstance(data, dict):
        raise _GhReadError(f"{label}: unexpected shape")
    checks, contexts = data.get("checks"), data.get("contexts")
    if not isinstance(checks, list) and not isinstance(contexts, list):
        raise _GhReadError(f"{label}: no checks or contexts")
    names = {c.get("context") for c in (checks or []) if isinstance(c, dict)}
    if isinstance(contexts, list):
        names.update(contexts)
    strict = data.get("strict")
    return {
        "contexts": sorted(n for n in names if isinstance(n, str) and n),
        "strict": strict if isinstance(strict, bool) else None,
    }


async def _read_required_checks() -> dict[str, Any]:
    """``{known, contexts, strict, error}`` for main's required checks. Never raises: a
    set that cannot be read is reported unknown, so no PR is shown green against a guess.

    Call it only from ``_load_prs_payload`` (whose flight makes it single-flight)."""
    read = _REQUIRED_CHECKS_CACHE.get("main")
    if read is not None:
        return {"known": True, **read, "error": None}
    try:
        read = await _load_required_checks()
    except _GhReadError as exc:
        return {"known": False, "contexts": [], "strict": None, "error": exc.reason}
    except Exception as exc:  # noqa: BLE001
        return {
            "known": False,
            "contexts": [],
            "strict": None,
            "error": f"gh api required_status_checks: {type(exc).__name__}",
        }
    _REQUIRED_CHECKS_CACHE.set("main", read)
    return {"known": True, **read, "error": None}


async def _read_pr_head_dates(numbers: list[int]) -> dict[int, str]:
    """PR number -> its head commit's ``committedDate`` (raw ISO string), for exactly
    ``numbers`` (the listed PRs). A PR GitHub answers without a date is left out."""
    if not numbers:
        return {}  # nothing listed, nothing to ask (an empty selection is a GraphQL error)
    label = "gh api graphql (head commits)"
    owner, name = _PRS_GH_REPO.split("/")
    nodes = " ".join(_PR_HEAD_DATE_NODE.format(n=int(n)) for n in numbers)
    query = (
        "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){" + nodes + "}}"
    )
    data = await _prs_gh_json(
        [
            "api",
            "graphql",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-f",
            f"query={query}",
        ],
        label,
    )
    try:
        repo = data["data"]["repository"]
    except (KeyError, TypeError):
        raise _GhReadError(f"{label}: unexpected shape") from None
    if not isinstance(repo, dict):
        raise _GhReadError(f"{label}: unexpected shape")
    out: dict[int, str] = {}
    for node in repo.values():
        try:
            number = int(node["number"])
            date = node["commits"]["nodes"][-1]["commit"]["committedDate"]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if isinstance(date, str):
            out[number] = date
    return out


def _required_check_passed(states: list[str] | None) -> bool:
    """A required check is met only when present and every run of it passed."""
    return bool(states) and all(v in _PASSING_CHECK_STATES for v in states or [])


def _pr_ci_status(ci_rollup: str, unmet: list[str] | None) -> str:
    """The CI state the page shows. It is the rollup, except that a green rollup is only
    green when the required set is known (``unverified`` otherwise) and every required
    check is present and passing (``incomplete`` otherwise): prs-02, where 7 PRs read ✓
    while 3 required checks had never run on them."""
    if ci_rollup != "success":
        return ci_rollup
    if unmet is None:
        return "unverified"
    if unmet:
        return "incomplete"
    return "success"


def _prs_fleet_verdict(s: dict[str, Any]) -> str:
    """The /prs hero verdict, computed here so the page renders it and never re-derives it.

    Only a NON-DRAFT conflict or a NON-DRAFT red CI blocks the pipeline. A draft is not
    ready by definition (prs-V01: 4 of the 6 "conflicting" PRs were drafts). A merge
    state BLOCKED by branch protection, or UNKNOWN, is shown on the page, never a BREACH.
    """
    if s["open_count"] == 0:
        return "QUEUE EMPTY"
    if s["ci_red_ready"] > 0 or s["mergeable_blocked"] > 0:
        return "BREACH"
    return "FLEET CLEAR"


async def _read_prs_payload() -> dict[str, Any]:
    """Bundle open-PR fleet data for the /prs page (single-flight, 60 s TTL).

    Concurrent cold requests share ONE fetch (``_PRS_CACHE`` is a ``SingleFlightTTL``);
    the payload is shared and must not be mutated by a caller.
    """
    return await _PRS_CACHE.get_or_load("v1", _load_prs_payload)


async def _load_prs_payload() -> dict[str, Any]:
    """One uncached fetch of the PR fleet: three gh reads.

    * ``gh pr list --json …``: number, title, draft, head/base, author, status-check
      rollup, review decision, mergeable and merge state, +/- counts. Stacked-PR
      detection runs server-side as a pass over the result.
    * main's required status checks (``_read_required_checks``, cached 30 min), read
      alongside the list.
    * then the head-commit date of exactly the listed PRs (``_read_pr_head_dates``).

    The fleet model (DB-16 PRS):

    * **mergeable** (``mergeable_now``) follows GitHub's mergeStateStatus on a
      non-draft: CLEAN, UNSTABLE and HAS_HOOKS, and BEHIND when the base does not
      require an up-to-date branch. Never gh's ``mergeable``, which only means
      conflict-free and is MERGEABLE on a PR that branch protection BLOCKS (10-09: 11
      "mergeable" of 17, 4 CLEAN). Drafts are never mergeable, blocked or conflicting.
    * **CI green** (``ci_status``) needs every required check present and passing.
      Only main is protected (10-09), so a PR into any other base has none.
    * **stale** means the newer of the head commit's committedDate and the PR's
      createdAt is over 3 days old. ``updatedAt`` is never used: a label, comment or
      bot touch moves it (prs-03). A PR with no head date has unknown staleness (None).
    * the hero **verdict** is ``_prs_fleet_verdict``.

    A failed ``gh pr list`` returns the empty payload with verdict ``FETCH ERROR``,
    cached for the TTL like any other result.
    """
    import asyncio as _asyncio
    import time as _time

    payload: dict[str, Any] = {
        "prs": [],
        "summary": {
            "open_count": 0,
            "ci_green": 0,
            "ci_red": 0,
            "ci_pending": 0,
            "ci_incomplete": 0,
            "ci_unverified": 0,
            "ci_red_ready": 0,
            "mergeable_clean": 0,
            "mergeable_now": 0,
            "mergeable_blocked": 0,
            "blocked_by_protection": 0,
            "merge_state_unknown": 0,
            "stale_count": 0,
            "stale_unknown": 0,
            "drafts_count": 0,
            "verdict": "FETCH ERROR",
        },
        "required_checks": {"known": False, "contexts": [], "strict": None, "error": None},
        "head_dates_known": False,
        "errors": [],
    }

    fields = (
        "number,title,isDraft,state,headRefName,baseRefName,headRefOid,"
        "author,createdAt,updatedAt,additions,deletions,"
        "statusCheckRollup,reviewDecision,mergeable,mergeStateStatus,"
        "url"
    )
    listed, required = await _asyncio.gather(
        _prs_gh_json(
            [
                "pr",
                "list",
                "--repo",
                _PRS_GH_REPO,
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                fields,
            ],
            "gh pr list",
        ),
        _read_required_checks(),
        return_exceptions=True,
    )

    if isinstance(required, BaseException):  # _read_required_checks catches; belt and braces
        required = {
            "known": False,
            "contexts": [],
            "strict": None,
            "error": f"gh api required_status_checks: {type(required).__name__}",
        }
    payload["required_checks"] = required
    if required["error"]:
        payload["errors"].append(required["error"])

    if isinstance(listed, BaseException):
        payload["errors"].append(
            listed.reason
            if isinstance(listed, _GhReadError)
            else f"gh pr list: {type(listed).__name__}"
        )
        return payload
    if not isinstance(listed, list):
        payload["errors"].append("gh pr list: unexpected shape")
        return payload
    raw_prs: list[Any] = listed  # gh's JSON rows
    required_contexts: list[str] | None = required["contexts"] if required["known"] else None

    # Head dates for exactly the listed PRs, so the two reads can never cover different
    # PR sets (asked after the list, by number; never a page of its own).
    head_dates: dict[int, str] | None = None
    try:
        numbers = sorted({n for r in raw_prs if isinstance(n := r.get("number"), int)})
        head_dates = await _read_pr_head_dates(numbers)
    except _GhReadError as exc:
        payload["errors"].append(exc.reason)
    except Exception as exc:  # noqa: BLE001
        payload["errors"].append(f"gh api graphql (head commits): {type(exc).__name__}")
    payload["head_dates_known"] = head_dates is not None

    # Process each PR: compute CI rollup, review counts, parent_pr (stacked
    # detection — see below), and the structured row the frontend uses.
    now_epoch = _time.time()
    stale_cutoff = now_epoch - 3 * 86400  # 3 days

    # First pass: build a map from head_ref → pr_number so we can detect
    # stacked PRs in pass two (when one PR's base_ref points at another
    # PR's head_ref, the first is rebased onto the second).
    head_to_number: dict[str, int] = {}
    for r in raw_prs:
        head = r.get("headRefName")
        if head:
            head_to_number[head] = r.get("number")

    prs_out: list[dict[str, Any]] = []
    for r in raw_prs:
        # CI rollup: derive a single conclusion from the statusCheckRollup
        # array (the state sets above cover every value GitHub reports).
        checks = r.get("statusCheckRollup") or []
        check_count = len(checks)
        check_conclusions: list[str] = []
        states_by_name: dict[str, list[str]] = {}
        for c in checks:
            # Two shapes: CheckRun has `conclusion` (empty while it runs, when its
            # `status` says QUEUED/IN_PROGRESS); StatusContext has `state`.
            v = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
            if v:
                check_conclusions.append(v)
            check_name = c.get("name") or c.get("context")
            if check_name:
                states_by_name.setdefault(check_name, []).append(v)

        if not check_conclusions:
            ci_rollup = "none"
        elif any(v in _FAILING_CHECK_STATES for v in check_conclusions):
            ci_rollup = "failure"
        elif any(v in _PENDING_CHECK_STATES for v in check_conclusions):
            ci_rollup = "pending"
        elif all(v in _PASSING_CHECK_STATES for v in check_conclusions):
            ci_rollup = "success"
        else:
            ci_rollup = "mixed"

        # Protection is per branch and main is the only protected one (10-09: the
        # protected-branch list was main alone, 0 rulesets). A PR into any other base
        # has no required checks and no up-to-date rule; main's apply to main only.
        base_ref = r.get("baseRefName")
        on_main = base_ref == "main"
        unmet: list[str] | None = []
        if on_main:
            unmet = None
            if required_contexts is not None:
                unmet = [
                    n
                    for n in required_contexts
                    if not _required_check_passed(states_by_name.get(n))
                ]
        ci_status = _pr_ci_status(ci_rollup, unmet)

        # Per gh, mergeStateStatus is CLEAN, DIRTY, BLOCKED, BEHIND, UNSTABLE, HAS_HOOKS,
        # DRAFT or UNKNOWN. BEHIND merges only when the base's ``strict`` is known False.
        merge_state = (r.get("mergeStateStatus") or "UNKNOWN").lower()
        strict = required["strict"] if on_main else False
        mergeable_now = not r.get("isDraft") and (
            merge_state in _MERGEABLE_STATES or (merge_state == "behind" and strict is False)
        )

        # Stacked-PR detection (v1, explicit-base only): if this PR's base
        # ref is the head ref of ANOTHER open PR, they're stacked.
        parent_pr_number: int | None = None
        if base_ref and base_ref != "main" and base_ref in head_to_number:
            parent_pr_number = head_to_number[base_ref]

        updated_at = r.get("updatedAt") or r.get("createdAt")
        created_at = r.get("createdAt")
        head_committed_at: str | None = None
        last_activity_at: str | None = None
        is_stale: bool | None = None
        if head_dates is not None:
            head_committed_at = head_dates.get(r.get("number"))
            # Last activity is the newer of the head commit and the PR's opening, never
            # updatedAt (see the docstring). With no head date it is unknown: createdAt
            # alone never makes a PR stale.
            head_epoch = _parse_iso(head_committed_at)
            if head_epoch is not None:
                dated = [(head_epoch, head_committed_at)]
                if (created_epoch := _parse_iso(created_at)) is not None:
                    dated.append((created_epoch, created_at))
                activity_epoch, last_activity_at = max(dated)
                is_stale = activity_epoch < stale_cutoff

        prs_out.append(
            {
                "number": r.get("number"),
                "title": r.get("title"),
                "isDraft": bool(r.get("isDraft")),
                "headRefName": r.get("headRefName"),
                "baseRefName": base_ref,
                "headSha": r.get("headRefOid"),
                "author": (r.get("author") or {}).get("login"),
                "createdAt": created_at,
                "updatedAt": updated_at,
                "head_committed_at": head_committed_at,
                "last_activity_at": last_activity_at,
                "additions": r.get("additions") or 0,
                "deletions": r.get("deletions") or 0,
                "ci_rollup": ci_rollup,
                "ci_status": ci_status,
                "required_checks_unmet": unmet,
                "ci_check_count": check_count,
                "reviewDecision": r.get("reviewDecision") or "REVIEW_REQUIRED",
                "mergeable": r.get("mergeable") or "UNKNOWN",
                "merge_state": merge_state,
                "mergeable_now": mergeable_now,
                "parent_pr_number": parent_pr_number,
                "is_stale": is_stale,
                "url": r.get("url"),
            }
        )

    # Sort: in-flight CI / non-draft first, then mergeable-clean before
    # blocked, then by updatedAt desc. Operator scans top-down: things
    # they can ACT ON now, before stuff that's blocked or stale.
    def _sort_key(p: dict[str, Any]) -> tuple:
        return (
            1 if p["isDraft"] else 0,  # non-drafts first
            0 if p["ci_rollup"] == "failure" else 1 if p["ci_rollup"] == "pending" else 2,
            0 if p["merge_state"] == "clean" else 1,
            -(_parse_iso(p["updatedAt"]) or 0),
        )

    prs_out.sort(key=_sort_key)
    payload["prs"] = prs_out

    # Summary stat-strip rollups. The merge counts are over non-drafts only.
    ready = [p for p in prs_out if not p["isDraft"]]
    s = payload["summary"]
    s["open_count"] = len(prs_out)
    s["ci_green"] = sum(1 for p in prs_out if p["ci_status"] == "success")
    s["ci_red"] = sum(1 for p in prs_out if p["ci_rollup"] == "failure")
    s["ci_pending"] = sum(1 for p in prs_out if p["ci_status"] == "pending")
    s["ci_incomplete"] = sum(1 for p in prs_out if p["ci_status"] == "incomplete")
    s["ci_unverified"] = sum(1 for p in prs_out if p["ci_status"] == "unverified")
    s["ci_red_ready"] = sum(1 for p in ready if p["ci_rollup"] == "failure")
    s["mergeable_clean"] = sum(1 for p in ready if p["merge_state"] == "clean")
    s["mergeable_now"] = sum(1 for p in prs_out if p["mergeable_now"])  # non-draft by rule
    s["mergeable_blocked"] = sum(1 for p in ready if p["mergeable"] == "CONFLICTING")
    s["blocked_by_protection"] = sum(1 for p in ready if p["merge_state"] == "blocked")
    s["merge_state_unknown"] = sum(1 for p in ready if p["merge_state"] == "unknown")
    s["stale_count"] = sum(1 for p in prs_out if p["is_stale"]) if head_dates is not None else None
    s["stale_unknown"] = sum(1 for p in prs_out if p["is_stale"] is None)
    s["drafts_count"] = sum(1 for p in prs_out if p["isDraft"])
    s["verdict"] = _prs_fleet_verdict(s)
    return payload


async def _read_pr_detail(pr_number: int) -> dict[str, Any]:
    """Per-PR drill payload: full status-check matrix + review list +
    file-diff summary. Backs the click-to-drill modal on /prs.

    Cached 60s per pr_number.
    """
    cached = _PR_DETAIL_CACHE.get(pr_number)
    if cached is not None:
        return cached

    import asyncio as _asyncio

    detail: dict[str, Any] = {
        "number": pr_number,
        "title": None,
        "body_excerpt": None,
        "checks": [],
        "reviews": [],
        "files_changed": 0,
        "errors": [],
    }

    fields = (
        "number,title,body,headRefName,baseRefName,headRefOid,author,"
        "createdAt,updatedAt,additions,deletions,changedFiles,"
        "statusCheckRollup,latestReviews,reviewDecision,mergeable,"
        "mergeStateStatus,url,isDraft"
    )
    try:
        proc = await _asyncio.create_subprocess_exec(
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            "sibyl-o/sibyl",
            "--json",
            fields,
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await _asyncio.wait_for(proc.communicate(), timeout=8.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            detail["errors"].append("gh pr view: timeout")
            _PR_DETAIL_CACHE.set(pr_number, detail)
            return detail

        if proc.returncode != 0:
            raw = err_b.decode("utf-8", errors="replace").strip()
            first = raw.split("\n", 1)[0][:160]
            detail["errors"].append(f"gh pr view: rc={proc.returncode}: {first}")
            _PR_DETAIL_CACHE.set(pr_number, detail)
            return detail

        try:
            data = json.loads(out_b.decode("utf-8"))
        except json.JSONDecodeError as exc:
            detail["errors"].append(f"gh pr view: bad JSON ({exc})")
            _PR_DETAIL_CACHE.set(pr_number, detail)
            return detail

        body = data.get("body") or ""
        detail.update(
            {
                "title": data.get("title"),
                "body_excerpt": body.strip().split("\n", 1)[0][:300] if body else "",
                "isDraft": bool(data.get("isDraft")),
                "headRefName": data.get("headRefName"),
                "baseRefName": data.get("baseRefName"),
                "headSha": data.get("headRefOid"),
                "author": (data.get("author") or {}).get("login"),
                "createdAt": data.get("createdAt"),
                "updatedAt": data.get("updatedAt"),
                "additions": data.get("additions") or 0,
                "deletions": data.get("deletions") or 0,
                "files_changed": data.get("changedFiles") or 0,
                "reviewDecision": data.get("reviewDecision") or "REVIEW_REQUIRED",
                "mergeable": data.get("mergeable") or "UNKNOWN",
                "merge_state": (data.get("mergeStateStatus") or "UNKNOWN").lower(),
                "url": data.get("url"),
            }
        )
        # Per-check breakdown for the modal.
        detail["checks"] = [
            {
                "name": c.get("name") or c.get("context") or "?",
                "conclusion": (c.get("conclusion") or c.get("state") or "").lower(),
                "url": c.get("detailsUrl") or c.get("targetUrl"),
            }
            for c in (data.get("statusCheckRollup") or [])
        ]
        # Latest reviews — 3 most recent per author.
        detail["reviews"] = [
            {
                "author": (r.get("author") or {}).get("login"),
                "state": r.get("state"),
                "submitted_at": r.get("submittedAt"),
                "body_excerpt": (r.get("body") or "").strip().split("\n", 1)[0][:200],
            }
            for r in (data.get("latestReviews") or [])[:5]
        ]
    except FileNotFoundError:
        detail["errors"].append("gh CLI not installed")
    except Exception as exc:  # noqa: BLE001
        detail["errors"].append(f"gh pr view: {type(exc).__name__}")

    _PR_DETAIL_CACHE.set(pr_number, detail)
    return detail


async def _read_cicd_run_detail(run_id: int) -> dict[str, Any]:
    """Per-run drill-down: job tree + failed-step log excerpts.

    Backs the modal that opens when an operator clicks a row in the
    CI/CD page recent-runs table. Two gh subprocess calls (both
    cached 60s per ``run_id``):

      * ``gh run view <id> --json jobs,conclusion,...`` — job tree
        with per-job status/conclusion/runner.
      * ``gh run view <id> --log-failed`` — combined failed-step
        log; we capture the last 40 lines (or all if smaller) so
        the modal shows the *actual* error inline instead of forcing
        a click-through to github.com.

    Soft-fails the same way ``_read_cicd_payload`` does — partial
    payload + error strings — so the modal stays usable when one
    subprocess fails.
    """
    cached = _CICD_RUN_CACHE.get(run_id)
    if cached is not None:
        return cached

    import asyncio as _asyncio

    detail: dict[str, Any] = {
        "id": run_id,
        "name": None,
        "displayTitle": None,
        "conclusion": None,
        "status": None,
        "headBranch": None,
        "headSha": None,
        "jobs": [],
        "errors": [],
    }

    # 1. Job tree via `gh run view --json`. Same `--repo` + no-`attempt`
    # constraints as `_read_cicd_payload` (see comment there).
    try:
        proc = await _asyncio.create_subprocess_exec(
            "gh",
            "run",
            "view",
            str(run_id),
            "--repo",
            "sibyl-o/sibyl",
            "--json",
            "jobs,conclusion,status,headBranch,headSha,displayTitle,name,number,"
            "createdAt,updatedAt,startedAt,workflowName,event",
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await _asyncio.wait_for(proc.communicate(), timeout=8.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            detail["errors"].append("gh run view: timeout")
        else:
            if proc.returncode == 0:
                try:
                    data = json.loads(out_b.decode("utf-8"))
                    for k in (
                        "name",
                        "displayTitle",
                        "conclusion",
                        "status",
                        "headBranch",
                        "headSha",
                        "number",
                        "attempt",
                        "workflowName",
                        "event",
                    ):
                        detail[k] = data.get(k)
                    # Job durations derived the same way as run durations.
                    jobs_out: list[dict[str, Any]] = []
                    for job in data.get("jobs") or []:
                        started = _parse_iso(job.get("startedAt"))
                        ended = _parse_iso(job.get("completedAt"))
                        duration_ms = (
                            int((ended - started) * 1000)
                            if started is not None and ended is not None and ended >= started
                            else None
                        )
                        jobs_out.append(
                            {
                                "name": job.get("name"),
                                "status": job.get("status"),
                                "conclusion": job.get("conclusion"),
                                "startedAt": job.get("startedAt"),
                                "completedAt": job.get("completedAt"),
                                "duration_ms": duration_ms,
                                "url": job.get("url"),
                                "databaseId": job.get("databaseId"),
                                "steps": [
                                    {
                                        "name": s.get("name"),
                                        "status": s.get("status"),
                                        "conclusion": s.get("conclusion"),
                                        "number": s.get("number"),
                                    }
                                    for s in (job.get("steps") or [])
                                ],
                            }
                        )
                    detail["jobs"] = jobs_out
                except json.JSONDecodeError as exc:
                    detail["errors"].append(f"gh run view: bad JSON ({exc})")
            else:
                detail["errors"].append(
                    f"gh run view: rc={proc.returncode}: "
                    f"{err_b.decode('utf-8', errors='replace')[:200]}"
                )
    except FileNotFoundError:
        detail["errors"].append("gh CLI not installed")
    except Exception as exc:  # noqa: BLE001
        detail["errors"].append(f"gh run view: {type(exc).__name__}")

    # 2. Failed-step log excerpt — only fetched if at least one job
    # failed, since the call returns the full log and we don't want
    # to pay the bandwidth for green runs.
    has_failure = any(j.get("conclusion") == "failure" for j in detail["jobs"])
    if has_failure:
        try:
            proc = await _asyncio.create_subprocess_exec(
                "gh",
                "run",
                "view",
                str(run_id),
                "--repo",
                "sibyl-o/sibyl",
                "--log-failed",
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.DEVNULL,
            )
            try:
                out_b, _ = await _asyncio.wait_for(proc.communicate(), timeout=10.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                detail["errors"].append("gh run view --log-failed: timeout")
            else:
                if proc.returncode == 0 and out_b:
                    text = out_b.decode("utf-8", errors="replace")
                    lines = [line for line in text.splitlines() if line.strip()]
                    # gh's --log-failed prefixes each line with
                    # "job-name\tstep\t..."; keep the last 40 lines
                    # so the modal shows the tail-end stack/assertion
                    # without ballooning the payload.
                    detail["failed_log_tail"] = lines[-40:]
                    # Also surface a 2-line "excerpt" attached to each
                    # failed job for the inline-under-row case in the
                    # main table. Pattern: find the LAST occurrence of
                    # the job-name token + take the surrounding lines.
                    for job in detail["jobs"]:
                        if job.get("conclusion") != "failure":
                            continue
                        jn = (job.get("name") or "").lower()
                        if not jn:
                            continue
                        matches = [
                            ln for ln in lines if ln.lower().startswith(jn) or jn in ln.lower()
                        ]
                        # Prefer lines that look like an error (AssertionError,
                        # FAILED, Error:, Traceback, etc.) over plain steps.
                        err_pat = (
                            "AssertionError",
                            "FAILED",
                            "Error:",
                            "error:",
                            "Traceback",
                            "raise ",
                        )
                        err_lines = [ln for ln in matches if any(p in ln for p in err_pat)]
                        excerpt = (err_lines or matches)[-2:]
                        if excerpt:
                            # Strip the long "job-name\tstep\t" prefix gh
                            # injects so the inline view is readable.
                            job["failed_excerpt"] = [
                                ln.split("\t", 2)[-1] if "\t" in ln else ln for ln in excerpt
                            ]
        except FileNotFoundError:
            pass  # gh missing already reported above
        except Exception as exc:  # noqa: BLE001
            detail["errors"].append(f"gh log-failed: {type(exc).__name__}")

    _CICD_RUN_CACHE.set(run_id, detail)
    return detail


# ---------------------------------------------------------------------------
# Workspace storage — persistent named layouts (Phase F-UX-B "Launchpad-lite")
# ---------------------------------------------------------------------------
#
# Workspaces persist to the ``portal_workspaces`` Postgres table created by
# ``deploy/postgres/init_portal_workspaces.sql``. We use the shared
# ``sibyl.db`` pool so we don't add another connection budget. The functions
# below also gracefully fall back to a JSON file under
# ``data/portal/workspaces.json`` when Postgres is unavailable (offline dev,
# unit tests, fresh dev box) — same contract as model/research registries
# which switch on ``SIBYL_REGISTRY_BACKEND``.


def _workspace_fallback_path(project_root: Path) -> Path:
    return project_root / "data" / "portal" / "workspaces.json"


def _workspace_fallback_load(project_root: Path) -> dict[str, dict[str, Any]]:
    path = _workspace_fallback_path(project_root)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("portal_routes: workspace fallback read failed: %s", exc)
        return {}


def _workspace_fallback_save(
    project_root: Path,
    table: dict[str, dict[str, Any]],
) -> None:
    path = _workspace_fallback_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(table, indent=2), encoding="utf-8")
    tmp.replace(path)


def _try_pg() -> Any | None:
    """Return the SibylDatabase singleton if Postgres is reachable, else None.

    Workspaces are nice-to-have; never block portal traffic on PG outage.
    """
    try:
        from sibyl.db import get_db

        db = get_db()
        # Probe quickly — don't keep a connection open.
        db.fetch_one("SELECT 1")
        return db
    except Exception as exc:  # noqa: BLE001
        logger.debug("portal_routes: PG not available, falling back to JSON: %s", exc)
        return None


def _kill_switch_history_from_pg() -> tuple[int | None, str | None]:
    """KillSwitch trip count + last-trip ISO timestamp from Postgres.

    Reads ``sibyl_events`` rows on ``channel='kill_switch'`` — written by
    :meth:`PgEventBus.publish_kill_switch`, the only persistent store of
    kill-switch trips (the audit JSONL is daily-rotated and only its last
    ~5 MB is read, ≈1 h on prod). Returns ``(None, None)`` when PG is
    unreachable or the query fails, so callers fall back to the audit-file
    tally rather than failing the panel. A reachable-but-empty table
    returns ``(0, None)``.
    """
    db = _try_pg()
    if db is None:
        return None, None
    try:
        row = db.fetch_one_dict(
            "SELECT COUNT(*) AS n, MAX(created_at) AS last_trip "
            "FROM sibyl_events WHERE channel = 'kill_switch'"
        )
    except Exception as exc:  # noqa: BLE001 — panel degrades, never 500s
        logger.warning("risk-gates: PG kill-switch history read failed: %s", exc)
        return None, None
    if not row:
        return 0, None
    count = int(row.get("n") or 0)
    last = row.get("last_trip")
    if hasattr(last, "isoformat"):
        last_iso: str | None = last.isoformat()
    elif last:
        last_iso = str(last)
    else:
        last_iso = None
    return count, last_iso


#: A C4 book row's verdict: a known halt, a book read clean, or a row C4 cannot trust.
C4_HALTED, C4_CLEAN, C4_UNREAD = "halted", "clean", "unread"
_MISSING = object()


def _c4_book_row(st: Any) -> tuple[str, str]:
    """One ``read_paper_states`` row as C4 reads it: ``(verdict, name)``.

    An ALLOWLIST. Clean only when every field is exactly what the reader writes: a
    ``dict`` (by type, not a mapping), ``book`` a non-empty str (the book's key), no
    ``state_unreadable`` or ``state_missing`` KEY at all (#2583: a required book with no
    checkpoint; the reader marks it unreadable too; the reader never writes either key on a
    clean row, so a present falsy value is not clean, #2607), ``kill_switch_active`` the
    bool ``False`` and
    ``kill_switch_latch`` present and exactly ``False`` (armed) or ``None`` (unknown, e.g.
    LATCH_UNPERSISTED). A halt is a dict whose
    ``kill_switch_active`` is the bool ``True`` (the reader writes ``latch is True``; a
    halt read from an unreadable book's own latch is still a halt). Anything else
    (another type, a missing key, a non-bool, ``"false"``, ``1``, NaN) is unread.
    Values are compared by identity: ``1 in (True, False, None)`` is True.

    ``/api/portal/halts/active`` (:func:`_collect_active_halts`) judges its rows by this
    same allowlist (#2582).
    """
    if type(st) is not dict:
        return C4_UNREAD, f"<{type(st).__name__} row>"
    book = st.get("book")
    if type(book) is str and book:
        name, named = book, True
    else:
        name, named = "?", False
    active = st.get("kill_switch_active", _MISSING)
    if active is True:
        return C4_HALTED, name
    latch = st.get("kill_switch_latch", _MISSING)
    if (
        named
        and active is False
        and (latch is False or latch is None)
        and "state_unreadable" not in st
        and "state_missing" not in st
    ):
        return C4_CLEAN, name
    return C4_UNREAD, name


def _required_books_without_a_row(rows: list[Any], venues: tuple[str, ...]) -> list[str]:
    """The keys of the books on ``venues`` that must have a checkpoint and have no row in
    ``rows`` (#2583), in registry order. The reader writes a row for every one of them, a
    missing checkpoint included (``state_missing``), so a required book with no row is a
    read that did not happen, never a book with nothing to say: zero rows while required
    books exist is a failed read, not zero books. Judged by the rows' ``book`` key exactly
    as :func:`_c4_book_row` names it."""
    from sibyl.monitoring.books import required_books

    seen = {st.get("book") for st in rows if type(st) is dict}
    return [b.key for b in required_books(venues=venues) if b.key not in seen]


def _read_failed_units() -> dict[str, Any]:
    """``/api/portal/units/failed``'s body, shared with the Live composite. Fails CLOSED
    (INC-2): a scope whose failed units could not be listed makes the body ``available:
    false`` with ``count`` null and an error naming the scope; the units that were listed are
    still served. Only a scan of every scope is ``available: true``."""
    from sibyl.monitoring import decision_support

    scan = decision_support.scan_failed_units()
    units = [u.to_dict() for u in scan.units]
    if scan.unread_scopes:
        scopes = " and ".join(scan.unread_scopes)
        return {
            "units": units,
            "count": None,
            "available": False,
            "unread_scopes": list(scan.unread_scopes),
            "error": f"systemctl could not list the failed units of the {scopes} scope",
        }
    return {"units": units, "count": len(units), "available": True}


def _kill_switch_events_since(at: datetime) -> tuple[int, str | None] | None:
    """``(n, newest ISO)`` of the ``kill_switch`` events in PG ``sibyl_events`` at or after
    ``at``, read in ONE READ ONLY transaction; None when PG is unreachable or the read fails
    (the caller then cannot rule a trip out)."""
    db = _try_pg()
    if db is None:
        return None
    try:
        from sibyl.monitoring.portal_routes_rsi import _read_only

        with _read_only(db) as cur:
            cur.execute(
                "SELECT count(*), max(created_at) FROM sibyl_events "
                "WHERE channel = 'kill_switch' AND created_at >= %s",
                (at,),
            )
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — the streak is then unmeasured, never ready
        logger.warning("v1_release_clock: PG kill_switch events read failed: %s", exc)
        return None
    if row is None:
        return None
    n, newest = row
    return int(n), newest.isoformat() if hasattr(newest, "isoformat") else None


def list_workspaces(project_root: Path) -> list[dict[str, Any]]:
    """Return all saved workspaces (most recently updated first)."""
    db = _try_pg()
    if db is not None:
        try:
            rows = db.fetch_all_dicts(
                "SELECT name, state, created_at, updated_at "
                "FROM portal_workspaces ORDER BY updated_at DESC"
            )
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "name": r["name"],
                        "state": r["state"],
                        "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                        "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
                    }
                )
            return out
        except Exception as exc:  # noqa: BLE001
            logger.warning("portal_routes: workspace list pg failed: %s", exc)
    table = _workspace_fallback_load(project_root)
    out = list(table.values())
    out.sort(key=lambda w: w.get("updated_at", ""), reverse=True)
    return out


def get_workspace(project_root: Path, name: str) -> dict[str, Any] | None:
    """Fetch a single workspace by name."""
    db = _try_pg()
    if db is not None:
        try:
            row = db.fetch_one_dict(
                "SELECT name, state, created_at, updated_at FROM portal_workspaces WHERE name = %s",
                (name,),
            )
            if row is None:
                return None
            return {
                "name": row["name"],
                "state": row["state"],
                "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
                "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("portal_routes: workspace get pg failed: %s", exc)
    table = _workspace_fallback_load(project_root)
    return table.get(name)


def put_workspace(
    project_root: Path,
    name: str,
    state: Any,
) -> dict[str, Any]:
    """Insert or update a workspace. Returns the stored row."""
    state_json = json.dumps(state)
    db = _try_pg()
    now = datetime.now(UTC).isoformat()
    if db is not None:
        try:
            db.execute(
                "INSERT INTO portal_workspaces (name, state, created_at, updated_at) "
                "VALUES (%s, %s::jsonb, now(), now()) "
                "ON CONFLICT (name) DO UPDATE SET state = EXCLUDED.state, "
                "updated_at = now()",
                (name, state_json),
            )
            return get_workspace(project_root, name) or {
                "name": name,
                "state": state,
                "created_at": now,
                "updated_at": now,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("portal_routes: workspace put pg failed: %s", exc)
    # Fallback path
    table = _workspace_fallback_load(project_root)
    existing = table.get(name)
    record = {
        "name": name,
        "state": state,
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    table[name] = record
    _workspace_fallback_save(project_root, table)
    return record


def delete_workspace(project_root: Path, name: str) -> bool:
    """Delete a workspace. Returns True if a row was removed."""
    db = _try_pg()
    if db is not None:
        try:
            existed = db.fetch_one("SELECT 1 FROM portal_workspaces WHERE name = %s", (name,))
            db.execute("DELETE FROM portal_workspaces WHERE name = %s", (name,))
            return existed is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning("portal_routes: workspace delete pg failed: %s", exc)
    table = _workspace_fallback_load(project_root)
    if name not in table:
        return False
    table.pop(name)
    _workspace_fallback_save(project_root, table)
    return True


# ---------------------------------------------------------------------------
# Latency log — JSONL append for ad-hoc analysis
# ---------------------------------------------------------------------------


def _latency_log_path(project_root: Path) -> Path:
    """One file per UTC date so daily rotations are obvious."""
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    return project_root / "data" / "llm_reports" / f"latency_{day}.jsonl"


def append_latency_log(
    project_root: Path,
    *,
    widget_id: str,
    render_ms: float,
    ts: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Append one JSONL row to the daily latency log.

    Best-effort — silently swallows IO errors. The dashboard should
    never error-page because it can't write a perf log.
    """
    try:
        path = _latency_log_path(project_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        row: dict[str, Any] = {
            "ts": ts or datetime.now(UTC).isoformat(timespec="milliseconds"),
            "widget_id": widget_id,
            "render_ms": float(render_ms),
        }
        if extra:
            row.update({k: v for k, v in extra.items() if isinstance(k, str)})
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("portal_routes: latency log append failed: %s", exc)


# Process-local Prometheus histogram for widget render latency. The
# spec calls this "already declared in metrics.py", but the metrics
# module currently re-builds its registry per scrape — that pattern
# resets observations every time. To make latency aggregation actually
# useful we keep a long-lived Histogram here, registered with the
# default registry the dashboard's /metrics endpoint exposes (or, if
# unavailable, a private registry that's still observable in tests).

_WIDGET_RENDER_HIST: Any | None = None


def _widget_render_histogram() -> Any | None:
    """Return (and lazily build) a Prometheus Histogram for widget render time."""
    global _WIDGET_RENDER_HIST
    if _WIDGET_RENDER_HIST is not None:
        return _WIDGET_RENDER_HIST
    try:
        from prometheus_client import REGISTRY, Histogram
    except ImportError:
        return None
    # Buckets in seconds matching the operator-visible 100ms p50 budget.
    buckets = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0)
    # If a pre-existing collector with the same name exists in the default
    # registry we reuse it; otherwise we register a fresh one.
    existing = None
    try:
        # prometheus_client >= 0.17 exposes _names_to_collectors (private).
        existing = getattr(REGISTRY, "_names_to_collectors", {}).get("sibyl_widget_render_seconds")
    except Exception:  # noqa: BLE001
        existing = None
    if existing is not None:
        _WIDGET_RENDER_HIST = existing
        return _WIDGET_RENDER_HIST
    try:
        _WIDGET_RENDER_HIST = Histogram(
            "sibyl_widget_render_seconds",
            "Per-widget render time observed by the portal (seconds).",
            labelnames=("widget_id",),
            buckets=buckets,
        )
    except ValueError:
        # Race: another importer registered it first. Look it up again.
        _WIDGET_RENDER_HIST = getattr(REGISTRY, "_names_to_collectors", {}).get(
            "sibyl_widget_render_seconds"
        )
    return _WIDGET_RENDER_HIST


# ---------------------------------------------------------------------------
# Detached pop-out widget HTML — minimal shell with no sidebar/topbar
# ---------------------------------------------------------------------------


def _detached_widget_shell(widget_id: str) -> str:
    """Return the HTML for ``GET /portal/widget/{widget_id}``.

    The shell loads the same static bundle as the main portal but
    bootstraps a single named widget. The widget's own JS subscribes
    to live updates over the existing /ws/live and /api/* endpoints.
    """
    safe_id = "".join(c for c in widget_id if c.isalnum() or c in ("-", "_", "."))[:64]
    if not safe_id:
        safe_id = "unknown"
    return (
        "<!doctype html>\n"
        '<html lang="en"><head>\n'
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=640, initial-scale=1" />\n'
        f"<title>Sibyl · {safe_id} [detached]</title>\n"
        '<link rel="stylesheet" href="/static/css/portal.css" />\n'
        '</head><body class="portal-detached">\n'
        f'<div class="detached-shell" data-widget-id="{safe_id}">\n'
        '  <div class="detached-bar">\n'
        f'    <span class="detached-title">{safe_id}</span>\n'
        '    <span class="detached-tag">[detached]</span>\n'
        "  </div>\n"
        f'  <div class="detached-body" id="detached-mount" data-widget-id="{safe_id}">\n'
        '    <div class="page-section">Loading widget…</div>\n'
        "  </div>\n"
        "</div>\n"
        '<script src="/static/js/widgets/stat-card.js"></script>\n'
        '<script src="/static/js/widgets/table.js"></script>\n'
        '<script src="/static/js/widgets/embed.js"></script>\n'
        '<script src="/static/js/widgets/livefeed.js"></script>\n'
        '<script src="/static/js/widgets/action-panel.js"></script>\n'
        '<script src="/static/js/widgets/llm-chat.js"></script>\n'
        '<script src="/static/js/widgets/graph.js"></script>\n'
        '<script src="/static/js/portal.js"></script>\n'
        '<script src="/static/js/portal_popout.js"></script>\n'
        '<script src="/static/js/latency_audit.js"></script>\n'
        "</body></html>\n"
    )


# ---------------------------------------------------------------------------
# Chat-ops surfaces (OpenClaw integration)
# ---------------------------------------------------------------------------
#
# Surface every OpenClaw touchpoint to the portal so the operator can monitor
# and approve from the browser, not just Telegram. Same RBAC + audit trail as
# Telegram path; the resolved_by field distinguishes ``portal:admin:<actor>``
# from ``telegram:<user_id>``.


# Rate-limit "Run Now" scraper triggers — 1 per source per 5 minutes.
# Module-level so the limit persists across requests in the same process.
_LAST_SCRAPER_RUN: dict[str, float] = {}
_SCRAPER_COOLDOWN_SEC = 300

# Rate-limit halt/clear actions per (strategy, action) pair (audit
# 2026-05-02 W2 M4). An ADMIN with a stolen API key shouldn't be able
# to flap a strategy's halt state in a tight loop — audit-trail spam,
# unnecessary kill-switch file IO, and noise that could mask a real
# halt. 30 s cooldown per (strategy, action) means halt→clear pairs
# work normally, but halt→halt or clear→clear within 30 s rate-limits.
_LAST_HALT_ACTION: dict[tuple[str, str], float] = {}
_HALT_COOLDOWN_SEC = 30


def _reset_scraper_rate_limit() -> None:
    """Clear the per-source rate-limit dict (test-only)."""
    _LAST_SCRAPER_RUN.clear()


def _reset_halt_rate_limit() -> None:
    """Clear the per-(strategy, action) halt rate limit (test-only)."""
    _LAST_HALT_ACTION.clear()


def _check_halt_cooldown(strategy: str, action: str) -> int | None:
    """Return None if (strategy, action) may proceed, else seconds remaining."""
    import time as _time

    key = (strategy, action)
    last = _LAST_HALT_ACTION.get(key)
    now = _time.monotonic()
    if last is not None:
        remaining = _HALT_COOLDOWN_SEC - (now - last)
        if remaining > 0:
            return int(remaining) + 1
    _LAST_HALT_ACTION[key] = now
    return None


def _chat_action_to_dict(action: Any) -> dict[str, Any]:
    """Serialize a ChatAction dataclass to a JSON-safe dict."""
    return {
        "action_id": action.action_id,
        "kind": action.kind,
        "payload": action.payload,
        "requested_by": action.requested_by,
        "requested_at": (
            action.requested_at.isoformat() if action.requested_at is not None else None
        ),
        "expires_at": action.expires_at.isoformat() if action.expires_at is not None else None,
        "status": action.status,
        "resolved_at": (action.resolved_at.isoformat() if action.resolved_at is not None else None),
        "resolved_by": action.resolved_by,
        "consumed_at": (action.consumed_at.isoformat() if action.consumed_at is not None else None),
        "consumed_outcome": action.consumed_outcome,
        "session_id": action.session_id,
    }


def _dispatch_task_to_dict(task: Any) -> dict[str, Any]:
    """Serialize a DispatchTask dataclass to a JSON-safe dict."""
    return {
        "dispatch_id": task.dispatch_id,
        "parent_session": task.parent_session,
        "worker_session": task.worker_session,
        "subtask_brief": task.subtask_brief,
        "payload": task.payload,
        "status": task.status,
        "priority": task.priority,
        "retry_count": task.retry_count,
        "pr_url": task.pr_url,
        "outcome": task.outcome,
        "evidence_uri": task.evidence_uri,
        "error_message": task.error_message,
        "created_at": task.created_at.isoformat() if task.created_at is not None else None,
        "claimed_at": task.claimed_at.isoformat() if task.claimed_at is not None else None,
        "completed_at": (task.completed_at.isoformat() if task.completed_at is not None else None),
    }


def _list_intake_dir(
    directory: Path,
    *,
    days: int,
    limit: int,
) -> dict[str, Any]:
    """List recent JSON files in a voice/photo intake dir.

    Each file is a dict written by voice_intake / photo_intake; we return
    the parsed contents plus ``_filename`` and ``_ts`` for the UI.
    """
    if not directory.is_dir():
        return {"items": [], "count": 0}
    cutoff = datetime.now(UTC).timestamp() - days * 86400
    try:
        candidates = sorted(
            directory.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError as exc:
        logger.warning("intake list failed: %s", exc)
        return {"items": [], "count": 0}
    out: list[dict[str, Any]] = []
    for f in candidates:
        if len(out) >= limit:
            break
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        data["_filename"] = f.name
        data["_ts"] = datetime.fromtimestamp(mtime, UTC).isoformat()
        out.append(data)
    return {"items": out, "count": len(out)}


def _list_scrapers(project_root: Path) -> dict[str, Any]:
    """List registered Playwright scrapers + last-run mtime + output counts.

    Extracted (A3) from ``api_chatops_scrapers`` so the standalone route and
    the ``/api/portal/chatops/overview`` composite share one body. Behaviour-
    preserving: the original route is a one-line ``return _list_scrapers(...)``.
    """
    try:
        from sibyl.research.browser_scrapers import (
            REGISTRY,
            _autoload,  # noqa: F401
        )

        scrape_root = project_root / "data" / "research" / "scrape"
        out: list[dict[str, Any]] = []
        for name in sorted(REGISTRY.keys()):
            src_dir = scrape_root / name
            if src_dir.is_dir():
                files = sorted(
                    src_dir.glob("*.md"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if files:
                    last_mtime = files[0].stat().st_mtime
                    out.append(
                        {
                            "name": name,
                            "last_run_ts": datetime.fromtimestamp(last_mtime, UTC).isoformat(),
                            "output_count": len(files),
                            "latest_file": files[0].name,
                        }
                    )
                    continue
            out.append(
                {
                    "name": name,
                    "last_run_ts": None,
                    "output_count": 0,
                    "latest_file": None,
                }
            )
        return {"scrapers": out, "count": len(out)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("chatops scrapers list failed")
        return {"scrapers": [], "count": 0, "error": _safe_error(exc)}


def _list_digests(
    project_root: Path,
    days: int,
    *,
    include_body: bool = True,
) -> dict[str, Any]:
    """List recent operator-brief daily-digest markdowns.

    Extracted (A3) from ``api_chatops_digests`` so the standalone route and
    the ``/api/portal/chatops/overview`` composite share one body. The
    standalone route passes ``include_body=True`` (verbatim 50k-capped
    content); the composite passes ``include_body=False`` to keep the boot
    payload light, emitting only metadata + a ``has_body`` bool — the page
    lazy-loads full content via the standalone route on expand.
    """
    digest_dir = project_root / "data" / "llm_reports"
    if not digest_dir.is_dir():
        return {"digests": [], "count": 0}
    cutoff = datetime.now(UTC).timestamp() - days * 86400
    try:
        candidates = sorted(
            digest_dir.glob("operator_brief_*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError as exc:
        logger.warning("digest list failed: %s", exc)
        return {"digests": [], "count": 0, "error": _safe_error(exc)}
    out: list[dict[str, Any]] = []
    for f in candidates:
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            continue
        if include_body:
            try:
                content = f.read_text(encoding="utf-8")
            except OSError:
                continue
            out.append(
                {
                    "filename": f.name,
                    "ts": datetime.fromtimestamp(mtime, UTC).isoformat(),
                    "size_bytes": f.stat().st_size,
                    "content": content[:50_000],
                }
            )
        else:
            try:
                size_bytes = f.stat().st_size
            except OSError:
                continue
            out.append(
                {
                    "filename": f.name,
                    "ts": datetime.fromtimestamp(mtime, UTC).isoformat(),
                    "size_bytes": size_bytes,
                    "has_body": size_bytes > 0,
                }
            )
    return {"digests": out, "count": len(out)}


def _safe_source_name(source: str) -> bool:
    """Source names must be alphanumeric + underscore/hyphen (no path traversal)."""
    if not source or len(source) > 64:
        return False
    return all(c.isalnum() or c in ("_", "-") for c in source)


def _safe_error(exc: BaseException, *, path: str | None = None) -> str:
    """Return a sanitised error string for inclusion in HTTP responses.

    Audit 2026-05-02 M5 / W2 MEDIUM: dozens of route handlers in this
    file (and ops_dashboard.py) returned ``{"error": _safe_error(exc)}`` so a
    backend exception leaked tracebacks, library internals, file paths,
    SQL fragments and library versions to whoever could trigger the
    error. The hostile-but-cheap recon path was just hammering an
    endpoint with bad input until the server coughed up structure.

    Replacement contract: log the real exception (with request id +
    full traceback) at WARNING server-side, return a bounded string
    of the form ``"internal error (id=abc12345)"`` so an operator can
    grep the logs for the id without leaking anything to the wire.

    Audit R-P2-4: also bumps the per-section handler-error counter so
    swallowed exceptions surface on the Live page widget. The middleware
    only sees uncaught exceptions; this path catches the
    "caught-and-converted-to-200-empty" failure mode that hides degraded
    panels behind apparently-working ones. ``path`` is optional — when
    provided, it's resolved to a section; when None, the bump goes to
    the catch-all ``"unknown"`` bucket.
    """
    import uuid as _uuid

    from sibyl.monitoring.handler_error_counter import get_counter, resolve_section

    request_id = _uuid.uuid4().hex[:8]
    logger.warning("portal_routes: handled exception (id=%s): %r", request_id, exc, exc_info=exc)
    try:
        section = resolve_section(path) if path else "unknown"
        get_counter().bump(section)
    except Exception:  # noqa: BLE001 — counter bump must never crash the route
        logger.debug("handler-error counter bump failed", exc_info=True)
    return f"internal error (id={request_id})"


# ---------------------------------------------------------------------------
# Factored route bodies (shared by their /api route + the /api/portal/live
# composite). Each is behavior-preserving — the original route is now a
# one-line caller, and the composite calls the SAME helper.
# ---------------------------------------------------------------------------


def _read_portfolio_nav(reader: Any, *, window_h: int = 168, curve: bool = True) -> dict[str, Any]:
    """Assemble the /api/portal/portfolio/nav payload — whole-book NAV folding
    paper equity + live cash + marked live value, with an optional equity curve.

    Extracted verbatim from the ``/api/portal/portfolio/nav`` route closure so
    the ``/api/portal/live`` composite can reuse the identical read.
    """
    _nav_key = (curve, window_h)
    _cached_nav = _NAV_CACHE.get(_nav_key)
    if _cached_nav is not None:
        return _cached_nav

    from sibyl.positions import nav as navmod

    try:
        states = reader.read_paper_states()
    except Exception as exc:  # noqa: BLE001 — degrade to live-only NAV
        logger.warning("portfolio/nav: read_paper_states failed: %s", exc)
        states = []

    snap = navmod.compute_snapshot(states)
    out = snap.to_dict()
    # The challenger books (v8c) are running paper books, so they ARE in the paper
    # total; their share is shown, never hidden (B1 fold).
    challengers = [st for st in states if st.get("challenger")]
    out["paper_equity_challenger_cents"] = sum(
        int(st.get("equity_cents") or 0) for st in challengers
    )
    out["n_paper_books_challenger"] = len(challengers)

    day_open = navmod.day_open_nav_cents()
    # A partial total (a paper book unreadable, R1 fold-4 F2) less a whole day-open
    # NAV would read the missing book's equity as the day's loss: the readable
    # books' own day P&L instead, and the payload says it is partial.
    if day_open is not None and not snap.partial:
        out["day_pnl_cents"] = snap.total_nav_cents - day_open
        out["day_pnl_source"] = "total"
    else:
        out["day_pnl_cents"] = snap.paper_day_pnl_cents
        out["day_pnl_source"] = "paper"

    if curve:
        persisted = navmod.history(window_h=window_h)
        if len(persisted) >= 2:
            out["curve"] = persisted
            out["curve_source"] = "history"
        else:
            # Non-paper pedestal under the reconstructed paper curve: ALL
            # ledger money — broker-paper AND live. Post-tiering (Task 6)
            # live_* alone undercounts by the broker-paper cents, making the
            # reconstructed sparkline disagree with the same payload's
            # total_nav_cents.
            ledger_offset = (
                snap.live_cash_cents
                + snap.live_value_cents
                + snap.broker_paper_cash_cents
                + snap.broker_paper_value_cents
            )
            out["curve"] = navmod.reconstruct_curve(
                states, live_offset_cents=ledger_offset, window_h=window_h
            )
            out["curve_source"] = "reconstructed"

    _NAV_CACHE.set(_nav_key, out)
    return out


def _read_risk_gates(project_root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Assemble the /api/portal/risk-gates payload — risk layers + currently-
    tripped flag + last-trip timestamps, sourced from RISK_CHECK audit events
    with KillSwitch history from PG.

    Extracted verbatim from the ``/api/portal/risk-gates`` route closure so the
    ``/api/portal/live`` composite can reuse the identical computation.
    """
    from sibyl.risk.position_limits import POSITION_LIMIT_SUBCHECK_LAYERS

    # Panel layers shown on the Live-page strip. There is NO standalone
    # "CorrelationGate" risk layer — ``correlation`` is a PositionLimits
    # sub-check and now rolls up there, so the phantom strip is dropped
    # (re-audit 2026-06-10). VPINGate / MarginGate were firing invisibly
    # until the 2026-06-09 alias fix surfaced them.
    layers = [
        "PredictionQualityGate",
        "KillSwitch",
        "PositionLimits",
        "LiquidityGate",
        "FeatureHealth",
        "CVaRGate",
        "DriftGate",
        "VPINGate",
        "MarginGate",
    ]
    # Layers with NO RISK_CHECK emit path today: DriftGate only SCALES (its
    # outcome is folded into the all_passed row, never its own layer) and
    # PredictionQualityGate blocks in directional.py via ``return None``
    # without an audit write. An ``all_passed`` row therefore must NOT clear
    # them to OK — that's the "permanently green" bug (re-audit 2026-06-10).
    # They stay ``no-data`` until something actually emits a decisive row.
    unsourced = {"DriftGate", "PredictionQualityGate"}
    # Raw RISK_CHECK ``layer`` value -> panel key. ``kill_switch`` (the
    # RiskManager snake_case) AND ``KillSwitch`` (the AuditTrail companion)
    # both roll up to KillSwitch; every PositionLimits sub-check rolls up to
    # PositionLimits; tail-risk tiers roll up to CVaRGate.
    alias = {
        "kill_switch": "KillSwitch",
        "KillSwitch": "KillSwitch",
        "liquidity": "LiquidityGate",
        "feature_health": "FeatureHealth",
        "cvar_gate": "CVaRGate",
        # Tail-risk tiers are CVaR/tail-risk gate outputs (re-audit
        # 2026-06-10) — without this an extreme-tail-risk block was invisible.
        "extreme_tail_risk": "CVaRGate",
        "elevated_tail_risk": "CVaRGate",
        "drift_gate": "DriftGate",
        "prediction_quality": "PredictionQualityGate",
        "vpin": "VPINGate",
        "margin_gate": "MarginGate",
    }
    # Roll every PositionLimits sub-check up to the PositionLimits strip —
    # only position_size used to map, so total_exposure / correlation /
    # sector_concentration / cash_reserve / … breaches were dropped.
    for _sub in POSITION_LIMIT_SUBCHECK_LAYERS:
        alias[_sub] = "PositionLimits"
    # K1 (live-10): only the KillSwitch layer LATCHES (a trip holds until it is
    # reset). Every other layer rejects one signal at a time: a rejection there is
    # the gate FILTERING, an amber rate, never a breach.
    latching = {"KillSwitch"}
    now_dt = now or datetime.now(UTC)
    day_ago = now_dt - timedelta(hours=24)
    rejections_in_tail: dict[str, int] = {n: 0 for n in layers}
    last_trip: dict[str, str] = {}
    last_count: dict[str, int] = {n: 0 for n in layers}
    # Per BOOK (K1+K2 fold-2): every book writes the one audit file, and a row's
    # strategy is a CLASS ("directional" is NHL, NFL, weather and economics), so the
    # key is the book its writer stamped (``book_config``, books.book_for_config). A
    # layer's state is each book's newest decisive row: one book's all_passed never
    # clears another book's latch. A latching-layer row with no book stamp (written
    # before the writer stamped it) is NEVER a book's latch: it is reported as an
    # unattributed trip with its time. Per-signal layers keep it as one more source.
    tripped_by: dict[str, set[str]] = {n: set() for n in layers}
    decided_by: dict[str, set[str]] = {n: set() for n in layers}
    decided: set[str] = set()
    unattributed: dict[str, str] = {}
    oldest: datetime | None = None
    from sibyl.monitoring.books import book_for_config

    try:
        tail = read_audit_trail(
            project_root,
            event_type="RISK_CHECK",
            limit=2000,
        )
        # Newest-first walk. The first decisive event we see for a (layer, source)
        # fixes that source's state; an ``all_passed`` row clears every not-yet-
        # decided SOURCED layer for its own source (each gate passed for it at that
        # instant). The same loop tallies rejections per layer within the tail, so
        # the PG override below replaces the KillSwitch history count.
        for evt in tail:
            raw = str(evt.get("layer") or "")
            approved = bool(evt.get("approved"))
            stamped = book_for_config(evt.get("book_config"))
            src = stamped.key if stamped is not None else ""
            ts = evt.get("timestamp") or ""
            try:
                t: datetime | None = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except ValueError:
                t = None
            if t is not None and t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            if t is not None and (oldest is None or t < oldest):
                oldest = t
            if raw == "all_passed":
                for name in layers:
                    if name in unsourced:
                        continue
                    # The gate passed at that instant: the layer has data...
                    decided.add(name)
                    # ...but a pass that names no source clears no latch.
                    if name in latching and not src:
                        continue
                    decided_by[name].add(src)
                continue
            panel = alias.get(raw)
            if panel is None:
                continue
            if panel in latching and not src:
                if not approved and ts and (panel not in unattributed or ts > unattributed[panel]):
                    unattributed[panel] = ts
            elif src not in decided_by[panel]:
                decided_by[panel].add(src)
                decided.add(panel)
                if not approved:
                    tripped_by[panel].add(src)
            if not approved:
                last_count[panel] += 1
                if ts and (panel not in last_trip or ts > last_trip[panel]):
                    last_trip[panel] = ts
                if t is not None and t >= day_ago:
                    rejections_in_tail[panel] += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("risk-gates audit read failed: %s", exc)
    currently_tripped = {n: bool(tripped_by[n]) for n in layers}
    # The window the rejection counts actually cover (K1 fold): the tail is capped at
    # 2,000 rows / 5 MB (about an hour on prod), so the count is over the span back
    # to the tail's oldest row, at most 24 h; never labelled "24h" when it is not.
    span_s = (now_dt - oldest).total_seconds() if oldest is not None else None
    window_s = None if span_s is None else round(min(max(span_s, 0.0), 86_400.0), 1)

    # KillSwitch history from the persistent store. Falls back to the
    # (short-window) audit-file tally when PG is unavailable. The PG count
    # is authoritative history, so it also marks KillSwitch as decided (we
    # have data for it) — otherwise an empty audit window would render it
    # no-data despite a known trip history.
    ks_count, ks_last = _kill_switch_history_from_pg()
    if ks_count is not None:
        last_count["KillSwitch"] = ks_count
        decided.add("KillSwitch")
        if ks_last:
            last_trip["KillSwitch"] = ks_last

    def _layer_status(name: str) -> str:
        """ok | tripped | no-data — no-data when nothing has ever reported
        the layer (unsourced gate, or empty audit window)."""
        if currently_tripped.get(name):
            return "tripped"
        return "ok" if name in decided else "no-data"

    rows = [
        {
            "name": layer,
            "status": _layer_status(layer),
            "currently_tripped": currently_tripped.get(layer, False),
            "latching": layer in latching,
            "latched": layer in latching and currently_tripped.get(layer, False),
            "filtering": layer not in latching and currently_tripped.get(layer, False),
            # Whose newest decisive row is a rejection ("unattributed": the row
            # names no strategy or domain).
            "tripped_sources": sorted(x or "unattributed" for x in tripped_by[layer]),
            # A trip no book stamp names: shown "as of" its time, never a latch.
            "unattributed_trip_ts": unattributed.get(layer),
            "rejections_in_tail": rejections_in_tail.get(layer, 0),
            "last_trip_ts": last_trip.get(layer),
            "trips_recent": last_count.get(layer, 0),
        }
        for layer in layers
    ]
    return {
        "layers": rows,
        "n_latched": sum(1 for r in rows if r["latched"]),
        "n_filtering": sum(1 for r in rows if r["filtering"]),
        # The span rejections_in_tail covers (seconds, at most 24 h); None: no rows.
        "rejection_window_s": window_s,
        "rejection_window_complete": span_s is not None and span_s >= 86_400.0,
    }


def _read_recommendations(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    """Assemble the /api/portal/recommendations payload — the rec queue as
    JSON for the Live page table.

    Extracted verbatim from the ``/api/portal/recommendations`` route closure
    so the ``/api/portal/live`` composite can reuse the identical read.
    """
    try:
        from sibyl.monitoring.recommendations import RecommendationQueue

        q = RecommendationQueue()
        recs = list(q.current_state().values())
        if status:
            recs = [r for r in recs if r.status == status]
        recs.sort(key=lambda r: r.created_at, reverse=True)
        recs = recs[:limit]
        return {
            "count": len(recs),
            "recommendations": [
                {
                    "request_id": r.request_id,
                    "strategy": r.strategy,
                    "ticker": r.ticker,
                    "side": r.side,
                    "qty": r.qty,
                    "est_price": r.est_price,
                    "reason": r.reason,
                    "confidence": r.confidence,
                    "status": r.status,
                    "created_at": r.created_at,
                    "expires_at": r.expires_at,
                }
                for r in recs
            ],
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("portal recommendations failed")
        return {"count": 0, "recommendations": [], "error": _safe_error(exc)}


def _read_promotion_candidates() -> dict[str, Any]:
    """Assemble the /api/portal/promotion-candidates payload (ADR-021 PR-D).

    The operator promotion-verdict surface: per shadow-production challenger the
    combined backtest (canary deltas + DSR/PBO) + live (PR-C verdict, paired delta +
    CI, n_matched, mismatch, frozen incumbent + thresholds) picture + a headline
    (BLOCK / ADVISE-HOLD / ADVISE-READY), plus the public challenger ledger, the
    immutable operator-override audit log, and the advisory familywise-error
    heads-up. Read-only — this never promotes (the human runs /promote_from_shadow).
    """
    try:
        from sibyl.autopilot.promotion_candidates import promotion_candidates

        return promotion_candidates()
    except Exception as exc:  # noqa: BLE001 — soft-fail to a structured empty payload
        logger.exception("portal promotion-candidates failed")
        return {
            "candidates": [],
            "ledger": [],
            "overrides": [],
            "familywise": {},
            "error": _safe_error(exc),
        }


def _read_promotion_gates() -> dict[str, Any]:
    """Assemble the /api/portal/promotion-gates payload (two-stage-gate panel).

    One row per pre-registered ``promotion_trial_registry`` trial (migration 044:
    the table has NO status/verdict column by design) with the FROZEN thresholds +
    incumbent and the Layer-1 live verdict computed on read via
    ``autopilot.live_confirmation``. Verdicts are per-trial fail-soft (a broken
    trial degrades to ``live: {error}``); a registry/DB failure soft-fails the
    whole payload to ``{trials: [], error}`` — never a 500.
    """
    try:
        from sibyl.autopilot.promotion_candidates import promotion_gates

        return promotion_gates()
    except Exception as exc:  # noqa: BLE001 — soft-fail to a structured empty payload
        logger.exception("portal promotion-gates failed")
        return {"trials": [], "count": 0, "error": _safe_error(exc)}


# Registry statuses the training-status panel treats as ACTIVE (deprecated/failed
# models are lifecycle-closed and belong to the registry table, not this panel).
_TRAINING_ACTIVE_STATUSES: tuple[str, ...] = (
    "production",
    "shadow_production",
    "candidate",
    "experimental",
)


def _latest_equities_gate_run(project_root: Path) -> tuple[str, list[dict[str, Any]]] | None:
    """Newest ``reports/equities_robustness_gate/run_*/summary.json``, parsed.

    Returns ``(run_dir_name, summary_items)`` or None when no run/summary exists.
    Run dirs are timestamp-named (``run_20260305T210918Z``) so a reverse name
    sort yields the newest first. Fail-soft: unreadable/corrupt runs are skipped.
    """
    base = project_root / "reports" / "equities_robustness_gate"
    try:
        runs = sorted((d for d in base.glob("run_*") if d.is_dir()), reverse=True)
    except OSError:
        return None
    for run in runs:
        summary = run / "summary.json"
        if not summary.is_file():
            continue
        try:
            payload = json.loads(summary.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(payload, list):
            return run.name, [p for p in payload if isinstance(p, dict)]
    return None


def _gate_evidence_for(
    entry: Any, gate_run: tuple[str, list[dict[str, Any]]] | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Cheap last-gate evidence for one registry entry: ``(evidence, source)``.

    Equities entries are matched against the newest robustness-gate run's
    summary items on ``model_dir`` (exact path or basename). Sports and other
    domains persist no gate artifact today (``sports_promotion`` logs its
    verdict but writes no file), so they return ``(None, None)`` — honest
    nulls, nothing fabricated.
    """
    if gate_run is None:
        return None, None
    if (getattr(entry, "domain", "") or "").lower() != "equities":
        return None, None
    run_name, items = gate_run
    path = str(getattr(entry, "path", "") or "")
    base = Path(path).name if path else ""
    for item in items:
        mdir = str(item.get("model_dir") or "")
        if not mdir:
            continue
        if mdir != path and (not base or Path(mdir).name != base):
            continue
        windows = item.get("windows")
        windows = windows if isinstance(windows, list) else []
        last_overall: dict[str, Any] = {}
        if windows and isinstance(windows[-1], dict):
            lo = windows[-1].get("overall")
            if isinstance(lo, dict):
                last_overall = lo
        return (
            {
                "status": item.get("status"),
                "n_windows": len(windows),
                "rank_ic": last_overall.get("rank_ic"),
                "rank_ic_ir": last_overall.get("rank_ic_ir"),
            },
            f"equities_robustness_gate/{run_name}",
        )
    return None, None


def _read_training_status(project_root: Path) -> dict[str, Any]:
    """Assemble ``/api/portal/training-status`` — registry + disk artifacts only.

    Lists ACTIVE registry entries (``_TRAINING_ACTIVE_STATUSES``) via
    ``ModelRegistry`` (honours ``SIBYL_REGISTRY_BACKEND``) and attaches last
    gate evidence where an artifact exists on disk. No systemd introspection.
    Fail-soft: a registry error degrades to ``{models: [], error}``; an
    evidence-read error degrades that model's evidence to null.
    """
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry(path=project_root / "models" / "registry.json")
        entries = [e for e in registry.list_all() if (e.status or "") in _TRAINING_ACTIVE_STATUSES]
    except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
        logger.warning("training-status registry read failed: %s", exc)
        return {"models": [], "count": 0, "error": _safe_error(exc)}

    try:
        gate_run = _latest_equities_gate_run(project_root)
    except Exception:  # noqa: BLE001 — evidence is best-effort
        gate_run = None

    order = {s: i for i, s in enumerate(_TRAINING_ACTIVE_STATUSES)}
    models: list[dict[str, Any]] = []
    for e in entries:
        try:
            evidence, source = _gate_evidence_for(e, gate_run)
        except Exception:  # noqa: BLE001 — evidence is best-effort
            evidence, source = None, None
        version: Any = e.version
        try:
            version = int(version)
        except (TypeError, ValueError):
            pass
        models.append(
            {
                "model_id": e.model_id,
                "domain": e.domain,
                "status": e.status,
                "version": version,
                "trained_at": e.trained_at or None,
                "gate_evidence": evidence,
                "gate_evidence_source": source,
            }
        )
    models.sort(key=lambda m: (order.get(m["status"], 99), m["domain"] or "", m["model_id"] or ""))
    return {
        "models": models,
        "count": len(models),
        "generated_at": datetime.now(UTC).isoformat(),
    }


def _halts_unavailable(
    error: str,
    *,
    unread_books: list[str] | None = None,
    halts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The ``/api/portal/halts/active`` payload when the halt set is not fully read (#2582).

    ``count`` is None, never 0: a reader that cannot see every book's latch cannot say
    "no halts". ``halts`` keeps the halts that WERE read (a known halt is still a halt)."""
    return {
        "halts": list(halts or []),
        "count": None,
        "available": False,
        "unread_books": sorted(unread_books or []),
        "error": error,
    }


def _collect_active_halts(reader: DashboardDataReader) -> dict[str, Any]:
    """Assemble the ``/api/portal/halts/active`` payload.

    A fully measured state is ``{halts, count, available: True}``. Every book on both
    venues is read (``PAPER`` and ``BROKER_PAPER``: B1's OCaml dx checkpoint is a
    broker-paper book) and each row is judged by C4's allowlist (:func:`_c4_book_row`):
    a halt (``kill_switch_active`` the bool True, whether or not the book is readable)
    is listed; a readable row whose latch is False or None (a book whose writer persists
    no latch, e.g. LATCH_UNPERSISTED) is no halt; anything else (an unreadable book whose
    latch is not True, a row that is not a dict, a non-bool flag) leaves the halt set
    unread, so the payload is :func:`_halts_unavailable` naming the books, never
    ``count 0`` (#2582). A ``read_paper_states`` result that is not a list is unread too.
    A book that requires a checkpoint and has none on disk (``state_missing``, #2583) is
    named unread even when its own latch read halted (the halt is still listed, #2607), and
    so is a required book with no row at all.

    Bundles the two blocking reads (``reader.read_paper_states()`` plus
    ``list_active_halts()``, which globs ``data/kill_switches/*.halted`` and
    issues a synchronous PG trip lookup) so the ``/api/portal/live`` composite
    can run the whole thing in a single ``asyncio.to_thread`` instead of
    offloading only the paper-state read and leaving the file-glob + PG
    round-trip on the event loop. Output shape is byte-identical to the
    standalone route.
    """
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.decision_support import list_active_halts

    rows = reader.read_paper_states(venues=(PAPER, BROKER_PAPER), missing=True)
    if type(rows) is not list:
        halts = [c.to_dict() for c in list_active_halts(paper_states=[])]
        return _halts_unavailable(
            f"book states not read (read_paper_states returned {type(rows).__name__})",
            halts=halts,
        )
    # A required book with no row at all is unread too (#2583), by name.
    unread = _required_books_without_a_row(rows, (PAPER, BROKER_PAPER))
    for st in rows:
        verdict, name = _c4_book_row(st)
        # #2607: a required book with no checkpoint on disk is unread even when the latch
        # that DID read (a value ledger's own checkpoint) is a halt: the halt is listed and
        # the book named, so a lost ledger never reads as a fully read halt set.
        if verdict == C4_UNREAD or (verdict == C4_HALTED and "state_missing" in st):
            unread.append(name)
    # Only real dicts reach list_active_halts (it calls ``.get``); a non-dict row is
    # already named unread above.
    halts = [
        c.to_dict() for c in list_active_halts(paper_states=[st for st in rows if type(st) is dict])
    ]
    if unread:
        return _halts_unavailable(
            f"halt state not read for book(s): {', '.join(sorted(unread))}",
            unread_books=unread,
            halts=halts,
        )
    return {"halts": halts, "count": len(halts), "available": True}


def _read_dx_live() -> dict[str, Any]:
    """Assemble the /api/portal/dx-live payload — OCaml DX vol regime + top
    contract edges parsed server-side from the IPC files.

    Extracted verbatim from the ``/api/portal/dx-live`` route closure so the
    ``/api/portal/live`` composite can reuse the identical read.
    """
    import time as _time

    from sibyl.constants import IPC_BASE_DIR

    ipc_dir = Path(IPC_BASE_DIR)
    now = _time.time()

    def _read_ipc(name: str) -> dict[str, Any]:
        path = ipc_dir / name
        if not path.is_file():
            return {"status": "missing", "path": str(path)}
        try:
            blob = json.loads(path.read_text())
            if not isinstance(blob, dict):
                return {"status": "corrupt", "detail": "not a dict"}
            blob["status"] = "ok"
            blob["age_s"] = round(now - path.stat().st_mtime, 1)
            return blob
        except (OSError, json.JSONDecodeError) as exc:
            return {"status": "corrupt", "detail": str(exc)}

    vol_regime = _read_ipc("vol_regime.json")
    edges_raw = _read_ipc("contract_edges.json")

    # Normalise contract_edges: collect a top-5 list. The OCaml writer
    # emits {"edges": [{contract_id, domain, edge_cents, ...}, ...]} or
    # a per-domain dict; handle both, sort by |edge_cents| desc.
    contract_edges: dict[str, Any] = {"status": edges_raw.get("status", "missing")}
    if edges_raw.get("status") == "ok":
        candidates: list[dict[str, Any]] = []
        payload = edges_raw.get("edges")
        if isinstance(payload, list):
            candidates = [e for e in payload if isinstance(e, dict)]
        elif isinstance(payload, dict):
            # Per-domain shape: {"crypto": [...], "equities": [...]}
            for domain, lst in payload.items():
                if isinstance(lst, list):
                    for entry in lst:
                        if isinstance(entry, dict):
                            entry = dict(entry)
                            entry.setdefault("domain", domain)
                            candidates.append(entry)
        # The IPC contract_edges writer emits net_edge_cents /
        # gross_edge_cents (ipc/message.py ContractEdge), but the sort below
        # and the live-page widget read a flat edge_cents. Normalize the
        # alias (prefer net = post-round-trip-cost edge) so edges rank and
        # render instead of every entry reading 0 / blank.
        for c in candidates:
            if c.get("edge_cents") is None:
                c["edge_cents"] = c.get("net_edge_cents", c.get("gross_edge_cents"))

        # Drop phantom edges. The crypto bracket feed is dominated by a
        # NaN-floor artifact: the model prob saturates near 99¢ on illiquid
        # brackets (0 open-interest, 0 24h volume) that the market quotes ~1-2¢,
        # producing a fake ~96¢ "edge" that never trades. Earlier mid==0 / volume
        # filters missed it (the brackets quote 1-2¢, not 0, and the field was
        # `yes_bid_cents` not `yes_bid`). An edge is credible only when the market
        # quotes it in a real range AND the model prob isn't saturated AND there's
        # a two-sided quote; keep when we can't judge (fields absent). 2026-06-03.
        def _credible(e: dict[str, Any]) -> bool:
            mid = e.get("market_mid_cents")
            mp = e.get("model_prob_cents")
            bid = e.get("yes_bid_cents")
            ask = e.get("yes_ask_cents")
            if mid is None or mp is None:
                return True
            if not (5 <= mid <= 95):  # market prices it near-impossible/certain
                return False
            if not (5 <= mp <= 95):  # model prob saturated → NaN-floor artifact
                return False
            if (bid or 0) == 0 or (ask or 0) == 0:  # no two-sided quote
                return False
            return True

        n_before = len(candidates)
        candidates = [c for c in candidates if _credible(c)]
        contract_edges["phantom_filtered"] = n_before - len(candidates)
        candidates.sort(key=lambda e: abs(float(e.get("edge_cents") or 0)), reverse=True)
        contract_edges["top"] = candidates[:5]
        contract_edges["total"] = len(candidates)
        contract_edges["age_s"] = edges_raw.get("age_s")
        # All surviving edges still have 0 open-interest / 0 24h volume → these
        # are shadow signals, not currently tradeable. Flag it so the widget can
        # caption "shadow — 0 OI" rather than imply a live opportunity.
        contract_edges["all_illiquid"] = bool(candidates) and all(
            (c.get("open_interest") or 0) == 0 and (c.get("volume_24h") or 0) == 0
            for c in candidates
        )
    else:
        contract_edges["detail"] = edges_raw.get("detail", "")
        contract_edges["top"] = []
        contract_edges["total"] = 0

    return {
        "vol_regime": vol_regime,
        "contract_edges": contract_edges,
    }


# ---------------------------------------------------------------------------
# PR-S: the gates on the merge, CI-rerun and clear-killswitch buttons
# ---------------------------------------------------------------------------
#
# Each returns why its button is refused, or None, and the endpoint answers 409 with
# that text. Every gate fails CLOSED: an oracle that cannot answer refuses.

# The merge gate itself (quiet windows, the PANEL-VERDICT, safe-merge pinned to the
# head) lives in ``merge_gate``, shared with the ChatOps consumer.
from sibyl.monitoring.merge_gate import GH_REPO as _GH_REPO  # noqa: E402
from sibyl.monitoring.merge_gate import gated_merge as _gated_merge  # noqa: E402
from sibyl.monitoring.merge_gate import gh_json as _gh_json  # noqa: E402
from sibyl.monitoring.merge_gate import (  # noqa: E402
    quiet_window_refusal as _quiet_window_refusal,
)

#: The states GitHub reports for a run that has not finished, each queried by
#: ``gh run list --status``: the server filters, so a busy run is found however old
#: it is (a re-run keeps its original createdAt, so an unfiltered page of the newest
#: runs can miss it).
_CI_BUSY_STATES = ("in_progress", "queued", "waiting", "pending", "requested")
_RUN_FIELDS = "databaseId,status,workflowName,headBranch"
#: After a re-run is attempted, the next is refused for this long, so the new attempt
#: shows in the run list before another can be queued beside it. Held in
#: ``action_hold`` (an fcntl-locked file), so it binds every worker, not one process.
_RERUN_HOLD_S = 120.0
#: The longest ``gh run rerun`` may still be submitting after its spawn-time check.
_RERUN_WORST_CASE = timedelta(seconds=30)
#: One merge to main per this many seconds from the button (each merge is a deploy).
_MERGE_COOLDOWN_S = 30.0


async def _ci_busy_refusal() -> str | None:
    """Why CI may not be re-queued now (another run holds the runners), or None.

    Two reads, and an unreadable answer from either refuses. One ``--status`` query per
    state in :data:`_CI_BUSY_STATES` finds a busy run past any page; the newest page,
    unfiltered, counts ANY run whose status is not ``completed`` (or is missing) as
    busy, so a state GitHub adds later still blocks while it is recent."""
    queries = [
        ["run", "list", "--repo", _GH_REPO, "--status", state, "--limit", "20",
         "--json", _RUN_FIELDS]
        for state in _CI_BUSY_STATES
    ] + [["run", "list", "--repo", _GH_REPO, "--limit", "50", "--json", _RUN_FIELDS]]  # fmt: skip
    answers = await asyncio.gather(*(_gh_json(q, timeout=15.0) for q in queries))
    busy: dict[Any, dict[str, Any]] = {}
    for data, why in answers:
        if not isinstance(data, list):
            return f"refused: whether CI is busy cannot be told ({why}); CI runs one at a time"
        for row in data:
            if not isinstance(row, dict):
                return (
                    "refused: whether CI is busy cannot be told (a run row is not an "
                    "object); CI runs one at a time"
                )
            if row.get("status") != "completed":
                busy.setdefault(row.get("databaseId", id(row)), row)
    if not busy:
        return None
    rows = list(busy.values())
    named = ", ".join(
        f"{r.get('workflowName')} #{r.get('databaseId')} ({r.get('status')}, {r.get('headBranch')})"
        for r in rows[:3]
    )
    more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
    return (
        f"refused: another CI run is not completed ({named}{more}); CI runs one at a time "
        "on the shared runners"
    )


# ---------------------------------------------------------------------------
# Router builder
# ---------------------------------------------------------------------------


def build_router(*, project_root: Path):  # type: ignore[no-untyped-def]
    """Construct a FastAPI APIRouter wiring portal pages + endpoints.

    All FastAPI imports are local so this module imports cheaply for tests.
    """
    from fastapi import APIRouter, Body, Header, HTTPException, Query
    from fastapi.responses import HTMLResponse

    from sibyl.monitoring.auth import Role, require_role
    from sibyl.monitoring.ops_dashboard import DashboardDataReader
    from sibyl.monitoring.portal_routes_incidents import register_incident_routes
    from sibyl.monitoring.portal_routes_memory import register_memory_routes
    from sibyl.monitoring.portal_routes_rsi import register_rsi_routes

    router = APIRouter()
    # Reader for /api/portal/festina/details + /api/portal/worklist —
    # both delegate to the same data-source paths that /api/* uses.
    # Lazy-constructed here so the heavy ops_dashboard import only fires
    # when a portal route is actually attached.
    reader = DashboardDataReader(project_root)

    # -- Page fragments ------------------------------------------------------

    @router.get("/pages/{name}", response_class=HTMLResponse)
    async def page_fragment(
        name: str,
        if_none_match: str | None = Header(default=None, alias="if-none-match"),
        _role: Role = require_role(Role.ANALYST),
    ) -> Any:
        """Serve a single page fragment.

        The shell loads these as innerHTML when the operator clicks a
        nav item. They contain no <html>/<body>; just the page content.

        W3-T1 CLIENT-04: emit an ETag so the browser can 304 on repeat
        navigations within the same process.  The ETag is stable within a
        process because:
        - ``CSP_NONCE`` is a per-process constant (set once at startup).
        - The fragment mtime reflects when the file was last modified on disk
          (which only changes on deploy / manual edit, not at runtime).
        Both conditions together mean the body is byte-stable until the
        process restarts — so ``If-None-Match`` matching is correct and safe.
        """
        from fastapi.responses import Response

        from sibyl.monitoring.ops_dashboard import CSP_NONCE

        if name not in PAGES:
            raise HTTPException(status_code=404, detail=f"unknown page '{name}'")

        # Compute ETag from the process-constant nonce + file mtime.
        fname = PAGES[name]
        fpath = PAGES_DIR / fname
        try:
            mtime = int(fpath.stat().st_mtime)
        except OSError:
            mtime = 0
        etag = f'"{CSP_NONCE}-{mtime}"'

        # Conditional GET: return 304 if the client already has this version.
        if if_none_match and if_none_match == etag:
            return Response(status_code=304, headers={"ETag": etag})

        body = _read_page_fragment(name)
        return HTMLResponse(content=body, headers={"ETag": etag})

    # -- Audit trail tail ----------------------------------------------------

    @router.get("/api/audit-trail")
    async def api_audit_trail(
        event_type: str | None = Query(default=None),
        exclude_event_type: str | None = Query(
            default=None,
            description="Drop this event type (e.g. MARKET_SNAPSHOT) so it can't flood the tail",
        ),
        start: str | None = Query(default=None),
        end: str | None = Query(default=None),
        contract: str | None = Query(default=None),
        strategy: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=2000),
        overrides_only: bool = Query(default=False),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        events = read_audit_trail(
            project_root,
            event_type=event_type,
            exclude_event_type=exclude_event_type,
            start=start,
            end=end,
            contract=contract,
            strategy=strategy,
            limit=limit,
            overrides_only=overrides_only,
        )
        return {"events": events, "count": len(events)}

    # -- Audit trail summary (window-scoped, row-limit-independent) ----------

    @router.get("/api/audit-trail/summary")
    async def api_audit_trail_summary(
        window: str = Query(
            default="24h",
            description="Rolling window ending now, e.g. '24h' or '7d' (max 31d).",
        ),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Server-side audit counts over an explicit window.

        The Audit-page tiles (overrides / kill switches / rejected orders /
        blocked risk checks) are computed here over the whole live trail plus
        any overlapping gz archives, so they no longer depend on the 500-row
        table tail that spans only ~10 minutes at production volume (dashboard
        audit 2026-06-09, finding A1).
        """
        try:
            window_seconds = _parse_audit_window(window)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Route-level TTL cache (audit-strip-blank-loading P2): serve from
        # cache when available so the summary strip renders instantly on
        # repeated page opens.  The window string is the cache key so the
        # two UI toggle values ("24h" / "7d") never collide.
        cached = _AUDIT_SUMMARY_CACHE.get(window)
        if cached is not None:
            return cached
        # Cold path — scan the live file + gz archives (blocking IO/CPU).
        result = await asyncio.to_thread(
            summarize_audit_trail, project_root, window_seconds=window_seconds
        )
        _AUDIT_SUMMARY_CACHE.set(window, result)
        return result

    # -- LLM ask -------------------------------------------------------------

    @router.post("/api/llm/ask")
    async def api_llm_ask(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Wrap llm_nlq.answer for a browser-driven ChatOps panel.

        Body: ``{"question": "...", "model": "...", "max_tool_calls": 3}``.
        Returns the same shape as :class:`sibyl.monitoring.llm_nlq.Answer`
        plus an ``elapsed_ms`` field.
        """
        question = (body.get("question") or "").strip()
        if not question:
            raise HTTPException(status_code=400, detail="question is required")
        model = body.get("model")
        # Server-side cap on tool-call rounds: prevents an authenticated
        # ANALYST from tying up the local Ollama with N nested tool calls.
        # Default 3, max 5.
        max_calls = max(1, min(int(body.get("max_tool_calls") or 3), 5))

        try:
            from sibyl.monitoring.llm_nlq import DEFAULT_MODEL, answer

            t0 = asyncio.get_event_loop().time()
            ans = await answer(
                question,
                model=model or DEFAULT_MODEL,
                max_tool_calls=max_calls,
            )
            elapsed_ms = int((asyncio.get_event_loop().time() - t0) * 1000)
            return {
                "text": ans.text,
                "citations": ans.citations,
                "grafana_link": ans.grafana_link,
                "tool_call_count": ans.tool_call_count,
                "error": ans.error,
                "elapsed_ms": elapsed_ms,
            }
        except Exception as exc:  # noqa: BLE001 — never crash the dashboard
            logger.exception("/api/llm/ask failed")
            return {
                "text": f"backend error: {exc}",
                "citations": [],
                "grafana_link": None,
                "tool_call_count": 0,
                "error": _safe_error(exc),
                "elapsed_ms": 0,
            }

    # -- ADMIN-required mutating endpoints -----------------------------------

    @router.post("/api/portal/devices")
    async def api_register_device(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Register an APNs device token from the sibyl-ios companion app."""
        token = (body.get("token") or "").strip()
        platform = (body.get("platform") or "ios").strip()[:16]
        app = (body.get("app") or "sibyl-ios").strip()[:32]
        if not re.fullmatch(r"[0-9a-fA-F]{32,200}", token):
            raise HTTPException(status_code=400, detail="valid hex device token required")
        try:
            from sibyl.push.device_store import DeviceStore

            DeviceStore().register(token, platform=platform, app=app)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            logger.exception("device register failed")
            return {"ok": False, "error": _safe_error(exc)}

    @router.post("/api/portal/halt-strategy")
    async def api_halt_strategy(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Halt a strategy via the kill-switch file mechanism."""
        strategy = (body.get("strategy") or "").strip()
        reason = (body.get("reason") or "manual_halt_via_portal").strip()
        if not strategy:
            raise HTTPException(status_code=400, detail="strategy is required")
        if not _STRATEGY_NAME_RE.match(strategy):
            raise HTTPException(
                status_code=400,
                detail="strategy must be alphanumeric + _-.; max 64 chars",
            )
        cooldown = _check_halt_cooldown(strategy, "halt")
        if cooldown is not None:
            # Audit 2026-05-02 M4: include the standard ``Retry-After``
            # header so reverse proxies / browsers / scripts get a
            # structured retry window, not just a free-form detail string.
            raise HTTPException(
                status_code=429,
                detail=f"halt rate-limited; retry in {cooldown}s",
                headers={"Retry-After": str(cooldown)},
            )
        try:
            from sibyl.monitoring.audit_trail import AuditTrail
            from sibyl.monitoring.strategy_kill_switch import halt_file

            halt_file(strategy, reason)
            try:
                AuditTrail.get_instance().log_operator_override(
                    override_type="kill_switch_manual",
                    reason=f"halt {strategy}: {reason}",
                    context={"action": "halt", "strategy": strategy},
                )
            except Exception:  # noqa: BLE001 — audit should never block
                logger.warning("audit log of halt failed", exc_info=True)
            await get_event_bus().publish(
                {"event": "kill_switch_change", "strategy": strategy, "halted": True}
            )
            # The file is written; say what it does (B1). A book's trader does not
            # read it (books.halt_reader), so the answer says so instead of a bare
            # "halted". Any other key keeps the plain answer.
            from sibyl.monitoring.books import book_for_strategy

            book = book_for_strategy(strategy)
            result: dict[str, Any] = {"ok": True, "strategy": strategy, "halted": True}
            if book is not None and book.halt_result is not None:
                result.update(
                    {"effect": "none", "halt_reader": book.halt_reader, "note": book.halt_result}
                )
            return result
        except Exception as exc:  # noqa: BLE001
            logger.exception("halt failed")
            return {"ok": False, "error": _safe_error(exc)}

    @router.post("/api/portal/clear-killswitch")
    async def api_clear_killswitch(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Clear an active kill switch (operator override).

        Refused (409) for a ``ruin`` latch, which only the CLI's ``--ruin``
        acknowledgment clears; asked before the rate limit as well, so it spends none.

        Refused (409) for a weather book (``check_r3.BOOKS``). ``clear_halt`` itself
        refuses one for every caller (PR-S); this endpoint asks the same
        ``weather_clear_refusal`` first only so the refusal comes before the rate limit
        and spends none. A daily-limit trip resets through #2501's gated path, and any
        other weather trip or halt is an operator's decision, made by hand.
        """
        strategy = (body.get("strategy") or "").strip()
        reason = (body.get("reason") or "operator_cleared_via_portal").strip()
        if not strategy:
            raise HTTPException(status_code=400, detail="strategy is required")
        if not _STRATEGY_NAME_RE.match(strategy):
            raise HTTPException(
                status_code=400,
                detail="strategy must be alphanumeric + _-.; max 64 chars",
            )
        from sibyl.monitoring.strategy_kill_switch import (
            ruin_clear_refusal,
            weather_clear_refusal,
        )

        weather_refusal = weather_clear_refusal(strategy)
        if weather_refusal is not None:
            raise HTTPException(status_code=409, detail=weather_refusal)
        # Asked before the cooldown too, so a refused ruin clear spends no rate limit.
        ruin_refusal = ruin_clear_refusal(strategy)
        if ruin_refusal is not None:
            raise HTTPException(status_code=409, detail=ruin_refusal)
        cooldown = _check_halt_cooldown(strategy, "clear")
        if cooldown is not None:
            raise HTTPException(
                status_code=429,
                detail=f"clear rate-limited; retry in {cooldown}s",
                headers={"Retry-After": str(cooldown)},
            )
        try:
            from sibyl.monitoring.audit_trail import AuditTrail
            from sibyl.monitoring.strategy_kill_switch import RuinClearRefused, clear_halt

            try:
                cleared = clear_halt(strategy, reason)
            except RuinClearRefused as exc:
                # A ruin latch is cleared only by the CLI's --ruin acknowledgment.
                raise HTTPException(status_code=409, detail=str(exc)) from None
            try:
                AuditTrail.get_instance().log_operator_override(
                    override_type="kill_switch_manual",
                    reason=f"clear {strategy}: {reason}",
                    context={"action": "clear", "strategy": strategy, "cleared": cleared},
                )
            except Exception:  # noqa: BLE001
                logger.warning("audit log of clear failed", exc_info=True)
            await get_event_bus().publish(
                {"event": "kill_switch_change", "strategy": strategy, "halted": False}
            )
            return {"ok": True, "strategy": strategy, "cleared": cleared}
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("clear failed")
            return {"ok": False, "error": _safe_error(exc)}

    @router.post("/api/portal/approve-rec")
    async def api_approve_rec(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Approve or reject a pending TradeRecommendation.

        Body: ``{"request_id": "...", "action": "approve|reject", "notes": "..."}``.
        Status moves through the queue on disk; broker fill is the
        operator's CLI step (sibyl rec approve still routes orders).
        """
        rid = (body.get("request_id") or "").strip()
        action = (body.get("action") or "").strip().lower()
        notes = (body.get("notes") or "").strip()
        if not rid:
            raise HTTPException(status_code=400, detail="request_id is required")
        if action not in ("approve", "reject"):
            raise HTTPException(status_code=400, detail="action must be approve|reject")

        try:
            from sibyl.monitoring.audit_trail import AuditTrail
            from sibyl.monitoring.recommendations import RecommendationQueue

            q = RecommendationQueue()
            new_status = "approved" if action == "approve" else "rejected"
            rec = q.mark(rid, new_status, notes=notes)  # type: ignore[arg-type]
            if rec is None:
                return {"ok": False, "error": f"rec not found: {rid}"}
            try:
                AuditTrail.get_instance().log_operator_override(
                    override_type="rec_decision",
                    reason=f"{action} {rid}: {notes}",
                    context={
                        "request_id": rid,
                        "action": action,
                        "strategy": rec.strategy,
                        "ticker": rec.ticker,
                    },
                )
            except Exception:  # noqa: BLE001
                logger.warning("audit log of rec decision failed", exc_info=True)
            decided_event = (
                "recommendation_pending" if new_status == "pending" else "recommendation_decided"
            )
            await get_event_bus().publish(
                {
                    "event": decided_event,
                    "request_id": rid,
                    "status": new_status,
                }
            )
            return {"ok": True, "request_id": rid, "status": new_status}
        except Exception as exc:  # noqa: BLE001
            logger.exception("approve_rec failed")
            return {"ok": False, "error": _safe_error(exc)}

    @router.post("/api/portal/promote")
    async def api_portal_promote(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Queue a PROMOTE chat-action awaiting Telegram confirmation.

        Body: ``{"model_id": "...", "target_status": "production|canary|...",
        "current_status": "...", "reason": "...", "expires_in_seconds": 900}``.

        Does NOT mutate the model registry directly — the registry change
        happens when the chat-ops PROMOTE consumer sees a confirmed row
        (``sibyl chatops consume promote`` or the chatops timer). This is
        the request side; the resolver is ``/api/portal/chatops/actions/``
        ``{action_id}/resolve``.
        """
        model_id = (body.get("model_id") or "").strip()
        target_status = (body.get("target_status") or "").strip()
        if not model_id:
            raise HTTPException(status_code=400, detail="model_id is required")
        if not target_status:
            raise HTTPException(status_code=400, detail="target_status is required")
        current_status = (body.get("current_status") or "").strip()
        reason = (body.get("reason") or "").strip()
        try:
            expires_in = int(body.get("expires_in_seconds") or 900)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail="expires_in_seconds must be an integer"
            ) from exc
        if expires_in <= 0:
            raise HTTPException(status_code=400, detail="expires_in_seconds must be > 0")

        payload: dict[str, Any] = {"model_id": model_id, "target_status": target_status}
        if current_status:
            payload["current_status"] = current_status
        if reason:
            payload["reason"] = reason
        # Pass through optional metrics so the Telegram card and the
        # consumer's audit row carry the gate evidence.
        for k in ("mean_ic", "deflated_sharpe", "consecutive_lead_rounds"):
            if k in body and body[k] is not None:
                payload[k] = body[k]

        try:
            from sibyl.chat_ops.actions import ChatActions
            from sibyl.learning.operator_model import annotate_promotion_payload
            from sibyl.monitoring.audit_trail import AuditTrail

            # Advisory operator-approval prediction (never auto-confirms).
            annotate_promotion_payload(payload)
            bus = get_event_bus()
            ca = ChatActions(event_hook=bus.publish_sync)
            action_id = ca.request("PROMOTE", payload, expires_in_seconds=expires_in)
            try:
                AuditTrail.get_instance().log_operator_override(
                    override_type="promote_request",
                    reason=f"promote {model_id} → {target_status}: {reason or 'via_portal'}",
                    context={
                        "action_id": action_id,
                        "model_id": model_id,
                        "target_status": target_status,
                    },
                )
            except Exception:  # noqa: BLE001 — audit must never block
                logger.warning("audit log of promote request failed", exc_info=True)
            return {
                "ok": True,
                "action_id": action_id,
                "model_id": model_id,
                "target_status": target_status,
                "expires_in_seconds": expires_in,
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("promote request failed")
            return {"ok": False, "error": _safe_error(exc)}

    @router.post("/api/portal/deprecate")
    async def api_portal_deprecate(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Queue a DEPRECATE chat-action awaiting Telegram confirmation.

        Body: ``{"model_id": "...", "reason": "...",
        "expires_in_seconds": 900}``.

        Mirrors :func:`api_portal_promote` but transitions a model the
        opposite direction (active → deprecated). The chat-ops consumer
        applies the registry transition on confirm; this endpoint only
        creates the request.
        """
        model_id = (body.get("model_id") or "").strip()
        if not model_id:
            raise HTTPException(status_code=400, detail="model_id is required")
        reason = (body.get("reason") or "").strip()
        try:
            expires_in = int(body.get("expires_in_seconds") or 900)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail="expires_in_seconds must be an integer"
            ) from exc
        if expires_in <= 0:
            raise HTTPException(status_code=400, detail="expires_in_seconds must be > 0")

        payload: dict[str, Any] = {"model_id": model_id, "target_status": "deprecated"}
        if reason:
            payload["reason"] = reason

        try:
            from sibyl.chat_ops.actions import ChatActions
            from sibyl.monitoring.audit_trail import AuditTrail

            bus = get_event_bus()
            ca = ChatActions(event_hook=bus.publish_sync)
            action_id = ca.request("DEPRECATE", payload, expires_in_seconds=expires_in)
            try:
                AuditTrail.get_instance().log_operator_override(
                    override_type="deprecate_request",
                    reason=f"deprecate {model_id}: {reason or 'via_portal'}",
                    context={"action_id": action_id, "model_id": model_id},
                )
            except Exception:  # noqa: BLE001 — audit must never block
                logger.warning("audit log of deprecate request failed", exc_info=True)
            return {
                "ok": True,
                "action_id": action_id,
                "model_id": model_id,
                "expires_in_seconds": expires_in,
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("deprecate request failed")
            return {"ok": False, "error": _safe_error(exc)}

    # -- CI/CD live data (Phase L.10 follow-up) ------------------------------

    # -- Unified portfolio NAV (paper + live broker) -------------------------

    @router.get("/api/portal/portfolio/nav")
    def api_portal_portfolio_nav(
        window_h: int = Query(default=168, ge=1, le=720),
        curve: bool = Query(default=True),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """The whole book's worth — one number the headline + Live chart can trust.

        Folds sources that previously never met on one surface, across three
        realness tiers keyed on ``account`` prefix (2026-07-17 Task 6):
          * paper-book equity (``read_paper_states`` — books own their positions),
          * broker-paper cash + marked value (``broker_balances`` /
            ``positions_ledger``, ``broker-paper:*`` accounts — a real broker
            connection, e.g. Alpaca, holding SIMULATED money),
          * live-broker cash (``broker_balances``, ``live:*`` accounts),
          * marked live position value (``positions_ledger``, ``live:*`` accounts).

        ``live_cash_cents``/``live_value_cents`` mean real capital only;
        ``broker_paper_cash_cents``/``broker_paper_value_cents`` carry the
        broker-paper tier so a consumer never has to guess which ``live:``-ish
        row is actually real money.

        ``curve`` returns the equity time-series: the persisted
        ``portfolio_nav_history`` once it has ≥2 points in-window (the true total),
        otherwise a curve reconstructed from the existing paper ``pnl_history`` with
        the live cash+value held as a flat pedestal — so the chart is real from the
        first load instead of a flat line off one zero-fill book.

        Day-P&L is the whole-book now-minus-day-open once history spans a day
        boundary (``day_pnl_source: "total"``), else the paper-only proxy
        (``"paper"``).
        """
        return _read_portfolio_nav(reader, window_h=window_h, curve=curve)

    # -- Positions ledger (P1.7 — unified positions view) --------------------

    @router.get("/api/portal/positions/ledger")
    async def api_portal_positions_ledger(
        domain: str | None = Query(default=None),
        account: str | None = Query(default=None),
        open_only: bool = Query(default=True),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Unified positions view — single source of truth across brokers + paper.

        Backs the dashboard's "where am I" surface. Reads from
        ``positions_ledger`` (populated every 10 min by the
        positions-reconcile cron + the Alpaca/Kalshi/paper reconcilers).

        Query params:
            domain: filter by domain (equities, crypto, economics, ...).
            account: filter by account (paper:equities, live:equities-alpaca,
                broker-paper:equities-alpaca, ...). The Alpaca prefix derives
                from AlpacaClient.is_paper — live: means real money.
            open_only: True (default) excludes rows where local_qty AND
                broker_qty are both 0 — closed positions kept as history.

        Response shape:
            {
              "positions": [Position.to_dict(), ...],
              "summary": {
                "n_positions": int,
                "by_account": {<account>: int},
                "by_domain":  {<domain>: int},
                "total_basis_cents": int,
                "drift_breach_count": int,
              },
            }
        """
        from sibyl.positions.drift import DriftEvaluator
        from sibyl.positions.ledger import PositionsLedger, position_value_cents
        from sibyl.positions.reconcilers.base import ABSENT_REASON, REFUSED_EMPTY_REASON

        ledger = PositionsLedger()
        rows = ledger.snapshot(domain=domain, account=account, open_only=open_only)
        positions_out = [r.to_dict() for r in rows]

        by_account: dict[str, int] = {}
        by_domain: dict[str, int] = {}
        total_basis = 0
        # #2508: open rows the last complete broker snapshot omitted (stamped by
        # the reconciler; closed rows are not open, so they are not counted). A
        # stamp from a REFUSED empty snapshot is not a finding of absence: the
        # broker returned no positions and the run declined to judge, so those
        # rows are counted apart and never shown as "not held by the broker".
        n_absent = 0
        absent_value = 0
        absent_gross = 0
        n_refused_empty = 0
        refused_empty_accounts: set[str] = set()
        oldest_reconciled: datetime | None = None
        newest_reconciled: datetime | None = None
        for r in rows:
            by_account[r.account] = by_account.get(r.account, 0) + 1
            by_domain[r.domain] = by_domain.get(r.domain, 0) + 1
            total_basis += r.local_basis_cents
            stamp = (r.extras or {}).get(ABSENT_REASON)
            if r.local_qty > 0 and isinstance(stamp, dict) and stamp:
                if "refused" in stamp or stamp.get("reason") == REFUSED_EMPTY_REASON:
                    n_refused_empty += 1
                    refused_empty_accounts.add(r.account)
                else:
                    n_absent += 1
                    # side-signed like the rows' market_value_cents (#2509): the net is
                    # deliberate, a short ghost is a liability; the gross is beside it
                    value = position_value_cents(r.side, r.mark_cents or 0, r.local_qty)
                    absent_value += value
                    absent_gross += abs(value)
            # Track BOTH the oldest and the newest broker reconcile across rows.
            # `reconcile_age_s` — the front-end's "is the reconcile job alive?"
            # freshness — derives from the NEWEST: the last time the job touched
            # ANY position is its heartbeat. Using the OLDEST (audit H9's original
            # intent) false-trips "stale" when a single long-held / untouched
            # position (e.g. a name the reconciler doesn't re-mark) ages past the
            # threshold while the job ran seconds ago — a standing red alarm that
            # trains the operator to ignore it (2026-07-10 UX audit). A genuinely
            # dead job still trips: with no reconciles landing, the newest ages too.
            ts_r = r.broker_reconciled_ts
            if ts_r is not None:
                if oldest_reconciled is None or ts_r < oldest_reconciled:
                    oldest_reconciled = ts_r
                if newest_reconciled is None or ts_r > newest_reconciled:
                    newest_reconciled = ts_r
        reconcile_age_s: float | None = None
        if newest_reconciled is not None:
            ts = newest_reconciled
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            reconcile_age_s = round((datetime.now(UTC) - ts).total_seconds(), 1)

        # Drift summary — separate evaluator so the policy stays the
        # source of truth (the ledger has the raw drift columns but
        # doesn't know what counts as a *real* breach).
        drift_report = DriftEvaluator().evaluate()
        return {
            "positions": positions_out,
            "summary": {
                "n_positions": len(rows),
                "by_account": by_account,
                "by_domain": by_domain,
                "total_basis_cents": total_basis,
                "drift_breach_count": len(drift_report.breaches),
                "drift_breaches": [b.to_dict() for b in drift_report.breaches],
                "n_absent_at_broker": n_absent,
                "absent_at_broker_value_cents": absent_value,
                "absent_at_broker_gross_value_cents": absent_gross,
                "n_refused_empty_snapshot": n_refused_empty,
                "refused_empty_snapshot_accounts": sorted(refused_empty_accounts),
                # reconcile_age_s = age of the NEWEST reconcile (job heartbeat);
                # the front-end greys/flags the page when it exceeds the ~10-min
                # cadence. oldest_broker_reconciled_ts stays as the secondary
                # "stalest position" detail — one untouched name is not a dead job.
                "oldest_broker_reconciled_ts": (
                    oldest_reconciled.isoformat() if oldest_reconciled else None
                ),
                "newest_broker_reconciled_ts": (
                    newest_reconciled.isoformat() if newest_reconciled else None
                ),
                "reconcile_age_s": reconcile_age_s,
            },
        }

    @router.get("/api/portal/balances")
    async def api_portal_balances(
        account: str | None = Query(default=None),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Broker cash balances — the cash side of the Positions page (audit H3/M3).

        Reads from ``broker_balances`` (one row per (account, broker), refreshed by
        the positions-reconcile job's balance pass). Pairs with the positions ledger
        so the dashboard shows held + worth + CASH per account. ``reconcile_age_s``
        ages the oldest reading so a stale/dead refresh is visible.
        """
        from sibyl.positions.balances import BalancesLedger

        rows = BalancesLedger().snapshot(account=account)
        by_account: dict[str, int] = {}
        total_cash = 0
        oldest: datetime | None = None
        for r in rows:
            by_account[r.account] = by_account.get(r.account, 0) + r.cash_cents
            total_cash += r.cash_cents
            ts = r.reconciled_ts
            if ts is not None:
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                if oldest is None or ts < oldest:
                    oldest = ts
        reconcile_age_s = round((datetime.now(UTC) - oldest).total_seconds(), 1) if oldest else None
        return {
            "balances": [r.to_dict() for r in rows],
            "summary": {
                "n_balances": len(rows),
                "by_account": by_account,
                "total_cash_cents": total_cash,
                "oldest_reconciled_ts": oldest.isoformat() if oldest else None,
                "reconcile_age_s": reconcile_age_s,
            },
        }

    @router.get("/api/portal/paper_trading")
    async def api_portal_paper_trading(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Unified paper-trading rollup — single source of truth across all books.

        Joins:
          * ``DashboardDataReader.read_paper_states()`` for per-book NAV /
            realized + unrealized PnL / pnl_history sparkline / open
            positions count / kill-switch state.
          * Day-over-day and week-over-week PnL derived from each book's
            ``pnl_history`` array (NY trading-day boundary).
          * Per-book soak verdict from
            :class:`sibyl.monitoring.paper_soak.PaperSoakProgress` so the
            operator can see which books are inside the ADR-004 promotion
            clock at a glance.

        Per the 2026-05-21 paper-trading audit (Phase 2 / Gap G1, G6).
        Backs the ``#paper-trading`` portal page; the page expands a row
        to ``/api/portal/positions/ledger?account=paper:<domain>`` for
        position detail and ``/api/trades`` for the activity tape.
        """
        try:
            states = reader.read_paper_states()
        except Exception as exc:  # noqa: BLE001 — never crash the dashboard
            logger.warning("paper_trading: read_paper_states failed: %s", exc)
            return {"rows": [], "summary": {}, "error": _safe_error(exc)}

        # Soak progress — optional, may be empty if the table is unreachable.
        soak_by_domain: dict[str, str] = {}
        try:
            from sibyl.monitoring.paper_soak import PaperSoakProgress

            for r in PaperSoakProgress().report_all():
                d = PaperSoakProgress.to_dict(r)
                domain_key = d.get("domain")
                verdict = d.get("gate_verdict")
                if domain_key and verdict:
                    soak_by_domain[domain_key] = verdict
        except Exception as exc:  # noqa: BLE001
            logger.debug("paper_trading: soak progress unavailable: %s", exc)

        # Build per-book rows. We expose only the fields the UI needs;
        # the full state stays in ``/api/trading`` for compatibility.
        rows: list[dict[str, Any]] = []
        total_nav = 0
        total_day_pnl = 0
        n_halted = 0
        for s in states:
            pnl_history = s.get("pnl_history") or []
            equity = int(s.get("equity_cents") or 0)
            initial = int(s.get("initial_equity_cents") or 0)
            # Day / week PnL derived from pnl_history. The first entry
            # older than `cutoff` is the reference equity; current minus
            # reference = window PnL. Falls back to 0 on insufficient
            # history (a freshly-started book). ts is an ISO-8601 string,
            # parsed via the shared pnl_history helper (CRITICAL-1 fix —
            # the old inline float(ts) silently dropped every row and
            # collapsed all windows to the all-time figure).
            import time as _t

            from sibyl.monitoring.pnl_history import state_window_pnl_cents
            from sibyl.positions import nav as navmod

            now_s = _t.time()

            def _pnl_window(
                seconds: int, state: dict[str, Any] = s
            ) -> tuple[int | None, dict[str, Any]]:
                # R1: None when the retained history cannot cover the window (a
                # PnLTracker keeps 10,000 samples, ~6.9 d), never the first sample's
                # fallback that made Wk == Mo, and None when the book's writer stopped
                # (fold-1: a dead book's frozen equity is not a covered $0); the
                # coverage says why. A value ledger's windows run on its whole NAV
                # series. One rule with `sibyl paper status` (fold-2).
                return state_window_pnl_cents(state, seconds, now_s)

            # Day P&L uses the canonical NY-midnight-anchored computation (the
            # single SoT the Live page + portal.js also use), NOT a rolling-24h
            # window — pre-fix the three pages each used a different convention
            # so the headline disagreed ($331 / $342 / $346) (ADR-013). Per-book
            # paper_day_pnl_cents([s]) sums to paper_day_pnl_cents(states), so
            # rows and the summary total stay internally consistent too.
            day_pnl = navmod.paper_day_pnl_cents([s])
            wk_pnl, wk_cov = _pnl_window(7 * 24 * 3600)
            mo_pnl, mo_cov = _pnl_window(30 * 24 * 3600)

            domain = s.get("domain") or ""
            row = {
                "book": s.get("label") or s.get("version") or s.get("file"),
                "domain": domain,
                "model_id": s.get("version") or "",
                "bankroll_cents": initial,
                "nav_cents": equity,
                "realized_pnl_cents": int(s.get("realized_pnl_cents") or 0),
                "cumulative_fees_cents": int(s.get("cumulative_fees_cents") or 0),
                "gross_pnl_cents": int(s.get("realized_pnl_cents") or 0)
                + int(s.get("cumulative_fees_cents") or 0),
                "unrealized_pnl_cents": int(s.get("unrealized_pnl_cents") or 0),
                "day_pnl_cents": day_pnl,
                "wk_pnl_cents": wk_pnl,
                "mo_pnl_cents": mo_pnl,
                "wk_coverage": wk_cov,
                "mo_coverage": mo_cov,
                # What Sharpe / Max DD span: the retained history, stated (R1).
                "metrics_coverage": s.get("metrics_coverage"),
                "n_positions": int(s.get("open_positions") or 0),
                # The book's tri-state status (B1 fold-3, MUST 5 end to end): HALTED,
                # ARMED, unknown or "no kill switch", never "armed" by default.
                "kill_switch_active": s.get("kill_switch_latch") is True,
                "kill_switch_status": s.get("kill_switch_status"),
                "state_age_s": s.get("state_age_s"),
                "soak_verdict": soak_by_domain.get(domain),
                "sharpe": s.get("sharpe"),
                "sortino": s.get("sortino"),
                "max_drawdown_pct": s.get("max_drawdown_pct"),
                "trade_count": int(s.get("trade_count") or 0),
                "win_rate": s.get("win_rate"),
                # Sparkline source — the book's whole equity trajectory,
                # evenly downsampled to <=50 points. Pre-fix it plotted the last
                # 50 RAW points, which for a low-frequency book is a flat recent
                # plateau even when the book moved earlier in the day — e.g.
                # economics showed a -$88 DAY P&L next to a flat line because the
                # loss (history point 291/608) was older than the last 50 samples.
                # Sampling the full series keeps that move visible while staying
                # cheap; flat books stay flat (a few distinct equity levels).
                "sparkline": _downsample_equity(pnl_history),
            }
            unreadable = s.get("state_unreadable")
            row["state_unreadable"] = unreadable
            if unreadable:
                # R1 fold-3 MUST 2: a book whose state could not be read claims no
                # number (absent from its state, never the 0 the casts above made);
                # its latch and status are still its own.
                for key in (
                    "bankroll_cents",
                    "nav_cents",
                    "realized_pnl_cents",
                    "cumulative_fees_cents",
                    "gross_pnl_cents",
                    "unrealized_pnl_cents",
                    "day_pnl_cents",
                    "n_positions",
                    "trade_count",
                ):
                    row[key] = None
            rows.append(row)
            total_nav += equity
            total_day_pnl += day_pnl
            if row["kill_switch_active"]:
                n_halted += 1

        # Week / month totals (R1): a sum over books that all cover the window, or
        # None with the books that do not; never an uncovered book added as zero.
        def _total(key: str) -> tuple[int | None, list[str]]:
            uncovered = [str(r["book"]) for r in rows if r[key] is None]
            if uncovered:
                return None, uncovered
            return sum(int(r[key]) for r in rows), []

        total_wk, wk_uncovered = _total("wk_pnl_cents")
        total_mo, mo_uncovered = _total("mo_pnl_cents")

        from sibyl.monitoring.books import KS_ARMED, KS_NONE, KS_UNKNOWN

        statuses = [r["kill_switch_status"] for r in rows]
        # A NAV / day total over books whose state could not be read is no total
        # (R1 fold-3 MUST 2): None, with the books named, as Wk / Mo do.
        unreadable_books = [str(r["book"]) for r in rows if r["state_unreadable"]]
        summary = {
            "total_nav_cents": None if unreadable_books else total_nav,
            "total_day_pnl_cents": None if unreadable_books else total_day_pnl,
            "unreadable": unreadable_books,
            "total_wk_pnl_cents": total_wk,
            "total_mo_pnl_cents": total_mo,
            "wk_uncovered": wk_uncovered,
            "mo_uncovered": mo_uncovered,
            "n_books": len(rows),
            # ARMED only: a book whose latch is unknown, or that has no kill switch,
            # is never counted armed (B1 fold-3).
            "n_books_armed": statuses.count(KS_ARMED),
            "n_books_unknown": statuses.count(KS_UNKNOWN),
            "n_books_no_kill_switch": statuses.count(KS_NONE),
            "n_halted": n_halted,
        }
        return {"rows": rows, "summary": summary}

    @router.get("/api/portal/validator_progress")
    async def api_portal_validator_progress(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-model_id Brier rollup from the validator outcomes ledger.

        Reads ``data/validator_outcomes.jsonl`` (written by
        :class:`sibyl.trading.validator_outcome_ledger.ValidatorOutcomeRecorder`
        on every settlement). Computes per-(model_id, architecture) Brier
        score over 7-day and 30-day windows.

        This is the "are we making progress?" surface for cohort shadow
        traders — the v17 crypto cohort (TFT/Mamba/iTransformer/KAN/
        WaveNet) emits decisions with ``model_id=crypto_<arch>_v17``;
        production crypto emits with ``model_id=crypto_v16b``. Ranking
        them lets the operator see who's pulling ahead.

        Per the 2026-05-21 paper-trading audit, Phase 5.
        """
        try:
            from sibyl.trading.validator_outcome_ledger import load_outcomes
        except Exception as exc:  # noqa: BLE001
            return {"rows": [], "error": f"loader import failed: {exc}"}

        from datetime import UTC, datetime, timedelta

        now = datetime.now(tz=UTC)
        cutoff_7d = now - timedelta(days=7)
        cutoff_30d = now - timedelta(days=30)

        try:
            # Bounded to the 30d window this endpoint aggregates (rows older
            # than cutoff_30d never entered either bucket) — a request-path
            # read must not replay the full ledger history, and with the
            # jsonl-rotation archives in play an unfiltered read would.
            rows_raw = load_outcomes(settled_since=cutoff_30d)
        except Exception as exc:  # noqa: BLE001
            logger.warning("validator_progress: load_outcomes failed: %s", exc)
            return {"rows": [], "error": _safe_error(exc)}

        # Accumulators per model_id.
        agg: dict[str, dict[str, Any]] = {}

        def _parse_ts(s: Any) -> datetime | None:
            if not s:
                return None
            try:
                dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt
            except (ValueError, TypeError):
                return None

        for row in rows_raw:
            model_id = row.get("model_id") or "unattributed"
            settled_at = _parse_ts(row.get("settled_at"))
            if settled_at is None:
                continue
            predicted_prob = row.get("signal_predicted_prob")
            outcome_yes = row.get("actual_outcome_yes")
            if predicted_prob is None or outcome_yes is None:
                continue
            try:
                p = float(predicted_prob)
                y = 1.0 if bool(outcome_yes) else 0.0
            except (TypeError, ValueError):
                continue
            brier = (p - y) ** 2

            bucket = agg.setdefault(
                model_id,
                {
                    "model_id": model_id,
                    "architecture": _infer_architecture(model_id),
                    "n_7d": 0,
                    "brier_sum_7d": 0.0,
                    "n_30d": 0,
                    "brier_sum_30d": 0.0,
                },
            )
            if settled_at >= cutoff_30d:
                bucket["n_30d"] += 1
                bucket["brier_sum_30d"] += brier
                if settled_at >= cutoff_7d:
                    bucket["n_7d"] += 1
                    bucket["brier_sum_7d"] += brier

        rows: list[dict[str, Any]] = []
        for b in agg.values():
            brier_7d = (b["brier_sum_7d"] / b["n_7d"]) if b["n_7d"] > 0 else None
            brier_30d = (b["brier_sum_30d"] / b["n_30d"]) if b["n_30d"] > 0 else None
            rows.append(
                {
                    "model_id": b["model_id"],
                    "architecture": b["architecture"],
                    "n_7d": b["n_7d"],
                    "brier_7d": brier_7d,
                    "n_30d": b["n_30d"],
                    "brier_30d": brier_30d,
                }
            )

        # Rank by 30d Brier (lower = better). Models with no 30d sample
        # sort to the bottom.
        rows.sort(key=lambda r: r["brier_30d"] if r["brier_30d"] is not None else 9.99)
        for i, r in enumerate(rows, start=1):
            r["rank_30d"] = i if r["brier_30d"] is not None else None

        return {"rows": rows, "n_models": len(rows)}

    @router.get("/api/portal/crypto-flywheel")
    async def api_portal_crypto_flywheel(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Crypto bracket flywheel funnel: is the closed loop flowing?

        Per-challenger decisions-in → settled-outcomes → band-prediction IC,
        plus pending-settlement (decided contracts with no outcome yet — the
        early warning that the PR4 settlement poller is missing Kalshi's ~2-3d
        result window). Read-only over the two JSONL ledgers + the tournament
        scorer. Companion to ``/api/portal/validator_progress`` (which ranks by
        Brier); this one shows the funnel + lag for the v17 cohort.

        Memoised (5 min single-flight) and run OFF the event loop: the underlying
        ``compute_flywheel_status`` is ~30 s of blocking CPU (scorer + JSONL
        iteration), so uncached-and-inline it froze the whole dashboard. A
        transient failure is returned but NOT cached (the loader raises, the
        route synthesises the soft-fail).
        """
        try:
            return await _CRYPTO_FLYWHEEL_CACHE.get_or_load(
                "crypto-flywheel", _build_crypto_flywheel
            )
        except Exception as exc:  # noqa: BLE001 — never cache a transient failure
            logger.warning("crypto_flywheel: compute failed: %s", exc)
            return {"domain": "crypto", "challengers": [], "error": _safe_error(exc)}

    async def _build_crypto_flywheel() -> dict[str, Any]:
        """Run the ~30s ``compute_flywheel_status`` in a worker thread so it never
        blocks the event loop; raises on failure so the cache skips it.

        Everything CPU — the scorer, the JSONL walk, AND ``to_dict()`` — runs
        inside the one ``to_thread`` call so nothing lands back on the loop.
        ``generated_at`` stamps when the (up-to-5-min-cached) snapshot was
        computed, so the pulse widget can show its age rather than implying
        real-time freshness.
        """
        from datetime import UTC, datetime

        from sibyl.domains.crypto.flywheel_status import compute_flywheel_status

        model_ids = [
            "crypto_tft_v17",
            "crypto_mamba_v17",
            "crypto_itransformer_v17",
            "crypto_kan_v17",
            "crypto_wavenet_v17",
        ]

        def _compute() -> dict[str, Any]:
            as_of = datetime.now(tz=UTC).isoformat()
            payload = compute_flywheel_status(model_ids=model_ids, as_of=as_of).to_dict()
            payload["generated_at"] = as_of
            return payload

        return await asyncio.to_thread(_compute)

    @router.get("/api/portal/cicd")
    async def api_portal_cicd(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Recent workflow runs + runner pool + log tail for the CI/CD page.

        Pre-fix the page was just 4 empty Grafana iframes — useless until
        an operator manually configured the github datasource + Loki +
        Promtail. This endpoint backs a bare-Python data view with
        ``gh run list`` + the runner-pool JSON + a 30-line log tail so
        the page renders something actionable on day 1.

        2026-05-20 redesign: extended with run number/duration/actor
        and per-workflow sparkline + p95 rollups. See
        ``_read_cicd_payload`` for the shape.
        """
        return await _read_cicd_payload(project_root)

    @router.get("/api/portal/cicd/run/{run_id}")
    async def api_portal_cicd_run(
        run_id: int,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-run drill-down: job tree + failed-step log excerpt.

        Backs the modal that opens on row-click in the CI/CD page
        recent-runs table. Cached 60s per ``run_id``. Soft-fails
        with partial payload + error strings on subprocess timeout
        or auth issues so the modal stays usable when the gh CLI is
        flaky.
        """
        return await _read_cicd_run_detail(run_id)

    @router.post("/api/portal/cicd/run/{run_id}/rerun-failed")
    async def api_portal_cicd_rerun_failed(
        run_id: int,
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Re-run only the failed jobs of a workflow run (ADMIN only).

        Thin wrapper around ``gh run rerun <id> --failed``. We require
        ADMIN because re-running consumes Actions minutes + may
        trigger downstream side effects (deploy jobs, notifications).
        Returns ``{ok, message, run_id}``; the frontend invalidates
        the run-detail cache and polls the main payload for refresh.

        Refused (409) inside a merge quiet window (``merge_windows``) or when the re-run
        could still be submitting as one opens (``_RERUN_WORST_CASE``), checked on entry
        and again at the spawn; while another run is not yet completed; and for
        ``_RERUN_HOLD_S`` after a re-run was attempted (until the new attempt shows in
        the run list): the runners are shared, and CI runs one at a time. A run list or
        hold that cannot be read refuses too.

        The hold is claimed before the first await (``action_hold``, locked across
        processes). It is released only when ``gh run rerun`` definitely never ran (a
        refusal before the spawn, or a spawn that failed to start). Once it is spawned,
        every outcome keeps the hold, measured from the spawn: a timeout, a
        cancellation or a transport failure may still have queued the re-run.
        """
        import asyncio as _asyncio

        from sibyl.monitoring import action_hold

        refusal = _quiet_window_refusal("re-running CI", lookahead=_RERUN_WORST_CASE)
        token = 0.0
        if refusal is None:
            try:
                age, token = action_hold.claim("rerun", _RERUN_HOLD_S)
            except OSError as exc:
                refusal = (
                    f"refused: the one-at-a-time re-run hold cannot be read ({_safe_error(exc)})"
                )
            else:
                if age is not None:
                    refusal = (
                        f"refused: another CI re-run was requested {age:.0f}s ago and may "
                        "not show in the run list yet; CI runs one at a time"
                    )
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
        spawned = False
        try:
            refusal = await _ci_busy_refusal() or _quiet_window_refusal(
                "re-running CI", lookahead=_RERUN_WORST_CASE
            )  # the window again at the spawn: the busy check above can take 15 s
            if refusal is not None:
                raise HTTPException(status_code=409, detail=refusal)
            try:
                token = action_hold.renew("rerun")  # measured from the attempt
                spawned = True  # from here on, the re-run may have been submitted
                try:
                    proc = await _asyncio.create_subprocess_exec(
                        "gh",
                        "run",
                        "rerun",
                        str(run_id),
                        "--repo",
                        _GH_REPO,
                        "--failed",
                        stdout=_asyncio.subprocess.PIPE,
                        stderr=_asyncio.subprocess.PIPE,
                    )
                except OSError:
                    spawned = False  # gh never started: nothing was submitted
                    raise
                try:
                    _out, err_b = await _asyncio.wait_for(proc.communicate(), timeout=10.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                    return {"ok": False, "message": "gh run rerun: timeout", "run_id": run_id}
                if proc.returncode == 0:
                    # Invalidate caches so the next /api/portal/cicd poll
                    # picks up the new attempt + queued state.
                    _CICD_CACHE.clear()
                    _CICD_RUN_CACHE.clear()
                    return {"ok": True, "message": "rerun queued", "run_id": run_id}
                return {
                    "ok": False,
                    "message": err_b.decode("utf-8", errors="replace")[:200],
                    "run_id": run_id,
                }
            except FileNotFoundError:
                return {"ok": False, "message": "gh CLI not installed", "run_id": run_id}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "message": _safe_error(exc), "run_id": run_id}
        finally:
            if not spawned:
                try:
                    action_hold.release("rerun", token)
                except OSError:
                    logger.warning("re-run hold could not be released", exc_info=True)

    # -- PR fleet (Tier-1 audit, 2026-05-21) ---------------------------------
    #
    # New /prs portal page for operators running 10–20 simultaneous PRs.
    # The /cicd page is run-centric (what just executed?); /prs is
    # PR-centric (what should I steer / merge / unblock?). Both share
    # the same widget primitives + auth gate.

    @router.get("/api/portal/prs")
    async def api_portal_prs(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Open PR fleet for the /prs page: list + stat-strip rollups.

        Single ``gh pr list --json`` call with status-check rollup +
        review decision + mergeable state. Server computes stacked-PR
        relationships and the strip stats. Cached 60s.
        """
        return await _read_prs_payload()

    @router.get("/api/portal/prs/{pr_number}")
    async def api_portal_pr_detail(
        pr_number: int,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-PR drill payload: full status-check matrix + latest reviews
        + file-diff counts. Backs the click-to-drill modal on /prs.
        Cached 60s per ``pr_number``.
        """
        return await _read_pr_detail(pr_number)

    @router.post("/api/portal/prs/{pr_number}/merge")
    async def api_portal_pr_merge(
        pr_number: int,
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Squash-merge a PR (ADMIN only) through ``merge_gate.gated_merge``.

        The one gated merge, shared with the ChatOps consumer: a quiet window, the
        PANEL-VERDICT for the current head, then ``scripts/safe-merge.sh`` pinned to
        that head with an explicit ``--repo`` (see ``merge_gate``). A gate that refuses
        before anything runs answers 409 with its reason.

        Light cooldown: one merge attempt per ``_MERGE_COOLDOWN_S`` from this button
        (429 with Retry-After), since each merge is a deploy. A gate refusal spends none.

        Returns ``{ok, message, pr_number}`` (safe-merge's outcome); the frontend
        invalidates both PR caches and re-polls.
        """
        import math

        from sibyl.monitoring import action_hold

        try:
            age, token = action_hold.claim("merge", _MERGE_COOLDOWN_S)
        except OSError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"refused: the merge cooldown cannot be read ({_safe_error(exc)})",
            ) from None
        if age is not None:
            retry = max(1, math.ceil(_MERGE_COOLDOWN_S - age))
            raise HTTPException(
                status_code=429,
                detail=f"a merge was attempted {age:.0f}s ago; retry in {retry}s",
                headers={"Retry-After": str(retry)},
            )
        result = await _gated_merge(pr_number)
        if result.refused is not None:
            action_hold.release("merge", token)  # nothing ran: no cooldown spent
            raise HTTPException(status_code=409, detail=result.refused)
        if result.merged:
            _PRS_CACHE.clear()
            _PR_DETAIL_CACHE.clear()
        return {"ok": result.merged, "message": result.message, "pr_number": pr_number}

    # -- Listener health (audit 2026-05-02 D10) ------------------------------

    @router.get("/health/freshness")
    async def health_freshness() -> Any:
        """External-watcher freshness endpoint (NO auth gate).

        Reads the JSON produced by ``sibyl-post-boot-sanity.timer`` +
        the freshness sidecars from the ingest pipeline and returns:
          - 200  — all sanity checks PASS AND data freshness OK
          - 503  — at least one sanity check FAILED, OR data is stale

        Intended for an external monitor (Cloudflare healthcheck, UptimeRobot,
        ssh-from-mac cronjob) that pings without auth. NO sensitive data —
        only PASS/FAIL + count summaries. The richer per-check details live
        on the auth-gated `/api/portal/health` endpoint.

        Tier-2 audit follow-up (IR #3, 2026-05-21).
        """
        from fastapi import Response

        data_dir = project_root / "data"
        sanity_path = data_dir / "post_boot_sanity.json"
        env_perms_path = data_dir / "env_perms.json"

        body: dict[str, Any] = {
            "status": "ok",
            "checks": {},
        }
        overall_ok = True

        # post-boot-sanity
        try:
            if sanity_path.is_file():
                snap = json.loads(sanity_path.read_text())
                body["checks"]["post_boot_sanity"] = {
                    "overall": snap.get("overall", "?"),
                    "pass": snap.get("pass_count", 0),
                    "fail": snap.get("fail_count", 0),
                    "skip": snap.get("skip_count", 0),
                    "ts": snap.get("ts"),
                }
                if snap.get("overall") != "PASS":
                    overall_ok = False
            else:
                body["checks"]["post_boot_sanity"] = {"overall": "MISSING"}
                # Don't fail health just because the file is absent —
                # the timer may not have fired yet on a fresh boot.
        except (OSError, json.JSONDecodeError) as exc:
            body["checks"]["post_boot_sanity"] = {"overall": "ERROR", "error": _safe_error(exc)}
            overall_ok = False

        # env-perms (fast read, redundant with post_boot_sanity but
        # surfaces drift even if post-boot hasn't refreshed yet)
        try:
            if env_perms_path.is_file():
                snap = json.loads(env_perms_path.read_text())
                vc = snap.get("violation_count", 0)
                mlc = snap.get("malformed_line_count", 0)
                body["checks"]["env_perms"] = {
                    "violations": vc,
                    "missing": snap.get("missing_count", 0),
                    "malformed": mlc,
                    "ts": snap.get("ts"),
                }
                if vc > 0 or mlc > 0:
                    overall_ok = False
        except (OSError, json.JSONDecodeError) as exc:
            body["checks"]["env_perms"] = {"violations": -1, "error": _safe_error(exc)}

        if not overall_ok:
            body["status"] = "degraded"
            return Response(
                content=json.dumps(body),
                status_code=503,
                media_type="application/json",
            )
        return body

    @router.get("/api/portal/listener-health")
    async def api_listener_health(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Surface ChatActionsListener + AnomalyToTicketSubscriber liveness.

        The dashboard's startup hook wraps both in try/except so a PG
        outage at boot doesn't crash uvicorn — but operators were left
        with no way to tell whether the listener was actually running
        or had silently fallen back to polling. This endpoint exposes
        ``started`` (thread alive?), ``pg_available`` (LISTEN succeeded
        on the connection?), and a one-line ``mode`` summary so the
        Live page can render a green/yellow/red dot.
        """
        from sibyl.chat_ops.notify_listener import get_listener
        from sibyl.learning.anomaly_to_ticket import get_subscriber

        listener = get_listener()
        if listener is None:
            chat_state: dict[str, Any] = {
                "started": False,
                "pg_available": False,
                "mode": "not_started",
            }
        else:
            alive = listener.is_alive
            chat_state = {
                "started": alive,
                "pg_available": listener.pg_available,
                "mode": (
                    "listening"
                    if alive and listener.pg_available
                    else ("polling_fallback" if not listener.pg_available else "stopped")
                ),
            }

        sub = get_subscriber()
        anom_state: dict[str, Any] = {
            "started": sub is not None,
            "mode": "subscribed" if sub is not None else "not_started",
        }

        return {
            "chat_actions_listener": chat_state,
            "anomaly_to_ticket_subscriber": anom_state,
        }

    @router.get("/api/portal/lessons/embeddings_status")
    async def api_lessons_embeddings_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Health of the lessons-vector LanceDB sidecar.

        Surfaces the same payload as ``sibyl_lessons_search``'s
        ``embeddings`` block so the dashboard can render a green/amber/
        red tile next to the Live page's listener-health dot. Silent
        embedding outages had been the failure mode — Mac sessions would
        ask "what did we learn about kill-switch trips" and get an empty
        result while the embedding endpoint was actually down.
        """
        try:
            from sibyl.learning.lessons_vector import health_check

            return health_check()
        except Exception as exc:  # noqa: BLE001 — never break the dashboard
            from datetime import UTC, datetime

            return {
                "status": "lancedb_missing",
                "n_rows": None,
                "last_indexed_at": None,
                "checked_at": datetime.now(UTC).isoformat(),
                "detail": f"health_check import failed: {exc!s}",
            }

    # -- Risk time-series (audit visual-pass: bare-Python equity/drawdown) ---
    #
    # Phase L.10 visual review found the lower half of the Risk page was
    # 9 empty Grafana iframes — same root cause as the original CI/CD
    # page (Grafana provisioned but the panels point at queries that
    # don't have data yet). Closes by shipping the data the dashboard
    # ALREADY has via paper_*_state.json `pnl_history` arrays directly,
    # rendered as inline SVG sparklines so the page is informative on
    # day 1. The Grafana iframes stay below as the optional rich view
    # for once Prometheus is wired up.

    @router.get("/api/portal/risk/series")
    async def api_risk_series(
        days: int = Query(default=30, ge=1, le=365),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-strategy equity / drawdown / Sortino series from paper books.

        Reads every live book of the book table (``books.enumerate_books``, B1:
        the same set the Strategies and Settings pages show), including the
        equities value ledgers (the dominant ~$25k books, whose dollar NAV lives
        outside the paper-state checkpoints — audit 2026-06-09 F#20), filters
        each series to the last ``days``, and computes:
          - equity points (downsampled to ≤200 per series for chart UI)
          - peak-to-trough drawdown over the window
          - per-strategy 30d annualised Sortino (downside deviation only)
          - aggregate top-line: total equity, worst drawdown, best Sortino

        Returns
        -------
        ``{
            "window_days": int,
            "as_of": iso_ts,
            "strategies": [{strategy, label, venue, challenger, equity_cents,
                dd_pct, sortino_30d, points: [{ts, equity_cents}, ...]}],
            "absent": [{strategy, label, venue, challenger, reason}],
            "summary": {total_equity_cents, worst_dd_pct, best_sortino, ...}
        }``
        """
        return _compute_risk_series(project_root, days=days)

    # -- Grafana embed-URL helper for the front-end --------------------------

    @router.get("/api/portal/grafana-embeds")
    async def api_grafana_embeds(
        from_: str = Query(default="now-7d", alias="from"),
        to: str = Query(default="now"),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return all Grafana embed URLs the front-end might want.

        Default window widened 6h → 7d (2026-06-02): over a 6h window the
        per-strategy stacked-PnL panel was a flat line because paper books move on
        a daily cadence and several have no fills at all. A week shows real shape.

        Centralised so the JS doesn't bake the panel taxonomy in.
        """
        base_present = bool(_grafana_base())
        # Tuples: (panel_id, slug, title). Dashboard UID is implied by group key.
        defs: dict[str, tuple[str, list[tuple[int, str, str]]]] = {
            "live": (
                "sibyl-live",
                [
                    (6, "live-stacked-pnl", "Per-strategy stacked PnL"),
                    (5, "live-regime", "Regime by domain"),
                    (8, "live-latency", "Fill latency heatmap"),
                    (10, "live-heartbeats", "Heartbeat age by domain"),
                    (12, "live-audit-rate", "Audit trail event rate"),
                ],
            ),
            # Phase L.12 visual-audit removal — the Risk page panels were
            # all empty Grafana iframes (Prometheus didn't have those
            # series wired). Replaced with bare-Python charts in
            # static/portal/pages/risk.html backed by
            # /api/portal/risk/series + /api/risk-report. Keeping the
            # ``risk`` group as an empty list so any client that still
            # asks for ``data.panels.risk`` gets [] (not KeyError).
            "risk": ("sibyl-risk", []),
            # CI/CD panels — feed by the ``grafana-github-datasource``
            # plugin (workflow runs + durations) and the Loki +
            # Promtail tail of /home/sibyl/gh-runner/_diag/. Operator
            # surface for the self-hosted GitHub Actions runner so the
            # dashboard answers "is CI green?" without `gh run list`.
            "cicd": (
                "sibyl-cicd",
                [
                    (1, "cicd-runs", "Workflow runs (last 24h)"),
                    (2, "cicd-durations", "Job duration trend"),
                    (3, "cicd-runner-queue", "Runner queue depth"),
                    (4, "cicd-log-tail", "Live log tail"),
                ],
            ),
            "infra": (
                "sibyl-infra",
                [
                    (1, "infra-cpu", "CPU"),
                    (2, "infra-mem", "Memory"),
                    (3, "infra-disk", "Disk"),
                    (4, "infra-services", "Service event rate"),
                    (5, "infra-llm", "LLM tool-call rate"),
                    (6, "infra-borg", "Borg backup status"),
                    # Audit 2026-05-02 Phase K: Tailscale panel removed —
                    # no tailscale_* / node_tailscale_* exporter is
                    # deployed on gmk so the iframe always rendered
                    # "Panel not found". Re-add when an exporter ships.
                    # (7, "infra-tailscale", "Tailscale state"),
                    (8, "infra-heartbeat", "Heartbeat (all)"),
                ],
            ),
        }
        out: dict[str, Any] = {"base_url_set": base_present, "panels": {}}
        for group, (uid, items) in defs.items():
            out["panels"][group] = [
                {
                    "id": slug,
                    "title": title,
                    "uid": uid,
                    "panel_id": pid,
                    "url": grafana_solo_url(
                        dashboard_uid=uid,
                        panel_id=pid,
                        from_=from_,
                        to=to,
                    ),
                }
                for (pid, slug, title) in items
            ]
        return out

    # -- Recommendation queue listing for the Live page ----------------------

    @router.get("/api/portal/recommendations")
    async def api_portal_recommendations(
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Surface the rec queue as JSON for the Live page table."""
        return _read_recommendations(status=status, limit=limit)

    @router.get("/api/portal/promotion-candidates")
    async def api_portal_promotion_candidates(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Operator promotion-verdict surface (ADR-021 PR-D) — read-only.

        Per shadow-production challenger: the combined backtest+live picture +
        headline verdict (BLOCK / ADVISE-HOLD / ADVISE-READY) the operator needs
        before /promote_from_shadow, plus the public challenger ledger, the
        operator-override audit log, and the advisory familywise-error heads-up.
        Offloaded to a thread — it does several blocking DB reads.
        """
        return await asyncio.to_thread(_read_promotion_candidates)

    @router.get("/api/portal/promotion-gates")
    async def api_portal_promotion_gates(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Two-stage-gate panel — every pre-registered trial + live verdict.

        Per ``promotion_trial_registry`` trial: challenger + FROZEN incumbent +
        frozen thresholds + ``registered_at``, and the Layer-1 live verdict
        (decision / n_matched / delta / CI) computed on read — the table has no
        stored verdict column. Per-trial fail-soft (one broken trial degrades
        to ``live: {error}``, never blanking the list). Read-only; offloaded to
        a thread (blocking DB reads).
        """
        return await asyncio.to_thread(_read_promotion_gates)

    @router.get("/api/portal/training-status")
    async def api_portal_training_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-ACTIVE-model training status (registry + filesystem artifacts only).

        For each registered model with an ACTIVE status (production /
        shadow_production / candidate / experimental): model_id, domain, status,
        version, trained_at, plus last gate evidence where it exists cheaply on
        disk (equities: newest ``reports/equities_robustness_gate/run_*/
        summary.json`` matched on model_dir). Sources that don't persist an
        artifact (sports_promotion logs its verdict but writes no file) return
        honest nulls — nothing is fabricated, and no systemd introspection
        happens here. Fail-soft: a registry error degrades to
        ``{models: [], error}``.
        """
        return await asyncio.to_thread(_read_training_status, project_root)

    # -- Workspaces (Launchpad-lite) ----------------------------------------

    @router.get("/api/portal/workspaces")
    async def api_list_workspaces(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """List all saved portal workspaces."""
        try:
            items = list_workspaces(project_root)
            return {"workspaces": items, "count": len(items)}
        except Exception as exc:  # noqa: BLE001
            logger.exception("workspace list failed")
            return {"workspaces": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/workspaces/{name}")
    async def api_get_workspace(
        name: str,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return a workspace's saved JSON state."""
        if not name or len(name) > 128:
            raise HTTPException(status_code=400, detail="bad name")
        ws = get_workspace(project_root, name)
        if ws is None:
            raise HTTPException(status_code=404, detail=f"unknown workspace '{name}'")
        return ws

    @router.put("/api/portal/workspaces/{name}")
    async def api_put_workspace(
        name: str,
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Save (insert or update) a workspace."""
        if not name or len(name) > 128:
            raise HTTPException(status_code=400, detail="bad name")
        # Reject names that look like injection attempts; allow the same
        # alphabet as filenames so we can show them in lists.
        if any(c in name for c in "/\\\n\r"):
            raise HTTPException(status_code=400, detail="bad name")
        state = body.get("state")
        if state is None:
            # Allow whole-body PUTs too (state at top level).
            state = body
        # Validate JSON-serializable
        try:
            json.dumps(state)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail=f"state must be JSON-serializable: {exc}"
            ) from exc
        record = put_workspace(project_root, name, state)
        return {"ok": True, "workspace": record}

    @router.delete("/api/portal/workspaces/{name}")
    async def api_delete_workspace(
        name: str,
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Delete a saved workspace."""
        if not name or len(name) > 128:
            raise HTTPException(status_code=400, detail="bad name")
        deleted = delete_workspace(project_root, name)
        return {"ok": True, "deleted": deleted, "name": name}

    # -- Detached pop-out widget shell --------------------------------------

    @router.get("/portal/widget/{widget_id}", response_class=HTMLResponse)
    async def portal_widget_detached(
        widget_id: str,
        _role: Role = require_role(Role.ANALYST),
    ) -> Any:
        """Serve a minimal HTML shell containing a single widget.

        Used by ``window.open`` to host a widget on a second monitor.
        Auth gates apply via the standard portal middleware (Cloudflare
        Access in production; RBAC ANALYST in tests).
        """
        if not widget_id or len(widget_id) > 64:
            raise HTTPException(status_code=400, detail="bad widget_id")
        return HTMLResponse(content=_detached_widget_shell(widget_id))

    # -- Latency audit telemetry --------------------------------------------

    @router.post("/api/portal/latency-stats")
    async def api_latency_stats(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Accept widget-render timing observations from the portal JS.

        Body shape (single):
          ``{"widget_id": "...", "render_ms": 12.4, "ts": "..."}``
        Body shape (batch):
          ``{"observations": [{"widget_id": "...", "render_ms": ...}, ...]}``

        Each observation increments the
        ``sibyl_widget_render_seconds`` Prometheus histogram and is
        appended to ``data/llm_reports/latency_<date>.jsonl`` for ad-hoc
        analysis. We tolerate noisy clients — bad rows are silently
        dropped, never error-page the dashboard.
        """
        observations: list[dict[str, Any]] = []
        if isinstance(body.get("observations"), list):
            observations = [o for o in body["observations"] if isinstance(o, dict)]
        elif body.get("widget_id") is not None:
            observations = [body]
        if not observations:
            raise HTTPException(status_code=400, detail="no observations")

        hist = _widget_render_histogram()
        accepted = 0
        for obs in observations:
            wid = str(obs.get("widget_id") or "").strip()[:64]
            if not wid:
                continue
            try:
                ms = float(obs.get("render_ms", 0))
            except (TypeError, ValueError):
                continue
            if ms < 0 or ms > 600_000:  # 10 min sanity cap
                continue
            ts = obs.get("ts")
            if hist is not None:
                try:
                    hist.labels(widget_id=wid).observe(ms / 1000.0)
                except Exception:  # noqa: BLE001
                    pass
            # Defense in depth: append_latency_log already wraps OSError,
            # but the route itself must not 500 if the helper's try/except
            # is ever swapped or removed (Bug 2 in audit 2026-05-02 W5).
            try:
                append_latency_log(
                    project_root,
                    widget_id=wid,
                    render_ms=ms,
                    ts=ts if isinstance(ts, str) else None,
                    extra={
                        k: v for k, v in obs.items() if k in ("p50_render_ms", "samples", "page")
                    },
                )
            except Exception:  # noqa: BLE001
                logger.debug("latency-stats append failed", exc_info=True)
            accepted += 1
        return {"ok": True, "accepted": accepted, "received": len(observations)}

    # -- Risk-gates state panel ---------------------------------------------

    @router.get("/api/portal/risk-gates")
    async def api_portal_risk_gates(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return the risk layers + currently-tripped flag + last-trip timestamps.

        The dashboard's Live-page risk-gates strip needs to show the
        operator the *current* state of each layer ("is anything broken
        right now?"), not a 6-month historical trip count. We compute
        ``currently_tripped`` per layer by walking RISK_CHECK events
        newest-first and reporting whether the most recent decisive event
        for the layer was a rejection (approved=False) — i.e. no
        successful pass has happened since the last block. An
        ``all_passed`` row means every gate passed at that instant, so it
        clears the current state of any layer not already decided by a
        newer event.

        ``trips_recent`` is preserved for backward-compatibility with
        any existing client + as a useful "how hot has this layer been"
        signal, but the new ``currently_tripped`` is the field worth
        rendering as TRIPPED/OK in the UI.

        Two fixes from dashboard audit 2026-06-09 §21:

        * **Name mapping.** RiskManager writes *snake_case* layer names on
          its RISK_CHECK rows (``liquidity``/``position_size``/``kill_switch``
          /``cvar_gate``/``feature_health``/``vpin``/``margin_gate``/
          ``correlation``…); only ``AuditTrail.log_kill_switch`` emits a
          CamelCase ``KillSwitch``. The old panel matched its hardcoded
          CamelCase list verbatim, so virtually nothing matched and every
          gate showed OK/0/never. We translate via ``alias`` and surface
          the previously-invisible VPIN / margin / correlation layers.
        * **KillSwitch history from PG.** ``read_audit_trail`` only sees the
          last ~5 MB of the daily-rotated audit JSONL (~1 h on prod), so its
          kill-switch trip count is meaningless as "history". We source the
          authoritative count + last-trip from ``sibyl_events``
          (``channel='kill_switch'``, written by
          ``PgEventBus.publish_kill_switch``), degrading to the audit-file
          tally when PG is unavailable.
        """
        return _read_risk_gates(project_root)

    # -- Active halts with reason + recovery (decision-support) -------------

    @router.get("/api/portal/halts/active")
    async def api_portal_halts_active(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-active-halt: reason, layer, when, recovery checklist.

        The Live-page header shows ``HALTS N`` and the worklist lists each
        halted strategy by name, but operators landed at "what do I do
        about it?" with no answer. Per the 2026-04-30 dashboard rebuild,
        this endpoint is the canonical source for the new ``HaltCard``
        component on Live, Strategies, and Settings.

        Returns ``{halts: [...], count: N}`` where each halt has the
        full :class:`HaltContext` shape (strategy / halt_type /
        reason / layer / age_s / recovery_checklist / etc.). Reads
        ``data/kill_switches/{strategy}.halted`` files and every book's state on
        both venues. ``available`` is True only when every book's latch was read;
        otherwise (#2582) ``available`` is False, ``count`` is None, ``unread_books``
        and ``error`` name what was not read, and ``halts`` lists the halts that were.
        """
        # Shared assembly: ``_collect_active_halts`` bundles read_paper_states()
        # + list_active_halts() (the .halted file glob + PG trip lookup) into the
        # ONE helper the /api/portal/live composite also uses — so this route and
        # the composite can't silently drift. Offloaded to a thread (blocking
        # file-glob + PG); output shape is identical to the original inline body.
        try:
            return await asyncio.to_thread(_collect_active_halts, reader)
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            # Fail CLOSED (INC, #2582): an unread halt set is an error, never "no halts" (the
            # page would show TRADING CLEAN over a read it never made).
            return _halts_unavailable(_safe_error(exc, path="/api/portal/halts/active"))

    # -- v1.0 release soak clock (ADR-006 §C4 + §C5) ------------------------

    @router.get("/api/portal/v1_release_clock")
    async def api_portal_v1_release_clock(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """ADR-006 §C4 + §C5 days-remaining card: HISTORICAL since v1.0 shipped
        (``V1_SHIPPED_TAG``). The route stays for ``verify_release_criteria.sh check_c4``.

        Two clocks, one card:

        * **C4** — halt-re-trip clean streak. A book checkpoint carries a halt flag and NO
          trip time; the flag is the reader's folded ``kill_switch_active`` (``triggered``,
          ``active`` or the OCaml checkpoint's ``killed``). Any halted book pins the streak
          to day 0 (``c4_ready=false``). Otherwise the streak is measured only from the
          operator's sidecar ``c4_reset_at`` anchor, and only when PG ``sibyl_events``
          holds NO ``kill_switch`` event since it (a trip that was later cleared leaves no
          checkpoint trace). PG unreadable, a trip since the anchor, no anchor, an
          unparseable or future anchor, or the checkpoints unreadable: ``days`` and
          ``ready`` are null, ``streak_measured`` is false, and ``reason`` says which.
          (The clock once read ``tripped`` and ``last_trip_at``, keys no checkpoint
          carries, so no trip could ever reset it.)

          What "measured" cannot see (``streak_basis``: PG-visible trips): an OCaml trip
          that a clean shutdown clears (``graceful_shutdown`` writes no
          ``kill_switch_state``) and never reached PG, and a trip published while the
          PgEventBus was degraded. A book that requires a checkpoint and has none on disk
          is the reader's named ``state_missing`` row (#2583), and a required book with no
          row at all is unread too, so neither is measured. C4 reads both venues' books
          (B1), so the broker-paper dx
          checkpoint (``data/dx_paper_alpaca_checkpoint.json``) is read. A known halt
          in any book is day 0; otherwise a row C4 cannot read clean leaves C4
          unmeasured, and ``reason`` names it. Clean is an allowlist
          (``_c4_book_row``): a dict, ``book`` a non-empty str, no ``state_unreadable`` or
          ``state_missing``, ``kill_switch_active`` the bool False and
          ``kill_switch_latch`` exactly False or None, and a row for every book that
          requires a checkpoint. A result that is not a list fails the whole read.

        * **C5** — 30-day no-P0/P1 soak since the v0.4.0 tag. The
          window starts at v0.4.0 (hard-coded — re-cut the constant
          when v1.0 ships and tag rotates). Target: 30 days.

        Both gates are mechanical (ADR-006 §6). No page reads this endpoint since
        Tomorrow's v1.0 card was retired (TM1); ``check_c4`` reads ``c4``, and passes
        only a measured streak.
        """
        import datetime as _dt
        import json as _json

        from sibyl.monitoring.books import BROKER_PAPER, PAPER

        # v0.4.0 cut timestamp — the C5 window anchor. UTC. Update when
        # v1.0 ships and the next minor's clock starts.
        _V040_AT = _dt.datetime(2026, 5, 16, 14, 19, 57, tzinfo=_dt.UTC)
        _C4_TARGET_DAYS = 7
        _C5_TARGET_DAYS = 30

        now = _dt.datetime.now(_dt.UTC)
        c5_days_elapsed = max(0, int((now - _V040_AT).total_seconds() // 86400))
        c5_days = min(_C5_TARGET_DAYS, c5_days_elapsed)
        c5_ready = c5_days_elapsed >= _C5_TARGET_DAYS

        # C4: every book's folded kill_switch_active (the reader folds ``triggered``,
        # ``active`` and the OCaml checkpoint's ``killed``). Unread checkpoints are
        # unmeasured, never clean: the whole read raising, or one book's row marked
        # ``state_unreadable`` (R1: a book whose read raises is its own row, its latch
        # read on its own) whose latch does not read halted.
        any_tripped: bool | None = False
        n_triggered = 0
        states_unread = False
        unread_books: list[str] = []
        try:
            # read_paper_states() returns a list with one dict per book with a state (a
            # parsed checkpoint, or a ``state_unreadable`` row). Anything else is not a
            # book read: a non-list fails the whole read, and every row is judged by the
            # allowlist (_c4_book_row): only a row exactly as the reader writes it is
            # clean; anything else is unread, by name.
            # A halt is a halt on either venue: the broker-paper books (B1: the OCaml dx
            # checkpoint, the Alpaca snapshot) are read too, as Risk and Settings read them.
            rows = reader.read_paper_states(venues=(PAPER, BROKER_PAPER), missing=True)
            if type(rows) is not list:
                raise TypeError(f"read_paper_states returned {type(rows).__name__}")
            # A book that requires a checkpoint and has no row is unread, by name (#2583):
            # zero rows while required books exist is a failed read, never zero books.
            unread_books.extend(_required_books_without_a_row(rows, (PAPER, BROKER_PAPER)))
            for st in rows:
                verdict, name = _c4_book_row(st)
                if verdict == C4_HALTED:
                    any_tripped = True
                    n_triggered += 1
                elif verdict == C4_UNREAD:
                    unread_books.append(name)
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("v1_release_clock paper_states read failed: %s", exc)
            states_unread, any_tripped = True, None
        if unread_books and not any_tripped:
            states_unread, any_tripped = True, None
        unread_note = (
            f"; book checkpoint(s) not read: {', '.join(sorted(unread_books))}"
            if unread_books
            else ""
        )

        c4_days: int | None = None
        c4_ready: bool | None = None
        c4_measured = False
        c4_reason = (
            "not measured: a book checkpoint carries no trip time (the trips are in PG "
            "sibyl_events) and no c4_reset_at anchor is set; the v1.0 clock is historical"
        )
        c4_anchor: _dt.datetime | None = None
        c4_anchor_bad: str | None = None

        # Optional operator-maintained reset file. If `data/v1_release_clock.json`
        # exists with `c5_reset_at: "<iso>"`, that overrides _V040_AT for
        # C5's denominator — the operator can use this when a P0/P1
        # postmortem closes and they want to re-anchor without recutting
        # v0.4.0. Same shape for `c4_reset_at`. Missing file → silent no-op.
        try:
            sidecar = project_root / "data" / "v1_release_clock.json"  # never the cwd
            if sidecar.is_file():
                data = _json.loads(sidecar.read_text())
                for key, name in (("c4_reset_at", "c4"), ("c5_reset_at", "c5")):
                    iso = data.get(key)
                    if not iso:
                        continue
                    try:
                        t = _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
                        if t.tzinfo is None:
                            t = t.replace(tzinfo=_dt.UTC)
                        if name == "c4":
                            c4_anchor = t
                        else:
                            elapsed = max(0, int((now - t).total_seconds() // 86400))
                            c5_days = min(_C5_TARGET_DAYS, elapsed)
                            c5_ready = elapsed >= _C5_TARGET_DAYS
                    except (TypeError, ValueError):
                        if name == "c4":
                            c4_anchor_bad = "unparseable"
        except Exception as exc:  # noqa: BLE001
            logger.warning("v1_release_clock sidecar read failed: %s", exc)

        if states_unread:
            c4_reason = "not measured: the book checkpoints could not be read" + unread_note
        elif any_tripped:
            c4_days, c4_ready, c4_measured = 0, False, True
            c4_reason = f"{n_triggered} book(s) halted now: the streak is at day 0" + unread_note
        elif c4_anchor_bad is not None:
            c4_reason = "not measured: the c4_reset_at anchor is unparseable"
        elif c4_anchor is not None and c4_anchor > now:
            c4_reason = (
                f"not measured: the c4_reset_at anchor ({c4_anchor.isoformat()}) is in the future"
            )
        elif c4_anchor is not None:
            # Off the event loop (a blocking PG read, under portal_routes_rsi._PG_LOCK).
            events = await asyncio.to_thread(_kill_switch_events_since, c4_anchor)
            if events is None:
                c4_reason = (
                    "not measured: PG sibyl_events is unreadable, so a trip since the "
                    "c4_reset_at anchor cannot be ruled out"
                )
            elif events[0] > 0:
                c4_reason = (
                    f"not measured: {events[0]} kill_switch event(s) in sibyl_events since "
                    f"the c4_reset_at anchor (the newest at {events[1]})"
                )
            else:
                elapsed = max(0, int((now - c4_anchor).total_seconds() // 86400))
                c4_days = min(_C4_TARGET_DAYS, elapsed)
                c4_ready = elapsed >= _C4_TARGET_DAYS
                c4_measured = True
                c4_reason = (
                    "measured (PG-visible trips) from the operator's c4_reset_at anchor: no "
                    "kill_switch event in sibyl_events since it. Not seen: an OCaml trip a "
                    "clean shutdown cleared, and a trip published while the event bus was "
                    "degraded"
                )

        return {
            "c4": {
                "days": c4_days,
                "target_days": _C4_TARGET_DAYS,
                "ready": c4_ready,
                "any_halt_active": any_tripped,
                "n_triggered": n_triggered,
                "streak_measured": c4_measured,
                "streak_basis": "PG-visible trips",
                "reason": c4_reason,
                "label": "Halt clean streak",
                "criterion": "ADR-006 §C4",
            },
            "c5": {
                "days": c5_days,
                "target_days": _C5_TARGET_DAYS,
                "ready": c5_ready,
                "anchor": _V040_AT.isoformat(),
                "label": "30d no-P0/P1 soak",
                "criterion": "ADR-006 §C5",
            },
            "all_ready": c4_ready is True and c5_ready,
            "historical": True,
            "shipped": {"tag": V1_SHIPPED_TAG, "at": V1_SHIPPED_AT},
        }

    # -- Per-section handler error rates (audit R-P2-4) --------------------

    @router.get("/api/portal/handler-errors")
    async def api_portal_handler_errors(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-section handler-error counts (audit R-P2-4).

        Surfaces both classes of route failure on the Live page widget:
          * Uncaught exceptions counted by ``HandlerErrorCountMiddleware``.
          * Caught-and-swallowed exceptions counted by ``_safe_error()``
            instrumentation in this module.

        Returns ``{sections: [...], total_1h: N}``. Each section row has
        ``section / errors_5m / errors_1h / color`` (color = green/yellow/red
        thresholded on errors_1h). Counter resets on process restart, so
        operator reads as "errors since last deploy" — short, actionable
        time horizon.
        """
        from sibyl.monitoring.handler_error_counter import get_counter

        try:
            sections = get_counter().snapshot()
            total_1h = 0
            for s in sections:
                count = s.get("errors_1h", 0)
                if isinstance(count, int):
                    total_1h += count
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("handler-errors snapshot failed: %s", exc)
            sections = []
            total_1h = 0
        return {"sections": sections, "total_1h": total_1h}

    @router.get("/api/portal/feature-starvation")
    async def api_portal_feature_starvation(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-domain feature-starvation stub counts (observe-only tripwire).

        A domain whose feature pipeline is starved (no DB / empty context /
        all-NaN features) scores the neutral 0.5/confidence-0 stub for every
        contract. This surfaces that as per-domain rolling-window counts
        (``domain / stub_5m / stub_1h / color``). Display-only — never blocks a
        trade. Counter resets on process restart.
        """
        from sibyl.monitoring.feature_starvation import get_counter

        try:
            domains = get_counter().snapshot()
            total_1h = 0
            for d in domains:
                count = d.get("stub_1h", 0)
                if isinstance(count, int):
                    total_1h += count
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("feature-starvation snapshot failed: %s", exc)
            domains = []
            total_1h = 0
        return {"domains": domains, "total_1h": total_1h}

    @router.get("/api/portal/measurement-health")
    async def api_portal_measurement_health(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """ADR-021 measurement-health invariants (observe-only, read-only).

        Surfaces the SILENT failure modes of the scoreboard plumbing
        (``alpha_event_ledger`` → ``model_performance_series``) so the operator
        — and the eventual #50 calibration — can trust the quality series: per
        ``(model_id, model_version, domain)`` latest metric + n + CI + staleness,
        plus per-domain ledger counters (re-emission ratio, identity gaps,
        incomplete partitions) and PASS/INFO/WARN/FAIL invariant verdicts.

        Also attaches ``signal_settle_skips`` — the per-book signal-settlement
        sweep skip counters the traders piggyback onto their paper-state
        checkpoints (cross-process read; see
        ``measurement_health.collect_signal_settle_skips``).

        Display-only — never mutates the ledger/series and never touches a
        trade/risk path. Fail-soft: a DB/query error degrades to ``{error}``.
        Memoised (30s single-flight) — the ~6.5s DB scan is re-run at most once
        per window instead of on every page load + poll + concurrent tab. A
        DEGRADED report (any section carrying an ``error``) is returned but never
        cached, so a transient DB blip self-heals on the next request.
        """
        try:
            return await _MEASUREMENT_HEALTH_CACHE.get_or_load(
                "measurement-health", _build_measurement_health
            )
        except _MeasurementHealthDegraded as degraded:
            return degraded.report

    async def _build_measurement_health() -> dict[str, Any]:
        """Assemble the measurement-health report (extracted for caching).

        Raises :class:`_MeasurementHealthDegraded` if any section errored so the
        soft-fail payload is returned to the caller but not memoised.
        """
        from sibyl.monitoring.measurement_health import collect_signal_settle_skips

        report = await asyncio.to_thread(_measurement_health_report)

        # Independent soft-fail: a broken checkpoint read must not blank the
        # DB-derived report (and vice versa).
        try:
            report["signal_settle_skips"] = await asyncio.to_thread(
                collect_signal_settle_skips, project_root
            )
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("signal-settle skips read failed: %s", exc)
            report["signal_settle_skips"] = {
                "books": [],
                "by_reason": {},
                "total": 0,
                "error": _safe_error(exc),
            }

        # Never cache a degraded report (core scan OR skips read failed) — a
        # transient error must not be pinned for the whole TTL on a *health*
        # endpoint. The soft-fail body is still returned via the route handler.
        if report.get("error") or report.get("signal_settle_skips", {}).get("error"):
            raise _MeasurementHealthDegraded(report)
        return report

    def _measurement_health_report() -> dict[str, Any]:
        # Per-call import so a monkeypatched ``measurement_health`` is picked up
        # (mirrors the /api/portal/live loader convention).
        from sibyl.monitoring.measurement_health import measurement_health

        try:
            return measurement_health().to_dict()
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("measurement-health report failed: %s", exc)
            return {"error": _safe_error(exc), "status": "info", "series": []}

    @router.get("/api/portal/paired-vs-control")
    async def api_portal_paired_vs_control(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Phase-5 W1-E: per-strategy paired daily-return delta vs control_1n.

        Read-only view of ``data/research/paired_vs_control.json`` (written
        fail-soft by scripts/write_options_sleeve_returns.py). Entries with
        n_obs < 30 carry ``published: false`` — recorded, not published.
        Observe-only; never gates or mutates anything.
        """
        path = project_root / "data" / "research" / "paired_vs_control.json"
        if not path.is_file():
            return {
                "status": "no_data",
                "detail": (
                    "no paired_vs_control.json yet — accrues once the options "
                    "sleeves + control_1n have overlapping return dates"
                ),
                "strategies": {},
            }
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError) as exc:  # honest error, never 500 the page
            logger.warning("paired-vs-control: read failed: %s", exc)
            return {"status": "error", "detail": str(exc), "strategies": {}}
        return {"status": "ok", **payload}

    @router.get("/api/portal/kill-recommendations")
    async def api_portal_kill_recommendations(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Phase-5 W1-F/W2-F: observe-only kill-criteria verdicts per sleeve.

        Read-only view of ``data/research/kill_recommendations.json`` (written
        fail-soft by scripts/write_options_sleeve_returns.py when manifest kill
        rows are evaluated). A recommendation is a RECORD, never an action —
        disabling a sibyl-strat@ unit / flipping a manifest row to ``excluded``
        is the OPERATOR's move (ADR-005). Never gates or mutates anything.
        """
        path = project_root / "data" / "research" / "kill_recommendations.json"
        if not path.is_file():
            return {
                "status": "no_data",
                "detail": (
                    "no kill_recommendations.json yet — written by the options "
                    "sleeves oneshot once manifest kill rows are evaluated"
                ),
                "verdicts": [],
            }
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError) as exc:  # honest error, never 500 the page
            logger.warning("kill-recommendations: read failed: %s", exc)
            return {"status": "error", "detail": str(exc), "verdicts": []}
        return {"status": "ok", **payload}

    # -- Failed sibyl-* systemd units (audit R-P2-3) ------------------------

    @router.get("/api/portal/units/failed")
    async def api_portal_units_failed(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Sibyl-* systemd units currently in the ``failed`` state.

        Surfaces boot-time check failures (``sibyl-env-readable``,
        ``sibyl-binary-smoketest`` from PR #95) and any other ``sibyl-*``
        unit that ``systemctl --user`` or ``systemctl`` reports as failed,
        instead of forcing the operator to ``journalctl --user`` to find
        out a unit died. Powers the Failed-units widget on the Live page.

        Returns ``{units: [...], count: N, available: true}`` where each unit has
        the :class:`FailedUnit` shape (unit / scope / description / result /
        exit_code / failed_at / age_s / unit_type / transient / kind). Fails CLOSED
        (INC-2): a scope that could not be listed (no systemctl off-host, no user
        bus, a timeout) answers ``available: false``, ``count`` null,
        ``unread_scopes`` and an ``error``, with the units that were listed; a scan
        that raised answers ``available: false``, ``count`` null and an ``error``,
        with no units. Never "no failed units" over a scan that did not run.
        """
        try:
            # The scan runs systemctl subprocesses: off the event loop.
            return await asyncio.to_thread(_read_failed_units)
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            # Fail CLOSED (INC-2): a scan that raised is unavailable, never "no failures".
            return {
                "units": [],
                "count": None,
                "available": False,
                "error": _safe_error(exc, path="/api/portal/units/failed"),
            }

    # -- Alpha discovery observability (Wedge 2 of 2026-04-30 push) ---------

    @router.get("/api/portal/domain-health")
    async def api_portal_domain_health(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-domain stagnation scorecard.

        For each plugin domain (equities/crypto/nfl/mlb/nhl/weather/economics)
        returns a composite stagnation score in [0,1] plus its components
        (model age, promotion drought, anomaly density). Used by the
        Bloomberg-density dashboard to flag domains that have stopped
        producing new alpha.

        Degrades to ``{domains: [], error: "..."}`` rather than 500 — same
        soft-fail contract as other observability endpoints.
        """
        try:
            from sibyl.monitoring.stagnation_scorecard import StagnationScorecard

            scorer = StagnationScorecard()
            reports = [scorer.to_dict(r) for r in scorer.score_all()]
            return {"domains": reports, "count": len(reports)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("domain-health read failed: %s", exc)
            return {"domains": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/alpha-funnel")
    async def api_portal_alpha_funnel(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Alpha-discovery funnel rollup.

        Stage counts (7d window) for the candidate→production pipeline:
        scout findings → hypothesis tickets → tournament runs →
        auto-promotions → auto-deprecations, plus stage-to-stage
        conversion ratios. Companion to ``/api/portal/domain-health``;
        the scorecard tells you *who* is stagnating, the funnel tells
        you *which stage* of the pipeline is the bottleneck.

        Soft-fails to ``{stages: [], error: "..."}``.
        """
        try:
            from sibyl.monitoring.alpha_funnel import AlphaFunnel

            funnel = AlphaFunnel()
            return funnel.to_dict(funnel.report())
        except Exception as exc:  # noqa: BLE001
            logger.warning("alpha-funnel read failed: %s", exc)
            return {
                "window_days": 7,
                "stages": [],
                "drop_offs": {},
                "overall_conversion": None,
                "total_promotions": 0,
                "error": _safe_error(exc),
            }

    @router.get("/api/portal/budget")
    async def api_portal_budget(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """LLM API budget snapshot (A8, v1.0 GA).

        Returns ``LLMBudgetTracker.usage_report()`` for the shared
        ``data/llm_budget.json`` state file — the same file every
        ``LLMBudgetTracker(LLMBudgetConfig())`` instance reads from. The
        tracker already exposes module breakdown + per-window remaining,
        so this endpoint is a thin pass-through.

        Operator's /tomorrow tile reads ``percent_monthly`` for the bar;
        webhook alert (in ``alert_manager``) fires at >=80%.
        """
        try:
            from sibyl.llm_budget import LLMBudgetConfig, LLMBudgetTracker

            tracker = LLMBudgetTracker(LLMBudgetConfig())
            report = tracker.usage_report()
            # Convenience derived fields for the dashboard tile.
            monthly_limit = report.get("monthly_limit_usd") or 0.0
            monthly_spent = report.get("monthly_spent_usd") or 0.0
            report["percent_monthly"] = (
                round(monthly_spent / monthly_limit * 100, 1) if monthly_limit > 0 else 0.0
            )
            return report
        except Exception as exc:  # noqa: BLE001
            logger.warning("budget endpoint read failed: %s", exc)
            return {"error": _safe_error(exc), "percent_monthly": 0.0}

    @router.get("/api/portal/runners")
    async def api_portal_runners(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """gh-runner pool liveness (A7, v1.0 GA).

        Reads the JSON written by ``scripts/runner_liveness.sh`` (driven by
        ``sibyl-runner-liveness.timer`` every 5min). Reports per-runner
        active/failed state + the rollup. Soft-fails to a placeholder shape
        if the file is missing or stale — degraded observability is fine,
        500-ing the endpoint is not.
        """
        try:
            import json

            path = project_root / "data" / "runner_health.json"
            if not path.exists():
                return {
                    "ts": None,
                    "runners": [],
                    "active_count": 0,
                    "total": 0,
                    "error": (
                        "data/runner_health.json missing — is "
                        "sibyl-runner-liveness.timer installed?"
                    ),
                }
            data: dict[str, Any] = json.loads(path.read_text())
            return data
        except Exception as exc:  # noqa: BLE001
            logger.warning("runners endpoint read failed: %s", exc)
            return {
                "ts": None,
                "runners": [],
                "active_count": 0,
                "total": 0,
                "error": _safe_error(exc),
            }

    @router.get("/api/portal/paper_soak")
    async def api_portal_paper_soak_all(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-domain paper-soak progress against the ADR-004 promotion gate.

        Reports each domain's position along the four gates: 4-week clock,
        100+ settlement events, reconciliation status, and operator approval.
        Companion to ``/api/portal/paper_soak/{domain}`` for single-domain
        detail; both share the :class:`PaperSoakReport` shape.

        Soft-fails to ``{domains: [], error: "..."}`` so the dashboard pane
        renders "no data" rather than 500-ing.
        """
        try:
            from sibyl.monitoring.paper_soak import PaperSoakProgress

            soak = PaperSoakProgress()
            reports = [PaperSoakProgress.to_dict(r) for r in soak.report_all()]
            return {"domains": reports, "count": len(reports)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper_soak read failed: %s", exc)
            return {"domains": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/paper_soak/{domain}")
    async def api_portal_paper_soak_one(
        domain: str,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Single-domain paper-soak progress detail."""
        try:
            from sibyl.monitoring.paper_soak import PaperSoakProgress

            soak = PaperSoakProgress()
            report = soak.report_one(domain)
            return PaperSoakProgress.to_dict(report)
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper_soak detail failed for %s: %s", domain, exc)
            return {"domain": domain, "error": _safe_error(exc)}

    # -- Paper book / DX strategies / data freshness / Festina P&L ---------
    #
    # Backs the `paper-book.html` page added by the 2026-05-21 audit. All
    # endpoints soft-fail to "no data" so partial outages render rather
    # than 500-ing the page.

    @router.get("/api/portal/paper-book/summary")
    async def api_portal_paper_book_summary(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Domain strip: one row per paper trader with equity / pnl / pos count."""
        try:
            states = reader.read_paper_states()
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper-book summary: read_paper_states failed: %s", exc)
            return {"traders": [], "count": 0, "error": _safe_error(exc)}
        traders: list[dict[str, Any]] = []
        for s in states:
            # Use the reader's persisted-preferred equity_cents (broker
            # portfolio_value for the equities book — captures dividends/fees),
            # matching /api/portal/paper_trading. Audit H5: this endpoint and
            # equities-horizons recomputed initial+realized+unrealized and silently
            # dropped dividends/fees, so the same book showed two different NAVs on
            # the same paper-trading page. read_paper_states always sets
            # equity_cents (= persisted, else the same recompute), so this is the
            # single source.
            equity = int(s.get("equity_cents") or 0)
            trader = {
                "label": s.get("label") or s.get("version"),
                "domain": s.get("domain"),
                "version": s.get("version"),
                "model_status": s.get("model_status", "unknown"),
                "equity_cents": equity,
                "realized_pnl_cents": int(s.get("realized_pnl_cents") or 0),
                "cumulative_fees_cents": int(s.get("cumulative_fees_cents") or 0),
                "gross_pnl_cents": int(s.get("realized_pnl_cents") or 0)
                + int(s.get("cumulative_fees_cents") or 0),
                "unrealized_pnl_cents": int(s.get("unrealized_pnl_cents") or 0),
                "open_positions": int(s.get("open_positions") or 0),
                "kill_switch_active": bool(s.get("kill_switch_active")),
                # audit L2: last_activity_at was always null (no writer sets
                # it). Surface state_age_s (writer freshness, populated by the
                # reader) instead — a meaningful liveness signal.
                "state_age_s": s.get("state_age_s"),
                "state_unreadable": s.get("state_unreadable"),
            }
            if trader["state_unreadable"]:
                # R1 fold-4 F2: an unreadable book claims no number, never the casts' 0.
                for key in (
                    "equity_cents",
                    "realized_pnl_cents",
                    "cumulative_fees_cents",
                    "gross_pnl_cents",
                    "unrealized_pnl_cents",
                    "open_positions",
                ):
                    trader[key] = None
            traders.append(trader)
        # Stable sort by label for deterministic UI ordering.
        traders.sort(key=lambda t: (t.get("domain") or "", t.get("label") or ""))
        return {"traders": traders, "count": len(traders)}

    @router.get("/api/portal/data-freshness")
    async def api_portal_data_freshness(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-source data feed status: env-var present + last fetch age.

        Mirrors the audit script's data-feeds table so the dashboard
        surfaces in real-time what `scripts/audits/paper_trading_audit.py`
        captures in the markdown snapshot.
        """
        import os
        import time as _time
        from pathlib import Path as _Path

        feeds = [
            ("FMP", "FMP_API_KEY", ["data/festina/fundamentals.json"]),
            (
                "UnusualWhales",
                "UW_API_KEY",
                [
                    "data/festina/insider.json",
                    "data/festina/dark_pool.json",
                    "data/festina/options_flow.json",
                ],
            ),
            (
                "CryptoQuant",
                "CRYPTOQUANT_API_KEY",
                [
                    "data/crypto/exchange_flow_btc_reserve.parquet",
                    "data/crypto/exchange_flow_btc_inflow.parquet",
                ],
            ),
            (
                "Polygon",
                "POLYGON_API_KEY",
                ["data/equities/splits.parquet", "data/equities/dividends.parquet"],
            ),
            (
                "FRED",
                "FRED_API_KEY",
                ["data/crypto/macro_vix.parquet", "data/crypto/macro_dgs10.parquet"],
            ),
            ("Finnhub", "FINNHUB_API_KEY", ["data/equities/earnings_calendar.parquet"]),
            ("Alpaca IEX", "APCA_API_KEY_ID", ["data/equities/prices"]),
            ("Kraken", "KRAKEN_API_KEY", ["data/crypto/kraken"]),
            ("Kalshi", "KALSHI_KEY_ID", []),
            ("Deribit", "DERIBIT_CLIENT_ID", ["/tmp/sibyl-dx/deribit_edges.json"]),
            ("nflfastR", None, ["data/nfl"]),
            ("Statcast (MLB)", None, ["data/mlb"]),
        ]
        now = _time.time()
        results = []
        for source, env_var, probes in feeds:
            env_present = None if env_var is None else bool(os.environ.get(env_var))
            newest: float | None = None
            for p in probes:
                cand = _Path(p) if p.startswith("/") else project_root / p
                if cand.is_dir():
                    for f in cand.rglob("*"):
                        if f.is_file():
                            try:
                                m = f.stat().st_mtime
                            except OSError:
                                continue
                            if newest is None or m > newest:
                                newest = m
                else:
                    try:
                        m = cand.stat().st_mtime
                        if newest is None or m > newest:
                            newest = m
                    except OSError:
                        continue
            age_s = None if newest is None else (now - newest)
            results.append(
                {
                    "source": source,
                    "env_var": env_var,
                    "env_present": env_present,
                    "last_fetch_at": (
                        datetime.fromtimestamp(newest, tz=UTC).isoformat() if newest else None
                    ),
                    "age_s": age_s,
                    "status": (
                        "missing"
                        if newest is None
                        else "stale"
                        if age_s and age_s > 86400 * 2
                        else "fresh"
                    ),
                }
            )
        return {"feeds": results, "count": len(results)}

    @router.get("/api/portal/dx-strategies")
    async def api_portal_dx_strategies(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-strategy DX checkpoint summary (paper books only).

        Walks `data/dx_paper_*_checkpoint.json` — one per OCaml DX
        paper strategy — and surfaces NAV / position count / age. The
        existing /api/portfolio-greeks endpoint covers cross-strategy
        Greeks; this answers "per-strategy P&L".
        """
        import time as _time

        data_dir = project_root / "data"
        if not data_dir.is_dir():
            return {"strategies": [], "count": 0}
        out: list[dict[str, Any]] = []
        now = _time.time()
        for ckpt_path in sorted(data_dir.glob("dx_paper*checkpoint.json")):
            try:
                age_s = now - ckpt_path.stat().st_mtime
                blob = json.loads(ckpt_path.read_text())
            except Exception as exc:  # noqa: BLE001
                logger.debug("dx-strategies: %s parse failed: %s", ckpt_path.name, exc)
                continue
            # OCaml DX checkpoints share a rough shape — guard on dict.
            if not isinstance(blob, dict):
                continue
            positions = blob.get("positions") or []
            # OCaml DX paper checkpoints persist NAV as `total_equity_cents`
            # (see ocaml checkpoint serialization); include it in the fallback
            # chain so the panel's NAV column isn't blank for those books.
            nav = (
                blob.get("nav_cents")
                or blob.get("balance_cents")
                or blob.get("equity_cents")
                or blob.get("total_equity_cents")
            )
            # The OCaml checkpoint carries no root realized/unrealized (B1 fold-2 MUST
            # 6): those stay None, never a 0, and its pnl_tracker_state's SESSION
            # fields are passed under their own names (pnl_tracker.ml).
            realized = blob.get("realized_pnl_cents")
            unrealized = blob.get("unrealized_pnl_cents")
            tracker = blob.get("pnl_tracker_state")
            tracker = tracker if isinstance(tracker, dict) else {}
            strategy_name = blob.get("strategy") or ckpt_path.stem.replace("dx_paper_", "").replace(
                "_checkpoint", ""
            )
            out.append(
                {
                    "strategy": strategy_name,
                    "checkpoint": ckpt_path.name,
                    "nav_cents": nav,
                    "realized_pnl_cents": realized,
                    "unrealized_pnl_cents": unrealized,
                    "session_realized_pnl_cents": tracker.get("session_realized_cents"),
                    "session_unrealized_pnl_cents": tracker.get("session_unrealized_cents"),
                    "n_positions": (len(positions) if isinstance(positions, list) else 0),
                    "age_s": age_s,
                }
            )
        return {"strategies": out, "count": len(out)}

    @router.get("/api/portal/deep-hedger")
    async def api_portal_deep_hedger(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Deep-hedger deploy-gate + promotion state per underlying (ADR-012).

        Reads the training-cycle JSONL log + on-disk weight presence. ``active_path``
        is ``nn`` only when the deploy gate promoted weights to the OCaml-consumed
        path; otherwise ``analytical_fallback`` (the no-regression default). The
        gate holds until ADR-005 §5 clears (≥5 DL experts + settlement signal),
        so an empty / all-fallback view is working-as-designed today.
        """
        from sibyl.trading.hedging.status import deep_hedger_status

        return deep_hedger_status()

    @router.get("/api/portal/festina/ocaml-outputs")
    async def api_portal_festina_ocaml_outputs(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Latest values from OCaml festina_writer.ml.

        Audit 2026-05-24 §3b. The OCaml DX engine writes
        ``data/festina/{vol_term,vrp,stress_headroom}.json`` every cycle
        but the dashboard surfaced only their freshness. Per CLAUDE.md
        OCaml section, vrp + stress_headroom are sign-honest proxies
        until the realized-vol feed lands — the front-end widget header
        carries that caveat.

        Each sub-section returns ``status`` (`ok` / `missing` / `corrupt`)
        + ``value`` + ``age_s`` so the widget can render per-cell badges.
        The --shadow writer emits per-ticker cross-sectional ``scores``
        instead of a scalar; in that case ``value`` is their mean and
        ``n_scores`` carries the ticker count.
        """
        import time as _time

        # 2026-05-28: resolve per-file shadow-then-prod. When
        # FESTINA_OCAML_MODE=--shadow the scoring service writes to
        # data/festina_shadow/; once promoted to --live it writes
        # data/festina/. Prefer the shadow dir if present so the widget
        # renders in both modes + during the transition. Once --live
        # populates the production path this is effectively a no-op.
        shadow_dir = project_root / "data" / "festina_shadow"
        prod_dir = project_root / "data" / "festina"
        now = _time.time()

        def _read(name: str) -> dict[str, Any]:
            shadow_path = shadow_dir / name
            path = shadow_path if shadow_path.is_file() else (prod_dir / name)
            if not path.is_file():
                return {"status": "missing", "path": str(path)}
            try:
                blob = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                return {"status": "corrupt", "detail": str(exc)}
            age_s = round(now - path.stat().st_mtime, 1)
            # Two writer schemas:
            #  * Production festina_writer.ml emits a book-level scalar
            #    {"value": float, "computed_at": iso} (older variants keyed
            #    the metric name, e.g. {"vol_term": float}).
            #  * The --shadow scoring service emits per-ticker cross-sectional
            #    scores: {"as_of": iso, "source": name,
            #             "scores": {TICKER: float, ...}}.
            # Surface a scalar either way so the widget renders a number. For
            # the scores schema, collapse to the cross-sectional mean and tag
            # n_scores so the UI can label it as an aggregate, not a scalar
            # (2026-05-29 fix — shadow files previously rendered value=null).
            value: float | None = None
            n_scores: int | None = None
            if isinstance(blob, dict):
                for candidate_key in (
                    "value",
                    name.replace(".json", ""),
                    "vol_term",
                    "vrp",
                    "stress_headroom",
                ):
                    if candidate_key in blob:
                        try:
                            value = float(blob[candidate_key])
                            break
                        except (TypeError, ValueError):
                            continue
                if value is None and isinstance(blob.get("scores"), dict):
                    nums: list[float] = []
                    for raw in blob["scores"].values():
                        try:
                            nums.append(float(raw))
                        except (TypeError, ValueError):
                            continue
                    if nums:
                        value = sum(nums) / len(nums)  # cross-sectional mean
                        n_scores = len(nums)
            result: dict[str, Any] = {
                "status": "ok",
                "value": value,
                "age_s": age_s,
                # Shadow writer uses `as_of`; production uses `computed_at`.
                "computed_at": (
                    (blob.get("computed_at") or blob.get("as_of"))
                    if isinstance(blob, dict)
                    else None
                ),
            }
            if n_scores is not None:
                result["n_scores"] = n_scores
            return result

        return {
            "vol_term": _read("vol_term.json"),
            "vrp": _read("vrp.json"),
            "stress_headroom": _read("stress_headroom.json"),
        }

    @router.get("/api/portal/dx-live")
    async def api_portal_dx_live(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """OCaml DX live values — vol regime + top contract edges.

        Audit 2026-05-24 §3b: the IPC heartbeats panel surfaces only
        the *freshness* of `vol_regime.json` and `contract_edges.json`,
        not their contents. The OCaml DX engine writes both every
        cycle; this endpoint parses them server-side so the dashboard
        widget can show the regime classification + top-5 active edges
        without making the browser handle raw JSON.

        Returns a `status` field per sub-source (`ok` / `missing` /
        `corrupt`) so the front-end can soft-render each independently.
        """
        return _read_dx_live()

    @router.get("/api/portal/calendar/24h")
    async def api_portal_calendar_24h(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Operational calendar: settlements + scheduled fires + macro
        events for the next 24 hours.

        Audit 2026-05-24 §3g. The Tomorrow page answers "what would I
        trade tomorrow morning?" but doesn't include the operational
        calendar the operator needs to plan around (settlements due,
        timer fires, FOMC/CPI). This endpoint aggregates the three
        sources into one read; each sub-section soft-fails to a
        status field.
        """
        import shutil
        import subprocess
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        cutoff = now + timedelta(hours=24)

        # ── settlements due: scan paper book state files for tracked
        # orders whose expires_at falls within 24h.
        settlements: list[dict[str, Any]] = []
        data_dir = project_root / "data"
        if data_dir.is_dir():
            # The book table's PnLTracker books (B1): tracked_orders live only in
            # those checkpoints, and the old paper_*_state.json glob missed
            # weather_v2's (paper_state_weather_v2.json).
            from sibyl.monitoring.books import TRACKER, enumerate_books

            for book in enumerate_books():
                state_path = book.path(project_root)
                if book.parser != TRACKER or state_path is None or not state_path.is_file():
                    continue
                try:
                    blob = json.loads(state_path.read_text())
                except (OSError, json.JSONDecodeError):
                    continue
                tracked = blob.get("tracked_orders") or []
                if not isinstance(tracked, list):
                    continue
                for order in tracked:
                    if not isinstance(order, dict):
                        continue
                    exp_iso = order.get("expires_at") or order.get("settle_time")
                    if not exp_iso:
                        continue
                    try:
                        exp_dt = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=UTC)
                    except ValueError:
                        continue
                    if not (now <= exp_dt <= cutoff):
                        continue
                    settlements.append(
                        {
                            # The book key (a filename stem read "state_weather_v2").
                            "domain": book.key,
                            "contract_id": order.get("contract_id"),
                            "expires_at": exp_dt.isoformat(),
                            "hours_to_expiry": round((exp_dt - now).total_seconds() / 3600.0, 1),
                            "quantity": order.get("quantity"),
                            "side": order.get("side"),
                        }
                    )
        settlements.sort(key=lambda s: s["expires_at"])

        # ── scheduled systemd timer fires in next 24h.
        timers: dict[str, Any] = {"status": "ok", "items": []}
        if shutil.which("systemctl") is None:
            timers = {
                "status": "not_available",
                "detail": "systemctl not on PATH (test or non-systemd host)",
                "items": [],
            }
        else:
            try:
                proc = subprocess.run(
                    [
                        "systemctl",
                        "--user",
                        "list-timers",
                        "--no-pager",
                        "--no-legend",
                        "--output=json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode != 0:
                    timers = {
                        "status": "error",
                        "detail": proc.stderr.strip()[:200],
                        "items": [],
                    }
                else:
                    raw_timers = json.loads(proc.stdout or "[]")
                    if not isinstance(raw_timers, list):
                        raw_timers = []
                    upcoming: list[dict[str, Any]] = []
                    for t in raw_timers:
                        if not isinstance(t, dict):
                            continue
                        next_dt = _parse_timer_next(t.get("next"))
                        if next_dt is None:
                            continue
                        if not (now <= next_dt <= cutoff):
                            continue
                        upcoming.append(
                            {
                                "unit": t.get("unit"),
                                "activates": t.get("activates"),
                                "next_at": next_dt.isoformat(),
                                "hours_until": round((next_dt - now).total_seconds() / 3600.0, 1),
                            }
                        )
                    upcoming.sort(key=lambda x: x["next_at"])
                    timers = {"status": "ok", "items": upcoming[:50]}
            except (
                subprocess.TimeoutExpired,
                json.JSONDecodeError,
                FileNotFoundError,
            ) as exc:
                timers = {"status": "error", "detail": str(exc), "items": []}

        # ── macro events: the shared FOMC/CPI/Jobs/GDP release calendar (static
        # dated releases — sibyl.domains.shared.calendar) PLUS any operator-curated
        # data/macro_calendar.json overlay. Previously read ONLY the operator JSON,
        # which doesn't exist on gmk → the macro panel was permanently empty even
        # with a FOMC decision tomorrow.
        upcoming_macro: list[dict[str, Any]] = []
        try:
            from sibyl.domains.shared.calendar import (
                CPI_DATES,
                FOMC_DATES,
                GDP_DATES,
                JOBS_DATES,
            )

            for label, dates in (
                ("FOMC rate decision", FOMC_DATES),
                ("CPI release", CPI_DATES),
                ("Jobs report", JOBS_DATES),
                ("GDP release", GDP_DATES),
            ):
                for d in dates:
                    dt = d if d.tzinfo is not None else d.replace(tzinfo=UTC)
                    if now <= dt <= cutoff:
                        upcoming_macro.append(
                            {
                                "event": label,
                                "domain": "economics",
                                "at": dt.isoformat(),
                                "hours_until": round((dt - now).total_seconds() / 3600.0, 1),
                            }
                        )
        except Exception as exc:  # noqa: BLE001 — calendar is best-effort
            logger.debug("calendar/24h: shared macro calendar unavailable: %s", exc)

        macro_path = data_dir / "macro_calendar.json"
        if macro_path.is_file():
            try:
                raw = json.loads(macro_path.read_text())
                events = raw if isinstance(raw, list) else raw.get("events", [])
                for e in events:
                    if not isinstance(e, dict):
                        continue
                    at_iso = e.get("at") or e.get("when") or e.get("ts")
                    if not at_iso:
                        continue
                    try:
                        at_dt = datetime.fromisoformat(str(at_iso).replace("Z", "+00:00"))
                        if at_dt.tzinfo is None:
                            at_dt = at_dt.replace(tzinfo=UTC)
                    except ValueError:
                        continue
                    if not (now <= at_dt <= cutoff):
                        continue
                    upcoming_macro.append(
                        {
                            "event": e.get("event") or e.get("name") or "(unnamed)",
                            "domain": e.get("domain"),
                            "at": at_dt.isoformat(),
                            "hours_until": round((at_dt - now).total_seconds() / 3600.0, 1),
                        }
                    )
            except (OSError, json.JSONDecodeError) as exc:
                logger.debug("calendar/24h: operator macro overlay unreadable: %s", exc)
        upcoming_macro.sort(key=lambda x: x["at"])
        macro: dict[str, Any] = {"status": "ok", "items": upcoming_macro}

        return {
            "generated_at": now.isoformat(),
            "window_hours": 24,
            "settlements": settlements,
            "timers": timers,
            "macro": macro,
        }

    @router.get("/api/portal/crypto-experts")
    async def api_portal_crypto_experts(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-expert state for the v17 crypto cohort.

        Audit 2026-05-24 §3f. Crypto runs a 12-expert ensemble
        (TFT/Mamba/iTransformer/KAN/WaveNet plus the v16b XGBoost
        baseline), but the dashboard surfaced none of it — operator
        couldn't see which expert contributed what to the latest
        signal or whether any architecture had degraded.

        Aggregates three sources, each per-expert:

        1. **`models/registry.json`** — canonical for trained_at,
           status, n_features, val metrics (accuracy / AUC / Brier).
        2. **`data/research/tournament_state_crypto.json`** — when
           present, surfaces tournament leaderboard rolling metrics
           (mean_ic / last_ic / consecutive_lead_rounds). Empty
           until the first crypto tournament round.
        3. **`data/validator_outcomes.jsonl`** — last-signal direction
           per expert, derived from the most-recent settlement event
           with a `model_id` matching the expert. Empty until the
           shadow paper trader has settled at least one contract.

        Each sub-source is best-effort; missing files yield empty
        fields, never errors.
        """
        out: dict[str, Any] = {
            "experts": [],
            "cohort_label": "v17",
            "baseline_model_id": "crypto_v16b",
        }

        # ── 1. Registry — canonical training state.
        registry_path = project_root / "models" / "registry.json"
        registry: dict[str, Any] = {}
        if registry_path.is_file():
            try:
                registry = json.loads(registry_path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("crypto-experts: registry read failed: %s", exc)
                return {**out, "status": "registry_corrupt", "detail": str(exc)}
        else:
            return {**out, "status": "registry_missing"}

        # Cohort filter: every `crypto_*_v17` entry + the v16b baseline.
        cohort_ids = sorted(
            k
            for k in registry
            if (k.startswith("crypto_") and k.endswith("_v17") and k != "crypto_v17")
            or k == "crypto_v16b"
        )

        # ── 2. Tournament state (optional).
        tournament_path = project_root / "data" / "research" / "tournament_state_crypto.json"
        leaderboard: dict[str, dict[str, Any]] = {}
        if tournament_path.is_file():
            try:
                blob = json.loads(tournament_path.read_text())
                entries = blob.get("leaderboard") or blob.get("entries") or []
                if isinstance(entries, list):
                    for e in entries:
                        if not isinstance(e, dict):
                            continue
                        name = e.get("challenger_name") or e.get("model_id")
                        if name:
                            leaderboard[str(name)] = e
            except (OSError, json.JSONDecodeError):
                pass

        # ── 3. Last-signal per expert from validator_outcomes.
        # Read last ~1000 lines of jsonl (newest events). One pass,
        # remember newest per model_id.
        outcomes_path = project_root / "data" / "validator_outcomes.jsonl"
        last_signal: dict[str, dict[str, Any]] = {}
        if outcomes_path.is_file():
            try:
                lines = outcomes_path.read_text().splitlines()[-1000:]
                for line in reversed(lines):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    mid = row.get("model_id")
                    if mid and mid not in last_signal:
                        last_signal[mid] = row
            except OSError:
                pass

        # ── Compose per-expert rows.
        for mid in cohort_ids:
            entry = registry.get(mid) or {}
            if not isinstance(entry, dict):
                continue
            metrics = entry.get("metrics") or {}
            lb = leaderboard.get(mid) or {}
            sig = last_signal.get(mid) or {}
            # Explicit None-check, not `or`: a legitimate predicted prob of 0.0
            # is falsy and was being dropped to the fallback (then to neutral).
            sig_prob = sig.get("signal_predicted_prob")
            if sig_prob is None:
                sig_prob = sig.get("predicted_prob")
            direction: str | None = None
            if isinstance(sig_prob, int | float):
                # >0.55 = long lean; <0.45 = short lean; in-between neutral.
                if sig_prob > 0.55:
                    direction = "long"
                elif sig_prob < 0.45:
                    direction = "short"
                else:
                    direction = "neutral"
            out["experts"].append(
                {
                    "model_id": mid,
                    "architecture": (
                        mid.replace("crypto_", "").replace("_v17", "")
                        if "_v17" in mid
                        else "xgboost"
                    ),
                    "status": entry.get("status"),
                    "trained_at": entry.get("trained_at"),
                    "n_features": entry.get("n_features"),
                    "val_brier": metrics.get("brier") if isinstance(metrics, dict) else None,
                    "val_auc": metrics.get("auc") if isinstance(metrics, dict) else None,
                    "val_accuracy": metrics.get("accuracy") if isinstance(metrics, dict) else None,
                    "tournament_mean_ic": lb.get("mean_ic"),
                    "tournament_last_ic": lb.get("last_ic"),
                    "tournament_consecutive_lead_rounds": lb.get("consecutive_lead_rounds"),
                    "tournament_n_rounds": lb.get("n_rounds"),
                    "last_signal_prob": sig_prob,
                    "last_signal_direction": direction,
                    "last_signal_at": sig.get("settled_at") or sig.get("ts"),
                }
            )

        out["status"] = "ok"
        out["n_experts"] = len(out["experts"])
        out["tournament_populated"] = bool(leaderboard)
        out["signals_populated"] = bool(last_signal)
        return out

    @router.get("/api/portal/pnl/by-sleeve")
    async def api_portal_pnl_by_sleeve(
        period: str = Query(default="all", pattern="^(all|daily)$"),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-sleeve PnL attribution (WS-FLY FLY-4).

        Reads the canonical PnLAttributor artifact
        (``data/pnl_attribution.json``) and rolls it up per book sleeve —
        equities / futures / commodity / fx / options-overlay — via
        :meth:`PnLAttributor.summarize_by_sleeve`. The N-book orchestrator
        (FLY-4) allocates capital per sleeve; this is the matching
        observability so each sleeve's realized edge/cost is visible
        separately instead of buried in a book-total.

        Honest-empty (``not_tracked``) when no producer has persisted the
        artifact yet — the attributor is a library; a writer wires in as each
        sleeve's executor tags trades with ``sleeve=...``.
        """
        from dataclasses import asdict

        path = project_root / "data" / "pnl_attribution.json"
        if not path.is_file():
            return {
                "status": "not_tracked",
                "detail": (
                    "No PnL attribution artifact yet (expected at "
                    "data/pnl_attribution.json). Tag trades via "
                    "PnLAttributor.attribute_trade(..., sleeve=...) and persist "
                    "with .save() to enable this widget."
                ),
                "sleeves": {},
            }
        try:
            from sibyl.monitoring.pnl_attribution import PnLAttributor

            attr = PnLAttributor.load(path)
            by_sleeve = attr.summarize_by_sleeve(period=period)
        except Exception as exc:  # noqa: BLE001 — honest error, never 500 the page
            logger.warning("pnl/by-sleeve: read failed: %s", exc)
            return {"status": "error", "detail": str(exc), "sleeves": {}}

        return {
            "status": "ok" if by_sleeve else "no_data",
            "period": period,
            "sleeves": {
                sleeve: [asdict(s) for s in summaries] for sleeve, summaries in by_sleeve.items()
            },
        }

    @router.get("/api/portal/rolling-ic")
    async def api_portal_rolling_ic(
        days: int = Query(default=365, ge=30, le=730),
        horizon_days: int = Query(default=90, ge=1, le=720),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-domain rolling Rank IC over the last N days.

        Default ``horizon_days`` is **90** to match the writer
        (``sibyl-festina-composite-backfill``, which persists 90d rows): the
        reader previously defaulted to 252 and so never matched a single
        persisted row — the alarm read ``no_data`` forever. 90d is the operative
        leading proxy; the formal ADR-002 horizon (252d) only accrues enough
        matured Festina runs to plot in ~2027. 2026-06-03 fix.

        Audit 2026-05-24 §3e. ADR-002's revisit trigger is
        "v7 rolling Rank IC < 0.08 for 2 quarters" — but no widget
        surfaced the time-series of Rank IC needed to watch that
        threshold cross. This endpoint pulls `festina_composite_stats`
        for equities (the only domain that currently persists a
        rolling series). Other domains report as
        ``"status": "not_tracked"`` so the alpha-health page can
        show a placeholder + flag the gap honestly.

        The 0.08 trigger threshold travels in the response so the
        front-end can render the horizontal line + alarm state
        without recomputing it.
        """
        ADR_002_TRIGGER = 0.08
        domains: dict[str, dict[str, Any]] = {}

        # Equities — festina_composite_stats has the canonical rolling
        # Rank IC. Filter to the requested horizon + a single benchmark
        # (SPY by default) so the series is comparable across runs.
        try:
            from sibyl.db import get_db

            with get_db().get_connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_at, rank_ic
                      FROM festina_composite_stats
                     WHERE horizon_days = %s
                       AND benchmark = 'SPY'
                       AND run_at >= now() - (%s || ' days')::interval
                       AND rank_ic IS NOT NULL
                     ORDER BY run_at ASC
                    """,
                    (horizon_days, str(days)),
                )
                rows = cur.fetchall()
            # Build the raw float series first (typed list[float]) so
            # mypy can prove `rank_ic` is never None before the <
            # comparison. Then materialise the dashboard shape.
            ic_values: list[float] = [float(r[1]) for r in rows]
            series: list[dict[str, Any]] = [
                {
                    "run_at": r[0].isoformat() if r[0] else None,
                    "rank_ic": ic_values[i],
                }
                for i, r in enumerate(rows)
            ]
            latest_ic: float | None = ic_values[-1] if ic_values else None
            below_trigger_runs = sum(1 for v in ic_values if v < ADR_002_TRIGGER)
            # When there's no series yet, explain *why* (substrate maturity), so
            # the panel reads "maturing" not "broken". The IC join needs a Festina
            # run that's matured `horizon_days` forward; runs only began recently.
            maturity_note: str | None = None
            if not series:
                with get_db().get_connection() as conn2, conn2.cursor() as cur2:
                    cur2.execute("SELECT min(run_at), count(*) FROM festina_runs")
                    mrow = cur2.fetchone()
                earliest = mrow[0] if mrow else None
                if earliest is not None:
                    from datetime import timedelta as _td

                    matures = earliest + _td(days=horizon_days)
                    maturity_note = (
                        f"No matured {horizon_days}d IC yet — Festina runs began "
                        f"{earliest.date().isoformat()}; first {horizon_days}d point "
                        f"matures ~{matures.date().isoformat()}."
                    )
                else:
                    maturity_note = "No Festina runs recorded yet."
            domains["equities"] = {
                "status": "ok" if series else "no_data",
                "horizon_days": horizon_days,
                "series": series,
                "n_points": len(series),
                "latest_rank_ic": latest_ic,
                "below_trigger_runs": below_trigger_runs,
                "below_trigger_now": (latest_ic is not None and latest_ic < ADR_002_TRIGGER),
                "maturity_note": maturity_note,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("rolling-ic: equities read failed: %s", exc)
            domains["equities"] = {"status": "error", "detail": str(exc), "series": []}

        # Other domains — read per-domain JSONL sidecars when present.
        # Audit 2026-05-25 §3e follow-up: instead of hardcoding
        # `not_tracked` for all 7 domains, read
        # `data/<domain>/rolling_ic.jsonl` if the settlement consumer
        # has written one. Each line is one rolling-IC computation:
        # `{computed_at, rank_ic, n_observations, ...}`. Falls through
        # to `not_tracked` when the file is absent so the widget keeps
        # its honest-empty behavior until per-domain writers ship.
        from datetime import UTC, datetime, timedelta

        cutoff_dt = datetime.now(UTC) - timedelta(days=days)
        # Auto-detect sidecar domains instead of hardcoding the writer list
        # (2026-07-02): the baseline domains always render (honest
        # `not_tracked` when the file is absent), and ANY new
        # `data/<domain>/rolling_ic.jsonl` a future writer ships (options,
        # commodity, …) is picked up with zero edits here. Equities keeps its
        # DB-backed series above — an equities sidecar is deliberately ignored.
        baseline = ("crypto", "nfl", "mlb", "nhl", "weather", "economics", "futures")
        try:
            discovered = sorted(
                p.parent.name
                for p in (project_root / "data").glob("*/rolling_ic.jsonl")
                if p.parent.name != "equities"
            )
        except OSError:
            discovered = []
        sidecar_domains = list(baseline) + [d for d in discovered if d not in baseline]
        # Wired-vs-unwired split (Pulse repair 2026-07-12): a missing sidecar
        # for a domain the ADR-021 scoreboard is LIVE for means "writer wired,
        # no settled window has produced a point yet" — conflating that with
        # `not_tracked` ("no writer exists") made off-season domains and
        # genuinely-unwired domains indistinguishable. Fail-soft: an import
        # error keeps the legacy behavior for every domain.
        try:
            from sibyl.monitoring.scoreboard import ScoreboardConfig as _SbCfg

            _sb_cfg = _SbCfg()
            wired_domains = (
                set(_sb_cfg.domains)
                | set(_sb_cfg.scalar_bracket_domains)
                | set(_sb_cfg.crps_domains)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("rolling-ic: scoreboard config unavailable: %s", exc)
            wired_domains = set()
        # Production-model ids for the era filter below (fail-soft — a dead
        # registry just disables the filter entirely; see the filter comment).
        prod_model_ids: dict[str, str] = {}
        try:
            from sibyl.models.registry import ModelRegistry as _Registry

            _reg = _Registry()
            for _rd in sidecar_domains:
                try:
                    _prod = _reg.get_production(_rd)
                except Exception:  # noqa: BLE001
                    continue
                if _prod is not None:
                    prod_model_ids[_rd] = str(_prod.model_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rolling-ic: model registry unavailable: %s", exc)
            prod_model_ids = {}
        for d in sidecar_domains:
            sidecar = project_root / "data" / d / "rolling_ic.jsonl"
            if not sidecar.is_file():
                if d in wired_domains:
                    domains[d] = {
                        "status": "awaiting_data",
                        "detail": (
                            f"{d} scoreboard writer is wired (ADR-021) — no "
                            "settled window has produced a series point yet; "
                            f"first settlements create data/{d}/rolling_ic.jsonl "
                            "automatically."
                        ),
                        "series": [],
                    }
                else:
                    domains[d] = {
                        "status": "not_tracked",
                        "detail": (
                            f"{d} domain doesn't persist a rolling Rank IC "
                            f"series yet (expected at data/{d}/rolling_ic.jsonl). "
                            "Add a per-domain settlement-consumer writer to "
                            "enable this widget."
                        ),
                        "series": [],
                    }
                continue
            try:
                raw_lines = [line for line in sidecar.read_text().splitlines() if line.strip()]
            except OSError as exc:
                domains[d] = {
                    "status": "error",
                    "detail": f"read failed: {exc}",
                    "series": [],
                }
                continue
            # A domain's sidecar is homogeneous in metric: binary domains write
            # rank_ic lines (metric_kind='brier'); scalar-bracket domains (crypto)
            # write RPS lines (metric_kind='rps', lower=better). RPS is surfaced on
            # its OWN orientation — it MUST NOT be plotted on the rank_ic axis (a
            # lower-is-better score on a higher-is-better axis would invert the
            # reading). The ADR-002 0.08 trigger is a rank_ic concept and does not
            # apply to RPS.
            d_ic_values: list[float] = []
            d_rps_values: list[float] = []
            d_crps_values: list[float] = []
            d_series: list[dict[str, Any]] = []
            d_crps_units: str | None = None
            # Every model id seen on ANY in-window row (including rows whose
            # metric value is null, e.g. a fresh model's first windows before
            # rank_ic is computable) — the era filter below needs to know a new
            # production model is WRITING even before it has plottable points.
            d_models_seen: list[str] = []
            for line in raw_lines:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                ts_iso = row.get("computed_at") or row.get("ts")
                if ts_iso is None:
                    continue
                try:
                    ts_dt = datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00"))
                    if ts_dt.tzinfo is None:
                        ts_dt = ts_dt.replace(tzinfo=UTC)
                except ValueError:
                    continue
                if ts_dt < cutoff_dt:
                    continue
                row_model = row.get("model_id")
                if row_model:
                    d_models_seen.append(str(row_model))
                if row.get("metric_kind") == "crps":
                    # Weather CRPS ladder series (#52-weather): the plotted
                    # value is `value` (metric units, LOWER is better) — like
                    # RPS it must never land on the rank_ic axis, and the
                    # ADR-002 trigger does not apply.
                    crps_raw = row.get("value")
                    if crps_raw is None:
                        continue
                    try:
                        crps_val = float(crps_raw)
                    except (TypeError, ValueError):
                        continue
                    d_crps_values.append(crps_val)
                    d_crps_units = row.get("units") or d_crps_units
                    d_series.append(
                        {
                            "run_at": ts_dt.isoformat(),
                            "crps": crps_val,
                            "metric_kind": "crps",
                            "units": row.get("units"),
                            "metric": row.get("metric"),
                            "n_events": row.get("n_events"),
                            "model_id": row.get("model_id"),
                        }
                    )
                elif row.get("metric_kind") == "rps":
                    rps_raw = row.get("rps")
                    if rps_raw is None:
                        continue
                    try:
                        rps_val = float(rps_raw)
                    except (TypeError, ValueError):
                        continue
                    d_rps_values.append(rps_val)
                    # Void-exclusion count (panel review): partitions dropped as
                    # incomplete (a never-settled bracket excludes its event
                    # perpetually). Surface it so a rising exclusion rate is visible.
                    d_incomplete = row.get("n_incomplete_events")
                    d_series.append(
                        {
                            "run_at": ts_dt.isoformat(),
                            "rps": rps_val,
                            "metric_kind": "rps",
                            "n_incomplete_events": d_incomplete,
                            "model_id": row.get("model_id"),
                        }
                    )
                else:
                    rank_ic_raw = row.get("rank_ic")
                    if rank_ic_raw is None:
                        continue
                    try:
                        rank_ic_val = float(rank_ic_raw)
                    except (TypeError, ValueError):
                        continue
                    d_ic_values.append(rank_ic_val)
                    d_series.append(
                        {
                            "run_at": ts_dt.isoformat(),
                            "rank_ic": rank_ic_val,
                            "model_id": row.get("model_id"),
                        }
                    )
            # Era filter (Pulse repair 2026-07-12, panel round 2): after a
            # model rotation (e.g. mlb_v1 → mlb_honest2 rebaseline, ADR-025)
            # the sidecar holds BOTH eras' points — plotting them as one
            # series blends a deprecated leak-era model into the current
            # model's skill reading. Applies to EVERY metric kind (rps/crps
            # rotate too). The filter runs ONLY when the registry names a
            # production model for the domain: any newest-writing heuristic
            # is unsafe because one settlement sweep appends a line PER model
            # (intra-sweep order is arbitrary), so with no registry guidance
            # we show everything and surface the model count instead of
            # guessing. Legacy files with no model_id anywhere are untouched.
            # Withheld points are COUNTED, never silently dropped. Unlabeled
            # (model_id-less) rows in an otherwise-labeled file are counted
            # as stale — they cannot be attributed to the production era.
            n_stale_model_points = 0
            active_model: str | None = None
            n_models_in_series = len(set(d_models_seen))
            _prod_id = prod_model_ids.get(d)
            if _prod_id is not None and d_models_seen:
                active_model = _prod_id
                kept = [p for p in d_series if p.get("model_id") == active_model]
                n_stale_model_points = len(d_series) - len(kept)
                if not kept and n_stale_model_points:
                    # The production model has no plottable points yet (its
                    # rows are all-null, or it hasn't written at all — e.g.
                    # nhl off-season after a rebaseline) — awaiting_data beats
                    # showing the old era's series as if it were current skill.
                    _metric = "crps" if d_crps_values else "rps" if d_rps_values else "rank_ic"
                    domains[d] = {
                        "status": "awaiting_data",
                        "metric": _metric,
                        "orientation": (
                            "higher_is_better" if _metric == "rank_ic" else "lower_is_better"
                        ),
                        "detail": (
                            f"production model {active_model} has no plottable "
                            f"points yet; {n_stale_model_points} point(s) from "
                            "prior model era(s) withheld (era mixing)."
                        ),
                        "series": [],
                        "n_points": 0,
                        "active_model": active_model,
                        "n_stale_model_points": n_stale_model_points,
                        "n_models_in_series": n_models_in_series,
                        "latest_rank_ic": None,
                        "below_trigger_now": None,
                    }
                    continue
                d_series = kept
                d_ic_values = [p["rank_ic"] for p in d_series if "rank_ic" in p]
                d_rps_values = [p["rps"] for p in d_series if "rps" in p]
                d_crps_values = [p["crps"] for p in d_series if "crps" in p]
            is_rps = bool(d_rps_values) and not d_ic_values
            is_crps = bool(d_crps_values) and not d_ic_values and not d_rps_values
            if is_crps:
                # Units from the KEPT rows (last non-null) — the pre-filter
                # accumulator could reflect a withheld era's units.
                kept_units = next(
                    (p.get("units") for p in reversed(d_series) if p.get("units")),
                    d_crps_units,
                )
                domains[d] = {
                    "status": "ok",
                    "metric": "crps",
                    "orientation": "lower_is_better",
                    "units": kept_units,
                    "series": d_series,
                    "n_points": len(d_series),
                    "latest_crps": d_crps_values[-1],
                    "active_model": active_model,
                    "n_stale_model_points": n_stale_model_points,
                    "n_models_in_series": n_models_in_series,
                    # CRPS is in the metric's own units — no IC trigger, no IC.
                    "latest_rank_ic": None,
                    "below_trigger_now": None,
                }
            elif is_rps:
                d_latest_rps = d_rps_values[-1] if d_rps_values else None
                latest_incomplete = d_series[-1].get("n_incomplete_events") if d_series else None
                domains[d] = {
                    "status": "ok" if d_series else "no_data",
                    "metric": "rps",
                    "orientation": "lower_is_better",
                    "series": d_series,
                    "n_points": len(d_series),
                    "latest_rps": d_latest_rps,
                    "active_model": active_model,
                    "n_stale_model_points": n_stale_model_points,
                    "n_models_in_series": n_models_in_series,
                    # Void-exclusion (panel review): partitions excluded as
                    # incomplete in the latest window — a never-settled leg keeps
                    # its event excluded perpetually. Visible, not silent.
                    "latest_n_incomplete_events": latest_incomplete,
                    # ADR-002 IC trigger is not an RPS concept — null it so the
                    # front-end never renders an IC threshold against an RPS series.
                    "latest_rank_ic": None,
                    "below_trigger_now": None,
                }
            else:
                d_latest = d_ic_values[-1] if d_ic_values else None
                d_below_runs = sum(1 for v in d_ic_values if v < ADR_002_TRIGGER)
                domains[d] = {
                    "status": "ok" if d_series else "no_data",
                    "metric": "rank_ic",
                    "orientation": "higher_is_better",
                    "series": d_series,
                    "n_points": len(d_series),
                    "active_model": active_model,
                    "n_stale_model_points": n_stale_model_points,
                    "n_models_in_series": n_models_in_series,
                    "latest_rank_ic": d_latest,
                    "below_trigger_runs": d_below_runs,
                    "below_trigger_now": (d_latest is not None and d_latest < ADR_002_TRIGGER),
                }

        return {
            "domains": domains,
            "horizon_days": horizon_days,
            "window_days": days,
            "adr_002_trigger": ADR_002_TRIGGER,
            "benchmark": "SPY",
        }

    @router.get("/api/portal/futures")
    async def api_portal_futures(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Futures dashboard panel — ADR-003 production-layer visibility.

        Aggregates active positions, latest TSMOM signals, beta-hedge
        target, CME roll calendar, and allocation snapshot into one
        payload for the `/portal/futures` page. Each sub-section
        soft-fails to a status/empty result so the page renders even
        if one source is broken.

        See `monitoring/futures_panel.py` for the assembly logic.
        """
        from sibyl.monitoring.futures_panel import FuturesPanelReader

        reader = FuturesPanelReader(project_root)
        return reader.assemble().to_dict()

    @router.get("/api/portal/festina/worklist")
    async def api_portal_festina_worklist(
        capital: float = Query(default=5000.0, gt=0),
        discount_pct: float = Query(default=2.0, ge=0, le=50),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Recommended-Actions worklist — display-only equity order plan.

        Shows the equity trades Festina would take from the latest
        conviction run, ranked by conviction composite (DESC), diffed
        against the operator's live Public.com holdings into BUY/ADD/
        TRIM/EXIT intents with both a market and a discounted limit. The
        operator places these in Public themselves — **no order is routed
        from here**.

        Each sub-read soft-fails into ``payload.errors[<section>]`` so a
        missing run / unreachable ledger / allocator error degrades that
        section to empty rather than 500-ing the page. The whole call is
        also wrapped fail-open like ``api_portal_futures`` so an
        unexpected error returns an empty payload, not a 500.

        See ``monitoring/recommendations_panel.py`` for the assembly logic.
        """
        from sibyl.monitoring.recommendations_panel import WorklistReader

        try:
            reader = WorklistReader(project_root)
            return reader.assemble(capital_dollars=capital, discount_pct=discount_pct).to_dict()
        except Exception as exc:  # noqa: BLE001 — never 500 the dashboard
            logger.warning("festina-worklist: assemble failed: %s", exc)
            return {
                "header": {},
                "rows": [],
                "errors": {"fatal": _safe_error(exc)},
                "generated_at": "",
            }

    @router.get("/api/portal/risk-lens")
    async def api_portal_risk_lens(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Risk-lens panel — three risk-substrate sources with no prior surface.

        * D4 Greeks-decomposed P&L attribution (theta-carry vs directional vs
          vega), read from the OCaml trader's IPC.
        * B2 feature-drift de-lever armed-status per production model (which
          models ship a PSI reference that arms the Kelly shrink).
        * Copula tail stress — t-copula vs Gaussian-copula portfolio worst-case +
          5% CVaR on a liquid-ETF basket (observability; does not gate trading).

        Each section soft-fails to a status result. See
        ``monitoring/risk_lens_panel.py`` for the assembly logic.
        """
        from sibyl.monitoring.risk_lens_panel import RiskLensPanelReader

        reader = RiskLensPanelReader(project_root)
        return reader.assemble().to_dict()

    @router.get("/api/portal/equities-horizons")
    async def api_portal_equities_horizons(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Per-horizon equities paper-book equity series.

        Sources ``reader.read_paper_states()`` — ledger-first per #811:
        each equities horizon row comes from its value ledger
        (``data/equities_value_<H>d_ledger.json`` for the 30/60/90/120/250d
        cohorts, the bare ``data/equities_value_ledger.json`` for the
        primary 252d book), with the ADR-013 residual snapshot
        (``paper_equities_<H>d_state.json``) only as a fallback when no
        ledger exists.

        2026-06-09 audit F#9: the previous implementation re-read the
        residual snapshots directly and recomputed
        initial(0)+realized(249)+unrealized(0) — every horizon rendered
        $2.49 / 0 open / 0 samples while the real NAV + holdings +
        nav_history lived in the value ledgers.
        """
        try:
            states = reader.read_paper_states()
        except Exception as exc:  # noqa: BLE001 — never crash the dashboard
            logger.warning("equities-horizons: read_paper_states failed: %s", exc)
            return {"horizons": [], "count": 0, "error": _safe_error(exc)}
        horizons: list[dict[str, Any]] = []
        seen: set[int] = set()
        for s in states:
            if s.get("domain") != "equities":
                continue
            # Label is "Equities <H>d" for both ledger- and residual-backed
            # rows; the trailing token carries the horizon.
            token = (s.get("label") or "").split()[-1]
            if not token.endswith("d"):
                continue
            try:
                horizon = int(token[:-1])
            except ValueError:
                continue
            if horizon in seen:
                continue
            history = s.get("pnl_history") or []
            # Compact: keep at most last 252 points (1 trading year)
            history_compact = history[-252:] if len(history) > 252 else history
            unreadable = s.get("state_unreadable")
            horizons.append(
                {
                    "horizon_days": horizon,
                    # R1 fold-4 F2: an unreadable ledger has no equity or count, never 0.
                    "equity_cents": None if unreadable else int(s.get("equity_cents") or 0),
                    "open_positions": None if unreadable else int(s.get("open_positions") or 0),
                    "state_unreadable": unreadable,
                    "pnl_history": history_compact,
                    # Book start (epoch seconds, ledger-backed rows only) —
                    # cohortLeverStatus derives "convergent until" from it
                    # (2026-07-17 RC-6). None for residual-snapshot fallbacks;
                    # the frontend then makes no cap claim for the row.
                    "started_at": s.get("started_at"),
                }
            )
            seen.add(horizon)
        horizons.sort(key=lambda r: r["horizon_days"])
        return {"horizons": horizons, "count": len(horizons)}

    @router.get("/api/portal/festina/es-stress-soak")
    async def api_portal_festina_es_stress_soak(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """ES Bates side-by-side soak comparison (FU2 PR-4 substrate).

        Reads the equity ``stress_headroom.json`` and the ES variant
        ``es_stress_headroom.json`` (FU2 PR-3, #387) and returns both
        sides for the 7-day soak gate in
        ``docs/runbooks/es_bates_shadow_soak.md``. Operator-observability
        only — no PortfolioOrchestrator wiring yet; that lands in a
        follow-up after the soak passes sign + magnitude checks.

        Returns ``es_enabled=false`` when the ES artifact is missing, so
        the UI can render "soak not yet writing" instead of a load error.
        """
        from sibyl.ipc.festina_artifacts import read_stress_soak_comparison

        comp = read_stress_soak_comparison()

        def _serialize(
            entry: Any,
        ) -> dict[str, Any] | None:
            if entry is None:
                return None
            return {
                "as_of": entry.as_of,
                "source": entry.source,
                "scores": dict(entry.scores),
                "file_mtime": entry.file_mtime,
            }

        return {
            "equity": _serialize(comp.equity),
            "es": _serialize(comp.es),
            "es_enabled": comp.es_enabled,
            "equity_mean": comp.equity_mean,
            "es_mean": comp.es_mean,
            "sign_agreement": comp.sign_agreement,
            "magnitude_ratio": comp.magnitude_ratio,
        }

    @router.get("/api/portal/festina/shadow-pnl")
    async def api_portal_festina_shadow_pnl(
        horizon: int = Query(default=90, ge=1, le=720),
        benchmark: str = Query(default="SPY"),
        limit: int = Query(default=180, ge=1, le=720),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Festina shadow-cohort cumulative P&L — answers _is Festina profitable?_

        Builds a cumulative P&L series from ``festina_shadow_pnl`` (migration
        022) — one point per Festina run with a matured composite-cohort row,
        ordered by ``run_id``, with a running cumulative for the green/red
        header badge. ``limit`` counts runs. (Real ``festina_shadow_pnl`` rows —
        nothing synthetic; the prior "synthetic NAV" wording was a misnomer.)
        ``benchmark`` is accepted for backward compatibility but does not filter:
        the sweep prices every row against its one benchmark (SPY). The field
        semantics, including the legacy ``cumulative_excess_cents``, are on
        ``_read_festina_shadow_pnl``.

        Uses ``get_db()`` (the from-env pooled handle) — a bare
        ``SibylDatabase()`` defaults to host ``localhost``, which is refused on
        gmk (env pins ``DB_HOST=127.0.0.1``), so every call errored and the UI
        rendered a benign "$0.00 / no matured trades" instead of the failure.
        2026-06-03 fix.

        Body factored to the module-level ``_read_festina_shadow_pnl`` so the
        ``/api/portal/festina`` composite shares the same code path.
        """
        return await asyncio.to_thread(_read_festina_shadow_pnl, horizon, benchmark, limit)

    # -- Hover-card popover data --------------------------------------------

    @router.get("/api/portal/hover-card")
    async def api_portal_hover_card(
        type: str = Query(..., pattern=r"^(strategy|model|ticker)$"),
        id: str = Query(..., min_length=1, max_length=128),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return a small structured summary for hover-card popovers.

        Type-specific shapes:
            strategy → {strategy, halted, day_pnl_usd, last_fill_at,
                        sparkline:[..], fills_30d, total_realized_usd}
            model    → {model_id, status, rank_ic, ic_ir, last_retrain, domain}
            ticker   → {ticker, last_close, day_change_pct,
                        sec_alerts_count}

        All endpoints fail soft — never raise; if the underlying lookup
        misses, return 404 so the front-end can surface "no data".
        """
        return _build_hover_card(project_root, type, id)

    # -- Chat-ops surfaces (OpenClaw integration) ---------------------------

    @router.get("/api/portal/chatops/actions")
    async def api_chatops_actions(
        status: str = Query(default="pending", pattern=r"^(pending|consumable|recent)$"),
        kind: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return chat_actions rows by status + kind.

        - ``status=pending`` → non-expired pending (awaiting approval)
        - ``status=consumable`` → confirmed/denied not-yet-consumed
        - ``status=recent`` → newest-first across all statuses
        """
        try:
            from sibyl.chat_ops.actions import VALID_KINDS, ChatActions

            kinds: list[str] | None = None
            if kind:
                kinds = [k.strip().upper() for k in kind.split(",") if k.strip()]
                for k in kinds:
                    if k not in VALID_KINDS:
                        raise HTTPException(status_code=400, detail=f"invalid kind: {k}")
            ca = ChatActions()
            if status == "pending":
                rows = ca.pending(kinds=kinds, limit=limit)
            elif status == "consumable":
                rows = ca.consumable(kinds=kinds, limit=limit)
            else:
                # list_recent supports a single kind filter; if multi-kind asked
                # via "recent" we drop the filter (caller can re-filter client-side).
                single = kinds[0] if kinds and len(kinds) == 1 else None
                rows = ca.list_recent(kind=single, limit=limit)
            return {
                "actions": [_chat_action_to_dict(a) for a in rows],
                "count": len(rows),
                "status": status,
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("chatops actions read failed")
            return {"actions": [], "count": 0, "error": _safe_error(exc)}

    @router.post("/api/portal/chatops/actions/{action_id}/resolve")
    async def api_chatops_resolve(
        action_id: int,
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Approve or deny a pending chat action from the portal.

        Body: ``{"verdict": "confirm|deny", "reason": "...", "actor": "..."}``.

        Sets ``resolved_by="portal:admin:<actor>"`` so the audit trail
        distinguishes browser approvals from Telegram approvals.
        """
        verdict = (body.get("verdict") or "").strip().lower()
        if verdict not in ("confirm", "deny"):
            raise HTTPException(status_code=400, detail="verdict must be confirm|deny")
        actor = (body.get("actor") or "").strip()
        reason = (body.get("reason") or "").strip()
        resolved_by = f"portal:admin:{actor}" if actor else "portal:admin"
        outcome: dict[str, Any] = {"via": "portal"}
        if reason:
            outcome["reason"] = reason

        try:
            from sibyl.chat_ops.actions import ChatActions

            bus = get_event_bus()
            ca = ChatActions(event_hook=bus.publish_sync)
            if verdict == "confirm":
                ca.confirm(action_id, resolved_by=resolved_by, consumed_outcome=outcome)
            else:
                ca.deny(action_id, resolved_by=resolved_by, consumed_outcome=outcome)
            # Verdict-shaped event for the front-end (ChatActions emitted a
            # status-shaped event already; this one annotates with the verdict
            # the operator actually clicked).
            await bus.publish(
                {
                    "event": "chat_action_state_change",
                    "action_id": action_id,
                    "verdict": verdict,
                    "resolved_by": resolved_by,
                }
            )
            return {"ok": True, "action_id": action_id, "verdict": verdict}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            # Already-resolved or expired — caller raced Telegram.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("chatops resolve failed")
            return {"ok": False, "error": _safe_error(exc)}

    # -- Dispatch tasks surface (migration 019, Pattern C) ------------------

    @router.get("/api/portal/dispatch/list")
    async def api_dispatch_list(
        status: str | None = Query(default=None),
        parent_session: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return dispatch_tasks rows, optionally filtered by status / parent.

        Mirrors the chat_actions endpoint shape so the dashboard can use
        a uniform fetcher.
        """
        try:
            from sibyl.dispatch.queue import VALID_STATUSES, DispatchQueue

            if status is not None and status not in VALID_STATUSES:
                raise HTTPException(status_code=400, detail=f"invalid status: {status}")
            rows = DispatchQueue().list_tasks(
                status=status, parent_session=parent_session, limit=limit
            )
            return {
                "tasks": [_dispatch_task_to_dict(t) for t in rows],
                "count": len(rows),
                "status": status,
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("dispatch list read failed")
            return {"tasks": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/dispatch/stats")
    async def api_dispatch_stats(
        window_hours: int = Query(default=168, ge=1, le=720),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Counts per status over the time window."""
        try:
            from sibyl.dispatch.queue import DispatchQueue

            return {
                "window_hours": window_hours,
                "counts": DispatchQueue().stats(window_hours=window_hours),
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("dispatch stats read failed")
            return {"counts": {}, "error": _safe_error(exc)}

    @router.get("/api/portal/chatops/intake/voice")
    async def api_chatops_voice_intake(
        days: int = Query(default=7, ge=1, le=90),
        limit: int = Query(default=50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """List recent voice-intake JSON records (transcripts + classifications)."""
        return _list_intake_dir(
            project_root / "data" / "research" / "voice_notes",
            days=days,
            limit=limit,
        )

    @router.get("/api/portal/chatops/intake/photo")
    async def api_chatops_photo_intake(
        days: int = Query(default=7, ge=1, le=90),
        limit: int = Query(default=50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """List recent photo-intake JSON records (OCR text + classifications)."""
        return _list_intake_dir(
            project_root / "data" / "research" / "photo_notes",
            days=days,
            limit=limit,
        )

    @router.get("/api/portal/chatops/scrapers")
    async def api_chatops_scrapers(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """List registered Playwright scrapers + last-run mtime + output counts."""
        return _list_scrapers(project_root)

    @router.get("/api/portal/chatops/scrapes/{source}")
    async def api_chatops_scrape_latest(
        source: str,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Read the most recent scrape file for a registered source."""
        if not _safe_source_name(source):
            raise HTTPException(status_code=400, detail="bad source name")
        src_dir = project_root / "data" / "research" / "scrape" / source
        if not src_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"no scrapes for source '{source}'")
        files = sorted(src_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            raise HTTPException(status_code=404, detail=f"no scrape files in {src_dir}")
        latest = files[0]
        return {
            "source": source,
            "filename": latest.name,
            "ts": datetime.fromtimestamp(latest.stat().st_mtime, UTC).isoformat(),
            "size_bytes": latest.stat().st_size,
            # Cap response body so a 1MB scrape doesn't blow up the page.
            "content": latest.read_text(encoding="utf-8")[:50_000],
        }

    @router.post("/api/portal/chatops/scrapers/{source}/run")
    async def api_chatops_scraper_run(
        source: str,
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Trigger a scrape inline. Rate-limited to 1 run per source per 5min."""
        import time

        if not _safe_source_name(source):
            raise HTTPException(status_code=400, detail="bad source name")
        last = _LAST_SCRAPER_RUN.get(source, 0.0)
        now = time.time()
        if now - last < _SCRAPER_COOLDOWN_SEC:
            retry_in = int(_SCRAPER_COOLDOWN_SEC - (now - last))
            raise HTTPException(status_code=429, detail=f"rate-limited; retry in {retry_in}s")
        _LAST_SCRAPER_RUN[source] = now
        try:
            from sibyl.research.browser_scrapers import scrape_source

            result = scrape_source(source)
            await get_event_bus().publish(
                {
                    "event": "scrape_completed",
                    "source": source,
                    "status": result.status,
                    "n_items": result.n_items,
                }
            )
            return {
                "ok": True,
                "source": source,
                "status": result.status,
                "n_items": result.n_items,
                "output_path": result.output_path,
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("scraper run failed: %s", source)
            return {"ok": False, "error": _safe_error(exc)}

    @router.get("/api/portal/chatops/routine-log")
    async def api_chatops_routine_log(
        hours: int = Query(default=24, ge=1, le=168),
        routine: str | None = Query(default=None, max_length=64),
        level: str | None = Query(default=None, pattern=r"^(info|warn|error)$"),
        limit: int = Query(default=500, ge=1, le=2000),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Tail recent claude-routines log entries.

        Reads ``$CLAUDE_ROUTINES_LOG_DIR`` (default
        ``/home/sibyl/claude-routines/logs``), parses ISO-timestamp-prefixed
        lines, returns newest-first. Lets Mac-side Claude Code (and any
        operator browsing the portal) see what cron jobs did on gmk
        without SSH.

        Each log line is expected to look like
        ``[2026-04-26T12:34:56Z] msg``; lines without a leading
        ``[<iso>]`` token are kept with ``ts=None`` so partial output
        from in-flight scripts is still visible.
        """
        import re

        log_dir = Path(
            os.environ.get("CLAUDE_ROUTINES_LOG_DIR", "/home/sibyl/claude-routines/logs")
        )
        if not log_dir.is_dir():
            return {"logs": [], "count": 0, "log_dir": str(log_dir)}

        cutoff_ts = datetime.now(UTC).timestamp() - hours * 3600
        # Routine filename pattern: `<routine_name>-<utc_hour>.log`
        # (e.g. `11-research-digest-2026-04-26T12.log`). We prefilter
        # by mtime so we don't open files older than the window.
        try:
            candidates = sorted(
                (f for f in log_dir.iterdir() if f.is_file() and f.name.endswith(".log")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError as exc:
            logger.warning("routine-log list failed: %s", exc)
            return {"logs": [], "count": 0, "error": _safe_error(exc)}

        ts_re = re.compile(r"^\[([0-9TZ:.\-+]+)\]\s+(.*)$")
        # Crude level inference from message content — claude-routines
        # don't enforce a level convention. ERROR/WARN/WARNING tokens
        # in the message escalate; everything else is info.
        warn_re = re.compile(r"\b(WARN|WARNING)\b", re.IGNORECASE)
        error_re = re.compile(r"\bERROR\b", re.IGNORECASE)

        entries: list[dict[str, Any]] = []
        for f in candidates:
            if len(entries) >= limit:
                break
            try:
                if f.stat().st_mtime < cutoff_ts:
                    break
            except OSError:
                continue
            # Filename starts with the routine name; allow filter to be a
            # prefix substring match.
            if routine and routine not in f.name:
                continue
            try:
                # Read at most 50k lines per file — old logs may be huge.
                text_lines = f.read_text(encoding="utf-8", errors="replace").splitlines()[-50_000:]
            except OSError:
                continue
            # Routine name = filename minus trailing '-<utc-hour>.log'.
            stem = f.name
            for suffix in (".log",):
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
            # Strip the trailing UTC-hour stamp if present (e.g. -2026-04-26T12).
            stem_clean = re.sub(r"-\d{4}-\d{2}-\d{2}T\d{2}$", "", stem)
            for line in reversed(text_lines):  # newest line first
                if len(entries) >= limit:
                    break
                line = line.rstrip()
                if not line:
                    continue
                m = ts_re.match(line)
                if m:
                    ts_str, msg = m.group(1), m.group(2)
                else:
                    ts_str, msg = None, line
                if error_re.search(msg):
                    line_level = "error"
                elif warn_re.search(msg):
                    line_level = "warn"
                else:
                    line_level = "info"
                if level and line_level != level:
                    continue
                entries.append(
                    {
                        "ts": ts_str,
                        "routine": stem_clean,
                        "level": line_level,
                        "msg": msg,
                    }
                )
        return {"logs": entries, "count": len(entries), "log_dir": str(log_dir)}

    @router.get("/api/portal/chatops/digests")
    async def api_chatops_digests(
        days: int = Query(default=7, ge=1, le=90),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """List recent operator-brief daily-digest markdowns with content."""
        return _list_digests(project_root, days, include_body=True)

    @router.get("/api/portal/festina/details")
    async def api_portal_festina_details(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Comprehensive Festina state for the dashboard's Festina page.

        Combines:
          - latest festina_runs row + staleness probe (via reader.read_festina)
          - verdict distribution for the latest run (count of HOLD/WATCH/TRIM/EXIT)
          - top-10 HOLDs and top-10 EXITs by composite (most-actionable signals)
          - per-source IC/IR snapshot from festina_source_stats
          - composite IC trend over runs whose horizon has elapsed (festina_composite_stats)
          - time-to-next-cadence (Tue 09:00 ET = 13:00 UTC)
          - configured priors from FestinaConfig

        All sub-queries are best-effort: any failure degrades that
        sub-section to empty rather than 500-ing the whole endpoint —
        the page still renders the parts that succeeded.

        Factored to the module-level ``_read_festina_details`` helper so this
        standalone route and the ``/api/portal/festina`` composite's ``details``
        section share ONE implementation — a future edit to one can't silently
        drift from the other (whole-branch review finding).
        """
        return await _read_festina_details(reader, project_root)

    @router.get("/api/festina/revalidations")
    async def api_festina_revalidations(
        _role: Role = require_role(Role.ANALYST),
        limit: int = 10,
    ) -> dict[str, Any]:
        """Latest revalidation verdicts (Stream 7d).

        Returns the most-recent ``model_revalidations`` rows so the
        Festina panel can render the verdict + IC alongside the existing
        source/composite stats. Bounded to ``limit`` rows (default 10)
        so the JSON payload stays small even after years of quarterly
        revalidations.

        Path note: kept at ``/api/festina/...`` (no ``/portal`` prefix)
        to match the operator runbook in PR #14, even though the rest
        of the festina dashboard surface lives under ``/api/portal``.

        Shape:
            {"revalidations": [...], "count": N}

        Each row mirrors ``ModelRevalidationsRepository._row_to_dict``:
        revalidation_id, model_id, verdict, new_ic, new_ic_ir,
        new_hit_rate, config_hash, notes, ran_at (ISO).

        Empty list (count=0) is the common case until the first
        ``sibyl equities revalidate`` invocation lands a row — that's
        itself a useful signal that no revalidation has been performed
        yet, surfaced as the "no revalidation yet" panel state.
        """
        try:
            from sibyl.models.revalidations import ModelRevalidationsRepository

            repo = ModelRevalidationsRepository()
            # Cap at 100 to defend against ?limit=99999 abuse — the
            # default of 10 is plenty for the panel and even a
            # quarterly schedule produces only ~4 rows/year/model.
            n = max(1, min(100, int(limit)))
            rows = repo.latest_n(n)
            return {"revalidations": rows, "count": len(rows)}
        except Exception as exc:  # noqa: BLE001 — degraded read must not 500
            logger.warning("revalidations route failed: %s", exc)
            return {"revalidations": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/festina/pnl")
    async def api_festina_pnl(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Festina hypothetical P&L rollup (2026-05-21 audit Phase 3).

        Aggregates ``festina_shadow_pnl`` matured rows by (cohort,
        horizon_days) and emits the cumulative excess return %, hit
        rate by verdict, Sharpe-ish ratio, and the
        composite-vs-baseline attribution that answers "does the
        Festina overlay add alpha?".

        Path note: keeps ``/api/festina/...`` (no ``/portal`` prefix)
        for consistency with ``/api/festina/revalidations``.

        Shape:
            {
              "cohorts": {
                "festina_composite":
                    {"horizon_30d": {...}, "horizon_60d": {...}, "horizon_90d": {...}},
                "equities_v7_baseline":
                    {"horizon_30d": {...}, ...}
              },
              "attribution": {
                "excess_vs_baseline_pct_30d": float,
                "excess_vs_baseline_pct_60d": float,
                "excess_vs_baseline_pct_90d": float
              },
              "hit_rate_by_verdict": {"HOLD": {"win": n, "loss": n}, ...},
              "mature_n": int,            # priced rows only (#2515)
              "no_price_closed_n": int,   # matured with no price (series ended)
              "pending_n": int
            }
        """
        try:
            from sibyl.db import get_db
            from sibyl.trading.festina.shadow_pnl import NO_PRICE_CLOSED_SQL

            db = get_db()
        except Exception as exc:  # noqa: BLE001
            return {"cohorts": {}, "attribution": {}, "error": f"db unavailable: {exc}"}

        try:
            with db.transaction() as conn:
                with conn.cursor() as cur:
                    # Per-cohort × horizon rollup of matured rows.
                    cur.execute(
                        """
                        SELECT cohort, horizon_days,
                               count(*)                                      AS n,
                               avg(excess_return_pct)                        AS mean_excess_pct,
                               stddev_pop(excess_return_pct)                 AS stddev_excess_pct,
                               sum(hypothetical_pnl_cents)                   AS total_pnl_cents,
                               sum(CASE WHEN excess_return_pct > 0 THEN 1 ELSE 0 END) AS wins,
                               sum(CASE WHEN excess_return_pct < 0 THEN 1 ELSE 0 END) AS losses
                        FROM festina_shadow_pnl
                        WHERE matured = TRUE
                          AND excess_return_pct IS NOT NULL
                        GROUP BY cohort, horizon_days
                        """
                    )
                    rollup = cur.fetchall()

                    # Hit rate by verdict (composite cohort only).
                    cur.execute(
                        """
                        SELECT verdict,
                               sum(CASE WHEN excess_return_pct > 0 THEN 1 ELSE 0 END) AS wins,
                               sum(CASE WHEN excess_return_pct < 0 THEN 1 ELSE 0 END) AS losses
                        FROM festina_shadow_pnl
                        WHERE matured = TRUE
                          AND excess_return_pct IS NOT NULL
                          AND cohort = 'festina_composite'
                          AND verdict IS NOT NULL
                        GROUP BY verdict
                        """
                    )
                    verdict_rows = cur.fetchall()

                    # Pending count for the "still maturing" pill.
                    cur.execute("SELECT count(*) FROM festina_shadow_pnl WHERE matured = FALSE")
                    pending_n = int(cur.fetchone()[0] or 0)
                    # #2515: a row the sweep closed without a price is matured
                    # but has no P&L; it is counted apart, never as matured.
                    cur.execute(
                        "SELECT count(*) FILTER (WHERE matured AND excess_return_pct IS NOT NULL), "
                        f"count(*) FILTER (WHERE {NO_PRICE_CLOSED_SQL}) "
                        "FROM festina_shadow_pnl"
                    )
                    mature_n, no_price_closed_n = (int(v or 0) for v in cur.fetchone())
        except Exception as exc:  # noqa: BLE001
            logger.warning("festina_pnl query failed: %s", exc)
            return {"cohorts": {}, "attribution": {}, "error": _safe_error(exc)}

        cohorts: dict[str, dict[str, Any]] = {}
        for row in rollup:
            cohort, horizon, n, mean_pct, stddev_pct, pnl, wins, losses = row
            cohort_key = str(cohort)
            horizon_key = f"horizon_{int(horizon)}d"
            mean_f = float(mean_pct) if mean_pct is not None else 0.0
            stddev_f = float(stddev_pct) if stddev_pct is not None else 0.0
            sharpe = (mean_f / stddev_f) if stddev_f > 0 else None
            cohorts.setdefault(cohort_key, {})[horizon_key] = {
                "n": int(n),
                "mean_excess_pct": mean_f,
                "stddev_excess_pct": stddev_f,
                "total_pnl_cents": int(pnl or 0),
                "wins": int(wins or 0),
                "losses": int(losses or 0),
                "sharpe": sharpe,
            }

        # Attribution = composite cohort mean excess minus baseline mean
        # excess. Positive → Festina overlay added alpha over the v7
        # rank baseline at that horizon. None on either side → no data.
        attribution: dict[str, float | None] = {}
        composite_stats = cohorts.get("festina_composite", {})
        baseline_stats = cohorts.get("equities_v7_baseline", {})
        for h in (30, 60, 90):
            hk = f"horizon_{h}d"
            c = composite_stats.get(hk, {})
            b = baseline_stats.get(hk, {})
            if c and b:
                attribution[f"excess_vs_baseline_pct_{h}d"] = c.get("mean_excess_pct", 0.0) - b.get(
                    "mean_excess_pct", 0.0
                )
            elif c:
                # No baseline cohort seeded yet — surface composite mean
                # directly so the panel renders something useful in the
                # cold-start window.
                attribution[f"excess_vs_baseline_pct_{h}d"] = c.get("mean_excess_pct")
            else:
                attribution[f"excess_vs_baseline_pct_{h}d"] = None

        hit_rate_by_verdict: dict[str, dict[str, int]] = {
            str(v): {"wins": int(w or 0), "losses": int(loss or 0)} for v, w, loss in verdict_rows
        }

        return {
            "cohorts": cohorts,
            "attribution": attribution,
            "hit_rate_by_verdict": hit_rate_by_verdict,
            "mature_n": mature_n,
            "no_price_closed_n": no_price_closed_n,
            "pending_n": pending_n,
        }

    @router.get("/api/portal/worklist")
    def api_portal_worklist(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Operator worklist — what should I do today.

        Single ordered list of items needing operator attention,
        aggregated from the existing data sources:

          - active kill switches (severity=high) — strategies currently halted
          - pending recommendations (severity=medium) — awaiting approve/reject
          - fresh anomaly lessons (severity=high) — last 1h, untriaged
          - matured Festina cohorts (severity=low) — backfill due
          - failing services in last 24h (severity=high) — operator review needed

        Each item has:
          severity:  "high" / "medium" / "low"
          kind:      "halt" / "recommendation" / "anomaly" / "cohort" / "service_failure"
          summary:   one-line headline
          action:    suggested next-step verb ("approve", "investigate", "clear")
          link:      dashboard page or relevant id for drill-through
          ts:        ISO timestamp the item entered the worklist (when known)

        Sorted by severity (high → low) then recency. Frontend renders
        first 10 inline on Live page; rest collapse behind "show more".
        """
        _cached_worklist = _WORKLIST_CACHE.get("v1")
        if _cached_worklist is not None:
            return _cached_worklist

        from datetime import UTC, datetime, timedelta

        items: list[dict[str, Any]] = []

        # 1. Active kill switches.
        try:
            risk = reader.read_risk_state()
            for k in risk.get("kill_switches") or []:
                if not k.get("active"):
                    continue
                # Audit 2026-05-04 atomic-trace BUG #2: `halted_at` is
                # already on the kill_switch row (set by read_risk_state);
                # surface it as `ts` so the worklist's time-chip renders
                # for halts. Coerce datetime → ISO if needed; the
                # decision_support layer can return either str or dt.
                _halted_at = k.get("halted_at")
                _ts: str | None
                if hasattr(_halted_at, "isoformat"):
                    _ts = _halted_at.isoformat()  # type: ignore[union-attr]
                elif isinstance(_halted_at, str):
                    _ts = _halted_at
                else:
                    _ts = None
                items.append(
                    {
                        "severity": "high",
                        "kind": "halt",
                        "summary": f"{k.get('label') or k.get('domain')} halted",
                        "action": "clear",
                        "link": "strategies",
                        "ts": _ts,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("worklist: risk read failed: %s", exc)

        # 2. Pending recommendations — top 3 by confidence.
        # Audit 2026-05-04 atomic-trace BUG #8: route the queue dir
        # through the request-scoped `project_root` so tests can
        # inject a fixture queue. Previously RecommendationQueue() with
        # no args bound to DEFAULT_QUEUE_DIR (set at module-import time
        # via SIBYL_DATA_DIR or pyproject.toml walk-up) — mid-process
        # env-var changes had no effect, and tests couldn't seed a
        # custom queue without monkey-patching the module-level
        # constant.
        try:
            from sibyl.monitoring.recommendations import RecommendationQueue

            q = RecommendationQueue(queue_dir=project_root / "data" / "recommendations")
            pending = sorted(
                q.pending(),
                key=lambda r: -float(getattr(r, "confidence", 0) or 0),
            )[:3]
            for r in pending:
                ticker = getattr(r, "ticker", "") or ""
                strategy = getattr(r, "strategy", "") or ""
                conf = float(getattr(r, "confidence", 0) or 0)
                rid = getattr(r, "request_id", "")
                created = getattr(r, "created_at", None)
                items.append(
                    {
                        "severity": "medium",
                        "kind": "recommendation",
                        "summary": f"approve {strategy} {ticker} (conf {conf:.0%})",
                        "action": "approve",
                        "link": f"live?rec={rid}",
                        "ts": (
                            created.isoformat()  # type: ignore[union-attr]
                            if hasattr(created, "isoformat")
                            else (str(created) if created else None)
                        ),
                        "request_id": rid,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("worklist: recs read failed: %s", exc)

        # 3. Fresh anomaly lessons (last 1h, untriaged).
        try:
            from sibyl.learning.lessons import LessonsStore

            store = LessonsStore()
            recent_anomalies = store.list_recent(
                kinds=["anomaly"],
                days=1,
                limit=20,
            )
            cutoff = datetime.now(UTC) - timedelta(hours=1)
            # Audit 2026-05-24 §1.5: a cascade like the MLB empty-side
            # bug can write 10+ near-identical anomaly lessons in a
            # minute. Each one already carries `detail['dedup_key']`
            # (written by anomaly_to_ticket.py:366), but the worklist
            # didn't consult it — operator saw 13 worklist rows for 1
            # logical problem. Group by dedup_key here so each unique
            # cause appears once. Lessons without a dedup_key still
            # render (no grouping key available — best to surface).
            seen_dedup_keys: set[str] = set()
            for lesson in recent_anomalies:
                if lesson.created_at and lesson.created_at < cutoff:
                    continue
                # Use getattr so test fakes (or future Lesson subclasses
                # that may not carry a `detail` field) don't trip the
                # broad except below and silently swallow the whole
                # anomaly block.
                detail = getattr(lesson, "detail", None) or {}
                dedup_key = detail.get("dedup_key") if isinstance(detail, dict) else None
                if dedup_key:
                    if dedup_key in seen_dedup_keys:
                        continue
                    seen_dedup_keys.add(dedup_key)
                # Audit 2026-05-04 atomic-trace BUG #7: indicate
                # truncation visibly with `…` so the operator knows the
                # summary was cut. Without this, a 200-char summary
                # rendered identically to a 140-char one — the operator
                # had no signal that there was more to read.
                summary = lesson.summary or "(no summary)"
                if len(summary) > 140:
                    summary_display = summary[:139] + "…"
                else:
                    summary_display = summary
                items.append(
                    {
                        "severity": "high",
                        "kind": "anomaly",
                        "summary": summary_display,
                        "summary_full": summary,
                        "action": "investigate",
                        "link": f"synthesis?lesson={lesson.id}",
                        "ts": lesson.created_at.isoformat() if lesson.created_at else None,
                        "lesson_id": lesson.id,
                        "dedup_key": dedup_key,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("worklist: anomaly read failed: %s", exc)

        # 4. Matured Festina cohorts — decoupled into a ~1h cache because the
        # underlying DB check (oldest festina_runs vs. last refit_at) changes
        # at most quarterly. The item is still included in every response.
        _cohort_item = _get_festina_cohort_item()
        if _cohort_item is not None:
            items.append(_cohort_item)

        # 5. Failing services from research_queue OPS_TICKETs.
        # Audit 2026-05-04 atomic-trace BUG #1: previously read
        # `health.get("services")` from `reader.read_process_health()`,
        # but that returns `{"processes": [...]}` (key mismatch) and
        # entries lack `active_state`/`sub_state`. The branch was
        # permanently dead. The actual systemd-state producer is
        # `service_failure_digest.py`, which enqueues OPS_TICKET rows
        # to research_queue with payload {unit, active_state,
        # sub_state, cause_hint, journal_tail, ...}.
        try:
            from sibyl.research.queue import ResearchQueue

            ops_tickets = ResearchQueue().list_tickets(
                status="queued",
                kind="OPS_TICKET",
                limit=10,
            )
            for t in ops_tickets[:5]:
                payload = t.payload or {}
                unit = payload.get("unit")
                if not unit:
                    # No unit → "unknown failed (failed)" with a dead restart
                    # action; skip rather than surface an unactionable topbar item.
                    continue
                cause = payload.get("cause_hint") or payload.get("sub_state") or "failed"
                items.append(
                    {
                        "severity": "high",
                        "kind": "service_failure",
                        "summary": f"{unit} failed ({cause})",
                        "action": "restart",
                        "link": f"audit?ticket={t.ticket_id}",
                        "ts": t.created_at.isoformat() if t.created_at else None,
                        "ticket_id": t.ticket_id,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("worklist: service_failure read failed: %s", exc)

        # Sort by severity desc (high first), then most-recent ts first
        # within the band. Two-pass: first stable sort by ts desc, then
        # by severity desc — Python's sort stability preserves the ts
        # order within each severity band. Audit 2026-05-04 atomic-trace
        # BUG #4: dropped a defunct first-pass sort whose comment block
        # talked about a "reverse-string trick" that didn't exist; the
        # second + third sorts already produced the correct result so
        # the first was dead code.
        sev_rank = {"high": 3, "medium": 2, "low": 1}
        items.sort(key=lambda x: x.get("ts") or "", reverse=True)
        items.sort(
            key=lambda x: (
                -sev_rank.get(x.get("severity", "low"), 0),
                0 if x.get("ts") else 1,
            ),
        )

        payload = {
            "items": items,
            "n_items": len(items),
            "n_high": sum(1 for x in items if x.get("severity") == "high"),
        }
        _WORKLIST_CACHE.set("v1", payload)
        return payload

    # -- Memory-layer routes (lessons / playbooks / operator-model / trajectories) --
    # Extracted to portal_routes_memory.py to prove the sub-router-registration
    # pattern and shrink this 7k-line closure (D12, first slice).
    # -- RSI page (weather v3 G2 rounds, θ streaks, round clock; read-only) --
    register_rsi_routes(router, Role=Role, require_role=require_role, project_root=project_root)
    # -- Open incidents (the incidents table, read-only; Live + Tomorrow) --
    register_incident_routes(router, Role=Role, require_role=require_role)

    register_memory_routes(
        router,
        Role=Role,
        require_role=require_role,
        HTTPException=HTTPException,
        Query=Query,
        Body=Body,
    )

    # -- Cross-domain opportunities (Sports tab + future weather/econ tabs) --

    @router.get("/api/portal/opportunities/snapshot")
    async def api_portal_opportunities_snapshot(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Cached cross-domain Kalshi opportunities.

        Reads the in-process cache without triggering a refresh. Use
        ``POST /api/portal/opportunities/refresh`` to force a recompute.
        Survives process restart by reading the persisted JSON at
        ``data/sports_snapshot.json``.
        """
        try:
            from sibyl.monitoring.opportunities_endpoint import get_cache

            cache = get_cache()
            snap = await cache.get_or_load()
            return snap.to_dict()
        except Exception as exc:  # noqa: BLE001 — endpoint must never crash dashboard
            logger.warning("opportunities/snapshot read failed: %s", exc)
            return {
                "last_updated": None,
                "stale_after_s": 600,
                "domains": {},
                "error": _safe_error(exc),
            }

    @router.post("/api/portal/opportunities/refresh")
    async def api_portal_opportunities_refresh(
        domain: str | None = None,
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Recompute the opportunities snapshot.

        Optional ``?domain=nhl`` recomputes a single domain only and
        merges the result into the cached snapshot. ANALYST role since
        this is an observability surface — no order routing happens.
        """
        try:
            from sibyl.monitoring.opportunities_endpoint import get_cache

            cache = get_cache()
            snap = await cache.refresh(only_domain=domain)
            return snap.to_dict()
        except Exception as exc:  # noqa: BLE001
            logger.exception("opportunities/refresh failed")
            return {
                "last_updated": None,
                "stale_after_s": 600,
                "domains": {},
                "error": _safe_error(exc),
            }

    # -- /tomorrow operator decision surface (W1 of 2026-05-18 roadmap) ----
    #
    # Single composer that fans in the endpoints an operator needs to
    # answer "what would I trade tomorrow morning with real money?". Every
    # sub-section is best-effort: a failure in any one degrades that
    # section to an ``error`` string while the rest of the page still
    # renders. The HTML page at ``static/portal/pages/tomorrow.html``
    # consumes this single response.

    @router.get("/api/portal/tomorrow")
    async def api_portal_tomorrow(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Composer that aggregates the operator decision surface.

        Sections:
          * ``opportunities`` — cross-domain Kalshi candidates per sport
            from the in-process cache (no refresh trigger).
          * ``festina`` — latest equities composite run (verdict counts,
            staleness, next-cadence countdown) via reader.read_festina().
          * ``domain_health`` — per-domain stagnation scorecard.
          * ``alpha_funnel`` — candidate→production stage counts (7d).
          * ``halts`` — active halts joined to ``sibyl_events`` via
            decision_support.list_active_halts().
          * ``promotion_queue`` — every ``candidate`` model from the
            registry scored against ``promotion_gate.decide()`` to surface
            which are close to (or already pass) the shadow gate.
          * ``autonomous_activity`` — last 7d of ``auto_promotion`` /
            ``auto_deprecation`` lesson rows for visibility into what the
            autopilot has done without operator action.

        Every sub-section that fails sets an ``error`` key inside its own
        dict and is logged; the response never 500s.
        """
        result: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "opportunities": None,
            "festina": None,
            "domain_health": None,
            "alpha_funnel": None,
            "halts": None,
            "promotion_queue": None,
            "autonomous_activity": None,
        }

        # 1. Cross-domain Kalshi opportunities (sports, weather, econ).
        try:
            from sibyl.monitoring.opportunities_endpoint import get_cache

            snap = await get_cache().get_or_load()
            result["opportunities"] = snap.to_dict()
        except Exception as exc:  # noqa: BLE001 — soft-fail
            logger.warning("tomorrow: opportunities read failed: %s", exc)
            result["opportunities"] = {
                "domains": {},
                "error": _safe_error(exc),
            }

        # 2. Festina latest run (equities composite).
        try:
            base = reader.read_festina()
            result["festina"] = {
                "latest": base.get("latest"),
                "staleness": base.get("staleness"),
                "override_rate_30d": base.get("override_rate_30d"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: festina read failed: %s", exc)
            result["festina"] = {"error": _safe_error(exc)}

        # 3. Per-domain stagnation scorecard.
        try:
            from sibyl.monitoring.stagnation_scorecard import StagnationScorecard

            scorer = StagnationScorecard()
            domains_list = [scorer.to_dict(r) for r in scorer.score_all()]
            result["domain_health"] = {
                "domains": domains_list,
                "count": len(domains_list),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: domain-health read failed: %s", exc)
            result["domain_health"] = {
                "domains": [],
                "count": 0,
                "error": _safe_error(exc),
            }

        # 4. Alpha-discovery funnel (7d).
        try:
            from sibyl.monitoring.alpha_funnel import AlphaFunnel

            funnel = AlphaFunnel()
            result["alpha_funnel"] = funnel.to_dict(funnel.report())
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: alpha-funnel read failed: %s", exc)
            result["alpha_funnel"] = {
                "stages": [],
                "error": _safe_error(exc),
            }

        # 5. Active halts — shared ``_collect_active_halts`` helper (same read
        #    the standalone /api/portal/halts/active route and the /api/portal/live
        #    composite use). Offloaded: it globs .halted files + runs a PG trip
        #    lookup, so it must NOT run inline on the event loop.
        try:
            result["halts"] = await asyncio.to_thread(_collect_active_halts, reader)
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: halts read failed: %s", exc)
            # Fail CLOSED (INC, #2582), like the route and the Live composite.
            result["halts"] = _halts_unavailable(_safe_error(exc, path="/api/portal/halts/active"))

        # 6. Promotion queue — every candidate scored against the gate.
        try:
            from sibyl.autopilot.promotion_gate import decide as gate_decide
            from sibyl.autopilot.retrain_loop import AutopilotConfig
            from sibyl.models.registry import ModelRegistry

            registry = ModelRegistry()
            candidates = registry.list_all(status="candidate")
            config = AutopilotConfig()  # all defaults — min_improvement_pct=0.05
            queue: list[dict[str, Any]] = []
            for cand in candidates:
                prod = registry.get_production(cand.domain)
                prod_metrics = prod.metrics if prod is not None else None
                cand_metrics = cand.metrics
                try:
                    decision = gate_decide(prod_metrics, cand_metrics, config)
                except Exception as exc:  # noqa: BLE001 — per-candidate isolation
                    logger.warning("tomorrow: gate decide failed for %s: %s", cand.model_id, exc)
                    queue.append(
                        {
                            "model_id": cand.model_id,
                            "domain": cand.domain,
                            "version": cand.version,
                            "production_id": prod.model_id if prod else None,
                            "decision": "ERROR",
                            "reason": _safe_error(exc),
                            "deltas": {},
                        }
                    )
                    continue
                queue.append(
                    {
                        "model_id": cand.model_id,
                        "domain": cand.domain,
                        "version": cand.version,
                        "production_id": prod.model_id if prod else None,
                        "decision": "PROMOTE" if decision.promote else "WAIT",
                        "reason": decision.reason,
                        "deltas": decision.per_metric_deltas,
                    }
                )
            # Sort: promotable first, then by domain
            queue.sort(key=lambda q: (0 if q["decision"] == "PROMOTE" else 1, q["domain"]))
            result["promotion_queue"] = {"candidates": queue, "count": len(queue)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: promotion queue read failed: %s", exc)
            result["promotion_queue"] = {
                "candidates": [],
                "count": 0,
                "error": _safe_error(exc),
            }

        # 7. Autonomous activity — auto_promotion / auto_deprecation last 7d.
        try:
            from sibyl.learning.lessons import LessonsStore

            lessons = LessonsStore().list_recent(
                kinds=["auto_promotion", "auto_deprecation"],
                days=7,
                limit=50,
            )
            result["autonomous_activity"] = {
                "lessons": [le.to_dict() for le in lessons],
                "count": len(lessons),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("tomorrow: autonomous activity read failed: %s", exc)
            result["autonomous_activity"] = {
                "lessons": [],
                "count": 0,
                "error": _safe_error(exc),
            }

        return result

    @router.get("/api/portal/live")
    async def api_portal_live(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Composite boot payload for the Live page — one round-trip that
        folds the ~10 individual Live-page reads into a single response.

        Sections (payload keys):
          * ``trading`` — paper-state books + registry status badges
            (``/api/trading``).
          * ``portfolio_greeks`` — portfolio-level Greeks from OCaml DX
            (``/api/portfolio-greeks``).
          * ``risk`` — risk-state snapshot (``/api/risk``).
          * ``ipc`` — IPC heartbeat status (``/api/ipc``).
          * ``data_freshness`` — per-source freshness (``/api/data-freshness``).
          * ``ibkr_status`` — IBKR gateway connectivity
            (``/api/broker/ibkr/status``).
          * ``nav`` — whole-book NAV + 168h curve
            (``/api/portal/portfolio/nav?window_h=168``).
          * ``dx_live`` — OCaml DX vol regime + top edges (``/api/portal/dx-live``).
          * ``risk_gates`` — per-layer risk-gate state (``/api/portal/risk-gates``).
          * ``recommendations`` — pending rec queue
            (``/api/portal/recommendations?status=pending``).
          * ``halts_active`` — active halts (``/api/portal/halts/active``).
          * ``units_failed`` — failed sibyl-* systemd units
            (``/api/portal/units/failed``).
          * ``incidents_open`` — open incidents from the incidents table
            (``/api/portal/incidents/open``).

        Every sub-section that fails sets an ``error`` key inside its own
        dict and is logged; the response never 500s. The client falls
        back to the individual endpoints per-section on error.
        """
        # 5s TTL + single-flight: collapse the page-load burst + 30s poll +
        # every concurrent tab into ONE origin computation per window.
        return await _LIVE_COMPOSITE.get_or_load("live", _build_live_payload)

    async def _build_live_payload() -> dict[str, Any]:
        """Assemble the 13-section Live composite with a bounded-parallel fan-out.

        Extracted from ``api_portal_live`` so it can be memoised + single-flighted
        by ``_LIVE_COMPOSITE``.  The 13 sub-reads are INDEPENDENT and each keeps
        its own try/except, so one failure degrades only that section — but they
        now run CONCURRENTLY under a ``Semaphore(4)`` (≤ the 5-connection PG pool,
        leaving one free), turning the latency from the *sum* of the reads into
        ~the *max*.  Every loader resolves its target at call time (per-call
        imports for the ``ops_dashboard``/``decision_support`` symbols, bare-name
        lambdas for the module-local helpers + reader methods) so a monkeypatched
        producer is still picked up.  ``generated_at`` is computed HERE and never
        mutated after ``get_or_load`` returns — the cached payload is shared and
        must stay immutable (see ``SingleFlightTTL``).
        """
        result: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "trading": None,
            "portfolio_greeks": None,
            "risk": None,
            "ipc": None,
            "data_freshness": None,
            "ibkr_status": None,
            "nav": None,
            "dx_live": None,
            "risk_gates": None,
            "recommendations": None,
            "halts_active": None,
            "units_failed": None,
            "incidents_open": None,
        }
        sem = asyncio.Semaphore(4)

        async def _section(key: str, loader: Any, on_err: Any) -> None:
            async with sem:
                try:
                    result[key] = await asyncio.to_thread(loader)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("live: %s read failed: %s", key, exc)
                    result[key] = on_err(exc)

        # Loaders whose target must be re-resolved per call so monkeypatch works.
        def _load_trading() -> Any:
            from sibyl.monitoring.ops_dashboard import _read_trading_with_status

            return _read_trading_with_status(reader)

        def _load_greeks() -> Any:
            from sibyl.monitoring.ops_dashboard import _read_portfolio_greeks

            return _read_portfolio_greeks(reader)

        def _load_ibkr() -> Any:
            from sibyl.monitoring.ops_dashboard import _read_ibkr_status

            return _read_ibkr_status()

        def _load_units() -> Any:
            # The standalone route's own read (fails closed); the systemctl scan is itself
            # memoised (15s) in decision_support so a cold composite miss does not pay the
            # subprocess-timeout ceiling.
            return _read_failed_units()

        def _load_incidents() -> Any:
            # The standalone route's own read (one READ ONLY transaction, redacted);
            # PG unreachable is an ``error`` section, so the page falls back to the route.
            from sibyl.monitoring.portal_routes_incidents import read_open_incidents_section

            return read_open_incidents_section()

        await asyncio.gather(
            _section("trading", _load_trading, lambda e: {"states": [], "error": _safe_error(e)}),
            _section(
                "portfolio_greeks",
                _load_greeks,
                lambda e: {"status": "corrupt", "error": _safe_error(e)},
            ),
            _section("risk", lambda: reader.read_risk_state(), lambda e: {"error": _safe_error(e)}),
            _section("ipc", lambda: reader.read_ipc_status(), lambda e: {"error": _safe_error(e)}),
            _section(
                "data_freshness",
                lambda: reader.read_data_freshness(),
                lambda e: {"error": _safe_error(e)},
            ),
            _section(
                "ibkr_status",
                _load_ibkr,
                lambda e: {"state": "unknown", "error": _safe_error(e)},
            ),
            _section(
                "nav",
                lambda: _read_portfolio_nav(reader, window_h=168, curve=True),
                lambda e: {"error": _safe_error(e)},
            ),
            _section("dx_live", lambda: _read_dx_live(), lambda e: {"error": _safe_error(e)}),
            _section(
                "risk_gates",
                lambda: _read_risk_gates(project_root),
                lambda e: {"layers": [], "error": _safe_error(e)},
            ),
            _section(
                "recommendations",
                lambda: _read_recommendations("pending", 50),
                lambda e: {"count": 0, "recommendations": [], "error": _safe_error(e)},
            ),
            _section(
                "halts_active",
                lambda: _collect_active_halts(reader),
                lambda e: _halts_unavailable(_safe_error(e, path="/api/portal/halts/active")),
            ),
            _section(
                "units_failed",
                _load_units,
                lambda e: {
                    "units": [],
                    "count": None,
                    "available": False,
                    "error": _safe_error(e, path="/api/portal/units/failed"),
                },
            ),
            _section(
                "incidents_open",
                _load_incidents,
                lambda e: {"error": _safe_error(e, path="/api/portal/incidents/open")},
            ),
        )
        return result

    # -- /festina composite boot (A2) ---------------------------------------
    #
    # Single composer that folds the Festina-page reads the client used to
    # fan out into one round-trip. Mirrors /api/portal/tomorrow: every
    # sub-section is best-effort — a failure in any one degrades that
    # section to an ``error`` string while the rest of the payload stands.
    # The page at ``static/portal/pages/festina.html`` boots from this and
    # falls back to the individual endpoints per-section on error.

    @router.get("/api/portal/festina")
    async def api_portal_festina(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Composer that aggregates the Festina-page boot surface.

        Sections (payload keys):
          * ``details`` — comprehensive Festina state (latest run, verdict
            distribution, top holds/exits, source/composite stats,
            conviction histogram, configured weights, next-cadence
            countdown) — same shape as ``/api/portal/festina/details``.
          * ``shadow_pnl`` — matured composite-cohort cumulative P&L
            (``/api/portal/festina/shadow-pnl``, default params).

        The festina page's ``bootComposite()`` consumes only ``details`` and
        ``shadow_pnl``; a worklist section is intentionally *not* assembled
        here — the page has no worklist panel, and ``WorklistReader.assemble``
        diffs an order plan against live Public.com holdings (broker I/O), so
        folding it into the boot surface would add a blocking read the page
        never makes. The standalone ``/api/portal/festina/worklist`` route
        remains for the Recommended-Actions page.

        Every sub-section that fails sets an ``error`` key inside its own
        dict and is logged; the response never 500s.
        """
        result: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "details": None,
            "shadow_pnl": None,
        }

        # 1. Details — SAME code path as /api/portal/festina/details: the whole
        #    assembly (reader.read_festina → PG helper → weights → cadence) is
        #    the module-level ``_read_festina_details`` helper, so the standalone
        #    route and this composite section can never silently drift.
        try:
            result["details"] = await _read_festina_details(reader, project_root)
        except Exception as exc:  # noqa: BLE001
            logger.warning("festina-composite: details read failed: %s", exc)
            result["details"] = {
                "latest": None,
                "staleness": None,
                "verdict_distribution": {},
                "top_holds": [],
                "top_exits": [],
                "source_stats": [],
                "composite_trend": [],
                "configured_weights": [],
                "next_cadence_utc": None,
                "next_cadence_in_seconds": None,
                "conviction_distribution": [],
                "min_conviction": None,
                "error": _safe_error(exc),
            }

        # 2. Shadow P&L — factored helper, same body as the standalone
        #    /api/portal/festina/shadow-pnl route (default params).
        try:
            result["shadow_pnl"] = await asyncio.to_thread(_read_festina_shadow_pnl, 90, "SPY", 180)
        except Exception as exc:  # noqa: BLE001
            logger.warning("festina-composite: shadow_pnl read failed: %s", exc)
            result["shadow_pnl"] = {
                "horizon_days": 90,
                "benchmark": "SPY",
                "series": [],
                "net_series": [],
                "cumulative_excess_cents": 0,
                "cumulative_weighted_pnl_cents": 0,
                "cumulative_net_cents": 0,
                "cost_drag_pct": 0.0,
                "profitable": None,
                "error": _safe_error(exc),
            }

        return result

    # -- ChatOps composite boot surface (A3) -------------------------------
    #
    # One round-trip that folds the chatops page's 9 boot loaders into a
    # single response. Mirrors /api/portal/tomorrow: each section is a raw
    # max-limit stream (all client-side reductions — strip counters, 24h
    # pivot, auto:* filter, isAuto — stay on the page); a failure in any one
    # section degrades only that section to an ``error`` key while the rest
    # render. The standalone /actions, /intake/*, /scrapers, /digests and
    # /lessons routes all stay (hit by the 30s poll + WS handlers); this is
    # purely a boot-coalescing fast path. The ``digests`` section is
    # body-omitted (metadata + has_body) so the boot payload stays light —
    # the page lazy-loads full content via the standalone /digests on expand.

    @router.get("/api/portal/chatops/overview")
    async def api_chatops_overview(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Composer that folds the ChatOps page's boot reads into one call.

        Sections (raw streams at the max limit any client reducer needs):
          * ``pending`` — non-expired pending chat-actions (limit 200).
          * ``recent`` — newest-first chat-actions across statuses (limit 500).
          * ``voice`` / ``photo`` — last-7d intake JSON records (limit 200).
          * ``scrapers`` — registered scrapers + last-run + counts.
          * ``digests`` — last-7d operator-brief metadata (body omitted).
          * ``lessons`` — last-7d cross-side lessons (limit 500).

        Every sub-section that fails sets an ``error`` key inside its own
        dict and is logged; the response never 500s.
        """
        result: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "pending": None,
            "recent": None,
            "voice": None,
            "photo": None,
            "scrapers": None,
            "digests": None,
            "lessons": None,
        }

        # 1. Pending chat-actions — raw stream at the strip's max limit (200).
        try:

            def _read_pending() -> dict[str, Any]:
                from sibyl.chat_ops.actions import ChatActions

                rows = ChatActions().pending(kinds=None, limit=200)
                return {
                    "actions": [_chat_action_to_dict(a) for a in rows],
                    "count": len(rows),
                    "status": "pending",
                }

            result["pending"] = await asyncio.to_thread(_read_pending)
        except Exception as exc:  # noqa: BLE001 — soft-fail
            logger.warning("chatops-overview: pending read failed: %s", exc)
            result["pending"] = {"actions": [], "count": 0, "error": _safe_error(exc)}

        # 2. Recent chat-actions — newest-first, max limit 500.
        try:

            def _read_recent() -> dict[str, Any]:
                from sibyl.chat_ops.actions import ChatActions

                rows = ChatActions().list_recent(kind=None, limit=500)
                return {
                    "actions": [_chat_action_to_dict(a) for a in rows],
                    "count": len(rows),
                    "status": "recent",
                }

            result["recent"] = await asyncio.to_thread(_read_recent)
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: recent read failed: %s", exc)
            result["recent"] = {"actions": [], "count": 0, "error": _safe_error(exc)}

        # 3. Voice intake (last 7d, max limit 200).
        try:
            result["voice"] = await asyncio.to_thread(
                _list_intake_dir,
                project_root / "data" / "research" / "voice_notes",
                days=7,
                limit=200,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: voice intake read failed: %s", exc)
            result["voice"] = {"items": [], "count": 0, "error": _safe_error(exc)}

        # 4. Photo intake (last 7d, max limit 200).
        try:
            result["photo"] = await asyncio.to_thread(
                _list_intake_dir,
                project_root / "data" / "research" / "photo_notes",
                days=7,
                limit=200,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: photo intake read failed: %s", exc)
            result["photo"] = {"items": [], "count": 0, "error": _safe_error(exc)}

        # 5. Scraper catalog.
        try:
            result["scrapers"] = await asyncio.to_thread(_list_scrapers, project_root)
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: scrapers read failed: %s", exc)
            result["scrapers"] = {"scrapers": [], "count": 0, "error": _safe_error(exc)}

        # 6. Digests — metadata + has_body only (body lazy-loaded on expand).
        try:
            result["digests"] = await asyncio.to_thread(
                _list_digests, project_root, 7, include_body=False
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: digests read failed: %s", exc)
            result["digests"] = {"digests": [], "count": 0, "error": _safe_error(exc)}

        # 7. Cross-side lessons (last 7d, max limit 500).
        try:

            def _read_lessons() -> dict[str, Any]:
                # LessonsStore lives in a different module — lazy-import inside
                # the section try so an import failure degrades only this
                # section, never the whole composite.
                from sibyl.learning.lessons import LessonsStore

                lessons = LessonsStore().list_recent(days=7, limit=500)
                return {
                    "lessons": [le.to_dict() for le in lessons],
                    "count": len(lessons),
                }

            result["lessons"] = await asyncio.to_thread(_read_lessons)
        except Exception as exc:  # noqa: BLE001
            logger.warning("chatops-overview: lessons read failed: %s", exc)
            result["lessons"] = {"lessons": [], "count": 0, "error": _safe_error(exc)}

        return result

    return router


# ---------------------------------------------------------------------------
# Hover-card data builders
# ---------------------------------------------------------------------------


def _build_hover_card(project_root: Path, type_: str, id_: str) -> dict[str, Any]:
    """Pure dispatcher for ``/api/portal/hover-card``. Importable for tests.

    Raises ``HTTPException(404)`` if the entity does not exist. Always
    returns a small flat dict otherwise.
    """
    from fastapi import HTTPException

    if type_ == "strategy":
        return _hover_strategy(id_, project_root) or _miss(HTTPException, type_, id_)
    if type_ == "model":
        return _hover_model(id_, project_root) or _miss(HTTPException, type_, id_)
    if type_ == "ticker":
        return _hover_ticker(id_, project_root) or _miss(HTTPException, type_, id_)
    raise HTTPException(status_code=400, detail=f"unknown hover-card type: {type_}")


def _miss(exc_cls, type_: str, id_: str):  # type: ignore[no-untyped-def]
    raise exc_cls(status_code=404, detail=f"{type_} not found: {id_}")


def _hover_strategy(strategy: str, project_root: Path) -> dict[str, Any] | None:
    """Build a hover-card payload for a strategy."""
    try:
        from sibyl.monitoring.recommendations import RecommendationQueue
        from sibyl.monitoring.strategy_attribution import compute_attribution
        from sibyl.monitoring.strategy_kill_switch import is_halted
    except Exception:  # noqa: BLE001 — dependencies missing in tests
        return None

    try:
        q = RecommendationQueue()
        rollups = compute_attribution(queue=q)
    except Exception:  # noqa: BLE001
        rollups = {}

    rollup = rollups.get(strategy)
    if rollup is None:
        # Not in attribution rollup — could still be a known halted strategy
        try:
            halted_now = bool(is_halted(strategy))
        except Exception:  # noqa: BLE001
            halted_now = False
        if not halted_now:
            return None
        return {
            "strategy": strategy,
            "halted": halted_now,
            "day_pnl_usd": None,
            "last_fill_at": "",
            "sparkline": [],
            "fills_30d": 0,
            "total_realized_usd": 0.0,
        }

    try:
        halted_now = bool(is_halted(strategy))
    except Exception:  # noqa: BLE001
        halted_now = False

    # Sparkline: per-fill realized PnL stream (oldest → newest), best-effort.
    sparkline: list[float] = []
    try:
        recs = sorted(
            (
                r
                for r in q.current_state().values()
                if r.strategy == strategy and r.status == "filled"
            ),
            key=lambda r: getattr(r, "filled_at", "") or r.created_at,
        )
        cum = 0.0
        for rec in recs[-30:]:
            pnl_cents = float(getattr(rec, "realized_pnl_cents", 0) or 0)
            cum += pnl_cents / 100.0
            sparkline.append(round(cum, 2))
    except Exception:  # noqa: BLE001
        sparkline = []

    return {
        "strategy": strategy,
        "halted": halted_now,
        "day_pnl_usd": round((rollup.realized_7d_cents or 0) / 100.0, 2),
        "last_fill_at": rollup.last_fill_at or "",
        "sparkline": sparkline,
        "fills_30d": int(rollup.n_filled),
        "total_realized_usd": round((rollup.total_realized_cents or 0) / 100.0, 2),
    }


def _hover_model(model_id: str, project_root: Path) -> dict[str, Any] | None:
    """Build a hover-card payload for a model.

    Routes through ``ModelRegistry`` (which honours ``SIBYL_REGISTRY_BACKEND``)
    rather than reading ``models/registry.json`` directly. Audit 2026-05-02
    C5 / W4 §3.1 flagged a split-brain: ``/api/models`` and ``promote``/
    ``deprecate`` (via chat-actions) wrote to PG when the env var was
    set, but this hover-card path always read the JSON file — so a model
    promoted in PG would never appear here, leaving operators looking at
    stale data.

    When the registry read itself errors (e.g. PG backend down), the JSON
    file is the EXPLICIT fallback (possibly-stale data beats a blind 404);
    only when both fail does the hover-card degrade to "no data".
    """
    from sibyl.models.registry import ModelRegistry

    json_path = project_root / "models" / "registry.json"
    try:
        # Pass the project-relative JSON path so the JSON backend resolves
        # correctly under tests + fresh dev boxes; backend selection is
        # env-driven inside ModelRegistry.
        registry = ModelRegistry(path=json_path)
        entry = registry.get(model_id)
    except Exception as exc:  # noqa: BLE001
        # Registry I/O failure (e.g. PG backend unreachable) — fall back to
        # the JSON file explicitly so the hover-card shows possibly-stale
        # data instead of a blind 404. Fail-soft: a broken fallback too
        # degrades to "no data", never a 500.
        logger.warning(
            "hover-card model lookup failed for %s (%s); falling back to registry.json",
            model_id,
            exc,
        )
        try:
            entry = ModelRegistry(path=json_path, backend="json").get(model_id)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("hover-card registry.json fallback failed for %s: %s", model_id, exc2)
            return None
    if entry is None:
        return None

    metrics = entry.metrics or {}
    if not isinstance(metrics, dict):
        metrics = {}

    def _fnum(*keys: str) -> float | None:
        for k in keys:
            v = metrics.get(k)
            if v is None:
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return None

    return {
        "model_id": entry.model_id,
        "status": entry.status or "?",
        "domain": entry.domain or "",
        "rank_ic": _fnum("rank_ic", "ic"),
        "ic_ir": _fnum("ic_ir", "icir"),
        "last_retrain": entry.trained_at or "",
    }


def _hover_ticker(ticker: str, project_root: Path) -> dict[str, Any] | None:
    """Build a hover-card payload for a ticker."""
    ticker = ticker.upper()
    last_close: float | None = None
    day_change_pct: float | None = None

    # Best-effort: read last cached price snapshot if present.
    snapshot = project_root / "data" / "equities" / "ticker_snapshots.json"
    if snapshot.is_file():
        try:
            data = json.loads(snapshot.read_text())
            if isinstance(data, dict):
                row = data.get(ticker) or data.get(ticker.lower())
                if isinstance(row, dict):
                    lc = row.get("last_close") or row.get("close")
                    if lc is not None:
                        last_close = float(lc)
                    dc = row.get("day_change_pct") or row.get("change_pct")
                    if dc is not None:
                        day_change_pct = float(dc)
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            pass

    # Count recent SEC alerts from audit trail.
    alerts = 0
    try:
        evts = read_audit_trail(
            project_root,
            event_type="sec_alert",
            limit=200,
        )
        for evt in evts:
            tk = (evt.get("ticker") or evt.get("contract_id") or "").upper()
            if tk == ticker:
                alerts += 1
    except Exception:  # noqa: BLE001
        alerts = 0

    # Audit 2026-05-02 Phase K (runtime sweep finding): previously
    # this returned None when no snapshot + no alerts existed, which
    # collapsed to a 404 in the route — and on gmk
    # data/equities/ticker_snapshots.json doesn't exist, so EVERY ticker
    # hover 404'd. Better UX: return 200 with null fields and let the
    # front-end render "no price data" rather than failing the fetch.
    # The ticker name is still echoed so the hover card shows what was
    # asked for.
    return {
        "ticker": ticker,
        "last_close": last_close,
        "day_change_pct": day_change_pct,
        "sec_alerts_count": alerts,
    }


def register_ws_routes(app) -> None:  # type: ignore[no-untyped-def]
    """Register the WebSocket routes on a FastAPI app.

    Kept off the ``APIRouter`` because mixing a router-level WebSocket with
    body-bearing HTTP routes triggers a FastAPI param-inference quirk that
    re-routes the WebSocket as an HTTP request expecting a ``websocket``
    query parameter. Registering directly on the app sidesteps the bug.

    The WebSocket type symbol is stamped into module globals here so
    that ``from __future__ import annotations`` (which turns the
    handler's signature into PEP-563 strings) resolves cleanly when
    FastAPI introspects the route. Resolving against ``__globals__`` is
    how PEP-563 string annotations are turned back into types.
    """
    from fastapi import WebSocket as _WebSocket
    from starlette.websockets import WebSocketDisconnect as _WSDisconnect

    # Hoist into module globals so PEP-563 lookup finds them.
    globals()["WebSocket"] = _WebSocket
    globals()["WebSocketDisconnect"] = _WSDisconnect

    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket) -> None:  # noqa: F821 — see hoist above
        """Live event stream — fan-out from :class:`LiveEventBus`.

        Auth: HTTP middleware does NOT run on WebSocket upgrades, so we
        hand-check ``X-API-Key`` (or `?api_key=` query param for browser
        clients that can't set custom headers) against the same RBAC
        table HTTP routes use. Refused connections close with code 4401
        BEFORE accept() — unauthenticated callers cannot subscribe to
        kill-switch / fill / operator-action events. The bus broadcasts
        every operator override; without this gate a public Cloudflare
        Tunnel would leak real-time trading decisions.

        Origin check: audit 2026-05-02 W2 H4 / H1 hardening — without
        an Origin allowlist a malicious page on another origin can
        connect from a victim's browser (cross-origin WS hijack) and
        consume events. The allowlist is sourced from env var
        SIBYL_DASHBOARD_ALLOWED_ORIGINS (comma-separated); empty/unset
        falls back to the production default. Same-origin connections
        (no Origin header — typical for non-browser tools) are allowed.

        Slow-consumer safety: each send_json is wrapped in a 10 s
        timeout. A wedged TLS connection (e.g. through Cloudflare
        Tunnel with a stalled client) cannot hold the coroutine
        indefinitely; on timeout we close cleanly so the bus
        unsubscribes and the queue is reclaimed.
        """
        import asyncio as _asyncio

        from sibyl.monitoring.auth import Role, auth_enabled, resolve_role

        if auth_enabled():
            # Audit 2026-05-02 H3 / W2 HIGH: the previous fallback was
            # ``query_params.get("api_key")`` so the secret appeared in
            # Cloudflare Tunnel access logs and browser history. Browsers
            # cannot set custom headers on the WebSocket constructor, but
            # they DO send cookies on the upgrade-handshake HTTP request,
            # so the cookie-mirror pattern (settings.html / portal.js:138)
            # already in use for Grafana iframes covers /ws/live too. Order:
            # explicit X-API-Key header (curl, wscat) → SameSite=Strict
            # cookie (browser). Query-param fallback removed.
            api_key = (
                websocket.headers.get("x-api-key") or websocket.cookies.get("sibyl-api-key") or ""
            )
            role = resolve_role(api_key)
            if role is None or role < Role.ANALYST:
                await websocket.close(code=4401)
                return

        # Origin allowlist (audit 2026-05-02 W2 H4). Default mirrors
        # the CSP frame-ancestors. Browser clients always send Origin;
        # non-browser tools (curl, wscat without --origin) send none.
        # We only reject when Origin IS present and IS NOT in the list.
        origin = websocket.headers.get("origin") or ""
        if origin:
            allowed_env = os.environ.get("SIBYL_DASHBOARD_ALLOWED_ORIGINS", "").strip()
            if allowed_env:
                allowed = {o.strip() for o in allowed_env.split(",") if o.strip()}
            else:
                allowed = {
                    "https://sibyl.oldham.io",
                    "http://127.0.0.1:8271",
                    "http://localhost:8271",
                }
            if origin not in allowed:
                await websocket.close(code=4403)
                return

        await websocket.accept()
        bus = get_event_bus()
        sub = await bus.subscribe()
        try:
            # Greeting so the client can verify connectivity quickly.
            await websocket.send_json(
                {"event": "hello", "ts": datetime.now(UTC).isoformat(timespec="milliseconds")}
            )

            # Audit 2026-05-02 H2 / W4 §2.4: backfill on reconnect. The
            # client passes ``?since=<event_id>`` (the highest
            # _replay_id it received before disconnecting); we drain
            # ``sibyl_events`` from there before switching to the live
            # queue so a Wi-Fi outage doesn't lose anomaly / fill /
            # halt notifications. Bounded LIMIT 200 to keep one
            # reconnect from monopolising the WS for minutes after a
            # long outage.
            since_raw = websocket.query_params.get("since") or ""
            if since_raw:
                try:
                    since_id = int(since_raw)
                except ValueError:
                    since_id = 0
                if since_id > 0:
                    last_replayed = await _backfill_since(websocket, since_id)
                    await websocket.send_json(
                        {
                            "event": "backfill_done",
                            "_replay_id": last_replayed,
                            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
                        }
                    )

            while True:
                event = await sub.queue.get()
                # Slow-consumer guard (audit 2026-05-02 W3 H1): wedged
                # client cannot hold the coroutine forever. 10 s is
                # generous for a healthy connection; well under the
                # window where queue overflow + bus backpressure matter.
                try:
                    await _asyncio.wait_for(websocket.send_json(event), timeout=10.0)
                except TimeoutError:
                    logger.warning("ws/live: send_json timed out (slow client) — closing")
                    return
        except WebSocketDisconnect:  # noqa: F821 — module-globals lookup
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("ws/live error: %s", exc)
        finally:
            await bus.unsubscribe(sub)


__all__ = [
    "build_router",
    "register_ws_routes",
    "PAGES",
    "PORTAL_DIR",
    "LiveEventBus",
    "get_event_bus",
    "reset_event_bus",
    "read_audit_trail",
    "grafana_solo_url",
    "_read_index_html",
    "_reset_fingerprint_cache",
    "_build_hover_card",
    "list_workspaces",
    "get_workspace",
    "put_workspace",
    "delete_workspace",
    "append_latency_log",
]
