"""Sibyl MCP server.

Wraps the ops-portal HTTP API at :8271 so OpenClaw sessions (and any other
MCP-aware client) can read trading state and trigger approvals without
scraping HTML.

Auth: requires both
  - ``SIBYL_DASHBOARD_TOKEN``        (Bearer perimeter token, shared)
  - ``SIBYL_DASHBOARD_OPENCLAW_KEY`` (role key, ADMIN-scoped, OpenClaw-only)

Transport: stdio. Register in ``openclaw.json`` under ``mcp.servers.sibyl`` as::

    {
      "command": "/home/sibyl/sibyl/.venv/bin/sibyl-mcp",
      "env": {"SIBYL_MCP_BASE_URL": "http://localhost:8271"}
    }

The bearer token and OpenClaw key are read from the systemd EnvironmentFile
``/etc/sibyl/env`` if not already present in the process environment.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

_ENV_FILE = Path("/etc/sibyl/env")


def _load_env_file() -> dict[str, str]:
    """Read SIBYL_DASHBOARD_TOKEN / OPENCLAW_KEY from /etc/sibyl/env.

    OpenClaw spawns this server as a subprocess; depending on how the
    parent's env is set up, the dashboard secrets may not be inherited.
    Reading the systemd EnvironmentFile keeps the MCP server
    self-sufficient without forcing the operator to duplicate secrets
    in openclaw.json.

    Returns a dict of resolved keys instead of mutating ``os.environ``.
    Pre-fix, this used ``os.environ.setdefault`` which leaked the prod
    secrets into *any* test process that imported ``sibyl.mcp.server``
    — caught by ADR-006 §C11 bisection 2026-05-25: schema tests in
    ``test_paper_equities_pipeline`` failed because the dashboard
    auth's ``auth_enabled()`` returned True from the leaked key.
    """
    if not _ENV_FILE.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        for line in _ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key in {"SIBYL_DASHBOARD_TOKEN", "SIBYL_DASHBOARD_OPENCLAW_KEY"}:
                out[key] = value
    except PermissionError:
        # Non-root users can't read /etc/sibyl/env. The operator must then
        # provide secrets via openclaw.json env block instead — surfaced
        # as a clear error at first request rather than silent 401.
        pass
    return out


_FILE_ENV = _load_env_file()

BASE_URL = os.environ.get("SIBYL_MCP_BASE_URL", "http://localhost:8271").rstrip("/")
BEARER = os.environ.get("SIBYL_DASHBOARD_TOKEN") or _FILE_ENV.get("SIBYL_DASHBOARD_TOKEN", "")
API_KEY = os.environ.get("SIBYL_DASHBOARD_OPENCLAW_KEY") or _FILE_ENV.get(
    "SIBYL_DASHBOARD_OPENCLAW_KEY", ""
)
TIMEOUT = float(os.environ.get("SIBYL_MCP_TIMEOUT", "10"))


def _client() -> httpx.AsyncClient:
    if not BEARER or not API_KEY:
        raise RuntimeError(
            "Sibyl MCP server is missing credentials: "
            "SIBYL_DASHBOARD_TOKEN and SIBYL_DASHBOARD_OPENCLAW_KEY must be set "
            "(directly in env, in /etc/sibyl/env, or in the openclaw.json env block)."
        )
    return httpx.AsyncClient(
        base_url=BASE_URL,
        headers={
            "Authorization": f"Bearer {BEARER}",
            "X-API-Key": API_KEY,
            "User-Agent": "sibyl-mcp/0.1",
        },
        timeout=TIMEOUT,
    )


async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    async with _client() as c:
        r = await c.get(path, params=params)
        r.raise_for_status()
        return r.json()


async def _post(path: str, body: dict[str, Any] | None = None) -> Any:
    async with _client() as c:
        r = await c.post(path, json=body or {})
        try:
            r.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # A refusal's reason is the body's ``detail`` (a weather clear-killswitch
            # 409 names the path to use instead); the bare status line would drop it.
            try:
                detail = r.json().get("detail")
            except Exception:  # noqa: BLE001 - not JSON: keep httpx's own message
                detail = None
            if not detail:
                raise
            raise httpx.HTTPStatusError(
                f"{exc}\ndetail: {detail}", request=exc.request, response=exc.response
            ) from None
        return r.json()


mcp = FastMCP("sibyl")


# ─── READ TOOLS ──────────────────────────────────────────────────────────


@mcp.tool()
async def sibyl_status() -> Any:
    """High-level NAV, day P&L, gross exposure, kill-switch summary, model counts.

    The single most useful tool for "what's Sibyl doing right now". Returns
    a flat dict including ``total_pnl_dollars``, ``active_positions``,
    ``ipc_active``, ``ipc_stale``, and per-domain breakdowns under ``by_domain``.
    """
    return await _get("/api/status")


@mcp.tool()
async def sibyl_risk() -> Any:
    """Kill-switch state, risk-gate layers, breach timeline.

    Use this to check whether a strategy is currently halted or which
    risk layer (position limit / liquidity / feature health / CVaR / drift)
    has tripped. Pair with ``sibyl_request_halt`` or ``sibyl_clear_killswitch``.
    """
    return await _get("/api/risk")


@mcp.tool()
async def sibyl_risk_report() -> Any:
    """Quantile VaR, CVaR, max drawdown, Sharpe — recent risk metrics."""
    return await _get("/api/risk-report")


@mcp.tool()
async def sibyl_strategies() -> Any:
    """Per-domain strategy status: which strategies are live, paper, halted."""
    return await _get("/api/strategies")


@mcp.tool()
async def sibyl_recent_trades(limit: int = 50, domain: str | None = None) -> Any:
    """Tail of the trade log.

    Args:
        limit: how many recent trades to return (default 50, max ~1000).
        domain: optional filter, e.g. ``"crypto"``, ``"equities"``, ``"nfl"``.
    """
    params: dict[str, Any] = {"limit": limit}
    if domain:
        params["domain"] = domain
    return await _get("/api/trades", params=params)


@mcp.tool()
async def sibyl_trading() -> Any:
    """Recent fills and order-history snapshot."""
    return await _get("/api/trading")


@mcp.tool()
async def sibyl_models() -> Any:
    """Model registry: domain, version, AUC, Brier, production/canary state."""
    return await _get("/api/models")


@mcp.tool()
async def sibyl_data_freshness() -> Any:
    """Pipeline staleness for crypto OHLCV, equities fundamentals, FMP, VIX, etc."""
    return await _get("/api/data-freshness")


@mcp.tool()
async def sibyl_research_queue() -> Any:
    """Research queue status — pending tickets (AUDIT, HYPOTHESIS, TOURNAMENT_RUN, …)."""
    return await _get("/api/research")


@mcp.tool()
async def sibyl_lessons(
    days: int = 7,
    kind: str | None = None,
    source: str | None = None,
    domain: str | None = None,
    limit: int = 100,
) -> Any:
    """Recent lessons captured across both Mac sessions and gmk routines.

    The cross-side knowledge surface — Mac Claude Code session debriefs
    and gmk claude-routine outcomes both write here, plus auto-actor
    events (anomaly subscriber, tournament auto-promote).

    Useful queries:
        - "what did OpenClaw learn yesterday" → source="gmk:%", days=1
        - "any auto-promotions this week" → kind="auto_promotion", days=7
        - "anomalies in equities last month" → kind="anomaly", domain="equities", days=30
        - "what I worked on this week" → source="mac:%", days=7

    Args:
        days: lookback window in days (1-180, default 7).
        kind: one of session_debrief, routine_outcome, anomaly,
            auto_promotion, auto_deprecation, manual, synthesis.
        source: SQL LIKE pattern (e.g. ``gmk:%``) or exact match.
        domain: equities, crypto, infra, meta, etc.
        limit: max rows (1-1000, default 100).

    Returns: ``{lessons: [...], count: int, filters: {...}}``.
    """
    params: dict[str, Any] = {"days": days, "limit": limit}
    if kind:
        params["kind"] = kind
    if source:
        params["source"] = source
    if domain:
        params["domain"] = domain
    return await _get("/api/portal/lessons", params)


@mcp.tool()
async def sibyl_playbooks(
    trigger_kind: str | None = None,
    domain: str | None = None,
    limit: int = 100,
) -> Any:
    """Distilled procedural playbooks: diagnose→fix→verify steps that worked.

    The procedural sibling of ``sibyl_lessons``. Each playbook is keyed by
    a ``signature`` (the class of event) with a ``success_score`` from its
    application history.

    Args:
        trigger_kind: kill_switch, anomaly, drift, retrain, or trade.
        domain: equities, crypto, infra, meta, etc.
        limit: max rows (1-1000, default 100).

    Returns: ``{playbooks: [...], count: int, filters: {...}}``.
    """
    params: dict[str, Any] = {"limit": limit}
    if trigger_kind:
        params["trigger_kind"] = trigger_kind
    if domain:
        params["domain"] = domain
    return await _get("/api/portal/playbooks", params)


@mcp.tool()
async def sibyl_trajectory_search(query: str, kind: str | None = None, limit: int = 10) -> Any:
    """Semantic search over Sibyl's own past trajectories (KSI artifacts, etc.).

    "Have we hit this before?" — search prior kill-switch investigations and
    their resolutions before producing a new one.

    Args:
        query: free-text description of the situation.
        kind: kill_switch, routine, or session.
        limit: max hits (1-50, default 10).
    """
    params: dict[str, Any] = {"q": query, "limit": limit}
    if kind:
        params["kind"] = kind
    return await _get("/api/portal/trajectories/search", params)


@mcp.tool()
async def sibyl_chatops_actions() -> Any:
    """Pending chat-ops actions awaiting approval (HALT, GATE, TRADE, PROMOTE, DEPRECATE).

    Each row has an ``action_id`` you can pass to ``sibyl_resolve_chatops_action``.
    Includes the operator-model approval summary under ``operator_model``.
    """
    actions = await _get("/api/portal/chatops/actions")
    try:
        operator_model = await _get("/api/portal/operator-model")
        if isinstance(actions, dict):
            actions["operator_model"] = operator_model
    except Exception:  # noqa: BLE001 — advisory enrichment, never break the tool
        pass
    return actions


@mcp.tool()
async def sibyl_recommendations() -> Any:
    """Open / pending TradeRecommendations (each has a ``request_id``)."""
    return await _get("/api/portal/recommendations")


@mcp.tool()
async def sibyl_risk_gates() -> Any:
    """Current state of all 6 risk-gate layers."""
    return await _get("/api/portal/risk-gates")


@mcp.tool()
async def sibyl_ipc() -> Any:
    """IPC file freshness — contract_edges, halt.json, etc. Detect stale producers."""
    return await _get("/api/ipc")


@mcp.tool()
async def sibyl_processes() -> Any:
    """Systemd service status + memory usage for Sibyl-owned units."""
    return await _get("/api/processes")


@mcp.tool()
async def sibyl_portfolio_greeks() -> Any:
    """Live net portfolio greeks (delta/gamma/vega/theta) + position counts.

    Hits the IPC ``portfolio_greeks.json`` produced by the options pipeline.
    ``status`` is ``"fresh"`` / ``"stale"`` based on file age.
    """
    return await _get("/api/portfolio-greeks")


@mcp.tool()
async def sibyl_supervisor() -> Any:
    """Supervisor state: pending refits, retraining queue, recent interventions.

    Each intervention names the domain, trigger (e.g. ``emergency_drawdown``),
    action (``pause_dry_run``), and outcome. Useful for spotting kill-switch
    storms or stuck supervisor cycles.
    """
    return await _get("/api/supervisor")


@mcp.tool()
async def sibyl_audit_trail(limit: int = 50) -> Any:
    """Recent risk-trail events (gate breaches, halt clears, parameter changes).

    Args:
        limit: how many recent events to return.
    """
    return await _get("/api/audit-trail", params={"limit": limit})


@mcp.tool()
async def sibyl_db_health() -> Any:
    """Per-domain DB connection pool saturation (used / available / max)."""
    return await _get("/api/db-health")


@mcp.tool()
async def sibyl_festina() -> Any:
    """Festina (slow-research) pipeline status: latest run, staleness, override rate."""
    return await _get("/api/festina")


@mcp.tool()
async def sibyl_autopilot() -> Any:
    """Autopilot canary state: per-domain production + shadow models, recent decisions.

    Tells you which domains have shadow models eligible for promotion and
    why each canary cycle decided ``promote`` / ``hold`` / ``no_shadow``.
    """
    return await _get("/api/autopilot")


@mcp.tool()
async def sibyl_equities_performance() -> Any:
    """Equities-domain performance: model metrics, equity curve, P&L%, position count."""
    return await _get("/api/equities/performance")


@mcp.tool()
async def sibyl_crypto_performance() -> Any:
    """Crypto-domain performance: model metrics, kill-switch flag, equity, trade count."""
    return await _get("/api/crypto/performance")


# ─── WRITE TOOLS (ADMIN-scoped) ─────────────────────────────────────────


@mcp.tool()
async def sibyl_resolve_chatops_action(
    action_id: int,
    verdict: str,
    reason: str = "",
    actor: str = "openclaw",
) -> Any:
    """Approve or deny a pending chat-ops action.

    Args:
        action_id: integer id from ``sibyl_chatops_actions``.
        verdict: ``"confirm"`` or ``"deny"``.
        reason: optional human-readable note recorded in the audit trail.
        actor: who is approving — recorded as ``portal:admin:<actor>``.
    """
    if verdict not in {"confirm", "deny"}:
        raise ValueError("verdict must be 'confirm' or 'deny'")
    return await _post(
        f"/api/portal/chatops/actions/{int(action_id)}/resolve",
        {"verdict": verdict, "reason": reason, "actor": actor},
    )


@mcp.tool()
async def sibyl_request_halt(strategy: str, reason: str = "") -> Any:
    """Halt a strategy (writes the kill-switch file, audited).

    Args:
        strategy: strategy name as it appears in ``sibyl_strategies``.
        reason: free-text reason; defaults to ``manual_halt_via_portal``.
    """
    if not strategy:
        raise ValueError("strategy is required")
    return await _post(
        "/api/portal/halt-strategy",
        {"strategy": strategy, "reason": reason or "halt_via_openclaw"},
    )


@mcp.tool()
async def sibyl_clear_killswitch(strategy: str, reason: str = "") -> Any:
    """Clear an active kill switch — operator override.

    Args:
        strategy: strategy name.
        reason: free-text; recorded in audit trail as the override justification.
    """
    if not strategy:
        raise ValueError("strategy is required")
    return await _post(
        "/api/portal/clear-killswitch",
        {"strategy": strategy, "reason": reason or "cleared_via_openclaw"},
    )


@mcp.tool()
async def sibyl_approve_recommendation(
    request_id: str,
    action: str = "approve",
    notes: str = "",
) -> Any:
    """Approve or reject a pending TradeRecommendation.

    Args:
        request_id: id from ``sibyl_recommendations``.
        action: ``"approve"`` or ``"reject"``.
        notes: optional reasoning (audited).
    """
    if action not in {"approve", "reject"}:
        raise ValueError("action must be 'approve' or 'reject'")
    if not request_id:
        raise ValueError("request_id is required")
    return await _post(
        "/api/portal/approve-rec",
        {"request_id": request_id, "action": action, "notes": notes},
    )


@mcp.tool()
async def sibyl_request_promote(
    model_id: str,
    target_status: str,
    current_status: str = "",
    reason: str = "",
    expires_in_seconds: int = 900,
) -> Any:
    """Queue a model PROMOTE awaiting Telegram confirmation.

    Does NOT mutate the model registry directly. Creates a PROMOTE
    chat-action that the user confirms (or denies) via Telegram; the
    chat-ops consumer applies the registry transition on confirm.
    To approve from MCP without Telegram, call
    ``sibyl_resolve_chatops_action`` with the returned ``action_id``.

    Args:
        model_id: model id from ``sibyl_models``.
        target_status: e.g. ``"production"``, ``"canary"``, ``"shadow"``.
        current_status: optional — the model's current status (audit hint).
        reason: free-text rationale recorded in the audit trail.
        expires_in_seconds: how long the request stays pending (default 900).
    """
    if not model_id:
        raise ValueError("model_id is required")
    if not target_status:
        raise ValueError("target_status is required")
    body: dict[str, Any] = {
        "model_id": model_id,
        "target_status": target_status,
        "expires_in_seconds": int(expires_in_seconds),
    }
    if current_status:
        body["current_status"] = current_status
    if reason:
        body["reason"] = reason
    return await _post("/api/portal/promote", body)


@mcp.tool()
async def sibyl_request_deprecate(
    model_id: str,
    reason: str = "",
    expires_in_seconds: int = 900,
) -> Any:
    """Queue a model DEPRECATE awaiting Telegram confirmation.

    Mirrors :func:`sibyl_request_promote` but transitions the named
    model to ``deprecated`` (taking it out of rotation). Does NOT mutate
    the registry directly — the chat-ops consumer applies the change on
    operator confirm.

    Args:
        model_id: model id from ``sibyl_models``.
        reason: free-text rationale (audited; helps the operator decide).
        expires_in_seconds: pending window before auto-expiry (default 900).
    """
    if not model_id:
        raise ValueError("model_id is required")
    body: dict[str, Any] = {
        "model_id": model_id,
        "expires_in_seconds": int(expires_in_seconds),
    }
    if reason:
        body["reason"] = reason
    return await _post("/api/portal/deprecate", body)


@mcp.tool()
async def sibyl_recent_lessons(
    days: int = 7,
    kind: str = "",
    domain: str = "",
    source: str = "",
    limit: int = 50,
    include_superseded: bool = False,
) -> Any:
    """Read recent rows from the cross-side lessons store with filters.

    Filtered counterpart to ``sibyl_lessons`` (which returns the
    default unfiltered tail). Lessons are short summaries written by
    Mac sessions, gmk routines, auto-anomaly subscribers, and the
    weekly synthesizer — anywhere a "what we learned" sentence is
    worth preserving across sessions.

    Args:
        days: lookback window (default 7).
        kind: filter by enum, e.g. ``"session_debrief"``, ``"synthesis"``,
            ``"routine_outcome"``, ``"anomaly"``. Empty = all kinds.
        domain: filter by domain, e.g. ``"crypto"``, ``"infra"``.
        source: filter by source string (supports SQL LIKE patterns,
            e.g. ``"gmk:%"``).
        limit: max rows (default 50).
        include_superseded: include rows that have been superseded by
            a later synthesis lesson (default False).
    """
    params: dict[str, Any] = {"days": int(days), "limit": int(limit)}
    if kind:
        params["kind"] = kind
    if domain:
        params["domain"] = domain
    if source:
        params["source"] = source
    if include_superseded:
        params["include_superseded"] = "true"
    return await _get("/api/portal/lessons", params=params)


@mcp.tool()
async def sibyl_write_lesson(
    source: str,
    kind: str,
    summary: str,
    detail: dict[str, Any] | None = None,
    domain: str = "",
    links: dict[str, Any] | None = None,
    confidence: float | None = None,
) -> Any:
    """Write one row to the cross-side lessons store.

    Use this from a session debrief, routine outcome, or anomaly
    triage — anywhere a one-line summary + evidence dict is worth
    preserving. The detail JSON is schema-on-read, so callers can
    encode whatever the future-reader needs (commits, tickers,
    metrics deltas, etc.).

    Args:
        source: ``<host>:<actor>``, e.g. ``"mac:claude-code"``,
            ``"gmk:07-research-audit"``.
        kind: one of ``session_debrief``, ``routine_outcome``, ``anomaly``,
            ``auto_promotion``, ``auto_deprecation``, ``manual``,
            ``synthesis``.
        summary: one-line headline (required).
        detail: free-form dict; defaults to ``{}``.
        domain: optional domain tag, e.g. ``"crypto"``, ``"infra"``.
        links: optional pointers to canonical rows (audit_id, ticket_id,
            commit, session_id).
        confidence: optional float in ``[0, 1]``.
    """
    if not source:
        raise ValueError("source is required")
    if not kind:
        raise ValueError("kind is required")
    if not summary:
        raise ValueError("summary is required")
    body: dict[str, Any] = {
        "source": source,
        "kind": kind,
        "summary": summary,
        "detail": detail or {},
    }
    if domain:
        body["domain"] = domain
    if links is not None:
        body["links"] = links
    if confidence is not None:
        body["confidence"] = float(confidence)
    return await _post("/api/portal/lessons", body)


@mcp.tool()
async def sibyl_run_scraper(source: str) -> Any:
    """Trigger a chat-ops browser scraper run for ``source``.

    Rate-limited to 1 run per source per 5 minutes (server-side); a
    second call within that window returns 429. Useful when an anomaly
    suggests a stale source needs re-scraping before the next routine
    cycle.

    Args:
        source: scraper id from ``sibyl_chatops_scrapers`` (when that
            tool exists) or the page-fragment dropdown in the dashboard.
    """
    if not source or not source.strip():
        raise ValueError("source is required")
    return await _post(f"/api/portal/chatops/scrapers/{source.strip()}/run", {})


@mcp.tool()
async def sibyl_llm_ask(
    question: str,
    model: str = "",
    max_tool_calls: int = 3,
) -> Any:
    """Ask the local LLM-NLQ engine a monitoring question.

    Wraps ``sibyl.monitoring.llm_nlq.answer`` — the engine has read-access
    to dashboard metrics and Grafana boards via tool calls and returns a
    grounded answer with citations. Useful for "why is crypto P&L negative
    today?"-style questions where you want the local LLM to do the digging
    instead of pulling raw rows yourself.

    Args:
        question: natural-language question.
        model: optional Ollama model override (e.g. ``"llama3.1:8b"``).
        max_tool_calls: server-side cap on tool-call rounds (1..5).
    """
    q = (question or "").strip()
    if not q:
        raise ValueError("question is required")
    body: dict[str, Any] = {
        "question": q,
        "max_tool_calls": max(1, min(int(max_tool_calls), 5)),
    }
    if model:
        body["model"] = model
    return await _post("/api/llm/ask", body)


# ─── ESCAPE HATCHES ─────────────────────────────────────────────────────
# These are the dev-velocity safety valve: any new Sibyl endpoint is
# reachable from the agent the moment it ships, without a corresponding
# `@mcp.tool()` wrapper. First-class tools above stay for ergonomics
# (good names + tight docstrings → better tool selection by the LLM);
# the generic tools cover the long tail and any fresh routes.


@mcp.tool()
async def sibyl_get(path: str, params: dict[str, Any] | None = None) -> Any:
    """Generic GET against any Sibyl ops-portal endpoint.

    Use this for endpoints that don't yet have a first-class tool wrapper.
    Pass the path including leading slash, e.g. ``"/api/portfolio-greeks"``.

    Args:
        path: HTTP path on the ops-portal (must start with ``/``).
        params: optional query-string dict.
    """
    if not path.startswith("/"):
        raise ValueError("path must start with '/'")
    return await _get(path, params=params)


@mcp.tool()
async def sibyl_post(path: str, body: dict[str, Any] | None = None) -> Any:
    """Generic POST against any Sibyl ops-portal endpoint (ADMIN-scoped).

    Use sparingly — prefer the first-class write tools above when they exist.
    The OpenClaw key has ADMIN role, so this can mutate state.

    Args:
        path: HTTP path on the ops-portal (must start with ``/``).
        body: optional JSON body dict.
    """
    if not path.startswith("/"):
        raise ValueError("path must start with '/'")
    return await _post(path, body)


@mcp.tool()
async def sibyl_list_routes() -> Any:
    """List all routes the ops-portal exposes (path + method + name).

    Useful for the agent to discover what ``sibyl_get``/``sibyl_post`` can
    reach. Returns ``{"routes": [{"path", "methods", "name"}, ...]}``.
    """
    return await _get("/openapi.json")


# ─── COMPUTED TOOLS (compose dashboard endpoints + on-disk state) ───────


@mcp.tool()
async def sibyl_signal_explain(contract_id: str) -> Any:
    """Per-expert breakdown + edge calc for a single contract.

    Searches every book's signal registry (one file per book,
    ``<checkpoint filename>.signal_registry.json``, #2365), never the retired shared
    ``signal_registry.json``. The directory is ``SIBYL_SIGNAL_REGISTRY_DIR``, else the
    repo root's ``data/`` (found by its ``pyproject.toml``), searched two levels down;
    a link in that tree is not followed, nor is a registry file that is itself a link (a
    parent directory swapped for a link after the listing is: see
    ``signal_registry_store``). Each row has model_prob, edge_cents, side, contributing_strategies,
    individual_edges, individual_confidences, vote_agreement, trace_id: everything
    needed to answer "why did Sibyl size into X" without crawling logs.

    Returns ``{"contract_id": ..., "found": bool, "signal": {...} (the first book
    holding it), "book": <registry file>, "registry_mtime": iso,
    "registry_age_seconds": float, "books": {<registry file>: signal, ...},
    "unreadable": [<registry file>, ...], "registry_dir": <how it was chosen>}``, each
    registry file relative to the directory. ``found=False`` with an ``error`` means
    there was nothing to search (no directory, or no book file in it). Without one, no
    book's latest registry snapshot holds the contract: the trader hasn't seen it yet,
    it expired, or the registries are stale (they are written at shutdown).

    The whole tool is ``signal_registry_store.explain_signal``, which CI tests; this
    wrapper stays one call to it (#2368 pins that shape, since CI cannot import ``mcp``).

    Args:
        contract_id: e.g. "KXBTC-26MAR2917-B70000".
    """
    from sibyl.execution.signal_registry_store import explain_signal

    return explain_signal(contract_id)


@mcp.tool()
async def sibyl_lessons_search(
    query: str,
    k: int = 10,
    kind: str | None = None,
    domain: str | None = None,
) -> Any:
    """Semantic-search prior lessons by free-form query.

    k-NN over the LanceDB sidecar (data/lessons_vector.lance), populated
    by every LessonsStore.write. Use before producing new synthesis or
    triaging an anomaly to find prior matching lessons.

    Returns ``{hits: [...], count: int, query, embeddings: {status, ...}}``.
    Lower distance = more similar. The ``embeddings`` block carries the
    health check from ``lessons_vector.health_check()``:

      - ``ok``                — index live, recent, populated
      - ``embed_down``        — embedding endpoint unreachable / wrong shape
      - ``lancedb_missing``   — sidecar missing or unreadable
      - ``empty``             — table exists but no rows
      - ``stale``             — newest row older than the staleness threshold

    Callers should treat empty ``hits`` with ``status != "ok"`` as
    "search layer degraded" rather than "no matches", and fall back to
    ``sibyl_lessons`` (PG-backed exact filter).

    Args:
        query: free-form text. e.g. "kill switch trip on equities".
        k: top-k results (1-100, default 10).
        kind: optional exact filter (session_debrief, anomaly, etc.).
        domain: optional exact filter (equities, crypto, infra, ...).
    """
    if not query or not query.strip():
        raise ValueError("query is required")
    if not 1 <= k <= 100:
        raise ValueError("k must be in [1, 100]")
    from sibyl.learning.lessons_vector import health_check, search

    embeddings = health_check()
    hits = search(query, k=k, kind=kind, domain=domain)
    return {
        "hits": hits,
        "count": len(hits),
        "query": query,
        "embeddings": embeddings,
    }


@mcp.tool()
async def sibyl_risk_postmortem(
    window_minutes: int = 30,
    strategy: str | None = None,
) -> Any:
    """Postmortem bundle for kill-switch / halt events in a recent window.

    Combines five sources:
      - audit-trail kill_switch_trip events in the window
      - currently-active halts (HaltContext shape)
      - current risk-gate layer state
      - recent trades around the trip
      - status snapshot for context

    Use right after a halt fires to get a structured "what happened"
    response without ssh-ing in. Pair with ``sibyl_lessons`` to see if
    we've seen this exact failure mode before.

    Args:
        window_minutes: lookback for audit + trades (5-1440, default 30).
        strategy: optional filter, e.g. "directional", "signal_ensemble".
    """
    if not 1 <= window_minutes <= 1440:
        raise ValueError("window_minutes must be in [1, 1440]")
    end = datetime.now(UTC)
    start = end - timedelta(minutes=window_minutes)
    audit_params: dict[str, Any] = {
        "event_type": "kill_switch_trip",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "limit": 200,
    }
    if strategy:
        audit_params["strategy"] = strategy
    trade_params: dict[str, Any] = {"limit": 50}
    if strategy:
        trade_params["domain"] = strategy
    audit, halts, gates, trades, status = (None,) * 5
    try:
        audit = await _get("/api/audit-trail", audit_params)
    except httpx.HTTPError as exc:
        audit = {"error": f"audit-trail unavailable: {exc}"}
    try:
        halts = await _get("/api/portal/halts/active")
    except httpx.HTTPError as exc:
        halts = {"error": f"halts unavailable: {exc}"}
    try:
        gates = await _get("/api/portal/risk-gates")
    except httpx.HTTPError as exc:
        gates = {"error": f"risk-gates unavailable: {exc}"}
    try:
        trades = await _get("/api/trades", trade_params)
    except httpx.HTTPError as exc:
        trades = {"error": f"trades unavailable: {exc}"}
    try:
        status = await _get("/api/status")
    except httpx.HTTPError as exc:
        status = {"error": f"status unavailable: {exc}"}
    return {
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "minutes": window_minutes,
        },
        "strategy_filter": strategy,
        "kill_switch_trips": audit,
        "active_halts": halts,
        "risk_gates_now": gates,
        "recent_trades": trades,
        "status_now": status,
    }


def main() -> None:
    """Console entry point — `sibyl-mcp` runs the server on stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
