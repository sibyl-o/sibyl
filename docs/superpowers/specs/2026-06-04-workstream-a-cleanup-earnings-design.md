# Workstream A — Cleanup of 4 Unwired Items (+ Earnings-Straddle Activation)

**Date:** 2026-06-04
**Status:** Design approved — pending spec review
**Branch:** `claude/ws-a-cleanup-earnings-2026-06-04`
**Scope:** First of four independent workstreams (A=cleanup, B=commodity/FX TSMOM, C=weather strategies, D=unified hedging). This spec covers **A only**.

## Context

A state-of-the-system audit (7-agent workflow, 2026-06-04) plus a prior in-repo dead-code audit (`docs/audits/dead-code-audit-2026-06-04.md`, 25 agents) verified four "unwired" items. Operator decisions (2026-06-04):

| Item | Decision |
|---|---|
| `earnings_calendar_service.py` chain | **Schedule + activate now** (stand up the earnings-straddle paper strategy) |
| `garleanu_pedersen.py`, `model_performance.py`, `pead_options.py` | **Park all three** (doc-only; no deletion) |
| `serving/` (gRPC) | **Kill the dead systemd unit, keep the scaffold** + correct the ADR-005 misattribution |

Key verified facts that shape the design:
- The OCaml `earnings_straddle` strategy is complete (`ocaml/lib/trading/earnings_straddle_strategy.ml`) and **already has a selector branch** in `ocaml/bin/main.ml:759-765`. **No OCaml changes are required**; the only code change is a one-line widening of the producer's default ticker list (so all 10 config instruments get earnings dates). Everything else is config + systemd units.
- The producer `scripts/earnings_calendar_service.py` fetches from FMP (`FMP_API_KEY`, already in `/etc/sibyl/env`); the Alpaca fallback is a non-functional stub, so FMP is the real path. It supports `--once` (timer) and `--interval` (daemon).
- The strategy reads three IPC feeds from `/tmp/sibyl-dx/`: `earnings_calendar.json` (our producer), options market-data, and options chain. The latter two are already produced by `sibyl-options-data.service` + `sibyl-options-chain.service`, which the live `sibyl-dx-paper-iron-condor.service` already depends on.
- `DXBridge` enforces a **strict-uid guard** on `/tmp/sibyl-dx`: the producer must write as the same OS user the OCaml engine runs as.
- gmk's `/tmp` is tmpfs (wiped on reboot), so the calendar file must be (re)produced on strategy start, not only on a daily timer.

## A1 — Activate earnings-straddle (paper, Alpaca) — *the only behavior change*

**One-line code change** (producer default ticker list); no OCaml changes. Plus three new deploy artifacts, each mirroring a live sibling.

### A1.0 — `scripts/earnings_calendar_service.py` (one-line edit)
Widen the `get_portfolio_tickers()` default list to cover all 10 config instruments — add `AMD`, `NFLX`, `CRM` to the existing defaults. (SPY/QQQ may stay in the producer's list harmlessly — they simply never match an earnings date.) This keeps the producer's fetch set ⊇ the strategy's tradable set.

### A1.1 — `configs/paper_alpaca_earnings_straddle.toml` (new)
Clone of `configs/paper_alpaca_iron_condor.toml` with:
- `[strategy] name = "earnings_straddle"`
- `[general] checkpoint_path = "data/dx_paper_alpaca_earnings_straddle_checkpoint.json"`, `ipc_dir = "/tmp/sibyl-dx"`
- `instruments = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "AMD", "NFLX", "CRM"]` — 10 liquid, weekly-optionable single names that report earnings (drop SPY/QQQ/IWM; ETFs have no single-name earnings). The producer's default ticker list is widened to match.
- `[risk] initial_balance_cents = 5000000` ($50k slice, matching `sibyl-dx-paper-iron-condor.service` so the earnings book is not starved relative to the working iron-condor service). Other risk knobs mirror iron-condor but tuned for a **long-vol** book: positive gamma/vega are expected, so caps must not reject the strategy's own posture. Concrete values finalized in the plan; the strategy itself caps `max_positions = 5` (1 long call + 1 long put each) via its OCaml `default_config`.

*Validation:* dx configs are parsed by the OCaml engine, not the Python `TraderConfig` schema, so `sibyl config validate` does not cover them. Validation = the OCaml engine successfully parsing it (a one-shot smoke run on gmk).

### A1.2 — `deploy/systemd/sibyl-dx-paper-earnings-straddle.service` (new)
Clone of `deploy/systemd/sibyl-dx-paper-iron-condor.service` with:
- `Description=Sibyl-DX OCaml derivatives engine (paper, Alpaca earnings straddle)`
- `ExecStart=… main.exe paper-alpaca -config configs/paper_alpaca_earnings_straddle.toml`
- `After=`/`Wants=` `network-online.target sibyl-options-chain.service sibyl-options-data.service` **plus** `sibyl-earnings-calendar.service` (so a fresh calendar is produced before the strategy ticks; survives reboot).
- `SyslogIdentifier=sibyl-dx-paper-earnings-straddle`, own checkpoint → per-strategy P&L attributable on the dashboard.
- Same scope/user as the iron-condor unit (so the `/tmp/sibyl-dx` uid-guard passes).

### A1.3 — `deploy/systemd/sibyl-earnings-calendar.{service,timer}` (new)
- `.service`: `Type=oneshot`, `ExecStart=… .venv/bin/python scripts/earnings_calendar_service.py --once`, `EnvironmentFile=/etc/sibyl/env` (FMP_API_KEY), `WorkingDirectory=/home/sibyl/sibyl`, `ExecStartPre=/bin/mkdir -p /tmp/sibyl-dx`, **no `PrivateTmp`** (must write the shared IPC dir — contrast `sibyl-earnings-transcripts.service`, which uses `PrivateTmp` because it writes to `data/`). Same user/scope as the dx engine for the uid-guard.
- `.timer`: daily (`OnCalendar` ~11:00 UTC pre-US-open), `Persistent=true`, `RandomizedDelaySec`. Combined with the `Wants=` from A1.2, the calendar is refreshed daily and on every strategy (re)start.

### A1 deploy steps (gmk, system scope)
`sudo cp` the 3 unit files → `sudo systemctl daemon-reload` → `systemctl enable --now sibyl-earnings-calendar.timer` + `sudo systemctl enable --now sibyl-dx-paper-earnings-straddle.service`. No OCaml rebuild (binary unchanged). Confirm the producer-vs-engine OS user match before enabling.

## A2 — Park the 3 orphan modules (doc-only, no deletion)

For each of `src/sibyl/trading/garleanu_pedersen.py`, `src/sibyl/monitoring/model_performance.py`, `src/sibyl/trading/pead_options.py`: prepend an unmissable module-docstring banner, e.g.:

```
EXPERIMENTAL — NOT WIRED (2026-06-04).
This module is built but not connected to any production path. Its concern is
already served by <live system>. Do NOT assume it is validated or exercised by
tests beyond its own unit test. Before wiring it in, re-verify against the live
implementation and add integration coverage.
```

- garleanu_pedersen → "served by `rebalancing_engine.py` (RebalancingEngine) + `equities_value.py`."
- model_performance → "served by the ADWIN/PSI/conformal/`calibration_audit`/`DriftGate` stack; its thresholds (min_accuracy 0.53) are also miscalibrated for the IC-scored Equities v7 ranker."
- pead_options → "shipped PEAD logic lives in `domains/equities/earnings_drift.py`."

Annotate `docs/KEY_CLASSES.md:108-109` rows with `(experimental, unwired)`. Leave `SESSION_LOG.md` untouched (append-only history). No code/behavior change; modules remain importable.

## A3 — Kill the dead serving unit, keep the scaffold

- **Delete** `deploy/systemd/sibyl-model-server.service` (a no-op crash-loop: `ExecStart`s `python -m sibyl.serving.server`, a module with no `__main__`; `Restart=always`; stale Mac paths `User=dro` / `/home/dro/...`; guarded only by a `StartLimitBurst` added in a 2026-05-21 audit when it was noticed).
- Scrub its rows in `deploy/README.md` and `deploy/SYSTEM_UNITS_TRIAGE.md`.
- Add a one-line corrective note to `src/sibyl/serving/__init__.py`: serving/ is a **deferred scaffold** (no `__main__`, ungenerated proto stubs) gated on a future ≥5-DL-expert serving need — **not** deferred by ADR-005 (ADR-005 §5 defers PPO RL + deep-hedger NN training only).
- **Keep** the `serving/` module, the `serving` pyproject extra, and `grpcio`/`grpcio-tools`/`protobuf` (operator-confirmed: scaffold stays).
- *Deploy:* if the unit was ever enabled on gmk, `sudo systemctl disable --now sibyl-model-server.service` (likely never enabled — stale paths).

## Out of scope
- The broader dead-code audit (~27 deletes + ~50 archives) — separate pass if desired.
- Activating any other dormant strategy (covered in workstreams B/C/D).
- Any live-money trading. A1 is paper-only.
- Deleting the serving/ stack or its deps (operator chose keep-scaffold).

## Verification plan
- **A1:** `ruff`/`mypy`/`pytest` pass after the one-line producer edit (and add/adjust a unit test asserting the 10 default tickers if the producer has one). No OCaml changes → no `dune build` needed. On gmk: oneshot the producer (`earnings_calendar_service.py --once`) → confirm `/tmp/sibyl-dx/earnings_calendar.json` written with `n_upcoming ≥ 0` and the 10 names represented when they have upcoming earnings; start the dx service → confirm it parses the config and ticks (journal shows strategy name + no parse error); confirm the dashboard shows the new per-strategy checkpoint. Verify producer/engine OS-user match (uid-guard).
- **A2:** `ruff`/`mypy` pass (docstring-only); modules still import; their existing unit tests still pass.
- **A3:** repo grep shows no remaining live reference to `sibyl-model-server` except intentional history; `python -c "import sibyl.serving"` still succeeds (scaffold intact).
- Run `just pre-push` before pushing (CI mirror).

## Rollback
- A1: `systemctl disable --now` the two units + delete the 3 files (paper-only, no real positions).
- A2: revert the docstring/doc edits.
- A3: restore the unit file from git.

## Open questions
None blocking. Risk-knob final values for A1.1 to be set in the implementation plan (mirroring iron-condor, adjusted for long-vol posture).
