# R-Strategy Wave-2 Phase 0 — Fix the Instrument — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the rstrat tournament's promotion gate real (passable, pre-registered, honest), scale the weekly runner to 40 sleeves, and land the contract-v2 weights scaffold — per `docs/superpowers/specs/2026-07-23-rstrat-wave2-design.md` §3 + §5.

**Architecture:** All changes compose the existing `Tournament`/`StrategyTournament`/`r_strategy_runner`/`run_r_strategies` stack — no new tournament, no new execution engine. New modules: `rstrat_roster.py` (sidecar manifest loader) and two null R sleeves. The three promotion blockers (pred_std scale, model_id prefix, parent-lineage self-refusal) are fixed at their narrowest seams with regression tests that walk the FULL auto-promote path against a fake registry.

**Tech Stack:** Python 3.12 (stdlib + existing sibyl deps; `tomllib` for the roster), R 4.x + `_common.R`/`nanoparquet`, pytest, systemd user units.

## Global Constraints

- Work in a fresh worktree off `origin/main` (`scripts/new-claude-session.sh rstrat-wave2-p0`); NEVER commit in the primary checkout.
- Run tests as `.venv/bin/python -m pytest` after `uv sync --extra dev` (worktree venv-leak gotcha).
- `ruff check` + `ruff format` before every commit; `just pre-push` before the PR.
- All prices/money stay integer cents where applicable (not applicable to return fractions).
- Tournament state files / leaderboards are tool-owned artifacts — tests use `tmp_path`, never repo `data/`.
- Behavior preservation: every change to shared `Tournament` machinery must leave non-rstrat domains byte-identical (regression tests included per task).
- The 2026-07-22 PSR table (kalman 0.9554, reference 0.9378, ibs 0.9932, dcc 0.9773, hmm 0.9510, quantile 0.9431, rmt 0.9368) is the deploy-verification reference — **AMENDED after T7**: `rstrat_write_returns` now serializes at `digits=10` (jsonlite's default 4 decimal places truncated sub-1% daily returns to ~2 significant figures; the 1e-9 reconciliation invariant was structurally impossible against it). Post-deploy PSRs therefore shift ONCE, slightly, for every sleeve (the scorer loads the emitted JSONL). Deploy check is now: `--workers 1` vs `--workers 4` bit-identical on the deterministic set (same code, same serialization); vs the 2026-07-22 table within |ΔPSR| ≤ 0.02 with the shift documented; the first post-deploy leaderboard becomes the NEW baseline table.
- Spec constants (verbatim): `MIN_RETURN_VOL_ANN = 0.01`; cost model `net_t = gross_t − turnover_t × cost_bps/1e4`; snapshot dir `data/research/r_strategy_returns/snapshots/asof=<run-date>/`; `TimeoutStartSec=21600`; workers default 4.

---

### Task 1: Roster sidecar manifest (`roster.toml` + loader)

**Files:**
- Create: `src/sibyl/research/rstrat_roster.py`
- Create: `r_strategies/roster.toml`
- Test: `tests/unit/research/test_rstrat_roster.py`

**Interfaces:**
- Produces: `RosterRow` (frozen dataclass: `name: str`, `kind: str` ∈ {"strategy","null","meta"}, `theme: str`, `timeout_s: int = 900`, `cost_bps: float = 5.0`, `assumed_daily_turnover: float = 0.25`, `book: str` ∈ {"neutral","long_only"}, `pit_confidence: str` ∈ {"high","medium","low"}, `weights: bool = False`)
- Produces: `load_roster(path: str | Path) -> dict[str, RosterRow]` — fail-closed `RosterError` on unknown kind/book/pit values or non-dict rows; missing file → `{}` (roster is additive, not load-bearing)
- Produces: `roster_row(roster: dict[str, RosterRow], name: str) -> RosterRow` — default row for unlisted sleeves (`kind="strategy"`, `theme=""`, defaults above)

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/research/test_rstrat_roster.py
from pathlib import Path

import pytest

from sibyl.research.rstrat_roster import RosterError, RosterRow, load_roster, roster_row


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "roster.toml"
    p.write_text(body)
    return p


def test_load_roster_parses_rows(tmp_path):
    p = _write(
        tmp_path,
        '[kalman_trend]\nkind = "strategy"\ntheme = "trend"\ntimeout_s = 900\n'
        'cost_bps = 2.0\nbook = "long_only"\nassumed_daily_turnover = 0.05\n'
        '[null_equal_weight]\nkind = "null"\ntheme = "null"\n',
    )
    roster = load_roster(p)
    assert roster["kalman_trend"].cost_bps == 2.0
    assert roster["kalman_trend"].book == "long_only"
    assert roster["null_equal_weight"].kind == "null"
    assert roster["null_equal_weight"].weights is False


def test_unknown_kind_fails_closed(tmp_path):
    p = _write(tmp_path, '[x]\nkind = "experimental"\n')
    with pytest.raises(RosterError):
        load_roster(p)


def test_unknown_field_fails_closed(tmp_path):
    p = _write(tmp_path, '[x]\nkind = "strategy"\ntimeout = 100\n')  # timeout != timeout_s
    with pytest.raises(RosterError):
        load_roster(p)


def test_missing_file_is_empty(tmp_path):
    assert load_roster(tmp_path / "absent.toml") == {}


def test_default_row_for_unlisted():
    row = roster_row({}, "brand_new_sleeve")
    assert row == RosterRow(name="brand_new_sleeve")
    assert row.kind == "strategy" and row.timeout_s == 900 and row.cost_bps == 5.0
    assert row.assumed_daily_turnover == 0.25 and row.pit_confidence == "high"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_rstrat_roster.py -q`
Expected: FAIL — `ModuleNotFoundError: sibyl.research.rstrat_roster`

- [ ] **Step 3: Implement the loader**

```python
# src/sibyl/research/rstrat_roster.py
"""Sidecar manifest for the r_strategies suite (wave-2 §3.3/§3.5).

``r_strategies/roster.toml`` declares per-sleeve metadata the Python harness
needs but the R contract doesn't carry: kind (strategy vs null vs meta —
nulls/metas are permanently promotion-ineligible), theme (the cull+autopsy
budget key), timeout tier, the pre-registered cost model, and the contract-v2
weights flag. Fail-closed on unknown values (a typo'd kind must never silently
default to a promotable "strategy"); fail-open on a MISSING file or an
UNLISTED sleeve (the roster is additive — an unlisted sleeve gets the
pre-registered defaults, so the manifest can never wedge the weekly run).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

VALID_KINDS = frozenset({"strategy", "null", "meta"})
VALID_BOOKS = frozenset({"neutral", "long_only"})
VALID_PIT = frozenset({"high", "medium", "low"})

DEFAULT_ROSTER_PATH = "r_strategies/roster.toml"


class RosterError(ValueError):
    """A roster row failed validation (fail-closed)."""


@dataclass(frozen=True)
class RosterRow:
    name: str
    kind: str = "strategy"
    theme: str = ""
    timeout_s: int = 900
    cost_bps: float = 5.0
    assumed_daily_turnover: float = 0.25
    book: str = "neutral"
    pit_confidence: str = "high"
    weights: bool = False

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise RosterError(f"{self.name}: unknown kind {self.kind!r}")
        if self.book not in VALID_BOOKS:
            raise RosterError(f"{self.name}: unknown book {self.book!r}")
        if self.pit_confidence not in VALID_PIT:
            raise RosterError(f"{self.name}: unknown pit_confidence {self.pit_confidence!r}")
        if self.timeout_s <= 0:
            raise RosterError(f"{self.name}: timeout_s must be positive")


_FIELD_NAMES = {f.name for f in fields(RosterRow)} - {"name"}


def load_roster(path: str | Path = DEFAULT_ROSTER_PATH) -> dict[str, RosterRow]:
    p = Path(path)
    if not p.exists():
        return {}
    raw = tomllib.loads(p.read_text())
    roster: dict[str, RosterRow] = {}
    for name, row in raw.items():
        if not isinstance(row, dict):
            raise RosterError(f"{name}: roster row must be a table")
        unknown = set(row) - _FIELD_NAMES
        if unknown:
            raise RosterError(f"{name}: unknown roster fields {sorted(unknown)}")
        roster[name] = RosterRow(name=name, **row)
    return roster


def roster_row(roster: dict[str, RosterRow], name: str) -> RosterRow:
    return roster.get(name) or RosterRow(name=name)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/research/test_rstrat_roster.py -q`
Expected: 5 passed

- [ ] **Step 5: Seed `r_strategies/roster.toml`**

Write the manifest for all 26 current sleeves. Themes (from the wave-1 groupings): `trend` (kalman_trend, bsts_trend_timing, wavelet_multiscale_trend, changepoint_trend_reset), `regime` (hmm_regime_timing, threshold_ar_router, hurst_regime_switch), `vol` (garch_vol_target, dcc_garch_corr_timing, stochvol_timing, har_qlike_vol_managed, evt_tail_managed), `pairs` (cointegration_basket, copula_pairs, tvecm_asym_pairs), `xsec` (reference_xsec_reversal, pca_residual_reversal, rmt_denoised_minvar, quantile_reg_tail, network_centrality_xsec, copula_tail_hrp, transfer_entropy_leadlag), `meanrev` (ou_meanreversion, ibs_mean_reversion), `forecast` (var_leadlag, frac_diff_longmemory). Books: `long_only` + `cost_bps = 2.0` + `assumed_daily_turnover = 0.05` for the single-series timing family (kalman_trend, garch_vol_target, hmm_regime_timing, threshold_ar_router, hurst_regime_switch, changepoint_trend_reset, bsts_trend_timing, stochvol_timing, har_qlike_vol_managed, wavelet_multiscale_trend, dcc_garch_corr_timing, evt_tail_managed, frac_diff_longmemory); `neutral` + `cost_bps = 5.0` + `assumed_daily_turnover = 0.25` for the cross-sectional/pairs family (everything else). `timeout_s = 900` everywhere except `copula_pairs` (`timeout_s = 1800`). Example rows (repeat the pattern for all 26):

```toml
# r_strategies/roster.toml — wave-2 sidecar manifest (see rstrat_roster.py)
[reference_xsec_reversal]
kind = "strategy"
theme = "xsec"
book = "neutral"
cost_bps = 5.0
assumed_daily_turnover = 0.25

[kalman_trend]
kind = "strategy"
theme = "trend"
book = "long_only"
cost_bps = 2.0
assumed_daily_turnover = 0.05

[copula_pairs]
kind = "strategy"
theme = "pairs"
book = "neutral"
cost_bps = 5.0
assumed_daily_turnover = 0.25
timeout_s = 1800
```

Sanity check: `.venv/bin/python -c "from sibyl.research.rstrat_roster import load_roster; r = load_roster('r_strategies/roster.toml'); print(len(r))"` → `26`

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/research/rstrat_roster.py r_strategies/roster.toml tests/unit/research/test_rstrat_roster.py
git commit -m "feat(rstrat): roster.toml sidecar manifest + fail-closed loader (wave-2 P0 T1)"
```

---

### Task 2: B1 fix — PnL-scale degeneracy floor

**Files:**
- Modify: `src/sibyl/research/strategy_tournament.py` (StrategyTournament class body, after `__init__`)
- Test: `tests/unit/research/test_strategy_tournament_gate.py` (create)

**Interfaces:**
- Consumes: `Tournament.is_auto_promotable` reads `self.AUTO_PROMOTE_MIN_PRED_STD` (class attribute, default 0.05).
- Produces: `StrategyTournament.MIN_RETURN_VOL_ANN = 0.01` and `StrategyTournament.AUTO_PROMOTE_MIN_PRED_STD = MIN_RETURN_VOL_ANN / math.sqrt(252)` (≈ 0.00063).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/research/test_strategy_tournament_gate.py
"""Wave-2 P0: the inherited D2 pred_std floor (0.05, tuned for prediction-
probability std) rejected EVERY healthy PnL sleeve (daily return vol
~0.005-0.02) as a 'hollow expert'. StrategyTournament must carry a
PnL-scale floor instead; the base Tournament keeps 0.05."""

import math

from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.research.tournament import LeaderboardEntry, Tournament


def _entry(pred_std: float | None) -> LeaderboardEntry:
    return LeaderboardEntry(
        challenger_name="kalman_trend",
        n_rounds=8,
        mean_ic=0.95,
        std_ic=0.01,
        ic_ir=2.0,
        deflated_sharpe=0.9,
        last_ic=0.95,
        consecutive_lead_rounds=6,
        eligible_for_shadow_soak=True,
        last_updated="2026-07-23T00:00:00+00:00",
        source_ticket_id=None,
        pred_std=pred_std,
    )


def test_pnl_floor_is_return_vol_scale():
    assert math.isclose(
        StrategyTournament.AUTO_PROMOTE_MIN_PRED_STD, 0.01 / math.sqrt(252), rel_tol=1e-9
    )


def test_healthy_daily_vol_passes_gate(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    ok, reason = t.is_auto_promotable(_entry(pred_std=0.008))  # 0.8% daily vol — typical
    assert ok, reason


def test_flat_series_still_rejected(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    ok, reason = t.is_auto_promotable(_entry(pred_std=0.0001))  # ~flat
    assert not ok
    assert "degenerate" in reason


def test_base_tournament_floor_unchanged():
    assert Tournament.AUTO_PROMOTE_MIN_PRED_STD == 0.05
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py -q`
Expected: `test_pnl_floor_is_return_vol_scale` and `test_healthy_daily_vol_passes_gate` FAIL (floor is inherited 0.05)

- [ ] **Step 3: Implement the override**

In `src/sibyl/research/strategy_tournament.py`, add `import math` to the imports and, inside `class StrategyTournament(Tournament):` (directly above `__init__`):

```python
    # Wave-2 P0 B1 fix: the inherited D2 degeneracy floor (0.05) is tuned for
    # prediction-PROBABILITY std (healthy band 0.18-0.34). Here pred_std carries
    # DAILY RETURN VOL (healthy band ~0.005-0.02), so the inherited floor
    # rejected every real sleeve as a "hollow expert" — the gate was
    # structurally impassable. Keep the degeneracy protection at the right
    # scale: a strategy with under 1% ANNUALIZED vol is flat/degenerate.
    MIN_RETURN_VOL_ANN = 0.01
    AUTO_PROMOTE_MIN_PRED_STD = MIN_RETURN_VOL_ANN / math.sqrt(252)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py tests/unit/research/test_auto_promote.py -q`
Expected: all pass (the second file proves base-Tournament behavior unchanged)

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/research/strategy_tournament.py tests/unit/research/test_strategy_tournament_gate.py
git commit -m "fix(rstrat): PnL-scale degeneracy floor — the 0.05 prediction-std gate rejected every sleeve (wave-2 P0 T2/B1)"
```

---

### Task 3: B2 fix — model_id hook + parent-lineage clear

**Files:**
- Modify: `src/sibyl/research/tournament.py` (add `model_id_for` hook; use it in `auto_promote_eligible`)
- Modify: `src/sibyl/research/strategy_tournament.py` (`StrategyTournament.__init__` gains `model_id_prefix`)
- Modify: `scripts/run_r_strategies.py` (pass prefix; register specs with empty `parent_model_id`)
- Test: `tests/unit/research/test_rstrat_promotion_path.py` (create)

**Interfaces:**
- Produces: `Tournament.model_id_for(self, challenger_name: str) -> str` (base: identity).
- Produces: `StrategyTournament.__init__(..., model_id_prefix: str = "")`; `model_id_for` returns `f"{self.model_id_prefix}{challenger_name}"`.
- Consumes (Task 4 relies on this): `score_into_tournament` registers `ChallengerSpec(name=name, parent_model_id="")`.

Background (recon, origin/main): `auto_promote_eligible` sets `model_id = entry.challenger_name` (bare stem) but the registry row is `rstrat_<name>` → `no_registered_artifact` hard-fail (blocker B2). AND `score_into_tournament` registers `parent_model_id=strategy_model_id(name)` = `rstrat_<name>`, so once model_id is prefixed, `model_id == parent_model_id` trips the *incumbent self-promotion refusal* (blocker B2b — R sleeves have no parent; the lineage was bogus). Both must change together; existing persisted state with the bogus lineage is repaired in Task 4.

- [ ] **Step 1: Write the failing test — the FULL promotion path**

```python
# tests/unit/research/test_rstrat_promotion_path.py
"""Wave-2 P0 B2: end-to-end proof that a gate-passing rstrat sleeve actually
reaches registry.promote(<rstrat_-prefixed id>, 'shadow_production'). Before
this fix the path hard-failed twice: bare-stem registry lookup
(no_registered_artifact) and, once prefixed, the bogus parent lineage
(challenger_name == parent_model_id → self-promotion refusal)."""

from dataclasses import dataclass

from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec


@dataclass
class _Entry:
    status: str = "experimental"


class FakeRegistry:
    def __init__(self):
        self.rows = {}
        self.promotions = []

    def get(self, model_id):
        return self.rows.get(model_id)

    def promote(self, model_id, to_status):
        self.promotions.append((model_id, to_status))
        self.rows[model_id].status = to_status


def _winning_returns(week: int) -> list[float]:
    # High-Sharpe, non-degenerate daily series (vol ~0.7%/day, mean 0.4%/day).
    # The small week-dependent term varies the per-round PSR slightly: identical
    # round PSRs would give std_ic=0 → ic_ir undefined → DSR fails for the
    # wrong reason (a test artifact, not gate behavior).
    return [
        0.004 + 0.0001 * week + 0.01 * ((i % 5) - 2) / 2 for i in range(300)
    ]


def _flat_returns() -> list[float]:
    # Near-zero-Sharpe noise. NOTE: a SCALED copy of the winner would be a
    # trap — Sharpe (and so PSR) is scale-invariant; the loser must differ in
    # SHAPE, not amplitude.
    return [0.002 * ((i % 3) - 1) for i in range(300)]


def test_full_promotion_path(tmp_path):
    t = StrategyTournament(
        domain="rstrat", state_path=tmp_path / "s.json", model_id_prefix="rstrat_"
    )
    registry = FakeRegistry()
    registry.rows["rstrat_alpha"] = _Entry()
    registry.rows["rstrat_beta"] = _Entry()
    # R sleeves have NO parent model — empty lineage (never rstrat_<self>).
    t.register_challenger(ChallengerSpec(name="alpha", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="beta", parent_model_id=""))
    for week in range(6):
        as_of = f"2026-06-{week + 1:02d}"
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="alpha", as_of=as_of, domain="rstrat",
                returns=_winning_returns(week),
            )
        )
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="beta", as_of=as_of, domain="rstrat",
                returns=_flat_returns(),
            )
        )
    board = t.compute_leaderboard()
    decisions = t.auto_promote_eligible(board, registry)
    promoted = [d for d in decisions if d.promoted]
    assert promoted, [d.reason for d in decisions]
    assert promoted[0].model_id == "rstrat_alpha"
    assert registry.promotions == [("rstrat_alpha", "shadow_production")]
    # Notes pinned by this passing test (source-verified, panel-queried):
    # (a) the pred_std floor is read via self.AUTO_PROMOTE_MIN_PRED_STD inside
    #     is_auto_promotable and auto_promote_eligible does NOT pass
    #     min_pred_std explicitly — so the winner (daily vol ~0.007, which
    #     FAILS the base 0.05 floor) promoting proves the T2 class-attr
    #     override actually binds on this path;
    # (b) baseline is StrategyTournament's baseline_psr=0.5 fallback
    #     (_measured_baseline_ic() is None — no `_baseline` challenger),
    #     so mean_ic 0.99 clears 0.5+0.02;
    # (c) this test targets auto_promote_eligible — the layer BELOW Task 10's
    #     _maybe_auto_promote pre-filter, so it stays valid after T10 lands.
    #     The FILTERED production path gets its own positive-promotion test
    #     in Task 10.


def test_base_tournament_model_id_is_identity(tmp_path):
    from sibyl.research.tournament import Tournament

    t = Tournament(domain="equities", state_path=tmp_path / "e.json")
    assert t.model_id_for("some_challenger") == "some_challenger"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/unit/research/test_rstrat_promotion_path.py -q`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'model_id_prefix'`

- [ ] **Step 3: Implement the hook**

In `src/sibyl/research/tournament.py`, add to `class Tournament` (near `is_auto_promotable`):

```python
    def model_id_for(self, challenger_name: str) -> str:
        """Registry model_id for a challenger. Base: identity. Subclasses whose
        registry rows are namespaced (rstrat_<name>, ocaml_<name>) override so
        auto_promote_eligible promotes the id that actually exists (wave-2 P0
        B2 — the bare-stem lookup hard-failed with no_registered_artifact)."""
        return challenger_name
```

In `auto_promote_eligible`, change the single line

```python
            model_id = entry.challenger_name
```

to

```python
            model_id = self.model_id_for(entry.challenger_name)
```

In `src/sibyl/research/strategy_tournament.py`, extend `StrategyTournament.__init__` signature with `model_id_prefix: str = ""` (after `max_active`), add `self.model_id_prefix = model_id_prefix` after the `super().__init__` call, and add the override:

```python
    def model_id_for(self, challenger_name: str) -> str:
        return f"{self.model_id_prefix}{challenger_name}"
```

In `scripts/run_r_strategies.py`: `run()` constructs `StrategyTournament(domain=DOMAIN, state_path=state_path, max_active=cap, model_id_prefix=MODEL_ID_PREFIX)`; in `score_into_tournament`, change the registration line to

```python
    if name not in tournament.state.challengers:
        # R sleeves have no parent/incumbent — empty lineage. (The old
        # parent_model_id=rstrat_<name> equalled the promotion target after the
        # B2 prefix fix and tripped the incumbent self-promotion refusal.)
        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=""))
```

(The `model_id` parameter of `score_into_tournament` becomes unused for lineage but is still returned by `_ensure_registry_entry` — leave its registry role untouched.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/research/test_rstrat_promotion_path.py tests/unit/research/test_auto_promote.py tests/unit/scripts/test_run_r_strategies.py -q`
Expected: all pass (auto_promote + run_r_strategies regression suites prove nothing else moved)

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/research/tournament.py src/sibyl/research/strategy_tournament.py scripts/run_r_strategies.py tests/unit/research/test_rstrat_promotion_path.py
git commit -m "fix(rstrat): model_id hook + empty parent lineage — promotion path reaches the registry (wave-2 P0 T3/B2)"
```

---

### Task 4: State reconciliation — ghosts + bogus lineage repair

**Files:**
- Modify: `scripts/run_r_strategies.py` (new `_reconcile_state` called from `run()`)
- Test: extend `tests/unit/scripts/test_run_r_strategies.py`

**Interfaces:**
- Produces: `_reconcile_state(tournament: StrategyTournament, discovered: set[str]) -> None` — (a) deactivates any ACTIVE state challenger not in `discovered` (the removed-file ghost that inflated everyone's DSR n_trials forever); (b) clears `parent_model_id` on any rstrat spec where it equals `strategy_model_id(name)` (repairs the 26 persisted bogus-lineage rows in-place, making Task 3's fix effective for the EXISTING gmk state, not just fresh registrations).

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/scripts/test_run_r_strategies.py
def test_reconcile_deactivates_ghost_challengers(tmp_path):
    from scripts.run_r_strategies import _reconcile_state
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="alive", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="deleted_sleeve", parent_model_id=""))
    _reconcile_state(t, discovered={"alive"})
    assert t.state.challengers["alive"]["active"] is True
    assert t.state.challengers["deleted_sleeve"]["active"] is False


def test_reconcile_clears_bogus_parent_lineage(tmp_path):
    from scripts.run_r_strategies import _reconcile_state
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    # The wave-1 registration shape: parent_model_id == rstrat_<name>.
    t.register_challenger(ChallengerSpec(name="kalman_trend", parent_model_id="rstrat_kalman_trend"))
    _reconcile_state(t, discovered={"kalman_trend"})
    assert t.state.challengers["kalman_trend"]["parent_model_id"] == ""


def test_reconcile_is_idempotent(tmp_path):
    from scripts.run_r_strategies import _reconcile_state
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="a", parent_model_id=""))
    _reconcile_state(t, discovered={"a"})
    before = dict(t.state.challengers)
    _reconcile_state(t, discovered={"a"})
    assert t.state.challengers == before
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_run_r_strategies.py -q -k reconcile`
Expected: FAIL — `ImportError: cannot import name '_reconcile_state'`

- [ ] **Step 3: Implement**

In `scripts/run_r_strategies.py`, add:

```python
def _reconcile_state(tournament: StrategyTournament, discovered: set[str]) -> None:
    """Repair persisted tournament state against the on-disk suite.

    (a) Ghost challengers: a deleted/retired ``.R`` file left its challenger
    active=True forever — stale leaderboard rows AND a permanently inflated
    n_active → DSR n_trials for every live sleeve. Deactivate them (rounds and
    the trial-ledger entry survive; only the ACTIVE flag drops).

    (b) Bogus lineage: wave-1 registered parent_model_id = rstrat_<name>,
    which equals the (fixed) promotion target and trips the incumbent
    self-promotion refusal. R sleeves have no parent — clear it.
    """
    changed = False
    for name, spec in tournament.state.challengers.items():
        if spec.get("active", True) and name not in discovered:
            spec["active"] = False
            changed = True
            logger.info("run_r_strategies: deactivated ghost challenger %s (no .R on disk)", name)
        if spec.get("parent_model_id") == strategy_model_id(name):
            spec["parent_model_id"] = ""
            changed = True
            logger.info("run_r_strategies: cleared bogus parent lineage on %s", name)
    if changed:
        tournament.state.save(tournament.state_path)
```

Call it in `run()` immediately after the tournament is constructed:

```python
    tournament = StrategyTournament(
        domain=DOMAIN, state_path=state_path, max_active=cap, model_id_prefix=MODEL_ID_PREFIX
    )
    _reconcile_state(tournament, discovered={name for name, _ in strategies})
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_run_r_strategies.py -q`
Expected: all pass (including the wave-1 roster-cap + resume regressions)

- [ ] **Step 5: Commit**

```bash
git add scripts/run_r_strategies.py tests/unit/scripts/test_run_r_strategies.py
git commit -m "fix(rstrat): reconcile state — deactivate ghost challengers + repair bogus parent lineage (wave-2 P0 T4)"
```

---

### Task 5: Trial-ledger permanence (n_trials floor)

**Files:**
- Modify: `src/sibyl/research/strategy_tournament.py` (`n_trials_floor` + `_effective_n_trials` override)
- Modify: `src/sibyl/research/strategy_trials.py` (add `domain_n_trials`)
- Modify: `scripts/run_r_strategies.py` (seed trials + pass floor, fail-soft)
- Test: extend `tests/unit/research/test_strategy_tournament_gate.py`; extend `tests/unit/scripts/test_run_r_strategies.py`

**Interfaces:**
- Produces: `StrategyTournament.__init__(..., n_trials_floor: int = 0)`; `_effective_n_trials(concurrent)` returns `max(min(max(concurrent, self.n_trials_floor), DSR_TRIALS_CAP), 1)`.
- Produces: `strategy_trials.domain_n_trials(db, domain: str) -> int` — `SELECT COUNT(*) FROM strategy_trials WHERE domain = %s`.
- Consumes: existing `strategy_trials.register_seed_trial(db, *, strategy, domain)` (PG migration 051; returns bool).

Semantics (spec §3.3): culling a sleeve deactivates its challenger (Task 4 ghosts / Task 13 retire), which would DROP `n_active` and quietly weaken everyone's DSR deflation — selection-bias laundering. The floor pins `n_trials` to the ever-tried count from the append-only PG ledger, so retirement frees compute but never statistical penalty. Fail-soft: no DB (mac dev, CI without PG) → floor 0 → today's behavior exactly.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/research/test_strategy_tournament_gate.py
def test_n_trials_floor_pins_deflation(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json", n_trials_floor=30)
    assert t._effective_n_trials(26) == 30   # ever-tried > concurrent → floor wins
    assert t._effective_n_trials(40) == 40   # concurrent > floor → concurrent wins


def test_n_trials_floor_default_is_no_op(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    assert t._effective_n_trials(26) == 26
```

```python
# append to tests/unit/scripts/test_run_r_strategies.py
def test_run_seeds_trials_and_floors_n_trials(tmp_path, monkeypatch):
    """run() must (fail-soft) seed strategy_trials for each discovered sleeve
    and pass the domain ever-tried count as the tournament's n_trials_floor."""
    from scripts import run_r_strategies as rrs

    calls = {"seeded": [], "floor": None}

    class FakeDB:
        pass

    def fake_get_db():
        return FakeDB()

    def fake_seed(db, *, strategy, domain):
        calls["seeded"].append((strategy, domain))
        return True

    def fake_count(db, domain):
        return 31

    monkeypatch.setattr(rrs, "_get_db", fake_get_db)
    monkeypatch.setattr("sibyl.research.strategy_trials.register_seed_trial", fake_seed)
    monkeypatch.setattr("sibyl.research.strategy_trials.domain_n_trials", fake_count)
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "alpha.R").write_text("# stub")
    t = rrs.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=lambda *a, **k: None,
    )
    assert ("alpha", "rstrat") in calls["seeded"]
    assert t.n_trials_floor == 31


def test_run_without_db_is_unchanged(tmp_path, monkeypatch):
    from scripts import run_r_strategies as rrs

    monkeypatch.setattr(rrs, "_get_db", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "alpha.R").write_text("# stub")
    t = rrs.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=lambda *a, **k: None,
    )
    assert t.n_trials_floor == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py tests/unit/scripts/test_run_r_strategies.py -q -k "floor or trials"`
Expected: FAIL — unexpected keyword `n_trials_floor` / missing `_get_db`

- [ ] **Step 3: Implement**

`strategy_trials.py` — add:

```python
_COUNT_DOMAIN = "SELECT COUNT(*) FROM strategy_trials WHERE domain = %s"


def domain_n_trials(db: Any, domain: str) -> int:
    """Ever-tried trial count for ONE domain (the per-domain DSR floor —
    the global current_n_trials() spans all domains and would over-deflate)."""
    row = db.execute_returning(_COUNT_DOMAIN, (domain,))
    return int(row[0][0]) if row else 0
```

(Match the module's existing `execute_returning` result-shape convention — check `current_n_trials` two lines above and mirror it exactly.)

`strategy_tournament.py` — extend `StrategyTournament.__init__` with `n_trials_floor: int = 0`, store `self.n_trials_floor = max(int(n_trials_floor), 0)`, and add:

```python
    def _effective_n_trials(self, concurrent: int) -> int:
        """Wave-2 P0: deflate by the EVER-TRIED count, never just the current
        roster — culling a dud frees compute, not statistical penalty (the
        cull-then-DSR-weakens laundering the panel flagged). Floor comes from
        the append-only PG strategy_trials ledger; 0 (no DB) = base behavior."""
        from sibyl.research.tournament import DSR_TRIALS_CAP

        return max(min(max(concurrent, self.n_trials_floor), DSR_TRIALS_CAP), 1)
```

`run_r_strategies.py` — add a module-level seam + wire into `run()`:

```python
def _get_db():
    from sibyl.db import get_db

    return get_db()


def _seed_trials_and_floor(strategies: list[tuple[str, str]]) -> int:
    """Best-effort: seed the append-only trial ledger for each discovered
    sleeve and return the domain's ever-tried count (the DSR floor).
    Fail-soft to 0 — a missing DB must never block the weekly scoring."""
    try:
        from sibyl.research import strategy_trials

        db = _get_db()
        for name, _ in strategies:
            try:
                strategy_trials.register_seed_trial(db, strategy=name, domain=DOMAIN)
            except Exception:  # noqa: BLE001 — per-row dedup/infra noise is fine
                logger.debug("trial seed skipped for %s", name, exc_info=True)
        return strategy_trials.domain_n_trials(db, DOMAIN)
    except Exception:  # noqa: BLE001 — no PG on this host
        logger.warning("run_r_strategies: strategy_trials unavailable — n_trials floor = 0")
        return 0
```

In `run()`: `floor = _seed_trials_and_floor(strategies)` before constructing the tournament; pass `n_trials_floor=floor` into `StrategyTournament(...)`. Expose `t.n_trials_floor` (already stored by `__init__`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py tests/unit/scripts/test_run_r_strategies.py tests/unit/research/test_cumulative_trials.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/research/strategy_tournament.py src/sibyl/research/strategy_trials.py scripts/run_r_strategies.py tests/
git commit -m "feat(rstrat): ever-tried n_trials floor via strategy_trials ledger (wave-2 P0 T5)"
```

---

### Task 6: Streak pauses on unscored weeks

**Files:**
- Modify: `src/sibyl/research/strategy_tournament.py` (override `_consecutive_lead_streak`)
- Test: extend `tests/unit/research/test_strategy_tournament_gate.py`

**Interfaces:**
- Consumes: base `Tournament._consecutive_lead_streak` walks `round_at` groups newest-first and **breaks** when the challenger has no round in a group (`this_r is None`) — so a deploy-storm timeout RESETS a promotion streak (the copula_pairs failure mode; deploy-storm weeks silently reshape the leaderboard).
- Produces: `StrategyTournament._consecutive_lead_streak` — identical logic except an absent week is SKIPPED (pause); a *scored* non-lead round still breaks. Base Tournament (binary domains) unchanged.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/research/test_strategy_tournament_gate.py
from sibyl.research.strategy_tournament import score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec


def _round(t, name, as_of, daily=0.004):
    t.record_round(
        score_round_for_strategy_pnl(
            challenger_name=name, as_of=as_of, domain="rstrat",
            returns=[daily + 0.01 * ((i % 5) - 2) / 2 for i in range(300)],
        )
    )


def test_unscored_week_pauses_streak(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    for wk in ("2026-06-01", "2026-06-08", "2026-06-15", "2026-06-22"):
        _round(t, "lead", wk, daily=0.006)
        _round(t, "other", wk, daily=0.0005)
    # Deploy-storm week: only `other` scores; `lead` timed out.
    _round(t, "other", "2026-06-29", daily=0.0005)
    # Base semantics would reset to 0 here; wave-2 semantics: pause → streak
    # still counts the 4 scored lead weeks.
    assert t._consecutive_lead_streak("lead") == 4


def test_streak_resumes_after_pause(tmp_path):
    """lead, absent, lead → both scored leads count (pause is transparent)."""
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    _round(t, "lead", "2026-06-01", daily=0.006)
    _round(t, "other", "2026-06-01", daily=0.0005)
    _round(t, "other", "2026-06-08", daily=0.0005)  # lead absent this week
    _round(t, "lead", "2026-06-15", daily=0.006)
    _round(t, "other", "2026-06-15", daily=0.0005)
    assert t._consecutive_lead_streak("lead") == 2


def test_scored_loss_still_resets_streak(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    _round(t, "lead", "2026-06-01", daily=0.006)
    _round(t, "other", "2026-06-01", daily=0.0005)
    # Scored week where `lead` does NOT lead: hard reset.
    _round(t, "lead", "2026-06-08", daily=0.0001)
    _round(t, "other", "2026-06-08", daily=0.006)
    assert t._consecutive_lead_streak("lead") == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py -q -k streak`
Expected: `test_unscored_week_pauses_streak` FAILS (streak == 0 under base semantics)

- [ ] **Step 3: Implement the override**

In `StrategyTournament` (copy the base loop, one change — the `continue`):

```python
    def _consecutive_lead_streak(self, challenger_name: str) -> int:
        """Wave-2 P0 scored-vs-skipped protocol: an UNSCORED week (timeout /
        deploy-storm / missing package) PAUSES the streak instead of resetting
        it — the sleeve wasn't beaten, it wasn't measured. A SCORED non-lead
        round still resets. Base (binary) tournaments keep reset-on-absent:
        their challengers score every settlement round by construction, so
        absence there really is signal."""
        from sibyl.research.tournament import RoundResult

        rounds_by_at: dict[str, dict[str, RoundResult]] = {}
        for raw in self.state.rounds:
            r = RoundResult(**{k: raw[k] for k in raw if k in RoundResult.__dataclass_fields__})
            rounds_by_at.setdefault(r.round_at, {})[r.challenger_name] = r
        streak = 0
        for at in sorted(rounds_by_at.keys(), reverse=True):
            cohort = rounds_by_at[at]
            this_r = cohort.get(challenger_name)
            if this_r is None or this_r.ic is None:
                continue  # unscored round for THIS sleeve → pause, not reset
            best_other = max(
                (r.ic for n, r in cohort.items() if n != challenger_name and r.ic is not None),
                default=None,
            )
            if this_r.ic > self._baseline_reference_ic() + self.promotion_ic_delta and (
                best_other is None or this_r.ic > best_other
            ):
                streak += 1
            else:
                break
        return streak
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/unit/research/test_strategy_tournament_gate.py tests/unit/research/test_auto_promote.py tests/unit/research/test_leaderboard_effective_n.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/research/strategy_tournament.py tests/unit/research/test_strategy_tournament_gate.py
git commit -m "feat(rstrat): unscored weeks pause (not reset) promotion streaks (wave-2 P0 T6)"
```

---

### Task 7: Contract v2 — weights emission plumbing (R + Python)

**Files:**
- Modify: `r_strategies/_common.R` (accept `--weights-out`; add `rstrat_write_weights`)
- Modify: `r_strategies/CONTRACT.md` (v2 output section)
- Modify: `src/sibyl/research/r_strategy_runner.py` (`weights_out` passthrough; `RStrategyResult.weights_path`/`n_weights`)
- Modify: `r_strategies/reference_xsec_reversal.R` (retrofit: emit weights — the exemplar)
- Test: extend `tests/unit/research/test_r_strategy_runner.py`; create `tests/unit/research/test_weights_returns_consistency.py`

**Interfaces:**
- Produces (R): `rstrat_parse_args()` additionally returns `weights_out` (NULL when flag absent — old invocations unchanged); `rstrat_write_weights(out_path, dates, weights_list)` writes JSONL `{"date": "...", "weights": {"TICK": w, ...}}` one line per rebalance date ascending, dropping non-finite weights, `mkdir -p` like `rstrat_write_returns`.
- Produces (Python): `run_r_strategy(..., weights_out: str | None = None)` appends `--weights-out <path>` when set; `RStrategyResult` gains `weights_path: str | None = None`, `n_weights: int = 0` (lines successfully parsed after the run); `score_r_strategy(..., weights_out=None)` passes through and returns the result unchanged otherwise.
- Produces: `load_weights(path: str | None) -> list[tuple[str, dict[str, float]]]` in `r_strategy_runner.py` — `(date, {ticker: w})` ascending; missing/unreadable → `[]` (same fail-soft convention as `_load_returns`).
- **Contract semantic (CONTRACT.md v2, verbatim):** `weights[t]` is the book HELD OVER the return interval ending at the NEXT emitted return date — i.e. `return[t+1] = Σ_i weights[t][i] × asset_return_i[t+1]` (gross). Weights and returns MUST come from the same signal vector in the same pass; emitting weights from a second code path is forbidden.

- [ ] **Step 1: Write the failing Python tests**

```python
# append to tests/unit/research/test_r_strategy_runner.py
def test_run_passes_weights_out_flag(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class P:
            returncode = 0
            stderr = ""

        return P()

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    monkeypatch.setattr(rr.shutil, "which", lambda _: "/usr/bin/Rscript")
    wpath = str(tmp_path / "w.jsonl")
    res = rr.run_r_strategy(
        "s.R", "2026-07-23", str(tmp_path / "r.jsonl"), weights_out=wpath
    )
    assert "--weights-out" in captured["cmd"]
    assert wpath in captured["cmd"]
    assert res.weights_path == wpath


def test_no_weights_flag_when_unset(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd

        class P:
            returncode = 0
            stderr = ""

        return P()

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    monkeypatch.setattr(rr.shutil, "which", lambda _: "/usr/bin/Rscript")
    rr.run_r_strategy("s.R", "2026-07-23", str(tmp_path / "r.jsonl"))
    assert "--weights-out" not in captured["cmd"]


def test_load_weights_parses_and_fails_soft(tmp_path):
    from sibyl.research.r_strategy_runner import load_weights

    p = tmp_path / "w.jsonl"
    p.write_text(
        '{"date": "2026-07-01", "weights": {"AAA": 0.5, "BBB": -0.5}}\n'
        '{"date": "2026-07-02", "weights": {"AAA": 0.25, "BBB": -0.25, "CCC": 0.5}}\n'
    )
    ws = load_weights(str(p))
    assert ws[0][0] == "2026-07-01" and ws[0][1]["BBB"] == -0.5
    assert load_weights(str(tmp_path / "absent.jsonl")) == []
    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n")
    assert load_weights(str(bad)) == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_r_strategy_runner.py -q -k weights`
Expected: FAIL — unexpected keyword `weights_out` / missing `load_weights`

- [ ] **Step 3: Implement the Python side**

`r_strategy_runner.py`: add the two fields to `RStrategyResult` (`weights_path: str | None = None`, `n_weights: int = 0`); `run_r_strategy` gains `weights_out: str | None = None` and appends `["--weights-out", weights_out]` to `cmd` when set; on success populate `weights_path=weights_out` and `n_weights=len(load_weights(weights_out))`. Add:

```python
def load_weights(path: str | None) -> list[tuple[str, dict[str, float]]]:
    """(date, {ticker: weight}) rows from a contract-v2 weights JSONL,
    ascending. Missing/unreadable/malformed → [] — same fail-soft convention
    as _load_returns (a broken weights file must not fail the RETURNS round;
    it only makes the sleeve promotion-ineligible this run)."""
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    out: list[tuple[str, dict[str, float]]] = []
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            w = row.get("weights")
            if not isinstance(w, dict):
                return []
            out.append((str(row["date"]), {str(k): float(v) for k, v in w.items()}))
    except (json.JSONDecodeError, OSError, ValueError, TypeError, KeyError):
        return []
    return sorted(out, key=lambda t: t[0])
```

(add `import json` / `from pathlib import Path` to the module imports; `score_r_strategy` gains `weights_out: str | None = None` passed through to `run_r_strategy`.)

- [ ] **Step 4: Implement the R side**

`_common.R` — extend `rstrat_parse_args()` to also recognize an optional `--weights-out <path>` (same fail-loud duplicate-flag handling as the existing flags; absent → `NULL` in the returned list). Add beside `rstrat_write_returns`:

```r
# Contract v2 (wave-2): emit the book HELD OVER the next return interval.
# weights_list: named list keyed by date string -> named numeric vector of
# per-ticker weights. Non-finite weights are dropped per-date; an empty book
# writes the date with an empty object (a valid flat day).
rstrat_write_weights <- function(out_path, weights_list) {
  dir.create(dirname(out_path), recursive = TRUE, showWarnings = FALSE)
  con <- file(out_path, open = "w")
  on.exit(close(con))
  for (d in names(weights_list)) {
    w <- weights_list[[d]]
    w <- w[is.finite(w)]
    writeLines(jsonlite::toJSON(
      list(date = d, weights = as.list(w)),
      auto_unbox = TRUE, digits = 10
    ), con)
  }
  invisible(out_path)
}
```

Retrofit `reference_xsec_reversal.R` (the exemplar): capture the per-date weight vector it already computes for its book (the output of `rstrat_neutralize_weights`) into a `weights_list[[as.character(date_t)]]`, and after the existing `rstrat_write_returns(...)` call add:

```r
if (!is.null(args$weights_out)) {
  rstrat_write_weights(args$weights_out, weights_list)
}
```

The daily return the script emits for date t+1 must remain EXACTLY `sum(weights_list[[t]] * asset_returns[t+1, names(w)])` — do not restructure the signal math; only capture the existing vector.

- [ ] **Step 5: Write the reconciliation test (runs where Rscript exists; skips elsewhere)**

```python
# tests/unit/research/test_weights_returns_consistency.py
"""Contract-v2 invariant: return[t+1] == Σ w[t]·asset_return[t+1] (gross).
Runs the REAL reference sleeve against a tiny synthetic parquet panel; skipped
on hosts without Rscript+nanoparquet (gmk runners have both)."""

import math
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("Rscript") is None, reason="Rscript not on PATH"
)

R_DIR = Path(__file__).resolve().parents[3] / "r_strategies"


def _write_panel(data_dir: Path) -> None:
    """5 tickers x 260 business days of deterministic OHLCV parquet."""
    import pandas as pd

    dates = pd.bdate_range("2025-06-02", periods=260)
    for i, tick in enumerate(["AAA", "BBB", "CCC", "DDD", "EEE"]):
        base = 100.0 + 10 * i
        close = [base * (1 + 0.001 * ((j * (i + 3)) % 7 - 3)) for j in range(len(dates))]
        df = pd.DataFrame(
            {
                "date": dates,
                "open": close,
                "high": [c * 1.01 for c in close],
                "low": [c * 0.99 for c in close],
                "close": close,
                "volume": [1e6] * len(dates),
                "vwap": close,
            }
        )
        df.to_parquet(data_dir / f"{tick}.parquet", index=False)


def test_reference_sleeve_weights_reconcile(tmp_path):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir)
    out = tmp_path / "returns.jsonl"
    wout = tmp_path / "weights.jsonl"
    proc = subprocess.run(
        [
            "Rscript", str(R_DIR / "reference_xsec_reversal.R"),
            "--as-of", "2026-06-01", "--data-dir", str(data_dir),
            "--out", str(out), "--weights-out", str(wout),
        ],
        capture_output=True, text=True, timeout=300,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": __import__("os").environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

    from sibyl.research.r_strategy_runner import load_weights
    from sibyl.research.strategy_tournament import _load_returns

    returns = _load_returns(str(out))
    weights = load_weights(str(wout))
    assert weights, "reference sleeve must emit weights under --weights-out"

    # Rebuild asset returns from the panel and verify Σ w[t]·r[t+1] == return[t+1].
    import json

    import pandas as pd

    ret_rows = [json.loads(ln) for ln in out.read_text().splitlines() if ln.strip()]
    ret_by_date = {r["date"]: r["return"] for r in ret_rows}
    panel = {
        f.stem: pd.read_parquet(f).set_index("date")["close"] for f in data_dir.glob("*.parquet")
    }
    wd = dict(weights)
    dates = sorted(ret_by_date)
    checked = 0
    for t_prev, t_cur in zip(dates, dates[1:]):
        w = wd.get(t_prev)
        if w is None:
            continue
        implied = 0.0
        for tick, wt in w.items():
            s = panel[tick]
            p_prev, p_cur = s.loc[t_prev], s.loc[t_cur]
            implied += wt * (p_cur / p_prev - 1.0)
        assert math.isclose(implied, ret_by_date[t_cur], rel_tol=1e-9, abs_tol=1e-12), (
            t_cur, implied, ret_by_date[t_cur],
        )
        checked += 1
    assert checked >= 20, "too few overlapping weight/return dates to trust the reconciliation"
    assert returns  # returns loaded fine through the standard reader too
```

Run: `.venv/bin/python -m pytest tests/unit/research/test_weights_returns_consistency.py -q`
Expected on a host with R: PASS (fix the sleeve retrofit until the invariant holds — this test is the contract). On mac without R: `1 skipped`.

- [ ] **Step 6: Update CONTRACT.md**

Add a `## Output v2 — target weights (wave-2)` section after the existing Output section, stating: the optional `--weights-out` flag; the JSONL shape; the exact `return[t+1] = Σ weights[t] × asset_return[t+1]` invariant; the same-pass single-signal-vector requirement (second code paths forbidden); that weights emission is REQUIRED for promotion eligibility; and the book conventions (`neutral`: Σ|w| = 1, `long_only`: Σw ∈ [0,1]) declared in `roster.toml`.

- [ ] **Step 7: Mark the reference sleeve as v2 in the roster**

In `r_strategies/roster.toml`, set `weights = true` on `[reference_xsec_reversal]`.

- [ ] **Step 8: Run the full affected suites + commit**

Run: `.venv/bin/python -m pytest tests/unit/research/test_r_strategy_runner.py tests/unit/research/test_weights_returns_consistency.py -q`

```bash
git add r_strategies/_common.R r_strategies/CONTRACT.md r_strategies/reference_xsec_reversal.R r_strategies/roster.toml src/sibyl/research/r_strategy_runner.py tests/
git commit -m "feat(rstrat): contract v2 — same-run weights emission + reconciliation invariant (wave-2 P0 T7)"
```

---

### Task 8: Net-of-cost scoring

**Files:**
- Modify: `src/sibyl/research/r_strategy_runner.py` (`score_r_strategy` nets returns before scoring)
- Modify: `scripts/run_r_strategies.py` (pass roster cost params + weights path)
- Test: extend `tests/unit/research/test_r_strategy_runner.py`

**Interfaces:**
- Produces: `apply_cost_model(returns: list[tuple[str, float]], weights: list[tuple[str, dict[str, float]]], *, cost_bps: float, assumed_daily_turnover: float) -> list[float]` in `r_strategy_runner.py`. `returns` here is date-tagged: add `_load_dated_returns(path) -> list[tuple[str, float]]` (same parser as `_load_returns` but keeps dates; `_load_returns` stays untouched for every other caller).
- Cost rule (spec §3.5, verbatim): with weights — `turnover_{t+1} = 0.5 × Σ_i |w_t[i] − w_{t-1}[i]|` (union of tickers, missing = 0; the FIRST weight date charges entry turnover `0.5 × Σ|w_0|`), `net_{t+1} = gross_{t+1} − turnover_{t+1} × cost_bps / 1e4`, charged on the return row that FOLLOWS each weight date; return dates with no preceding weight date are uncharged. Without weights — every return is charged the flat drag `assumed_daily_turnover × cost_bps / 1e4`.
- `score_r_strategy` gains `cost_bps: float = 0.0, assumed_daily_turnover: float = 0.0` (defaults 0 → today's gross behavior bit-identical); when either is non-zero it loads dated returns + weights, nets, and calls `score_round_for_strategy_pnl(returns=net_series, ...)` (in-memory list — the JSONL on disk stays GROSS; snapshots and the meta-layer consume gross + apply their own declared costs).
- `run_r_strategies.run()` passes `cost_bps=row.cost_bps, assumed_daily_turnover=row.assumed_daily_turnover, weights_out=<out_dir>/weights/<name>.jsonl if row.weights else None` from the Task-1 roster.
- RoundResult `notes` must append `net_of_cost(cost_bps=<x>)` so a leaderboard row is self-describing.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/research/test_r_strategy_runner.py
def test_cost_model_with_weights():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d1", 0.010), ("d2", 0.020), ("d3", -0.005)]
    weights = [
        ("d1", {"A": 0.5, "B": -0.5}),          # entry: turnover 0.5
        ("d2", {"A": 0.25, "B": -0.25, "C": 0.5}),  # 0.5*(0.25+0.25+0.5)=0.5
    ]
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # d1: no weight date precedes it → uncharged.
    assert net[0] == 0.010
    # d2 follows w[d1] (entry): 0.020 − 0.5×10/1e4 = 0.0195
    assert abs(net[1] - 0.0195) < 1e-12
    # d3 follows w[d2]: −0.005 − 0.5×10/1e4 = −0.0055
    assert abs(net[2] - (-0.0055)) < 1e-12


def test_cost_model_gap_accumulates_all_pending_turnover():
    """PANEL FINDING (3 legs): several weight dates inside one return gap
    (exactly what halt-gap-dropped days produce) must ALL land on the next
    return row — the charge-only-the-latest walker stranded the rest."""
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d3", 0.020)]
    weights = [("d1", {"A": 1.0}), ("d2", {"A": 0.0, "B": 1.0})]
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # entry 0.5 + full swap 1.0 = 1.5 turnover → 0.020 − 1.5×10/1e4 = 0.0185
    assert abs(net[0] - 0.0185) < 1e-12


def test_cost_model_duplicate_weight_dates_accumulate():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d2", 0.010)]
    weights = [("d1", {"A": 1.0}), ("d1", {"A": 0.0})]  # two books, one date
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    # entry 0.5 + reversal 0.5 = 1.0 turnover → 0.010 − 1.0×10/1e4 = 0.009
    assert abs(net[0] - 0.009) < 1e-12


def test_cost_model_trailing_weight_uncharged():
    from sibyl.research.r_strategy_runner import apply_cost_model

    returns = [("d2", 0.010)]
    weights = [("d1", {"A": 1.0}), ("d3", {"A": 0.0})]  # d3 after last return
    net = apply_cost_model(returns, weights, cost_bps=10.0, assumed_daily_turnover=0.0)
    assert abs(net[0] - (0.010 - 0.5 * 10 / 1e4)) < 1e-12  # only d1 charged


def test_cost_model_without_weights_flat_drag():
    from sibyl.research.r_strategy_runner import apply_cost_model

    net = apply_cost_model(
        [("d1", 0.01), ("d2", 0.01)], [], cost_bps=5.0, assumed_daily_turnover=0.25
    )
    drag = 0.25 * 5.0 / 1e4
    assert all(abs(n - (0.01 - drag)) < 1e-12 for n in net)


def test_zero_cost_is_bit_identical_gross(tmp_path, monkeypatch):
    from sibyl.research import r_strategy_runner as rr

    out = tmp_path / "r.jsonl"
    out.write_text('{"date":"d1","return":0.01}\n{"date":"d2","return":0.02}\n')
    monkeypatch.setattr(
        rr, "run_r_strategy",
        lambda *a, **k: rr.RStrategyResult(name="x", returns_path=str(out), n_returns=2, ok=True),
    )
    r_gross = rr.score_r_strategy(
        "s.R", challenger_name="x", as_of="2026-07-23", out_path=str(out)
    )
    r_net0 = rr.score_r_strategy(
        "s.R", challenger_name="x", as_of="2026-07-23", out_path=str(out),
        cost_bps=0.0, assumed_daily_turnover=0.25,
    )
    assert r_gross.ic == r_net0.ic  # cost_bps=0 → no drag regardless of turnover default
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/research/test_r_strategy_runner.py -q -k cost`
Expected: FAIL — `apply_cost_model` missing

- [ ] **Step 3: Implement**

```python
# in r_strategy_runner.py
def _load_dated_returns(path: str | None) -> list[tuple[str, float]]:
    """(date, return) rows — the date-keeping twin of _load_returns (which
    stays untouched for its other callers). Same fail-soft → []."""
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    out: list[tuple[str, float]] = []
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            val = row.get("return", row.get("daily_return"))
            if val is not None:
                out.append((str(row.get("date", "")), float(val)))
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return []
    return out


def apply_cost_model(
    returns: list[tuple[str, float]],
    weights: list[tuple[str, dict[str, float]]],
    *,
    cost_bps: float,
    assumed_daily_turnover: float,
) -> list[float]:
    """Net a GROSS dated return series by the pre-registered cost model
    (spec 2026-07-23 §3.5). With weights: every weight date's turnover
    (0.5·Σ|Δw|; entry turnover 0.5·Σ|w_0| on the first) is charged on the
    FIRST return row strictly after it. A return row that follows SEVERAL
    weight dates (halt-gap-dropped days) accumulates ALL of them — panel
    finding 2026-07-23: a charge-only-the-latest walker silently stranded
    the intermediate turnovers (cost evasion for churny sleeves). Trailing
    weight dates with no later return row are uncharged by design (w[t]
    pays on the interval it opens; an unrealized interval has no return to
    net). Without weights: flat assumed-turnover drag every day.
    cost_bps=0 → identity."""
    if cost_bps <= 0:
        return [r for _, r in returns]
    if not weights:
        drag = assumed_daily_turnover * cost_bps / 1e4
        return [r - drag for _, r in returns]
    turnover_by_date: dict[str, float] = {}
    prev: dict[str, float] = {}
    for d, w in weights:
        keys = set(prev) | set(w)
        step = 0.5 * sum(abs(w.get(k, 0.0) - prev.get(k, 0.0)) for k in keys)
        # Duplicate weight dates ACCUMULATE — a buggy sleeve emitting two
        # books for one date must not silently lose the first hop's cost.
        turnover_by_date[d] = turnover_by_date.get(d, 0.0) + step
        prev = w
    wdates = sorted(turnover_by_date)
    net: list[float] = []
    wi = -1  # highest weight-date index already charged
    for d, r in returns:
        turned = 0.0
        while wi + 1 < len(wdates) and wdates[wi + 1] < d:
            wi += 1
            turned += turnover_by_date[wdates[wi]]  # each date charged exactly once
        net.append(r - turned * cost_bps / 1e4)
    return net
```

`score_r_strategy`: after the existing `result`/`n_returns` checks, when `cost_bps > 0`:

```python
    dated = _load_dated_returns(out_path)
    w = load_weights(result.weights_path)
    rets = apply_cost_model(dated, w, cost_bps=cost_bps, assumed_daily_turnover=assumed_daily_turnover)
    rr = score_round_for_strategy_pnl(
        challenger_name=challenger_name, as_of=as_of, domain=domain,
        returns=rets, n_trials=n_trials, cohort_label=cohort_label,
    )
    rr = replace(rr, notes=rr.notes + f" net_of_cost(cost_bps={cost_bps:g})")
    return rr
```

(`from dataclasses import replace`; the `cost_bps == 0` path keeps the existing `returns_path=` call byte-identical.) `run_r_strategies.run()`: load the roster once (`roster = load_roster(Path(r_dir) / "roster.toml")`), and pass per-sleeve `cost_bps` / `assumed_daily_turnover` / `timeout_s` / `weights_out` into the scorer call.

- [ ] **Step 4: Run tests + commit**

Run: `.venv/bin/python -m pytest tests/unit/research/test_r_strategy_runner.py tests/unit/scripts/test_run_r_strategies.py -q`

```bash
git add src/sibyl/research/r_strategy_runner.py scripts/run_r_strategies.py tests/
git commit -m "feat(rstrat): net-of-cost scoring — turnover from v2 weights, pre-registered defaults (wave-2 P0 T8)"
```

---

### Task 9: Vintage snapshots

**Files:**
- Modify: `scripts/run_r_strategies.py` (`snapshot_returns` + call in `run()`)
- Test: extend `tests/unit/scripts/test_run_r_strategies.py`

**Interfaces:**
- Produces: `snapshot_returns(out_dir: str, as_of: str, ok_names: set[str]) -> Path` — copies `<name>.jsonl` (and `weights/<name>.jsonl`) into `out_dir/snapshots/asof=<as_of>/` **ONLY for sleeves in `ok_names`** (those whose run succeeded THIS run). PANEL FINDING (HIGH): a timed-out/failed sleeve leaves LAST week's file in `out_dir`; copying the whole dir would stamp stale output into this week's vintage as if fresh — the exact mixed-vintage leak the snapshots exist to prevent. A sleeve absent from a vintage is an honest gap (the meta entrant's freshness check treats it as unscored). Re-running the SAME as_of replaces that vintage; PRIOR vintages are never touched. Called at the end of `run()` after all sleeves scored, before auto-promote; `run()` passes `ok_names = {name for name, rr in results.items() if rr is not None}`. Fail-soft: snapshot failure logs at WARNING and never blocks scoring.

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/scripts/test_run_r_strategies.py
def test_snapshot_returns_copies_and_is_vintage_scoped(tmp_path):
    from scripts.run_r_strategies import snapshot_returns

    out = tmp_path / "returns"
    (out / "weights").mkdir(parents=True)
    (out / "alpha.jsonl").write_text('{"date":"d","return":0.01}\n')
    (out / "weights" / "alpha.jsonl").write_text('{"date":"d","weights":{"A":1.0}}\n')
    snap = snapshot_returns(str(out), "2026-07-23", ok_names={"alpha"})
    assert (snap / "alpha.jsonl").read_text().startswith('{"date"')
    assert (snap / "weights" / "alpha.jsonl").exists()
    # A LATER vintage never touches the earlier one.
    (out / "alpha.jsonl").write_text('{"date":"d","return":0.99}\n')
    snapshot_returns(str(out), "2026-07-30", ok_names={"alpha"})
    assert '"return":0.01' in (snap / "alpha.jsonl").read_text()


def test_snapshot_excludes_stale_failed_sleeves(tmp_path):
    """PANEL FINDING (HIGH): a sleeve that FAILED this run leaves last week's
    file in out_dir — it must NOT enter this week's vintage."""
    from scripts.run_r_strategies import snapshot_returns

    out = tmp_path / "returns"
    out.mkdir()
    (out / "fresh.jsonl").write_text("fresh\n")
    (out / "stale_from_last_week.jsonl").write_text("stale\n")
    snap = snapshot_returns(str(out), "2026-07-23", ok_names={"fresh"})
    assert (snap / "fresh.jsonl").exists()
    assert not (snap / "stale_from_last_week.jsonl").exists()


def test_snapshot_same_asof_replaces_itself(tmp_path):
    from scripts.run_r_strategies import snapshot_returns

    out = tmp_path / "returns"
    out.mkdir()
    (out / "a.jsonl").write_text("v1\n")
    snapshot_returns(str(out), "2026-07-23", ok_names={"a"})
    (out / "a.jsonl").write_text("v2\n")
    snap = snapshot_returns(str(out), "2026-07-23", ok_names={"a"})
    assert (snap / "a.jsonl").read_text() == "v2\n"
```

- [ ] **Step 2: Run to verify FAIL, then implement**

```python
# in run_r_strategies.py
import shutil


def snapshot_returns(out_dir: str, as_of: str, ok_names: set[str]) -> Path:
    """Append-only vintage snapshot (wave-2 §3.5): the weekly JSONLs are
    REGENERATED by current code each run — code-PIT for any cross-sleeve
    consumer (the meta entrant) exists only in these frozen copies. ONLY
    sleeves that succeeded THIS run are copied: a failed/timed-out sleeve
    leaves LAST week's file in out_dir, and copying it would stamp stale
    output into this vintage as fresh (panel finding — the mixed-vintage
    leak). Same-as_of re-runs replace their own vintage; prior vintages
    are immutable."""
    src = Path(out_dir)
    snap = src / "snapshots" / f"asof={as_of}"
    if snap.exists():
        shutil.rmtree(snap)
    snap.mkdir(parents=True)
    for name in sorted(ok_names):
        f = src / f"{name}.jsonl"
        if f.exists():
            shutil.copy2(f, snap / f.name)
        wf = src / "weights" / f"{name}.jsonl"
        if wf.exists():
            (snap / "weights").mkdir(exist_ok=True)
            shutil.copy2(wf, snap / "weights" / wf.name)
    logger.info("run_r_strategies: snapshot %s written (%d sleeves)", snap, len(ok_names))
    return snap
```

In `run()`, after the scoring loop and before `board = tournament.compute_leaderboard()`:

```python
    try:
        ok_names = {name for name, rr in results.items() if rr is not None}
        snapshot_returns(out_dir, as_of, ok_names)
    except Exception:  # noqa: BLE001 — snapshots must never block scoring
        logger.warning("run_r_strategies: snapshot failed", exc_info=True)
```

- [ ] **Step 3: Run tests + commit**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_run_r_strategies.py -q`

```bash
git add scripts/run_r_strategies.py tests/unit/scripts/test_run_r_strategies.py
git commit -m "feat(rstrat): append-only vintage snapshots of sleeve JSONLs (wave-2 P0 T9)"
```

---

### Task 10: Promotion-eligibility filter (kind / pit / weights)

**Files:**
- Modify: `scripts/run_r_strategies.py` (`_maybe_auto_promote` filters the board)
- Test: extend `tests/unit/scripts/test_run_r_strategies.py`

**Interfaces:**
- Consumes: Task-1 roster (`kind`, `pit_confidence`), Task-7 `RStrategyResult.n_weights`.
- Produces: `_maybe_auto_promote(tournament, registry, *, roster: dict[str, RosterRow], weights_emitted: dict[str, int])` — drops a leaderboard entry BEFORE `auto_promote_eligible` when `roster_row(...).kind != "strategy"`, or `pit_confidence != "high"`, or `weights_emitted.get(name, 0) == 0`. Dropped entries are logged with the reason (`promotion-ineligible: <why>`). `run()` collects `weights_emitted[name] = rr_result.n_weights` during the scoring loop (0 when scorer returned None). Everything reaching `auto_promote_eligible` is unchanged — the strict gate still applies.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/unit/scripts/test_run_r_strategies.py
def test_promotion_filter_blocks_null_and_weightless(tmp_path):
    from scripts.run_r_strategies import _maybe_auto_promote
    from sibyl.research.rstrat_roster import RosterRow
    from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(
        domain="rstrat", state_path=tmp_path / "s.json", model_id_prefix="rstrat_"
    )

    class Reg:
        def __init__(self):
            self.promotions = []

        def get(self, mid):
            class E:
                status = "experimental"

            return E()

        def promote(self, mid, to_status):
            self.promotions.append(mid)

    reg = Reg()
    # good_sleeve gets the WINNING shape (week-varied high Sharpe — reuse the
    # T3 fixture pattern); the others get flat/noise shapes so good_sleeve
    # leads every scored round. NOT scaled copies (Sharpe is scale-invariant).
    def winning(week):
        return [0.004 + 0.0001 * week + 0.01 * ((i % 5) - 2) / 2 for i in range(300)]

    def flat():
        return [0.002 * ((i % 3) - 1) for i in range(300)]

    for name in ("null_equal_weight", "no_weights_sleeve", "good_sleeve"):
        t.register_challenger(ChallengerSpec(name=name, parent_model_id=""))
    for wk in range(6):
        as_of = f"2026-06-{wk + 1:02d}"
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="good_sleeve", as_of=as_of, domain="rstrat",
                returns=winning(wk),
            )
        )
        for name in ("null_equal_weight", "no_weights_sleeve"):
            t.record_round(
                score_round_for_strategy_pnl(
                    challenger_name=name, as_of=as_of, domain="rstrat", returns=flat()
                )
            )
    roster = {
        "null_equal_weight": RosterRow(name="null_equal_weight", kind="null"),
        "no_weights_sleeve": RosterRow(name="no_weights_sleeve", weights=True),
        "good_sleeve": RosterRow(name="good_sleeve", weights=True),
    }
    _maybe_auto_promote(
        t, reg, roster=roster,
        weights_emitted={"good_sleeve": 200, "no_weights_sleeve": 0, "null_equal_weight": 200},
    )
    # POSITIVE assertion (panel finding — a "nothing bad promoted" check alone
    # is vacuous when nothing promotes at all): the gate-passing,
    # weights-emitting strategy MUST come through the FILTERED production
    # entry point; the null and the weightless sleeve must never appear.
    assert reg.promotions == ["rstrat_good_sleeve"]
```

- [ ] **Step 2: Run to verify FAIL, then implement**

Rewrite `_maybe_auto_promote`:

```python
def _maybe_auto_promote(
    tournament: StrategyTournament,
    registry: object | None,
    *,
    roster: dict[str, "RosterRow"] | None = None,
    weights_emitted: dict[str, int] | None = None,
) -> None:
    """Strict-gate promotion, with the wave-2 eligibility pre-filter: only
    kind=strategy, pit_confidence=high, weights-emitting sleeves may reach the
    gate (spec §3.2). Nulls/metas measure; they never promote."""
    if registry is None:
        logger.warning("run_r_strategies: model registry unavailable — skipping auto-promote")
        return
    from sibyl.research.rstrat_roster import roster_row

    roster = roster or {}
    weights_emitted = weights_emitted or {}
    leaderboard = tournament.compute_leaderboard()
    eligible = []
    for entry in leaderboard:
        row = roster_row(roster, entry.challenger_name)
        if row.kind != "strategy":
            logger.info("promotion-ineligible: %s (kind=%s)", entry.challenger_name, row.kind)
            continue
        if row.pit_confidence != "high":
            logger.info(
                "promotion-ineligible: %s (pit_confidence=%s)",
                entry.challenger_name, row.pit_confidence,
            )
            continue
        if weights_emitted.get(entry.challenger_name, 0) <= 0:
            logger.info(
                "promotion-ineligible: %s (no contract-v2 weights this run)",
                entry.challenger_name,
            )
            continue
        eligible.append(entry)
    if not eligible:
        return
    decisions = tournament.auto_promote_eligible(eligible, registry)
    promoted = [d.model_id for d in decisions if d.promoted and d.model_id]
    if promoted:
        logger.info("run_r_strategies: auto-promoted to shadow: %s", ", ".join(promoted))
```

`run()` threads `roster=roster, weights_emitted=weights_emitted` into the call (collect `weights_emitted[name] = res.n_weights if res is not None and hasattr(res, "n_weights") else 0` — NOTE: `score_r_strategy` returns a RoundResult, not the RStrategyResult; thread `n_weights` out by having `score_r_strategy` ALSO look at the runner result — simplest: `run()` checks `Path(weights_path).exists()` and counts via `load_weights` directly for sleeves whose roster row has `weights=True`).

- [ ] **Step 3: Run tests + commit**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_run_r_strategies.py -q`

```bash
git add scripts/run_r_strategies.py tests/unit/scripts/test_run_r_strategies.py
git commit -m "feat(rstrat): promotion eligibility pre-filter — kind/pit/weights (wave-2 P0 T10)"
```

---

### Task 11: Null sleeves

**Files:**
- Create: `r_strategies/null_equal_weight.R`
- Create: `r_strategies/null_shuffled.R`
- Modify: `r_strategies/roster.toml` (two `kind = "null"` rows, theme `"null"`)
- Test: extend `tests/unit/research/test_weights_returns_consistency.py` with a smoke test (skipif no Rscript)

**Interfaces:**
- Both obey CONTRACT v1 (returns only; `weights = false` — nulls are promotion-ineligible by kind, per Task 10, so v2 is unnecessary).
- **Trial-accounting rule (explicit, panel-queried):** nulls DO count in the active roster and DO get `strategy_trials` seed rows — they inflate `n_trials` by 2 permanently. This is INTENTIONAL and conservative (a harder promotion bar), and it keeps the accounting simple: everything on the board is a counted trial. Documented here so nobody "optimizes" it away as a bug.
- `null_equal_weight.R`: daily returns of the PIT equal-weight universe index — exactly `rstrat_market_index(data_dir, as_of)` differenced; it is the "just hold everything" null that exposes benchmark mis-specification (a bull tape ranks it high).
- `null_shuffled.R`: the same index return series block-shuffled (5-day blocks) with `set.seed(20260723)` — destroys temporal structure, preserves the marginal distribution; the "no timing skill possible" null.

- [ ] **Step 1: Write `null_equal_weight.R`**

```r
#!/usr/bin/env Rscript
# NULL SLEEVE (wave-2 P0): PIT equal-weight universe index, held passively.
# kind="null" in roster.toml — permanently promotion-ineligible + non-cullable.
# Purpose: anchors the DSR n_trials and exposes benchmark mis-specification —
# if this "strategy" ranks near the top, the tournament is rewarding beta,
# not skill.
source(file.path(dirname(sub("--file=", "", grep("--file=", commandArgs(FALSE), value = TRUE))), "_common.R"))

args <- rstrat_parse_args()
idx <- rstrat_market_index(args$data_dir, as_of = args$as_of)
if (is.null(idx) || nrow(idx) < 3) {
  rstrat_write_returns(args$out, character(0), numeric(0))
  quit(status = 0)
}
# Index prices -> daily fractional returns (the index builder already applied
# the coverage floor + halt-gap discipline upstream).
r <- diff(idx$price) / head(idx$price, -1)
rstrat_write_returns(args$out, idx$date[-1], r)
```

(Use the exact `_common.R` sourcing idiom and `rstrat_market_index` column names from the existing sleeves — copy the source line verbatim from `ibs_mean_reversion.R` and check the index frame's column names (`date`/`price` vs `index`) against `_common.R` before finalizing.)

- [ ] **Step 2: Write `null_shuffled.R`**

```r
#!/usr/bin/env Rscript
# NULL SLEEVE (wave-2 P0): the equal-weight index return series block-shuffled
# (5-day blocks, fixed seed) — marginals preserved, temporal structure
# destroyed. The "no timing skill is possible here" null: its PSR estimates
# the tournament's false-positive floor.
source(file.path(dirname(sub("--file=", "", grep("--file=", commandArgs(FALSE), value = TRUE))), "_common.R"))

args <- rstrat_parse_args()
idx <- rstrat_market_index(args$data_dir, as_of = args$as_of)
if (is.null(idx) || nrow(idx) < 8) {
  rstrat_write_returns(args$out, character(0), numeric(0))
  quit(status = 0)
}
r <- diff(idx$price) / head(idx$price, -1)
dates <- idx$date[-1]
set.seed(20260723)  # FIXED seed: this null must be identical across runs
blocks <- split(seq_along(r), ceiling(seq_along(r) / 5))
r_shuf <- unlist(lapply(sample(blocks), function(ix) r[ix]), use.names = FALSE)
rstrat_write_returns(args$out, dates, r_shuf[seq_along(dates)])
```

- [ ] **Step 3: Roster rows + smoke test**

```toml
[null_equal_weight]
kind = "null"
theme = "null"
book = "long_only"

[null_shuffled]
kind = "null"
theme = "null"
book = "long_only"
```

```python
# append to tests/unit/research/test_weights_returns_consistency.py
@pytest.mark.parametrize("sleeve", ["null_equal_weight.R", "null_shuffled.R"])
def test_null_sleeves_smoke(tmp_path, sleeve):
    data_dir = tmp_path / "prices"
    data_dir.mkdir()
    _write_panel(data_dir)
    out = tmp_path / "r.jsonl"
    proc = subprocess.run(
        ["Rscript", str(R_DIR / sleeve), "--as-of", "2026-06-01",
         "--data-dir", str(data_dir), "--out", str(out)],
        capture_output=True, text=True, timeout=120,
        env={"RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", "PATH": __import__("os").environ["PATH"]},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and len(out.read_text().splitlines()) > 100
```

- [ ] **Step 4: Run (on an R host) + commit**

Run: `.venv/bin/python -m pytest tests/unit/research/test_weights_returns_consistency.py -q -k null`

```bash
git add r_strategies/null_equal_weight.R r_strategies/null_shuffled.R r_strategies/roster.toml tests/
git commit -m "feat(rstrat): frozen null sleeves — EW index + block-shuffled (wave-2 P0 T11)"
```

---

### Task 12: Parallel runner + timeout tiers

**Files:**
- Modify: `scripts/run_r_strategies.py` (three-stage run loop; `--workers`)
- Modify: `src/sibyl/research/r_strategy_runner.py` (`extra_env` passthrough)
- Test: extend `tests/unit/scripts/test_run_r_strategies.py`

**Interfaces:**
- `run(..., workers: int = 4)`; CLI `--workers` (default 4).
- Stage A (sequential): reconcile state, seed trials, `_ensure_registry_entry`, `register_challenger` for new names.
- Stage B (parallel): `concurrent.futures.ThreadPoolExecutor(max_workers=workers)` maps the scorer over sleeves (threads are correct — the work is a blocking `subprocess.run`). Each call passes the roster `timeout_s` and a thread-partitioning env: `SIBYL_RSTRAT_CORES` (already consumed by `_common.R::rstrat_cores()` for the `mclapply` fan-outs — source-verified) **plus `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `MKL_NUM_THREADS` pinned to the same value** (panel finding: BLAS threading is what `rstrat_cores()` does NOT govern, and unpinned BLAS thread counts both oversubscribe AND change FP reduction order between `--workers` settings). All four set to `str(max(1, (os.cpu_count() or 4) // workers))`.
- Stage C (sequential, discovery order): `tournament.record_round(result)` for non-None results — state mutation stays single-threaded and deterministic.
- Produces: `run_r_strategy(..., extra_env: dict[str, str] | None = None)` merged over the base env.
- `workers=1` must reproduce today's behavior (the deploy-verification path).

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/unit/scripts/test_run_r_strategies.py
def test_parallel_run_records_in_discovery_order(tmp_path):
    """Scoring may finish out of order; record_round order must stay
    deterministic (discovery order) so state files are reproducible."""
    import time

    from scripts import run_r_strategies as rrs
    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    r_dir = tmp_path / "r"
    r_dir.mkdir()
    for n in ("aaa", "bbb", "ccc"):
        (r_dir / f"{n}.R").write_text("# stub")
    recorded = []

    def slow_scorer(script, *, challenger_name, **kw):
        time.sleep(0.2 if challenger_name == "aaa" else 0.0)  # aaa finishes LAST
        return score_round_for_strategy_pnl(
            challenger_name=challenger_name, as_of="2026-07-23", domain="rstrat",
            returns=[0.01, -0.005, 0.02],
        )

    t = rrs.run(
        as_of="2026-07-23", r_dir=str(r_dir), data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"), state_path=str(tmp_path / "s.json"),
        auto_promote=False, scorer=slow_scorer, workers=3,
    )
    names = [r["challenger_name"] for r in t.state.rounds]
    assert names == ["aaa", "bbb", "ccc"]


def test_roster_timeout_and_cores_env_reach_scorer(tmp_path):
    from scripts import run_r_strategies as rrs

    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "heavy.R").write_text("# stub")
    (r_dir / "roster.toml").write_text('[heavy]\nkind = "strategy"\ntimeout_s = 1800\n')
    seen = {}

    def spy_scorer(script, *, challenger_name, timeout_s=None, extra_env=None, **kw):
        seen["timeout_s"] = timeout_s
        seen["cores"] = (extra_env or {}).get("SIBYL_RSTRAT_CORES")
        return None

    rrs.run(
        as_of="2026-07-23", r_dir=str(r_dir), data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"), state_path=str(tmp_path / "s.json"),
        auto_promote=False, scorer=spy_scorer, workers=4,
    )
    assert seen["timeout_s"] == 1800
    assert seen["cores"] is not None and int(seen["cores"]) >= 1
```

- [ ] **Step 2: Run to verify FAIL, then implement**

`r_strategy_runner.py`: `run_r_strategy` and `score_r_strategy` gain `extra_env: dict[str, str] | None = None`; env line becomes `env = {**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", **(extra_env or {})}`.

`run_r_strategies.py` `run()` — replace the sequential loop:

```python
    import concurrent.futures

    cores_per_worker = max(1, (os.cpu_count() or 4) // max(workers, 1))
    cores_s = str(cores_per_worker)
    # SIBYL_RSTRAT_CORES governs the R-side mclapply fan-outs (rstrat_cores());
    # the *_NUM_THREADS pins govern BLAS — unpinned BLAS both oversubscribes
    # and changes FP reduction order across --workers settings (panel finding).
    extra_env = {
        "SIBYL_RSTRAT_CORES": cores_s,
        "OMP_NUM_THREADS": cores_s,
        "OPENBLAS_NUM_THREADS": cores_s,
        "MKL_NUM_THREADS": cores_s,
    }

    def _score_one(name: str, script: str):
        row = roster_row(roster, name)
        weights_out = (
            str(Path(out_dir) / "weights" / f"{name}.jsonl") if row.weights else None
        )
        return name, scorer(
            script,
            challenger_name=name,
            as_of=as_of,
            out_path=str(Path(out_dir) / f"{name}.jsonl"),
            domain=DOMAIN,
            data_dir=data_dir,
            timeout_s=row.timeout_s,
            cost_bps=row.cost_bps,
            assumed_daily_turnover=row.assumed_daily_turnover,
            weights_out=weights_out,
            extra_env=extra_env,
        )

    results: dict[str, RoundResult | None] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        futures = {pool.submit(_score_one, name, script): name for name, script in strategies}
        for fut in concurrent.futures.as_completed(futures):
            name, rr = fut.result()
            results[name] = rr
    for name, _script in strategies:  # discovery order — deterministic state
        rr = results.get(name)
        if rr is None:
            logger.warning("run_r_strategies: %s — skipped (run failed/too short)", name)
        else:
            tournament.record_round(rr)
            logger.info("run_r_strategies: %s PSR=%.4f n=%d", name, rr.ic or float("nan"), rr.n_observations)
```

NOTE for the implementer: the test scorers accept `**kw` — the wave-1 regression tests' scorers may NOT (they have fixed signatures). Check the existing fake scorers in `tests/unit/scripts/test_run_r_strategies.py` and extend their signatures with `**kw` where needed (test-only change, flagged in the commit body). `score_into_tournament` is dissolved into stage A (registration) + `_score_one` + stage C; keep a thin back-compat `score_into_tournament` wrapper with the OLD signature delegating to the pieces, because the wave-1 tests call it directly.

- [ ] **Step 3: Run FULL affected suites + commit**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_run_r_strategies.py tests/unit/research/test_r_strategy_runner.py -q`

```bash
git add scripts/run_r_strategies.py src/sibyl/research/r_strategy_runner.py tests/
git commit -m "feat(rstrat): 4-worker parallel scoring + roster timeout tiers + core partitioning (wave-2 P0 T12)"
```

---

### Task 13: Retirement CLI (`retire_r_strategy.py`)

**Files:**
- Create: `scripts/retire_r_strategy.py`
- Test: `tests/unit/scripts/test_retire_r_strategy.py`

**Interfaces:**
- CLI: `python scripts/retire_r_strategy.py <name> --reason "<text>" [--r-dir r_strategies] [--state-path <p>] [--no-ticket]`
- Does, in order: (1) `git mv`-style move `r_strategies/<name>.R` → `r_strategies/retired/<name>.R` (plain `Path.rename`; the operator commits); (2) `deactivate_challenger(name)` on the rstrat tournament state (missing challenger → warn, continue); (3) enqueue the theme-autopsy `AUDIT` ticket via `ResearchQueue` with payload `{"origin": "rstrat_cull", "domain": "rstrat", "strategy": name, "theme": <roster theme>, "reason": <--reason>, "verdict_required": ["abandon", "mutate", "successor"]}`, deduped caller-side by checking `PgDedupStore.is_recently_seen(f"rstrat_cull:{name}", window_s=90*86400)` then `record(...)` — fail-soft: no PG → skip ticket with a WARNING (the move + deactivation still happen).
- Prints a summary line per action. NEVER touches `strategy_trials` (the ever-tried ledger is append-only — retirement must not decrement it; Task 5's floor is what makes this safe).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/scripts/test_retire_r_strategy.py
from pathlib import Path


def test_retire_moves_deactivates_and_tickets(tmp_path, monkeypatch):
    from scripts.retire_r_strategy import retire
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    (r_dir / "roster.toml").write_text('[dud]\nkind = "strategy"\ntheme = "xsec"\n')
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="dud", parent_model_id=""))

    tickets = []

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            tickets.append((kind, payload))
            return 1

    retire(
        "dud", reason="8 rounds PSR<0.30", r_dir=str(r_dir), state_path=str(state),
        queue=FakeQueue(), dedup=None,
    )
    assert not (r_dir / "dud.R").exists()
    assert (r_dir / "retired" / "dud.R").exists()
    t2 = StrategyTournament(domain="rstrat", state_path=state)
    assert t2.state.challengers["dud"]["active"] is False
    assert tickets and tickets[0][0] == "AUDIT"
    assert tickets[0][1]["theme"] == "xsec"
    assert tickets[0][1]["verdict_required"] == ["abandon", "mutate", "successor"]


def test_retire_without_queue_still_moves(tmp_path):
    from scripts.retire_r_strategy import retire
    from sibyl.research.strategy_tournament import StrategyTournament

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    StrategyTournament(domain="rstrat", state_path=state)  # empty state
    retire("dud", reason="x", r_dir=str(r_dir), state_path=str(state), queue=None, dedup=None)
    assert (r_dir / "retired" / "dud.R").exists()
```

- [ ] **Step 2: Run to verify FAIL, then implement**

```python
#!/usr/bin/env python3
# scripts/retire_r_strategy.py
"""Retire an R sleeve (wave-2 cull+autopsy, spec §6).

Moves the script to r_strategies/retired/ (out of the weekly glob),
deactivates its tournament challenger (freeing a roster slot), and enqueues a
theme-autopsy AUDIT ticket. NEVER touches the strategy_trials ledger — the
ever-tried count is append-only; culling frees compute, not the DSR penalty.

Evidence bar (pre-registered): 8 consecutive SCORED rounds with PSR < 0.30.
This CLI does not verify the bar — the operator does (it also serves the
one-time wave-2 dud amnesty).
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

DEDUP_WINDOW_S = 90 * 86400


def retire(
    name: str,
    *,
    reason: str,
    r_dir: str = "r_strategies",
    state_path: str | None = None,
    queue: object | None = "auto",
    dedup: object | None = "auto",
) -> None:
    rd = Path(r_dir)
    src = rd / f"{name}.R"
    retired = rd / "retired"
    if src.exists():
        retired.mkdir(exist_ok=True)
        src.rename(retired / src.name)
        print(f"moved {src} -> {retired / src.name}")
    else:
        print(f"WARNING: {src} not found (already retired?)")

    from sibyl.research.strategy_tournament import StrategyTournament

    t = StrategyTournament(domain="rstrat", state_path=state_path)
    try:
        t.deactivate_challenger(name)
        print(f"deactivated challenger {name}")
    except KeyError:
        print(f"WARNING: challenger {name} not in tournament state")

    from sibyl.research.rstrat_roster import load_roster, roster_row

    theme = roster_row(load_roster(rd / "roster.toml"), name).theme

    if queue == "auto":
        try:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
        except Exception:  # noqa: BLE001 — no PG: ticket skipped, actions above stand
            logger.warning("retire: ResearchQueue unavailable — autopsy ticket skipped")
            queue = None
    if dedup == "auto":
        try:
            from sibyl.learning.anomaly_dedup_store import PgDedupStore

            dedup = PgDedupStore()
        except Exception:  # noqa: BLE001
            dedup = None
    if queue is None:
        return
    key = f"rstrat_cull:{name}"
    if dedup is not None and dedup.is_recently_seen(key, DEDUP_WINDOW_S):
        print(f"autopsy ticket already open for {name} — skipped")
        return
    ticket_id = queue.enqueue(
        "AUDIT",
        {
            "origin": "rstrat_cull",
            "domain": "rstrat",
            "strategy": name,
            "theme": theme,
            "reason": reason,
            "verdict_required": ["abandon", "mutate", "successor"],
        },
        priority=4,
    )
    if dedup is not None:
        try:
            dedup.record(key, ticket_id, "AUDIT", "rstrat_cull", {"strategy": name})
        except Exception:  # noqa: BLE001
            pass
    print(f"autopsy ticket {ticket_id} enqueued (theme={theme})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("name")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--r-dir", default="r_strategies")
    ap.add_argument("--state-path", default=None)
    ap.add_argument("--no-ticket", action="store_true")
    a = ap.parse_args()
    retire(
        a.name, reason=a.reason, r_dir=a.r_dir, state_path=a.state_path,
        queue=None if a.no_ticket else "auto",
        dedup=None if a.no_ticket else "auto",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

Check `ResearchQueue.enqueue`'s exact kwargs (`priority=` confirmed; `PgDedupStore` constructor + `is_recently_seen`/`record` signatures per `src/sibyl/learning/anomaly_dedup_store.py:77/:128`) and match them exactly.

- [ ] **Step 3: Run tests + commit**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_retire_r_strategy.py -q`

```bash
git add scripts/retire_r_strategy.py tests/unit/scripts/test_retire_r_strategy.py
git commit -m "feat(rstrat): retire CLI — move + deactivate + theme-autopsy AUDIT ticket (wave-2 P0 T13)"
```

---

### Task 14: Determinism pins + unit file + docs

**Files:**
- Modify: `scripts/install_r_worker_deps.sh` (CRAN snapshot repo pin)
- Modify: `r_strategies/_common.R` (`rstrat_seed`)
- Modify: `deploy/systemd-user/sibyl-r-strategies.service` (TimeoutStartSec + workers)
- Modify: `r_strategies/README.md`, `r_strategies/CONTRACT.md` (roster/v2/cost/nulls/snapshot documentation)
- Modify: `docs/SESSION_LOG.md` (arc entry)

**Steps:**

- [ ] **Step 1: CRAN snapshot pin.** In `install_r_worker_deps.sh`, before the `remotes::install_version` loop, set the repo to the dated Posit snapshot so version resolution is reproducible on any future host:

```r
options(repos = c(CRAN = "https://packagemanager.posit.co/cran/2026-07-23"))
```

(Keep `remotes::install_version` — the snapshot makes the *dependency closure* deterministic too, which bare version pins do not.)

- [ ] **Step 2: `rstrat_seed`.** Add to `_common.R`:

```r
# Deterministic per-run, PER-SLEEVE seed: same (as_of, strategy) => same RNG
# stream, so a re-run of the same vintage reproduces byte-identical output
# (weights/returns consistency disputes become decidable). strategy_name is
# REQUIRED in spirit: seeding every sleeve identically from as_of alone
# would draw the SAME random sequence in all stochastic sleeves — artificial
# cross-sleeve correlation the tournament would misread as structure (panel
# finding). Sleeves with any stochastic step MUST call this immediately
# after rstrat_parse_args(), passing their own script stem.
rstrat_seed <- function(as_of, strategy_name = "", offset = 0L) {
  set.seed((sum(utf8ToInt(paste0(as_of, "|", strategy_name))) %% 999983L) * 1000L + offset)
}
```

- [ ] **Step 3: Unit file.** In `sibyl-r-strategies.service`: `ExecStart=... run_r_strategies.py --workers 4`; replace the TimeoutStartSec block with:

```ini
# Whole-run cap under the wave-2 4-worker parallel runner: ~40 sleeves / 4
# workers with the 1800s heavy tier fully hung ~= 18000s worst case; 21600
# (6h) adds headroom. (25200 was the 26-sequential sizing; 40 sequential
# would have needed 36000+ — parallelism is what keeps this budget sane.)
TimeoutStartSec=21600
```

Also raise `MemoryMax=2G` → `MemoryMax=4G` (4 concurrent R processes; wave-1 sized 2G for one at a time).

- [ ] **Step 4: Docs.** README: new "Wave-2 Phase 0 (2026-07-23)" Status subsection (blockers fixed, roster.toml, nulls, net-of-cost, snapshots, parallel runner, retire CLI + evidence bar, trial-ledger permanence) + update the Operative Thresholds list (cost model constants, `MIN_RETURN_VOL_ANN`, snapshot path, workers/timeout tiers). CONTRACT: already updated in T7; add the null-sleeve note. SESSION_LOG: one entry for the arc.

- [ ] **Step 5: Commit**

```bash
git add scripts/install_r_worker_deps.sh r_strategies/_common.R deploy/systemd-user/sibyl-r-strategies.service r_strategies/README.md r_strategies/CONTRACT.md docs/SESSION_LOG.md
git commit -m "chore(rstrat): determinism pins, parallel-sized unit budget, wave-2 P0 docs (T14)"
```

---

### Task 15: Integration gate + PR + gmk deploy checklist

- [ ] **Step 1: Full local CI mirror.** Run `just pre-push` from the worktree. Expected: green (ruff, mypy+pytest on the branch diff, config validate, OpenAPI/guard drift). Fix anything red before proceeding.

- [ ] **Step 2: Gross-PSR regression proof (per the AMENDED Global Constraints entry: workers-1-vs-4 bit-identity on the deterministic set; vs the 2026-07-22 production table only within |ΔPSR| ≤ 0.02 — T7's digits=10 serialization fix shifts every sleeve's PSR once; capture the first post-deploy leaderboard as the new baseline).** On gmk (or any host with the real price cache), run BOTH:

```bash
python scripts/run_r_strategies.py --as-of <today> --skip-promote --workers 1 --state-path /tmp/p0_check_seq.json --out-dir /tmp/p0_out_seq
python scripts/run_r_strategies.py --as-of <today> --skip-promote --workers 4 --state-path /tmp/p0_check_par.json --out-dir /tmp/p0_out_par
```

with a temporary roster copy setting every `cost_bps = 0`. Expected — scoped to the panel-corrected claim:
  - **Deterministic sleeve set** (the wave-1 consolidation proof set: kalman, reference, ibs, dcc, hmm, quantile, rmt, and the other non-MCMC sleeves): PSRs bit-identical between `--workers 1` and `--workers 4` (the thread-env pins make this achievable) AND identical to same-day production values.
  - **MCMC/stochastic sleeves** (bsts, stochvol, ou): within sampling tolerance only — the wave-1 seed retrofit is deferred, so bit-identity is NOT claimed for them (asserting it would flake; the panel called this out).
  Any diff in the deterministic set = a runner-refactor bug — stop and fix.

- [ ] **Step 3: PR.** `scripts/end-claude-session.sh rstrat-wave2-p0 --pr` (draft PR; body via `--body-file`). Panel-review the diff before merge (`panel_review`, all 7 legs). Merge via `just safe-merge` on green.

- [ ] **Step 4: gmk deploy (operator, per the gmk skill):**
  1. `git pull` on gmk; `scripts/sync_user_units.sh`; `systemctl --user daemon-reload`.
  2. Dud amnesty: `python scripts/retire_r_strategy.py pca_residual_reversal --reason "dud amnesty: PSR 0.093 (wave-2 P0)"` — repeat for `wavelet_multiscale_trend` (0.118) and `threshold_ar_router` (0.183); commit the three moves + state change via a worktree PR (gmk primary is git-read-only for mutations).
  3. Verify the Sunday 03:00 UTC run: `journalctl --user -u sibyl-r-strategies -f` — expect ~23 scored sleeves + 2 nulls, snapshot dir written, `n_trials_floor >= 25` in the log line (final-review correction: the trial ledger seeds on the FIRST wave-2 run — if the dud amnesty ran first, the 3 retired sleeves never got seed rows, so the cold-start floor is 23 survivors + 2 nulls = 25, not 28; to preserve the full ever-tried count instead, run the weekly script once BEFORE the amnesty), zero promotions. (Zero promotions is expected because the LEAD RANKING changes under net-of-cost scoring — cost re-ranks the board, so lead streaks restart on the new ordering; T6's pause only protects streaks from UNSCORED weeks, it does not preserve them across a scoring-definition change. Also: 25 of 26 sleeves are promotion-ineligible until their contract-v2 retrofit — only `reference_xsec_reversal` emits weights after this arc. Do NOT file an incident for "nothing promotes".)

**Explicitly deferred to later Phase-0.x/1 PRs (not this arc):** retrofitting the remaining 25 sleeves to contract v2 (incremental, promotion-eligibility is the forcing function); the seed-call retrofit for stochastic wave-1 sleeves; the "two consecutive unscored weeks → ops ticket" tripwire (spec §3.4 — needs cross-run unscored-state tracking; observability-only, does not affect scoring); the Phase-1 backlog/volume sleeves; the survivorship audit (§4.3) and the split-adjustment audit (§4.2) — both land with the Phase-1 plan.
