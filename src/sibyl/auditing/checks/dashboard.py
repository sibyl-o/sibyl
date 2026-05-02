"""Phase B — dashboard pane audit.

Seven checks per pane in ``configs/dashboard_panes.yml``:

1. **endpoint reachable** — GET returns 200 with the auth headers the
   dashboard middleware expects (Authorization: Bearer + X-API-Key).
   Hardened: also flags slow responses (>2s) and non-JSON Content-Type
   (catches the "200 OK but body is an HTML error page" class).
2. **field_path resolves non-null** — catches the unbound-reader /
   silent-empty-data class (worklist + festina-details bug 2026-04-30
   where endpoints returned 200 with empty payloads despite populated
   PG tables, because of a NameError swallowed by ``except Exception``).
   Hardened: per-pane ``min_count`` opt-in catches list-typed responses
   that are silently empty when they shouldn't be (declarative rather
   than heuristic — operator marks which panes legitimately empty).
3. **dependency cross-reference** — read recent pipeline-audit findings
   from the lessons store; if any of the pane's ``feeds_from_surfaces``
   has a non-ok finding in the last 7 days, emit a finding so the
   operator knows the pane is likely mis-rendering. Hardened: severity
   passes through (block_deploy upstream → block_deploy downstream).
4. **schema drift** — for each pane, capture a fingerprint (top-level
   keys + field_path resolved type) on first run; on subsequent runs,
   warn on any change. Catches silent API contract changes — the
   non-failing kind that changes ``items`` from list-of-objects to
   ``{data: [...]}`` and the dashboard renders empty.
5. **freshness** — opt-in via ``timestamp_field`` + ``max_age_s`` in
   the manifest. Parse the timestamp from the response (ISO string or
   epoch seconds), warn if the data is older than the threshold.
   Catches Allocation: 19d / Fear-Greed: 13d / audit-trail-2d-stale.
6. **dashboard consistency** — cross-pane assertion: header HALTS
   count must match the worklist halt-row count. Catches the
   2026-04-30 case where /api/status reported HALTS=0 but the
   worklist showed 3 halts.
7. **metrics non-zero** — opt-in via ``expect_nonzero`` list in the
   manifest. Each named field must resolve to a non-zero numeric.
   Catches the "PnL 7d all $0.00" / "VaR-95 = $0.00" class where the
   pipeline runs but emits zeros.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


# ─── Thresholds (defaults; overridable via configs/audit.yml) ────────────

_DEFAULT_RESPONSE_MAX_MS = 2000
_DEFAULT_RESPONSE_WARN_MS = 500
_SCHEMA_SNAPSHOT_PATH = Path("data/dashboard_pane_schemas.json")


def _load_audit_config() -> dict[str, Any]:
    """Read configs/audit.yml dashboard section. Returns {} on miss."""
    try:
        import yaml
    except ImportError:
        return {}
    p = Path(os.environ.get("SIBYL_AUDIT_CONFIG", "configs/audit.yml"))
    if not p.is_file():
        return {}
    try:
        data = yaml.safe_load(p.read_text()) or {}
    except Exception:
        return {}
    return dict(data.get("dashboard") or {})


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
) -> tuple[int, Any | None, str, int, str]:
    """GET ``base_url + path`` with auth headers.

    Returns (status, body, error, elapsed_ms, content_type).

    ``body`` is the parsed JSON or None on parse failure. ``error`` is
    a short string for the audit finding's ``actual``. ``elapsed_ms``
    is the wall-clock request time. ``content_type`` is the response
    MIME type (used to catch HTML-error-page-on-200).
    """
    import time

    try:
        import httpx
    except ImportError:
        return 0, None, "httpx unavailable", 0, ""

    url = base_url.rstrip("/") + path
    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(url, headers=headers)
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return 0, None, f"{type(exc).__name__}: {exc}"[:200], elapsed_ms, ""

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    content_type = resp.headers.get("content-type", "").split(";")[0].strip()

    if resp.status_code != 200:
        return resp.status_code, None, f"http {resp.status_code}", elapsed_ms, content_type

    try:
        return 200, resp.json(), "", elapsed_ms, content_type
    except Exception:
        # Some endpoints return non-JSON; that's a check failure.
        return 200, None, "response was not JSON", elapsed_ms, content_type


# ─── Check 1: endpoints reachable ───────────────────────────────────────


def _audit_headers() -> dict[str, str] | None:
    """Build Bearer + X-API-Key headers from the same env the dashboard
    expects. Returns None if either is missing — caller emits a single
    skip finding instead of N per-pane noise."""
    bearer = os.environ.get("SIBYL_DASHBOARD_TOKEN")
    api_key = os.environ.get("SIBYL_DASHBOARD_OPENCLAW_KEY") or os.environ.get(
        "SIBYL_DASHBOARD_ADMIN_KEY"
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
    cfg = _load_audit_config()
    max_ms = int(cfg.get("response_max_ms", _DEFAULT_RESPONSE_MAX_MS))
    warn_ms = int(cfg.get("response_warn_ms", _DEFAULT_RESPONSE_WARN_MS))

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
        status, _body, err, elapsed_ms, content_type = _probe_endpoint(base, endpoint, headers)

        if status != 200:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: {endpoint} unreachable ({elapsed_ms}ms)",
                    expected="HTTP 200",
                    actual=err or f"http {status}",
                    detail={
                        "pane_id": pane_id,
                        "endpoint": endpoint,
                        "page": pane.get("page"),
                        "elapsed_ms": elapsed_ms,
                    },
                    remediation=(
                        f"check the route handler for {endpoint} in "
                        "src/sibyl/monitoring/{ops_dashboard,portal_routes}.py "
                        "and the journal for sibyl-dashboard.service exceptions"
                    ),
                )
            )
            continue

        # 200 but content-type isn't JSON → likely an HTML error page
        # rendered with a 200 wrapper, or a misconfigured route returning
        # text/plain. Either way: not what the pane expects.
        if content_type and "json" not in content_type and "javascript" not in content_type:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: {endpoint} 200 but Content-Type={content_type}",
                    expected="application/json",
                    actual=content_type,
                    detail={"pane_id": pane_id, "endpoint": endpoint, "elapsed_ms": elapsed_ms},
                    remediation=(
                        "200 with non-JSON body usually means an exception "
                        "handler caught the error and rendered an HTML page. "
                        "Check the journal for stack traces."
                    ),
                )
            )
            continue

        # 200 + JSON-ish but slow enough to feel broken to the operator.
        if elapsed_ms >= max_ms:
            findings.append(
                Finding(
                    surface="dashboard/endpoints",
                    check_id=f"all_panes_endpoint_200.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: {endpoint} 200 but slow ({elapsed_ms}ms ≥ {max_ms}ms)",
                    expected=f"<{max_ms}ms",
                    actual=f"{elapsed_ms}ms",
                    detail={"pane_id": pane_id, "endpoint": endpoint, "elapsed_ms": elapsed_ms},
                    remediation=(
                        "either the handler is doing too much synchronously, "
                        "or PG / DuckDB queries need indexing. profile first."
                    ),
                )
            )
            continue

        # 200 + JSON + fast → ok. Note elapsed in summary so operator
        # gets a quick latency sniff even on healthy panes.
        findings.append(
            Finding(
                surface="dashboard/endpoints",
                check_id=f"all_panes_endpoint_200.{pane_id}",
                severity="info",
                ok=True,
                summary=f"{pane_id} → {endpoint} 200 ({elapsed_ms}ms)",
                detail={"elapsed_ms": elapsed_ms, "slow_threshold_ms": warn_ms},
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
        min_count = int(pane.get("min_count") or 0)
        if not endpoint:
            continue  # endpoint check already flagged this pane.

        status, body, err, _elapsed, _ct = _probe_endpoint(base, endpoint, headers)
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
                    detail={
                        "endpoint": endpoint,
                        "body_keys": list(body.keys()) if isinstance(body, dict) else "non-dict",
                    },
                    remediation=(
                        "either the API response shape changed (update "
                        "configs/dashboard_panes.yml) OR the handler is "
                        "returning empty/wrong data (debug the reader)"
                    ),
                )
            )
            continue

        # The "non-null" assertion: explicit None is always a finding.
        # Empty containers depend on whether the manifest declares a
        # min_count for the pane (the silent-empty-data class).
        if value is None:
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
            continue

        # min_count check only applies to sized values (list/dict/str).
        actual_count = len(value) if isinstance(value, (list, dict, str)) else None
        if min_count > 0 and actual_count is not None and actual_count < min_count:
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"{pane_id}: {field_path} has {actual_count} items, expected ≥{min_count}"
                    ),
                    expected=f"≥{min_count}",
                    actual=str(actual_count),
                    detail={
                        "endpoint": endpoint,
                        "min_count": min_count,
                        "value_type": type(value).__name__,
                    },
                    remediation=(
                        "the manifest declares this pane should never be "
                        "empty. Likely causes: (1) handler returning [] from "
                        "a swallowed exception, (2) data source dried up, "
                        "(3) min_count needs adjusting in dashboard_panes.yml"
                    ),
                )
            )
            continue

        if actual_count == 0:
            # Empty but no min_count declared → legitimately may be empty.
            findings.append(
                Finding(
                    surface="dashboard/field_paths",
                    check_id=f"all_panes_field_resolves.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: {field_path} empty (no min_count declared)",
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
                    summary=f"{pane_id}: {field_path} resolves OK"
                    + (f" ({actual_count} items)" if actual_count is not None else ""),
                )
            )
    return findings


# ─── Check 3: dependency cross-reference ────────────────────────────────


_SEVERITY_RANK = {"info": 0, "warn": 1, "block_deploy": 2}


def _recent_bad_surfaces(days: int = 7) -> dict[str, str]:
    """Read recent pipeline-audit finding lessons; return surface→worst_severity.

    Returns ``{}`` if LessonsStore is unavailable — the dependency
    check then degrades to "no cross-reference data, all panes assumed
    independent" rather than blocking.

    Severity passthrough: a single block_deploy upstream finding wins
    over multiple warns on the same surface. Caller uses this to set
    the downstream pane finding's severity, preserving urgency across
    audit phases.
    """
    try:
        from sibyl.learning.lessons import LessonsStore
    except Exception:
        return {}
    try:
        store = LessonsStore()
        rows = store.list_recent(sources=["auto:pipeline_audit"], days=days, limit=500)
    except Exception:
        return {}

    worst: dict[str, str] = {}
    for r in rows:
        d = r.detail or {}
        if d.get("kind_namespace") != "audit:finding":
            continue
        if d.get("ok"):
            continue
        surface = d.get("surface")
        sev = d.get("severity") or "warn"
        if not surface:
            continue
        cur = worst.get(surface)
        if cur is None or _SEVERITY_RANK.get(sev, 0) > _SEVERITY_RANK.get(cur, 0):
            worst[surface] = sev
    return worst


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
    bad_map = _recent_bad_surfaces(days=7)
    if not bad_map:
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
        intersect = deps & set(bad_map.keys())
        if not intersect:
            continue

        # Severity passthrough: take the worst upstream severity across
        # all broken surfaces this pane depends on. Preserves urgency.
        worst_sev = "info"
        for s in intersect:
            up_sev = bad_map.get(s, "warn")
            if _SEVERITY_RANK.get(up_sev, 0) > _SEVERITY_RANK.get(worst_sev, 0):
                worst_sev = up_sev

        findings.append(
            Finding(
                surface="dashboard/depends_on_broken_surface",
                check_id=f"no_pane_depends_on_recent_warn.{pane_id}",
                severity=worst_sev,  # type: ignore[arg-type]  # narrowed at runtime
                ok=False,
                summary=(
                    f"{pane_id}: depends on broken surface(s) {sorted(intersect)} "
                    f"[worst upstream severity: {worst_sev}]"
                ),
                expected="all feeds_from_surfaces have ok findings",
                actual=", ".join(f"{s}={bad_map[s]}" for s in sorted(intersect)),
                detail={
                    "pane": pane,
                    "broken_surfaces": sorted(intersect),
                    "upstream_severities": {s: bad_map[s] for s in intersect},
                },
                remediation=(
                    "fix the underlying pipeline-audit finding(s); the "
                    "pane's data quality hangs off them"
                ),
            )
        )
    return findings


# ─── Check 4: schema drift ──────────────────────────────────────────────


def _capture_schema(body: Any, field_path: str) -> dict[str, str]:
    """Compact fingerprint of a response shape for drift detection.

    Captures: top-level keys (sorted, hashed) + the resolved type at
    field_path. Stable across data changes (different items, different
    counts) but breaks on shape changes (renamed key, type mutation).
    """
    if isinstance(body, dict):
        keys_str = ",".join(sorted(body.keys()))
        top_keys_hash = hashlib.sha1(keys_str.encode()).hexdigest()[:12]
        top_shape = f"dict<{len(body)}>"
    elif isinstance(body, list):
        top_keys_hash = "list"
        top_shape = f"list<{len(body)}>"
    else:
        top_keys_hash = type(body).__name__
        top_shape = type(body).__name__

    field_type = "absent"
    try:
        v = _resolve_path(body, field_path)
        field_type = "null" if v is None else type(v).__name__
    except KeyError:
        field_type = "missing_segment"

    return {"top_keys_hash": top_keys_hash, "top_shape": top_shape, "field_type": field_type}


def _load_schema_snapshot() -> dict[str, dict[str, str]]:
    p = Path(os.environ.get("SIBYL_AUDIT_SCHEMA_SNAPSHOT", str(_SCHEMA_SNAPSHOT_PATH)))
    if not p.is_file():
        return {}
    try:
        loaded = json.loads(p.read_text())
    except Exception:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_schema_snapshot(snapshot: dict[str, dict[str, str]]) -> None:
    p = Path(os.environ.get("SIBYL_AUDIT_SCHEMA_SNAPSHOT", str(_SCHEMA_SNAPSHOT_PATH)))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(snapshot, indent=2, sort_keys=True))
    tmp.replace(p)


@register_check(
    surface="dashboard/schema_drift",
    check_id="all_panes_schema_stable",
    description=(
        "Each pane's response shape (top-level key fingerprint + "
        "field_path resolved type) is captured on first run and "
        "compared on subsequent runs. Catches silent API contract "
        "changes — the kind that flips ``items`` from list-of-objects "
        "to ``{data: [...]}`` and the dashboard renders empty without "
        "raising. Operator deletes data/dashboard_pane_schemas.json "
        "to re-baseline after intentional changes."
    ),
)
def check_pane_schema_drift() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return []
    headers = _audit_headers()
    if headers is None:
        return []

    base = _audit_base_url()
    snapshot = _load_schema_snapshot()
    new_snapshot: dict[str, dict[str, str]] = {}
    findings: list[Finding] = []
    bootstrap = not snapshot

    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        endpoint = pane.get("endpoint", "")
        field_path = str(pane.get("field_path") or "")
        if not endpoint:
            continue

        status, body, _err, _elapsed, _ct = _probe_endpoint(base, endpoint, headers)
        if status != 200 or body is None:
            continue  # endpoint check covers this case

        fingerprint = _capture_schema(body, field_path)
        new_snapshot[pane_id] = fingerprint

        prior = snapshot.get(pane_id)
        if prior is None:
            findings.append(
                Finding(
                    surface="dashboard/schema_drift",
                    check_id=f"all_panes_schema_stable.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=(
                        f"{pane_id}: snapshot bootstrapped"
                        if bootstrap
                        else f"{pane_id}: new pane, snapshot captured"
                    ),
                    detail=fingerprint,
                )
            )
            continue

        if prior == fingerprint:
            findings.append(
                Finding(
                    surface="dashboard/schema_drift",
                    check_id=f"all_panes_schema_stable.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: schema stable",
                )
            )
        else:
            diffs = {
                k: f"{prior.get(k)!r} → {fingerprint.get(k)!r}"
                for k in set(prior) | set(fingerprint)
                if prior.get(k) != fingerprint.get(k)
            }
            findings.append(
                Finding(
                    surface="dashboard/schema_drift",
                    check_id=f"all_panes_schema_stable.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: response shape changed",
                    expected=str(prior),
                    actual=str(fingerprint),
                    detail={"endpoint": endpoint, "diffs": diffs},
                    remediation=(
                        "either an intentional API change (delete "
                        "data/dashboard_pane_schemas.json to re-baseline) "
                        "or a regression in the route handler"
                    ),
                )
            )

    # Save snapshot if bootstrapping (so subsequent runs have a baseline).
    # Don't save on drift — that would mask the drift on the next run.
    if bootstrap and new_snapshot:
        try:
            _save_schema_snapshot(new_snapshot)
        except Exception as exc:
            logger.warning("schema snapshot save failed: %s", exc)

    return findings


# ─── Check 5: pane freshness ────────────────────────────────────────────


def _parse_timestamp(value: Any) -> float | None:
    """Best-effort timestamp parse. Returns epoch seconds or None.

    Accepts: epoch seconds (int/float), ISO 8601 string, or anything
    datetime.fromisoformat groks. None / empty / unparseable → None.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Heuristic: > 10^11 likely milliseconds (post-2001 in ms).
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str):
        from datetime import datetime

        s = value.strip()
        # Accept trailing Z (UTC) by replacing with +00:00.
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(s).timestamp()
        except (ValueError, TypeError):
            return None
    return None


@register_check(
    surface="dashboard/freshness",
    check_id="all_panes_fresh",
    description=(
        "For each pane that declares timestamp_field + max_age_s in the "
        "manifest, the resolved timestamp must be more recent than the "
        "declared max age. Catches the 'Allocation: 19d / VIX: 13d / "
        "audit-log-2d-stale' class where data renders fine but is old."
    ),
)
def check_pane_freshness() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return []
    headers = _audit_headers()
    if headers is None:
        return []

    base = _audit_base_url()
    findings: list[Finding] = []
    import time

    now = time.time()
    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        endpoint = pane.get("endpoint", "")
        timestamp_field = pane.get("timestamp_field")
        max_age_s = pane.get("max_age_s")
        if not endpoint or not timestamp_field or max_age_s is None:
            continue  # opt-in; silent skip when not configured.

        status, body, _err, _elapsed, _ct = _probe_endpoint(base, endpoint, headers)
        if status != 200 or body is None:
            continue  # endpoint check covers this case

        try:
            raw = _resolve_path(body, str(timestamp_field))
        except KeyError as missing:
            findings.append(
                Finding(
                    surface="dashboard/freshness",
                    check_id=f"all_panes_fresh.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"{pane_id}: timestamp_field {timestamp_field!r} unresolvable in response"
                    ),
                    expected=f"path {timestamp_field}",
                    actual=f"missing segment: {missing}",
                    detail={"endpoint": endpoint},
                )
            )
            continue

        ts = _parse_timestamp(raw)
        if ts is None:
            findings.append(
                Finding(
                    surface="dashboard/freshness",
                    check_id=f"all_panes_fresh.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=(f"{pane_id}: timestamp at {timestamp_field!r} is unparseable"),
                    expected="ISO 8601 string or epoch seconds",
                    actual=str(raw)[:80],
                    detail={"endpoint": endpoint},
                )
            )
            continue

        age_s = now - ts
        if age_s > float(max_age_s):
            findings.append(
                Finding(
                    surface="dashboard/freshness",
                    check_id=f"all_panes_fresh.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=(f"{pane_id}: data is {int(age_s)}s old (threshold {int(max_age_s)}s)"),
                    expected=f"≤{int(max_age_s)}s old",
                    actual=f"{int(age_s)}s",
                    detail={
                        "endpoint": endpoint,
                        "timestamp_field": timestamp_field,
                        "data_ts": ts,
                        "now": now,
                        "max_age_s": max_age_s,
                    },
                    remediation=(
                        "the pane is rendering stale data. check the "
                        "ingestion job that populates this source — likely "
                        "a fetcher that's failing silently or rate-limited"
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="dashboard/freshness",
                    check_id=f"all_panes_fresh.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: fresh ({int(age_s)}s old)",
                )
            )
    return findings


# ─── Check 6: dashboard cross-pane consistency ──────────────────────────


@register_check(
    surface="dashboard/consistency",
    check_id="header_halts_match_worklist",
    description=(
        "The HALTS count shown in the dashboard header (/api/status) "
        "must match the count of halt entries in the worklist "
        "(/api/portal/worklist). The 2026-04-30 case showed HALTS=0 "
        "but the worklist listed Economics/Crypto/NHL halted — "
        "operator was looking at a lying header."
    ),
)
def check_dashboard_header_halts_consistency() -> list[Finding]:
    headers = _audit_headers()
    if headers is None:
        return [
            Finding(
                surface="dashboard/consistency",
                check_id="header_halts_match_worklist",
                severity="info",
                ok=True,
                summary="auth env not set; skipping",
            )
        ]

    base = _audit_base_url()

    status_code, status_body, status_err, _e, _ct = _probe_endpoint(base, "/api/status", headers)
    if status_code != 200 or not isinstance(status_body, dict):
        return [
            Finding(
                surface="dashboard/consistency",
                check_id="header_halts_match_worklist",
                severity="warn",
                ok=False,
                summary="/api/status unreachable; cannot check halts consistency",
                actual=status_err or f"http {status_code}",
            )
        ]

    worklist_code, worklist_body, worklist_err, _e2, _ct2 = _probe_endpoint(
        base, "/api/portal/worklist", headers
    )
    if worklist_code != 200 or not isinstance(worklist_body, dict):
        return [
            Finding(
                surface="dashboard/consistency",
                check_id="header_halts_match_worklist",
                severity="warn",
                ok=False,
                summary="/api/portal/worklist unreachable; cannot check halts consistency",
                actual=worklist_err or f"http {worklist_code}",
            )
        ]

    header_halts = status_body.get("halts")
    if header_halts is None:
        header_halts = status_body.get("halts_count", 0)

    items = worklist_body.get("items") or []
    halt_items = [
        x
        for x in items
        if isinstance(x, dict)
        and (x.get("kind") == "halt" or "halt" in str(x.get("title", "")).lower())
    ]
    worklist_halts = len(halt_items)

    if int(header_halts or 0) == worklist_halts:
        return [
            Finding(
                surface="dashboard/consistency",
                check_id="header_halts_match_worklist",
                severity="info",
                ok=True,
                summary=f"halts consistent: header={header_halts}, worklist={worklist_halts}",
            )
        ]

    return [
        Finding(
            surface="dashboard/consistency",
            check_id="header_halts_match_worklist",
            severity="block_deploy",
            ok=False,
            summary=(
                f"halts header/worklist drift: header={header_halts}, worklist={worklist_halts}"
            ),
            expected="header halts count == worklist halt-row count",
            actual=f"header={header_halts}, worklist={worklist_halts}",
            detail={
                "header_halts": header_halts,
                "worklist_halt_titles": [x.get("title") for x in halt_items][:10],
            },
            remediation=(
                "two code paths are reading halt state from different sources. "
                "Find the canonical source (likely chat_actions table OR "
                "kill_switch state) and route both /api/status and "
                "/api/portal/worklist through it."
            ),
        )
    ]


# ─── Check 7: per-pane non-zero metric assertions ───────────────────────


def _is_zeroish(value: Any) -> bool:
    """Treat None, 0, 0.0, '', '0', and '0.00' as zero."""
    if value is None:
        return True
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        s = value.strip().lstrip("+-$").replace(",", "")
        if s in ("", "0", "0.0", "0.00"):
            return True
        try:
            return float(s) == 0
        except ValueError:
            return False
    return False


@register_check(
    surface="dashboard/metrics",
    check_id="all_panes_metrics_nonzero",
    description=(
        "For each pane that declares ``expect_nonzero`` in the manifest, "
        "every named field must resolve to a non-zero numeric. Catches "
        "the 'PnL 7d all $0.00 / VaR-95 = 0' class where the pipeline "
        "runs but emits zeros — the dashboard looks alive but the data "
        "is empty."
    ),
)
def check_pane_metrics_nonzero() -> list[Finding]:
    panes = _load_panes_manifest()
    if not panes:
        return []
    headers = _audit_headers()
    if headers is None:
        return []

    base = _audit_base_url()
    findings: list[Finding] = []
    for pane in panes:
        pane_id = pane.get("pane_id", "?")
        endpoint = pane.get("endpoint", "")
        expect_nonzero = pane.get("expect_nonzero") or []
        if not endpoint or not expect_nonzero:
            continue

        status, body, _err, _elapsed, _ct = _probe_endpoint(base, endpoint, headers)
        if status != 200 or body is None:
            continue

        zero_fields: list[tuple[str, Any]] = []
        unresolved: list[str] = []
        for fname in expect_nonzero:
            try:
                v = _resolve_path(body, str(fname))
            except KeyError:
                unresolved.append(fname)
                continue
            if _is_zeroish(v):
                zero_fields.append((fname, v))

        if not zero_fields and not unresolved:
            findings.append(
                Finding(
                    surface="dashboard/metrics",
                    check_id=f"all_panes_metrics_nonzero.{pane_id}",
                    severity="info",
                    ok=True,
                    summary=f"{pane_id}: {len(expect_nonzero)} metrics non-zero",
                )
            )
            continue

        if zero_fields:
            findings.append(
                Finding(
                    surface="dashboard/metrics",
                    check_id=f"all_panes_metrics_nonzero.{pane_id}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"{pane_id}: {len(zero_fields)} metric(s) are zero — "
                        f"{', '.join(f for f, _ in zero_fields)}"
                    ),
                    expected="non-zero numeric values",
                    actual=", ".join(f"{f}={v}" for f, v in zero_fields),
                    detail={"endpoint": endpoint, "zero_fields": [f for f, _ in zero_fields]},
                    remediation=(
                        "the pipeline is running (200 OK) but emitting zeros. "
                        "investigate the aggregation query for these fields — "
                        "likely a window-clipping bug or a feed that stopped"
                    ),
                )
            )
        if unresolved:
            findings.append(
                Finding(
                    surface="dashboard/metrics",
                    check_id=f"all_panes_metrics_nonzero.{pane_id}.unresolved",
                    severity="warn",
                    ok=False,
                    summary=f"{pane_id}: expect_nonzero fields unresolvable: {unresolved}",
                    actual=", ".join(unresolved),
                )
            )
    return findings
