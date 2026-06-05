# Workstream B — Commodity + FX TSMOM Sleeve (Paper) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up an isolated commodity/FX TSMOM paper book (8 roots: CL, NG, GC, SI, HG, ZC, ZS, 6E) as a new config + systemd service + dashboard entry, reusing the existing family-agnostic `TSMOMStrategy` and the already-deployed continuous-parquet feed.

**Architecture:** A new `configs/paper_futures_commodity.toml` (separate $500k book, conservative 7% vol target, futures-leverage guardrails) run by a new `sibyl-paper-futures-commodity.service` that mirrors the index `sibyl-paper-futures.service`. The strategy emits `domain='futures'` signals directly and registers contract IDs with `PaperMarketClient`, so **no parser, factory, or OCaml change** is needed. One dashboard-registry line surfaces the new book.

**Tech Stack:** Python 3.13 (config + tests, pytest/ruff/mypy), TOML, systemd, the existing `TSMOMStrategy` + `FuturesContractRegistry`.

**Branch:** `claude/ws-b-commodity-fx-tsmom-2026-06-04` (created off `main`; spec at `docs/superpowers/specs/2026-06-04-workstream-b-commodity-fx-tsmom-design.md`).

**Out of scope (per spec):** parser `_KNOWN_ROOTS`/`can_handle` (verified no-op for the real `ESM26` format — pre-existing bug documented in the spec's Discovered section, filed as a follow-up TODO, NOT touched here); live IBKR routing; the other registry roots; any model change.

---

## File Structure

**Create:**
- `configs/paper_futures_commodity.toml` — the sleeve book (8 roots, $500k, 7% vol, leverage guardrails, pinned front-month contract_ids).
- `deploy/systemd/sibyl-paper-futures-commodity.service` — runs the sleeve.
- `tests/unit/deploy/test_commodity_sleeve.py` — config-load + contract-id-format + systemd-wiring + dashboard-registry guards.

**Modify:**
- `src/sibyl/monitoring/ops_dashboard.py` — one line in `_PAPER_STATE_REGISTRY`.

---

## Task 1: Sleeve config + config/contract-id tests

**Files:**
- Create: `configs/paper_futures_commodity.toml`
- Test: `tests/unit/deploy/test_commodity_sleeve.py`

- [ ] **Step 1: Derive the front-month contract_ids (verification snippet)**

Run (records what `TSMOMStrategy` will emit, so registration matches):
```bash
cd /Users/dro/rice/sibyl/.claude/worktrees/golden-hatching-cocke
unset VIRTUAL_ENV && uv run python - <<'PY'
from datetime import date
from sibyl.markets.futures_registry import FuturesContractRegistry
r = FuturesContractRegistry()
roots = ["CL","NG","GC","SI","HG","ZC","ZS","6E"]
for root in roots:
    fm = r.front_month(root, as_of=date.today())
    print(f'    "{root}{fm.contract_month}",  # {fm.underlying}')
PY
```
Expected (as of 2026-06-05): `CLN26, NGN26, GCM26, SIN26, HGN26, ZCN26, ZSN26, 6EM26`. **Use the snippet's actual output** in the config below (if a contract rolled since, the codes differ — trust the snippet, not the literal list here).

- [ ] **Step 2: Write the failing test**

Create `tests/unit/deploy/test_commodity_sleeve.py`:

```python
"""Guards for the commodity/FX TSMOM paper sleeve (config + unit + dashboard)."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "configs" / "paper_futures_commodity.toml"

CORE_ROOTS = {"CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "6E"}
_MONTH_CODES = set("FGHJKMNQUVXZ")


def _cfg() -> dict:
    with open(CONFIG, "rb") as f:
        return tomllib.load(f)


def test_config_is_paper_futures_commodity():
    cfg = _cfg()
    assert cfg["paper_mode"] is True
    assert cfg["trader"]["domain"] == "futures"
    assert cfg["trader"]["checkpoint_path"] == "data/paper_futures_commodity_state.json"


def test_enabled_roots_are_the_core_eight():
    assert set(_cfg()["strategy"]["futures"]["enabled_roots"]) == CORE_ROOTS


def test_conservative_risk_posture():
    cfg = _cfg()
    fut = cfg["strategy"]["futures"]
    risk = cfg["risk"]
    assert fut["target_vol_annualized"] == 0.07           # the real risk control
    assert fut["base_capital_cents"] == 50_000_000        # $500k
    assert risk["bankroll_cents"] == 50_000_000
    assert risk["max_position_pct"] == 0.50               # leverage guardrail
    assert risk["max_total_exposure_pct"] == 2.0          # leverage guardrail
    assert fut["series_source"] == "parquet"
    assert fut["beta_hedge_enabled"] is False


def test_contract_ids_cover_roots_in_tsmom_format():
    """Each pinned ID must be ROOT+MONTHCODE+YY (the shape TSMOMStrategy emits:
    f'{root}{front.contract_month}'), one per enabled root. Format-only — robust to
    contract rolls (the gmk smoke catches an actual roll mismatch)."""
    cfg = _cfg()
    ids = cfg["trader"]["contract_ids"]
    roots = set(cfg["strategy"]["futures"]["enabled_roots"])
    assert len(ids) == len(roots)
    seen = set()
    for cid in ids:
        root, month, year = cid[:-3], cid[-3], cid[-2:]
        assert root in roots, f"{cid}: root {root!r} not in enabled_roots"
        assert month in _MONTH_CODES, f"{cid}: bad month code {month!r}"
        assert year.isdigit(), f"{cid}: bad year {year!r}"
        seen.add(root)
    assert seen == roots, f"missing contract_ids for roots: {roots - seen}"
```

- [ ] **Step 3: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py -q`
Expected: FAIL — `FileNotFoundError` (config not created yet).

- [ ] **Step 4: Create the config**

Create `configs/paper_futures_commodity.toml` (paste the Step-1 contract_ids into `[trader] contract_ids`):

```toml
# Sibyl — Commodity/FX Futures Paper Sleeve (ADR-003 Phase-5 preview, PAPER ONLY)
# Usage: uv run sibyl run --paper --config configs/paper_futures_commodity.toml --strategy futures --domain futures --exchange ibkr
#
# Sibling of paper_futures.toml (the index/treasury book). Separate, isolated
# book so the in-flight Phase-1 soak stays clean and commodity/FX P&L is
# attributable on its own. TSMOM is family-agnostic; the continuous-parquet
# feed (sibyl-futures-continuous.service) already builds all 35 roots daily.
#
# RISK: conservative 7% vol target is the REAL control (~$35k expected annual
# P&L swing on $500k). The notional caps below are futures LEVERAGE guardrails,
# not equity-style position caps (full-size commodity notional exceeds capital
# by design). At 7% vol, silver typically sits at 0 contracts (near the
# 1-contract floor) — accepted; the basket self-selects to ~6-7 roots.

paper_mode = true

[risk]
bankroll_cents = 50_000_000      # $500,000 paper bankroll
max_daily_loss_pct = 0.05
max_drawdown_pct = 0.20
max_consecutive_errors = 10
# Futures leverage guardrails (NOT equity position caps). Full-size commodity
# notional > capital is structural; the 7% vol target is the real risk control.
max_total_exposure_pct = 2.0
max_position_pct = 0.50
enforce_feature_health = false
enforce_kill_switch = true
enforce_position_limits = true

[strategy.futures]
enabled = true
enabled_roots = ["CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "6E"]
lookback_observations = 252
target_vol_annualized = 0.07            # conservative — the real risk control
max_leverage_per_family = 2.0
max_contracts_per_family = 10
base_capital_cents = 50_000_000
min_signal_magnitude = 0.02
rebalance_cooldown_seconds = 2332800    # 27 days (~monthly)
beta_hedge_enabled = false
series_source = "parquet"               # data/futures/<ROOT>_continuous.parquet

[monitoring]
log_trades = true
log_dir = ""

[trader]
mode = "paper"
domain = "futures"
poll_interval_seconds = 86400.0         # Monthly rebalance — daily wakeups suffice
paper_spread_cents = 1
paper_slippage_cents = 1
checkpoint_path = "data/paper_futures_commodity_state.json"
# Front-month contracts for the 8 enabled_roots. PaperMarketClient requires
# explicit registration; these MUST equal what TSMOMStrategy emits at runtime
# (f"{root}{registry.front_month(root, as_of=today).contract_month}"). Mixed
# month codes — commodities don't all roll on the index quarterly cycle.
# Regenerate via the Task-1 Step-1 snippet when a contract rolls.
contract_ids = [
    "CLN26",   # WTI Crude
    "NGN26",   # Henry Hub Natural Gas
    "GCM26",   # Gold
    "SIN26",   # Silver
    "HGN26",   # Copper
    "ZCN26",   # Corn
    "ZSN26",   # Soybeans
    "6EM26",   # Euro FX
]
```

- [ ] **Step 5: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py -q`
Expected: PASS (4 passed).

- [ ] **Step 6: Commit**

```bash
git add configs/paper_futures_commodity.toml tests/unit/deploy/test_commodity_sleeve.py
git commit -m "feat(futures): add commodity/FX TSMOM paper sleeve config (\$500k, 7% vol, 8 roots)"
```

---

## Task 2: Systemd service + wiring test

**Files:**
- Create: `deploy/systemd/sibyl-paper-futures-commodity.service`
- Modify: `tests/unit/deploy/test_commodity_sleeve.py` (append a wiring test)

- [ ] **Step 1: Append the failing wiring test**

Append to `tests/unit/deploy/test_commodity_sleeve.py`:

```python
UNIT = REPO_ROOT / "deploy" / "systemd" / "sibyl-paper-futures-commodity.service"


def test_service_runs_the_sleeve_config():
    unit = UNIT.read_text()
    assert "--config configs/paper_futures_commodity.toml" in unit
    assert "--strategy futures" in unit
    assert "--domain futures" in unit
    assert "SyslogIdentifier=sibyl-paper-futures-commodity" in unit
    assert "WantedBy=default.target" in unit
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py::test_service_runs_the_sleeve_config -q`
Expected: FAIL — `FileNotFoundError` (unit not created).

- [ ] **Step 3: Create the service**

Create `deploy/systemd/sibyl-paper-futures-commodity.service` (mirror of `sibyl-paper-futures.service`):

```ini
[Unit]
Description=Sibyl commodity/FX futures paper sleeve (TSMOM — ADR-003 Phase-5 preview)
After=network-online.target
Wants=network-online.target

StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory=/home/sibyl/sibyl
EnvironmentFile=/etc/sibyl/env
ExecStartPre=/bin/sh -c '[ "$$PWD" = /home/sibyl/sibyl ] || { echo "ZOMBIE GUARD: cwd=$$PWD != /home/sibyl/sibyl (postmortem 2026-05-13 #14)"; exit 1; }'
ExecStart=/home/sibyl/sibyl/.venv/bin/sibyl run --paper --config configs/paper_futures_commodity.toml --strategy futures --domain futures --exchange ibkr --yes
Restart=always
RestartSec=30
SyslogIdentifier=sibyl-paper-futures-commodity

[Install]
WantedBy=default.target
```

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py -q`
Expected: PASS (5 passed).

- [ ] **Step 5: Confirm the paper-pwd-guard coverage test still passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_paper_pwd_guard.py -q`
Expected: PASS. (The new unit is `sibyl-paper-futures-commodity.service` — it matches the `sibyl-paper-*` glob, so it WILL be checked for the pwd guard. The mirrored `sibyl-paper-futures.service` has no explicit pwd-guard ExecStartPre beyond the zombie guard and passes, so this mirror passes the same way. If this test fails, read `_has_pwd_guard` and add whatever guard the sibling `sibyl-paper-futures.service` relies on — match the sibling exactly.)

- [ ] **Step 6: Commit**

```bash
git add deploy/systemd/sibyl-paper-futures-commodity.service tests/unit/deploy/test_commodity_sleeve.py
git commit -m "feat(futures): add sibyl-paper-futures-commodity systemd service"
```

---

## Task 3: Dashboard registration + test

**Files:**
- Modify: `src/sibyl/monitoring/ops_dashboard.py` (`_PAPER_STATE_REGISTRY`)
- Modify: `tests/unit/deploy/test_commodity_sleeve.py` (append a registry test)

- [ ] **Step 1: Append the failing registry test**

Append to `tests/unit/deploy/test_commodity_sleeve.py`:

```python
def test_dashboard_registers_the_commodity_book():
    from sibyl.monitoring.ops_dashboard import _PAPER_STATE_REGISTRY

    entry = _PAPER_STATE_REGISTRY.get("paper_futures_commodity_state.json")
    assert entry is not None, "commodity sleeve not registered for the dashboard"
    domain, label = entry
    assert domain == "futures"
    assert "Commodity" in label or "commodity" in label
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py::test_dashboard_registers_the_commodity_book -q`
Expected: FAIL — `AssertionError: commodity sleeve not registered`.

- [ ] **Step 3: Add the registry entry**

In `src/sibyl/monitoring/ops_dashboard.py`, find the `_PAPER_STATE_REGISTRY` dict (around line 54) and the existing futures line:
```python
    "paper_futures_state.json": ("futures", "Futures"),
```
Add immediately below it:
```python
    "paper_futures_commodity_state.json": ("futures", "Futures (Commodity/FX)"),
```

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py -q`
Expected: PASS (6 passed).

- [ ] **Step 5: Commit**

```bash
git add src/sibyl/monitoring/ops_dashboard.py tests/unit/deploy/test_commodity_sleeve.py
git commit -m "feat(dashboard): register commodity/FX futures sleeve as its own paper book"
```

---

## Task 4: Full local verification + push + draft PR

- [ ] **Step 1: Run the touched test file + config validate**

Run:
```bash
unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_commodity_sleeve.py tests/unit/deploy/test_paper_pwd_guard.py -q
unset VIRTUAL_ENV && uv run sibyl config validate --config configs/paper_futures_commodity.toml || uv run sibyl config validate
```
Expected: tests PASS; config validate reports the sleeve config OK (leverage caps >1.0 accepted — plain floats, no upper-bound validator).

- [ ] **Step 2: Run the CI mirror**

Run: `unset VIRTUAL_ENV && just pre-push`
Expected: green (ruff, ruff-format, mypy-on-diff, pytest-on-changed-dirs, config validate, OpenAPI drift, OCaml build+test). If pytest-changed pulls `tests/integration`, ensure the venv is fully synced (`uv sync --extra dev`) so the integration conftest imports.

- [ ] **Step 3: Push the branch**

Run: `git push -u origin claude/ws-b-commodity-fx-tsmom-2026-06-04`

- [ ] **Step 4: Open a draft PR**

Run:
```bash
gh pr create --draft --title "Workstream B: commodity/FX TSMOM paper sleeve" --body "$(cat <<'EOF'
Implements docs/superpowers/specs/2026-06-04-workstream-b-commodity-fx-tsmom-design.md. Second of four workstreams (A=#762).

## Summary
- New isolated commodity/FX TSMOM paper book: configs/paper_futures_commodity.toml (8 roots CL/NG/GC/SI/HG/ZC/ZS/6E, $500k, conservative 7% vol target, futures-leverage guardrails) + sibyl-paper-futures-commodity.service + dashboard registry entry.
- Reuses the family-agnostic TSMOMStrategy + the already-deployed continuous-parquet feed (all 35 roots built daily). No parser/factory/OCaml change.
- B1 (parser whitelist) was DROPPED after verifying can_handle is a no-op for the real ESM26 contract format; the pre-existing parser-format bug is documented in the spec's Discovered section as a separate follow-up.

Paper-only; no live capital. gmk deploy is a gated post-merge follow-up.

## Test Plan
- [x] config-load + contract-id-format + systemd-wiring + dashboard-registry guards (tests/unit/deploy/test_commodity_sleeve.py)
- [x] just pre-push green
- [ ] CI green on PR
- [ ] gmk smoke (paper): parquets present for 8 roots, service ticks, per-root contract counts sane (~6-7 roots at 7% vol; silver may be 0)
EOF
)"
```

- [ ] **Step 5: Watch CI**

Run: `gh pr checks --watch`
Expected: all green. Fix failures, push, re-watch.

---

## Task 5: Deploy to gmk (paper) — run only with explicit operator go-ahead

> **User-scope unit (no sudo)** — `sibyl-paper-futures-commodity.service` lives in `deploy/systemd-user/` like every other `sibyl-paper-*` trader, so it installs via `scripts/sync_user_units.sh` + `systemctl --user`, not `sudo`. Do NOT run until Task 4 is green AND the operator confirms.

- [ ] **Step 1: Sync repo + regenerate contract_ids if rolled**

```bash
ssh gmk 'cd /home/sibyl/sibyl && git fetch origin && git checkout main && git pull'
# Re-derive front months as of the deploy date; if any differ from the pinned
# contract_ids, update configs/paper_futures_commodity.toml before starting.
ssh gmk 'cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH && uv run python - <<PY
from datetime import date
from sibyl.markets.futures_registry import FuturesContractRegistry
r = FuturesContractRegistry()
for root in ["CL","NG","GC","SI","HG","ZC","ZS","6E"]:
    fm = r.front_month(root, as_of=date.today())
    print(f"{root}{fm.contract_month}")
PY'
```

- [ ] **Step 2: Ensure the 8 roots' continuous parquets exist**

```bash
ssh gmk 'cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH && ls data/futures/ | grep -E "CL|NG|GC|SI|HG|ZC|ZS|6E" || uv run python scripts/build_futures_continuous_parquet.py --roots CL NG GC SI HG ZC ZS 6E'
```
Expected: 8 `<ROOT>_continuous.parquet` present (the daily `sibyl-futures-continuous.service` builds all 35; build on demand if missing).

- [ ] **Step 3: Install + enable the unit (user scope, no sudo)**

```bash
ssh gmk 'cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH && bash scripts/sync_user_units.sh && systemctl --user daemon-reload && systemctl --user enable --now sibyl-paper-futures-commodity.service'
```
(`sync_user_units.sh` copies `deploy/systemd-user/*` → `~/.config/systemd/user/`. A plain `git pull` does NOT auto-restart it, so the explicit enable+start is needed the first time.)

- [ ] **Step 4: Smoke — confirm it ticks and report per-root contract counts**

```bash
ssh gmk 'journalctl --user -u sibyl-paper-futures-commodity.service -n 60 --no-pager'
```
Expected: config parsed, no "Contract … not registered" (if seen, a roll happened — fix Step 1's contract_ids and restart), TSMOM cycle runs. Report how many of the 8 roots take a position. ~6–7 expected at 7% vol; **silver at 0 is fine** (sizing note). If a root with a clear signal is blocked by `max_total_exposure_pct`/`max_position_pct` (the guardrail, not the vol budget), loosen the guardrail and restart.

- [ ] **Step 5: Confirm the dashboard shows the new book**

Check `https://sibyl.oldham.io` for the `Futures (Commodity/FX)` paper book (`g w` Positions / paper-trading panel).

---

## Self-Review

**Spec coverage:** B1 config (Task 1) ✓; B2 service (Task 2) ✓; B3 dashboard (Task 3) ✓; verification — config-load + contract-id-format + wiring + dashboard tests (Tasks 1-3), config validate + pre-push (Task 4), gmk smoke (Task 5) ✓; rollback = disable unit + delete files + revert the one dashboard line (covered by the single-line change). Dropped-B1 + Discovered parser bug: correctly NOT implemented (spec out-of-scope).

**Placeholder scan:** No TBD/TODO. contract_ids are concrete (verified 2026-06-05) with a regenerate-on-roll snippet. Risk values concrete. The one runtime-dependent value (front-month codes) has an explicit derivation snippet in Task 1 Step 1 + Task 5 Step 1.

**Type/name consistency:** `CORE_ROOTS` (Task 1) == `enabled_roots` in the config == the 8 in the service smoke == the gmk parquet build list. `paper_futures_commodity_state.json` is identical across the config `checkpoint_path`, the dashboard registry entry, and the dashboard test. Service filename `sibyl-paper-futures-commodity.service` consistent across Task 2, the wiring test, and Task 5. `max_position_pct=0.50`/`max_total_exposure_pct=2.0`/`target_vol_annualized=0.07`/`base_capital_cents=50_000_000` consistent between the config and the `test_conservative_risk_posture` assertions.
