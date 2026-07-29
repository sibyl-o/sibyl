# v1.1 M5 Continuous-Green Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make M5 prove that measurement health remained continuously green
for a full 24 hours, supported by hourly health samples and 24 successful,
distinct hourly settlement-reconciler receipts.

**Architecture:** A small typed evidence module converts the existing
`MeasurementHealthReport` and reconciler summaries into append-only,
flock-protected JSONL records. A pure trailing-window evaluator treats every
warning, degraded/error payload, failed reconciliation, malformed row, stale
sample, or sampling gap as a break in the green run. The release shell delegates
M5 to this Python verifier instead of interpreting one portal response. The
verifier also binds the complete qualifying evidence suffix to one deployed
host and Git SHA.

**Tech Stack:** Python 3.13, stdlib `dataclasses`/`datetime`/`fcntl`/`json`,
pytest, JSONL, Bash, systemd user units, PostgreSQL-backed measurement health.

**Depends on:** `2026-07-27-v11-campaign-look-integrity.md` **Task 7**, which
creates the shared release harness (`src/sibyl/release/`,
`tests/unit/scripts/conftest.py`, and the per-gate dispatch convention in
`verify_release_criteria.sh`). Tasks 1–3 below are self-contained and may be
implemented before that lands; **Task 4 cannot be started until it does.**

## Global Constraints

- Reconcile hourly at `HH:35`.
- Sample measurement health hourly at `HH:45`.
- M5 requires at least 25 valid samples spanning at least 24 hours, with no
  adjacent sample gap greater than 90 minutes.
- The latest sample must be no more than 90 minutes old at verification time.
- Each sample's underlying report must be no more than five minutes old.
- `status in {"pass", "info"}` is necessary but not sufficient: `degraded`
  must be false, `error` must be absent, `errors` must be empty, and no nested
  FAIL or WARN finding may exist.
- A warning is still non-blocking for the portal, but it breaks the v1.1 M5
  green window.
- At least 24 eligible successful reconciler receipts must occupy 24 distinct
  expected hourly slots inside the same green sample interval. Any failed
  receipt after the interval starts breaks it.
- A counted receipt must be `domain=crypto`, `dry_run=false`, `use_api=true`,
  `trigger=systemd`, and name the reconciler service unit. Clustered manual
  runs and dry runs do not qualify.
- An eligible scheduled run starts from 0 through 300 seconds after its exact
  `HH:35` slot. Later persistent catch-ups remain audit rows but do not fill a
  slot.
- Every sample and receipt must come from one host and Git SHA, matching the
  verifier's expected production host and deployed `HEAD`.
- **This implies a 24-hour deploy hold on gmk, not a repository code freeze.**
  The comparison is against the deployed checkout's `HEAD`, so merges to `main`
  are irrelevant; only a `git pull` on the production host breaks the window.
  The hold pauses the post-merge pull/restart loop for the duration of the
  qualifying window and is lifted only after `just release-check-v11` has run.
  See design §10 and §12 step 14.
- Timestamps in the future and negative report/run ages fail closed.
- Legitimately unresolved live markets and a bounded residual backlog remain
  nonfatal. `summary.errors` or `n_api_errors > 0` is a failed reconcile.
- Evidence files are generated on gmk and are not committed.
- Spec:
  `docs/superpowers/specs/2026-07-27-v11-campaign-integrity-design.md`.

---

### Task 1: Typed append-only M5 evidence and pure window evaluation

**Files:**
- Create: `src/sibyl/monitoring/measurement_health_history.py`
- Create: `tests/unit/monitoring/test_measurement_health_history.py`
- Modify: `.gitignore`

**Interfaces:**
- Consumes: dictionaries produced by
  `MeasurementHealthReport.to_dict()` and `ReconcileSummary.as_dict()`.
- Produces:
  - `MeasurementHealthSample`
  - `ReconcilerReceipt`
  - `M5WindowVerdict`
  - `sample_from_report(report, *, sampled_at, host, git_sha) -> MeasurementHealthSample`
  - `receipt_from_summary(summary, *, started_at, completed_at, scheduled_slot,
    trigger, service_unit, use_api, host, git_sha) -> ReconcilerReceipt`
  - `append_health_sample(path, sample) -> None`
  - `append_reconciler_receipt(path, receipt) -> None`
  - `load_health_samples(path) -> list[MeasurementHealthSample]`
  - `load_reconciler_receipts(path) -> list[ReconcilerReceipt]`
  - `evaluate_m5_window(samples, receipts, *, now, expected_host,
    expected_git_sha) -> M5WindowVerdict`

- [ ] **Step 1: Write the failing green-window tests**

Create fixtures with timezone-aware UTC timestamps:

```python
def test_25_hourly_samples_and_24_scheduled_reconciles_pass() -> None:
    samples = healthy_samples(start=NOW - timedelta(hours=24), count=25)
    receipts = successful_systemd_receipts(
        slots=hourly_slots(NOW - timedelta(hours=23), count=24)
    )

    verdict = evaluate_m5_window(
        samples,
        receipts,
        now=NOW,
        expected_host="gmk",
        expected_git_sha="a" * 40,
    )

    assert verdict.status == "PASS"
    assert verdict.n_samples == 25
    assert verdict.n_successful_reconciles == 24
    assert verdict.n_distinct_reconcile_slots == 24
    assert verdict.observed_span_seconds >= 24 * 60 * 60
    assert verdict.missing_reconcile_slots == ()
    assert len(verdict.expected_reconcile_slots) == 24
    assert verdict.max_start_delay_seconds <= 300
```

Parameterize every break condition:

```python
@pytest.mark.parametrize(
    "mutation, reason",
    [
        ("status_warn", "warning"),
        ("degraded_info", "degraded"),
        ("singular_error", "error"),
        ("errors_list", "error"),
        ("nested_fail", "failing"),
        ("nested_warn", "warning"),
        ("zero_status_checks", "status check"),
        ("report_age_six_minutes", "report age"),
        ("negative_report_age", "future"),
        ("sample_in_future", "future"),
        ("two_hour_gap", "gap"),
        ("latest_two_hours_old", "latest sample"),
        ("only_24_samples", "25"),
        ("only_23_reconcile_slots", "24"),
        ("clustered_duplicate_slots", "distinct"),
        ("missed_latest_slot_with_older_extra", "slot"),
        ("start_delay_301_seconds", "eligible"),
        ("receipt_completed_after_paired_report", "observed"),
        ("manual_receipt", "systemd"),
        ("dry_run_receipt", "dry_run"),
        ("no_api_receipt", "use_api"),
        ("wrong_domain_receipt", "crypto"),
        ("mixed_host", "host"),
        ("mixed_git_sha", "git"),
        ("wrong_expected_git_sha", "git"),
        ("receipt_in_future", "future"),
        ("failed_reconcile", "reconciler"),
    ],
)
def test_green_window_fails_closed(
    healthy_window: WindowFixture,
    mutation: str,
    reason: str,
) -> None:
    healthy_window.apply(mutation)
    verdict = evaluate_m5_window(
        healthy_window.samples,
        healthy_window.receipts,
        now=NOW,
        expected_host="gmk",
        expected_git_sha="a" * 40,
    )
    assert verdict.status == "FAIL"
    assert reason in " ".join(verdict.reasons).lower()
```

Add an explicit reset case: a warning 25 hours ago followed by 25 valid hourly
samples passes, while the same warning 23 hours ago does not.

Add deploy reset cases: old-SHA evidence followed by 25 samples/24 receipts on
the expected SHA passes; a SHA/host change inside the trailing window fails.
Add a boundary test proving a 300-second start delay qualifies and 301 seconds
does not. Add an observation-order boundary: a receipt completed exactly at
its paired sample's `report_generated_at` qualifies, while one microsecond
later fails.

- [ ] **Step 2: Run the tests and confirm the missing-module failure**

Run:

```bash
uv run pytest tests/unit/monitoring/test_measurement_health_history.py -q
```

Expected: collection fails with
`ModuleNotFoundError: sibyl.monitoring.measurement_health_history`.

- [ ] **Step 3: Implement strict evidence types**

Use frozen dataclasses. Store timestamps as timezone-aware `datetime` in memory
and ISO-8601 strings in JSON:

```python
@dataclass(frozen=True)
class MeasurementHealthSample:
    schema_version: int
    sample_id: str
    sampled_at: datetime
    report_generated_at: datetime | None
    status: str
    degraded: bool
    error: str | None
    errors: tuple[str, ...]
    failing_checks: tuple[str, ...]
    warning_checks: tuple[str, ...]
    status_check_paths: tuple[str, ...]
    n_status_checks: int
    host: str
    git_sha: str
    rule_version: int = 1


@dataclass(frozen=True)
class ReconcilerReceipt:
    schema_version: int
    run_id: str
    started_at: datetime
    completed_at: datetime
    domain: str
    success: bool
    n_api_errors: int
    errors: tuple[str, ...]
    n_left_open: int
    n_api_unresolved: int
    dry_run: bool
    use_api: bool
    trigger: str
    service_unit: str
    scheduled_slot: datetime
    start_delay_seconds: float
    slot_eligible: bool
    host: str
    git_sha: str
    rule_version: int = 1
```

`sample_from_report` must recursively collect the JSON paths of nested
check dictionaries whose `status` is `pass`, `info`, `fail`, or `warn`; this
catches per-series invariants, coverage, and bracket-coherence findings
without duplicating the health module's policy. The report's top-level summary
status is explicitly excluded, so a bare `{"status":"pass"}` yields
`n_status_checks=0` and cannot satisfy M5.

Strict loaders reject:

- unknown schema/rule versions;
- naive or non-UTC-compatible timestamps;
- duplicate IDs;
- timestamps out of order;
- non-boolean `degraded`/`success`;
- malformed status/error collections;
- missing host or non-40-character lowercase Git SHA.
- negative duration/report age or a scheduled slot later than its run.
- `start_delay_seconds` inconsistent with timestamps or `slot_eligible`
  inconsistent with the 0–300-second rule.

Do not silently skip a malformed row: raise `M5EvidenceError`.

- [ ] **Step 4: Implement flocked JSONL appends**

Use one internal `_append_jsonl(path, payload)` helper:

1. create the parent directory;
2. open in append/read mode;
3. acquire `fcntl.flock(..., LOCK_EX)`;
4. read existing IDs and reject duplicates;
5. append canonical compact JSON plus newline;
6. `flush()` and `os.fsync()` before unlocking.

The sampler and reconciler have different files:

```text
data/monitoring/measurement_health_samples.jsonl
data/monitoring/settlement_reconciler_receipts.jsonl
```

Add both exact generated files to `.gitignore`; do not ignore the entire
`data/monitoring/` directory.

- [ ] **Step 5: Implement the trailing-window algorithm**

The evaluator must:

1. sort evidence by timestamp and reject duplicate/out-of-order source rows;
2. identify the most recent invalid health sample, unsuccessful scheduled
   reconcile, or host/Git identity change as a break;
3. use only good health samples matching the expected host/Git SHA strictly
   after that break;
4. reset again after the most recent adjacent sample gap over 90 minutes;
5. require the remaining suffix to have at least 25 samples and span at least
   24 hours;
6. require the latest sample to be within 90 minutes of `now`;
7. require every sample to report `n_status_checks > 0`;
8. reject evidence timestamped after `now`; old-host/SHA history before the
   qualifying suffix is allowed, while any mismatch inside it resets the
   clock;
9. set `window_end` to the latest sample and `window_start = window_end - 24h`;
   define the expected slots as the exact 24 `HH:35` timestamps strictly after
   `window_start` and at or before `window_end`;
10. count only successful crypto/systemd/execute/API receipts with distinct
    expected slots, the exact service unit, matching suffix host/SHA,
    recomputed `0 <= start_delay_seconds <= 300`, and `slot_eligible=true`;
11. pair each `HH:35` receipt with the immediately following hourly health
    sample (the first sample in `[slot + 10m, slot + 70m)`) and require
    `receipt.completed_at <= sample.report_generated_at`; this proves the
    sampled report observed the reconciliation;
12. require every one of the 24 expected slots and no unsuccessful
    crypto/systemd/execute/API reconcile inside the trailing interval,
    including an ineligible late catch-up. Older slots never fill a missed
    recent hour.

Return every failed condition in `reasons`; do not short-circuit at the first
one.

- [ ] **Step 6: Run focused tests and static checks**

Run:

```bash
uv run pytest tests/unit/monitoring/test_measurement_health_history.py -q
uv run ruff check src/sibyl/monitoring/measurement_health_history.py \
  tests/unit/monitoring/test_measurement_health_history.py
```

Expected: all tests pass and Ruff reports `All checks passed!`.

- [ ] **Step 7: Commit**

```bash
git add .gitignore src/sibyl/monitoring/measurement_health_history.py \
  tests/unit/monitoring/test_measurement_health_history.py
git commit -m "feat(monitoring): model continuous M5 evidence"
```

---

### Task 2: Hourly direct sampler and degraded-cache hardening

**Files:**
- Create: `scripts/sample_measurement_health.py`
- Create: `tests/unit/scripts/test_sample_measurement_health.py`
- Create: `deploy/systemd-user/sibyl-measurement-health-sample.service`
- Create: `deploy/systemd-user/sibyl-measurement-health-sample.timer`
- Modify: `src/sibyl/monitoring/portal_routes.py`
- Modify: `tests/unit/monitoring/test_measurement_health_endpoint.py`

**Interfaces:**
- Consumes: `get_db()`, `measurement_health(db)`, and Task 1's evidence API.
- Produces: one durable hourly sample and a nonzero exit on a non-green sample.

- [ ] **Step 1: Write failing sampler tests**

```python
def test_sampler_appends_direct_report_not_portal_payload(tmp_path: Path) -> None:
    report = healthy_report(generated_at=NOW - timedelta(seconds=1))
    rc = main_for_test(
        out=tmp_path / "samples.jsonl",
        now=NOW,
        report_loader=lambda: report,
        host="gmk",
        git_sha="a" * 40,
    )
    sample = load_health_samples(tmp_path / "samples.jsonl")[0]
    assert rc == 0
    assert sample.status == "pass"
    assert sample.report_generated_at == NOW - timedelta(seconds=1)


def test_sampler_persists_degraded_failure_before_exiting_nonzero(tmp_path: Path) -> None:
    rc = main_for_test(
        out=tmp_path / "samples.jsonl",
        now=NOW,
        report_loader=lambda: {"status": "info", "degraded": True, "errors": ["db"]},
        host="gmk",
        git_sha="a" * 40,
    )
    sample = load_health_samples(tmp_path / "samples.jsonl")[0]
    assert rc != 0
    assert sample.degraded is True
```

Extend endpoint tests:

```python
@pytest.mark.parametrize(
    "payload",
    [
        {"status": "info", "degraded": True, "errors": []},
        {"status": "info", "degraded": False, "errors": ["partial read"]},
    ],
)
def test_degraded_core_report_is_returned_but_not_cached(client, monkeypatch, payload) -> None:
    calls = {"n": 0}

    class _Report:
        def to_dict(self) -> dict:
            calls["n"] += 1
            return payload

    monkeypatch.setattr(
        "sibyl.monitoring.measurement_health.measurement_health",
        lambda: _Report(),
    )
    client.get("/api/portal/measurement-health")
    client.get("/api/portal/measurement-health")
    assert calls["n"] == 2
```

- [ ] **Step 2: Run tests and confirm failures**

Run:

```bash
uv run pytest tests/unit/scripts/test_sample_measurement_health.py \
  tests/unit/monitoring/test_measurement_health_endpoint.py -q
```

Expected: the sampler module is missing and the degraded/error-list cache cases
show the underlying report was cached.

- [ ] **Step 3: Implement the direct sampler**

The CLI accepts:

```text
--out
--now
--host
--git-sha
```

Production defaults:

- `--out data/monitoring/measurement_health_samples.jsonl`;
- current UTC time;
- `socket.gethostname()`;
- `SIBYL_GIT_SHA`, falling back to `git rev-parse HEAD`.

Call `measurement_health(get_db()).to_dict()` directly. Do not call the portal:
the release evidence must not depend on HTTP auth, endpoint cache state, or
dashboard availability.

If DB/report construction raises, still append a degraded sample with a bounded
error class/message and exit 1. Exit 0 only when the appended sample itself is
green under Task 1's predicate; WARN/FAIL/degraded/error exits 2.

Print the canonical sample JSON as the final line.

- [ ] **Step 4: Harden portal cache eligibility**

In `_build_measurement_health`, raise `_MeasurementHealthDegraded(report)` when
any of these is truthy:

```python
report.get("error")
report.get("errors")
report.get("degraded")
report.get("signal_settle_skips", {}).get("error")
```

The endpoint remains fail-soft and returns the payload; only cache admission
changes.

- [ ] **Step 5: Add the hourly systemd unit**

Service:

```ini
[Service]
Type=oneshot
EnvironmentFile=/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/sample_measurement_health.py
TimeoutStartSec=300
MemoryMax=512M
NoNewPrivileges=yes
```

Timer:

```ini
[Timer]
OnCalendar=*-*-* *:45:00 UTC
Persistent=true
AccuracySec=30s
RandomizedDelaySec=30
```

- [ ] **Step 6: Run tests and unit verification**

Run:

```bash
uv run pytest tests/unit/scripts/test_sample_measurement_health.py \
  tests/unit/monitoring/test_measurement_health_endpoint.py -q
systemd-analyze verify \
  deploy/systemd-user/sibyl-measurement-health-sample.service \
  deploy/systemd-user/sibyl-measurement-health-sample.timer
```

Expected: tests pass and systemd reports no errors.

- [ ] **Step 7: Commit**

```bash
git add scripts/sample_measurement_health.py \
  tests/unit/scripts/test_sample_measurement_health.py \
  deploy/systemd-user/sibyl-measurement-health-sample.service \
  deploy/systemd-user/sibyl-measurement-health-sample.timer \
  src/sibyl/monitoring/portal_routes.py \
  tests/unit/monitoring/test_measurement_health_endpoint.py
git commit -m "feat(monitoring): sample measurement health hourly"
```

---

### Task 3: Hourly reconciler receipts and truthful exit codes

**Files:**
- Modify: `scripts/run_settlement_reconciler.py`
- Create: `tests/unit/scripts/test_run_settlement_reconciler.py`
- Modify: `deploy/systemd-user/sibyl-settlement-reconciler.timer`
- Modify: `deploy/systemd-user/sibyl-settlement-reconciler.service`

**Interfaces:**
- Consumes: `ReconcileSummary` from
  `sibyl.learning.settlement_reconciler`.
- Produces: one receipt for every attempted run and a nonzero exit for summary
  or API errors.

- [ ] **Step 1: Write failing runner tests**

```python
def test_summary_errors_append_failed_receipt_and_exit_one(tmp_path: Path) -> None:
    summary = ReconcileSummary(
        domain="crypto",
        dry_run=False,
        n_api_errors=1,
        errors=["bulk endpoint timeout"],
    )
    rc = main_for_test(
        history=tmp_path / "receipts.jsonl",
        runner=lambda **_: summary,
        now=NOW,
        host="gmk",
        git_sha="a" * 40,
        trigger="systemd",
        service_unit="sibyl-settlement-reconciler.service",
        use_api=True,
    )
    receipt = load_reconciler_receipts(tmp_path / "receipts.jsonl")[0]
    assert rc == 1
    assert receipt.success is False


def test_unresolved_live_contracts_are_nonfatal(tmp_path: Path) -> None:
    summary = ReconcileSummary(
        domain="crypto",
        dry_run=False,
        n_left_open=7,
        n_api_unresolved=7,
    )
    history = tmp_path / "receipts.jsonl"
    rc = main_for_test(
        history=history,
        runner=lambda **_: summary,
        now=NOW,
        host="gmk",
        git_sha="a" * 40,
        trigger="systemd",
        service_unit="sibyl-settlement-reconciler.service",
        use_api=True,
    )
    assert rc == 0
    receipt = load_reconciler_receipts(history)[0]
    assert receipt.success is True
    assert receipt.dry_run is False
    assert receipt.use_api is True
    assert receipt.trigger == "systemd"
```

Also cover a hard exception: it must append a failed receipt with a bounded
error before returning 1. Add explicit dry-run, `--no-api`, manual-trigger,
wrong-domain, and duplicate-slot cases; each remains valid audit evidence but
cannot qualify for M5.

Exercise the real parser:

```python
def test_cli_accepts_exact_systemd_provenance_flags(tmp_path: Path) -> None:
    rc = main(
        [
            "--domain", "crypto",
            "--execute",
            "--use-api",
            "--trigger", "systemd",
            "--service-unit", "sibyl-settlement-reconciler.service",
            "--history", str(tmp_path / "receipts.jsonl"),
        ],
        runner=successful_runner,
        now=lambda: SLOT + timedelta(seconds=30),
    )
    receipt = load_reconciler_receipts(tmp_path / "receipts.jsonl")[0]
    assert rc == 0
    assert receipt.slot_eligible is True
    assert receipt.start_delay_seconds == 30
```

Add a parser-level `--use-api`/`--no-api` mutual-exclusion test and a
301-second persistent-catch-up test that records `slot_eligible=false`.

- [ ] **Step 2: Run tests and verify the legacy zero-exit behavior fails**

Run:

```bash
uv run pytest tests/unit/scripts/test_run_settlement_reconciler.py -q
```

Expected: the current runner returns zero for `n_api_errors/errors` and writes
no receipt.

- [ ] **Step 3: Refactor the runner around an injectable core**

Make `main(argv: Sequence[str] | None = None, *, runner=...)` injectable for
parser tests. Add mutually exclusive `--use-api`/`--no-api`,
`--trigger {manual,systemd}`, `--service-unit`, and `--history`.

Add `run_once(*, domain: str, dry_run: bool, use_api: bool, trigger: str,
service_unit: str, history_path: Path,
now: Callable[[], datetime] = utc_now,
runner: Callable[..., ReconcileSummary] = run_reconcile_sync) ->
tuple[ReconcilerReceipt, int]`.

Record `started_at` before invoking the reconciler and `completed_at`
afterward. A completed summary is successful only when:

```python
not summary.errors and summary.n_api_errors == 0
```

Append the receipt before printing/returning. Keep the summary as the final
stdout JSON line for existing machine consumers, augmented with `run_id`,
`success`, `receipt_path`, `scheduled_slot`, `trigger`, and `service_unit`.

For `trigger=systemd`, derive the most recent `HH:35` UTC slot from
`started_at`, store the exact delay, and mark eligible only for
`0 <= delay <= 300` seconds. A late persistent catch-up remains recorded but
is ineligible for an expected slot.
Manual is the CLI default; the service explicitly passes
`--trigger systemd`, `--execute`, and `--use-api`.

Default `--history` to
`data/monitoring/settlement_reconciler_receipts.jsonl`.

- [ ] **Step 4: Change the timer to hourly**

Use one hourly schedule:

```ini
[Timer]
OnCalendar=*-*-* *:35:00 UTC
Persistent=true
AccuracySec=30s
RandomizedDelaySec=30
```

Update the unit descriptions from “daily” to “hourly”. Keep the 10-minute
timeout: cadence changes, but the reconciler's bounded-work safety contract
does not. Set the service invocation to:

```ini
ExecStart=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/run_settlement_reconciler.py --domain crypto --execute --use-api --trigger systemd --service-unit sibyl-settlement-reconciler.service
```

- [ ] **Step 5: Run runner and existing reconciler tests**

Run:

```bash
uv run pytest tests/unit/scripts/test_run_settlement_reconciler.py \
  tests/unit/learning/test_settlement_reconciler.py -q
systemd-analyze verify \
  deploy/systemd-user/sibyl-settlement-reconciler.service \
  deploy/systemd-user/sibyl-settlement-reconciler.timer
```

Expected: tests pass and the units verify.

- [ ] **Step 6: Commit**

```bash
git add scripts/run_settlement_reconciler.py \
  tests/unit/scripts/test_run_settlement_reconciler.py \
  deploy/systemd-user/sibyl-settlement-reconciler.service \
  deploy/systemd-user/sibyl-settlement-reconciler.timer
git commit -m "fix(monitoring): reconcile stale settlements hourly"
```

---

### Task 4: Typed release verifier and M5 shell bridge

**Files:**
- Create: `src/sibyl/release/m5_verifier.py`
- Create: `scripts/verify_m5_window.py`
- Create: `tests/unit/release/test_m5_verifier.py`
- Create: `tests/unit/scripts/test_verify_m5_window.py`
- Create: `tests/unit/scripts/test_verify_release_criteria_m5.py`
- Modify: `scripts/verify_release_criteria.sh` (the `check_m5` function only)
- Consumes (created by campaign plan Task 7, not modified here):
  `src/sibyl/release/harness.py`, `tests/unit/scripts/conftest.py`

**Interfaces:**
- Consumes: the two Task 1 JSONL ledgers.
- Produces:
  - `verify_m5_evidence(inputs: M5VerificationInputs) -> M5WindowVerdict`
  - JSON CLI output consumed by `check_m5`.

- [ ] **Step 1: Write failing verifier/CLI tests**

```python
def test_cli_emits_machine_readable_pass(valid_m5_files, capsys) -> None:
    rc = main(
        [
            "--samples", str(valid_m5_files.samples),
            "--reconciler-history", str(valid_m5_files.receipts),
            "--now", NOW.isoformat(),
            "--expected-host", "gmk",
            "--expected-git-sha", "a" * 40,
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["gate"] == "M5"
    assert payload["status"] == "PASS"
    assert payload["n_samples"] >= 25
    assert payload["n_successful_reconciles"] >= 24
    assert payload["n_distinct_reconcile_slots"] >= 24


def test_missing_or_malformed_evidence_is_fail_not_skip(tmp_path: Path, capsys) -> None:
    rc = main(
        [
            "--samples",
            str(tmp_path / "missing-samples.jsonl"),
            "--reconciler-history",
            str(tmp_path / "missing-receipts.jsonl"),
            "--now",
            NOW.isoformat(),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["status"] == "FAIL"
```

Add CLI failures for mixed host/SHA, expected-SHA mismatch, future evidence,
zero real checks, clustered receipts, and a receipt that is manual, dry-run,
no-API, or non-crypto.

- [ ] **Step 2: Run tests and confirm the missing verifier**

Run:

```bash
uv run pytest tests/unit/release/test_m5_verifier.py \
  tests/unit/scripts/test_verify_m5_window.py -q
```

Expected: missing-module failures.

- [ ] **Step 3: Implement the verifier and CLI**

The CLI emits exactly one JSON object:

```json
{
  "schema_version": 1,
  "gate": "M5",
  "status": "PASS",
  "window_started_at": "2026-09-08T21:45:00Z",
  "window_ended_at": "2026-09-09T21:45:00Z",
  "observed_span_seconds": 86400,
  "n_samples": 25,
  "max_gap_seconds": 3600,
  "n_successful_reconciles": 24,
  "n_distinct_reconcile_slots": 24,
  "expected_reconcile_slots": ["24 exact HH:35 UTC timestamps"],
  "missing_reconcile_slots": [],
  "max_start_delay_seconds": 30,
  "max_reconcile_to_report_seconds": 598,
  "latest_sample_age_seconds": 300,
  "evidence_host": "gmk",
  "evidence_git_sha": "40 lowercase hex",
  "expected_git_sha": "same 40 lowercase hex",
  "reasons": []
}
```

Exit zero only for PASS. Missing, corrupt, stale, or insufficient evidence is
FAIL with exit 1; there is no SKIP state inside the verifier.

Production defaults `expected_host` to the configured release host and
`expected_git_sha` to `git rev-parse HEAD` in the deployed checkout. Tests may
inject both. No evidence from a mixed or merely adjacent deploy qualifies.

When the window is broken by an identity change rather than by a health
failure, say so operationally instead of reporting a bare count. The reason
string must name the cause, both SHAs, the break time, and the remedy, e.g.
`deploy detected inside trailing 24h (evidence a1b2c3d != deployed e4f5g6h at
2026-09-09T04:12:00Z) — the window restarts; see runbook v11-m5-continuous-health
"deploy hold"`. Add a test asserting that a SHA-break reason is distinguishable
from a health-failure reason, so an operator paged at 02:00 does not debug the
monitoring stack for a paused hook.

- [ ] **Step 4: Replace the point-in-time portal check**

`check_m5` must remotely invoke from the deployed checkout:

```bash
cd "$REMOTE_REPO" && .venv/bin/python scripts/verify_m5_window.py \
  --samples data/monitoring/measurement_health_samples.jsonl \
  --reconciler-history data/monitoring/settlement_reconciler_receipts.jsonl
```

Parse only the verifier JSON. Map `status=PASS` to M5 PASS and every other
outcome—including SSH failure, no output, malformed JSON, or verifier
nonzero—to M5 FAIL. Keep `--no-remote` as SKIP because it is an explicit
operator request, not an accidental inability to verify.

Extend the fake-SSH subprocess test to assert the quoted `cd`, exact verifier
command, and FAIL mapping for SSH/non-JSON/no-output cases.

- [ ] **Step 5: Run tests and shell syntax validation**

Run:

```bash
uv run pytest tests/unit/release/test_m5_verifier.py \
  tests/unit/scripts/test_verify_m5_window.py \
  tests/unit/scripts/test_verify_release_criteria_m5.py -q
bash -n scripts/verify_release_criteria.sh
```

Expected: tests pass and Bash syntax is valid.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/release/m5_verifier.py scripts/verify_m5_window.py \
  tests/unit/release/test_m5_verifier.py \
  tests/unit/scripts/test_verify_m5_window.py \
  tests/unit/scripts/test_verify_release_criteria_m5.py \
  scripts/verify_release_criteria.sh
git commit -m "feat(release): require a continuous 24-hour M5 window"
```

---

### Task 5: Deployment runbook, observability, and soak proof

**Files:**
- Create: `docs/runbooks/v11-m5-continuous-health.md`
- Modify: `docs/adr/026-v1.1-readiness.md`
- Modify: `src/sibyl/monitoring/README.md`
- Modify: `deploy/README.md`
- Modify: `docs/KEY_CLASSES.md`

**Interfaces:**
- Consumes: all previous tasks.
- Produces: exact gmk deployment, reset, inspection, and rollback procedure.

- [ ] **Step 1: Write the deployment runbook**

Include:

1. deploy and daemon-reload;
2. enable/start both timers;
3. run one reconciler and one sampler manually as smoke tests only;
4. verify receipt/sample final lines and unit exit status;
5. list the next hourly timer firings;
6. inspect the trailing verifier JSON;
7. **place the gmk deploy hold and record the held SHA**;
8. wait for a genuine 24-hour suffix;
9. run the M5 verifier and then `just release-check-v11`, both **before**
   lifting the hold;
10. lift the hold and resume normal pulls.

Give the hold its own runbook section. It pauses the production host's
post-merge pull/restart loop; it does **not** freeze `main`, and normal
development merges continue throughout. State the invariant plainly: the
window is bound to the deployed checkout's `HEAD`, so a pull is what breaks
it, and a pull at hour 23 costs the full 24 hours. Record the held SHA
alongside the release evidence so the verifier's `expected_git_sha` can be
checked against what the operator intended to hold, not merely against
whatever happens to be checked out.

Use explicit commands:

```bash
systemctl --user daemon-reload
systemctl --user enable --now sibyl-settlement-reconciler.timer
systemctl --user enable --now sibyl-measurement-health-sample.timer
systemctl --user list-timers \
  sibyl-settlement-reconciler.timer \
  sibyl-measurement-health-sample.timer
.venv/bin/python scripts/verify_m5_window.py
```

State clearly that deleting history to hide a break is prohibited. If corrupt
evidence must be quarantined, move the whole file aside with an incident note
and start a new 24-hour clock.

State that manual smoke receipts do not count toward the 24 scheduled slots,
even when they execute successfully.

Rollback disables the sampler timer and restores the prior reconciler cadence
only if release verification is also disabled; it never converts the existing
partial window into PASS.

- [ ] **Step 2: Update documentation catalogs**

Document:

- the two evidence types and window evaluator;
- generated evidence paths;
- hourly reconciler and hourly sampler schedules;
- M5's 24-hour requirement in ADR-026;
- portal cache behavior for degraded/error-list reports.

- [ ] **Step 3: Run the complete focused suite**

Run:

```bash
uv run pytest \
  tests/unit/monitoring/test_measurement_health.py \
  tests/unit/monitoring/test_measurement_health_endpoint.py \
  tests/unit/monitoring/test_measurement_health_history.py \
  tests/unit/learning/test_settlement_reconciler.py \
  tests/unit/scripts/test_run_settlement_reconciler.py \
  tests/unit/scripts/test_sample_measurement_health.py \
  tests/unit/release/test_m5_verifier.py \
  tests/unit/scripts/test_verify_m5_window.py \
  tests/unit/scripts/test_verify_release_criteria_m5.py -q
bash -n scripts/verify_release_criteria.sh
systemd-analyze verify \
  deploy/systemd-user/sibyl-settlement-reconciler.service \
  deploy/systemd-user/sibyl-settlement-reconciler.timer \
  deploy/systemd-user/sibyl-measurement-health-sample.service \
  deploy/systemd-user/sibyl-measurement-health-sample.timer
```

Expected: all tests and syntax/unit checks pass.

- [ ] **Step 4: Run formatting and type checks**

Run:

```bash
uv run ruff check \
  src/sibyl/monitoring/measurement_health_history.py \
  src/sibyl/release/m5_verifier.py \
  scripts/run_settlement_reconciler.py \
  scripts/sample_measurement_health.py \
  scripts/verify_m5_window.py
uv run ruff format --check \
  src/sibyl/monitoring/measurement_health_history.py \
  src/sibyl/release/m5_verifier.py \
  scripts/run_settlement_reconciler.py \
  scripts/sample_measurement_health.py \
  scripts/verify_m5_window.py
uv run mypy \
  src/sibyl/monitoring/measurement_health_history.py \
  src/sibyl/release/m5_verifier.py
```

Expected: Ruff and mypy pass.

- [ ] **Step 5: Commit**

```bash
git add docs/runbooks/v11-m5-continuous-health.md \
  docs/adr/026-v1.1-readiness.md src/sibyl/monitoring/README.md \
  deploy/README.md docs/KEY_CLASSES.md
git commit -m "docs(monitoring): add M5 continuous-green runbook"
```

---

## Final verification

- [ ] Run the pre-change baseline command:

  ```bash
  uv run pytest \
    tests/unit/scripts/test_generate_decision_look.py \
    tests/unit/scripts/test_write_options_sleeve_returns.py \
    tests/unit/monitoring/test_measurement_health.py \
    tests/unit/monitoring/test_measurement_health_endpoint.py \
    tests/unit/learning/test_settlement_reconciler.py \
    tests/unit/autopilot/test_live_secondary.py \
    tests/unit/autopilot/test_sports_promotion.py \
    tests/unit/scripts/test_adr025_mlb_look1_watch.py \
    tests/unit/scripts/test_check_mlb_live_secondary.py -q
  ```

  Expected pre-change baseline: `225 passed`.

- [ ] Run `just pre-push`.
- [ ] Confirm `git diff --check` is clean.
- [ ] Confirm the reconciler timer fires once hourly at `HH:35` and the
  sampler once hourly at `HH:45`.
- [ ] Confirm a synthetic `status=info, degraded=true` sample fails M5.
- [ ] Confirm a synthetic `status=warn` sample breaks the 24-hour suffix.
- [ ] Confirm a summary with `n_api_errors=1` exits nonzero and leaves a failed
  receipt.
- [ ] Confirm fewer than 24 distinct systemd execute/API slots fails even when
  clustered manual receipts bring the raw receipt count above 24.
- [ ] Confirm a missed recent slot cannot be filled by an older receipt and
  the start-delay boundary is inclusive at 300 seconds.
- [ ] Confirm old deploy evidence resets cleanly after a full new-HEAD suffix,
  while mixed host/SHA inside the suffix fails.
- [ ] Confirm a top-level PASS with no nested checks fails vacuous-health
  validation.
- [ ] Confirm generated `data/monitoring/*.jsonl` files are absent from the PR.
