"""Memory-layer portal routes — lessons / playbooks / operator-model / trajectories.

Extracted verbatim from :func:`sibyl.monitoring.portal_routes.build_router` to
establish the sub-router-registration pattern (D12, first slice of the
portal_routes.py decomposition). These 6 routes were chosen because they
capture no ``project_root`` / ``DashboardDataReader`` closure state — only
standard FastAPI symbols, which are injected into :func:`register_memory_routes`
so the route bodies are unchanged.

``build_router`` calls this once::

    from sibyl.monitoring.portal_routes_memory import register_memory_routes
    register_memory_routes(
        router,
        Role=Role,
        require_role=require_role,
        HTTPException=HTTPException,
        Query=Query,
        Body=Body,
    )
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.monitoring.portal_routes import _safe_error

logger = logging.getLogger(__name__)


def register_memory_routes(
    router: Any,
    *,
    Role: Any,
    require_role: Any,
    HTTPException: Any,
    Query: Any,
    Body: Any,
) -> None:
    """Register the lessons / playbooks / operator-model / trajectories routes.

    All routes require ``Role.ANALYST``. No ``project_root`` / reader dependency
    — the backing stores are PG-backed and construct themselves.
    """

    @router.get("/api/portal/lessons")
    async def api_portal_lessons(
        days: int = Query(default=7, ge=1, le=180),
        kind: str | None = Query(default=None, max_length=64),
        source: str | None = Query(default=None, max_length=128),
        domain: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=200, ge=1, le=1000),
        include_superseded: bool = Query(default=False),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Surface the cross-side lessons store.

        Lets Mac-side Claude Code see what gmk's claude-routines have
        learned (and vice versa via the symmetric write path) without
        SSH or PG access.

        Filters compose with AND. ``source`` accepts a SQL LIKE pattern
        (use ``gmk:%`` for "everything from gmk-side", ``mac:%`` for
        Mac-side, ``auto:%`` for auto-actor events). ``kind`` and
        ``domain`` are exact match.

        Auth: ANALYST role.
        """
        try:
            from sibyl.learning.lessons import VALID_KINDS, LessonsStore

            if kind is not None and kind not in VALID_KINDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})",
                )

            store = LessonsStore()
            kinds = [kind] if kind else None
            sources = [source] if source else None
            lessons = store.list_recent(
                kinds=kinds,
                sources=sources,
                domain=domain,
                days=days,
                limit=limit,
                include_superseded=include_superseded,
            )
            return {
                "lessons": [lesson.to_dict() for lesson in lessons],
                "count": len(lessons),
                "filters": {
                    "days": days,
                    "kind": kind,
                    "source": source,
                    "domain": domain,
                    "include_superseded": include_superseded,
                },
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — never error-page the dashboard
            logger.exception("lessons read failed")
            return {"lessons": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/playbooks")
    async def api_portal_playbooks(
        trigger_kind: str | None = Query(default=None, max_length=32),
        domain: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=200, ge=1, le=1000),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Surface the procedural playbook store (distilled diagnose→fix→verify).

        Filters compose with AND. ``trigger_kind`` ∈ kill_switch|anomaly|
        drift|retrain|trade. Ordered by success_score. Auth: ANALYST.
        """
        try:
            from sibyl.learning.playbook_store import VALID_TRIGGER_KINDS, PlaybookStore

            if trigger_kind is not None and trigger_kind not in VALID_TRIGGER_KINDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"invalid trigger_kind: {trigger_kind!r} "
                    f"(valid: {sorted(VALID_TRIGGER_KINDS)})",
                )
            playbooks = PlaybookStore().list_active(
                trigger_kind=trigger_kind, domain=domain, limit=limit
            )
            return {
                "playbooks": [p.to_dict() for p in playbooks],
                "count": len(playbooks),
                "filters": {"trigger_kind": trigger_kind, "domain": domain},
            }
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("playbooks read failed")
            return {"playbooks": [], "count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/playbooks/status")
    async def api_portal_playbooks_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Playbook store health: counts by trigger_kind + score summary."""
        try:
            from sibyl.learning.playbook_store import PlaybookStore

            playbooks = PlaybookStore().list_active(limit=1000)
            by_kind: dict[str, int] = {}
            scores: list[float] = []
            for p in playbooks:
                by_kind[p.trigger_kind] = by_kind.get(p.trigger_kind, 0) + 1
                scores.append(p.success_score)
            avg = (sum(scores) / len(scores)) if scores else 0.0
            return {
                "active_count": len(playbooks),
                "by_trigger_kind": by_kind,
                "avg_success_score": round(avg, 3),
                "transferable_count": sum(1 for p in playbooks if p.transferable),
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("playbooks status failed")
            return {"active_count": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/operator-model")
    async def api_portal_operator_model(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Operator-approval profile summary (Honcho analog, advisory)."""
        try:
            from sibyl.learning.operator_model import OperatorModel

            return OperatorModel().summary()
        except Exception as exc:  # noqa: BLE001
            logger.exception("operator-model read failed")
            return {"n_decisions": 0, "error": _safe_error(exc)}

    @router.get("/api/portal/trajectories/search")
    async def api_portal_trajectories_search(
        q: str = Query(..., min_length=1, max_length=512),
        kind: str | None = Query(default=None, max_length=32),
        limit: int = Query(default=10, ge=1, le=50),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Semantic search over indexed trajectories (KSI artifacts, etc.)."""
        try:
            from sibyl.learning import trajectory_index

            hits = trajectory_index.search(q, kind=kind, limit=limit)
            return {"hits": hits, "count": len(hits), "query": q}
        except Exception as exc:  # noqa: BLE001
            logger.exception("trajectory search failed")
            return {"hits": [], "count": 0, "error": _safe_error(exc)}

    @router.post("/api/portal/lessons")
    async def api_portal_lessons_write(
        body: dict[str, Any] = Body(default_factory=dict),
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Write one row to the lessons store.

        Used by the Mac session-debrief hook (Phase 2) and any other
        client that doesn't have direct PG access. ANALYST role —
        lessons are observability/audit, not a control surface, so
        ADMIN isn't required (matches the existing chatops actions
        read pattern).

        Body: ``{source, kind, summary, detail, domain?, links?,
        confidence?}``. Same validation as ``LessonsStore.write``.
        """
        from sibyl.learning.lessons import VALID_KINDS, LessonsStore

        source = (body.get("source") or "").strip()
        kind = (body.get("kind") or "").strip()
        summary = (body.get("summary") or "").strip()
        detail = body.get("detail") or {}
        domain = body.get("domain")
        links = body.get("links")
        confidence = body.get("confidence")

        if not source:
            raise HTTPException(status_code=400, detail="source is required")
        if kind not in VALID_KINDS:
            raise HTTPException(
                status_code=400,
                detail=f"invalid kind: {kind!r} (valid: {sorted(VALID_KINDS)})",
            )
        if not summary:
            raise HTTPException(status_code=400, detail="summary is required")
        if not isinstance(detail, dict):
            raise HTTPException(status_code=400, detail="detail must be a JSON object")
        if links is not None and not isinstance(links, dict):
            raise HTTPException(status_code=400, detail="links must be a JSON object")
        if confidence is not None:
            try:
                confidence = float(confidence)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail=f"confidence must be numeric: {exc}"
                ) from exc

        try:
            lesson_id = LessonsStore().write(
                source=source,
                kind=kind,
                summary=summary,
                detail=detail,
                domain=domain,
                links=links,
                confidence=confidence,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("lessons write failed")
            return {"ok": False, "error": _safe_error(exc)}
        return {"ok": True, "lesson_id": lesson_id}
