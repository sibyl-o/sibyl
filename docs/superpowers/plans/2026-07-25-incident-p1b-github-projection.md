# Incident GitHub Projection (P1b) Implementation Plan — REVISED per panel review

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development. Steps use `- [ ]`.

**Revision (2026-07-25):** the pre-build panel found the original create-then-store path would **duplicate issues** and the ingress-D4/reconcile paths would collide. Fix = a single **`ensure_issue()` chokepoint** (search-adopt-by-marker → D4 routing → create) that the projector AND reconcile both call; D4 moves OUT of the ingress (ingress unchanged); close-sweep does **`gh.close` before `store.close`**; the `gh` client gets retry/backoff; reconcile verifies issue state via `gh issue view` + caps creates.

**Goal:** Actionable incidents → GitHub Issues on `sibyl-o/sibyl` (open→create/adopt/reopen, recurrence→comment, close→close), idempotent across crashes, secrets-redacted, reconcile-on-boot — behind `SIBYL_INCIDENTS_GITHUB` + a PAT. Merging is inert.

**Architecture:** A `GitHubProjector` (behind `DryRunProjector`'s `.project(action)`) and the reconcile both route every create through one `ensure_issue(client, store, incident_id)` — which searches open issues for the incident's `<!-- sig:HASH -->` body marker and **adopts** before creating (idempotent), applies D4 reopen/relates via `most_recent_closed`, and stamps `gh_issue_number` only after the GitHub side confirms. A `sibyl-incident-sweep` timer runs close-sweep + reconcile.

**Tech Stack:** Python 3.12, `gh` CLI (injectable `GhRunner`), psycopg2, pytest (mocked `gh` + mocked DB — no real-GitHub tests).

**Spec:** `docs/superpowers/specs/2026-07-25-incident-p1b-github-projection-design.md`.

## Global Constraints
- **Inert to merge.** Behind `SIBYL_INCIDENTS_GITHUB` (truthy) AND `SIBYL_INCIDENTS_ENABLED=1` AND a PAT (`SIBYL_INCIDENTS_GH_TOKEN`). Any missing ⇒ dry-run (P1a), loud warning.
- **The column is `gh_issue_number`** (mig 056). (Task 8 fixes the P1a breadcrumb typo.)
- **`gh` via an injectable `GhRunner = Callable[[list[str]], tuple[int,str,str]]`**; default runner sets `GH_TOKEN=<pat>` **and `GH_PROMPT_DISABLED=1`** in the subprocess env and always passes `--repo`. Parse `--json` regardless of rc.
- **Idempotent creation via `ensure_issue`** — nothing else ever calls `create_issue`. `ensure_issue` searches the `<!-- sig:HASH -->` marker in open issues and adopts before creating.
- **The `<!-- sig:HASH -->` marker is added AFTER `redact()`** (never redacted — a redacted marker breaks reconcile). Tested.
- **Redact every off-box string** (title/body/comment) at the projector/ensure boundary — NEVER in the signature/dedup path. Under-redaction is the graver risk (add JWT/AWS/base64/key-assignment patterns) but keep prices/%/tickers. Fixtures gitleaks-safe.
- **Fail-soft:** `ensure_issue` and the projector never raise into the ingress/sweep; a `gh` failure leaves `gh_issue_number` NULL ⇒ retried (and dedup-safe via adopt).
- **Unit tests only** (mock the `GhRunner` + the DB). No real-GitHub test.
- **Before each commit:** ruff check + ruff format --check + mypy on changed src. Commit `git -C /Users/dro/rice/sibyl-slack-incident-p1b commit -F <msgfile>`. No AI-attribution trailer.
- Worktree `/Users/dro/rice/sibyl-slack-incident-p1b` (branch `claude/slack-incident-p1b-2026-07-25`). Dev DB up, migrations at 057. **The ingress (`incident_ingress.py`) is NOT modified in P1b** — D4 lives in `ensure_issue`.

## File Structure
| File | Change |
|---|---|
| `src/sibyl/monitoring/incident_redact.py` | CREATE — pure `redact` (hardened) |
| `src/sibyl/monitoring/incident_store.py` | MODIFY — `get`, `set_gh_issue_number`, `incidents_needing_issue`, `active_with_issue`, `closed_with_issue`, `most_recent_closed`, `mark_operator_resolved`, `try_sweep_lock` |
| `src/sibyl/monitoring/incident_github.py` | CREATE — `GitHubClient` (retry/backoff, idempotent close/reopen, `issue_state`) + `GitHubError` |
| `src/sibyl/monitoring/incident_projector_github.py` | CREATE — `ensure_issue()` chokepoint + `GitHubProjector` |
| `src/sibyl/monitoring/incident_hook.py` | MODIFY — flag selects `GitHubProjector` |
| `src/sibyl/monitoring/incident_reconcile.py` | CREATE — close-sweep + reconcile (phase-ordered) |
| `scripts/incident_sweep.py` | CREATE — flag-gated timer entrypoint (advisory-locked) |
| `deploy/systemd-user/sibyl-incident-sweep.{service,timer}` | CREATE |
| `.env.example`, `docs/SECRETS.md` | MODIFY |
| (tests mirror each) | |

---

### Task 1: Redaction (`incident_redact.py`, pure, hardened)
**Files:** Create `src/sibyl/monitoring/incident_redact.py`; Test `tests/unit/monitoring/test_incident_redact.py`.
**Interface:** `redact(text: str) -> str`.

- [ ] **Step 1: Failing tests** — positive-must-die AND negative-must-survive; gitleaks-safe fakes:
```python
from __future__ import annotations
import pytest
from sibyl.monitoring.incident_redact import redact

@pytest.mark.parametrize("raw,dead", [
    ("token ghp_" + "A"*36, "ghp_"),
    ("slack xoxb-EXAMPLE-EXAMPLE-EXAMPLE", "xoxb-EXAMPLE"),
    ("openai sk-" + "B"*40, "sk-BBBB"),
    ("aws AKIA" + "C"*16, "AKIA"),
    ("jwt eyJ" + "d"*12 + ".eyJ" + "e"*12 + ".sig", "eyJ"),
    ("api_key = topsecretvalue123", "topsecretvalue123"),
    ("user@example.com pinged", "@example.com"),
    ("path /home/sibyl/.config/token", "/home/sibyl"),
    ("path /Users/dro/.secret/k.pem", "/Users/dro"),
])
def test_redact_kills_secrets(raw, dead):
    assert dead not in redact(raw)
    assert "[redacted]" in redact(raw)

@pytest.mark.parametrize("benign", [
    "drawdown -12.3% on kraken", "price 42000 equity $92000",
    "ledger drift 3.50 at 13:01", "symbol ESZ5 filled 5 lots", "pnl=-420.50",
])
def test_redact_keeps_financial_context(benign):
    assert redact(benign) == benign  # over-redaction would break triage

def test_redact_preserves_sig_marker():
    # the marker (added post-redact in ensure_issue) must survive if ever passed in
    m = "<!-- sig:" + "a"*40 + " -->"
    assert m in redact("body text " + m)  # NOTE: only true because ensure_issue adds it post-redact; this documents intent

def test_redact_empty():
    assert redact("") == ""
```
> Note on `test_redact_preserves_sig_marker`: the 40-char hex inside the marker WILL be hit by the long-hex rule if `redact` is applied to a string already containing the marker. The real invariant (Task 4/5) is that the marker is appended AFTER redacting the body. If this test fails because the hex rule eats the marker's hash, DELETE this test and instead rely on Task 4's `test_ensure_issue_body_marker_intact` — do NOT weaken the long-hex rule to save the marker (that would under-redact real keys). Confirm empirically and pick.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement:**
```python
"""Redact secrets/PII before any off-box (GitHub) write. Pure. Under-redaction
is the graver risk here, so patterns lean broad on token/key SHAPES — but prices,
percentages, tickers, and P&L must survive (triage needs them)."""
from __future__ import annotations
import re
_RED = "[redacted]"
_PATTERNS = [
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password|passphrase|bearer)\b\s*[:=]\s*\S+"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?:/Users|/home)/[^\s'\"]+"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),  # long hex (keys/hashes) — never applied to the sig marker (added post-redact)
]
def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for pat in _PATTERNS:
        out = pat.sub(_RED, out)
    return out
```
- [ ] **Step 4: GREEN** + ruff/format/mypy + gitleaks (pre-push) passes on this file (allowlist the test fixtures if flagged).
- [ ] **Step 5: Commit** — `feat(incidents): secret/PII redaction for off-box GitHub writes`.

---

### Task 2: `IncidentStore` P1b helpers
**Files:** Modify `incident_store.py` + `test_incident_store.py`.
**Interfaces (add):**
- `get(incident_id) -> dict | None` — `{id, signature_hash, signature_debug, severity, domain, state, close_reason, gh_issue_number, reopen_count}`.
- `set_gh_issue_number(incident_id, number) -> None`.
- `incidents_needing_issue() -> list[dict]` — `{id, signature_hash}` where active AND `gh_issue_number IS NULL`.
- `active_with_issue() -> list[dict]` — `{id, gh_issue_number}` active AND number NOT NULL.
- `closed_with_issue() -> list[dict]` — `{id, gh_issue_number}` where `state IN ('resolved','closed')` AND number NOT NULL AND recently synced (bound to `gh_last_synced_at > now()-interval '1 day'` to avoid re-checking ancient rows).
- `most_recent_closed(signature_hash) -> dict | None` — `{id, gh_issue_number, close_reason}`, `WHERE signature_hash=%s AND state IN ('resolved','closed') ORDER BY id DESC LIMIT 1`.
- `mark_operator_resolved(incident_id) -> bool` — CAS: `UPDATE ... SET state='resolved', close_reason='operator_resolved' WHERE id=%s AND state IN {_ACTIVE_STATES}` → `rowcount>0`.
- `try_sweep_lock() -> bool` — `SELECT pg_try_advisory_lock(%s)` with a fixed key (e.g. hash of 'sibyl_incident_sweep') so timer+manual runs don't overlap; returns bool. (Advisory locks auto-release on connection close — the sweep holds its `get_db` connection for the run.)

- [ ] Steps: TDD each (mock `fake_db`, assert SQL predicates + args + rowcount branches). `get`/list build dicts from fixed column order; reads via `get_connection`, writes via `transaction`; `mark_operator_resolved` returns `bool` (annotate per the P1a mypy lesson). Add `signature_debug` to `get`'s SELECT (the projector/ensure needs it for title/body). Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): store helpers for GitHub projection + reconcile + sweep advisory lock`.

---

### Task 3: `GitHubClient` (gh-CLI, retry/backoff, idempotent)
**Files:** Create `incident_github.py`; Test `test_incident_github.py`.
**Interfaces:** `GhRunner`; `GitHubError(RuntimeError)`; `GitHubClient(repo, token, *, runner=None, max_retries=2, sleep=time.sleep)`; `from_env()`; `create_issue(title,body,labels)->int`; `comment/close/reopen`; `list_open_incident_issues()->list[dict]`; `issue_state(number)->str|None`.

Key requirements from the panel:
- Default runner sets `env={**os.environ, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1"}` and appends `--repo`.
- **Retry with backoff:** on a mutation `rc != 0`, if stderr matches `(?i)rate limit|secondary|abuse|\b429\b|502|503`, sleep `min(30, 2**attempt)` + small jitter and retry up to `max_retries`; else raise `GitHubError` immediately. (Read `--json` always regardless of rc.)
- **Idempotent close/reopen:** a `gh issue close` on an already-closed issue (or `reopen` on already-open) that returns rc!=0 with stderr containing `already` → treat as success (no raise).
- `issue_state(number)` = `gh issue view <n> --json state` → parse `state` (`"OPEN"`/`"CLOSED"`) or None on error (used by reconcile to VERIFY before marking operator_resolved — robust to label-strip + list index-lag).

- [ ] TDD (inject a fake runner scripting `(rc,out,err)` per-call; assert argv incl. `--repo`/`--label`/`--json`; assert retry fires on a `429` stderr then succeeds; assert `close` on `already closed` stderr does NOT raise; assert `create_issue` parses `/issues/(\d+)`; `from_env` None when token unset). Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): gh-CLI GitHubClient (retry/backoff, idempotent close/reopen, --repo, no-prompt)`.

---

### Task 4: `ensure_issue()` — the single create/adopt/reopen chokepoint
**Files:** Add `ensure_issue` to `incident_projector_github.py` (module-level fn); Test `test_incident_ensure.py`.
**Interface:** `ensure_issue(client, store, incident_id, *, open_issues=None, redactor=redact) -> int | None`.

Logic (this is the panel's keystone fix — the ONLY code that ever calls `create_issue`):
1. `inc = store.get(id)`; if None → None. If `inc["gh_issue_number"]` set → return it.
2. **ADOPT:** `issues = open_issues if not None else client.list_open_incident_issues()`. If any issue body contains `f"<!-- sig:{inc['signature_hash']} -->"` → `store.set_gh_issue_number(id, that_number)`; return it. (Heals a create-then-store-fail orphan; idempotent across crashes.)
3. **D4 via `most_recent_closed`:** if a prior closed incident for this signature has a `gh_issue_number`:
   - `auto_resolved` → **reopen FIRST**: `client.reopen(n, ...)`; on success `store.set_gh_issue_number(id, n)`; return n. On `GitHubError` (deleted/transferred) → fall through to create.
   - `operator_resolved` → set `relates = n` (create a NEW issue linking `Relates to #n` — don't override the operator's close).
4. **CREATE:** `title = redact(f"[{sev}] {signature_debug}")[:200]`; `body = redact(<context>) + "\n\n" + f"<!-- sig:{hash} -->"` (marker AFTER redact); prepend `f"Relates to #{relates}\n\n"` if set; `labels = ["incident", f"sev/{sev}"] + ([f"domain/{domain}"] if domain else [])`; `n = client.create_issue(...)`; `store.set_gh_issue_number(id, n)`; return n.
- The whole function is best-effort: callers wrap it, but it should also `try/except GitHubError` around the create/reopen and return None on failure (leaving NULL for the next retry — dedup-safe via step 2).

- [ ] TDD (mock client+store): (a) gh_issue_number already set → returns it, no create; (b) **adopt**: open_issues contains our marker → set_gh_issue_number + no create; (c) most_recent_closed auto_resolved → reopen called, number stamped, no create; (d) reopen raises → falls through to create; (e) operator_resolved → create called with body containing "Relates to #"; (f) none → plain create + stamp; (g) `test_ensure_issue_body_marker_intact`: the created body contains the exact `<!-- sig:HASH -->` (proves the marker survives redaction). Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): ensure_issue chokepoint (adopt-by-marker, D4 reopen-first, then create)`.

---

### Task 5: `GitHubProjector`
**Files:** Add `GitHubProjector` to `incident_projector_github.py`; Test `test_incident_projector_github.py`.
**Interface:** `GitHubProjector(client, store, *, redactor=redact)`; `.project(action)`.

Actions (the ingress emits only `open`/`recurrence`; the sweep emits `close`):
- `open` → `ensure_issue(client, store, id)` (adopt/reopen/relates/create all inside).
- `recurrence` → `n = ensure_issue(...)` (heals a NULL); if `n` → `client.comment(n, redact(f"Recurred (occurrence #{count})."))`.
- `close` → `inc = store.get(id)`; if `inc["gh_issue_number"]` → `client.close(n, redact(f"Auto-resolved ({close_reason})."))`.
- Whole `.project` wrapped fail-soft (never raises into the ingress/sweep; the P0 `_project` wrapper is the outer net too).

- [ ] TDD (mock client+store; ensure_issue is exercised via the real fn with a mocked client/store, OR patch ensure_issue): open→ensure_issue path creates/adopts; recurrence→comment after ensure; close→client.close; a raising store is swallowed. Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): GitHubProjector routing open/recurrence/close via ensure_issue (fail-soft)`.

> **NOTE:** `incident_ingress.py` is NOT modified — it already emits `open`/`recurrence`. D4 reopen is entirely inside `ensure_issue`, which eliminates the reconcile-vs-ingress-D4 collision the panel flagged.

---

### Task 6: Flag wiring (`incident_hook.py`)
**Files:** Modify `incident_hook.py` + `test_incident_hooks.py`.
`build_ingress()` (after the flag+PG-probe gates): if `SIBYL_INCIDENTS_GITHUB` truthy AND `GitHubClient.from_env()` not None → `GitHubProjector(client, store)`; else `DryRunProjector()` (fail-soft: any error → dry-run + warning). Keep the P1a inertness/singleton/probe unchanged.

- [ ] TDD: flag+token → GitHubProjector; flag off → DryRunProjector; flag on but no token → DryRunProjector + warning. Regression: incident_hooks + webhooks suites. Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): SIBYL_INCIDENTS_GITHUB selects GitHubProjector (else dry-run, fail-soft)`.

---

### Task 7: Reconcile + close-sweep (phase-ordered, hardened) + observability
**Files:** Create `incident_reconcile.py` + `scripts/incident_sweep.py`; Test `test_incident_reconcile.py`.

**`run_close_sweep(store, client, *, stability_seconds) -> int`** — `gh.close` BEFORE `store.close`:
```python
for inc_id in store.due_closes(stability_seconds):
    inc = store.get(inc_id)
    if inc and inc.get("gh_issue_number"):
        try:
            client.close(inc["gh_issue_number"], "Auto-resolved (recovered).")
        except GitHubError:
            continue  # leave active → retried next sweep (no PG/GH drift)
    if store.close(inc_id, close_reason="auto_resolved"):
        closed += 1
```
**`run_reconcile(store, client, *, max_creates=5) -> dict`** — phase-ordered, membership verified by `issue_state`, capped:
```python
open_issues = client.list_open_incident_issues()
open_nums = {i["number"] for i in open_issues}
# (a) adopt/heal/create active NULL incidents (capped; ensure_issue dedups via marker)
creates = 0
for inc in store.incidents_needing_issue():
    if creates >= max_creates:
        break
    n = ensure_issue(client, store, inc["id"], open_issues=open_issues)
    if n is not None and n not in open_nums:
        creates += 1
# (b) operator-reconcile: active-with-issue not in open set → VERIFY closed via gh view → mark
for inc in store.active_with_issue():
    if inc["gh_issue_number"] not in open_nums and client.issue_state(inc["gh_issue_number"]) == "CLOSED":
        store.mark_operator_resolved(inc["id"])
# (c) closed-PG + open-GH orphans → re-close
for inc in store.closed_with_issue():
    if inc["gh_issue_number"] in open_nums:
        try: client.close(inc["gh_issue_number"], "Closing (PG resolved).")
        except GitHubError: pass
```
Return a stats dict; the sweep logs it (observability — the soak is blind otherwise). Each per-incident step wrapped so one failure doesn't abort the pass.

**`scripts/incident_sweep.py`** — flag-gated (`sys.exit(3)` when off), acquires `store.try_sweep_lock()` (skip if not acquired), runs close-sweep then reconcile, logs stats.

- [ ] TDD (mock store/client): close-sweep calls gh.close BEFORE store.close (assert order) and skips PG-close if gh.close raises; reconcile marks operator_resolved ONLY when `issue_state=="CLOSED"` (not merely missing from list); reconcile re-closes a closed-PG/open-GH orphan; the create cap bounds creates; ensure_issue-based adopt path used. Implement, GREEN, ruff/format/mypy.
- [ ] **Commit** — `feat(incidents): phase-ordered reconcile + close-sweep (gh-close-first, view-verify, create cap, advisory lock)`.

---

### Task 8: Deploy units + env docs + breadcrumb fix
**Files:** Create `deploy/systemd-user/sibyl-incident-sweep.{service,timer}`; Modify `.env.example`, `docs/SECRETS.md`, the `incident_store.py` breadcrumb.
- [ ] `sibyl-incident-sweep.service` (Type=oneshot, EnvironmentFile=/etc/sibyl/env, ExecStart `.venv/bin/python scripts/incident_sweep.py`, MemoryMax=512M, NoNewPrivileges=yes, StandardOutput/Error=journal) + `.timer` (OnBootSec=3min, OnUnitActiveSec=10min, RandomizedDelaySec=60, `[Install] WantedBy=timers.target`). Self-inert (script `sys.exit(3)` until flags+PAT).
- [ ] `.env.example` "Optional toggles": `# SIBYL_INCIDENTS_GITHUB=0` + `# SIBYL_INCIDENTS_GH_REPO=sibyl-o/sibyl`. `docs/SECRETS.md` "Observability + control plane" table: add `SIBYL_INCIDENTS_GH_TOKEN` row (fine-scoped PAT, single-repo issues+PR, never log); bump the count.
- [ ] Fix the `incident_store.py` `record()` breadcrumb: `github_issue_number` → `gh_issue_number`.
- [ ] `uv run pytest tests/unit/monitoring/ -k incident -q` green; ruff/format on touched `.py`.
- [ ] **Commit** — `feat(incidents): sibyl-incident-sweep unit + env docs + gh_issue_number breadcrumb fix`.

---

## Final verification
- [ ] `just pre-push` green (ruff format, mypy, gitleaks — allowlist redaction fixtures if needed).
- [ ] `uv run pytest tests/unit/monitoring/ -k incident -q` green.
- [ ] Flags off ⇒ dry-run (P1a inertness tests pass).

## Self-review (spec coverage + panel fixes)
- Spec §5.1 flag→T6; §5.2 redact→T1; §5.3 client→T3; §5.4 projector→T5; §5.5 store→T2; §5.6 D4→**ensure_issue T4 (moved out of ingress)**; §5.7 sweep+reconcile→T7; §5.8 deploy→T8.
- **Panel fixes:** create-then-store dup → T4 adopt-by-marker; reconcile/D4 collision → D4 in ensure_issue (ingress unchanged); close-sweep ordering → T7 gh-close-first; retry/backoff + GH_PROMPT_DISABLED + idempotent close/reopen → T3; marker-survives-redaction → T1/T4; per-cycle create cap + view-verify membership + closed-PG/open-GH pass + advisory lock → T7; JWT/AWS/key-assignment redaction + keep financials → T1; observability stats → T7.
- **Deferred (documented):** async-queue projection (inline fail-soft is fine for one box); Slack (P1c); self-health (P1d).
