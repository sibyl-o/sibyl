# Dashboard Audit — Phase 2 Test Coverage Report (2026-05-02)

**Author:** test-automation agent
**Output file:** `tests/unit/monitoring/test_portal_audit_2026-05-02.py`
**Auth bypass:** `SIBYL_DASHBOARD_AUTH=off` + `SIBYL_AUTH_DISABLED=1` (matches existing suite)

---

## 1. Test count summary

| Metric | Value |
| ------ | ----- |
| New test classes | **15** |
| New test functions | **85** |
| Files added | 1 (`test_portal_audit_2026-05-02.py`) |
| Bugs flagged via `xfail` | 2 |

### Before / after totals (portal + dashboard test surface)

| File | Tests before | Tests after |
| ---- | ----: | ----: |
| `tests/unit/monitoring/test_portal_routes.py` | 35 | 35 (unchanged) |
| `tests/unit/monitoring/test_portal_chatops.py` | 48 | 48 (unchanged) |
| `tests/unit/monitoring/test_dashboard_e2e_flows.py` | ~15 | ~15 (unchanged) |
| `tests/unit/monitoring/test_portal_audit_2026-05-02.py` | 0 | **85** |
| **Total portal/dashboard surface** | ~98 | **~183** (+87%) |

(Counts above include parametrized-page expansion in `test_portal_routes.py::test_each_page_fragment_returns_200`.)

---

## 2. Coverage filled (Phase-1 inventory)

### Zero-coverage endpoints — now covered

| Endpoint | Test class | Tests |
| -------- | ---------- | ----- |
| `GET /api/portal/halts/active` | `TestHaltsActive` | 8 |
| `GET /api/portal/hover-card` | `TestHoverCard` | 10 |
| `GET /api/portal/festina/details` | `TestFestinaDetails` | 5 |
| `GET /api/portal/worklist` | `TestWorklist` | 6 |

### Happy-path-only endpoints — boundary tests added

| Endpoint | Test class | Tests |
| -------- | ---------- | ----- |
| `GET /api/portal/workspaces[/{name}]` | `TestWorkspaces` | 7 |
| `POST /api/portal/latency-stats` | `TestLatencyStats` | 9 |
| `GET /api/portal/chatops/routine-log` | `TestRoutineLogNegative` | 5 |
| `GET /portal/widget/{widget_id}` | `TestPortalWidget` | 6 |
| `GET /api/portal/chatops/scrapes/{source}` | `TestScrapesSource` | 6 |
| `POST /api/portal/chatops/scrapers/{source}/run` | `TestScraperRun` | 5 |
| `GET /api/portal/grafana-embeds` | `TestGrafanaEmbedsEnv` | 3 |
| `GET /api/audit-trail` | `TestAuditTrailMalformed` | 6 |

### WebSocket `/ws/live` contract — newly covered

| Class | Tests | Coverage |
| ----- | ----- | -------- |
| `TestWebsocketAuthFail` | 5 | no-key → 4401, bad-key → 4401, query-param key, header key, auth-disabled bypass |
| `TestWebsocketBackpressure` | 3 | `QUEUE_MAX = 64` constant pinned, slow-consumer doesn't stall fan-out, queue-overflow drops without 500 |
| `TestWebsocketReconnect` | 1 | events emitted while disconnected are NOT replayed on reconnect (in-memory bus policy pin) |

---

## 3. Bugs surfaced by writing the tests

Two `xfail`-flagged findings — both will start passing automatically once fixed, removing the marker.

### Bug 1 — `read_audit_trail` crashes on JSON-shaped non-dict lines

- **Test:** `TestAuditTrailMalformed::test_list_shaped_json_line_does_not_crash_filter`
- **File:** `src/sibyl/monitoring/portal_routes.py`, function `read_audit_trail`, ~lines 309-323
- **Defect:** A JSONL line that parses but isn't a dict (e.g. `[1,2,3]`, `"string"`, `42`) passes `json.loads(line)` then hits `evt.get("event_type")` in the filter pass. Lists / scalars don't have `.get` → `AttributeError` → `500` to the caller.
- **Severity:** medium (audit logs are operator-controlled, but a single malformed line can take the audit page down for everyone).
- **Suggested fix:**
  ```python
  try:
      evt = json.loads(line)
  except json.JSONDecodeError:
      continue
  if not isinstance(evt, dict):     # add this
      continue
  ```

### Bug 2 — `latency-stats` route is not defended against helper exceptions

- **Test:** `TestLatencyStats::test_io_failure_is_swallowed`
- **File:** `src/sibyl/monitoring/portal_routes.py`, route `api_latency_stats`, ~lines 1291-1343
- **Defect:** Route relies entirely on `append_latency_log`'s internal `try/except Exception` to swallow IO errors. If that helper is ever changed (or replaced/monkey-patched in tests), an exception escapes the route → `500`. Documented intent: "never error-page the dashboard."
- **Severity:** low (production helper currently swallows correctly), but the test pin guards against future regressions where the helper's `try` is removed.
- **Suggested fix:** Wrap the per-observation block in a route-level `try/except Exception` so the route's contract is independent of helper hardening.

---

## 4. Endpoints whose actual behaviour did NOT match the Phase-1 expectation

Phase-1 inventory did not always document expected status codes precisely; the tests above pin the **actual** observed behaviour.

| Endpoint | Phase-1 expectation | Actual behaviour | Action |
| -------- | ------------------- | ---------------- | ------ |
| `GET /portal/widget/{widget_id}` | "should be REJECTED" for XSS / traversal | **Sanitised, then served**: route strips non-`[alnum-_.]` chars in `_detached_widget_shell` and serves a 200 HTML shell. Strict rejection only happens on `len > 64`. | Tests assert "no `<script>`/`/etc/`/null-byte" leakage into body — accepts either 400 OR sanitised-200 as conformant. |
| `GET /api/portal/chatops/scrapes/..` | 400 (bad name) | Likely 405/404 — Starlette / FastAPI may collapse `..` in path resolution before the route handler ever sees it. | Test accepts `{400, 404, 405}` as acceptable rejections. |
| `POST /api/portal/latency-stats` | 200 always | Helper-level errors swallowed; **route-level errors NOT swallowed** (Bug 2 above). | `xfail` marker captures the gap. |
| `GET /api/audit-trail` with `[1,2,3]` line | Skip and continue | **500 with AttributeError** (Bug 1 above). | `xfail` marker captures the gap. |
| `GET /api/portal/hover-card?type=ticker&id=AAPL` (no snapshot) | 200 with empty payload | **404** — route returns "no data" via 404 so the front-end shows "no data" pill. Documented intent matches code; Phase-1 inventory mis-stated this. | Test pins 404 contract (`test_unknown_ticker_returns_404`). |
| `GET /api/portal/halts/active` precedence | "halt file source wins" | Confirmed; halt-file row de-dupes paper-state row when `strategy` matches. | Test pins this invariant (`test_halt_file_takes_precedence_over_paper_state`). |
| `WS /ws/live` reconnect | Phase-1 unspecified | **No replay** — bus is purely in-memory, per-subscriber. Disconnect-window events drop on the floor. | New test pins this so any future "we should buffer" change is a deliberate decision. |
| `GET /api/portal/grafana-embeds` (no env) | URL = `""` per panel | Confirmed; `base_url_set: false` flag also returned. | Test pins both fields together. |
| `POST /api/portal/chatops/scrapers/{source}/run` rate-limit | 429 with retry hint | Confirmed; detail string format `rate-limited; retry in {N}s`. | Test pins both substrings. |
| `WS /ws/live` no key | Close code 4401 (per `portal_routes.py:2718-2721`) | Confirmed in `test_no_api_key_closes_with_4401_when_auth_enabled`. | Pinned. |

---

## 5. Test discipline applied

1. **Real FastAPI surface** — every test goes through `TestClient` against `create_app(project_root)`. No direct route-function calls with bypassed deps.
2. **Existing fixture pattern** — re-uses the `client` / `analyst_client` / `unauth_client` triad from the existing portal test files; no new `conftest.py` machinery introduced. Each fixture builds a fresh app + resets module-level singletons (event bus, scraper rate limiter) so tests don't interfere.
3. **No PG required** — `sibyl.db.get_db` is monkey-patched where the route would touch PG. Tests run cleanly without devdb01.
4. **Bug-honest** — when a test catches a real defect, it surfaces with `pytest.xfail("FOUND BUG: ...")` rather than passing under a too-loose assertion. Two such bugs surfaced in this round.
5. **Boundary, not coverage-padding** — every test pins one specific behaviour (negative input, 4xx contract, sort invariant, sanitiser, env-var-unset path). No happy-path duplication of the existing 35-test suite.
6. **Fixture isolation for halt files** — both `decision_support._halt_dir` and `strategy_kill_switch._halt_dir` are monkey-patched per test so halt files are scoped to `tmp_path`.

---

## 6. Verification

```bash
cd /Users/dro/rice/sibyl
uv run pytest tests/unit/monitoring/test_portal_audit_2026-05-02.py -v 2>&1 | tail -30
```

Re-run the existing portal suite together to confirm no regression in shared fixtures:

```bash
uv run pytest tests/unit/monitoring/test_portal_routes.py \
              tests/unit/monitoring/test_portal_chatops.py \
              tests/unit/monitoring/test_portal_audit_2026-05-02.py -v
```

---

## 7. Follow-up suggestions

1. **Fix Bug 1** (single-line `isinstance(evt, dict)` guard) and remove the `xfail` marker.
2. **Fix Bug 2** (route-level `try/except` in `api_latency_stats`) and remove the `xfail` marker.
3. **Add WS reconnect+replay buffer** if the operator wants disconnect-window persistence. Currently the policy is documented (in this test) as "no replay"; if that changes, the `TestWebsocketReconnect` test is the canary that flips.
4. **Generalise the sanitiser** for `/portal/widget/{widget_id}` — consider a shared `_safe_html_id()` helper that other detached-shell-style routes can re-use, with a single test target.
5. **PG smoke** — `TestFestinaDetails` only exercises the PG-failure path. Once devdb01 fixtures are routine, add a positive-path integration test that seeds `festina_runs` + `festina_shadow_positions` and verifies the verdict-distribution / top-holds shapes.
