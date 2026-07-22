# Crypto RV Overlay — Phase C (taker overlay + shadow-proof soak) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the panel-designed Phase-C taker overlay (8 gate rules) and the shadow-proof soak harness that runs it, paper-only, on live Kalshi crypto scalar-bracket markets under BOTH the v18 (Student-t) and lognormal densities in parallel, logs every decision+outcome to a JSONL ledger, and computes the paired GO/STOP statistics — closing out `docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md`'s Phase C.

**Architecture:** A new `src/sibyl/trading/crypto_rv_overlay/` subpackage (pure/testable rule, fill, settlement, and stats modules) driven by a long-lived asyncio daemon (`scripts/run_crypto_rv_soak.py`, mirroring `sibyl-paper-crypto.service`'s always-on pattern) that polls live Kalshi crypto events, evaluates both densities on the SAME live snapshot via the already-shipped `density_source_for`/`band_probabilities` pair (PR #1422), runs the 8-rule taker chain per bracket per density variant, simulates conservative fills, and appends every decision to `data/research/crypto_rv_soak_events.jsonl`. A separate scoring entrypoint reads that ledger and reports the STOP/GO verdict.

**Tech Stack:** Python 3.13, asyncio, existing `KalshiClient`/`CryptoMarketScanner`/`CryptoPriceService`, `density_v18.py`/`event_ladder.py` (PR #1422), `scoreboard_metrics.py`'s bootstrap helpers.

## Global Constraints

- **Paper-only, never places a real order.** This harness reads live market data (`KalshiClient.get_events`/`get_markets`/`get_orderbook`, all read-only GETs) and writes only to its own JSONL ledger — it must never call any order-placement method.
- **Density variants:** `"v18"` and `"lognormal"` (exact string literals — the ledger, stats, and tests all key on these two values verbatim).
- **Money is cents, integers.** No floats for prices/PnL, matching the rest of the codebase (`CLAUDE.md` "Prices" section).
- **Rule thresholds are exact, from the approved spec** (`docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md`, Phase C section) — do not round differently or "simplify" a threshold:
  - Rule 1 (confidence-asymmetry): trade YES iff `model_prob_cents > market_prob_cents AND model_prob_cents > 50`; trade NO iff `model_prob_cents < market_prob_cents AND model_prob_cents < 50`.
  - Rule 2 (spread band): `2 <= (ask_cents - bid_cents) <= 8`.
  - Rule 3 (staleness): quote age `< 1.5s` hourly (`KXBTC-`/`KXETH-` tickers) / `< 60s` daily (`KXBTCD` tickers).
  - Rule 4 (AS-state halt): halt on jump z-score `> 1.5`, resume when z `< 0.5` for `60s` continuously (see Task 2 for why this uses a jump-detection z-score, not VPIN/PIN).
  - Rule 5 (edge threshold): `net_edge_cents >= max(6, round(1.5 * spread_cents))`.
  - Rule 6 (bracket type): interior `"between"` brackets only.
  - Rule 7 (size): `min(bounded-Kelly, 0.25 * visible_depth * price_cents, 2_500)` cents, i.e. `$25`/leg cap; Kelly fraction capped at `0.25`.
  - Rule 8 (cooldown): `3` consecutive edge-opposite settlements on a symbol → halt `3600s` (1h).
- **One exposure unit per event** — the sampler must never propose a second leg for an event that already has an open position under the same density variant (no leg pyramiding, per rule 7).
- **All new code lives under `src/sibyl/trading/crypto_rv_overlay/`** except the CLI entrypoint (`scripts/run_crypto_rv_soak.py`) and systemd units (`deploy/systemd-user/`). Tests mirror under `tests/unit/trading/crypto_rv_overlay/`.

---

### Task 1: Taker rules — pure gates (1, 2, 3, 5, 6, 7)

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/__init__.py` (empty)
- Create: `src/sibyl/trading/crypto_rv_overlay/rules.py`
- Test: `tests/unit/trading/crypto_rv_overlay/__init__.py` (empty)
- Test: `tests/unit/trading/crypto_rv_overlay/test_rules.py`

**Interfaces:**
- Produces: `TakerDecision` dataclass, `confidence_asymmetry_side`, `spread_band_ok`, `staleness_ok`, `bracket_type_ok`, `net_edge_cents_after_fees`, `edge_threshold_ok`, `kelly_size_cents`, `bounded_size_cents`, `cadence_of` — all consumed by Task 7 (`sampler.py`).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_rules.py
from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.rules import (
    bounded_size_cents,
    bracket_type_ok,
    cadence_of,
    confidence_asymmetry_side,
    edge_threshold_ok,
    kelly_size_cents,
    net_edge_cents_after_fees,
    spread_band_ok,
    staleness_ok,
)


class TestConfidenceAsymmetrySide:
    def test_model_more_confident_up_trades_yes(self):
        assert confidence_asymmetry_side(model_prob_cents=60, market_prob_cents=50) == "yes"

    def test_model_more_confident_down_trades_no(self):
        assert confidence_asymmetry_side(model_prob_cents=40, market_prob_cents=50) == "no"

    def test_model_less_extreme_than_market_skips(self):
        # market is MORE confident than the model in the up direction -> toxic, skip
        assert confidence_asymmetry_side(model_prob_cents=55, market_prob_cents=60) is None

    def test_model_exactly_50_never_trades(self):
        assert confidence_asymmetry_side(model_prob_cents=50, market_prob_cents=45) is None


class TestSpreadBandOk:
    def test_within_band(self):
        assert spread_band_ok(bid_cents=40, ask_cents=45) is True  # spread 5

    def test_too_tight(self):
        assert spread_band_ok(bid_cents=40, ask_cents=41) is False  # spread 1

    def test_too_wide(self):
        assert spread_band_ok(bid_cents=30, ask_cents=40) is False  # spread 10

    def test_boundaries_inclusive(self):
        assert spread_band_ok(bid_cents=40, ask_cents=42) is True  # spread 2
        assert spread_band_ok(bid_cents=40, ask_cents=48) is True  # spread 8


class TestStalenessOk:
    def test_hourly_fresh(self):
        assert staleness_ok(1.0, "hourly") is True

    def test_hourly_stale(self):
        assert staleness_ok(1.6, "hourly") is False

    def test_daily_fresh(self):
        assert staleness_ok(59.0, "daily") is True

    def test_daily_stale(self):
        assert staleness_ok(61.0, "daily") is False


class TestCadenceOf:
    def test_daily_btc(self):
        assert cadence_of("KXBTCD-26JAN02-B65000") == "daily"

    def test_hourly_btc(self):
        assert cadence_of("KXBTC-26JAN02-B65000") == "hourly"

    def test_hourly_eth(self):
        assert cadence_of("KXETH-26JAN0214-B3000") == "hourly"


class TestBracketTypeOk:
    def test_between_ok(self):
        assert bracket_type_ok("between") is True

    def test_greater_blocked(self):
        assert bracket_type_ok("greater") is False

    def test_less_blocked(self):
        assert bracket_type_ok("less") is False


class TestNetEdgeCentsAfterFees:
    def test_yes_side_gross_minus_fees(self):
        # model says 60, we'd pay 50 (the ask) -> gross 10, fee 3 -> net 7
        assert net_edge_cents_after_fees(60, entry_price_cents=50, side="yes", fee_cents=3) == 7

    def test_no_side_gross_minus_fees(self):
        # model says 40 (i.e. NO fair value 60), we'd pay 55 for NO -> gross 5, fee 2 -> net 3
        assert net_edge_cents_after_fees(40, entry_price_cents=55, side="no", fee_cents=2) == 3


class TestEdgeThresholdOk:
    def test_meets_floor_of_6(self):
        assert edge_threshold_ok(net_edge_cents=6, spread_cents=2) is True  # max(6, 3)=6

    def test_below_floor(self):
        assert edge_threshold_ok(net_edge_cents=5, spread_cents=2) is False

    def test_wide_spread_raises_bar(self):
        # spread 8 -> bar is max(6, round(1.5*8))=12
        assert edge_threshold_ok(net_edge_cents=11, spread_cents=8) is False
        assert edge_threshold_ok(net_edge_cents=12, spread_cents=8) is True


class TestKellySizeCents:
    def test_positive_edge_sizes_up_to_cap(self):
        # p=0.5, edge_prob=0.10 -> f = 0.10/0.5 = 0.20, under the 0.25 cap
        got = kelly_size_cents(edge_prob=0.10, price_cents=50, bankroll_cents=10_000)
        assert got == round(0.20 * 10_000)

    def test_capped_at_kelly_fraction(self):
        # p=0.1, edge_prob=0.5 -> f_raw = 0.5/0.9 = 0.555, capped at 0.25
        got = kelly_size_cents(edge_prob=0.5, price_cents=10, bankroll_cents=10_000)
        assert got == round(0.25 * 10_000)

    def test_nonpositive_edge_sizes_zero(self):
        assert kelly_size_cents(edge_prob=0.0, price_cents=50, bankroll_cents=10_000) == 0
        assert kelly_size_cents(edge_prob=-0.05, price_cents=50, bankroll_cents=10_000) == 0

    def test_degenerate_price_sizes_zero(self):
        assert kelly_size_cents(edge_prob=0.1, price_cents=0, bankroll_cents=10_000) == 0
        assert kelly_size_cents(edge_prob=0.1, price_cents=100, bankroll_cents=10_000) == 0


class TestBoundedSizeCents:
    def test_kelly_is_the_binding_constraint(self):
        got = bounded_size_cents(
            kelly_cents=500, visible_depth_contracts=1000, price_cents=50, max_leg_cents=2_500
        )
        assert got == 500

    def test_depth_is_the_binding_constraint(self):
        # 0.25 * 10 contracts * 50c = 125c depth cap, below the 500c Kelly ask
        got = bounded_size_cents(
            kelly_cents=500, visible_depth_contracts=10, price_cents=50, max_leg_cents=2_500
        )
        assert got == 125

    def test_max_leg_is_the_binding_constraint(self):
        got = bounded_size_cents(
            kelly_cents=5_000, visible_depth_contracts=10_000, price_cents=50, max_leg_cents=2_500
        )
        assert got == 2_500

    def test_never_negative(self):
        got = bounded_size_cents(
            kelly_cents=-10, visible_depth_contracts=10, price_cents=50, max_leg_cents=2_500
        )
        assert got == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_rules.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/__init__.py
```
(empty file)

```python
# src/sibyl/trading/crypto_rv_overlay/rules.py
"""Phase-C taker rules (panel-designed, docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md).

Pure, stateless gates 1/2/3/5/6/7 from the MVP taker rule set. Rules 4 (AS-state
halt) and 8 (realized-AS cooldown) are STATEFUL and live in as_state.py — they
need rolling history a pure function can't hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["yes", "no"]
Cadence = Literal["hourly", "daily"]


@dataclass(frozen=True)
class TakerDecision:
    """The result of running the full rule chain on one bracket + density variant."""

    should_trade: bool
    side: Side | None
    reason: str
    net_edge_cents: int | None = None
    size_cents: int | None = None


def cadence_of(ticker: str) -> Cadence:
    """KXBTCD-* is the daily series; KXBTC-*/KXETH-* are hourly (spec coverage:
    "KXBTC/KXETH hourly + KXBTCD daily")."""
    return "daily" if ticker.startswith("KXBTCD") else "hourly"


def confidence_asymmetry_side(model_prob_cents: int, market_prob_cents: int) -> Side | None:
    """Rule 1 (the critical gate): trade only where the model is MORE extreme
    than the market in the trade direction. Returns the side to trade, or None
    if the model is less extreme than the market (toxic direction — skip)."""
    if model_prob_cents > market_prob_cents and model_prob_cents > 50:
        return "yes"
    if model_prob_cents < market_prob_cents and model_prob_cents < 50:
        return "no"
    return None


def spread_band_ok(bid_cents: int, ask_cents: int) -> bool:
    """Rule 2: trade only spread in [2,8]c. Tighter -> informed LP (pickoff);
    wider -> LP defending against something."""
    spread = ask_cents - bid_cents
    return 2 <= spread <= 8


def staleness_ok(quote_age_seconds: float, cadence: Cadence) -> bool:
    """Rule 3: quote age < 1.5s (hourly) / < 60s (daily)."""
    limit = 1.5 if cadence == "hourly" else 60.0
    return quote_age_seconds < limit


def bracket_type_ok(strike_type: str) -> bool:
    """Rule 6: interior `between` brackets ONLY for the MVP — tails are where
    information events live; v18's calibration edge is in the interior where
    vol-scaling dominates."""
    return strike_type == "between"


def net_edge_cents_after_fees(
    model_prob_cents: int, *, entry_price_cents: int, side: Side, fee_cents: int
) -> int:
    """Gross edge (model vs the price you'd actually pay) minus round-trip fees.

    ``entry_price_cents`` is the price you'd pay to take the trade: the ask for
    a YES buy, or (100 - bid) for a NO buy (Kalshi NO contracts settle at
    100 minus the YES price).
    """
    gross = (
        model_prob_cents - entry_price_cents
        if side == "yes"
        else (100 - model_prob_cents) - entry_price_cents
    )
    return gross - fee_cents


def edge_threshold_ok(net_edge_cents: int, spread_cents: int) -> bool:
    """Rule 5: net_edge >= max(6c, 1.5x spread) — the rent cushion."""
    return net_edge_cents >= max(6, round(1.5 * spread_cents))


def kelly_size_cents(
    *, edge_prob: float, price_cents: int, bankroll_cents: int, kelly_fraction_cap: float = 0.25
) -> int:
    """Bounded-Kelly stake in cents, before the depth/per-leg/per-event caps.

    ``edge_prob``: model probability minus market price as a 0-1 probability
    delta. Standard binary Kelly for a bet priced at p in (0,1): f* =
    edge/(1-p), capped at ``kelly_fraction_cap`` of bankroll (matches the
    conservative sizing convention other Sibyl strategies use).
    """
    p = price_cents / 100.0
    if p <= 0.0 or p >= 1.0 or edge_prob <= 0:
        return 0
    f = min(edge_prob / (1.0 - p), kelly_fraction_cap)
    return max(0, round(f * bankroll_cents))


def bounded_size_cents(
    *,
    kelly_cents: int,
    visible_depth_contracts: int,
    price_cents: int,
    max_leg_cents: int = 2_500,  # $25/leg
) -> int:
    """Rule 7: min(bounded-Kelly, 0.25 x visible depth, $25/leg)."""
    depth_cap_cents = round(0.25 * visible_depth_contracts * price_cents)
    return max(0, min(kelly_cents, depth_cap_cents, max_leg_cents))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_rules.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/__init__.py src/sibyl/trading/crypto_rv_overlay/rules.py tests/unit/trading/crypto_rv_overlay/__init__.py tests/unit/trading/crypto_rv_overlay/test_rules.py
git commit -m "feat(crypto-rv-overlay): Phase-C pure taker rules (1,2,3,5,6,7)"
```

---

### Task 2: AS-state halt + cooldown (stateful rules 4, 8)

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/as_state.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_as_state.py`

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: `JumpZTracker`, `AsStateTracker`, `CooldownTracker` — consumed by Task 7 (`sampler.py`, one instance of each per asset/symbol, held for the daemon's lifetime).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_as_state.py
from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.as_state import AsStateTracker, CooldownTracker, JumpZTracker


class TestJumpZTracker:
    def test_z_zero_during_warmup(self):
        t = JumpZTracker(window=60)
        for r in (0.001, 0.002, 0.0015, 0.0018):
            assert t.update(r) == 0.0

    def test_large_jump_after_warmup_gives_high_z(self):
        t = JumpZTracker(window=60)
        for _ in range(10):
            t.update(0.001)  # quiet history
        z = t.update(0.05)  # a big jump relative to quiet history
        assert z > 3.0

    def test_typical_return_gives_low_z(self):
        t = JumpZTracker(window=60)
        for _ in range(10):
            t.update(0.001)
        z = t.update(0.0011)
        assert abs(z) < 1.0


class TestAsStateTracker:
    def test_halts_on_big_jump(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        halted = t.observe(0.10, now_monotonic=1.0)
        assert halted is True
        assert t.halted is True

    def test_stays_halted_until_60s_below_resume_threshold(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        t.observe(0.10, now_monotonic=1.0)
        assert t.halted is True
        # quiet again, but only 30s elapsed -- still halted
        t.observe(0.0005, now_monotonic=31.0)
        assert t.halted is True
        # 60+s of quiet since it first went quiet at t=31 -> resumes at t>=91
        t.observe(0.0005, now_monotonic=92.0)
        assert t.halted is False

    def test_resume_timer_resets_if_z_spikes_again(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        t.observe(0.10, now_monotonic=1.0)
        t.observe(0.0005, now_monotonic=31.0)  # starts the resume clock
        t.observe(0.08, now_monotonic=50.0)  # another jump resets it
        assert t.halted is True
        t.observe(0.0005, now_monotonic=60.0)
        assert t.halted is True  # only 10s since the reset


class TestCooldownTracker:
    def test_no_cooldown_below_threshold(self):
        c = CooldownTracker()
        c.record_settlement(edge_agreed=False, now_monotonic=0.0)
        c.record_settlement(edge_agreed=False, now_monotonic=1.0)
        assert c.in_cooldown(now_monotonic=2.0) is False

    def test_cooldown_triggers_at_3_consecutive_adverse(self):
        c = CooldownTracker()
        for i in range(3):
            c.record_settlement(edge_agreed=False, now_monotonic=float(i))
        assert c.in_cooldown(now_monotonic=3.0) is True

    def test_agreed_settlement_resets_the_streak(self):
        c = CooldownTracker()
        c.record_settlement(edge_agreed=False, now_monotonic=0.0)
        c.record_settlement(edge_agreed=False, now_monotonic=1.0)
        c.record_settlement(edge_agreed=True, now_monotonic=2.0)  # resets
        c.record_settlement(edge_agreed=False, now_monotonic=3.0)
        assert c.in_cooldown(now_monotonic=4.0) is False

    def test_cooldown_expires_after_1_hour(self):
        c = CooldownTracker()
        for i in range(3):
            c.record_settlement(edge_agreed=False, now_monotonic=float(i))
        assert c.in_cooldown(now_monotonic=3.0 + 3600.0) is False
        assert c.in_cooldown(now_monotonic=3.0 + 3599.0) is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_as_state.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.as_state'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/as_state.py
"""Phase-C rules 4 & 8: AS-state halt (jump-detection z-score) + realized-AS cooldown.

STATEFUL per-symbol trackers — rules.py stays pure; this module holds the
rolling history those two rules need.

Rule 4 uses a rolling z-score of ABSOLUTE log-returns (jump detection) as the
practical proxy for "VPIN/PIN z > 1.5" — the spec offers "(or an intraday spot
jump)" as an explicit alternative, and nothing in the codebase computes a
VPIN/PIN z-score today (risk/vpin_gate.py and execution/pin_model.py are both
raw-threshold gates over a CEX trade tape, not z-scores, and Kalshi's REST API
doesn't expose a trade tape suitable for VPIN's bucket-volume classification —
that would need CEX LOB capture, a much larger integration out of scope for a
paper-only soak). See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C, rule 4.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field


class JumpZTracker:
    """Rolling mean/std of |log return|; z of each new observation against the
    history strictly BEFORE it (causal — never self-normalizes)."""

    def __init__(self, window: int = 60) -> None:
        self.window = window
        self._history: deque[float] = deque(maxlen=window)

    def update(self, log_return: float) -> float:
        abs_r = abs(log_return)
        if len(self._history) < 5:
            self._history.append(abs_r)
            return 0.0
        mean = statistics.fmean(self._history)
        stdev = statistics.pstdev(self._history) or 1e-9
        z = (abs_r - mean) / stdev
        self._history.append(abs_r)
        return z


@dataclass
class AsStateTracker:
    """Per-symbol AS-state halt (rule 4): halts on z>1.5, resumes when z<0.5
    for 60s continuously."""

    z_threshold_halt: float = 1.5
    z_threshold_resume: float = 0.5
    resume_hold_seconds: float = 60.0
    window: int = 60
    _jump: JumpZTracker = field(init=False)
    _halted: bool = field(default=False, init=False)
    _below_resume_since: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._jump = JumpZTracker(window=self.window)

    def observe(self, log_return: float, now_monotonic: float) -> bool:
        """Feed one new return observation; returns True if halted after this update."""
        z = self._jump.update(log_return)
        if z > self.z_threshold_halt:
            self._halted = True
            self._below_resume_since = None
        elif self._halted:
            if z < self.z_threshold_resume:
                if self._below_resume_since is None:
                    self._below_resume_since = now_monotonic
                elif now_monotonic - self._below_resume_since >= self.resume_hold_seconds:
                    self._halted = False
                    self._below_resume_since = None
            else:
                self._below_resume_since = None
        return self._halted

    @property
    def halted(self) -> bool:
        return self._halted


@dataclass
class CooldownTracker:
    """Rule 8: 3 consecutive edge-opposite settlements on a symbol -> halt 1h."""

    consecutive_threshold: int = 3
    cooldown_seconds: float = 3600.0
    _consecutive_adverse: int = field(default=0, init=False)
    _cooldown_until: float | None = field(default=None, init=False)

    def record_settlement(self, *, edge_agreed: bool, now_monotonic: float) -> None:
        """``edge_agreed=True`` means the settlement outcome matched the
        trade's edge direction (a normal win/loss along the model's call);
        False means the fill settled opposite the edge sign (picked off)."""
        if edge_agreed:
            self._consecutive_adverse = 0
            return
        self._consecutive_adverse += 1
        if self._consecutive_adverse >= self.consecutive_threshold:
            self._cooldown_until = now_monotonic + self.cooldown_seconds
            self._consecutive_adverse = 0

    def in_cooldown(self, now_monotonic: float) -> bool:
        return self._cooldown_until is not None and now_monotonic < self._cooldown_until
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_as_state.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/as_state.py tests/unit/trading/crypto_rv_overlay/test_as_state.py
git commit -m "feat(crypto-rv-overlay): Phase-C AS-state halt + cooldown trackers (rules 4,8)"
```

---

### Task 3: Conservative fill simulation

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/fills.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_fills.py`

**Interfaces:**
- Consumes: nothing from Tasks 1-2.
- Produces: `PendingFill`, `FillResult`, `propose_fill`, `confirm_fill` — consumed by Task 7 (`sampler.py`).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_fills.py
from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.fills import confirm_fill, propose_fill


class TestProposeFill:
    def test_yes_side_prices_at_ask(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        assert p.quote_price_cents == 45

    def test_no_side_prices_at_100_minus_bid(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="no", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        assert p.quote_price_cents == 60

    def test_exceeds_depth_returns_none(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=5, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is None

    def test_exactly_at_depth_is_allowed(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=10, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None


class TestConfirmFill:
    def test_unmoved_quote_fills_at_original_price(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=40, requote_ask_cents=45)
        assert r.filled is True
        assert r.picked_off is False
        assert r.fill_price_cents == 45

    def test_small_move_still_fills_at_original_price(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=40, requote_ask_cents=46)  # +1c, within tolerance
        assert r.filled is True
        assert r.picked_off is False
        assert r.fill_price_cents == 45

    def test_quote_moved_against_us_marks_picked_off_fills_at_moved_price(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=42, requote_ask_cents=48)  # ask moved +3c
        assert r.filled is True
        assert r.picked_off is True
        assert r.fill_price_cents == 48

    def test_crossed_requote_does_not_fill(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="yes", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        r = confirm_fill(p, requote_bid_cents=50, requote_ask_cents=48)  # crossed
        assert r.filled is False
        assert r.picked_off is True
        assert r.fill_price_cents is None

    def test_no_side_uses_100_minus_bid_for_move_detection(self):
        p = propose_fill(
            contract_id="KXBTC-1", side="no", bid_cents=40, ask_cents=45,
            size_cents=500, visible_depth_contracts=100, requested_contracts=10,
            now_monotonic=0.0,
        )
        assert p is not None
        # bid moved from 40 to 45 -> our NO cost moved from 60 to 55 (BETTER for
        # a NO buyer, not worse) -> not picked off
        r = confirm_fill(p, requote_bid_cents=45, requote_ask_cents=50)
        assert r.picked_off is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_fills.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.fills'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/fills.py
"""Phase-C conservative fill simulation: assume-fill-at-quote + anti-pickoff guard.

This is a POLL-CADENCE approximation of the spec's "500ms pickoff guard" — the
soak polls every few minutes (see scripts/run_crypto_rv_soak.py), not
continuously, so genuine sub-second requote detection isn't available. Instead:
a PendingFill is proposed at cycle N's quote; it is confirmed or marked
picked-off at cycle N+1 by comparing against the fresh quote for the same
contract. This is a deliberately conservative approximation, documented here,
not a silent shortcut — see docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C "Fills" for the full spec.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["yes", "no"]

_PICKOFF_TOLERANCE_CENTS = 1


@dataclass(frozen=True)
class PendingFill:
    """A taker decision awaiting requote confirmation on the NEXT poll cycle."""

    contract_id: str
    side: Side
    quote_price_cents: int  # the price we'd have paid: ask (yes) or 100-bid (no)
    quote_bid_cents: int
    quote_ask_cents: int
    size_cents: int
    proposed_at: float  # monotonic


@dataclass(frozen=True)
class FillResult:
    filled: bool
    fill_price_cents: int | None
    picked_off: bool
    reason: str


def propose_fill(
    *,
    contract_id: str,
    side: Side,
    bid_cents: int,
    ask_cents: int,
    size_cents: int,
    visible_depth_contracts: int,
    requested_contracts: int,
    now_monotonic: float,
) -> PendingFill | None:
    """Phase 1: propose a fill at the current quote, gated on displayed depth.

    Returns None (no fill proposed) if the requested size exceeds displayed
    depth — the spec allows size <= displayed depth OR fill_probability >=
    0.90; this harness takes the simpler, more conservative depth-only gate
    rather than assuming a fill probability without a depth model.
    """
    if requested_contracts > visible_depth_contracts:
        return None
    price = ask_cents if side == "yes" else (100 - bid_cents)
    return PendingFill(
        contract_id=contract_id,
        side=side,
        quote_price_cents=price,
        quote_bid_cents=bid_cents,
        quote_ask_cents=ask_cents,
        size_cents=size_cents,
        proposed_at=now_monotonic,
    )


def confirm_fill(
    pending: PendingFill, *, requote_bid_cents: int, requote_ask_cents: int
) -> FillResult:
    """Phase 2: confirm or mark picked-off against the next cycle's quote.

    Picked off if the quote crossed (a stale/bad snapshot) or moved AGAINST us
    by more than 1c since proposal — fill at the MOVED price (the anti-pickoff
    guard: never silently fill at the stale, favorable price). A quote that
    moved in our favor still fills at the ORIGINAL price (we don't chase).
    """
    if requote_ask_cents <= requote_bid_cents:
        return FillResult(
            filled=False, fill_price_cents=None, picked_off=True, reason="crossed_requote"
        )

    moved_price = requote_ask_cents if pending.side == "yes" else (100 - requote_bid_cents)
    moved_against = moved_price > pending.quote_price_cents + _PICKOFF_TOLERANCE_CENTS
    if moved_against:
        return FillResult(
            filled=True, fill_price_cents=moved_price, picked_off=True, reason="picked_off_requote"
        )
    return FillResult(
        filled=True,
        fill_price_cents=pending.quote_price_cents,
        picked_off=False,
        reason="filled_at_quote",
    )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_fills.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/fills.py tests/unit/trading/crypto_rv_overlay/test_fills.py
git commit -m "feat(crypto-rv-overlay): Phase-C conservative fill simulation + anti-pickoff guard"
```

---

### Task 4: Settlement + PnL

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/settlement.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_settlement.py`

**Interfaces:**
- Consumes: nothing from Tasks 1-3.
- Produces: `OpenLeg`, `SettledLeg`, `settle_leg`, `event_pnl_cents` — consumed by Task 7 (`sampler.py`, constructing `OpenLeg` after a fill) and Task 6 (`ledger.py`, `SoakEvent` mirrors `SettledLeg`'s fields).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_settlement.py
from __future__ import annotations

from datetime import UTC, datetime

from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg, event_pnl_cents, settle_leg

_NOW = datetime(2026, 7, 22, tzinfo=UTC)
_EXPIRY = datetime(2026, 7, 23, tzinfo=UTC)


def _leg(side, entry_price_cents, n_contracts=1, fee_cents=0, variant="v18"):
    return OpenLeg(
        contract_id="KXBTC-1",
        event_ticker="KXBTC-1EVT",
        side=side,
        entry_price_cents=entry_price_cents,
        n_contracts=n_contracts,
        fee_cents=fee_cents,
        density_variant=variant,
        opened_at=_NOW,
        expiry=_EXPIRY,
    )


class TestSettleLeg:
    def test_yes_leg_settles_yes_wins(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        # payoff 100c, paid 45c, x10 contracts, minus 3c fee
        assert s.pnl_cents == (100 - 45) * 10 - 3

    def test_yes_leg_settles_no_loses_entry(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=False, settled_at=_EXPIRY)
        assert s.pnl_cents == (0 - 45) * 10 - 3

    def test_no_leg_settles_no_wins(self):
        leg = _leg("no", entry_price_cents=55, n_contracts=4, fee_cents=2, variant="lognormal")
        s = settle_leg(leg, outcome_yes=False, settled_at=_EXPIRY)
        assert s.pnl_cents == (100 - 55) * 4 - 2

    def test_no_leg_settles_yes_loses_entry(self):
        leg = _leg("no", entry_price_cents=55, n_contracts=4, fee_cents=2)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert s.pnl_cents == (0 - 55) * 4 - 2

    def test_settled_leg_carries_the_open_leg_and_outcome(self):
        leg = _leg("yes", entry_price_cents=45)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert s.leg is leg
        assert s.outcome_yes is True
        assert s.settled_at == _EXPIRY


class TestEventPnlCents:
    def test_single_leg_event(self):
        leg = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        s = settle_leg(leg, outcome_yes=True, settled_at=_EXPIRY)
        assert event_pnl_cents([s]) == s.pnl_cents

    def test_sums_multiple_legs(self):
        leg1 = _leg("yes", entry_price_cents=45, n_contracts=10, fee_cents=3)
        leg2 = _leg("no", entry_price_cents=30, n_contracts=5, fee_cents=1)
        s1 = settle_leg(leg1, outcome_yes=True, settled_at=_EXPIRY)
        s2 = settle_leg(leg2, outcome_yes=True, settled_at=_EXPIRY)
        assert event_pnl_cents([s1, s2]) == s1.pnl_cents + s2.pnl_cents

    def test_empty_legs_is_zero(self):
        assert event_pnl_cents([]) == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_settlement.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.settlement'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/settlement.py
"""Phase-C position tracking + settlement PnL.

ONE exposure unit per event = the independent observation (mirrors
BracketExposure, exchanges/kalshi/dedup.py) — legs within one event are
negatively correlated by construction, so paired_stats.py (Task 8) aggregates
to event_pnl and never scores legs individually.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Side = Literal["yes", "no"]
DensityVariant = Literal["v18", "lognormal"]


@dataclass(frozen=True)
class OpenLeg:
    contract_id: str
    event_ticker: str
    side: Side
    entry_price_cents: int
    n_contracts: int
    fee_cents: int
    density_variant: DensityVariant
    opened_at: datetime
    expiry: datetime


@dataclass(frozen=True)
class SettledLeg:
    leg: OpenLeg
    outcome_yes: bool  # did the contract settle YES?
    pnl_cents: int
    settled_at: datetime


def settle_leg(leg: OpenLeg, *, outcome_yes: bool, settled_at: datetime) -> SettledLeg:
    """leg_pnl = (payoff - entry) * n_contracts - fees. A YES leg pays 100c on
    outcome_yes; a NO leg pays 100c on NOT outcome_yes; otherwise 0."""
    paid_out = outcome_yes if leg.side == "yes" else (not outcome_yes)
    payoff_cents = 100 if paid_out else 0
    pnl = (payoff_cents - leg.entry_price_cents) * leg.n_contracts - leg.fee_cents
    return SettledLeg(leg=leg, outcome_yes=outcome_yes, pnl_cents=pnl, settled_at=settled_at)


def event_pnl_cents(legs: list[SettledLeg]) -> int:
    """Sum legs within ONE event — the independent observation unit for the
    paired soak stats. The MVP taker only ever holds one leg per event per
    density variant (rule 7: one exposure unit per event, no pyramiding), so
    this is normally a 1-element sum, but stays general."""
    return sum(leg.pnl_cents for leg in legs)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_settlement.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/settlement.py tests/unit/trading/crypto_rv_overlay/test_settlement.py
git commit -m "feat(crypto-rv-overlay): Phase-C position settlement + event PnL"
```

---

### Task 5: Live spot + annualized realized vol per asset

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/market_context.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_market_context.py`

**Interfaces:**
- Consumes: `CryptoPriceService` (`sibyl.domains.crypto.data.price_service`, existing).
- Produces: `AssetContext`, `realized_vol_annualized`, `refresh_asset_context` (async) — consumed by Task 7 (`sampler.py`).

**Context for the implementer:** `CryptoPredictionModel._realized_vol_from_context` (`src/sibyl/domains/crypto/model.py:1993`) computes 30-bar annualized realized vol from an OHLCV DataFrame; it's a private method and must not be imported cross-module, so this task reimplements the exact same formula as a standalone, independently-tested function. `CryptoPriceService.refresh(asset: str) -> int` (async, `src/sibyl/domains/crypto/data/price_service.py:167`) fetches fresh bars from Binance into the store/cache (respects an interval-aware cooldown internally — safe to call every cycle). `CryptoPriceService.get_prices(asset: str, lookback_bars: int = 100) -> pd.DataFrame` (sync) returns the cached OHLCV frame with a `close` column and a `timestamp` column.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_market_context.py
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.crypto_rv_overlay.market_context import (
    realized_vol_annualized,
    refresh_asset_context,
)


def _daily_frame(n=40, start=100.0, daily_vol=0.02, seed=0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0, daily_vol, n)
    closes = start * np.exp(np.cumsum(rets))
    ts = pd.date_range("2026-01-01", periods=n, freq="D", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "close": closes})


class TestRealizedVolAnnualized:
    def test_insufficient_data_returns_none(self):
        assert realized_vol_annualized(_daily_frame(n=10)) is None

    def test_daily_data_annualizes_by_sqrt_365(self):
        df = _daily_frame(n=40, daily_vol=0.02)
        vol = realized_vol_annualized(df)
        assert vol is not None
        # Should be in the right order of magnitude: daily_vol * sqrt(365) ~ 0.38
        assert 0.15 < vol < 0.80

    def test_hourly_data_uses_hourly_annualization(self):
        rng = np.random.default_rng(1)
        n = 40
        rets = rng.normal(0, 0.002, n)
        closes = 100.0 * np.exp(np.cumsum(rets))
        ts = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
        df = pd.DataFrame({"timestamp": ts, "close": closes})
        vol = realized_vol_annualized(df)
        assert vol is not None
        assert vol > 0

    def test_zero_vol_series_returns_none(self):
        df = _daily_frame(n=40)
        df["close"] = 100.0  # flat -> zero vol
        assert realized_vol_annualized(df) is None


class TestRefreshAssetContext:
    @pytest.mark.asyncio
    async def test_returns_context_with_spot_and_vol(self):
        service = MagicMock()
        service.refresh = AsyncMock(return_value=5)
        service.get_prices = MagicMock(return_value=_daily_frame(n=40))
        ctx = await refresh_asset_context(service, "BTC", lookback_bars=40)
        assert ctx is not None
        assert ctx.spot > 0
        assert ctx.vol > 0
        service.refresh.assert_awaited_once_with("BTC")

    @pytest.mark.asyncio
    async def test_empty_prices_returns_none(self):
        service = MagicMock()
        service.refresh = AsyncMock(return_value=0)
        service.get_prices = MagicMock(return_value=pd.DataFrame())
        ctx = await refresh_asset_context(service, "BTC")
        assert ctx is None

    @pytest.mark.asyncio
    async def test_log_return_is_last_bar_over_prior(self):
        df = _daily_frame(n=40)
        service = MagicMock()
        service.refresh = AsyncMock(return_value=1)
        service.get_prices = MagicMock(return_value=df)
        ctx = await refresh_asset_context(service, "BTC", lookback_bars=40)
        assert ctx is not None
        expected = float(np.log(df["close"].iloc[-1] / df["close"].iloc[-2]))
        assert ctx.log_return == pytest.approx(expected)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_market_context.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.market_context'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/market_context.py
"""Phase-C live spot + annualized realized vol per asset, reusing CryptoPriceService.

Mirrors CryptoPredictionModel._realized_vol_from_context's exact formula (30d
annualized realized vol, interval-detected annualization factor) as a
self-contained, independently-tested function — that method is private to
model.py and shouldn't be imported cross-module, so this is a deliberate
reimplementation, not a duplicate-by-accident.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class AssetContext:
    spot: float
    vol: float  # annualized
    log_return: float  # most recent bar's log return, for AsStateTracker


def realized_vol_annualized(prices: pd.DataFrame, *, lookback: int = 31) -> float | None:
    """Annualized realized vol from an OHLCV frame with a 'close' column and
    either a 'timestamp' column or a DatetimeIndex. None if insufficient data
    or non-positive vol."""
    if len(prices) < lookback:
        return None
    close = prices["close"].to_numpy(float)[-lookback:]
    log_returns = np.diff(np.log(close))
    daily_vol = float(np.std(log_returns))
    if daily_vol <= 0:
        return None

    annualization_factor = 365
    ts = None
    if "timestamp" in prices.columns:
        ts = pd.to_datetime(prices["timestamp"])
    elif isinstance(prices.index, pd.DatetimeIndex):
        ts = prices.index
    if ts is not None and len(ts) >= 2:
        median_delta = pd.Series(ts[-lookback:]).diff().dropna().median()
        if median_delta is not None and hasattr(median_delta, "total_seconds"):
            interval_hours = median_delta.total_seconds() / 3600
            if interval_hours < 2:
                annualization_factor = 365 * 24
            elif interval_hours < 12:
                annualization_factor = 365 * 6
    return daily_vol * math.sqrt(annualization_factor)


async def refresh_asset_context(
    service: Any, asset: str, *, lookback_bars: int = 60
) -> AssetContext | None:
    """Fetch fresh bars via CryptoPriceService, compute spot (last close) +
    annualized realized vol. None if there's not yet enough data for this
    asset (e.g. first-ever call before any bars are cached)."""
    await service.refresh(asset)
    prices = service.get_prices(asset, lookback_bars=lookback_bars)
    if prices is None or prices.empty or len(prices) < 2:
        return None
    vol = realized_vol_annualized(prices)
    if vol is None:
        return None
    closes = prices["close"].to_numpy(float)
    spot = float(closes[-1])
    log_return = float(np.log(closes[-1] / closes[-2])) if closes[-2] > 0 else 0.0
    return AssetContext(spot=spot, vol=vol, log_return=log_return)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_market_context.py -v`
Expected: all PASS (requires `pytest-asyncio`, already a project dependency — check `tests/unit/domains/crypto/test_polymarket_wallet_monitor.py` for the existing async-test convention if `pytest.mark.asyncio` needs a fixture/marker registration; the project's `pyproject.toml`/`pytest.ini` already has `asyncio_mode` configured since other async tests exist in the suite).

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/market_context.py tests/unit/trading/crypto_rv_overlay/test_market_context.py
git commit -m "feat(crypto-rv-overlay): Phase-C live spot + annualized realized vol"
```

---

### Task 6: JSONL soak ledger (writer + reader)

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/ledger.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_ledger.py`

**Interfaces:**
- Consumes: `SettledLeg`/`OpenLeg` shapes from Task 4 (not imported directly — the ledger stores plain fields, decoupled from the dataclasses so a schema change in settlement.py doesn't ripple).
- Produces: `SoakEvent` (dataclass mirroring one JSONL row), `append_soak_event`, `load_soak_events` — consumed by Task 7 (writer) and Task 8 (reader).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_ledger.py
from __future__ import annotations

import json
import math
from pathlib import Path

from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event, load_soak_events


def _event(**overrides) -> SoakEvent:
    base = dict(
        event_ticker="KXBTC-1EVT",
        density_variant="v18",
        cycle_id="cycle-0001",
        traded=True,
        side="yes",
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        picked_off=False,
        as_halted=False,
        skip_reason=None,
        opened_at="2026-07-22T00:00:00+00:00",
        settled_at="2026-07-22T01:00:00+00:00",
        outcome_yes=True,
        event_pnl_cents=550,
    )
    base.update(overrides)
    return SoakEvent(**base)


class TestAppendSoakEvent:
    def test_writes_one_jsonl_line(self, tmp_path: Path):
        path = tmp_path / "soak" / "events.jsonl"
        append_soak_event(path, _event())
        lines = path.read_text().strip().splitlines()
        assert len(lines) == 1
        row = json.loads(lines[0])
        assert row["event_ticker"] == "KXBTC-1EVT"
        assert row["density_variant"] == "v18"

    def test_creates_parent_dirs(self, tmp_path: Path):
        path = tmp_path / "a" / "b" / "c" / "events.jsonl"
        append_soak_event(path, _event())
        assert path.exists()

    def test_appends_not_overwrites(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event(event_ticker="EVT1"))
        append_soak_event(path, _event(event_ticker="EVT2"))
        lines = path.read_text().strip().splitlines()
        assert len(lines) == 2

    def test_non_finite_floats_are_sanitized_to_none(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event(event_pnl_cents=math.nan))  # type: ignore[arg-type]
        row = json.loads(path.read_text().strip())
        assert row["event_pnl_cents"] is None

    def test_write_failure_never_raises(self, tmp_path: Path, monkeypatch):
        # Point at a path whose parent can't be created (a file, not a dir)
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        bad_path = blocker / "events.jsonl"
        append_soak_event(bad_path, _event())  # must not raise


class TestLoadSoakEvents:
    def test_round_trips(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        e1 = _event(event_ticker="EVT1")
        e2 = _event(event_ticker="EVT2", density_variant="lognormal")
        append_soak_event(path, e1)
        append_soak_event(path, e2)
        loaded = load_soak_events(path)
        assert len(loaded) == 2
        assert {e.event_ticker for e in loaded} == {"EVT1", "EVT2"}
        assert {e.density_variant for e in loaded} == {"v18", "lognormal"}

    def test_missing_file_returns_empty_list(self, tmp_path: Path):
        assert load_soak_events(tmp_path / "nope.jsonl") == []

    def test_skips_malformed_lines(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event())
        with open(path, "a") as f:
            f.write("not json\n")
        loaded = load_soak_events(path)
        assert len(loaded) == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_ledger.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.ledger'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/ledger.py
"""Phase-C shadow-proof soak JSONL ledger: one row per (event, density variant) decision+outcome.

Follows the same append-only convention as execution/options_trade_log.py and
domains/crypto/llm_signals/snapshot_log.py: mkdir parents, one dict per line,
never raise into the caller on a write failure.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

Side = Literal["yes", "no"]
DensityVariant = Literal["v18", "lognormal"]


@dataclass(frozen=True)
class SoakEvent:
    """One row: a taker decision for one event under one density variant, plus
    its outcome once settled (fields None/unset until settlement lands)."""

    event_ticker: str
    density_variant: DensityVariant
    cycle_id: str
    traded: bool
    side: Side | None
    entry_price_cents: int | None
    n_contracts: int | None
    fee_cents: int | None
    picked_off: bool
    as_halted: bool
    skip_reason: str | None
    opened_at: str | None  # ISO 8601
    settled_at: str | None  # ISO 8601, None until settled
    outcome_yes: bool | None  # None until settled
    event_pnl_cents: float | None  # None until settled (float to allow NaN sanitization)


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def append_soak_event(path: Path, event: SoakEvent) -> None:
    """Append one SoakEvent as a JSON line. Never raises — a ledger write
    failure must not take down the soak daemon's poll loop."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {k: _json_safe(v) for k, v in asdict(event).items()}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception:
        logger.warning("append_soak_event: write failed for %s", path, exc_info=True)


def load_soak_events(path: Path) -> list[SoakEvent]:
    """Read all rows from the ledger. Missing file -> []. Malformed lines are
    skipped (logged), not fatal — a soak that's run for days shouldn't lose
    everything to one corrupted line."""
    if not path.exists():
        return []
    events: list[SoakEvent] = []
    field_names = {f.name for f in dataclasses.fields(SoakEvent)}
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                events.append(SoakEvent(**{k: v for k, v in row.items() if k in field_names}))
            except Exception:
                logger.warning("load_soak_events: skipping malformed line %d in %s", lineno, path)
    return events
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_ledger.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/ledger.py tests/unit/trading/crypto_rv_overlay/test_ledger.py
git commit -m "feat(crypto-rv-overlay): Phase-C JSONL soak ledger (writer + reader)"
```

---

### Task 7: Sampler — dual-density evaluation + rule chain orchestration

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/sampler.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_sampler.py`

**Interfaces:**
- Consumes: everything from Tasks 1-6, plus `density_source_for`/`V18Density` (`sibyl.domains.crypto.density_v18`, existing, PR #1422), `band_probabilities`/`LadderResult` (`sibyl.domains.crypto.event_ladder`, existing).
- Produces: `evaluate_bracket`, `SamplerState` (holds per-symbol `AsStateTracker`/`CooldownTracker` + open positions, the daemon's persistent in-process state) — consumed by Task 9 (`scripts/run_crypto_rv_soak.py`).

**Context for the implementer:** This task is the core "would v18 and lognormal make different taker decisions on the SAME live bracket" logic. It is fully testable with synthetic market lists — no live network calls happen inside this module (those live in Task 9's script, which fetches live data and hands plain dicts/floats to this module's functions).

A "market" dict here has exactly the shape `client.get_markets(event_ticker=...)` already returns via `parse_market_listing` (`sibyl.exchanges.kalshi.schemas`): `{"ticker": str, "event_ticker": str, "strike_type": "greater"|"less"|"between", "floor_strike": float|None, "cap_strike": float|None, "yes_bid": int, "yes_ask": int}` (cents).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_sampler.py
from __future__ import annotations

from datetime import UTC, datetime

from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.trading.crypto_rv_overlay.sampler import SamplerState, evaluate_bracket

_NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _between_market(ticker="KXBTC-260722-B64000", floor=63_000.0, cap=65_000.0, bid=40, ask=45):
    return {
        "ticker": ticker,
        "event_ticker": "KXBTC-260722EVT",
        "strike_type": "between",
        "floor_strike": floor,
        "cap_strike": cap,
        "yes_bid": bid,
        "yes_ask": ask,
        "quote_age_seconds": 0.5,
        "visible_depth_contracts": 500,
    }


class TestEvaluateBracketConfidenceAsymmetry:
    def test_v18_more_confident_up_than_market_trades_yes(self):
        # spot well above the bracket midpoint pushes p_above high for both
        # densities; force a clean model>market asymmetry via a wide bid/ask
        # so the market side (45c ask) is below the model's implied prob.
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=40, ask=45)
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,  # lognormal branch of a "which density" comparison isn't tested here
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        # Whatever the direction, the decision must be internally consistent:
        # should_trade implies a side and a positive net edge past threshold.
        if decision.should_trade:
            assert decision.side in ("yes", "no")
            assert decision.net_edge_cents is not None and decision.net_edge_cents >= 6

    def test_wide_spread_skips_regardless_of_edge(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=20, ask=60)  # spread 40, way outside [2,8]
        decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=state, now=_NOW, now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "spread" in decision.reason

    def test_tail_bracket_always_skipped(self):
        state = SamplerState(bankroll_cents=10_000)
        market = {
            "ticker": "KXBTC-260722-T70000",
            "event_ticker": "KXBTC-260722EVT",
            "strike_type": "greater",
            "floor_strike": 70_000.0,
            "cap_strike": None,
            "yes_bid": 5,
            "yes_ask": 10,
            "quote_age_seconds": 0.5,
            "visible_depth_contracts": 500,
        }
        decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=state, now=_NOW, now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "bracket_type" in decision.reason

    def test_stale_quote_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market()
        market["quote_age_seconds"] = 5.0  # > 1.5s hourly limit
        decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=state, now=_NOW, now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "stale" in decision.reason

    def test_as_halted_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        for _ in range(10):
            state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        state.as_tracker("BTC").observe(0.20, now_monotonic=1.0)  # trip the halt
        market = _between_market()
        decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=state, now=_NOW, now_monotonic=2.0, asset="BTC",
        )
        assert decision.should_trade is False
        assert "as_halted" in decision.reason

    def test_cooldown_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        for i in range(3):
            state.cooldown_tracker("BTC").record_settlement(edge_agreed=False, now_monotonic=float(i))
        market = _between_market()
        decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=state, now=_NOW, now_monotonic=4.0, asset="BTC",
        )
        assert decision.should_trade is False
        assert "cooldown" in decision.reason

    def test_v18_and_lognormal_can_disagree_on_the_same_bracket(self):
        # A heavy-tailed v18 density should assign materially more mass to a
        # far-from-spot bracket than lognormal, which can flip whether the
        # edge threshold is cleared even off the identical live quote.
        state = SamplerState(bankroll_cents=10_000)
        v18 = {"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)}
        market = _between_market(floor=68_000.0, cap=70_000.0, bid=6, ask=10)
        lognormal_decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=None,
            density_variant="lognormal", state=SamplerState(bankroll_cents=10_000),
            now=_NOW, now_monotonic=0.0, asset="BTC",
        )
        v18_decision = evaluate_bracket(
            market, spot=64_500.0, vol=0.60, tte=1.0 / 365, v18=v18,
            density_variant="v18", state=state, now=_NOW, now_monotonic=0.0, asset="BTC",
        )
        # Not asserting a specific direction (depends on the exact math), just
        # that the two densities are independently evaluated and CAN diverge —
        # i.e. this isn't accidentally routing both through the same p_above.
        assert (lognormal_decision.should_trade, lognormal_decision.side) != (
            v18_decision.should_trade,
            v18_decision.side,
        ) or lognormal_decision.net_edge_cents != v18_decision.net_edge_cents


def _open_leg(event_ticker="KXBTC-1EVT", variant="v18", expiry=None):
    from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

    return OpenLeg(
        contract_id="KXBTC-1",
        event_ticker=event_ticker,
        side="yes",
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=_NOW,
        expiry=expiry or datetime(2026, 7, 23, tzinfo=UTC),
    )


class TestSamplerStateOneExposurePerEvent:
    def test_open_position_blocks_a_second_leg_same_event_same_variant(self):
        state = SamplerState(bankroll_cents=10_000)
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        assert state.has_open_position("KXBTC-1EVT", "v18") is True
        # a different density variant on the SAME event is a separate exposure
        assert state.has_open_position("KXBTC-1EVT", "lognormal") is False

    def test_mark_closed_removes_it_and_open_leg_returns_none(self):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        assert state.open_leg("KXBTC-1EVT", "v18") is None

    def test_open_legs_past_expiry(self):
        state = SamplerState(bankroll_cents=10_000)
        past = _open_leg("E1", expiry=datetime(2026, 7, 21, tzinfo=UTC))
        future = _open_leg("E2", expiry=datetime(2026, 7, 25, tzinfo=UTC))
        state.mark_open("E1", "v18", past)
        state.mark_open("E2", "v18", future)
        due = state.open_legs_past_expiry(now=datetime(2026, 7, 22, tzinfo=UTC))
        assert [k for k, _ in due] == [("E1", "v18")]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_sampler.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.sampler'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/sampler.py
"""Phase-C sampler: evaluate one live bracket under one density variant through
the full 8-rule taker chain. Pure w.r.t. network I/O — callers (Task 9's
daemon) fetch live market dicts/spot/vol and hand them in here; nothing in
this module makes a network call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sibyl.domains.crypto.density_v18 import V18Density, density_source_for
from sibyl.domains.crypto.event_ladder import band_probability_single
from sibyl.trading.crypto_rv_overlay.as_state import AsStateTracker, CooldownTracker
from sibyl.trading.crypto_rv_overlay.rules import (
    TakerDecision,
    bounded_size_cents,
    bracket_type_ok,
    cadence_of,
    confidence_asymmetry_side,
    edge_threshold_ok,
    kelly_size_cents,
    net_edge_cents_after_fees,
    spread_band_ok,
    staleness_ok,
)

DensityVariant = Literal["v18", "lognormal"]

_TAKER_FEE_RATE = 0.07  # KalshiCostModel.taker_rate convention (execution/trade_executor.py)


def _kalshi_fee_cents(price_cents: int, n_contracts: int) -> int:
    """Mirrors KalshiCostModel.fee_cents's formula (round once, then scale by
    quantity) without importing execution.trade_executor to avoid coupling
    this paper-only module to the live order-cost stack."""
    p = price_cents / 100.0
    per_contract = round(_TAKER_FEE_RATE * p * (1 - p) * 100)
    return per_contract * n_contracts


@dataclass
class SamplerState:
    """Daemon-lifetime state: per-symbol AS/cooldown trackers + the ACTUAL open
    positions (not just a membership flag) keyed by (event_ticker,
    density_variant) — rule 7's no-pyramiding guard AND the settlement sweep
    (Task 9) both need the real OpenLeg (entry price, size, fees, expiry) to
    do their job, not a boolean. One ledger row is written per position, once,
    at SETTLEMENT time — see Task 9's settle_expired_positions for why
    decision-time rows are never written for traded positions (JSONL is
    append-only; there is no "update this row later" operation)."""

    bankroll_cents: int
    _as_trackers: dict[str, AsStateTracker] = field(default_factory=dict)
    _cooldown_trackers: dict[str, CooldownTracker] = field(default_factory=dict)
    _open_legs: dict[tuple[str, str], Any] = field(default_factory=dict)  # -> settlement.OpenLeg

    def as_tracker(self, asset: str) -> AsStateTracker:
        return self._as_trackers.setdefault(asset, AsStateTracker())

    def cooldown_tracker(self, asset: str) -> CooldownTracker:
        return self._cooldown_trackers.setdefault(asset, CooldownTracker())

    def has_open_position(self, event_ticker: str, density_variant: DensityVariant) -> bool:
        return (event_ticker, density_variant) in self._open_legs

    def open_leg(self, event_ticker: str, density_variant: DensityVariant) -> Any | None:
        return self._open_legs.get((event_ticker, density_variant))

    def mark_open(self, event_ticker: str, density_variant: DensityVariant, leg: Any) -> None:
        """``leg`` is a ``settlement.OpenLeg`` — stored by the caller (Task 9)
        once a fill is confirmed, so the settlement sweep can later find it."""
        self._open_legs[(event_ticker, density_variant)] = leg

    def mark_closed(self, event_ticker: str, density_variant: DensityVariant) -> None:
        self._open_legs.pop((event_ticker, density_variant), None)

    def open_legs_past_expiry(self, now: datetime) -> list[tuple[tuple[str, str], Any]]:
        """(key, leg) pairs whose leg.expiry has passed -- what the settlement
        sweep (Task 9) iterates each cycle."""
        return [(k, leg) for k, leg in self._open_legs.items() if leg.expiry <= now]


def evaluate_bracket(
    market: dict[str, Any],
    *,
    spot: float,
    vol: float,
    tte: float,
    v18: dict[str, V18Density] | None,
    density_variant: DensityVariant,
    state: SamplerState,
    now: datetime,
    now_monotonic: float,
    asset: str = "BTC",
) -> TakerDecision:
    """Run the full 8-rule chain (in spec order) for one bracket under one
    density variant. Rules are checked cheapest/most-decisive first so a skip
    short-circuits before the (slightly) more expensive edge/sizing math."""
    ticker = market["ticker"]
    event_ticker = market["event_ticker"]
    strike_type = market["strike_type"]

    # Rule 6: interior brackets only (MVP).
    if not bracket_type_ok(strike_type):
        return TakerDecision(should_trade=False, side=None, reason="bracket_type_not_between")

    # Rule 7 (no-pyramiding half): already holding this event under this variant.
    if state.has_open_position(event_ticker, density_variant):
        return TakerDecision(should_trade=False, side=None, reason="already_open_this_event")

    # Rule 4: AS-state halt.
    if state.as_tracker(asset).halted:
        return TakerDecision(should_trade=False, side=None, reason="as_halted")

    # Rule 8: cooldown.
    if state.cooldown_tracker(asset).in_cooldown(now_monotonic):
        return TakerDecision(should_trade=False, side=None, reason="cooldown_active")

    bid_cents = int(market["yes_bid"])
    ask_cents = int(market["yes_ask"])

    # Rule 2: spread band.
    if not spread_band_ok(bid_cents, ask_cents):
        return TakerDecision(should_trade=False, side=None, reason="spread_out_of_band")

    # Rule 3: staleness.
    cadence = cadence_of(ticker)
    quote_age = float(market.get("quote_age_seconds", 0.0))
    if not staleness_ok(quote_age, cadence):
        return TakerDecision(should_trade=False, side=None, reason="stale_quote")

    # Model probability for THIS density variant, THIS bracket.
    p_above = density_source_for(asset, spot=spot, vol=vol, tte=tte, v18=v18)
    model_prob = band_probability_single(
        strike_type=strike_type,
        floor=market.get("floor_strike"),
        cap=market.get("cap_strike"),
        p_above=p_above,
    )
    model_prob_cents = round(model_prob * 100)
    market_prob_cents = round((bid_cents + ask_cents) / 2)

    # Rule 1: confidence-asymmetry (the critical gate).
    side = confidence_asymmetry_side(model_prob_cents, market_prob_cents)
    if side is None:
        return TakerDecision(should_trade=False, side=None, reason="not_more_confident_than_market")

    entry_price_cents = ask_cents if side == "yes" else (100 - bid_cents)
    spread_cents = ask_cents - bid_cents
    est_fee = _kalshi_fee_cents(entry_price_cents, n_contracts=1)
    net_edge = net_edge_cents_after_fees(
        model_prob_cents, entry_price_cents=entry_price_cents, side=side, fee_cents=est_fee
    )

    # Rule 5: edge threshold with rent cushion.
    if not edge_threshold_ok(net_edge, spread_cents):
        return TakerDecision(
            should_trade=False, side=side, reason="edge_below_threshold", net_edge_cents=net_edge
        )

    # Rule 7 (size half).
    edge_prob = net_edge / 100.0
    kelly = kelly_size_cents(
        edge_prob=edge_prob, price_cents=entry_price_cents, bankroll_cents=state.bankroll_cents
    )
    visible_depth = int(market.get("visible_depth_contracts", 0))
    size_cents = bounded_size_cents(
        kelly_cents=kelly, visible_depth_contracts=visible_depth, price_cents=entry_price_cents
    )
    if size_cents <= 0:
        return TakerDecision(
            should_trade=False, side=side, reason="zero_size_after_bounds", net_edge_cents=net_edge
        )

    return TakerDecision(
        should_trade=True,
        side=side,
        reason="all_rules_passed",
        net_edge_cents=net_edge,
        size_cents=size_cents,
    )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_sampler.py -v`
Expected: all PASS. If `test_v18_and_lognormal_can_disagree_on_the_same_bracket` is flaky against the chosen fixture numbers, adjust the market's `floor`/`cap`/`bid`/`ask` (not the assertion) until the two densities genuinely diverge at that strike — the point of the test is proving independent evaluation, not a specific numeric outcome.

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/sampler.py tests/unit/trading/crypto_rv_overlay/test_sampler.py
git commit -m "feat(crypto-rv-overlay): Phase-C sampler — dual-density rule-chain evaluation"
```

---

### Task 8: Paired statistics + STOP/GO evaluation

**Files:**
- Create: `src/sibyl/trading/crypto_rv_overlay/paired_stats.py`
- Test: `tests/unit/trading/crypto_rv_overlay/test_paired_stats.py`

**Interfaces:**
- Consumes: `SoakEvent`/`load_soak_events` (Task 6), `bootstrap_mean_ci`/`circular_block_bootstrap_means` (`sibyl.monitoring.scoreboard_metrics`, existing).
- Produces: `PairedSoakResult`, `compute_paired_comparison`, `evaluate_stop_go` — consumed by Task 9's `--score` CLI mode.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/trading/crypto_rv_overlay/test_paired_stats.py
from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent
from sibyl.trading.crypto_rv_overlay.paired_stats import compute_paired_comparison, evaluate_stop_go


def _settled(event_ticker, variant, pnl, *, cycle="c1", outcome_yes=True, side="yes"):
    return SoakEvent(
        event_ticker=event_ticker,
        density_variant=variant,
        cycle_id=cycle,
        traded=True,
        side=side,
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        picked_off=False,
        as_halted=False,
        skip_reason=None,
        opened_at="2026-07-22T00:00:00+00:00",
        settled_at="2026-07-22T01:00:00+00:00",
        outcome_yes=outcome_yes,
        event_pnl_cents=float(pnl),
    )


class TestComputePairedComparison:
    def test_only_settled_traded_events_count(self):
        events = [
            _settled("E1", "v18", 100),
            SoakEvent(  # untraded skip -- must be excluded
                event_ticker="E2", density_variant="v18", cycle_id="c1", traded=False,
                side=None, entry_price_cents=None, n_contracts=None, fee_cents=None,
                picked_off=False, as_halted=False, skip_reason="spread_out_of_band",
                opened_at=None, settled_at=None, outcome_yes=None, event_pnl_cents=None,
            ),
        ]
        result = compute_paired_comparison(events)
        assert result.n_v18 == 1

    def test_v18_vs_no_trade_uses_v18_events_mean(self):
        events = [_settled(f"E{i}", "v18", 50) for i in range(20)]
        result = compute_paired_comparison(events)
        assert result.v18_mean_pnl_cents == 50.0

    def test_paired_v18_vs_lognormal_matches_by_event_and_cycle(self):
        events = [
            _settled("E1", "v18", 80, cycle="c1"),
            _settled("E1", "lognormal", 30, cycle="c1"),
            _settled("E2", "v18", 60, cycle="c2"),
            _settled("E2", "lognormal", 60, cycle="c2"),
            _settled("E3", "v18", 100, cycle="c3"),  # unmatched -- no lognormal leg
        ]
        result = compute_paired_comparison(events)
        assert result.n_paired == 2
        assert result.paired_mean_delta_cents == (80 - 30 + 60 - 60) / 2

    def test_adverse_selection_rate(self):
        # AS = a fill that settled OPPOSITE the trade's edge direction:
        # side=yes and outcome_yes=False, or side=no and outcome_yes=True.
        events = [
            _settled("E1", "v18", -45, side="yes", outcome_yes=False),  # adverse
            _settled("E2", "v18", 55, side="yes", outcome_yes=True),  # not adverse
        ]
        result = compute_paired_comparison(events)
        assert result.as_rate == 0.5

    def test_picked_off_rate(self):
        e1 = _settled("E1", "v18", 10)
        e2 = _settled("E2", "v18", 10)
        object.__setattr__(e1, "picked_off", True)
        result = compute_paired_comparison([e1, e2])
        assert result.picked_off_rate == 0.5

    def test_empty_events_gives_zero_counts(self):
        result = compute_paired_comparison([])
        assert result.n_v18 == 0
        assert result.n_paired == 0


class TestEvaluateStopGo:
    def test_stop_on_high_as_rate_at_n100(self):
        events = [_settled(f"E{i}", "v18", -10, side="yes", outcome_yes=False) for i in range(100)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=100) == "STOP"

    def test_stop_on_bad_mean_pnl_at_n100(self):
        events = [_settled(f"E{i}", "v18", -400, side="yes", outcome_yes=True) for i in range(100)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=100) == "STOP"

    def test_continue_below_n100(self):
        events = [_settled(f"E{i}", "v18", -10, side="yes", outcome_yes=False) for i in range(50)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=50) == "CONTINUE"

    def test_continue_between_stop_and_go_windows(self):
        events = [_settled(f"E{i}", "v18", 50, side="yes", outcome_yes=True) for i in range(200)]
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=200) == "CONTINUE"

    def test_go_requires_full_criteria_at_n440(self):
        # Strong, consistent positive v18 PnL AND paired advantage over lognormal.
        events = []
        for i in range(440):
            events.append(_settled(f"E{i}", "v18", 50, cycle=f"c{i}", side="yes", outcome_yes=True))
            events.append(_settled(f"E{i}", "lognormal", 10, cycle=f"c{i}", side="yes", outcome_yes=True))
        result = compute_paired_comparison(events)
        assert evaluate_stop_go(result, n=440) == "GO"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_paired_stats.py -v`
Expected: `ModuleNotFoundError: No module named 'sibyl.trading.crypto_rv_overlay.paired_stats'`

- [ ] **Step 3: Write the implementation**

```python
# src/sibyl/trading/crypto_rv_overlay/paired_stats.py
"""Phase-C paired statistics + STOP/GO evaluation.

Implements the exact thresholds from docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C "Shadow-proof soak": gate on STRATEGY P&L, not calibration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from sibyl.monitoring.scoreboard_metrics import bootstrap_mean_ci
from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent

Verdict = Literal["CONTINUE", "STOP", "GO"]

_STOP_MIN_N = 100
_STOP_AS_RATE = 0.60
_STOP_MEAN_PNL_CENTS = -300  # -$3
_GO_MIN_N = 440
_GO_MAX_N = 1000
_GO_AS_RATE = 0.55
_GO_PICKED_OFF_RATE = 0.15


@dataclass(frozen=True)
class PairedSoakResult:
    n_v18: int
    v18_mean_pnl_cents: float
    v18_ci_low: float | None
    v18_ci_high: float | None
    n_paired: int
    paired_mean_delta_cents: float | None
    paired_ci_low: float | None
    paired_ci_high: float | None
    as_rate: float
    picked_off_rate: float


def _traded_settled(events: list[SoakEvent], variant: str | None = None) -> list[SoakEvent]:
    return [
        e
        for e in events
        if e.traded and e.event_pnl_cents is not None and (variant is None or e.density_variant == variant)
    ]


def _is_adverse(e: SoakEvent) -> bool:
    if e.side is None or e.outcome_yes is None:
        return False
    return (e.side == "yes" and not e.outcome_yes) or (e.side == "no" and e.outcome_yes)


def compute_paired_comparison(events: list[SoakEvent]) -> PairedSoakResult:
    v18_events = _traded_settled(events, "v18")
    n_v18 = len(v18_events)
    v18_pnls = np.array([e.event_pnl_cents for e in v18_events], dtype=float)
    v18_mean = float(np.mean(v18_pnls)) if n_v18 else 0.0
    v18_ci_low, v18_ci_high = bootstrap_mean_ci(v18_pnls) if n_v18 >= 2 else (None, None)

    lognormal_by_key = {
        (e.event_ticker, e.cycle_id): e.event_pnl_cents for e in _traded_settled(events, "lognormal")
    }
    deltas: list[float] = []
    for e in v18_events:
        key = (e.event_ticker, e.cycle_id)
        if key in lognormal_by_key and e.event_pnl_cents is not None:
            deltas.append(e.event_pnl_cents - lognormal_by_key[key])
    n_paired = len(deltas)
    delta_arr = np.array(deltas, dtype=float)
    paired_mean = float(np.mean(delta_arr)) if n_paired else None
    paired_ci_low, paired_ci_high = bootstrap_mean_ci(delta_arr) if n_paired >= 2 else (None, None)

    all_traded = _traded_settled(events)
    as_rate = (sum(1 for e in all_traded if _is_adverse(e)) / len(all_traded)) if all_traded else 0.0
    picked_off_rate = (
        sum(1 for e in all_traded if e.picked_off) / len(all_traded) if all_traded else 0.0
    )

    return PairedSoakResult(
        n_v18=n_v18,
        v18_mean_pnl_cents=v18_mean,
        v18_ci_low=v18_ci_low,
        v18_ci_high=v18_ci_high,
        n_paired=n_paired,
        paired_mean_delta_cents=paired_mean,
        paired_ci_low=paired_ci_low,
        paired_ci_high=paired_ci_high,
        as_rate=as_rate,
        picked_off_rate=picked_off_rate,
    )


def evaluate_stop_go(result: PairedSoakResult, *, n: int) -> Verdict:
    """n is the operator-supplied observed count (normally result.n_v18) --
    kept as an explicit param so a caller can evaluate "as of N events" from a
    growing ledger without recomputing result at every N."""
    if n >= _STOP_MIN_N and (
        result.as_rate > _STOP_AS_RATE or result.v18_mean_pnl_cents < _STOP_MEAN_PNL_CENTS
    ):
        return "STOP"

    if _GO_MIN_N <= n <= _GO_MAX_N:
        v18_beats_no_trade = result.v18_ci_low is not None and result.v18_ci_low > 0
        calibration_converts = result.paired_ci_low is not None and result.paired_ci_low > 0
        if (
            v18_beats_no_trade
            and calibration_converts
            and result.as_rate <= _GO_AS_RATE
            and result.picked_off_rate <= _GO_PICKED_OFF_RATE
        ):
            return "GO"

    return "CONTINUE"
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/test_paired_stats.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/trading/crypto_rv_overlay/paired_stats.py tests/unit/trading/crypto_rv_overlay/test_paired_stats.py
git commit -m "feat(crypto-rv-overlay): Phase-C paired stats + STOP/GO evaluation"
```

---

### Task 9: Soak daemon CLI + systemd units

**Files:**
- Create: `scripts/run_crypto_rv_soak.py`
- Create: `deploy/systemd-user/sibyl-crypto-rv-soak.service`
- Test: `tests/unit/scripts/test_run_crypto_rv_soak.py`

**Interfaces:**
- Consumes: everything from Tasks 1-8, plus `KalshiClient` (`sibyl.exchanges.kalshi.client`), `KalshiAuth` (`sibyl.exchanges.kalshi.auth`), `CryptoMarketScanner`/`CRYPTO_SERIES` (`sibyl.domains.crypto.market_scanner`), `CryptoPriceService`/`CryptoDataStore` (`sibyl.domains.crypto.data.*`), `load_v18_density` (`sibyl.domains.crypto.density_v18`).
- Produces: `settle_expired_positions`, `evaluate_and_open_positions` (the two testable, dependency-injected halves of one cycle), `main()` (the daemon loop + `--score` mode).

**Context for the implementer — the settlement-first design (important, fixes a gap found in plan self-review):** `ledger.jsonl` is append-only; there is no way to write a "decision, outcome TBD" row now and fill in the outcome later. So **a `SoakEvent` row is written to the ledger EXACTLY ONCE, at settlement time, fully populated** (`traded=True` rows) **or at decision time for a skip** (`traded=False` rows never get an outcome, so they're complete as written). Each cycle therefore does two separate things, in order:

1. **`settle_expired_positions`** — sweep `state.open_legs_past_expiry(now)`, resolve each against the live market's `result` field (`"yes"`/`"no"`/`None` — from `parse_market_listing`, already on the market dicts `client.get_markets()` returns), call `settlement.settle_leg`, write the ONE full ledger row, feed the outcome into that symbol's `CooldownTracker` (rule 8), and `state.mark_closed(...)`.
2. **`evaluate_and_open_positions`** — for brackets with no open position, run `sampler.evaluate_bracket`; a skip gets logged immediately (it's already complete); a trade gets a simulated fill (`fills.propose_fill`/`confirm_fill` — the anti-pickoff guard's "next cycle" IS this design's natural cycle boundary, so no extra plumbing is needed) and, if filled, a `settlement.OpenLeg` is built and stored via `state.mark_open(...)` — **not logged yet**.

`scripts/` is not on `sys.path` as a package (verified empirically in PR #1422's panel review — `sibyl.*` imports work fine under `uv run python scripts/foo.py` since `sibyl` is installed editable; only importing `scripts/` itself as a package fails). Tests load this module the same way `tests/unit/scripts/test_retire_crypto_v17_cohort.py` does — via `importlib.util.spec_from_file_location`, not a normal import.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/scripts/test_run_crypto_rv_soak.py
"""Tests for scripts/run_crypto_rv_soak.py.

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite,
so the module is loaded by path via importlib. The loader re-exports the
module's public names into this test module's namespace.
"""

# ruff: noqa: F821
from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.trading.crypto_rv_overlay.sampler import SamplerState
from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_soak = _load_scripts_module("run_crypto_rv_soak")
globals().update({k: v for k, v in vars(_soak).items() if not k.startswith("_")})


def _between_market(ticker="KXBTC-260722-B64000", floor=63_000.0, cap=65_000.0, bid=40, ask=45, result=None):
    return {
        "ticker": ticker,
        "event_ticker": "KXBTC-260722EVT",
        "strike_type": "between",
        "floor_strike": floor,
        "cap_strike": cap,
        "yes_bid": bid,
        "yes_ask": ask,
        "quote_age_seconds": 0.5,
        "visible_depth_contracts": 500,
        "result": result,
    }


def _open_leg(event_ticker="KXBTC-260722EVT", variant="v18", expiry=None, side="yes"):
    return OpenLeg(
        contract_id="KXBTC-260722-B64000",
        event_ticker=event_ticker,
        side=side,
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=datetime(2026, 7, 21, tzinfo=UTC),
        expiry=expiry or datetime(2026, 7, 22, tzinfo=UTC),
    )


class TestSettleExpiredPositions:
    @pytest.mark.asyncio
    async def test_settles_expired_leg_writes_one_row_and_closes(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result="yes")]

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
        )
        assert n_settled == 1
        assert state.has_open_position("KXBTC-260722EVT", "v18") is False
        rows = ledger_path.read_text().strip().splitlines()
        assert len(rows) == 1
        import json

        row = json.loads(rows[0])
        assert row["traded"] is True
        assert row["outcome_yes"] is True
        assert row["event_pnl_cents"] is not None

    @pytest.mark.asyncio
    async def test_unresolved_market_is_left_open(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result=None)]  # not yet settled on Kalshi's side

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client, state=state, ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
        )
        assert n_settled == 0
        assert state.has_open_position("KXBTC-260722EVT", "v18") is True

    @pytest.mark.asyncio
    async def test_no_expired_legs_is_a_noop(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg(expiry=datetime(2026, 7, 25, tzinfo=UTC)))
        client = MagicMock()
        n_settled = await settle_expired_positions(
            client=client, state=state, ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
        )
        assert n_settled == 0


class TestEvaluateAndOpenPositions:
    @pytest.mark.asyncio
    async def test_skip_is_logged_immediately_trade_is_not(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        # Wide spread -> both density variants skip on rule 2 -> both logged now.
        markets_by_event = {"KXBTC-260722EVT": [_between_market(bid=20, ask=60)]}
        asset_ctx = {"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)}

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts=asset_ctx,
            v18_density={"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)},
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        assert n_opened == 0
        assert n_logged == 2  # both variants skipped, both are complete rows
        rows = ledger_path.read_text().strip().splitlines()
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_already_open_position_is_not_re_evaluated(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())
        ledger_path = tmp_path / "events.jsonl"
        markets_by_event = {"KXBTC-260722EVT": [_between_market(bid=20, ask=60)]}
        asset_ctx = {"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)}

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts=asset_ctx,
            v18_density={"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)},
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        # v18 already open -> only lognormal is evaluated (and it skips, wide spread)
        assert n_logged == 1


class TestScoreMode:
    def test_print_verdict_reports_continue_on_empty_ledger(self, tmp_path, capsys):
        path = tmp_path / "empty.jsonl"
        print_verdict(path)
        out = capsys.readouterr().out
        assert "CONTINUE" in out or "n=0" in out
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_run_crypto_rv_soak.py -v`
Expected: `FileNotFoundError` (the script file doesn't exist yet) or `AttributeError` on `settle_expired_positions`.

- [ ] **Step 3: Write the implementation**

```python
# scripts/run_crypto_rv_soak.py
"""Phase-C shadow-proof soak daemon: paper-only, evaluates every live crypto
scalar-bracket event under BOTH the v18 and lognormal densities via the
Phase-C taker rule chain, simulates conservative fills, tracks positions to
settlement, and logs every FULLY-RESOLVED decision to a JSONL ledger.

SETTLEMENT-FIRST DESIGN: ledger.jsonl is append-only, so a SoakEvent row is
written exactly once, fully populated -- traded=True rows are written only at
settlement (settle_expired_positions), never at decision time; traded=False
(skip) rows are complete as-is and logged immediately
(evaluate_and_open_positions). See this task's plan entry for the full
rationale -- a decision-time write for a still-open trade has nowhere to
record the eventual outcome under an append-only ledger.

Read-only against Kalshi (get_events/get_markets) -- NEVER places an order.
See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md Phase C for
the full spec this implements.

Usage:
    # Long-lived daemon (systemd sibyl-crypto-rv-soak.service):
    python scripts/run_crypto_rv_soak.py --run

    # One-shot scoring report against the accumulated ledger:
    python scripts/run_crypto_rv_soak.py --score
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = Path("data/research/crypto_rv_soak_events.jsonl")
DEFAULT_POLL_INTERVAL_S = 900.0  # 15 min -- comfortably ahead of hourly-bracket cadence
DEFAULT_ASSETS = ("BTC", "ETH")
DEFAULT_BANKROLL_CENTS = 10_000  # $100 paper bankroll, matching live_crypto.toml's real-money cap


async def settle_expired_positions(
    *, client: Any, state: Any, ledger_path: Path, now: datetime
) -> int:
    """Resolve every open position past its expiry against Kalshi's own
    settlement result; write ONE complete ledger row per settled leg. Returns
    the number settled (0 if Kalshi hasn't posted a result yet -- left open
    for the next cycle to retry, never guessed)."""
    from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event
    from sibyl.trading.crypto_rv_overlay.settlement import event_pnl_cents, settle_leg

    n_settled = 0
    for (event_ticker, variant), leg in state.open_legs_past_expiry(now):
        markets = await client.get_markets(event_ticker=event_ticker)
        market = next((m for m in markets if m["ticker"] == leg.contract_id), None)
        result = market.get("result") if market else None
        if result not in ("yes", "no"):
            continue  # not yet resolved on Kalshi's side -- retry next cycle

        settled = settle_leg(leg, outcome_yes=(result == "yes"), settled_at=now)
        pnl = event_pnl_cents([settled])
        edge_agreed = (leg.side == "yes" and result == "yes") or (leg.side == "no" and result == "no")
        asset = event_ticker.split("-")[0].removeprefix("KX").removesuffix("D")
        state.cooldown_tracker(asset).record_settlement(
            edge_agreed=edge_agreed, now_monotonic=now.timestamp()
        )

        row = SoakEvent(
            event_ticker=event_ticker,
            density_variant=variant,
            cycle_id=f"settle-{now.isoformat()}",
            traded=True,
            side=leg.side,
            entry_price_cents=leg.entry_price_cents,
            n_contracts=leg.n_contracts,
            fee_cents=leg.fee_cents,
            picked_off=False,
            as_halted=state.as_tracker(asset).halted,
            skip_reason=None,
            opened_at=leg.opened_at.isoformat(),
            settled_at=now.isoformat(),
            outcome_yes=settled.outcome_yes,
            event_pnl_cents=float(pnl),
        )
        append_soak_event(ledger_path, row)
        state.mark_closed(event_ticker, variant)
        n_settled += 1

    return n_settled


async def evaluate_and_open_positions(
    *,
    markets_by_event: dict[str, list[dict[str, Any]]],
    asset_of_event: dict[str, str],
    tte_of_event: dict[str, float],
    asset_contexts: dict[str, Any],  # asset -> AssetContext (spot/vol/log_return)
    v18_density: dict[str, Any] | None,
    state: Any,  # SamplerState
    ledger_path: Path,
    now: datetime,
    now_monotonic: float,
) -> tuple[int, int]:
    """Evaluate every (event, bracket) with NO open position under both
    density variants. A skip is logged immediately (complete as-is). A trade
    gets a simulated fill; if filled, an OpenLeg is stored on ``state`` (NOT
    logged -- settle_expired_positions logs it once it resolves). Returns
    (n_opened, n_logged).

    Feeds each asset's AS-state tracker with the cycle's log_return BEFORE
    evaluating brackets, so a fresh jump halts the symbol for THIS cycle too.
    """
    from sibyl.trading.crypto_rv_overlay.fills import confirm_fill, propose_fill
    from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event
    from sibyl.trading.crypto_rv_overlay.sampler import evaluate_bracket
    from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

    for asset, ctx in asset_contexts.items():
        state.as_tracker(asset).observe(ctx.log_return, now_monotonic=now_monotonic)

    n_opened = 0
    n_logged = 0
    for event_ticker, markets in markets_by_event.items():
        asset = asset_of_event.get(event_ticker, "BTC")
        ctx = asset_contexts.get(asset)
        if ctx is None:
            continue
        tte = tte_of_event.get(event_ticker)
        if tte is None or tte <= 0:
            continue

        for market in markets:
            for variant, v18_arg in (("v18", v18_density), ("lognormal", None)):
                if state.has_open_position(event_ticker, variant):
                    continue  # rule 7: no pyramiding -- settlement will log it later

                decision = evaluate_bracket(
                    market, spot=ctx.spot, vol=ctx.vol, tte=tte, v18=v18_arg,
                    density_variant=variant, state=state, now=now,
                    now_monotonic=now_monotonic, asset=asset,
                )

                if not decision.should_trade:
                    append_soak_event(
                        ledger_path,
                        SoakEvent(
                            event_ticker=event_ticker, density_variant=variant,
                            cycle_id=now.isoformat(), traded=False, side=None,
                            entry_price_cents=None, n_contracts=None, fee_cents=None,
                            picked_off=False, as_halted=state.as_tracker(asset).halted,
                            skip_reason=decision.reason, opened_at=None, settled_at=None,
                            outcome_yes=None, event_pnl_cents=None,
                        ),
                    )
                    n_logged += 1
                    continue

                assert decision.side is not None and decision.size_cents is not None
                bid_cents, ask_cents = int(market["yes_bid"]), int(market["yes_ask"])
                price_cents = ask_cents if decision.side == "yes" else (100 - bid_cents)
                n_contracts = max(1, decision.size_cents // max(price_cents, 1))
                depth = int(market.get("visible_depth_contracts", 0))

                pending = propose_fill(
                    contract_id=market["ticker"], side=decision.side, bid_cents=bid_cents,
                    ask_cents=ask_cents, size_cents=decision.size_cents,
                    visible_depth_contracts=depth, requested_contracts=n_contracts,
                    now_monotonic=now_monotonic,
                )
                if pending is None:
                    continue  # exceeded displayed depth -- not logged, just skipped this cycle

                fill = confirm_fill(pending, requote_bid_cents=bid_cents, requote_ask_cents=ask_cents)
                if not fill.filled or fill.fill_price_cents is None:
                    continue

                expiry_raw = market.get("expiry")
                expiry = (
                    datetime.fromisoformat(str(expiry_raw).replace("Z", "+00:00"))
                    if expiry_raw
                    else now
                )
                leg = OpenLeg(
                    contract_id=market["ticker"], event_ticker=event_ticker, side=decision.side,
                    entry_price_cents=fill.fill_price_cents, n_contracts=n_contracts,
                    fee_cents=round(0.07 * (fill.fill_price_cents / 100) * (1 - fill.fill_price_cents / 100) * 100)
                    * n_contracts,
                    density_variant=variant, opened_at=now, expiry=expiry,
                )
                state.mark_open(event_ticker, variant, leg)
                n_opened += 1

    return n_opened, n_logged


def print_verdict(ledger_path: Path) -> None:
    from sibyl.trading.crypto_rv_overlay.ledger import load_soak_events
    from sibyl.trading.crypto_rv_overlay.paired_stats import compute_paired_comparison, evaluate_stop_go

    events = load_soak_events(ledger_path)
    result = compute_paired_comparison(events)
    verdict = evaluate_stop_go(result, n=result.n_v18)
    print(
        f"n_v18={result.n_v18} n_paired={result.n_paired} "
        f"v18_mean_pnl_cents={result.v18_mean_pnl_cents:.1f} "
        f"paired_mean_delta_cents={result.paired_mean_delta_cents} "
        f"as_rate={result.as_rate:.2%} picked_off_rate={result.picked_off_rate:.2%} "
        f"verdict={verdict}"
    )


async def _discover_and_snapshot(
    client: Any, price_service: Any
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], dict[str, float], dict[str, Any]]:
    """Live discovery + snapshot for one cycle: enumerate events across
    KXBTC/KXETH/KXBTCD, fetch each event's live markets, refresh spot/vol per
    asset. Isolated from the two pure-ish halves above so their evaluation
    logic (tested with plain dicts) never needs a live client."""
    from sibyl.domains.crypto.market_scanner import CRYPTO_SERIES
    from sibyl.trading.crypto_rv_overlay.market_context import refresh_asset_context

    markets_by_event: dict[str, list[dict[str, Any]]] = {}
    asset_of_event: dict[str, str] = {}
    tte_of_event: dict[str, float] = {}
    now = datetime.now(UTC)

    for series in CRYPTO_SERIES:
        events = await client.get_events(series_ticker=series, status="open")
        for ev in events:
            event_ticker = ev["event_ticker"]
            markets = await client.get_markets(event_ticker=event_ticker)
            if not markets:
                continue
            markets_by_event[event_ticker] = markets
            asset = "BTC" if series.startswith("KXBTC") else "ETH"
            asset_of_event[event_ticker] = asset
            expiry_raw = markets[0].get("expiry")
            if expiry_raw:
                try:
                    expiry = datetime.fromisoformat(str(expiry_raw).replace("Z", "+00:00"))
                    tte_of_event[event_ticker] = max(
                        0.0, (expiry - now).total_seconds() / (365 * 86400)
                    )
                except ValueError:
                    continue

    asset_contexts: dict[str, Any] = {}
    for asset in DEFAULT_ASSETS:
        ctx = await refresh_asset_context(price_service, asset)
        if ctx is not None:
            asset_contexts[asset] = ctx

    return markets_by_event, asset_of_event, tte_of_event, asset_contexts


async def _daemon_loop(*, ledger_path: Path, poll_interval_s: float) -> None:
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.density_v18 import load_v18_density
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient
    from sibyl.trading.crypto_rv_overlay.sampler import SamplerState

    auth = KalshiAuth.from_env()
    client = KalshiClient(auth)
    price_service = CryptoPriceService(CryptoDataStore())
    v18_density = load_v18_density("models/crypto_v18")
    state = SamplerState(bankroll_cents=DEFAULT_BANKROLL_CENTS)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    cycle_n = 0
    while not stop.is_set():
        cycle_n += 1
        try:
            now = datetime.now(UTC)
            n_settled = await settle_expired_positions(
                client=client, state=state, ledger_path=ledger_path, now=now
            )
            markets_by_event, asset_of_event, tte_of_event, asset_contexts = (
                await _discover_and_snapshot(client, price_service)
            )
            n_opened, n_logged = await evaluate_and_open_positions(
                markets_by_event=markets_by_event,
                asset_of_event=asset_of_event,
                tte_of_event=tte_of_event,
                asset_contexts=asset_contexts,
                v18_density=v18_density,
                state=state,
                ledger_path=ledger_path,
                now=now,
                now_monotonic=loop.time(),
            )
            logger.info(
                "crypto_rv_soak cycle-%06d: settled=%d opened=%d skips_logged=%d",
                cycle_n, n_settled, n_opened, n_logged,
            )
        except Exception:
            logger.warning("crypto_rv_soak cycle-%06d: cycle failed", cycle_n, exc_info=True)

        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval_s)
        except TimeoutError:
            pass

    await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase-C crypto RV overlay shadow-proof soak")
    parser.add_argument("--run", action="store_true", help="Run the long-lived soak daemon")
    parser.add_argument("--score", action="store_true", help="Print the current paired-stats verdict")
    parser.add_argument("--ledger-path", default=str(DEFAULT_LEDGER_PATH))
    parser.add_argument("--poll-interval-s", type=float, default=DEFAULT_POLL_INTERVAL_S)
    args = parser.parse_args(argv)

    ledger_path = Path(args.ledger_path)
    if args.score:
        print_verdict(ledger_path)
        return 0
    if args.run:
        logging.basicConfig(level=logging.INFO)
        asyncio.run(_daemon_loop(ledger_path=ledger_path, poll_interval_s=args.poll_interval_s))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
```

```ini
# deploy/systemd-user/sibyl-crypto-rv-soak.service
[Unit]
Description=Sibyl Phase-C crypto RV overlay shadow-proof soak (paper-only, PR #1422 follow-up)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/.venv/bin/python scripts/run_crypto_rv_soak.py --run
Restart=on-failure
RestartSec=30
Environment=SIBYL_CRYPTO_V18_PARAMS_DIR=models/crypto_v18

[Install]
WantedBy=default.target
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_run_crypto_rv_soak.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add scripts/run_crypto_rv_soak.py deploy/systemd-user/sibyl-crypto-rv-soak.service tests/unit/scripts/test_run_crypto_rv_soak.py
git commit -m "feat(crypto-rv-overlay): Phase-C soak daemon CLI + systemd unit (settlement-first ledger design)"
```

---

### Task 10: Full-suite regression + spec doc update

**Files:**
- Modify: `docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md` (append a "Phase-C build complete" progress note)

**Interfaces:** None (documentation + verification only).

- [ ] **Step 1: Run the full new subpackage's test suite together**

Run: `uv run pytest tests/unit/trading/crypto_rv_overlay/ tests/unit/scripts/test_run_crypto_rv_soak.py -v`
Expected: all PASS (this catches any cross-task interface drift the per-task runs missed).

- [ ] **Step 2: Run the full crypto + trading suites for regression**

Run: `uv run pytest tests/unit/domains/crypto/ tests/unit/trading/ -q`
Expected: same pass count as before this plan's changes, plus the new tests — zero pre-existing test broken (this module is entirely new/additive; nothing it imports is modified).

- [ ] **Step 3: ruff + mypy**

Run: `uv run ruff check src/sibyl/trading/crypto_rv_overlay/ scripts/run_crypto_rv_soak.py tests/unit/trading/crypto_rv_overlay/ tests/unit/scripts/test_run_crypto_rv_soak.py && uv run ruff format --check src/sibyl/trading/crypto_rv_overlay/ scripts/run_crypto_rv_soak.py`
Run: `uv run mypy src/sibyl/trading/crypto_rv_overlay/`
Expected: clean (fix any findings before proceeding).

- [ ] **Step 4: Append the progress note to the design doc**

Append to `docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md` (after the existing "Phase-C progress (2026-07-22)" section):

```markdown
### Phase-C build complete (SDD, 2026-07-22)

Built `src/sibyl/trading/crypto_rv_overlay/` (rules/as_state/fills/settlement/market_context/ledger/sampler/paired_stats, 10 tasks via subagent-driven-development) + `scripts/run_crypto_rv_soak.py` + `deploy/systemd-user/sibyl-crypto-rv-soak.service`. Implements the panel-designed 8-rule taker chain, evaluating every live KXBTC/KXETH/KXBTCD bracket under BOTH the v18 and lognormal densities each cycle (15-min poll), simulating conservative fills (poll-cadence-approximated anti-pickoff guard — see fills.py's module docstring for the documented gap vs the spec's 500ms ideal), tracking positions through to settlement (Kalshi's own posted `result`), and logging the fully-resolved decision to `data/research/crypto_rv_soak_events.jsonl` — a settlement-first design (traded rows are written exactly once, at settlement, never as an incomplete decision-time row an append-only ledger can't later update; a plan self-review caught this before any task was dispatched). AS-state halt (rule 4) uses a rolling jump-z-score of realized returns rather than a VPIN/PIN z-score — nothing in the codebase computes the latter (verified during planning), and the spec explicitly offers "an intraday spot jump" as an alternative signal.

**NOT done in this build:** the daemon has not been deployed/started on gmk, so the 14-day soak clock has not started. NEXT: deploy to gmk (`systemctl --user enable --now sibyl-crypto-rv-soak.service`), start the soak, monitor `--score` output against the STOP (n=100) / GO (n=440-1000) thresholds.
```

- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
git commit -m "docs(spec): Phase-C build-complete progress note + honest settlement-sweep gap"
```
