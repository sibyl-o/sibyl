# Crypto P1b — Full-Ladder Partition Recording Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record the complete ~188-bracket crypto scalar-bracket partition (not just the ~8 traded brackets) so the recorded partition telescopes to Σp≈1, clears the ε=0.01 coherence firewall, and un-starves the crypto RPS measurement gate — without changing the live paper book, the scorer, or the settlement contract, and without fabricating any forecast the model never emitted.

**Architecture:** Crypto forecast recording moves to a **single writer**: an end-of-`_poll_cycle` fail-soft pass records all 188 brackets for **both** the production and shadow identities, each from its own warm `_ladder_cache` partition at ONE `(spot, vol, tte)` snapshot. Mid-loop `predict_full` still runs for traded contracts (it warms both memos at production's exact context) but no longer *records* for crypto. Settlement is unchanged (already position-independent). Three companion changes harden the settlement plumbing for full-ladder volume.

**Tech Stack:** Python, PostgreSQL (TimescaleDB pg16), alembic, httpx, pytest.

## Global Constraints

- **ADR-021 honest-or-empty:** never renormalize an incoherent partition; record only forecasts the model genuinely emitted at a real snapshot. Never-traded events stay unmeasured (empty), never force-computed at approximate context.
- **All 188 rows of one event's partition MUST share ONE `(spot, vol, tte)` snapshot** (single-writer end-of-cycle pass guarantees this) — a mixed-basis partition fails the Σp firewall.
- **Both identities record the identical bracket frozenset per event** — the Aug-19 gate is the paired comparator (`crypto_paired_comparison_ledger`); a composition mismatch un-pairs the event.
- **Fail-soft:** the record-only pass and any companion change must NEVER raise into / stall the production `_poll_cycle`. A failed cycle simply retries next cycle (record-once has not marked the contracts seen).
- **Forward-only:** no historical-row rewrite. Pre-cutover 8-bracket partials are written off (the fail-closed `event_has_settled_bracket` guard can't heal them in place).
- **Prices in integer cents; the firewall tolerance PARTITION_SUM_TOL=0.01 is pre-registered and MUST NOT be tuned.**
- **Crypto paper is `SIBYL_TRADE_APPROVAL_MODE=observe` ($0 live).** No live-capital consequence.
- **Verified GO (2026-07-14):** all ~188/75 brackets of a settled event are Kalshi-listed and finalize to yes/no (incl. never-traded zero-vol); exactly one YES. The resolver's 188-GET burst transiently rate-limits → retry/backoff is mandatory (Task 3).

---

### Task 1: `record_only` column migration

**Files:**
- Create: `migrations/versions/053_alpha_ledger_record_only.py` (confirm the next revision number with `ls migrations/versions/ | sort | tail -3`; 052 is the current head)
- Test: `tests/unit/scripts/test_migration_record_only.py`

**Interfaces:**
- Produces: an `alpha_event_ledger.record_only BOOLEAN NOT NULL DEFAULT FALSE` column, additive + backfilled to FALSE (mirrors 052 `quarantined`).

- [ ] **Step 1: Write the migration** (mirror `052_alpha_ledger_quarantined.py` exactly)

```python
"""alpha_event_ledger.record_only — full-ladder forecast rows (P1b) not tied to a trade.

Revision ID: 053
Revises: 052
Create Date: 2026-07-14

P1b records a ledger row for EVERY bracket of a crypto scalar-bracket partition
(up to ~188), not only the ~8 traded near-money brackets, so the recorded
partition telescopes to Σp≈1 and clears the coherence firewall. The extra
(~180/event) rows are genuine model forecasts recorded at quantity=0 (no
position). ``record_only = TRUE`` marks them so forecast-skill readers include
them (they WANT the full partition) while count / PnL / execution views exclude
them (``... WHERE NOT record_only``). Additive + default FALSE, so every existing
and future traded row is unaffected.
"""

from __future__ import annotations

from alembic import op

revision: str = "053"
down_revision: str | None = "052"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN IF NOT EXISTS record_only BOOLEAN NOT NULL DEFAULT FALSE"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS record_only")
```

- [ ] **Step 2: Write the test** (offline: assert the migration file parses + declares the column, mirroring any existing migration unit test; a full up/down needs devdb01 so gate it `@pytest.mark.integration`)

```python
import pathlib

def test_record_only_migration_declares_column():
    src = pathlib.Path("migrations/versions/053_alpha_ledger_record_only.py").read_text()
    assert 'down_revision: str | None = "052"' in src
    assert "ADD COLUMN IF NOT EXISTS record_only BOOLEAN NOT NULL DEFAULT FALSE" in src
    assert "DROP COLUMN IF EXISTS record_only" in src
```

- [ ] **Step 3: Run** `uv run pytest tests/unit/scripts/test_migration_record_only.py -o "addopts=" -q` → PASS
- [ ] **Step 4: Commit** `feat(crypto): migration 053 alpha_event_ledger.record_only (P1b)`

---

### Task 2: Thread `record_only` through `record_prediction` + the INSERT

**Files:**
- Modify: `src/sibyl/learning/alpha_event_ledger.py` (`record_prediction` signature ~520-532; `_record_prediction` INSERT columns ~619-654)
- Test: `tests/unit/learning/test_alpha_event_ledger.py`

**Interfaces:**
- Consumes: Task 1's column.
- Produces: `AlphaEventLedger.record_prediction(..., record_only: bool = False)`; the INSERT writes the `record_only` column; the natural-key `ON CONFLICT DO NOTHING` is unchanged.

- [ ] **Step 1: Write the failing test**

```python
def test_record_prediction_writes_record_only_flag(ledger, sample_crypto_signal):
    pid = ledger.record_prediction(sample_crypto_signal, record_only=True,
                                   event_ticker="KXBTC-26JUL1410",
                                   strike_type="between", floor_strike=60000.0, cap_strike=60099.99)
    row = ledger.fetch_one("SELECT record_only FROM alpha_event_ledger WHERE prediction_id=%s", (pid,))
    assert row["record_only"] is True

def test_record_prediction_defaults_record_only_false(ledger, sample_crypto_signal):
    pid = ledger.record_prediction(sample_crypto_signal, event_ticker="KXBTC-26JUL1410",
                                   strike_type="between", floor_strike=60000.0, cap_strike=60099.99)
    row = ledger.fetch_one("SELECT record_only FROM alpha_event_ledger WHERE prediction_id=%s", (pid,))
    assert row["record_only"] is False
```

- [ ] **Step 2: Run** to confirm it fails (unexpected kwarg / column not written).
- [ ] **Step 3: Implement** — add `record_only: bool = False` to `record_prediction`'s signature, thread it into the `_record_prediction` params, add `"record_only"` to the INSERT column tuple + its `%s` placeholder + the value. Follow the exact style of the sibling geometry columns (strike_type/floor_strike/cap_strike). Do NOT add it to the natural key.
- [ ] **Step 4: Run** the tests → PASS (needs devdb01 → `-o "addopts="` / integration marker per the repo's ledger test convention).
- [ ] **Step 5: Commit** `feat(crypto): record_prediction(record_only=…) threads the column (P1b)`

---

### Task 3: Settlement resolver retry/backoff + throttle

**Files:**
- Modify: `src/sibyl/domains/crypto/data/kalshi_public_results.py` (`fetch_kalshi_public_results`, `_fetch_one`)
- Test: `tests/unit/domains/crypto/test_kalshi_public_results.py`

**Interfaces:**
- Produces: `fetch_kalshi_public_results(contract_ids, *, timeout_s=10.0, max_retries=3, throttle_s=0.05)` — a transient non-200 / network error is retried with exponential backoff before yielding `None`; a small inter-request throttle avoids the 188-GET burst rate-limit. `None` is returned ONLY after retries are exhausted or the market is genuinely not-finalized. The `any(None)` gate in `_settle_crypto_brackets` is UNCHANGED (still strict — drop, never guess).

- [ ] **Step 1: Write the failing tests** (inject a fake httpx client)

```python
class _FlakyClient:
    """200-finalized only on the Nth attempt per ticker; earlier attempts 429."""
    def __init__(self, succeed_on=2):
        self.calls = {}
        self._succeed_on = succeed_on
    def get(self, url):
        self.calls[url] = self.calls.get(url, 0) + 1
        class R:
            def __init__(self, code, body): self.status_code=code; self._b=body
            def json(self): return self._b
        if self.calls[url] < self._succeed_on:
            return R(429, {})
        return R(200, {"market": {"status": "finalized", "result": "yes"}})

def test_transient_429_is_retried_then_resolves(monkeypatch):
    # a bracket that 429s once then finalizes must resolve to "yes", not None
    ... # patch httpx.Client to _FlakyClient(succeed_on=2); assert out[cid] == "yes"

def test_persistent_non_finalized_stays_none(monkeypatch):
    # status=active forever → None even with retries (never guesses)
    ... # client always returns 200 {"market": {"status":"active"}}; assert out[cid] is None

def test_throttle_between_requests_is_applied(monkeypatch):
    # assert time.sleep(throttle_s) is called between contracts (record calls)
```

- [ ] **Step 2: Run** to confirm failure (no retry today → 429 → None).
- [ ] **Step 3: Implement** — in `_fetch_one` loop up to `max_retries` on a non-200 that is retryable (429 / 5xx / network exception), sleeping `throttle_s * 2**attempt`; return the verdict on 200-finalized, `None` on 200-not-finalized (no retry — that's a real state) or after retries. In `fetch_kalshi_public_results` sleep `throttle_s` between contracts. Keep the module fail-soft (never raises into the sweep). Preserve the "finalized-only" semantics exactly.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `fix(crypto): settlement resolver retry/backoff + throttle for 188-GET bursts (P1b)`

---

### Task 4: Raise / paginate the open-forecast fetch cap

**Files:**
- Modify: `src/sibyl/learning/alpha_event_ledger.py` (`OPEN_FORECAST_DEFAULT_LIMIT` ~127; `_OPEN_FORECAST_DOMAIN_SELECT` ~145-158; `open_forecast_rows_for_domain`)
- Test: `tests/unit/learning/test_alpha_event_ledger.py`

**Interfaces:**
- Consumes: none.
- Produces: `open_forecast_rows_for_domain` returns ALL open rows for a domain (no silent truncation) even when `188 × N_events × 2_identities` exceeds the old 500. Implement by cursor-paginating on `(predicted_at, prediction_id)` in a loop until a short page, OR raise the cap to a safe bound AND assert-log when a page is full (so truncation is never silent). Pagination is preferred (correctness over a magic ceiling).

- [ ] **Step 1: Write the failing test** — seed >`OPEN_FORECAST_DEFAULT_LIMIT` open crypto rows across ≥2 events×2 identities; assert `open_forecast_rows_for_domain("crypto")` returns them ALL (count == seeded), not a truncated page.
- [ ] **Step 2: Run** → fails (truncates at the cap).
- [ ] **Step 3: Implement** the pagination loop (stable `ORDER BY predicted_at, prediction_id`, `WHERE (predicted_at, prediction_id) > (last)`, page size = the current limit, stop on a short page). Keep the existing WHERE (`domain=%s AND settled_at IS NULL`, + the `NOT COALESCE(quarantined, FALSE)` from migration 052 if present on this select).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `fix(crypto): paginate open-forecast fetch so full-ladder events never truncate (P1b)`

---

### Task 5: `latest_partition` accessor on `CryptoPredictionModel`

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` (add a public method near `_coherent_partition_for_event` ~1040)
- Test: `tests/unit/domains/crypto/test_coherent_partition.py`

**Interfaces:**
- Consumes: `self._ladder_cache` (OrderedDict keyed `(event_ticker, round(spot,2), round(vol,6), round(tte,6))` → `{"probs": {ticker: P(YES)}, "prob_sum", "n_violations", "boundaries"}`; insertion-ordered, LRU-touched on read).
- Produces: `latest_partition(event_ticker: str) -> dict[str, float] | None` — the freshest cached partition's `probs` dict (all ~188 brackets), or `None` if the event is not warm.

- [ ] **Step 1: Write the failing test**

```python
def test_latest_partition_returns_full_ladder_after_warm(model):
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())          # the full ladder
    # warm the memo by scoring ONE leg
    model.predict_full(f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0))
    probs = model.latest_partition(_EVENT)
    assert probs is not None
    assert set(probs) == {m["ticker"] for m in _markets()}     # ALL brackets, not just the queried one
    assert abs(sum(probs.values()) - 1.0) <= 0.01               # telescopes
    bracket_scan.clear_scanned_markets()

def test_latest_partition_none_when_cold(model):
    assert model.latest_partition("KXBTC-NEVER") is None
```

- [ ] **Step 2: Run** → fails (no such method).
- [ ] **Step 3: Implement**

```python
def latest_partition(self, event_ticker: str) -> dict[str, float] | None:
    """The freshest cached coherent partition ``{ticker: P(YES)}`` for an event.

    Reads ``self._ladder_cache`` (populated by ``_coherent_partition_for_event``
    when any leg of the event was scored this cycle) and returns the ``probs``
    dict for ALL brackets of the freshest snapshot — the record-only full-ladder
    pass writes exactly these. ``None`` when the event was not scored this cycle
    (cold memo) — the caller records nothing (never force-computes). Freshest =
    last-inserted matching key (OrderedDict insertion order; the coherent-branch
    caches on success, so the newest snapshot is last).
    """
    latest: dict[str, float] | None = None
    for key, val in self._ladder_cache.items():   # insertion order → last match is freshest
        if key[0] == event_ticker and val is not None:
            latest = val.get("probs")
    return latest
```

- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(crypto): CryptoPredictionModel.latest_partition full-ladder accessor (P1b)`

---

### Task 6: Shadow forecaster full-ladder recording (warm-only seam + record-event method)

**Files:**
- Modify: `src/sibyl/execution/shadow_forecaster.py` (split `observe` into a warm-only path + a new `record_event_ladder`)
- Modify: `src/sibyl/trading/directional.py` (the crypto shadow seam ~1744) and `src/sibyl/trading/hybrid.py` if it carries the same seam — change the per-contract call from record-observe to **warm-only** for crypto scalar-bracket contracts
- Test: `tests/unit/execution/test_shadow_forecaster.py`

**Interfaces:**
- Consumes: `latest_partition` (Task 5) on the shadow model; the shadow's own `_seen` + direct `record_prediction`.
- Produces:
  - `ShadowForecaster.warm(contract_id, metadata, **context)` — runs `model.predict_full` to populate the shadow model's `_ladder_cache` at production's exact context, records NOTHING. (Refactor: the existing per-contract compute half of `observe`.)
  - `ShadowForecaster.record_event_ladder(event_ticker) -> int` — reads `model.latest_partition(event_ticker)`; for each `(ticker, p_yes)` builds a quantity=0 Signal with `metadata['forecast_prob']=p_yes` + geometry and directly `self._ledger.record_prediction(..., record_only=True)`; own `_seen` dedup; returns the count recorded. Fail-soft. Records nothing when the memo is cold (`latest_partition` None).

- [ ] **Step 1: Write failing tests** — (a) `warm` populates the shadow model memo but writes ZERO ledger rows; (b) after `warm` on one leg, `record_event_ladder(event)` writes one `record_only=True` row per bracket under the shadow identity with `forecast_prob` set; (c) cold memo → `record_event_ladder` writes nothing; (d) `record_event_ladder` never raises (fail-soft).
- [ ] **Step 2: Run** → fails.
- [ ] **Step 3: Implement** — extract the compute half of `observe` into `warm`; add `record_event_ladder` mirroring the existing `observe` record path (quantity=0 Signal, `mint_signal_provenance` with the shadow identity, geometry from `crypto_bracket_fields`, direct `record_prediction(record_only=True)`, `_seen` dedup). Change the directional/hybrid crypto seam to call `warm(...)` (not `observe(...)`). Keep `observe` for any non-crypto shadow use (unchanged) — only the crypto scalar-bracket seam switches to warm-only.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(crypto): shadow forecaster warm-only seam + record_event_ladder (P1b)`

---

### Task 7: End-of-cycle single-writer full-ladder pass + suppress mid-loop crypto recording

**Files:**
- Modify: `src/sibyl/execution/live_trader.py` (`_poll_cycle` — add the end-of-cycle hook after the contract loop; track crypto events scored this cycle; suppress the mid-loop crypto `_record_alpha_prediction` at the 4 call sites 1811/1884/2119/2204)
- Test: `tests/unit/execution/test_live_trader_crypto_full_ladder.py`

**Interfaces:**
- Consumes: `latest_partition` (Task 5), `ShadowForecaster.record_event_ladder` (Task 6), `_record_alpha_prediction` (existing), `record_prediction(record_only=…)` (Task 2).
- Produces: `_record_crypto_full_ladders()` — fail-soft; for each crypto event scored this cycle, records the full production partition (from `latest_partition`, each bracket a quantity=0 Signal with `metadata={'forecast_prob': p, 'record_only': True}` routed through `_record_alpha_prediction`) then calls `self._shadow_forecaster.record_event_ladder(event)`. Called ONCE at the end of `_poll_cycle`.

**Design notes for the implementer:**
- **Single-writer:** the 4 mid-loop crypto `_record_alpha_prediction` calls are SUPPRESSED for `domain=='crypto'` (guard: `if signal.domain != 'crypto': self._record_alpha_prediction(signal)` — or record all non-crypto as today and let the end-of-cycle pass own crypto). Mid-loop `predict_full` still runs (trade decision + shadow `warm`) so both memos are warm; recording happens only at end-of-cycle. This makes all 188 rows share ONE snapshot → restart-split is structurally impossible.
- **Events scored this cycle:** maintain `self._crypto_events_scored: set[str]` reset at cycle top, add `scalar_bracket_event_id(contract_id)` whenever a crypto contract is scored in the loop.
- **`_record_alpha_prediction` reads `record_only`:** thread `metadata['record_only']` → `record_prediction(record_only=…)` (small edit in the crypto branch, ~5153).
- **Fail-soft:** wrap the whole pass in try/except (mirror the shadow `maybe_reload` hook at 1461-1465); an error records nothing this cycle and retries next.

- [ ] **Step 1: Write failing tests** (fake model with a warm `latest_partition`, fake shadow forecaster, in-memory ledger):
  - after one cycle scoring event E, the ledger has one `record_only=True` row per bracket of E under the production identity, all with the SAME `predicted_at`;
  - `shadow_forecaster.record_event_ladder(E)` was called once;
  - the mid-loop crypto `_record_alpha_prediction` wrote NOTHING (single-writer);
  - a raising `latest_partition` does NOT propagate out of `_poll_cycle` (fail-soft);
  - a cold event (not scored) records nothing.
- [ ] **Step 2: Run** → fails.
- [ ] **Step 3: Implement** the pass + the suppression + the event-tracking set + the `record_only` thread-through. Add the hook at the end of `_poll_cycle` guarded `if self._shadow_forecaster is not None or <crypto in domains>`. Keep it O(events×brackets) cache reads for production; shadow pays its one-time warm cost inside `record_event_ladder`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(crypto): end-of-cycle single-writer full-ladder recording, both identities (P1b)`

---

### Task 8: `record_only` consumer audit + guard

**Files:**
- Modify: whichever `alpha_event_ledger` consumers COUNT rows or aggregate PnL as "trades" (grep first: `grep -rn "alpha_event_ledger" src/sibyl --include=*.py`). Candidates: strategy-PnL persistence (`monitoring/scoreboard.py::persist_strategy_series_point` and any `realized_pnl`/count aggregation), any dashboard "predictions made" count.
- Test: the touched consumer's unit test.

**Interfaces:**
- Consumes: Task 1's column.
- Produces: forecast-skill readers (`compute_scalar_bracket_scoreboard`, `crypto_paired_comparison_ledger`, `measurement_health` bracket-coherence) are UNCHANGED (they WANT the full partition). Any count/PnL/execution consumer adds `AND NOT record_only` so 180 new rows/event don't distort it.

- [ ] **Step 1: Grep + enumerate** every `alpha_event_ledger` reader; classify each as forecast-skill (include record_only) vs count/PnL/execution (exclude). Write the list into the task report.
- [ ] **Step 2: Write failing test(s)** for each excluding consumer — seed traded + record_only rows; assert the metric counts/sums only the traded rows.
- [ ] **Step 3: Implement** the `AND NOT record_only` (or `WHERE NOT record_only`) filters on the excluding consumers only.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `fix(crypto): exclude record_only rows from count/PnL consumers (P1b)`

---

### Task 9: §9 pre-registration amendment

**Files:**
- Modify: `docs/preregistration/2026-08-19-decision-protocol.md` (append to §9 ONLY — §§1-8 frozen)
- Test: `tests/unit/docs/` guard if one exists for the prereg (grep `preregistration` in tests); else none.

**Interfaces:** none (docs).

- [ ] **Step 1: Append the amendment** titled `### 2026-07-14 — Crypto scalar-bracket full-ladder recording (P1b coverage completion)` mirroring the 2026-07-13 amendment's (a)-(e) structure. State: (a) effective on merge, forward-only, every look from 2026-08-19, pre-cutover partials written off; (b) scope = record_only full-ladder rows for BOTH identities at the traded snapshot, settlement unchanged, companion plumbing (resolver retry, open-fetch pagination) as evaluability inputs; (c) modifies nothing in §§1-8, ε=0.01 NOT tuned; (d) panel-review record (this design's 6-leg consult + go/no-go + PR diff review); (e) no historical rewrite. Pre-declare expected coverage: ~11/720 → near-full for complete-ladder events (GO-verified).
- [ ] **Step 2: Verify** §§1-8 are byte-unchanged (`git diff` shows only a §9 append).
- [ ] **Step 3: Commit** `docs(crypto): §9 amendment — P1b full-ladder recording (forward-only)`

---

### Task 10: Deploy to gmk (observe-only) + soak verification

**Files:** none (ops). Runs AFTER merge.

- [ ] **Step 1: Deploy** — `git pull` on gmk (post-merge hook restarts stale daemons) or restart `sibyl-paper-crypto.service`; run `uv run alembic upgrade head` for migration 053; verify the running daemon has the fix.
- [ ] **Step 2: Verify recording** — after a few cycles, query `alpha_event_ledger` for a recent crypto event: `COUNT(*) ≈ 188` per (event, identity) with `record_only=TRUE` on ~180, all sharing one `predicted_at`; Σ(predicted_prob) within 0.01 of 1.0.
- [ ] **Step 3: Verify settlement + scoring** — after a full-ladder event expires, confirm all brackets settle (n_yes==1, no `any(None)` skip) and `compute_scalar_bracket_scoreboard` reports `n_scoreable > 0` for crypto; a paired event clears the composition match in `crypto_paired_comparison_ledger`.
- [ ] **Step 4: Confirm no consumer regressed** — spot-check that count/PnL dashboards didn't jump 24×.

---

## Notes for the executing agent

- **Task order / dependencies:** 1→2 (column then writer), 3 & 4 are independent (do any order), 5→6→7 (accessor → shadow → pass), 8 needs 1, 9 & 10 last. Tasks 3, 4, 5 can be built in parallel worktrees if using multi-agent; 7 is the integration keystone and must come after 5+6.
- **The two decisions are LOCKED:** single-writer (Task 7 suppresses mid-loop crypto recording) and a dedicated `record_only` column (Task 1). Do not re-litigate.
- **Never** loosen the `any(None)` settlement gate or the ε=0.01 firewall — Task 3 hardens the resolver so the strict gate rarely trips, it does not relax the gate.
- **Verify against a real event on gmk in Task 10**, not just unit fakes — the go/no-go used live Kalshi data and the resolver's real behavior; the soak is the first true coherence read.
