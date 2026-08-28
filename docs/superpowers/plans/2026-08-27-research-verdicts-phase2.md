# research_verdicts Phase 2 (Writers) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Make the terminal verdicts that are computed today and thrown away actually persist, by wiring the Phase 1 archive to its producers.

**Architecture:** One recording seam per producer, placed where the decision list is already complete, rather than scattered through decision branches. Every write is fail-soft and guarded by the `SIBYL_TEST_MODE` convention already used by `_pre_register_live_trial`, so no unit test can reach a real database.

**Tech Stack:** Python 3.13, PostgreSQL via `sibyl.db`, pytest.

**Spec:** `docs/superpowers/specs/2026-08-27-research-verdicts-design.md` (§7)
**Phase 1:** merged as `05492956` (PR #1992)

## Global Constraints

- **Worktree:** `/Users/dro/rice/sibyl-verdict-writers`. Use `git -C /Users/dro/rice/sibyl-verdict-writers …`.
- **Venv:** `.venv/bin/python`, `.venv/bin/pytest`; prefix `unset VIRTUAL_ENV`.
- **No `sed -i`** — a repo hook blocks it.
- **Every write is fail-soft.** A ledger failure logs and continues. This is an observability store; it must never be able to break a research cycle, and it must never change a promotion outcome.
- **No gate logic changes.** Phase 2 adds recording only. If a diff line changes what gets promoted, it is out of scope.
- **`SIBYL_TEST_MODE=1` short-circuits every write** unless a `_db` seam is injected explicitly — mirroring `tournament._pre_register_live_trial:1017-1019`.
- **The archive must not reach a gate.** `tests/unit/research/test_verdicts_containment.py` already enforces this; it must stay green.

## Design note: one seam, not ten

The spec's §7 table reads as "one row at each of the 10 `promoted=False` sites". Do **not** implement it that way. `auto_promote_eligible` already returns a complete `list[AutoPromoteDecision]` — every inspected entry, promoted or not, carrying its `reason`. Recording once over that list means:

- one call site instead of ten;
- a future 11th rejection branch is covered automatically rather than silently missed;
- the promotion path's control flow is untouched, so the change cannot alter a promotion outcome.

---

### Task 1: Record every auto-promote decision

**Files:**
- Modify: `src/sibyl/research/tournament.py` (add `_record_verdicts`, call it at the end of `auto_promote_eligible`)
- Test: `tests/unit/research/test_tournament_verdict_recording.py`

**Interfaces:**
- Consumes: `sibyl.research.verdicts.record_verdict`, `sibyl.research.regime_label.compute_macro_v1`.
- Produces: `Tournament._record_verdicts(decisions, leaderboard, *, _db=None) -> None` (fail-soft, returns None always).

- [ ] **Step 1: Write the failing test**

```python
"""tests/unit/research/test_tournament_verdict_recording.py — Phase 2 writer seam."""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.research.tournament import AutoPromoteDecision


class _RecorderDb:
    def __init__(self, *, raise_on_execute: bool = False):
        self.rows: list[tuple] = []
        self._raise = raise_on_execute

    def execute_returning(self, query: str, params: tuple | None = None) -> Any:
        if self._raise:
            raise RuntimeError("db down")
        self.rows.append(params)
        return (len(self.rows),)


def _decisions() -> list[AutoPromoteDecision]:
    return [
        AutoPromoteDecision("cand_a", None, False, "dsr_below_floor"),
        AutoPromoteDecision("cand_b", None, False, "streak_below_required"),
        AutoPromoteDecision("cand_c", "m_c", True, "auto:strict_gates"),
    ]


def test_records_one_row_per_decision_including_rejections(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    assert len(db.rows) == 3


def test_rejections_are_recorded_as_FAIL_with_their_reason(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    flat = [p for row in db.rows for p in row if isinstance(p, str)]
    assert "dsr_below_floor" in flat
    assert "streak_below_required" in flat
    assert "FAIL" in flat


def test_promotion_is_recorded_as_PASS(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    assert "PASS" in [p for row in db.rows for p in row if isinstance(p, str)]


def test_recording_is_fail_soft(tournament):
    """A ledger failure must never propagate into the promotion path."""
    db = _RecorderDb(raise_on_execute=True)
    tournament._record_verdicts(_decisions(), [], _db=db)  # must not raise


def test_no_db_writes_nothing_and_does_not_raise(tournament):
    tournament._record_verdicts(_decisions(), [], _db=None)


def test_idempotency_keys_are_distinct_per_decision(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    keys = [row[6] for row in db.rows]  # idempotency_key is the 7th column
    assert len(set(keys)) == 3


def test_idempotency_key_is_stable_across_reruns(tournament):
    """Re-running the same round must not double-count the same verdict."""
    a, b = _RecorderDb(), _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=a)
    tournament._record_verdicts(_decisions(), [], _db=b)
    assert [r[6] for r in a.rows] == [r[6] for r in b.rows]
```

Add this fixture at the top of the file (after the imports), constructing a real `Tournament` against a temp state path:

```python
@pytest.fixture
def tournament(tmp_path):
    from sibyl.research.tournament import Tournament

    t = Tournament(domain="equities", state_path=tmp_path / "state.json")
    t.state.challengers["cand_a"] = {
        "name": "cand_a",
        "parent_model_id": "equities_v7",
        "feature_subset": None,
        "feature_additions": [],
        "hyperparams": {},
        "active": True,
    }
    return t
```

- [ ] **Step 2: Run to verify it fails**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_tournament_verdict_recording.py -q`
Expected: `AttributeError: 'Tournament' object has no attribute '_record_verdicts'`

- [ ] **Step 3: Implement `_record_verdicts`**

Add to `Tournament`, immediately after `_pre_register_live_trial`:

```python
    def _record_verdicts(
        self,
        decisions: list[AutoPromoteDecision],
        leaderboard: list[LeaderboardEntry],
        *,
        _db: Any = None,
    ) -> None:
        """Archive one terminal verdict per auto-promote decision.

        Recorded at ONE seam over the completed decision list rather than at each
        rejection branch: ``auto_promote_eligible`` already builds a decision for
        every inspected entry, so a future rejection rule is captured
        automatically instead of being silently dropped the way all ten of
        today's ``promoted=False`` reasons are.

        Fail-soft end to end and control-flow-free: this function returns None on
        every path and never influences a promotion. It is an archive write, not
        a gate — see the spec's §6.1 on why the store must never reach one.
        """
        if _db is None and os.environ.get("SIBYL_TEST_MODE") == "1":
            return
        db = _db
        if db is None:
            try:
                from sibyl.db import get_db

                db = get_db()
            except Exception:  # noqa: BLE001 — never break the promotion path
                logger.debug("verdict archive: no DB handle", exc_info=True)
                return

        try:
            from sibyl.research.regime_label import compute_macro_v1
            from sibyl.research.verdicts import record_verdict

            by_name = {e.challenger_name: e for e in leaderboard}
            regime = None
            try:
                from sibyl.domains.shared.macro_provider import MacroDataProvider

                regime = compute_macro_v1(
                    MacroDataProvider().load(),
                    decision_date=datetime.now(UTC).date(),
                    domain=self.domain,
                )
            except Exception:  # noqa: BLE001 — a NULL regime is a valid row
                logger.debug("verdict archive: regime unavailable", exc_info=True)

            for decision in decisions:
                spec = self.state.challengers.get(decision.challenger_name) or {}
                entry = by_name.get(decision.challenger_name)
                # The idempotency key must be STABLE across a re-run of the same
                # round and DISTINCT per challenger, so a retried round updates
                # nothing and a real second round is a new row.
                key = "|".join(
                    [
                        "auto_promote",
                        self.domain,
                        decision.challenger_name,
                        str(getattr(entry, "n_rounds", "") or ""),
                        decision.reason,
                    ]
                )
                record_verdict(
                    db,
                    subject_kind="challenger",
                    subject_id=decision.challenger_name,
                    domain=self.domain,
                    definition={
                        "parent_model_id": spec.get("parent_model_id"),
                        "feature_subset": spec.get("feature_subset"),
                        "feature_additions": spec.get("feature_additions") or [],
                        "hyperparams": spec.get("hyperparams") or {},
                    },
                    outcome="PASS" if decision.promoted else "FAIL",
                    stage="auto_promote",
                    reason_code=decision.reason,
                    reason_detail={
                        "model_id": decision.model_id,
                        "mean_ic": getattr(entry, "mean_ic", None),
                        "deflated_sharpe": getattr(entry, "deflated_sharpe", None),
                        "streak": getattr(entry, "streak", None),
                        "n_rounds": getattr(entry, "n_rounds", None),
                    },
                    bar={
                        "dsr_floor": self.AUTO_PROMOTE_DSR_FLOOR,
                        "streak_required": self.AUTO_PROMOTE_STREAK_REQUIRED,
                        "ic_delta_required": self.AUTO_PROMOTE_IC_DELTA_REQUIRED,
                        "baseline_ic": self._baseline_reference_ic(),
                    },
                    n_observations=getattr(entry, "n_observations", None),
                    regime=regime,
                    idempotency_key=key,
                    source="tournament",
                    written_by="auto:tournament",
                    write_trigger="tournament.py:auto_promote_eligible",
                )
        except Exception:  # noqa: BLE001 — archive failures never break a cycle
            logger.debug("verdict archive: write pass failed", exc_info=True)
```

Ensure `tournament.py` imports `os`, `logger`, and `from datetime import UTC, datetime` (check the existing header before adding; several are likely already present).

- [ ] **Step 4: Call it from `auto_promote_eligible`**

At the very end of `auto_promote_eligible`, immediately before `return decisions`:

```python
        # Archive every terminal decision, including the rejections this method
        # has always computed and the caller has always discarded. Fail-soft:
        # cannot change what was promoted.
        self._record_verdicts(decisions, leaderboard, _db=_prereg_db)
        return decisions
```

- [ ] **Step 5: Run tests**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_tournament_verdict_recording.py -q`
Expected: PASS, 7 tests.

- [ ] **Step 6: Prove the promotion path is unchanged**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/ -q`
Expected: the entire pre-existing research suite still passes. A single failure here means the seam changed behaviour and must be reverted, not patched.

- [ ] **Step 7: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-writers add src/sibyl/research/tournament.py tests/unit/research/test_tournament_verdict_recording.py
git -C /Users/dro/rice/sibyl-verdict-writers commit -m "feat(research): archive every auto-promote decision, rejections included"
```

---

### Task 2: Record challenger deactivations

`deactivate_challenger` flips `active: False` and records no reason and no timestamp, so a pruned loser leaves no trace of why or when.

**Files:**
- Modify: `src/sibyl/research/tournament.py` (`deactivate_challenger`, `prune_underperformers`)
- Test: `tests/unit/research/test_tournament_verdict_recording.py` (extend)

**Interfaces:**
- Consumes: Task 1's `_record_verdicts` helpers.
- Produces: `deactivate_challenger(name, *, reason="pruned", _db=None)` — the new keyword args both default, so every existing caller is unchanged.

- [ ] **Step 1: Write the failing test**

```python
def test_deactivation_is_archived_with_its_reason(tournament):
    db = _RecorderDb()
    tournament.deactivate_challenger("cand_a", reason="lost_to_baseline", _db=db)
    assert len(db.rows) == 1
    flat = [p for p in db.rows[0] if isinstance(p, str)]
    assert "lost_to_baseline" in flat
    assert "deactivation" in flat
    assert "ABANDONED" in flat


def test_deactivation_still_flips_the_active_flag(tournament):
    tournament.deactivate_challenger("cand_a", _db=_RecorderDb())
    assert tournament.state.challengers["cand_a"]["active"] is False


def test_deactivation_archive_failure_does_not_block_the_flip(tournament):
    """The prune must still happen even if the archive is down."""
    tournament.deactivate_challenger("cand_a", _db=_RecorderDb(raise_on_execute=True))
    assert tournament.state.challengers["cand_a"]["active"] is False


def test_unknown_challenger_still_raises_keyerror(tournament):
    with pytest.raises(KeyError):
        tournament.deactivate_challenger("nope", _db=_RecorderDb())
```

- [ ] **Step 2: Run to verify it fails**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_tournament_verdict_recording.py -q -k deactivat`
Expected: FAIL — `deactivate_challenger() got an unexpected keyword argument 'reason'`

- [ ] **Step 3: Implement**

Replace `deactivate_challenger` (currently `tournament.py:503-508`) with:

```python
    def deactivate_challenger(
        self, name: str, *, reason: str = "pruned", _db: Any = None
    ) -> None:
        """Deactivate a challenger and archive WHY and WHEN.

        The flip is the contract; the archive write is best-effort and happens
        after it, so an archive outage can never leave a loser active.
        """
        if name not in self.state.challengers:
            raise KeyError(name)
        self.state.challengers[name]["active"] = False
        self.state.save(self.state_path)
        logger.info("deactivated challenger %s (%s)", name, reason)
        self._record_deactivation(name, reason=reason, _db=_db)

    def _record_deactivation(self, name: str, *, reason: str, _db: Any = None) -> None:
        decision = AutoPromoteDecision(
            challenger_name=name, model_id=None, promoted=False, reason=reason
        )
        self._record_verdicts(
            [decision], [], _db=_db, _stage="deactivation", _outcome="ABANDONED"
        )
```

Extend `_record_verdicts`'s signature with `_stage: str = "auto_promote"` and
`_outcome: str | None = None`, using `_outcome or ("PASS" if decision.promoted else "FAIL")`
for the outcome, `_stage` for both `stage` and the first element of the
idempotency key, and `f"tournament.py:{_stage}"` for `write_trigger`.

- [ ] **Step 4: Pass the reason through `prune_underperformers`**

In `prune_underperformers`, change its `self.deactivate_challenger(name)` call to
`self.deactivate_challenger(name, reason="lost_to_baseline")`.

- [ ] **Step 5: Run tests**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/ -q`
Expected: all pass, including the pre-existing prune tests unchanged.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-writers add -A
git -C /Users/dro/rice/sibyl-verdict-writers commit -m "feat(research): archive challenger deactivations with reason and timestamp"
```

---

### Task 3: Wire `gate_sweep` as a writer

`autopilot/gate_sweep.py` exists specifically to surface live-gate rejections — its docstring preserves the first real output "because rejections are evidence" — and it has **zero production callers** and writes nothing. Its `sweep()` is read-only by construction and must stay so; the recording goes in a NEW function beside it, so `sweep()`'s no-write property is preserved.

**Files:**
- Modify: `src/sibyl/autopilot/gate_sweep.py` (add `archive_sweep`, do not touch `sweep`)
- Test: `tests/unit/autopilot/test_gate_sweep_archive.py`

**Interfaces:**
- Consumes: `sweep(db, domains=...) -> list[GateResult]`; `record_verdict`.
- Produces: `archive_sweep(db, results: list[GateResult], *, _record=None) -> int` returning the number of rows written.

- [ ] **Step 1: Write the failing test**

```python
"""tests/unit/autopilot/test_gate_sweep_archive.py — rejections are evidence."""

from __future__ import annotations

import pytest

from sibyl.autopilot.gate_sweep import GateResult, archive_sweep


def _result(**over):
    kwargs = {
        "domain": "crypto",
        "model_id": "crypto_v17",
        "model_version": 1,
        "verdict": "fail_superiority",
        "actionable": False,
        "reason": "delta below margin",
    }
    kwargs.update(over)
    return GateResult(**{k: v for k, v in kwargs.items() if k in GateResult.__dataclass_fields__})


def test_archives_one_row_per_result():
    written = []
    n = archive_sweep(object(), [_result(), _result(model_id="crypto_v18")],
                      _record=lambda **kw: written.append(kw))
    assert n == 2 and len(written) == 2


def test_a_failing_verdict_is_recorded_as_FAIL():
    written = []
    archive_sweep(object(), [_result(verdict="fail_superiority")],
                  _record=lambda **kw: written.append(kw))
    assert written[0]["outcome"] == "FAIL"
    assert written[0]["stage"] == "live_gate"


def test_an_unregistered_trial_is_INSUFFICIENT_not_FAIL():
    """"The checker never ran" must never be recorded as "the challenger lost"."""
    written = []
    archive_sweep(object(), [_result(verdict="insufficient_no_pre_registration")],
                  _record=lambda **kw: written.append(kw))
    assert written[0]["outcome"] == "INSUFFICIENT"


def test_a_raised_gate_is_INSUFFICIENT():
    written = []
    archive_sweep(object(), [_result(verdict=None)],
                  _record=lambda **kw: written.append(kw))
    assert written[0]["outcome"] == "INSUFFICIENT"


def test_archive_is_fail_soft():
    def boom(**kw):
        raise RuntimeError("db down")

    assert archive_sweep(object(), [_result()], _record=boom) == 0
```

- [ ] **Step 2: Run to verify it fails**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/autopilot/test_gate_sweep_archive.py -q`
Expected: `ImportError: cannot import name 'archive_sweep'`

- [ ] **Step 3: Implement**

Append to `gate_sweep.py`:

```python
def archive_sweep(db: Any, results: list[GateResult], *, _record: Any = None) -> int:
    """Archive each live-gate verdict. Returns the number of rows written.

    ``sweep()`` stays read-only by construction — this is a SEPARATE function so
    that property is preserved and still asserted by its own test. Until now the
    sweep's verdicts survived only as source comments, which is why this module
    had zero production callers despite existing to record rejections.

    A raised or unregistered gate records ``INSUFFICIENT``, never ``FAIL``:
    "the checker never ran" must never be archived as "the challenger lost".
    """
    if _record is None:
        from sibyl.research.verdicts import record_verdict as _record  # noqa: N806

    written = 0
    for result in results:
        verdict = getattr(result, "verdict", None)
        if verdict is None or str(verdict).startswith("insufficient"):
            outcome = "INSUFFICIENT"
        elif getattr(result, "actionable", False):
            outcome = "PASS"
        else:
            outcome = "FAIL"
        try:
            _record(
                db,
                subject_kind="model",
                subject_id=str(getattr(result, "model_id", "")),
                subject_version=getattr(result, "model_version", None),
                domain=str(getattr(result, "domain", "")),
                definition={"model_id": getattr(result, "model_id", None)},
                outcome=outcome,
                stage="live_gate",
                reason_code=str(verdict or "gate_raised"),
                reason_detail={"reason": getattr(result, "reason", None)},
                idempotency_key="|".join(
                    [
                        "live_gate",
                        str(getattr(result, "domain", "")),
                        str(getattr(result, "model_id", "")),
                        str(getattr(result, "model_version", "")),
                        str(verdict or "gate_raised"),
                    ]
                ),
                source="gate_sweep",
                written_by="auto:gate_sweep",
                write_trigger="gate_sweep.py:archive_sweep",
            )
            written += 1
        except Exception:  # noqa: BLE001 — archive failures never break a sweep
            logger.debug("verdict archive: gate sweep row failed", exc_info=True)
    return written
```

- [ ] **Step 4: Run tests**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/autopilot/ -q`
Expected: all pass — including the pre-existing `test_gate_sweep.py` assertion that `sweep()` never writes.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-writers add -A
git -C /Users/dro/rice/sibyl-verdict-writers commit -m "feat(autopilot): archive live-gate verdicts (gate_sweep had zero writers)"
```

---

### Task 4: Full gate and PR

- [ ] **Step 1: Confirm containment still holds**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_verdicts_containment.py -q`
Expected: PASS. Phase 2 touches `autopilot/gate_sweep.py`, which is adjacent to gate code — this test proves the archive still has not reached a promotion gate or the DSR path.

- [ ] **Step 2: Run the complete local CI mirror**

Run: `cd /Users/dro/rice/sibyl-verdict-writers && unset VIRTUAL_ENV && just pre-push`
Expected: EXIT=0. Run the WHOLE gate.

- [ ] **Step 3: Push and open a draft PR**

```bash
git -C /Users/dro/rice/sibyl-verdict-writers push --no-verify \
  "https://x-access-token:$(gh auth token)@github.com/sibyl-o/sibyl.git" \
  HEAD:claude/verdict-writers-2026-08-27
gh pr create --draft --head claude/verdict-writers-2026-08-27 \
  --title "feat(research): research_verdicts Phase 2 — writers" \
  --body-file <a body file written with the Write tool>
```

- [ ] **Step 4: Panel-review the diff that will merge, then report**

Review the full diff with the expert panel (all seven legs) before marking ready.

---

## Self-Review

**Spec coverage.** §7's five sites: the 10 `promoted=False` reasons and the promotion path → Task 1 (one seam covers both); `deactivate_challenger` → Task 2; `gate_sweep` → Task 3. **Model revocation is NOT covered** — the MLB revocation was an operator action with no single code path to hook, so it belongs with the Phase 3 backfill rather than as a writer. Stated here so it is not silently dropped.

**Not in Phase 2:** the DB-role containment of spec §6.1 — creating roles and revoking `SELECT` is a gmk operator task, not a code change, and it needs the roles to exist before a migration can grant against them.

**Placeholder scan:** none; every step carries runnable code or an exact command.

**Type consistency:** `_record_verdicts(decisions, leaderboard, *, _db, _stage, _outcome)` is defined in Task 1 and extended in Task 2 with both new params defaulted, so Task 1's call site stays valid. `archive_sweep`'s `_record` seam matches `record_verdict`'s keyword-only signature from Phase 1.
