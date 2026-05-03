# W1: Expert Panel Architecture Review

**Date:** 2026-05-02
**Models consulted:** Gemini 2.5 Flash + OpenAI o3-mini via `mcp__expert-panel__panel_consult`
**Subject:** Sibyl Ops Dashboard (sibyl.oldham.io) architecture, threat model, and posture

---

## Headline convergence — both models agreed on these

1. **Bearer token + localStorage is the single weakest link.** Both flagged that one stolen API key (via XSS, supply-chain, or browser compromise) gives a full ADMIN takeover with no MFA challenge, no token expiry, and no session revocation.
2. **Path-traversal exposure on file-routing endpoints** (`/portal/widget/{widget_id}`, `/chatops/scrapes/{source}`, `data/kill_switches/{strategy}.halted`) is unverified — no XSS/path-traversal tests + multiple disk-IO routes that take user input.
3. **Kill-switch race condition** — the write-to-create / delete-to-clear file semantics for `data/kill_switches/{strategy}.halted` are not atomic and could leave inconsistent state under rapid toggle.
4. **Lost-event pipeline risk** — WS clients that disconnect have no replay mechanism; if `sibyl_events` rows are emitted while a client is offline, the operator misses them on reconnect.
5. **Disk JSON state files (paper_*_state.json, allocation.json, registry.json) lack documented atomic-write guarantees** — concurrent writers could corrupt or stale-overwrite each other.

---

## Top 5 architectural risks (consolidated, prioritized)

| # | Risk | Severity | Why it matters |
|---|---|---|---|
| 1 | API key in localStorage + no MFA on ADMIN | **CRITICAL** | One XSS or supply-chain compromise → halt active trading or promote a malicious model |
| 2 | Path-traversal on disk-IO routes (widget, scrapes, kill_switches) | **HIGH** | Untested attack surface; can read arbitrary files or escape sandboxed dirs |
| 3 | Kill-switch race + non-atomic file semantics | **HIGH** | Toggle race could leave halt cleared when operator intended halted |
| 4 | WS lost-event recovery missing | **MEDIUM-HIGH** | Operator misses anomaly notifications if WS drops; no replay-on-reconnect |
| 5 | NucBox SPOF (no HA, backup posture undocumented) | **MEDIUM** | Disk fill, OS corruption, or hardware fail = full trading halt + state loss risk |

---

## Most likely data-integrity failure modes (investigate first)

**1. Kill-switch toggle race**
- File-system mutations on `data/kill_switches/{strategy}.halted` lack locks
- Concurrent halt-strategy + clear-killswitch can produce unpredictable end state
- Investigation: read the actual write/delete code, check for atomic temp-file rename or PG-backed alternative

**2. Stale state in JSON files (paper_state, allocation, registry)**
- Lost-update windows when writers don't atomically swap (write-temp-then-rename pattern)
- Investigation: grep for `open(...)`/`json.dump`; verify temp-file pattern or fsync usage

**3. WS lost events on disconnect**
- `sibyl_events` table persists, but there's no documented replay-on-reconnect-with-last-seen-event-id
- Investigation: trace WS handler; check whether reconnect requests events newer than last seen

**4. PG vs disk drift (model_registry)**
- `models/registry.json` and PG `model_registry` table both exist — risk of split-brain if a promote/deprecate updates one but not the other
- Investigation: confirm single source of truth; if both are intended, verify transactional/listener-driven sync

**5. IPC heartbeat ambiguity (`/tmp/sibyl-dx/*.json`)**
- tmpfs means a crash loses heartbeats; dashboard might mis-interpret missing file as "engine offline" when it's just a brief restart
- Investigation: check the staleness threshold and whether the operator is alerted vs the dashboard silently degrading

---

## Canonical missing practice (the thing reviewers immediately notice)

**Both models converged: Comprehensive runtime input validation + schema enforcement at boundaries.**

Specifically:
- No OpenAPI contract validation on responses (endpoints return ad-hoc dicts; clients have no compile-time / test-time check that the shape matches expectations)
- No documented Pydantic response models for many `/api/*` endpoints — shape can drift silently when reader functions change
- Disk-JSON file readers lack schema validation (e.g., `models/registry.json` parsed as untyped dict)
- IPC JSON files from the OCaml engine — no validation that the schema matches expectations after an OCaml deploy

This is the **single biggest hardening lever** that touches almost every other risk: contract validation catches silent drift, deserialization safety blocks malformed-input crashes, and a generated OpenAPI spec becomes the source of truth for both frontend types and CI drift detection.

W6 (`api-documentation-agent`) is the workstream that addresses this directly.

---

## Cloudflare Tunnel + Bearer token combo — verdict

**Acceptable as a network perimeter; insufficient as the only auth layer for an ADMIN-capable dashboard.**

Strengths:
- Origin IP hidden, no inbound firewall rules, edge TLS — prevents drive-by scanners
- `SIBYL_DASHBOARD_AUTH=off` disabled in prod and Bearer middleware fail-closed by default

Gaps the panel called out:
- No MFA on ADMIN actions (halt, promote, clear-killswitch are one-key away)
- Token in localStorage is XSS-exfiltratable; cookie mirror added 2026-05-02 helps Grafana but doesn't reduce the XSS surface
- No token rotation, expiry, or revocation
- API keys in env vars (good vs hardcoded; bad vs a real secret manager — accidental log leakage risk)
- No IP whitelist / Cloudflare Access policy in front of the tunnel — anyone with the URL + key can hit it from anywhere
- No audit of failed auth attempts on the dashboard itself

**Recommendation (panel consensus):**
1. **Immediate:** add Cloudflare Access policy in front of the tunnel — restrict to operator's verified Google/GitHub identity (free for personal use). One config knob, defense in depth.
2. **Near-term:** require step-up auth (operator confirms via Telegram approval — already wired via chat_actions!) on the 7 ADMIN-mutating routes. The chat_actions PG table is *exactly the pattern this needs* — extend it from promote/deprecate to halt/clear/approve-rec/scrapers-run too.
3. **Medium-term:** rotate API keys on a schedule; add revocation list; log failed auth attempts to the audit trail.

The chat_actions Telegram-approval pattern (already in production) is the natural place to require ADMIN step-up confirmation. It costs the operator one Telegram tap per destructive action — cheap, hard to phish, hard to XSS.

---

## Specific actionable items for downstream workstreams

| Item | For workstream |
|---|---|
| Verify path-traversal on `/portal/widget/{widget_id}` and `/chatops/scrapes/{source}` | W2 (security) |
| Audit kill-switch atomicity in `risk/kill_switch.py` and the writer in `portal_routes.py` | W3 (code review) |
| Trace WS disconnect → reconnect flow; document if events replay or are lost | W4 (data flow) |
| Test `halts/active`, `worklist`, `festina/details`, `hover-card` (zero coverage) | W5 (tests) |
| Generate OpenAPI spec + drift detector | W6 (API contract) |
| Smoke test the CSP header is actually present (verify CSP claim is real) | W7 (frontend smoke) |
| Audit log MUST include failed auth attempts | W3 + W5 |
| Surface chat_actions step-up auth as a follow-up architectural recommendation | W8 (synthesis) |
