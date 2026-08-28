# research_verdicts Phase 3 (Reader + Backfill) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans.

**Goal:** Make the archive *feed* the loop. Phases 1–2 fill `research_verdicts`; nothing reads it. This wires the weekly synthesizer to see what has already been tried and failed, and backfills the failure corpus that currently exists only as prose.

**Architecture:** A read function beside the writer; a prompt block beside the existing anti-list block; a fail-soft gatherer in the weekly script that mirrors `_gather_recent_synthesis_titles`. Injected evidence is advisory prompt context, never a hard filter.

**Tech Stack:** Python 3.13, PostgreSQL, pytest.

**Spec:** `docs/superpowers/specs/2026-08-27-research-verdicts-design.md` §8, §9.3
**Phase 1:** `05492956` (#1992) · **Phase 2:** `51aa49c6` (#1993)

## Global Constraints

- **Worktree:** `/Users/dro/rice/sibyl-verdict-reader`; `git -C <path>`; `unset VIRTUAL_ENV`; `.venv/bin/pytest`.
- **No `sed -i`** (repo hook blocks it).
- **`--panel 0` byte-identity must survive.** `_build_synthesis_prompt` stays legacy-pure; the new block is added only in `build_lens_prompt`, and its parameter DEFAULTS to empty so every existing caller and test is unchanged.
- **Advisory, never a filter.** A regime-conditional failure discourages a re-proposal; it must not forbid one. No code path may drop a candidate because of an archived verdict.
- **Fail-soft.** An unreachable or empty archive must leave the synthesizer working exactly as today.
- **The reader must REPORT what it dropped.** Regime is populated only for financial domains, so a regime-filtered read covers a subset. Silently filtering is the failure mode; the count is surfaced.
- **This path is the one that is NOT contained** (spec §6.1.1): the archive changes *what gets proposed*, hence the tested population. Proposals derived from it carry `proposal_origin` and `source_verdict_ids`, and still pre-register.

---

### Task 1: The reader

**Files:** modify `src/sibyl/research/verdicts.py`; test `tests/unit/research/test_verdicts_reader.py`

**Produces:**
- `@dataclass(frozen=True) FailureSummary` — `subject_fingerprint, subject_id, domain, outcome, reason_code, stage, regime_label, n_seen, last_decided_at`
- `recent_failures(db, *, domain=None, days=180, limit=40) -> tuple[list[FailureSummary], dict[str, int]]` — returns the summaries **and** a stats dict (`{"rows": n, "no_regime": n, "distinct_subjects": n}`).

- [ ] **Step 1: Failing test**

```python
"""tests/unit/research/test_verdicts_reader.py — the archive's read side."""
from __future__ import annotations

import pytest

from sibyl.research.verdicts import FailureSummary, recent_failures


class _Db:
    def __init__(self, rows): self._rows = rows; self.queries = []
    def fetch_all_dicts(self, query, params=None):
        self.queries.append((query, params)); return self._rows


def _row(**over):
    r = {
        "subject_fingerprint": "f" * 64, "subject_id": "cand_a", "domain": "equities",
        "outcome": "FAIL", "reason_code": "dsr_below_floor", "stage": "auto_promote",
        "regime_label": "risk_off", "n_seen": 2, "last_decided_at": "2026-08-01T00:00:00+00:00",
    }
    r.update(over); return r


def test_returns_summaries():
    out, stats = recent_failures(_Db([_row()]))
    assert len(out) == 1 and isinstance(out[0], FailureSummary)
    assert out[0].reason_code == "dsr_below_floor"
    assert stats["rows"] == 1


def test_only_failures_are_queried():
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "FAIL" in sql and "ABANDONED" in sql
    assert "PASS" not in sql


def test_groups_on_fingerprint_not_name():
    """Identity is the definition hash — a rename must not look like a new idea."""
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "GROUP BY" in sql and "subject_fingerprint" in sql


def test_reports_how_many_rows_lack_a_regime():
    """Regime is populated only for financial domains; silently filtering is the bug."""
    _, stats = recent_failures(_Db([_row(), _row(regime_label=None)]))
    assert stats["no_regime"] == 1
    assert stats["rows"] == 2


def test_null_regime_rows_are_still_returned():
    out, _ = recent_failures(_Db([_row(regime_label=None)]))
    assert len(out) == 1 and out[0].regime_label is None


def test_domain_filter_is_parameterised_not_interpolated():
    db = _Db([])
    recent_failures(db, domain="crypto")
    sql, params = db.queries[0]
    assert "crypto" not in sql
    assert "crypto" in (params or ())


def test_is_fail_soft():
    class Boom:
        def fetch_all_dicts(self, *a, **k): raise RuntimeError("db down")
    out, stats = recent_failures(Boom())
    assert out == [] and stats["rows"] == 0
```

- [ ] **Step 2: Verify it fails** — `ImportError: cannot import name 'FailureSummary'`

- [ ] **Step 3: Implement** (append to `verdicts.py`)

```python
@dataclass(frozen=True)
class FailureSummary:
    """One idea that was tried and did not clear its bar.

    Keyed on ``subject_fingerprint``: identity is the hypothesis DEFINITION, so a
    failed idea re-proposed under a new name still matches its own history.
    """

    subject_fingerprint: str
    subject_id: str
    domain: str
    outcome: str
    reason_code: str
    stage: str
    regime_label: str | None
    n_seen: int
    last_decided_at: Any


_SELECT_FAILURES = """
    SELECT subject_fingerprint,
           MAX(subject_id)      AS subject_id,
           MAX(domain)          AS domain,
           MAX(outcome)         AS outcome,
           MAX(reason_code)     AS reason_code,
           MAX(stage)           AS stage,
           MAX(regime_label)    AS regime_label,
           COUNT(*)             AS n_seen,
           MAX(decided_at)      AS last_decided_at
    FROM research_verdicts
    WHERE outcome IN ('FAIL', 'ABANDONED')
      AND decided_at >= now() - make_interval(days => %s)
      AND (%s IS NULL OR domain = %s)
    GROUP BY subject_fingerprint
    ORDER BY MAX(decided_at) DESC
    LIMIT %s
"""


def recent_failures(
    db: Any, *, domain: str | None = None, days: int = 180, limit: int = 40
) -> tuple[list[FailureSummary], dict[str, int]]:
    """Ideas already tried and failed, newest first, grouped by DEFINITION.

    Returns ``(summaries, stats)``. ``stats`` carries ``no_regime`` — the count
    of rows with no regime label — because regime is populated only for the
    financial domains, so a reader that quietly dropped them would understate
    the corpus while looking complete. Reporting the gap is the point.

    Fail-soft: an unreachable archive yields ``([], {...:0})`` so the caller
    proceeds exactly as it did before this existed.
    """
    try:
        rows = db.fetch_all_dicts(_SELECT_FAILURES, (days, domain, domain, limit))
    except Exception:  # noqa: BLE001 — the reader must never break a research cycle
        logger.warning("research_verdicts: failure read failed", exc_info=True)
        return [], {"rows": 0, "no_regime": 0, "distinct_subjects": 0}

    out = [
        FailureSummary(
            subject_fingerprint=str(r.get("subject_fingerprint") or ""),
            subject_id=str(r.get("subject_id") or ""),
            domain=str(r.get("domain") or ""),
            outcome=str(r.get("outcome") or ""),
            reason_code=str(r.get("reason_code") or ""),
            stage=str(r.get("stage") or ""),
            regime_label=r.get("regime_label"),
            n_seen=int(r.get("n_seen") or 0),
            last_decided_at=r.get("last_decided_at"),
        )
        for r in (rows or [])
    ]
    stats = {
        "rows": len(out),
        "no_regime": sum(1 for f in out if not f.regime_label),
        "distinct_subjects": len({f.subject_fingerprint for f in out}),
    }
    return out, stats
```

Add `from dataclasses import dataclass` to the imports.

- [ ] **Step 4: Tests pass** — 7 tests.
- [ ] **Step 5: Commit** — `feat(research): read side of the verdict archive`

---

### Task 2: The prompt block

**Files:** modify `src/sibyl/learning/synthesis_panel.py`; test `tests/unit/learning/test_synthesis_failed_block.py`

**Produces:** `build_failed_block(failures, stats=None) -> str`; `build_lens_prompt(..., failed: list | None = None)`.

- [ ] **Step 1: Failing test**

```python
"""tests/unit/learning/test_synthesis_failed_block.py — advisory failure evidence."""
from __future__ import annotations

from sibyl.learning.synthesis_panel import build_failed_block, build_lens_prompt
from sibyl.research.verdicts import FailureSummary


def _f(**over):
    kw = {
        "subject_fingerprint": "f" * 64, "subject_id": "cand_a", "domain": "equities",
        "outcome": "FAIL", "reason_code": "dsr_below_floor", "stage": "auto_promote",
        "regime_label": "risk_off", "n_seen": 3, "last_decided_at": "2026-08-01",
    }
    kw.update(over); return FailureSummary(**kw)


def test_empty_input_yields_empty_block():
    """No archive, no block — byte-identical to today's prompt."""
    assert build_failed_block([]) == ""


def test_block_names_the_idea_and_why_it_failed():
    block = build_failed_block([_f()])
    assert "cand_a" in block and "dsr_below_floor" in block


def test_regime_is_shown_when_known():
    assert "risk_off" in build_failed_block([_f()])


def test_absent_regime_is_stated_not_omitted():
    """"failed, regime unknown" must not read as "failed everywhere"."""
    block = build_failed_block([_f(regime_label=None)])
    assert "unknown" in block.lower()


def test_block_is_advisory_not_prohibitive():
    """A regime-conditional failure discourages; it must not forbid.

    The existing anti-list says "do not re-propose". This block must NOT, or a
    conditional failure would permanently retire an idea that only fails in one
    regime — the exact error the regime key exists to prevent.
    """
    block = build_failed_block([_f()])
    assert "do not" not in block.lower()
    assert "must not" not in block.lower()


def test_stats_gap_is_surfaced():
    block = build_failed_block([_f()], {"rows": 5, "no_regime": 4, "distinct_subjects": 5})
    assert "4" in block


def test_lens_prompt_omits_the_block_when_no_failures():
    a = build_lens_prompt("regime", "BASE", [], [])
    b = build_lens_prompt("regime", "BASE", [], [], failed=[])
    assert a == b


def test_lens_prompt_includes_the_block_when_failures_exist():
    out = build_lens_prompt("regime", "BASE", [], [], failed=[_f()])
    assert "dsr_below_floor" in out
```

- [ ] **Step 2: Verify it fails.**

- [ ] **Step 3: Implement**

```python
MAX_FAILED_BLOCK_ROWS = 25


def build_failed_block(failures: list[Any], stats: dict[str, int] | None = None) -> str:
    """Prior TRIED-AND-FAILED evidence from ``research_verdicts``; '' when none.

    Deliberately ADVISORY. The sibling ``build_anti_list_block`` says "do not
    re-propose", which is right for something already proposed this month. This
    block must not: a verdict is often regime-conditional, and forbidding a
    re-proposal on one failure would permanently retire an idea that fails only
    in one regime — the precise error the regime key exists to prevent. The
    model is told what happened and left to judge.

    Rows with no regime carry "regime unknown" rather than being dropped or left
    blank, so "failed, conditions unrecorded" cannot be read as "failed
    everywhere".
    """
    if not failures:
        return ""
    lines = []
    for f in failures[:MAX_FAILED_BLOCK_ROWS]:
        regime = f.regime_label or "regime unknown"
        seen = f" x{f.n_seen}" if f.n_seen > 1 else ""
        lines.append(f"- {f.subject_id} [{f.domain}] — {f.reason_code} ({regime}){seen}")
    body = "\n".join(lines)
    tail = ""
    if stats and stats.get("no_regime"):
        tail = (
            f"\n({stats['no_regime']} of these carry no regime label — regime is recorded "
            f"only for financial domains, so absence is not evidence of failing everywhere.)"
        )
    return (
        "ALREADY TRIED AND FAILED (from the verdict archive) — weigh this evidence; "
        "a failure under one set of conditions does not settle the idea:\n" + body + tail
    )
```

Then thread it through `build_lens_prompt` with a defaulted parameter and insert after `build_anti_list_block(anti_titles)`:

```python
def build_lens_prompt(
    lens: str,
    base_prompt: str,
    prior: list[Candidate],
    anti_titles: list[str],
    failed: list[Any] | None = None,
    failed_stats: dict[str, int] | None = None,
) -> str:
    ...
        build_anti_list_block(anti_titles),
        build_failed_block(failed or [], failed_stats),
        base_prompt,
```

- [ ] **Step 4: Tests pass.** Also run the whole `tests/unit/learning/` suite — the defaulted parameter must leave every existing prompt test unchanged.
- [ ] **Step 5: Commit.**

---

### Task 3: Wire the gatherer + provenance

**Files:** modify `scripts/weekly_lessons_synthesis.py`; test `tests/unit/scripts/test_weekly_synthesis_failed_gather.py`

- [ ] **Step 1: Failing test** — `_gather_failed_verdicts()` returns `([], {...})` when the DB is unreachable and never raises; `_write_synthesis_lesson` stamps `proposal_origin` and `source_verdict_ids` when failures informed the run.

```python
def test_gather_is_fail_soft(monkeypatch):
    import scripts.weekly_lessons_synthesis as w

    def boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(w, "_verdict_db", boom, raising=False)
    out, stats = w._gather_failed_verdicts()
    assert out == [] and stats["rows"] == 0


def test_provenance_is_stamped_when_failures_informed_the_run():
    import scripts.weekly_lessons_synthesis as w

    detail = w._provenance({"hypotheses": []}, ["abc", "def"])
    assert detail["proposal_origin"] == "verdict_archive"
    assert detail["source_verdict_ids"] == ["abc", "def"]


def test_provenance_is_absent_when_no_failures_were_seen():
    import scripts.weekly_lessons_synthesis as w

    detail = w._provenance({"hypotheses": []}, [])
    assert "proposal_origin" not in detail
```

- [ ] **Step 2–4:** implement `_gather_failed_verdicts()` mirroring `_gather_recent_synthesis_titles` exactly (best-effort, `except Exception → warning → empty`), pass the result into `build_lens_prompt`, and add `_provenance()` stamping the lesson detail. Commit.

---

### Task 4: Backfill the markdown corpus

**Files:** create `scripts/backfill_research_verdicts.py`; test `tests/unit/scripts/test_backfill_research_verdicts.py`

Operator-run, `--dry-run` default, every row stamped `source="backfill:manual"` so hand-entered rows can never masquerade as live-captured. The corpus (each with its real bar and outcome):

| subject | outcome | reason | source doc |
|---|---|---|---|
| `mlb_20260712` | FAIL | `look1_brier_ceiling_breached` | ADR-025 look-1, n=100: Δ+0.0139 vs bar +0.01 **met**, Brier 0.2592 > 0.25 ceiling **failed** |
| equities v8 levers | INSUFFICIENT | `invalidated_pre_adr028_basis` | `docs/audits/equities_v8_levers_forensic.md` — measured on the retired per-ticker-phase basis |
| equities v9 auto-promotions | INSUFFICIENT | `pre_adr028_gate_unrescored` | promoted on the IC-ratio gate; never re-scored on the corrected basis |

- [ ] Tests: `--dry-run` writes nothing; every row carries `source="backfill:manual"`; the MLB row records BOTH legs in `reason_detail` (the excess bar was met — recording only "FAIL" would misrepresent it); re-running is idempotent.
- [ ] Commit.

---

### Task 5: Gate, PR, panel review

- [ ] `just pre-push` → EXIT=0. Run the WHOLE gate.
- [ ] Confirm `tests/unit/research/test_verdicts_containment.py` still green — Phase 3 adds a *reader*, and the containment boundary is exactly what must not move.
- [ ] Push, open a draft PR with a body written to a file.
- [ ] **Panel-review the diff that will MERGE** — and after applying any fixes, review the delta those fixes introduce. Rounds 2 and 3 of Phase 2 found 7 defects in code written in response to round 1.

## Self-Review

**Spec coverage:** §8 reader → Tasks 1–3; §6.1.1 provenance → Task 3; §9.3 backfill → Task 4.
**Not included:** model revocation as a live writer (no single code path — the backfill covers the one historical case); DB-role containment (gmk operator task); an invocation path for `gate_sweep`.
**Type consistency:** `FailureSummary` is produced in Task 1 and consumed by attribute in Tasks 2–3; `recent_failures` returns a 2-tuple at every call site.
