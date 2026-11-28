"""
Sibyl CLI -- command-line interface for the prediction market trading system.

Commands:
    sibyl run --strategy directional --domain nfl --paper
    sibyl run --strategy arbitrage --exchange kalshi
    sibyl monitor --dashboard
    sibyl validate --signal <json>
    sibyl config --show
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from sibyl.constants import IPC_BASE_DIR


def _bootstrap_env() -> None:
    """Load .env into os.environ early so all commands can read credentials.

    In test mode (SIBYL_TEST_MODE=1), only DB_* keys are injected to
    prevent contamination (e.g. ANTHROPIC_API_KEY leaking into tests
    that assert heuristic fallback when LLM is unavailable).
    """
    env_file = Path(__file__).resolve().parents[3] / ".env"
    test_mode = os.environ.get("SIBYL_TEST_MODE") == "1"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k not in os.environ:
                    if test_mode and not k.startswith("DB_"):
                        continue
                    os.environ[k] = v


_bootstrap_env()


def _validate_exchange_credentials(exchange: str) -> None:
    """Validate that required exchange credentials are present.

    Raises typer.Exit(1) with actionable error if credentials are missing.
    """
    if exchange == "kalshi":
        key_id = os.environ.get("KALSHI_KEY_ID", "")
        private_key = os.environ.get("KALSHI_PRIVATE_KEY", "")
        if not key_id or not private_key:
            console.print("[red]Missing Kalshi credentials.[/]")
            if not key_id:
                console.print("  Set KALSHI_KEY_ID environment variable")
            if not private_key:
                console.print("  Set KALSHI_PRIVATE_KEY environment variable")
            raise typer.Exit(1)

    elif exchange == "polymarket":
        missing = []
        for var in (
            "POLYMARKET_API_KEY",
            "POLYMARKET_API_SECRET",
            "POLYMARKET_PASSPHRASE",
            "POLYMARKET_ADDRESS",
        ):
            if not os.environ.get(var, ""):
                missing.append(var)
        if missing:
            console.print("[red]Missing Polymarket credentials.[/]")
            for var in missing:
                console.print(f"  Set {var} environment variable")
            console.print("[dim]See docs/runbooks/polymarket_setup.md for setup guide.[/]")
            raise typer.Exit(1)

        # Validate address format
        address = os.environ.get("POLYMARKET_ADDRESS", "")
        if not address.startswith("0x") or len(address) != 42:
            console.print(
                f"[red]Invalid POLYMARKET_ADDRESS: {address!r}[/]\n"
                "  Must be a 42-character hex address starting with 0x"
            )
            raise typer.Exit(1)


app = typer.Typer(
    name="sibyl",
    help="Sibyl — domain-agnostic prediction market trading system",
    no_args_is_help=True,
)
console = Console()

# Valid option values for CLI validation
VALID_DOMAINS = ("nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures")
VALID_EXCHANGES = ("kalshi", "polymarket", "alpaca", "kraken", "ibkr", "public", "paper")
VALID_STRATEGIES = (
    "directional",
    "market_maker",
    "hybrid",
    "arbitrage",
    "stat_arb",
    "cross_exchange_arb",
    "longshot_fader",
    "mean_reversion",
    "microarb",
    "vrp_harvest",
    # ADR-003 Phase 1 — TSMOM futures overlay. PR #153 wired the factory
    # branches in cli/factory.py (create_domain_plugin + create_strategy)
    # but missed adding "futures" here, so the CLI validator rejected
    # `sibyl run --strategy futures --domain futures` before reaching the
    # factory. sibyl-paper-futures.service restart-stormed 2267 times
    # before this was caught (2026-05-18).
    "futures",
    # Weather domain strategies: an ensemble of 4 plus its 4 components.
    # create_strategy() in cli/factory.py builds each; the CLI validator
    # must accept them or `sibyl run --strategy weather_ensemble` is
    # rejected before reaching the factory (same class of bug as "futures"
    # above).
    "weather_ensemble",
    "cycle_sniper",
    "hrrr_override",
    # Listed but REFUSED by create_strategy (fail closed, #2466): kept here so
    # a run that asks for it gets the factory's reason, not "invalid strategy".
    "tail_harvester",
    "pair_trader",
    "precip_timing",
)


def _validate_option(value: str, valid: tuple[str, ...], label: str) -> None:
    """Validate a CLI option against a set of allowed values."""
    if value and value not in valid:
        valid_list = ", ".join(valid)
        console.print(
            f"[red]Invalid {label}: [bold]{value}[/bold][/]\n  Valid options: {valid_list}"
        )
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# Top-level commands — bodies delegated to sub-modules
# ---------------------------------------------------------------------------


@app.command()
def run(
    strategy: str = typer.Option(
        "directional",
        help="Strategy: directional, arbitrage, stat_arb, market_maker, hybrid",
    ),
    domain: str = typer.Option("", help="Domain plugin to use (default: from config or 'nfl')"),
    exchange: str = typer.Option("kalshi", help="Exchange to trade on"),
    paper: bool = typer.Option(True, help="Paper trading mode (simulated)"),
    config: str | None = typer.Option(None, help="Path to config file"),
    log_level: str = typer.Option("INFO", "--log-level", help="Log level (DEBUG/INFO/WARNING)"),
    log_format: str | None = typer.Option(
        None,
        "--log-format",
        help="Log format: json or pretty (auto-detect if omitted)",
    ),
    streaming: bool = typer.Option(
        False,
        "--streaming",
        help="Enable WebSocket streaming (real-time ticks, reduced polling)",
    ),
    ppo_tuner: bool = typer.Option(
        False,
        "--ppo-tuner",
        help="Enable PPO strategy tuner (RL parameter adjustment)",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help=(
            "Skip confirmation prompt (for headless/systemd). "
            "For LIVE mode, ALSO requires --i-mean-it."
        ),
    ),
    i_mean_it: bool = typer.Option(
        False,
        "--i-mean-it",
        help=(
            "Required alongside --yes for LIVE mode. Two-flag gate prevents accidental "
            "live order routing from a stray --yes (e.g. CI job, shell history)."
        ),
    ),
) -> None:
    """Run a trading strategy."""
    from sibyl.cli.trading import run_impl

    run_impl(
        strategy,
        domain,
        exchange,
        paper,
        config,
        log_level,
        log_format,
        streaming,
        ppo_tuner,
        yes,
        i_mean_it,
    )


@app.command()
def validate(
    signal_json: str = typer.Argument(help="Signal as JSON string"),
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
    """Validate a trading signal through the risk pipeline."""
    from sibyl.cli.trading import validate_impl

    validate_impl(signal_json, config)


@app.command()
def ingest(
    domain: str = typer.Argument(help="Domain (nfl)"),
    source: str = typer.Argument(
        help="Data source: pbp, schedule, injuries, tracking, bulk, "
        "odds, odds-backfill, scores, qbr, qbr-history, "
        "coaching, coaching-staff, news, all",
    ),
    season: int | None = typer.Option(None, help="Season year (default: current)"),
    week: int | None = typer.Option(None, help="Week number (for odds/scores/qbr)"),
    seasons: str | None = typer.Option(None, help="Comma-separated seasons (for bulk ingesters)"),
    start_season: int | None = typer.Option(
        None,
        help="Start season (for backfill/coaching-staff)",
    ),
    end_season: int | None = typer.Option(None, help="End season (for backfill/coaching-staff)"),
    backfill: bool = typer.Option(False, help="Backfill mode for QBR/news (all weeks in range)"),
    tickers: str | None = typer.Option(None, help="Comma-separated stock tickers (equities only)"),
    lookback_days: int = typer.Option(
        1100,
        "--lookback-days",
        help="Price lookback in days (equities, 2500=~10yr)",
    ),
    include_boxscores: bool = typer.Option(False, help="Include per-game boxscores (MLB only)"),
    include_statcast: bool = typer.Option(
        False,
        help="Include Statcast batting/pitching (MLB only)",
    ),
) -> None:
    """Ingest data for a domain."""
    from sibyl.cli.ingest_cli import ingest_impl

    ingest_impl(
        domain,
        source,
        season,
        week,
        seasons,
        start_season,
        end_season,
        backfill,
        tickers,
        lookback_days,
        include_boxscores,
        include_statcast,
    )


# `sibyl db` is now a Typer sub-app — see src/sibyl/cli/db_cli.py.
# Migrations + diagnostics + seed live there. The legacy NFL schema
# helper is rehomed at `sibyl db nfl-init` for back-compat.
from sibyl.cli.db_cli import db_app  # noqa: E402 — sub-app registration after `app` is defined

app.add_typer(db_app, name="db")

# Recommendation queue: Sibyl emits trade proposals to Slack, operator
# reviews + approves via `sibyl rec approve <id>`. Per the 2026-04-24
# hail-mary architecture (research consensus: semi-automated > fully
# automated for a retail operator in a taxable account).
from sibyl.cli.rec_cli import rec_app  # noqa: E402

app.add_typer(rec_app, name="rec")

# Kill-switch automation: monitors per-strategy DD, writes halt files
# orchestrators check at startup, alerts Slack on trip.
from sibyl.cli.kill_switch_cli import kill_switch_app  # noqa: E402

app.add_typer(kill_switch_app, name="kill-switches")

# Walk-forward retraining autopilot: weekly retrain + head-to-head
# backtest + shadow promotion + canary → production gate.
from sibyl.cli.autopilot_cli import autopilot_app  # noqa: E402

app.add_typer(autopilot_app, name="autopilot")

# `sibyl mcp` — operator visibility into the MCP server surface (list,
# smoke, coverage). Lets you see what the agent will see without spawning
# an OpenClaw/Claude session.
from sibyl.cli.mcp_cli import mcp_app  # noqa: E402

app.add_typer(mcp_app, name="mcp")

# Audit sub-app — pipeline + dashboard audits backed by sibyl/auditing/.
from sibyl.cli.audit_cli import audit_app  # noqa: E402

app.add_typer(audit_app, name="audit")

# Doctor sub-app — read-only interrogation of the LIVE system, backed by
# sibyl/doctor/. Distinct from `audit`, which checks the repo and config for
# drift: doctor asks the running fleet and the live data what is true right now.
from sibyl.cli.doctor_cli import doctor_app  # noqa: E402

app.add_typer(doctor_app, name="doctor")


@app.command("funding-harvest")
def funding_harvest_run_once(
    dry_run: bool = typer.Option(False, "--dry-run"),
    equity_usd: float = typer.Option(100_000.0, "--equity-usd"),
) -> None:
    """Run one cycle of the funding-rate-arbitrage orchestrator (Track A).

    Emits a Slack recommendation for each OPEN/CLOSE decision. Operator
    approves via ``sibyl rec approve <id>``. Paper-only until live
    broker routing is wired.

    If BYBIT_API_KEY/SECRET are missing the command exits 0 with a
    clear message so a systemd timer doesn't loop on missing config.
    """
    import os

    if not os.environ.get("BYBIT_API_KEY"):
        typer.echo(
            "[funding-harvest] skipped: BYBIT_API_KEY not set in /etc/sibyl/env. "
            "Configure Bybit credentials (testnet fine) before this track "
            "can emit recommendations."
        )
        return

    from sibyl.trading.funding_orchestrator import run_once_sync

    report = run_once_sync(dry_run=dry_run, account_equity_usd=equity_usd)
    typer.echo(report)


@app.command("put-write")
def put_write_run_once(
    dry_run: bool = typer.Option(False, "--dry-run"),
    bankroll_usd: float = typer.Option(100_000.0, "--bankroll-usd"),
    force_monday: bool = typer.Option(
        False,
        "--force-monday",
        help="Bypass the Monday-only entry gate (operator demo / first-rec verify).",
    ),
    vix_override: float = typer.Option(
        0.0, "--vix", help="Pin VIX (0 = auto-read from regime IPC)."
    ),
) -> None:
    """Run one cycle of the SPX/SPY put-write orchestrator (Track B).

    Evaluates the regime gate (VIX/VVIX/drawdown), picks a 30-DTE put
    near the target delta, emits a Slack recommendation. Operator
    approves. Paper-only until IBKR SPAN margin is live.

    --force-monday lets the operator see a live rec on any weekday
    without waiting for the Monday 10:00 CT window — handy for first-
    run verification. --vix overrides the IPC regime read when stale.
    """
    from datetime import UTC, datetime, timedelta

    from sibyl.trading.put_write_orchestrator import (
        RegimeInput,
        _load_regime_input,
        run_once_sync,
    )

    regime_override = None
    if force_monday or vix_override:
        base = _load_regime_input()
        if force_monday:
            now = datetime.now(UTC)
            offset = now.weekday()  # Mon=0
            as_of = now if offset == 0 else now - timedelta(days=offset)
        else:
            as_of = base.as_of
        regime_override = RegimeInput(
            vix=vix_override if vix_override else base.vix,
            vvix_trend_up_days=base.vvix_trend_up_days,
            realized_drawdown_pct=base.realized_drawdown_pct,
            as_of=as_of,
        )

    report = run_once_sync(dry_run=dry_run, bankroll_usd=bankroll_usd, regime=regime_override)
    typer.echo(report)


@app.command("basis-harvest")
def basis_harvest_run_once(
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Run one basis_harvest cycle (US-legal CME cash-and-carry, PAPER sleeve).

    Fail-closed: any missing input (IBKR gateway, Kraken book, BRR, DTB3,
    fee config) yields a skipped cycle, never a fabricated fill.

    Exit codes (house convention: 2 = detected, 1 = broken): exits 2 AFTER
    completing the cycle when the skip-streak dead-man trips — the streak of
    consecutive ERROR-skip cycles reaches deadman_error_skip_threshold — so
    the failed oneshot is the alert the unit-liveness pipeline picks up
    (journal marker: BASIS_HARVEST_DEADMAN).
    """
    from sibyl.trading.basis.orchestrator import run_once_sync

    report = run_once_sync(dry_run=dry_run)
    typer.echo(report)
    if report.get("deadman_tripped"):
        raise typer.Exit(2)


def _iso_date_option(value: str | None) -> str | None:
    """A strict YYYY-MM-DD calendar date, or None (the option was not given).

    ``date.fromisoformat`` alone also accepts ``20250930``; the regex holds the
    format to the one the re-measure driver derives and records.
    """
    if value is None:
        return None
    import re
    from datetime import date

    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(value)
        date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{value!r} is not a calendar date in YYYY-MM-DD form") from None
    return value


@app.command()
def train(
    domain: str = typer.Argument(
        "nfl", help="Domain to train (nfl, crypto, mlb, nhl, weather, equities, economics)"
    ),
    seasons: str | None = typer.Option(
        None,
        help=(
            "Comma-separated training/validation seasons (NFL/MLB/NHL). "
            "Defaults to the last 5 calendar years through the current year so "
            "retrains scheduled across season boundaries pick up the latest "
            "data automatically."
        ),
    ),
    val_season: int | None = typer.Option(
        None,
        help=(
            "Validation season/year (temporal holdout). "
            "Defaults to the current calendar year so retrains scheduled "
            "across season boundaries advance their cutoff automatically. "
            "Crypto: ignored if --val-window-days is set."
        ),
    ),
    val_window_days: int | None = typer.Option(
        None,
        "--val-window-days",
        help=(
            "Crypto only: rolling validation window in days from now. "
            "When set, train uses everything before (today − N days), val uses last N days. "
            "Lets continuous retrains incorporate new data each run instead of "
            "freezing at year boundaries."
        ),
    ),
    val_years: int | None = typer.Option(
        None,
        "--val-years",
        min=1,
        help=(
            "Equities only: the validation window in years (default: the trainer's, 1). "
            "At --horizon 252 the val->test purge needs >= 3: the 353-day embargo covers "
            "the whole 1-year window (#2185), so 1 and 2 refuse with PurgeInfeasibleError. "
            "A recipe change; a challenger trained with it is judged by the gate, never "
            "promoted by this flag."
        ),
    ),
    seed: int | None = typer.Option(
        None,
        "--seed",
        min=0,
        help=(
            "Equities only: the seed for every stochastic fit (EquitiesTrainerConfig."
            "random_state; default: the trainer's, 42). For K-seed measurements."
        ),
    ),
    equities_data_dir: str | None = typer.Option(
        None,
        "--equities-data-dir",
        help=(
            "Equities only: the store the trainer reads (default: the trainer's, "
            "data/equities). Point it at a frozen copy for a repeatable measurement. "
            "(--data-dir is the crypto store.)"
        ),
    ),
    data_end_date: str | None = typer.Option(
        None,
        "--data-end-date",
        callback=_iso_date_option,
        help=(
            "Equities only, YYYY-MM-DD: clip the (ticker, date) panel to date <= this "
            "before any split (default: none, all history)."
        ),
    ),
    lgbm_deterministic: bool = typer.Option(
        False,
        "--lgbm-deterministic",
        help=(
            "Equities only: LightGBM deterministic=True (+force_row_wise), so a "
            "same-seed rerun on the same data is not a fresh draw. Off by default."
        ),
    ),
    window_purge: bool = typer.Option(
        False,
        "--window-purge",
        help=(
            "Equities only (refused for any other target): the window-level walk-forward "
            "purge (split_algorithm window_purge_v1). The whole validation window ends E "
            "= 370 days before the test window (the longest 252-bar span on gmk's SPY "
            "calendar). Every row whose effective label end (the latest label end on "
            "its date, since targets are ranked per date across tickers) is at or "
            "after the next window's start is dropped too (a ticker with missing bars "
            "spans longer). CPCV/PBO folds still purge on E only. A "
            "--horizon or --horizons entry above 252 is refused. A different split from "
            "the default, not comparable to a bar measured without it. Off by default."
        ),
    ),
    no_register: bool = typer.Option(
        False,
        "--no-register",
        help=(
            "Equities only: do not register the trained model in the registry "
            "(research draws, e.g. a K-seed re-measure). Default: register."
        ),
    ),
    output: str | None = typer.Option(None, help="Output directory for model artifacts"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    mlflow: bool = typer.Option(False, "--mlflow", help="Enable MLflow experiment tracking"),
    experiment: str = typer.Option("sibyl-training", help="MLflow experiment name"),
    tune: bool = typer.Option(False, "--tune", help="Run hyperparameter grid search"),
    include_fg: bool = typer.Option(
        False,
        "--include-fg",
        help="Include Fear & Greed features (crypto)",
    ),
    use_boruta: bool = typer.Option(
        False, "--boruta", help="BorutaSHAP feature selection (crypto)"
    ),
    use_rfe_stability: bool = typer.Option(
        False,
        "--rfe-stability",
        help="RFE stability selection (crypto)",
    ),
    denoise: bool = typer.Option(
        False,
        "--denoise",
        help="Savitzky-Golay feature denoising (crypto)",
    ),
    compute_pbo: bool = typer.Option(
        False,
        "--pbo",
        help="Compute CPCV Probability of Backtest Overfit (crypto)",
    ),
    use_target_perm: bool = typer.Option(
        False,
        "--target-perm",
        help="Target permutation feature pruning (crypto)",
    ),
    use_frac_diff: bool = typer.Option(
        False,
        "--frac-diff",
        help="Fractional differencing for stationarity (De Prado AFML Ch.5, crypto)",
    ),
    regime_moe: bool = typer.Option(
        False,
        "--regime-moe",
        help="Train per-regime CatBoost meta-stackers (crypto)",
    ),
    regime_conformal: bool = typer.Option(
        False,
        "--regime-conformal",
        help="Train per-regime conformal predictors (crypto)",
    ),
    sample_uniqueness: bool = typer.Option(
        False,
        "--sample-uniqueness",
        help="De Prado AFML sample uniqueness weights (crypto)",
    ),
    cusum_features: bool = typer.Option(
        False,
        "--cusum-features",
        help="Include CUSUM structural break features (crypto)",
    ),
    tail_augment: bool = typer.Option(
        False,
        "--tail-augment",
        help="TailGAN synthetic tail-risk augmentation (crypto, requires torch)",
    ),
    use_tft: bool = typer.Option(
        False,
        "--tft",
        help="Train TFT ensemble expert (crypto, requires torch)",
    ),
    use_chronos: bool = typer.Option(
        False,
        "--chronos",
        help="Train ChronosLite Transformer expert (crypto, requires torch)",
    ),
    use_neural_regime: bool = typer.Option(
        False,
        "--neural-regime",
        help="Train NeuralRegimeDetector via HMM distillation (crypto, requires torch)",
    ),
    use_itransformer: bool = typer.Option(
        False,
        "--itransformer",
        help="Train iTransformer ensemble expert (crypto, requires torch)",
    ),
    use_patch_tst: bool = typer.Option(
        False,
        "--patch-tst",
        help="Train PatchTST ensemble expert (crypto, requires torch)",
    ),
    use_mamba: bool = typer.Option(
        False,
        "--mamba",
        help="Train Mamba SSM ensemble expert (crypto, requires torch)",
    ),
    use_kan: bool = typer.Option(
        False,
        "--kan",
        help="Train KAN ensemble expert (crypto, requires torch)",
    ),
    use_diffusion: bool = typer.Option(
        False,
        "--diffusion",
        help="Train Diffusion (TimeGrad) ensemble expert (crypto, requires torch)",
    ),
    use_transformer_xl: bool = typer.Option(
        False,
        "--transformer-xl",
        help="Train Transformer-XL ensemble expert (crypto, requires torch)",
    ),
    use_fincast: bool = typer.Option(
        False,
        "--fincast",
        help="Train FinCast foundation model expert (crypto, requires torch)",
    ),
    use_gnn: bool = typer.Option(
        False,
        "--gnn",
        help="Train GNN cross-asset expert (crypto, requires torch)",
    ),
    use_wavenet: bool = typer.Option(
        False,
        "--wavenet",
        help="Train WaveNet ensemble expert (crypto, requires torch)",
    ),
    use_neural_stacker: bool = typer.Option(
        False,
        "--neural-stacker",
        help="Use MLP neural stacker instead of Dirichlet (crypto)",
    ),
    use_pretrain: bool = typer.Option(
        False,
        "--pretrain",
        help="Self-supervised MAE pretraining before DL experts (crypto)",
    ),
    pretrain_only: bool = typer.Option(
        False,
        "--pretrain-only",
        help=(
            "Run ONLY the MAE pretrain step + save encoder, then return. "
            "Skips XGBoost / stacker / DL expert training. Used by the "
            "daily sibyl-pretrain-{crypto,equities}.timer so the encoder "
            "refreshes without triggering a full retrain. For crypto, "
            "implies --pretrain. For equities, dispatches to the "
            "EquityMAEPretrainer (domains/equities/pretrainer.py)."
        ),
    ),
    target_mode: str = typer.Option(
        "outcome",
        "--target-mode",
        help="Target: outcome (P>K), edge_residual (label-bs), "
        "edge_class (|residual|>15c), directional (return>0)",
    ),
    nan_filter: bool = typer.Option(
        False,
        "--nan-filter",
        help="Pre-filter features with <5%% availability before selection (crypto)",
    ),
    use_consensus: bool = typer.Option(
        False,
        "--consensus",
        help="Consensus feature selector (N=10 models, rank-based voting) (crypto)",
    ),
    use_mev_features: bool = typer.Option(
        False,
        "--use-mev-features",
        help=(
            "Crypto Pillar-5 lever — hydrate MEV/DEX features from "
            "data/crypto/mev_dex.parquet (5 features: sandwich/liquidation "
            "shares, MEV/DEX z-scores, TVL pct change). Off by default; "
            "v16b production retrains stay byte-identical."
        ),
    ),
    v6: bool = typer.Option(
        False,
        "--v6",
        help="Use v6 structural alpha (multi-horizon, residuals, peers) (equities)",
    ),
    universe_file: str | None = typer.Option(
        None,
        "--universe-file",
        help="Path to fixed ticker universe file (equities, one ticker per line)",
    ),
    feature_allowlist_file: str | None = typer.Option(
        None,
        "--feature-allowlist-file",
        help=(
            "Path to feature allowlist file (equities: one feature per line; "
            "nfl: JSON array or one per line, e.g. a model dir's feature_names.json)"
        ),
    ),
    min_feature_importance: float = typer.Option(
        0.005,
        "--min-feature-importance",
        help=(
            "CV importance-pruning threshold (nfl only; 0 disables pruning — "
            "required for an exact feature-allowlist pin, e.g. the ADR-024 "
            "LF-v4 rebaseline)"
        ),
    ),
    bayesian: bool = typer.Option(
        False,
        "--bayesian",
        help="Train Bayesian expert via R/Stan (requires R + cmdstanr)",
    ),
    bayesian_test: bool = typer.Option(
        False,
        "--bayesian-test",
        help="Run Bayesian training in test mode (synthetic data, fast)",
    ),
    horizon: int = typer.Option(
        21,
        "--horizon",
        help="Target horizon in trading days (equities, default 21 = 1 month)",
    ),
    ranker: str = typer.Option(
        "xgboost",
        "--ranker",
        help="Model type: xgboost (default) or lambdarank (equities)",
    ),
    preset: str = typer.Option(
        "",
        "--preset",
        help="Config preset: 'value' for buy-and-hold value investing (equities)",
    ),
    expanding: bool = typer.Option(
        False,
        "--expanding",
        help="Expanding window training (use all history, equities)",
    ),
    causal: bool = typer.Option(
        False,
        "--causal",
        help="Post-Boruta causal feature selection via PC algorithm (equities)",
    ),
    multi_horizon: bool = typer.Option(
        False,
        "--multi-horizon",
        help="Train 63d+126d+252d ensemble (equities)",
    ),
    horizons: str | None = typer.Option(
        None,
        "--horizons",
        help=(
            "Equities — comma-separated trading-day horizons to train as sibling "
            "models, e.g. '21,42,63,84,175,252'. Implies --multi-horizon and "
            "overrides the heuristic sibling set."
        ),
    ),
    quality_gate: float = typer.Option(
        0.0,
        "--quality-gate",
        help="Exclude bottom N%% on quality_composite before ranking (equities, AQR: 0.20)",
    ),
    residualize_target: bool = typer.Option(
        False,
        "--residualize-target",
        help=(
            "Equities v8 lever — regress raw alpha on FF5+Mom factor returns "
            "and train against the residual. Forwarded as v8_alpha_preset "
            "override when --preset v8 is set."
        ),
    ),
    rank_normalize: bool = typer.Option(
        False,
        "--rank-normalize",
        help=(
            "Equities v8 lever — replace each feature with its cross-sectional "
            "rank percentile per date. Forwarded as v8_alpha_preset override."
        ),
    ),
    use_meta_features: bool = typer.Option(
        False,
        "--use-meta-features",
        help=(
            "Equities v8 lever — augment top-N features with z-score / "
            "trend / rolling-cov meta-features. Forwarded as v8_alpha_preset "
            "override."
        ),
    ),
) -> None:
    """Train prediction models for a domain."""
    from sibyl.cli.training import train_impl

    train_impl(
        domain,
        seasons,
        val_season,
        output,
        data_dir,
        mlflow,
        experiment,
        tune,
        include_fg,
        use_boruta,
        use_rfe_stability,
        denoise,
        compute_pbo,
        use_target_perm,
        use_frac_diff,
        regime_moe,
        regime_conformal,
        sample_uniqueness,
        cusum_features,
        tail_augment,
        use_tft,
        use_chronos,
        use_neural_regime,
        use_itransformer,
        use_patch_tst,
        use_mamba,
        use_kan,
        use_diffusion,
        use_transformer_xl,
        use_fincast,
        use_gnn,
        use_wavenet,
        use_neural_stacker,
        use_pretrain,
        pretrain_only,
        target_mode,
        nan_filter,
        use_consensus,
        v6,
        universe_file,
        feature_allowlist_file,
        bayesian,
        bayesian_test,
        horizon,
        ranker,
        preset,
        expanding,
        causal,
        multi_horizon,
        quality_gate,
        val_window_days=val_window_days,
        val_years=val_years,
        seed=seed,
        equities_data_dir=equities_data_dir,
        data_end_date=data_end_date,
        lgbm_deterministic=lgbm_deterministic,
        window_purge=window_purge,
        no_register=no_register,
        residualize_target=residualize_target,
        rank_normalize=rank_normalize,
        use_meta_features=use_meta_features,
        use_mev_features=use_mev_features,
        min_feature_importance=min_feature_importance,
        horizons=horizons,
    )


@app.command()
def backtest(
    domain: str = typer.Argument("crypto", help="Domain to backtest"),
    start_year: int = typer.Option(2022, help="Start year for backtest"),
    end_year: int = typer.Option(2025, help="End year for backtest"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    train_start: int = typer.Option(2022, help="First training season (NFL/MLB/NHL)"),
    cost: int = typer.Option(4, "--cost", help="Round-trip cost in cents (Kalshi=4, Polymarket=2)"),
    model: str = typer.Option("models/equities_v1", "--model", help="Model directory (equities)"),
    benchmark: str = typer.Option("VTI", "--benchmark", help="Benchmark ticker (equities)"),
    top: int = typer.Option(20, "--top", help="Top N stocks (equities)"),
    rebalance_days: int = typer.Option(
        63,
        "--rebalance-days",
        help="Rebalance frequency in trading days (equities, 63=quarterly)",
    ),
    start_date: str | None = typer.Option(None, "--start", help="Start date YYYY-MM-DD (equities)"),
    end_date: str | None = typer.Option(None, "--end", help="End date YYYY-MM-DD (equities)"),
    conviction: bool = typer.Option(
        False,
        "--conviction",
        help="Score-weighted sizing instead of equal-weight (equities)",
    ),
    use_regime: bool = typer.Option(
        False,
        "--regime",
        help="Regime-conditional exposure: reduce in bear markets (equities)",
    ),
) -> None:
    """Run walk-forward backtests for a domain."""
    from sibyl.cli.backtest_cli import backtest_impl

    backtest_impl(
        domain,
        start_year,
        end_year,
        data_dir,
        train_start,
        cost,
        model,
        benchmark,
        top,
        rebalance_days,
        start_date,
        end_date,
        conviction,
        use_regime,
    )


@app.command(name="walk-forward")
def walk_forward(
    domain: str = typer.Argument("crypto", help="Domain to backtest"),
    model_dir: str = typer.Option(
        "models/crypto_v16b", "--model", help="Path to trained model directory"
    ),
    start: str = typer.Option("2026-01-01", "--start", help="Start date YYYY-MM-DD"),
    end: str = typer.Option("2026-04-01", "--end", help="End date YYYY-MM-DD"),
    capital: int = typer.Option(
        10_000, "--capital", help="Initial capital in cents (10000 = $100)"
    ),
    cost: int = typer.Option(1, "--cost", help="Slippage per side in cents"),
    data_dir: str = typer.Option("", "--data-dir", help="Data directory (auto if empty)"),
    min_edge: int = typer.Option(3, "--min-edge", help="Minimum edge in cents"),
    kelly_cap: float = typer.Option(0.25, "--kelly-cap", help="Kelly fraction cap"),
    rebalance_days: int = typer.Option(1, "--rebalance-days", help="Rebalance interval in days"),
) -> None:
    """Run walk-forward backtest using production code (Strategy, Risk, Executor, PnL)."""
    from sibyl.cli.backtest_cli import walk_forward_impl

    walk_forward_impl(
        domain, model_dir, start, end, capital, cost, data_dir, min_edge, kelly_cap, rebalance_days
    )


@app.command()
def calibrate(
    domain: str = typer.Argument("crypto", help="Domain to audit"),
    output: str | None = typer.Option(
        None,
        "-o",
        "--output",
        help="Save audit JSON for regime gate loading",
    ),
    bins: int = typer.Option(10, help="Number of calibration bins"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    start_year: int = typer.Option(2022, help="Backtest start year"),
    end_year: int = typer.Option(2025, help="Backtest end year"),
) -> None:
    """Run calibration audit on backtest predictions for a domain."""
    from sibyl.cli.training import calibrate_impl

    calibrate_impl(domain, output, bins, data_dir, start_year, end_year)


@app.command()
def rank(
    model_dir: str = typer.Option(
        "models/equities_v1", "--model", help="Path to trained equities model"
    ),
    top: int = typer.Option(20, "--top", help="Number of top stocks to show"),
    min_piotroski: int = typer.Option(5, "--min-piotroski", help="Minimum Piotroski F-score"),
    min_altman_z: float = typer.Option(2.0, "--min-altman-z", help="Minimum Altman Z-score"),
    max_sector_pct: float = typer.Option(0.25, "--max-sector-pct", help="Max sector weight"),
    theme: str = typer.Option("", "--theme", help="Theme boost: semis, defense, energy, pharma"),
    include_adrs: bool = typer.Option(
        False, "--include-adrs", help="Include ADR large-cap tickers"
    ),
) -> None:
    """Rank equities by model score for value investing buy list."""
    from sibyl.cli.equities_cli import rank_impl

    rank_impl(model_dir, top, min_piotroski, min_altman_z, max_sector_pct, theme, include_adrs)


_UW_STUB_HELP = (
    "Write synthetic scores instead of hitting the UW API — for offline "
    "development / wiring tests. Deterministic per-ticker."
)
_UW_CONCURRENCY_HELP = (
    "Max concurrent UW API requests (live mode only). Keep modest to respect UW rate limits."
)


@app.command(name="score-uw-insider")
def score_uw_insider(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_UW_STUB_HELP),
    concurrency: int = typer.Option(5, "--concurrency", help=_UW_CONCURRENCY_HELP),
    min_interval_ms: int = typer.Option(
        500,
        "--min-interval-ms",
        help="Min delay per UW request inside a concurrency slot (ms). "
        "At default, steady rate = concurrency/0.5s. Raise for free tiers.",
    ),
) -> None:
    """Score universe with UW insider net-buy-value for Festina artifact."""
    from sibyl.cli.score_uw_cli import score_uw_insider_impl

    score_uw_insider_impl(universe_file, out, stub, concurrency, min_interval_ms)


@app.command(name="score-uw-dark-pool")
def score_uw_dark_pool(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_UW_STUB_HELP),
    concurrency: int = typer.Option(5, "--concurrency", help=_UW_CONCURRENCY_HELP),
    min_interval_ms: int = typer.Option(
        500,
        "--min-interval-ms",
        help="Min delay per UW request inside a concurrency slot (ms). "
        "At default, steady rate = concurrency/0.5s. Raise for free tiers.",
    ),
) -> None:
    """Score universe with UW dark-pool buy-pressure for Festina artifact."""
    from sibyl.cli.score_uw_cli import score_uw_dark_pool_impl

    score_uw_dark_pool_impl(universe_file, out, stub, concurrency, min_interval_ms)


@app.command(name="score-uw-options-flow")
def score_uw_options_flow(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_UW_STUB_HELP),
    concurrency: int = typer.Option(5, "--concurrency", help=_UW_CONCURRENCY_HELP),
    min_interval_ms: int = typer.Option(
        500,
        "--min-interval-ms",
        help="Min delay per UW request inside a concurrency slot (ms). "
        "At default, steady rate = concurrency/0.5s. Raise for free tiers.",
    ),
) -> None:
    """Score universe with UW options-flow premium skew for Festina artifact."""
    from sibyl.cli.score_uw_cli import score_uw_options_flow_impl

    score_uw_options_flow_impl(universe_file, out, stub, concurrency, min_interval_ms)


_OCAML_STUB_HELP = (
    "Write synthetic scores instead of reading the OCaml IPC artifact — for "
    "offline development / wiring tests (deterministic per-ticker). --live reads "
    "the real OCaml-side artifact, which ships and runs on gmk via the "
    "sibyl-dx-festina-writer timer; use --live there and --stub for off-LAN dev."
)


@app.command(name="score-ocaml-vol-term")
def score_ocaml_vol_term(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_OCAML_STUB_HELP),
) -> None:
    """Score universe with OCaml vol-term-structure for Festina artifact."""
    from sibyl.cli.score_ocaml_festina_cli import score_ocaml_vol_term_impl

    score_ocaml_vol_term_impl(universe_file, out, stub)


@app.command(name="score-ocaml-vrp")
def score_ocaml_vrp(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_OCAML_STUB_HELP),
) -> None:
    """Score universe with OCaml variance-risk-premium for Festina artifact."""
    from sibyl.cli.score_ocaml_festina_cli import score_ocaml_vrp_impl

    score_ocaml_vrp_impl(universe_file, out, stub)


@app.command(name="score-ocaml-stress-headroom")
def score_ocaml_stress_headroom(
    universe_file: str = typer.Option(..., "--universe", "-u", help="Ticker universe file."),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    stub: bool = typer.Option(True, "--stub/--live", help=_OCAML_STUB_HELP),
) -> None:
    """Score universe with OCaml stress-headroom for Festina artifact."""
    from sibyl.cli.score_ocaml_festina_cli import score_ocaml_stress_headroom_impl

    score_ocaml_stress_headroom_impl(universe_file, out, stub)


@app.command(name="score-equities-v7")
def score_equities_v7(
    universe_file: str = typer.Option(
        ..., "--universe", "-u", help="Ticker universe file (one symbol per line)."
    ),
    out: str = typer.Option(..., "--out", "-o", help="Output JSON artifact path."),
    model_dir: str = typer.Option("models/equities_v7", "--model", help="Model directory."),
    data_dir: str = typer.Option("data/equities", "--data", help="EquityDataStore base dir."),
    min_price_history: int = typer.Option(
        30, "--min-history", help="Minimum OHLCV rows required to score a ticker."
    ),
) -> None:
    """Score a universe with Equities v7 and write the Festina artifact.

    Produces the JSON file consumed by `sibyl festina run --equities-v7-predictions`.
    """
    from sibyl.cli.equities_cli import score_equities_v7_impl

    score_equities_v7_impl(universe_file, out, model_dir, data_dir, min_price_history)


@app.command(name="report-equities")
def report_equities(
    model_dir: str = typer.Option("models/equities_v1", "--model", help="Model directory"),
    top: int = typer.Option(20, "--top", help="Number of positions"),
) -> None:
    """Human-readable equities portfolio report for weekly review."""
    from sibyl.cli.equities_cli import report_equities_impl

    report_equities_impl(model_dir, top)


@app.command(name="freshness")
def freshness() -> None:
    """Check data freshness across all equities data sources."""
    from sibyl.cli.equities_cli import freshness_impl

    freshness_impl()


@app.command()
def compare(
    asset: str | None = typer.Option(None, help="Filter by asset (BTC, ETH)"),
    min_diff: int = typer.Option(0, help="Minimum price diff in cents to show"),
    output: str | None = typer.Option(None, "-o", "--output", help="Write results to JSON file"),
    demo: bool = typer.Option(True, help="Use Kalshi demo API (default True)"),
) -> None:
    """Compare crypto prices across Kalshi and Polymarket."""
    from sibyl.cli.trading import compare_impl

    compare_impl(asset, min_diff, output, demo)


@app.command()
def arb(
    paper: bool = typer.Option(True, help="Paper trading mode"),
    config: str | None = typer.Option(None, help="Path to config file"),
    scan_interval: float = typer.Option(15.0, help="Seconds between arb scans"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Run cross-exchange arbitrage (Kalshi + Polymarket)."""
    from sibyl.cli.trading import arb_impl

    arb_impl(paper, config, scan_interval, yes)


@app.command()
def report(
    checkpoint: str = typer.Option("data/paper_state.json", help="Path to PnL checkpoint file"),
    log: str | None = typer.Option(None, help="Path to JSONL trade log"),
    last_n: int = typer.Option(0, help="Only read last N log entries (0 = all)"),
) -> None:
    """Show performance report from paper trading session."""
    from sibyl.cli.trading import report_impl

    report_impl(checkpoint, log, last_n)


@app.command()
def soak(
    config: str = typer.Option(..., help="Path to config file"),
    domain: str = typer.Option("crypto", help="Domain plugin to use"),
    duration_hours: float = typer.Option(24, help="Soak test duration in hours"),
    report_interval_hours: float = typer.Option(6, help="Print report every N hours"),
    output: str | None = typer.Option(None, "-o", "--output", help="Save final report to file"),
) -> None:
    """Run paper trading for a fixed duration, then auto-report."""
    from sibyl.cli.trading import soak_impl

    soak_impl(config, domain, duration_hours, report_interval_hours, output)


@app.command("fetch-data")
def fetch_data(
    assets: str = typer.Option("BTC,ETH", help="Comma-separated assets"),
    start: str = typer.Option("2020-01-01", help="Start date (YYYY-MM-DD)"),
    ohlcv: bool = typer.Option(True, help="Fetch OHLCV price data"),
    derivatives: bool = typer.Option(True, help="Fetch funding rates + open interest"),
    iv: bool = typer.Option(True, help="Fetch implied volatility from Deribit"),
    macro: bool = typer.Option(True, help="Fetch macro indicators from FRED"),
    fear_greed: bool = typer.Option(True, help="Fetch Fear & Greed Index"),
    onchain: bool = typer.Option(
        False, "--onchain", help="Fetch on-chain metrics (Blockchain.com)"
    ),
    defi: bool = typer.Option(False, "--defi", help="Fetch DeFi metrics (DeFi Llama)"),
    options: bool = typer.Option(False, "--options", help="Fetch options chains (Deribit)"),
    network_health: bool = typer.Option(
        False, "--network-health", help="Fetch on-chain network health (Coin Metrics)"
    ),
    exchange_flows: bool = typer.Option(
        False, "--exchange-flows", help="Fetch exchange flow metrics (CryptoQuant)"
    ),
    all_sources: bool = typer.Option(
        False, "--all", help="Fetch all sources incl. on-chain/DeFi/options/network/flows"
    ),
    data_dir: str = typer.Option("data/crypto", help="Output data directory"),
) -> None:
    """Fetch crypto data (OHLCV, derivatives, IV, macro, on-chain, etc.)."""
    from sibyl.cli.fetch_data_cli import fetch_data_impl

    fetch_data_impl(
        assets,
        start,
        ohlcv,
        derivatives,
        iv,
        macro,
        fear_greed,
        onchain,
        defi,
        options,
        network_health,
        exchange_flows,
        all_sources,
        data_dir,
    )


@app.command()
def flow(
    name: str = typer.Argument(help="Flow name: crypto-data, crypto-train, crypto-daily"),
    assets: str = typer.Option("BTC,ETH", help="Comma-separated assets"),
    start: str = typer.Option("2020-01-01", help="Start date (YYYY-MM-DD)"),
    val_year: int = typer.Option(2025, help="Validation year (for train flow)"),
    output: str | None = typer.Option(
        None,
        help="Output dir for the freshly trained model — REQUIRED for crypto-train "
        "(e.g. models/crypto_v17). No default: it would overwrite a deprecated or "
        "live production model dir.",
    ),
    data_dir: str = typer.Option("data/crypto", help="Data directory"),
    staleness_days: int = typer.Option(7, help="Model staleness threshold (for daily flow)"),
    model_dir: str = typer.Option("models/crypto_latest", help="Model dir (for daily flow)"),
    tune: bool = typer.Option(False, "--tune", help="Run hyperparameter tuning (train flow)"),
    mlflow_enabled: bool = typer.Option(
        False,
        "--mlflow",
        help="Enable MLflow tracking (train flow)",
    ),
    experiment: str = typer.Option("sibyl-training", help="MLflow experiment name"),
) -> None:
    """Run Prefect-orchestrated workflows."""
    from sibyl.cli.trading import flow_impl

    flow_impl(
        name,
        assets,
        start,
        val_year,
        output,
        data_dir,
        staleness_days,
        model_dir,
        tune,
        mlflow_enabled,
        experiment,
    )


@app.command()
def prices(
    contract: str = typer.Option(..., "--contract", help="Contract ID to track"),
    config_path: str = typer.Option(
        "configs/paper_crypto.toml",
        "--config",
        help="Path to config file",
    ),
    exchange: str = typer.Option("kalshi", help="Exchange: kalshi or polymarket"),
    paper: bool = typer.Option(True, help="Use paper client (no auth needed)"),
    polls: int = typer.Option(20, "--polls", help="Number of price polls"),
    interval: float = typer.Option(1.0, "--interval", help="Seconds between polls"),
) -> None:
    """Show live price stats for a contract (polls exchange N times)."""
    from sibyl.cli.trading import prices_impl

    prices_impl(contract, config_path, exchange, paper, polls, interval)


@app.command("execution-report")
def execution_report(
    shortfall_path: str = typer.Option(
        "data/shortfall.json",
        "--shortfall",
        help="Path to shortfall history JSON file",
    ),
) -> None:
    """Show implementation shortfall report (execution quality)."""
    from sibyl.cli.trading import execution_report_impl

    execution_report_impl(shortfall_path)


@app.command("train-ppo")
def train_ppo(
    log_dir: str = typer.Option("logs/trading", help="JSONL trade log directory"),
    output: str = typer.Option("models/ppo_tuner.zip", help="Output model path"),
    timesteps: int = typer.Option(10_000, help="Training timesteps"),
) -> None:
    """Train PPO strategy tuner offline from trade logs."""
    from sibyl.cli.trading import train_ppo_impl

    train_ppo_impl(log_dir, output, timesteps)


@app.command()
def dashboard(
    port: int = typer.Option(8271, help="Server port"),
    host: str = typer.Option("127.0.0.1", help="Bind address"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open browser on launch"),
    background: bool = typer.Option(False, "--bg/--fg", help="Run in background"),
    stop: bool = typer.Option(False, "--stop", help="Stop background dashboard"),
    status: bool = typer.Option(False, "--status", help="Check if dashboard is running"),
) -> None:
    """Launch the ops dashboard web UI."""
    from sibyl.cli.trading import dashboard_impl

    dashboard_impl(port, host, open_browser, background, stop, status)


@app.command()
def allocate(
    total_bankroll: int = typer.Option(2_000_000, help="Total bankroll in cents"),
    log_path: str = typer.Option("data/trades.jsonl", help="Trade log JSONL path"),
    output: str = typer.Option("data/allocation.json", help="Output allocation JSON"),
    domains: str = typer.Option(
        "crypto,nfl,economics,mlb,nhl,weather",
        help="Comma-separated domain list",
    ),
    entropy_views: bool = typer.Option(False, help="Apply entropy pooling views"),
    checkpoint_dir: str | None = typer.Option(
        None,
        help="Read returns from paper checkpoint JSONs in this directory",
    ),
    book_split: bool = typer.Option(
        True,
        "--book-split/--no-book-split",
        help=(
            "Also compute the equity-vs-futures book split and write it "
            "to book_output (PR-6c / FU2). Default True; safe because "
            "book_bias kill-switches return the configured base until "
            "the ES soak signal clears."
        ),
    ),
    apply_book_bias: bool = typer.Option(
        True,
        "--apply-book-bias/--no-apply-book-bias",
        help=(
            "When --book-split, apply the ES stress-headroom bias "
            "(PR-6b). Default True; the bias function refuses to bias "
            "until ES artifact + sign-agreement are established, so "
            "default behavior is a no-op until the soak matures."
        ),
    ),
    book_output: str = typer.Option(
        "data/book_allocation.json",
        help="Output path for the book-split allocation (PR-6c).",
    ),
) -> None:
    """Compute cross-domain portfolio allocation using HRP."""
    from sibyl.cli.trading import allocate_impl

    allocate_impl(
        total_bankroll,
        log_path,
        output,
        domains,
        entropy_views,
        checkpoint_dir,
        book_split=book_split,
        apply_book_bias=apply_book_bias,
        book_output=book_output,
    )


@app.command()
def architect(
    action: str = typer.Argument(
        "start",
        help="Action: start (run daemon), status (show state), reason (manual query)",
    ),
    once: bool = typer.Option(False, "--once", help="Single tick, print advice, exit"),
    dry_run: bool = typer.Option(True, "--dry-run/--live", help="Dry run (no real actions)"),
    config_path: str = typer.Option(
        "configs/architect.toml",
        "--config",
        help="TOML config file",
    ),
    query: str = typer.Option("", "--query", "-q", help="Query for 'reason' action"),
) -> None:
    """Architect daemon -- autonomous supervisory intelligence."""
    from sibyl.cli.architect_cli import architect_impl

    architect_impl(action, once, dry_run, config_path, query)


@app.command()
def markets(
    action: str = typer.Argument(help="Action: scan, event"),
    domain: str = typer.Option("nfl", help="Domain to scan"),
    exchange: str = typer.Option("kalshi", help="Exchange to scan"),
    event_ticker: str | None = typer.Option(
        None,
        "--event",
        help="Event ticker (for 'event' action)",
    ),
    demo: bool = typer.Option(True, help="Use demo API (default True)"),
    output: str | None = typer.Option(None, "-o", "--output", help="Write results to JSON file"),
    show_all: bool = typer.Option(False, "--all", help="Include inactive/settled markets"),
) -> None:
    """Discover prediction markets on an exchange."""
    from sibyl.cli.markets_cli import markets_impl

    markets_impl(action, domain, exchange, event_ticker, demo, output, show_all)


@app.command()
def version() -> None:
    """Show version information."""
    from sibyl.cli.trading import version_impl

    version_impl()


# ---------------------------------------------------------------------------
# Monitor sub-app
# ---------------------------------------------------------------------------
monitor_app = typer.Typer(help="Autonomous paper trading monitor.")
app.add_typer(monitor_app, name="monitor")

# Options trading subcommands
from sibyl.cli.options_cli import options_app  # noqa: E402

app.add_typer(options_app, name="options")

# Festina operating mode (ADR-002): weekly equity workflow.
from sibyl.cli.festina_cli import festina_app  # noqa: E402

app.add_typer(festina_app, name="festina")

# Paper-trading rollup CLI (2026-05-21 audit Phase 5b) — terminal-friendly
# equivalent of the /api/portal/paper_trading dashboard endpoint.
from sibyl.cli.paper_cli import paper_app  # noqa: E402

app.add_typer(paper_app, name="paper")

# Equities sub-app — currently exposes the ADR-002 §5.1 revalidation gate
# (`sibyl equities revalidate`). Stream 7c.
from sibyl.cli.equities_revalidate import equities_app  # noqa: E402

app.add_typer(equities_app, name="equities")

from sibyl.optim.cli import optim_app  # noqa: E402 — sub-app registration after `app`

app.add_typer(optim_app, name="optimize")


def _create_monitor_engine(config: str | None) -> Any:
    """Build a PaperMonitorEngine from config."""
    from sibyl.config.loader import load_config
    from sibyl.monitoring.paper_monitor import PaperMonitorEngine

    cfg = load_config(config)
    return PaperMonitorEngine(
        log_dir=cfg.monitoring.log_dir or "logs/trading",
        checkpoint_path=cfg.trader.checkpoint_path or "data/paper_state.json",
        monitor_config=cfg.monitor,
    )


@monitor_app.command()
def check(
    config: str | None = typer.Option(None, help="Path to config file"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Evaluate only, don't act"),
) -> None:
    """Run one monitor cycle (collect -> evaluate -> execute)."""
    from sibyl.cli.monitor_cli import check_impl

    check_impl(config, dry_run)


@monitor_app.command("var-backtest")
def var_backtest(
    returns_file: str | None = typer.Option(
        None,
        "--returns-file",
        help="Daily return fractions, one per line (e.g. -0.012). The unambiguous "
        "input; overrides --from-pnl-history.",
    ),
    from_pnl_history: bool = typer.Option(
        False,
        "--from-pnl-history",
        help="Source daily returns from the recorded NAV curve (portfolio_nav_history), "
        "resampled to the last NAV per calendar day.",
    ),
    confidence: float = typer.Option(0.95, "--confidence", min=0.5, max=0.999),
    window: int = typer.Option(60, "--window", min=2, help="Trailing window per forecast."),
    lookback_days: int = typer.Option(365, "--lookback-days", help="NAV span (days)."),
    min_forecasts: int = typer.Option(30, "--min-forecasts", help="Floor → INSUFFICIENT_DATA."),
) -> None:
    """Backtest the risk ladder's VaR/CVaR forecasts vs realized returns.

    Rolls a historical-simulation VaR/ES forecast (the production percentile method)
    and scores it with Kupiec coverage + Christoffersen independence + an ES backtest.
    Surfaces whether the tail-risk gate's predictions actually hold up.
    """
    from sibyl.risk.var_backtest import backtest_var

    returns: list[float] = []
    if returns_file:
        from pathlib import Path

        try:
            returns = [float(tok) for tok in Path(returns_file).read_text().split() if tok.strip()]
        except (OSError, ValueError) as exc:
            console.print(f"[red]could not read returns from {returns_file}: {exc}[/]")
            raise typer.Exit(code=2) from exc
    elif from_pnl_history:
        from sibyl.risk.var_backtest import returns_from_nav_history

        returns = returns_from_nav_history(lookback_days)
    else:
        console.print("[red]provide --returns-file or --from-pnl-history[/]")
        raise typer.Exit(code=2)

    if len(returns) <= window:
        console.print(
            f"[yellow]only {len(returns)} daily returns (need > window={window}) — "
            f"cannot backtest yet[/]"
        )
        raise typer.Exit(code=1)

    rep = backtest_var(returns, confidence=confidence, window=window, min_forecasts=min_forecasts)
    console.print(rep.summary_line())
    color = {"OK": "green", "MISCALIBRATED": "red", "INSUFFICIENT_DATA": "yellow"}[rep.verdict]
    console.print(
        f"[{color}]{rep.verdict}[/] — {rep.n_breaches} breaches in {rep.n_obs} "
        f"(expected {rep.expected_breaches:.1f}); Kupiec p={rep.kupiec_p:.3f}, "
        f"independence p={rep.christoffersen_p:.3f}, ES ratio="
        f"{'n/a' if rep.es_ratio is None else f'{rep.es_ratio:.2f}'}"
    )


@monitor_app.command()
def status(
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
    """Show current overrides and last cycle info."""
    from sibyl.cli.monitor_cli import status_impl

    status_impl(config)


@monitor_app.command("verdict-collect")
def verdict_collect(
    root: str = typer.Option(".", help="Repo root containing data/research"),
    store_dir: str = typer.Option(
        "data/verdict_ledger", "--store-dir", help="Where the append-only ledger lives"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Record verdicts but never deliver them"),
) -> None:
    """Collect RSI research verdicts and deliver the actionable ones.

    On systemd 257.13 a blessed exit status is PRESERVED —
    ``(Result, ExecMainStatus)`` reads ``success|0`` clean, ``success|42``
    detected — but nothing here consumes it: this deployment's exit-status
    consumers are all failure-triggered and nothing is wired to ``OnSuccess=``
    (which does exist, and would not distinguish clean from blessed anyway, since
    both are successful exits). A transient on the production launch path is also
    unloaded once it exits, after which ``systemctl show`` answers with defaults.
    And a single code is at most a label, never the evidence. So the artifact is
    the durable, payload-bearing channel. This reads those artifacts, records them
    to an append-only ledger, and pages on the ones that need a human.
    """
    from sibyl.cli.monitor_cli import verdict_collect_impl

    raise typer.Exit(verdict_collect_impl(root=root, store_dir=store_dir, dry_run=dry_run))


@monitor_app.command("verdict-shepherd")
def verdict_shepherd(
    root: str = typer.Option(".", help="Repo root containing data/research"),
    store_dir: str = typer.Option(
        "data/verdict_ledger", "--store-dir", help="Where the collector/shepherd ledgers live"
    ),
    allowlist: str = typer.Option(
        "", "--allowlist", help="Comma-separated PILOT_IDENTITIES tokens, e.g. a7,a8"
    ),
    general: bool = typer.Option(
        False,
        "--general",
        help="Unrestricted eligibility (allowlist=None) instead of --allowlist. "
        "Not the M1 default (design §5, gated VS-2).",
    ),
    pending: bool = typer.Option(
        False, "--pending", help="Print pending_summary (read-only) and exit 0."
    ),
) -> None:
    """One Verdict Shepherd tick: draft/stage/page adjudication PRs for eligible
    RSI verdicts (design doc `2026-08-31-verdict-shepherd-design.md`).

    Exit contract, blessed by the shepherd's systemd unit
    (``SuccessExitStatus=42``): ``0`` clean tick, nothing staged · ``42``
    detection — a PR staged, a confirmed page, or a parse-error row written ·
    ``1`` breakage — contained per-phase errors, an unresolvable
    ``--allowlist`` token, or an exception ``tick`` itself did not contain.
    """
    from sibyl.cli.monitor_cli import verdict_shepherd_impl

    raise typer.Exit(
        verdict_shepherd_impl(
            root=root,
            store_dir=store_dir,
            allowlist=allowlist,
            general=general,
            pending=pending,
        )
    )


@monitor_app.command()
def reset(
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
    """Clear all monitor overrides."""
    from sibyl.cli.monitor_cli import reset_impl

    reset_impl(config)


@monitor_app.command()
def history(
    config: str | None = typer.Option(None, help="Path to config file"),
    last: int = typer.Option(10, "--last", help="Number of recent entries"),
) -> None:
    """Show recent monitor experiment log entries."""
    from sibyl.cli.monitor_cli import history_impl

    history_impl(config, last)


@monitor_app.command("webhook-selftest")
def webhook_selftest(
    send: bool = typer.Option(
        False, "--send", help="Also POST a test INFO event to the resolved webhook(s)."
    ),
) -> None:
    """Verify the from_env() webhook alert channel resolves to >=1 URL (else exit 1).

    ``WebhookNotifier.from_env()`` silently returns success when it resolves to zero
    URLs, so a misnamed/absent env var disables every monitor's alarm without a trace
    (the 2026-06-19 SIBYL_WEBHOOK_URLS-vs-SLACK_WEBHOOK_URL split-brain that muted the
    festina dormancy alert, the IBKR RED page, reconcile escalation, and sec-scout).
    This makes a dead channel loud and exits non-zero so a deploy-verify or timer can
    catch it.
    """
    from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

    notifier = WebhookNotifier.from_env()
    n_urls = len(notifier.config.urls)
    if n_urls == 0:
        console.print(
            "[red]webhook-selftest: FAIL[/] — from_env() resolved ZERO webhook URLs; "
            "every from_env() alert is silently no-op'ing. "
            "Set SIBYL_WEBHOOK_URLS or SLACK_WEBHOOK_URL."
        )
        raise typer.Exit(code=1)
    console.print(
        f"[green]webhook-selftest: OK[/] — {n_urls} URL(s) resolved, "
        f"enabled={notifier.config.enabled}"
    )
    if send:
        ok = notifier.notify_sync(
            EVENT_SYSTEM,
            "Sibyl webhook self-test ping — alert channel is live.",
            details={"source": "sibyl monitor webhook-selftest"},
            severity="info",
        )
        console.print(f"test ping sent (delivered={ok})")


@monitor_app.command("book-dormancy")
def book_dormancy(
    window_days: float = typer.Option(
        3.0, "--window-days", help="Window (days) over which equity must show movement."
    ),
    min_points: int = typer.Option(
        10, "--min-points", help="Min equity samples in-window before judging a book frozen."
    ),
    suppress: str = typer.Option(
        "",
        "--suppress",
        help="Comma-separated book-name substrings to skip (e.g. off-season 'nfl,nhl').",
    ),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="Webhook on frozen books."),
    data_dir: str | None = typer.Option(
        None, "--data-dir", help="Override data dir (default: $SIBYL_DATA_DIR or ./data)."
    ),
) -> None:
    """Flag paper books whose equity is dead-flat over the recent window.

    heartbeat_watcher only proves a book's *process* is alive; a book that heartbeats
    every cycle while placing zero filling trades stays green forever (the audit found
    several frozen at exact dollar amounts). This reads each ``paper_*_state.json``
    ``pnl_history`` equity series and alerts on books that haven't moved — the generalized
    version of the equities-only festina dormancy alert. Fail-open: any error is printed
    and the command still exits 0 so it can never wedge its timer.
    """
    import json
    import os
    from datetime import UTC, datetime
    from pathlib import Path

    from sibyl.monitoring.book_dormancy import (
        BookHealth,
        assess_book_health,
        book_name_from_state_path,
    )
    from sibyl.monitoring.books import RETIRED_BOOKS

    try:
        root = Path(data_dir) if data_dir else Path(os.environ.get("SIBYL_DATA_DIR", "") or "data")
        suppressed = [s.strip() for s in suppress.split(",") if s.strip()]
        # A retired book's writer no longer runs, so its state file is flat BY DESIGN:
        # judging it frozen would page on the retirement itself (mlb, nhl: 2026-11-28).
        retired = {Path(b.state_file).name for b in RETIRED_BOOKS if b.state_file}
        now = datetime.now(UTC)
        frozen: list[BookHealth] = []
        checked = 0
        for path in sorted(root.glob("paper_*_state.json")):
            book = book_name_from_state_path(path.name)
            if path.name in retired:
                console.print(f"book-dormancy: skip {book} (retired)", markup=False)
                continue
            if any(s in book for s in suppressed):
                continue
            try:
                state = json.loads(path.read_text())
            except Exception as exc:  # noqa: BLE001 — one bad file must not skip the rest
                console.print(f"book-dormancy: skip {book} ({exc})", markup=False)
                continue
            checked += 1
            health = assess_book_health(
                book,
                state.get("pnl_history", []),
                now=now,
                window_days=window_days,
                min_points=min_points,
            )
            if health.frozen:
                frozen.append(health)
                console.print(f"{book}: {health.reason}", markup=False)
        if not frozen:
            console.print(f"book-dormancy: {checked} books checked, none frozen", markup=False)
            return
        if alert:
            _post_book_dormancy_alert(frozen, window_days=window_days)
    except Exception as exc:  # noqa: BLE001 — fail-open monitor; never wedge the timer
        console.print(f"book-dormancy: skipped ({exc})", markup=False)


def _post_book_dormancy_alert(frozen: list, *, window_days: float) -> None:
    """Post the frozen-book summary to the webhook channel (best-effort, never raises)."""
    try:
        from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

        lines = [f"{len(frozen)} paper book(s) FROZEN (no equity movement in {window_days:g}d):"]
        lines += [
            f"- {h.book}: {h.distinct_equity} distinct equity over {h.points_in_window} pts"
            for h in frozen
        ]
        WebhookNotifier.from_env().notify_sync(
            EVENT_SYSTEM,
            "\n".join(lines),
            details={
                "n_frozen": len(frozen),
                "books": [h.book for h in frozen],
                "window_days": window_days,
            },
            severity="warning",
        )
    except Exception as exc:  # noqa: BLE001 — never let the alert path wedge the monitor
        console.print(f"book-dormancy: webhook notify failed ({exc})", markup=False)


@monitor_app.command("dx-paper-health")
def dx_paper_health(
    checkpoint: str = typer.Option(
        "data/dx_paper_alpaca_checkpoint.json", "--checkpoint", help="dx-paper checkpoint path."
    ),
    seen_path: str = typer.Option(
        "data/dx_paper_health_seen.json", "--seen-path", help="Sidecar of last-seen counters."
    ),
    window: int = typer.Option(
        2, "--window", help="Consecutive cycles-but-no-orders checks before alarming."
    ),
    max_age_min: float = typer.Option(
        15.0, "--max-age-min", help="Checkpoint older than this ⇒ engine stuck/dead."
    ),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="Webhook on degenerate output."),
) -> None:
    """Alarm when the OCaml dx-paper engine runs cycles but places no orders.

    dx-paper writes a fresh heartbeat every cycle, so the 60s dashboard check sees it
    as healthy even while it hedges nothing (the audit found it crash-looping on failed
    Alpaca quotes). This reads the checkpoint's cycle_count vs total_orders: cycles
    advancing while orders stay flat (for N consecutive checks), or a stale checkpoint,
    is the degenerate signature. Fail-open: any error is printed and it exits 0.
    """
    import json
    from datetime import UTC, datetime
    from pathlib import Path

    from sibyl.monitoring.dx_paper_health import assess_dx_paper, snapshot_from_checkpoint

    try:
        cp_path = Path(checkpoint)
        if not cp_path.is_file():
            console.print(
                f"dx-paper-health: no checkpoint at {cp_path}; nothing to do", markup=False
            )
            return
        age_min = (datetime.now(UTC).timestamp() - cp_path.stat().st_mtime) / 60.0
        try:
            cp = json.loads(cp_path.read_text())
        except Exception as exc:  # noqa: BLE001
            console.print(f"dx-paper-health: unreadable checkpoint ({exc}); skipping", markup=False)
            return
        snap = snapshot_from_checkpoint(cp)

        sp = Path(seen_path)
        prior_cycle: int | None = None
        prior_orders: int | None = None
        prior_idle = 0
        prior_paged_at: str | None = None
        prior_paged_severity: str | None = None
        if sp.is_file():
            try:
                d = json.loads(sp.read_text())
                if d.get("cycle_count") is not None:
                    prior_cycle = int(d["cycle_count"])
                if d.get("total_orders") is not None:
                    prior_orders = int(d["total_orders"])
                prior_idle = int(d.get("consecutive_idle", 0))
                lp = d.get("last_paged_at")
                if isinstance(lp, str):
                    prior_paged_at = lp
                ls = d.get("last_paged_severity")
                if isinstance(ls, str):
                    prior_paged_severity = ls
            except Exception:  # noqa: BLE001 — corrupt sidecar ⇒ treat as bootstrap
                prior_cycle = prior_orders = None
                prior_idle = 0
                prior_paged_at = None
                prior_paged_severity = None

        health = assess_dx_paper(
            snap,
            prior_cycle=prior_cycle,
            prior_orders=prior_orders,
            prior_idle=prior_idle,
            window=window,
        )
        stale = age_min > max_age_min and not health.bootstrap
        if stale:
            console.print(
                f"dx-paper-health: STALE checkpoint ({age_min:.0f}min old) — engine not cycling",
                markup=False,
            )
        console.print(f"dx-paper-health: {health.reason}", markup=False)

        # Advance the baseline (counters + idle streak) — always, so the streak persists.
        # Carry last_paged_at through the rewrite: dropping it here defeated the 6h
        # re-page cooldown on every run (#1724 — 164 pages in 181h vs a designed ~31;
        # _dx_paper_should_page reads THIS file right after this write).
        sp.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "cycle_count": snap.cycle_count,
            "total_orders": snap.total_orders,
            "consecutive_idle": health.consecutive_idle,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if prior_paged_at is not None:
            payload["last_paged_at"] = prior_paged_at
        if prior_paged_severity is not None:
            payload["last_paged_severity"] = prior_paged_severity
        tmp = sp.with_suffix(sp.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(sp)

        # A LATCH is unhealthy on its own, independent of the counter deltas. It
        # is a certainty ("this book cannot place an order"), not an inference
        # over a window, so it must survive the two intervals where the delta
        # verdict declines to speak — a bootstrap check and a restart. Without
        # this disjunct, naming the latch in the reason string could only ever
        # make the book QUIETER: today the hourly page fires solely via
        # `degenerate`, which a restart suppresses (#1848).
        unhealthy = health.degenerate or health.latched or stale
        if unhealthy and alert:
            # Severity decided HERE (one place) and passed everywhere: the
            # cooldown must be severity-aware — an ESCALATION (critical after a
            # warning page, e.g. arms-up while still degenerate) pages
            # immediately instead of waiting out the warning's 6h stamp
            # (panel of #1802). De-escalation still waits.
            severity = "warning" if (snap.killed and not stale) else "critical"
            if _dx_paper_should_page(sp, severity=severity):
                _post_dx_paper_alert(health, snap, stale=stale, age_min=age_min, severity=severity)
                # Stamp AFTER the send so a crash mid-alert re-pages rather
                # than silently starting a 6h cooldown on an undelivered page.
                _dx_paper_stamp(sp, paged=True, severity=severity)
        elif not unhealthy and not health.restarted:
            # Recovered: clear the stamp so the NEXT fault pages immediately
            # (transition-based, not cooldown-suppressed).
            #
            # A RESTART is explicitly not a recovery. `assess_dx_paper` returns
            # restarted=True when the counters went backwards, meaning the
            # interval is UNMEASURABLE — no evidence the engine recovered, and
            # none that it faulted. Clearing the 6h stamp on it treats "we could
            # not measure" as "it got better", which re-pages a still-degenerate
            # engine inside the cooldown window (measured: 1 page becomes 2 with
            # a restart interposed). The flag existed but nothing read it — a
            # value computed is not a value used.
            _dx_paper_stamp(sp, paged=False)
    except Exception as exc:  # noqa: BLE001 — fail-open monitor; never wedge the timer
        console.print(f"dx-paper-health: skipped ({exc})", markup=False)


# dx-paper health runs HOURLY and a dead engine is a STICKY fault, so a
# critical (dedup-bypassing) alert on every tick would page ~24x/day for one
# condition — the pager-fatigue failure mode that gets a channel muted (panel
# review, 2026-07-30). Page on the TRANSITION to unhealthy, then at most once
# per this window while it persists. Mirrors paper_daemon_watchdog's
# REALERT_SECONDS pattern.
_DX_PAPER_REALERT_SECONDS = int(os.environ.get("SIBYL_DX_PAPER_REALERT_S", "21600"))  # 6h


def _dx_paper_should_page(state_path: Path, *, severity: str | None = None) -> bool:
    """True on transition-to-unhealthy, on ESCALATION, or once per re-alert window.

    Escalation: a critical alert following a non-critical stamp pages
    immediately — the cooldown must not let a kill-latched WARNING stamp
    suppress the first critical degenerate page after arms-up (panel of
    #1802). A missing/legacy stamp severity counts as non-critical, which
    fails toward one duplicate page, never toward suppression.

    Fail-OPEN: any state read/write problem pages. A cooldown that swallows an
    alert because its own bookkeeping broke is worse than a duplicate page.
    """
    import json
    from datetime import UTC, datetime

    try:
        raw = json.loads(state_path.read_text()) if state_path.exists() else {}
        last = raw.get("last_paged_at")
        if not last:
            return True  # first detection since the last healthy write
        if severity == "critical" and raw.get("last_paged_severity") != "critical":
            return True  # escalation bypasses the cooldown
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds()
        return elapsed >= _DX_PAPER_REALERT_SECONDS
    except Exception:  # noqa: BLE001 — SAFETY: never suppress on a state error
        return True


def _dx_paper_stamp(state_path: Path, *, paged: bool, severity: str | None = None) -> None:
    """Record/clear the last-paged marker in the existing health snapshot.

    Fail-soft: a stamp failure must never wedge the monitor. Worst case the
    next tick sees no stamp and pages again (fail-open, same as the reader).
    """
    import json

    try:
        raw = json.loads(state_path.read_text()) if state_path.exists() else {}
        if paged:
            from datetime import UTC, datetime

            raw["last_paged_at"] = datetime.now(UTC).isoformat()
            if severity is not None:
                raw["last_paged_severity"] = severity
        else:
            raw.pop("last_paged_at", None)
            raw.pop("last_paged_severity", None)
        tmp = state_path.with_suffix(state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(raw, indent=2))
        tmp.replace(state_path)
    except Exception:  # noqa: BLE001 — SAFETY: advisory bookkeeping only
        pass


def _post_dx_paper_alert(health, snap, *, stale: bool, age_min: float, severity: str) -> None:
    """Post the dx-paper health alert (best-effort, never raises).

    Three signatures, one sender; ``severity`` is decided by the caller (the
    one place that also feeds the severity-aware cooldown):
    - STALE checkpoint → critical (engine not cycling — real even when latched).
    - Kill-latched + cycling → WARNING "kill-latched" (#1724): the latch is an
      operator-chosen posture recorded in the checkpoint's kill_switch_state;
      cycles-without-orders is then expected, not degenerate. Self-healing on
      arms-up — clearing the latch flips killed=false and the critical
      degenerate signature below resumes immediately (escalation bypasses the
      warning's cooldown stamp).
    - Degenerate (cycling, unlatched, no orders) → critical: same class as
      paper_daemon_down (registered critical) — the strategy is silently not
      running, and dx-paper feeds the sleeve-NAV decision data.
    """
    try:
        from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

        if stale:
            msg = f"dx-paper checkpoint STALE ({age_min:.0f}min old) — engine not cycling"
        elif snap.killed:
            msg = (
                f"dx-paper kill-latched: {snap.kill_reason or 'unknown reason'} — "
                "engine cycling, orders impossible until the latch clears"
            )
        else:
            msg = f"dx-paper degenerate output: {health.reason}"
        WebhookNotifier.from_env().notify_sync(
            EVENT_SYSTEM,
            msg,
            details={
                "cycle_count": snap.cycle_count,
                "total_orders": snap.total_orders,
                "consecutive_idle": health.consecutive_idle,
                "stale": stale,
                "killed": snap.killed,
                "kill_reason": snap.kill_reason,
            },
            severity=severity,
        )
    except Exception as exc:  # noqa: BLE001 — never let the alert path wedge the monitor
        console.print(f"dx-paper-health: webhook notify failed ({exc})", markup=False)


# ---------------------------------------------------------------------------
# Config sub-app
# ---------------------------------------------------------------------------
config_app = typer.Typer(name="config", help="Configuration management")
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show(
    config: str | None = typer.Option(None, "--config", "-c", help="Config file path"),
) -> None:
    """Show current configuration."""
    from sibyl.cli.config_cli import config_show_impl

    config_show_impl(config)


@config_app.command("validate")
def config_validate(
    config: str | None = typer.Option(None, "--config", "-c", help="Config file path"),
    strict: bool = typer.Option(False, "--strict", help="Reject unknown keys"),
) -> None:
    """Validate configuration and report issues."""
    from sibyl.cli.config_cli import config_validate_impl

    config_validate_impl(config, strict)


# ---------------------------------------------------------------------------
# Logs sub-app
# ---------------------------------------------------------------------------
logs_app = typer.Typer(help="Query structured trade logs (requires duckdb)")
app.add_typer(logs_app, name="logs")


@logs_app.command("signals")
def logs_signals(
    last_n: int = typer.Option(50, "--last", help="Number of recent signals"),
    contract_id: str = typer.Option("", "--contract", help="Filter by contract ID"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show recent trading signals."""
    from sibyl.cli.logs_cli import logs_signals_impl

    logs_signals_impl(last_n, contract_id, log_dir)


@logs_app.command("fills")
def logs_fills(
    since: str = typer.Option("", "--since", help="Filter fills since date (YYYY-MM-DD)"),
    contract_id: str = typer.Option("", "--contract", help="Filter by contract ID"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show trade fills."""
    from sibyl.cli.logs_cli import logs_fills_impl

    logs_fills_impl(since, contract_id, log_dir)


@logs_app.command("trace")
def logs_trace(
    trace_id: str = typer.Argument(help="Trace ID to follow"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show full lifecycle of a traced signal."""
    from sibyl.cli.logs_cli import logs_trace_impl

    logs_trace_impl(trace_id, log_dir)


@logs_app.command("latency")
def logs_latency(
    since: str = typer.Option("", "--since", help="Filter since date (YYYY-MM-DD)"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show signal-to-fill latency statistics."""
    from sibyl.cli.logs_cli import logs_latency_impl

    logs_latency_impl(since, log_dir)


@logs_app.command("query")
def logs_query(
    sql: str = typer.Argument(help="SQL query over trade log JSONL"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Run raw SQL over JSONL trade logs."""
    from sibyl.cli.logs_cli import logs_query_impl

    logs_query_impl(sql, log_dir)


# ---------------------------------------------------------------------------
# Research sub-app
# ---------------------------------------------------------------------------
research_app = typer.Typer(help="Research registry: list, show, roadmap, status, benchmark")
app.add_typer(research_app, name="research")


@research_app.command("list")
def research_list(
    status: str | None = typer.Option(None, help="Filter by status"),
    category: str | None = typer.Option(None, help="Filter by category"),
    domain: str | None = typer.Option(None, help="Filter by domain"),
    priority: int | None = typer.Option(None, help="Filter by priority (1-5)"),
    phase: str | None = typer.Option(None, "--phase", help="Filter by phase (p1_p4, p5)"),
) -> None:
    """List all research items."""
    from sibyl.cli.research_cli import research_list_impl

    research_list_impl(status, category, domain, priority, phase)


@research_app.command("show")
def research_show(item_id: str = typer.Argument(help="Research item ID")) -> None:
    """Show full details for a research item."""
    from sibyl.cli.research_cli import research_show_impl

    research_show_impl(item_id)


@research_app.command("roadmap")
def research_roadmap() -> None:
    """Show research roadmap grouped by priority phase."""
    from sibyl.cli.research_cli import research_roadmap_impl

    research_roadmap_impl()


@research_app.command("status")
def research_status(
    item_id: str = typer.Argument(help="Research item ID"),
    new_status: str = typer.Argument(help="New status"),
    session: int | None = typer.Option(None, help="Session number (for implemented)"),
) -> None:
    """Update the status of a research item."""
    from sibyl.cli.research_cli import research_status_impl

    research_status_impl(item_id, new_status, session)


@research_app.command("benchmark")
def research_benchmark(
    item_id: str = typer.Argument(help="Research item ID"),
    metrics: list[str] = typer.Argument(help="Metrics as key=value pairs"),
) -> None:
    """Record benchmark results for a research item."""
    from sibyl.cli.research_cli import research_benchmark_impl

    research_benchmark_impl(item_id, metrics)


@research_app.command("categories")
def research_categories() -> None:
    """Show category summary with item counts by status."""
    from sibyl.cli.research_cli import research_categories_impl

    research_categories_impl()


@research_app.command("scout")
def research_scout(
    run: bool = typer.Option(False, "--run", help="Execute a sweep of due sources"),
    status: bool = typer.Option(False, "--status", help="Show last sweep timestamps"),
    sources: bool = typer.Option(False, "--sources", help="List configured sources"),
) -> None:
    """Research source scout -- discover new research URLs."""
    from sibyl.cli.research_cli import research_scout_impl

    research_scout_impl(run, status, sources)


# ---------------------------------------------------------------------------
# Research queue sub-app (idle-compute research loop)
# ---------------------------------------------------------------------------
queue_app = typer.Typer(help="Research queue: enqueue, claim, complete, fail, list, stats")
research_app.add_typer(queue_app, name="queue")


@queue_app.command("enqueue")
def queue_enqueue(
    kind: str = typer.Argument(help="Ticket kind (AUDIT, HYPOTHESIS, TOURNAMENT_RUN, etc.)"),
    payload_json: str = typer.Argument(help="JSON object payload"),
    priority: int = typer.Option(5, help="Priority (higher = sooner; default 5)"),
) -> None:
    """Enqueue a new research ticket."""
    from sibyl.cli.research_cli import queue_enqueue_impl

    queue_enqueue_impl(kind, payload_json, priority)


@queue_app.command("claim")
def queue_claim(
    kind: list[str] = typer.Option(
        None,
        "--kind",
        help="Restrict to these kinds (repeatable). Defaults to all valid kinds.",
    ),
    json_out: bool = typer.Option(True, "--json/--no-json", help="Output JSON to stdout"),
) -> None:
    """Atomically claim the next queued ticket. Exit 99 if queue is empty."""
    from sibyl.cli.research_cli import queue_claim_impl

    queue_claim_impl(kind, json_out)


@queue_app.command("complete")
def queue_complete(
    ticket_id: int = typer.Argument(help="Ticket ID to mark completed"),
    outcome_json: str = typer.Option(..., "--outcome", help="JSON object with structured outcome"),
    evidence_uri: str | None = typer.Option(
        None, "--evidence", help="Optional pointer to evidence (PR URL, file path)"
    ),
) -> None:
    """Mark a ticket completed with structured outcome."""
    from sibyl.cli.research_cli import queue_complete_impl

    queue_complete_impl(ticket_id, outcome_json, evidence_uri)


@queue_app.command("fail")
def queue_fail(
    ticket_id: int = typer.Argument(help="Ticket ID to mark failed"),
    error_message: str = typer.Option(..., "--error", help="Error message"),
    retry: bool = typer.Option(
        False, "--retry", help="Requeue with retry_count+1 instead of terminal failure"
    ),
) -> None:
    """Mark a ticket failed (or requeue with retry counter)."""
    from sibyl.cli.research_cli import queue_fail_impl

    queue_fail_impl(ticket_id, error_message, retry)


@queue_app.command("list")
def queue_list(
    status: str | None = typer.Option(None, help="Filter by status"),
    kind: str | None = typer.Option(None, help="Filter by kind"),
    limit: int = typer.Option(50, help="Max rows to return"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """List recent tickets."""
    from sibyl.cli.research_cli import queue_list_impl

    queue_list_impl(status, kind, limit, json_out)


@queue_app.command("stats")
def queue_stats(
    window_hours: int = typer.Option(168, help="Time window (hours, default 168 = 7d)"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """Counts per kind+status over the time window."""
    from sibyl.cli.research_cli import queue_stats_impl

    queue_stats_impl(window_hours, json_out)


@queue_app.command("cancel")
def queue_cancel(
    ticket_id: int = typer.Argument(help="Ticket ID to cancel"),
) -> None:
    """Cancel a ticket (terminal)."""
    from sibyl.cli.research_cli import queue_cancel_impl

    queue_cancel_impl(ticket_id)


@queue_app.command("reclaim")
def queue_reclaim(
    claimed_timeout_s: int | None = typer.Option(
        None,
        "--claimed-timeout-s",
        help="Age (s) after which a stuck 'claimed' ticket is reclaimed",
    ),
    in_progress_timeout_s: int | None = typer.Option(
        None,
        "--in-progress-timeout-s",
        help="Age (s) after which a stuck 'in_progress' ticket is reclaimed",
    ),
    max_retries: int | None = typer.Option(
        None,
        "--max-retries",
        help="Reclaim/fail budget; at the cap the ticket is dead-lettered",
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="Max rows touched per statement per run"
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable JSON"),
) -> None:
    """Reclaim tickets orphaned by a crashed/killed worker (stuck claimed/in_progress)."""
    from sibyl.cli.research_cli import queue_reclaim_impl

    queue_reclaim_impl(claimed_timeout_s, in_progress_timeout_s, max_retries, limit, json_out)


# ---------------------------------------------------------------------------
# Dispatch sub-app — multi-agent task fan-out queue (migration 019)
# ---------------------------------------------------------------------------
dispatch_app = typer.Typer(
    help="Multi-agent dispatch_tasks: enqueue, claim, complete, fail, list, stats"
)
app.add_typer(dispatch_app, name="dispatch")


@dispatch_app.command("enqueue")
def dispatch_enqueue(
    brief: str = typer.Option(..., "--brief", help="Self-contained sub-task brief (prompt body)"),
    payload_json: str | None = typer.Option(
        None,
        "--payload",
        help="Optional JSON object with extra task context (base branch, hints, ...)",
    ),
    priority: int = typer.Option(5, help="Priority (higher = sooner; default 5)"),
    parent_session: str | None = typer.Option(
        None, "--parent-session", help="Override dispatcher session id (default: host:pid:user)"
    ),
) -> None:
    """Enqueue a new dispatch task."""
    from sibyl.cli.dispatch_cli import dispatch_enqueue_impl

    dispatch_enqueue_impl(brief, payload_json, priority, parent_session)


@dispatch_app.command("claim")
def dispatch_claim(
    json_out: bool = typer.Option(True, "--json/--no-json", help="Output JSON to stdout"),
) -> None:
    """Atomically claim the next queued task. Exit 99 if queue is empty."""
    from sibyl.cli.dispatch_cli import dispatch_claim_impl

    dispatch_claim_impl(json_out)


@dispatch_app.command("complete")
def dispatch_complete(
    dispatch_id: int = typer.Argument(help="Dispatch ID to mark completed"),
    outcome_json: str = typer.Option(..., "--outcome", help="JSON object with structured outcome"),
    pr_url: str | None = typer.Option(None, "--pr-url", help="Pull request URL for the result"),
    evidence_uri: str | None = typer.Option(
        None, "--evidence", help="Optional pointer to evidence (path, git:branch@sha)"
    ),
) -> None:
    """Mark a dispatch task completed."""
    from sibyl.cli.dispatch_cli import dispatch_complete_impl

    dispatch_complete_impl(dispatch_id, outcome_json, pr_url, evidence_uri)


@dispatch_app.command("fail")
def dispatch_fail(
    dispatch_id: int = typer.Argument(help="Dispatch ID to mark failed"),
    error_message: str = typer.Option(..., "--error", help="Error message"),
    retry: bool = typer.Option(
        False, "--retry", help="Requeue with retry_count+1 instead of terminal failure"
    ),
) -> None:
    """Mark a dispatch task failed (or requeue with retry counter)."""
    from sibyl.cli.dispatch_cli import dispatch_fail_impl

    dispatch_fail_impl(dispatch_id, error_message, retry)


@dispatch_app.command("cancel")
def dispatch_cancel(
    dispatch_id: int = typer.Argument(help="Dispatch ID to cancel"),
) -> None:
    """Cancel a dispatch task (terminal)."""
    from sibyl.cli.dispatch_cli import dispatch_cancel_impl

    dispatch_cancel_impl(dispatch_id)


@dispatch_app.command("list")
def dispatch_list(
    status: str | None = typer.Option(None, help="Filter by status"),
    parent_session: str | None = typer.Option(
        None, "--parent-session", help="Filter by parent_session id"
    ),
    limit: int = typer.Option(50, help="Max rows to return"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """List recent dispatch tasks."""
    from sibyl.cli.dispatch_cli import dispatch_list_impl

    dispatch_list_impl(status, parent_session, limit, json_out)


@dispatch_app.command("stats")
def dispatch_stats(
    window_hours: int = typer.Option(168, help="Time window (hours, default 168 = 7d)"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """Counts per status over the time window."""
    from sibyl.cli.dispatch_cli import dispatch_stats_impl

    dispatch_stats_impl(window_hours, json_out)


@dispatch_app.command("sweep-drafts")
def dispatch_sweep_drafts(
    stale_hours: float | None = typer.Option(
        None, "--stale-hours", help="Override staleness threshold (default env/48h)"
    ),
    no_comment: bool = typer.Option(
        False, "--no-comment", help="Report only — skip the marker-deduped PR comments"
    ),
    json_out: bool = typer.Option(False, "--json", help="Output the sweep record as JSON"),
) -> None:
    """Escalate stale / scope-overlapping dispatch draft PRs (observe-only)."""
    from sibyl.cli.dispatch_cli import dispatch_sweep_drafts_impl

    dispatch_sweep_drafts_impl(stale_hours, no_comment, json_out)


@dispatch_app.command("ack")
def dispatch_ack(
    dispatch_id: int = typer.Argument(help="Dispatch ID to re-acknowledge"),
) -> None:
    """Re-acknowledge a stale row (stamps payload.acked_at) so it is claimable again."""
    from sibyl.cli.dispatch_cli import dispatch_ack_impl

    dispatch_ack_impl(dispatch_id)


@dispatch_app.command("seed")
def dispatch_seed(
    plan: str = typer.Option(
        ...,
        "--plan",
        help=(
            "COMMITTED plan file: docs/superpowers/plans/*.md or "
            ".claude/handoff/<date>/master_plan.md"
        ),
    ),
    task_class: str = typer.Option(
        ..., "--class", help="Pilot class stamped on every row: docs | tests | lint | code"
    ),
    priority: int = typer.Option(5, help="Priority (higher = sooner; default 5)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan only — enqueue/cancel nothing"),
    json_out: bool = typer.Option(False, "--json", help="Output the seed result as JSON"),
) -> None:
    """Seed a plan's unchecked `- [ ]` lines as pilot-classed queue rows (exit 2 if dirty)."""
    from sibyl.cli.dispatch_cli import dispatch_seed_impl

    dispatch_seed_impl(plan, task_class, priority, dry_run, json_out)


@dispatch_app.command("batch-report")
def dispatch_batch_report(
    since_hours: float = typer.Option(
        24.0, "--since-hours", help="Activity window in hours (0 = every open autodev PR)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Output the report as JSON"),
    post: bool = typer.Option(
        False, "--post", help="Also send the plain-text rendering to the operator's Telegram"
    ),
) -> None:
    """The daily autodev batch: one row + a merge/hold verdict per open autodev PR. Never merges."""
    from sibyl.cli.dispatch_cli import dispatch_batch_report_impl

    dispatch_batch_report_impl(since_hours, json_out, post)


intake_app = typer.Typer(help="Voice / photo intake: classify and queue research tickets.")
research_app.add_typer(intake_app, name="intake")


@intake_app.command("voice")
def intake_voice_cmd(
    audio_path: str = typer.Argument(help="Path to audio file (m4a, mp3, ogg, wav, ...)"),
    output_dir: str = typer.Option(
        "data/research/voice_notes",
        "--output-dir",
        help="Where to save transcribed notes (default data/research/voice_notes)",
    ),
) -> None:
    """Transcribe + classify a voice note. Drops HYPOTHESIS/AUDIT ticket on classification."""
    import json as _json
    from pathlib import Path

    from sibyl.research.voice_intake import intake_voice

    outcome = intake_voice(Path(audio_path), output_dir=output_dir)
    print(_json.dumps(outcome, indent=2))


@intake_app.command("photo")
def intake_photo_cmd(
    image_path: str = typer.Argument(help="Path to image file (jpg, png, heic, ...)"),
    output_dir: str = typer.Option(
        "data/research/photo_notes",
        "--output-dir",
        help="Where to save extraction markdown (default data/research/photo_notes)",
    ),
) -> None:
    """OCR + extract from a photo. Drops HYPOTHESIS ticket if it's a paper page."""
    import json as _json
    from pathlib import Path

    from sibyl.research.photo_intake import intake_photo

    outcome = intake_photo(Path(image_path), output_dir=output_dir)
    print(_json.dumps(outcome, indent=2))


@research_app.command("scrape")
def research_scrape(
    source: str = typer.Argument(help="Registered scraper name (e.g. sec_8k_recent)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Skip the actual fetch"),
    output_dir: str | None = typer.Option(None, "--output-dir", help="Override default output dir"),
) -> None:
    """Run a registered Playwright scraper via OpenClaw browser plugin."""
    import json as _json

    from sibyl.research.browser_scrapers import scrape_source

    try:
        result = scrape_source(source, dry_run=dry_run, output_dir=output_dir)
    except KeyError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(2)
    print(
        _json.dumps(
            {
                "source": result.source,
                "status": result.status,
                "n_items": result.n_items,
                "output_path": result.output_path,
                "error": result.error,
            },
            indent=2,
        )
    )


@research_app.command("promote")
def research_promote(
    model_id: str = typer.Argument(help="Challenger model_id (must be in tournament)"),
    to: str = typer.Option(
        "shadow_production",
        "--to",
        help="Target status (shadow_production | production | deprecated)",
    ),
    force: bool = typer.Option(False, "--force", help="Bypass tournament gates 2-4 (admin)"),
    skip_streak: bool = typer.Option(False, "--skip-streak", help="Bypass Gate 3 (streak) only"),
    bypass_offline_gate: bool = typer.Option(
        False,
        "--bypass-offline-gate",
        help="Break-glass: skip the crypto offline directional-skill gate (audited).",
    ),
) -> None:
    """Promote a tournament challenger after the 4-gate check.

    Gates: (1) registry membership, (2) mean IC > baseline+delta,
    (3) consecutive lead streak >= 4, (4) DSR >= 0.5.
    Telegram users invoke this via OpenClaw shell — no separate
    Telegram bot wiring needed.
    """
    from sibyl.cli.research_cli import queue_promote_impl

    queue_promote_impl(model_id, to, force, skip_streak, bypass_offline_gate=bypass_offline_gate)


@research_app.command("offline-gate")
def research_offline_gate(
    model_dir: str = typer.Argument(help="Path to the candidate model directory"),
    min_folds: int = typer.Option(
        4, "--min-folds", help="Minimum chronological folds required for a verdict (default 4)"
    ),
) -> None:
    """Inspect the crypto Phase-2 offline directional-skill gate verdict (read-only).

    For an operator whose manual `research promote` was REFUSED: prints the
    same verdict `enforce_offline_gate_or_bypass` consults (admitted, reason,
    n_folds, mean_delta_brier, ci_low) without performing any promotion.
    """
    from sibyl.cli.research_cli import offline_gate_impl

    offline_gate_impl(model_dir, min_folds)


@research_app.command("auto-promote")
def research_auto_promote(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show eligibility without promoting"),
    dsr_floor: float = typer.Option(
        0.6, "--dsr-floor", help="Strict DSR floor (default 0.6, vs 0.5 soft gate)"
    ),
    streak_required: int = typer.Option(
        4, "--streak", help="Required consecutive-lead streak (default 4 weeks)"
    ),
    ic_delta_required: float = typer.Option(
        0.02,
        "--ic-delta",
        help="Required mean IC over baseline (default 0.02, vs 0.01 soft gate)",
    ),
) -> None:
    """Auto-promote tournament challengers that meet strict gates.

    Strict gates (vs the soft gates of `research promote`):
      - DSR ≥ dsr_floor (default 0.6)
      - consecutive lead streak ≥ streak_required (default 4)
      - mean IC > baseline + ic_delta_required (default 0.02)

    Each promoted challenger:
      1. Registry status → shadow_production (existing operator can
         halt or DEPRECATE within 24h to roll back).
      2. audit_trail.OPERATOR_PROMOTION entry with actor='auto:tournament'.
      3. Telegram message announcing the promotion (informs, doesn't gate).

    Designed to be called by `09-research-tournament.sh` after scoring.
    """
    from sibyl.cli.research_cli import auto_promote_impl

    auto_promote_impl(
        dry_run=dry_run,
        dsr_floor=dsr_floor,
        streak_required=streak_required,
        ic_delta_required=ic_delta_required,
    )


# ---------------------------------------------------------------------------
# Model sub-app
# ---------------------------------------------------------------------------
model_app = typer.Typer(help="Model registry: list, show, compare, promote, scan")
app.add_typer(model_app, name="model")


@model_app.command("list")
def model_list(
    domain: str | None = typer.Option(None, help="Filter by domain (nfl, crypto)"),
    status: str | None = typer.Option(None, help="Filter by status"),
) -> None:
    """List all registered models."""
    from sibyl.cli.models_cli import model_list_impl

    model_list_impl(domain, status)


@model_app.command("show")
def model_show(model_id: str = typer.Argument(help="Model ID (e.g. crypto_v5)")) -> None:
    """Show full details for a model."""
    from sibyl.cli.models_cli import model_show_impl

    model_show_impl(model_id)


@model_app.command("compare")
def model_compare(model_ids: list[str] = typer.Argument(help="Model IDs to compare")) -> None:
    """Compare metrics across models side by side."""
    from sibyl.cli.models_cli import model_compare_impl

    model_compare_impl(model_ids)


@model_app.command("promote")
def model_promote(
    model_id: str = typer.Argument(help="Model ID to promote"),
    to_status: str = typer.Option("production", help="Target status"),
    bypass_offline_gate: bool = typer.Option(
        False,
        "--bypass-offline-gate",
        help="Break-glass: skip the crypto offline directional-skill gate (audited).",
    ),
) -> None:
    """Promote a model (default: to production)."""
    from sibyl.cli.models_cli import model_promote_impl

    model_promote_impl(model_id, to_status, bypass_offline_gate=bypass_offline_gate)


@model_app.command("validate-live")
def model_validate_live(
    model_id: str = typer.Argument(help="Model ID to stamp live-validated"),
    note: str = typer.Option(
        ..., "--note", help="Evidence provenance (required), e.g. the two-stage gate verdict"
    ),
) -> None:
    """Stamp a model live-validated (ADR-021 two-stage gate verdict)."""
    from sibyl.cli.models_cli import model_validate_live_impl

    model_validate_live_impl(model_id, note)


@model_app.command("demote-live")
def model_demote_live(
    model_id: str = typer.Argument(help="Model ID to safe-demote"),
    reason: str = typer.Option(..., "--reason", help="Why the stamp is being revoked (required)"),
) -> None:
    """Safe-demote a model's live-validation stamp, preserving the audit trail (ADR-021)."""
    from sibyl.cli.models_cli import model_demote_live_impl

    model_demote_live_impl(model_id, reason)


@model_app.command("auto-promote")
def model_auto_promote(
    domain: str = typer.Argument(help="Sports domain to gate, e.g. mlb / nhl / nfl"),
    candidate: str = typer.Option(
        None,
        "--candidate",
        help="Candidate model id to gate (default: newest non-prod model for the domain)",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Evaluate and print the decision without flipping the registry"
    ),
) -> None:
    """Gate a fresh sports candidate vs production and auto-promote if it wins.

    Implements the Phase-2 gate documented in scripts/retrain_sports_weekly.sh:
    promotes to production only on a finite, out-of-sample win (Δacc ≥ +0.01,
    ΔAUC ≥ +0.015, Brier not worse). Fail-closed. Sports are paper-only, so this
    is the ADR-005 paper-autonomous step — no live capital is touched.
    """
    from sibyl.cli.models_cli import model_auto_promote_impl

    model_auto_promote_impl(domain, candidate, dry_run)


@model_app.command("promote-from-shadow")
def model_promote_from_shadow(
    domain: str = typer.Argument(help="Domain to sign off for live routing, e.g. crypto"),
    model_id: str = typer.Option(
        None, help="Override the shadow model id (default: the domain's shadow_production)"
    ),
    force: bool = typer.Option(
        False, "--force", help="Approve even if the soak verdict is not READY/READY_FOR_APPROVAL"
    ),
    promote_registry: bool = typer.Option(
        False,
        "--promote-registry",
        help="Also flip the shadow_production model to production in the registry",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be approved without recording it"
    ),
    justification: str = typer.Option(
        None,
        "--justification",
        help=(
            "Required when promoting against a non-passing live verdict (ADR-021 "
            "PR-D); recorded immutably in operator_override_audit"
        ),
    ),
) -> None:
    """Operator shadow→live sign-off (ADR-004 §7): records a PROMOTION_APPROVAL."""
    from sibyl.cli.models_cli import model_promote_from_shadow_impl

    model_promote_from_shadow_impl(
        domain,
        model_id=model_id,
        force=force,
        promote_registry=promote_registry,
        dry_run=dry_run,
        justification=justification,
    )


@model_app.command("tag")
def model_tag(
    model_id: str = typer.Argument(help="Model ID to tag"),
    tags: list[str] = typer.Argument(help="Tag(s) to add, e.g. dl_expert"),
    remove: bool = typer.Option(
        False, "--remove", help="Remove the given tag(s) instead of adding"
    ),
) -> None:
    """Add or remove free-form tags on a model (e.g. dl_expert for the ADR-005 gate)."""
    from sibyl.cli.models_cli import model_tag_impl

    model_tag_impl(model_id, tags, remove=remove)


@model_app.command("scan")
def model_scan(
    models_dir: str = typer.Option("models", help="Models directory to scan"),
) -> None:
    """Scan models directory and register any new models."""
    from sibyl.cli.models_cli import model_scan_impl

    model_scan_impl(models_dir)


@model_app.command("export-json")
def model_export_json(
    output: str | None = typer.Option(
        None, "--output", help="Output path (default: models/registry.json)"
    ),
) -> None:
    """Regenerate models/registry.json from the registry backend (ADR-011 Phase 1)."""
    from sibyl.cli.models_cli import model_export_json_impl

    model_export_json_impl(output)


@model_app.command("feature-count")
def model_feature_count(
    model_id: str = typer.Argument(help="Model ID (e.g. equities_v7)"),
    diff: str | None = typer.Option(
        None,
        "--diff",
        help="Compare against another model ID — prints added/removed/common",
    ),
    json_out: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON instead of a rich table",
    ),
    top: int | None = typer.Option(
        None,
        "--top",
        help="Limit feature-name listing to first N (default: all). 0 = all.",
    ),
) -> None:
    """Print a model's feature count + names, or diff two models' feature sets.

    Closes audit F1 — "did equities lose a feature between v7 and v8c?" is
    now `sibyl model feature-count equities_v7 --diff equities_v8c`.
    """
    from sibyl.cli.models_cli import model_feature_count_impl

    model_feature_count_impl(
        model_id,
        diff_against=diff,
        output_json=json_out,
        top=(None if (top is None or top == 0) else top),
    )


# ---------------------------------------------------------------------------
# Lessons sub-app (cross-side knowledge store, Mac↔gmk loop)
# ---------------------------------------------------------------------------
lessons_app = typer.Typer(
    help=(
        "Cross-side lessons store: emit (write one row), used by gmk routines "
        "and the Mac session-debrief hook. See also `sibyl status lessons`."
    )
)
app.add_typer(lessons_app, name="lessons")


@lessons_app.command("emit")
def lessons_emit(
    source: str = typer.Option(..., "--source", help="<host>:<actor>, e.g. gmk:07-research-audit"),
    kind: str = typer.Option(
        ...,
        "--kind",
        help="One of session_debrief, routine_outcome, anomaly, auto_promotion, "
        "auto_deprecation, manual, synthesis",
    ),
    summary: str = typer.Option(..., "--summary", help="One-line headline"),
    detail: str = typer.Option("{}", "--detail", help="JSON object (default empty)"),
    domain: str | None = typer.Option(
        None, "--domain", help="equities | crypto | infra | meta | ..."
    ),
    links: str | None = typer.Option(None, "--links", help='JSON object (e.g. {"ticket_id":42})'),
    confidence: float | None = typer.Option(None, "--confidence", min=0.0, max=1.0, help="0..1"),
) -> None:
    """Write one structured lesson row. Prints the new lesson_id."""
    from sibyl.cli.lessons_cli import emit_lesson_impl

    emit_lesson_impl(
        source=source,
        kind=kind,
        summary=summary,
        detail=detail,
        domain=domain,
        links=links,
        confidence=confidence,
    )


# ---------------------------------------------------------------------------
# Chat-ops sub-app (Telegram approval/halt/gate/promote)
# ---------------------------------------------------------------------------
chatops_app = typer.Typer(
    help=(
        "Chat-driven action queue (Telegram-mediated): request, resolve, pending, list, "
        "expire, session-total."
    )
)
app.add_typer(chatops_app, name="chatops")


@chatops_app.command("request")
def chatops_request(
    kind: str = typer.Argument(help="Action kind (HALT|GATE|TRADE|PROMOTE|DEPRECATE)"),
    payload_json: str = typer.Argument(help="JSON object payload"),
    expires_in_seconds: int = typer.Option(
        300, "--expires-in", help="Expiry in seconds (default 300 = 5m)"
    ),
    session_id: str | None = typer.Option(
        None, "--session-id", help="Optional session id for cumulative-notional bookkeeping"
    ),
    requested_by: str | None = typer.Option(
        None, "--requested-by", help="Override requester id (default: host:pid:user)"
    ),
) -> None:
    """Producer side: write a pending action and return its id."""
    from sibyl.cli.chatops_cli import chatops_request_impl

    chatops_request_impl(kind, payload_json, expires_in_seconds, session_id, requested_by)


@chatops_app.command("resolve")
def chatops_resolve(
    action_id: int = typer.Argument(help="Action id to resolve"),
    confirm: bool = typer.Option(False, "--confirm", help="User tapped CONFIRM"),
    deny: bool = typer.Option(False, "--deny", help="User tapped DENY"),
    resolved_by: str | None = typer.Option(
        None, "--by", help="Resolver identifier (Telegram user id, etc.)"
    ),
    outcome_json: str | None = typer.Option(
        None, "--outcome", help="Optional JSON outcome attached to the resolution"
    ),
) -> None:
    """OpenClaw → CLI: resolve a pending action with confirm or deny."""
    from sibyl.cli.chatops_cli import chatops_resolve_impl

    chatops_resolve_impl(action_id, confirm, deny, resolved_by, outcome_json)


@chatops_app.command("pending")
def chatops_pending(
    kind: list[str] = typer.Option(
        None, "--kind", help="Restrict to kinds (repeatable; default: all valid kinds)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """List unexpired pending actions OpenClaw still needs to deliver."""
    from sibyl.cli.chatops_cli import chatops_pending_impl

    chatops_pending_impl(kind, json_out)


@chatops_app.command("list")
def chatops_list(
    session_id: str | None = typer.Option(None, "--session-id", help="Filter by session id"),
    kind: str | None = typer.Option(None, "--kind", help="Filter by kind"),
    limit: int = typer.Option(50, help="Max rows to return"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON instead of table"),
) -> None:
    """List recent chat-actions (any status)."""
    from sibyl.cli.chatops_cli import chatops_list_impl

    chatops_list_impl(session_id, kind, limit, json_out)


@chatops_app.command("expire")
def chatops_expire() -> None:
    """Sweep expired pending actions (cron target, runs every minute)."""
    from sibyl.cli.chatops_cli import chatops_expire_impl

    chatops_expire_impl()


@chatops_app.command("session-total")
def chatops_session_total(
    session_id: str = typer.Argument(help="Session id"),
    kind: str = typer.Option("TRADE", help="Action kind to sum (default TRADE)"),
) -> None:
    """Print cumulative notional for a session (A4 trade-approval helper)."""
    from sibyl.cli.chatops_cli import chatops_session_total_impl

    chatops_session_total_impl(session_id, kind)


@chatops_app.command("consume")
def chatops_consume() -> None:
    """Run all consumers (HALT now; GATE/TRADE/PROMOTE/DEPRECATE in later PRs)."""
    from sibyl.cli.chatops_cli import chatops_consume_impl

    chatops_consume_impl()


@chatops_app.command("poll")
def chatops_poll(
    forever: bool = typer.Option(
        False,
        "--forever",
        help="Long-running mode for systemd. Default: one tick + exit.",
    ),
    idle_sleep_s: float = typer.Option(
        1.0, "--idle-sleep-s", help="Backoff after empty long-poll iteration."
    ),
) -> None:
    """Poll Telegram: deliver pending actions + drain callback presses."""
    from sibyl.chat_ops.actions import ChatActions
    from sibyl.chat_ops.telegram_poller import TelegramPoller

    poller = TelegramPoller(ChatActions())
    if forever:
        poller.run_forever(idle_sleep_s=idle_sleep_s)
        return
    outcome = poller.run_once()
    typer.echo(
        f"delivered={outcome.delivered} failed={outcome.delivery_failures} "
        f"callbacks={outcome.callbacks_processed} expired={outcome.expired} "
        f"skipped={','.join(outcome.skipped) or '-'}"
    )


@chatops_app.command("bg")
def chatops_bg(
    slug: str = typer.Argument(
        help="Telegram catalog slug (anything you can paste into t.me/bg/<slug>)"
    ),
    kind: str = typer.Option(
        "bg",
        "--kind",
        help="'bg' for wallpaper, 'theme' for chat-theme palette",
    ),
    send: bool = typer.Option(
        False,
        "--send",
        help="Send the apply-link as a Telegram message (default: just print).",
    ),
) -> None:
    """Print or send the tg:// deep-link for a chat background or theme."""
    from sibyl.chat_ops.chat_bg import (
        CURATED_SLUGS,
        background_link,
        send_background_message,
    )

    if kind not in ("bg", "theme"):
        typer.echo(f"--kind must be 'bg' or 'theme', got {kind!r}", err=True)
        raise typer.Exit(code=2)

    # Slug may be a curated alias (e.g. "ops-dark") that maps to a real
    # Telegram catalog slug; resolve before composing the link.
    resolved_kind = kind
    if slug in CURATED_SLUGS:
        curated = CURATED_SLUGS[slug]
        slug = curated.slug
        resolved_kind = curated.kind
        typer.echo(f"# resolved curated alias → kind={resolved_kind} slug={slug}")

    tg, web = background_link(slug, kind=resolved_kind)  # type: ignore[arg-type]
    typer.echo(f"in-app:    {tg}")
    typer.echo(f"universal: {web}")

    if send:
        result = send_background_message(slug, kind=resolved_kind)  # type: ignore[arg-type]
        if result.ok:
            typer.echo(f"sent (message_id={result.message_id})")
        else:
            typer.echo(f"send failed: {result.error}", err=True)
            raise typer.Exit(code=1)


@chatops_app.command("bg-list")
def chatops_bg_list() -> None:
    """List the curated background / theme aliases."""
    from sibyl.chat_ops.chat_bg import CURATED_SLUGS

    for alias, curated in sorted(CURATED_SLUGS.items()):
        typer.echo(f"{alias:<10} {curated.kind:<6} {curated.description}")


# ---------------------------------------------------------------------------
# Risk sub-app
# ---------------------------------------------------------------------------
risk_app = typer.Typer(help="Risk management: halt, status.")
app.add_typer(risk_app, name="risk")


@risk_app.command("halt")
def risk_halt(
    reason: str = typer.Argument(help="Halt reason (audit-trail input, required)"),
    expires_in_seconds: int = typer.Option(
        120, "--expires-in", help="Confirmation window in seconds (default 120)"
    ),
) -> None:
    """Request a HALT via Telegram approval. Operator must confirm within window."""
    from sibyl.cli.chatops_cli import risk_halt_impl

    risk_halt_impl(reason, expires_in_seconds)


# ---------------------------------------------------------------------------
# Status sub-app (read-only chat-friendly summaries)
# ---------------------------------------------------------------------------
status_app = typer.Typer(
    help=(
        "Read-only Markdown status summaries (Telegram-friendly): "
        "equity, festina, risk, research, models, routines."
    )
)
app.add_typer(status_app, name="status")


_THEME_HELP = "Visual theme: bloomberg | digest | alert | compact (default: bloomberg)"


@status_app.command("equity")
def status_equity(
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Production equities model + last Festina conviction snapshot."""
    from sibyl.cli.status_cli import status_equity_impl

    status_equity_impl(theme=theme)


@status_app.command("festina")
def status_festina(
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Last Festina run + per-source IC stats."""
    from sibyl.cli.status_cli import status_festina_impl

    status_festina_impl(theme=theme)


@status_app.command("risk")
def status_risk(
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Kill-switch state + recent HALT activity."""
    from sibyl.cli.status_cli import status_risk_impl

    status_risk_impl(theme=theme)


@status_app.command("research")
def status_research(
    window_hours: int = typer.Option(24, help="Lookback window (default 24h)"),
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Research-loop digest (alias for digest_renderer)."""
    from sibyl.cli.status_cli import status_research_impl

    status_research_impl(window_hours, theme=theme)


@status_app.command("models")
def status_models(
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Production + shadow + experimental + deprecated counts and lists."""
    from sibyl.cli.status_cli import status_models_impl

    status_models_impl(theme=theme)


@status_app.command("routines")
def status_routines(
    theme: str = typer.Option(None, "--theme", help=_THEME_HELP),
) -> None:
    """Last-fire times for claude-routines (from log directory mtimes)."""
    from sibyl.cli.status_cli import status_routines_impl

    status_routines_impl(theme=theme)


@status_app.command("lessons")
def status_lessons(
    days: int = typer.Option(7, "--days", min=1, max=180, help="Lookback window"),
    kind: str | None = typer.Option(None, "--kind", help="Filter by kind"),
    source: str | None = typer.Option(
        None, "--source", help="Exact match or SQL LIKE pattern (e.g. gmk:%)"
    ),
    domain: str | None = typer.Option(None, "--domain", help="Filter by domain"),
    limit: int = typer.Option(50, "--limit", min=1, max=1000, help="Max rows"),
    json_out: bool = typer.Option(False, "--json", help="JSONL output (jq-friendly)"),
) -> None:
    """Recent lessons across both Mac sessions and gmk routines."""
    from sibyl.cli.lessons_cli import status_lessons_impl

    status_lessons_impl(
        days=days,
        kind=kind,
        source=source,
        domain=domain,
        limit=limit,
        json_out=json_out,
    )


# ---------------------------------------------------------------------------
# Supervisor sub-app
# ---------------------------------------------------------------------------
supervisor_app = typer.Typer(help="Autonomous supervisor: watch, retrain, digest, status.")
app.add_typer(supervisor_app, name="supervisor")


@supervisor_app.command()
def watch(
    dry_run: bool = typer.Option(False, "--dry-run", help="Override dry_run=true"),
) -> None:
    """Run one watcher scan cycle (systemd timer target)."""
    from sibyl.cli.supervisor_cli import watch_impl

    watch_impl(dry_run)


@supervisor_app.command("status")
def supervisor_status() -> None:
    """Show supervisor state: pending refits, cooldowns, last actions."""
    from sibyl.cli.supervisor_cli import supervisor_status_impl

    supervisor_status_impl()


@supervisor_app.command()
def retrain(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen"),
) -> None:
    """Process the pending refit queue (train -> validate -> deploy)."""
    from sibyl.cli.supervisor_cli import retrain_impl

    retrain_impl(dry_run)


@supervisor_app.command()
def digest() -> None:
    """Generate daily diagnostic digest (Claude Haiku)."""
    from sibyl.cli.supervisor_cli import digest_impl

    digest_impl()


@supervisor_app.command()
def approve(
    domain: str = typer.Argument(help="Domain to approve staged model for"),
) -> None:
    """Manually approve a staged model for production."""
    from sibyl.cli.supervisor_cli import approve_impl

    approve_impl(domain)


@supervisor_app.command()
def rollback(
    domain: str = typer.Argument(help="Domain to rollback"),
) -> None:
    """Revert to previous production model."""
    from sibyl.cli.supervisor_cli import rollback_impl

    rollback_impl(domain)


@supervisor_app.command("outcomes")
def supervisor_outcomes(
    ledger: str = typer.Option(
        "data/intervention_outcomes.jsonl",
        "--ledger",
        help="Path to the intervention outcomes JSONL ledger.",
    ),
) -> None:
    """Show the SSL intervention outcomes ledger summary (per domain × trigger)."""
    from sibyl.cli.supervisor_cli import outcomes_impl

    outcomes_impl(ledger)


@supervisor_app.command("backfill-outcomes")
def supervisor_backfill_outcomes(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be evaluated"),
) -> None:
    """Re-evaluate every pending intervention against current metrics.

    One-shot tool to fill the SSL ledger with rows for interventions
    that pre-date the per-trigger horizons. Safe to re-run — the ledger
    is idempotent at (timestamp, domain, trigger).
    """
    from sibyl.cli.supervisor_cli import backfill_outcomes_impl

    backfill_outcomes_impl(dry_run)


@supervisor_app.command("service-failure-digest")
def supervisor_service_failure_digest(
    pattern: str = typer.Option(
        "sibyl-*.service",
        "--pattern",
        help="systemd unit glob to scan (matches list-units pattern syntax).",
    ),
    journal_tail_n: int = typer.Option(
        50,
        "--journal-tail",
        min=1,
        max=500,
        help="Lines of journalctl tail to attach to each ticket.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Scan + show what would be enqueued; don't write to research_queue.",
    ),
) -> None:
    """Walk failed Sibyl systemd units; enqueue OPS_TICKETs (de-duped).

    SSL #5: each failing service produces a single OPS_TICKET in the
    research queue with the journal tail and a heuristic root-cause
    sentence. A Claude routine (or human) claims the ticket, fixes the
    root cause, and marks it complete. Subsequent runs skip services
    that already have an open ticket.
    """
    from sibyl.cli.supervisor_cli import service_failure_digest_impl

    service_failure_digest_impl(
        pattern=pattern,
        journal_tail_n=journal_tail_n,
        dry_run=dry_run,
    )


@app.command("validator-outcomes")
def validator_outcomes(
    ledger: str = typer.Option(
        "data/validator_outcomes.jsonl",
        "--ledger",
        help="Path to the validator outcomes JSONL ledger.",
    ),
) -> None:
    """Show the SSL ledger of (validator decision → settled outcome) joins.

    Each row pairs a ClaudeSignalValidator decision (APPROVE/REDUCE/REJECT)
    with the realized P&L of the settled contract. Aggregated per decision:
    win rate, total P&L, mean P&L, cache-hit rate. Daily Claude digest
    reads this to evaluate whether the validator is helping or hurting.
    """
    from rich.console import Console
    from rich.table import Table

    from sibyl.trading.validator_outcome_ledger import load_outcomes, summarize

    console = Console()
    rows = load_outcomes(ledger)
    if not rows:
        console.print(f"[yellow]No rows in ledger at {ledger}[/]")
        return

    summary = summarize(rows)
    table = Table(title=f"Validator Outcomes — {len(rows)} rows from {ledger}")
    table.add_column("Decision", style="cyan")
    table.add_column("N", justify="right")
    table.add_column("Correct", style="green", justify="right")
    table.add_column("Wrong", style="red", justify="right")
    table.add_column("Win %", justify="right")
    table.add_column("Total P&L ($)", justify="right")
    table.add_column("Mean P&L ($)", justify="right")
    table.add_column("Cache %", justify="right")
    for decision, b in sorted(summary.items()):
        table.add_row(
            decision,
            str(b["n"]),
            str(b["correct"]),
            str(b["incorrect"]),
            f"{b['win_rate'] * 100:5.1f}",
            f"{b['total_pnl_cents'] / 100:+9.2f}",
            f"{b['mean_pnl_cents'] / 100:+8.2f}",
            f"{b['from_cache_pct'] * 100:5.1f}",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Copy trader sub-app
# ---------------------------------------------------------------------------
copy_app = typer.Typer(help="Copy trader: monitor top Polymarket wallets and mirror trades.")
app.add_typer(copy_app, name="copy")


@copy_app.command("profile")
def copy_profile(
    top_n: int = typer.Option(200, "--top-n", help="Profile top N wallets from leaderboard"),
    max_trades: int = typer.Option(5000, "--max-trades", help="Max trades to fetch per wallet"),
    output: str = typer.Option(
        "data/wallet_profiles.parquet", "--output", help="Output parquet path"
    ),
) -> None:
    """Batch-profile wallets from Polymarket leaderboard."""
    from sibyl.cli.copy_cli import copy_profile_impl

    copy_profile_impl(top_n, max_trades, output)


@copy_app.command("clusters")
def copy_clusters(
    profiles_path: str = typer.Option(
        "data/wallet_profiles.parquet", "--profiles", help="Profiles parquet path"
    ),
    n_clusters: int = typer.Option(8, "--n-clusters", help="Number of clusters"),
    output: str = typer.Option(
        "data/wallet_clusters.parquet", "--output", help="Output parquet path"
    ),
) -> None:
    """Cluster profiled wallets by behavioral similarity."""
    from sibyl.cli.copy_cli import copy_clusters_impl

    copy_clusters_impl(profiles_path, n_clusters, output)


@copy_app.command()
def monitor(
    top_n: int = typer.Option(200, help="Track top N wallets"),
    poll: float = typer.Option(30.0, help="Poll interval in seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Run wallet monitor -- polls Polymarket, writes IPC signals."""
    from sibyl.cli.copy_cli import copy_monitor_impl

    copy_monitor_impl(top_n, poll, ipc_dir)


@copy_app.command()
def leaders(
    top_n: int = typer.Option(200, help="Track top N wallets"),
) -> None:
    """Show tracked leaders and their stats."""
    from sibyl.cli.copy_cli import copy_leaders_impl

    copy_leaders_impl(top_n)


@copy_app.command()
def signals(
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Show current leader signals from IPC."""
    from sibyl.cli.copy_cli import copy_signals_impl

    copy_signals_impl(ipc_dir)


@copy_app.command("run")
def copy_run(
    config: str = typer.Option("", help="TOML config path"),
    bankroll: int = typer.Option(10_000, help="Bankroll in cents"),
    kelly_cap: float = typer.Option(0.12, help="Kelly fraction cap"),
    min_convergence: int = typer.Option(2, help="Min leader convergence"),
    top_n: int = typer.Option(200, help="Track top N wallets"),
    poll: float = typer.Option(5.0, help="Executor poll interval seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
    live: bool = typer.Option(False, help="Live execution (default: dry run)"),
) -> None:
    """Run copy trader: monitor + executor + exit management in one loop."""
    from sibyl.cli.copy_cli import copy_run_impl

    copy_run_impl(config, bankroll, kelly_cap, min_convergence, top_n, poll, ipc_dir, live)


# ---------------------------------------------------------------------------
# RL execution trainer sub-app (item 4 of the autopilot stack).
# Separate top-level because item 1's autopilot_cli.py has not merged yet —
# will fold into that when it lands.
# ---------------------------------------------------------------------------
from sibyl.cli.rl_train_cli import rl_train_app  # noqa: E402

app.add_typer(rl_train_app, name="rl-train")


# ---------------------------------------------------------------------------
# KOL monitor sub-app
# ---------------------------------------------------------------------------
kol_app = typer.Typer(help="KOL monitor: track Twitter influencer sentiment.")
app.add_typer(kol_app, name="kol")


@kol_app.command()
def kol_monitor(
    poll: float = typer.Option(900.0, help="Poll interval in seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Run KOL sentiment monitor."""
    from sibyl.cli.kol_cli import kol_monitor_impl

    kol_monitor_impl(poll, ipc_dir)


@kol_app.command()
def kol_status(
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Show latest KOL signals from IPC."""
    from sibyl.cli.kol_cli import kol_status_impl

    kol_status_impl(ipc_dir)


if __name__ == "__main__":
    app()
