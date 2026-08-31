# Verdict Shepherd — Phase 0 + Milestone 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the deterministic Phase-0 residue (B-4 coalescer fix, B-8 automerge
fence, B-6/B-9 unit policy) and the Verdict Shepherd Milestone 1 (harness + A7/A8
replay pilot) exactly as specified by the F6-adjudicated spec.

**Architecture:** Four small pure modules under `src/sibyl/monitoring/`
(`shepherd_store`, `shepherd_pack`, `shepherd_memo`, `verdict_shepherd`) composing
the shipped substrate: `VerdictStore`/`ack_key` (identity + append idiom),
`ClaudeCLIClient(bare=True)` (the ONLY sanctioned runtime), `gh` draft PRs,
`send_telegram_text` (informational page). One new timer unit inside a new
`sibyl-research.slice`. Everything appends; nothing mutates; the operator's merge
is the only state transition the agent cannot make.

**Tech Stack:** Python 3.13 stdlib + existing sibyl modules; pytest with fakes
(no network, no PG, no real claude in unit tests); systemd user units.

**Spec:** `docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md` (v2,
F6-adjudicated — the binding authority; conflicts resolve against it).

## Global Constraints

- **Authority:** the agent may draft/stage/annotate/page only. Zero
  `gh pr merge`, zero `--ready`, zero research tickets, zero launches, zero
  prereg edits. The PR touches `docs/adjudications/<campaign>/<id>.md` and
  NOTHING else.
- **Isolation:** headless claude ONLY via
  `ClaudeCLIClient(bare=True, cwd=<fresh empty tmpdir>)`, timeout 600s,
  `num_turns == 1` asserted; NEVER `claude_print_invoker.call_llm`. The launch
  argv+env are asserted in tests. Pack tripwire greps for trading markers.
- **Store discipline:** `shepherd_jobs.log` and `adjudications.log` are
  append-only via the store's own `_append_line` idiom; the shepherd NEVER
  writes `verdicts.log` or `acks.log`; `acks.log` NEVER gates eligibility.
- **Identity:** `verdict_scan.ack_key(v) == (run, attempt, kind, content_sha256)`
  — quoted, not re-derived. `ELIGIBLE_OUTCOMES = frozenset({"TERMINAL", "HALT",
  "VOID"})` (closed; a new class requires a spec bump).
- **M1 scope:** eligibility is intersected with the identity allowlist for
  A7/A8; the general flag stays OFF.
- **Paging:** `send_telegram_text` only (never `send_telegram_with_inline_kb`);
  counters increment ONLY on confirmed send; ≤2 pages per identity.
- **Exit contract:** shepherd service exits 0 clean · 42 detection (paged or
  parse-error row written) · 1 breakage — via the shipped exit-contract
  convention; the unit blesses 42.
- **Tests:** pinned values, never bare inequalities; every guard gets a
  mutation check (break it the way the test names → that test reddens → restore);
  fakes model the real API shapes (Verdict fields, gh JSON).
- **House rules:** ruff format only files you edit; `git -C <literal path>`;
  no Co-Authored-By; per-file pytest via the worktree venv.

## File Structure

| File | Responsibility |
|---|---|
| `src/sibyl/monitoring/shepherd_store.py` (new) | jobs + adjudications append-logs, eligibility predicate, open-question coalescing lookup |
| `src/sibyl/monitoring/shepherd_pack.py` (new) | per-campaign doc-set registry, manifest (path+sha256+bytes), 256KB budget, trading-marker tripwire |
| `src/sibyl/monitoring/shepherd_memo.py` (new) | prompt builder, memo lint (prohibitions + fenced empty decision block + option ids), decision-block parser |
| `src/sibyl/monitoring/verdict_shepherd.py` (new) | the tick: eligibility → pack → claude(bare) → PR → page → jobs row; merged-PR poll → ledger rows; re-page; annotation helper |
| `src/sibyl/monitoring/incident_signature.py` (edit) | B-4: liveness families coalesce on a membership-free key |
| `src/sibyl/monitoring/incident_reconcile.py` or supersede site (edit) | B-4: consumers of `parse_liveness_signature` updated |
| `src/sibyl/dispatch/automerge.py` (edit) | B-8: `"docs/adjudications/"` in `_MACHINE_READ_PREFIXES` |
| `src/sibyl/cli/monitor_cli.py` (edit) | `sibyl monitor verdict-shepherd` command |
| `scripts/rsi_a7_collect.py` (edit) | §7 fail-open annotation call |
| `deploy/systemd-user/sibyl-research.slice` (new), `sibyl-verdict-shepherd.{service,timer}` (new), `sibyl-verdict-collect.service` (edit: Slice= + OnFailure=) | B-6/B-9 + the shepherd unit |
| `tests/unit/monitoring/test_shepherd_{store,pack,memo}.py`, `test_verdict_shepherd.py`, `test_incident_signature_liveness.py` (new) | mirrors |
| `TODOS.md`, `docs/KEY_CLASSES.md`, `CLAUDE.md` module row, `deploy/README.md`, `docs/SESSION_LOG.md` | docs sync (final task) |

---

### Task 1: B-4 — the liveness families coalesce on a membership-free key

**Files:** Modify: `src/sibyl/monitoring/incident_signature.py` + every
`parse_liveness_signature` consumer (grep; known: the supersede sweep).
Test: `tests/unit/monitoring/test_incident_signature_liveness.py` (new).

**Interfaces:** Produces: `canonical_signature(reason) -> str` behavior change —
liveness enumerations key to a CONSTANT family key; membership survives only in
the debug/payload. Consumers of the old set-key inverse updated in the same task.

- [ ] **Step 1: failing tests from the LIVE flood** (fixtures verbatim from open
  issues #2044/#2043/#2034/#1987 and #2023/#2002/#1936):

```python
CRITICAL_REASONS = [
    "unit liveness failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=openclaw-gateway.service,sibyl-ingest-odds.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=openclaw-gateway.service,sibyl-ingest-crypto-intraday.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=sibyl-paper-ledger-soak.service",
]
WARNING_REASONS = [
    "unit liveness: 3 warning finding(s), 2 triggering system-scope timer sibyl-borg-restore-drill-external.timer last fired 40h ago (threshold 30h) user-scope timer sibyl-mlb-odds",
    "unit liveness: 2 warning finding(s), 1 triggering user-scope timer sibyl-memory-pressure.timer last fired 26h ago (threshold 24h) user-scope timer sibyl-mlb-odds-backfill-aug",
    "unit liveness: 1 warning finding(s), 1 triggering user-scope timer sibyl-mlb-odds-backfill-aug18.timer last fired 30h ago (threshold 24h)",
]

def test_all_critical_liveness_reasons_share_one_signature():
    keys = {canonical_liveness_key(r) for r in CRITICAL_REASONS}
    assert keys == {"unit liveness failed_units=*"}          # ONE incident, N occurrences

def test_all_warning_liveness_reasons_share_one_signature():
    keys = {canonical_liveness_key(r) for r in WARNING_REASONS}
    assert keys == {"unit liveness warnings=*"}

def test_membership_survives_in_payload_not_key():
    key, detail = canonical_liveness(CRITICAL_REASONS[0])
    assert key == "unit liveness failed_units=*"
    assert detail == "failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service"

def test_non_liveness_reason_untouched():
    assert canonical_liveness_key("risk_breach: something") is None
```

- [ ] **Step 2: run — FAIL** (`canonical_liveness_key` undefined; today's
  canonicalizer keeps the sorted SET in the key, which is the fork).
- [ ] **Step 3: implement.** In `incident_signature.py`: add
  `canonical_liveness(reason) -> tuple[str, str] | None` returning
  `(membership-free family key, detail-with-membership)` for BOTH families
  (anchored regexes already exist: reuse `_LIVENESS_PREFIX_RE`; add the
  `": N warning finding(s)"` shape). Rewire the signature-build path so the
  incident SIGNATURE uses the family key and the occurrence detail carries the
  membership (existing occurrence/comment mechanism — coalescing groups, never
  drops). Keep `_canonicalize_service_enumeration` + `parse_liveness_signature`
  working over the DETAIL string for the supersede sweep; update their call
  sites to read detail, not signature. The implementer MUST read the current
  build path first and keep every non-liveness signature byte-identical
  (pin one non-liveness signature in a test).
- [ ] **Step 4: run — PASS**; mutation: revert the family key to include the set →
  `test_all_critical_liveness_reasons_share_one_signature` reddens.
- [ ] **Step 5:** deploy note in the commit body: closing live issues
  #2044 #2043 #2034 #2023 #2002 #1936 (keep #1987 if genuinely distinct — it is
  the same family; it coalesces too) is a gmk/GitHub operator step listed in the
  final task's deploy checklist — retro-coalescence is explicit.
- [ ] **Step 6: Commit** `fix(monitoring): liveness incidents coalesce on a membership-free key (B-4)`.

### Task 2: B-8 — `docs/adjudications/` is machine-read

**Files:** Modify: `src/sibyl/dispatch/automerge.py:131-139`.
Test: extend the existing automerge classifier test file (locate via
`grep -rl _MACHINE_READ_PREFIXES tests/`).

- [ ] **Step 1: failing test**

```python
def test_adjudication_memos_are_never_safe():
    assert classify_diff(["docs/adjudications/RSI/a8-void-20260830.md"]) is not DiffClass.SAFE
```

  (Use the module's real enum/return type — read `classify_diff`'s signature
  first; the assertion form follows the neighboring tests.)
- [ ] **Step 2: run — FAIL** (path classifies SAFE today).
- [ ] **Step 3:** add `"docs/adjudications/"` to `_MACHINE_READ_PREFIXES` with
  the one-line comment: `# adjudication memos: machine-parsed decision blocks (verdict-shepherd spec §3.3/§3.5)`.
- [ ] **Step 4: run — PASS**; mutation: remove the prefix → test reddens.
- [ ] **Step 5: Commit** `fix(dispatch): adjudication memos are machine-read, never SAFE (B-8)`.

### Task 3: B-6/B-9 — the research slice and unit hygiene

**Files:** Create: `deploy/systemd-user/sibyl-research.slice`.
Modify: `deploy/systemd-user/sibyl-verdict-collect.service`.
Test: `tests/unit/deploy/test_research_slice_units.py` (new; text assertions —
the repo's unit tests are file-content pins, see `tests/unit/deploy/`).

- [ ] **Step 1: failing tests** — pin: the slice file exists with
  `CPUWeight=500`; `sibyl-verdict-collect.service` contains `Slice=sibyl-research.slice`
  and `OnFailure=sibyl-alert@%N.service`; (shepherd unit assertions land in Task 9).
- [ ] **Step 2:** write the slice:

```ini
[Unit]
Description=Sibyl research-compute slice — RSI work outranks CI (bootstrap spec B-6)
[Slice]
CPUWeight=500
```

  (CI runners default `CPUWeight=100`; 500 restores the priority inversion
  measured in bootstrap §2.5 without starving the box.) Add to the collector
  unit's `[Service]`: `Slice=sibyl-research.slice`; `[Unit]`:
  `OnFailure=sibyl-alert@%N.service` with the one-line comment
  `# B-9: the collector's own failure must page — it is the fail-open layer everything else assumes`.
- [ ] **Step 3: run — PASS. Commit**
  `feat(deploy): sibyl-research.slice + collector joins it with OnFailure (B-6/B-9)`.

### Task 4: `shepherd_store.py` — jobs, adjudications, eligibility

**Files:** Create: `src/sibyl/monitoring/shepherd_store.py`.
Test: `tests/unit/monitoring/test_shepherd_store.py`.

**Interfaces (later tasks consume verbatim):**

```python
ELIGIBLE_OUTCOMES = frozenset({"TERMINAL", "HALT", "VOID"})
Identity = tuple[str, str, str, str]                      # verdict_scan.ack_key

@dataclass(frozen=True)
class ShepherdJob:
    identity: Identity; campaign: str; pr_url: str
    created_at: float; paged_at: float | None; repaged_at: float | None
    status: str                                            # "open" | "done" | "withdrawn"

@dataclass(frozen=True)
class Adjudication:
    identity: Identity; campaign: str; decided_at: float
    decision: str                                          # "adopt" | "reject" | "park" | "withdrawn" | "parse_error"
    chosen_option: str | None; pr_url: str; merge_commit_sha: str; operator_note: str

class ShepherdStore:                                       # sibling of VerdictStore, same dir
    def __init__(self, store_dir: Path) -> None: ...       # jobs_path=store_dir/"shepherd_jobs.log", adj_path=store_dir/"adjudications.log"
    def append_job(self, job: ShepherdJob) -> None: ...
    def append_page(self, identity: Identity, *, at: float, repage: bool) -> None: ...
    def append_adjudication(self, row: Adjudication) -> None: ...   # key (identity, merge_commit_sha); duplicate append = no-op
    def jobs(self) -> list[ShepherdJob]: ...               # folded: later rows override (status/page stamps)
    def adjudicated_identities(self) -> set[Identity]: ...
    def open_job_for(self, campaign: str, outcome: str) -> ShepherdJob | None:  # (campaign, class) coalescing

def eligible(verdicts, *, store: ShepherdStore, allowlist: set[Identity] | None) -> list[Verdict]:
    """actionable ∧ outcome∈ELIGIBLE_OUTCOMES ∧ id∉adjudicated ∧ id∉open-jobs (∧ id∈allowlist if set).
    NEVER consults acks."""
```

- [ ] **Step 1: failing tests** (pinned; reuse `verdict_ledger.Verdict` +
  `verdict_scan.ack_key` — never a hand-rolled tuple):
  - append/fold round-trip for both logs (reuse `_append_line`/`_read_records`
    from `verdict_store` — import, don't copy).
  - `eligible`: an actionable TERMINAL row qualifies; **an ACKED actionable row
    still qualifies** (the A7 lesson — build the fixture by writing an ack via
    `VerdictStore.append_ack` and asserting eligibility unchanged); a
    SATISFIABLE row does not; an adjudicated identity does not; an identity
    with an open job does not; allowlist intersects.
  - duplicate `(identity, merge_sha)` adjudication append is a no-op (fold count
    pinned == 1).
  - `open_job_for("RSI", "HALT")` returns the open job; a `"done"` job does not
    coalesce.
- [ ] **Step 2: FAIL. Step 3: implement** (pure; ~120 lines).
- [ ] **Step 4: PASS**; mutations: (a) make `eligible` consult acks → the acked-row
  test reddens; (b) drop the open-job exclusion → its test reddens.
- [ ] **Step 5: Commit** `feat(monitoring): shepherd store — jobs + adjudications append-logs and the eligibility predicate`.

### Task 5: `shepherd_pack.py` — manifest, budget, tripwire

**Files:** Create: `src/sibyl/monitoring/shepherd_pack.py`.
Test: `tests/unit/monitoring/test_shepherd_pack.py`.

**Interfaces:**

```python
CAMPAIGN_DOCS = {  # explicit, versioned; a campaign absent here refuses (fail closed)
  "RSI-A7": ["docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
             "docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md"],
  "RSI-A8": ["docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
             "docs/preregistration/2026-08-27-a8-regate-preregistration.md",
             "docs/preregistration/2026-08-30-a8-path-forward.md"],
}
PACK_BYTE_BUDGET = 256 * 1024
TRADING_MARKERS = ("nfl_prop_ladder_snapshots", "model_performance_series",
                   "exchanges.kalshi", "exchanges.alpaca", "festina_runs",
                   "paper_trading_state", "KALSHI_", "ALPACA_")  # enumerated, repo-checked

@dataclass(frozen=True)
class PackEntry:  path: str; sha256: str; nbytes: int
@dataclass(frozen=True)
class Pack:       campaign: str; entries: tuple[PackEntry, ...]; text: str

def assemble(campaign, verdict, artifact_paths, prior_adjudications, *, root: Path) -> Pack:
    """Reads ONLY the registry docs + the verdict's own artifacts + prior rows.
    Raises PackBudgetExceeded (never truncates) and PackContaminated (tripwire hit)."""
```

- [ ] **Step 1: failing tests:** manifest lists every source with real sha256 +
  bytes (pin against tmp fixtures); over-budget raises (fixture 300KB); a doc
  containing `"KALSHI_"` raises `PackContaminated` naming the marker + path;
  unknown campaign raises; **dry-run guard:** the A7/A8 registry docs
  themselves pass the tripwire (read the real files; this burns in false
  positives per F6 — if one legitimately trips, the marker list is wrong, fix
  the LIST in this task, never whitelist a hit silently).
- [ ] **Step 2: FAIL. Step 3: implement. Step 4: PASS**; mutation: disable the
  tripwire → contamination test reddens.
- [ ] **Step 5: Commit** `feat(monitoring): shepherd context pack — manifest, byte budget, contamination tripwire`.

### Task 6: `shepherd_memo.py` — prompt, lint, decision block

**Files:** Create: `src/sibyl/monitoring/shepherd_memo.py`.
Test: `tests/unit/monitoring/test_shepherd_memo.py`.

**Interfaces:**

```python
DECISION_FENCE = "```adjudication-decision"
def build_prompt(pack: Pack) -> str: ...        # embeds spec §3.3's 6 required sections + the fenced EMPTY decision block template
def lint_memo(text: str, *, verdict_outcome: str) -> list[str]:  # [] = clean; else human-readable violations
def parse_decision_block(text: str) -> Adjudication_fields | ParseError:  # fenced YAML-ish: decision/chosen_option/operator_note/decided_at
def option_ids(text: str) -> list[str]:          # "option-1"... parsed from '## Option (option-N):' headings
```

Lint rules (each with its own test + mutation):
- memo contains the fenced decision block and it is EMPTY (all fields blank);
- ≥2 and ≤4 `## Option` headings, each containing a fenced ```diff block
  (quoted, not applied) and a `**§9 status:**` line;
- the string "restart unchanged" (case-insensitive) appears in NO option
  heading/body — and a canned option equivalent (`same parameters`, `re-run as
  registered`) trips the lint too (pin both phrasings);
- for `verdict_outcome == "VOID"`: the memo's verdict restatement contains
  "VOID" and no option claims the existing run "passes";
- a `**Drafted-by:**` model-attribution line exists.
`parse_decision_block`: valid block round-trips (pinned); missing field →
ParseError naming it; `chosen_option` not in `option_ids` → ParseError;
`decision` outside {adopt,reject,park} → ParseError.

- [ ] **Steps 1-4 (TDD as above); Step 5: Commit**
  `feat(monitoring): shepherd memo — prompt contract, prohibitions lint, decision-block parser`.

### Task 7: bare runtime wrapper

**Files:** Create: `draft_memo()` inside `src/sibyl/monitoring/verdict_shepherd.py`
(module started here). Test: `tests/unit/monitoring/test_verdict_shepherd.py`.

```python
def draft_memo(pack: Pack, *, invoke=None) -> tuple[str, str]:
    """(memo_text, model_id). invoke=None builds ClaudeCLIClient(bare=True,
    cwd=mkdtemp(prefix='shepherd-'), and SIBYL_CLAUDE_CLI_TIMEOUT=600 for the call)
    — NEVER claude_print_invoker (spec §3.2: it cannot compose isolation).
    Asserts the response's num_turns == 1; re-lints via lint_memo; one retry on
    lint failure with the violations appended to the prompt; then raises MemoLintError.
    M1: no Ollama fallback — a runtime failure RAISES (attribution over availability)."""
```

- [ ] **Step 1: failing tests** (inject `invoke` fakes): lint-clean memo returns
  `(text, model)`; lint-dirty then clean = one retry, prompt2 contains the
  violation text (pinned); lint-dirty twice raises; **isolation test WITHOUT
  injection**: monkeypatch `ClaudeCLIClient.__init__` to record kwargs, assert
  `bare is True` and `cwd` is a fresh empty dir outside the repo, and assert
  the env override carries `SIBYL_CLAUDE_CLI_TIMEOUT=600` (this is the
  no-injection wiring test the F6 Critical demands — it reddens if anyone
  swaps in `call_llm`).
- [ ] **Steps 2-4 TDD; mutation: route through a fake `call_llm` → the
  no-injection test reddens. Step 5: Commit**
  `feat(monitoring): shepherd drafting runtime — bare-mode enforced at the constructor (F6 Critical #1)`.

### Task 8: PR + page + jobs row

**Files:** Extend `verdict_shepherd.py`. Test: same file.

```python
def open_adjudication_pr(memo, *, identity, campaign, run_git) -> str:  # returns pr_url
    """branch adjudication/<campaign>/<sha8(identity)>; writes ONLY
    docs/adjudications/<campaign>/<verdict-id>.md; gh pr create --draft.
    CRASH RECOVERY: if the branch already exists remotely, adopt it (return its
    PR url via gh pr list --head) — never open a second PR."""
def page(job, *, send=send_telegram_text) -> bool: ...   # text-only; True = confirmed
def maybe_repage(job, *, now, send) -> bool: ...          # >24h since paged_at, repaged_at None
```

- [ ] **Step 1: failing tests** (fake `run_git`/`gh` recorder, fake `send`):
  file path + branch name pinned; the commit touches exactly ONE path (recorder
  asserts the `git add` argument list == the memo path — mutation: add a second
  path → reddens); `--draft` present in the `gh pr create` argv and `--ready`
  absent anywhere; branch-exists recovery returns the existing URL and creates
  nothing; `page` returns False on send-failure and the jobs log records NO
  page stamp (counter-on-confirmed-send — mutation: stamp before send →
  reddens); `maybe_repage` fires at 24h01m, not at 23h59m (both pinned), and
  never twice.
- [ ] **Steps 2-4 TDD. Step 5: Commit**
  `feat(monitoring): shepherd PR + bounded paging — one PR per identity, stamps only on confirmed send`.

### Task 9: the ledger writer (merged-PR poll)

**Files:** Extend `verdict_shepherd.py`. Test: same file.

```python
def poll_merged_adjudications(store, *, gh_json) -> list[Adjudication]:
    """gh_json = parsed `gh pr list --state merged --json number,url,mergeCommit,files,body`
    scoped to docs/adjudications/. For each merged PR not yet in the ledger:
    parse_decision_block(body-of-memo-file at merge SHA — use the PR body copy the
    agent mirrors into the PR description at open time, so the poll needs no checkout);
    valid → Adjudication row; malformed → decision='parse_error' row AND a page.
    `gh pr list --state closed` minus merged → 'withdrawn' rows."""
```

- [ ] **Step 1: failing tests** (fixture gh JSON modeled on real `gh pr view --json`
  shapes): valid block → row with pinned fields incl. `merge_commit_sha`;
  duplicate poll → fold count still 1; malformed block → `parse_error` row +
  `send` called once (pinned text contains the PR url); closed-unmerged →
  `withdrawn` row and the identity is NO LONGER eligible (integration with
  Task 4's predicate, pinned); **ordering-gate fixture**: the test module's
  docstring names this as the fixture suite the spec requires green BEFORE any
  real adjudication PR merges.
- [ ] **Steps 2-4 TDD; mutation: skip malformed rows silently → the parse-error
  test reddens. Step 5: Commit**
  `feat(monitoring): adjudication ledger writer — merged-PR poll, parse-error pages, withdrawn state`.

### Task 10: the tick, CLI, units, N1 controls

**Files:** Extend `verdict_shepherd.py`; modify `src/sibyl/cli/monitor_cli.py`
(add `verdict-shepherd` beside `verdict-collect`, same flag shape:
`--root/--store-dir` + `--allowlist a7,a8` + `--general` OFF by default);
create `deploy/systemd-user/sibyl-verdict-shepherd.{service,timer}`.
Tests: `test_verdict_shepherd.py` + `tests/unit/deploy/test_research_slice_units.py`.

```python
def tick(root, store_dir, *, allowlist, now, send, gh_json, run_git, invoke) -> TickStats:
    # 1 poll_merged_adjudications → append rows        (writer runs FIRST: a merge
    #                                                    since last tick must close its job)
    # 2 eligible(scan verdicts, store, allowlist)
    # 3 per (campaign,outcome): open job? → refresh PR (comment), no page
    # 4 else: pack → draft_memo → open PR → jobs row → page
    # 5 maybe_repage over open jobs
```

- [ ] **Step 1: failing tests:**
  - full-tick happy path with all fakes: one eligible TERMINAL row → exactly one
    PR, one page, one jobs row (stats pinned `TickStats(prs=1, pages=1, ...)`).
  - **N1 null-test:** the A7-shaped fixture (outcome=TERMINAL, headline
    containing `terminal_non_powerable`, **pre-acked via `append_ack`**) fires;
    static assertion `"systemctl" not in Path(verdict_shepherd.__file__).read_text()`
    and no `subprocess` import outside the git/gh seams (module-source scan test).
  - **negative controls:** a `SATISFIABLE` row → no PR; an adjudicated identity
    → no PR (both pinned `prs=0`).
  - **restart drill:** run `tick` twice on identical state → second tick
    `prs=0, pages=0`; kill-between simulation (jobs row absent, branch exists)
    → adoption, no second PR.
  - **collector-independence invariant:** the collector's `_deliver` fires on a
    store where the shepherd module was never imported (import-graph assertion:
    `verdict_collector` module has no reference to `verdict_shepherd`).
  - unit-file pins: shepherd service has `Slice=sibyl-research.slice`,
    `SuccessExitStatus=42`, `OnFailure=sibyl-alert@%N.service`,
    `MemoryMax=512M`, `TimeoutStartSec=900`, timer `OnCalendar=*:0/15` +
    NO `Persistent=true` (hour-bucket lesson does not apply, but a boot pile-up
    re-page does).
- [ ] **Steps 2-4 TDD (unit files modeled on the collector's, comments carrying
  the spec §refs). Step 5: Commit**
  `feat(monitoring): the shepherd tick + CLI + units — writer-first ordering, N1 controls, M1 allowlist`.

### Task 11: §7 annotation + TODOS

**Files:** Modify `scripts/rsi_a7_collect.py` (top of `main`); extend
`verdict_shepherd.py` with `pending_summary(store_dir) -> str | None`.
Test: `test_verdict_shepherd.py`.

- [ ] **Step 1: failing tests:** `pending_summary` returns
  `"2 unadjudicated verdict(s): RSI-A7 TERMINAL (PR <url>), RSI-A8 VOID (no PR yet)"`
  (format pinned) and `None` when clean; **fail-open test:** a store_dir that
  raises on read → the launch-site helper returns the literal
  `"verdict annotation unavailable"` and never raises (mutation: let the
  exception propagate → reddens).
- [ ] **Step 2-4 TDD;** the `rsi_a7_collect.py` call is
  `print(annotation_line or "")` inside `try/except Exception` printing the
  unavailable literal — three lines, before any collection begins, never
  blocking.
- [ ] **Step 5:** `TODOS.md` — new `VS-1 (P3)`: weekly pull-failure audit agent
  (grep for verdict-like artifacts with no push subscriber; file fix-PRs) —
  deferred per spec §7. `VS-2 (P3)`: general (non-allowlist) shepherd
  eligibility flag flip, gated on the §6 system bars.
- [ ] **Step 6: Commit** `feat(rsi): launch-site adjudication annotation (fail-open) + VS TODOS`.

### Task 12: docs sync + deploy checklist

**Files:** `CLAUDE.md` (one module-map sentence appended to the monitoring row),
`docs/KEY_CLASSES.md` (entries for the four new modules — behavior claims only
as implemented), `deploy/README.md` (the new slice + shepherd pair, and the
collector's Slice/OnFailure change), `docs/SESSION_LOG.md` (session entry),
`src/sibyl/monitoring/README.md` (component-table rows).

- [ ] **Step 1:** write all five; run `just stats` (expect +4 src files → run
  `sync_stats --apply` if drift).
- [ ] **Step 2:** the DEPLOY CHECKLIST (executed by the controller/operator on
  gmk after merge, recorded in SESSION_LOG):
  1. `git pull` → `sync_user_units.sh` → `daemon-reload`.
  2. Enable `sibyl-verdict-shepherd.timer`; verify both units joined
     `sibyl-research.slice` (`systemctl --user show -p Slice`).
  3. **Ledger-writer fixture green BEFORE any adjudication PR merges** (spec
     §3.5 ordering gate — CI test from Task 9 is the proof).
  4. Run one manual shepherd tick with `--allowlist a7,a8` → expect two draft
     PRs + two pages; **operator step B-3 alongside:** mark #1948 ready,
     `just safe-merge 1948`.
  5. Close flood issues #2044 #2043 #2034 #2023 #2002 #1936 #1987 referencing
     the B-4 PR (retro-coalescence, explicit).
- [ ] **Step 3: Commit** `docs(shepherd): module map, KEY_CLASSES, deploy notes, session log`.

---

## Self-review notes (writing-plans checklist)

- **Spec coverage:** §3.1→T4/T10 · §3.2→T5/T7 · §3.3→T6/T8 (+T2 fence) ·
  §3.4→T8/T10 (+T3 B-9) · §3.5→T9 (+gate in T10 ordering & T12 checklist) ·
  §3.6→argv/authority tests T7/T8 · §4→T1/T2/T3 (B-3 = operator step, T12) ·
  §5→T10 allowlist + T12 checklist step 4 · §6→N1/negative/restart/isolation
  tests T7/T10 · §7→T11 · §8/§9→non-goals enforced by absence + T2.
- **Type consistency:** `Identity`/`ShepherdJob`/`Adjudication`/`Pack` defined
  once in T4/T5 and consumed by name in T7-T11.
- **No placeholders:** every step carries code or a pinned assertion; the two
  under-determined internals (B-4 build-path rewiring, gh JSON shapes) instruct
  the implementer to read the named module FIRST and pin what they find — with
  the tests already fixed by this plan.
