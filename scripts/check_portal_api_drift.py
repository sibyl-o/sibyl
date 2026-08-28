#!/usr/bin/env python3
"""Compare the declared portal OpenAPI spec against the live FastAPI app.

Two modes:
  * ``--app-url http://127.0.0.1:8271``  — fetch /openapi.json from a running
    instance (requires the dashboard to be up; pass ``--token`` if bearer
    middleware is enabled, or ``--api-key`` if RBAC is enabled).
  * ``--from-import sibyl.monitoring.ops_dashboard`` — import the FastAPI
    factory and call ``app.openapi()`` in-process. Faster and works in CI
    where no dashboard is running.

Diff classification:
  * ADDED   — endpoint exists in actual but not in declared (warn)
  * REMOVED — endpoint exists in declared but not in actual (fail)
  * CHANGED — same path+method present in both but params/methods differ
              (warn unless ``--strict-changed`` is set, in which case fail)

Exit codes:
  0  — no drift (or only ADDED warnings without --strict-added)
  1  — drift detected (REMOVED / CHANGED-with-strict / ADDED-with-strict)

Suitable for pre-commit + CI. Prints a human-readable diff in
``file:endpoint`` format so editors can jump straight to the route.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

# YAML is the spec's source of truth — pull it from the standard project deps.
try:
    import yaml
except ImportError:  # pragma: no cover - install hint
    print(
        "ERROR: pyyaml not installed. Run `uv sync --extra dev` (PyYAML is in dev extras).",
        file=sys.stderr,
    )
    sys.exit(2)


# ---------------------------------------------------------------------------
# Spec loaders
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
DECLARED_SPEC_PATH = REPO_ROOT / "docs" / "api" / "portal_openapi.yaml"


def load_declared_spec(path: Path = DECLARED_SPEC_PATH) -> dict[str, Any]:
    """Load the YAML spec checked into the repo."""
    if not path.is_file():
        raise SystemExit(f"declared spec not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_actual_from_url(url: str, *, token: str | None, api_key: str | None) -> dict[str, Any]:
    """Fetch /openapi.json from a running FastAPI instance."""
    import urllib.error
    import urllib.request

    full_url = url.rstrip("/") + "/openapi.json"
    req = urllib.request.Request(full_url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if api_key:
        req.add_header("X-API-Key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"HTTP {exc.code} fetching {full_url}: "
            f"{exc.reason}. Pass --token / --api-key if dashboard auth is on."
        ) from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"failed to reach {full_url}: {exc.reason}") from exc
    return json.loads(payload)


def load_actual_from_import(module_path: str, factory: str = "create_app") -> dict[str, Any]:
    """Import the FastAPI app factory and dump its openapi schema in-process."""
    # Auth-disabled mode keeps require_role() depnds happy at import time —
    # we never actually serve a request, just need app.openapi().
    os.environ.setdefault("SIBYL_AUTH_DISABLED", "1")
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        mod = importlib.import_module(module_path)
    except ImportError as exc:
        raise SystemExit(f"failed to import {module_path}: {exc}") from exc
    fn = getattr(mod, factory, None)
    if fn is None:
        raise SystemExit(f"{module_path} has no {factory}()")
    app = fn()
    schema: dict[str, Any] = app.openapi()
    return schema


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

# Routes in the live spec that the declared spec deliberately omits because
# they're auth-exempt static-asset surfaces or 3rd-party-mounted (Grafana
# proxy uses include_in_schema=False so it's already absent from /openapi.json).
# Add canonical-form route ids here ("METHOD /path") to silence false drift.
DECLARED_OMISSIONS: set[str] = {
    # FastAPI's automatic /docs+/redoc+/openapi.json — disabled-but-present
    "GET /openapi.json",
    "GET /docs",
    "GET /docs/oauth2-redirect",
    "GET /redoc",
}


def collect_endpoints(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Flatten {path: {method: op}} into {METHOD path: op-summary}.

    Returns a small dict per endpoint so the diff can compare structure
    (params, request body presence) without choking on Pydantic-generated
    $ref noise.
    """
    out: dict[str, dict[str, Any]] = {}
    paths = spec.get("paths", {}) or {}
    for path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if method.lower() not in {
                "get",
                "post",
                "put",
                "delete",
                "patch",
                "options",
                "head",
            }:
                continue
            if not isinstance(op, dict):
                continue
            # Skip WebSocket pseudo-routes that are declared in the YAML
            # for documentation but won't appear in FastAPI's openapi.json
            # (FastAPI doesn't expose WS routes through OpenAPI).
            if op.get("x-sibyl-protocol") == "websocket":
                continue
            key = f"{method.upper()} {path}"
            out[key] = {
                "tags": sorted(op.get("tags") or []),
                "param_names": sorted(
                    p.get("name", "") for p in (op.get("parameters") or []) if isinstance(p, dict)
                ),
                "has_request_body": bool(op.get("requestBody")),
                "response_codes": sorted((op.get("responses") or {}).keys()),
            }
    return out


def diff_endpoints(
    declared: dict[str, dict[str, Any]],
    actual: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], list[tuple[str, list[str]]]]:
    """Compute (added, removed, changed-with-reasons)."""
    declared_keys = set(declared.keys())
    actual_keys = set(actual.keys()) - DECLARED_OMISSIONS

    added = sorted(actual_keys - declared_keys)
    removed = sorted(declared_keys - actual_keys)

    changed: list[tuple[str, list[str]]] = []
    for key in sorted(declared_keys & actual_keys):
        d = declared[key]
        a = actual[key]
        diffs: list[str] = []
        # Param-name set is the most stable comparison; types/names of params
        # change in ways that matter, but adding the body schema's $ref name
        # to the comparison is too noisy.
        if d["param_names"] != a["param_names"]:
            only_decl = sorted(set(d["param_names"]) - set(a["param_names"]))
            only_act = sorted(set(a["param_names"]) - set(d["param_names"]))
            if only_decl:
                diffs.append(f"declared-only params: {only_decl}")
            if only_act:
                diffs.append(f"actual-only params: {only_act}")
        if d["has_request_body"] != a["has_request_body"]:
            diffs.append(
                f"requestBody: declared={d['has_request_body']} actual={a['has_request_body']}"
            )
        if diffs:
            changed.append((key, diffs))
    return added, removed, changed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_section(title: str, items: list[Any], symbol: str) -> None:
    if not items:
        return
    print(f"\n{symbol} {title} ({len(items)})")
    print("-" * 72)
    for item in items:
        if isinstance(item, tuple):
            key, reasons = item
            print(f"  {key}")
            for r in reasons:
                print(f"      · {r}")
        else:
            print(f"  {item}")


def _route_to_file_hint(route: str) -> str:
    """Approximate the source file for a route — for editor jump-to."""
    # Crude but useful: every /api/portal/* lives in portal_routes.py;
    # everything else (/api/*) in ops_dashboard.py. WS in portal_routes.
    method, _, path = route.partition(" ")
    if (
        path.startswith("/api/portal")
        or path.startswith("/portal/widget")
        or path.startswith("/pages")
        or path.startswith("/ws/")
    ):
        return "src/sibyl/monitoring/portal_routes.py"
    return "src/sibyl/monitoring/ops_dashboard.py"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--app-url",
        help="Fetch /openapi.json from a live URL (e.g. http://127.0.0.1:8271).",
    )
    src.add_argument(
        "--from-import",
        help="Python module path of the FastAPI factory (e.g. sibyl.monitoring.ops_dashboard).",
    )
    p.add_argument(
        "--factory",
        default="create_app",
        help="Factory function name on the imported module (default: create_app).",
    )
    p.add_argument("--token", help="Bearer token for live mode (SIBYL_DASHBOARD_TOKEN).")
    p.add_argument("--api-key", help="X-API-Key value for live mode.")
    p.add_argument(
        "--declared",
        type=Path,
        default=DECLARED_SPEC_PATH,
        help="Path to declared OpenAPI yaml.",
    )
    p.add_argument(
        "--strict-added",
        action="store_true",
        help="Treat ADDED endpoints (live but not declared) as a failure.",
    )
    p.add_argument(
        "--strict-changed",
        action="store_true",
        help="Treat CHANGED endpoints as a failure (default: warn).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON diff instead of a human report.",
    )
    args = p.parse_args(argv)

    declared_spec = load_declared_spec(args.declared)
    if args.app_url:
        actual_spec = load_actual_from_url(args.app_url, token=args.token, api_key=args.api_key)
    else:
        actual_spec = load_actual_from_import(args.from_import, factory=args.factory)

    declared_eps = collect_endpoints(declared_spec)
    actual_eps = collect_endpoints(actual_spec)

    added, removed, changed = diff_endpoints(declared_eps, actual_eps)

    if args.json:
        print(
            json.dumps(
                {
                    "added": added,
                    "removed": removed,
                    "changed": [{"route": k, "reasons": rs} for k, rs in changed],
                    "n_declared": len(declared_eps),
                    "n_actual": len(actual_eps),
                },
                indent=2,
            )
        )
    else:
        print(f"declared endpoints: {len(declared_eps)}")
        print(f"actual endpoints:   {len(actual_eps)}")
        if not (added or removed or changed):
            print("\nOK: no drift between declared spec and live FastAPI app.")
        else:
            _print_section(
                "ADDED (live but missing from declared spec)",
                [f"{a}    [{_route_to_file_hint(a)}]" for a in added],
                symbol="+",
            )
            _print_section(
                "REMOVED (declared but missing from live app)",
                [f"{r}    [{_route_to_file_hint(r)}]" for r in removed],
                symbol="-",
            )
            _print_section(
                "CHANGED (signature drift)",
                [(f"{k}    [{_route_to_file_hint(k)}]", reasons) for k, reasons in changed],
                symbol="~",
            )

    # Exit code policy — REMOVED is always a failure (we promise an endpoint
    # that no longer exists). ADDED + CHANGED are warnings unless flags flip
    # them to failures.
    fail = bool(removed)
    if args.strict_added and added:
        fail = True
    if args.strict_changed and changed:
        fail = True
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
