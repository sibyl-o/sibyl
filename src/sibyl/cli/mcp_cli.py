"""`sibyl mcp` — operator visibility into the MCP server surface.

Subcommands:
- `sibyl mcp list`       — names + docstrings of every registered tool
- `sibyl mcp smoke`      — call every read-only tool against the live dashboard
- `sibyl mcp coverage`   — diff dashboard routes vs. registered MCP tools

This CLI exists so the operator can see what the agent will see (tool
names, descriptions, JSON shapes) without needing to spawn a Claude/OpenClaw
session. Tool names + docstrings are the entire LLM contract — getting them
wrong is how the integration drifts silently.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

mcp_app = typer.Typer(help="MCP server inspection and validation.", no_args_is_help=True)
_c = Console()


def _load_tools() -> dict[str, Any]:
    """Return registered FastMCP tools. Defers import — `mcp` is an extra."""
    try:
        from sibyl.mcp.server import mcp as server_mcp
    except ImportError as exc:
        raise typer.BadParameter(
            "MCP extra not installed. Run: uv pip install -e '.[openclaw]'"
        ) from exc
    # FastMCP keeps tools on a private manager; access defensively across
    # versions.
    tm = getattr(server_mcp, "_tool_manager", None)
    if tm is None:
        raise RuntimeError("FastMCP version mismatch: _tool_manager missing")
    return dict(tm._tools)


@mcp_app.command("list")
def list_tools() -> None:
    """Print every MCP tool name + description in a table."""
    tools = _load_tools()
    table = Table(title=f"sibyl-mcp · {len(tools)} tools")
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("Description", style="white")
    for name in sorted(tools):
        tool = tools[name]
        desc = (tool.description or "").strip().split("\n")[0]
        table.add_row(name, desc[:90] + ("…" if len(desc) > 90 else ""))
    _c.print(table)


@mcp_app.command("smoke")
def smoke(
    base_url: str = typer.Option("http://localhost:8271", help="Dashboard base URL"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of a table"),
) -> None:
    """Call every zero-arg read tool against the live dashboard, report status.

    Exits non-zero if any tool errors. Suitable for CI / pre-deploy checks.
    """
    import os

    os.environ.setdefault("SIBYL_MCP_BASE_URL", base_url)
    tools = _load_tools()

    async def _run_one(name: str, tool: Any) -> tuple[str, str, str]:
        try:
            fn = getattr(tool, "fn", None) or tool
            sig_params = list(getattr(tool, "parameters", {}).get("properties", {}).keys())
            required = set(getattr(tool, "parameters", {}).get("required", []))
            if required:
                return name, "skip", f"requires {sorted(required)}"
            kwargs = {p: 5 if p == "limit" else "" for p in sig_params}
            result = await fn(**kwargs) if asyncio.iscoroutinefunction(fn) else fn(**kwargs)
            shape = (
                f"dict[{len(result)} keys]"
                if isinstance(result, dict)
                else f"list[{len(result)}]"
                if isinstance(result, list)
                else type(result).__name__
            )
            return name, "ok", shape
        except Exception as exc:
            return name, "fail", f"{type(exc).__name__}: {exc}"

    async def _run_all() -> list[tuple[str, str, str]]:
        return await asyncio.gather(*(_run_one(n, t) for n, t in tools.items()))

    rows = asyncio.run(_run_all())
    if json_out:
        print(json.dumps([{"name": n, "status": s, "detail": d} for n, s, d in rows], indent=2))
    else:
        table = Table(title="sibyl-mcp smoke")
        table.add_column("Tool", style="cyan", no_wrap=True)
        table.add_column("Status")
        table.add_column("Detail", style="dim")
        for n, s, d in sorted(rows):
            color = {"ok": "green", "fail": "red", "skip": "yellow"}.get(s, "white")
            table.add_row(n, f"[{color}]{s}[/]", d)
        _c.print(table)
    if any(s == "fail" for _, s, _ in rows):
        raise typer.Exit(code=1)


@mcp_app.command("coverage")
def coverage(
    base_url: str = typer.Option("http://localhost:8271", help="Dashboard base URL"),
) -> None:
    """Diff dashboard endpoints vs. registered MCP tools.

    Prints endpoints that have no first-class tool wrapper. The escape hatch
    (``sibyl_get`` / ``sibyl_post``) covers them functionally — this output is
    a work-list for promoting high-value endpoints to first-class tools.
    """
    import os

    import httpx

    os.environ.setdefault("SIBYL_MCP_BASE_URL", base_url)

    # Fetch the OpenAPI doc directly (don't go through the MCP layer).
    from sibyl.mcp.server import API_KEY, BEARER

    if not BEARER or not API_KEY:
        _c.print("[red]Missing SIBYL_DASHBOARD_TOKEN / SIBYL_DASHBOARD_OPENCLAW_KEY[/]")
        raise typer.Exit(code=2)

    headers = {"Authorization": f"Bearer {BEARER}", "X-API-Key": API_KEY}
    spec = httpx.get(f"{base_url}/openapi.json", headers=headers, timeout=5).json()

    routes: list[tuple[str, str]] = []
    for path, methods in spec.get("paths", {}).items():
        for method in methods:
            if method.lower() in {"get", "post", "put", "delete", "patch"}:
                routes.append((method.upper(), path))

    # Heuristic: the MCP tools follow the convention of wrapping API paths.
    # We can't perfectly map name → path, so we infer wrapped paths from
    # the source: each @mcp.tool calls _get/_post with a literal path. Read
    # the source once and grep.
    import re
    from pathlib import Path as P

    src = P(__file__).resolve().parents[1].joinpath("mcp/server.py").read_text()

    def _normalize(p: str) -> str:
        # Collapse path-template params so f-strings like
        # `f".../{int(action_id)}/resolve"` and OpenAPI templates like
        # `.../{action_id}/resolve` compare equal.
        return re.sub(r"\{[^}]*\}", "{}", p)

    raw_wrapped = re.findall(r'_(?:get|post)\(\s*f?["\']([^"\']+)["\']', src)
    wrapped = {_normalize(p) for p in raw_wrapped if p.startswith("/")}

    table = Table(title=f"MCP coverage · {len(wrapped)} wrapped / {len(routes)} routes")
    table.add_column("Status", no_wrap=True)
    table.add_column("Method", style="cyan", no_wrap=True)
    table.add_column("Path", style="white")
    for method, path in sorted(routes):
        if _normalize(path) in wrapped:
            table.add_row("[green]wrapped[/]", method, path)
        elif path.startswith("/static") or path in {"/", "/health", "/metrics"}:
            continue  # uninteresting
        else:
            table.add_row("[yellow]uncovered[/]", method, path)
    _c.print(table)


if __name__ == "__main__":
    mcp_app()
