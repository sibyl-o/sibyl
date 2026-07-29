# v1.1 Campaign and Decision-Look Integrity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Seal the invalid 11-sleeve campaign without rewriting it, open a clean nine-survivor campaign, and make M1/M2 prove a scheduled look over the exact pre-registered inputs.

**Architecture:** A checked-in `CampaignSpec` owns immutable
hypothesis/control membership while an append-only event ledger reconstructs
the already-executed July-17 kills. The 22:30 Python return sweep becomes the
sole campaign-control writer; snapshots, quarantines, control, sweep sentinels,
authorizations, and the single fixed-sample look live under a
campaign-specific directory. The generator and verifier share one pure,
bounded look calculator, and the shell scorecard only maps its structured
result.

**Tech Stack:** Python 3.13, stdlib `tomllib`/`dataclasses`/`fcntl`/`hashlib`, pytest, TOML, JSON/JSONL, Bash, systemd user units, PostgreSQL `strategy_trials`.

**Depended on by:** `2026-07-27-v11-m5-continuous-health.md` and
`2026-07-27-v11-m4-promotion-provenance.md`. **Task 7 is load-bearing for
both** — it ships the shared release harness, so neither plan's release-gate
task can be implemented until it lands. Merge order is this plan → M5 → M4.

## Global Constraints

- Original campaign ID: `options-wave3-20260709`; exact Family-A `m = 11`; six historical control rows are immutable.
- New campaign ID: `options-wave3b-survivors`; exact Family-A `m = 9`;
  checked in as non-accruing `planned`.
- The July-17 campaign-log execution is historical fact; do not replace it
  with a July-27 execution timestamp.
- Global DSR `strategy_trials` is append-only: register nine restart attempts
  before activation, so the new campaign begins at `n_trials >= 21`.
- **No multiple-testing count may shrink because a sleeve was killed.** This
  binds three separate counters, not just the campaign's: the frozen campaign
  `m`, the global `strategy_trials`, and the runtime PSR/DSR `n_trials` inside
  `write_options_sleeve_returns.run_once`. The last one is derived from
  currently-active state today and is the one that silently regresses when the
  manifest rows flip to `excluded` (Task 1 Step 5).
- Original Family A preserves BH `m=11`; new Family A uses dependence-robust
  BY at frozen `m=9`.
- Post-kill butterfly/gamma rows stay byte-preserved but are quarantined and
  excluded; persisted killed states emit nothing after cutover.
- Never backfill, forward-pad, cash-fill, or recompute historical control rows.
- Raw per-sleeve returns remain in `data/research/options_sleeve_returns/<stem>.jsonl`.
- Campaign-derived artifacts live in `data/research/decision_campaigns/<campaign_id>/`.
- The thirtieth valid NYSE-session control row is look 1's cutoff; artifact
  generation happens no earlier than the next NYSE session and never includes
  buffer-day data.
- The cutoff timestamp is the row-30 sweep sentinel's actual `completed_at`,
  not the nominal 22:30 timer minute.
- The survivor campaign closes after one look.
- A separate activation-only PR must name a concrete future NYSE session
  after code deployment; no date in this planning PR starts accrual.
- Spec: `docs/superpowers/specs/2026-07-27-v11-campaign-integrity-design.md`.

---

### Task 0: Quiesce writers and preserve historical evidence

**Files:** No repository files. This is a fail-closed gmk preflight with a
durable evidence copy.

**Interfaces:**
- Consumes: user-unit journals, current raw returns, campaign log, current
  recommendation artifact, and unit state.
- Produces:
  `/home/sibyl/.local/share/sibyl/provenance/options-wave3-20260717/`
  plus a SHA-256 manifest, with both return-writer timers held.

- [ ] **Step 1: Stop both mutable return writers**

Run on gmk:

```bash
systemctl --user disable --now sibyl-options-sleeves.timer
systemctl --user disable --now sibyl-strat-returns.timer
systemctl --user is-active sibyl-options-sleeves.service
systemctl --user is-active sibyl-strat-returns.service
systemctl --user list-timers \
  sibyl-options-sleeves.timer sibyl-strat-returns.timer
```

Do not capture hashes until both services are inactive. Keep both timers held
through reconstruction, quarantine, filter deployment, and activation
readiness; otherwise mutable same-date source rows can race the manifest.

- [ ] **Step 2: Verify the historical record and current unit state**

Run on gmk:

```bash
systemctl --user is-enabled sibyl-strat@butterfly.service
systemctl --user is-active sibyl-strat@butterfly.service
systemctl --user is-enabled sibyl-strat@gamma_scalp.service
systemctl --user is-active sibyl-strat@gamma_scalp.service
journalctl --user -u sibyl-strat@butterfly.service \
  --since '2026-07-16 00:00:00 UTC' --until '2026-07-19 00:00:00 UTC' \
  --output=json
journalctl --user -u sibyl-strat@gamma_scalp.service \
  --since '2026-07-16 00:00:00 UTC' --until '2026-07-19 00:00:00 UTC' \
  --output=json
```

Expected: both units are still disabled/inactive and retained journals
corroborate the July-17 stop. If exact disable time is unavailable, the
reconstruction uses date precision and conservatively treats every July-17
return as post-kill.

- [ ] **Step 3: Preserve exact evidence bytes durably**

Copy into the provenance directory:

- both unit journal exports;
- `docs/preregistration/2026-08-19-campaign-log.md`;
- `data/research/kill_recommendations.json`;
- butterfly/gamma raw return JSONL;
- legacy six-row `control_1n.jsonl`;
- relevant return-writer journal exports for July 16–18.

Create a sorted SHA-256 manifest, make the directory read-only, and record its
path/hash in the implementation PR. `/tmp` is not acceptable evidence
storage.

- [ ] **Step 4: Establish the conservative last-valid boundary**

Use return-row dates, sweep completion journals, and unit-disable time:

- exact timestamps available: a same-day row is valid only when its producing
  sweep completed before disable;
- date-only execution evidence: last-valid date is at most 2026-07-16;
- any ambiguity resolves toward quarantine, never toward retaining more data.

Do not proceed if the existing campaign-log bytes or six control rows differ
from the preserved hashes.

---

### Task 1: Frozen campaign specification and canonical stems

**Files:**
- Create: `configs/decision_campaigns.toml`
- Create: `src/sibyl/trading/sleeves/campaign.py`
- Create: `tests/unit/trading/sleeves/test_campaign.py`
- Modify: `.gitignore`
- Modify: `src/sibyl/trading/sleeves/manifest.py`
- Modify: `tests/unit/trading/sleeves/test_manifest.py`
- Modify: `scripts/write_options_sleeve_returns.py`
- Modify: `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Consumes: `ManifestRow` from `sibyl.trading.sleeves.manifest`.
- Produces:
  - `CampaignSpec`
  - `load_campaigns(path: Path = DEFAULT_CAMPAIGNS_PATH) -> dict[str, CampaignSpec]`
  - `get_campaign(campaign_id: str, *, path: Path = DEFAULT_CAMPAIGNS_PATH) -> CampaignSpec`
  - `sleeve_stem(row: ManifestRow) -> str`
  - `active_campaign(specs: Mapping[str, CampaignSpec]) -> CampaignSpec`
  - `registered_family_size(specs: Mapping[str, CampaignSpec], *, domain: str) -> int`

- [ ] **Step 1: Write failing campaign-loader tests**

Create `tests/unit/trading/sleeves/test_campaign.py` with exact-member and fail-closed cases:

```python
from pathlib import Path

import pytest

from sibyl.trading.sleeves.campaign import CampaignError, get_campaign, load_campaigns


def test_checked_in_campaigns_pin_old_m11_and_new_m9() -> None:
    campaigns = load_campaigns()
    old = campaigns["options-wave3-20260709"]
    new = campaigns["options-wave3b-survivors"]

    assert old.state == "sealed"
    assert old.family_a_m == 11 == len(old.family_a_stems)
    assert old.fdr_method == "benjamini_hochberg"
    assert old.fdr_reject_operator == "lt"  # sealed closure keeps the registered rule
    assert {"ocaml_butterfly", "ocaml_gamma_scalp"} <= set(old.family_a_stems)
    assert new.state == "planned"
    assert new.start_date is None
    assert new.activation_policy == "prospective_cutover_amendment"
    assert new.family_a_m == 9 == len(new.family_a_stems)
    assert new.fdr_method == "benjamini_yekutieli"
    assert new.fdr_reject_operator == "le"  # textbook BH/BY, amended in §9
    assert new.family_b_m == 3
    assert new.family_b_fdr_method == "benjamini_hochberg"
    assert new.bootstrap_n == 1000
    assert new.bootstrap_seed == 42
    assert "ocaml_butterfly" not in new.family_a_stems
    assert "ocaml_gamma_scalp" not in new.family_a_stems
    assert new.control_member_stems == new.family_a_stems


_VALID_CAMPAIGN = (
    '[[campaign]]\nschema_version=1\ncampaign_id="c"\ndomain="options"\n'
    'state="accruing"\nstart_date="2026-08-03"\n'
    'family_a_stems=["a"]\nfamily_a_m=1\n'
    'fdr_method="benjamini_yekutieli"\nfdr_q=0.10\nfdr_reject_operator="le"\n'
    'family_b_m=3\nfamily_b_fdr_method="benjamini_hochberg"\n'
    'statistics_policy_version=1\nbootstrap_n=1000\nbootstrap_seed=42\n'
    'bootstrap_confidence=0.95\n'
    'block_length_policy="max_3_round_cuberoot_n"\n'
    'activation_policy="prospective_cutover_amendment"\ncontrol_id="ctl"\n'
    'control_member_stems=["a"]\nmin_shared_observations=30\n'
    'look_policy="single_fixed_sample"\n'
    'protocol_ref="2026-08-19-decision-protocol v2 §9"\n'
)


@pytest.mark.parametrize(
    "old, new, match",
    [
        ("family_a_m=1", "family_a_m=8", "family_a_m"),
        ('family_a_stems=["a"]', 'family_a_stems=["a","a"]', "duplicate"),
        ('control_member_stems=["a"]', 'control_member_stems=["other"]', "control membership"),
        ('state="accruing"', 'state="sealed"', "end_date"),
        ('fdr_reject_operator="le"', 'fdr_reject_operator="lte"', "fdr_reject_operator"),
        ('fdr_reject_operator="le"\n', "", "fdr_reject_operator"),  # absent
        ('v2 §9"', 'v2 §99"', "protocol_ref"),
    ],
)
def test_campaign_loader_rejects_drift(
    tmp_path: Path,
    old: str,
    new: str,
    match: str,
) -> None:
    path = tmp_path / "campaigns.toml"
    path.write_text(_VALID_CAMPAIGN.replace(old, new))
    with pytest.raises(CampaignError, match=match):
        load_campaigns(path)
```

- [ ] **Step 2: Run the tests and confirm the missing-module failure**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign.py -q
```

Expected: collection fails with `ModuleNotFoundError: sibyl.trading.sleeves.campaign`.

- [ ] **Step 3: Implement the campaign types and checked-in config**

Create `CampaignSpec` as a frozen dataclass:

```python
@dataclass(frozen=True)
class CampaignSpec:
    schema_version: int
    campaign_id: str
    domain: str
    state: Literal["planned", "accruing", "sealed"]
    start_date: date | None
    end_date: date | None
    family_a_stems: tuple[str, ...]
    family_a_m: int
    fdr_method: Literal["benjamini_hochberg", "benjamini_yekutieli"]
    fdr_q: float
    fdr_reject_operator: Literal["lt", "le"]
    protocol_ref: str
    family_b_m: int
    family_b_fdr_method: Literal["benjamini_hochberg"]
    statistics_policy_version: int
    bootstrap_n: int
    bootstrap_seed: int
    bootstrap_confidence: float
    block_length_policy: Literal["max_3_round_cuberoot_n"]
    activation_policy: Literal["prospective_cutover_amendment"] | None
    control_id: str
    control_member_stems: tuple[str, ...]
    min_shared_observations: int
    look_policy: Literal["sealed_closure_only", "single_fixed_sample"]
```

Validation must enforce the Global Constraints and reject reserved names
`control_1n`/`benchmark_putwrite`. Include `planned` in the state literal:
planned requires no `start_date`, accruing requires one, and sealed requires
`end_date`. `active_campaign` must require exactly one `state == "accruing"`
campaign; before the activation-only PR it fails closed with none.

Move the existing stem conversion out of `generate_decision_look.py`:

```python
def sleeve_stem(row: ManifestRow) -> str:
    return f"ocaml_{row.name}" if row.runner == "ocaml" else row.name
```

Populate `configs/decision_campaigns.toml` with the two exact records from the
design spec, including the survivor in `planned` state and the frozen
statistics policy.

Ignore only the generated campaign evidence:

```gitignore
/data/research/decision_campaign_events.jsonl
/data/research/decision_campaigns/
```

- [ ] **Step 4: Make the strategy manifest record the two executed exclusions**

Change only `gamma_scalp` and `butterfly`:

```toml
status = "excluded"
reason = "operator-executed deterministic safety kill on 2026-07-17; machine event reconstructed later; original campaign slot retained in configs/decision_campaigns.toml"
```

Update manifest tests to expect 10 active rows overall: nine options survivors
plus `futures_tsmom_mop`. Assert `family_size(rows, domain="options") == 9` is
runtime selection only and does not define either campaign — **and does not
define the PSR/DSR deflation family either.** That last part is not automatic;
Step 5 makes it true.

- [ ] **Step 5: Freeze the PSR deflation family against the exclusions**

Flipping the two rows to `excluded` is a *runtime* statement. Left alone it
also silently weakens the *statistical* deflation on every surviving sleeve,
because `write_options_sleeve_returns.run_once` derives its multiple-testing
count from currently-active state:

```python
n_trials = max(1, len(states), family_size or 0)
```

`family_size(rows, domain="options")` drops 11 → 9 at this step, and Task 2
Step 6 removes the two killed sleeves from `states`, so `n_trials` drops 11 → 9
for every `score_sleeve` and `persist_sleeve_point` call. Each survivor would
then be deflated over 9 trials instead of the 11 it actually competed against
and look *more* significant in `model_performance_series` — the exact failure
the comment directly above that expression forbids, and the same
kill-shrinks-the-family defect this plan exists to remove. The campaign's
frozen `m` does not protect this counter: it is a different number, on the
scoreboard path, not the look path.

Apply design §1's rule — a killed trial is still a trial — to the runtime
counter. Add to `campaign.py`:

```python
def registered_family_size(
    specs: Mapping[str, CampaignSpec],
    *,
    domain: str,
) -> int:
    """Count every stem ever pre-registered in `domain`, across ALL campaigns.

    Monotone by construction: `decision_campaigns.toml` is append-only, so a
    kill/exclusion can never lower this. This is the PSR/DSR deflation floor —
    a sleeve that was a live hypothesis stays a trial forever, exactly as
    `strategy_trials` is never decremented.
    """
    stems: set[str] = set()
    for spec in specs.values():
        if spec.domain == domain:
            stems.update(spec.family_a_stems)
    return max(1, len(stems))
```

For options this is `|EW11 ∪ EW9| == 11` and stays 11 after the exclusions.

In `write_options_sleeve_returns.run_once`, add it as a floor:

```python
n_trials = max(1, len(states), family_size or 0, registered_family_size or 0)
```

Pass it from the entrypoint alongside the existing `family_size`. Keep the
existing terms: `max` preserves the current conservative direction, so a domain
with no campaign yet is unchanged and a future 12th arm still raises the count.

Extend the manifest/writer tests:

```python
def test_exclusions_do_not_shrink_the_psr_deflation_family() -> None:
    rows = load_manifest(KILLED_MANIFEST)  # butterfly + gamma_scalp excluded
    specs = load_campaigns()
    assert family_size(rows, domain="options") == 9  # runtime selection
    assert registered_family_size(specs, domain="options") == 11  # deflation


async def test_run_once_deflates_over_eleven_after_the_kills(tmp_path: Path) -> None:
    summary = await run_once_fixture(
        tmp_path,
        manifest=KILLED_MANIFEST,
        states={s: SleeveState(strategy=s) for s in NINE_SURVIVORS},
    )
    assert summary["n_trials"] == 11
```

Surface `n_trials` in the `run_once` summary dict so the assertion reads a real
output rather than a patched internal. Add the reverse guard too: a domain
whose campaign genuinely grows raises `n_trials`, so the floor is monotone, not
a hardcoded 11.

- [ ] **Step 6: Run focused tests**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign.py \
  tests/unit/trading/sleeves/test_manifest.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py -q
uv run ruff check src/sibyl/trading/sleeves/campaign.py \
  scripts/write_options_sleeve_returns.py \
  tests/unit/trading/sleeves/test_campaign.py
```

Expected: all tests pass and Ruff reports `All checks passed!`.

- [ ] **Step 7: Commit**

```bash
git add .gitignore configs/decision_campaigns.toml \
  src/sibyl/trading/sleeves/campaign.py \
  src/sibyl/trading/sleeves/manifest.py tests/unit/trading/sleeves/test_campaign.py \
  tests/unit/trading/sleeves/test_manifest.py \
  scripts/write_options_sleeve_returns.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(campaign): separate frozen decision families from runtime state"
```

---

### Task 2: Reconstruct July-17 kills and stop post-kill emissions

**Files:**
- Create: `src/sibyl/trading/sleeves/campaign_events.py`
- Create: `src/sibyl/trading/sleeves/campaign_closure.py`
- Create: `scripts/reconstruct_campaign_kills.py`
- Create: `scripts/record_campaign_kill.py`
- Create: `tests/unit/trading/sleeves/test_campaign_events.py`
- Create: `tests/unit/trading/sleeves/test_campaign_closure.py`
- Create: `tests/unit/scripts/test_reconstruct_campaign_kills.py`
- Create: `tests/unit/scripts/test_record_campaign_kill.py`
- Modify: `scripts/write_options_sleeve_returns.py`
- Modify: `tests/unit/scripts/test_write_options_sleeve_returns.py`
- Modify: `src/sibyl/monitoring/portal_routes.py`
- Modify: `tests/unit/monitoring/test_kill_recommendations_endpoint.py`

**Interfaces:**
- Consumes: Task-0 evidence, `CampaignSpec`, manifest rows, and persisted sleeve
  states.
- Produces:
  - `EvidenceRef`
  - `KillExecution`
  - `ReturnQuarantine`
  - `append_kill_execution(...)`
  - `load_kill_executions(...)`
  - `record_current_kill(...)`
  - `terminate_campaign_on_kill(...)`
  - `assert_campaign_open(path) -> None`
  - `write_campaign_closure(path, closure) -> CampaignClosure`
  - `runtime_accrual_allowed(stem, as_of, manifest, executions) -> bool`
  - canonical recommendation schema version 2 keyed by return stem.

- [ ] **Step 1: Write failing historical-event tests**

```python
def test_reconstructed_execution_preserves_july17_history(
    tmp_path: Path,
    old_campaign,
) -> None:
    event = reconstructed_execution(
        stem="ocaml_butterfly",
        occurred_on=date(2026, 7, 17),
        execution_time_precision="date",
        last_valid_return_date=date(2026, 7, 16),
        observed=193.4,
        observed_on=date(2026, 7, 17),
    )
    append_kill_execution(tmp_path / "events.jsonl", event, old_campaign)
    loaded = load_kill_executions(
        tmp_path / "events.jsonl",
        old_campaign.campaign_id,
    )
    assert loaded["ocaml_butterfly"].event_type == "kill_execution_reconstructed"
    assert loaded["ocaml_butterfly"].occurred_on == date(2026, 7, 17)
    assert loaded["ocaml_butterfly"].recorded_at > datetime(2026, 7, 17, tzinfo=UTC)
```

Reject observation/recommendation after execution, last-valid after execution,
missing evidence hashes, duplicate slot execution, and an exact
`recommended_at > executed_at`.

Add the conservative precision test: when only the execution date is known,
every July-17-or-later raw row is quarantined.

Add present-time tests for the survivor campaign:

```python
def test_current_execution_requires_v2_recommendation_and_unit_stop_evidence(
    tmp_path: Path,
    accruing_campaign,
) -> None:
    event, closure = record_current_kill_fixture(tmp_path, accruing_campaign)
    assert event.event_type == "kill_execution"
    assert event.executed_at == NOW
    assert event.recommendation_sha256 == sha256(V2_BYTES).hexdigest()
    assert closure.closure_type == "terminated_safety"
    assert closure.closing_event_id == event.event_id
```

Reject a legacy recommendation, recommendation after execution, inactive
criterion, missing/active unit-state evidence, nonmember stem, or existing
campaign closure.

- [ ] **Step 2: Write failing saved-state emission tests**

```python
def test_excluded_saved_state_cannot_emit_after_kill(tmp_path: Path) -> None:
    seed_persisted_state(tmp_path, strategy="butterfly")
    result = run_once_fixture(
        tmp_path,
        as_of="2026-08-03",
        manifest_status="excluded",
        execution=reconstructed_execution(
            stem="ocaml_butterfly",
            last_valid_return_date=date(2026, 7, 16),
        ),
    )
    assert "butterfly" in result["sleeves_withheld"]
    assert not (tmp_path / "returns/ocaml_butterfly.jsonl").exists()
```

Also seed an existing post-kill raw file and assert reconstruction preserves
its bytes while writing exact line/date hashes to `return_quarantine.json`.

- [ ] **Step 3: Run tests and confirm current failures**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_events.py \
  tests/unit/trading/sleeves/test_campaign_closure.py \
  tests/unit/scripts/test_reconstruct_campaign_kills.py \
  tests/unit/scripts/test_record_campaign_kill.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/monitoring/test_kill_recommendations_endpoint.py -q
```

Expected: missing event/reconstruction modules, plus the current writer emits
from excluded persisted states.

- [ ] **Step 4: Implement strict reconstructed events**

`KillExecution` records the fields in design §5.3, including
`occurred_on`, optional `executed_at`, precision, `recorded_at`,
`reconstructed=true`, exact last-valid date, observation timing, evidence
references, and quarantined row hashes.

Use `fcntl.flock(LOCK_EX)`, canonical JSON, `flush()`, and `os.fsync()`.
Validate chronology and all evidence hashes before append. A current
recommendation artifact dated after July 17 may be attached only with role
`post_kill_incident_evidence`; it cannot satisfy recommendation-at-execution
provenance.

- [ ] **Step 5: Implement the evidence-driven reconstruction CLI**

`reconstruct_campaign_kills.py` accepts the durable Task-0 directory,
campaign/config paths, output event ledger, and campaign directory. It:

1. verifies the SHA-256 manifest;
2. parses the existing campaign-log execution;
3. derives exact or conservative last-valid boundaries;
4. hashes every later raw line into `return_quarantine.json`;
5. constructs one event per exact stem;
6. appends idempotently;
7. prints both canonical events and the quarantine hash.

It never invokes `systemctl`, mutates raw returns, or claims a July-27
execution.

- [ ] **Step 6: Stop runtime emission from excluded/killed saved states**

Before the mark/write loop, build eligible OCaml stems from the runtime
manifest and execution ledger. A saved state is withheld when:

- its manifest row is not active; or
- `as_of > last_valid_return_date` for an executed event.

This filter applies before marking, raw-return append, scoring, control, and
recommendation evaluation. Surface withheld reasons in the summary.

The filter shrinks `states`, which feeds `n_trials`. Task 1 Step 5 already
floored that count at `registered_family_size(...)`, so confirm here rather
than re-deriving: assert that a run with the two killed states withheld still
scores its survivors at `n_trials == 11`. A withheld sleeve is still a trial.

- [ ] **Step 7: Replace the recommendation writer schema**

Write schema version 2 keyed by canonical stem:

```python
{
    "schema_version": 2,
    "generated_at": datetime.now(UTC).isoformat(),
    "as_of": as_of,
    "strategies": {
        stem: asdict(verdict) | {
            "stem": stem,
            "kill_recommended": verdict.kill_recommended,
        }
    },
}
```

The portal reads `strategies`. A narrow read adapter may display legacy
`verdicts[]`, but it must label that shape legacy and never convert a
recommendation into an execution.

- [ ] **Step 8: Implement present-time execution and safety closure**

`record_campaign_kill.py` accepts an accruing campaign ID, exact member stem,
schema-v2 recommendation, operator identity, and durable hashed proof that the
member unit was stopped. It records `kill_execution` with exact UTC time, then
exclusive-creates the campaign `closure.json` as `terminated_safety`.

The recorder never disables units itself and never shrinks the family.
The recorder and every runtime/control/look path acquire the same
per-campaign advisory file lock; after acquiring it they re-check the closure.
The recorder holds the lock across event append and closure fsync, while a
writer holds it across its complete write transaction. One new survivor kill
therefore has an unambiguous before/after ordering, terminates the whole
campaign, and cannot race a later emission, backfill, or replacement
comparator.

`campaign_closure.py` owns the shared exclusive-create schema for
`terminated_safety`, `completed_after_look`, and the original
`terminated_non_evaluable` closure. `assert_campaign_open` is the mandatory
guard used by every campaign producer and dispatcher.

Crash recovery is fail-closed. If a kill event exists without its matching
closure, `assert_campaign_open` raises `CampaignClosurePending`; no producer
may interpret an absent `closure.json` as open. An idempotent recorder rerun
verifies the existing event bytes and completes the exact closure. Tests inject
a crash after event fsync and prove every writer remains closed until that
recovery succeeds.

- [ ] **Step 9: Run tests and static checks**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_events.py \
  tests/unit/trading/sleeves/test_campaign_closure.py \
  tests/unit/scripts/test_reconstruct_campaign_kills.py \
  tests/unit/scripts/test_record_campaign_kill.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/monitoring/test_kill_recommendations_endpoint.py -q
uv run ruff check src/sibyl/trading/sleeves/campaign_events.py \
  src/sibyl/trading/sleeves/campaign_closure.py \
  scripts/reconstruct_campaign_kills.py \
  scripts/record_campaign_kill.py \
  scripts/write_options_sleeve_returns.py
```

Expected: all tests pass.

- [ ] **Step 10: Commit**

```bash
git add src/sibyl/trading/sleeves/campaign_events.py \
  src/sibyl/trading/sleeves/campaign_closure.py \
  scripts/reconstruct_campaign_kills.py \
  scripts/record_campaign_kill.py \
  scripts/write_options_sleeve_returns.py \
  src/sibyl/monitoring/portal_routes.py \
  tests/unit/trading/sleeves/test_campaign_events.py \
  tests/unit/trading/sleeves/test_campaign_closure.py \
  tests/unit/scripts/test_reconstruct_campaign_kills.py \
  tests/unit/scripts/test_record_campaign_kill.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/monitoring/test_kill_recommendations_endpoint.py
git commit -m "fix(campaign): reconstruct July 17 kills and stop later accrual"
```

---

### Task 3: Seal the original campaign and prepare prospective activation

**Files:**
- Create: `src/sibyl/trading/sleeves/campaign_archive.py`
- Create: `src/sibyl/trading/sleeves/campaign_activation.py`
- Create: `scripts/seal_decision_campaign.py`
- Create: `scripts/activate_decision_campaign.py`
- Create: `tests/unit/trading/sleeves/test_campaign_archive.py`
- Create: `tests/unit/trading/sleeves/test_campaign_activation.py`
- Create: `tests/unit/scripts/test_seal_decision_campaign.py`
- Create: `tests/unit/scripts/test_activate_decision_campaign.py`
- Modify: `src/sibyl/research/strategy_trials.py`
- Modify: `tests/unit/research/test_strategy_trials.py`
- Modify: `docs/preregistration/2026-08-19-decision-protocol.md`
- Modify: `docs/preregistration/2026-08-19-campaign-log.md`
- Modify: `docs/adr/026-v1.1-readiness.md`

**Interfaces:**
- Consumes: both campaign specs, reconstructed kill events, the legacy control,
  the Task-2 quarantine, and PostgreSQL `strategy_trials`.
- Produces:
  - `seal_campaign(*, campaign, legacy_control, returns_dir, events_path,
    quarantine_path, out_root) -> CampaignClosure`;
  - `register_campaign_trials(db, campaign, *, registered_at) ->
    tuple[CampaignTrial, ...]`;
  - `activate_campaign(*, campaign, trial_ids, config_path, protocol_path,
    protocol_commit, git_sha, out_root, activated_at) -> CampaignSnapshot`;
  - immutable original closure and activation-ready snapshot machinery.

- [ ] **Step 1: Write failing closure tests**

```python
def test_seal_requires_six_control_rows_two_reconstructed_kills_and_quarantine(
    tmp_path: Path,
) -> None:
    seed_legacy_control(tmp_path, dates=SIX_SHARED_DATES)
    seed_two_reconstructed_execution_events(tmp_path)
    with pytest.raises(CampaignArchiveError, match="quarantine"):
        seal_fixture(tmp_path)


def test_seal_preserves_raw_bytes_and_records_later_rows_as_quarantined(
    tmp_path: Path,
) -> None:
    source = seed_legacy_control(tmp_path, dates=SIX_SHARED_DATES)
    later_hashes = seed_reconstructed_kills_and_quarantine(tmp_path)
    first = seal_fixture(tmp_path)
    second = seal_fixture(tmp_path)
    archived = tmp_path / "campaigns/options-wave3-20260709/control.jsonl"
    assert archived.read_bytes() == source.read_bytes()
    assert first == second
    assert first.state == "terminated_non_evaluable"
    assert first.m_family_a == 11
    assert set(first.quarantined_line_sha256) == later_hashes
```

The archive must not fail merely because the preserved source files contain
post-kill rows; their exact hashes must appear in the quarantine instead.

- [ ] **Step 2: Write failing trial-registration and activation tests**

```python
def test_restart_registers_nine_nonseed_attempts_once(fake_db, new_campaign) -> None:
    fake_db.seed_existing_trial_count(12)
    first = register_campaign_trials(
        fake_db, new_campaign, registered_at=ACTIVATED_AT
    )
    second = register_campaign_trials(
        fake_db, new_campaign, registered_at=ACTIVATED_AT
    )
    assert len(first) == len(second) == 9
    assert {row.strategy for row in first} == set(new_campaign.family_a_stems)
    assert all(row.reason == "campaign_restart:options-wave3b-survivors" for row in first)
    assert fake_db.global_trial_count == 21


def test_activation_snapshot_binds_trials_rule_and_source_bytes(
    tmp_path: Path,
    activation_ready_campaign,
) -> None:
    snapshot = activate_fixture(
        tmp_path,
        activation_ready_campaign,
        trial_ids=NINE_TRIAL_IDS,
    )
    assert snapshot.family_a_m == 9
    assert snapshot.fdr_method == "benjamini_yekutieli"
    assert snapshot.look_policy == "single_fixed_sample"
    assert snapshot.earliest_eligible_return_date == FUTURE_ACTIVATION_DATE
    assert snapshot.trial_ids == tuple(sorted(NINE_TRIAL_IDS))
    assert len(snapshot.config_sha256) == 64
    assert len(snapshot.protocol_sha256) == 64
```

Also test that a planned campaign, missing/duplicate trial, past/non-trading
start date, pre-existing snapshot with different bytes, FDR drift, or an
activation after the first eligible finalized input fails closed.

- [ ] **Step 3: Run tests and confirm missing implementations**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_archive.py \
  tests/unit/trading/sleeves/test_campaign_activation.py \
  tests/unit/scripts/test_seal_decision_campaign.py \
  tests/unit/scripts/test_activate_decision_campaign.py \
  tests/unit/research/test_strategy_trials.py -q
```

Expected: missing-module/API failures.

- [ ] **Step 4: Implement the original closure**

Copy the legacy control once with exclusive creation. On rerun, compare
SHA-256 and fail on any difference. Validate:

- exact dates `2026-07-09`, `10`, `13`, `14`, `15`, `16`;
- six finite unique rows and legacy `n_strategies == 11`;
- both reconstructed July-17 execution events;
- every raw row after each conservative `last_valid_return_date` is
  byte-preserved and listed in the Task-2 quarantine;
- no quarantined row enters the archived control or closure calculation.

Write atomic `campaign_snapshot.json` and `closure.json`. The closure retains
BH `m=11`, records the event/quarantine/control hashes, and has no §5 campaign
verdict because it terminated with six shared observations.

- [ ] **Step 5: Register the restart as nine new global trials**

Inside one transaction and advisory lock, find or insert exactly one
non-seed `strategy_trials` row per survivor with reason
`campaign_restart:options-wave3b-survivors`. A rerun returns the same nine
IDs. Duplicate stem/reason rows, partial registration, or a global count below
21 fails activation.

This is intentionally additive: do not delete, rename, or mutate the original
12 attempts.

- [ ] **Step 6: Implement exclusive campaign activation**

After the activation-only PR is reviewed/deployed and before its named first
sweep, exclusive-create
`options-wave3b-survivors/campaign_snapshot.json`. Bind:

- canonical campaign config bytes/hash and exact nine sorted stems;
- `m=9`, `benjamini_yekutieli`, and `single_fixed_sample`;
- activation time and earliest eligible return date;
- protocol bytes/hash and the reviewed protocol Git commit;
- the nine restart trial IDs and count-at-activation;
- writer Git SHA.

Rerun is idempotent only when the canonical snapshot bytes agree. The runtime
must refuse survivor accrual when no valid activation snapshot exists.
Activation rejects `state="planned"`; it requires the checked-in
`state="accruing"` plus concrete future `start_date` from the reviewed
activation commit.

- [ ] **Step 7: Append the §9 incident amendment and release authority**

Append a §9 campaign-integrity framework without editing the body text of
§§1–8. Structure it as a formal amendment, not a second opinion: title it
**"Amendment 1 — Campaign Integrity and Restart"**, carry a version line
(protocol v2), an effective date, and the incident rationale. It must state:

- the survivor remains non-accruing until a later activation-only amendment;
- the original campaign ended on July 17 and is never pooled with the restart;
- post-kill raw emissions are preserved but quarantined;
- fixed-nine, fresh-clock survivor campaign with BY at frozen `m=9`;
- the rejection operator amendment (`fdr_reject_operator`, §7 of the design);
- nine restart trial registrations and global DSR counting, with the new global
  base stated explicitly as `12 + 9 = 21` — §7's "12 → 13 at registration"
  arithmetic otherwise points at a stale counter;
- one fixed-sample look at 30 valid rows, then campaign closure;
- cutoff is the thirtieth row's sweep-sentinel `completed_at`;
- panel record, operator decision, and no history rewrite/backfill.

**The disposition table is exhaustive and three-valued.** A blanket "§9
supersedes §§1–8" would be its own history rewrite: §§1–8 has dual
citizenship — it is dead going forward *and* it remains the sole protocol of
record against which the sealed campaign's closure (`m=11`, BH, `control_1n`,
non-evaluable) is audited. Marking it wholesale superseded would strip the
terminated experiment of its own yardstick, re-enacting the original defect at
the document level. Every clause of §§1–8 must appear in the table with exactly
one disposition; silence is where drift re-enters:

| Value | Meaning |
|---|---|
| `SEALED` | still governs `options-wave3-20260709` closure/audit, forever; never again live for a look |
| `SUPERSEDED-by-§9.x` | dead going forward; the replacing clause is named |
| `MOOT` | contingency for an event that can no longer occur |

Worked rows to include (not exhaustive — the implementation must enumerate all
of §§1–8):

| §§1–8 clause | Disposition | Replacement / note |
|---|---|---|
| §2 look schedule (monthly, 19th) | `SEALED` for campaign A + `SUPERSEDED-by-§9` | single fixed-sample look; campaign A's 2026-08-19 look never occurs |
| §3 Family A `m = 11` | `SEALED` | campaign A closure only; §9 registers `m = 9` |
| §3 FDR = Benjamini–Hochberg | `SEALED` | §9 registers Benjamini–Yekutieli (shared self-inclusive control ⇒ dependence) |
| §3 control `control_1n` (EW11) | `SEALED` | §9 registers `control-ew9` |
| §3 Family B `m = 2` futures fallback | `MOOT` | a look-1 contingency for a look that will not happen |
| §3 `strategy_trials = 12` | `SUPERSEDED-by-§9` | new global base 21 |
| §4/§5 rejection `q < 0.10` | `SEALED` | §9 registers `<=` via `fdr_reject_operator` |
| §5 "VALIDATED near-impossible at look 1" | `RETAINED` | still true at `n = 30`; restate so the single look's expected verdict is pre-declared |
| §7 `ratio_spread` registration arithmetic | `RETAINED` | recompute against base 21, not 12 |

Add three cheap reinforcements, all append-only:

1. a **status banner** at the top of the document — appending a banner
   annotates registered text, it does not alter it, so the append-only policy
   is preserved: *"v2 — §§1–8 dispositioned per the §9 Amendment 1 table.
   Campaign `options-wave3-20260709` sealed 2026-07-17. For any future look,
   §9 governs."*;
2. **inline back-references** in §9 clauses (`supersedes §3 "Frozen for look 1"`)
   so a grep finds both halves of each pair;
3. a **precedence sentence**: for the restart campaign §9 governs; §§1–8 remain
   the sole protocol of record for the sealed campaign.

Wire the document to the config so the two cannot drift: add
`protocol_ref = "2026-08-19-decision-protocol v2 §9"` to each campaign record
in `configs/decision_campaigns.toml`, and have the loader reject a campaign
whose `protocol_ref` names a section the protocol does not contain. A
registered document reference that nothing verifies is the same defect class as
a registered threshold that nothing reads.

The later activation-only PR appends the concrete effective session and
changes only campaign state/start date. It must merge and deploy before either
writer runs for that session.

Update ADR-026 so M1 and M2 require the same survivor campaign ID. The
campaign log already records the July-17 operator executions; append the
machine-reconstruction, quarantine, closure, trial-registration, and
activation hashes without rewriting that entry.

- [ ] **Step 8: Run tests and documentation checks**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_archive.py \
  tests/unit/trading/sleeves/test_campaign_activation.py \
  tests/unit/scripts/test_seal_decision_campaign.py \
  tests/unit/scripts/test_activate_decision_campaign.py \
  tests/unit/research/test_strategy_trials.py -q
rg -n "options-wave3-20260709|options-wave3b-survivors|2026-07-17|benjamini_yekutieli" \
  docs/preregistration/2026-08-19-decision-protocol.md \
  docs/preregistration/2026-08-19-campaign-log.md \
  docs/adr/026-v1.1-readiness.md
```

Expected: tests pass and the documents preserve July 17 while defining the
new activation.

- [ ] **Step 9: Commit**

```bash
git add src/sibyl/trading/sleeves/campaign_archive.py \
  src/sibyl/trading/sleeves/campaign_activation.py \
  src/sibyl/research/strategy_trials.py scripts/seal_decision_campaign.py \
  scripts/activate_decision_campaign.py \
  tests/unit/trading/sleeves/test_campaign_archive.py \
  tests/unit/trading/sleeves/test_campaign_activation.py \
  tests/unit/scripts/test_seal_decision_campaign.py \
  tests/unit/scripts/test_activate_decision_campaign.py \
  tests/unit/research/test_strategy_trials.py \
  docs/preregistration/2026-08-19-decision-protocol.md \
  docs/preregistration/2026-08-19-campaign-log.md docs/adr/026-v1.1-readiness.md
git commit -m "docs(campaign): seal wave3 and prepare survivor activation"
```

---

### Task 4: Single-writer append-only EW9 control

**Files:**
- Create: `src/sibyl/trading/sleeves/campaign_inputs.py`
- Create: `tests/unit/trading/sleeves/test_campaign_inputs.py`
- Create: `src/sibyl/trading/sleeves/campaign_control.py`
- Create: `tests/unit/trading/sleeves/test_campaign_control.py`
- Modify: `scripts/write_options_sleeve_returns.py`
- Modify: `scripts/write_python_strat_returns.py`
- Modify: `tests/unit/scripts/test_write_options_sleeve_returns.py`
- Modify: `tests/unit/scripts/test_write_python_strat_returns.py`
- Modify: `src/sibyl/monitoring/scoreboard_pairs.py`
- Modify: `tests/unit/monitoring/test_scoreboard_pairs_strategy.py`

**Interfaces:**
- Consumes: active `CampaignSpec` and raw sleeve return files.
- Produces:
  - `finalize_campaign_inputs(spec, snapshot, date_iso, returns_dir,
    campaign_dir) -> FinalizedInputSet | None`
  - `build_control_row(spec, snapshot, date_iso, campaign_dir, *,
    generated_at, git_sha) -> ControlRow | None`
  - `append_control_row(path, row) -> Literal["appended", "recovered"]`
  - same-date final-sweep sentinel.

- [ ] **Step 1: Write failing control tests**

```python
def test_missing_one_of_nine_withholds_instead_of_shrinking(tmp_path: Path, new_campaign) -> None:
    returns_dir = tmp_path / "returns"
    campaign_dir = tmp_path / "campaign"
    seed_returns(returns_dir, new_campaign.spec.family_a_stems[:-1], "2026-08-03")
    assert finalize_campaign_inputs(
        new_campaign.spec,
        new_campaign.snapshot,
        "2026-08-03",
        returns_dir,
        campaign_dir,
    ) is None
    assert build_control_row(
        new_campaign.spec, new_campaign.snapshot, "2026-08-03", campaign_dir,
        generated_at=NOW, git_sha="a" * 40
    ) is None


def test_exact_nine_builds_sorted_provenanced_row(tmp_path: Path, new_campaign) -> None:
    returns_dir = tmp_path / "returns"
    campaign_dir = tmp_path / "campaign"
    values = seed_returns(
        returns_dir, new_campaign.spec.family_a_stems, "2026-08-03"
    )
    finalized = finalize_campaign_inputs(
        new_campaign.spec,
        new_campaign.snapshot,
        "2026-08-03",
        returns_dir,
        campaign_dir,
    )
    assert finalized is not None
    row = build_control_row(
        new_campaign.spec, new_campaign.snapshot, "2026-08-03", campaign_dir,
        generated_at=NOW, git_sha="a" * 40
    )
    assert row is not None
    assert row.member_count == 9
    assert row.member_stems == tuple(sorted(new_campaign.spec.family_a_stems))
    assert row.return_value == pytest.approx(sum(values.values()) / 9)
    assert row.campaign_snapshot_sha256 == new_campaign.snapshot.sha256
    assert set(row.source_input_sha256) == set(new_campaign.spec.family_a_stems)
    assert all(len(value) == 64 for value in row.source_input_sha256.values())
    assert row.input_set_intent_sha256 == finalized.intent_sha256


def test_nonidentical_same_date_rerun_fails(tmp_path: Path, control_row) -> None:
    path = tmp_path / "control.jsonl"
    assert append_control_row(path, control_row) == "appended"
    changed = dataclasses.replace(control_row, return_value=control_row.return_value + 0.01)
    with pytest.raises(ControlIntegrityError, match="same-date"):
        append_control_row(path, changed)


def test_retry_reuses_stored_row_when_only_generated_at_differs(
    tmp_path: Path,
    control_row,
) -> None:
    path = tmp_path / "control.jsonl"
    assert append_control_row(path, control_row) == "appended"
    before = path.read_bytes()
    retry = dataclasses.replace(
        control_row,
        generated_at=control_row.generated_at + timedelta(minutes=1),
    )
    assert append_control_row(path, retry) == "recovered"
    assert path.read_bytes() == before


def test_historical_date_or_nonincreasing_date_is_rejected(
    tmp_path: Path,
    new_campaign,
) -> None:
    seed_control_row(tmp_path, "2026-08-03")
    with pytest.raises(ControlIntegrityError, match="strictly increasing"):
        run_final_sweep(as_of=date(2026, 7, 27), root=tmp_path)
```

Add a Labor Day guard using the existing NYSE calendar:

```python
assert build_control_row(
    new_campaign.spec, new_campaign.snapshot, "2026-09-07", tmp_path,
    generated_at=NOW, git_sha="a" * 40
) is None
```

Add crash-recovery tests for interruption after the control append and after
the paired artifact write. A retry must preserve the stored control bytes,
complete missing downstream artifacts, and then write one sentinel.

Add concurrency tests with both writers and `record_campaign_kill`: the shared
campaign lock must serialize them, the closure/sentinel checks must run inside
the lock, and no writer that acquires the lock after closure may mark, score,
or persist a return.

Add finalized-input immutability:

```python
def test_raw_same_date_rewrite_cannot_change_finalized_campaign_input(
    tmp_path: Path,
    accruing_campaign,
) -> None:
    finalized = finalize_fixture(tmp_path, accruing_campaign)
    before = finalized.path("ocaml_dispersion").read_bytes()
    rewrite_raw_same_date_return(tmp_path, "ocaml_dispersion", 99.0)
    recovered = finalize_fixture(tmp_path, accruing_campaign)
    assert recovered.intent_sha256 == finalized.intent_sha256
    assert finalized.path("ocaml_dispersion").read_bytes() == before
```

Add a crash fixture that writes the all-nine intent plus only four member
records, mutates every missing member's raw file, then recovers. The remaining
five records must be materialized from the immutable intent bytes, never the
changed raw views, and the final intent/member hashes must equal a no-crash
run.

Also assert both raw-writer entrypoints return immediately when a verified
same-date sweep sentinel already exists.

- [ ] **Step 2: Run tests and verify failure**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_control.py \
  tests/unit/trading/sleeves/test_campaign_inputs.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py -q
```

Expected: missing-module failure.

- [ ] **Step 3: Implement the control row and append contract**

Use `is_trading_day(date.fromisoformat(date_iso))`. Parse each raw series
strictly: corrupt JSON, duplicate date, non-finite return, or multiple values
for the requested date fails loud. Missing date returns `None`.

Under the shared campaign lock, parse all nine raw inputs into memory first. If
any member is absent, write nothing and return `None`. Otherwise
exclusive-create one canonical
`inputs/<date>/input_set_intent.json` before any member file. The intent binds
the exact all-nine membership, selected raw-line bytes/hashes, parsed values,
whole raw-file hashes, snapshot hash, writer Git SHA, and finalization time.
Then materialize `inputs/<date>/<stem>.json` only from that intent.

If a crash leaves a partial member set, recovery verifies the intent and every
existing member byte, then materializes missing members from the intent rather
than re-reading mutable raw views. A different pre-existing intent or member
fails loud. Control/statistics consume finalized members plus the intent hash,
never the later mutable raw series.

Canonical JSON uses sorted keys and compact separators before hashing/writing.
Use `fcntl.flock` and fsync for append.

Separate stable semantic fields from volatile write metadata. A same-date
retry may differ only in `generated_at`; compare campaign ID, date, membership,
the exact `source_input_sha256` map, aggregate value, snapshot hash, writer Git
SHA, and `input_set_intent_sha256`. Each finalized input in turn binds its
selected raw-line and whole raw-file hashes. When those fields match, return
the already-stored row so later recovery uses its original bytes. Any other
same-date difference fails loud.

Reject arbitrary historical writes. `as_of` must be the current final-sweep
NYSE session, must be on/after the campaign's earliest eligible date, and must
be strictly later than the last stored control date. There is no CLI
`--backfill` escape hatch.

- [ ] **Step 4: Make the 22:30 Python writer the sole control writer**

Remove control writes from `write_options_sleeve_returns.run_once`; retain raw
OCaml returns, scores, and recommendations. In
`write_python_strat_returns.refresh_control_1n`, replace mutable
`get_active()` membership with `active_campaign(load_campaigns())` and the new
control API. Require the Task-3 activation snapshot before reading or writing
any survivor artifact.

At the beginning of both return-writer entrypoints, verify whether a same-date
campaign sweep sentinel already exists. If so, return its stored result before
marking, rewriting raw NAV/returns, scoring, or recommendations.

Acquire the shared per-campaign advisory lock before that check. The 22:15 raw
writer holds it through raw persistence; the 22:30 final writer holds it
through finalized-input creation, control and paired-monitoring persistence,
and sentinel fsync. This prevents a delayed 22:15 invocation from rewriting
source state while the final sweep freezes it.

Refactor the paired-monitoring writer so the caller supplies an explicit
campaign control path and campaign output path. It must never default to the
legacy global `control_1n.jsonl`. Its artifact binds the campaign snapshot
hash, exact control-row hash, finalized-member hashes, and maximum input date.
The member hashes are finalized-input hashes, not hashes re-read from mutable
raw files.

After control and paired-monitoring artifacts succeed, write:

```json
{
  "schema_version": 1,
  "campaign_id": "options-wave3b-survivors",
  "as_of": "2026-08-03",
  "completed_at": "UTC timestamp",
  "control_status": "appended",
  "control_row_sha256": "64 hex",
  "control_semantic_sha256": "64 hex",
  "paired_monitoring_sha256": "64 hex",
  "campaign_snapshot_sha256": "64 hex",
  "git_sha": "40 hex"
}
```

to `sweeps/2026-08-03.json` atomically. `completed_at` is captured only after
all final-sweep work completes. A retry verifies an existing sentinel rather
than replacing it.

- [ ] **Step 5: Run writer/control tests**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/test_campaign_control.py \
  tests/unit/trading/sleeves/test_campaign_inputs.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/scripts/test_write_python_strat_returns.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py -q
```

Expected: all tests pass; no test blesses missing-member shrinkage, historical
insertion, volatile-row replacement, or a hardcoded legacy control.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/trading/sleeves/campaign_inputs.py \
  src/sibyl/trading/sleeves/campaign_control.py \
  scripts/write_options_sleeve_returns.py scripts/write_python_strat_returns.py \
  tests/unit/trading/sleeves/test_campaign_control.py \
  tests/unit/trading/sleeves/test_campaign_inputs.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/scripts/test_write_python_strat_returns.py \
  src/sibyl/monitoring/scoreboard_pairs.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py
git commit -m "feat(campaign): append exact-member EW9 control after final sweep"
```

---

### Task 5: Cutoff-correct decision generator and as-of trials

**Files:**
- Create: `src/sibyl/research/decision_look.py`
- Create: `tests/unit/research/test_decision_look.py`
- Modify: `src/sibyl/research/strategy_trials.py`
- Modify: `tests/unit/research/test_strategy_trials.py`
- Modify: `src/sibyl/research/backtest_gate.py`
- Modify: `tests/unit/research/test_backtest_gate.py`
- Modify: `src/sibyl/monitoring/scoreboard_pairs.py`
- Modify: `tests/unit/monitoring/test_scoreboard_pairs_strategy.py`
- Modify: `scripts/generate_decision_look.py`
- Modify: `tests/unit/scripts/test_generate_decision_look.py`

**Interfaces:**
- Consumes: campaign snapshot/control, immutable finalized inputs, event
  ledger, and final-sweep sentinel.
- Produces:
  - `current_n_trials_as_of(db, cutoff: datetime) -> int`
  - `benjamini_yekutieli(p_values, *, q, frozen_m, operator) -> FdrResult`
  - `campaign_paired_daily(..., start_date, end_date, finalized_inputs,
    config) -> CampaignPairedComparison`;
  - `calculate_decision_look(inputs: DecisionLookInputs) -> DecisionLook`
  - schema-v2 `DecisionLook`
  - a thin persistence/CLI wrapper in `generate_decision_look.py`.

- [ ] **Step 1: Write failing as-of and cutoff tests**

```python
def test_current_n_trials_as_of_uses_registered_at_cutoff() -> None:
    db = _FakeDb(count=21)
    cutoff = datetime(2026, 9, 14, 22, 30, tzinfo=UTC)
    assert current_n_trials_as_of(db, cutoff) == 21
    sql, params = db.calls[0]
    assert "registered_at <= %s" in sql
    assert params == (cutoff,)


def test_rows_after_look_date_cannot_change_any_derived_value(
    tmp_path: Path,
    new_campaign,
) -> None:
    seed_campaign_series(tmp_path, dates_ending="2026-09-15")
    inputs = decision_inputs(
        campaign=new_campaign,
        look_date="2026-09-14",
        cutoff_at=datetime(2026, 9, 14, 22, 32, 11, tzinfo=UTC),
        finalized_inputs_root=tmp_path / "campaign/inputs",
        campaign_dir=tmp_path / "campaign",
        n_trials=21,
    )
    before = calculate_decision_look(inputs)
    mutate_every_post_cutoff_row(tmp_path)
    after = calculate_decision_look(inputs)
    assert after == before


def test_nonevaluable_metrics_are_null_and_by_inputs_are_one(tmp_path: Path) -> None:
    look = build_zero_variance_look(tmp_path)
    row = look.family_a[0]
    assert row["evaluable"] is False
    assert row["dsr"] is None
    assert row["psr_diagnostic"] is None
    assert row["validation_p_for_fdr"] == 1.0
    assert row["falsification_p_for_fdr"] == 1.0
```

Add tests that:

- Family A uses BY with the harmonic factor for frozen `m=9`;
- BY adjusted values use the monotone
  `min_{j>=i}(m * H_m * p_(j) / j)` definition and are golden-tested for ties,
  input-order restoration, and all-ones;
- all nine slots enter both directions and non-evaluable slots enter as 1.0;
- Family B has all three required comparisons and BH at frozen `m=3`,
  separately per direction;
- the old futures `m=2` fallback is rejected;
- DSR, PSR, raw p-values, adjusted p-values, gates, branch, verdict, dates,
  and every source hash are unchanged by a post-cutoff mutation;
- a quarantined input line is rejected rather than silently skipped.

- [ ] **Step 2: Run the focused tests and confirm failures**

Run:

```bash
uv run pytest tests/unit/research/test_strategy_trials.py \
  tests/unit/research/test_decision_look.py \
  tests/unit/research/test_backtest_gate.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py \
  tests/unit/scripts/test_generate_decision_look.py -q
```

Expected: missing `current_n_trials_as_of`, old generator signature failures,
an unbounded paired-series primitive, and missing BY/shared calculator.

- [ ] **Step 3: Add the as-of counter**

```python
_COUNT_AS_OF = (
    "SELECT COUNT(*) AS n FROM strategy_trials "
    "WHERE registered_at <= %s"
)


def current_n_trials_as_of(db: Any, cutoff: datetime) -> int:
    row = db.fetch_one_dict(_COUNT_AS_OF, (cutoff,))
    return int(row["n"]) if row else 0
```

Require a timezone-aware cutoff.

- [ ] **Step 4: Bound the statistical primitives**

Keep fail-soft monitoring `strategy_paired_daily` compatible. Add strict
`campaign_paired_daily` over immutable finalized inputs with required
`start_date`/`end_date`. Filter every candidate, comparator, control, and
benchmark row before bootstrap input is constructed. Return ordered paired
dates and exact finalized-input hashes with the series so callers cannot
compute statistics and provenance over different rows.

Implement BY with `H_m = sum(1 / i for i in 1..m)`. For sorted inputs, adjusted
value `i` is
`min(1, min_{j>=i}(m * H_m * p_(j) / j))`; map values back to original slots.
`frozen_m` must equal the supplied
vector length; never use the evaluable count. Do not merely call BH with
`q/H_m`, because that yields correct rejection thresholds but mislabels
BH-adjusted values as BY-adjusted values.

Rejection takes the comparison from the campaign, not from a module constant.
Both `benjamini_yekutieli` and the Family-B BH call accept an explicit
`operator: Literal["lt", "le"]` and apply `adjusted < q` or `adjusted <= q`
accordingly; there is no default. The caller passes
`spec.fdr_reject_operator`. Delete the strict re-thresholding in
`generate_decision_look` (`validation_q < bh_q` / `falsification_q < bh_q`) and
the module-level `BH_Q` constant: the FDR helper's own rejected set, computed
with the registered operator, becomes the single source of truth for both
gates. `backtest_gate.benjamini_hochberg` gains the same explicit parameter so
its `significant` set and the look's gates can no longer disagree — today the
helper uses `<=` and the look re-tests with `<`, which is the drift this
closes.

Golden-test all three boundary rows from design §7. Bootstrap p-values are
count proportions on a `k/1000` lattice, so exact equality at `q = 0.10` is
unreachable for Family A (BY, `m=9`) but reachable for Family B (BH, `m=3`,
`p_(3) = 0.100`) and for the sealed campaign's BH `m=11` (`p_(11) = 0.100`).
Assert that the Family-B boundary case is REJECTED under `"le"` and NOT
rejected under `"lt"`, so the operator's effect is pinned by a test rather than
left to a code reading. Assert Family A gives the same verdict under both
operators, and mark that as an arithmetic consequence of the frozen
`m`/`bootstrap_n`, not a licence to treat the operator as inert.

- [ ] **Step 5: Implement the shared pure look calculator**

Remove active-manifest family construction and legacy recommendation loading.
Load exact campaign stems and executed events. Add `start_date <= date <=
look_date` filtering to all return readers.

Set DSR/PSR to `None` after evaluability is known false. Record
`non_evaluable_reasons`, `paired_dates_sha256`, `max_input_date`, and
every exact input-line hash.

Apply BY at q=0.10 separately in both Family-A directions with frozen `m=9`.
Apply BH at q=0.10 separately in both directions to all three Family-B
comparisons while retaining informational-only status. The futures comparator
is mandatory; reject the original look-1 `m=2` fallback. Both families take
`q` **and** the rejection operator from the campaign spec; a look whose
artifact records an operator different from its campaign's registered value
fails M1.

Read bootstrap count `1000`, seed `42`, confidence `0.95`, and block-length
policy from the activation snapshot rather than module defaults.

`calculate_decision_look` is deterministic and performs all p-value,
DSR/PSR, FDR, gate, branch, and campaign-verdict calculations. It receives
already-loaded bounded inputs and performs no I/O. Both the generator and
Task-7 verifier call it.

- [ ] **Step 6: Make the script a persistence/DB adapter**

Use `get_db()` and `current_n_trials_as_of(cutoff_sentinel.completed_at)`.
Verify the activation snapshot, authorization, exact cutoff sentinel, and
their hashes before loading inputs. Serialize the pure result once with
exclusive creation; an existing artifact is accepted only when its canonical
bytes match.

- [ ] **Step 7: Run generator tests and static checks**

Run:

```bash
uv run pytest tests/unit/research/test_strategy_trials.py \
  tests/unit/research/test_decision_look.py \
  tests/unit/research/test_backtest_gate.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py \
  tests/unit/scripts/test_generate_decision_look.py -q
uv run ruff check src/sibyl/research/decision_look.py \
  src/sibyl/research/strategy_trials.py src/sibyl/research/backtest_gate.py \
  src/sibyl/monitoring/scoreboard_pairs.py scripts/generate_decision_look.py
```

Expected: all tests pass.

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/research/decision_look.py \
  src/sibyl/research/strategy_trials.py src/sibyl/research/backtest_gate.py \
  src/sibyl/monitoring/scoreboard_pairs.py \
  tests/unit/research/test_decision_look.py \
  tests/unit/research/test_strategy_trials.py \
  tests/unit/research/test_backtest_gate.py \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py \
  scripts/generate_decision_look.py tests/unit/scripts/test_generate_decision_look.py
git commit -m "feat(campaign): generate cutoff-correct schema-v2 decision looks"
```

---

### Task 6: Fixed-sample look authorization and systemd runner

**Files:**
- Modify: `src/sibyl/trading/sleeves/campaign_closure.py`
- Modify: `tests/unit/trading/sleeves/test_campaign_closure.py`
- Modify: `src/sibyl/trading/festina/nyse_calendar.py`
- Modify: `tests/unit/trading/festina/test_nyse_calendar.py`
- Create: `scripts/run_scheduled_decision_look.py`
- Create: `tests/unit/scripts/test_run_scheduled_decision_look.py`
- Create: `deploy/systemd-user/sibyl-decision-look.service`
- Create: `deploy/systemd-user/sibyl-decision-look.timer`

**Interfaces:**
- Consumes: campaign control, sweep sentinels, and Task 5 generator.
- Produces:
  - `next_trading_day(d: date) -> date`
  - exclusive `authorizations/look_1.json`
  - one decision-look artifact on or after the buffer day;
  - sealed survivor campaign after the artifact is persisted.

- [ ] **Step 1: Write failing calendar and dispatcher tests**

```python
def test_next_trading_day_skips_2026_labor_day() -> None:
    assert next_trading_day(date(2026, 9, 4)) == date(2026, 9, 8)


def test_thirtieth_control_date_authorizes_next_session_without_including_it(
    tmp_path: Path,
) -> None:
    sentinel = seed_30_control_rows(tmp_path, last_date="2026-09-14")
    result = dispatch(
        now=datetime(2026, 9, 15, 22, 45, tzinfo=UTC),
        root=tmp_path,
    )
    assert result.status == "generated"
    assert result.look_date == "2026-09-14"
    artifact = json.loads(result.artifact.read_text())
    assert artifact["look_date"] == "2026-09-14"
    assert artifact["cutoff_at"] == sentinel.completed_at.isoformat()
    assert artifact["cutoff_sweep_sentinel_sha256"] == sentinel.sha256
    assert artifact["control"]["last_date"] == "2026-09-14"


def test_29_rows_or_stale_sweep_never_writes_artifact(tmp_path: Path) -> None:
    seed_29_control_rows(tmp_path)
    result = dispatch(now=NOW, root=tmp_path)
    assert result.status == "not_authorized"
    assert list(tmp_path.rglob("decision_look_*.json")) == []


def test_late_dispatch_with_31_rows_still_pins_row_30(tmp_path: Path) -> None:
    dates = seed_31_control_rows(tmp_path)
    result = dispatch(now=LATE_CATCHUP, root=tmp_path)
    artifact = json.loads(result.artifact.read_text())
    assert artifact["look_date"] == dates[29]
    assert artifact["control"]["n_unique_dates"] == 30
    assert artifact["control"]["last_date"] == dates[29]
    assert artifact["late_generation"] is True
```

Add tests that a missing/mismatched row-30 sentinel, snapshot hash drift,
authorization rewrite, second look request, or dispatcher run before the
buffer date fails without writing an artifact. After generation, assert the
campaign state is sealed and a rerun returns the same artifact.
Add both closure branches: a pre-existing safety closure refuses
authorization, while successful look persistence exclusive-creates
`completed_after_look` with the look hash.
Inject a crash after look-artifact fsync but before closure creation. Every
writer must fail with `CampaignClosurePending`; a dispatcher rerun verifies
the immutable look bytes and completes the exact closure before returning the
stored artifact.

- [ ] **Step 2: Run tests and confirm failures**

Run:

```bash
uv run pytest tests/unit/trading/festina/test_nyse_calendar.py \
  tests/unit/trading/sleeves/test_campaign_closure.py \
  tests/unit/scripts/test_run_scheduled_decision_look.py -q
```

Expected: missing `next_trading_day` and dispatcher module.

- [ ] **Step 3: Implement authorization and dispatcher**

Authorization JSON:

```json
{
  "schema_version": 1,
  "campaign_id": "options-wave3b-survivors",
  "look_number": 1,
  "look_date": "2026-09-14",
  "generate_on": "2026-09-15",
  "control_n": 30,
  "control_first30_sha256": "64 hex",
  "campaign_snapshot_sha256": "64 hex",
  "cutoff_at": "2026-09-14T22:32:11Z",
  "cutoff_sweep_sentinel_sha256": "64 hex",
  "authorized_at": "UTC timestamp"
}
```

Exclusive-create the authorization once. If 30 or more valid rows are present,
pin the sorted row at index 29, its exact sweep sentinel, and the first 30
canonical control lines. Later append-only control rows must not move the
authorization. On or after `generate_on`, require:

- same hash/count;
- same-date final-sweep sentinel and exact `completed_at` for the cutoff;
- same activation-snapshot hash;
- no existing look artifact;
- current date is not earlier than `generate_on`.

Call the generator with the recorded cutoff and authorization hash. A
non-authorized daily run exits zero and prints `status=not_authorized`;
prerequisite failure after authorization exits nonzero. A late catch-up run
records `late_generation=true` but remains valid because every reader is still
filtered at the immutable thirtieth-row cutoff.

Exclusive-create only `look_1`; after its authoritative artifact is fsynced,
write `closure.json` through the shared campaign-closure API with
`closure_type="completed_after_look"`, artifact hash, last eligible date, and
Git SHA. The writer and dispatcher call `assert_campaign_open` before every
run. There is no monthly loop or look 2 for this campaign. Any later campaign
requires a new prospective §9 amendment.

An artifact without its matching completed closure is a fail-closed recovery
state, not an open campaign. Producers refuse it. The dispatcher alone may
recover it by verifying the artifact against authorization/snapshot/sentinel,
then exclusive-creating the deterministic closure. A mismatched artifact or
closure is unrecoverable without operator adjudication.

- [ ] **Step 4: Add systemd units**

Timer:

```ini
[Timer]
OnCalendar=Mon..Fri 22:45 UTC
Persistent=true
RandomizedDelaySec=60
```

Service uses `/etc/sibyl/env`, `/home/sibyl/sibyl`, the worktree-installed
Python, a 10-minute timeout, and `NoNewPrivileges=yes`.

- [ ] **Step 5: Run tests and unit syntax verification**

Run:

```bash
uv run pytest tests/unit/trading/festina/test_nyse_calendar.py \
  tests/unit/scripts/test_run_scheduled_decision_look.py -q
systemd-analyze verify deploy/systemd-user/sibyl-decision-look.service \
  deploy/systemd-user/sibyl-decision-look.timer
```

Expected: tests pass and systemd reports no errors.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/trading/festina/nyse_calendar.py \
  src/sibyl/trading/sleeves/campaign_closure.py \
  tests/unit/trading/festina/test_nyse_calendar.py \
  tests/unit/trading/sleeves/test_campaign_closure.py \
  scripts/run_scheduled_decision_look.py \
  tests/unit/scripts/test_run_scheduled_decision_look.py \
  deploy/systemd-user/sibyl-decision-look.service \
  deploy/systemd-user/sibyl-decision-look.timer
git commit -m "feat(campaign): schedule the fixed-sample decision look"
```

---

### Task 7: Shared release-verifier harness and typed M1/M2 verifier

> **This task is load-bearing for plans 2 and 3.** It ships the harness the M5
> and M4 plans consume, so it must land before either can be implemented. Keep
> the shared pieces genuinely gate-agnostic: anything M1/M2-specific belongs in
> `decision_look_verifier.py`, not in the harness.

**Files:**
- Create: `src/sibyl/release/__init__.py`
- Create: `src/sibyl/release/harness.py` (shared, gate-agnostic)
- Create: `src/sibyl/release/decision_look_verifier.py`
- Create: `scripts/verify_decision_look.py`
- Create: `tests/unit/release/test_decision_look_verifier.py`
- Create: `tests/unit/release/test_release_harness.py`
- Create: `tests/unit/scripts/test_verify_decision_look.py`
- Create: `tests/unit/scripts/conftest.py` (shared fake-`ssh` fixture)
- Create: `tests/unit/scripts/test_verify_release_criteria_m1_m2.py`
- Modify: `scripts/verify_release_criteria.sh`

**Interfaces:**
- Consumes: campaign config/snapshot, authorization, cutoff sentinel, control,
  immutable finalized inputs and intent manifests, quarantine, executed
  events, campaign closure, global trials, and look.
- Produces:
  - `verify_decision_look(inputs: VerificationInputs) -> VerificationReport`
  - JSON CLI with independent `m1` and `m2` rows.
  - **Shared harness** (`release/harness.py`), consumed by the M5 and M4
    plans: `remote_verifier_json(gate, argv) -> HarnessResult` wrapping the
    `cd "$REMOTE_REPO" && .venv/bin/python <script>` invocation, plus the
    common mapping of SSH failure / empty output / malformed JSON / verifier
    nonzero to gate FAIL (never SKIP), and the one-JSON-object output contract
    every gate verifier emits.
  - **Shared test fixtures** (`tests/unit/scripts/conftest.py`): the fake `ssh`
    executable and the assertion helper for the quoted remote `cd`.
  - **Per-gate dispatch** in `verify_release_criteria.sh`: one function per
    gate, fixed order, each calling its typed verifier through the same
    convention, so plans 2 and 3 replace a single function body instead of
    restructuring the script.
  - **ADR-026 pre-sectioned** with headed placeholders for M4 and M5, so those
    plans append under an existing heading rather than inventing structure.

Test modules are per-gate (`test_verify_release_criteria_m1_m2.py`, and
`_m5.py` / `_m4.py` created by plans 2 and 3) sharing one `conftest.py`. This
is deliberate: a single shared test module would force all three plans to edit
one file and turn "rebase before merge" into a semantic merge of duelling
harnesses.

- [ ] **Step 1: Write adversarial failing tests**

Parameterize mutations over a known-valid fixture:

```python
@pytest.mark.parametrize(
    "mutation, gate",
    [
        ("m_is_one", "M1"),
        ("missing_family_row", "M1"),
        ("wrong_campaign_id", "M1"),
        ("numeric_dsr_when_nonevaluable", "M1"),
        ("recommendation_without_execution", "M1"),
        ("wrong_raw_p", "M1"),
        ("wrong_by_adjustment", "M1"),
        ("wrong_dsr", "M1"),
        ("wrong_psr", "M1"),
        ("wrong_gate", "M1"),
        ("wrong_branch", "M1"),
        ("wrong_verdict", "M1"),
        ("wrong_trial_count", "M1"),
        ("wrong_authorization_hash", "M1"),
        ("wrong_sentinel_hash", "M1"),
        ("wrong_snapshot_hash", "M1"),
        ("wrong_finalized_input_hash", "M1"),
        ("wrong_closure_look_hash", "M1"),
        ("wrong_closure_hash", "M1"),
        ("duplicate_control_date", "M2"),
        ("one_member_control", "M2"),
        ("disjoint_member_dates", "M2"),
        ("zero_excess_variance", "M2"),
        ("post_cutoff_row", "M2"),
        ("quarantined_source_row", "M2"),
        ("recomputed_control_mismatch", "M2"),
    ],
)
def test_adversarial_artifact_fails(valid_bundle, mutation: str, gate: str) -> None:
    mutate_bundle(valid_bundle, mutation)
    report = verify_decision_look(valid_bundle.inputs())
    assert report.by_gate[gate].status == "FAIL"
```

Add an explicit same-campaign assertion:

```python
def test_m1_and_m2_cannot_pass_from_different_campaigns(valid_bundle) -> None:
    valid_bundle.look["campaign_id"] = "options-wave3-20260709"
    report = verify_decision_look(valid_bundle.inputs())
    assert report.by_gate["M1"].status == "FAIL"
    assert report.by_gate["M2"].status == "FAIL"
```

Add a shell-level test with a fake `ssh` executable. It must assert the remote
command begins with `cd "$REMOTE_REPO"` and that empty output, nonzero SSH,
malformed JSON, or a verifier FAIL maps to M1/M2 FAIL rather than SKIP.

- [ ] **Step 2: Run tests and confirm missing-module failure**

Run:

```bash
uv run pytest tests/unit/release/test_decision_look_verifier.py \
  tests/unit/scripts/test_verify_decision_look.py -q
```

Expected: missing `sibyl.release.decision_look_verifier`.

- [ ] **Step 3: Implement strict parsing and recomputation**

Use dataclasses for `GateResult` and `VerificationReport`. Accumulate all
failures; do not stop at the first malformed sleeve. Recompute:

- exact family set and `m`;
- control member set/count/value per date;
- unique date and exact finalized-input line hashes;
- bounded paired counts, means, excess variance, and bootstrap raw p-values;
- BY-adjusted p-values in both Family-A directions;
- protocol-required Family-B corrections over all three comparisons;
- DSR and PSR diagnostics from the as-of global trial count;
- evaluability, gates, per-sleeve branch, and final campaign verdict;
- kill execution linkage;
- cutoff maximum dates and quarantine exclusion;
- authorization, activation snapshot, protocol, and sweep-sentinel hashes;
- the `completed_after_look` closure hash and its backlink to the exact look
  artifact;
- global trials and exact restart trial IDs via injected readers.

Call Task 5's `calculate_decision_look` with freshly loaded bounded inputs and
compare every verdict-bearing field and source hash. The verifier never trusts
counts, hashes, p-values, scores, gates, branches, or verdict text copied from
the look.

- [ ] **Step 4: Implement the CLI and shell bridge**

CLI prints:

```json
{
  "schema_version": 1,
  "campaign_id": "options-wave3b-survivors",
  "m1": {"status": "PASS", "detail": "schema-v2 look and exact m=9 family verified"},
  "m2": {"status": "PASS", "detail": "30 exact EW9 shared dates and nonzero variance verified"}
}
```

Exit zero only when both pass. Replace Bash's raw `jq`/`grep -c` logic with one
remote invocation of this CLI from `cd "$REMOTE_REPO"`. Map malformed/no-output
or nonzero SSH to FAIL, never SKIP. `--no-remote` remains the only explicit
SKIP path.

- [ ] **Step 5: Run verifier and shell tests**

Run:

```bash
uv run pytest tests/unit/release/test_decision_look_verifier.py \
  tests/unit/scripts/test_verify_decision_look.py \
  tests/unit/scripts/test_verify_release_criteria_m1_m2.py -q
bash -n scripts/verify_release_criteria.sh
```

Expected: all tests pass and Bash syntax is valid.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/release/__init__.py src/sibyl/release/decision_look_verifier.py \
  scripts/verify_decision_look.py tests/unit/release/test_decision_look_verifier.py \
  tests/unit/scripts/test_verify_decision_look.py \
  tests/unit/scripts/test_verify_release_criteria_m1_m2.py \
  scripts/verify_release_criteria.sh
git commit -m "feat(release): fail closed M1 and M2 on exact campaign evidence"
```

---

### Task 8: Campaign cutover runbook and complete verification

**Files:**
- Create: `docs/runbooks/v11-campaign-cutover.md`
- Modify: `deploy/README.md`
- Modify: `docs/KEY_CLASSES.md`

**Interfaces:**
- Consumes: all previous tasks.
- Produces: exact gmk cutover, rollback, and evidence commands.

- [ ] **Step 1: Write the runbook**

Begin by verifying, not re-executing, the historical stops:

```bash
systemctl --user is-active sibyl-strat@butterfly.service
systemctl --user is-active sibyl-strat@gamma_scalp.service
systemctl --user is-enabled sibyl-strat@butterfly.service
systemctl --user is-enabled sibyl-strat@gamma_scalp.service
```

Reference the durable Task-0 evidence directory and manifest; do not create a
new `/tmp` attestation. Then:

1. verify both return-writer timers remain disabled from Task 0;
2. deploy new code/config with the survivor still `planned` and all campaign
   timers disabled;
3. reconstruct both July-17 machine events and post-kill quarantine;
4. seal the original campaign;
5. register the nine restart attempts and verify global count `>= 21`;
6. open/review/merge the activation-only PR naming a concrete future NYSE
   session and changing only config/protocol state/date;
7. deploy that commit and exclusive-create the survivor snapshot before the
   named session;
8. enable both return-writer timers plus the decision-look timer for that
   session;
9. run/observe the first current-date 22:15 and 22:30 sweeps;
10. verify nine immutable finalized inputs, one exact-nine control row, paired
    artifact, and matching sentinel.

If activation misses the pre-registered first eligible session, stop. Append a
new activation-only amendment with a later start date before re-enabling
writers; never invoke a historical writer to catch up.

Rollback is fail-closed: disable `sibyl-decision-look.timer` and the new control
writer path; never reactivate killed sleeves or restore the legacy global
control writer.

- [ ] **Step 2: Update catalogs**

Document `CampaignSpec`, both `KillExecution` variants, `CampaignClosure`,
finalized campaign inputs, campaign control, look dispatcher, and verifier in
`KEY_CLASSES.md`; add the two units to `deploy/README.md`.

The runtime-supplied project instructions currently describe the old
August-19 decision date, but this checkout has no tracked `AGENTS.md`. Flag
that external instruction drift in the PR handoff instead of inventing a new
repository policy file inside this implementation.

- [ ] **Step 3: Run the complete focused suite**

Run:

```bash
uv run pytest tests/unit/trading/sleeves/ \
  tests/unit/scripts/test_generate_decision_look.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/scripts/test_write_python_strat_returns.py \
  tests/unit/scripts/test_reconstruct_campaign_kills.py \
  tests/unit/scripts/test_record_campaign_kill.py \
  tests/unit/scripts/test_seal_decision_campaign.py \
  tests/unit/scripts/test_activate_decision_campaign.py \
  tests/unit/scripts/test_run_scheduled_decision_look.py \
  tests/unit/scripts/test_verify_decision_look.py \
  tests/unit/scripts/test_verify_release_criteria_m1_m2.py \
  tests/unit/research/test_decision_look.py \
  tests/unit/research/test_strategy_trials.py \
  tests/unit/release/test_decision_look_verifier.py -q
bash -n scripts/verify_release_criteria.sh
```

Expected: all focused tests and syntax checks pass.

- [ ] **Step 4: Run formatting/type checks**

Run:

```bash
uv run ruff check src/sibyl/trading/sleeves src/sibyl/release \
  src/sibyl/research/decision_look.py scripts/generate_decision_look.py \
  scripts/reconstruct_campaign_kills.py scripts/seal_decision_campaign.py \
  scripts/activate_decision_campaign.py scripts/run_scheduled_decision_look.py \
  scripts/verify_decision_look.py
uv run ruff format --check src/sibyl/trading/sleeves src/sibyl/release \
  src/sibyl/research/decision_look.py scripts/generate_decision_look.py \
  scripts/reconstruct_campaign_kills.py scripts/seal_decision_campaign.py \
  scripts/activate_decision_campaign.py scripts/run_scheduled_decision_look.py \
  scripts/verify_decision_look.py
uv run mypy src/sibyl/trading/sleeves/campaign.py \
  src/sibyl/trading/sleeves/campaign_events.py \
  src/sibyl/trading/sleeves/campaign_activation.py \
  src/sibyl/trading/sleeves/campaign_control.py \
  src/sibyl/research/decision_look.py \
  src/sibyl/release/decision_look_verifier.py
```

Expected: Ruff and mypy pass.

- [ ] **Step 5: Commit**

```bash
git add docs/runbooks/v11-campaign-cutover.md deploy/README.md docs/KEY_CLASSES.md
git commit -m "docs(campaign): add v1.1 safety cutover runbook"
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
- [ ] Confirm neither killed sleeve occurs in the new campaign or any
  post-kill control fixture.
- [ ] Confirm the planning config cannot accrue and the activation-only commit
  names a still-future NYSE session before writers resume.
- [ ] Confirm the legacy six-row SHA-256 is recorded before deployment.
- [ ] Confirm every post-kill raw row is byte-preserved and present in the
  quarantine manifest, not treated as valid accrual.
- [ ] Confirm exactly nine restart trial IDs are bound and the as-of global
  count is at least 21.
- [ ] Confirm the two exclusions do not shrink any multiple-testing count:
  `registered_family_size(specs, domain="options") == 11` and a post-kill
  `run_once` still reports `n_trials == 11`, even though
  `family_size(rows, domain="options") == 9`.
- [ ] Confirm Family A uses BY at frozen `m=9` and the campaign admits exactly
  one fixed-sample look.
- [ ] Confirm finalized campaign inputs survive mutable raw same-date rewrites.
- [ ] Confirm partial input-set recovery uses the immutable all-nine intent,
  never a mixture of later raw rows.
- [ ] Confirm both present-time safety closure and completed-look closure stop
  every campaign writer/dispatcher.
- [ ] Confirm kill-event/look-artifact crashes remain fail-closed until their
  exact closure is recovered, and M1 verifies the closure hash/backlink.
- [ ] Confirm the implementation PR contains no runtime `data/research/**`
  artifacts; those are generated and verified on gmk.
