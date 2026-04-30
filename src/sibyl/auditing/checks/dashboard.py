"""Phase B — dashboard pane audit.

Three checks per pane in ``configs/dashboard_panes.yml``:

1. **endpoint reachable** — GET returns 200 with the auth headers the
   dashboard middleware expects (Authorization: Bearer + X-API-Key).
2. **field_path resolves non-null** — catches the unbound-reader /
   silent-empty-data class (worklist + festina-details bug 2026-04-30
   where endpoints returned 200 with empty payloads despite populated
   PG tables, because of a NameError swallowed by ``except Exception``).
3. **dependency cross-reference** — read recent pipeline-audit findings
   from the lessons store; if any of the pane's ``feeds_from_surfaces``
   has a non-ok finding in the last 7 days, emit a warn-tier finding so
   the operator knows the pane is likely mis-rendering.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


# ─── Manifest loading ───────────────────────────────────────────────────


def _load_panes_manifest() -> list[dict[str, Any]]:
    """Read ``configs/dashboard_panes.yml`` from the project root.

    Returns ``[]`` when the file is missing or yaml is unavailable —
    audit then surfaces zero pane findings (and the framework's overall
    "ok" count is unaffected).
    """
    try:
        import yaml
    except ImportError:
        return []

    p = Path(os.environ.get("SIBYL_AUDIT_PANES_MANIFEST", "configs/dashboard_panes.yml"))
    if not p.is_file():
        return []
    try:
        data = yaml.safe_load(p.read_text()) or {}
    except Exception:
        return []
    return list(data.get("panes") or [])


# ─── HTTP probe ─────────────────────────────────────────────────────────


def _resolve_path(obj: Any, dotted: str) -> Any:
    """Walk a dotted path through nested dicts/lists. ``"0.model_id"`` =
    ``obj[0]["model_id"]``.

    Returns the resolved value, or :class:`KeyError` if any segment
    can't be navigated. Empty string path returns ``obj`` unchanged.
    """
    if not dotted:
        return obj
    cur = obj
    for seg in dotted.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except (IndexError, ValueError):
                raise KeyError(seg) from None
        elif isinstance(cur, dict):
            if seg not in cur:
                raise KeyError(seg)
            cur = cur[seg]
        else:
            raise KeyError(seg)
    return cur


def _probe_endpoint(
    base_url: str, path: str, headers: dict[str, str], timeout_s: float = 10.0
) -> tuple[int, Any | None, str]:
    """GET ``base_url + path`` with auth headers; return (status, body, error).

    ``body`` is the parsed JSON or None on parse failure. ``error`` is
    a short string for the audit finding's ``actual``.
    """
    try:
        import httpx
    except ImportError:
        return 0, None, "httpx unavailable"

    url = base_url.rstrip("/") + path
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(url, headers=headers)
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"[:200]

    if resp.status_code != 200:
        return resp.status_code, None, f"http {resp.status_code}"

    try:
        return 200, resp.json(), ""
    except Exception:
        # Some endpoints return non-JSON; that's a check failure.
        return 200, None, "response was not JSON"


# ─── Check 1: endpoints reachable ───────────────────────────────────────


def _audit_headers() -> dict[str, str] | None:
    """Build Bearer + X-API-Key headers from the same env the dashboard
    expects. Returns None if either is missing — caller emits a single
    skip finding instead of N per-pane noise."""
    bearer = os.environ.get("SIBYL_DASHBOARD_TOKEN")
    api_key = (
        os.environ.get("SIBYL_DASHBOARD_OPENCLAW_KEY")
        or os.environ.get("SIBYL_DASHBOARD_ADMIN_KEY")
    )
    if not bearer or not api_key:
        return None
    return {
        "Authorization": f"Bearer {bearer}",
        "X-API-Key": api_key,
    }


def _audit_base_url() -> str:
    return os.environ.get("SIBYL_AUDIT_DASHBOARD_BASE_URL", "http://127.0.0.1:8271")


@register_check(
    surface="dashboard/endpoints",
    check_id="all_panes_endpoint_200",
    description=(
        "Every pane in configs/dashboard_panes.yml has its backing "
        "/api/* endpoint reachable + returning HTTP 200. Catches the "
        "case where a route handler raises (NameError, ImportError) "
        "and the perimeter middleware returns 500 silently."
    ),
)
def check_pane_endpoints() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return [
            Finding(
                surface="dashboard/endpoints",
                check_id="all_panes_endpoint_200",
                severity="info",
                ok=True,
                summary="no panes manifest at configs/dashboard_panes.yml",
            )
        ]
    headers = _audit_headers()
    if headers is None:
        return [
            Finding(
                surface="dashboard/endpoints",
                check_id="all_panes_endpoint_200",
                severity="info",
                ok=True,
                summary="auth env (SIBYL_DASHBOARD_TOKEN + key) not set; skipping",
                remediation="run audit on gmk where /etc/sibyl/env is sourced",
            )
        ]

    base = _audit_base_url()
    findings: list[Finding] = []
    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        endpoint = pane.get("endpoint", "")
        if not endpoint:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: no endpoint defined in manifest",
                    remediation="add 'endpoint:' to configs/dashboard_panes.yml entry",
                )
            )
            continue
        status, _body, err = _probe_endpoint(base, endpoint, headers)
        if status == 200:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id} → {endpoint} 200",
                )
            )
        else:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: {endpoint} unreachable",
                    expected="HTTP 200",
                    actual=err or f"http {status}",
                    detail={"pane_id": pane_id, "endpoint": endpoint, "page": pane.get("page")},
                    remediation=(
                        f"check the route handler for {endpoint} in "
                        "src/sibyl/monitoring/{ops_dashboard,portal_routes}.py "
                        "and the journal for sibyl-dashboard.service exceptions"
                    ),
                )
            )
    return findings


# ─── Check 2: field paths resolve ───────────────────────────────────────


@register_check(
    surface="dashboard/field_paths",
    check_id="all_panes_field_resolves",
    description=(
        "Every pane's declared field_path resolves to a non-null value "
        "in the endpoint response. Catches the worklist+festina-details "
        "class (2026-04-30) where the API returned 200 with an empty "
        "object because of an unbound 'reader' NameError swallowed by "
        "bare 'except Exception' — endpoints looked healthy at the HTTP "
        "level but had no data the UI could render."
    ),
)
def check_pane_field_paths() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return []
    headers = _audit_headers()
    if headers is None:
        return []  # info finding from sibling check covers the skip rationale.

    base = _audit_base_url()
    findings: list[Finding] = []
    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        endpoint = pane.get("endpoint", "")
        field_path = str(pane.get("field_path") or "")
        if not endpoint:
            continue  # endpoint check already flagged this pane.

        status, body, err = _probe_endpoint(base, endpoint, headers)
        if status != 200:
            continue  # endpoint check already flagged this pane.

        if body is None:
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: endpoint returned non-JSON body",
                    expected="JSON",
                    actual=err or "(no body)",
                )
            )
            continue

        try:
            value = _resolve_path(body, field_path)
        except KeyError as missing:
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: field_path {field_path!r} unresolvable",
                    expected=f"path {field_path}",
                    actual=f"missing segment: {missing}",
                    detail={"endpoint": endpoint, "body_keys": list(body.keys()) if isinstance(body, dict) else "non-dict"},
                    remediation=(
                        "either the API response shape changed (update "
                        "configs/dashboard_panes.yml) OR the handler is "
                        "returning empty/wrong data (debug the reader)"
                    ),
                )
            )
            continue

        # The "non-null" assertion: explicit None and empty containers
        # are both non-rendering states for typical UI panes (table with
        # 0 rows, empty list of items). Empty list is questionable but
        # we err on the side of warning — operator can mark expected
        # empty panes by setting field_path to a literal value field.
        is_null = value is None
        is_empty = isinstance(value, (list, dict, str)) and len(value) == 0
        if is_null:
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: field_path {field_path!r} resolved to None",
                    expected="non-null value",
                    actual="None",
                    detail={"endpoint": endpoint},
                    remediation=(
                        "investigate the handler — likely silent exception. "
                        "Pattern: NameError caught by bare except Exception "
                        "(see commit f4c6e8fa for the worklist/festina fix)"
                    ),
                )
            )
        elif is_empty:
            # Note: empty is INFO not WARN, since legitimately empty is
            # common (no pending recs, no fresh anomalies, etc.).
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: {field_path} resolves to empty (legitimately?)",
                    detail={"value_type": type(value).__name__},
                )
            )
        else:
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: {field_path} resolves OK",
                )
            )
    return findings


# ─── Check 3: dependency cross-reference ────────────────────────────────


def _recent_bad_surfaces(days: int = 7) -> set[str]:
    """Read recent pipeline-audit finding lessons; return surfaces that
    failed.

    Returns ``set()`` if LessonsStore is unavailable — the dependency
    check then degrades to "no cross-reference data, all panes assumed
    independent" rather than blocking.
    """
    try:
        from sibyl.learning.lessons import LessonsStore
    except Exception:
        return set()
    try:
        store = LessonsStore()
        rows = store.list_recent(
            sources=["auto:pipeline_audit"], days=days, limit=500
        )
    except Exception:
        return set()

    bad: set[str] = set()
    for r in rows:
        d = r.detail or {}
        if d.get("kind_namespace") != "audit:finding":
            continue
        if d.get("ok"):
            continue
        surface = d.get("surface")
        if surface:
            bad.add(surface)
    return bad


@register_check(
    surface="dashboard/depends_on_broken_surface",
    check_id="no_pane_depends_on_recent_warn",
    description=(
        "For each pane: if any feeds_from_surface has a recent (last 7d) "
        "warn/block_deploy finding from the pipeline audit, the pane is "
        "probably mis-rendering. This is the connective tissue between "
        "Phase A (pipeline audit) and Phase B (dashboard audit)."
    ),
)
def check_pane_dependencies() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return []
    bad = _recent_bad_surfaces(days=7)
    if not bad:
        return [
            Finding(
                surface="dashboard/depends_on_broken_surface",
                check_id="no_pane_depends_on_recent_warn",
                severity="info",
                ok=True,
                summary="no recent pipeline-audit failures; all panes assumed clean",
            )
        ]

    findings: list[Finding] = []
    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        deps = set(pane.get("feeds_from_surfaces") or [])
        intersect = deps & bad
        if intersect:
            findings.append(
                Finding(
                    surface="dashboard/depends_on_broken_surface",
                    check_id=f"no_pane_depends_on_recent_warn.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: depends on broken surface(s) {sorted(intersect)}",
                    expected="all feeds_from_surfaces have ok findings",
                    actual=", ".join(sorted(intersect)),
                    detail={"pane": pane, "broken_surfaces": sorted(intersect)},
                    remediation=(
                        "fix the underlying pipeline-audit finding(s); the "
                        "pane's data quality hangs off them"
                    ),
                )
            )
    return findings
