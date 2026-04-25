"""Portal routes — page fragments, mutating endpoints, WebSocket bus.

Phase F (scope-amended). The operator wants ``sibyl.oldham.io`` to host a
Bloomberg-terminal-density ops portal that fronts the Grafana embeds and
every existing ``/api/*`` reader. This module owns:

* ``GET /pages/<name>`` — server-rendered HTML fragments per page
  (live, strategies, risk, models, markets, audit, chatops, architect,
  settings). Each is a self-contained chunk loaded by the shell either
  on initial render or via HTMX-style fetch.
* ``GET /api/audit-trail`` — filtered tail of the append-only audit
  trail (read-only).
* ``POST /api/llm/ask`` — wraps ``sibyl.monitoring.llm_nlq.answer``.
* ``POST /api/portal/halt-strategy`` (ADMIN)
* ``POST /api/portal/clear-killswitch`` (ADMIN)
* ``POST /api/portal/approve-rec`` (ADMIN)
* ``WebSocket /ws/live`` — process-local event fan-out.

The module is import-light. FastAPI / Starlette types are imported
inside :func:`build_router` so importing the module never forces the
optional ``dashboard`` extra. Sibling agents own Grafana embed config
+ Cloudflare Access — we just emit URLs from the
``SIBYL_GRAFANA_PUBLIC_URL`` env var.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Static assets — one canonical location relative to this module
# ---------------------------------------------------------------------------

PORTAL_DIR = Path(__file__).resolve().parent / "static" / "portal"
PAGES_DIR = PORTAL_DIR / "pages"

# Page name → fragment file. Keep this in lock-step with pages/.
PAGES = {
    "live": "live.html",
    "strategies": "strategies.html",
    "risk": "risk.html",
    "models": "models.html",
    "markets": "markets.html",
    "audit": "audit.html",
    "chatops": "chatops.html",
    "architect": "architect.html",
    "settings": "settings.html",
}


def _grafana_base() -> str:
    """Public Grafana base URL.

    Sibling agents wire Grafana behind Cloudflare Access and set this
    env var. We never bake a hostname in code — return ``""`` if unset
    so the front-end can render a 'Grafana not configured' placeholder.
    """
    return os.environ.get("SIBYL_GRAFANA_PUBLIC_URL", "").rstrip("/")


def grafana_solo_url(
    *,
    dashboard_uid: str,
    panel_id: int,
    from_: str = "now-6h",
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
        "kiosk": "tv",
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


# ---------------------------------------------------------------------------
# Page fragments
# ---------------------------------------------------------------------------


def _read_page_fragment(name: str) -> str:
    """Read a page fragment file or return a generated stub."""
    fname = PAGES.get(name)
    if fname is None:
        return f"<div class='page-error'>unknown page '{name}'</div>"
    path = PAGES_DIR / fname
    if not path.is_file():
        return (
            f"<div class='page-error'>page fragment missing: {fname} "
            f"(expected at {path})</div>"
        )
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("portal_routes: page read failed: %s", exc)
        return f"<div class='page-error'>page read failed: {exc}</div>"


def _read_index_html() -> str:
    """Read the shell HTML or fall back to a minimal scaffold.

    Used by ``GET /`` on the main app — we keep this reader colocated
    with the page logic so layout + routing stay in lock-step.
    """
    path = PORTAL_DIR / "index.html"
    if path.is_file():
        try:
            return path.read_text(encoding="utf-8")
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
        if et and evt.get("event_type") != et:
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
# Router builder
# ---------------------------------------------------------------------------


def build_router(*, project_root: Path):  # type: ignore[no-untyped-def]
    """Construct a FastAPI APIRouter wiring portal pages + endpoints.

    All FastAPI imports are local so this module imports cheaply for tests.
    """
    from fastapi import APIRouter, Body, HTTPException, Query
    from fastapi.responses import HTMLResponse

    from sibyl.monitoring.auth import Role, require_role

    router = APIRouter()

    # -- Page fragments ------------------------------------------------------

    @router.get("/pages/{name}", response_class=HTMLResponse)
    async def page_fragment(
        name: str,
        _role: Role = require_role(Role.ANALYST),
    ) -> Any:
        """Serve a single page fragment.

        The shell loads these as innerHTML when the operator clicks a
        nav item. They contain no <html>/<body>; just the page content.
        """
        if name not in PAGES:
            raise HTTPException(status_code=404, detail=f"unknown page '{name}'")
        body = _read_page_fragment(name)
        return HTMLResponse(content=body)

    # -- Audit trail tail ----------------------------------------------------

    @router.get("/api/audit-trail")
    async def api_audit_trail(
        event_type: str | None = Query(default=None),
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
            start=start,
            end=end,
            contract=contract,
            strategy=strategy,
            limit=limit,
            overrides_only=overrides_only,
        )
        return {"events": events, "count": len(events)}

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
                "error": str(exc),
                "elapsed_ms": 0,
            }

    # -- ADMIN-required mutating endpoints -----------------------------------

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
            return {"ok": True, "strategy": strategy, "halted": True}
        except Exception as exc:  # noqa: BLE001
            logger.exception("halt failed")
            return {"ok": False, "error": str(exc)}

    @router.post("/api/portal/clear-killswitch")
    async def api_clear_killswitch(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ADMIN),
    ) -> dict[str, Any]:
        """Clear an active kill switch (operator override)."""
        strategy = (body.get("strategy") or "").strip()
        reason = (body.get("reason") or "operator_cleared_via_portal").strip()
        if not strategy:
            raise HTTPException(status_code=400, detail="strategy is required")
        try:
            from sibyl.monitoring.audit_trail import AuditTrail
            from sibyl.monitoring.strategy_kill_switch import clear_halt

            cleared = clear_halt(strategy, reason)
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
        except Exception as exc:  # noqa: BLE001
            logger.exception("clear failed")
            return {"ok": False, "error": str(exc)}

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
            return {"ok": False, "error": str(exc)}

    # -- Grafana embed-URL helper for the front-end --------------------------

    @router.get("/api/portal/grafana-embeds")
    async def api_grafana_embeds(
        from_: str = Query(default="now-6h", alias="from"),
        to: str = Query(default="now"),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return all Grafana embed URLs the front-end might want.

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
            "risk": (
                "sibyl-risk",
                [
                    (1, "risk-equity", "Equity curve by strategy"),
                    (2, "risk-drawdown", "Drawdown"),
                    (3, "risk-sortino", "Rolling 30d Sortino"),
                    (4, "risk-calibration", "Calibration PSI"),
                    (5, "risk-slippage", "Slippage decomp (bps)"),
                    (6, "risk-attribution", "PnL attribution by regime"),
                    (7, "risk-recon", "Reconciliation drift"),
                    (8, "risk-var", "VaR-95"),
                    (9, "risk-es", "ES-95"),
                    (10, "risk-brier", "Brier score (30d rolling)"),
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
                    (7, "infra-tailscale", "Tailscale state"),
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
            return {"count": 0, "recommendations": [], "error": str(exc)}

    # -- Risk-gates state panel ---------------------------------------------

    @router.get("/api/portal/risk-gates")
    async def api_portal_risk_gates(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Return the 6 risk layers + last-trip timestamps from audit trail.

        Cheap read of the most recent ``RISK_CHECK`` rejection per layer
        so the operator's eye can see at-a-glance which layers are hot.
        """
        layers = [
            "KillSwitch",
            "PositionLimits",
            "LiquidityGate",
            "FeatureHealth",
            "CVaRGate",
            "DriftGate",
        ]
        last_trip: dict[str, str] = {}
        last_count: dict[str, int] = {n: 0 for n in layers}
        try:
            tail = read_audit_trail(
                project_root,
                event_type="RISK_CHECK",
                limit=2000,
            )
            for evt in tail:
                if evt.get("approved"):
                    continue
                layer = evt.get("layer") or ""
                if layer not in last_count:
                    continue
                last_count[layer] += 1
                ts = evt.get("timestamp") or ""
                if ts and (layer not in last_trip or ts > last_trip[layer]):
                    last_trip[layer] = ts
        except Exception as exc:  # noqa: BLE001
            logger.warning("risk-gates audit read failed: %s", exc)
        return {
            "layers": [
                {
                    "name": layer,
                    "last_trip_ts": last_trip.get(layer),
                    "trips_recent": last_count.get(layer, 0),
                }
                for layer in layers
            ],
        }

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
            (r for r in q.current_state().values() if r.strategy == strategy and r.status == "filled"),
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
    """Build a hover-card payload for a model."""
    registry_path = project_root / "models" / "registry.json"
    rows: list[dict[str, Any]] = []
    if registry_path.is_file():
        try:
            data = json.loads(registry_path.read_text())
            if isinstance(data, list):
                rows = data
            elif isinstance(data, dict):
                rows = list(data.get("models", []))
        except (json.JSONDecodeError, OSError):
            rows = []

    match: dict[str, Any] | None = None
    for r in rows:
        if not isinstance(r, dict):
            continue
        if r.get("model_id") == model_id:
            match = r
            break
    if match is None:
        return None

    metrics = match.get("metrics") or {}
    if not isinstance(metrics, dict):
        metrics = {}

    def _fnum(*keys: str) -> float | None:
        for k in keys:
            v = metrics.get(k)
            if v is None:
                v = match.get(k) if isinstance(match, dict) else None
            if v is None:
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return None

    return {
        "model_id": match.get("model_id", model_id),
        "status": match.get("status", "?"),
        "domain": match.get("domain", ""),
        "rank_ic": _fnum("rank_ic", "ic"),
        "ic_ir": _fnum("ic_ir", "icir"),
        "last_retrain": match.get("trained_at") or match.get("last_retrain") or "",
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

    if last_close is None and alerts == 0:
        # Treat completely-unknown ticker as 404 so the UI says "no data".
        return None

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
        """
        from sibyl.monitoring.auth import Role, auth_enabled, resolve_role

        if auth_enabled():
            api_key = (
                websocket.headers.get("x-api-key")
                or websocket.query_params.get("api_key")
                or ""
            )
            role = resolve_role(api_key)
            if role is None or role < Role.ANALYST:
                await websocket.close(code=4401)
                return
        await websocket.accept()
        bus = get_event_bus()
        sub = await bus.subscribe()
        try:
            # Greeting so the client can verify connectivity quickly.
            await websocket.send_json(
                {"event": "hello", "ts": datetime.now(UTC).isoformat(timespec="milliseconds")}
            )
            while True:
                event = await sub.queue.get()
                await websocket.send_json(event)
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
    "_build_hover_card",
]
