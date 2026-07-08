# Phase-5 Wave-1 Honesty Layer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Phase-4 strategy-sleeve measurement loop *honest*: net-of-cost NAV, a global-counter DSR column, forward NBBO capture, a 1/N control benchmark, a paired block-bootstrap test vs that control, structured (typed) kill criteria with an observe-only evaluator, and the 22:15/22:30 tournament-state race fix.

**Architecture:** Everything rides the existing ADR-021 rails — the sleeve ledger (`trading/sleeves/`), the two returns-writer oneshots (`scripts/write_options_sleeve_returns.py` 22:15 UTC, `scripts/write_python_strat_returns.py` 22:30 UTC), the PG scoreboard (`persist_strategy_series_point`, migration 048 columns), and the paired-comparison read-path (`monitoring/scoreboard_pairs.py`). No new services, no new timers, no registry involvement; the surface stays 100% paper. The only OCaml change is a tiny optional-argument extension of the Phase-4 trade-log tap.

**Tech Stack:** Python 3.12 (uv, pytest, numpy, dataclasses, tomllib), OCaml (Core, Yojson, dune), TOML pre-registration manifest, PostgreSQL scoreboard (`model_performance_series`, `strategy_trials`), FastAPI ops portal.

**Base commit:** this plan was written against **origin/main `135ad04d`** (the Phase-4 merge, #1223). The controller rebases the worktree onto it before execution. Every "currently reads" quote below was verified at that commit.

## Global Constraints

- **Measurement honesty > sophistication.** A refused/withheld point is a MISSING point, never a fabricated one (ADR-021).
- **Observe-only.** Nothing in this wave auto-disables a strategy, unit, or series (ADR-005 asymmetry: paper→shadow may be autonomous; anything that turns something OFF or routes capital needs the operator). The kill evaluator RECOMMENDS; the paired test REPORTS; the DSR column is reported-not-gating.
- **Fail-soft on all measurement paths** (a broken artifact/DB never crashes the oneshot or blocks a sibling sleeve); **fail-closed loaders** (`ManifestError` on any manifest defect).
- **Integer cents** for all money. No floats for money. Fractional *returns* (dimensionless) are floats.
- **`:sim` discriminator**: every scoreboard point from these paper rails uses `sim=True` (suffixes `model_id` with `:sim`).
- **`min_observations=30` publication floor everywhere**: `persist_strategy_series_point` refuses below it; paired-artifact entries below it carry `"published": false` (recorded, not published).
- **`control_1n` is excluded from n_trials**: never registered in PG `strategy_trials`, never a manifest row (so `family_size` can't count it), never inside its own mean, never a tournament challenger.
- **DSR is reported, not gating**: `dsr` = GLOBAL-counter deflation (`strategy_trials` COUNT); the existing `psr` stays family-deflated. `dsr=None` on any failure — never block the PSR point.
- **Portal routes must be declared** in `docs/api/portal_openapi.yaml` or the `check_panes_against_routes.py` / OpenAPI-drift lint gates go red.
- **Per-task hygiene:** run `uv run ruff format src/ tests/ scripts/ && uv run ruff check src/ tests/ scripts/` before each commit. One commit per task.
- **Before the PR** (controller-driven, restated in Task 7): `just pre-push` PLUS the full non-domains sweep `uv run pytest tests/unit -q --ignore=tests/unit/domains` (diff-scoped pre-push misses stale guards), `cd ocaml && eval $(opam env) && dune build && dune test`, then panel-review-before-merge.

**Task order:** 1 (costs) and 2 (DSR) first — they change NAV/scoring expectations everything later builds on. 3 (NBBO) is independent. 4 (control_1n) depends on 1+2 having landed in the same scripts. 5 (paired test) depends on 4. 6 (kill criteria) depends on the manifest fields it adds plus 4's `run_once` layout. 7 (race fix + SESSION_LOG + doc-sync) last.

---

### Task 1: Net-of-cost sleeve booking (W1-A)

The sleeve ledger currently books every leg at its raw limit/fill price, so persisted returns and every downstream PSR are GROSS. Thread the calibrated `spy_option` cost preset into booking so the NAV series turns net: keep the booked entry price fields exactly as they are, and add an explicit per-side cost **debit to sleeve cash** at each booked leg.

Cost preset facts (verified in `src/sibyl/execution/strategy_cost_presets.py` and `src/sibyl/execution/trade_executor.py::CostModel` at ~:58-81):
- `cost_model_for("spy_option", price_cents=p)` → `CostModel(slippage_cents=max(1, int(p * 0.015)), exchange_fee_cents=0, exchange_fee_pct=0.0)` (1.5% half-spread, $0 Alpaca options commission).
- `cost_model_for("us_equity", price_cents=p)` → `CostModel(slippage_cents=max(1, int(p * 0.0001)), exchange_fee_cents=0, exchange_fee_pct=0.0)` (1bp + PFOF drag).
- `CostModel.per_side_cost_cents(price_cents)` = `slippage_cents + exchange_fee_cents + ceil(price_cents * exchange_fee_pct)` — for both presets above this reduces to the slippage term. Integer cents.

**Design decision (document in code):** the preset is keyed per LEG type. Option legs (OCC symbols) use `spy_option`; equity legs (multiplier ×1, e.g. a covered-call stock leg) use `us_equity`. Applying the 1.5% options half-spread to a several-hundred-dollar stock leg would FABRICATE a cost no manifest row pre-registered — fabricated costs are as dishonest as missing ones. The per-unit per-side cost scales by `qty × multiplier`, exactly like the notional.

**Files:**
- Modify: `src/sibyl/trading/sleeves/options_sleeve.py` (import, `_per_side_cost_cents` helper, debit inside `replay`, module docstring)
- Modify: `configs/strategy_manifest.toml` (10 OCaml options rows' `cost_model` prose)
- Modify: `tests/unit/trading/sleeves/test_options_sleeve.py`
- Modify: `tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py`
- Modify: `tests/unit/scripts/test_write_options_sleeve_returns.py` (one NAV pin)

**Interfaces:**
- Produces: `options_sleeve._per_side_cost_cents(symbol: str, price_cents: int) -> int` (module-private but test-imported), and the behavioral contract *"replay() debits `per_side_cost × book_qty × multiplier` from cash at every booked leg"* that Tasks 4/5/6 inherit through the NAV series.
- Consumes: `sibyl.execution.strategy_cost_presets.cost_model_for` (exists, unchanged).

- [ ] **Step 1: Update the NAV-arithmetic tests to derive expectations from the preset**

In `tests/unit/trading/sleeves/test_options_sleeve.py`, add imports and a helper at the top (after the existing imports):

```python
from sibyl.execution.strategy_cost_presets import cost_model_for


def _opt_cost(price_cents: int, qty: int) -> int:
    """Per-side booking debit for an OPTION leg: preset-derived, never a magic number."""
    per_side = cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
        price_cents
    )
    return per_side * qty * 100
```

Then update every cash/NAV expectation (the derived values are shown in comments for the reviewer's benefit; the ASSERTIONS must use `_opt_cost(...)`, not the literals):

1. `test_single_leg_sell_books_credit_times_multiplier`:
   `assert s.cash_cents == 90_000 - _opt_cost(450, 2)` (debit 1_200).
2. `test_multi_leg_books_per_leg_limit_prices`:
   `assert s.cash_cents == 18_000 - _opt_cost(300, 1) - _opt_cost(120, 1)` (debits 400 + 100).
3. `test_replay_is_idempotent_on_request_id`:
   `assert twice["csp"].cash_cents == once["csp"].cash_cents == 30_000 - _opt_cost(300, 1)`.
4. `test_strategies_isolate`:
   `assert states["covered_call"].cash_cents == 45_000 - _opt_cost(450, 1)` and
   `assert states["csp"].cash_cents == 30_000 - _opt_cost(300, 1)`.
5. `test_partial_fill_books_filled_quantity_not_requested`:
   `assert s.cash_cents == 120_000 - _opt_cost(300, 4)` (debit 1_600).
6. `test_golden_reconciliation_two_strategies_cent_exact` — update the hand-ledger docstring and the assertions:

```python
def test_golden_reconciliation_two_strategies_cent_exact(tmp_path):
    """Two strategies, shared account, multi-day — NAVs match hand arithmetic to the cent.

    Hand ledger (all integer cents; net-of-cost per Phase-5 W1-A, spy_option
    preset: per-side debit = max(1, int(price × 0.015)) × qty × 100):
      covered_call: sell 2 C@450 → cash +90_000 − 1_200 = +88_800;
                    day2 mark C mid 5.00 → 50_000/ct
                    NAV_d2 = 1_000_000 + 88_800 + (−2×50_000) = 988_800
      csp:          sell 1 P@300 → cash +30_000 − 400;
                    buy-to-close 1 P@fill 120 → cash −12_000 − 100
                    NAV_d2 = 1_000_000 + 17_500 + 0 (flat)     = 1_017_500
    """
```

and at the bottom of that test:

```python
    quotes = {"AAPL260117C00230000": _Snap(4.90, 5.10, 5.00)}
    expected_cc = 1_000_000 + (90_000 - _opt_cost(450, 2)) - 2 * 50_000
    assert asyncio.run(mark_sleeve(states["covered_call"], _snap_fn(quotes))) == expected_cc
    assert states["csp"].positions == {}  # closed flat — no marks needed
    assert nav_cents(states["csp"]) == (
        1_000_000 + 30_000 - _opt_cost(300, 1) - 12_000 - _opt_cost(120, 1)
    )
```

7. `test_invalid_leg_price_skips_whole_entry_and_stays_unprocessed` (the post-correction assertion):
   `assert s.cash_cents == 18_000 - _opt_cost(300, 1) - _opt_cost(120, 1)`.
8. `test_zero_filled_quantity_partial_stays_unprocessed_then_books_on_filled`:
   `assert s.cash_cents == 300 * 10 * 100 - _opt_cost(300, 10)`.
9. `test_partial_then_filled_books_only_the_increment` (and its comment): the increment books 4@300 then 6@310, so
   `assert s.cash_cents == 306_000 - _opt_cost(300, 4) - _opt_cost(310, 6)` (debits 1_600 + 2_400).
10. `test_partial_then_filled_replayed_twice_is_idempotent`:
    `assert s.cash_cents == cash_once == 306_000 - _opt_cost(300, 4) - _opt_cost(310, 6)`.

Add two NEW tests at the end of the file:

```python
# --- Phase-5 W1-A: net-of-cost booking (per-side debit from the cost presets) ---


def test_booking_debits_spy_option_preset_per_side_cost():
    e = _entry(
        "rW1",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 2, "limit_price_cents": 300}],
        fill_price_cents=300,
        filled_quantity=2,
    )
    s = OptionsSleeveLedger().replay([e])["csp"]
    per_side = cost_model_for("spy_option", price_cents=300).per_side_cost_cents(300)
    assert s.cash_cents == 2 * 300 * 100 - per_side * 2 * 100
    assert per_side >= 1  # the preset floors at 1¢ — a booked leg is never free


def test_booking_debits_us_equity_preset_for_equity_legs():
    # Equity leg (non-OCC symbol, multiplier ×1): us_equity preset (1bp), NOT the
    # 1.5% options half-spread — costs must be honest, not fabricated.
    e = _entry(
        "rW2",
        "hedge",
        [{"symbol": "AAPL", "side": "buy", "qty": 10, "limit_price_cents": 15_000}],
        fill_price_cents=15_000,
        filled_quantity=10,
    )
    s = OptionsSleeveLedger().replay([e])["hedge"]
    per_side = cost_model_for("us_equity", price_cents=15_000).per_side_cost_cents(15_000)
    assert s.cash_cents == -(15_000 * 10) - per_side * 10
    assert s.positions == {"AAPL": 10}
```

In `tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py`, add the same import + helper and update `test_ocaml_tap_line_books_full_qty_at_limit`:

```python
from sibyl.execution.strategy_cost_presets import cost_model_for


def _opt_cost(price_cents: int, qty: int) -> int:
    per_side = cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
        price_cents
    )
    return per_side * qty * 100
```

```python
    # sell 2 contracts @185c x100 multiplier -> +37_000 cents cash − per-side cost
    # debit (Phase-5 W1-A net-of-cost booking), -2 position
    assert s.cash_cents == 2 * 185 * 100 - _opt_cost(185, 2)
    assert s.positions == {"SPY260821P00450000": -2}
    s.marks["SPY260821P00450000"] = 185 * 100
    assert nav_cents(s) == CAPITAL_BASE_CENTS + 37_000 - _opt_cost(185, 2) - 2 * 18_500
```

In `tests/unit/scripts/test_write_options_sleeve_returns.py`, `test_run_once_end_to_end` pins the day-one NAV. Change the last two lines of that test to:

```python
    from sibyl.execution.strategy_cost_presets import cost_model_for

    hist = (tmp_path / "sleeves" / "history_covered_call.jsonl").read_text()
    cost = cost_model_for("spy_option", price_cents=450).per_side_cost_cents(450) * 1 * 100
    # 45_000 credit − cost debit − 45_000 marked short (Phase-5 W1-A: net-of-cost)
    assert json.loads(hist)["nav_cents"] == 1_000_000 - cost
```

- [ ] **Step 2: Run the updated tests to verify they FAIL against the gross-booking ledger**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve.py tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py tests/unit/scripts/test_write_options_sleeve_returns.py -q`
Expected: FAIL — every updated cash/NAV assertion off by exactly the preset debit (e.g. `assert 90000 == 88800`), plus the two new tests failing.

- [ ] **Step 3: Implement the cost debit in `options_sleeve.py`**

Add the import (after the existing stdlib imports, before `logger = ...`):

```python
from sibyl.execution.strategy_cost_presets import cost_model_for
```

(Import-cycle note, verified: `strategy_cost_presets` → `execution.trade_executor` → `sibyl.trading.signal`. `sibyl/trading/__init__.py` already breaks its documented cycle via lazy `__getattr__`, and importing `sibyl.trading.sleeves.options_sleeve` fully initializes `sibyl.trading` first — no new cycle.)

Add the helper directly below `_leg_multiplier`:

```python
def _per_side_cost_cents(symbol: str, price_cents: int) -> int:
    """Per-UNIT per-side transaction cost for one booked leg (integer cents).

    Phase-5 W1-A net-of-cost booking: option legs use the ``spy_option`` preset
    (1.5% half-spread, $0 Alpaca options commission); equity legs use
    ``us_equity`` (1bp + PFOF drag) — applying the options half-spread to a
    several-hundred-dollar stock leg would FABRICATE a cost no manifest row
    pre-registered. Scaled by qty × multiplier at the booking site, exactly
    like the notional itself.
    """
    key = "spy_option" if is_option_symbol(symbol) else "us_equity"
    return cost_model_for(key, price_cents=price_cents).per_side_cost_cents(price_cents)
```

In `OptionsSleeveLedger.replay`, the booking loop currently reads:

```python
            booked_any = False
            for symbol, side, book_qty, price_cents in leg_plan:
                notional = price_cents * book_qty * _leg_multiplier(symbol)
                signed_qty = book_qty if side == "buy" else -book_qty
                state.cash_cents += -notional if side == "buy" else notional
```

Change it to:

```python
            booked_any = False
            for symbol, side, book_qty, price_cents in leg_plan:
                multiplier = _leg_multiplier(symbol)
                notional = price_cents * book_qty * multiplier
                signed_qty = book_qty if side == "buy" else -book_qty
                state.cash_cents += -notional if side == "buy" else notional
                # Phase-5 W1-A: per-side cost debit — the persisted NAV series
                # (and every PSR/DSR downstream) is NET of transaction cost.
                # Booked price fields stay as-is; only cash carries the debit.
                state.cash_cents -= _per_side_cost_cents(symbol, price_cents) * book_qty * multiplier
```

(The rest of the loop body — `new_qty` bookkeeping, `booked_any = True` — is unchanged.)

Append to the module docstring (after the "Multi-leg entries book each leg at its LIMIT price..." paragraph):

```
Net-of-cost (Phase-5 W1-A): every booked leg also debits a per-side
transaction cost from sleeve cash — option legs at the spy_option preset
(1.5% half-spread, $0 commission), equity legs at us_equity (1bp) — via
sibyl.execution.strategy_cost_presets.cost_model_for, scaled qty × multiplier.
Booked entry-price fields are untouched; the NAV series (and every PSR/DSR
downstream) is therefore net of cost. Idempotent by construction: the debit
rides the same cumulative per-request_id increment as the notional.
```

- [ ] **Step 4: Update the manifest `cost_model` prose (10 OCaml options rows)**

In `configs/strategy_manifest.toml`, all 10 active OCaml options rows share this exact string — replace ALL 10 occurrences:

Old (each of the 10 rows):
```toml
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
```

New:
```toml
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; net-of-cost: spy_option preset (1.5% half-spread, $0 commission) debited at booking (Phase-5 W1); :sim series"
```

Do NOT touch `vrp_harvest_paper` (its 7% Kalshi-style fee is already inside the paper book) or `futures_tsmom_mop` (frictionless-hypothetical, honestly labeled) or the 5 excluded rows.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/trading/sleeves/ tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/config/test_config_schema_validation.py -q`
Expected: all PASS (the manifest TOML stays syntactically valid for the config-inventory sweep; `test_manifest.py`'s drift gates don't pin `cost_model` text, verified).

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/trading/sleeves/options_sleeve.py configs/strategy_manifest.toml \
  tests/unit/trading/sleeves/test_options_sleeve.py \
  tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(sleeves): net-of-cost NAV — spy_option/us_equity per-side debit at booking (Phase-5 W1-A)"
```

---

### Task 2: Global-counter DSR beside the family-deflated PSR (W1-B)

The `dsr` column exists (migration 048; `persist_strategy_series_point` already accepts `dsr`) but every writer passes `None`. Wire it: `dsr` = `deflated_sharpe_ratio` deflated by the GLOBAL append-only trial counter (`strategy_trials` COUNT — `src/sibyl/research/strategy_trials.py::current_n_trials(db)`), while `psr` stays deflated by the pre-registered per-domain family. Same sharpe/skew/kurtosis feed both — so first extract the inline moment math from `probabilistic_sharpe_ratio` (`src/sibyl/research/strategy_tournament.py` ~:62-79) into a shared `sharpe_moments` helper; do NOT duplicate it.

Verified seams:
- `src/sibyl/research/tournament.py::deflated_sharpe_ratio(sample_sharpe, n_observations, n_trials, skew=0.0, kurtosis=3.0)` at ~:208 — pure fn, kurtosis convention = raw 4th moment of z-scores (Gaussian ≈ 3).
- `src/sibyl/trading/sleeves/scoring.py::persist_sleeve_point` (~:57-79) has no `dsr` param today.
- `scripts/write_python_strat_returns.py`: `run_vrp`'s persist call passes no `dsr` (defaults None, ~:107 region); `run_mop` passes `dsr=None,  # ... DSR is Phase 5` (~:198 region).
- `current_n_trials(db)` calls `db.fetch_one_dict("SELECT COUNT(*) AS n FROM strategy_trials")` and is fail-LOUD by design — so the fail-soft wrap lives in OUR new helper, not there.

**Fail-soft contract:** if `db is None`, or `current_n_trials` raises, or the counter is 0, or the series is degenerate → `dsr=None`. The PSR point is NEVER blocked by the dsr column.

**Files:**
- Modify: `src/sibyl/research/strategy_tournament.py` (add `sharpe_moments`, `global_deflated_sharpe`; refactor `probabilistic_sharpe_ratio`)
- Modify: `src/sibyl/trading/sleeves/scoring.py` (`persist_sleeve_point` gains `dsr` + `data_root` params)
- Modify: `scripts/write_options_sleeve_returns.py` (compute + thread dsr in `run_once`; thread `data_root`)
- Modify: `scripts/write_python_strat_returns.py` (both persist paths)
- Test: `tests/unit/research/test_strategy_tournament.py`, `tests/unit/trading/sleeves/test_scoring.py`, `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Produces:
  - `sharpe_moments(returns: Sequence[float]) -> tuple[float, float, float, int] | None` — `(per_period_sharpe, skew, kurtosis, n)`, None if degenerate (n<2 or zero variance). In `sibyl.research.strategy_tournament`.
  - `global_deflated_sharpe(returns: Sequence[float] | None = None, *, returns_path: str | None = None, db: Any) -> float | None` — same module. Tasks 4/5/6 restate nothing from this; only this task and its call-sites use it.
  - `persist_sleeve_point(db, *, strategy, round_result, window_anchor, n_observations, dsr: float | None = None, data_root: Path = Path("data")) -> dict | None`.
  - `run_once(...)` gains `data_root: Path = Path("data")` (threaded to `persist_sleeve_point`; tests pass `tmp_path / "data"` so the rolling-ic sidecar mirror never writes into the repo).
- Consumes: `deflated_sharpe_ratio` (exists), `current_n_trials` (exists), Task 1's net-of-cost NAV (no code dependency — expectations only).

- [ ] **Step 1: Write the failing tests**

In `tests/unit/research/test_strategy_tournament.py`, add `import json` to the imports, extend the `from sibyl.research.strategy_tournament import (...)` block with `global_deflated_sharpe, sharpe_moments`, add `from sibyl.research.tournament import deflated_sharpe_ratio`, and append:

```python
class TestSharpeMoments:
    def test_degenerate_series_is_none(self) -> None:
        assert sharpe_moments([]) is None
        assert sharpe_moments([0.01]) is None
        assert sharpe_moments([0.01, 0.01, 0.01]) is None  # zero variance

    def test_psr_equals_dsr_of_the_same_moments(self) -> None:
        # The refactor must be behavior-preserving: PSR == deflated_sharpe_ratio
        # applied to sharpe_moments' output — one home for the moment math.
        rets = [0.01, -0.004, 0.007, 0.002, -0.001, 0.005] * 5
        m = sharpe_moments(rets)
        assert m is not None
        sharpe, skew, kurt, n = m
        assert n == len(rets)
        assert probabilistic_sharpe_ratio(rets, n_trials=7) == pytest.approx(
            deflated_sharpe_ratio(sharpe, n, 7, skew=skew, kurtosis=kurt)
        )


class _TrialsDb:
    """Fake exposing exactly the slice global_deflated_sharpe touches."""

    def __init__(self, count):
        self._count = count

    def fetch_one_dict(self, query, params=None):
        if isinstance(self._count, Exception):
            raise self._count
        return {"n": self._count}


class TestGlobalDeflatedSharpe:
    _RETS = [0.01, -0.004, 0.007, 0.002, -0.001, 0.005] * 10

    def test_db_none_is_none(self) -> None:
        assert global_deflated_sharpe(self._RETS, db=None) is None

    def test_db_error_is_none_fail_soft(self) -> None:
        assert global_deflated_sharpe(self._RETS, db=_TrialsDb(RuntimeError("down"))) is None

    def test_zero_counter_is_none(self) -> None:
        assert global_deflated_sharpe(self._RETS, db=_TrialsDb(0)) is None

    def test_degenerate_series_is_none(self) -> None:
        assert global_deflated_sharpe([0.01], db=_TrialsDb(12)) is None

    def test_more_global_trials_lowers_dsr(self) -> None:
        d12 = global_deflated_sharpe(self._RETS, db=_TrialsDb(12))
        d240 = global_deflated_sharpe(self._RETS, db=_TrialsDb(240))
        assert d12 is not None and d240 is not None
        assert d240 < d12  # the global counter DEFLATES — more trials, less credit

    def test_loads_from_returns_path(self, tmp_path) -> None:
        p = tmp_path / "r.jsonl"
        p.write_text(
            "\n".join(
                json.dumps({"date": f"2026-06-{i:02d}", "return": r})
                for i, r in enumerate(self._RETS[:20], 1)
            )
            + "\n"
        )
        assert global_deflated_sharpe(returns_path=str(p), db=_TrialsDb(12)) is not None
```

In `tests/unit/trading/sleeves/test_scoring.py`, append:

```python
def test_persist_sleeve_point_forwards_dsr_to_the_series_insert(tmp_path):
    from datetime import UTC, datetime

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    rets = [0.001, -0.0004, 0.0007] * 12  # 36 obs — above the 30 floor
    rr = score_round_for_strategy_pnl(
        challenger_name="ocaml_csp",
        as_of="2026-07-08",
        domain="options",
        returns=rets,
        n_trials=5,
    )
    db = _FakeDb()
    out = persist_sleeve_point(
        db,
        strategy="csp",
        round_result=rr,
        window_anchor=datetime(2026, 7, 8, tzinfo=UTC),
        n_observations=rr.n_observations,
        dsr=0.42,
        data_root=tmp_path,  # sidecar mirror stays in tmp, never the repo
    )
    assert out is not None
    sql, params = db.executed[0]
    assert "INSERT INTO model_performance_series" in sql
    # _STRATEGY_SERIES_INSERT column order: ... psr, psr_ci_low, psr_ci_high, dsr ...
    assert params[12] == 0.42

def test_persist_sleeve_point_dsr_defaults_to_null(tmp_path):
    from datetime import UTC, datetime

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    rr = score_round_for_strategy_pnl(
        challenger_name="ocaml_csp",
        as_of="2026-07-08",
        domain="options",
        returns=[0.001, -0.0004, 0.0007] * 12,
        n_trials=5,
    )
    db = _FakeDb()
    assert (
        persist_sleeve_point(
            db,
            strategy="csp",
            round_result=rr,
            window_anchor=datetime(2026, 7, 8, tzinfo=UTC),
            n_observations=rr.n_observations,
            data_root=tmp_path,
        )
        is not None
    )
    _, params = db.executed[0]
    assert params[12] is None  # dsr NULL — reported-not-gating, never fabricated
```

In `tests/unit/scripts/test_write_options_sleeve_returns.py`, append (reuses the module-import-by-sys.path pattern already at the top of the file):

```python
def test_run_once_threads_global_dsr_into_persist(tmp_path, monkeypatch):
    """run_once computes the GLOBAL-counter DSR per scored sleeve and forwards it
    to persist_sleeve_point (dsr=None fail-soft is global_deflated_sharpe's own
    contract, unit-tested in tests/unit/research/test_strategy_tournament.py)."""
    import write_options_sleeve_returns as wosr

    async def _no_quotes(symbols):
        return {}

    monkeypatch.setattr(wosr, "global_deflated_sharpe", lambda **kw: 0.37)
    captured: dict[str, object] = {}

    def spy_persist(db, **kw):
        captured.update(kw)
        return None  # refusal is fine — we only assert the forwarded kwarg

    monkeypatch.setattr(wosr, "persist_sleeve_point", spy_persist)

    kwargs = dict(
        trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
        sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns",
        state_path=str(tmp_path / "state.json"),
        snapshot_fn=_no_quotes,
        db=object(),  # non-None so the persist branch runs; spy intercepts first
        pre_registered=["dispersion"],
        data_root=tmp_path / "data",
    )
    asyncio.run(run_once(as_of="2026-07-01", **kwargs))
    asyncio.run(run_once(as_of="2026-07-02", **kwargs))  # 2 points -> a return -> a round
    assert captured.get("dsr") == 0.37
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/research/test_strategy_tournament.py tests/unit/trading/sleeves/test_scoring.py tests/unit/scripts/test_write_options_sleeve_returns.py -q`
Expected: FAIL — `ImportError: cannot import name 'sharpe_moments'` (and `global_deflated_sharpe`), `TypeError: persist_sleeve_point() got an unexpected keyword argument 'dsr'`, `run_once() got an unexpected keyword argument 'data_root'`.

- [ ] **Step 3: Implement `sharpe_moments` + `global_deflated_sharpe` and refactor PSR**

In `src/sibyl/research/strategy_tournament.py`: add `import logging` and `from typing import Any` to the imports, and `logger = logging.getLogger(__name__)` after them. Insert above `probabilistic_sharpe_ratio`:

```python
def sharpe_moments(returns: Sequence[float]) -> tuple[float, float, float, int] | None:
    """(per-period Sharpe, sample skew, sample kurtosis, n) — None if degenerate.

    Phase-5 W1-B: the single home for the moment math ``probabilistic_sharpe_ratio``
    used to carry inline. The family-deflated PSR and the GLOBAL-counter DSR must
    feed ``deflated_sharpe_ratio`` the SAME sharpe/skew/kurtosis so the two columns
    differ ONLY in n_trials. Kurtosis is the raw 4th moment of the z-scores
    (Gaussian ≈ 3 — the convention deflated_sharpe_ratio's ``(kurtosis-1)/4``
    variance term expects). Degenerate series (n < 2 or zero variance) → None.
    """
    n = len(returns)
    if n < 2:
        return None
    mean = statistics.fmean(returns)
    pstd = statistics.pstdev(returns)
    if pstd <= 0:
        return None
    z = [(r - mean) / pstd for r in returns]
    skew = sum(v**3 for v in z) / n
    kurt = sum(v**4 for v in z) / n
    return per_period_sharpe(returns), skew, kurt, n
```

Replace the BODY of `probabilistic_sharpe_ratio` (docstring stays, plus one pointer line "Moment math lives in :func:`sharpe_moments` (shared with the global DSR)."):

```python
def probabilistic_sharpe_ratio(returns: Sequence[float], *, n_trials: int) -> float:
    m = sharpe_moments(returns)
    if m is None:
        return 0.0
    sharpe, skew, kurt, n = m
    return deflated_sharpe_ratio(sharpe, n, max(n_trials, 1), skew=skew, kurtosis=kurt)
```

Insert after `probabilistic_sharpe_ratio` (note `_load_returns` is defined later in the file — that's fine, it's called at runtime):

```python
def global_deflated_sharpe(
    returns: Sequence[float] | None = None,
    *,
    returns_path: str | None = None,
    db: Any,
) -> float | None:
    """GLOBAL-counter-deflated DSR for a daily-return series (Phase-5 W1-B).

    n_trials = the append-only PG ``strategy_trials`` count
    (:func:`sibyl.research.strategy_trials.current_n_trials`) — the
    anti-forking-paths deflator over EVERY strategy ever trialled, cross-domain.
    Sits BESIDE (never replaces) the family-deflated PSR: psr answers "beats
    luck within its pre-registered family?", dsr answers "…after ALL our
    trials, ever?". REPORTED, NOT GATING.

    FAIL-SOFT by contract: db is None, a DB error, a zero counter, or a
    degenerate series → None — the PSR point must never be blocked by this
    column. ``returns`` may be passed directly or loaded from ``returns_path``
    (the r_strategies CONTRACT jsonl shape, via ``_load_returns``).
    """
    if db is None:
        return None
    rets = list(returns) if returns is not None else _load_returns(returns_path)
    m = sharpe_moments(rets)
    if m is None:
        return None
    try:
        from sibyl.research.strategy_trials import current_n_trials

        n_trials = current_n_trials(db)
    except Exception:  # noqa: BLE001 — measurement column, never the point's blocker
        logger.warning("global_deflated_sharpe: strategy_trials read failed — dsr=None")
        return None
    if n_trials < 1:
        return None
    sharpe, skew, kurt, n = m
    return deflated_sharpe_ratio(sharpe, n, n_trials, skew=skew, kurtosis=kurt)
```

- [ ] **Step 4: Thread `dsr` + `data_root` through `scoring.persist_sleeve_point`**

In `src/sibyl/trading/sleeves/scoring.py`, replace `persist_sleeve_point` with:

```python
def persist_sleeve_point(
    db: Any,
    *,
    strategy: str,
    round_result: RoundResult,
    window_anchor: datetime,
    n_observations: int,
    dsr: float | None = None,
    data_root: Path = Path("data"),
) -> dict[str, Any] | None:
    """One per-sleeve PSR point -> model_performance_series (sim, fail-closed).

    ``dsr`` (Phase-5 W1-B) = the GLOBAL-counter-deflated DSR
    (strategy_tournament.global_deflated_sharpe over PG strategy_trials) — a
    reported-not-gating column beside the family-deflated ``psr``. None (db
    down / degenerate series) is stored as NULL, never fabricated. ``data_root``
    is injectable so tests keep the rolling-ic sidecar mirror out of the repo.
    """
    return persist_strategy_series_point(
        db,
        model_id=sleeve_model_id(strategy),
        model_version=1,
        domain="options",
        metric_kind="psr",
        n_observations=int(n_observations),
        min_observations=MIN_OBSERVATIONS,
        window_anchor=window_anchor,
        window_days=WINDOW_DAYS,
        sim=True,
        psr=round_result.ic,
        dsr=dsr,
        low_sample=int(n_observations) < MIN_OBSERVATIONS,
        data_root=data_root,
    )
```

- [ ] **Step 5: Thread dsr through `scripts/write_options_sleeve_returns.py::run_once`**

Extend the research import at the top of the script:

```python
from sibyl.research.strategy_tournament import StrategyTournament, global_deflated_sharpe
```

Add the `data_root` parameter to `run_once`'s signature, after `family_size: int | None = None`:

```python
    family_size: int | None = None,
    data_root: Path = Path("data"),
```

The scoring loop currently reads:

```python
    for strategy, returns_path in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=returns_path, as_of=as_of, n_trials=n_trials
        )
        if rr is None or db is None:
            continue
        anchor = datetime.fromisoformat(as_of).replace(tzinfo=UTC)
        if persist_sleeve_point(
            db,
            strategy=strategy,
            round_result=rr,
            window_anchor=anchor,
            n_observations=rr.n_observations,
        ):
            points_written += 1
```

Change it to:

```python
    for strategy, returns_path in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=returns_path, as_of=as_of, n_trials=n_trials
        )
        if rr is None or db is None:
            continue
        # Phase-5 W1-B: GLOBAL-counter DSR beside the family-deflated PSR.
        # global_deflated_sharpe is fail-soft (None on any failure) by contract.
        dsr = global_deflated_sharpe(returns_path=returns_path, db=db)
        anchor = datetime.fromisoformat(as_of).replace(tzinfo=UTC)
        if persist_sleeve_point(
            db,
            strategy=strategy,
            round_result=rr,
            window_anchor=anchor,
            n_observations=rr.n_observations,
            dsr=dsr,
            data_root=data_root,
        ):
            points_written += 1
```

(`main()` needs no change — `data_root` defaults to `Path("data")`, the prod value.)

- [ ] **Step 6: Thread dsr through both paths of `scripts/write_python_strat_returns.py`**

Extend the import:

```python
from sibyl.research.strategy_tournament import (
    StrategyTournament,
    global_deflated_sharpe,
    probabilistic_sharpe_ratio,
    score_round_for_strategy_pnl,
)
```

In `run_vrp`, the persist block currently reads:

```python
    if db is not None:
        persist_strategy_series_point(
            db,
            model_id=VRP_MODEL_ID,
```

Change the first two lines to:

```python
    if db is not None:
        dsr = global_deflated_sharpe(returns_path=VRP_RETURNS, db=db)  # W1-B: fail-soft None
        persist_strategy_series_point(
            db,
            model_id=VRP_MODEL_ID,
```

and add `dsr=dsr,` on the line after `psr=rr.ic,` in that call.

In `run_mop`, replace:

```python
            psr=probabilistic_sharpe_ratio(rets, n_trials=max(1, n_trials)),
            dsr=None,  # n_trials-deflated PSR already; DSR is Phase 5
```

with:

```python
            psr=probabilistic_sharpe_ratio(rets, n_trials=max(1, n_trials)),
            dsr=global_deflated_sharpe(rets, db=db),  # W1-B: global-counter deflation
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/research/test_strategy_tournament.py tests/unit/trading/sleeves/test_scoring.py tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/scripts/test_write_python_strat_returns.py -q`
Expected: all PASS (the PSR refactor is behavior-preserving — the pre-existing PSR tests in `test_strategy_tournament.py` pin that).

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/research/strategy_tournament.py src/sibyl/trading/sleeves/scoring.py \
  scripts/write_options_sleeve_returns.py scripts/write_python_strat_returns.py \
  tests/unit/research/test_strategy_tournament.py tests/unit/trading/sleeves/test_scoring.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(flywheel): global-counter DSR beside the family-deflated PSR (Phase-5 W1-B)"
```

---

### Task 3: Nullable NBBO forward capture on the options trade log (W1-C)

Add NULLABLE `bid_cents` / `ask_cents` / `quote_ts` fields to every trade-log line so future fill-quality analysis has a quote reference. **Ground truth (verified at `135ad04d`):** at the OCaml fill site (`ocaml/lib/trading/trader.ml:862`, the `Trade_log.append` call in the `Ok filled` branch) the preflight `orderbooks` list AND `sig_` are both in scope — the data-quality gate ~55 lines above already does `List.find orderbooks ~f:(fun ob -> [%compare.equal: instrument] ob.instrument sig_.instrument)`. So the cheapest honest source is that same lookup: best-bid/best-ask/timestamp of the signal instrument's preflight book — NO new state plumbed through the trader (`Sibyl_contract.Instrument.orderbook` = `{ instrument; bids : level list; asks : level list; timestamp : Time_ns.t }`, `level = { price_cents : int; quantity : int }`, `instrument.ml:136-148`). An empty/absent book emits `Null` — honest absence, never a fabricated quote. The Python writer (`src/sibyl/execution/options_trade_log.py::append_trade_log_entry`, the proxy/FillTracker path) gains the same nullable fields; its existing callers pass nothing and get `null`.

`OptionsSleeveLedger.replay` / `load_trade_log` read entries via `dict.get(...)` and plain `json.loads` — unknown keys are already ignored (verified); a test pins that.

**Files:**
- Modify: `src/sibyl/execution/options_trade_log.py`
- Modify: `ocaml/lib/trading/trade_log.ml`
- Modify: `ocaml/lib/trading/trader.ml` (the one call site at ~:862)
- Modify: `ocaml/test/test_trade_log.ml`
- Create: `tests/unit/execution/test_options_trade_log.py`

**Interfaces:**
- Produces: trade-log JSONL lines carry three new nullable keys: `bid_cents: int | null`, `ask_cents: int | null`, `quote_ts: string | null` (ISO-8601-basic UTC on the OCaml side, free-form ISO string on the Python side). No consumer in this wave reads them (forward capture).
- Consumes: nothing from earlier tasks (independent; run order after Task 1 only because both touch sleeve tests' neighborhood).

- [ ] **Step 1: Write the failing Python tests**

Create `tests/unit/execution/test_options_trade_log.py`:

```python
"""Round-trip tests for the shared options trade-log writer (+ Phase-5 W1-C NBBO fields)."""

import json

from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, load_trade_log

_LEGS = [{"symbol": "SPY260821P00450000", "side": "sell", "qty": 2, "limit_price_cents": 185}]


def _append(path, **kw):
    append_trade_log_entry(
        path,
        request_id="r1",
        strategy="vrp_harvest",
        underlying="SPY",
        legs=_LEGS,
        status="filled",
        fill_price_cents=185,
        filled_quantity=2,
        order_id="o1",
        **kw,
    )


def test_quote_fields_default_null(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p)
    e = json.loads(p.read_text())
    assert e["bid_cents"] is None
    assert e["ask_cents"] is None
    assert e["quote_ts"] is None


def test_quote_fields_round_trip(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    e = json.loads(p.read_text())
    assert e["bid_cents"] == 180
    assert e["ask_cents"] == 190
    assert e["quote_ts"] == "2026-07-08T15:30:00.000000Z"


def test_ledger_replay_tolerates_quote_fields(tmp_path):
    # The sleeve replay reads via dict.get and must IGNORE the new keys.
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


def test_ledger_replay_tolerates_absent_quote_fields(tmp_path):
    # Pre-W1-C lines (no quote keys at all) keep replaying byte-identically.
    p = tmp_path / "t.jsonl"
    _append(p)
    entry = json.loads(p.read_text())
    for k in ("bid_cents", "ask_cents", "quote_ts"):
        entry.pop(k)
    p.write_text(json.dumps(entry) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/execution/test_options_trade_log.py -q`
Expected: FAIL — `TypeError: append_trade_log_entry() got an unexpected keyword argument 'bid_cents'` on the round-trip test, `KeyError: 'bid_cents'` on the default test.

- [ ] **Step 3: Implement the Python writer fields**

In `src/sibyl/execution/options_trade_log.py`, extend the signature (after `error: str | None = None`):

```python
    error: str | None = None,
    bid_cents: int | None = None,
    ask_cents: int | None = None,
    quote_ts: str | None = None,
) -> None:
```

and the entry dict (insert the three keys between `"order_id"` and `"error"`):

```python
        "order_id": order_id,
        # Phase-5 W1-C: nullable NBBO reference at write time (forward capture —
        # no consumer yet; null = quote honestly unknown, never fabricated).
        "bid_cents": bid_cents,
        "ask_cents": ask_cents,
        "quote_ts": quote_ts,
        "error": error,
```

Append one line to the module docstring: `Lines carry nullable bid_cents/ask_cents/quote_ts (Phase-5 W1-C forward NBBO capture; null = unknown).`

- [ ] **Step 4: Run the Python tests to verify they pass**

Run: `uv run pytest tests/unit/execution/test_options_trade_log.py tests/unit/trading/sleeves/ -q`
Expected: all PASS.

- [ ] **Step 5: Extend the OCaml tap (`trade_log.ml`) with an optional `?book`**

In `ocaml/lib/trading/trade_log.ml`, add a quote extractor above `append_to`:

```ocaml
(* Phase-5 W1-C: nullable NBBO capture. The preflight orderbook for the traded
   instrument is passed by the caller when in scope; an absent/empty book emits
   Null — honest absence, never a fabricated quote. *)
let quote_fields (book : Sibyl_contract.Instrument.orderbook option) :
    Yojson.Safe.t * Yojson.Safe.t * Yojson.Safe.t =
  match book with
  | None -> (`Null, `Null, `Null)
  | Some b ->
    let best (levels : Sibyl_contract.Instrument.level list) : Yojson.Safe.t =
      match levels with [] -> `Null | l :: _ -> `Int l.price_cents
    in
    let ts =
      (* Mirror Bridge.now_iso's format for a GIVEN Time_ns. *)
      Time_float.to_string_iso8601_basic
        (Time_ns.to_time_float_round_nearest b.timestamp)
        ~zone:Time_float.Zone.utc
    in
    (best b.bids, best b.asks, `String ts)
```

Change `append_to`'s signature to take the optional FIRST (so existing `~path ~strategy ~order` call sites stay valid and the optional is committed by the required labels):

```ocaml
let append_to ?book ~(path : string) ~(strategy : string)
    ~(order : Sibyl_contract.Instrument.order) : unit =
```

and inside, before building `json`:

```ocaml
      let bid_json, ask_json, quote_ts_json = quote_fields book in
```

then extend the `` `Assoc `` list (insert after the `"order_id"` pair, before `"error"`):

```ocaml
          ; "bid_cents", bid_json
          ; "ask_cents", ask_json
          ; "quote_ts", quote_ts_json
```

And thread it through the env-gated wrapper:

```ocaml
let append ?book ~(strategy : string) ~(order : Sibyl_contract.Instrument.order) : unit =
  match Lazy.force env_path with
  | None | Some "" -> ()
  | Some path -> append_to ?book ~path ~strategy ~order
```

Append to the module docstring header comment: `Phase-5 W1-C: lines carry nullable bid_cents/ask_cents/quote_ts from the caller's preflight orderbook (Null when no book is in scope).`

- [ ] **Step 6: Capture the preflight book at the trader fill site**

In `ocaml/lib/trading/trader.ml` the fill branch currently reads (at ~:858-862):

```ocaml
                 (* Phase-4 seed measurement: strategy-tagged placement → the
                    options trade log the per-strategy sleeve ledger replays.
                    Env-gated (SIBYL_DX_TRADE_LOG) + fail-soft — a no-op in
                    every deployment that does not set the variable. *)
                 Trade_log.append ~strategy:strategy.name ~order:filled;
```

Replace the `Trade_log.append` line with:

```ocaml
                 let book =
                   (* W1-C: same preflight-book lookup the data-quality gate uses
                      above — no new state through the trader. *)
                   List.find orderbooks ~f:(fun ob ->
                     [%compare.equal: instrument] ob.instrument sig_.instrument)
                 in
                 Trade_log.append ?book ~strategy:strategy.name ~order:filled;
```

(If `Time_ns.to_time_float_round_nearest` is somehow unavailable in the pinned Core, the equivalent spelling is `Time_ns.to_time_float_round_nearest_microsecond` — one of the two exists in every Core since v0.15; use whichever compiles. Both are round-to-float conversions of the same instant.)

- [ ] **Step 7: Extend the OCaml test**

In `ocaml/test/test_trade_log.ml`, append before the final `printf`:

```ocaml
  (* 5. Default (no book): the NBBO fields are present and Null. *)
  (match read_lines path with
   | line :: _ ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (Poly.equal (json |> member "bid_cents") `Null);
     assert (Poly.equal (json |> member "ask_cents") `Null);
     assert (Poly.equal (json |> member "quote_ts") `Null)
   | [] -> failwith "expected at least one line");
  (* 6. With ?book: best bid/ask + quote_ts captured; empty sides stay Null. *)
  let inst = (mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:1).instrument in
  let book : Sibyl_contract.Instrument.orderbook =
    { instrument = inst
    ; bids = [ { price_cents = 180; quantity = 5 }; { price_cents = 175; quantity = 9 } ]
    ; asks = [ { price_cents = 190; quantity = 7 } ]
    ; timestamp = Time_ns.now ()
    }
  in
  Sibyl_trading.Trade_log.append_to ~book ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2);
  (match List.last (read_lines path) with
   | Some line ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (json |> member "bid_cents" |> to_int = 180);
     assert (json |> member "ask_cents" |> to_int = 190);
     assert (String.length (json |> member "quote_ts" |> to_string) > 0)
   | None -> failwith "expected a last line");
  let empty_book : Sibyl_contract.Instrument.orderbook =
    { instrument = inst; bids = []; asks = []; timestamp = Time_ns.now () }
  in
  Sibyl_trading.Trade_log.append_to ~book:empty_book ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2);
  (match List.last (read_lines path) with
   | Some line ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (Poly.equal (json |> member "bid_cents") `Null);
     assert (Poly.equal (json |> member "ask_cents") `Null);
     assert (String.length (json |> member "quote_ts" |> to_string) > 0)
   | None -> failwith "expected a last line");
```

- [ ] **Step 8: Build + run the OCaml tests**

Run: `cd ocaml && eval $(opam env) && dune build && dune test 2>&1 | tail -20`
Expected: build clean; test output includes `test_trade_log: OK` (dune test exits 0).

- [ ] **Step 9: Cross-writer parity check (Python round-trips an OCaml-shaped line)**

Add to `tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py` — extend `_OCAML_LINE` with the three new keys so the golden fixture tracks the OCaml emitter, and pin tolerance:

```python
_OCAML_LINE_W1C = dict(
    _OCAML_LINE, bid_cents=180, ask_cents=190, quote_ts="2026-07-08 15:30:00.000000Z"
)


def test_ocaml_tap_line_with_nbbo_fields_replays(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE_W1C) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}
```

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py -q`
Expected: PASS.

- [ ] **Step 10: Commit**

```bash
git add src/sibyl/execution/options_trade_log.py ocaml/lib/trading/trade_log.ml \
  ocaml/lib/trading/trader.ml ocaml/test/test_trade_log.ml \
  tests/unit/execution/test_options_trade_log.py \
  tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py
git commit -m "feat(measurement): nullable NBBO capture on the options trade log (Phase-5 W1-C)"
```

---

### Task 4: `control_1n` — the equal-weight 1/N benchmark series (W1-D)

Every options sleeve is currently measured against zero-return. Build the honest yardstick: `control_1n` = the equal-WEIGHT mean of per-date daily returns across the 11-arm options family (10 OCaml sleeves + `vrp_harvest_paper`), on SHARED dates only, written in the r_strategies CONTRACT jsonl shape (`{"date","return"}` per line, ascending) and persisted as a `:sim` PSR point.

**Exclusion rules (panel-settled, each pinned by a test):**
- `control_1n` is NOT registered in PG `strategy_trials` (no n_trials increment), NOT a tournament challenger, and NOT in the manifest — so `family_size` (which only reads manifest rows, verified in `src/sibyl/trading/sleeves/manifest.py::family_size`) can never count it.
- It is never inside its own mean (automatic — computed FROM the 11) and the pre-registered flat-series injection must never create a `control_1n` sleeve.
- Its own PSR is persisted with `n_trials=1` (a benchmark is not a selected trial) and `dsr=None` (a control is not a hypothesis).

**File layout facts (verified):** the 10 OCaml sleeve returns live at `<out_dir>/ocaml_<strategy>.jsonl` (written by this script); `vrp_harvest_paper.jsonl` is written by the OTHER oneshot (`scripts/write_python_strat_returns.py`, 22:30 UTC) into the SAME production directory (`data/research/options_sleeve_returns/`) — read it if present, fail-soft absent.

**Files:**
- Modify: `scripts/write_options_sleeve_returns.py` (`compute_control_1n`, `run_once` control block + `control_stems` param, `main()` stem wiring)
- Test: `tests/unit/scripts/test_write_options_sleeve_returns.py`, `tests/unit/trading/sleeves/test_manifest.py`

**Interfaces:**
- Consumes (from Tasks 1-2, restated): `run_once(..., family_size: int | None = None, data_root: Path = Path("data"))`; `MIN_OBSERVATIONS = 30` and `WINDOW_DAYS = 90` in `sibyl.trading.sleeves.scoring`; `persist_strategy_series_point(db, *, model_id, model_version, domain, metric_kind, n_observations, min_observations, window_anchor, window_days, sim, psr=..., dsr=..., low_sample=..., data_root=...)` in `sibyl.monitoring.scoreboard`; `probabilistic_sharpe_ratio(returns, *, n_trials)` in `sibyl.research.strategy_tournament`.
- Produces: `CONTROL_MODEL_ID = "control_1n"`, `compute_control_1n(out_dir: Path, series_stems: list[str]) -> list[dict]` (returns the written rows), `run_once(..., control_stems: list[str] | None = None)`, the file `<out_dir>/control_1n.jsonl`, and a `"control_points"` key in the `run_once` summary. Task 5 pairs each sleeve against `<out_dir>/control_1n.jsonl` and reuses the `stems` local defined here.

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/scripts/test_write_options_sleeve_returns.py`:

```python
def _write_series(path, dates_returns):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps({"date": d, "return": r}) for d, r in dates_returns) + "\n"
    )


def test_compute_control_1n_shared_dates_equal_weight(tmp_path):
    from write_options_sleeve_returns import compute_control_1n

    out_dir = tmp_path / "returns"
    _write_series(
        out_dir / "ocaml_a.jsonl",
        [("2026-07-01", 0.01), ("2026-07-02", 0.02), ("2026-07-03", 0.03)],
    )
    _write_series(
        out_dir / "ocaml_b.jsonl",
        [("2026-07-02", -0.02), ("2026-07-03", 0.01)],  # no 07-01 -> dropped from control
    )
    rows = compute_control_1n(out_dir, ["ocaml_a", "ocaml_b", "vrp_harvest_paper"])
    # vrp file absent -> fail-soft skipped; SHARED dates of a∩b only.
    assert [r["date"] for r in rows] == ["2026-07-02", "2026-07-03"]
    assert rows[0]["return"] == 0.0  # (0.02 + -0.02) / 2
    assert rows[1]["return"] == 0.02  # (0.03 + 0.01) / 2
    assert all(r["n_strategies"] == 2 for r in rows)
    on_disk = [
        json.loads(x) for x in (out_dir / "control_1n.jsonl").read_text().splitlines() if x
    ]
    assert on_disk == rows


def test_compute_control_1n_no_series_writes_nothing(tmp_path):
    from write_options_sleeve_returns import compute_control_1n

    out_dir = tmp_path / "returns"
    out_dir.mkdir()
    assert compute_control_1n(out_dir, ["ocaml_a", "ocaml_b"]) == []
    assert not (out_dir / "control_1n.jsonl").exists()


class _CaptureDb:
    """Captures every execute; enough for persist_strategy_series_point."""

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))


def test_run_once_persists_control_point_with_sim_suffix_and_no_trials(tmp_path):
    """control_1n gets a :sim PSR point once >=30 shared dates accrue, and the
    oneshot NEVER touches strategy_trials for it (excluded from n_trials)."""
    out_dir = tmp_path / "returns"
    dates = []
    from datetime import date, timedelta

    d = date(2026, 3, 2)  # a Monday
    while len(dates) < 31:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += timedelta(days=1)
    _write_series(out_dir / "ocaml_a.jsonl", [(x, 0.001) for x in dates])
    _write_series(out_dir / "ocaml_b.jsonl", [(x, 0.003) for x in dates])

    async def _no_quotes(symbols):
        return {}

    db = _CaptureDb()
    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=db,
            control_stems=["ocaml_a", "ocaml_b"],
            data_root=tmp_path / "data",
        )
    )
    assert summary["control_points"] == 31
    control_inserts = [
        (sql, params)
        for sql, params in db.executed
        if params and str(params[0]).startswith("control_1n")
    ]
    assert len(control_inserts) == 1
    sql, params = control_inserts[0]
    assert "INSERT INTO model_performance_series" in sql
    assert params[0] == "control_1n:sim"  # the :sim discriminator IS the identity
    assert all("strategy_trials" not in sql for sql, _ in db.executed)  # never a trial


def test_pre_registered_injection_never_creates_a_control_sleeve(tmp_path):
    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion", "control_1n"],  # hostile input — must be ignored
        )
    )
    assert summary["sleeves_processed"] == ["dispersion"]
    assert not (tmp_path / "sleeves" / "options_control_1n.json").exists()
```

Append to `tests/unit/trading/sleeves/test_manifest.py`:

```python
def test_control_1n_is_not_a_manifest_row_so_family_size_cannot_count_it():
    """W1-D exclusion pin: family_size only reads manifest rows, and control_1n
    must never appear there — the 1/N benchmark is not a hypothesis."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    assert "control_1n" not in {r.name for r in rows}
    assert family_size(rows, domain="options") == 11  # unchanged by the control
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/trading/sleeves/test_manifest.py -q`
Expected: FAIL — `ImportError: cannot import name 'compute_control_1n'`, `run_once() got an unexpected keyword argument 'control_stems'`. (The manifest pin passes already — keep it; it is the drift gate.)

- [ ] **Step 3: Implement `compute_control_1n` + the `run_once` control block**

In `scripts/write_options_sleeve_returns.py`:

Add `import json` to the stdlib imports. Extend two existing import lines:

```python
from sibyl.monitoring.scoreboard import persist_strategy_series_point
from sibyl.research.strategy_tournament import (
    StrategyTournament,
    global_deflated_sharpe,
    probabilistic_sharpe_ratio,
)
from sibyl.trading.sleeves.scoring import (
    MIN_OBSERVATIONS,
    WINDOW_DAYS,
    persist_sleeve_point,
    score_sleeve,
)
```

Add below the `DEFAULT_STATE_PATH` constant:

```python
# Phase-5 W1-D: the 1/N benchmark. NEVER a manifest row, NEVER a strategy_trials
# row, NEVER a tournament challenger — it is the yardstick, not a hypothesis.
CONTROL_MODEL_ID = "control_1n"
```

Add the helper above `run_once`:

```python
def compute_control_1n(out_dir: Path, series_stems: list[str]) -> list[dict]:
    """Equal-weight mean of per-date returns across the family, SHARED dates only.

    Reads ``<out_dir>/<stem>.jsonl`` per stem (r_strategies CONTRACT shape);
    a missing/empty series is skipped fail-soft (an arm with no returns yet is
    simply not in the mean — its absence shrinks n_strategies, never fabricates
    a zero). Dates present in EVERY included series form the control's dates
    (a withheld day anywhere is withheld for the control too — a missing point,
    never a mislabeled one). Writes ``<out_dir>/control_1n.jsonl`` atomically;
    returns the rows written ([] -> nothing written).
    """
    series: list[dict[str, float]] = []
    for stem in series_stems:
        p = out_dir / f"{stem}.jsonl"
        if not p.exists():
            continue
        by_date: dict[str, float] = {}
        for i, line in enumerate(p.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                by_date[str(r["date"])] = float(r["return"])
            except (ValueError, KeyError, TypeError):
                logger.warning("control_1n: corrupt line %d in %s — skipped", i, p)
        if by_date:
            series.append(by_date)
    if not series:
        return []
    shared = sorted(set.intersection(*(set(s) for s in series)))
    rows = [
        {
            "date": d,
            "return": round(sum(s[d] for s in series) / len(series), 8),
            "n_strategies": len(series),
        }
        for d in shared
    ]
    if not rows:
        return []
    out = out_dir / f"{CONTROL_MODEL_ID}.jsonl"
    tmp = out.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    tmp.replace(out)
    return rows
```

Extend `run_once`'s signature (after `data_root: Path = Path("data")` from Task 2):

```python
    data_root: Path = Path("data"),
    control_stems: list[str] | None = None,
```

Guard the pre-registration injection. It currently reads:

```python
    for name in pre_registered or []:
        states.setdefault(name, SleeveState(strategy=name))
```

Change to:

```python
    for name in pre_registered or []:
        if name == CONTROL_MODEL_ID:
            continue  # the benchmark is never a sleeve (W1-D double-create guard)
        states.setdefault(name, SleeveState(strategy=name))
```

Then add the control block at the END of `run_once`, between `tournament.compute_leaderboard()` and the `return {` summary:

```python
    tournament.compute_leaderboard()

    # ── Phase-5 W1-D: control_1n — equal-weight 1/N benchmark over the family ──
    # Excluded from n_trials BY CONSTRUCTION: not a manifest row (family_size
    # can't count it), never registered in strategy_trials or the tournament,
    # its own PSR uses n_trials=1 and dsr=None (a benchmark is not a hypothesis).
    stems = control_stems if control_stems is not None else [f"ocaml_{s}" for s in sorted(states)]
    stems = [s for s in stems if s != CONTROL_MODEL_ID]  # never inside its own mean
    control_rows: list[dict] = []
    try:
        control_rows = compute_control_1n(out_dir, stems)
        if control_rows and db is not None:
            rets = [float(r["return"]) for r in control_rows]
            persist_strategy_series_point(
                db,
                model_id=CONTROL_MODEL_ID,
                model_version=1,
                domain="options",
                metric_kind="psr",
                n_observations=len(rets),
                min_observations=MIN_OBSERVATIONS,
                window_anchor=datetime.fromisoformat(str(control_rows[-1]["date"])).replace(
                    tzinfo=UTC
                ),
                window_days=WINDOW_DAYS,
                sim=True,
                psr=probabilistic_sharpe_ratio(rets, n_trials=1),
                dsr=None,  # a control is not a trial — never deflated, never counted
                low_sample=len(rets) < MIN_OBSERVATIONS,
                data_root=data_root,
            )
    except Exception:  # noqa: BLE001 — benchmark is observe-only, never the oneshot's exit
        logger.warning("control_1n: computation failed — control withheld today", exc_info=True)

    return {
        "sleeves_processed": processed,
        "sleeves_withheld": withheld,
        "rounds_scored": len(scored),
        "points_written": points_written,
        "control_points": len(control_rows),
    }
```

(Move the existing `tournament.compute_leaderboard()` line as shown; the old `return {...}` four-key dict is replaced by this five-key one.)

- [ ] **Step 4: Wire the family stems in `main()`**

In `main()`, the manifest block currently ends with `family = family_size(rows, domain="options")`. Extend it:

```python
    pre_registered: list[str] = []
    family: int | None = None
    control_stems: list[str] | None = None
    try:
        from sibyl.trading.sleeves.manifest import family_size, get_active, load_manifest

        rows = load_manifest()
        pre_registered = [r.name for r in get_active(rows, runner="ocaml", domain="options")]
        # DOMAIN-scoped PSR family: every ACTIVE options hypothesis (OCaml arms
        # + the Python vrp_harvest_paper tap — same tournament, same selection set).
        family = family_size(rows, domain="options")
        # W1-D: the control averages the SAME family. OCaml arms are written by
        # this script as ocaml_<name>.jsonl; python options arms (vrp_harvest_paper)
        # are written by write_python_strat_returns.py into the same directory —
        # read if present, fail-soft absent (compute_control_1n skips missing).
        control_stems = [f"ocaml_{r.name}" for r in get_active(rows, runner="ocaml", domain="options")] + [
            r.name for r in get_active(rows, runner="python", domain="options")
        ]
    except Exception:  # noqa: BLE001 — measurement oneshot is fail-soft off the hot path
        logger.warning(
            "strategy manifest unreadable — sleeve family falls back to traded sleeves",
            exc_info=True,
        )
```

and pass `control_stems=control_stems,` in the `run_once(...)` call inside `asyncio.run(...)`.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/trading/sleeves/test_manifest.py -q`
Expected: all PASS (including all pre-existing `run_once` tests — the control block is a no-op when no returns files exist).

- [ ] **Step 6: Commit**

```bash
git add scripts/write_options_sleeve_returns.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py \
  tests/unit/trading/sleeves/test_manifest.py
git commit -m "feat(flywheel): control_1n equal-weight benchmark series + :sim scoreboard point (Phase-5 W1-D)"
```

---

### Task 5: Paired test vs `control_1n` — circular block bootstrap + portal surface (W1-E)

Extend `src/sibyl/monitoring/scoreboard_pairs.py` with (1) a `block_len` knob on `PairedComparisonConfig`, (2) a `strategy_paired_daily(...)` matcher pairing per-DATE daily returns of a challenger sleeve vs `control_1n` from the returns JSONLs, and (3) a one-sided p-value = fraction of bootstrap mean-deltas ≤ 0. Daily strategy returns are autocorrelated, so the matched deltas are resampled via CIRCULAR block bootstrap (blocks of consecutive units in date order, wrap-around) instead of iid; default `block_len = max(3, round(n ** (1/3)))`. Persist a per-run JSON artifact (`data/research/paired_vs_control.json`) at the end of `write_options_sleeve_returns.run_once` (fail-soft), and surface it read-only at `/api/portal/paired-vs-control`. Entries with `n_obs < 30` carry `"published": false` (recorded, not published).

Verified conventions:
- `scoreboard_pairs.py` imports `numpy as np` and `logging` but NOT `json`/`Path` — add both.
- `PairedComparison` is a frozen dataclass; all fields from `n_legacy_rows_excluded` on have defaults, and every constructor call in the module is keyword-only — appending defaulted fields is safe.
- `bootstrap_mean_ci` lives in `scoreboard_metrics.py` (iid); the new block engine goes beside it. `DEFAULT_BOOTSTRAP_N=1000`, `DEFAULT_BOOTSTRAP_SEED=42`, `DEFAULT_CONFIDENCE=0.95`, `DEFAULT_MIN_N_FOR_CI=30`.
- Portal routes live inside `portal_routes.py::build_router(*, project_root: Path)`; the `require_role(Role.ANALYST)` + fail-soft-dict pattern is `/api/portal/feature-starvation` (~:5727). **A new route MUST be declared in `docs/api/portal_openapi.yaml`** (the `check_portal_api_drift.py` / `check_panes_against_routes.py` lint gates) — mirror the `/api/portal/measurement-health` entry (~:4044).

**Files:**
- Modify: `src/sibyl/monitoring/scoreboard_metrics.py` (`circular_block_bootstrap_means`)
- Modify: `src/sibyl/monitoring/scoreboard_pairs.py` (config knob, `p_value` field, `strategy_paired_daily`, `default_block_len`)
- Modify: `scripts/write_options_sleeve_returns.py` (`write_paired_artifact` + `run_once` hook)
- Modify: `src/sibyl/monitoring/portal_routes.py` (new route)
- Modify: `docs/api/portal_openapi.yaml` (new path entry)
- Test: `tests/unit/monitoring/test_scoreboard_pairs_strategy.py` (new), `tests/unit/monitoring/test_paired_vs_control_endpoint.py` (new), `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Consumes (from Task 4, restated): `CONTROL_MODEL_ID = "control_1n"`; `<out_dir>/control_1n.jsonl` in the CONTRACT shape; the `stems` local defined at the top of `run_once`'s control block (`stems = control_stems if control_stems is not None else [f"ocaml_{s}" for s in sorted(states)]`, control-filtered); `MIN_OBSERVATIONS = 30` imported in the script.
- Produces:
  - `scoreboard_metrics.circular_block_bootstrap_means(values, *, block_len: int, bootstrap_n=1000, seed=42) -> np.ndarray | None`
  - `scoreboard_pairs.default_block_len(n: int) -> int`; `PairedComparisonConfig.block_len: int | None = None`; `PairedComparison.p_value: float | None = None` (+ in `to_dict`); `STRATEGY_PAIRED_METRIC_KIND = "daily_return"`; `STRATEGY_CONTROL_ID = "control_1n"`;
  - `strategy_paired_daily(*, challenger_returns_path, control_returns_path, challenger_id, control_id="control_1n", domain="options", min_n=30, config=None) -> PairedComparison`
  - `write_paired_artifact(out_dir: Path, artifact_path: Path, stems: list[str], as_of: str) -> dict | None` in the script; the artifact `data/research/paired_vs_control.json`; `GET /api/portal/paired-vs-control`.

- [ ] **Step 1: Write the failing matcher/bootstrap tests**

Create `tests/unit/monitoring/test_scoreboard_pairs_strategy.py`:

```python
"""Phase-5 W1-E: circular block bootstrap + the strategy_paired_daily matcher."""

from __future__ import annotations

import json

import numpy as np

from sibyl.monitoring.scoreboard_metrics import circular_block_bootstrap_means
from sibyl.monitoring.scoreboard_pairs import (
    SELF_COMPARISON_REASON,
    PairedComparisonConfig,
    default_block_len,
    strategy_paired_daily,
)


def _write_returns(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _series(dates_returns):
    return [{"date": d, "return": r} for d, r in dates_returns]


class TestCircularBlockBootstrap:
    def test_deterministic_via_seed(self):
        v = np.arange(20, dtype=float)
        a = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=200, seed=7)
        b = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=200, seed=7)
        assert a is not None and b is not None
        assert np.array_equal(a, b)

    def test_wraps_and_is_a_mean_of_real_values(self):
        v = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        means = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=500, seed=1)
        assert means is not None and means.shape == (500,)
        # every replicate is a mean of n REAL (wrapped) values -> bounded
        assert means.min() >= v.min() and means.max() <= v.max()
        assert abs(float(means.mean()) - float(v.mean())) < 0.5

    def test_degenerate_is_none(self):
        assert circular_block_bootstrap_means(np.array([1.0]), block_len=3) is None
        assert circular_block_bootstrap_means(np.array([1.0, 2.0]), block_len=0) is None

    def test_block_len_longer_than_series_is_clamped(self):
        v = np.array([1.0, 2.0, 3.0])
        means = circular_block_bootstrap_means(v, block_len=99, bootstrap_n=50, seed=3)
        assert means is not None and means.shape == (50,)


class TestDefaultBlockLen:
    def test_panel_policy_max_3_cuberoot(self):
        assert default_block_len(8) == 3  # floored at 3
        assert default_block_len(27) == 3
        assert default_block_len(64) == 4
        assert default_block_len(1000) == 10


class TestStrategyPairedDaily:
    def _paths(self, tmp_path, chall, ctrl):
        cp = tmp_path / "ocaml_x.jsonl"
        kp = tmp_path / "control_1n.jsonl"
        _write_returns(cp, chall)
        _write_returns(kp, ctrl)
        return cp, kp

    def test_pairs_on_shared_dates_only(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01) for d in dates]),
            _series([(d, 0.0) for d in dates[2:]]),  # 2 challenger-only dates dropped
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.n_matched == 8
        assert out.match_key == ("date",)
        assert out.metric_kind == "daily_return"
        assert out.higher_is_better is True

    def test_positive_edge_has_small_one_sided_p(self, tmp_path):
        dates = [f"2026-{m:02d}-{d:02d}" for m in (3, 4) for d in range(1, 29)]  # 56 units
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01 + 0.001 * (i % 3)) for i, d in enumerate(dates)]),
            _series([(d, 0.0) for d in dates]),
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.sufficient is True
        assert out.mean_delta is not None and out.mean_delta > 0
        assert out.p_value is not None and out.p_value < 0.05
        assert out.delta_ci_low is not None and out.delta_ci_low > 0

    def test_below_min_n_is_recorded_but_insufficient(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]  # 10 < 30
        cp, kp = self._paths(
            tmp_path, _series([(d, 0.01) for d in dates]), _series([(d, 0.0) for d in dates])
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.sufficient is False and out.low_sample is True
        assert out.mean_delta is not None  # descriptive stats still recorded
        assert out.p_value is not None

    def test_self_comparison_refused(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]
        cp, kp = self._paths(
            tmp_path, _series([(d, 0.01) for d in dates]), _series([(d, 0.0) for d in dates])
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="control_1n"
        )
        assert out.sufficient is False
        assert out.verdict_inputs["reason"] == SELF_COMPARISON_REASON

    def test_block_len_config_override_and_default_policy(self, tmp_path):
        dates = [f"2026-{m:02d}-{d:02d}" for m in (3, 4) for d in range(1, 29)]  # n=56
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01) for d in dates]),
            _series([(d, 0.0) for d in dates]),
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.verdict_inputs["block_len"] == default_block_len(56)
        out5 = strategy_paired_daily(
            challenger_returns_path=cp,
            control_returns_path=kp,
            challenger_id="ocaml_x",
            config=PairedComparisonConfig(block_len=5),
        )
        assert out5.verdict_inputs["block_len"] == 5

    def test_missing_files_are_insufficient_not_a_crash(self, tmp_path):
        out = strategy_paired_daily(
            challenger_returns_path=tmp_path / "absent.jsonl",
            control_returns_path=tmp_path / "also_absent.jsonl",
            challenger_id="ocaml_x",
        )
        assert out.sufficient is False and out.n_matched == 0
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/monitoring/test_scoreboard_pairs_strategy.py -q`
Expected: FAIL — `ImportError: cannot import name 'circular_block_bootstrap_means'` / `'strategy_paired_daily'`.

- [ ] **Step 3: Implement the block-bootstrap engine in `scoreboard_metrics.py`**

Add directly below `bootstrap_mean_ci`:

```python
def circular_block_bootstrap_means(
    values: np.ndarray,
    *,
    block_len: int,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> "np.ndarray | None":
    """Bootstrap MEANS via circular block resampling (Phase-5 W1-E).

    iid resampling destroys the short-range autocorrelation of daily strategy
    returns, understating the CI. Each replicate concatenates ceil(n/block_len)
    blocks of ``block_len`` CONSECUTIVE values starting at uniform positions,
    wrapping around the end (circular), truncated to n, then takes the mean.
    ``values`` MUST already be in unit (date) order — order is the signal here.
    Returns the (bootstrap_n,) means array (callers derive CI percentiles AND
    the one-sided p from the same draws), or None for <2 finite values /
    block_len < 1. block_len longer than the series is clamped to n.
    Deterministic via ``seed``.
    """
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    n = v.size
    if n < 2 or block_len < 1:
        return None
    b = min(int(block_len), n)
    n_blocks = -(-n // b)  # ceil
    rng = np.random.RandomState(seed)
    offsets = np.arange(b)
    means = np.empty(bootstrap_n)
    for i in range(bootstrap_n):
        starts = rng.randint(0, n, size=n_blocks)
        take = ((starts[:, None] + offsets[None, :]) % n).ravel()[:n]
        means[i] = v[take].mean()
    return means
```

- [ ] **Step 4: Implement the matcher in `scoreboard_pairs.py`**

Imports: add `import json` and `from pathlib import Path` to the stdlib imports; extend the `scoreboard_metrics` import block with `circular_block_bootstrap_means`.

Add to `_HIGHER_IS_BETTER` (a daily-return delta is higher-is-better):

```python
    "daily_return": True,
```

Extend `PairedComparisonConfig` with one field (+ docstring line "``block_len`` (Phase-5 W1-E): circular-block-bootstrap block length for autocorrelated per-DATE units; None → the matcher's ``default_block_len(n)`` policy."):

```python
    max_ci_halfwidth: float | None = None
    block_len: int | None = None
```

Extend `PairedComparison`: insert after `n_legacy_rows_excluded: int = 0` (before `verdict_inputs`):

```python
    # Phase-5 W1-E (strategy matcher): one-sided p = fraction of bootstrap
    # mean-deltas <= 0 (small = the challenger's edge over the control is
    # unlikely to be resampling luck). None for the matchers that don't set it.
    p_value: float | None = None
```

and add `"p_value": self.p_value,` to `to_dict()` (after the `"delta_ci_high"` entry).

Append the new section at the END of the module:

```python
# ---------------------------------------------------------------------------
# Phase-5 W1-E — continuous-PnL strategies: per-DATE paired daily returns
# vs the 1/N control (file-based; the returns JSONLs are the SoT here,
# not model_performance_series — marginal PSR rows are not pairable units).
# ---------------------------------------------------------------------------

STRATEGY_PAIRED_METRIC_KIND = "daily_return"
STRATEGY_CONTROL_ID = "control_1n"
_STRATEGY_MATCH_KEY = ("date",)


def default_block_len(n: int) -> int:
    """Panel-settled block-length policy: max(3, round(n ** (1/3)))."""
    return max(3, round(n ** (1.0 / 3.0)))


def _load_daily_returns(path: Path | str) -> dict[str, float]:
    """{date -> return} from a returns JSONL (r_strategies CONTRACT shape).

    Fail-soft {} on a missing/unreadable file; a corrupt line is skipped (the
    matcher then honestly reports fewer matched units, never a guessed one).
    """
    p = Path(path)
    if not p.exists():
        return {}
    out: dict[str, float] = {}
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            out[str(r["date"])] = float(r["return"])
        except (ValueError, KeyError, TypeError):
            continue
    return out


def strategy_paired_daily(
    *,
    challenger_returns_path: Path | str,
    control_returns_path: Path | str,
    challenger_id: str,
    control_id: str = STRATEGY_CONTROL_ID,
    domain: str = "options",
    min_n: int = DEFAULT_MIN_N_FOR_CI,
    config: PairedComparisonConfig | None = None,
) -> PairedComparison:
    """Per-DATE paired daily-return comparison: challenger sleeve vs the 1/N control.

    The unit is a shared DATE (both series emitted a return that day — a
    withheld day on either side drops the unit, never guesses it). Delta =
    challenger − control (higher-is-better). The mean-delta CI and the
    one-sided p-value (fraction of bootstrap mean-deltas <= 0) come from the
    SAME circular-block-bootstrap draws — daily returns are autocorrelated, so
    iid resampling would understate both. block_len: ``config.block_len`` when
    set, else ``default_block_len(n_matched)``.

    ``n_matched < min_n`` → ``sufficient=False`` + ``low_sample=True`` but the
    descriptive stats are still recorded (the artifact publishes them with
    ``published: false``). Self-comparison (challenger_id == control_id) is
    refused with the module's standard INSUFFICIENT shape. Observe-only:
    nothing reads this to gate or disable anything in wave 1.
    """
    config = config or PairedComparisonConfig()
    if challenger_id == control_id:
        logger.warning(
            "strategy_paired_daily SELF-COMPARISON refused: %s vs itself", challenger_id
        )
        return _insufficient(
            domain=domain,
            metric_kind=STRATEGY_PAIRED_METRIC_KIND,
            higher_is_better=True,
            challenger_id=challenger_id,
            challenger_version=1,
            incumbent_id=control_id,
            incumbent_version=1,
            match_key=_STRATEGY_MATCH_KEY,
            n_matched=0,
            n_dropped=0,
            min_n=min_n,
            reason=SELF_COMPARISON_REASON,
        )
    chall = _load_daily_returns(challenger_returns_path)
    ctrl = _load_daily_returns(control_returns_path)
    shared = sorted(set(chall) & set(ctrl))
    deltas = np.asarray([chall[d] - ctrl[d] for d in shared], dtype=float)
    n_matched = int(deltas.size)
    if n_matched < 2:
        return _insufficient(
            domain=domain,
            metric_kind=STRATEGY_PAIRED_METRIC_KIND,
            higher_is_better=True,
            challenger_id=challenger_id,
            challenger_version=1,
            incumbent_id=control_id,
            incumbent_version=1,
            match_key=_STRATEGY_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=0,
            min_n=min_n,
        )
    block_len = config.block_len if config.block_len is not None else default_block_len(n_matched)
    means = circular_block_bootstrap_means(
        deltas,
        block_len=block_len,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
    )
    mean_delta = float(deltas.mean())
    if means is None:
        ci_low: float | None = None
        ci_high: float | None = None
        p_value: float | None = None
    else:
        alpha = 1 - config.confidence
        ci_low = float(np.percentile(means, 100 * alpha / 2))
        ci_high = float(np.percentile(means, 100 * (1 - alpha / 2)))
        p_value = float((means <= 0.0).mean())
    sufficient = n_matched >= min_n
    low_sample = not sufficient
    if (
        config.max_ci_halfwidth is not None
        and ci_low is not None
        and ci_high is not None
        and (ci_high - ci_low) / 2 > config.max_ci_halfwidth
    ):
        low_sample = True
    verdict_inputs = {
        "n_matched": n_matched,
        "mean_delta": mean_delta,
        "delta_ci_low": ci_low,
        "delta_ci_high": ci_high,
        "p_value": p_value,
        "block_len": block_len,
        "low_sample": low_sample,
        "sufficient": sufficient,
        "min_n": min_n,
    }
    return PairedComparison(
        domain=domain,
        metric_kind=STRATEGY_PAIRED_METRIC_KIND,
        higher_is_better=True,
        challenger_id=challenger_id,
        challenger_version=1,
        incumbent_id=control_id,
        incumbent_version=1,
        match_key=_STRATEGY_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=0,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=sufficient,
        min_n=min_n,
        p_value=p_value,
        verdict_inputs=verdict_inputs,
    )
```

Run: `uv run pytest tests/unit/monitoring/test_scoreboard_pairs_strategy.py tests/unit/monitoring/test_scoreboard_pairs.py tests/unit/monitoring/test_scoreboard_pairs_ledger.py -q`
Expected: all PASS (the two pre-existing pairs suites prove the added fields didn't disturb the equities/crypto matchers).

- [ ] **Step 5: Write + wire the artifact in the sleeves oneshot**

Failing test first — append to `tests/unit/scripts/test_write_options_sleeve_returns.py`. It uses the `_write_series` helper Task 4 added to this same file; if it is not present yet, add it verbatim:

```python
def _write_series(path, dates_returns):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps({"date": d, "return": r}) for d, r in dates_returns) + "\n"
    )
```

```python
def test_run_once_writes_paired_vs_control_artifact(tmp_path):
    out_dir = tmp_path / "returns"
    dates = []
    from datetime import date, timedelta

    d = date(2026, 3, 2)
    while len(dates) < 40:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += timedelta(days=1)
    _write_series(out_dir / "ocaml_a.jsonl", [(x, 0.002) for x in dates])
    _write_series(out_dir / "ocaml_b.jsonl", [(x, -0.001) for x in dates[:10]])  # short arm

    async def _no_quotes(symbols):
        return {}

    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=None,
            control_stems=["ocaml_a", "ocaml_b"],
        )
    )
    artifact = json.loads((tmp_path / "paired_vs_control.json").read_text())
    assert artifact["control"] == "control_1n"
    a = artifact["strategies"]["ocaml_a"]
    # control exists only on the 10 SHARED dates -> both arms pair on 10 units
    assert a["n_obs"] == 10 and a["published"] is False  # 10 < 30 -> recorded, not published
    assert set(a) >= {"delta_mean", "ci_low", "ci_high", "p_value", "n_obs", "block_len"}
    assert "control_1n" not in artifact["strategies"]  # never paired against itself
```

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py -q` → Expected: the new test FAILS (`FileNotFoundError: ... paired_vs_control.json`).

Implement in `scripts/write_options_sleeve_returns.py`. Add above `run_once`:

```python
def write_paired_artifact(
    out_dir: Path, artifact_path: Path, stems: list[str], as_of: str
) -> dict[str, Any] | None:
    """data/research/paired_vs_control.json — per-strategy paired delta vs control_1n.

    Circular-block-bootstrap paired test (scoreboard_pairs.strategy_paired_daily).
    Entries below the 30-obs floor are RECORDED with published=false — the
    number exists, the claim doesn't (ADR-021). Fail-soft per strategy.
    Returns the payload, or None when there is no control series yet.
    """
    control_path = out_dir / f"{CONTROL_MODEL_ID}.jsonl"
    if not control_path.exists():
        return None
    from sibyl.monitoring.scoreboard_pairs import strategy_paired_daily

    strategies: dict[str, Any] = {}
    for stem in stems:
        if stem == CONTROL_MODEL_ID:
            continue
        p = out_dir / f"{stem}.jsonl"
        if not p.exists():
            continue
        try:
            cmp_ = strategy_paired_daily(
                challenger_returns_path=p,
                control_returns_path=control_path,
                challenger_id=stem,
            )
        except Exception:  # noqa: BLE001 — one bad series must not starve the artifact
            logger.warning("paired-vs-control: %s failed — skipped", stem, exc_info=True)
            continue
        strategies[stem] = {
            "delta_mean": cmp_.mean_delta,
            "ci_low": cmp_.delta_ci_low,
            "ci_high": cmp_.delta_ci_high,
            "p_value": cmp_.p_value,
            "n_obs": cmp_.n_matched,
            "block_len": cmp_.verdict_inputs.get("block_len"),
            "published": cmp_.n_matched >= MIN_OBSERVATIONS,
        }
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "as_of": as_of,
        "control": CONTROL_MODEL_ID,
        "min_publish_obs": MIN_OBSERVATIONS,
        "strategies": strategies,
    }
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = artifact_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(artifact_path)
    return payload
```

Then in `run_once`, directly AFTER the Task-4 control block's `except ... logger.warning("control_1n: ...")` and BEFORE the `return {` summary, insert (note it reuses the `stems` local Task 4 defined *before* its try, so it is always bound):

```python
    # ── Phase-5 W1-E: paired-vs-control artifact (observe-only, fail-soft) ──
    try:
        write_paired_artifact(out_dir, out_dir.parent / "paired_vs_control.json", stems, as_of)
    except Exception:  # noqa: BLE001 — observe-only artifact, never the oneshot's exit
        logger.warning("paired-vs-control artifact failed — skipped", exc_info=True)
```

(Production path: `out_dir` defaults to `data/research/options_sleeve_returns`, so `out_dir.parent / "paired_vs_control.json"` = `data/research/paired_vs_control.json`.)

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py -q` → Expected: all PASS.

- [ ] **Step 6: Portal endpoint + OpenAPI declaration**

Failing test first — create `tests/unit/monitoring/test_paired_vs_control_endpoint.py` (mirrors `test_measurement_health_endpoint.py`'s TestClient pattern):

```python
"""Endpoint test for ``/api/portal/paired-vs-control`` (read-only, fail-soft)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


def _make_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    return TestClient(create_app(project_root))


def test_no_artifact_is_no_data_not_500(project_root, monkeypatch):
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/paired-vs-control")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "no_data"
    assert body["strategies"] == {}


def test_artifact_is_served_verbatim(project_root, monkeypatch):
    (project_root / "data" / "research").mkdir(parents=True)
    payload = {
        "generated_at": "2026-07-08T22:20:00+00:00",
        "as_of": "2026-07-08",
        "control": "control_1n",
        "min_publish_obs": 30,
        "strategies": {
            "ocaml_dispersion": {
                "delta_mean": 0.0004,
                "ci_low": -0.0001,
                "ci_high": 0.0009,
                "p_value": 0.07,
                "n_obs": 41,
                "block_len": 3,
                "published": True,
            }
        },
    }
    (project_root / "data" / "research" / "paired_vs_control.json").write_text(
        json.dumps(payload)
    )
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/paired-vs-control")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["strategies"]["ocaml_dispersion"]["p_value"] == 0.07


def test_corrupt_artifact_is_error_not_500(project_root, monkeypatch):
    (project_root / "data" / "research").mkdir(parents=True)
    (project_root / "data" / "research" / "paired_vs_control.json").write_text("{not json")
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/paired-vs-control")
    assert r.status_code == 200
    assert r.json()["status"] == "error"
```

Run: `uv run pytest tests/unit/monitoring/test_paired_vs_control_endpoint.py -q` → Expected: FAIL (404 → status_code assertion).

Implement in `src/sibyl/monitoring/portal_routes.py`, inside `build_router`, directly after the `/api/portal/measurement-health` route function:

```python
    @router.get("/api/portal/paired-vs-control")
    async def api_portal_paired_vs_control(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Phase-5 W1-E: per-strategy paired daily-return delta vs control_1n.

        Read-only view of ``data/research/paired_vs_control.json`` (written
        fail-soft by scripts/write_options_sleeve_returns.py). Entries with
        n_obs < 30 carry ``published: false`` — recorded, not published.
        Observe-only; never gates or mutates anything.
        """
        path = project_root / "data" / "research" / "paired_vs_control.json"
        if not path.is_file():
            return {
                "status": "no_data",
                "detail": (
                    "no paired_vs_control.json yet — accrues once the options "
                    "sleeves + control_1n have overlapping return dates"
                ),
                "strategies": {},
            }
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError) as exc:  # honest error, never 500 the page
            logger.warning("paired-vs-control: read failed: %s", exc)
            return {"status": "error", "detail": str(exc), "strategies": {}}
        return {"status": "ok", **payload}
```

Declare it in `docs/api/portal_openapi.yaml`, inserted directly after the `/api/portal/measurement-health` block (~line 4044-4067), same indentation:

```yaml
  /api/portal/paired-vs-control:
    get:
      tags: [portal]
      summary: Paired daily-return delta of each options sleeve vs the 1/N control (Phase-5 W1)
      description: |
        Read-only view of data/research/paired_vs_control.json — per-strategy
        {delta_mean, ci_low, ci_high, p_value, n_obs, block_len, published}
        from a per-DATE paired comparison of each sleeve's daily returns vs the
        equal-weight control_1n benchmark. CI and the one-sided p-value
        (fraction of bootstrap mean-deltas <= 0) come from the same CIRCULAR
        block bootstrap (block_len = max(3, round(n^(1/3))) by default) —
        daily returns are autocorrelated, iid resampling would understate both.
        Entries with n_obs < 30 carry published=false (recorded, not
        published). Written fail-soft by scripts/write_options_sleeve_returns.py;
        observe-only — nothing gates on it in wave 1.
      responses:
        '200':
          description: ok
          content:
            application/json:
              schema: { type: object, additionalProperties: true }
```

- [ ] **Step 7: Run the endpoint tests + the drift gates**

Run: `uv run pytest tests/unit/monitoring/test_paired_vs_control_endpoint.py -q`
Expected: 3 PASS.

Run: `uv run python scripts/check_panes_against_routes.py && uv run python scripts/check_portal_api_drift.py`
Expected: both exit 0 (no undeclared route, no orphan pane URL).

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/monitoring/scoreboard_metrics.py src/sibyl/monitoring/scoreboard_pairs.py \
  scripts/write_options_sleeve_returns.py src/sibyl/monitoring/portal_routes.py \
  docs/api/portal_openapi.yaml \
  tests/unit/monitoring/test_scoreboard_pairs_strategy.py \
  tests/unit/monitoring/test_paired_vs_control_endpoint.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(measurement): paired-vs-control circular block bootstrap + portal endpoint (Phase-5 W1-E)"
```

---

### Task 6: Structured kill criteria + observe-only evaluator (W1-F)

The manifest's `kill_criteria` is prose only — nothing can *evaluate* it. Give it typed teeth without giving it hands: three OPTIONAL typed fields per row (`psr_floor`, `kill_min_obs`, `max_drawdown_pct`), a fail-closed loader extension, a backfill of the active rows from their own prose, and a pure `evaluate_kill()` called observe-only at the end of the sleeves oneshot. It logs a WARNING and writes `data/research/kill_recommendations.json`. **It NEVER disables anything** (ADR-005: turning a strategy off is the operator flipping the manifest row to `excluded`).

**Prose interpretation (READ from `configs/strategy_manifest.toml`, implement exactly, document):**
- The 10 OCaml options rows all say: `"PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"` → `psr_floor = 0.2`, `kill_min_obs = 60`, `max_drawdown_pct = 20.0`.
- `vrp_harvest_paper` says `"PSR < 0.2 after 60 daily obs -> ..."` — **no drawdown clause** → `psr_floor = 0.2`, `kill_min_obs = 60`, NO `max_drawdown_pct` (typed fields must not invent a criterion the prose never pre-registered).
- `futures_tsmom_mop` says `"PSR < 0.2 after 60 daily obs, or PSR persistently below futures_paper_book:sim over 90d -> ..."` → `psr_floor = 0.2`, `kill_min_obs = 60`, NO `max_drawdown_pct`. (The "persistently below the vanilla book" clause stays prose-only this wave — it needs the paired machinery, not a scalar field.)
- **Drawdown semantics**: "drawdown > 20% of the $10k base" = peak-to-trough drawdown on the NAV series (running peak seeded at `CAPITAL_BASE_CENTS` = 1_000_000, so a sleeve that only ever fell from its $10k start still shows its true drawdown), with the *threshold denominated in the base*: kill-relevant when `max(peak − nav) > max_drawdown_pct/100 × CAPITAL_BASE_CENTS` (integer-cents comparison). For a flat-start sleeve this is exactly "floor NAV < 800_000"; after gains it is peak-adjusted. The prose stays in every row.
- PSR floor applies ONLY when `n_obs >= kill_min_obs`.

**Files:**
- Modify: `src/sibyl/trading/sleeves/manifest.py` (3 optional `ManifestRow` fields + fail-closed parsing)
- Modify: `configs/strategy_manifest.toml` (backfill the 12 active rows)
- Create: `src/sibyl/trading/sleeves/kill_criteria.py`
- Modify: `scripts/write_options_sleeve_returns.py` (`kill_rows` param + observe-only block in `run_once`; `main()` wiring)
- Test: `tests/unit/trading/sleeves/test_kill_criteria.py` (new), `tests/unit/trading/sleeves/test_manifest.py`, `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Consumes (restated): `ManifestRow` (frozen dataclass, fields end `... kill_criteria: str, reason: str = ""`); `CAPITAL_BASE_CENTS = 1_000_000` in `options_sleeve.py`; `run_once`'s Task-2/4/5 signature (`..., data_root: Path = Path("data"), control_stems: list[str] | None = None`); the per-sleeve NAV history files `<sleeves_dir>/history_<strategy>.jsonl` (lines `{"date": ..., "nav_cents": int}`); the Task-5 paired-artifact block at the end of `run_once`.
- Produces:
  - `ManifestRow.psr_floor: float | None = None`, `.kill_min_obs: int | None = None`, `.max_drawdown_pct: float | None = None` (appended AFTER `reason` so positional constructions keep working).
  - `kill_criteria.KillVerdict(strategy, kill_recommended, reasons, psr, n_obs, drawdown_cents, drawdown_pct_of_base)` (frozen dataclass) and `evaluate_kill(row: ManifestRow, nav_history_cents: list[int], *, psr: float | None, n_obs: int) -> KillVerdict`.
  - `run_once(..., kill_rows: dict[str, ManifestRow] | None = None)`, the artifact `data/research/kill_recommendations.json`, and a `"kill_recommended": [names]` summary key.

- [ ] **Step 1: Write the failing evaluator + loader tests**

Create `tests/unit/trading/sleeves/test_kill_criteria.py`:

```python
"""Phase-5 W1-F: structured kill criteria — pure evaluator, observe-only."""

from sibyl.trading.sleeves.kill_criteria import KillVerdict, evaluate_kill
from sibyl.trading.sleeves.manifest import ManifestRow


def _row(**kw) -> ManifestRow:
    base = dict(
        name="dispersion",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base",
        reason="",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )
    base.update(kw)
    return ManifestRow(**base)


def test_drawdown_from_the_base_triggers():
    # fell to 790_000 from the $10k start: dd = 210_000 = 21% of base > 20%
    v = evaluate_kill(_row(), [1_000_000, 900_000, 790_000], psr=None, n_obs=2)
    assert v.kill_recommended is True
    assert any("drawdown" in r for r in v.reasons)
    assert v.drawdown_cents == 210_000


def test_drawdown_is_peak_to_trough_base_denominated():
    # ran up to 1_300_000 then fell to 1_090_000: dd = 210_000 = 21% of the
    # $10k BASE (the prose's denominator), even though NAV never went below par.
    v = evaluate_kill(_row(), [1_000_000, 1_300_000, 1_090_000], psr=None, n_obs=2)
    assert v.kill_recommended is True
    assert v.drawdown_cents == 210_000


def test_drawdown_under_threshold_does_not_trigger():
    v = evaluate_kill(_row(), [1_000_000, 850_000], psr=None, n_obs=1)  # 15% < 20%
    assert v.kill_recommended is False and v.reasons == []


def test_psr_floor_applies_only_after_kill_min_obs():
    assert evaluate_kill(_row(), [1_000_000], psr=0.1, n_obs=59).kill_recommended is False
    v = evaluate_kill(_row(), [1_000_000], psr=0.1, n_obs=60)
    assert v.kill_recommended is True
    assert any("PSR" in r for r in v.reasons)


def test_psr_none_never_triggers_the_floor():
    assert evaluate_kill(_row(), [1_000_000], psr=None, n_obs=200).kill_recommended is False


def test_absent_typed_fields_never_kill():
    row = _row(psr_floor=None, kill_min_obs=None, max_drawdown_pct=None)
    v = evaluate_kill(row, [1_000_000, 100_000], psr=0.01, n_obs=500)
    assert v.kill_recommended is False  # untyped rows are prose-only — no evaluation


def test_no_drawdown_field_skips_drawdown_only():
    # vrp_harvest_paper shape: PSR clause typed, drawdown clause never pre-registered.
    row = _row(max_drawdown_pct=None)
    assert evaluate_kill(row, [1_000_000, 100_000], psr=None, n_obs=10).kill_recommended is False
    assert evaluate_kill(row, [1_000_000, 100_000], psr=0.1, n_obs=60).kill_recommended is True


def test_verdict_is_a_record_not_an_action():
    v = evaluate_kill(_row(), [1_000_000, 700_000], psr=0.1, n_obs=90)
    assert isinstance(v, KillVerdict)
    assert v.kill_recommended is True and len(v.reasons) == 2  # both clauses tripped
    assert v.n_obs == 90 and v.psr == 0.1
```

Append to `tests/unit/trading/sleeves/test_manifest.py`:

```python
# --- Phase-5 W1-F: typed kill-criteria fields (optional, fail-closed types) ---

_KILL_FIELDS = "\npsr_floor = 0.2\nkill_min_obs = 60\nmax_drawdown_pct = 20.0\n"


def test_kill_fields_parse_when_present(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW + _KILL_FIELDS))
    assert rows[0].psr_floor == 0.2
    assert rows[0].kill_min_obs == 60
    assert rows[0].max_drawdown_pct == 20.0


def test_kill_fields_default_none_when_absent(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW))
    assert rows[0].psr_floor is None
    assert rows[0].kill_min_obs is None
    assert rows[0].max_drawdown_pct is None


def test_kill_fields_bad_types_fail_closed(tmp_path):
    with pytest.raises(ManifestError, match="psr_floor"):
        load_manifest(_write(tmp_path, _VALID_ROW + '\npsr_floor = "high"\n'))
    with pytest.raises(ManifestError, match="kill_min_obs"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nkill_min_obs = true\n"))
    with pytest.raises(ManifestError, match="kill_min_obs"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nkill_min_obs = 0\n"))
    with pytest.raises(ManifestError, match="max_drawdown_pct"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nmax_drawdown_pct = 0\n"))


def test_checked_in_manifest_kill_fields_backfilled():
    """Drift gate: the 12 active rows carry typed fields matching THEIR OWN prose.
    The two Python rows' prose has NO drawdown clause — the typed field must not
    invent one."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = get_active(rows)
    assert all(r.psr_floor == 0.2 for r in active)
    assert all(r.kill_min_obs == 60 for r in active)
    ocaml_rows = [r for r in active if r.runner == "ocaml"]
    assert len(ocaml_rows) == 10
    assert all(r.max_drawdown_pct == 20.0 for r in ocaml_rows)
    python_rows = [r for r in active if r.runner == "python"]
    assert {r.name for r in python_rows} == {"vrp_harvest_paper", "futures_tsmom_mop"}
    assert all(r.max_drawdown_pct is None for r in python_rows)
    excluded = [r for r in rows if r.status == "excluded"]
    assert all(
        r.psr_floor is None and r.kill_min_obs is None and r.max_drawdown_pct is None
        for r in excluded
    )
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/trading/sleeves/test_kill_criteria.py tests/unit/trading/sleeves/test_manifest.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.trading.sleeves.kill_criteria'`; `TypeError: ManifestRow.__init__() got an unexpected keyword argument 'psr_floor'`.

- [ ] **Step 3: Extend `ManifestRow` + the fail-closed loader**

In `src/sibyl/trading/sleeves/manifest.py`, append to the `ManifestRow` dataclass AFTER `reason: str = ""`:

```python
    # Phase-5 W1-F: OPTIONAL typed kill criteria (the prose stays authoritative
    # narrative; these are the machine-evaluable subset — fail-closed types when
    # present, None when a row's prose never pre-registered that clause).
    psr_floor: float | None = None
    kill_min_obs: int | None = None
    max_drawdown_pct: float | None = None
```

Add two parsing helpers above `load_manifest`:

```python
def _opt_positive_float(e: dict, key: str, p: Path, name: str) -> float | None:
    if key not in e:
        return None
    v = e[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ManifestError(f"{p}: {name}: {key} must be a number, got {v!r}")
    f = float(v)
    if f <= 0:
        raise ManifestError(f"{p}: {name}: {key} must be > 0, got {f}")
    return f


def _opt_positive_int(e: dict, key: str, p: Path, name: str) -> int | None:
    if key not in e:
        return None
    v = e[key]
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ManifestError(f"{p}: {name}: {key} must be an int >= 1, got {v!r}")
    return v
```

and in the row-construction at the bottom of the loop, extend the `ManifestRow(...)` call:

```python
                reason=reason,
                psr_floor=_opt_positive_float(e, "psr_floor", p, name),
                kill_min_obs=_opt_positive_int(e, "kill_min_obs", p, name),
                max_drawdown_pct=_opt_positive_float(e, "max_drawdown_pct", p, name),
```

- [ ] **Step 4: Backfill `configs/strategy_manifest.toml`**

For EACH of the 10 active OCaml options rows (dispersion, gamma_scalp, butterfly, collar, protective_put, iron_condor, earnings_straddle, calendar_spread, vol_arb, vrp_harvest), add directly under its `kill_criteria = "..."` line:

```toml
psr_floor = 0.2
kill_min_obs = 60
max_drawdown_pct = 20.0
```

For `vrp_harvest_paper` and `futures_tsmom_mop`, add only:

```toml
psr_floor = 0.2
kill_min_obs = 60
```

Leave the 5 excluded rows untouched. The prose `kill_criteria` strings stay exactly as they are.

- [ ] **Step 5: Implement `kill_criteria.py`**

Create `src/sibyl/trading/sleeves/kill_criteria.py`:

```python
"""Observe-only structured kill-criteria evaluator (Phase-5 W1-F).

Turns the manifest's typed kill fields into a per-sleeve RECOMMENDATION record
— never an action. ADR-005 asymmetry: disabling a unit / flipping a row to
``excluded`` is the OPERATOR's move; this module only makes the tripped
criterion impossible to miss (WARNING log + data/research/kill_recommendations.json
via the sleeves oneshot).

Prose interpretation, implemented exactly (see the manifest rows):

* "PSR < <psr_floor> after <kill_min_obs> daily obs" — the floor applies ONLY
  once ``n_obs >= kill_min_obs`` (a young sleeve's PSR is noise, not a verdict).
* "sleeve drawdown > <max_drawdown_pct>% of the $10k base" — peak-to-trough
  drawdown over the NAV history with the running peak SEEDED at
  ``CAPITAL_BASE_CENTS`` (a sleeve that only ever fell from its $10k start
  still shows its true drawdown), and the THRESHOLD denominated in the base
  (``max_drawdown_pct/100 × CAPITAL_BASE_CENTS``), not in the peak. For a
  flat-start sleeve this is exactly "floor NAV < $8k"; after gains it is
  peak-adjusted. Integer-cents comparison throughout.

A row whose typed field is None simply skips that clause — prose-only rows
(and the excluded rows) evaluate to "no recommendation", never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sibyl.trading.sleeves.manifest import ManifestRow
from sibyl.trading.sleeves.options_sleeve import CAPITAL_BASE_CENTS


@dataclass(frozen=True)
class KillVerdict:
    """One sleeve's evaluation — a record, never an action."""

    strategy: str
    kill_recommended: bool
    reasons: list[str] = field(default_factory=list)
    psr: float | None = None
    n_obs: int = 0
    drawdown_cents: int = 0
    drawdown_pct_of_base: float = 0.0


def evaluate_kill(
    row: ManifestRow,
    nav_history_cents: list[int],
    *,
    psr: float | None,
    n_obs: int,
) -> KillVerdict:
    """Evaluate one sleeve's typed kill criteria. Pure; integer cents in."""
    reasons: list[str] = []
    peak = CAPITAL_BASE_CENTS
    max_dd = 0
    for nav in nav_history_cents:
        peak = max(peak, nav)
        max_dd = max(max_dd, peak - nav)
    dd_pct = 100.0 * max_dd / CAPITAL_BASE_CENTS
    if row.max_drawdown_pct is not None:
        threshold_cents = int(row.max_drawdown_pct / 100.0 * CAPITAL_BASE_CENTS)
        if max_dd > threshold_cents:
            reasons.append(
                f"drawdown {max_dd}c ({dd_pct:.1f}% of the $10k base) "
                f"> {row.max_drawdown_pct:.1f}% floor"
            )
    if (
        row.psr_floor is not None
        and row.kill_min_obs is not None
        and n_obs >= row.kill_min_obs
        and psr is not None
        and psr < row.psr_floor
    ):
        reasons.append(
            f"PSR {psr:.3f} < {row.psr_floor} floor after {n_obs} obs "
            f"(>= kill_min_obs {row.kill_min_obs})"
        )
    return KillVerdict(
        strategy=row.name,
        kill_recommended=bool(reasons),
        reasons=reasons,
        psr=psr,
        n_obs=n_obs,
        drawdown_cents=max_dd,
        drawdown_pct_of_base=dd_pct,
    )
```

Run: `uv run pytest tests/unit/trading/sleeves/test_kill_criteria.py tests/unit/trading/sleeves/test_manifest.py -q`
Expected: all PASS.

- [ ] **Step 6: Wire the observe-only evaluation into `run_once`**

Failing test first — append to `tests/unit/scripts/test_write_options_sleeve_returns.py`:

```python
def test_run_once_kill_evaluator_is_observe_only(tmp_path):
    """A blown-out sleeve gets a RECOMMENDATION (summary key + artifact + it
    keeps processing normally) — nothing is disabled (ADR-005)."""
    from sibyl.trading.sleeves.manifest import ManifestRow

    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-01T15:00:00+00:00",
                "request_id": "r1",
                "strategy": "csp",
                "underlying": "AAPL",
                "legs": [
                    {
                        "symbol": "AAPL270117P00200000",
                        "side": "sell",
                        "qty": 1,
                        "limit_price_cents": 300,
                    }
                ],
                "status": "filled",
                "fill_price_cents": 300,
                "filled_quantity": 1,
                "order_id": "o1",
                "error": None,
            }
        )
        + "\n"
    )

    class _Snap:  # the short put blew out to $25.00 -> mark 250_000c/contract
        bid_price, ask_price, last_price = 24.90, 25.10, 25.00

    async def blown_out(symbols):
        return {s: _Snap() for s in symbols}

    row = ManifestRow(
        name="csp",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )
    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=blown_out,
            db=None,
            kill_rows={"csp": row},
        )
    )
    # NAV ≈ 1_000_000 + (30_000 − cost) − 250_000 ≈ 779_600 -> dd ≈ 22% of base
    assert summary["kill_recommended"] == ["csp"]
    assert summary["sleeves_processed"] == ["csp"]  # still processed — observe-only
    artifact = json.loads((tmp_path / "kill_recommendations.json").read_text())
    verdict = next(v for v in artifact["verdicts"] if v["strategy"] == "csp")
    assert verdict["kill_recommended"] is True
    assert any("drawdown" in r for r in verdict["reasons"])


def test_run_once_no_kill_rows_keeps_summary_empty(tmp_path):
    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion"],
        )
    )
    assert summary["kill_recommended"] == []
    assert not (tmp_path / "kill_recommendations.json").exists()
```

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py -q` → Expected: the two new tests FAIL (`unexpected keyword argument 'kill_rows'` / `KeyError: 'kill_recommended'`).

Implement in `scripts/write_options_sleeve_returns.py`:

Add imports: `from dataclasses import asdict` (stdlib block) and

```python
from sibyl.trading.sleeves.kill_criteria import evaluate_kill
```

(For typing only, `ManifestRow` is referenced via the parameter annotation — import it under the existing sibyl imports: `from sibyl.trading.sleeves.manifest import ManifestRow`. This module-level import is safe: `manifest.py` is stdlib-only.)

Add a small reader above `run_once`:

```python
def _read_nav_history(sleeves_dir: Path, strategy: str) -> list[int]:
    """nav_cents series (ascending) from history_<strategy>.jsonl; fail-soft []."""
    p = sleeves_dir / f"history_{strategy}.jsonl"
    if not p.exists():
        return []
    out: list[int] = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(int(json.loads(line)["nav_cents"]))
        except (ValueError, KeyError, TypeError):
            continue
    return out
```

Extend `run_once`'s signature (after `control_stems: list[str] | None = None`):

```python
    control_stems: list[str] | None = None,
    kill_rows: dict[str, ManifestRow] | None = None,
```

In the scoring loop, keep the scored rounds for the evaluator. The loop (as of Task 2) starts:

```python
    for strategy, returns_path in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=returns_path, as_of=as_of, n_trials=n_trials
        )
        if rr is None or db is None:
            continue
```

Change the top of the loop to (behavior-preserving split of the `or`):

```python
    rr_by_strategy: dict[str, Any] = {}
    for strategy, returns_path in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=returns_path, as_of=as_of, n_trials=n_trials
        )
        if rr is None:
            continue
        rr_by_strategy[strategy] = rr
        if db is None:
            continue
```

(`rr_by_strategy` is defined on the line ABOVE the `for`; the rest of the loop body — dsr, anchor, persist — is unchanged.)

Then insert the observe-only block AFTER the Task-5 paired-artifact block and BEFORE the `return {` summary:

```python
    # ── Phase-5 W1-F: structured kill criteria — OBSERVE-ONLY (ADR-005) ──
    # A tripped criterion is logged + recorded; disabling the unit / flipping
    # the manifest row to `excluded` is the OPERATOR's move, never this code's.
    kill_recommended: list[str] = []
    if kill_rows:
        try:
            verdicts: list[dict] = []
            for strategy in sorted(states):
                row = kill_rows.get(strategy)
                if row is None:
                    continue
                rr = rr_by_strategy.get(strategy)
                verdict = evaluate_kill(
                    row,
                    _read_nav_history(sleeves_dir, strategy),
                    psr=rr.ic if rr is not None else None,
                    n_obs=rr.n_observations if rr is not None else 0,
                )
                verdicts.append(asdict(verdict))
                if verdict.kill_recommended:
                    kill_recommended.append(strategy)
                    logger.warning(
                        "KILL RECOMMENDED (observe-only, nothing disabled): %s — %s",
                        strategy,
                        "; ".join(verdict.reasons),
                    )
            kill_path = out_dir.parent / "kill_recommendations.json"
            kill_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = kill_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.now(UTC).isoformat(),
                        "as_of": as_of,
                        "verdicts": verdicts,
                    },
                    indent=2,
                )
            )
            tmp.replace(kill_path)
        except Exception:  # noqa: BLE001 — observe-only, never the oneshot's exit
            logger.warning("kill-criteria evaluation failed — skipped", exc_info=True)
```

and add `"kill_recommended": kill_recommended,` to the returned summary dict — the summary block becomes:

```python
    return {
        "sleeves_processed": processed,
        "sleeves_withheld": withheld,
        "rounds_scored": len(scored),
        "points_written": points_written,
        "control_points": len(control_rows),
        "kill_recommended": kill_recommended,
    }
```

(Note `kill_recommended` must be initialized to `[]` BEFORE the `if kill_rows:` so the summary key exists when no rows are passed — as written above.)

Wire `main()`: inside the existing manifest `try` block (after `control_stems = ...` from Task 4) add:

```python
        # W1-F: typed kill rows for the OCaml sleeves this oneshot owns.
        kill_rows = {r.name: r for r in get_active(rows, runner="ocaml", domain="options")}
```

with `kill_rows: dict[str, ManifestRow] | None = None` initialized alongside `control_stems: list[str] | None = None` before the try, and pass `kill_rows=kill_rows,` in the `run_once(...)` call. (The two Python arms are measured by the OTHER oneshot — their typed fields land in the manifest now; evaluator wiring for them rides a later wave with that script's own artifact.)

- [ ] **Step 7: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/trading/sleeves/ -q`
Expected: all PASS (pre-existing `run_once` tests unchanged — they never pass `kill_rows`, and the summary gains keys they don't assert on).

- [ ] **Step 8: Commit**

```bash
git add src/sibyl/trading/sleeves/manifest.py src/sibyl/trading/sleeves/kill_criteria.py \
  configs/strategy_manifest.toml scripts/write_options_sleeve_returns.py \
  tests/unit/trading/sleeves/test_kill_criteria.py tests/unit/trading/sleeves/test_manifest.py \
  tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(sleeves): typed kill criteria + observe-only evaluator (Phase-5 W1-F)"
```

---

### Task 7: Tournament-state race fix + SESSION_LOG backfill + doc-sync (W1-G)

Two timer-driven oneshots currently read-modify-write ONE tournament state file: `scripts/write_options_sleeve_returns.py` (`sibyl-options-sleeves.timer`, Mon-Fri **22:15** UTC) and `scripts/write_python_strat_returns.py::run_vrp` (`sibyl-strat-returns.timer`, Mon-Fri **22:30** UTC) both use `default_state_path("options")` → `data/research/tournament_state_options.json` (`src/sibyl/research/tournament.py::default_state_path` at :89-93: `Path(f"data/research/tournament_state_{domain}.json")`). `TournamentState.save()` is atomic (tmp+rename, :304) but the LOAD→record→SAVE window is not — an overlapping slow run clobbers the other writer's rounds (last-writer-wins). Fix: give `run_vrp` its OWN state file via `default_state_path("options_python")` → `data/research/tournament_state_options_python.json`. The PG scoreboard (`model_performance_series`) is the SoT either way; tournament state is per-writer bookkeeping, so splitting files loses nothing.

Plus the documentation debts of the wave: replace the literal `PR pending` in the Phase-4 SESSION_LOG header with `#1223`, append the wave-1 entry, and run the CLAUDE.md/KEY_CLASSES doc-sync.

**Files:**
- Modify: `scripts/write_python_strat_returns.py` (own state path + docstring note)
- Modify: `scripts/write_options_sleeve_returns.py` (docstring note only)
- Modify: `docs/SESSION_LOG.md` (`PR pending` → `#1223` at the 2026-07-07 header, ~line 2007; append the wave-1 entry)
- Modify: `docs/KEY_CLASSES.md` (new Phase-5 W1 section)
- Test: `tests/unit/scripts/test_write_python_strat_returns.py`

**Interfaces:**
- Consumes: `default_state_path(domain)` (exists, unchanged); `run_vrp(*, as_of, db, n_trials, checkpoint=VRP_CHECKPOINT)` (existing signature).
- Produces: `VRP_STATE_PATH` module constant; `run_vrp(..., state_path: str = VRP_STATE_PATH)`.

- [ ] **Step 1: Write the failing test**

Append to `tests/unit/scripts/test_write_python_strat_returns.py`:

```python
def test_vrp_tournament_state_is_isolated_from_the_sleeves_writer():
    """W1-G race fix: the 22:30 VRP tap must not RMW the same tournament state
    file as the 22:15 options-sleeves oneshot (load->record->save is not atomic
    across processes; last-writer-wins clobbered rounds). PG scoreboard stays
    the SoT; tournament state is per-writer bookkeeping."""
    from sibyl.research.tournament import default_state_path
    from write_python_strat_returns import VRP_STATE_PATH

    assert VRP_STATE_PATH == str(default_state_path("options_python"))
    assert VRP_STATE_PATH != str(default_state_path("options"))
    assert VRP_STATE_PATH.endswith("tournament_state_options_python.json")
```

(The file already inserts `scripts/` on `sys.path` at import time — this test needs no new scaffolding.)

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/unit/scripts/test_write_python_strat_returns.py -q`
Expected: FAIL — `ImportError: cannot import name 'VRP_STATE_PATH'`.

- [ ] **Step 3: Implement the state split**

In `scripts/write_python_strat_returns.py`, add below the `VRP_RETURNS` constant:

```python
# W1-G race fix: OWN tournament state file. The 22:15 options-sleeves oneshot
# owns tournament_state_options.json; this 22:30 writer previously loaded->
# recorded->saved the SAME file (non-atomic across processes — an overlapping
# slow run clobbered the other's rounds, last-writer-wins). PG
# model_performance_series is the SoT; tournament state is per-writer
# bookkeeping, so a sibling file loses nothing.
VRP_STATE_PATH = str(default_state_path("options_python"))
```

Change `run_vrp`'s signature:

```python
def run_vrp(
    *,
    as_of: str,
    db: Any,
    n_trials: int,
    checkpoint: str = VRP_CHECKPOINT,
    state_path: str = VRP_STATE_PATH,
) -> int:
```

and inside, replace:

```python
    tournament = StrategyTournament(domain="options", state_path=str(default_state_path("options")))
```

with:

```python
    tournament = StrategyTournament(domain="options", state_path=state_path)
```

Append one line to the module docstring's VRP bullet: `Tournament state: OWN file (VRP_STATE_PATH — W1-G; the 22:15 sleeves oneshot owns tournament_state_options.json).`

In `scripts/write_options_sleeve_returns.py`, append to the module docstring: `SOLE WRITER of data/research/tournament_state_options.json too — the 22:30 python-strat writer keeps its own tournament_state_options_python.json (W1-G race fix).`

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_write_python_strat_returns.py tests/unit/scripts/test_write_options_sleeve_returns.py -q`
Expected: all PASS.

- [ ] **Step 5: SESSION_LOG backfill + wave-1 entry**

In `docs/SESSION_LOG.md`, the 2026-07-07 header (~line 2007) currently reads:

```
## Session 2026-07-07 — Phase-4 seed wave: 12 dormant strategies into measured paper sleeves (branch claude/phase4-seed-dormant-20260707, PR pending)
```

Replace `PR pending` with `#1223`:

```
## Session 2026-07-07 — Phase-4 seed wave: 12 dormant strategies into measured paper sleeves (branch claude/phase4-seed-dormant-20260707, #1223)
```

Then APPEND the wave-1 entry at the end of the file (keep `(PR pending)` in the header — the repo convention; the controller stamps the number at merge, exactly as this task just did for Phase 4):

```markdown
## Session 2026-07-08 — Phase-5 wave 1: the honesty layer over the Phase-4 sleeves (PR pending)

**The headline.** Seven panel-settled moves that make the Phase-4 measurement loop honest before anything builds on it — measurement honesty > sophistication; everything observe-only (ADR-005), fail-soft on measurement paths, fail-closed loaders.

**W1-A net-of-cost NAV.** `OptionsSleeveLedger.replay` now debits a per-side transaction cost from sleeve cash at every booked leg (option legs: `spy_option` preset — 1.5% half-spread, $0 commission; equity legs: `us_equity` 1bp — the options half-spread on a stock leg would fabricate a cost nothing pre-registered), scaled qty × multiplier like the notional, idempotent on the same cumulative per-request_id increment. Booked price fields untouched; the NAV series (and every PSR/DSR downstream) is net. Manifest cost_model prose updated on the 10 OCaml rows; every NAV-arithmetic test now derives expectations from the preset, not magic numbers.

**W1-B global-counter DSR.** New `sharpe_moments()` (single home for the inline moment math) + `global_deflated_sharpe()` in `research/strategy_tournament.py`: `dsr` = deflated by PG `strategy_trials` COUNT (the anti-forking-paths counter Phase 4 seeded), while `psr` stays family-deflated — same sharpe/skew/kurt, differing ONLY in n_trials. Threaded through `scoring.persist_sleeve_point` and both paths of `write_python_strat_returns.py`. Reported-not-gating; dsr=None on any failure — never blocks the PSR point.

**W1-C NBBO forward capture.** Trade-log lines gain nullable `bid_cents`/`ask_cents`/`quote_ts` on BOTH writers. OCaml side: the preflight orderbook for the signal's instrument was already in scope at the trader fill site (the data-quality gate's own lookup), so `Trade_log.append ?book` captures best-bid/ask/book-timestamp with zero new trader state; empty/absent book → Null, honest absence. Python writer mirrors the fields; the sleeve replay provably ignores them (round-trip tests with and without quotes).

**W1-D control_1n.** Equal-weight mean of per-date returns across the 11-arm options family on SHARED dates only → `data/research/options_sleeve_returns/control_1n.jsonl` (CONTRACT shape) + one `control_1n:sim` PSR point (n_trials=1, dsr=None, 30-obs floor). Excluded from n_trials BY CONSTRUCTION: not a manifest row (family_size can't count it — test-pinned), never in `strategy_trials` or the tournament, never inside its own mean, and the pre-registration injection refuses to create a control sleeve.

**W1-E paired test vs control.** `scoreboard_pairs.strategy_paired_daily()` pairs per-DATE daily returns of each sleeve vs control_1n; CI AND the one-sided p (fraction of bootstrap mean-deltas ≤ 0) come from the same CIRCULAR block bootstrap (`scoreboard_metrics.circular_block_bootstrap_means`, block_len = max(3, round(n^(1/3))) default, `PairedComparisonConfig.block_len` override) — daily returns are autocorrelated, iid would understate both. Per-run artifact `data/research/paired_vs_control.json` (entries below 30 obs carry `published: false` — recorded, not published) surfaced read-only at `/api/portal/paired-vs-control` (+ OpenAPI declaration).

**W1-F structured kill criteria.** `ManifestRow` gains optional typed `psr_floor`/`kill_min_obs`/`max_drawdown_pct` (fail-closed types when present); all 12 active rows backfilled FROM THEIR OWN PROSE (the two Python rows have no drawdown clause — no field invented). New `trading/sleeves/kill_criteria.py::evaluate_kill` — drawdown = peak-to-trough with the running peak seeded at the $10k base and the threshold denominated in the base (documented interpretation of "drawdown > 20% of the $10k base"); PSR floor only at n_obs ≥ kill_min_obs. Called observe-only at the end of the sleeves oneshot: WARNING log + `data/research/kill_recommendations.json`. NEVER disables anything — the operator flips the row.

**W1-G race fix + backfill.** `run_vrp` gets its OWN tournament state (`tournament_state_options_python.json`) — the 22:15/22:30 writers no longer RMW one file (save() is atomic, load→record→save was not). Phase-4 SESSION_LOG header's `PR pending` backfilled to `#1223`.

**New artifacts:** `src/sibyl/trading/sleeves/kill_criteria.py`, `scoreboard_pairs.strategy_paired_daily`/`PairedComparison.p_value`/`PairedComparisonConfig.block_len`, `scoreboard_metrics.circular_block_bootstrap_means`, `strategy_tournament.sharpe_moments`/`global_deflated_sharpe`, `write_options_sleeve_returns.compute_control_1n`/`write_paired_artifact`, `/api/portal/paired-vs-control`, `docs/superpowers/plans/2026-07-08-phase5-wave1-honesty-layer.md`. No new systemd units; no migrations (migration-048 dsr column finally populated).
```

- [ ] **Step 6: KEY_CLASSES doc-sync**

In `docs/KEY_CLASSES.md`, after the "Phase-4 seed wave" section (found via the `## Phase-4 seed wave — dormant strategies → measured paper sleeves (2026-07-07)` header), add:

```markdown
## Phase-5 wave 1 — honesty layer over the strategy sleeves (2026-07-08)

- `_per_side_cost_cents(symbol, price_cents)` (`trading/sleeves/options_sleeve.py`) — W1-A net-of-cost booking: per-unit per-side debit from `execution/strategy_cost_presets.cost_model_for` (option legs `spy_option` 1.5% half-spread / equity legs `us_equity` 1bp), scaled qty × multiplier and debited from sleeve cash at every booked leg (idempotent on the cumulative per-request_id increment). Booked price fields untouched — the NAV series is net of cost.
- `sharpe_moments(returns)` / `global_deflated_sharpe(returns=None, *, returns_path=None, db)` (`research/strategy_tournament.py`) — W1-B. `sharpe_moments` = the single home for the (per-period Sharpe, skew, raw-4th-moment kurtosis, n) math both deflators share (None on degenerate). `global_deflated_sharpe` = DSR deflated by the GLOBAL PG `strategy_trials` count (`current_n_trials`) — reported-not-gating, fail-soft None on db-None/error/zero-counter/degenerate. `scoring.persist_sleeve_point(..., dsr=..., data_root=...)` threads it to the migration-048 `dsr` column beside the family-deflated `psr`.
- `compute_control_1n(out_dir, series_stems)` / `write_paired_artifact(...)` (`scripts/write_options_sleeve_returns.py`) — W1-D/E. control_1n = equal-weight mean over SHARED dates of the 11-arm options family (missing series fail-soft skipped; never inside its own mean; never a manifest/`strategy_trials`/tournament entry, so n_trials is untouched); persisted `control_1n:sim` with n_trials=1, dsr=None. The paired artifact (`data/research/paired_vs_control.json`) records per-strategy {delta_mean, ci, p_value, n_obs, block_len, published(n≥30)}.
- `strategy_paired_daily(...)` + `PairedComparisonConfig.block_len` + `PairedComparison.p_value` (`monitoring/scoreboard_pairs.py`); `circular_block_bootstrap_means(values, *, block_len, ...)` (`monitoring/scoreboard_metrics.py`) — W1-E. Per-DATE paired daily-return deltas vs control_1n; CI + one-sided p (fraction of bootstrap mean-deltas ≤ 0) from the SAME circular-block draws (block_len default max(3, round(n^(1/3)))); self-comparison refused; <min_n → sufficient=False but stats recorded. Read-only surface: `GET /api/portal/paired-vs-control`.
- `KillVerdict` / `evaluate_kill(row, nav_history_cents, *, psr, n_obs)` (`trading/sleeves/kill_criteria.py`) — W1-F observe-only evaluator over the manifest's new OPTIONAL typed fields (`psr_floor`/`kill_min_obs`/`max_drawdown_pct`, fail-closed types, backfilled from each row's own prose — the Python rows carry no drawdown field because their prose has no drawdown clause). Drawdown = peak-to-trough with peak seeded at CAPITAL_BASE_CENTS, threshold denominated in the $10k base; PSR floor only at n_obs ≥ kill_min_obs. Output = WARNING + `data/research/kill_recommendations.json` + a `kill_recommended` summary key. NEVER disables anything (ADR-005 — the operator flips the row to `excluded`).
- W1-C: both trade-log writers (`execution/options_trade_log.py::append_trade_log_entry`, `ocaml/lib/trading/trade_log.ml::append ?book`) emit nullable `bid_cents`/`ask_cents`/`quote_ts`; the OCaml side captures the preflight book already in scope at the trader fill site (no new trader state). W1-G: `write_python_strat_returns.VRP_STATE_PATH` = `tournament_state_options_python.json` (own file — the 22:15/22:30 RMW race is gone; PG series is the SoT).
```

- [ ] **Step 7: Stats + full verification sweep**

Run: `just stats-fix`
Expected: regenerates the CLAUDE.md/README stats lines if the +2 src files moved a count (commit whatever it changed; if it reports no drift, nothing changes — do NOT hand-edit stats).

Run: `uv run pytest tests/unit -q --ignore=tests/unit/domains`
Expected: full non-domains sweep GREEN (this catches stale guards the diff-scoped pre-push misses).

Run: `cd ocaml && eval $(opam env) && dune build && dune test 2>&1 | tail -5`
Expected: clean build, all tests OK (re-verifies Task 3 after the full wave).

Run: `just pre-push`
Expected: ruff check/format, mypy/pytest on the branch diff, config validate, OpenAPI/guard drift — all green (~2 min).

- [ ] **Step 8: Commit**

```bash
git add scripts/write_python_strat_returns.py scripts/write_options_sleeve_returns.py \
  docs/SESSION_LOG.md docs/KEY_CLASSES.md \
  tests/unit/scripts/test_write_python_strat_returns.py
git add -u  # picks up any stats-fix regeneration (CLAUDE.md / README.md)
git commit -m "fix(flywheel): own VRP tournament state (22:15/22:30 RMW race) + SESSION_LOG backfill + doc-sync (Phase-5 W1-G)"
```

---

## After the last task (controller-owned)

1. Push the branch (`git push origin HEAD`) and open a draft PR with `--body-file` (never an inline body — backticks get shell-mangled).
2. `panel_review` the PR diff (standing rule: after pre-push green, before safe-merge).
3. `just safe-merge <pr>` once required checks are green (workflow-lint/secret-scan stay red-by-design — Actions billing; do not wait on them).
4. Deploy notes for gmk (NOT this branch's job, record in the PR body): the OCaml tap change requires an **OCaml rebuild** on gmk (the tap is in the binary); both timer services pick up the new script code on the next oneshot run (they are oneshots, not persistent daemons — no restart-stale-daemons concern); no new units, no migrations.

## Self-review checklist (run before saving — already applied)

- Every task restates the signatures it consumes; no forward references without restatement; no TBDs.
- Type consistency: `run_once(..., family_size, data_root, control_stems, kill_rows)` accretes in task order 2→4→6; `persist_sleeve_point(..., dsr, data_root)`; `PairedComparison.p_value`; `ManifestRow` new fields appended after `reason` (positional back-compat, pinned by untouched `test_get_active_filters`).
- Summary-dict keys accrete: `control_points` (T4), `kill_recommended` (T6); pre-existing tests assert only their own keys.
- min_observations=30 floor: persist refuses (T4 control included); paired artifact records with `published: false` (T5).
- control_1n exclusions each pinned by a test (manifest name, strategy_trials SQL absence, pre-registration guard, self-pairing skip).
