# Verdict Shepherd — Phase 0 + Milestone 1 Implementation Plan (v2, F7-adjudicated)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the deterministic Phase-0 residue (B-4 coalescer fix, B-8 automerge
fence, B-6/B-9 unit policy) and the Verdict Shepherd Milestone 1 (harness + A7/A8
replay pilot) exactly as specified by the F6-adjudicated spec.

**Architecture:** Four small modules under `src/sibyl/monitoring/`
(`shepherd_store`, `shepherd_pack`, `shepherd_memo`, `verdict_shepherd`) composing
the shipped substrate: `VerdictStore`/`ack_key` (identity + append idiom),
`ClaudeCliClient(bare=True)` (the ONLY sanctioned runtime), `gh` draft PRs,
`verdict_transport.TelegramTransport` (informational page). One new timer unit
inside a new `sibyl-research.slice`. Everything appends; nothing mutates; the
operator's merge is the only state transition the agent cannot make.

**Tech Stack:** Python 3.13 stdlib + existing sibyl modules; pytest with fakes
(no network, no PG, no real claude in unit tests); systemd user units.

**Spec:** `docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md` (v2,
F6-adjudicated — the binding authority; conflicts resolve against it).
**Plan provenance:** panel F7 (7 legs) + source-verified adjudication; raw legs
`.claude/handoff/2026-08-31/fleet_panel_F7_planreview_raw.md`. Nine Criticals
patched into this v2 — chiefly: the ledger writer reads the merged memo FILE
(never the PR body, which is empty by construction); two frozen-artifact fences;
Markdown-off paging; the exit contract as a tested truth table.

## Global Constraints

- **FROZEN ARTIFACTS — no task may edit:** `src/sibyl/claude_cli.py` (RSI
  instrument, sha-pinned by `rsi_a7_collect.INSTRUMENT_HASHES`; an edit forces a
  deliberate re-freeze of the A7/A8 instrument) and `scripts/rsi_a7_collect.py`
  (its own `driver_sha256` feeds a supersession refusal that would hard-block
  resumed launches).
- **Authority:** the agent may draft/stage/annotate/page only. Zero
  `gh pr merge`, zero `--ready`, zero research tickets, zero launches, zero
  prereg edits. The PR touches `docs/adjudications/<campaign>/<id>.md` and
  NOTHING else; its `--body` is a short summary + link, NEVER the memo.
- **Isolation:** headless claude ONLY via **`ClaudeCliClient`** (exact symbol —
  `ClaudeCLIClient` does not exist) with `bare=True, cwd=<fresh tmpdir>`;
  `SIBYL_CLAUDE_CLI_TIMEOUT=600` set in the env BEFORE construction (the client
  reads it in `__init__`, not as a kwarg); NEVER `claude_print_invoker.call_llm`.
  Turn guarantee = bare mode's own internal `num_turns != 1` raise (pinned by an
  injected `{"num_turns": 2}` envelope → RuntimeError); a MISSING `num_turns`
  does not raise — recorded residual, not closed here.
- **Store discipline:** `shepherd_jobs.log` and `adjudications.log` are
  append-only via the store's own `_append_line` idiom; the shepherd NEVER
  writes `verdicts.log` or `acks.log` (path-asserted in tests); `acks.log`
  NEVER gates eligibility.
- **Identity:** `verdict_scan.ack_key(v) == (run, attempt, kind, content_sha256)`
  — quoted, not re-derived. `ELIGIBLE_OUTCOMES = frozenset({"TERMINAL", "HALT",
  "VOID"})` (closed; a new class requires a spec bump).
- **Campaign vocabulary — ONE:** `RSI-A7` / `RSI-A8` everywhere (registry keys,
  memo paths, CLI values, summaries). `campaign_of(verdict)` in T4 is the single
  mapping; `PILOT_IDENTITIES` holds the two sealed `ack_key` tuples.
- **Paging:** through `verdict_transport.TelegramTransport` (`parse_mode=None` —
  bare `send_telegram_text` defaults Markdown ON and REJECTS underscore-bearing
  headlines like `terminal_non_powerable`; the transport module documents this).
  Counters increment ONLY on confirmed send; ≤2 pages per identity, enforced in
  the STORE (`append_page` refuses a third), not only in `maybe_repage`.
- **Exit contract (truth table, tested in T10b):** `0` = clean tick, nothing
  staged · `42` = detection — a PR staged, a confirmed page, or a parse-error
  row written · `1` = breakage — pack/runtime/gh/store/transport exception. The
  unit blesses 42.
- **Tests:** pinned values, never bare inequalities; every guard gets a
  mutation check; fakes model the real API shapes (`Verdict` fields, real
  `gh pr list --json` output, `SendResult`).
- **House rules:** ruff format only files you edit; `git -C <literal path>`;
  no Co-Authored-By; per-file pytest via the worktree venv.

## File Structure

| File | Responsibility |
|---|---|
| `src/sibyl/monitoring/shepherd_store.py` (new) | jobs + adjudications append-logs, eligibility, `campaign_of`, `PILOT_IDENTITIES` |
| `src/sibyl/monitoring/shepherd_pack.py` (new) | campaign doc-set registry, manifest (path+sha256+bytes), 256KB budget, trading-marker tripwire |
| `src/sibyl/monitoring/shepherd_memo.py` (new) | prompt builder, memo lint, decision-block parser (identity-bearing fence) |
| `src/sibyl/monitoring/verdict_shepherd.py` (new; skeleton laid down in T4) | draft runtime, PR+page+refresh, ledger writer, the tick, pending summary |
| `src/sibyl/monitoring/incident_signature.py` (edit) | B-4: liveness families coalesce on membership-free keys |
| `src/sibyl/dispatch/automerge.py` (edit) | B-8: `"docs/adjudications/"` in `_MACHINE_READ_PREFIXES` |
| `src/sibyl/cli/monitor_cli.py` + `src/sibyl/cli/__init__.py` (edit) | `sibyl monitor verdict-shepherd` impl + Typer registration (registration lives in `cli/__init__.py`) |
| `scripts/rsi_launch_preflight.py` (new) | §7 annotation surface (the frozen driver is NOT touched) |
| `deploy/systemd-user/sibyl-research.slice` (new), `sibyl-verdict-shepherd.{service,timer}` (new), `sibyl-verdict-collect.service` (edit: Slice= + OnFailure=) | B-6/B-9 + the shepherd unit |
| `tests/unit/monitoring/test_shepherd_{store,pack,memo}.py`, `test_verdict_shepherd.py`, `test_incident_signature_liveness.py`; `tests/unit/dispatch/test_automerge.py` (extend); `tests/unit/deploy/test_research_slice_units.py` (new) | mirrors |
| `TODOS.md`, `docs/KEY_CLASSES.md`, `CLAUDE.md` module row, `deploy/README.md`, `docs/SESSION_LOG.md`, `src/sibyl/monitoring/README.md` | docs sync (final task) |

## Sequencing (the SDD controller's dispatch map)

- **Wave 0 (parallel ×3):** T1 ∥ T2 ∥ T3 — disjoint subsystems.
- **Wave 1 (alone):** T4 — owns every shared type AND lays down the
  `verdict_shepherd.py` skeleton (module docstring + stubbed function signatures)
  so later tasks EDIT rather than create.
- **Wave 2 (sequential):** T5 → T6 (`build_prompt` consumes `Pack`).
- **Wave 3 (STRICTLY sequential — all write `verdict_shepherd.py`):** T7 → T8 →
  T9 → T10a.
- **Wave 4 (parallel ×2):** T10b ∥ T10c.
- **Wave 5:** T11, then T12 last (its ledger-writer gate is an EXECUTED test
  command, not a docstring claim).

---

### Task 1: B-4 — the liveness families coalesce on membership-free keys

**Files:** Modify: `src/sibyl/monitoring/incident_signature.py` ONLY (the
supersede sweep needs a one-line guard here, no store/projection changes).
Test: `tests/unit/monitoring/test_incident_signature_liveness.py` (new).

**Two families, two different current defects (verified empirically):** the
CRITICAL family (`failed_units=…`) keys on the sorted unit SET — membership
churn forks signatures. The WARNING family (`unit liveness: N warning
finding(s)…`) contains no `.service` token, falls through the set-key rule
entirely, and forks on the volatile TIMER NAME instead. The fix is a
membership-free family key for both — the warning branch is a NEW anchored rule
in `template_reason`, placed with the other set-key rules BEFORE the volatile
rules.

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

def test_supersede_parse_skips_wildcard_tails():
    # the sweep's inverse must NO-OP on the new family keys, never mis-parse '*' as a unit set
    assert parse_liveness_signature("unit_liveness|||unit liveness failed_units=*") is None

def test_wildcard_and_legacy_rows_produce_no_supersessions():
    # a legacy real-set row + a new wildcard row in one family: 0 supersessions, 0 closes
    ...

def test_one_non_liveness_signature_byte_identical_through_compute_signature():
    ...  # pin a real risk_breach-style (hash, debug) pair THROUGH compute_signature
```

- [ ] **Step 2: run — FAIL**, and pin the CURRENT ("today") signature values for
  both families in the failing-test docstrings so the premise is honest (the
  critical family forks on the set; the warning family forks on the timer name
  via the volatile-token path).
- [ ] **Step 3: implement.** Add
  `canonical_liveness(reason) -> tuple[str, str] | None` (family key, detail)
  for BOTH families (reuse `_LIVENESS_PREFIX_RE`; new anchored
  `": N warning finding(s)"` rule); route `template_reason` through it BEFORE
  the volatile-token rules; occurrence detail carries membership (existing
  occurrence mechanism — coalescing groups, never drops). Supersede sweep:
  `parse_liveness_signature` returns `None` on a wildcard tail (matches its own
  documented unparseable→skip posture). The family-key collapse OBVIATES the
  sweep for new rows; legacy rows age out via TTL. Do NOT touch
  `incident_store`/projections.
- [ ] **Step 4: run — PASS**; mutations: (a) family key includes the set → first
  test reddens; (b) wildcard parse returns a set → the supersede tests redden.
- [ ] **Step 5: Commit** `fix(monitoring): liveness incidents coalesce on membership-free keys (B-4)`.
  Commit body lists the 7 live issues closed at deploy (T12 checklist —
  retro-coalescence explicit).

### Task 2: B-8 — `docs/adjudications/` is machine-read

**Files:** Modify: `src/sibyl/dispatch/automerge.py:131-139`.
Test: extend `tests/unit/dispatch/test_automerge.py` (house form at :44).

- [ ] **Step 1: failing tests** (`classify_diff` returns a **str** — `am.SAFE` /
  `am.NEEDS_HUMAN`; there is no `DiffClass` enum):

```python
def test_adjudication_memos_are_never_safe():
    assert am.classify_diff(["docs/adjudications/RSI-A8/a8-void-20260830.md"]) == am.NEEDS_HUMAN

def test_lookalike_path_outside_the_prefix_stays_safe():
    assert am.classify_diff(["docs/adjudicationsX/y.md"]) == am.SAFE
```

- [ ] **Step 2: run — FAIL** (first test; path classifies SAFE today).
- [ ] **Step 3:** add `"docs/adjudications/"` to `_MACHINE_READ_PREFIXES` with
  `# adjudication memos: machine-parsed decision blocks (verdict-shepherd spec §3.3/§3.5)`.
- [ ] **Step 4: run — PASS**; mutation: remove the prefix → first test reddens.
- [ ] **Step 5: Commit** `fix(dispatch): adjudication memos are machine-read, never SAFE (B-8)`.

### Task 3: B-6/B-9 — the research slice and unit hygiene

Unchanged from v1 (F7 refuted the `sibyl-alert@` objection — the template exists
in both scopes with three existing user-scope consumers):

- [ ] **Step 1: failing file-content-pin tests** (`tests/unit/deploy/` style):
  slice exists with `CPUWeight=500`; collector unit contains
  `Slice=sibyl-research.slice` and `OnFailure=sibyl-alert@%N.service`.
- [ ] **Step 2:** write `deploy/systemd-user/sibyl-research.slice`:

```ini
[Unit]
Description=Sibyl research-compute slice — RSI work outranks CI (bootstrap spec B-6)
[Slice]
CPUWeight=500
```

  Collector `[Service]` gains `Slice=sibyl-research.slice`; `[Unit]` gains
  `OnFailure=sibyl-alert@%N.service` with
  `# B-9: the collector's own failure must page — it is the fail-open layer everything else assumes`.
- [ ] **Step 3: run — PASS. Commit**
  `feat(deploy): sibyl-research.slice + collector joins it with OnFailure (B-6/B-9)`.

### Task 4: `shepherd_store.py` — types, ledgers, eligibility, skeleton

**Files:** Create: `src/sibyl/monitoring/shepherd_store.py` AND the
`src/sibyl/monitoring/verdict_shepherd.py` SKELETON (module docstring + `def`
stubs raising NotImplementedError for `draft_memo`, `open_adjudication_pr`,
`refresh_pr`, `page`, `maybe_repage`, `poll_merged_adjudications`, `tick`,
`pending_summary` — so waves 2-4 edit, never create).
Test: `tests/unit/monitoring/test_shepherd_store.py`.

**Interfaces (later tasks consume these names verbatim):**

```python
ELIGIBLE_OUTCOMES = frozenset({"TERMINAL", "HALT", "VOID"})
Identity = tuple[str, str, str, str]                      # verdict_scan.ack_key

# The single campaign mapping (ONE vocabulary: "RSI-A7" / "RSI-A8"):
def campaign_of(v: Verdict) -> str | None:
    """run 'rsi_run4' + attempt containing 'a7'/'a8' (case-insensitive; the sealed
    layouts are data/research/rsi_run4/<attempt>) -> 'RSI-A7'/'RSI-A8'; else None.
    The implementer MUST verify the two sealed rows' actual run/attempt strings on
    gmk's verdicts.log and pin THOSE in the tests (fetch via ssh read-only)."""

PILOT_IDENTITIES: dict[str, Identity] = {"a7": <sealed A7 ack_key>, "a8": <sealed A8 ack_key>}
# filled by the implementer from the same gmk read; tests pin the literal tuples.

@dataclass(frozen=True)
class ShepherdJob:
    identity: Identity; campaign: str; outcome: str; pr_url: str
    created_at: float; paged_at: float | None; repaged_at: float | None
    status: str                                            # "open" | "done" | "withdrawn"

@dataclass(frozen=True)
class Adjudication:
    identity: Identity; campaign: str; decided_at: float
    decision: str                                          # "adopt" | "reject" | "park" | "withdrawn" | "parse_error"
    chosen_option: str | None; pr_url: str; merge_commit_sha: str; operator_note: str

EXCLUDING_DECISIONS = frozenset({"adopt", "reject", "park", "withdrawn"})
# parse_error does NOT exclude: a corrected memo must be able to re-enter.

class ShepherdStore:                                       # store_dir = the VerdictStore dir
    def __init__(self, store_dir: Path) -> None: ...       # jobs: store_dir/"shepherd_jobs.log"; adj: store_dir/"adjudications.log"  (filenames pinned)
    def append_job(self, job: ShepherdJob) -> None: ...    # also how T9 closes: append same identity with status="done"/"withdrawn"
    def append_page(self, identity: Identity, *, at: float, kind: Literal["initial", "repage"]) -> None: ...
        # REFUSES (raises PageCapExceeded) a third confirmed page or a duplicate kind — the ≤2 cap lives HERE
    def append_adjudication(self, row: Adjudication) -> None: ...   # dupe (identity, merge_commit_sha) = no-op
    def jobs(self) -> list[ShepherdJob]: ...               # folded: later rows override
    def jobs_for_pr(self, pr_url: str) -> list[ShepherdJob]: ...
    def adjudications(self, campaign: str | None = None) -> list[Adjudication]: ...
    def adjudicated_identities(self) -> set[Identity]: ...  # ONLY decisions in EXCLUDING_DECISIONS
    def open_job_for(self, campaign: str, outcome: str) -> ShepherdJob | None: ...

def eligible(verdicts: list[Verdict], *, store: ShepherdStore,
             allowlist: set[Identity] | None) -> list[Verdict]:
    """actionable ∧ outcome∈ELIGIBLE_OUTCOMES ∧ campaign_of(v) is not None
    ∧ id∉adjudicated ∧ id∉open-jobs (∧ id∈allowlist if set). NEVER consults acks."""
```

- [ ] **Step 1: failing tests** (reuse `verdict_ledger.Verdict` +
  `verdict_scan.ack_key`; import `_append_line`/`_read_records` from
  `verdict_store`, don't copy):
  - append/fold round-trips for both logs, `outcome` field pinned in the job
    round-trip; the two filenames pinned verbatim.
  - `eligible`: actionable TERMINAL qualifies; **an ACKED actionable row still
    qualifies** (fixture writes a real ack via `VerdictStore.append_ack`);
    SATISFIABLE no; adjudicated-by-`adopt` no; adjudicated-by-`parse_error`
    **YES** (re-entry pinned); open-job no; a `"done"` job does not block;
    allowlist intersects on `PILOT_IDENTITIES` literals; `campaign_of(None-case)`
    excluded.
  - `append_page`: initial then repage OK; third → `PageCapExceeded`; duplicate
    `initial` → `PageCapExceeded`.
  - duplicate `(identity, merge_sha)` adjudication fold count == 1.
  - **store-discipline path-assert:** after every ShepherdStore operation in the
    suite, `verdicts.log`/`acks.log` mtimes are unchanged (spec §3.1 MUST).
- [ ] **Step 2: FAIL. Step 3: implement** (pure; note in the docstring that
  `ShepherdStore(store_dir)` deliberately differs in shape from
  `VerdictStore(verdicts_path, acks_path)`).
- [ ] **Step 4: PASS**; mutations: (a) eligible consults acks → acked test
  reddens; (b) drop open-job exclusion → its test reddens; (c) let
  `parse_error` exclude → the re-entry test reddens.
- [ ] **Step 5: Commit** `feat(monitoring): shepherd store — types, ledgers, page cap, eligibility (+ verdict_shepherd skeleton)`.

### Task 5: `shepherd_pack.py` — manifest, budget, tripwire

As v1, with F7 edits (types + boundary pins). Interfaces:

```python
CAMPAIGN_DOCS: dict[str, list[str]] = {
  "RSI-A7": ["docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
             "docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md"],
  "RSI-A8": ["docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
             "docs/preregistration/2026-08-27-a8-regate-preregistration.md",
             "docs/preregistration/2026-08-30-a8-path-forward.md"],
}
PACK_BYTE_BUDGET = 256 * 1024
TRADING_MARKERS = ("nfl_prop_ladder_snapshots", "model_performance_series",
                   "exchanges.kalshi", "exchanges.alpaca", "festina_runs",
                   "paper_trading_state", "KALSHI_", "ALPACA_")

@dataclass(frozen=True)
class PackEntry:  path: str; sha256: str; nbytes: int
@dataclass(frozen=True)
class Pack:       campaign: str; entries: tuple[PackEntry, ...]; text: str

def assemble(campaign: str, verdict: Verdict, artifact_paths: Sequence[Path],
             prior_adjudications: list[Adjudication], *, root: Path) -> Pack: ...
```

**Measured headroom warning for the implementer:** the A7 registry docs total
~151 KB and A8's ~163 KB of the 256 KB budget BEFORE artifacts — the budget is
real, not theoretical; if a pilot pack legitimately exceeds it, raise the budget
constant deliberately in that task's review, never truncate.

- [ ] **Step 1: failing tests:** manifest sha256+bytes pinned on tmp fixtures;
  **boundary pins: total 262,144 bytes passes, 262,145 raises** (a 300 KB
  fixture cannot tell `>` from `>=`); `"KALSHI_"` fixture →
  `PackContaminated(marker, path)`; unknown campaign raises; dry-run guard: the
  REAL A7/A8 registry docs pass the tripwire (adjudicator pre-verified: 0 hits
  across all four — if one ever trips legitimately, fix the LIST, never
  whitelist silently). Minor hardening: an `artifact_path` outside `root`
  (absolute/`..`) raises.
- [ ] **Steps 2-4 TDD; mutation: disable tripwire → contamination test reddens.**
- [ ] **Step 5: Commit** `feat(monitoring): shepherd context pack — manifest, byte budget, contamination tripwire`.

### Task 6: `shepherd_memo.py` — prompt, lint, identity-bearing decision block

As v1 plus F7 edits. **Lifecycle in one sentence:** the block is linted EMPTY at
draft time and parsed FILLED at merge time — two different moments, no
contradiction. **The fenced block carries the identity** so T9 can reconstruct
`Adjudication.identity` without side channels:

```
```adjudication-decision
run: <v.run>
attempt: <v.attempt>
kind: <v.kind>
content_sha256: <v.content_sha256>
decision:
chosen_option:
operator_note:
decided_at:
```⠀
```

`parse_decision_block` requires all four identity fields and returns them as the
`Identity` tuple; T6's template, T8's write, and T9's parse pin the identical
field list.

Lint rules (each with test + mutation) — v1's set PLUS the §3.3 completeness
set: a fired-criterion section quoting measured-value-vs-registered-bar; a
consequence table whose header row contains `power`, `bias budget`, `precedent`,
`cost`; a recommendation section; option ids unique.

- [ ] **Steps 1-4 TDD; Step 5: Commit**
  `feat(monitoring): shepherd memo — prompt contract, completeness lint, identity-bearing decision block`.

### Task 7: bare runtime wrapper (edits `verdict_shepherd.py` stub)

```python
def draft_memo(pack: Pack, *, invoke=None) -> tuple[str, str]:
    """(memo_text, model_id). invoke=None: set os.environ['SIBYL_CLAUDE_CLI_TIMEOUT']='600'
    (save/restore in finally), THEN construct ClaudeCliClient(bare=True,
    cwd=mkdtemp(prefix='shepherd-')) — the client reads the timeout in __init__.
    tmpdir removed in finally (shutil.rmtree). Bare mode's internal num_turns!=1
    check is the turn guarantee (a MISSING num_turns does not raise — recorded).
    lint_memo → one retry with violations appended → MemoLintError.
    M1: no Ollama fallback — a runtime failure RAISES."""
```

- [ ] **Step 1: failing tests:** injected-fake happy/retry/raise (retry prompt2
  contains the violation text, pinned); **no-injection isolation test**:
  monkeypatch `ClaudeCliClient.__init__` (exact symbol) to record kwargs AND
  snapshot `os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"]` inside the recorder —
  assert `bare is True`, `cwd` is a fresh empty non-repo dir, env == "600";
  turn-guarantee pin: injected envelope `{"num_turns": 2}` → RuntimeError;
  tmpdir removed after both success and failure paths.
- [ ] **Steps 2-4 TDD; mutation: route through a fake `call_llm` → the
  no-injection test reddens. Step 5: Commit**
  `feat(monitoring): shepherd drafting runtime — bare-mode enforced at the constructor (F6 Critical #1)`.

### Task 8: PR + page + refresh (edits `verdict_shepherd.py`)

```python
def open_adjudication_pr(memo_text: str, *, identity, campaign, outcome, run_git) -> str:
    """WRITES docs/adjudications/<campaign>/<verdict-id>.md = memo_text (this task
    owns the file write — T7 only returns text); branch
    adjudication/<campaign>/<sha8(identity)>; gh pr create --draft with --body =
    a SHORT summary + memo path + page hint (NEVER the memo — the body is not the
    parse source and GitHub caps bodies at 64KB).
    CRASH RECOVERY: remote branch exists → adopt (gh pr list --head), never a second PR."""
def refresh_pr(job: ShepherdJob, verdict: Verdict, *, run_gh) -> None:
    """(campaign,outcome) coalescing surface: upsert ONE marker comment
    ('<!-- shepherd-coalesce -->' + new verdict identity) — edit in place if the
    marker comment exists, never a second comment, never a page."""
def page(job, verdict, *, transport=None) -> bool:        # transport=None → TelegramTransport()
    """parse_mode=None ALWAYS (Markdown would reject 'terminal_non_powerable').
    Returns confirmed bool from SendResult; caller stamps via store.append_page
    ONLY on True."""
def maybe_repage(job, *, now, transport) -> bool:
    """paged_at set ∧ >24h ∧ repaged_at None → repage. paged_at None ∧ created_at
    >24h old → the INITIAL page is still due (a failed first send must not strand
    the verdict) — counts as kind='initial'."""
```

- [ ] **Step 1: failing tests** (fake `run_git`/`run_gh` recorders, fake
  transport): written file content == memo_text (pinned); `git add` argv ==
  [memo path] only (mutation: second path → reddens); `--draft` present,
  `--ready` absent anywhere, `--body` does NOT contain the decision fence
  (mutation: mirror the memo into the body → reddens); branch-exists recovery
  creates nothing; `page` uses `parse_mode=None` with an underscore-bearing
  headline fixture (`terminal_non_powerable`) and returns False on
  `SendResult(ok=False)` with NO stamp; `refresh_pr` two calls → exactly one
  comment create + one comment edit; `maybe_repage` truth table: (paged 24h01m,
  not repaged) → repage; (paged 23h59m) → nothing; (never paged, created 25h
  ago) → INITIAL page due; never a third page (store raises).
- [ ] **Steps 2-4 TDD. Step 5: Commit**
  `feat(monitoring): shepherd PR, coalescing refresh, Markdown-off paging with durable ≤2 cap`.

### Task 9: the ledger writer — reads the merged memo FILE (edits `verdict_shepherd.py`)

**The F7 Critical #1 fix: the PR body is EMPTY by construction (T6 lints the
draft's block empty; the operator fills the block in the memo FILE via the
GitHub UI before merging). The writer therefore reads the FILE at the merge
SHA — never the body.**

```python
def poll_merged_adjudications(store, *, list_prs, read_merged_memo, transport) -> list[Adjudication]:
    """list_prs(state) -> parsed `gh pr list --state <merged|closed>
    --json number,url,mergeCommit,files,body,closedAt --limit 100` (fields verified
    on gh 2.98; pr list has NO path filter — filter client-side to files under
    docs/adjudications/, and assert EXACTLY ONE memo file per PR).
    read_merged_memo(owner_repo, path, sha) -> str backed by
    `gh api repos/{owner}/{repo}/contents/{path}?ref={mergeCommit.oid}` (base64) —
    no checkout, the plan's original rationale survives.
    valid block → Adjudication row (identity FROM the block's four fields);
    malformed → decision='parse_error' row AND one page via store.append_page
    (same ≤2 cap); closed-minus-merged → 'withdrawn' rows.
    JOB CLOSURE (F7 #4): for every row appended, also append
    ShepherdJob(..., status='done'|'withdrawn') for each store.jobs_for_pr(pr_url)."""
```

- [ ] **Step 1: failing tests** (fixture gh JSON modeled on REAL `gh pr list
  --json` output shapes): valid filled block in the FILE fixture + EMPTY body →
  row pinned incl. `merge_commit_sha` and identity reconstructed from the block
  (**the discriminator: this test reddens if the impl parses `body`**);
  duplicate poll fold == 1; malformed file block → `parse_error` row + one page
  (text contains PR url) routed through `append_page`; closed-unmerged →
  `withdrawn` row AND the identity no longer eligible AND
  `open_job_for(...) is None` after (job closure pinned); after a merged
  fixture, a NEW identity of the same (campaign,outcome) takes the pack→PR path
  (coalescing released — F7 #4's second pin); two memo files in one PR →
  refused loudly.
- [ ] **Steps 2-4 TDD; mutations: (a) parse body instead of file → discriminator
  reddens; (b) skip malformed silently → reddens; (c) drop job closure → the
  released-coalescing test reddens. Step 5: Commit**
  `feat(monitoring): adjudication ledger writer — merged-FILE parse, job closure, withdrawn state`.

### Task 10a: the tick (edits `verdict_shepherd.py`)

```python
@dataclass(frozen=True)
class TickStats:                       # FULL field set — no '...' anywhere
    polled_rows: int; eligible: int; prs: int; refreshed: int
    pages: int; repages: int; parse_errors: int; errors: int
    max_stage_latency_s: float | None  # eligibility→PR-staged, from the ledger's raw _at stamps

def tick(root, store_dir, *, allowlist, now, transport, list_prs, read_merged_memo,
         run_git, run_gh, invoke) -> TickStats:
    # 0 single-runner lock: store_dir/".shepherd.lock" (VerdictStore try_lock idiom);
    #   held → clean skip, exit 0, ZERO gh/claude/telegram calls
    # 1 poll_merged_adjudications  (WRITER FIRST — a merge since last tick must
    #   close its job before eligibility is computed)
    # 2 eligible(...)
    # 3 per (campaign,outcome): open job → refresh_pr, no page
    # 4 else (AT MOST ONE draft per tick — 600s×retry×2 would blow any sane
    #   timeout; the 15-min cadence catches the next identity):
    #   pack → draft_memo → open_adjudication_pr → append_job → page
    #   PER-IDENTITY containment: PackBudgetExceeded/PackContaminated/MemoLintError
    #   → no PR/job/page, errors+=1, identity stays eligible, ONE page per
    #   identity about the failure (≤2 cap shared), tick exit maps to 1
    # 5 maybe_repage over open jobs
```

- [ ] **Step 1: failing tests:**
  - happy path: one eligible TERMINAL row → `TickStats(polled_rows=0, eligible=1,
    prs=1, refreshed=0, pages=1, repages=0, parse_errors=0, errors=0,
    max_stage_latency_s=<pinned>)`.
  - **writer-first DISCRIMINATOR (F7 #12):** a merged PR for identity A AND a
    new eligible verdict B in one tick; a shared call recorder pins the
    adjudication append strictly BEFORE `gh pr create`; mutation: swap tick
    steps 1↔2 → reddens.
  - **N1 null-test:** A7-shaped fixture (TERMINAL, `terminal_non_powerable`
    headline, PRE-ACKED via `append_ack`) fires; module-source scan: no
    `systemctl`, no `subprocess` import outside the injected seams.
  - negative controls: SATISFIABLE → prs=0; adjudicated → prs=0.
  - restart drill: twice-idempotent; kill-between (job row absent, branch
    exists) → adoption, no second PR.
  - one-draft-per-tick: TWO eligible identities → prs=1 on tick one, prs=1 on
    tick two.
  - per-identity containment: an over-budget pack → `errors=1, prs=0`, identity
    still eligible next tick, one failure page.
  - lock: a second tick under a held lock → all-zero stats, recorder proves
    zero external calls.
  - collector-independence: import-graph assertion (`verdict_collector` has no
    reference to `verdict_shepherd`).
- [ ] **Steps 2-4 TDD. Step 5: Commit**
  `feat(monitoring): the shepherd tick — writer-first (discriminated), lock, containment, one draft per tick`.

### Task 10b: CLI + exit contract

**Files:** `src/sibyl/cli/monitor_cli.py` (impl) + `src/sibyl/cli/__init__.py`
(the Typer registration lives HERE, beside `verdict-collect` at ~:1493 —
`raise typer.Exit(impl(...))`). Flags mirror `verdict-collect`
(`--root/--store-dir`) + `--allowlist a7,a8` (resolved via `PILOT_IDENTITIES`)
+ `--general` (default OFF) + `--pending` (print `pending_summary` and exit 0 —
T11's surface).

- [ ] **Step 1: failing `CliRunner` tests — the exit-contract truth table:**
  clean tick (nothing staged) → exit 0; a tick that staged a PR or confirmed a
  page or wrote a parse-error row → exit 42; an injected pack/gh/transport
  exception → exit 1. Mutation: return 0 on a detection → reddens.
- [ ] **Steps 2-4 TDD. Step 5: Commit**
  `feat(cli): sibyl monitor verdict-shepherd — 0/42/1 truth table tested`.

### Task 10c: unit files

`deploy/systemd-user/sibyl-verdict-shepherd.{service,timer}` modeled on
`sibyl-anomaly-triage.service` (the house `Type=oneshot` + `SuccessExitStatus=42`
exemplar) + pins in `tests/unit/deploy/test_research_slice_units.py`:
`Slice=sibyl-research.slice` · `SuccessExitStatus=42` ·
`OnFailure=sibyl-alert@%N.service` · `MemoryMax=512M` (comment: UNMEASURED —
record first gmk tick's peak RSS per T12 checklist; the node `claude` child is
the unknown) · `TimeoutStartSec=1500` (comment with the arithmetic: one draft =
600s call + one lint retry = 1200s + overhead; one draft per tick by
construction) · timer `OnCalendar=*:0/15` (house form — `sibyl-anomaly-triage`
et al.) · NO `Persistent=true` · comment noting blessed 42 is journal/artifact-
observable, not `show`-observable, without `RemainAfterExit` (house-consistent;
the artifact is the channel).

- [ ] **TDD as file-content pins. Commit**
  `feat(deploy): sibyl-verdict-shepherd units — research slice, blessed 42, measured-later memory cap`.

### Task 11: launch preflight + TODOS (frozen driver untouched)

**Files:** Create `scripts/rsi_launch_preflight.py` (NEW — spec §7's "launch
tooling" surface; `scripts/rsi_a7_collect.py` is sha-frozen: its
`driver_sha256` feeds a supersession refusal, so it is NOT touched). Extend
`verdict_shepherd.pending_summary`.

```python
# scripts/rsi_launch_preflight.py — run BEFORE any research launch command.
# Prints pending unadjudicated verdicts (read-only, fail-open) and ALWAYS exits 0.
def main() -> int:
    try:
        line = pending_summary(store_dir=DEFAULT_STORE)
        print(line or "no unadjudicated verdicts")
    except Exception:
        print("verdict annotation unavailable")
    return 0
```

- [ ] **Step 1: failing tests:** `pending_summary` format pinned
  `"2 unadjudicated verdict(s): RSI-A7 TERMINAL (PR <url>), RSI-A8 VOID (no PR yet)"`
  / `None` when clean (uses `ShepherdJob.outcome` — available since T4);
  preflight fail-open: raising store → the literal
  `"verdict annotation unavailable"`, exit 0 (mutation: propagate → reddens).
- [ ] **Step 2-4 TDD. Step 5:** `TODOS.md`: `VS-1 (P3)` weekly pull-failure
  audit agent · `VS-2 (P3)` general eligibility flag flip gated on §6 system
  bars · `VS-3 (P3)` `num_turns`-missing NULL hole in the frozen client —
  close at the next deliberate instrument re-freeze.
- [ ] **Step 6: Commit** `feat(rsi): launch preflight annotation (fail-open, frozen driver untouched) + VS TODOS`.

### Task 12: docs sync + deploy checklist

As v1, plus F7 additions:

- [ ] **Step 1:** CLAUDE.md monitoring-row sentence · KEY_CLASSES entries
  (as-implemented) · deploy/README (slice + shepherd pair + collector change) ·
  SESSION_LOG entry · monitoring/README rows · `just stats` (+5 src files).
- [ ] **Step 2: DEPLOY CHECKLIST** (controller/operator on gmk, recorded in
  SESSION_LOG):
  1. `git pull` → `sync_user_units.sh` → `daemon-reload`.
  2. Enable `sibyl-verdict-shepherd.timer`; verify BOTH units' `Slice`
     (`systemctl --user show -p Slice`).
  3. **Ledger-writer fixtures green BEFORE any adjudication PR merges** — run
     the exact command: `pytest tests/unit/monitoring/test_verdict_shepherd.py -k poll -q`.
  4. One manual tick `--allowlist a7,a8` → expect ONE draft PR + page (tick 1)
     then the second on tick 2; **record peak RSS** of the service
     (`systemctl --user show -p MemoryPeak`) into the unit comment if ≠512M-safe.
  5. Operator B-3 alongside: mark #1948 ready, `just safe-merge 1948`.
  6. Close flood issues #2044 #2043 #2034 #2023 #2002 #1936 #1987 referencing
     the B-4 PR (retro-coalescence, explicit).
  7. `scripts/rsi_launch_preflight.py` smoke: prints the two pending
     adjudications.
- [ ] **Step 3: Commit** `docs(shepherd): module map, KEY_CLASSES, deploy notes, session log`.

---

## Self-review notes (writing-plans checklist)

- **Spec coverage:** unchanged map from v1, now with the F7 additions: exit
  contract → T10b (tested); refresh mechanism → T8 `refresh_pr`; page cap →
  T4 store-level; §6 latency bar → T10a `max_stage_latency_s`; §7 → T11 via a
  NEW preflight script (frozen driver fenced).
- **Type consistency:** `Identity`/`ShepherdJob(outcome)`/`Adjudication`/
  `EXCLUDING_DECISIONS`/`campaign_of`/`PILOT_IDENTITIES` defined once (T4),
  `Pack` (T5), fence schema (T6) — consumed by name in T7-T11; `TickStats`
  fully enumerated (T10a).
- **Frozen-artifact fence:** `claude_cli.py` and `rsi_a7_collect.py` named in
  Global Constraints; no task's file list touches either.
- **No placeholders:** the two gmk-sourced literals (`PILOT_IDENTITIES`, the
  sealed run/attempt strings) are explicit read-then-pin steps with the ssh
  command implied read-only; everything else carries code or pinned assertions.
