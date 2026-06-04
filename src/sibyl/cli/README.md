# Sibyl CLI

The `sibyl` command-line interface — a single [Typer](https://typer.tiangolo.com/)
app assembled in `__init__.py` from ~34 sub-modules. The coordinator
(`__init__.py`) owns the root `app`, declares each command's signature, and
**lazily imports** the implementation (`*_impl`) from a sub-module inside the
command body. Heavy modules (pandas, torch, exchange SDKs) are therefore only
loaded when their command actually runs, keeping `sibyl --help` fast.

```
sibyl <command> [args]              # flat top-level command
sibyl <namespace> <subcommand> ...  # grouped sub-app (e.g. sibyl model list)
```

Two registration patterns live in `__init__.py`:

- **Flat commands** — `@app.command()` declares the signature; the body does
  `from sibyl.cli.<module> import <name>_impl` and delegates.
- **Sub-apps** — a `typer.Typer()` namespace built in a `*_cli.py` module and
  attached with `app.add_typer(<sub>_app, name="<namespace>")`.

## Sub-module catalog

| Module | Surface | Purpose |
|--------|---------|---------|
| `__init__.py` | root `app` | Coordinator: env bootstrap, option validators, command signatures, sub-app wiring. |
| `factory.py` | (helper, no commands) | Component factory — builds client/strategy/risk/execution/monitoring from a `SibylConfig`. Called by command impls. |
| `trading.py` | `run` `validate` `compare` `arb` `report` `soak` `flow` `prices` `execution-report` `train-ppo` `dashboard` `allocate` `version` | Core trading + reporting command implementations. |
| `training.py` | `train` `calibrate` | Training commands + all domain-specific training helpers. |
| `backtest_cli.py` | `backtest` `walk-forward` | Backtest commands + domain-specific backtest helpers. |
| `ingest_cli.py` | `ingest` | Data ingest and database load commands. |
| `fetch_data_cli.py` | `fetch-data` | Fetch market/feature data command. |
| `equities_cli.py` | `rank` `score-equities-v7` `report-equities` `freshness` | Equities v7 ranking, scoring, freshness reporting. |
| `equities_revalidate.py` | `equities` (sub-app) | `sibyl equities revalidate` — Stream 7c revalidation. |
| `score_uw_cli.py` | `score-uw-insider` `score-uw-dark-pool` `score-uw-options-flow` | Unusual Whales `FileBackedSource` scoring artifacts. |
| `score_ocaml_festina_cli.py` | `score-ocaml-vol-term` `score-ocaml-vrp` `score-ocaml-stress-headroom` | OCaml-engine-sourced Festina scoring artifacts. |
| `architect_cli.py` | `architect` | Run the autonomous supervisory architect daemon. |
| `markets_cli.py` | `markets` | List / inspect available markets. |
| `db_cli.py` | `db` (sub-app) | Migrations, diagnostics, seed (`db status` / `db migrate` / …). |
| `rec_cli.py` | `rec` (sub-app) | Recommendation queue. |
| `kill_switch_cli.py` | `kill-switches` (sub-app) | `check` / `list` / `clear` / `status`. |
| `autopilot_cli.py` | `autopilot` (sub-app) | `retrain` / `canary` / `status` — model lifecycle loop. |
| `mcp_cli.py` | `mcp` (sub-app) | Operator visibility into the MCP server surface. |
| `audit_cli.py` | `audit` (sub-app) | Health-audit framework runner. |
| `monitor_cli.py` | `monitor` (sub-app) | `check` / `status` / `reset` / `history` — paper-trading monitor. |
| `options_cli.py` | `options` (sub-app) | Options chain / overlay subcommands. |
| `festina_cli.py` | `festina` (sub-app) | Festina operating-mode loop (ADR-002). |
| `paper_cli.py` | `paper` (sub-app) | Paper-trading control. |
| `config_cli.py` | `config` (sub-app) | `show` / `validate` configuration. |
| `logs_cli.py` | `logs` (sub-app) | `signals` / `fills` / `trace` / `latency` / `query` over DuckDB trade logs. |
| `research_cli.py` | `research` (sub-app, + `queue` / `intake` nested) | Research registry, research queue, voice/photo intake. |
| `dispatch_cli.py` | `dispatch` (sub-app) | Dispatch work-queue (`enqueue` / `claim` / `complete` / …). |
| `models_cli.py` | `model` (sub-app) | Model registry (`list` / `show` / `compare` / `promote` / `tag` / `scan` / `export-json` / `feature-count`). |
| `lessons_cli.py` | `lessons` (sub-app) | Emit / inspect cross-side lessons. |
| `chatops_cli.py` | `chatops` (sub-app), `risk halt` | OpenClaw × Telegram `chat_actions` queue + risk-halt. |
| `status_cli.py` | `status` (sub-app) | Read-only Markdown summaries for Telegram (`equity` / `festina` / `risk` / `research` / `models` / `routines`). |
| `supervisor_cli.py` | `supervisor` (sub-app), `validator-outcomes` | Autonomous supervisor (`watch` / `retrain` / `digest` / `approve` / `rollback` / `outcomes` / …). |
| `copy_cli.py` | `copy` (sub-app) | Copy trader (`profile` / `clusters` / `monitor` / `leaders` / `signals` / `run`). |
| `rl_train_cli.py` | `rl-train` (sub-app) | Train the RL execution agent (PPO). |
| `kol_cli.py` | `kol` (sub-app) | KOL Twitter-sentiment monitor (`monitor` / `status`). |
| `rag_cli.py` | `rag` (standalone, not wired) | Cross-domain RAG index search/rebuild — importable, not attached to `app` by default. |

> `optimize` (`sibyl optimize …`) is a sub-app too, but it lives outside this
> package — `from sibyl.optim.cli import optim_app`.

## Top-level commands

Flat commands delegate to the modules above:

| Command | Module | What it does |
|---------|--------|--------------|
| `run` | `trading.py` | Run a strategy/domain on an exchange (or paper). |
| `validate` | `trading.py` | Validate a single signal JSON against the risk layer. |
| `train` | `training.py` | Train a domain model. |
| `calibrate` | `training.py` | Calibrate model probabilities. |
| `backtest` | `backtest_cli.py` | Run a backtest. |
| `walk-forward` | `backtest_cli.py` | Walk-forward live backtest. |
| `ingest` | `ingest_cli.py` | Ingest domain data into Postgres. |
| `fetch-data` | `fetch_data_cli.py` | Fetch market/feature data. |
| `rank` | `equities_cli.py` | Rank the equities cross-section (v7). |
| `report-equities` | `equities_cli.py` | Equities reporting. |
| `freshness` | `equities_cli.py` | Data-freshness report. |
| `score-equities-v7` | `equities_cli.py` | Emit the v7 score artifact. |
| `score-uw-{insider,dark-pool,options-flow}` | `score_uw_cli.py` | Unusual Whales scoring artifacts. |
| `score-ocaml-{vol-term,vrp,stress-headroom}` | `score_ocaml_festina_cli.py` | OCaml-sourced Festina scoring artifacts. |
| `compare` | `trading.py` | Compare strategies / runs. |
| `arb` | `trading.py` | Cross-exchange arbitrage scan. |
| `report` | `trading.py` | Trade/PnL report. |
| `soak` | `trading.py` | Soak-test a configuration. |
| `flow` | `trading.py` | Order-flow inspection. |
| `prices` | `trading.py` | Spot/price service helpers. |
| `execution-report` | `trading.py` | Execution-quality report. |
| `train-ppo` | `trading.py` | Train the PPO execution agent. |
| `dashboard` | `trading.py` | Launch the ops dashboard. |
| `allocate` | `trading.py` | Portfolio allocation. |
| `architect` | `architect_cli.py` | Run the architect daemon. |
| `markets` | `markets_cli.py` | List available markets. |
| `funding-harvest` | `__init__.py` | One-shot funding-rate harvest. |
| `put-write` | `__init__.py` | One-shot cash-secured put-write. |
| `validator-outcomes` | `supervisor_cli.py` | Validator outcome backfill. |
| `version` | `trading.py` | Print the Sibyl version. |

## Sub-app namespaces

Each namespace is its own Typer app — run `sibyl <namespace> --help` for the
full subcommand list:

```
db  rec  kill-switches  autopilot  mcp  audit  monitor  options  festina
paper  equities  optimize  config  logs  research (queue, intake)  dispatch
model  lessons  chatops  risk  status  supervisor  copy  rl-train  kol
```

## Adding a command

1. Create or pick a `*_cli.py` sub-module; put the body in a `<name>_impl`
   function (or build a `<name>_app` Typer sub-app).
2. In `__init__.py`, either declare an `@app.command()` whose body lazily
   imports and calls `<name>_impl`, or `app.add_typer(<name>_app, name=…)`.
3. Keep heavy imports inside the impl, not at module top level, so
   `sibyl --help` stays fast.
4. Add tests under `tests/unit/cli/`.
