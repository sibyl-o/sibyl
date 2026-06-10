"""Contract test for the Sibyl MCP server.

This catches the most common drift failure mode: a Sibyl route gets renamed,
moved, or deleted, and a `@mcp.tool()` wrapper silently 404s in production.
Run on PR; fast (each tool is one in-process httpx call against a TestClient).

Marked `integration` because it requires the live dashboard auth env (or
``SIBYL_AUTH_DISABLED=1`` for local runs).
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def mcp_tools() -> dict:
    """Load registered FastMCP tools."""
    pytest.importorskip("mcp")
    from sibyl.mcp.server import mcp

    tm = getattr(mcp, "_tool_manager", None)
    assert tm is not None, "FastMCP version mismatch: _tool_manager missing"
    return dict(tm._tools)


@pytest.fixture(scope="module")
def base_url() -> str:
    return os.environ.get("SIBYL_MCP_BASE_URL", "http://localhost:8271").rstrip("/")


def test_server_imports_and_tools_register(mcp_tools: dict) -> None:
    """At least the day-1 surface must always exist."""
    expected_min = {
        "sibyl_status",
        "sibyl_risk",
        "sibyl_strategies",
        "sibyl_chatops_actions",
        "sibyl_resolve_chatops_action",
        "sibyl_request_halt",
        "sibyl_clear_killswitch",
        "sibyl_request_promote",
        "sibyl_request_deprecate",
        "sibyl_recent_lessons",
        "sibyl_write_lesson",
        "sibyl_run_scraper",
        "sibyl_llm_ask",
        "sibyl_get",
        "sibyl_post",
    }
    missing = expected_min - set(mcp_tools)
    assert not missing, f"day-1 tools missing: {missing}"


@pytest.mark.enable_socket
def test_dashboard_reachable(base_url: str) -> None:
    """If this fails, every other test will fail uselessly.

    `enable_socket` opt-in is required because pytest-socket's global
    block applies even to integration-marked tests; this is one of the
    rare tests that actually talks to a real HTTP endpoint
    (the live dashboard at ``base_url``).

    Poll ``/health`` with a bounded retry rather than a single 2s timeout. On
    the gmk self-hosted runners ``base_url`` is the PRODUCTION dashboard on
    :8271, which under concurrent CI + production load can take >2s to answer —
    so a single tight request was a ``httpx.ReadTimeout`` flake that failed the
    whole integration suite (2026-06-10). A genuinely-down dashboard still fails
    after the full window, preserving the pre-flight's intent.
    """
    deadline = time.monotonic() + 30.0
    last_status: int | None = None
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=5)
            last_status = r.status_code
            if r.status_code == 200:
                return
        except httpx.HTTPError as exc:  # timeout / connection reset under load
            last_err = exc
        time.sleep(2)
    if last_err is not None:
        pytest.fail(f"dashboard /health unreachable within 30s ({base_url}): {last_err!r}")
    pytest.fail(f"dashboard /health is {last_status}, not running ({base_url}, polled 30s)")


def test_every_zero_arg_read_tool_returns_2xx(mcp_tools: dict, base_url: str) -> None:
    """Calls every tool that takes no required args. Asserts non-error JSON.

    This is the drift catcher. If a route was renamed, the tool's hardcoded
    path will 404 here.
    """
    os.environ.setdefault("SIBYL_MCP_BASE_URL", base_url)

    failures: list[tuple[str, str]] = []

    async def _call(name: str, tool) -> None:
        params = getattr(tool, "parameters", {}) or {}
        required = set(params.get("required", []))
        if required:
            return  # write tools / parameterized tools have their own targeted tests

        # Skip tools that ARE escape hatches — they need a path arg.
        if name in {"sibyl_get", "sibyl_post"}:
            return

        fn = getattr(tool, "fn", None) or tool
        try:
            await fn() if asyncio.iscoroutinefunction(fn) else fn()
        except Exception as exc:
            failures.append((name, f"{type(exc).__name__}: {exc}"))

    async def _all() -> None:
        await asyncio.gather(*(_call(n, t) for n, t in mcp_tools.items()))

    asyncio.run(_all())
    assert not failures, "MCP tool drift detected:\n" + "\n".join(
        f"  {n}: {d}" for n, d in failures
    )


def test_escape_hatch_can_reach_a_known_endpoint(mcp_tools: dict, base_url: str) -> None:
    """sibyl_get must work against any known endpoint."""
    os.environ.setdefault("SIBYL_MCP_BASE_URL", base_url)
    fn = mcp_tools["sibyl_get"].fn  # type: ignore[union-attr]
    result = asyncio.run(fn(path="/api/status"))
    assert isinstance(result, dict)
    assert "total_pnl_dollars" in result or "total_pnl_cents" in result
