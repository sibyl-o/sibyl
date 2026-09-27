# Session handoff 2026-06-25 — Dashboard boot-composites + Waves 1-4 + architect→synthesis rename

3 PRs merged to main + deployed to gmk + visually verified. Origin: `docs/audits/dashboard_visual_audit_2026-06-21.md` (75-finding visual audit).

## PR #1062 (squash `f4ea71bae8`) — the remediation, ~36 commits
- **3 boot-composite endpoints** (mirror `/api/portal/tomorrow`, added in `portal_routes.build_router()` before `return router`): `/api/portal/live`, `/api/portal/festina`, `/api/portal/chatops/overview`. Each fans the per-page boot XHR (was 13-14 cold fetches) into ONE in-process response with per-section `try/except → {error: _safe_error(exc)}` soft-fail (never 500s). Client: `bootComposite()` → dispatch each section; on total failure OR a per-section `error` key, fall back to the individual `loadXxx()`; **every individual loader is KEPT** for the 30s poll + WS/kill-switch refreshes.
- **Behavior-preserving factoring**: 7 live routes factored to module-level `_read_*` helpers (each original route → one-line caller; `/api/trading` byte-identity pinned by test). festina `_read_festina_shadow_pnl` + `_read_festina_details` (consolidation 27e93960) + shared `_collect_active_halts`; chatops `_list_scrapers` / `_list_digests(body-omit)`. Cross-module helpers lazy-imported inside the section try; blocking PG/file work via `asyncio.to_thread`.
- **Wave 1** (honesty): `src/sibyl/__main__.py` (FEST-1: `python -m sibyl` → festina weights subprocess works), prs mergeable-bool gate, audit blocked-row color + summary TTL, markets contract-edges required→conditional, models production-first sort, sports SBK banner + Games/Futures, tomorrow edge-ranked headline, a real CSP fix (inline onclick → addEventListener).
- **Wave 2** (hygiene): in-repo `_OrjsonResponse(JSONResponse)` (kills the fastapi-0.137 `ORJSONResponse` per-request deprecation log flood), `App.fetchJSON` 3s URL-coalescing cache (clone-on-return), positions freshness/DRIFT + `.muted`/`.neg` CSS cascade fix, paper-trading skeletons + independent settle, latency `sendBeacon`.
- **Wave 4** (polish) + the **architect→synthesis 7-site route-slug rename**.

## PR #1068 (squash `8d0b5a35`) — completed the rename
#1062 kept the FILE `architect.html` (only moved the 7 runtime slug sites), leaving file-stem≠route-slug — the hourly visual-audit globs page file stems → false `#architect` 404 every run. `git mv architect.html → synthesis.html` + updated `PAGES` value, innerHTML-baseline path, audit fallback list, `/pages/{name}` OpenAPI enum, a docstring. After deploy the audit shows **0 errors** (was 2: live nav-artifact + architect-404), synthesis captured.

PR #1059 (learning playbook fallback) merged with the batch.

## How it was built
Almost entirely via **opus Workflow orchestration** (UNDERSTAND → composites-impl + parallel 3-lens adversarial-review + fix → Wave-4 → whole-branch review → consolidate → visual-postdeploy vision sweep). This sidestepped sustained **sonnet-529** saturation that blocked direct sonnet subagent dispatches the whole earlier session (haiku commit-agents stayed reliable). The review panels caught + fixed real bugs at every phase: live blocking-I/O, chatops soft-fail test gap, cicd refetch loop, an **unused festina composite `worklist` section doing broker I/O nobody consumed**, and the min_conviction test.

## Verified
Full monitoring suite **2451 passed** under CI-pinned fastapi 0.137; ruff/format/mypy/innerHTML/pages-drift/panes/OpenAPI-drift/observability/test-api-drift/wiring all green; gmk Playwright capture confirms all pages render, the 3 composites work (festina full, live ok, chatops feed-split), nav="Synthesis".

## Lessons (also mac MEMORY.md)
- **Verify with the FULL CI mirror** (`just pre-push` / full `tests/unit --ignore=tests/unit/domains` + ALL drift gates), not a narrow subset — a narrow check gave false-green twice (test_w2t6 flipped by the unrelated `__main__.py` add — byte-identical test file ≠ pre-existing; OpenAPI-drift + panes gates were red outside `tests/unit/monitoring`). A new portal route MUST be declared in `docs/api/portal_openapi.yaml` or the lint OpenAPI-drift + panes gates go red.
- A slug rename isn't done until file-stem-based tooling (audit/discovery) is updated too — or just rename the file so stem==slug==nav.
- gmk dashboard bearer = `SIBYL_DASHBOARD_TOKEN` (not the ADMIN/ANALYST RBAC keys); the visual-audit runner skips within 60s of a dashboard restart.

## Open drafts (WIP, not merged): #1066, #1060, #1051. (#1065 net-of-fees ledger merged separately.)
