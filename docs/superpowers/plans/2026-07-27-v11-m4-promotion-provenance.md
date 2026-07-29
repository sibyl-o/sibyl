# v1.1 M4 Promotion-Provenance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep `mlb_20260712 v0` under its signed 100-game market-relative
look, preserve its production identity until that look renders, and make M4
depend on durable merit-promotion provenance rather than a journal/manual
attestation.

**Architecture:** One typed `MlbLook1Rule` owns the exact signed identity and
thresholds used by the checker, watcher, evidence lock, and release verifier.
The sports auto-promotion path continues to train and score challengers but
holds only the final status flip while the pinned incumbent's look is
incomplete. One new Alembic migration adds an append-only promotion-event
table; future PG
promotions write their registry flip and provenance in one transaction. The
already-completed 2026-07-12 promotion is represented honestly by one
hash-backed, explicitly retroactive/non-transactional import, never by a fake
re-promotion.

**Tech Stack:** Python 3.13, dataclasses, pytest, PostgreSQL/Alembic, JSON/JSONL,
Bash, systemd user units, existing `ModelRegistry`, `sports_promotion`, and
ADR-025 live-secondary evaluators.

**Depends on:** `2026-07-27-v11-campaign-look-integrity.md` **Task 7**, which
creates the shared release harness (`src/sibyl/release/`,
`tests/unit/scripts/conftest.py`, and the per-gate dispatch convention in
`verify_release_criteria.sh`). Tasks 0–5 below are self-contained and may be
implemented before that lands; **Task 6 cannot be started until it does.**
Merge order is campaign plan → M5 → M4, so this plan rebases last.

## Global Constraints

- Signed look-1 rule:
  - domain `mlb`;
  - candidate `mlb_20260712`;
  - candidate version `0`;
  - baseline `market`;
  - `n_target = 100`;
  - relative tolerance `+0.01`;
  - absolute Brier ceiling `0.25`.
- The checker never falls back to version `0` when an explicit model is absent.
- Quarantined ledger rows never enter M4 evidence.
- Re-scored rows remain collapsed to one genuine pre-game forecast per game.
- The current first-100 usable-market-game window and all thresholds remain
  unchanged.
- Training, candidate registration, and merit evaluation continue while the
  evidence lock is active. Only the final `production` status flip is held.
- Production callers resolve the evidence lock from a fail-closed PG
  evaluation of the signed rule by default; dependency injection is a test
  seam, never the production default.
- No force-promotion, threshold relaxation, automatic revoke, or fabricated
  re-promotion.
- A manual registry flip never qualifies as merit-promotion provenance.
- Future PostgreSQL promotions and their events are atomic. The JSON backend
  is explicitly non-transactional and exists only for local workflows/tests.
- The historical July 12 event is accepted only through the exact legacy
  import policy in Task 4; it must remain visibly retroactive and
  non-transactional.
- **The migration revision number is `<NNN>`, allocated at implementation time,
  never pinned in this plan.** Immediately before writing the file, resolve the
  then-current head with `uv run alembic heads` and take the next free integer;
  set `down_revision` to that exact head. Revision `058` is already claimed by
  `058_incidents_pending_escalation.py` on `claude/p1c1-noise-2026-07-29`, and
  other in-flight branches may claim later numbers before this one lands — two
  revisions sharing an id (or a `down_revision`) give Alembic multiple heads and
  break `alembic upgrade head` for every consumer. Rename the migration, its
  integration test, and every reference below to the allocated number in one
  commit. If the head moved after this plan's branch was cut, rebase on `main`
  and re-run `alembic heads` before renaming.
- Spec:
  `docs/superpowers/specs/2026-07-27-v11-campaign-integrity-design.md`.

---

### Task 0: Preserve July-12 evidence and impose an operational promotion hold

**Files:** No repository files. This is a pre-implementation gmk preflight.

**Interfaces:**
- Consumes: system journal bytes, current exact PG registry row, timer state,
  and current candidate decisions.
- Produces:
  `/home/sibyl/.local/share/sibyl/provenance/mlb-20260712/` with a sorted
  SHA-256 manifest, plus an operational hold on automatic MLB production
  flips.

- [ ] **Step 1: Capture structured journal evidence durably**

On gmk, export the exact system-scope unit window directly to the durable
provenance directory:

```bash
sudo install -d -o sibyl -g sibyl \
  /home/sibyl/.local/share/sibyl/provenance/mlb-20260712
sudo journalctl -u sibyl-retrain-mlb.service \
  --since '2026-07-12 00:00:00 UTC' \
  --until '2026-07-13 00:00:00 UTC' \
  --output=json |
  sudo -u sibyl tee \
    /home/sibyl/.local/share/sibyl/provenance/mlb-20260712/retrain-mlb.journal.jsonl \
    >/dev/null
```

Preserve the bytes before any migration or service restart. Validate that one
`_SYSTEMD_INVOCATION_ID` contains both structured
`sports_promotion.decision` and `sports_promotion.promoted` records naming
`mlb_20260712`. Derive occurrence time from the promotion record's journal
timestamp; do not accept a caller-supplied replacement.

- [ ] **Step 2: Preserve a read-only registry corroboration snapshot**

Export the exact `mlb_20260712 v0` row and current incumbent row without
changing either. Hash the journal and registry exports in a sorted manifest,
and fsync them. Do not make the directory read-only yet; Step 3 still adds the
operational-hold evidence. The current registry is
corroboration only; it cannot supply missing historical metrics, statuses,
timestamp, or Git SHA.

If the same-invocation decision/promotion pair is absent, the legacy import is
ineligible. Write a preliminary canonical
`legacy_provenance_assessment.json` with `assessment="unavailable"`,
`assessed_at`, inspected-source hashes, and reasons. When the pair exists,
write the same artifact with `assessment="available"`. Do not yet establish
the prospective unlock boundary: Task 1's finalizer must bind the implemented
signed rule and deployed code hash first. Do not reconstruct a qualifying
event from prose logs or current state.

- [ ] **Step 3: Hold automatic production flips before the next weekly gate**

Disable only the system-scope `sibyl-retrain-mlb.timer` before its next
automatic gate invocation. Keep MLB ingestion and on-completion candidate
training enabled. Run the ordinary gate with `--dry-run` to record the next
merit candidate without changing registry state.

```bash
sudo systemctl disable --now sibyl-retrain-mlb.timer
sudo systemctl is-enabled sibyl-retrain-mlb.timer
sudo -u sibyl sh -lc \
  'cd /home/sibyl/sibyl && .venv/bin/sibyl model auto-promote mlb --dry-run'
```

Record the timer state and dry-run output in the provenance directory. After
Task 2's signed evidence lock is deployed and verified, re-enable the weekly
timer. No threshold, candidate score, or production registry row is changed by
this preflight.

After the journal, registry, assessment, timer, and dry-run evidence are
present, write and fsync a sorted `source_manifest.sha256`. Keep the
operator-owned directory non-world-writable but do not make it read-only yet:
Task 1 adds the final status and final manifest. The preliminary assessment
cannot release the lock or start the 100-game unlock clock.

---

### Task 1: One signed MLB look-1 rule and strict identity resolution

**Files:**
- Create: `src/sibyl/autopilot/mlb_look1.py`
- Create: `src/sibyl/autopilot/mlb_provenance_status.py`
- Create: `scripts/finalize_mlb_legacy_provenance_status.py`
- Create: `tests/unit/autopilot/test_mlb_look1.py`
- Create: `tests/unit/autopilot/test_mlb_provenance_status.py`
- Create: `tests/unit/scripts/test_finalize_mlb_legacy_provenance_status.py`
- Modify: `src/sibyl/autopilot/live_secondary.py`
- Modify: `scripts/check_mlb_live_secondary.py`
- Modify: `tests/unit/scripts/test_check_mlb_live_secondary.py`
- Modify: `tests/unit/autopilot/test_live_secondary.py`

**Interfaces:**
- Consumes: the existing `reduce_pregame_events` and
  `evaluate_market_baseline` pure functions.
- Produces:
  - `ModelIdentity`
  - `MlbLook1Rule`
  - `MlbLook1Evidence`
  - `LegacyProvenanceStatus`
  - `EvidenceLocationPolicy`
  - `SIGNED_MLB_LOOK1_RULE`
  - `finalize_legacy_provenance_status(root, *, now, deployed_git_sha,
    rule=SIGNED_MLB_LOOK1_RULE) -> LegacyProvenanceStatus`
  - `load_legacy_provenance_status(status_path, manifest_path, *, now,
    policy) -> LegacyProvenanceStatus`
  - `load_mlb_look1_events(db, rule, *, promotion_occurred_at) ->
    LoadedMlbEvents`
  - `evaluate_mlb_look1(db, *, promotion_occurred_at,
    rule=SIGNED_MLB_LOOK1_RULE) -> MlbLook1Evidence`
  - `resolve_exact_model(db, identity, *, domain) -> ModelIdentity`
  - `resolve_mlb_look1_promotion_boundary(db, identity) -> datetime`

- [ ] **Step 1: Write failing rule/identity tests**

```python
def test_signed_rule_pins_all_six_dimensions() -> None:
    rule = SIGNED_MLB_LOOK1_RULE
    assert rule.domain == "mlb"
    assert rule.candidate == ModelIdentity("mlb_20260712", 0)
    assert rule.baseline == "market"
    assert rule.n_target == 100
    assert rule.tolerance == pytest.approx(0.01)
    assert rule.brier_ceiling == pytest.approx(0.25)


def test_explicit_missing_candidate_fails_instead_of_defaulting_to_v0(fake_db) -> None:
    fake_db.one = None
    with pytest.raises(MlbLook1Error, match="not found"):
        resolve_exact_model(
            fake_db,
            ModelIdentity("mlb_20260712", 0),
            domain="mlb",
        )


def test_registry_version_mismatch_fails_closed(fake_db) -> None:
    fake_db.one = {"model_id": "mlb_20260712", "version": 1, "domain": "mlb"}
    with pytest.raises(MlbLook1Error, match="version"):
        resolve_exact_model(
            fake_db,
            ModelIdentity("mlb_20260712", 0),
            domain="mlb",
        )
```

Add typed unavailable-status tests:

```python
def test_unavailable_status_is_manifest_bound_and_matches_signed_rule(
    durable_status_fixture,
) -> None:
    status = load_legacy_provenance_status(
        durable_status_fixture.status_path,
        durable_status_fixture.manifest_path,
        now=NOW,
        policy=EvidenceLocationPolicy.for_test(durable_status_fixture.root),
    )
    assert status.status == "unavailable"
    assert status.identity == ModelIdentity("mlb_20260712", 0)
    assert status.rule_sha256 == sha256(
        canonical_rule_bytes(SIGNED_MLB_LOOK1_RULE)
    ).hexdigest()
```

Reject a missing manifest entry, status/source byte tampering, unknown
schema/status version, wrong identity/baseline/threshold, wrong ADR/code/rule
hash, naive or future `recorded_at`, non-durable production location, and any
unlock row with `predicted_at < recorded_at`. The boundary equality case is
accepted.

Add finalizer tests proving the preliminary Task-0 assessment alone cannot
load as a status; the finalizer verifies `source_manifest.sha256`, derives
available/unavailable without caller override, binds the exact implemented
rule plus deployed Git/ADR/code hashes, captures `recorded_at` at finalization,
and writes `legacy_provenance_status.json` plus the final sorted
`manifest.sha256`. A rerun is byte-idempotent; a changed source, rule, or
deployment SHA fails.

Add a query-integrity test:

```python
def test_m4_query_excludes_quarantined_rows(fake_db) -> None:
    evaluate_mlb_look1(fake_db, promotion_occurred_at=PROMOTED_AT)
    sql, params = fake_db.all_calls[0]
    assert "COALESCE(quarantined, FALSE) = FALSE" in sql
    assert "predicted_at >= %s" in sql
    assert params == ("mlb", "mlb_20260712", 0, PROMOTED_AT)
```

- [ ] **Step 2: Run tests and confirm failures**

Run:

```bash
uv run pytest tests/unit/autopilot/test_mlb_look1.py \
  tests/unit/autopilot/test_mlb_provenance_status.py \
  tests/unit/scripts/test_finalize_mlb_legacy_provenance_status.py \
  tests/unit/scripts/test_check_mlb_live_secondary.py \
  tests/unit/autopilot/test_live_secondary.py -q
```

Expected: missing `sibyl.autopilot.mlb_look1` plus assertions exposing the
current explicit-candidate fallback to version 0.

- [ ] **Step 3: Implement the signed rule and evidence result**

Use frozen dataclasses:

```python
@dataclass(frozen=True)
class ModelIdentity:
    model_id: str
    version: int


@dataclass(frozen=True)
class MlbLook1Rule:
    schema_version: int
    rule_version: int
    domain: Literal["mlb"]
    candidate: ModelIdentity
    baseline: Literal["market"]
    n_target: int
    tolerance: float
    brier_ceiling: float


SIGNED_MLB_LOOK1_RULE = MlbLook1Rule(
    schema_version=1,
    rule_version=1,
    domain="mlb",
    candidate=ModelIdentity("mlb_20260712", 0),
    baseline="market",
    n_target=100,
    tolerance=0.01,
    brier_ceiling=0.25,
)
```

`MlbLook1Evidence` must include:

- exact rule fields;
- `generated_at`;
- `n_raw_rows`, `n_pregame_games`, `n_no_market`, and `n_used`;
- Brier model/market and delta;
- `relative_headroom = tolerance - delta`;
- `absolute_headroom = brier_ceiling - brier_model`;
- verdict/reason;
- first/last prediction, game-start, and settlement timestamps;
- SHA-256 of the ordered first-window game identities and observations;
- dropped non-forecast/unparseable counts.

For `INSUFFICIENT_N`, unavailable Brier/headroom fields are `None`, never
numeric placeholders.

`LegacyProvenanceStatus` is a frozen, versioned type with:

- `schema_version` and `status_version`;
- `status` in `{available, unavailable}`;
- timezone-aware `recorded_at`;
- exact signed identity, baseline, `n_target`, tolerance, and ceiling;
- canonical rule SHA-256 plus exact ADR and code SHA-256 values;
- inspected journal/registry source paths and SHA-256 values;
- bounded reasons.

The loader verifies the status bytes and every inspected source against the
final sorted manifest before parsing. Production policy accepts only the
configured durable provenance root; tests use an explicit temporary-root seam.
It rejects future boundaries and exposes
`assert_row_at_or_after_boundary(predicted_at)` for every unlock query.

The finalizer is the only production writer for the status. It consumes the
Task-0 assessment/source manifest after this code is deployed under the
operational promotion hold, derives `status` from the assessment, and binds
the exact signed rule, deployed Git SHA, ADR hash, and implementation-code
hash. Its invocation time becomes `recorded_at`; no earlier forecast can enter
the unavailable-provenance unlock. It fsyncs the status and final manifest
before the runbook makes the directory read-only.

- [ ] **Step 4: Move the exact market-look query behind the shared rule**

Query:

```sql
SELECT event_ticker,
       prediction_id,
       predicted_prob AS p,
       outcome AS y,
       predicted_at,
       settled_at,
       market_price_cents AS mkt,
       side,
       side_known,
       contract_id
FROM alpha_event_ledger
WHERE domain = %s
  AND model_id = %s
  AND model_version = %s
  AND COALESCE(is_backtest, FALSE) = FALSE
  AND COALESCE(quarantined, FALSE) = FALSE
  AND predicted_at >= %s
  AND outcome IS NOT NULL
  AND settled_at IS NOT NULL
ORDER BY predicted_at ASC, prediction_id ASC
```

The promotion boundary is required and timezone-aware; there is no
beginning-of-day fallback. Preserve `prediction_id` and `settled_at` through
the selected-event result by adding optional provenance fields to
`PregameEvent` and optional tuple elements to `reduce_pregame_events`.
Existing callers keep `None` defaults. Reuse the existing
side-to-market-probability conversion and reducer logic; do not fork its
dedup/lookahead behavior. Add a tied-`predicted_at` test proving
`prediction_id` supplies a deterministic final tie-break.

- [ ] **Step 5: Make the CLI resolve exact versions**

Add `--candidate-version`. When `--candidate` is explicit:

- require a registry row;
- require the row's domain;
- require exact version equality when `--candidate-version` is passed;
- never synthesize version 0.

The market look-1 path delegates to `evaluate_mlb_look1` when all signed values
are requested. It resolves the exact qualifying PG promotion event first and
uses that event's `occurred_at` as the mandatory lower bound; callers cannot
override the boundary. A missing event returns a fail-closed error. Keep the
generic NHL/forward/incumbent modes intact.

JSON output gains:

```json
{
  "schema_version": 1,
  "rule_version": 1,
  "generated_at": "UTC timestamp",
  "relative_headroom": 0.009212,
  "absolute_headroom": 0.001383,
  "window_sha256": "64 lowercase hex"
}
```

- [ ] **Step 6: Run tests and static checks**

Run:

```bash
uv run pytest tests/unit/autopilot/test_mlb_look1.py \
  tests/unit/autopilot/test_mlb_provenance_status.py \
  tests/unit/scripts/test_finalize_mlb_legacy_provenance_status.py \
  tests/unit/scripts/test_check_mlb_live_secondary.py \
  tests/unit/autopilot/test_live_secondary.py -q
uv run ruff check src/sibyl/autopilot/mlb_look1.py \
  src/sibyl/autopilot/mlb_provenance_status.py \
  scripts/finalize_mlb_legacy_provenance_status.py \
  src/sibyl/autopilot/live_secondary.py scripts/check_mlb_live_secondary.py
```

Expected: all tests pass.

- [ ] **Step 7: Commit**

```bash
git add src/sibyl/autopilot/mlb_look1.py \
  src/sibyl/autopilot/mlb_provenance_status.py \
  scripts/finalize_mlb_legacy_provenance_status.py \
  tests/unit/autopilot/test_mlb_look1.py \
  tests/unit/autopilot/test_mlb_provenance_status.py \
  tests/unit/scripts/test_finalize_mlb_legacy_provenance_status.py \
  src/sibyl/autopilot/live_secondary.py \
  scripts/check_mlb_live_secondary.py \
  tests/unit/scripts/test_check_mlb_live_secondary.py \
  tests/unit/autopilot/test_live_secondary.py
git commit -m "fix(m4): pin MLB look one to its signed identity"
```

---

### Task 2: Hold only the promotion flip while look 1 accrues

**Files:**
- Modify: `src/sibyl/autopilot/sports_promotion.py`
- Modify: `tests/unit/autopilot/test_sports_promotion.py`
- Create: `tests/unit/cli/test_models_auto_promote.py`

**Interfaces:**
- Consumes: `SIGNED_MLB_LOOK1_RULE` and an injected M4 evidence loader.
- Produces:
  - `EvidenceLockDecision`
  - `evaluate_mlb_look1_lock(incumbent, evidence_loader) -> EvidenceLockDecision`
  - an added `evidence_lock` field on `SportsPromotionDecision`.
  - a production default that resolves the qualifying promotion event from PG
    and evaluates the signed rule after its `occurred_at`.

- [ ] **Step 1: Write failing evidence-lock tests**

```python
@pytest.mark.parametrize("n_used", [60, 99])
def test_metric_winner_is_held_while_exact_mlb_look_is_incomplete(
    registry,
    n_used: int,
) -> None:
    registry.seed_production("mlb_20260712", version=0)
    registry.seed_metric_winning_candidate("mlb_20260727")

    decision = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260727",
        registry=registry,
        incumbent_live_counter=lambda *_: 100,
        mlb_look1_loader=lambda: evidence(
            verdict="INSUFFICIENT_N", n_used=n_used
        ),
    )

    assert decision.promote is False
    assert decision.evidence_lock.held is True
    assert registry.get("mlb_20260727").status == "experimental"
    assert registry.get("mlb_20260712").status == "production"
```

Cover release conditions:

```python
@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_rendered_100_game_verdict_releases_lock(registry, verdict: str) -> None:
    registry.seed_production("mlb_20260712", version=0)
    registry.seed_metric_winning_candidate("mlb_20260727")
    decision = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260727",
        registry=registry,
        incumbent_live_counter=lambda *_: 100,
        mlb_look1_loader=lambda: evidence(verdict=verdict, n_used=100),
    )
    assert decision.evidence_lock.held is False
    assert decision.promote is True
```

Add the unavailable-provenance branch:

```python
def test_unavailable_legacy_provenance_releases_only_after_prospective_100_game_window(
    registry,
) -> None:
    status = provenance_status(
        status="unavailable",
        recorded_at=PROSPECTIVE_BOUNDARY,
    )
    held = run_default_lock(registry, status=status, n_used=99)
    released = run_default_lock(registry, status=status, n_used=100)
    assert held.evidence_lock.held is True
    assert released.evidence_lock.held is False
    assert released.evidence_lock.release_path == "forward_only"
    assert released.evidence_lock.qualifies_m4 is False
```

Assert the unlock evaluator selects only forecasts at/after the immutable
status `recorded_at`, uses the unchanged 100-game market rule, and emits a
rendered PASS or FAIL. A missing/unsigned status artifact continues to hold.

Also assert:

- an unknown/erroring evidence load holds fail-closed;
- omitting `mlb_look1_loader` calls the signed PG evaluator and holds at both
  60 and 99 games;
- the real `sibyl model auto-promote mlb` caller follows that default path;
- a different domain or MLB incumbent identity is unaffected;
- `dry_run=True` reports the same hold;
- candidate training/artifact/metric evaluation occurs before the status-flip
  hold is applied.

- [ ] **Step 2: Run tests and verify the current 50-game gap**

Run:

```bash
uv run pytest tests/unit/autopilot/test_sports_promotion.py -q
```

Expected: a metric winner can currently displace `mlb_20260712 v0` once the
generic 50-game incumbent window clears, even though M4 still needs 100 usable
market-paired games.

- [ ] **Step 3: Implement the exact evidence lock**

```python
@dataclass(frozen=True)
class EvidenceLockDecision:
    applies: bool
    held: bool
    candidate: str | None
    candidate_version: int | None
    n_used: int | None
    n_target: int
    verdict: str | None
    provenance_status: str | None
    release_path: Literal["exact_or_forward", "forward_only"] | None
    qualifies_m4: bool
    reason: str
```

Add `EvidenceLockDecision.not_applicable()` as the default-value factory on
`SportsPromotionDecision` so existing pure-gate callers do not need to
construct an operational lock result.

Policy:

- applies only when current production is exactly `mlb_20260712 v0`;
- holds for `INSUFFICIENT_N` with `n_used < 100`;
- holds when evidence cannot be loaded or identity/rule fields mismatch;
- releases only on an exact signed PASS or FAIL with `n_used >= 100`;
- when Task 1 finalizes the Task-0 assessment as a hash-backed
  `legacy_provenance_status="unavailable"`,
  the exact look remains permanently ineligible for M4, but the lock evaluates
  a new prospective 100-game window beginning at that status timestamp;
- the unavailable status must bind the exact signed identity, thresholds,
  baseline, ADR/code hashes, and prospective boundary before the first
  eligible unlock row;
- a rendered PASS or FAIL of that prospective window releases only to
  `release_path="forward_only"` and never qualifies the incumbent for M4;
- never changes the metric-gate result before the final flip.

Run this after `evaluate_sports_promotion` has established a metric winner and
before `registry.promote`. Preserve `deltas` and `new_features` in the held
decision.

Add `mlb_look1_loader: Callable[[], MlbLook1Evidence] | None = None` to
`auto_promote_domain`. When the exact signed incumbent is production and the
argument is `None`, use `get_db()` to resolve the exact qualifying promotion
event, then call `evaluate_mlb_look1` with its `occurred_at`. If the exact
Task-1 typed loader verifies the finalized manifest-backed status and it says
provenance is unavailable, call the same evaluator with the status
`recorded_at`, label the result
`provenance_unavailable_unlock`, and apply the forward-only policy above. A
missing/unsigned status, DB/query failure, identity mismatch, or incomplete
result holds fail-closed.
Never substitute the generic incumbent-live counter or a calendar-day
boundary for this production evaluation.

Do not replace the existing general
`_incumbent_window_hold`; the signed M4 lock is an additional exact-identity
constraint.

- [ ] **Step 4: Add structured observability**

The decision log must include:

```text
evidence_lock_applies
evidence_lock_held
evidence_lock_candidate
evidence_lock_candidate_version
evidence_lock_n_used
evidence_lock_n_target
evidence_lock_verdict
```

This makes daily contingency-candidate preparation visible without implying a
promotion occurred.

- [ ] **Step 5: Run tests and static checks**

Run:

```bash
uv run pytest tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/autopilot/test_mlb_look1.py \
  tests/unit/cli/test_models_auto_promote.py -q
uv run ruff check src/sibyl/autopilot/sports_promotion.py \
  tests/unit/autopilot/test_sports_promotion.py
```

Expected: all tests pass.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/autopilot/sports_promotion.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/cli/test_models_auto_promote.py
git commit -m "feat(m4): hold MLB promotion flips until look one renders"
```

---

### Task 3: Transactional append-only promotion events

**Files:**
- Create: `migrations/versions/<NNN>_model_promotion_events.py`
- Create: `src/sibyl/models/promotion_events.py`
- Create: `tests/unit/models/test_promotion_events.py`
- Create: `tests/integration/test_migration_<NNN>_model_promotion_events.py`
- Modify: `.gitignore`
- Modify: `src/sibyl/models/registry.py`
- Modify: `tests/unit/models/test_registry.py`
- Modify: `tests/unit/models/test_registry_pg.py`
- Modify: `src/sibyl/autopilot/sports_promotion.py`
- Modify: `tests/unit/autopilot/test_sports_promotion.py`

**Interfaces:**
- Consumes: candidate/incumbent registry rows plus the sports gate decision.
- Produces:
  - `PromotionProvenance`
  - `PromotionEvent`
  - `ModelRegistry.promote(..., provenance=...) -> str | None`
  - `find_promotion_event(db, event_id) -> PromotionEvent | None`
  - `find_qualifying_promotion_events(db, identity) -> list[PromotionEvent]`.

- [ ] **Step 1: Write the migration tests**

The integration test upgrades through `<NNN>` and asserts:

- table and indexes exist;
- nullable typed forward-rule JSON/hash columns exist;
- an insert succeeds;
- UPDATE and DELETE both fail through the append-only trigger;
- downgrade removes the trigger/function/table cleanly.

- [ ] **Step 2: Write failing atomic-promotion tests**

For the PG fake connection, assert one transaction contains:

1. `SELECT ... FOR UPDATE` for the candidate;
2. `SELECT ... FOR UPDATE` for the incumbent status holder;
3. incumbent demotion;
4. candidate promotion;
5. `INSERT INTO model_promotion_events`;
6. one commit.

```python
def test_pg_promotion_rolls_back_status_flip_when_event_insert_fails(fake_db) -> None:
    fake_db.fail_on = "INSERT INTO model_promotion_events"
    with pytest.raises(RuntimeError):
        registry.promote(
            "mlb_20260727",
            "production",
            provenance=promotion_provenance(),
        )
    assert fake_db.transaction_rolled_back is True
```

Add a sports-path test that the applied event carries:

- `source="sports_promotion"`;
- candidate/incumbent IDs and versions;
- validation `n`;
- candidate/incumbent metrics;
- deltas and effective thresholds;
- the evidence-lock decision;
- Git SHA.

For a generic armed-forward fixture, assert the caller preallocates the
promotion event UUID and supplies a canonical forward-rule envelope containing
that UUID. The same PG transaction must insert the exact payload/hash with the
event and flip registry status. If envelope/hash validation or event insertion
fails, the status flip rolls back. A concurrent reader must never observe
`production` without the matching committed envelope. Task 6 supplies the
concrete `ForwardM4Rule` and exact ADR-025 validation.

- [ ] **Step 3: Implement the promotion-event migration**

Allocate the revision first:

```bash
uv run alembic heads
```

Take the next free integer after that head, use it for both `revision` and the
file name, and set `down_revision` to the exact head just printed. Do not reuse
`058`. Then create:

```sql
CREATE TABLE model_promotion_events (
    event_id UUID PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source TEXT NOT NULL,
    applied BOOLEAN NOT NULL,
    transactional BOOLEAN NOT NULL,
    retroactive BOOLEAN NOT NULL DEFAULT FALSE,
    dry_run BOOLEAN NOT NULL DEFAULT FALSE,
    domain TEXT NOT NULL,
    candidate_model_id TEXT NOT NULL,
    candidate_version INTEGER NOT NULL,
    incumbent_model_id TEXT,
    incumbent_version INTEGER,
    candidate_status_before TEXT,
    candidate_status_after TEXT,
    incumbent_status_before TEXT,
    incumbent_status_after TEXT,
    validation_n INTEGER,
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    deltas JSONB NOT NULL DEFAULT '{}'::jsonb,
    thresholds JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence_lock JSONB NOT NULL DEFAULT '{}'::jsonb,
    forward_m4_rule JSONB,
    forward_m4_rule_sha256 TEXT,
    git_sha TEXT,
    evidence_uri TEXT,
    evidence_sha256 TEXT,
    provenance_completeness TEXT NOT NULL,
    unknown_fields JSONB NOT NULL DEFAULT '[]'::jsonb,
    inferred_fields JSONB NOT NULL DEFAULT '{}'::jsonb,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
)
```

Add:

- identity/time index on
  `(domain, candidate_model_id, candidate_version, occurred_at DESC)`;
- partial unique index preventing duplicate applied legacy imports for the same
  identity/source;
- trigger function that raises on UPDATE or DELETE.

Validate present Git/evidence hashes in Python before insertion. Future
transactional sports promotions require `provenance_completeness="complete"`,
no unknown/inferred fields, all status fields available, and a valid Git SHA.
When `forward_m4_rule` is present, require its valid SHA-256, candidate
identity, preallocated event ID, schema version, and canonical bytes. Task 6's
concrete producer/verifier additionally pins every ADR-025 constant.
The one legacy source may be explicitly partial with nullable historical
fields. Keep DB checks modest so future schemas can add sources without a
table rewrite.

- [ ] **Step 4: Implement typed provenance**

`PromotionProvenance` contains decision-time facts supplied by the caller:

```python
@dataclass(frozen=True)
class PromotionProvenance:
    event_id: UUID
    source: Literal["sports_promotion", "operator", "sports_promotion_legacy_import"]
    occurred_at: datetime
    validation_n: int | None
    metrics: Mapping[str, Any]
    deltas: Mapping[str, float]
    thresholds: Mapping[str, float | int]
    evidence_lock: Mapping[str, Any]
    forward_m4_rule: Mapping[str, Any] | None
    forward_m4_rule_sha256: str | None
    git_sha: str
    dry_run: bool = False
    retroactive: bool = False
    evidence_uri: str | None = None
    evidence_sha256: str | None = None
    provenance_completeness: Literal["complete", "partial"] = "complete"
    unknown_fields: tuple[str, ...] = ()
    inferred_fields: Mapping[str, Any] = field(default_factory=dict)
```

The registry enriches this with actual before/after identities and statuses
inside the locked transaction. Callers cannot spoof those fields. The ordinary
provenance factory generates a UUID and no forward rule. The armed M4 path
preallocates the UUID, builds the exact rule around it before calling
`promote`, and passes both canonical payload and hash.

- [ ] **Step 5: Extend `ModelRegistry.promote` compatibly**

Signature:

```python
def promote(
    self,
    model_id: str,
    to_status: str = "production",
    *,
    provenance: PromotionProvenance | None = None,
) -> str | None:
```

- Existing manual callers remain valid and return `None`.
- PG plus provenance returns the inserted event ID.
- For `source="sports_promotion"`, require `applied=true`,
  `transactional=true`, `retroactive=false`, complete provenance, and a valid
  Git SHA.
- JSON promotions append a mirror event to
  `models/promotion_events.jsonl` after saving the registry and stamp
  `transactional=false`; production M4 must reject that mirror.

Add these generated local/runtime artifacts to `.gitignore`:

```gitignore
/models/promotion_events.jsonl
/data/research/adr025_mlb_look1/
/data/research/adr025_mlb_look1_latest.json
/data/research/adr025_mlb_unlock/
/data/research/adr025_mlb_unlock_latest.json
/data/research/adr025_mlb_forward/
/data/research/adr025_mlb_forward_latest.json
/data/research/adr025_mlb_forward_rule.json
```

The PG transaction locks/selects candidate and incumbent rows before mutation,
then inserts the fully enriched event before commit.

- [ ] **Step 6: Wire sports auto-promotion**

When a decision promotes and is not a dry run, construct provenance from the
actual decision and effective gate parameters, then call:

```python
event_id = registry.promote(
    cand.model_id,
    "production",
    provenance=provenance,
)
```

Log `promotion_event_id`. If the event insert fails, the registry flip rolls
back and `auto_promote_domain` returns a non-promoting fail-closed decision.

- [ ] **Step 7: Run migration, registry, and sports tests**

Run:

```bash
uv run pytest tests/unit/models/test_promotion_events.py \
  tests/unit/models/test_registry.py \
  tests/unit/models/test_registry_pg.py \
  tests/unit/autopilot/test_sports_promotion.py -q
uv run pytest tests/integration/test_migration_<NNN>_model_promotion_events.py \
  -o "addopts=" -q
uv run ruff check src/sibyl/models/promotion_events.py \
  src/sibyl/models/registry.py src/sibyl/autopilot/sports_promotion.py \
  migrations/versions/<NNN>_model_promotion_events.py
```

Expected: unit tests pass; the integration test passes against devdb01.

- [ ] **Step 8: Commit**

```bash
git add .gitignore migrations/versions/<NNN>_model_promotion_events.py \
  src/sibyl/models/promotion_events.py src/sibyl/models/registry.py \
  src/sibyl/autopilot/sports_promotion.py \
  tests/unit/models/test_promotion_events.py tests/unit/models/test_registry.py \
  tests/unit/models/test_registry_pg.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/integration/test_migration_<NNN>_model_promotion_events.py
git commit -m "feat(models): persist promotions with registry transactions"
```

---

### Task 4: Import the one pre-migration MLB promotion honestly

**Files:**
- Create: `scripts/import_legacy_mlb_promotion.py`
- Create: `tests/unit/scripts/test_import_legacy_mlb_promotion.py`
- Modify: `src/sibyl/models/promotion_events.py`
- Modify: `tests/unit/models/test_promotion_events.py`

**Interfaces:**
- Consumes: the Task-0 byte-for-byte structured journal export and current
  exact registry row as corroboration.
- Produces: one
  `source="sports_promotion_legacy_import"` event with
  `retroactive=true`, `transactional=false`, and explicit partial provenance.

- [ ] **Step 1: Write failing import tests**

```python
def test_import_hashes_journal_and_never_mutates_registry(tmp_path: Path, fake_db) -> None:
    journal = tmp_path / "jul12.jsonl"
    journal.write_bytes(structured_same_invocation_journal_bytes())
    before = fake_db.registry_snapshot()

    event = import_legacy_promotion(
        db=fake_db,
        journal_path=journal,
        identity=ModelIdentity("mlb_20260712", 0),
        location_policy=EvidenceLocationPolicy.for_test(tmp_path),
    )

    assert fake_db.registry_snapshot() == before
    assert event.source == "sports_promotion_legacy_import"
    assert event.applied is True
    assert event.retroactive is True
    assert event.transactional is False
    assert event.occurred_at == promoted_journal_timestamp()
    assert event.provenance_completeness == "partial"
    assert "git_sha" in event.unknown_fields
    assert event.evidence_sha256 == sha256(journal.read_bytes()).hexdigest()
```

Reject:

- missing structured decision or promotion record;
- records from different `_SYSTEMD_INVOCATION_ID` values;
- a decision that did not recommend promotion;
- missing candidate identity or journal timestamp;
- wrong registry domain/version;
- duplicate import;
- derived `occurred_at >= recorded_at`;
- evidence outside the durable allowed root, including `/tmp`;
- absent evidence hash/file.

`EvidenceLocationPolicy.for_test` is an explicit unit-test seam for a
temporary filesystem. The production CLI always uses
`EvidenceLocationPolicy.production()`, requires the configured durable
`/home/sibyl/.local/share/sibyl/provenance/` root, and rejects `/tmp`. Add a
CLI-level test for that production rejection.

- [ ] **Step 2: Run tests and confirm the importer is missing**

Run:

```bash
uv run pytest tests/unit/scripts/test_import_legacy_mlb_promotion.py \
  tests/unit/models/test_promotion_events.py -q
```

Expected: missing importer/API failures.

- [ ] **Step 3: Implement the legacy-only insertion path**

The importer must:

1. require exact `mlb_20260712 v0`;
2. read and hash the supplied journal bytes;
3. parse JSONL and require a same-invocation structured
   `sports_promotion.decision`/`sports_promotion.promoted` pair;
4. derive `occurred_at` from the promotion record's journal timestamp;
5. read the exact registry row without changing it;
6. populate only facts present in the journal, marking every unavailable field
   in `unknown_fields` and every registry-corroborated value in
   `inferred_fields`;
7. insert one retroactive event in its own transaction;
8. record durable `evidence_uri`, hash, import time, and an explanation in
   `metadata`;
9. print the event JSON as the final line.

It must never call `ModelRegistry.promote`.

This path does not claim the old status flip was atomic. It claims only that a
post hoc durable record was reconstructed from retained operational evidence.
The current registry row may corroborate model version/current status; it may
not fabricate historical before/after statuses, metrics, thresholds, or Git
SHA.

- [ ] **Step 4: Add the exact acceptance predicate**

`is_qualifying_m4_promotion_event(event, identity)` accepts:

1. a future `source="sports_promotion"` event with
   `applied=true`, `transactional=true`, and `retroactive=false`; or
2. only for `ModelIdentity("mlb_20260712", 0)`, one
   `source="sports_promotion_legacy_import"` event with
   `applied=true`, `dry_run=false`, `transactional=false`,
   `retroactive=true`, a nonempty
   durable evidence URI, a valid evidence SHA-256, the same-invocation journal
   proof, `provenance_completeness="partial"`, and an exact declaration of
   unknown/inferred fields.

It rejects `operator`, JSON-backend, dry-run, or identity-mismatched events.

- [ ] **Step 5: Run tests and static checks**

Run:

```bash
uv run pytest tests/unit/scripts/test_import_legacy_mlb_promotion.py \
  tests/unit/models/test_promotion_events.py -q
uv run ruff check scripts/import_legacy_mlb_promotion.py \
  src/sibyl/models/promotion_events.py
```

Expected: all tests pass.

- [ ] **Step 6: Commit**

```bash
git add scripts/import_legacy_mlb_promotion.py \
  tests/unit/scripts/test_import_legacy_mlb_promotion.py \
  src/sibyl/models/promotion_events.py \
  tests/unit/models/test_promotion_events.py
git commit -m "feat(m4): reconstruct the pre-migration MLB promotion"
```

---

### Task 5: Immutable daily M4 evidence artifacts

**Files:**
- Modify: `scripts/adr025_mlb_look1_watch.py`
- Modify: `tests/unit/scripts/test_adr025_mlb_look1_watch.py`
- Modify: `deploy/systemd-user/sibyl-adr025-mlb-look1.service`

**Interfaces:**
- Consumes: the exact checker output plus either a qualifying promotion event
  or the finalized hash-backed unavailable-provenance status.
- Produces:
  - timestamped immutable artifacts under
    `data/research/adr025_mlb_look1/`;
  - atomic
    `data/research/adr025_mlb_look1_latest.json`;
  - separately typed lock-release artifacts under
    `data/research/adr025_mlb_unlock/`.

- [ ] **Step 1: Write failing watcher tests**

```python
def test_watch_invokes_every_signed_argument(tmp_path: Path, fake_run) -> None:
    main_for_test(out_root=tmp_path, run=fake_run, now=NOW)
    assert fake_run.argv_contains(
        "--candidate", "mlb_20260712",
        "--candidate-version", "0",
        "--baseline", "market",
        "--n-target", "100",
        "--tolerance", "0.01",
        "--brier-ceiling", "0.25",
    )


def test_watch_writes_immutable_timestamp_and_atomic_latest(tmp_path: Path) -> None:
    first = run_valid_watch(tmp_path, now=NOW)
    second = run_valid_watch(tmp_path, now=NOW + timedelta(days=1))
    assert first.timestamped_path.exists()
    assert second.timestamped_path.exists()
    assert first.timestamped_path.read_bytes() != b""
    latest = json.loads((tmp_path / "adr025_mlb_look1_latest.json").read_text())
    assert latest["generated_at"] == (NOW + timedelta(days=1)).isoformat()
```

Reject a child payload with any wrong signed rule field, even when the child
exit code is zero.

Add an unavailable-provenance fixture. It writes
`evidence_mode="provenance_unavailable_unlock"`, binds the signed status
artifact/hash and prospective boundary, and never updates the exact-look
latest pointer or claims M4 PASS.

- [ ] **Step 2: Run tests and verify current mutable-latest behavior**

Run:

```bash
uv run pytest tests/unit/scripts/test_adr025_mlb_look1_watch.py -q
```

Expected: the current watcher omits candidate/version, deletes the prior latest
artifact before every run, and writes no immutable history.

- [ ] **Step 3: Refactor the watcher**

Load and verify the finalized typed status and its manifest before resolving
any event:

- `status="available"` selects the exact-look branch and must resolve the
  qualifying legacy/future promotion event;
- `status="unavailable"` selects the prospective unlock branch, must not query
  or require a promotion event, and uses `recorded_at` as the immutable lower
  bound;
- missing, malformed, future, wrong-rule, or tampered status/manifest evidence
  fails before running either branch.

Use a temporary child-output path. After an available-branch child completes:

1. parse and validate every signed field;
2. resolve the qualifying promotion event ID;
3. add `promotion_event_id`;
4. canonicalize the evidence JSON;
5. exclusive-create
   `data/research/adr025_mlb_look1/<UTC-basic-timestamp>.json`;
6. write a temporary latest file, fsync it, and `os.replace` it over the latest
   pointer.

Never delete the last good latest artifact before the child runs. A failed
child writes an error artifact to the timestamped directory but does not
replace latest with stale or partial evidence.

Persist:

- schema/rule versions and all six signed dimensions;
- candidate identity;
- coverage/drop counts;
- both Brier values, delta, both headrooms;
- verdict/reason;
- ordered-window SHA-256;
- first/last prediction, game-start, and settlement timestamps;
- `generated_at`, host, and Git SHA;
- qualifying promotion-event ID and provenance class
  (`transactional` or `legacy_import`).

When Task 0's status is `unavailable`, skip event resolution entirely. Run the
same quality calculation only over forecasts at/after its immutable
`recorded_at`, verify every selected row against that boundary, write immutable
history and latest under the distinct unlock namespace, and label the rendered
100-game result as lock-release evidence only. Bind the status and manifest
hashes. Never synthesize a promotion event or place this artifact at the exact
M4 path.

- [ ] **Step 4: Update systemd invocation**

Keep the daily 10:20 UTC cadence. Make the service pass no mutable threshold
overrides; the watch reads `SIGNED_MLB_LOOK1_RULE`.

Keep the current exit policy:

- `INSUFFICIENT_N` and PASS exit 0;
- FAIL exits 2 and pages the operator;
- malformed/error exits 1.

- [ ] **Step 5: Run watcher and unit verification**

Run:

```bash
uv run pytest tests/unit/scripts/test_adr025_mlb_look1_watch.py \
  tests/unit/scripts/test_check_mlb_live_secondary.py -q
systemd-analyze verify deploy/systemd-user/sibyl-adr025-mlb-look1.service
```

Expected: tests pass and the service verifies.

- [ ] **Step 6: Commit**

```bash
git add scripts/adr025_mlb_look1_watch.py \
  tests/unit/scripts/test_adr025_mlb_look1_watch.py \
  deploy/systemd-user/sibyl-adr025-mlb-look1.service
git commit -m "feat(m4): persist pinned daily MLB evidence"
```

---

### Task 6: Typed M4 release verifier and shell bridge

**Files:**
- Create: `src/sibyl/autopilot/mlb_forward_m4.py`
- Create: `src/sibyl/release/m4_verifier.py`
- Modify: `src/sibyl/autopilot/sports_promotion.py`
- Create: `scripts/adr025_mlb_forward_watch.py`
- Create: `scripts/verify_m4_evidence.py`
- Create: `deploy/systemd-user/sibyl-adr025-mlb-forward.service`
- Create: `deploy/systemd-user/sibyl-adr025-mlb-forward.timer`
- Create: `tests/unit/autopilot/test_mlb_forward_m4.py`
- Modify: `tests/unit/autopilot/test_sports_promotion.py`
- Create: `tests/unit/release/test_m4_verifier.py`
- Create: `tests/unit/scripts/test_adr025_mlb_forward_watch.py`
- Create: `tests/unit/scripts/test_verify_m4_evidence.py`
- Create: `tests/unit/scripts/test_verify_release_criteria_m4.py`
- Modify: `scripts/verify_release_criteria.sh` (the `check_m4` function only)
- Consumes (created by campaign plan Task 7, not modified here):
  `src/sibyl/release/harness.py`, `tests/unit/scripts/conftest.py`

**Interfaces:**
- Consumes: an explicitly typed exact-look or forward artifact, current ledger
  rows, promotion event, and (for contingency) the rendered look-1 artifact.
- Produces:
  - `ForwardM4Rule` and immutable forward evidence;
  - `verify_m4_evidence(inputs: M4VerificationInputs) -> M4VerificationReport`
  - one JSON CLI object consumed by `check_m4`.

- [ ] **Step 1: Write adversarial verifier tests**

Start with a valid exact-look fixture, then mutate:

```python
@pytest.mark.parametrize(
    "mutation, reason",
    [
        ("wrong_candidate", "candidate"),
        ("wrong_version", "version"),
        ("wrong_n_target", "n_target"),
        ("wrong_tolerance", "tolerance"),
        ("wrong_ceiling", "ceiling"),
        ("insufficient_n", "100"),
        ("verdict_fail", "verdict"),
        ("brier_over_ceiling", "ceiling"),
        ("relative_regression", "relative"),
        ("window_hash_mismatch", "window"),
        ("missing_promotion_event", "promotion"),
        ("manual_event", "promotion"),
        ("json_nontransactional_event", "transactional"),
        ("legacy_event_wrong_identity", "legacy"),
        ("quarantined_row_in_hash", "window"),
        ("dry_run_event", "dry_run"),
        ("promotion_after_first_forecast", "promotion"),
        ("artifact_before_last_settlement", "artifact"),
        ("incoherent_status_transition", "status"),
        ("future_event_timestamp", "future"),
    ],
)
def test_m4_fails_closed(valid_bundle, mutation: str, reason: str) -> None:
    valid_bundle.apply(mutation)
    report = verify_m4_evidence(valid_bundle.inputs())
    assert report.status == "FAIL"
    assert reason in " ".join(report.reasons).lower()
```

Add the one accepted legacy case:

```python
def test_exact_mlb_v0_hash_backed_legacy_import_qualifies(valid_bundle) -> None:
    valid_bundle.use_exact_legacy_event()
    assert verify_m4_evidence(valid_bundle.inputs()).status == "PASS"
```

Add typed contingency tests:

```python
def test_forward_candidate_passes_only_after_rendered_look_and_merit_promotion(
    valid_forward_bundle,
) -> None:
    report = verify_m4_evidence(
        valid_forward_bundle.inputs(mode="forward")
    )
    assert report.status == "PASS"
    assert report.mode == "forward"


def test_forward_candidate_accepts_rendered_provenance_unavailable_unlock(
    valid_forward_bundle,
) -> None:
    valid_forward_bundle.replace_look1_with_signed_unlock(n_used=100)
    report = verify_m4_evidence(valid_forward_bundle.inputs(mode="forward"))
    assert report.status == "PASS"


@pytest.mark.parametrize(
    "mutation, reason",
    [
        ("look1_or_unlock_still_accumulating", "prerequisite"),
        ("operator_promotion", "merit"),
        ("legacy_promotion", "transactional"),
        ("candidate_identity_drift", "candidate"),
        ("rule_missing_from_promotion_event", "atomic"),
        ("rule_event_id_or_hash_mismatch", "rule"),
        ("anchor_written_after_first_forward_row", "prospective"),
        ("missing_checkpoint", "checkpoint"),
        ("checkpoint_breach", "breach"),
        ("only_99_forward_games", "100"),
        ("prepromotion_forward_row", "promotion"),
    ],
)
def test_forward_path_fails_closed(
    valid_forward_bundle,
    mutation: str,
    reason: str,
) -> None:
    valid_forward_bundle.apply(mutation)
    report = verify_m4_evidence(valid_forward_bundle.inputs(mode="forward"))
    assert report.status == "FAIL"
    assert reason in " ".join(report.reasons).lower()
```

- [ ] **Step 2: Run tests and confirm missing verifier failures**

Run:

```bash
uv run pytest tests/unit/autopilot/test_mlb_forward_m4.py \
  tests/unit/release/test_m4_verifier.py \
  tests/unit/scripts/test_adr025_mlb_forward_watch.py \
  tests/unit/scripts/test_verify_m4_evidence.py -q
```

Expected: missing-module failures.

- [ ] **Step 3: Implement strict recomputation**

The verifier:

1. validates artifact schema/rule and exact six signed dimensions;
2. recomputes the first-100 market-paired window from the ledger;
3. verifies candidate/version, coverage, Brier values, headrooms, verdict, and
   window hash;
4. loads `promotion_event_id`;
5. applies `is_qualifying_m4_promotion_event`;
6. verifies temporal order:
   `promotion.occurred_at <= first_prediction < first_game_start`,
   every look row follows promotion, every settlement precedes artifact
   generation, and the event/artifact timestamps are not in the future;
7. verifies `dry_run=false`, `applied=true`, and coherent before/after status
   transitions, subject only to the explicitly declared legacy unknowns;
8. returns every mismatch.

M4 PASS does not require the model still to be production after a rendered
PASS; the evidence lock may legitimately release and a later ordinary
merit-gated promotion may supersede it. It does require that the exact model
was promoted on merit and subsequently passed its signed live look.

If look 1 is FAIL, this verifier remains FAIL even after an operator revoke.
It cannot be reinterpreted as a forward PASS.

- [ ] **Step 4: Implement the typed forward contingency**

Before the normally merit-winning candidate is promoted, construct
`ForwardM4Rule` with a preallocated promotion-event UUID. Pass its canonical
payload/hash inside `PromotionProvenance`. The PG transaction commits the
registry flip, promotion event, and exact forward rule atomically; MVCC
therefore prevents any production reader from observing the promoted status
without the rule. The rule binds:

- exact new candidate ID/version;
- exact complete transactional
  `source="sports_promotion"` event ID/hash;
- `dry_run=false`, `applied=true`, and merit-gate metrics/thresholds;
- exact ADR-025/code anchor `DEFAULT_ANCHOR_EXCESS = -0.0096` and the source
  ADR/code hashes;
- exact `FORWARD_CHECKPOINTS = (19, 50, 100)`;
- tolerance `0.01 * sqrt(100 / n)` and final-only absolute Brier ceiling
  `0.25`;
- activation time, Git SHA, and rule hash.

After commit, exclusive-create
`data/research/adr025_mlb_forward_rule.json` by materializing the canonical rule
already stored in the event. The file is a durable operational mirror, not the
actuation boundary. A crash before materialization is recoverable from the
append-only PG event and cannot create an unruled prediction interval. A byte
or hash mismatch fails closed.

Wire this into `auto_promote_domain` only when the exact look rendered FAIL or
the unavailable-provenance unlock released `forward_only`. After the ordinary
sports gate identifies its winner but before `registry.promote`, preallocate
the event UUID, build the exact candidate/version rule, and attach it to the
promotion provenance. If rule construction/validation fails, hold the flip;
never promote a contingency candidate first and try to add its rule later.

The forward watcher reuses `evaluate_forward_gate`, writes immutable
timestamped artifacts, and atomically updates a latest pointer. It includes
ordered event/window hashes at every reached checkpoint. Only the final
100-game PASS qualifies; any earlier checkpoint breach is permanently
retained as FAIL.

Ship a daily 10:25 UTC user timer disabled by default. The runbook enables it
only after a normally promoted contingency candidate has an exclusive
`ForwardM4Rule` snapshot.

Forward-mode M4 additionally requires:

- either the original look 1 rendered PASS/FAIL, or the exact hash-backed
  unavailable-provenance status produced a 100-game prospective unlock
  PASS/FAIL; neither may be accumulating;
- the evidence lock was therefore eligible to release, with the unavailable
  branch explicitly restricted to `forward_only`;
- the candidate won the unchanged ordinary sports gate and was promoted by a
  complete future PG transaction, never by operator/legacy/JSON paths;
- the exact rule and promotion became visible in one PG commit before every
  forward row;
- all 100 rows are genuine post-promotion pre-game forecasts;
- the artifact was generated after the last settlement.

This path prepares the next merit candidate without forcing promotion or
amending thresholds.

Golden tests assert the exact anchor, checkpoints, tolerance at each
checkpoint, and final-only ceiling. A caller-supplied/dynamic anchor or
`20/40/60/80/100` sequence is schema drift and fails.

- [ ] **Step 5: Implement the CLI**

Default paths and DB come from the production repo/environment:

```text
--mode auto|look1|forward
--look1-artifact data/research/adr025_mlb_look1_latest.json
--unlock-artifact data/research/adr025_mlb_unlock_latest.json
--forward-artifact data/research/adr025_mlb_forward_latest.json
--event-id from artifact
--db get_db()
```

`mode=auto` tries the exact look-1 path first. It may consider the forward path
only when either the exact look or signed prospective unlock has rendered and
the exact path does not qualify. It never selects evidence from current
registry identity alone.

Output:

```json
{
  "schema_version": 1,
  "gate": "M4",
  "status": "PASS",
  "mode": "look1",
  "candidate": "mlb_20260712",
  "candidate_version": 0,
  "n_used": 100,
  "brier_model": 0.248617,
  "brier_market": 0.247829,
  "relative_headroom": 0.009212,
  "absolute_headroom": 0.001383,
  "promotion_event_id": "uuid",
  "promotion_provenance_class": "legacy_import",
  "reasons": []
}
```

Exit zero only for PASS; missing/corrupt/unreachable evidence is FAIL with
exit 1.

- [ ] **Step 6: Replace M4 stdout scraping**

`check_m4` invokes only:

```bash
cd "$REMOTE_REPO" && .venv/bin/python scripts/verify_m4_evidence.py --mode auto \
  --look1-artifact data/research/adr025_mlb_look1_latest.json \
  --unlock-artifact data/research/adr025_mlb_unlock_latest.json \
  --forward-artifact data/research/adr025_mlb_forward_latest.json
```

Map only verifier `status=PASS` to M4 PASS. Missing output, SSH/DB failure,
malformed JSON, FAIL, or `INSUFFICIENT_N` is M4 FAIL. Preserve `--no-remote`
as the explicit SKIP path.

Remove the `MANUAL: attest promotion provenance` marker.

Extend the fake-SSH subprocess test to require the quoted remote `cd` and map
SSH failure, missing output, malformed JSON, or either verifier-mode FAIL to
M4 FAIL.

- [ ] **Step 7: Run verifier tests and shell validation**

Run:

```bash
uv run pytest tests/unit/autopilot/test_mlb_forward_m4.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/release/test_m4_verifier.py \
  tests/unit/scripts/test_adr025_mlb_forward_watch.py \
  tests/unit/scripts/test_verify_m4_evidence.py \
  tests/unit/scripts/test_verify_release_criteria_m4.py -q
bash -n scripts/verify_release_criteria.sh
systemd-analyze verify \
  deploy/systemd-user/sibyl-adr025-mlb-forward.service \
  deploy/systemd-user/sibyl-adr025-mlb-forward.timer
```

Expected: tests pass and Bash syntax is valid.

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/autopilot/mlb_forward_m4.py \
  src/sibyl/autopilot/sports_promotion.py \
  src/sibyl/release/m4_verifier.py scripts/adr025_mlb_forward_watch.py \
  scripts/verify_m4_evidence.py \
  deploy/systemd-user/sibyl-adr025-mlb-forward.service \
  deploy/systemd-user/sibyl-adr025-mlb-forward.timer \
  tests/unit/autopilot/test_mlb_forward_m4.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/release/test_m4_verifier.py \
  tests/unit/scripts/test_adr025_mlb_forward_watch.py \
  tests/unit/scripts/test_verify_m4_evidence.py \
  tests/unit/scripts/test_verify_release_criteria_m4.py \
  scripts/verify_release_criteria.sh
git commit -m "feat(release): verify M4 identity and promotion provenance"
```

---

### Task 7: M4 runbook, legacy import, and contingency preparation

**Files:**
- Create: `docs/runbooks/v11-m4-promotion-provenance.md`
- Modify: `docs/adr/025-mlb-nhl-leakage-rebaseline.md`
- Modify: `docs/adr/026-v1.1-readiness.md`
- Modify: `docs/KEY_CLASSES.md`
- Modify: `deploy/README.md`

**Interfaces:**
- Consumes: all prior tasks.
- Produces: exact migration, legacy-import, monitoring, PASS, FAIL, and
  contingency procedure.

- [ ] **Step 1: Verify the Task-0 evidence and operational hold**

Require the durable
`/home/sibyl/.local/share/sibyl/provenance/mlb-20260712/` manifest, validate
every hash, and re-check the same-invocation structured decision/promotion
pair. Do not recapture into `/tmp` or regenerate the evidence after
deployment.

Verify the weekly auto-promotion timer remains held while candidate training
and dry-run merit evaluation continue. If the required journal pair is absent,
mark the legacy path ineligible and follow the typed forward contingency; do
not invent an event or re-promote the model.

- [ ] **Step 2: Write migration/import/deploy steps**

Include:

1. database backup;
2. while the weekly promotion timer remains held, deploy the exact signed
   rule/status finalizer and run it against the Task-0 assessment and
   `source_manifest.sha256`;
3. verify the resulting typed status and final manifest, fsync them, and make
   the provenance directory read-only;
4. Alembic upgrade to head (the allocated `<NNN>` promotion-event revision);
5. dry inspection of the exact registry row, then branch:
   - `available`: perform one legacy import using the durable journal file,
     derive occurrence time in the importer, leave missing Git/status fields
     explicit, and query the inserted immutable event;
   - `unavailable`: perform no import and require no event; deploy the
     prospective unlock path from the status `recorded_at`;
6. deploy/restart the daily watcher;
7. verify the next exact artifact pins all rule fields and event ID, or the
   next unlock artifact pins the status/manifest hashes and contains no event;
8. deploy and test the signed evidence lock, then re-enable the weekly timer.

- [ ] **Step 3: Document daily monitoring**

Daily report must show:

- `n_used / 100`;
- model and market Brier;
- delta;
- relative and absolute headroom;
- promotion-event ID/class;
- evidence-lock status;
- next candidate's ordinary metric-gate decision, without changing status.

The absolute-ceiling margin is intentionally displayed because it is narrow,
but no alert may change the signed threshold.

- [ ] **Step 4: Document PASS and FAIL branches**

PASS:

- preserve the exact immutable 100-game artifact;
- disable the one-shot look-1 watcher if desired;
- run `verify_m4_evidence.py`;
- allow the evidence lock to release;
- run the full release scorecard.

UNAVAILABLE LEGACY PROVENANCE:

- preserve the immutable hash-backed `status="unavailable"` artifact;
- keep the exact incumbent M4 path permanently ineligible;
- accrue the separate prospective market-comparison unlock from the status
  artifact's `recorded_at`;
- hold at 99 usable games and release only after a rendered 100-game PASS or
  FAIL with `release_path="forward_only"` and `qualifies_m4=false`;
- let the next candidate compete and promote only through the unchanged
  ordinary sports gate and a complete future PG transaction.

FAIL:

- execute the existing operator revoke action;
- retain the failed artifact and event;
- allow the next normally trained candidate to compete under the existing
  sports merit gate;
- require a new exact candidate/version plus ADR-025 forward-gate evidence for
  M4;
- require the candidate's complete transactional merit-promotion event,
  prospective forward-rule snapshot, all checkpoints, and 100 post-promotion
  games;
- never amend thresholds in response to this result.

- [ ] **Step 5: Update ADRs and catalogs**

ADR-025 must record:

- the exact signed rule object;
- evidence-lock semantics;
- query exclusion of quarantined rows;
- immutable artifact fields;
- the one exact retroactive-provenance exception.

ADR-026 must replace manual provenance with the typed M4 verifier and preserve
the typed forward-candidate contingency. Add the new modules/event table and
disabled-by-default forward watcher units to `KEY_CLASSES.md` and
`deploy/README.md`.

- [ ] **Step 6: Run the complete focused suite**

Run:

```bash
uv run pytest \
  tests/unit/autopilot/test_live_secondary.py \
  tests/unit/autopilot/test_mlb_look1.py \
  tests/unit/autopilot/test_mlb_provenance_status.py \
  tests/unit/autopilot/test_sports_promotion.py \
  tests/unit/models/test_promotion_events.py \
  tests/unit/models/test_registry.py \
  tests/unit/models/test_registry_pg.py \
  tests/unit/scripts/test_check_mlb_live_secondary.py \
  tests/unit/scripts/test_finalize_mlb_legacy_provenance_status.py \
  tests/unit/scripts/test_adr025_mlb_look1_watch.py \
  tests/unit/autopilot/test_mlb_forward_m4.py \
  tests/unit/scripts/test_adr025_mlb_forward_watch.py \
  tests/unit/scripts/test_import_legacy_mlb_promotion.py \
  tests/unit/release/test_m4_verifier.py \
  tests/unit/scripts/test_verify_m4_evidence.py \
  tests/unit/scripts/test_verify_release_criteria_m4.py \
  tests/unit/cli/test_models_auto_promote.py -q
bash -n scripts/verify_release_criteria.sh
systemd-analyze verify deploy/systemd-user/sibyl-adr025-mlb-look1.service \
  deploy/systemd-user/sibyl-adr025-mlb-forward.service \
  deploy/systemd-user/sibyl-adr025-mlb-forward.timer
```

Expected: all focused tests and syntax/unit checks pass.

- [ ] **Step 7: Run formatting and type checks**

Run:

```bash
uv run ruff check \
  src/sibyl/autopilot/mlb_look1.py \
  src/sibyl/autopilot/mlb_provenance_status.py \
  src/sibyl/autopilot/mlb_forward_m4.py \
  src/sibyl/autopilot/sports_promotion.py \
  src/sibyl/models/promotion_events.py \
  src/sibyl/models/registry.py \
  src/sibyl/release/m4_verifier.py \
  scripts/check_mlb_live_secondary.py \
  scripts/finalize_mlb_legacy_provenance_status.py \
  scripts/adr025_mlb_look1_watch.py \
  scripts/adr025_mlb_forward_watch.py \
  scripts/import_legacy_mlb_promotion.py \
  scripts/verify_m4_evidence.py
uv run ruff format --check \
  src/sibyl/autopilot/mlb_look1.py \
  src/sibyl/autopilot/mlb_provenance_status.py \
  src/sibyl/autopilot/mlb_forward_m4.py \
  src/sibyl/models/promotion_events.py \
  src/sibyl/release/m4_verifier.py \
  scripts/import_legacy_mlb_promotion.py \
  scripts/finalize_mlb_legacy_provenance_status.py \
  scripts/adr025_mlb_forward_watch.py \
  scripts/verify_m4_evidence.py
uv run mypy \
  src/sibyl/autopilot/mlb_look1.py \
  src/sibyl/autopilot/mlb_provenance_status.py \
  src/sibyl/autopilot/mlb_forward_m4.py \
  src/sibyl/models/promotion_events.py \
  src/sibyl/release/m4_verifier.py
```

Expected: Ruff and mypy pass.

- [ ] **Step 8: Commit**

```bash
git add docs/runbooks/v11-m4-promotion-provenance.md \
  docs/adr/025-mlb-nhl-leakage-rebaseline.md \
  docs/adr/026-v1.1-readiness.md docs/KEY_CLASSES.md deploy/README.md
git commit -m "docs(m4): add promotion provenance and evidence runbook"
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
- [ ] Confirm explicit missing candidates never resolve to version 0.
- [ ] Confirm every M4 ledger query excludes quarantined rows.
- [ ] Confirm a metric-winning challenger remains unpromoted while the exact
  look has fewer than 100 usable market-paired games.
- [ ] Confirm the same challenger may promote normally after a rendered PASS or
  FAIL, subject to all ordinary gates.
- [ ] Confirm a future PG sports promotion rolls back if its event insert
  fails.
- [ ] Confirm the legacy event is visibly
  `retroactive=true, transactional=false`, explicitly partial, and never
  changed registry state.
- [ ] Confirm M4 rejects manual, dry-run, JSON-backend, wrong-identity, and
  unhashed legacy events.
- [ ] Confirm production lock evaluation uses the signed PG rule at 60 and 99
  games when no test loader is supplied.
- [ ] Confirm promotion precedes every qualifying forecast and artifact
  generation follows every settlement.
- [ ] Confirm forward mode requires a rendered look 1 or signed 100-game
  prospective unlock, a complete transactional merit promotion, a prospective
  rule snapshot, exact checkpoints `(19, 50, 100)`, and 100 post-promotion
  games.
- [ ] Confirm unavailable legacy provenance holds at 99, releases only
  `forward_only` at 100, and never qualifies the incumbent for M4.
- [ ] Confirm no generated journal export, exact-look artifact, unlock
  artifact, forward artifact, or forward-rule snapshot under
  `data/research/adr025_mlb_*` is committed.
