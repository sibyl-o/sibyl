# Phase 4 — Seed the Dormant Strategies: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Put 12 dormant strategies (10 OCaml options arms + 2 Python challengers) into measured paper experimentation at micro size, each producing an isolated PnL series into the StrategyTournament (PSR, sim=True) and the ADR-021 scoreboard, gated by a fail-closed pre-registration manifest.

**Architecture:** Each dormant OCaml arm runs as its own `main.exe paper-alpaca` process (one instance-templated systemd unit, per-arm TOML config + per-arm engine checkpoint) against the SHARED Alpaca paper account; per-strategy *measurement* isolation comes from the existing Phase-0 sleeve ledger (`data/options_trades.jsonl` → `OptionsSleeveLedger` → per-strategy `returns.jsonl` → tournament + `model_performance_series`), fed by a new env-gated OCaml fill→trade-log tap (the direct-placement path never reached the strategy-tagged log — see "Ground-truth corrections" below). Two Python challengers (VRP-harvest measurement wiring, multi-horizon MOP TSMOM) ride the same scoring rails via a new daily oneshot. A seeder script refuses to start anything without an `active` manifest row and appends to a new PG `strategy_trials` global n_trials counter.

**Tech Stack:** Python 3.13 (tomllib, dataclasses, pytest), PostgreSQL via `sibyl.db.SibylDatabase` + alembic (next revision **051**), OCaml (Core/Async/Yojson, dune) for the fill tap, systemd user-scope template units on gmk.

## Global Constraints

Copied verbatim from the settled (panel-adjudicated) design — do NOT relitigate:

- **Micro size:** each sleeve sizes against `$10k` = `CAPITAL_BASE_CENTS = 1_000_000` (already defined in `src/sibyl/trading/sleeves/options_sleeve.py:45`); OCaml configs set `initial_balance_cents = 1000000`. **1/N weighting — no allocator.**
- **Sim discriminator:** every scoreboard point is `sim=True` → model_id suffixed `:sim` (`STRATEGY_SIM_SUFFIX`, `src/sibyl/monitoring/scoreboard.py:1337`).
- **Withholding floor:** `min_observations = 30` (`MIN_OBSERVATIONS`, `src/sibyl/trading/sleeves/scoring.py:24`) — points below the floor are REFUSED, never faked.
- **ADR-002 gate:** seed units set `SIBYL_ADR002_OVERRIDE=shadow-soak` (the allowlist check is `ocaml/bin/main.ml:465-498`).
- **Startup pre-flight:** seed units ONLY set `SIBYL_DX_ALLOW_STARTUP_POSITIONS=1` (the shared account holds other sleeves' option positions; the T3 pre-flight at `ocaml/bin/main.ml` in `paper_alpaca_command` would otherwise trip). The existing `sibyl-dx-paper.service` is NOT modified.
- **Fail-closed manifest:** the seeder refuses to start a strategy without an `active` row in `configs/strategy_manifest.toml`. Measurement taps are fail-soft (off the hot path); gates and the seeder are fail-closed/fail-loud.
- **One templated unit** (`sibyl-strat@.service`), ONE seeder — NOT 15 one-off units.
- **Limit-price booking + `:sim`** (D4): the sleeve ledger's documented convention ("Alpaca paper fills limits at-or-better", `options_sleeve.py` module docstring). Fill sim is Phase 5 — NO fill-sim work here.
- **Zero registry involvement:** no `@shadow`, no model-registry writes, no promotion.
- **Prices are integer cents everywhere.** No floats for money.
- **Discipline:** work in a git worktree; run `just pre-push` before pushing; panel-review the PR diff before merge (standing rule 2026-07-04); commit after every task.
- Commit from the worktree root with plain `git add` / `git commit`. If the primary-checkout guard trips, re-run as `git -C <absolute-worktree-path> ...` (literal path, no `$VAR`, no `cd &&`).

## Ground-truth corrections vs the design sketch (read before executing)

Two facts, verified in source, reshape the returns plumbing (the panel *decisions* stand; only the mechanism is corrected):

1. **The OCaml engine checkpoint cannot isolate per-strategy PnL.** `ocaml/lib/trading/checkpoint.ml:98` stores `total_equity_cents = balance.total_equity_cents` — the **account-wide** Alpaca paper balance. On the shared account, 12 engines would checkpoint 12 copies of the SAME commingled curve. So the "read each per-strategy checkpoint → returns" sketch would fabricate attribution. Per-arm checkpoints are still required (kill-switch/risk state isolation, D1), but they are NOT the measurement source.
2. **Direct-placed OCaml fills never reach the strategy-tagged trade log.** The Phase-0 sleeve ledger (`src/sibyl/trading/sleeves/options_sleeve.py`) replays `data/options_trades.jsonl`, written only by `OptionsOrderProxy._log_trade` / `FillTracker` (proxy-routed flow). But `paper-alpaca` strategies execute via `Trader.execute_checked → E.place_order` (`ocaml/lib/trading/trader.ml:840`, `ocaml/lib/exchange/alpaca_client.ml:81` POSTs `/v2/orders` directly), with no strategy tag and no `client_order_id`. Task 4 closes this with a small env-gated OCaml tap writing byte-compatible trade-log lines at the trader's single fill site — after which the ENTIRE existing Phase-0 pipeline (`scripts/write_options_sleeve_returns.py` + `sibyl-options-sleeves.timer`, already deployed) attributes, scores, and persists per-strategy series with zero further plumbing.

Consequence: there is no "extend `write_ocaml_paper_returns.py` per checkpoint" task. The per-strategy returns rail = sleeve ledger (Tasks 4 + 6). `scripts/write_ocaml_paper_returns.py` / `sibyl-ocaml-returns-writer.{service,timer}` stay as-is (the aggregate curve).

Naming invariant (load-bearing): the sleeve strategy key is the **OCaml `Strategy_intf.name`** stamped on each trade-log line — NOT the config dispatch alias. All arms self-name identically to their dispatch name except the VRP arm: `ocaml/lib/trading/vrp_strategy.ml:190` self-names **`vrp_harvest`** (dispatch accepts `"vrp" | "vrp_harvest"`, `ocaml/bin/main.ml:745`). The manifest row, config filename, and unit instance therefore all use `vrp_harvest`.

---

### Task 1: Pre-registration manifest (`strategy_manifest.toml` + fail-closed loader)

**Files:**
- Create: `configs/strategy_manifest.toml`
- Create: `src/sibyl/trading/sleeves/manifest.py`
- Test: `tests/unit/trading/sleeves/test_manifest.py`

**Interfaces:**
- Produces (consumed by Tasks 5, 6, 7):
  - `ManifestRow` frozen dataclass: fields `name: str`, `runner: str` ("ocaml"|"python"), `domain: str` ("options"|"futures"|"commodity"), `status: str` ("active"|"excluded"), `thesis: str`, `benchmark: str`, `cost_model: str`, `min_sample: int`, `kill_criteria: str`, `reason: str = ""`.
  - `load_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> list[ManifestRow]` — raises `ManifestError` on ANY invalid row (fail-closed).
  - `get_active(rows, *, runner: str | None = None, domain: str | None = None) -> list[ManifestRow]`.
  - `DEFAULT_MANIFEST_PATH = Path("configs/strategy_manifest.toml")`, `ManifestError(ValueError)`.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/trading/sleeves/test_manifest.py`:

```python
"""tests/unit/trading/sleeves/test_manifest.py"""

from pathlib import Path

import pytest

from sibyl.trading.sleeves.manifest import (
    DEFAULT_MANIFEST_PATH,
    ManifestError,
    ManifestRow,
    get_active,
    load_manifest,
)

_VALID_ROW = """
[[strategy]]
name = "dispersion"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "index vol trades rich vs constituent vol"
benchmark = "zero-return (PSR vs 0)"
cost_model = "limit-price booking, $0 Alpaca options commissions"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 obs"
"""


def _write(tmp_path, text):
    p = tmp_path / "m.toml"
    p.write_text(text)
    return p


def test_load_valid_row(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW))
    assert rows == [
        ManifestRow(
            name="dispersion",
            runner="ocaml",
            domain="options",
            status="active",
            thesis="index vol trades rich vs constituent vol",
            benchmark="zero-return (PSR vs 0)",
            cost_model="limit-price booking, $0 Alpaca options commissions",
            min_sample=30,
            kill_criteria="PSR < 0.2 after 60 obs",
            reason="",
        )
    ]


def test_missing_field_raises(tmp_path):
    broken = _VALID_ROW.replace('kill_criteria = "PSR < 0.2 after 60 obs"\n', "")
    with pytest.raises(ManifestError, match="kill_criteria"):
        load_manifest(_write(tmp_path, broken))


def test_unknown_status_raises(tmp_path):
    with pytest.raises(ManifestError, match="status"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"active"', '"shadow"')))


def test_unknown_runner_raises(tmp_path):
    with pytest.raises(ManifestError, match="runner"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"ocaml"', '"rust"')))


def test_excluded_without_reason_raises(tmp_path):
    with pytest.raises(ManifestError, match="reason"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"active"', '"excluded"')))


def test_duplicate_name_raises(tmp_path):
    with pytest.raises(ManifestError, match="duplicate"):
        load_manifest(_write(tmp_path, _VALID_ROW + _VALID_ROW))


def test_min_sample_must_be_int_ge_2(tmp_path):
    with pytest.raises(ManifestError, match="min_sample"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace("min_sample = 30", "min_sample = 1")))


def test_get_active_filters():
    rows = [
        ManifestRow("a", "ocaml", "options", "active", "t", "b", "c", 30, "k"),
        ManifestRow("b", "python", "futures", "active", "t", "b", "c", 30, "k"),
        ManifestRow("c", "ocaml", "options", "excluded", "t", "b", "c", 30, "k", reason="r"),
    ]
    assert [r.name for r in get_active(rows)] == ["a", "b"]
    assert [r.name for r in get_active(rows, runner="ocaml")] == ["a"]
    assert [r.name for r in get_active(rows, domain="futures")] == ["b"]


def test_valid_domains_match_scoreboard():
    from sibyl.monitoring.scoreboard import STRATEGY_DOMAINS
    from sibyl.trading.sleeves.manifest import VALID_DOMAINS

    assert VALID_DOMAINS == frozenset(STRATEGY_DOMAINS)


# --- CI drift gate over the CHECKED-IN manifest (the pre-registration record) ---

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_checked_in_manifest_loads():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = get_active(rows)
    assert len(active) == 12, [r.name for r in active]
    excluded = [r for r in rows if r.status == "excluded"]
    assert len(excluded) == 5, [r.name for r in excluded]
    assert all(r.reason for r in excluded)


def test_checked_in_manifest_first_wave_names():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = {r.name for r in get_active(rows)}
    assert active == {
        "dispersion", "gamma_scalp", "butterfly", "collar", "protective_put",
        "iron_condor", "earnings_straddle", "calendar_spread", "vol_arb",
        "vrp_harvest",              # the OCaml Vrp_strategy self-name (Strategy_intf.name)
        "vrp_harvest_paper",        # Python scripts/paper_vrp.py measurement tap
        "futures_tsmom_mop",        # Python multi-horizon TSMOM challenger
    }
    excluded = {r.name for r in rows if r.status == "excluded"}
    assert excluded == {"copy_trader", "edge_harvester", "market_maker",
                        "options_composite", "ratio_spread"}
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/sleeves/test_manifest.py -o "addopts=" -q`
Expected: FAIL/ERROR — `ModuleNotFoundError: No module named 'sibyl.trading.sleeves.manifest'`

- [ ] **Step 3: Write the loader**

Create `src/sibyl/trading/sleeves/manifest.py`:

```python
"""Phase-4 pre-registration manifest — the fail-closed record of every seeded strategy.

One ``[[strategy]]`` row per strategy in ``configs/strategy_manifest.toml``:
thesis, benchmark, cost model (documents the limit-price booking assumption),
min_sample, kill criteria — recorded BEFORE the first trade (the honesty-layer
anti-forking-paths spine). ``status = "excluded"`` rows record WHY a built
strategy is not seeded (requires ``reason``).

Fail-CLOSED loader: any missing field, unknown status/runner/domain, duplicate
name, non-int/too-small min_sample, or an excluded row without a reason raises
:class:`ManifestError`. The seeder (scripts/seed_strategy_sleeves.py) refuses to
start a strategy without an ``active`` row here; the measurement oneshots use
:func:`get_active` as the pre-registered hypothesis family.

The ``name`` of an OCaml row MUST equal the arm's ``Strategy_intf.name`` (the
tag stamped on data/options_trades.jsonl lines) — e.g. the VRP arm is
``vrp_harvest`` (vrp_strategy.ml:190), not its ``vrp`` dispatch alias.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MANIFEST_PATH = Path("configs/strategy_manifest.toml")

VALID_STATUSES = frozenset({"active", "excluded"})
VALID_RUNNERS = frozenset({"ocaml", "python"})
# Must mirror sibyl.monitoring.scoreboard.STRATEGY_DOMAINS (drift-gated in tests).
VALID_DOMAINS = frozenset({"options", "futures", "commodity"})

_REQUIRED_FIELDS = (
    "name", "runner", "domain", "status", "thesis",
    "benchmark", "cost_model", "min_sample", "kill_criteria",
)


class ManifestError(ValueError):
    """The manifest is invalid — refuse to seed/measure rather than guess."""


@dataclass(frozen=True)
class ManifestRow:
    """One pre-registered strategy (see module docstring for field semantics)."""

    name: str
    runner: str
    domain: str
    status: str
    thesis: str
    benchmark: str
    cost_model: str
    min_sample: int
    kill_criteria: str
    reason: str = ""


def load_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> list[ManifestRow]:
    """Parse + validate every ``[[strategy]]`` row; raise ManifestError on any defect."""
    p = Path(path)
    raw = tomllib.loads(p.read_text())
    entries = raw.get("strategy")
    if not isinstance(entries, list) or not entries:
        raise ManifestError(f"{p}: no [[strategy]] rows")
    rows: list[ManifestRow] = []
    seen: set[str] = set()
    for i, e in enumerate(entries):
        missing = [k for k in _REQUIRED_FIELDS if k not in e]
        if missing:
            raise ManifestError(f"{p}: row {i} missing fields {missing}")
        name = str(e["name"]).strip()
        if not name:
            raise ManifestError(f"{p}: row {i} has an empty name")
        if name in seen:
            raise ManifestError(f"{p}: duplicate strategy name {name!r}")
        seen.add(name)
        status = str(e["status"])
        if status not in VALID_STATUSES:
            raise ManifestError(f"{p}: {name}: unknown status {status!r} (want {sorted(VALID_STATUSES)})")
        runner = str(e["runner"])
        if runner not in VALID_RUNNERS:
            raise ManifestError(f"{p}: {name}: unknown runner {runner!r} (want {sorted(VALID_RUNNERS)})")
        domain = str(e["domain"])
        if domain not in VALID_DOMAINS:
            raise ManifestError(f"{p}: {name}: unknown domain {domain!r} (want {sorted(VALID_DOMAINS)})")
        min_sample = e["min_sample"]
        if not isinstance(min_sample, int) or isinstance(min_sample, bool) or min_sample < 2:
            raise ManifestError(f"{p}: {name}: min_sample must be an int >= 2, got {min_sample!r}")
        reason = str(e.get("reason") or "").strip()
        if status == "excluded" and not reason:
            raise ManifestError(f"{p}: {name}: excluded rows require a reason")
        rows.append(
            ManifestRow(
                name=name,
                runner=runner,
                domain=domain,
                status=status,
                thesis=str(e["thesis"]),
                benchmark=str(e["benchmark"]),
                cost_model=str(e["cost_model"]),
                min_sample=min_sample,
                kill_criteria=str(e["kill_criteria"]),
                reason=reason,
            )
        )
    return rows


def get_active(
    rows: list[ManifestRow],
    *,
    runner: str | None = None,
    domain: str | None = None,
) -> list[ManifestRow]:
    """Active rows, optionally filtered by runner and/or domain."""
    out = [r for r in rows if r.status == "active"]
    if runner is not None:
        out = [r for r in out if r.runner == runner]
    if domain is not None:
        out = [r for r in out if r.domain == domain]
    return out
```

- [ ] **Step 4: Write the checked-in manifest**

Create `configs/strategy_manifest.toml` (this file IS the pre-registration record — 12 active + 5 excluded):

```toml
# Phase-4 pre-registration manifest (settled design D3/D5, 2026-07-07).
# One [[strategy]] row per dormant strategy. Recorded BEFORE first trade.
# Loader + validation: src/sibyl/trading/sleeves/manifest.py (fail-closed).
# name MUST equal the OCaml Strategy_intf.name (the trade-log tag), NOT the
# config dispatch alias — hence "vrp_harvest" for the OCaml VRP arm.
#
# Shared cost model for OCaml options arms (D4, pre-registered): placements are
# booked at the signal LIMIT price ("Alpaca paper fills limits at-or-better",
# options_sleeve.py); $0 Alpaca options commissions; a placement later cancelled
# (e.g. shutdown cancel-all) may book a phantom entry — accepted, documented
# bias until the Phase-5 fill simulator supersedes limit-price booking.
# All sleeves measure against the shared $10k micro base
# (CAPITAL_BASE_CENTS = 1_000_000) with 1/N weighting; PSR vs zero-return is
# the tournament metric; benchmark strings below name the Phase-5 alpha
# benchmark each arm must eventually beat.

# ─── active: OCaml options arms (runner = sibyl-strat@<name>.service) ───

[[strategy]]
name = "dispersion"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Index implied vol trades rich vs the vol of its constituents; short index straddle vs long single-name straddles harvests the correlation risk premium."
benchmark = "delta-hedged short SPY straddle (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "gamma_scalp"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Long-gamma book on liquid names scalps realized vol against theta paid when realized > implied."
benchmark = "long ATM straddle held to expiry (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "butterfly"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Short-vol defined-risk butterflies harvest the smile's body-vs-wings premium on index ETFs."
benchmark = "short ATM iron butterfly held to expiry (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "collar"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Zero-cost collars on held equity monetize call skew to finance downside puts; net carry positive when skew steep."
benchmark = "buy-and-hold underlying (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "protective_put"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Systematic put protection under long equity: pays in crash regimes; measurable drag otherwise — a falsifiable tail-hedge claim."
benchmark = "buy-and-hold underlying (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "iron_condor"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Short OTM call spread + short OTM put spread on low-skew index ETFs harvests range premium with defined risk."
benchmark = "CBOE-style short-strangle proxy (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "earnings_straddle"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Buy ATM straddles ~5 trading days pre-earnings, exit ~1 day post: implied move historically underprices realized earnings gaps on liquid single names."
benchmark = "zero-return (event-driven long-vol; Phase-5: pre-earnings straddle index)"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "calendar_spread"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "Short front-month vs long back-month at the same strike harvests term-structure contango in calm regimes."
benchmark = "zero-return (Phase-5: matched-vega VIX-futures carry)"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "vol_arb"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "SVI/SABR surface fit flags 2-sigma rich/cheap strikes; trade the mispricing, exit at 0.5 sigma; delta-hedged."
benchmark = "delta-hedged underlying (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

[[strategy]]
name = "vrp_harvest"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "OCaml Vrp_strategy: sell index vol when VRP (implied - realized) is fat; premium persistence per Israelov-Nielsen."
benchmark = "put-write index proxy (Phase-5); PSR vs zero-return until then"
cost_model = "limit-price booking at signal limit; $0 Alpaca options commissions; phantom-cancel bias documented above; :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base -> disable unit, flip row to excluded with reason"

# ─── active: Python challengers (measured by scripts/write_python_strat_returns.py) ───

[[strategy]]
name = "vrp_harvest_paper"
runner = "python"
domain = "options"
status = "active"
thesis = "Existing scripts/paper_vrp.py synthetic-binary VRP paper book (running, unmeasured): wire its checkpoint equity into the scoring rails. Measurement wiring ONLY — no strategy changes."
benchmark = "put-write index proxy (Phase-5); PSR vs zero-return until then"
cost_model = "synthetic binary marked from VIX-derived mid; Kalshi-style 7% round-trip taker fee already inside the paper book (paper_vrp.py::kalshi_fee_cents); :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs -> stop persisting series, flip row to excluded with reason"

[[strategy]]
name = "futures_tsmom_mop"
runner = "python"
domain = "futures"
status = "active"
thesis = "Multi-horizon (21/63/252d) Moskowitz-Ooi-Pedersen TSMOM blend (futures/mop_signal.py::compute_mop_signal, 0 callers today) as a challenger vs the vanilla single-horizon paper book. Hypothetical 1-risk-unit sign-of-blend daily returns on the same continuous parquet the vanilla strategy reads."
benchmark = "futures_paper_book:sim (vanilla 252d TSMOM PSR series, same window)"
cost_model = "frictionless hypothetical sign-of-signal returns on adjusted settles (no fills at all — weaker claim than the paper book, honestly labeled); :sim series"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 daily obs, or PSR persistently below futures_paper_book:sim over 90d -> stop persisting series, flip row to excluded with reason"

# ─── excluded (built but NOT seeded — reasons are the pre-registered record) ───

[[strategy]]
name = "copy_trader"
runner = "ocaml"
domain = "options"
status = "excluded"
reason = "needs a leader fill source; none wired"
thesis = "mirror a leader account's fills at reduced size"
benchmark = "n/a"
cost_model = "n/a"
min_sample = 30
kill_criteria = "n/a"

[[strategy]]
name = "edge_harvester"
runner = "ocaml"
domain = "options"
status = "excluded"
reason = "ADR-002 retired standalone retail options market-taking (microstructure argument); do not resurrect via the seed wave"
thesis = "take displayed edge vs model fair value"
benchmark = "n/a"
cost_model = "n/a"
min_sample = 30
kill_criteria = "n/a"

[[strategy]]
name = "market_maker"
runner = "ocaml"
domain = "options"
status = "excluded"
reason = "quote-driven (Avellaneda-Stoikov): needs quote/inventory measurement, not position-sleeve NAV; different measurement design"
thesis = "two-sided quoting for spread capture"
benchmark = "n/a"
cost_model = "n/a"
min_sample = 30
kill_criteria = "n/a"

[[strategy]]
name = "options_composite"
runner = "ocaml"
domain = "options"
status = "excluded"
reason = "meta-strategy wrapping 7 arms already seeded individually; seeding it would double-count their fills in the sleeve ledger"
thesis = "coordinated multi-strategy options book"
benchmark = "n/a"
cost_model = "n/a"
min_sample = 30
kill_criteria = "n/a"

[[strategy]]
name = "ratio_spread"
runner = "ocaml"
domain = "options"
status = "excluded"
reason = "sleeve ledger under-books the 2x leg on unequal-leg partial fills (options_sleeve.py docstring); Phase-5 ledger fix first"
thesis = "1x2 ratio spreads harvest skew"
benchmark = "n/a"
cost_model = "n/a"
min_sample = 30
kill_criteria = "n/a"
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/sleeves/test_manifest.py -o "addopts=" -q`
Expected: `11 passed`

- [ ] **Step 6: Commit**

```bash
git add configs/strategy_manifest.toml src/sibyl/trading/sleeves/manifest.py tests/unit/trading/sleeves/test_manifest.py
git commit -m "feat(flywheel): Phase-4 pre-registration manifest + fail-closed loader (12 active / 5 excluded)"
```

---

### Task 2: Global `n_trials` counter (migration 051 + helpers)

**Files:**
- Create: `migrations/versions/051_strategy_trials.py`
- Create: `src/sibyl/research/strategy_trials.py`
- Test: `tests/unit/research/test_strategy_trials.py`

**Interfaces:**
- Consumes: `sibyl.db.SibylDatabase` methods `execute_returning(query, params) -> tuple | None` and `fetch_one_dict(query, params) -> dict | None` (positional `%s` params, psycopg2 style — see `src/sibyl/db.py:370-440`).
- Produces (consumed by Task 5's seeder; later by Phase-5 DSR):
  - `register_seed_trial(db, *, strategy: str, domain: str) -> bool` — appends one `reason='seed'` row, idempotent per strategy (partial unique index); returns True iff a new row was inserted. **Fail-LOUD** (no try/except — the seeder is offline tooling).
  - `current_n_trials(db) -> int` — the global monotonic count (`COUNT(*)`; rows are never deleted).
  - `SEED_REASON = "seed"`.
- NOTE: this is deliberately DISTINCT from both `promotion_trial_registry` (migration 044 — per-challenger frozen live-gate trials) and the per-tournament `state.cumulative_trials` (JSON, per-domain). D3 wants ONE global PG counter across every seed/variant/gate-run; this table is that spine, write-only in Phase 4, consumed by DSR in Phase 5.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/research/test_strategy_trials.py`:

```python
"""tests/unit/research/test_strategy_trials.py — fail-LOUD n_trials helpers (fake db)."""

import pytest

from sibyl.research.strategy_trials import SEED_REASON, current_n_trials, register_seed_trial


class _FakeDb:
    def __init__(self, *, insert_returns=(1,), count=0, raise_on_execute=False):
        self._insert_returns = insert_returns
        self._count = count
        self._raise = raise_on_execute
        self.calls: list[tuple[str, tuple]] = []

    def execute_returning(self, query, params=None):
        if self._raise:
            raise RuntimeError("db down")
        self.calls.append((query, params))
        return self._insert_returns

    def fetch_one_dict(self, query, params=None):
        self.calls.append((query, params))
        return {"n": self._count}


def test_register_seed_trial_inserts_and_returns_true():
    db = _FakeDb(insert_returns=(7,))
    assert register_seed_trial(db, strategy="dispersion", domain="options") is True
    sql, params = db.calls[0]
    assert "INSERT INTO strategy_trials" in sql
    assert "ON CONFLICT" in sql and "DO NOTHING" in sql and "RETURNING" in sql
    assert params == ("dispersion", "options", SEED_REASON)


def test_register_seed_trial_conflict_returns_false():
    db = _FakeDb(insert_returns=None)  # ON CONFLICT DO NOTHING -> no row returned
    assert register_seed_trial(db, strategy="dispersion", domain="options") is False


def test_register_seed_trial_fails_loud():
    db = _FakeDb(raise_on_execute=True)
    with pytest.raises(RuntimeError, match="db down"):
        register_seed_trial(db, strategy="dispersion", domain="options")


def test_current_n_trials_counts():
    db = _FakeDb(count=17)
    assert current_n_trials(db) == 17
    sql, _ = db.calls[0]
    assert "COUNT(*)" in sql.upper() and "strategy_trials" in sql
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/research/test_strategy_trials.py -o "addopts=" -q`
Expected: FAIL/ERROR — `ModuleNotFoundError: No module named 'sibyl.research.strategy_trials'`

- [ ] **Step 3: Write the migration**

Create `migrations/versions/051_strategy_trials.py`:

```python
"""strategy_trials — global monotonic n_trials counter (Phase-4 seeding, design D3).

Revision ID: 051
Revises: 050
Create Date: 2026-07-07

The honesty-layer spine for multiple-testing deflation: EVERY strategy trial
(seed now; variants and gate-runs in Phase 5+) appends one row here, including
discarded ones — so the Phase-5 DSR deflates against the true global trial
count, not a curated one. Append-only: rows are never deleted or updated, so
``COUNT(*)`` is monotonic.

Distinct from ``promotion_trial_registry`` (044: per-challenger FROZEN live-gate
thresholds) and from the per-tournament JSON ``cumulative_trials`` (per-domain
registration tally). This is the single global counter across all of them.

Idempotent seeding: a partial unique index on ``(strategy) WHERE reason='seed'``
lets the seeder re-run without inflating the count (first seed wins); non-seed
reasons (Phase 5) insert freely.
"""

from __future__ import annotations

from alembic import op

revision: str = "051"
down_revision: str | None = "050"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_trials (
            trial_id      BIGSERIAL PRIMARY KEY,
            strategy      TEXT NOT NULL,
            domain        TEXT NOT NULL,
            reason        TEXT NOT NULL DEFAULT 'seed',
            registered_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_strategy_trials_seed
            ON strategy_trials (strategy) WHERE reason = 'seed'
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 051; written only by the Phase-4
    # seeder going forward. No other object depends on it.
    op.execute("DROP TABLE IF EXISTS strategy_trials CASCADE")
```

- [ ] **Step 4: Write the helpers**

Create `src/sibyl/research/strategy_trials.py`:

```python
"""Global monotonic n_trials counter (PG ``strategy_trials``, migration 051).

Phase 4 writes seed rows (one per seeded strategy, idempotent); Phase 5's DSR
consumes :func:`current_n_trials` as the multiple-testing deflator. FAIL-LOUD
by design: the only writer is offline operator tooling (the seeder), where a
swallowed DB error would silently un-deflate every future DSR — raise instead.
"""

from __future__ import annotations

from typing import Any

SEED_REASON = "seed"

_INSERT_SEED = """
    INSERT INTO strategy_trials (strategy, domain, reason)
    VALUES (%s, %s, %s)
    ON CONFLICT (strategy) WHERE reason = 'seed' DO NOTHING
    RETURNING trial_id
"""

_COUNT = "SELECT COUNT(*) AS n FROM strategy_trials"


def register_seed_trial(db: Any, *, strategy: str, domain: str) -> bool:
    """Append one seed-trial row; True iff newly inserted (False = already seeded)."""
    row = db.execute_returning(_INSERT_SEED, (strategy, domain, SEED_REASON))
    return row is not None


def current_n_trials(db: Any) -> int:
    """The global monotonic trial count (append-only table -> COUNT(*) is monotonic)."""
    row = db.fetch_one_dict(_COUNT)
    return int(row["n"]) if row else 0
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/unit/research/test_strategy_trials.py -o "addopts=" -q`
Expected: `4 passed`

- [ ] **Step 6: Verify the migration applies (local docker db)**

Run: `docker compose up -d db && uv run alembic upgrade head && uv run alembic current`
Expected: output includes `Running upgrade 050 -> 051` (first time) and `alembic current` prints `051 (head)`.

- [ ] **Step 7: Commit**

```bash
git add migrations/versions/051_strategy_trials.py src/sibyl/research/strategy_trials.py tests/unit/research/test_strategy_trials.py
git commit -m "feat(flywheel): strategy_trials global n_trials counter (migration 051) + fail-loud helpers"
```

---

### Task 3: Per-arm OCaml paper configs at $10k micro size

**Files:**
- Create: `configs/paper_alpaca_dispersion.toml`, `configs/paper_alpaca_gamma_scalp.toml`, `configs/paper_alpaca_butterfly.toml`, `configs/paper_alpaca_collar.toml`, `configs/paper_alpaca_protective_put.toml`, `configs/paper_alpaca_calendar_spread.toml`, `configs/paper_alpaca_vrp_harvest.toml`
- Modify: `configs/paper_alpaca_iron_condor.toml:29`, `configs/paper_alpaca_vol_arb.toml:35`, `configs/paper_alpaca_earnings_straddle.toml:31` (micro-size `initial_balance_cents` only)
- Test: `tests/unit/trading/sleeves/test_seed_configs.py`

**Interfaces:**
- Consumes: OCaml TOML schema fields as used by existing siblings (`[exchange] exchange/paper_mode`, `[general] mode/checkpoint_path/ipc_dir/instruments`, `[strategy] name`, `[risk] initial_balance_cents/max_abs_*/...`). Tick cadence is hard-coded per arm in `ocaml/bin/main.ml:500-858` — configs do NOT set it (dispersion 300s, earnings_straddle 300s, vol_arb 5s, all others 60s).
- Produces: one config per active OCaml manifest row at `configs/paper_alpaca_<name>.toml` (Task 5's seeder asserts existence), each with its OWN checkpoint `data/dx_paper_alpaca_<name>_checkpoint.json` (existing naming convention) and `initial_balance_cents = 1000000`.
- Config filename key: the MANIFEST name. For the VRP arm that is `vrp_harvest` (dispatch `ocaml/bin/main.ml:745` accepts `"vrp" | "vrp_harvest"`).

- [ ] **Step 1: Write the failing test**

Create `tests/unit/trading/sleeves/test_seed_configs.py`:

```python
"""Every active OCaml manifest row has a micro-sized paper config (drift gate)."""

import tomllib
from pathlib import Path

from sibyl.trading.sleeves.manifest import DEFAULT_MANIFEST_PATH, get_active, load_manifest

_REPO_ROOT = Path(__file__).resolve().parents[4]
MICRO_BASE_CENTS = 1_000_000  # == options_sleeve.CAPITAL_BASE_CENTS ($10k)


def _active_ocaml_names():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    return [r.name for r in get_active(rows, runner="ocaml")]


def test_every_active_ocaml_row_has_a_config():
    missing = [
        n for n in _active_ocaml_names()
        if not (_REPO_ROOT / f"configs/paper_alpaca_{n}.toml").exists()
    ]
    assert not missing, f"active OCaml rows without configs: {missing}"


def test_seed_configs_are_micro_sized_with_own_checkpoint():
    seen_checkpoints = set()
    for n in _active_ocaml_names():
        cfg = tomllib.loads((_REPO_ROOT / f"configs/paper_alpaca_{n}.toml").read_text())
        assert cfg["risk"]["initial_balance_cents"] == MICRO_BASE_CENTS, n
        assert cfg["exchange"]["paper_mode"] is True, n
        assert cfg["general"]["mode"] == "paper", n
        ckpt = cfg["general"]["checkpoint_path"]
        assert ckpt == f"data/dx_paper_alpaca_{n}_checkpoint.json", n
        assert ckpt not in seen_checkpoints, f"duplicate checkpoint: {ckpt}"
        seen_checkpoints.add(ckpt)


def test_micro_base_matches_sleeve_capital_base():
    from sibyl.trading.sleeves.options_sleeve import CAPITAL_BASE_CENTS

    assert MICRO_BASE_CENTS == CAPITAL_BASE_CENTS
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/trading/sleeves/test_seed_configs.py -o "addopts=" -q`
Expected: FAIL — `test_every_active_ocaml_row_has_a_config` lists the 7 missing configs, and the micro-size test fails on the three existing $50k configs.

- [ ] **Step 3: Edit the three existing configs to micro size**

In `configs/paper_alpaca_iron_condor.toml` replace:
```toml
initial_balance_cents = 5000000   # $50k slice of the Alpaca paper book
```
with:
```toml
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
```
In `configs/paper_alpaca_vol_arb.toml` replace:
```toml
initial_balance_cents = 5000000   # $50k slice
```
with:
```toml
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
```
In `configs/paper_alpaca_earnings_straddle.toml` replace:
```toml
initial_balance_cents = 5000000   # $50k slice (matches iron-condor)
```
with:
```toml
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
```
(Leave every other line — including greeks caps — unchanged. Correction (post-review, Task 3): these three configs ARE referenced by deployed system-scope units — `deploy/systemd/sibyl-dx-paper-{iron-condor,vol-arb,earnings-straddle}.service` each `ExecStart` on `configs/paper_alpaca_<name>.toml` directly. The `initial_balance_cents` resize is nonetheless runtime-inert for `paper-alpaca` today: `bin/main.ml`'s `paper_alpaca_command` sources its equity baseline from the live `Alpaca_client.get_balance` call, not from `config.risk.initial_balance_cents` (that field is only load-bearing for the non-Alpaca paper/backtest connections). So the edit is safe to deploy now, but only because that runtime detail happens to make it inert — it would matter the moment `paper-alpaca` ever switches to config-seeded equity.)

- [ ] **Step 4: Write the seven new configs**

Each mirrors the sibling shape (`configs/paper_alpaca_iron_condor.toml`). Defined-risk / income arms reuse iron-condor's risk caps; long-gamma arms (`gamma_scalp`, `dispersion`) reuse earnings-straddle's long-vol headroom. Strategy params all come from each arm's OCaml `default_config` (no per-strategy TOML table exists for these arms — only `vol_arb` has one, and its config already exists).

Create `configs/paper_alpaca_dispersion.toml`:
```toml
# Sibyl-DX paper trading — Alpaca dispersion variant (Phase-4 seed wave).
#
# OCaml dispersion strategy: short index vol vs long constituent vol
# (correlation risk premium). 300s tick (main.ml — rebalance is slow).
# Shares /tmp/sibyl-dx but writes its own checkpoint; per-strategy P&L
# attribution comes from the strategy-tagged trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_dispersion_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
# Index leg + the most-liquid constituents for the single-name legs.
instruments = [
    "SPY",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL",
]

[strategy]
name = "dispersion"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Long single-name vol vs short index vol: net long gamma/vega expected.
max_abs_delta = 0.50
max_abs_gamma = 6.0
max_abs_vega = 80.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_gamma_scalp.toml`:
```toml
# Sibyl-DX paper trading — Alpaca gamma-scalp variant (Phase-4 seed wave).
#
# OCaml gamma_scalp strategy: long-gamma book scalping realized vol vs theta.
# 60s tick (main.ml). Own checkpoint; attribution via the strategy-tagged
# trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_gamma_scalp_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
# Liquid, vol-rich names where intraday scalps are realistic.
instruments = [
    "SPY", "QQQ",
    "NVDA", "TSLA",
]

[strategy]
name = "gamma_scalp"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Long-vol posture: positive gamma/vega EXPECTED (earnings-straddle headroom).
max_abs_delta = 0.50
max_abs_gamma = 6.0
max_abs_vega = 80.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_butterfly.toml`:
```toml
# Sibyl-DX paper trading — Alpaca butterfly variant (Phase-4 seed wave).
#
# OCaml butterfly strategy: defined-risk short-vol butterflies on index ETFs.
# 60s tick (main.ml). Own checkpoint; attribution via the strategy-tagged
# trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_butterfly_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
# High-liquidity, tight-strike-grid index ETFs only (wing fills must be real).
instruments = [
    "SPY", "QQQ",
]

[strategy]
name = "butterfly"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Defined-risk income posture (iron-condor caps).
max_abs_delta = 0.30
max_abs_gamma = 0.05
max_abs_vega = 300.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_collar.toml`:
```toml
# Sibyl-DX paper trading — Alpaca collar variant (Phase-4 seed wave).
#
# OCaml collar strategy: long equity + short OTM call financing a long OTM put.
# 60s tick (main.ml). Own checkpoint; attribution via the strategy-tagged
# trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_collar_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
instruments = [
    "SPY",
    "AAPL", "MSFT",
]

[strategy]
name = "collar"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Hedged-equity posture: bounded delta, small net options greeks.
max_abs_delta = 0.30
max_abs_gamma = 0.05
max_abs_vega = 300.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_protective_put.toml`:
```toml
# Sibyl-DX paper trading — Alpaca protective-put variant (Phase-4 seed wave).
#
# OCaml protective_put strategy: systematic put protection under long equity.
# 60s tick (main.ml). Own checkpoint; attribution via the strategy-tagged
# trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_protective_put_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
instruments = [
    "SPY", "QQQ", "IWM",
]

[strategy]
name = "protective_put"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Long puts against long equity: positive vega expected, bounded delta.
max_abs_delta = 0.50
max_abs_gamma = 6.0
max_abs_vega = 80.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_calendar_spread.toml`:
```toml
# Sibyl-DX paper trading — Alpaca calendar-spread variant (Phase-4 seed wave).
#
# OCaml calendar_spread strategy: short front-month vs long back-month, same
# strike (term-structure carry). 60s tick (main.ml). Own checkpoint;
# attribution via the strategy-tagged trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_calendar_spread_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
instruments = [
    "SPY", "QQQ",
    "AAPL",
]

[strategy]
name = "calendar_spread"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Defined-risk income posture (iron-condor caps).
max_abs_delta = 0.30
max_abs_gamma = 0.05
max_abs_vega = 300.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

Create `configs/paper_alpaca_vrp_harvest.toml`:
```toml
# Sibyl-DX paper trading — Alpaca VRP-harvest variant (Phase-4 seed wave).
#
# OCaml Vrp_strategy (Strategy_intf.name = "vrp_harvest" — vrp_strategy.ml:190;
# the manifest/unit/config are keyed on that name, NOT the "vrp" dispatch
# alias). Sells index vol when VRP is fat. 60s tick (main.ml). Own checkpoint;
# attribution via the strategy-tagged trade log (SIBYL_DX_TRADE_LOG).

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_vrp_harvest_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
instruments = [
    "SPY", "QQQ",
]

[strategy]
name = "vrp_harvest"

[risk]
initial_balance_cents = 1000000   # $10k Phase-4 micro base (== sleeve CAPITAL_BASE_CENTS)
# Short-vol income posture (iron-condor caps).
max_abs_delta = 0.30
max_abs_gamma = 0.05
max_abs_vega = 300.0
max_concentration = 10.0
max_daily_loss_pct = 0.03
max_drawdown_pct = 0.10
max_consecutive_errors = 10
max_position_pct = 8.0
max_exposure_pct = 40.0
```

- [ ] **Step 5: Run the test to verify it passes**

Run: `uv run pytest tests/unit/trading/sleeves/test_seed_configs.py -o "addopts=" -q`
Expected: `3 passed`

- [ ] **Step 6: Smoke-parse one config through the OCaml loader**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | tail -3 && cd ..`
Expected: exit 0, no output (nothing OCaml changed yet — this just confirms the build is green before Task 4 diffs against it).

- [ ] **Step 7: Commit**

```bash
git add configs/paper_alpaca_dispersion.toml configs/paper_alpaca_gamma_scalp.toml configs/paper_alpaca_butterfly.toml configs/paper_alpaca_collar.toml configs/paper_alpaca_protective_put.toml configs/paper_alpaca_calendar_spread.toml configs/paper_alpaca_vrp_harvest.toml configs/paper_alpaca_iron_condor.toml configs/paper_alpaca_vol_arb.toml configs/paper_alpaca_earnings_straddle.toml tests/unit/trading/sleeves/test_seed_configs.py
git commit -m "feat(flywheel): per-arm OCaml paper configs at \$10k micro base (7 new + 3 resized)"
```

---

### Task 4: OCaml fill → strategy-tagged trade log (env-gated tap)

**Files:**
- Create: `ocaml/lib/trading/trade_log.ml`
- Modify: `ocaml/lib/trading/trader.ml:857` (one call in the `Ok filled ->` branch, right after `strategy.on_fill`)
- Create: `ocaml/test/test_trade_log.ml`
- Modify: `ocaml/test/dune` (add `test_trade_log` to the `(tests (names ...))` list)
- Test (Python cross-contract): `tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py`

**Interfaces:**
- Consumes: `Sibyl_contract.Instrument.order` (fields `id/instrument/side/price_cents/quantity/filled_quantity/status/created_at`, `ocaml/lib/contract/instrument.ml:89-120`), `Sibyl_exchange.Alpaca.occ_symbol_of_option : option_spec -> string` (`ocaml/lib/exchange/alpaca.ml:95`), `Sibyl_ipc.Bridge.now_iso : unit -> string`. All already in `sibyl_trading`'s dune deps (`core`, `yojson`, `sibyl_contract`, `sibyl_exchange`, `sibyl_ipc`).
- Produces:
  - `Trade_log.append_to : path:string -> strategy:string -> order:Sibyl_contract.Instrument.order -> unit` (testable, explicit path)
  - `Trade_log.append : strategy:string -> order:Sibyl_contract.Instrument.order -> unit` (env-gated wrapper: no-op unless `SIBYL_DX_TRADE_LOG` is set — the Task-5 seed units set it to `data/options_trades.jsonl`; the deployed `sibyl-dx-paper.service` does NOT, so the CSP wheel's behavior is unchanged)
  - JSONL lines byte-compatible with `src/sibyl/execution/options_trade_log.py::append_trade_log_entry` (keys: `timestamp, request_id, strategy, underlying, legs[{symbol,side,qty,limit_price_cents}], status, fill_price_cents, filled_quantity, order_id, error`), replayable by `OptionsSleeveLedger.replay`.
- Booking semantics (pre-registered in the manifest `cost_model`): a placement whose response status is NOT `Cancelled`/`Rejected` logs `status="filled"` (or `"partial"` for `Partially_filled`); when the response carries `filled_quantity = 0`, the Python ledger's legacy fallback (`options_sleeve.py:110-111`) books the FULL leg qty at the entry `fill_price_cents` — i.e. limit-price booking. A later-cancelled resting order may therefore book a phantom entry: documented bias, superseded by the Phase-5 fill simulator.

- [ ] **Step 1: Write the failing OCaml test**

Create `ocaml/test/test_trade_log.ml`:

```ocaml
(* Trade_log: strategy-tagged fill lines byte-compatible with the Python
   options trade log (options_trade_log.py / options_sleeve.py replay). *)
open! Core

let mk_order ~status ~filled_quantity : Sibyl_contract.Instrument.order =
  { id = "srv-abc-123"
  ; instrument =
      Sibyl_contract.Instrument.Option
        { underlying = "SPY"
        ; strike_cents = 45000
        ; expiry = Date.of_string "2026-08-21"
        ; option_type = Put
        ; style = American
        ; multiplier = 100
        ; exchange = Alpaca
        }
  ; side = Sell
  ; price_cents = 185
  ; quantity = 2
  ; filled_quantity
  ; status
  ; created_at = Time_ns.now ()
  }

let read_lines path = In_channel.read_lines path

let () =
  (* dune runs each test in its own sandbox dir — a cwd-relative path is
     isolated per run (no Core_unix/temp-dir dependency needed). *)
  let path = "test_trade_log_output.jsonl" in
  (* 1. A filled placement writes one line with the OCC symbol + limit price. *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:2);
  (match read_lines path with
   | [ line ] ->
     let json = Yojson.Safe.from_string line in
     let open Yojson.Safe.Util in
     assert (String.equal (json |> member "strategy" |> to_string) "vrp_harvest");
     assert (String.equal (json |> member "request_id" |> to_string) "srv-abc-123");
     assert (String.equal (json |> member "status" |> to_string) "filled");
     assert (json |> member "fill_price_cents" |> to_int = 185);
     assert (json |> member "filled_quantity" |> to_int = 2);
     assert (Poly.equal (json |> member "error") `Null);
     (match json |> member "legs" |> to_list with
      | [ leg ] ->
        assert (String.equal (leg |> member "symbol" |> to_string) "SPY260821P00450000");
        assert (String.equal (leg |> member "side" |> to_string) "sell");
        assert (leg |> member "qty" |> to_int = 2);
        assert (leg |> member "limit_price_cents" |> to_int = 185)
      | legs -> failwithf "expected 1 leg, got %d" (List.length legs) ())
   | lines -> failwithf "expected 1 line, got %d" (List.length lines) ());
  (* 2. Pending placement (async fill) logs status=filled with filled_quantity=0
        -> the Python ledger's legacy fallback books full qty at limit price
        (the pre-registered limit-price booking convention). *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Pending ~filled_quantity:0);
  (match read_lines path with
   | [ _; line2 ] ->
     let json = Yojson.Safe.from_string line2 in
     let open Yojson.Safe.Util in
     assert (String.equal (json |> member "status" |> to_string) "filled");
     assert (json |> member "filled_quantity" |> to_int = 0)
   | lines -> failwithf "expected 2 lines, got %d" (List.length lines) ());
  (* 3. Rejected / Cancelled placements write NOTHING. *)
  Sibyl_trading.Trade_log.append_to ~path ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Rejected ~filled_quantity:0);
  assert (List.length (read_lines path) = 2);
  (* 4. The env-gated wrapper is a no-op when SIBYL_DX_TRADE_LOG is unset. *)
  Sibyl_trading.Trade_log.append ~strategy:"vrp_harvest"
    ~order:(mk_order ~status:Sibyl_contract.Instrument.Filled ~filled_quantity:1);
  assert (List.length (read_lines path) = 2);
  printf "test_trade_log: OK\n"
```

Then add `test_trade_log` to the `(names ...)` list in `ocaml/test/dune` (alphabetical-ish placement near `test_log` is fine).

- [ ] **Step 2: Run to verify it fails**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | tail -5`
Expected: FAIL — `Unbound module Sibyl_trading.Trade_log` (compile error).

- [ ] **Step 3: Write the module**

Create `ocaml/lib/trading/trade_log.ml`:

```ocaml
(** Phase-4 seed measurement tap: strategy-tagged placements → options trade log.

    The dx paper engines place orders DIRECTLY via the exchange client
    (Trader.execute_checked → E.place_order), so their fills never reached the
    strategy-tagged log that the per-strategy sleeve ledger
    (src/sibyl/trading/sleeves/options_sleeve.py) replays — Phase-0 attribution
    only saw OptionsOrderProxy-routed flow. This module closes that gap with one
    JSONL line per placement response, byte-compatible with
    src/sibyl/execution/options_trade_log.py::append_trade_log_entry.

    ENV-GATED: [append] is a no-op unless SIBYL_DX_TRADE_LOG is set (the
    sibyl-strat@ seed units set it to "data/options_trades.jsonl"; the legacy
    sibyl-dx-paper unit does not, so the deployed CSP wheel is unchanged).

    FAIL-SOFT: an append failure warns on stderr and never raises into the
    trading cycle (measurement must not break the order loop).

    BOOKING CONVENTION (pre-registered in the manifest cost_model): any
    placement not Cancelled/Rejected logs status="filled" ("partial" for
    Partially_filled). filled_quantity=0 triggers the Python ledger's legacy
    fallback: FULL leg qty booked at the entry fill price = the order's limit
    ("Alpaca paper fills limits at-or-better"). A later-cancelled resting order
    may book a phantom entry — documented bias, superseded by the Phase-5 fill
    simulator. *)
open! Core

let env_path : string option Lazy.t = lazy (Sys.getenv "SIBYL_DX_TRADE_LOG")

let symbol_of_instrument (inst : Sibyl_contract.Instrument.instrument) : string =
  match inst with
  | Option o -> Sibyl_exchange.Alpaca.occ_symbol_of_option o
  | Future f -> f.underlying
  | Binary _ -> Sibyl_contract.Instrument.instrument_to_string inst

let underlying_of_instrument (inst : Sibyl_contract.Instrument.instrument) : string =
  match inst with
  | Option o -> o.underlying
  | Future f -> f.underlying
  | Binary _ -> Sibyl_contract.Instrument.instrument_to_string inst

let status_string (s : Sibyl_contract.Instrument.order_status) : string option =
  match s with
  | Cancelled | Rejected -> None
  | Partially_filled -> Some "partial"
  | Filled | Pending | Open -> Some "filled"

let append_to ~(path : string) ~(strategy : string)
    ~(order : Sibyl_contract.Instrument.order) : unit =
  try
    match status_string order.status with
    | None -> ()
    | Some status ->
      let side = match order.side with Buy -> "buy" | Sell -> "sell" in
      let symbol = symbol_of_instrument order.instrument in
      let json : Yojson.Safe.t =
        `Assoc
          [ "timestamp", `String (Sibyl_ipc.Bridge.now_iso ())
          ; "request_id", `String order.id
          ; "strategy", `String strategy
          ; "underlying", `String (underlying_of_instrument order.instrument)
          ; "legs",
            `List
              [ `Assoc
                  [ "symbol", `String symbol
                  ; "side", `String side
                  ; "qty", `Int order.quantity
                  ; "limit_price_cents", `Int order.price_cents
                  ]
              ]
          ; "status", `String status
          ; "fill_price_cents", `Int order.price_cents
          ; "filled_quantity", `Int order.filled_quantity
          ; "order_id", `String order.id
          ; "error", `Null
          ]
      in
      Out_channel.with_file path ~append:true ~f:(fun oc ->
        Out_channel.output_string oc (Yojson.Safe.to_string json ^ "\n"))
  with exn ->
    eprintf "[trade_log] append failed (non-fatal): %s\n%!" (Exn.to_string exn)

let append ~(strategy : string) ~(order : Sibyl_contract.Instrument.order) : unit =
  match Lazy.force env_path with
  | None | Some "" -> ()
  | Some path -> append_to ~path ~strategy ~order
```

- [ ] **Step 4: Wire the call site**

In `ocaml/lib/trading/trader.ml`, in the `Ok filled ->` branch, insert after the `strategy.on_fill` try-block (currently lines 855-857):

```ocaml
                 (try strategy.on_fill fill
                  with exn ->
                    eprintf "strategy.on_fill raised: %s\n%!" (Exn.to_string exn));
                 (* Phase-4 seed measurement: strategy-tagged placement → the
                    options trade log the per-strategy sleeve ledger replays.
                    Env-gated (SIBYL_DX_TRADE_LOG) + fail-soft — a no-op in
                    every deployment that does not set the variable. *)
                 Trade_log.append ~strategy:strategy.name ~order:filled;
```
(Only the `Trade_log.append` line + comment are new; the three `on_fill` lines are the existing anchor.)

- [ ] **Step 5: Build + run the OCaml test**

Run: `cd ocaml && eval $(opam env) && dune build 2>&1 | tail -5 && dune test 2>&1 | tail -8`
Expected: build exits 0; test output includes `test_trade_log: OK` and the suite passes.

- [ ] **Step 6: Write the failing Python cross-contract test**

Create `tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py`:

```python
"""OCaml Trade_log lines replay correctly through the Python sleeve ledger.

Golden fixture = the exact JSON shape ocaml/lib/trading/trade_log.ml emits.
Booking expectation: single-leg entry, status="filled", filled_quantity=0
-> legacy fallback books FULL qty at fill_price_cents (limit-price booking).
"""

import json

from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    load_trade_log,
    nav_cents,
)

_OCAML_LINE = {
    "timestamp": "2026-07-07T15:30:00.000000Z",
    "request_id": "srv-abc-123",
    "strategy": "vrp_harvest",
    "underlying": "SPY",
    "legs": [
        {"symbol": "SPY260821P00450000", "side": "sell", "qty": 2, "limit_price_cents": 185}
    ],
    "status": "filled",
    "fill_price_cents": 185,
    "filled_quantity": 0,  # async Alpaca fill -> legacy full-qty fallback
    "order_id": "srv-abc-123",
    "error": None,
}


def test_ocaml_tap_line_books_full_qty_at_limit(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    assert set(states) == {"vrp_harvest"}
    s = states["vrp_harvest"]
    # sell 2 contracts @185c x100 multiplier -> +37_000 cents cash, -2 position
    assert s.cash_cents == 2 * 185 * 100
    assert s.positions == {"SPY260821P00450000": -2}
    s.marks["SPY260821P00450000"] = 185 * 100
    assert nav_cents(s) == CAPITAL_BASE_CENTS + 37_000 - 2 * 18_500


def test_ocaml_tap_line_is_idempotent(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE) + "\n" + json.dumps(_OCAML_LINE) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}
```

- [ ] **Step 7: Run the Python test**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py -o "addopts=" -q`
Expected: `2 passed` (no production Python changed — this pins the cross-language contract; if it fails, the OCaml emitter shape in Step 3 is wrong, fix THAT side).

- [ ] **Step 8: Commit**

```bash
git add ocaml/lib/trading/trade_log.ml ocaml/lib/trading/trader.ml ocaml/test/test_trade_log.ml ocaml/test/dune tests/unit/trading/sleeves/test_options_sleeve_ocaml_tap.py
git commit -m "feat(dx): env-gated strategy-tagged fill tap -> options trade log (per-strategy sleeve attribution for direct-placed arms)"
```

---

### Task 5: `sibyl-strat@.service` template + fail-closed seeder

**Files:**
- Create: `deploy/systemd-user/sibyl-strat@.service`
- Create: `scripts/seed_strategy_sleeves.py`
- Test: `tests/unit/scripts/test_seed_strategy_sleeves.py`

**Interfaces:**
- Consumes: `load_manifest/get_active/ManifestRow/ManifestError` (Task 1), `register_seed_trial/current_n_trials` (Task 2), `configs/paper_alpaca_<name>.toml` (Task 3), the rebuilt OCaml binary + trade-log tap (Task 4).
- Produces:
  - `plan_seed(rows: list[ManifestRow], *, config_exists: Callable[[str], bool]) -> list[SeedAction]` — pure planner; raises `SystemExit` on an active OCaml row without a config (fail-closed).
  - `SeedAction` frozen dataclass: `strategy: str`, `domain: str`, `unit: str | None` (`sibyl-strat@<name>.service` for OCaml rows, `None` for python rows), `config_path: str | None`.
  - CLI: `uv run python scripts/seed_strategy_sleeves.py [--manifest PATH] [--only NAME] [--dry-run]`.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/scripts/test_seed_strategy_sleeves.py`:

```python
"""tests/unit/scripts/test_seed_strategy_sleeves.py — pure planner logic."""

import sys
from pathlib import Path

import pytest

from sibyl.trading.sleeves.manifest import ManifestRow

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from seed_strategy_sleeves import SeedAction, plan_seed  # noqa: E402


def _row(name, runner="ocaml", status="active", domain="options", reason=""):
    return ManifestRow(
        name=name, runner=runner, domain=domain, status=status,
        thesis="t", benchmark="b", cost_model="c", min_sample=30,
        kill_criteria="k", reason=reason,
    )


def test_plan_seed_active_ocaml_rows_get_units_and_configs():
    rows = [_row("dispersion"), _row("butterfly")]
    actions = plan_seed(rows, config_exists=lambda p: True)
    assert actions == [
        SeedAction("dispersion", "options", "sibyl-strat@dispersion.service",
                   "configs/paper_alpaca_dispersion.toml"),
        SeedAction("butterfly", "options", "sibyl-strat@butterfly.service",
                   "configs/paper_alpaca_butterfly.toml"),
    ]


def test_plan_seed_python_rows_have_no_unit():
    actions = plan_seed(
        [_row("futures_tsmom_mop", runner="python", domain="futures")],
        config_exists=lambda p: True,
    )
    assert actions == [SeedAction("futures_tsmom_mop", "futures", None, None)]


def test_plan_seed_excluded_rows_are_not_planned():
    actions = plan_seed(
        [_row("ratio_spread", status="excluded", reason="ledger under-books 2x leg")],
        config_exists=lambda p: True,
    )
    assert actions == []


def test_plan_seed_missing_config_refuses_loudly():
    with pytest.raises(SystemExit, match="dispersion"):
        plan_seed([_row("dispersion")], config_exists=lambda p: False)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_seed_strategy_sleeves.py -o "addopts=" -q`
Expected: FAIL/ERROR — `ModuleNotFoundError: No module named 'seed_strategy_sleeves'`

- [ ] **Step 3: Write the seeder**

Create `scripts/seed_strategy_sleeves.py`:

```python
#!/usr/bin/env python3
"""Seed the Phase-4 dormant-strategy sleeves — fail-closed pre-registration.

For each ACTIVE manifest row (configs/strategy_manifest.toml):
  * OCaml rows: assert configs/paper_alpaca_<name>.toml exists (REFUSE loudly
    otherwise), register the seed trial in PG strategy_trials (global n_trials,
    idempotent), then ``systemctl --user enable --now sibyl-strat@<name>``.
  * Python rows: register the seed trial only (their runner is the existing
    paper service / the sibyl-strat-returns oneshot, not a template instance).

Idempotent: re-running re-enables already-enabled units (a no-op) and the seed
trial insert is ON CONFLICT DO NOTHING. FAIL-LOUD: a bad manifest, a missing
config, a DB error, or a failing systemctl exits non-zero — this is operator
tooling, never fail-soft. ``--dry-run`` prints the plan and writes NOTHING.

Usage:
    uv run python scripts/seed_strategy_sleeves.py --dry-run
    uv run python scripts/seed_strategy_sleeves.py
    uv run python scripts/seed_strategy_sleeves.py --only dispersion
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sibyl.trading.sleeves.manifest import (
    DEFAULT_MANIFEST_PATH,
    ManifestRow,
    get_active,
    load_manifest,
)

OCAML_CONFIG_TEMPLATE = "configs/paper_alpaca_{name}.toml"
UNIT_TEMPLATE = "sibyl-strat@{name}.service"


@dataclass(frozen=True)
class SeedAction:
    strategy: str
    domain: str
    unit: str | None
    config_path: str | None


def plan_seed(
    rows: list[ManifestRow],
    *,
    config_exists: Callable[[str], bool],
) -> list[SeedAction]:
    """Pure planner: active manifest rows -> seed actions. Fail-CLOSED."""
    actions: list[SeedAction] = []
    for row in get_active(rows):
        if row.runner == "ocaml":
            cfg = OCAML_CONFIG_TEMPLATE.format(name=row.name)
            if not config_exists(cfg):
                raise SystemExit(
                    f"seed REFUSED: active manifest row {row.name!r} has no config at {cfg}"
                )
            actions.append(
                SeedAction(row.name, row.domain, UNIT_TEMPLATE.format(name=row.name), cfg)
            )
        else:
            actions.append(SeedAction(row.name, row.domain, None, None))
    return actions


def _enable_unit(unit: str) -> None:
    subprocess.run(["systemctl", "--user", "enable", "--now", unit], check=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    p.add_argument("--only", default=None, help="seed a single strategy by manifest name")
    p.add_argument("--dry-run", action="store_true", help="print the plan; write nothing")
    args = p.parse_args()

    rows = load_manifest(Path(args.manifest))  # ManifestError -> loud non-zero exit
    actions = plan_seed(rows, config_exists=lambda c: Path(c).exists())
    if args.only is not None:
        actions = [a for a in actions if a.strategy == args.only]
        if not actions:
            raise SystemExit(
                f"seed REFUSED: {args.only!r} is not an ACTIVE manifest row "
                f"(pre-registration is mandatory)"
            )

    if args.dry_run:
        for a in actions:
            unit = a.unit or "(python runner — trial registration only)"
            print(f"DRY-RUN would seed {a.strategy:<20} domain={a.domain:<8} {unit}")
        print(f"DRY-RUN {len(actions)} strategies; no trials registered, no units enabled")
        return 0

    from sibyl.db import get_db
    from sibyl.research.strategy_trials import current_n_trials, register_seed_trial

    db = get_db()  # from_env-configured shared pool — NOT bare SibylDatabase()
    for a in actions:
        inserted = register_seed_trial(db, strategy=a.strategy, domain=a.domain)
        print(f"trial {'REGISTERED' if inserted else 'already registered'}: {a.strategy}")
        if a.unit is not None:
            _enable_unit(a.unit)
            print(f"unit enabled: {a.unit}")
    print(f"global n_trials = {current_n_trials(db)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_seed_strategy_sleeves.py -o "addopts=" -q`
Expected: `4 passed`

Then a dry-run smoke against the real manifest (no DB, no systemctl):

Run: `uv run python scripts/seed_strategy_sleeves.py --dry-run`
Expected: 12 `DRY-RUN would seed ...` lines (10 with `sibyl-strat@<name>.service`, 2 python rows) + the `DRY-RUN 12 strategies...` footer, exit 0.

- [ ] **Step 5: Write the template unit**

Create `deploy/systemd-user/sibyl-strat@.service`:

```ini
[Unit]
# Phase-4 seed wave: one instance per dormant OCaml options arm — the instance
# name (%i) is the manifest strategy name: sibyl-strat@dispersion.service,
# sibyl-strat@vrp_harvest.service, ... (10 first-wave arms). Same binary and
# hardening as sibyl-dx-paper.service (T1 watchdog / T2 transport / T3
# pre-flight ride along automatically); per-arm config + checkpoint isolate the
# risk book, the SIBYL_DX_TRADE_LOG tap isolates the MEASUREMENT (per-strategy
# sleeve ledger). Seeded/enabled by scripts/seed_strategy_sleeves.py — do not
# hand-enable an instance without an active manifest row.
Description=Sibyl-DX seeded dormant strategy (paper, Alpaca options) — %i arm
After=network-online.target
Wants=network-online.target
# Crash-loop containment (mirrors sibyl-dx-paper.service).
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
# Type=notify + WatchdogSec: same sd_notify contract as sibyl-dx-paper.service
# (READY=1 pre-loop, WATCHDOG=1 per cycle) — REQUIRES the matching OCaml build.
Type=notify
NotifyAccess=main
WatchdogSec=300
TimeoutStartSec=90
WorkingDirectory=/home/sibyl/sibyl
EnvironmentFile=/etc/sibyl/env
# ADR-002 allowlist override — Phase-4 pre-registered shadow-soak seeding
# (main.ml:465-498; the reason string is logged, not validated).
Environment=SIBYL_ADR002_OVERRIDE=shadow-soak
# The SHARED Alpaca paper account holds other sleeves' option positions; the
# T3 startup pre-flight would trip on them. Seed units ONLY set this override.
Environment=SIBYL_DX_ALLOW_STARTUP_POSITIONS=1
# Strategy-tagged fill tap -> per-strategy sleeve attribution (Task-4 OCaml
# Trade_log; consumed by scripts/write_options_sleeve_returns.py).
Environment=SIBYL_DX_TRADE_LOG=data/options_trades.jsonl
ExecStartPre=/bin/mkdir -p /tmp/sibyl-dx
# Clear only shutdown-origin halts (same rationale as sibyl-dx-paper.service).
ExecStartPre=/home/sibyl/sibyl/scripts/clear_shutdown_halt.sh
ExecStart=/home/sibyl/sibyl/ocaml/_build/default/bin/main.exe \
    paper-alpaca \
    -config configs/paper_alpaca_%i.toml
TimeoutStopSec=60
KillSignal=SIGTERM
Restart=always
RestartSec=20
RestartSteps=5
RestartMaxDelaySec=300
MemoryMax=2G
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-strat-%i

[Install]
# Instances are long-running daemons enabled per-instance by the seeder
# (systemctl --user enable --now sibyl-strat@<name>). sync_user_units.sh's
# attempt to enable the BARE template errors harmlessly (the
# sibyl-settle-outcomes@ precedent documents this trade-off; here instances
# genuinely need boot enablement, so [Install] stays).
WantedBy=default.target
```

- [ ] **Step 6: Validate the unit file syntax**

Run: `systemd-analyze verify deploy/systemd-user/sibyl-strat@.service 2>&1 | head -5 || true`
Expected: on macOS `systemd-analyze` is unavailable — acceptable; the check runs on gmk at deploy time (Task 8 runbook). If run on a Linux host: warnings about the missing `/home/sibyl` paths only, no syntax errors.

- [ ] **Step 7: Commit**

```bash
git add deploy/systemd-user/sibyl-strat@.service scripts/seed_strategy_sleeves.py tests/unit/scripts/test_seed_strategy_sleeves.py
git commit -m "feat(flywheel): sibyl-strat@ template unit + fail-closed manifest seeder (n_trials-registering)"
```

---

### Task 6: Manifest-driven sleeve family (pre-registered arms accrue from day one)

**Files:**
- Modify: `scripts/write_options_sleeve_returns.py` (`run_once` + `main`)
- Test: extend `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Consumes: Task 1's `load_manifest/get_active`; existing `OptionsSleeveLedger`, `SleeveState`, `mark_sleeve`, `save_state` (`src/sibyl/trading/sleeves/options_sleeve.py`), `score_sleeve/persist_sleeve_point` (`src/sibyl/trading/sleeves/scoring.py`).
- Produces: `run_once(..., pre_registered: list[str] | None = None)` — every pre-registered name gets a `SleeveState` even before its first trade, so (a) each of the 10 OCaml arms produces an isolated NAV/returns series from day one (flat at `CAPITAL_BASE_CENTS` until fills arrive; an all-zero return series scores PSR 0.0 via `probabilistic_sharpe_ratio`'s zero-variance guard, `strategy_tournament.py:75-76` — honest "no evidence", never promoted), and (b) the PSR multiple-testing family (`n_trials = max(1, len(states))`) covers the PRE-REGISTERED hypothesis family, not just arms that happen to have traded.
- The measurement oneshot stays FAIL-SOFT: an unreadable manifest logs a warning and falls back to traded-sleeves-only (contrast: the Task-5 seeder is fail-closed).

- [ ] **Step 1: Write the failing test**

Append to `tests/unit/scripts/test_write_options_sleeve_returns.py`. The file already does `sys.path.insert(0, ...parents[3] / "scripts")` + `from write_options_sleeve_returns import run_once` at module top and drives `run_once` with injected ports — the appended tests reuse those module-level imports (`asyncio` and `json` are already imported there too):

```python
def test_pre_registered_sleeves_accrue_before_first_trade(tmp_path):
    """A manifest-active arm with NO trades still produces an isolated series
    and joins the PSR family (n_trials covers pre-registered hypotheses)."""

    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion", "butterfly"],
        )
    )
    assert sorted(summary["sleeves_processed"]) == ["butterfly", "dispersion"]
    # Day-one NAV point at the $10k base, per sleeve.
    hist = (tmp_path / "sleeves" / "history_dispersion.jsonl").read_text().strip()
    assert json.loads(hist) == {"date": "2026-07-07", "nav_cents": 1_000_000}
    # Returns file exists (empty on day one: needs two NAV points).
    assert (tmp_path / "returns" / "ocaml_dispersion.jsonl").exists()


def test_pre_registered_none_preserves_old_behavior(tmp_path):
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
        )
    )
    assert summary["sleeves_processed"] == []
```

- [ ] **Step 2: Run tests to verify the new one fails**

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py -o "addopts=" -q`
Expected: the new `test_pre_registered_sleeves_accrue_before_first_trade` FAILS with `TypeError: run_once() got an unexpected keyword argument 'pre_registered'`; every pre-existing test still passes.

- [ ] **Step 3: Implement**

In `scripts/write_options_sleeve_returns.py`:

(a) extend the import from `sibyl.trading.sleeves.options_sleeve` to include `SleeveState`:

```python
from sibyl.trading.sleeves.options_sleeve import (
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    SleeveState,
    load_states,
    load_trade_log,
    mark_sleeve,
    save_state,
)
```

(b) add the keyword-only parameter to `run_once` (after `db: Any`):

```python
    db: Any,
    pre_registered: list[str] | None = None,
) -> dict[str, Any]:
```

(c) immediately after `states = ledger.replay(load_trade_log(trade_log))` insert:

```python
    # Phase-4 pre-registration: every ACTIVE manifest arm is a live hypothesis
    # from day one — an untraded arm still accrues a (flat) NAV series, and the
    # PSR family below covers the PRE-REGISTERED family, not just traded arms.
    for name in pre_registered or []:
        states.setdefault(name, SleeveState(strategy=name))
```

(the existing `n_trials = max(1, len(states))` line needs NO change — the family now includes pre-registered arms).

(d) in `main()`, load the manifest fail-soft and pass it through. After `args = p.parse_args()` / before `snapshot_fn, db = _real_ports(...)` add:

```python
    pre_registered: list[str] = []
    try:
        from sibyl.trading.sleeves.manifest import get_active, load_manifest

        pre_registered = [
            r.name for r in get_active(load_manifest(), runner="ocaml", domain="options")
        ]
    except Exception:  # noqa: BLE001 — measurement oneshot is fail-soft off the hot path
        logger.warning(
            "strategy manifest unreadable — sleeve family falls back to traded sleeves",
            exc_info=True,
        )
```

and pass `pre_registered=pre_registered` in the `run_once(...)` call inside `asyncio.run(...)`.

- [ ] **Step 4: Run the full test file to verify everything passes**

Run: `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/trading/sleeves/ -o "addopts=" -q`
Expected: all pass (new tests + every pre-existing sleeve/scoring test).

- [ ] **Step 5: Commit**

```bash
git add scripts/write_options_sleeve_returns.py tests/unit/scripts/test_write_options_sleeve_returns.py
git commit -m "feat(flywheel): manifest-driven sleeve family — pre-registered arms accrue isolated series from day one"
```

---

### Task 7: Python challengers — VRP measurement tap + multi-horizon MOP TSMOM

**Files:**
- Create: `scripts/write_python_strat_returns.py`
- Create: `deploy/systemd-user/sibyl-strat-returns.service`
- Create: `deploy/systemd-user/sibyl-strat-returns.timer`
- Test: `tests/unit/scripts/test_write_python_strat_returns.py`

**Interfaces:**
- Consumes:
  - VRP paper checkpoint `data/paper_vrp_state.json` (written by `scripts/paper_vrp.py`; `pnl_history` entries are `{"ts": <iso>, "equity_cents": <int>}`, `paper_vrp.py:921-930`). **Measurement wiring ONLY — `scripts/paper_vrp.py` and `src/sibyl/trading/vrp_harvest.py` are NOT modified.**
  - Futures continuous parquet via `build_parquet_series_fetcher(Path("data/futures"))` (`src/sibyl/trading/futures/parquet_series_fetcher.py:33`; returns `list[ContinuousPoint]` with `.observation_date: date`, `.adjusted_settle_cents: int`, date-ascending) and `compute_mop_signal(family, prices, horizons=HORIZONS)` (`src/sibyl/trading/futures/mop_signal.py:146`).
  - Sleeve rails: `append_nav_point/write_returns_jsonl` (`src/sibyl/trading/sleeves/returns_writer.py`), `score_round_for_strategy_pnl` + `StrategyTournament` + `default_state_path` (options tournament), `persist_strategy_series_point` (`src/sibyl/monitoring/scoreboard.py:1377` — the EXACT futures-path mirror: `persist_futures_psr_point` in `src/sibyl/trading/futures_efficacy.py:442` shows the calling convention: `metric_kind="psr"`, `sim=True`, `window_anchor` = last return date, `dsr=None`, `data_root=ScoreboardConfig().data_root`).
  - Task 1 manifest: `n_trials` = number of ACTIVE manifest rows (the pre-registered wave family).
- Produces:
  - `vrp_nav_point(state: dict) -> tuple[str, int] | None` — `(date_iso, equity_cents)` from the LAST `pnl_history` entry.
  - `mop_daily_return(points: list, horizons=HORIZONS) -> float | None` — PIT: signal from `prices[:-1]`, return = `sign(blended_strength) × (P[-1]/P[-2] - 1)`; `None` when `<2` points or degenerate; `0.0` when the blend is exactly flat (we ARE flat that day).
  - `upsert_return_row(path: Path, date_iso: str, ret: float, n_families: int) -> None` — idempotent by-date upsert into a CONTRACT.md-shaped JSONL (`{"date","return","n_families"}` — `_load_returns` reads the `return` field).
  - Series identities: `vrp_harvest_paper` (domain `options`) and `futures_tsmom_mop` (domain `futures`), both `metric_kind="psr"`, `sim=True`, `min_observations=30`.
- Default roots for MOP = the vanilla book's universe: `("ES", "MES", "ZN", "ZB", "VX")` (`configs/paper_futures.toml:31 enabled_roots`).

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/scripts/test_write_python_strat_returns.py`:

```python
"""tests/unit/scripts/test_write_python_strat_returns.py"""

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from sibyl.markets.continuous_series import ContinuousPoint

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_python_strat_returns import (  # noqa: E402
    mop_daily_return,
    upsert_return_row,
    vrp_nav_point,
)

_D0 = date(2025, 1, 1)


def _pt(d, cents):
    return ContinuousPoint(
        observation_date=d if isinstance(d, date) else date.fromisoformat(d),
        adjusted_settle_cents=cents,
        raw_settle_cents=cents,
        front_month="U26",
    )


# ── VRP tap ──────────────────────────────────────────────────────────────


def test_vrp_nav_point_reads_last_history_entry():
    state = {
        "pnl_history": [
            {"ts": "2026-07-06T20:00:00+00:00", "equity_cents": 501_000},
            {"ts": "2026-07-07T20:00:00+00:00", "equity_cents": 502_500},
        ]
    }
    assert vrp_nav_point(state) == ("2026-07-07", 502_500)


def test_vrp_nav_point_none_on_empty_or_malformed():
    assert vrp_nav_point({}) is None
    assert vrp_nav_point({"pnl_history": []}) is None
    assert vrp_nav_point({"pnl_history": [{"ts": "", "equity_cents": 1}]}) is None
    assert vrp_nav_point({"pnl_history": [{"ts": "2026-07-07T20:00:00+00:00"}]}) is None


# ── MOP challenger ───────────────────────────────────────────────────────


def test_mop_daily_return_is_pit_and_signed():
    # 400 rising days -> 21/63/252d blends all positive on prices[:-1];
    # the last day RISES 1% -> long signal x +1% > 0.
    pts = [_pt(_D0 + timedelta(days=i), 100_000 + 100 * i) for i in range(400)]
    last_day = _D0 + timedelta(days=400)
    up = _pt(last_day, int(pts[-1].adjusted_settle_cents * 1.01))
    r = mop_daily_return(pts + [up])
    assert r is not None and r > 0
    # PIT: a last-day CRASH must not flip the signal (it's excluded from the
    # signal window) -> long signal x negative day = NEGATIVE return.
    crash = _pt(last_day, int(pts[-1].adjusted_settle_cents * 0.90))
    r2 = mop_daily_return(pts + [crash])
    assert r2 is not None and r2 < 0


def test_mop_daily_return_none_on_short_series():
    assert mop_daily_return([]) is None
    assert mop_daily_return([_pt(date(2026, 7, 7), 100_000)]) is None


# ── returns ledger ───────────────────────────────────────────────────────


def test_upsert_return_row_is_idempotent_and_sorted(tmp_path):
    p = tmp_path / "mop.jsonl"
    upsert_return_row(p, "2026-07-07", 0.001, 5)
    upsert_return_row(p, "2026-07-04", -0.002, 5)
    upsert_return_row(p, "2026-07-07", 0.003, 5)  # same date -> overwrite
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    assert [r["date"] for r in rows] == ["2026-07-04", "2026-07-07"]
    assert rows[1]["return"] == 0.003
    assert all(r["n_families"] == 5 for r in rows)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_write_python_strat_returns.py -o "addopts=" -q`
Expected: FAIL/ERROR — `ModuleNotFoundError: No module named 'write_python_strat_returns'`

- [ ] **Step 3: Write the script**

Create `scripts/write_python_strat_returns.py`:

```python
#!/usr/bin/env python3
"""Oneshot: Python-challenger returns → tournament + scoreboard (Phase-4 seed wave).

Two manifest-registered Python challengers, per-strategy fail-soft, exit 0:

* ``vrp_harvest_paper`` (domain=options) — measurement tap over the EXISTING
  scripts/paper_vrp.py checkpoint (data/paper_vrp_state.json): last
  pnl_history equity per day -> sleeve NAV history -> daily returns
  (returns_writer rails) -> options StrategyTournament round + one PSR point in
  model_performance_series. Wiring only; the VRP paper book is untouched.

* ``futures_tsmom_mop`` (domain=futures) — multi-horizon (21/63/252d)
  Moskowitz-Ooi-Pedersen TSMOM challenger vs the vanilla single-horizon paper
  book. PIT hypothetical: per root, signal from prices[:-1]
  (compute_mop_signal), daily return = sign(blend) x last-day fractional
  change; equal-weight across roots sharing the latest date; idempotent
  by-date ledger -> one PSR point (mirrors futures_efficacy.
  persist_futures_psr_point's calling convention: sim=True, dsr=None,
  window_anchor = last return date).

Honesty: min_observations=30 (points below the floor are REFUSED by
persist_strategy_series_point); n_trials = the ACTIVE manifest family size;
``:sim`` discriminator via sim=True. DB acquisition via get_db() (the
from_env-configured pool — see write_options_sleeve_returns._real_ports for
why a bare SibylDatabase() is wrong on gmk).
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point
from sibyl.research.strategy_tournament import (
    StrategyTournament,
    probabilistic_sharpe_ratio,
    score_round_for_strategy_pnl,
)
from sibyl.research.tournament import ChallengerSpec, default_state_path
from sibyl.trading.futures.mop_signal import HORIZONS, compute_mop_signal
from sibyl.trading.futures.parquet_series_fetcher import build_parquet_series_fetcher
from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl

logger = logging.getLogger("python_strat_returns")

MIN_OBSERVATIONS = 30  # canonical floor (scoring.MIN_OBSERVATIONS / futures_min_returns)

VRP_MODEL_ID = "vrp_harvest_paper"
VRP_CHECKPOINT = "data/paper_vrp_state.json"
VRP_HISTORY = "data/sleeves/history_vrp_harvest_paper.jsonl"
VRP_RETURNS = "data/research/options_sleeve_returns/vrp_harvest_paper.jsonl"

MOP_MODEL_ID = "futures_tsmom_mop"
MOP_ROOTS: tuple[str, ...] = ("ES", "MES", "ZN", "ZB", "VX")  # paper_futures.toml enabled_roots
MOP_LEDGER = "data/research/futures_mop_returns.jsonl"


# ── VRP tap ──────────────────────────────────────────────────────────────


def vrp_nav_point(state: dict) -> tuple[str, int] | None:
    """(date_iso, equity_cents) from the LAST pnl_history entry, or None."""
    hist = state.get("pnl_history") or []
    if not hist:
        return None
    last = hist[-1]
    ts = str(last.get("ts") or "")
    eq = last.get("equity_cents")
    if len(ts) < 10 or eq is None:
        return None
    return ts[:10], int(eq)


def run_vrp(*, as_of: str, db: Any, n_trials: int, checkpoint: str = VRP_CHECKPOINT) -> int:
    """Fold today's VRP equity into the NAV history, score, persist. Returns n_obs."""
    state = json.loads(Path(checkpoint).read_text())
    pt = vrp_nav_point(state)
    if pt is None:
        logger.warning("vrp tap: no usable pnl_history in %s — point withheld", checkpoint)
        return 0
    date_iso, nav = pt
    append_nav_point(Path(VRP_HISTORY), date_iso, nav)
    n = write_returns_jsonl(Path(VRP_HISTORY), Path(VRP_RETURNS))
    rr = score_round_for_strategy_pnl(
        challenger_name=VRP_MODEL_ID,
        as_of=as_of,
        domain="options",
        returns_path=VRP_RETURNS,
        n_trials=max(1, n_trials),
    )
    if rr.ic is None:
        return n  # <2 returns -> no PSR -> record nothing (no fake zero)
    tournament = StrategyTournament(domain="options", state_path=str(default_state_path("options")))
    if VRP_MODEL_ID not in tournament.state.challengers:
        tournament.register_challenger(
            ChallengerSpec(name=VRP_MODEL_ID, parent_model_id=VRP_MODEL_ID)
        )
    tournament.record_round(rr)
    if db is not None:
        persist_strategy_series_point(
            db,
            model_id=VRP_MODEL_ID,
            model_version=1,
            domain="options",
            metric_kind="psr",
            n_observations=rr.n_observations,
            min_observations=MIN_OBSERVATIONS,
            window_anchor=datetime.fromisoformat(date_iso).replace(tzinfo=UTC),
            window_days=90,
            sim=True,
            psr=rr.ic,
            low_sample=rr.n_observations < MIN_OBSERVATIONS,
            data_root=ScoreboardConfig().data_root,
        )
    return n


# ── MOP challenger ───────────────────────────────────────────────────────


def mop_daily_return(points: list, horizons=HORIZONS) -> float | None:
    """PIT hypothetical 1-risk-unit return for the LAST day of ``points``."""
    if len(points) < 2:
        return None
    prices = [p.adjusted_settle_cents / 100.0 for p in points]
    sig = compute_mop_signal("family", prices[:-1], horizons)
    prev, cur = prices[-2], prices[-1]
    if prev <= 0:
        return None
    if sig.blended_strength == 0.0:
        return 0.0  # flat book that day — a REAL flat, not a fabricated one
    direction = 1.0 if sig.blended_strength > 0 else -1.0
    return direction * (cur - prev) / prev


def upsert_return_row(path: Path, date_iso: str, ret: float, n_families: int) -> None:
    """Idempotent by-date upsert; ascending; CONTRACT.md-compatible ('return' key)."""
    rows: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                rows[str(r["date"])] = r
            except (ValueError, KeyError):
                logger.warning("mop ledger: corrupt line skipped in %s", path)
    rows[date_iso] = {"date": date_iso, "return": round(ret, 8), "n_families": n_families}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(rows[d]) for d in sorted(rows)) + "\n")
    tmp.replace(path)


def run_mop(
    *, db: Any, n_trials: int, roots: tuple[str, ...] = MOP_ROOTS, parquet_dir: str = "data/futures"
) -> int:
    """One PIT day-return across roots -> ledger -> PSR point. Returns n_obs."""
    fetch = build_parquet_series_fetcher(Path(parquet_dir))
    per_root: dict[str, tuple[str, float]] = {}  # root -> (date_iso, ret)
    for root in roots:
        series = fetch(root)
        if not series or len(series) < 2:
            continue
        r = mop_daily_return(series)
        if r is None:
            continue
        per_root[root] = (series[-1].observation_date.isoformat(), r)
    if not per_root:
        logger.warning("mop: no root produced a return (parquet missing/short) — withheld")
        return 0
    latest = max(d for d, _ in per_root.values())
    todays = [r for d, r in per_root.values() if d == latest]
    ledger = Path(MOP_LEDGER)
    upsert_return_row(ledger, latest, sum(todays) / len(todays), len(todays))
    rets = [json.loads(x)["return"] for x in ledger.read_text().splitlines() if x.strip()]
    if db is not None and len(rets) >= 2:
        persist_strategy_series_point(
            db,
            model_id=MOP_MODEL_ID,
            model_version=1,
            domain="futures",
            metric_kind="psr",
            n_observations=len(rets),
            min_observations=MIN_OBSERVATIONS,
            window_anchor=datetime.fromisoformat(latest).replace(tzinfo=UTC),
            window_days=len(rets),
            sim=True,
            psr=probabilistic_sharpe_ratio(rets, n_trials=max(1, n_trials)),
            dsr=None,  # n_trials-deflated PSR already; DSR is Phase 5
            low_sample=len(rets) < MIN_OBSERVATIONS,
            data_root=ScoreboardConfig().data_root,
        )
    return len(rets)


# ── main ─────────────────────────────────────────────────────────────────


def _family_size() -> int:
    """ACTIVE manifest rows = the pre-registered wave family (fail-soft: 12)."""
    try:
        from sibyl.trading.sleeves.manifest import get_active, load_manifest

        return max(1, len(get_active(load_manifest())))
    except Exception:  # noqa: BLE001 — measurement oneshot, off the hot path
        logger.warning("manifest unreadable — n_trials falls back to 12", exc_info=True)
        return 12


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    p.add_argument("--no-db", action="store_true", help="skip scoreboard persistence")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = None
    if not args.no_db:
        try:
            from sibyl.db import get_db

            db = get_db()
        except Exception:  # noqa: BLE001 — scoreboard tap is fail-soft off the hot path
            logger.warning("python strat returns: DB unavailable — points skipped")
    n_trials = _family_size()
    try:
        n = run_vrp(as_of=args.as_of, db=db, n_trials=n_trials)
        logger.info("vrp: %d observations in series", n)
    except Exception:  # noqa: BLE001 — per-strategy fail-soft (mirror options sleeves)
        logger.warning("vrp: tap failed — point withheld today", exc_info=True)
    try:
        n = run_mop(db=db, n_trials=n_trials)
        logger.info("mop: %d observations in series", n)
    except Exception:  # noqa: BLE001 — per-strategy fail-soft (mirror options sleeves)
        logger.warning("mop: tap failed — point withheld today", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_write_python_strat_returns.py -o "addopts=" -q`
Expected: `5 passed`

- [ ] **Step 5: Write the oneshot unit + timer**

Create `deploy/systemd-user/sibyl-strat-returns.service`:

```ini
[Unit]
Description=Sibyl Python-challenger returns (VRP tap + MOP TSMOM) → tournament + scoreboard
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/write_python_strat_returns.py
TimeoutStartSec=600
MemoryMax=512M
NoNewPrivileges=yes
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-strat-returns

[Install]
WantedBy=default.target
```

Create `deploy/systemd-user/sibyl-strat-returns.timer`:

```ini
[Unit]
Description=Daily Python-challenger returns (after futures MTM settle 21:45 and options sleeves 22:15)

[Timer]
OnCalendar=Mon..Fri 22:30 UTC
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
```

- [ ] **Step 6: Local smoke (no DB, tolerates missing data files)**

Run: `uv run python scripts/write_python_strat_returns.py --no-db`
Expected: exit 0; log lines `vrp: ... tap failed — point withheld today` or `vrp: N observations` (depending on whether `data/paper_vrp_state.json` exists locally) and same for `mop` — NEVER a traceback-driven non-zero exit.

- [ ] **Step 7: Commit**

```bash
git add scripts/write_python_strat_returns.py deploy/systemd-user/sibyl-strat-returns.service deploy/systemd-user/sibyl-strat-returns.timer tests/unit/scripts/test_write_python_strat_returns.py
git commit -m "feat(flywheel): VRP measurement tap + multi-horizon MOP TSMOM challenger -> PSR series (sim)"
```

---

### Task 8: Runbook, doc-sync, full verification

**Files:**
- Create: `docs/runbooks/phase4_seed_dormant_strategies.md`
- Modify: `CLAUDE.md` (one clause), `docs/KEY_CLASSES.md` (three entries), `docs/SESSION_LOG.md` (one dated entry — follow the file's existing entry format)
- Run: `just stats-fix` (deploy-unit counts are GENERATED — never hand-edit)

**Interfaces:** none produced; this task records how to operate what Tasks 1-7 built.

- [ ] **Step 1: Write the runbook**

Create `docs/runbooks/phase4_seed_dormant_strategies.md`:

````markdown
# Runbook — Phase-4 Seed Wave (dormant strategies → measured paper sleeves)

12 pre-registered strategies (10 OCaml options arms + 2 Python challengers) at
$10k micro size, 1/N, PSR/sim series. Pre-registration record:
`configs/strategy_manifest.toml` (fail-closed loader
`src/sibyl/trading/sleeves/manifest.py`). NO registry involvement; NO live
routing; the surface stays 100% paper.

## Deploy (gmk)

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull
scripts/sync_user_units.sh                  # installs sibyl-strat@.service + sibyl-strat-returns.{service,timer}
./scripts/deploy-local.sh                   # smoke -> alembic upgrade heads (051) -> restarts
cd ocaml && eval $(opam env) && dune build && cd ..   # Trade_log tap is IN the binary — rebuild REQUIRED
systemctl --user enable --now sibyl-strat-returns.timer

# Seed (dry-run first, ALWAYS):
export PATH=$HOME/.local/bin:$PATH          # uv is not on the non-interactive PATH on gmk
/home/sibyl/sibyl/.venv/bin/python scripts/seed_strategy_sleeves.py --dry-run
/home/sibyl/sibyl/.venv/bin/python scripts/seed_strategy_sleeves.py
```

Notes:
* `main.exe` + `sibyl-strat@.service` deploy TOGETHER (Type=notify needs the
  sd_notify build — same coupling as sibyl-dx-paper.service).
* The seeder is idempotent: re-runs re-enable units (no-op) and seed-trial
  inserts are ON CONFLICT DO NOTHING.
* `sync_user_units.sh` may print a harmless enable error for the BARE
  `sibyl-strat@.service` template (instances are enabled by the seeder).

## Verify (hard state, not logs)

1. **12 processes**: `systemctl --user list-units 'sibyl-strat@*' --no-legend`
   → 10 instances `active (running)`; plus `sibyl-paper-vrp` (system scope) and
   the `sibyl-strat-returns.timer` for the 2 Python rows.
2. **No startup halts**: `journalctl --user -u 'sibyl-strat@*' --since -15min |
   grep -E 'HALTED|adr002'` → only `operator override engaged
   (reason=shadow-soak)` lines; NO `Pre-flight : HALTED`.
3. **Trade log tap live**: after the first fills,
   `jq -r .strategy data/options_trades.jsonl | sort | uniq -c` shows the new
   arm names.
4. **12 isolated series accruing** (day 2+): `ls data/sleeves/history_*.jsonl`
   → one per OCaml arm + `history_vrp_harvest_paper.jsonl`;
   `data/research/futures_mop_returns.jsonl` accruing daily rows.
5. **Scoreboard withholds below n=30**: `model_performance_series` has NO rows
   for `ocaml_<arm>:sim` / `vrp_harvest_paper:sim` / `futures_tsmom_mop:sim`
   until ~6 weeks of dailies accrue (that is the honesty gate working, not a
   bug). Tournament state (`data/research/...state`) accrues rounds meanwhile.
6. **n_trials**: `SELECT strategy, domain, registered_at FROM strategy_trials
   ORDER BY trial_id` → 12 seed rows; COUNT(*) = 12.

## Caveats (accepted by the settled design — document, don't "fix")

* **Aggregate account-wide kill-switch is conservative and acceptable**: all
  arms share ONE Alpaca paper account, and each engine's kill-switch reads the
  ACCOUNT balance (checkpoint.ml `balance.total_equity_cents`) — one arm's bad
  day can vol-trip siblings. Also `/tmp/sibyl-dx/halt.json` is SHARED: an
  operator halt stops every arm at its next cycle read. Accepted for the seed
  wave; per-sleeve risk isolation is a Phase-5+ concern.
* **Limit-price booking** (manifest cost_model): placements book at the signal
  limit; a shutdown cancel-all can leave phantom entries. Superseded by the
  Phase-5 fill simulator.
* **Alpaca rate limits**: 12 engines × 60-300s ticks is within the paper
  API budget, but a thundering restart is staggered by RestartSec=20 +
  RandomizedDelaySec on the timers. If 429s appear in journals, stagger
  instance starts by hand.
* **Engine checkpoints are NOT per-strategy PnL** (shared-account equity) —
  never build attribution on `data/dx_paper_alpaca_<arm>_checkpoint.json`;
  the sleeve ledger (`data/sleeves/options_<arm>.json`) is the measurement SoT.
* **Kill criteria** are manifest text, enforced by the OPERATOR for the seed
  wave (check the scoreboard weekly); automated demotion is Phase 5.

## Rollback

`systemctl --user disable --now 'sibyl-strat@*'` stops the wave; sleeves/series
freeze in place (withheld points, no fake zeros). The manifest rows stay as the
pre-registration record — flip `status` to `excluded` with a `reason` rather
than deleting rows. `strategy_trials` rows are NEVER deleted (the counter is
monotonic by design).
````

- [ ] **Step 2: Doc-sync edits**

(a) `CLAUDE.md` — in the Module Map row for `src/sibyl/trading/`, append to the row's text: `` Phase-4 seed wave: `sleeves/manifest.py` (fail-closed pre-registration) + `sibyl-strat@.service` template + `scripts/seed_strategy_sleeves.py` (see docs/runbooks/phase4_seed_dormant_strategies.md).``

(b) `docs/KEY_CLASSES.md` — add three entries following the file's existing format (read a neighboring entry first and match its heading/one-liner style):
- `ManifestRow / load_manifest / get_active` (`trading/sleeves/manifest.py`) — fail-closed Phase-4 pre-registration manifest loader.
- `register_seed_trial / current_n_trials` (`research/strategy_trials.py`) — global monotonic n_trials counter (migration 051), DSR deflator spine.
- `Trade_log.append` (`ocaml/lib/trading/trade_log.ml`) — env-gated strategy-tagged fill tap → `data/options_trades.jsonl` (per-strategy sleeve attribution for direct-placed arms).

(c) `docs/SESSION_LOG.md` — one dated entry (2026-07-07): "Phase-4 seed wave: 12 dormant strategies into measured paper sleeves (manifest + n_trials + sibyl-strat@ template + OCaml trade-log tap + VRP/MOP challengers)". Match the file's existing entry format.

(d) Run: `just stats-fix`
Expected: regenerates the CLAUDE.md/README stats lines (migration count 48→49-or-current, deploy-unit counts +3 user-scope units). Do NOT hand-edit those numbers.

- [ ] **Step 3: Wiring-audit check**

Run: `just audit-wiring 2>&1 | tail -5`
Expected: no NEW unacknowledged dark modules (manifest.py is consumed by the seeder + both returns writers; strategy_trials.py by the seeder; if the ratchet still flags one, wire-or-acknowledge per `docs/wiring_backlog.md` conventions rather than suppressing).

- [ ] **Step 4: Full local CI mirror**

Run: `just pre-push`
Expected: ruff check/format green, mypy green on the branch diff, pytest green (all new tests + neighbors), config validate green, no OpenAPI/guard drift (no portal routes touched), `scripts/test-session-guards.sh` green. Fix anything red before proceeding.

Also: `cd ocaml && eval $(opam env) && dune build && dune test 2>&1 | tail -5 && cd ..`
Expected: green incl. `test_trade_log: OK`.

- [ ] **Step 5: Commit**

```bash
git add docs/runbooks/phase4_seed_dormant_strategies.md CLAUDE.md docs/KEY_CLASSES.md docs/SESSION_LOG.md README.md
git commit -m "docs(flywheel): Phase-4 seed-wave runbook + doc-sync (stats regenerated)"
```

- [ ] **Step 6: Hand off**

Push the branch and open a draft PR (`scripts/end-claude-session.sh <tag> --pr` from the session that owns the worktree, or `gh pr create --body-file <file>` from INSIDE the worktree). Then: panel-review the diff before any merge (standing rule), and follow the runbook's gmk deploy section — the plan itself performs NO deploy.

---

## Exit criteria (map to the settled design)

| Design requirement | Where satisfied |
|---|---|
| ≥12 sleeves each producing an isolated PnL series | 10 OCaml arms via Task 4 tap + Task 6 pre-registered sleeves (existing `sibyl-options-sleeves.timer` scores them daily); 2 Python via Task 7 |
| Each has a manifest row (fail-closed pre-registration) | Task 1 manifest + Task 5 seeder refusal |
| Global monotonic PG n_trials, incremented per seeded strategy | Task 2 table/helpers + Task 5 seeder |
| 1/N, $10k `CAPITAL_BASE_CENTS = 1_000_000` micro size | Task 3 configs + sleeve `CAPITAL_BASE_CENTS` (drift-gated in `test_seed_configs.py`) |
| One seeder + one templated unit | Tasks 5 (`sibyl-strat@.service`, `seed_strategy_sleeves.py`) |
| PSR + sim=True + `:sim`, min_observations=30 withholding | existing `sleeves/scoring.py` (OCaml arms) + Task 7 (Python arms) |
| `SIBYL_ADR002_OVERRIDE=shadow-soak`, `SIBYL_DX_ALLOW_STARTUP_POSITIONS=1` seed-units-only | Task 5 unit `Environment=` lines |
| Excluded: copy_trader / edge_harvester / market_maker / options_composite / ratio_spread with reasons | Task 1 manifest rows |
| No fill-sim work; limit-price booking documented | manifest `cost_model` rows + Task 4 booking-convention docstrings |
| Zero registry involvement | no task touches `models/registry*`; grep the diff for `register(` before merge |
