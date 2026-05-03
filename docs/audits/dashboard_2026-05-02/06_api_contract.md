# 06 — API Contract Audit (Sibyl Operator Dashboard)

**Date:** 2026-05-02
**Auditor:** API documentation specialist (Claude)
**Scope:** `src/sibyl/monitoring/portal_routes.py` + `src/sibyl/monitoring/ops_dashboard.py`
**Outputs:**
- `/Users/dro/rice/sibyl/docs/api/portal_openapi.yaml` (declared spec)
- `/Users/dro/rice/sibyl/scripts/check_portal_api_drift.py` (drift detector)

---

## 1. Endpoint inventory

| Surface | File | Routes | HTML | JSON | WebSocket |
|---|---|---:|---:|---:|---:|
| Ops Dashboard (FastAPI app) | `ops_dashboard.py` | 32 | 1 (`/`) | 30 | 0 |
| Portal Router | `portal_routes.py` | 35 | 2 (`/pages/{name}`, `/portal/widget/{id}`) | 32 | 1 (`/ws/live`) |
| Grafana sub-path proxy | `portal_grafana_proxy.py` | catch-all | - | - | - |
| **Total documented** | — | **67** | 3 | 62 | 1 |

The Grafana proxy mounts at `/grafana/{path:path}` with `include_in_schema=False`, so it is intentionally omitted from both the live `/openapi.json` and our declared spec. The drift detector explicitly tolerates this.

Auth-exempt surfaces: `GET /`, `GET /health`, `GET /metrics`, `/static/*`, `/grafana/*`, `/ws/*`. Everything else requires `X-API-Key` (or `?api_key=` for iframes/WS) resolved against a role hierarchy `ADMIN > ANALYST > PUBLIC`.

---

## 2. Response-shape risk classification

Each route was classified by how well its response is statically typed.

| Class | Definition | Count |
|---|---|---:|
| **Pydantic / typed-dict response** | Hand-crafted dict with all keys enumerated in the source — drift-resistant if comparing to spec. | 0 |
| **Inline dict, fully enumerated** | `return {"a": ..., "b": ...}` with stable key set; documented exactly. | 38 |
| **Free-form `dict[str, Any]`** | Returns external data structures (audit JSONL rows, FestinaConfig output, KG dict, registry entries with optional fields). Tagged `x-sibyl-undocumented-shape: true`. | 21 |
| **Polymorphic union** | One endpoint returns 3 different shapes by query param (`/api/portal/hover-card`). | 1 |
| **HTML or stream** | Pages, widgets, Grafana proxy, /metrics. | 5 |
| **WebSocket** | `/ws/live`. | 1 |
| **Unclassified (auth-exempt probe)** | `/health`, `/`. | 2 |

**Risk:** the 21 free-form `dict[str, Any]` endpoints can drift silently. A handler can append a new key, drop one, change a type — none of these will trip a unit test that only asserts on outer keys, and none will appear in the live `/openapi.json` because FastAPI infers the response model as `dict[str, Any]` → empty schema. The OpenAPI spec carries `x-sibyl-undocumented-shape: true` on every such endpoint as an audit marker.

---

## 3. Top 10 most-undocumented endpoints (importance × drift risk)

Ranked by (operator-facing severity) × (looseness of the documented shape). These are the endpoints worth promoting to typed Pydantic responses first.

| Rank | Endpoint | Surface | Why it matters | Why it drifts |
|---:|---|---|---|---|
| 1 | `GET /api/portal/festina/details` | portal | Drives the Festina page — single-most-strategic ADR-002 surface. | Aggregates 6 PG queries + a CLI subprocess; any column added to `festina_runs` or `festina_source_stats` mutates the response shape. |
| 2 | `GET /api/risk-report` | ops | VaR/ES/stress visible on Risk page; operators size positions off it. | Returns `risk_analyzer.report_to_dict(report)` directly — adding a stress scenario changes the response. |
| 3 | `GET /api/strategies` | ops | Live page strategy table; `source` discriminator polymorphism. | 4 union shapes (`attributed`/`paper_book`/`festina`/`halted_only`); `additionalProperties: true` means every cell drifts. |
| 4 | `GET /api/options/status` | ops | Markets page proxy-mode + ledger badges. | Three best-effort probes (systemd, ledger, IPC) merged; missing keys are normal-but-undocumented. |
| 5 | `GET /api/portal/alpha-funnel` | portal | Alpha Health page top metric. | `funnel.to_dict(funnel.report())` — schema set in `AlphaFunnel.report()`; not pinned. |
| 6 | `GET /api/portal/domain-health` | portal | Alpha Health page scorecard rows. | `StagnationScorecard.to_dict()` — same risk as funnel. |
| 7 | `GET /api/autopilot` | ops | Models page autopilot state. | `domains[d]["metrics"]` is whatever the registry stored — varies per model_type. |
| 8 | `GET /api/db-health` | ops | Operations DB capacity sizing. | Per-pool shape from each `DB.pool_stats()` differs by domain. |
| 9 | `GET /api/portal/halts/active` | portal | Active-halt cards everywhere. | `HaltContext.to_dict()` — fields not pinned in spec. |
| 10 | `GET /api/portal/lessons` | portal | Cross-side lessons store; powers MCP tool + Mac↔gmk loop. | `Lesson.to_dict()` includes `detail` + `links` JSON blobs that vary per `kind`. |

**Honourable mention:** `GET /api/portal/chatops/intake/voice` and `/photo` also return free-form intake-record dicts with arbitrary classification fields — but these are operator-bookkeeping, not control-surface, so they rank lower.

---

## 4. Recommended Pydantic response models (do NOT add these now — just identify)

For each top-10 endpoint, the suggested concrete model class:

| Endpoint | Suggested model |
|---|---|
| `/api/portal/festina/details` | `class FestinaDetails(BaseModel)` with sub-models for `LatestRun`, `Staleness`, `SourceStat`, `CompositeStat`, `Mover`, `ConfiguredWeight`. The `top_movers` schema in particular needs explicit nullable handling (no prior run → empty list). |
| `/api/risk-report` | `class RiskReport(BaseModel)` mirroring `PortfolioRiskAnalyzer.report_to_dict()` — already a shaped dataclass on the producer side; promotion is mechanical. |
| `/api/strategies` | Tagged-union: `class StrategyRow(BaseModel)` with `Literal["attributed", "paper_book", "festina", "halted_only"]` discriminator + per-source sub-models. |
| `/api/options/status` | `class OptionsStatus(BaseModel)` with all fields `Optional` (every probe is best-effort; the dashboard expects nulls). |
| `/api/portal/alpha-funnel` | `class AlphaFunnelReport(BaseModel)` — `AlphaFunnel.report()` is already a frozen dataclass; emit it directly via `model_validate`. |
| `/api/portal/domain-health` | `class DomainHealthReport(BaseModel)` — same pattern as `StagnationScorecard.to_dict()`. |
| `/api/autopilot` | `class AutopilotState(BaseModel)` with `domains: dict[str, AutopilotDomain]` and per-`model_type`-shaped metrics sub-models. |
| `/api/db-health` | `class PoolStats(BaseModel)` + a `DBHealthResponse` wrapper with named per-domain fields. |
| `/api/portal/halts/active` | `class HaltCard(BaseModel)` directly aliasing `HaltContext` — both should grow together. |
| `/api/portal/lessons` | `class LessonRow(BaseModel)` with `detail: dict[str, Any]` left intentionally polymorphic but everything else pinned. |

**Why "identify, don't add"**: each of these requires a producer-side change too (the dataclass / function that builds the dict). Doing it casually risks freezing fields that are still in flux. Better to land them one-at-a-time as the producers stabilize. This audit's job is to mark which ones are worth the effort and in what order.

---

## 5. Drift detector — usage

### Local (build-time)

```bash
cd /Users/dro/rice/sibyl
uv run python scripts/check_portal_api_drift.py \
  --from-import sibyl.monitoring.ops_dashboard
```

Imports `create_app()` in-process with `SIBYL_AUTH_DISABLED=1`, dumps the live spec, and diffs against `docs/api/portal_openapi.yaml`. No running server needed; suitable for CI.

### Live (running dashboard)

```bash
uv run python scripts/check_portal_api_drift.py \
  --app-url http://127.0.0.1:8271 \
  --token "$SIBYL_DASHBOARD_TOKEN"   # if bearer middleware is on
  # OR --api-key "$SIBYL_DASHBOARD_ADMIN_KEY"   # if RBAC is on
```

### CI integration

Add to `.github/workflows/ci.yml` (or the equivalent), after the test step:

```yaml
- name: Check portal API drift
  run: |
    uv run python scripts/check_portal_api_drift.py \
      --from-import sibyl.monitoring.ops_dashboard
```

For pre-commit, drop into `.pre-commit-config.yaml`:

```yaml
- repo: local
  hooks:
    - id: portal-api-drift
      name: portal API spec vs FastAPI app
      entry: uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard
      language: system
      pass_filenames: false
      files: "^(src/sibyl/monitoring/(portal_routes|ops_dashboard)\\.py|docs/api/portal_openapi\\.yaml)$"
```

### Exit-code policy

| Diff class | Default | With `--strict-added` | With `--strict-changed` |
|---|---|---|---|
| ADDED (live but not declared) | warn (exit 0) | fail (exit 1) | warn |
| REMOVED (declared but not live) | **fail (exit 1)** | fail | fail |
| CHANGED (param drift) | warn (exit 0) | warn | fail |

REMOVED is always fail because it means a contract we promised consumers no longer exists. ADDED is a warn because new endpoints arriving without spec updates is normal during development — flip the flag for release branches.

### Output format

Human-readable by default; `--json` emits structured output for jq filters / GHA annotations:

```bash
uv run python scripts/check_portal_api_drift.py \
  --from-import sibyl.monitoring.ops_dashboard --json | jq '.removed'
```

---

## 6. Discipline notes

- **No invented shapes.** Every endpoint with `x-sibyl-undocumented-shape: true` was tagged because the source code returns `dict[str, Any]` or proxies an external dict (registry / DB / CLI parse) that we cannot statically pin without producer-side changes.
- **No new endpoints proposed.** This pass is pure documentation; the dashboard rebuild backlog is owned elsewhere.
- **No production code modified.** Read-only on `src/sibyl/`; writes only to `docs/api/`, `scripts/`, `docs/audit/`.

---

## 7. Follow-ups (out of scope for this pass)

1. Promote the top-3 endpoints (`festina/details`, `risk-report`, `strategies`) to typed `BaseModel` responses; the producer-side dataclasses already exist in most cases.
2. Wire the drift detector into pre-commit + CI per §5.
3. Consider a Schemathesis fuzz pass against the declared spec to catch shape drift in `additionalProperties: true` fields — would shrink the 21 undocumented-shape count empirically.
4. The `oneOf` in `/api/portal/hover-card` would benefit from a `discriminator` (proper FastAPI tagged-union response). Today it's a query-param dispatch with no machine-readable hint to the client.
