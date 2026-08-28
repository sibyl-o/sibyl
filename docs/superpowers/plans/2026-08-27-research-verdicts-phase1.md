# research_verdicts Phase 1 (Spine) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the persistence spine for a regime-keyed archive of terminal research verdicts — migration, ledger module, and the `macro_v1` regime label — with no writers and no readers wired.

**Architecture:** An append-only PostgreSQL table (`research_verdicts`) whose append-only property is enforced by a database trigger, not convention. Rows carry a content-hash `subject_fingerprint` so a renamed hypothesis cannot detach from its history, and a fail-closed `regime_label` that is NULL whenever it is unmeasurable or inapplicable rather than defaulting to a bucket. The regime label is a pure function of exogenous FRED macro series read at `decision_date − 1 business day`.

**Tech Stack:** Python 3.13, PostgreSQL (psycopg2 via `sibyl.db`), Alembic, pandas, pytest.

**Spec:** `docs/superpowers/specs/2026-08-27-research-verdicts-design.md`

## Global Constraints

- **Worktree:** `/Users/dro/rice/sibyl-verdict-ledger`. Run `git` as `git -C /Users/dro/rice/sibyl-verdict-ledger …`. Never work in `/Users/dro/rice/sibyl` (primary is git-read-only).
- **Venv:** `.venv/bin/python`, `.venv/bin/pytest` inside the worktree. Prefix with `unset VIRTUAL_ENV` if a parent venv leaks.
- **Alembic head is `062`.** The new revision is `063`, `down_revision = "062"`.
- **No `sed -i`** — a repo hook blocks it. Use Write/Edit.
- **Money and counts are integers.** No floats on any money path.
- **`regime_label` NULL means unmeasurable. It is NEVER defaulted to a bucket.** This is the single most important invariant in Phase 1; `alpha_event_ledger.regime_id` has 1,113,233 rows of the literal `1` because a missing signal silently became "neutral".
- **Phase 1 wires no writers and no readers.** Do not modify `tournament.py`, `gate_sweep.py`, `synthesis_panel.py`, or any gate.
- **FRED units, verified 2026-08-27:** `VIXCLS` is index points; `BAMLH0A0HYM2` is **PERCENT**, not basis points; `T10Y2Y` is percent.
- Commit after every task. Run `just pre-push` before the final push.

---

### Task 1: The `macro_v1` regime label

Pure function, no database. Everything it needs is passed in.

**Files:**
- Create: `src/sibyl/research/regime_label.py`
- Test: `tests/unit/research/test_regime_label.py`

**Interfaces:**
- Consumes: `sibyl.domains.shared.macro_provider.MacroDataProvider.latest_value(macro, series_id, as_of) -> float | None` (filters `timestamp <= as_of`, returns the last value at or before).
- Produces:
  - `MACRO_V1_TAXONOMY: str = "macro_v1"`
  - `APPLICABLE_DOMAINS: frozenset[str]`
  - `@dataclass(frozen=True) RegimeVerdict` with fields `label: str | None`, `reason: str`, `asof: date | None`, `inputs: dict[str, float]`, `inputs_hash: str | None`, `taxonomy: str`
  - `compute_macro_v1(macro: dict[str, pd.DataFrame] | None, *, decision_date: date, domain: str, staleness_days: int = 7) -> RegimeVerdict`

- [ ] **Step 1: Write the failing tests**

```python
"""tests/unit/research/test_regime_label.py — macro_v1 fail-closed regime label."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from sibyl.research.regime_label import (
    MACRO_V1_TAXONOMY,
    compute_macro_v1,
)


def _series(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime([p[0] for p in pairs], utc=True),
            "value": [p[1] for p in pairs],
        }
    )


def _macro(vix: float, oas: float, t10y2y: float = 0.5, day: str = "2026-08-24") -> dict:
    return {
        "VIXCLS": _series([(day, vix)]),
        "BAMLH0A0HYM2": _series([(day, oas)]),
        "T10Y2Y": _series([(day, t10y2y)]),
    }


def test_calm_inputs_label_risk_on():
    v = compute_macro_v1(_macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "risk_on"
    assert v.taxonomy == MACRO_V1_TAXONOMY
    assert v.reason == "ok"


def test_stressed_inputs_label_risk_off():
    v = compute_macro_v1(_macro(vix=30.0, oas=5.5), decision_date=date(2026, 8, 25), domain="crypto")
    assert v.label == "risk_off"


def test_disagreeing_inputs_label_neutral():
    # VIX calm, credit stressed -> the two axes disagree -> neutral, not a coin flip.
    v = compute_macro_v1(_macro(vix=13.0, oas=5.5), decision_date=date(2026, 8, 25), domain="equities")
    assert v.label == "neutral"


@pytest.mark.parametrize("domain", ["nhl", "mlb", "nfl", "weather"])
def test_non_financial_domains_are_not_applicable(domain):
    """A hockey model did not fail BECAUSE credit spreads widened."""
    v = compute_macro_v1(_macro(vix=30.0, oas=5.5), decision_date=date(2026, 8, 25), domain=domain)
    assert v.label is None
    assert v.reason == "regime_not_applicable"
    assert v.asof is None  # paired with label per the CHECK constraint


def test_missing_series_fails_closed_to_null():
    v = compute_macro_v1({}, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label is None
    assert v.reason == "regime_inputs_missing"


def test_none_macro_fails_closed_to_null():
    v = compute_macro_v1(None, decision_date=date(2026, 8, 25), domain="equities")
    assert v.label is None
    assert v.reason == "regime_inputs_missing"


def test_stale_series_fails_closed_to_null():
    # Last observation is 2026-01-05; the decision is in August. Stale.
    v = compute_macro_v1(
        _macro(vix=13.0, oas=3.0, day="2026-01-05"),
        decision_date=date(2026, 8, 25),
        domain="equities",
    )
    assert v.label is None
    assert v.reason == "regime_inputs_stale"


def test_hysteresis_band_yields_null_not_a_flip():
    # VIX exactly on the calm cut (16.0) is inside the +/-5% band.
    v = compute_macro_v1(_macro(vix=16.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities")
    assert v.label is None
    assert v.reason == "regime_boundary"


def test_reads_one_business_day_before_the_decision():
    """VIXCLS for day D is stamped D 00:00 but is D's CLOSE, published ~21:15 UTC.
    Reading as_of=D would leak up to ~21 hours of lookahead."""
    macro = {
        "VIXCLS": _series([("2026-08-24", 13.0), ("2026-08-25", 40.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0), ("2026-08-25", 9.0)]),
        "T10Y2Y": _series([("2026-08-24", 0.5), ("2026-08-25", 0.5)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    # Must see the 24th's calm values, NOT the 25th's panic values.
    assert v.label == "risk_on"
    assert v.asof == date(2026, 8, 24)


def test_asof_skips_the_weekend():
    # 2026-08-24 is a Monday; one business day back is Friday 2026-08-21.
    macro = {
        "VIXCLS": _series([("2026-08-21", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-21", 3.0)]),
        "T10Y2Y": _series([("2026-08-21", 0.5)]),
    }
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 24), domain="equities")
    assert v.asof == date(2026, 8, 21)


def test_point_in_time_appending_later_data_does_not_change_an_earlier_label():
    base = {
        "VIXCLS": _series([("2026-08-24", 13.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0)]),
        "T10Y2Y": _series([("2026-08-24", 0.5)]),
    }
    before = compute_macro_v1(base, decision_date=date(2026, 8, 25), domain="equities")
    later = {
        "VIXCLS": _series([("2026-08-24", 13.0), ("2026-09-30", 55.0)]),
        "BAMLH0A0HYM2": _series([("2026-08-24", 3.0), ("2026-09-30", 9.9)]),
        "T10Y2Y": _series([("2026-08-24", 0.5), ("2026-09-30", -0.9)]),
    }
    after = compute_macro_v1(later, decision_date=date(2026, 8, 25), domain="equities")
    assert before.label == after.label
    assert before.inputs_hash == after.inputs_hash


def test_inputs_hash_is_stable_and_changes_with_inputs():
    a = compute_macro_v1(_macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities")
    b = compute_macro_v1(_macro(vix=13.0, oas=3.0), decision_date=date(2026, 8, 25), domain="equities")
    c = compute_macro_v1(_macro(vix=13.5, oas=3.0), decision_date=date(2026, 8, 25), domain="equities")
    assert a.inputs_hash == b.inputs_hash
    assert a.inputs_hash != c.inputs_hash


def test_label_and_asof_are_always_paired():
    """The DB CHECK is (label IS NULL) = (asof IS NULL); the producer must honour it."""
    cases = [
        compute_macro_v1(None, decision_date=date(2026, 8, 25), domain="equities"),
        compute_macro_v1(_macro(13.0, 3.0), decision_date=date(2026, 8, 25), domain="nhl"),
        compute_macro_v1(_macro(13.0, 3.0), decision_date=date(2026, 8, 25), domain="equities"),
        compute_macro_v1(_macro(16.0, 3.0), decision_date=date(2026, 8, 25), domain="equities"),
    ]
    for v in cases:
        assert (v.label is None) == (v.asof is None)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_regime_label.py -q`
Expected: collection error — `ModuleNotFoundError: No module named 'sibyl.research.regime_label'`

- [ ] **Step 3: Write the implementation**

```python
"""macro_v1 — an exogenous, point-in-time, fail-closed market-regime label.

Exists to key research verdicts by the conditions they were decided under, so a
failure in one regime does not silently retire an idea that only fails there.

Three properties are load-bearing:

* **Exogenous.** Computed from FRED macro observables, never from the series
  under test. The in-repo alternatives (``hmm_regime``, ``VolPercentileRegime``)
  are fit on the series they classify, which makes them useless as a
  conditioning variable for a model trained on those same series.
* **Point-in-time.** ``VIXCLS`` for day D is stamped ``D 00:00`` but is D's
  CLOSE, published ~21:15 UTC, and ``MacroDataProvider.latest_value`` filters
  ``timestamp <= as_of`` INCLUSIVELY. Reading ``as_of = D`` therefore leaks up
  to ~21 hours. This module reads one business day earlier.
* **Fail-closed.** Unmeasurable is ``None`` with a reason, never a bucket.
  ``alpha_event_ledger.regime_id`` holds 1,113,233 rows of the literal ``1``
  because a missing signal silently became "neutral"; that is the failure this
  module refuses to repeat.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sibyl.domains.shared.macro_provider import MacroDataProvider

MACRO_V1_TAXONOMY = "macro_v1"

#: Domains where a macro risk regime is a meaningful conditioning variable.
#: Sports and weather outcomes are not driven by credit spreads; labelling them
#: would manufacture a correlation the reader would then act on. See spec §5.
APPLICABLE_DOMAINS = frozenset({"equities", "crypto", "futures", "economics"})

#: Series consumed. T10Y2Y is RECORDED for later analysis but does not gate.
_VIX = "VIXCLS"
_OAS = "BAMLH0A0HYM2"
_CURVE = "T10Y2Y"

# UNITS, verified against the stored parquet on 2026-08-27 (2020-01-02 onward):
#   VIXCLS       index points; observed 11.86-82.69, p10/p50/p90 13.74/18.92/29.58
#   BAMLH0A0HYM2 PERCENT (NOT basis points); observed 2.59-10.87, p50 3.54
# An earlier draft used 350/500 "bps"; against percent units that cut is never
# reached and every day would label risk_on. test_label_emits_all_three_buckets
# in the integration suite is the guard against re-introducing that.
MACRO_V1_VIX_CALM = 16.0
MACRO_V1_VIX_STRESS = 26.0
MACRO_V1_OAS_CALM = 3.25
MACRO_V1_OAS_STRESS = 4.75

#: Fractional band around every cut point that resolves to NULL rather than
#: flipping. Without it the same idea lands in different cells on adjacent days
#: purely from cut-point flicker, which is a partition-shopping surface.
MACRO_V1_HYSTERESIS = 0.05


@dataclass(frozen=True)
class RegimeVerdict:
    """The label plus everything needed to audit or re-derive it.

    ``label is None`` and ``asof is None`` are always set together, matching the
    ``research_verdicts_regime_pair_ck`` CHECK constraint.
    """

    label: str | None
    reason: str
    asof: date | None
    inputs: dict[str, float] = field(default_factory=dict)
    inputs_hash: str | None = None
    taxonomy: str = MACRO_V1_TAXONOMY


def _unmeasurable(reason: str) -> RegimeVerdict:
    return RegimeVerdict(label=None, reason=reason, asof=None)


def _prev_business_day(d: date) -> date:
    """One business day before *d* (weekends only; holidays are not modelled).

    Holidays are deliberately out of scope: landing on a market holiday yields
    the previous available observation via ``latest_value``'s ``<=`` filter,
    which is correct behaviour, not a gap.
    """
    step = d - timedelta(days=1)
    while step.weekday() >= 5:  # 5=Sat, 6=Sun
        step -= timedelta(days=1)
    return step


def _within_band(value: float, cut: float) -> bool:
    return abs(value - cut) <= abs(cut) * MACRO_V1_HYSTERESIS


def _axis(value: float, calm: float, stress: float) -> str | None:
    """One axis's vote, or None if it sits inside a hysteresis band."""
    if _within_band(value, calm) or _within_band(value, stress):
        return None
    if value < calm:
        return "risk_on"
    if value > stress:
        return "risk_off"
    return "neutral"


def _hash_inputs(inputs: dict[str, float], asof: date) -> str:
    payload = json.dumps(
        {"asof": asof.isoformat(), "taxonomy": MACRO_V1_TAXONOMY, "inputs": inputs},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_macro_v1(
    macro: dict[str, Any] | None,
    *,
    decision_date: date,
    domain: str,
    staleness_days: int = 7,
) -> RegimeVerdict:
    """Label the macro risk regime as of one business day before *decision_date*.

    Returns a NULL-label verdict with a reason for: an inapplicable domain,
    missing series, stale series, or an input sitting inside a hysteresis band.
    """
    if domain not in APPLICABLE_DOMAINS:
        return _unmeasurable("regime_not_applicable")

    asof = _prev_business_day(decision_date)
    asof_ts = datetime(asof.year, asof.month, asof.day, tzinfo=timezone.utc)

    values: dict[str, float] = {}
    for series in (_VIX, _OAS, _CURVE):
        v = MacroDataProvider.latest_value(macro, series, asof_ts)
        if v is None:
            return _unmeasurable("regime_inputs_missing")
        values[series] = float(v)

    # Staleness: the newest observation at or before as_of must be recent.
    for series in (_VIX, _OAS):
        df = (macro or {}).get(series)
        if df is None or len(df) == 0:
            return _unmeasurable("regime_inputs_missing")
        newest = df[df["timestamp"] <= asof_ts]
        if newest.empty:
            return _unmeasurable("regime_inputs_missing")
        last_ts = newest["timestamp"].iloc[-1]
        if (asof_ts - last_ts.to_pydatetime()).days > staleness_days:
            return _unmeasurable("regime_inputs_stale")

    vix_vote = _axis(values[_VIX], MACRO_V1_VIX_CALM, MACRO_V1_VIX_STRESS)
    oas_vote = _axis(values[_OAS], MACRO_V1_OAS_CALM, MACRO_V1_OAS_STRESS)
    if vix_vote is None or oas_vote is None:
        return _unmeasurable("regime_boundary")

    label = vix_vote if vix_vote == oas_vote else "neutral"
    return RegimeVerdict(
        label=label,
        reason="ok",
        asof=asof,
        inputs=values,
        inputs_hash=_hash_inputs(values, asof),
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_regime_label.py -q`
Expected: PASS, 12 tests.

- [ ] **Step 5: Mutation-verify the fail-closed path**

The fail-closed behaviour is the invariant this module exists for, so prove the test actually detects its loss. Temporarily change `_unmeasurable("regime_inputs_missing")` to `RegimeVerdict(label="neutral", reason="regime_inputs_missing", asof=decision_date)`, then run:

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_regime_label.py -q`
Expected: `test_missing_series_fails_closed_to_null`, `test_none_macro_fails_closed_to_null`, and `test_label_and_asof_are_always_paired` all FAIL.
Then revert the mutation and confirm the suite is green again.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-ledger add src/sibyl/research/regime_label.py tests/unit/research/test_regime_label.py
git -C /Users/dro/rice/sibyl-verdict-ledger commit -m "feat(research): macro_v1 exogenous fail-closed regime label"
```

---

### Task 2: Migration 063 — the table, its constraints, and the append-only trigger

**Files:**
- Create: `migrations/versions/063_research_verdicts.py`
- Test: `tests/integration/research/test_research_verdicts_schema.py`

**Interfaces:**
- Consumes: alembic head `062` (`062_paper_ledger_reseed_quarantine`).
- Produces: table `research_verdicts` and trigger function `research_verdicts_append_only()`.

These are **integration** tests on purpose. A `_FakeDb` cannot execute a CHECK constraint or fire a trigger, so unit-testing them would assert only that a string was passed. This repo has already been bitten by a fake that did not model the API (19 green tests missed a two-ID bug the first live call found).

- [ ] **Step 1: Write the failing test**

```python
"""tests/integration/research/test_research_verdicts_schema.py — DB-enforced invariants."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.integration


def _insert(db, **over):
    row = {
        "subject_kind": "challenger",
        "subject_id": "cand_a",
        "subject_fingerprint": "f" * 64,
        "domain": "equities",
        "outcome": "FAIL",
        "stage": "auto_promote",
        "reason_code": "dsr_below_floor",
        "idempotency_key": str(uuid.uuid4()),
        "source": "test",
        "written_by": "pytest",
        "write_trigger": "test_research_verdicts_schema",
    }
    row.update(over)
    cols = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    return db.execute_returning(
        f"INSERT INTO research_verdicts ({cols}) VALUES ({marks}) RETURNING verdict_id",
        tuple(row.values()),
    )


def test_insert_succeeds(db):
    assert _insert(db) is not None


def test_update_raises(db):
    vid = _insert(db)[0]
    with pytest.raises(Exception, match="append-only"):
        db.execute_returning(
            "UPDATE research_verdicts SET reason_code = %s WHERE verdict_id = %s",
            ("tampered", vid),
        )


def test_delete_raises(db):
    vid = _insert(db)[0]
    with pytest.raises(Exception, match="append-only"):
        db.execute_returning("DELETE FROM research_verdicts WHERE verdict_id = %s", (vid,))


def test_bad_outcome_rejected(db):
    with pytest.raises(Exception):
        _insert(db, outcome="MAYBE")


def test_regime_label_without_asof_rejected(db):
    """A label with no as-of date is unrepresentable."""
    with pytest.raises(Exception):
        _insert(db, regime_label="risk_on", regime_asof=None)


def test_regime_asof_must_precede_decision(db):
    """The label is read D-1 business day; equality would re-admit ~21h of lookahead."""
    with pytest.raises(Exception):
        db.execute_returning(
            "INSERT INTO research_verdicts "
            "(subject_kind, subject_id, subject_fingerprint, domain, outcome, stage, "
            " reason_code, idempotency_key, source, written_by, write_trigger, "
            " regime_label, regime_asof, decided_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING verdict_id",
            (
                "challenger", "c", "f" * 64, "equities", "FAIL", "auto_promote",
                "r", str(uuid.uuid4()), "test", "pytest", "t",
                "risk_on", "2026-08-25", "2026-08-25T12:00:00+00:00",
            ),
        )


def test_duplicate_idempotency_key_rejected(db):
    key = str(uuid.uuid4())
    assert _insert(db, idempotency_key=key) is not None
    with pytest.raises(Exception):
        _insert(db, idempotency_key=key)
```

- [ ] **Step 2: Run to verify it fails**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/integration/research/test_research_verdicts_schema.py -o "addopts=" -q`
Expected: FAIL — `relation "research_verdicts" does not exist`. (If it SKIPs, the test DB is unreachable; start it with `docker compose up -d db` from the repo root and re-run. A skip is not a pass.)

- [ ] **Step 3: Write the migration**

```python
"""research_verdicts — append-only terminal-decision archive (Phase 1 spine).

Revision ID: 063
Revises: 062
Create Date: 2026-08-27

The archive half of a compounding research loop. ``promotion_trial_registry``
(044) deliberately has no verdict column — the Layer-1 verdict is computed on
read so it reflects live-settled evidence as of now. That is correct for a
CURRENT-RELEVANCE model and it is why nothing accumulates: there is no insertion
target for a negative conclusion. This table is the separate, permanent archive.
It does not replace the on-read verdict; writers snapshot it at terminal moments.

Three properties are enforced here rather than by convention:

* **Append-only, by trigger.** ``strategy_trials`` holds its monotonicity by
  convention plus a quarantine prefix; this table holds it in the database.
  Correcting a row is a NEW row with ``stage='correction'`` and
  ``reason_detail.corrects_verdict_id``.
* **regime_label and regime_asof are paired.** A label with no as-of date is
  unrepresentable, so a NULL label can never be silently read as a bucket.
* **regime_asof strictly precedes decided_at.** The label is read one business
  day back because VIXCLS for day D is stamped D 00:00 but is D's close. An
  equality constraint here would re-admit the ~21h lookahead.

Deliberately NOT indexed on ``subject_id``: identity is ``subject_fingerprint``
(a content hash of the hypothesis definition). Re-running a failed idea under a
new name must not detach it from its history.
"""

from __future__ import annotations

from alembic import op

revision: str = "063"
down_revision: str | None = "062"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_verdicts (
            verdict_id          BIGSERIAL PRIMARY KEY,
            subject_kind        TEXT NOT NULL,
            subject_id          TEXT NOT NULL,
            subject_fingerprint TEXT NOT NULL,
            subject_version     INTEGER,
            domain              TEXT NOT NULL,
            trial_id            BIGINT REFERENCES promotion_trial_registry(trial_id),
            idempotency_key     TEXT NOT NULL,
            outcome             TEXT NOT NULL,
            stage               TEXT NOT NULL,
            reason_code         TEXT NOT NULL,
            reason_detail       JSONB,
            bar                 JSONB,
            decided_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            evidence_start      TIMESTAMPTZ,
            evidence_end        TIMESTAMPTZ,
            n_observations      INTEGER,
            regime_label        TEXT,
            regime_asof         DATE,
            regime_inputs       JSONB,
            regime_inputs_hash  TEXT,
            regime_taxonomy     TEXT,
            build_sha           TEXT,
            source              TEXT NOT NULL,
            written_by          TEXT NOT NULL,
            write_trigger       TEXT NOT NULL,

            CONSTRAINT research_verdicts_outcome_ck
                CHECK (outcome IN ('PASS','FAIL','INSUFFICIENT','ABANDONED')),
            CONSTRAINT research_verdicts_regime_pair_ck
                CHECK ((regime_label IS NULL) = (regime_asof IS NULL)),
            CONSTRAINT research_verdicts_regime_lag_ck
                CHECK (regime_asof IS NULL OR regime_asof < decided_at::date),
            CONSTRAINT research_verdicts_idem_uq
                UNIQUE (idempotency_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_subject
            ON research_verdicts (domain, subject_kind, subject_fingerprint)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_regime
            ON research_verdicts (regime_taxonomy, regime_label)
            WHERE regime_label IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_decided
            ON research_verdicts (decided_at DESC)
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION research_verdicts_append_only()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION
                'research_verdicts is append-only: % rejected. Correct a row by '
                'INSERTing a new one with stage=''correction'' and '
                'reason_detail.corrects_verdict_id.', TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER research_verdicts_no_mutate
            BEFORE UPDATE OR DELETE ON research_verdicts
            FOR EACH ROW EXECUTE FUNCTION research_verdicts_append_only()
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 063, created empty, no other object
    # depends on it. The trigger and function go with it.
    op.execute("DROP TRIGGER IF EXISTS research_verdicts_no_mutate ON research_verdicts")
    op.execute("DROP FUNCTION IF EXISTS research_verdicts_append_only()")
    op.execute("DROP TABLE IF EXISTS research_verdicts CASCADE")
```

- [ ] **Step 4: Apply the migration and run the tests**

```bash
cd /Users/dro/rice/sibyl-verdict-ledger
unset VIRTUAL_ENV && .venv/bin/alembic upgrade head
.venv/bin/pytest tests/integration/research/test_research_verdicts_schema.py -o "addopts=" -q
```
Expected: `alembic` reports `062 -> 063`; 7 tests PASS.

- [ ] **Step 5: Verify the downgrade is clean**

```bash
unset VIRTUAL_ENV && .venv/bin/alembic downgrade -1 && .venv/bin/alembic upgrade head
```
Expected: both succeed. A migration whose downgrade leaves an orphan trigger function will fail the second `upgrade` on `CREATE TRIGGER`.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-ledger add migrations/versions/063_research_verdicts.py tests/integration/research/test_research_verdicts_schema.py
git -C /Users/dro/rice/sibyl-verdict-ledger commit -m "feat(db): migration 063 research_verdicts, append-only by trigger"
```

---

### Task 3: The ledger module — fingerprint identity and the write path

**Files:**
- Create: `src/sibyl/research/verdicts.py`
- Test: `tests/unit/research/test_verdicts.py`

**Interfaces:**
- Consumes: `RegimeVerdict` and `compute_macro_v1` from Task 1; the `db` duck-type used across `sibyl.research` (`execute_returning(sql, params) -> tuple | None`, `fetch_all_dicts(sql, params) -> list[dict]`).
- Produces:
  - `subject_fingerprint(*, subject_kind: str, domain: str, definition: Mapping[str, Any]) -> str`
  - `VALID_OUTCOMES: frozenset[str]`
  - `record_verdict(db, *, subject_kind, subject_id, domain, definition, outcome, stage, reason_code, idempotency_key, source, written_by, write_trigger, regime: RegimeVerdict | None = None, subject_version=None, trial_id=None, reason_detail=None, bar=None, evidence_start=None, evidence_end=None, n_observations=None) -> int | None`

- [ ] **Step 1: Write the failing tests**

```python
"""tests/unit/research/test_verdicts.py — fingerprint identity + fail-soft write path."""
from __future__ import annotations

from datetime import date

import pytest

from sibyl.research.regime_label import RegimeVerdict
from sibyl.research.verdicts import (
    VALID_OUTCOMES,
    record_verdict,
    subject_fingerprint,
)


class _FakeDb:
    def __init__(self, *, returns=(1,), raise_on_execute=False):
        self._returns = returns
        self._raise = raise_on_execute
        self.calls: list[tuple[str, tuple]] = []

    def execute_returning(self, query, params=None):
        if self._raise:
            raise RuntimeError("db down")
        self.calls.append((query, params))
        return self._returns


DEF_A = {"parent_model_id": "equities_v7", "feature_subset": ["b", "a"], "hyperparams": {"lr": 0.1}}


def test_fingerprint_ignores_the_display_name():
    """THE test that decides whether the archive accumulates knowledge or rows.

    Re-running a failed hypothesis under a new slug must attach to the SAME
    history. Identity is what a thing IS, not what it was called.
    """
    a = subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A)
    b = subject_fingerprint(subject_kind="challenger", domain="equities", definition=dict(DEF_A))
    assert a == b


def test_fingerprint_is_order_insensitive():
    d1 = {"parent_model_id": "v7", "feature_subset": ["a", "b"], "hyperparams": {"lr": 0.1}}
    d2 = {"hyperparams": {"lr": 0.1}, "feature_subset": ["b", "a"], "parent_model_id": "v7"}
    assert subject_fingerprint(subject_kind="challenger", domain="equities", definition=d1) == \
           subject_fingerprint(subject_kind="challenger", domain="equities", definition=d2)


def test_fingerprint_changes_with_the_definition():
    d2 = dict(DEF_A, hyperparams={"lr": 0.2})
    assert subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A) != \
           subject_fingerprint(subject_kind="challenger", domain="equities", definition=d2)


def test_fingerprint_is_scoped_by_domain_and_kind():
    a = subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A)
    b = subject_fingerprint(subject_kind="challenger", domain="crypto", definition=DEF_A)
    c = subject_fingerprint(subject_kind="strategy", domain="equities", definition=DEF_A)
    assert len({a, b, c}) == 3


def test_record_verdict_inserts_and_returns_id():
    db = _FakeDb(returns=(42,))
    vid = record_verdict(
        db, subject_kind="challenger", subject_id="cand_a", domain="equities",
        definition=DEF_A, outcome="FAIL", stage="auto_promote",
        reason_code="dsr_below_floor", idempotency_key="k1", source="tournament",
        written_by="svc", write_trigger="tournament.py:auto_promote",
    )
    assert vid == 42
    sql, params = db.calls[0]
    assert "INSERT INTO research_verdicts" in sql
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in sql
    # decided_at is NEVER writer-supplied: it is the DB default. Passing it
    # would let a writer choose its own regime cell.
    assert "decided_at" not in sql


def test_record_verdict_rejects_an_unknown_outcome():
    db = _FakeDb()
    with pytest.raises(ValueError, match="outcome"):
        record_verdict(
            db, subject_kind="challenger", subject_id="c", domain="equities",
            definition=DEF_A, outcome="MAYBE", stage="auto_promote",
            reason_code="r", idempotency_key="k", source="s",
            written_by="w", write_trigger="t",
        )
    assert "MAYBE" not in VALID_OUTCOMES


def test_record_verdict_is_fail_soft():
    """An observability store must never be able to break a research cycle."""
    db = _FakeDb(raise_on_execute=True)
    assert record_verdict(
        db, subject_kind="challenger", subject_id="c", domain="equities",
        definition=DEF_A, outcome="FAIL", stage="auto_promote",
        reason_code="r", idempotency_key="k", source="s",
        written_by="w", write_trigger="t",
    ) is None


def test_null_regime_writes_null_never_a_bucket():
    db = _FakeDb()
    record_verdict(
        db, subject_kind="challenger", subject_id="c", domain="nhl",
        definition=DEF_A, outcome="FAIL", stage="auto_promote",
        reason_code="r", idempotency_key="k", source="s",
        written_by="w", write_trigger="t",
        regime=RegimeVerdict(label=None, reason="regime_not_applicable", asof=None),
    )
    _, params = db.calls[0]
    assert None in params
    assert "neutral" not in [p for p in params if isinstance(p, str)]


def test_populated_regime_is_written_with_its_asof_and_hash():
    db = _FakeDb()
    record_verdict(
        db, subject_kind="challenger", subject_id="c", domain="equities",
        definition=DEF_A, outcome="FAIL", stage="auto_promote",
        reason_code="r", idempotency_key="k", source="s",
        written_by="w", write_trigger="t",
        regime=RegimeVerdict(
            label="risk_off", reason="ok", asof=date(2026, 8, 24),
            inputs={"VIXCLS": 30.0}, inputs_hash="abc",
        ),
    )
    _, params = db.calls[0]
    assert "risk_off" in params and date(2026, 8, 24) in params and "abc" in params
```

- [ ] **Step 2: Run to verify it fails**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_verdicts.py -q`
Expected: `ModuleNotFoundError: No module named 'sibyl.research.verdicts'`

- [ ] **Step 3: Write the implementation**

```python
"""research_verdicts writer — the archive half of a compounding research loop.

Records what was CONCLUDED, when, under what conditions, and against what bar.
Distinct from the on-read verdict in ``autopilot.live_confirmation``, which
answers "what is true now" and is correct to recompute; this answers "what was
true then", which must never be recomputed.

Two invariants:

* **Identity is the fingerprint, not the name.** ``subject_id`` is free text
  minted at several writer sites; re-running a failed hypothesis under a new
  slug would otherwise detach it from its history and the archive would
  accumulate rows without accumulating knowledge.
* **Fail-soft.** This is an observability store. A ledger failure logs and
  returns None; it must never be able to break a research cycle.

Writes are gate-isolated by database role — see the spec's §6.1. The import
graph is a tripwire, not the boundary.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

from sibyl.research.regime_label import RegimeVerdict

logger = logging.getLogger(__name__)

VALID_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT", "ABANDONED"})

# decided_at is intentionally ABSENT: it is the database DEFAULT now(). A writer
# that could supply it could choose which regime cell its verdict lands in.
_INSERT = """
    INSERT INTO research_verdicts (
        subject_kind, subject_id, subject_fingerprint, subject_version, domain,
        trial_id, idempotency_key, outcome, stage, reason_code, reason_detail,
        bar, evidence_start, evidence_end, n_observations,
        regime_label, regime_asof, regime_inputs, regime_inputs_hash,
        regime_taxonomy, build_sha, source, written_by, write_trigger
    )
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING verdict_id
"""


def subject_fingerprint(
    *, subject_kind: str, domain: str, definition: Mapping[str, Any]
) -> str:
    """Content hash of what a subject IS, deliberately excluding what it is called.

    Order-insensitive (canonical JSON with sorted keys, and sequence values are
    sorted) so an equivalent definition always hashes the same.
    """
    normalised: dict[str, Any] = {}
    for key, value in definition.items():
        if isinstance(value, (list, tuple, set)):
            normalised[key] = sorted(str(v) for v in value)
        elif isinstance(value, Mapping):
            normalised[key] = {str(k): value[k] for k in sorted(value)}
        else:
            normalised[key] = value
    payload = json.dumps(
        {"kind": subject_kind, "domain": domain, "definition": normalised},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_verdict(
    db: Any,
    *,
    subject_kind: str,
    subject_id: str,
    domain: str,
    definition: Mapping[str, Any],
    outcome: str,
    stage: str,
    reason_code: str,
    idempotency_key: str,
    source: str,
    written_by: str,
    write_trigger: str,
    regime: RegimeVerdict | None = None,
    subject_version: int | None = None,
    trial_id: int | None = None,
    reason_detail: Mapping[str, Any] | None = None,
    bar: Mapping[str, Any] | None = None,
    evidence_start: Any = None,
    evidence_end: Any = None,
    n_observations: int | None = None,
) -> int | None:
    """Append one terminal verdict. Returns the id, or None on conflict/failure.

    Raises ValueError for an invalid ``outcome`` — that is a programming error at
    the call site, not a runtime condition, and must not be swallowed.
    """
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid outcome {outcome!r}; expected one of {sorted(VALID_OUTCOMES)}")

    from sibyl.build import build_sha_pinned

    fingerprint = subject_fingerprint(
        subject_kind=subject_kind, domain=domain, definition=definition
    )
    params = (
        subject_kind,
        subject_id,
        fingerprint,
        subject_version,
        domain,
        trial_id,
        idempotency_key,
        outcome,
        stage,
        reason_code,
        json.dumps(dict(reason_detail)) if reason_detail else None,
        json.dumps(dict(bar)) if bar else None,
        evidence_start,
        evidence_end,
        n_observations,
        regime.label if regime else None,
        regime.asof if regime else None,
        json.dumps(regime.inputs) if regime and regime.inputs else None,
        regime.inputs_hash if regime else None,
        regime.taxonomy if regime and regime.label else None,
        build_sha_pinned(),
        source,
        written_by,
        write_trigger,
    )
    try:
        row = db.execute_returning(_INSERT, params)
    except Exception:  # noqa: BLE001 — fail-soft by design; never break a cycle
        logger.warning(
            "research_verdicts: write failed for %s/%s (%s)",
            domain,
            subject_id,
            stage,
            exc_info=True,
        )
        return None
    return int(row[0]) if row else None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_verdicts.py -q`
Expected: PASS, 9 tests.

- [ ] **Step 5: Mutation-verify the fingerprint invariant**

Temporarily add `subject_id` into the hashed payload in `subject_fingerprint` (e.g. include `"name": subject_id` by threading it in). `test_fingerprint_ignores_the_display_name` must FAIL. Revert and confirm green.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-ledger add src/sibyl/research/verdicts.py tests/unit/research/test_verdicts.py
git -C /Users/dro/rice/sibyl-verdict-ledger commit -m "feat(research): research_verdicts writer with fingerprint identity"
```

---

### Task 4: The units guard and the containment tripwire

Two tests that exist to catch the two failure modes most likely to slip through review silently.

**Files:**
- Create: `tests/integration/research/test_regime_label_real_data.py`
- Create: `tests/unit/research/test_verdicts_containment.py`

**Interfaces:**
- Consumes: `compute_macro_v1` (Task 1), `sibyl.research.verdicts` (Task 3).
- Produces: nothing importable.

- [ ] **Step 1: Write the units guard**

```python
"""tests/integration/research/test_regime_label_real_data.py — the units guard.

A taxonomy that can only ever emit ONE label is the classic units bug (an
earlier draft used 350/500 "bps" against a series stored in PERCENT, which would
have labelled every day in history risk_on). This test runs the real label over
the real stored series and asserts all three buckets actually occur.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from sibyl.domains.shared.macro_provider import MacroDataProvider
from sibyl.research.regime_label import compute_macro_v1

pytestmark = pytest.mark.integration

MACRO_DIR = Path("/Users/dro/rice/sibyl/data/crypto")


@pytest.fixture(scope="module")
def macro():
    if not (MACRO_DIR / "macro_VIXCLS.parquet").exists():
        pytest.skip(f"macro parquet not present at {MACRO_DIR}")
    return MacroDataProvider(data_dir=MACRO_DIR).load()


def test_label_emits_all_three_buckets_over_history(macro):
    labels = set()
    day = date(2020, 6, 1)
    end = date(2026, 3, 1)  # inside the mac checkout's coverage
    while day < end:
        v = compute_macro_v1(macro, decision_date=day, domain="equities", staleness_days=7)
        if v.label:
            labels.add(v.label)
        day += timedelta(days=7)
    assert labels == {"risk_on", "neutral", "risk_off"}, (
        f"macro_v1 emitted only {sorted(labels)} across 2020-2026 — suspect a units "
        f"error in the cut points (BAMLH0A0HYM2 is PERCENT, not basis points)"
    )


def test_stale_data_beyond_coverage_fails_closed(macro):
    """The mac checkout's parquet ends 2026-03-05; a decision well past it must NULL."""
    v = compute_macro_v1(macro, decision_date=date(2026, 8, 25), domain="equities")
    if v.label is not None:
        pytest.skip("macro parquet is fresh here (prod box); staleness path not exercised")
    assert v.reason == "regime_inputs_stale"
```

- [ ] **Step 2: Write the containment tripwire**

```python
"""tests/unit/research/test_verdicts_containment.py — a TRIPWIRE, not a boundary.

Real containment is at the database: research_verdicts lives in its own schema
and the promotion-gate and DSR roles hold no SELECT on it (spec §6.1). This test
catches ACCIDENTAL Python coupling only. It cannot see raw SQL strings,
importlib, a materialised view, a portal endpoint, or an operator reading a
number off a dashboard and typing it into a manual override.

Do not read a green result here as "the store is contained".
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "src" / "sibyl"

GATE_PATHS = [
    SRC / "autopilot" / "sports_promotion.py",
    SRC / "autopilot" / "live_secondary.py",
    SRC / "autopilot" / "live_confirmation.py",
    SRC / "autopilot" / "overfitting_gate.py",
    SRC / "research" / "strategy_trials.py",
]

FORBIDDEN = ("sibyl.research.verdicts", "research_verdicts")


@pytest.mark.parametrize("path", [p for p in GATE_PATHS], ids=lambda p: p.name)
def test_gate_path_does_not_reference_the_archive(path):
    if not path.exists():
        pytest.skip(f"{path.name} not present")
    text = path.read_text()
    for needle in FORBIDDEN:
        assert needle not in text, (
            f"{path.name} references {needle!r}. The verdict archive must never "
            f"reach a promotion gate or the DSR deflator: regime-conditional "
            f"trial counts score DSR 1.000000 at n_trials=1 and disarm PBO "
            f"hard-gating entirely (overfitting_gate.py:427)."
        )


def test_verdicts_module_imports_no_gate_module():
    """The reverse direction: the archive must not pull a gate into its own graph."""
    tree = ast.parse((SRC / "research" / "verdicts.py").read_text())
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
    assert not [m for m in imported if "autopilot" in m], imported
```

- [ ] **Step 3: Run both suites**

```bash
cd /Users/dro/rice/sibyl-verdict-ledger
unset VIRTUAL_ENV
.venv/bin/pytest tests/unit/research/test_verdicts_containment.py -q
.venv/bin/pytest tests/integration/research/test_regime_label_real_data.py -o "addopts=" -q
```
Expected: both PASS. If the units guard fails with "emitted only ['risk_on']", the cut points are in the wrong units — fix the constants, not the test.

- [ ] **Step 4: Commit**

```bash
git -C /Users/dro/rice/sibyl-verdict-ledger add tests/integration/research/test_regime_label_real_data.py tests/unit/research/test_verdicts_containment.py
git -C /Users/dro/rice/sibyl-verdict-ledger commit -m "test(research): macro_v1 units guard + gate-isolation tripwire"
```

---

### Task 5: Full gate and PR

- [ ] **Step 1: Run the complete local CI mirror**

Run: `cd /Users/dro/rice/sibyl-verdict-ledger && unset VIRTUAL_ENV && just pre-push`
Expected: green. Run the WHOLE gate, not a subset — a worktree venv missing `--extra db`/`--extra dashboard` skips gates silently, so confirm the venv was seeded with them.

- [ ] **Step 2: Confirm the new tests actually ran**

Run: `unset VIRTUAL_ENV && .venv/bin/pytest tests/unit/research/test_regime_label.py tests/unit/research/test_verdicts.py tests/unit/research/test_verdicts_containment.py -q`
Expected: a non-zero count, all passing. A skip is not a pass.

- [ ] **Step 3: Push and open a draft PR**

```bash
cd /Users/dro/rice/sibyl-verdict-ledger
git push origin HEAD
gh pr create --draft --title "feat(research): research_verdicts Phase 1 spine" --body-file <path to a body file written with the Write tool>
```

Write the PR body to a file first — a body containing backticks or `$` passed inline gets mangled by the shell.

- [ ] **Step 4: Panel-review the diff that will merge, then mark ready**

Review the full diff with the expert panel (all seven legs) before marking the PR ready. Review the diff as it will land, not an earlier revision.

---

## Self-Review

**Spec coverage.** §4 schema → Task 2. §4.1 append-only trigger → Task 2. §4.2.1 attack A (identity churn) → Task 3 fingerprint; attack B (hysteresis) → Task 1; attack C (decision-time shopping) → Task 2 (`decided_at` DB default) and Task 3 (`decided_at` absent from the INSERT). §5 label, applicability, lookahead, fail-closed, pinned cuts, hysteresis → Task 1; units guard → Task 4. §6.1 containment → Task 4 tripwire; the DB-role half is **Phase 2+**, because Phase 1 wires no gate and there is no role to revoke from yet — noted here so it is not lost. §11 tests → Tasks 1–4, including the two mutation verifications.

**Deliberately not in Phase 1:** writers (§7), the synthesizer reader (§8), backfill (§9.3), the RV fee gate (§10), and the canonical fee-function correction (§10.1, blocked on the membership-tier question).

**Placeholder scan:** none — every step carries runnable code or an exact command.

**Type consistency:** `RegimeVerdict` fields (`label`, `reason`, `asof`, `inputs`, `inputs_hash`, `taxonomy`) are produced in Task 1 and consumed identically in Task 3's `record_verdict`. `subject_fingerprint`'s keyword-only signature matches between its definition and both call sites. `compute_macro_v1`'s `staleness_days` default (7) is used consistently in Task 4.
