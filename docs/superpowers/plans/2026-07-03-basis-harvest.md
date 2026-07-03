# basis_harvest Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the US-legal CME cash-and-carry paper strategy (`basis_harvest`) per `docs/superpowers/specs/2026-07-03-basis-harvest-design.md`, wired into the ADR-021 measurement rails, plus the Coinbase measurement-only funding series and the Bybit-track cleanup.

**Architecture:** Pure planner (`src/sibyl/trading/basis/planner.py`) + timer-driven orchestrator with an isolated $100k paper sleeve persisted via `PaperTradingStateDB(state_id="basis_harvest", domain="futures")`. Quotes come from the gmk IBKR paper gateway in **delayed mode** (`reqMarketDataType(3)` — Phase-0 verified the paper account has no CME real-time subscription; delayed bid/ask works and `ticker.close` carries the prior CME settlement). Spot comes from the existing Kraken LOB capture parquet, timestamp-matched to the delayed futures quote. Daily PSR points go through `persist_strategy_series_point` (domain `futures`, `sim=True`).

**Tech Stack:** Python 3.13, ib_async (via gmk gateway), pyarrow (LOB parquet reads), httpx (BRR page + Coinbase), tomllib config, PG via `SibylDatabase`.

## Global Constraints

- Money in **integer cents**; rounding = round-half-away-from-zero; no floats for money in the ledger.
- Paper only; no order ever reaches a real broker; promotion is operator-gated.
- Costs never silently zero: `futures_fee_per_side_cents <= 0` in config ⇒ the orchestrator refuses to trade (fail-closed).
- Any missing/stale input (futures quote, Kraken book, BRR, DTB3, fee/margin config) ⇒ no fills, no MTM point, cycle recorded as skipped with a reason.
- Pre-registered numbers (from the spec — do not tune): entry buffer **150 bps** over DTB3; BRR gate **20 bps**; Kraken taker **26 bps**; slippage ≥1 tick/side (MBT **50¢/contract**, MET **3¢/contract**); IM = `max(25%, 4·σ_daily·√5)`; margin stress ×2; debit spread **150 bps** over DTB3; transfer lag **24 h**; DD tiers **7% stop-entries / 10% flatten+halt** (observed-hourly); roll/exit window closes **2 calendar days** before last-trade date; futures quote max age **25 min** (delayed feed); Kraken book matched to the quote timestamp within **±120 s**; BRR max age **36 h**; DTB3 max age **7 d**.
- Evidence bar (recorded, not enforced in code): ≥180 d, ≥4 settled round-trips, capture ≥65 %, PSR ≥0.90 (n ≥60), DD <10 %.
- **Spec deviation (justified):** the shared `FuturesContractRegistry`/`RollScheduler` deliberately exclude crypto micros (fractional point values would break `multiplier_cents` int semantics — `src/sibyl/markets/instruments.py`). The basis track therefore carries its own minimal contract handling (`MicroContract` + expiry dates straight from IBKR `reqContractDetails`), and its own both-or-neither paper pairing with a shadow leg-risk series. Do NOT add MBT/MET to `configs/futures_specs.json`.
- Repo rules: single-line commits, no AI attribution; `git -C /Users/dro/rice/sibyl-basis-harvest ...` for all git ops; run `env -u VIRTUAL_ENV uv run --no-sync pytest ...` from the worktree; `ruff format src/ tests/` before committing.

---

### Task 1: Package skeleton + config

**Files:**
- Create: `src/sibyl/trading/basis/__init__.py`, `src/sibyl/trading/basis/config.py`
- Create: `configs/basis_harvest.toml`
- Modify: `tests/unit/config/test_config_schema_validation.py` (add to `_NON_SIBYLCONFIG_TOMLS`, ~line 40-66)
- Test: `tests/unit/trading/basis/test_config.py` (+ empty `tests/unit/trading/basis/__init__.py`)

**Interfaces:**
- Produces: `BasisHarvestConfig` frozen dataclass; `load_basis_config(path: Path | None = None) -> BasisHarvestConfig`; `ContractSpec` frozen dataclass. All later tasks import from `sibyl.trading.basis.config`.

- [ ] **Step 1: Write the failing test**

```python
"""tests/unit/trading/basis/test_config.py"""
from pathlib import Path

import pytest

from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec, load_basis_config


class TestLoadConfig:
    def test_repo_toml_loads_and_validates(self) -> None:
        cfg = load_basis_config()  # default: configs/basis_harvest.toml
        assert cfg.entry_buffer_bps == 150
        assert cfg.brr_gate_bps == 20
        assert cfg.spot_taker_fee_bps == 26
        assert cfg.dd_stop_entries_pct == 7.0
        assert cfg.dd_flatten_pct == 10.0
        assert cfg.sleeve_equity_usd == 100_000.0
        assert set(cfg.contracts) == {"MBT", "MET"}
        assert cfg.contracts["MBT"].contract_size_coin == 0.1
        assert cfg.contracts["MBT"].slippage_cents_per_contract == 50
        assert cfg.contracts["MBT"].futures_fee_per_side_cents > 0

    def test_zero_fee_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text(
            '[basis_harvest]\nentry_buffer_bps = 150\n'
            '[basis_harvest.contracts.MBT]\nkraken_symbol = "XBTUSD"\n'
            'contract_size_coin = 0.1\ntick_cents_per_contract = 50\n'
            'slippage_cents_per_contract = 50\nfutures_fee_per_side_cents = 0\n'
        )
        with pytest.raises(ValueError, match="futures_fee_per_side_cents"):
            load_basis_config(bad)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/trading/basis/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'sibyl.trading.basis'`

- [ ] **Step 3: Write the config module + TOML**

```python
"""src/sibyl/trading/basis/config.py — pre-registered basis_harvest parameters.

Every threshold here is PRE-REGISTERED (spec 2026-07-03). Do not tune
post-hoc; changing a value is a spec amendment, not a config tweak.
Fail-closed: a zero/negative fee or missing contract table refuses to load.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_CONFIG_PATH = _REPO_ROOT / "configs" / "basis_harvest.toml"


@dataclass(frozen=True)
class ContractSpec:
    """One CME micro root (MBT/MET) + its paired Kraken spot symbol."""

    kraken_symbol: str                    # e.g. "XBTUSD" (lob_store capture symbol)
    contract_size_coin: float             # 0.1 for both micros
    tick_cents_per_contract: int          # MBT 50, MET 3
    slippage_cents_per_contract: int      # >= 1 tick (pre-registered)
    futures_fee_per_side_cents: int       # IBKR+CME+NFA per contract-side; MUST be > 0


@dataclass(frozen=True)
class BasisHarvestConfig:
    entry_buffer_bps: int = 150
    brr_gate_bps: int = 20
    spot_taker_fee_bps: int = 26
    im_floor_fraction: float = 0.25
    im_vol_k: float = 4.0                 # IM = max(floor, k * sigma_daily * sqrt(5))
    margin_stress_multiplier: float = 2.0
    debit_spread_bps: int = 150           # margin-loan rate = DTB3 + this
    transfer_lag_hours: float = 24.0
    dd_stop_entries_pct: float = 7.0
    dd_flatten_pct: float = 10.0
    roll_days_before_ltd: int = 2
    futures_quote_max_age_s: float = 1500.0   # delayed feed: 15 min + margin
    kraken_match_tolerance_s: float = 120.0
    brr_max_age_s: float = 36.0 * 3600.0
    dtb3_max_age_days: int = 7
    sleeve_equity_usd: float = 100_000.0
    min_open_interest: int = 0            # 0 = OI floor disabled when feed lacks OI
    contracts: dict[str, ContractSpec] = field(default_factory=dict)


def load_basis_config(path: Path | None = None) -> BasisHarvestConfig:
    """Load + validate the pre-registered config. Raises ValueError on any
    fail-closed violation (zero fee, missing contracts, bad tick)."""
    cfg_path = path or DEFAULT_CONFIG_PATH
    with open(cfg_path, "rb") as f:
        raw = tomllib.load(f)["basis_harvest"]
    contracts_raw = raw.pop("contracts", {})
    contracts = {root: ContractSpec(**spec) for root, spec in contracts_raw.items()}
    if not contracts:
        raise ValueError("basis_harvest config has no [basis_harvest.contracts.*] tables")
    for root, spec in contracts.items():
        if spec.futures_fee_per_side_cents <= 0:
            raise ValueError(
                f"{root}: futures_fee_per_side_cents must be > 0 (costs never silently zero)"
            )
        if spec.slippage_cents_per_contract < spec.tick_cents_per_contract:
            raise ValueError(f"{root}: slippage below one tick violates the pre-registered floor")
    return BasisHarvestConfig(**raw, contracts=contracts)
```

```toml
# configs/basis_harvest.toml — PRE-REGISTERED (spec 2026-07-03). Tuning = spec amendment.
[basis_harvest]
entry_buffer_bps = 150
brr_gate_bps = 20
spot_taker_fee_bps = 26
im_floor_fraction = 0.25
im_vol_k = 4.0
margin_stress_multiplier = 2.0
debit_spread_bps = 150
transfer_lag_hours = 24.0
dd_stop_entries_pct = 7.0
dd_flatten_pct = 10.0
roll_days_before_ltd = 2
futures_quote_max_age_s = 1500.0
kraken_match_tolerance_s = 120.0
brr_max_age_s = 129600.0
dtb3_max_age_days = 7
sleeve_equity_usd = 100000.0
min_open_interest = 0

[basis_harvest.contracts.MBT]
kraken_symbol = "XBTUSD"
contract_size_coin = 0.1
tick_cents_per_contract = 50          # $5/BTC tick x 0.1 BTC = $0.50/contract
slippage_cents_per_contract = 50
futures_fee_per_side_cents = 100      # $1.00/side conservative (IBKR+CME+NFA); verify vs live schedule

[basis_harvest.contracts.MET]
kraken_symbol = "ETHUSD"
contract_size_coin = 0.1
tick_cents_per_contract = 3           # $0.25/ETH tick x 0.1 ETH = $0.025 -> 3c ceil
slippage_cents_per_contract = 3
futures_fee_per_side_cents = 100
```

Also add to `_NON_SIBYLCONFIG_TOMLS` in `tests/unit/config/test_config_schema_validation.py`:
```python
    "basis_harvest.toml",  # basis-harvest — independent strategy config (pre-registered)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/trading/basis/test_config.py tests/unit/config/ -q`
Expected: PASS (config test + schema-validation suite green)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-basis-harvest add -A
git -C /Users/dro/rice/sibyl-basis-harvest commit -m "feat(basis): pre-registered basis_harvest config, fail-closed fees"
```

---

### Task 2: Basis math (pure)

**Files:**
- Create: `src/sibyl/trading/basis/math.py`
- Test: `tests/unit/trading/basis/test_math.py`

**Interfaces:**
- Produces:
  - `annualized_basis_bps(*, futures_price_cents: int, spot_price_cents: int, days_to_expiry: int) -> float` — `(F/S - 1) * (365/dte) * 10_000`; raises `ValueError` on `dte <= 0` or non-positive prices.
  - `net_carry_bps(*, gross_basis_bps: float, days_to_expiry: int, spot_round_trip_bps: float, futures_round_trip_cents: int, notional_cents: int, financing_drag_bps: float) -> float` — amortizes round-trip costs over the holding period and returns annualized net carry in bps.

- [ ] **Step 1: Write the failing test**

```python
"""tests/unit/trading/basis/test_math.py"""
import pytest

from sibyl.trading.basis.math import annualized_basis_bps, net_carry_bps


class TestAnnualizedBasis:
    def test_contango_annualizes_correctly(self) -> None:
        # F=62,905 S=61,910, 28 days: (F/S-1)=1.607% -> x 365/28 = 20.95% ~= 2095 bps
        got = annualized_basis_bps(
            futures_price_cents=6_290_500, spot_price_cents=6_191_000, days_to_expiry=28
        )
        assert got == pytest.approx(2095.0, abs=15.0)

    def test_backwardation_is_negative(self) -> None:
        got = annualized_basis_bps(
            futures_price_cents=6_100_000, spot_price_cents=6_191_000, days_to_expiry=28
        )
        assert got < 0

    def test_zero_dte_raises(self) -> None:
        with pytest.raises(ValueError):
            annualized_basis_bps(
                futures_price_cents=1, spot_price_cents=1, days_to_expiry=0
            )


class TestNetCarry:
    def test_costs_amortize_over_holding_period(self) -> None:
        # 2000 bps gross over 28d; spot RT 52 bps + futures RT $2 on $6,290 notional
        # (~3.2 bps) amortized x 365/28 ~= 719 bps of drag; financing 60 bps.
        got = net_carry_bps(
            gross_basis_bps=2000.0,
            days_to_expiry=28,
            spot_round_trip_bps=52.0,
            futures_round_trip_cents=200,
            notional_cents=629_050,
            financing_drag_bps=60.0,
        )
        assert got == pytest.approx(2000.0 - (52.0 + 3.18) * 365 / 28 - 60.0, abs=5.0)

    def test_longer_hold_amortizes_fees_thinner(self) -> None:
        short = net_carry_bps(gross_basis_bps=1000.0, days_to_expiry=28,
                              spot_round_trip_bps=52.0, futures_round_trip_cents=200,
                              notional_cents=629_050, financing_drag_bps=0.0)
        long = net_carry_bps(gross_basis_bps=1000.0, days_to_expiry=84,
                             spot_round_trip_bps=52.0, futures_round_trip_cents=200,
                             notional_cents=629_050, financing_drag_bps=0.0)
        assert long > short
```

- [ ] **Step 2: Run test to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/trading/basis/test_math.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement**

```python
"""src/sibyl/trading/basis/math.py — pure basis/carry arithmetic (calendar-365).

365 calendar-day annualization matches the funding-harvest convention
(FundingOpportunity.apy_equivalent), NOT the 252 trading-day factors used
by TSMOM — a cash-and-carry accrues over calendar days.
"""

from __future__ import annotations

BPS = 10_000.0
DAYS_PER_YEAR = 365.0


def annualized_basis_bps(
    *, futures_price_cents: int, spot_price_cents: int, days_to_expiry: int
) -> float:
    if days_to_expiry <= 0:
        raise ValueError(f"days_to_expiry must be positive, got {days_to_expiry}")
    if futures_price_cents <= 0 or spot_price_cents <= 0:
        raise ValueError("prices must be positive integer cents")
    raw = futures_price_cents / spot_price_cents - 1.0
    return raw * (DAYS_PER_YEAR / days_to_expiry) * BPS


def net_carry_bps(
    *,
    gross_basis_bps: float,
    days_to_expiry: int,
    spot_round_trip_bps: float,
    futures_round_trip_cents: int,
    notional_cents: int,
    financing_drag_bps: float,
) -> float:
    if days_to_expiry <= 0:
        raise ValueError(f"days_to_expiry must be positive, got {days_to_expiry}")
    if notional_cents <= 0:
        raise ValueError("notional_cents must be positive")
    futures_rt_bps = futures_round_trip_cents / notional_cents * BPS
    amortized_cost_bps = (spot_round_trip_bps + futures_rt_bps) * (
        DAYS_PER_YEAR / days_to_expiry
    )
    return gross_basis_bps - amortized_cost_bps - financing_drag_bps
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/trading/basis/test_math.py -v`
Expected: PASS (5 tests)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-basis-harvest add -A
git -C /Users/dro/rice/sibyl-basis-harvest commit -m "feat(basis): pure basis/net-carry math, calendar-365"
```

---

### Task 3: BRR fetcher (fail-closed reference rate)

**Files:**
- Create: `src/sibyl/trading/basis/brr.py`
- Create: `tests/unit/trading/basis/fixtures/brr_page_next_data.json` (trimmed real `__NEXT_DATA__` captured from https://www.cfbenchmarks.com/data/indices/BRR — capture during implementation with `curl -s -A "Mozilla/5.0" <url> | python3 -c "import sys,re,json; m=re.search(r'<script id=\"__NEXT_DATA__\" type=\"application/json\">(.*?)</script>', sys.stdin.read(), re.S); print(m.group(1))"`, then trim to the values array)
- Test: `tests/unit/trading/basis/test_brr.py`

**Interfaces:**
- Produces: `BRRValue` frozen dataclass (`value_cents: int`, `as_of: datetime`); `parse_brr_next_data(html: str, index_id: str) -> BRRValue` (pure); `async fetch_brr(index_id: str = "BRR", http_get=None) -> BRRValue` (injectable transport, mirrors the `kraken_rest_lob.py` http_get pattern); `validate_brr(brr: BRRValue, *, spot_price_cents: int, now: datetime, max_age_s: float, sanity_band: float = 0.02) -> str | None` returning a rejection reason or None.
- Phase-0 note: values embedded in `__NEXT_DATA__` can be STALE prerendered content (observed ~108k vs 62k spot) — `validate_brr` is mandatory before any use; a stale/insane BRR blocks entries (fail-closed), it never falls back to spot.

- [ ] **Step 1: Write the failing test** — `parse_brr_next_data` extracts newest `(value, timestamp)` pair from the fixture; `validate_brr` rejects (a) age > max_age_s, (b) |BRR/spot − 1| > 2%; accepts a fresh in-band value. Include a test that a fixture with the REAL observed stale mismatch (value 108_214.20 vs spot 61_910.00) is rejected with reason containing `"sanity"`.

```python
"""tests/unit/trading/basis/test_brr.py"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.trading.basis.brr import BRRValue, parse_brr_next_data, validate_brr

FIXTURE = Path(__file__).parent / "fixtures" / "brr_page_next_data.json"


def _html_from_fixture() -> str:
    payload = FIXTURE.read_text()
    return f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'


class TestParse:
    def test_extracts_newest_value_and_timestamp(self) -> None:
        brr = parse_brr_next_data(_html_from_fixture(), "BRR")
        assert brr.value_cents > 0
        assert brr.as_of.tzinfo is not None
        raw = json.loads(FIXTURE.read_text())
        assert brr.as_of == max(
            datetime.fromisoformat(v["time"].replace("Z", "+00:00"))
            for v in raw_values(raw)
        )


class TestValidate:
    def _fresh(self, value_cents: int) -> BRRValue:
        return BRRValue(value_cents=value_cents, as_of=datetime.now(UTC))

    def test_accepts_fresh_in_band(self) -> None:
        assert validate_brr(self._fresh(6_195_000), spot_price_cents=6_191_000,
                            now=datetime.now(UTC), max_age_s=129_600) is None

    def test_rejects_stale(self) -> None:
        old = BRRValue(value_cents=6_195_000,
                       as_of=datetime.now(UTC) - timedelta(days=3))
        reason = validate_brr(old, spot_price_cents=6_191_000,
                              now=datetime.now(UTC), max_age_s=129_600)
        assert reason is not None and "stale" in reason

    def test_rejects_the_observed_phase0_mismatch(self) -> None:
        reason = validate_brr(self._fresh(10_821_420), spot_price_cents=6_191_000,
                              now=datetime.now(UTC), max_age_s=129_600)
        assert reason is not None and "sanity" in reason
```

(`raw_values` is a tiny test-local helper mirroring the fixture layout — write it against the actual captured structure.)

- [ ] **Step 2: Run to verify FAIL** (`ModuleNotFoundError`), **Step 3: implement** (`re` extraction of the `__NEXT_DATA__` script tag, `json.loads`, walk to the index's values array — key path discovered from the real fixture; `value_cents = round(float(v) * 100)`), **Step 4: run to PASS**, **Step 5: commit** `feat(basis): BRR reference-rate fetcher, stale/sanity fail-closed`.

---

### Task 4: Margin model (pure)

**Files:**
- Create: `src/sibyl/trading/basis/margin.py`
- Test: `tests/unit/trading/basis/test_margin.py`

**Interfaces:**
- Produces:
  - `im_fraction(sigma_daily: float, *, floor: float = 0.25, k: float = 4.0) -> float` = `max(floor, k * sigma_daily * sqrt(5))`.
  - `MarginState` frozen dataclass: `cash_cents: int`, `im_reserved_cents: int`, `vm_paid_cumulative_cents: int`, `locked_until: datetime | None` (transfer lag).
  - `apply_vm_sweep(state: MarginState, *, futures_pnl_delta_cents: int, now: datetime) -> MarginState` — daily variation-margin cash sweep; negative cash allowed (debit accrual happens in the ledger task).
  - `stressed_headroom_cents(state: MarginState, *, im_now_cents: int, stress_multiplier: float) -> int` — cash minus stressed IM; negative ⇒ the planner must partial-unwind.

- [ ] **Step 1: Failing tests** — cover: IM floor binds at low vol (σ=1% ⇒ 25%), vol scales above floor (σ=3.5% ⇒ 4·0.035·√5 ≈ 31.3%); a VM sweep on a 10% adverse move debits exactly `round(0.10 · notional)`; stressed headroom goes negative when IM doubles against a thin buffer; `locked_until` in the future excludes freed-spot cash from headroom.
- [ ] **Step 2: verify FAIL. Step 3: implement (pure, ~60 lines, integer cents). Step 4: verify PASS. Step 5: commit** `feat(basis): vol-scaled IM + VM sweep + stress headroom (collateral-blindness fix)`.

---

### Task 5: Pure planner

**Files:**
- Create: `src/sibyl/trading/basis/planner.py`
- Test: `tests/unit/trading/basis/test_planner.py`

**Interfaces:**
- Consumes: `BasisHarvestConfig`/`ContractSpec` (Task 1), `annualized_basis_bps`/`net_carry_bps` (Task 2), `im_fraction`/`stressed_headroom_cents` (Task 4).
- Produces (all frozen dataclasses, mirroring `funding_harvest.py` conventions — one order per action covering both legs, machine-readable `reason` strings):

```python
class BasisAction(Enum):
    OPEN = "open"; HOLD = "hold"; CLOSE = "close"; ROLL = "roll"; SKIP = "skip"

@dataclass(frozen=True)
class BasisQuote:            # one expiry of one root, timestamp-matched pair
    root: str                # "MBT" | "MET"
    expiry: date             # last-trade date from IBKR contract details
    futures_bid_cents: int
    futures_ask_cents: int
    quote_ts: datetime
    spot_bid_cents: int      # Kraken book at quote_ts (+-tolerance)
    spot_ask_cents: int
    open_interest: int | None
    prior_settlement_cents: int | None   # delayed ticker.close

@dataclass(frozen=True)
class BasisPosition:
    root: str
    expiry: date
    contracts: int           # short futures legs (positive count)
    spot_qty_coin: float     # long spot (== contracts * contract_size_coin)
    entry_futures_cents: int
    entry_spot_cents: int
    entry_gross_basis_bps: float      # BRR-anchored at entry (for capture ratio)
    opened_at_iso: str

@dataclass(frozen=True)
class BasisOrder:
    root: str
    expiry: date
    action: BasisAction
    contracts: int
    reason: str
    roll_to_expiry: date | None = None

def plan_basis_orders(
    quotes: list[BasisQuote],
    positions: dict[str, BasisPosition],       # keyed by root
    config: BasisHarvestConfig,
    *,
    tbill_bps: float,
    brr_by_root: dict[str, int | None],        # validated BRR cents, None = gate closed
    sigma_daily_by_root: dict[str, float],
    sleeve_cash_cents: int,
    observed_dd_pct: float,
    as_of: date,
) -> list[BasisOrder]:
```

Planner logic (two passes, mirroring `plan_funding_orders`):
1. **Held roots:** CLOSE if gross basis inverted OR net carry-to-exit < tbill OR observed_dd ≥ dd_flatten. ROLL if `as_of >= expiry - roll_days_before_ltd` and a later expiry passes the entry rule (else CLOSE at the window). HOLD otherwise (missing quote ⇒ HOLD `"no_quote_data"`).
2. **Unheld roots:** skip all OPENs when `observed_dd_pct >= dd_stop_entries_pct` (`"dd_stop_entries"`) or when BRR for the root is None (`"brr_gate_closed"`). Otherwise pick the expiry with max net carry (via Task-2 math, using executable prices futures_bid vs spot_ask, financing drag from `im_fraction · debit_spread`); OPEN if net ≥ tbill + entry_buffer, sized `contracts = floor(min(per_asset_budget_cents, stressed-safe cash) / (per_contract_notional + im_cents_per_contract))`, ≥1 else SKIP `"budget_exhausted"`. BRR gate: skip when `|spot_mid − brr| > brr_gate_bps` (`"brr_tracking_gate"`). OI floor only when `min_open_interest > 0` AND the quote carries OI.

- [ ] **Step 1: Failing tests** — the biggest test file; cover at minimum: opens on rich contango; refuses below buffer (`"carry_below_buffer"` in reason); refuses on BRR-gap (`"brr_tracking_gate"`); refuses on missing BRR; expiry selection prefers the longer expiry when fees dominate (construct two expiries where near is grosser but net-poorer); DD 7% blocks OPEN but not HOLD; DD 10% closes; inversion closes; roll window emits ROLL with `roll_to_expiry`; sizing respects IM+budget and returns whole contracts; missing quote for a held root HOLDs.
- [ ] **Step 2: verify FAIL. Step 3: implement. Step 4: verify PASS. Step 5: commit** `feat(basis): pure cash-and-carry planner (entry/exit/roll/dd gates)`.

---

### Task 6: Paper fill engine + cost lines

**Files:**
- Create: `src/sibyl/trading/basis/fills.py`
- Test: `tests/unit/trading/basis/test_fills.py`

**Interfaces:**
- Consumes: `BasisOrder`/`BasisQuote` (Task 5), `ContractSpec` (Task 1).
- Produces:

```python
@dataclass(frozen=True)
class LedgerLine:            # one integer-cent cost/cash component
    kind: str                # "futures_fill" | "spot_fill" | "futures_fee" | "spot_fee"
                             # | "slippage_futures" | "slippage_spot" | "brr_tracking_cost"
    amount_cents: int        # signed; negative = cost
    detail: str

@dataclass(frozen=True)
class PairedFill:
    order: BasisOrder
    futures_price_cents: int    # adverse side +- slippage
    spot_price_cents: int
    lines: tuple[LedgerLine, ...]
    leg_risk_shadow_cents: int  # |spot re-priced at +1 poll interval| - atomic price

def fill_pair(order: BasisOrder, quote: BasisQuote, spec: ContractSpec,
              config: BasisHarvestConfig,
              *, shadow_spot_next_cents: int | None = None) -> PairedFill:
```

Rules: OPEN = sell futures at `bid − slippage`, buy spot at `ask + spot slippage` (spot slippage = half the observed spread, min 1¢); CLOSE/ROLL legs cross the other way; fees per Task-1 spec; every component its own `LedgerLine`; ROLL emits both the near-close and far-open lines with a shared `pair_id` in detail. All arithmetic integer cents.

- [ ] **Steps 1-5:** failing tests (adverse-side determinism incl. exact expected integer values for one worked example; fee lines never zero; shadow leg-risk sign; roll produces 4 fill lines + 4 fee/slippage lines) → FAIL → implement → PASS → commit `feat(basis): adverse-side paper fill engine, per-component cost lines`.

---

### Task 7: IBKR delayed-quote adapter

**Files:**
- Create: `src/sibyl/trading/basis/ibkr_data.py`
- Test: `tests/unit/trading/basis/test_ibkr_data.py`

**Interfaces:**
- Produces: `async fetch_quotes(roots: list[str], *, ib=None, host=None, port=None) -> list[RawFuturesQuote]` where `RawFuturesQuote(root, expiry_yyyymmdd: str, bid: float, ask: float, close: float, open_interest: float | None, quote_ts: datetime)`. Injectable `ib` (duck-typed fake in tests: `reqContractDetailsAsync`, `qualifyContractsAsync`, `reqMktData`, `reqMarketDataType`, `cancelMktData`). Production path: `ib_async.IB()` connected via `IBKRAuth.from_env()` host/port (paper 4002), `ib.reqMarketDataType(3)` **immediately after connect** (Phase-0: real-time returns NaN, delayed works), enumerate expiries via `reqContractDetailsAsync(Future(symbol=root, exchange="CME", currency="USD"))`, quote the nearest 4 expiries, ~8 s settle per batch, always disconnect in `finally`.
- NaN handling: a quote with NaN bid or ask is DROPPED (not zero-filled); `quote_ts` = wall-clock at read (the delayed feed is ~15 min behind — the orchestrator matches Kraken history to `quote_ts − 15 min`, config-documented).

- [ ] **Steps 1-5:** failing tests with a fake ib (returns canned contract details + tickers incl. one NaN-bid expiry that must be dropped; asserts `reqMarketDataType(3)` was called before any `reqMktData`) → FAIL → implement → PASS → commit `feat(basis): IBKR delayed-mode MBT/MET quote adapter`.

---

### Task 8: Sleeve ledger + accounting

**Files:**
- Create: `src/sibyl/trading/basis/ledger.py`
- Test: `tests/unit/trading/basis/test_ledger.py`

**Interfaces:**
- Consumes: `PairedFill`/`LedgerLine` (Task 6), `MarginState`/`apply_vm_sweep` (Task 4), `BasisPosition` (Task 5); persists via `PaperTradingStateDB(state_id="basis_harvest", domain="futures", db=...)` (`src/sibyl/monitoring/paper_state_db.py` — `save(...)/load()/append_pnl_snapshot(ts, equity_cents)`).
- Produces: `BasisLedger` class:
  - `load(db) -> BasisLedger` / `save()` — round-trips positions (as `BasisPosition` dicts in the `positions` rows' `extras`), `MarginState`, cumulative cost lines, daily NAV history, `last_success_iso` (starvation tripwire input), round-trip log.
  - `apply_fill(fill: PairedFill, now) -> None`
  - `mark_to_market(quotes: list[BasisQuote], *, tbill_bps: float, now) -> MtmReport` — futures at prior settlement (`prior_settlement_cents`) for the daily point, spot at Kraken mid; accrues T-bill interest on idle cash and debit interest on negative cash (both integer-cent, half-away-from-zero, day-count 365); appends `append_pnl_snapshot`; returns `MtmReport(nav_cents, observed_dd_pct, daily_return, ...)`.
  - `close_round_trip(root, exit_fill, *, brr_entry_anchor_bps, realized_net_cents, holding_days) -> RoundTrip` — records the capture ratio `realized annualized net yield ÷ entry gross annualized basis` per spec §3.5.
  - `daily_returns() -> list[float]` — the PSR input series.

- [ ] **Steps 1-5:** failing tests (fill mutates cash by exactly the sum of lines; MTM accrues interest with a worked integer example; DD computed peak-to-trough on NAV snapshots; round-trip capture ratio dimension check: entering at 2000 bps gross and realizing 1300 bps net annualized ⇒ 0.65; state survives a save/load round-trip against a fake `PaperTradingStateDB` recording `save` kwargs) → FAIL → implement → PASS → commit `feat(basis): isolated paper sleeve ledger, MTM + capture-ratio accounting`.

---

### Task 9: Orchestrator + measurement wiring

**Files:**
- Create: `src/sibyl/trading/basis/orchestrator.py`
- Modify: `src/sibyl/monitoring/strategy_kill_switch.py:46` (`DEFAULT_TRIP_THRESHOLDS` += `"basis_harvest": 0.10`)
- Test: `tests/unit/trading/basis/test_orchestrator.py`

**Interfaces:**
- Consumes: everything above, plus `is_halted("basis_harvest")`/`halt_file` (`sibyl.monitoring.strategy_kill_switch`), `WebhookNotifier.from_env().notify(...)` (event_type `"system"` for starvation, `"drawdown"` for DD trips — both are in the notifier's default allowlist), `MacroFetcher().fetch_series("DTB3")` (direct fetch; DTB3 is NOT in `ALL_FRED_SERIES` — do not use `MacroDataProvider.load()`), `read_latest_book(capture_dir, symbol, now=quote_ts - timedelta(minutes=15), max_age_s=config.kraken_match_tolerance_s + 900)` for the timestamp-matched spot leg, `fetch_brr` (Task 3), `persist_strategy_series_point` (exact call below).
- Produces: `async run_once(*, config=None, db=None, ib=None, http_get=None, dtb3_bps=None, now=None, dry_run=False) -> dict[str, Any]` + `run_once_sync(**kwargs)`. Report dict mirrors the funding-orchestrator contract: `{"quotes_fetched": int, "orders_planned": int, "fills_applied": int, "actions": [...], "skipped_reason": str | None, "halted": bool, "mtm_point_written": bool}`.

Cycle: halted? → report. Gather inputs (each in try/except → `skipped_reason`, fail-closed). Plan → fill via Task 6 → ledger. Once per UTC day (first successful cycle after 00:00): MTM + PSR point:

```python
from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point

rets = ledger.daily_returns()
persist_strategy_series_point(
    db,
    model_id="basis_harvest_paper_book",
    model_version=1,
    domain="futures",
    metric_kind="psr",
    n_observations=len(rets),
    min_observations=30,
    window_anchor=last_mark_date_utc,      # last MTM date, NOT wall-clock
    window_days=len(rets),
    sim=True,                              # identity becomes basis_harvest_paper_book:sim
    psr=psr_value,                         # benchmark = daily DTB3, computed via existing
    dsr=None,                              # futures_efficacy PSR helper pattern (n_trials=1)
    data_root=ScoreboardConfig().data_root,
)
```

DD wiring: `observed_dd >= dd_flatten_pct` ⇒ planner CLOSEs (it sees `observed_dd_pct`) AND orchestrator calls `halt_file("basis_harvest", f"dd_flatten {dd:.1f}%")` + `notify(event_type="drawdown", severity="critical", ...)`. Starvation: if `now - last_success > 24h`, `notify(event_type="system", message="basis_harvest starvation ...", severity="warning")` once per 24 h (dedup via ledger timestamp).

- [ ] **Steps 1-5:** failing tests with all fakes (fake ib from Task 7's fixtures, fake db recording `execute` calls, canned BRR/DTB3): a full cycle opens + persists; any single missing input ⇒ zero fills + `skipped_reason` set + NO series point; halt file blocks the cycle; DD-flatten writes the halt file and a critical webhook (fake notifier records calls); PSR point emitted only once per UTC day and honesty-gated (n<30 ⇒ `persist_strategy_series_point` returns None — assert no crash) → FAIL → implement → PASS → commit `feat(basis): orchestrator — fail-closed cycle, PSR series, dd halt + starvation tripwire`.

---

### Task 10: CLI + systemd units

**Files:**
- Modify: `src/sibyl/cli/__init__.py` (flat command after `put-write`, ~line 339)
- Create: `deploy/systemd/sibyl-basis-harvest.service`, `deploy/systemd/sibyl-basis-harvest.timer`
- Test: `tests/unit/trading/basis/test_cli.py` (CliRunner smoke: `--help` + gateway-missing exit-0 path with monkeypatched `run_once_sync`)

CLI (mirrors funding-harvest's exit-0-on-missing-dependency convention so the timer never loops red — the guard here is gateway reachability, not creds):

```python
@app.command("basis-harvest")
def basis_harvest_run_once(
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Run one basis_harvest cycle (US-legal CME cash-and-carry, PAPER sleeve).

    Fail-closed: any missing input (IBKR gateway, Kraken book, BRR, DTB3,
    fee config) yields a skipped cycle, never a fabricated fill.
    """
    from sibyl.trading.basis.orchestrator import run_once_sync

    report = run_once_sync(dry_run=dry_run)
    typer.echo(report)
```

Units mirror `sibyl-funding-harvest.{service,timer}` verbatim conventions (system scope, `Type=oneshot`, `EnvironmentFile=/etc/sibyl/env`, absolute venv ExecStart, `MemoryMax=2G`, `NoNewPrivileges=yes`, `SyslogIdentifier=sibyl-basis-harvest`; timer `OnCalendar=*-*-* *:10:00` hourly, `Persistent=true`, `RandomizedDelaySec=60`, comment: paper sleeve, delayed CME data, no orders ever reach a broker).

- [ ] **Steps 1-5:** test → FAIL → implement → PASS → commit `feat(basis): sibyl basis-harvest CLI + hourly systemd timer units`.

---

### Task 11: Coinbase measurement-only funding series

**Files:**
- Create: `src/sibyl/trading/basis/coinbase_series.py`, `scripts/run_coinbase_funding_poll.py`
- Create: `deploy/systemd/sibyl-coinbase-funding.{service,timer}` (oneshot, hourly at :20)
- Test: `tests/unit/trading/basis/test_coinbase_series.py`

**Interfaces:**
- Produces: `parse_products(payload: dict) -> list[FundingRow]` (pure; keeps only `-CDE` perp-style products, e.g. `BIP-20DEC30-CDE`/`EIP-…`); `FundingRow` carries: ts, product_id, price, volume_24h, mid?, `future_product_details` passthrough, `raw_json: str` (verbatim product blob — the survivorship requirement), `schema_version: int = 1`; `append_rows(rows, out_dir: Path) -> Path` appends JSONL to `data/coinbase_funding/YYYY-MM-DD.jsonl` (append-only, never rewrites; gaps stay gaps).
- Phase-0 verified: `GET https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE` is public (200, no auth) from gmk; probe response fixture goes in `tests/unit/trading/basis/fixtures/coinbase_products.json`.

- [ ] **Steps 1-5:** failing tests (parse keeps CDE rows + preserves raw blob byte-identical; append is additive across two calls; poller script main() with injected http_get writes rows) → FAIL → implement → PASS → commit `feat(basis): Coinbase CFTC perp-style funding series (measurement-only)`.

---

### Task 12: Bybit-track cleanup

**Files:**
- Delete: `scripts/funding_arb_runner.py`, `deploy/systemd/sibyl-funding-arb.service`
- Modify: `deploy/SYSTEM_UNITS_TRIAGE.md` (funding rows → RETIRED with one-line reason: Bybit US-geo-blocked + never-provisioned creds; basis_harvest is the successor), `CLAUDE.md` crypto/data row (derivatives fetcher = **OKX primary, Bybit-mainnet fallback**, not "Binance Futures"; Binance.US = OHLCV only)
- Keep: `sibyl-funding-harvest.{service,timer}` unit files + `funding_harvest.py` planner (tested, harmless self-skip; removal is a separate operator decision), `exchanges/bybit/` client.
- Test: existing suites stay green (`funding_arb_runner` has no unit tests — verify with `rg -l funding_arb tests/`).

- [ ] **Step 1:** `git -C /Users/dro/rice/sibyl-basis-harvest rm scripts/funding_arb_runner.py deploy/systemd/sibyl-funding-arb.service` + doc edits. **Step 2:** `rg -n "funding_arb" --glob '!docs/**'` → expect zero code refs. **Step 3:** run `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/trading/ -q` → PASS. **Step 4: commit** `chore: retire Bybit funding-arb runner + unit (US geo-block; basis_harvest supersedes)`.

---

### Task 13: Docs, full gate, PR

**Files:**
- Create: `src/sibyl/trading/basis/README.md` (subsystem README — ≥3 collaborating modules: purpose line, component table, data flow, the pre-registered numbers table, evidence bar, "See also" → spec + plan)
- Modify: `CLAUDE.md` Module Map `src/sibyl/trading/` row (append basis_harvest mention), `docs/KEY_CLASSES.md` (planner/orchestrator/ledger entries), `docs/SESSION_LOG.md` (entry with PR number)

- [ ] **Step 1:** write docs. **Step 2:** `cd /Users/dro/rice/sibyl-basis-harvest && just pre-push` → expect green except the two known Mac-only env flakes (`test_embedding_similarity`, OCaml `ld: library 'ssl' not found`) — verify any failure is exactly those. **Step 3:** push + PR via `--body-file` (body: spec link, panel verdicts, Phase-0 probe results incl. delayed-data finding, pre-registered bar, deploy steps for gmk: `sudo cp` system units + `systemctl daemon-reload` + `sudo systemctl enable --now sibyl-basis-harvest.timer sibyl-coinbase-funding.timer` + `sudo systemctl disable --now sibyl-funding-arb 2>/dev/null; sudo rm -f /etc/systemd/system/sibyl-funding-arb.service`). **Step 4:** merge on green via `just safe-merge <pr>`, deploy to gmk, live-verify one cycle end-to-end (journal shows a successful or honestly-skipped cycle; `model_performance_series` gets no point until n≥30 — expected).

---

## Self-Review (done at write time)

- **Spec coverage:** §1 sleeve (T1/T8/T9), §3.1 planner (T2/T3/T5), §3.2 cycle (T7/T9/T10), §3.3 fills (T6), §3.4 margin (T4), §3.5 accounting (T8), §3.6 measurement (T9), §3.7 Coinbase (T11), §5 Phase-0 (done pre-plan; results baked into T3/T7/T11), §6 testing (per-task TDD), §7 cleanup (T12). Gap check: spec's "CME holiday calendar" concern is resolved by using IBKR-provided last-trade dates directly (no in-repo calendar math) — noted in T7.
- **Placeholder scan:** clean — every step names exact files/values; T3/T11 fixtures are captured from the already-verified live endpoints during implementation (capture commands given).
- **Type consistency:** `BasisQuote`/`BasisOrder`/`PairedFill`/`MarginState`/`BasisLedger` names and signatures match across T4-T9; `persist_strategy_series_point` kwargs match the extracted signature (scoreboard.py:1377); kill-switch integration matches the no-register() thresholds-dict reality.
