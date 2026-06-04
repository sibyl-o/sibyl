# Workstream A — Cleanup + Earnings-Straddle Activation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up the OCaml earnings-straddle strategy in Alpaca paper (schedule its FMP calendar producer + run the strategy), park three confirmed-orphan modules with clear docstrings, and remove the dead `sibyl-model-server.service` while keeping the serving scaffold.

**Architecture:** The OCaml `earnings_straddle` strategy and its selector branch (`ocaml/bin/main.ml:759`) already exist; activation is config + systemd only, plus a one-line widening of the Python producer's default ticker list. Park/cleanup tasks are docstring/doc edits and one unit-file deletion. Everything is paper-only; no live capital, no OCaml rebuild.

**Tech Stack:** Python 3.13 (producer + tests, pytest/ruff/mypy), TOML configs, systemd unit files, OCaml `sibyl-dx` engine (unchanged, prebuilt on gmk).

**Branch:** `claude/ws-a-cleanup-earnings-2026-06-04` (already created; spec at `docs/superpowers/specs/2026-06-04-workstream-a-cleanup-earnings-design.md`).

---

## File Structure

**Create:**
- `configs/paper_alpaca_earnings_straddle.toml` — dx config selecting `name = "earnings_straddle"`, 10-name universe, $50k paper slice.
- `deploy/systemd/sibyl-earnings-calendar.service` — oneshot FMP producer → `/tmp/sibyl-dx/earnings_calendar.json`.
- `deploy/systemd/sibyl-earnings-calendar.timer` — daily 11:00 UTC refresh.
- `deploy/systemd/sibyl-dx-paper-earnings-straddle.service` — runs the OCaml engine with the new config.
- `tests/unit/scripts/test_earnings_calendar_service.py` — producer default-ticker test.
- `tests/unit/deploy/test_earnings_straddle_wiring.py` — config + systemd wiring tests.

**Modify:**
- `scripts/earnings_calendar_service.py:37` — widen `get_portfolio_tickers()` default list.
- `docs/KEY_CLASSES.md:108-109` — annotate orphan rows `(experimental, unwired)`.
- `src/sibyl/trading/garleanu_pedersen.py`, `src/sibyl/monitoring/model_performance.py`, `src/sibyl/trading/pead_options.py` — prepend `EXPERIMENTAL — NOT WIRED` docstring banner.
- `src/sibyl/serving/__init__.py` — append corrective note (deferred scaffold, not ADR-005-deferred).
- `deploy/README.md:185`, `deploy/SYSTEM_UNITS_TRIAGE.md:129` — remove `sibyl-model-server.service` rows.

**Delete:**
- `deploy/systemd/sibyl-model-server.service`.

---

## Task 1: Widen producer default ticker list (A1.0)

**Files:**
- Test: `tests/unit/scripts/test_earnings_calendar_service.py` (create)
- Modify: `scripts/earnings_calendar_service.py:35-47`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/scripts/test_earnings_calendar_service.py`:

```python
"""Producer default-ticker coverage for the earnings-straddle universe."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCER = REPO_ROOT / "scripts" / "earnings_calendar_service.py"

# Must be a superset of the dx config's `instruments` list so every tradable
# name actually gets an earnings date written to the IPC calendar.
EARNINGS_UNIVERSE = {
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN",
    "META", "TSLA", "AMD", "NFLX", "CRM",
}


def _load_producer():
    spec = importlib.util.spec_from_file_location("earnings_calendar_service", PRODUCER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_tickers_cover_earnings_straddle_universe():
    mod = _load_producer()
    tickers = set(mod.get_portfolio_tickers())
    missing = EARNINGS_UNIVERSE - tickers
    assert not missing, f"producer default tickers missing: {sorted(missing)}"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/scripts/test_earnings_calendar_service.py -q`
Expected: FAIL — `producer default tickers missing: ['AMD', 'CRM', 'NFLX']` (current default lacks these three).

- [ ] **Step 3: Widen the default list**

In `scripts/earnings_calendar_service.py`, change the `tickers = [...]` literal inside `get_portfolio_tickers()` (currently line 37) from:

```python
    tickers = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"]
```

to:

```python
    # Earnings-straddle universe (superset of configs/paper_alpaca_earnings_straddle.toml
    # `instruments`). SPY/QQQ stay for other consumers; they simply never match an
    # earnings date.
    tickers = [
        "SPY", "QQQ",
        "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "AMD", "NFLX", "CRM",
    ]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/scripts/test_earnings_calendar_service.py -q`
Expected: PASS (1 passed).

- [ ] **Step 5: Lint + commit**

```bash
uv run ruff check tests/unit/scripts/test_earnings_calendar_service.py scripts/earnings_calendar_service.py
uv run ruff format tests/unit/scripts/test_earnings_calendar_service.py scripts/earnings_calendar_service.py
git add tests/unit/scripts/test_earnings_calendar_service.py scripts/earnings_calendar_service.py
git commit -m "feat(earnings): widen calendar producer default tickers to the 10-name straddle universe"
```

---

## Task 2: Create the earnings-straddle dx config (A1.1)

**Files:**
- Create: `configs/paper_alpaca_earnings_straddle.toml`
- Test: `tests/unit/deploy/test_earnings_straddle_wiring.py` (create — config asserts here; unit asserts added in Task 4)

- [ ] **Step 1: Write the failing test**

Create `tests/unit/deploy/test_earnings_straddle_wiring.py`:

```python
"""Wiring guards for the earnings-straddle dx config + systemd units."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "configs" / "paper_alpaca_earnings_straddle.toml"

EXPECTED_UNIVERSE = {
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN",
    "META", "TSLA", "AMD", "NFLX", "CRM",
}


def _cfg() -> dict:
    with open(CONFIG, "rb") as f:
        return tomllib.load(f)


def test_config_is_paper_earnings_straddle():
    cfg = _cfg()
    assert cfg["exchange"]["paper_mode"] is True
    assert cfg["general"]["mode"] == "paper"
    assert cfg["strategy"]["name"] == "earnings_straddle"


def test_universe_is_single_names_only():
    instruments = set(_cfg()["general"]["instruments"])
    assert instruments == EXPECTED_UNIVERSE
    assert not ({"SPY", "QQQ", "IWM"} & instruments), "ETFs have no single-name earnings"


def test_paper_slice_matches_iron_condor():
    assert _cfg()["risk"]["initial_balance_cents"] == 5000000
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_earnings_straddle_wiring.py -q`
Expected: FAIL — `FileNotFoundError` (config does not exist yet).

- [ ] **Step 3: Create the config**

Create `configs/paper_alpaca_earnings_straddle.toml`:

```toml
# Sibyl-DX paper trading — Alpaca earnings-straddle variant.
#
# Sibling of paper_alpaca_iron_condor.toml. Uses the OCaml earnings_straddle
# strategy: buy ATM straddles ~5 trading days before earnings, exit ~1 day
# after. Long-vol / debit posture (opposite of the iron-condor income book).
# Reads /tmp/sibyl-dx/earnings_calendar.json (sibyl-earnings-calendar.service)
# plus the shared options chain/market-data IPC feeds.
#
# Same Alpaca paper credentials; shares /tmp/sibyl-dx but writes its own
# checkpoint so per-strategy P&L is attributable on the dashboard.

[exchange]
exchange = "alpaca"
paper_mode = true

[general]
mode = "paper"
checkpoint_path = "data/dx_paper_alpaca_earnings_straddle_checkpoint.json"
ipc_dir = "/tmp/sibyl-dx"
# Single names that report earnings and have liquid weekly options.
instruments = [
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN",
    "META", "TSLA", "AMD", "NFLX", "CRM",
]

[strategy]
name = "earnings_straddle"

[risk]
initial_balance_cents = 5000000   # $50k slice (matches iron-condor)
# Long-vol posture: positive gamma/vega are EXPECTED. The OCaml strategy caps
# itself at max_positions = 5 (1 long call + 1 long put each); its aggregate
# greeks scale ~gamma=n*0.8, vega=n*8, theta=n*-3 → at n=5: gamma~4, vega~40.
# These caps are set with headroom above that so the strategy's own posture is
# not rejected by the risk gate. (Verified on the gmk smoke run in Task 7.)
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

- [ ] **Step 4: Run test to verify it passes**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_earnings_straddle_wiring.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add configs/paper_alpaca_earnings_straddle.toml tests/unit/deploy/test_earnings_straddle_wiring.py
git commit -m "feat(earnings): add paper_alpaca_earnings_straddle dx config (10 names, \$50k slice)"
```

---

## Task 3: Create the earnings-calendar producer systemd units (A1.3)

**Files:**
- Create: `deploy/systemd/sibyl-earnings-calendar.service`
- Create: `deploy/systemd/sibyl-earnings-calendar.timer`

> No pytest here (systemd files); the wiring is locked by the Task 4 test and verified by grep. Producer-unit assertions are added to the existing test in Task 4 Step 1.

- [ ] **Step 1: Create the producer service**

Create `deploy/systemd/sibyl-earnings-calendar.service`:

```ini
[Unit]
Description=Sibyl earnings calendar -> IPC (FMP, daily)
After=network-online.target
Wants=network-online.target
# Fetches upcoming earnings dates for the earnings-straddle universe via FMP
# and writes /tmp/sibyl-dx/earnings_calendar.json for the OCaml earnings_straddle
# strategy. NO PrivateTmp -- must write the SHARED IPC dir (contrast
# sibyl-earnings-transcripts.service, which writes to data/ and uses PrivateTmp).
# No API key / no upcoming earnings -> empty calendar, exit 0 (strategy is
# fail-safe: empty calendar = no trades). Runs in the same scope/user as the
# dx-paper engine so the /tmp/sibyl-dx uid-guard passes.

[Service]
Type=oneshot
EnvironmentFile=-/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStartPre=/bin/mkdir -p /tmp/sibyl-dx
ExecStart=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/earnings_calendar_service.py --once
TimeoutStartSec=120
MemoryMax=512M
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-earnings-calendar
```

- [ ] **Step 2: Create the producer timer**

Create `deploy/systemd/sibyl-earnings-calendar.timer`:

```ini
[Unit]
Description=Sibyl earnings calendar refresh (daily 11:00 UTC)

[Timer]
# Daily pre-US-open refresh. Earnings dates move slowly; the strategy enters
# ~5 trading days out, so daily freshness is ample. Persistent re-runs a
# missed fire after downtime. The earnings-straddle service also Wants= this
# unit, so the calendar is (re)produced on strategy start (survives gmk's
# tmpfs /tmp wipe on reboot).
OnCalendar=*-*-* 11:00:00 UTC
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
```

- [ ] **Step 3: Verify the files are well-formed**

Run:
```bash
grep -q 'earnings_calendar_service.py --once' deploy/systemd/sibyl-earnings-calendar.service && \
! grep -q 'PrivateTmp' deploy/systemd/sibyl-earnings-calendar.service && \
grep -q 'OnCalendar' deploy/systemd/sibyl-earnings-calendar.timer && echo OK
```
Expected: `OK`.

- [ ] **Step 4: Commit**

```bash
git add deploy/systemd/sibyl-earnings-calendar.service deploy/systemd/sibyl-earnings-calendar.timer
git commit -m "feat(earnings): add sibyl-earnings-calendar producer service + daily timer"
```

---

## Task 4: Create the earnings-straddle dx-paper service (A1.2)

**Files:**
- Create: `deploy/systemd/sibyl-dx-paper-earnings-straddle.service`
- Modify: `tests/unit/deploy/test_earnings_straddle_wiring.py` (append unit-wiring tests)

- [ ] **Step 1: Add failing unit-wiring tests**

Append to `tests/unit/deploy/test_earnings_straddle_wiring.py`:

```python
DEPLOY = REPO_ROOT / "deploy" / "systemd"


def test_dx_unit_wires_config_producer_and_feeds():
    unit = (DEPLOY / "sibyl-dx-paper-earnings-straddle.service").read_text()
    assert "configs/paper_alpaca_earnings_straddle.toml" in unit
    assert "sibyl-earnings-calendar.service" in unit       # producer dependency
    assert "sibyl-options-chain.service" in unit
    assert "sibyl-options-data.service" in unit
    assert "SyslogIdentifier=sibyl-dx-paper-earnings-straddle" in unit


def test_producer_unit_writes_shared_tmp():
    svc = (DEPLOY / "sibyl-earnings-calendar.service").read_text()
    assert "earnings_calendar_service.py --once" in svc
    assert "PrivateTmp" not in svc                          # must share /tmp/sibyl-dx
    assert "/tmp/sibyl-dx" in svc
```

- [ ] **Step 2: Run test to verify it fails**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_earnings_straddle_wiring.py -q`
Expected: FAIL — `test_dx_unit_wires_config_producer_and_feeds` raises `FileNotFoundError` (dx unit not created yet). `test_producer_unit_writes_shared_tmp` should PASS (Task 3 done).

- [ ] **Step 3: Create the dx-paper service**

Create `deploy/systemd/sibyl-dx-paper-earnings-straddle.service`:

```ini
[Unit]
Description=Sibyl-DX OCaml derivatives engine (paper, Alpaca earnings straddle)
StartLimitBurst=5
StartLimitIntervalSec=300
After=network-online.target sibyl-options-chain.service sibyl-options-data.service sibyl-earnings-calendar.service
Wants=network-online.target sibyl-options-chain.service sibyl-options-data.service sibyl-earnings-calendar.service

# Earnings-straddle variant -- runs alongside the CSP/iron-condor dx-paper
# services on the same Alpaca paper account. Long ATM straddles ~5 trading days
# before earnings (FMP calendar via sibyl-earnings-calendar.service). Own
# checkpoint so per-strategy P&L is attributable on the dashboard.

[Service]
Type=simple
WorkingDirectory=/home/sibyl/sibyl
EnvironmentFile=/etc/sibyl/env
ExecStartPre=/bin/mkdir -p /tmp/sibyl-dx
ExecStartPre=/home/sibyl/sibyl/scripts/clear_shutdown_halt.sh
ExecStart=/home/sibyl/sibyl/ocaml/_build/default/bin/main.exe \
    paper-alpaca \
    -config configs/paper_alpaca_earnings_straddle.toml
TimeoutStopSec=30
KillSignal=SIGTERM
Restart=always
RestartSec=30
RestartMaxDelaySec=120
RestartSteps=5
MemoryMax=1G
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-dx-paper-earnings-straddle

[Install]
WantedBy=default.target
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_earnings_straddle_wiring.py -q`
Expected: PASS (5 passed).

- [ ] **Step 5: Confirm the unit-drift / pwd-guard tests still pass**

Run: `unset VIRTUAL_ENV && uv run pytest tests/unit/deploy/test_paper_pwd_guard.py -q`
Expected: PASS (the new units are named `sibyl-dx-paper-*` / `sibyl-earnings-calendar`, outside the `sibyl-paper-*` glob, so coverage count is unchanged).

- [ ] **Step 6: Commit**

```bash
git add deploy/systemd/sibyl-dx-paper-earnings-straddle.service tests/unit/deploy/test_earnings_straddle_wiring.py
git commit -m "feat(earnings): add sibyl-dx-paper-earnings-straddle service wired to calendar + chain feeds"
```

---

## Task 5: Park the 3 orphan modules (A2, doc-only)

**Files:**
- Modify: `src/sibyl/trading/garleanu_pedersen.py` (top docstring)
- Modify: `src/sibyl/monitoring/model_performance.py` (top docstring)
- Modify: `src/sibyl/trading/pead_options.py` (top docstring)
- Modify: `docs/KEY_CLASSES.md:108-109`

> No deletion, no behavior change. Verification is ruff/mypy + import.

- [ ] **Step 1: Add the banner to `garleanu_pedersen.py`**

Insert as the FIRST line of the existing module docstring (immediately after the opening `"""`), so it reads:

```python
"""EXPERIMENTAL — NOT WIRED (2026-06-04).

This module is built but not connected to any production path. Its concern —
cost-aware portfolio rebalancing — is already served by the live
``rebalancing_engine.py`` (RebalancingEngine) + ``equities_value.py``. Do NOT
assume it is validated or exercised beyond its own unit test; re-verify against
the live rebalancers and add integration coverage before wiring it in.

<original docstring text continues here>
```

(Keep the original docstring body below the banner; do not delete it.)

- [ ] **Step 2: Add the banner to `model_performance.py`**

Same pattern, first lines of the module docstring:

```python
"""EXPERIMENTAL — NOT WIRED (2026-06-04).

ModelPerformanceMonitor is a SettlementBus subscriber that is never
``.subscribe()``-d. Its degradation/drift concern is already served by the live
ADWIN/PSI/conformal + ``calibration_audit`` + ``DriftGate`` stack. Note its
thresholds (min_accuracy 0.53, max_brier 0.22) are miscalibrated for the
IC-scored Equities v7 cross-sectional ranker. Do NOT wire it in without
re-verifying overlap with the live drift stack.

<original docstring text continues here>
```

- [ ] **Step 3: Add the banner to `pead_options.py`**

```python
"""EXPERIMENTAL — NOT WIRED (2026-06-04).

This module is built but not connected to any scanner/executor/CLI/systemd
path. The shipped PEAD logic lives in ``domains/equities/earnings_drift.py``
(the CAR/SUE calculator). Do NOT assume this is validated beyond its own unit
test; reconcile with ``earnings_drift.py`` before wiring it in.

<original docstring text continues here>
```

- [ ] **Step 4: Annotate the KEY_CLASSES rows**

In `docs/KEY_CLASSES.md`, edit lines 108-109:

From:
```
- `CostAwareRebalancer` — Garleanu-Pedersen 2013 cost-proportional portfolio rebalancing (`trading/garleanu_pedersen.py`)
- `PEADOptionsStrategy` — pre-earnings IV crush + post-earnings drift (SUE-driven), configurable sizing/exits (`trading/pead_options.py`)
```
To:
```
- `CostAwareRebalancer` — Garleanu-Pedersen 2013 cost-proportional portfolio rebalancing (`trading/garleanu_pedersen.py`) **(experimental, unwired — live rebalancers are `rebalancing_engine.py` + `equities_value.py`)**
- `PEADOptionsStrategy` — pre-earnings IV crush + post-earnings drift (SUE-driven), configurable sizing/exits (`trading/pead_options.py`) **(experimental, unwired — shipped PEAD logic is `domains/equities/earnings_drift.py`)**
```

- [ ] **Step 5: Verify lint, types, and imports still pass**

Run:
```bash
uv run ruff check src/sibyl/trading/garleanu_pedersen.py src/sibyl/monitoring/model_performance.py src/sibyl/trading/pead_options.py
unset VIRTUAL_ENV && uv run python -c "import sibyl.trading.garleanu_pedersen, sibyl.monitoring.model_performance, sibyl.trading.pead_options; print('import OK')"
```
Expected: ruff clean; `import OK`.

- [ ] **Step 6: Commit**

```bash
git add src/sibyl/trading/garleanu_pedersen.py src/sibyl/monitoring/model_performance.py src/sibyl/trading/pead_options.py docs/KEY_CLASSES.md
git commit -m "docs: mark garleanu_pedersen / model_performance / pead_options as experimental-unwired"
```

---

## Task 6: Kill the dead serving unit, keep the scaffold (A3)

**Files:**
- Delete: `deploy/systemd/sibyl-model-server.service`
- Modify: `deploy/README.md:185`, `deploy/SYSTEM_UNITS_TRIAGE.md:129`
- Modify: `src/sibyl/serving/__init__.py`

- [ ] **Step 1: Delete the dead unit**

Run: `git rm deploy/systemd/sibyl-model-server.service`
Expected: `rm 'deploy/systemd/sibyl-model-server.service'`.

- [ ] **Step 2: Remove the README row**

In `deploy/README.md`, delete line 185:
```
| `sibyl-model-server.service` | notify | always-on | gRPC model serving (load/predict/health) |
```

- [ ] **Step 3: Remove the SYSTEM_UNITS_TRIAGE row**

In `deploy/SYSTEM_UNITS_TRIAGE.md`, delete line 129:
```
| `sibyl-model-server.service` | gRPC model serving daemon; opt-in. |
```

- [ ] **Step 4: Add the corrective note to `serving/__init__.py`**

Append to the end of the existing module docstring in `src/sibyl/serving/__init__.py` (before the closing `"""`):

```
Status (2026-06-04): DEFERRED SCAFFOLD. This package is intentionally
incomplete — ``server.py`` has no ``__main__`` entrypoint and the proto stubs
in ``proto/`` are never generated (no committed ``*_pb2*.py``; nothing runs
``grpc_tools.protoc``). It is a placeholder for a future GPU-offload serving
path once >=5 DL experts justify it. It is NOT deferred by ADR-005 (ADR-005 §5
defers the PPO RL agent + deep-hedger NN training only). The dead
``sibyl-model-server.service`` unit (a no-op crash-loop) was removed 2026-06-04;
completing this path needs a ``__main__`` + protoc codegen + a real DL-expert
caller first.
```

- [ ] **Step 5: Verify removal + scaffold intact**

Run:
```bash
test ! -f deploy/systemd/sibyl-model-server.service && echo "unit removed"
grep -rn 'sibyl-model-server' deploy/README.md deploy/SYSTEM_UNITS_TRIAGE.md || echo "no doc refs remain"
unset VIRTUAL_ENV && uv run python -c "import sibyl.serving; print('serving imports OK')"
```
Expected: `unit removed`; `no doc refs remain`; `serving imports OK`.

- [ ] **Step 6: Commit**

```bash
git add deploy/systemd/sibyl-model-server.service deploy/README.md deploy/SYSTEM_UNITS_TRIAGE.md src/sibyl/serving/__init__.py
git commit -m "chore(serving): remove dead sibyl-model-server unit; keep scaffold + correct ADR-005 note"
```

---

## Task 7: Full local verification + push + draft PR

- [ ] **Step 1: Run the touched test suites**

Run:
```bash
unset VIRTUAL_ENV && uv run pytest \
  tests/unit/scripts/test_earnings_calendar_service.py \
  tests/unit/deploy/test_earnings_straddle_wiring.py \
  tests/unit/deploy/test_paper_pwd_guard.py -q
```
Expected: all PASS.

- [ ] **Step 2: Run the CI mirror**

Run: `just pre-push`
Expected: ruff check/format clean, mypy clean on the diff, pytest green on the diff, config validate + OpenAPI drift OK. Fix any failures before continuing.

- [ ] **Step 3: Push the branch**

Run: `git push -u origin claude/ws-a-cleanup-earnings-2026-06-04`

- [ ] **Step 4: Open a draft PR**

Run:
```bash
gh pr create --draft --title "Workstream A: cleanup 4 unwired items + activate earnings-straddle (paper)" \
  --body "$(cat <<'EOF'
Implements docs/superpowers/specs/2026-06-04-workstream-a-cleanup-earnings-design.md.

- A1: activate earnings-straddle in Alpaca paper (FMP calendar producer service+timer, dx config, dx-paper service). No OCaml change (selector already exists at main.ml:759); one-line producer ticker widening.
- A2: park garleanu_pedersen / model_performance / pead_options with EXPERIMENTAL-NOT-WIRED banners + KEY_CLASSES annotations (no deletion).
- A3: remove the dead sibyl-model-server.service (no-op crash-loop, stale paths); keep the serving scaffold + deps; correct the ADR-005 misattribution.

Paper-only; no live capital. Deploy (gmk) is a follow-up step after merge.
EOF
)"
```

- [ ] **Step 5: Watch CI to green**

Run: `gh pr checks --watch`
Expected: all checks pass. Address failures, push, re-watch.

---

## Task 8: Deploy to gmk (paper) — run only with explicit operator go-ahead

> Outward-facing + uses sudo. Do NOT run until Task 7 is green AND the operator confirms (system-scope units → require sudo on gmk; the operator provided the sudo password). Standard flow: merge first, let the post-merge hook pull, then sync units. Manual steps below if deploying directly.

- [ ] **Step 1: Sync the new system-scope units to gmk**

```bash
ssh gmk 'cd /home/sibyl/sibyl && git fetch origin && git checkout main && git pull'
# system-scope units need sudo cp + daemon-reload (user-scope sync_user_units.sh does NOT cover deploy/systemd/)
ssh gmk 'sudo cp /home/sibyl/sibyl/deploy/systemd/sibyl-earnings-calendar.service /home/sibyl/sibyl/deploy/systemd/sibyl-earnings-calendar.timer /home/sibyl/sibyl/deploy/systemd/sibyl-dx-paper-earnings-straddle.service /etc/systemd/system/ && sudo systemctl daemon-reload'
```

- [ ] **Step 2: Confirm producer/engine OS-user match (uid-guard)**

```bash
ssh gmk 'systemctl show -p User sibyl-dx-paper-iron-condor.service'   # the engine sibling
```
Expected: confirm the earnings-calendar producer runs as the SAME user (both unset User → root in system scope). If the engine runs as a specific User, add the same `User=` to `sibyl-earnings-calendar.service` and re-sync before enabling.

- [ ] **Step 3: Smoke-test the producer**

```bash
ssh gmk 'sudo systemctl start sibyl-earnings-calendar.service && cat /tmp/sibyl-dx/earnings_calendar.json | head -20'
```
Expected: JSON with `updated_at` + `earnings` array + `n_upcoming` (≥0). If `FMP_API_KEY` missing → empty array (still exit 0).

- [ ] **Step 4: Enable timer + strategy service**

```bash
ssh gmk 'sudo systemctl enable --now sibyl-earnings-calendar.timer && sudo systemctl enable --now sibyl-dx-paper-earnings-straddle.service'
```

- [ ] **Step 5: Verify the strategy is ticking and not blocked**

```bash
ssh gmk 'journalctl -u sibyl-dx-paper-earnings-straddle.service -n 40 --no-pager'
```
Expected: strategy name printed, config parsed, no parse error, no sustained `[greeks_gate] blocked` / risk-rejection spam. If the strategy's own posture is being blocked, loosen `max_abs_gamma`/`max_abs_vega` in the config (see Task 2 note), re-sync, restart.

- [ ] **Step 6: Confirm the dashboard shows the new book**

Check `https://sibyl.oldham.io` for the new `sibyl-dx-paper-earnings-straddle` per-strategy checkpoint / P&L panel.

---

## Self-Review

**Spec coverage:** A1 (producer widen=Task1, config=Task2, producer units=Task3, strategy unit=Task4, deploy=Task8) ✓; A2 (park 3 orphans + KEY_CLASSES=Task5) ✓; A3 (delete unit + scrub docs + serving note=Task6) ✓. Verification plan (Task7) + rollback (PR is paper-only; Task8 disable/remove) ✓.

**Placeholder scan:** No TBD/TODO; all code/config/unit content is complete and inline. Risk-knob values are concrete (with a documented tune-on-smoke fallback, not a placeholder).

**Type/name consistency:** `EARNINGS_UNIVERSE` (Task 1 test) and `EXPECTED_UNIVERSE` (Task 2 test) are deliberately separate constants in separate files; both equal the same 10 names and both are asserted against the same config/producer. Service/unit filenames are consistent across tasks (`sibyl-earnings-calendar.{service,timer}`, `sibyl-dx-paper-earnings-straddle.service`). Config path `configs/paper_alpaca_earnings_straddle.toml` is identical in the config, the dx unit, and both tests.
