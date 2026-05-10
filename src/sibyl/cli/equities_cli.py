"""Equities-specific commands: rank, report-equities, freshness."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()
logger = logging.getLogger(__name__)


def rank_impl(
    model_dir: str,
    top: int,
    min_piotroski: int,
    min_altman_z: float,
    max_sector_pct: float,
    theme: str,
    include_adrs: bool,
) -> None:
    """Implementation of the 'rank' command."""
    import pandas as pd

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    from sibyl.domains.equities.value_portfolio import (
        ValuePortfolioBuilder,
        ValuePortfolioConfig,
    )

    model_path = Path(model_dir)
    if not model_path.exists():
        console.print(f"[red]Model not found: {model_dir}[/]")
        console.print("Train first: sibyl train equities --preset value")
        raise typer.Exit(1)

    # Determine model type from metadata
    metadata_path = model_path / "metadata.json"
    model_type = "xgboost"
    if metadata_path.exists():
        with open(metadata_path) as f:
            meta = json.load(f)
        model_type = meta.get("model_type", "xgboost")

    # Load model based on type
    try:
        if model_type == "lambdarank":
            import lightgbm as lgb

            model = lgb.Booster(model_file=str(model_path / "model.json"))
        else:
            import xgboost as xgb

            model = xgb.XGBRegressor()
            model.load_model(str(model_path / "model.json"))
    except Exception as e:
        console.print(f"[red]Failed to load {model_type} model: {e}[/]")
        raise typer.Exit(1) from e

    # Load feature names
    feature_names_path = model_path / "feature_names.json"
    if feature_names_path.exists():
        with open(feature_names_path) as f:
            feature_names = json.load(f)
    else:
        console.print("[red]feature_names.json not found in model directory[/]")
        raise typer.Exit(1)

    store = EquityDataStore()
    universe = EquityUniverse(include_adrs=include_adrs)
    extractor = EquitiesFeatureExtractor()
    tickers = universe.get_tickers()

    console.print(f"[bold green]Sibyl Rank[/] -- Scoring {len(tickers)} tickers")

    from rich.progress import Progress

    scores: dict[str, float] = {}
    quality_data: dict[str, dict] = {}
    ticker_info: dict[str, dict] = {}

    with Progress(console=console) as progress:
        task = progress.add_task("Extracting features...", total=len(tickers))

        for ticker in tickers:
            progress.advance(task)

            prices = store.load_prices(ticker)
            if prices.empty or len(prices) < 30:
                continue

            fundamentals = store.load_fundamentals(ticker)
            fund_dict = None
            fund_history = None
            if not fundamentals.empty:
                fund_sorted = fundamentals.sort_values("date")
                fund_dict = fund_sorted.iloc[-1].to_dict()
                if len(fund_sorted) >= 2:
                    fund_history = fund_sorted.to_dict("records")

            try:
                features = extractor.extract(
                    prices=prices,
                    fundamentals=fund_dict,
                    fundamentals_history=fund_history,
                )
            except Exception:
                continue

            # Build feature vector in model order
            try:
                feature_vec = pd.DataFrame(
                    [{fn: features.get(fn, float("nan")) for fn in feature_names}]
                )
                score = float(model.predict(feature_vec)[0])
                scores[ticker] = score
            except Exception:
                continue

            # Collect quality data for filtering
            qd: dict[str, Any] = {}
            if fund_dict:
                pe = fund_dict.get("pe")
                roic = fund_dict.get("roic")
                fcf = fund_dict.get("fcf_yield")
                if pe is not None:
                    qd["pe"] = pe
                if roic is not None:
                    qd["roic"] = roic
                if fcf is not None:
                    qd["fcf_yield"] = fcf

            # Financial scores
            fs_df = store.load_financial_scores(ticker)
            if not fs_df.empty:
                latest = fs_df.sort_values("date").iloc[-1]
                pf = latest.get("piotroski_f")
                az = latest.get("altman_z")
                if pf is not None:
                    qd["piotroski_f"] = pf
                if az is not None:
                    qd["altman_z"] = az

            quality_data[ticker] = qd
            ticker_info[ticker] = {
                "sector": universe.sector_map.get(ticker, "Unknown"),
                **qd,
            }

    if not scores:
        console.print("[red]No tickers scored. Check data ingestion.[/]")
        raise typer.Exit(1)

    # Theme boost: multiply theme tickers' scores by 1.25
    _THEMES = {
        "semis": [
            "NVDA",
            "AMD",
            "INTC",
            "MU",
            "ASML",
            "TSM",
            "LRCX",
            "KLAC",
            "AMAT",
            "QCOM",
            "AVGO",
            "TXN",
            "MRVL",
            "ON",
        ],
        "defense": ["LMT", "RTX", "NOC", "GD", "BA", "HII", "LHX"],
        "energy": ["XOM", "CVX", "VLO", "MPC", "PSX", "SLB", "EOG"],
        "pharma": ["LLY", "UNH", "JNJ", "MRK", "ABBV", "PFE", "BMY", "AMGN"],
    }
    if theme and theme in _THEMES:
        for t in _THEMES[theme]:
            if t in scores:
                scores[t] *= 1.25

    # Build portfolio
    builder = ValuePortfolioBuilder(
        ValuePortfolioConfig(
            n_positions=top,
            min_piotroski_f=min_piotroski,
            min_altman_z=min_altman_z,
            max_sector_pct=max_sector_pct,
        )
    )
    portfolio = builder.build(
        scores=scores,
        quality_data=quality_data,
        sector_map=universe.sector_map,
    )

    # Display results
    table = Table(title=f"Top {len(portfolio.holdings)} Value Stocks")
    table.add_column("#", style="dim", width=3)
    table.add_column("Ticker", style="cyan bold")
    table.add_column("Sector", style="dim")
    table.add_column("Score", justify="right")
    table.add_column("PE", justify="right")
    table.add_column("ROIC", justify="right")
    table.add_column("FCF Yield", justify="right")
    table.add_column("Piotroski", justify="right")
    table.add_column("Altman Z", justify="right")
    table.add_column("Weight", justify="right")

    ranked_holdings = sorted(
        portfolio.holdings.items(),
        key=lambda x: portfolio.scores.get(x[0], 0),
        reverse=True,
    )
    for i, (ticker, weight) in enumerate(ranked_holdings, 1):
        info = ticker_info.get(ticker, {})
        table.add_row(
            str(i),
            ticker,
            info.get("sector", "?"),
            f"{portfolio.scores.get(ticker, 0):.3f}",
            f"{info.get('pe', float('nan')):.1f}" if info.get("pe") else "-",
            f"{info.get('roic', float('nan')):.1%}" if info.get("roic") else "-",
            f"{info.get('fcf_yield', float('nan')):.1%}" if info.get("fcf_yield") else "-",
            str(int(info.get("piotroski_f", 0))) if info.get("piotroski_f") else "-",
            f"{info.get('altman_z', float('nan')):.1f}" if info.get("altman_z") else "-",
            f"{weight:.1%}",
        )

    console.print()
    console.print(table)
    console.print(
        f"\n[dim]{portfolio.n_candidates} scored, "
        f"{len(portfolio.excluded_quality)} excluded (quality), "
        f"{len(portfolio.excluded_sector)} excluded (sector cap)[/]"
    )


def report_equities_impl(model_dir: str, top: int) -> None:
    """Implementation of the 'report-equities' command."""
    from datetime import UTC, datetime

    import pandas as pd

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    store = EquityDataStore()
    universe = EquityUniverse()
    extractor = EquitiesFeatureExtractor()

    # Load model
    try:
        import xgboost as xgb

        mdl = xgb.XGBRegressor()
        mdl.load_model(str(Path(model_dir) / "model.json"))
        with open(Path(model_dir) / "feature_names.json") as f:
            feat_names = json.load(f)
    except Exception as e:
        console.print(f"[red]Cannot load model: {e}[/]")
        raise typer.Exit(1) from e

    console.print("[bold green]Equities Portfolio Report[/]")
    console.print(f"  Date: [cyan]{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}[/]")
    console.print()

    # Score universe
    scores: dict[str, float] = {}
    ticker_info: dict[str, dict] = {}
    tickers = universe.get_tickers()

    for ticker in tickers:
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 30:
            continue
        fundamentals = store.load_fundamentals(ticker)
        fund_dict = None
        if not fundamentals.empty:
            fund_dict = fundamentals.sort_values("date").iloc[-1].to_dict()
        try:
            features = extractor.extract(prices=prices, fundamentals=fund_dict)
            fv = pd.DataFrame([{fn: features.get(fn, float("nan")) for fn in feat_names}])
            scores[ticker] = float(mdl.predict(fv)[0])
        except Exception:
            continue

        info: dict[str, Any] = {"sector": universe.sector_map.get(ticker, "?")}
        if fund_dict:
            for k in ("pe", "roic", "fcf_yield", "gross_margin", "debt_to_equity"):
                info[k] = fund_dict.get(k)

        # Insider activity
        insider = store.load_insider_txns(ticker)
        if not insider.empty:
            recent = insider[insider["date"] >= (datetime.now(UTC) - pd.Timedelta(days=90))]
            if "transaction_type" in recent.columns:
                buys = recent[recent["transaction_type"] == "buy"]
                info["insider_buys_90d"] = len(buys)
            else:
                info["insider_buys_90d"] = 0

        ticker_info[ticker] = info

    if not scores:
        console.print("[red]No tickers scored[/]")
        raise typer.Exit(1)

    # Top holdings
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top]

    # Holdings table
    table = Table(title=f"Top {top} Value Holdings")
    table.add_column("#", style="dim", width=3)
    table.add_column("Ticker", style="cyan bold")
    table.add_column("Sector")
    table.add_column("Score", justify="right")
    table.add_column("PE", justify="right")
    table.add_column("ROIC", justify="right")
    table.add_column("FCF Yield", justify="right")
    table.add_column("D/E", justify="right")

    for i, (ticker, score) in enumerate(ranked, 1):
        info = ticker_info.get(ticker, {})
        table.add_row(
            str(i),
            ticker,
            info.get("sector", "?"),
            f"{score:.3f}",
            f"{info['pe']:.1f}" if info.get("pe") else "-",
            f"{info['roic']:.1%}" if info.get("roic") else "-",
            f"{info['fcf_yield']:.1%}" if info.get("fcf_yield") else "-",
            f"{info['debt_to_equity']:.2f}" if info.get("debt_to_equity") else "-",
        )
    console.print(table)

    # Sector allocation
    sector_weight: dict[str, int] = {}
    for ticker, _ in ranked:
        s = ticker_info.get(ticker, {}).get("sector", "?")
        sector_weight[s] = sector_weight.get(s, 0) + 1

    console.print()
    sec_table = Table(title="Sector Allocation")
    sec_table.add_column("Sector", style="bold")
    sec_table.add_column("Count", justify="right")
    sec_table.add_column("Weight", justify="right")
    for s, cnt in sorted(sector_weight.items(), key=lambda x: x[1], reverse=True):
        sec_table.add_row(s, str(cnt), f"{cnt / top:.0%}")
    console.print(sec_table)

    # Benchmark comparison
    console.print()
    vti = store.load_prices("VTI")
    if not vti.empty:
        vti_sorted = vti.sort_values("date")
        ytd_start = vti_sorted[vti_sorted["date"] >= f"{datetime.now(UTC).year}-01-01"]
        if not ytd_start.empty:
            vti_ytd = float(ytd_start.iloc[-1]["close"] / ytd_start.iloc[0]["close"] - 1)
            console.print(f"  VTI YTD: [cyan]{vti_ytd:+.1%}[/]")

    console.print(f"\n[dim]{len(scores)} tickers scored from {len(tickers)} universe[/]")


def freshness_impl() -> None:
    """Implementation of the 'freshness' command."""
    from datetime import UTC, datetime

    data_dir = Path("data/equities")
    universe_size = 445

    table = Table(title="Equities Data Freshness")
    table.add_column("Source", style="bold")
    table.add_column("Files", justify="right")
    table.add_column("Coverage", justify="right")
    table.add_column("Newest", justify="right")
    table.add_column("Age (days)", justify="right")
    table.add_column("Status")

    sources = [
        "prices",
        "fundamentals",
        "earnings",
        "estimates",
        "growth",
        "news",
        "insider",
        "short_interest",
        "peers",
        "price_targets",
        "filings",
        "grades",
        "financial_scores",
        "institutional",
        "congressional",
        "options_flow",
        "transcripts",
        "analyses",
    ]

    now = datetime.now(UTC)
    for source in sources:
        src_dir = data_dir / source
        if not src_dir.exists():
            table.add_row(source, "0", "0%", "-", "-", "[red]MISSING[/]")
            continue

        files = list(src_dir.glob("*.parquet"))
        n_files = len(files)
        coverage = f"{n_files / universe_size:.0%}" if n_files > 0 else "0%"

        if files:
            newest = max(f.stat().st_mtime for f in files)
            newest_dt = datetime.fromtimestamp(newest, tz=UTC)
            age_days = (now - newest_dt).days
            date_str = newest_dt.strftime("%Y-%m-%d")

            if age_days <= 7:
                status_str = "[green]FRESH[/]"
            elif age_days <= 30:
                status_str = "[yellow]AGING[/]"
            else:
                status_str = "[red]STALE[/]"

            table.add_row(source, str(n_files), coverage, date_str, str(age_days), status_str)
        else:
            table.add_row(source, "0", "0%", "-", "-", "[red]EMPTY[/]")

    console.print(table)

    # Macro data
    macro_dir = data_dir / "macro"
    if macro_dir.exists():
        macro_files = list(macro_dir.glob("*.parquet"))
        console.print(f"\n[dim]Macro series: {len(macro_files)} FRED series ingested[/]")


def score_equities_v7_impl(
    universe_file: str,
    out: str,
    model_dir: str,
    data_dir: str,
    min_price_history: int,
) -> None:
    """Score a universe with Equities v7, write {ticker: raw_score} JSON.

    This is the scoring job that produces the predictions artifact the
    Festina EquitiesV7Source adapter consumes (ADR-002 Milestone 2).
    Reads point-in-time data from parquet (EquityDataStore) so no live
    API keys are required at inference time.
    """
    import json
    from datetime import UTC, datetime
    from pathlib import Path

    import pandas as pd
    from rich.progress import Progress

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    from sibyl.domains.equities.model import EquitiesPredictionModel

    universe_path = Path(universe_file)
    if not universe_path.exists():
        console.print(f"[red]Universe file not found:[/] {universe_path}")
        raise typer.Exit(code=2)
    tickers = [
        line.strip()
        for line in universe_path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not tickers:
        console.print(f"[red]Empty universe in {universe_path}[/]")
        raise typer.Exit(code=2)

    model = EquitiesPredictionModel(model_dir=model_dir)
    try:
        model.load()
    except FileNotFoundError as exc:
        console.print(f"[red]Model not found at {model_dir}:[/] {exc}")
        raise typer.Exit(code=2) from exc

    feature_names = getattr(model, "feature_names", None)
    # `not feature_names` would raise ValueError on a numpy array / pandas Index
    # ("truth value ambiguous"); use an explicit None + len(0) guard so the
    # function is agnostic to whether the model stores names as list, tuple,
    # Index, or array.
    if feature_names is None or len(feature_names) == 0:
        console.print("[red]Model has no feature_names; retrain or check model dir[/]")
        raise typer.Exit(code=2)

    store = EquityDataStore(data_dir=data_dir)
    extractor = EquitiesFeatureExtractor()

    console.print(
        f"[bold green]sibyl score-equities-v7[/] -- scoring {len(tickers)} tickers with {model_dir}"
    )

    scores: dict[str, float] = {}
    thin_history: list[str] = []
    feature_errors: list[str] = []
    predict_errors: list[str] = []

    # Pass 1: per-ticker feature extraction. Accumulate into a list of
    # (ticker, feature_vec) tuples rather than calling model.predict per
    # ticker. XGBoost / LightGBM `predict()` has ~1-5ms of fixed overhead
    # per call (DMatrix alloc, tree setup); at N=500 that's 0.5-2.5s of
    # pure overhead, dwarfing actual inference. Batching into one call
    # takes the scoring step from seconds to ~100ms.
    batch_rows: list[dict[str, float]] = []
    batch_tickers: list[str] = []

    with Progress(console=console) as progress:
        task = progress.add_task("Extracting features...", total=len(tickers))
        for ticker in tickers:
            progress.advance(task)
            prices = store.load_prices(ticker)
            if prices.empty or len(prices) < min_price_history:
                thin_history.append(ticker)
                continue

            fundamentals = store.load_fundamentals(ticker)
            fund_dict: dict[str, Any] | None = None
            fund_history: list[dict[str, Any]] | None = None
            if not fundamentals.empty:
                fund_sorted = fundamentals.sort_values("date")
                fund_dict = fund_sorted.iloc[-1].to_dict()
                if len(fund_sorted) >= 2:
                    fund_history = fund_sorted.to_dict("records")

            try:
                features = extractor.extract(
                    prices=prices,
                    fundamentals=fund_dict,
                    fundamentals_history=fund_history,
                )
            except (KeyError, ValueError, RuntimeError) as exc:
                logger.debug("Feature extraction failed for %s: %s", ticker, exc, exc_info=True)
                feature_errors.append(ticker)
                continue

            batch_rows.append({fn: features.get(fn, float("nan")) for fn in feature_names})
            batch_tickers.append(ticker)

    # Pass 2: single batch predict. Falls back to per-ticker on failure so
    # a model incompatible with batch calls degrades rather than losing
    # the full universe.
    if batch_rows:
        # EquitiesPredictionModel.predict overloads the ABC's signature to
        # accept a DataFrame directly (returns np.ndarray); mypy can't see
        # this overload, so cast to Any for the batch predict path.
        predict: Any = model.predict
        try:
            stacked = pd.DataFrame(batch_rows, columns=list(feature_names))
            predictions = predict(stacked)
            for ticker, raw in zip(batch_tickers, predictions, strict=True):
                scores[ticker] = float(raw)
        except (KeyError, ValueError, RuntimeError, TypeError) as exc:
            logger.warning("Batch predict failed (%s); falling back to per-ticker loop", exc)
            for ticker, row in zip(batch_tickers, batch_rows, strict=True):
                try:
                    feature_vec = pd.DataFrame([row], columns=list(feature_names))
                    scores[ticker] = float(predict(feature_vec)[0])
                except (KeyError, ValueError, RuntimeError) as inner_exc:
                    logger.debug("Predict failed for %s: %s", ticker, inner_exc, exc_info=True)
                    predict_errors.append(ticker)

    if not scores:
        console.print("[red]No tickers scored successfully.[/]")
        raise typer.Exit(code=1)

    as_of = datetime.now(UTC)
    artifact = {
        "as_of": as_of.isoformat(),
        "source": "equities_v7",
        "model_version": Path(model_dir).name,
        "scores": scores,
    }
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(artifact, indent=2))

    console.print(
        f"\n[green]Wrote {len(scores)} scores to {out_path}[/]  "
        f"(thin_history={len(thin_history)}  "
        f"feature_errors={len(feature_errors)}  "
        f"predict_errors={len(predict_errors)})"
    )
    if thin_history and len(thin_history) <= 10:
        console.print(f"[dim]Thin-history tickers: {', '.join(thin_history)}[/]")


# ─────────────────────────────────────────────────────────────────────
# Re-validation (M5 from 2026-05-09 strategic synthesis)
# ─────────────────────────────────────────────────────────────────────


# Exit codes mirror the verdict so wrapping systemd / shell sees the
# state at exit. Align with model_revalidations.VERDICTS.
_EXIT_PASS = 0
_EXIT_WARN = 1
_EXIT_HALT = 2


def _read_metadata_metrics(model_dir: Path) -> tuple[float, float, float]:
    """Pull (ic, ic_ir, hit_rate) from a freshly-trained model dir.

    Mirrors the `_get` helper in `scripts/retrain_equities_taskflow.sh`:
    metric keys live under metadata['metrics'] (preferred) but fall back
    to top-level for legacy shapes. Accepts both `rank_ic`/`rank_ic_ir`
    (LambdaRank trainer) and `ic`/`ic_ir` (legacy XGBoost path).
    """
    metadata_path = model_dir / "metadata.json"
    if not metadata_path.exists():
        raise FileNotFoundError(f"metadata.json missing in {model_dir}")
    metadata = json.loads(metadata_path.read_text())

    def _pick(*keys: str, default: float | None = None) -> float:
        m = metadata.get("metrics") or {}
        for k in keys:
            v = m.get(k)
            if v is None:
                v = metadata.get(k)
            if v is not None:
                return float(v)
        if default is None:
            raise KeyError(f"no value for any of {keys} in {metadata_path}")
        return default

    return (
        _pick("rank_ic", "ic"),
        _pick("rank_ic_ir", "ic_ir"),
        _pick("hit_rate"),
    )


def _features_sha(model_dir: Path) -> str:
    """SHA-256 of the model's feature_names.json (or features.json), or
    'unknown' if neither exists. Used as part of the config_hash so a
    re-validation against a different feature set is a different row."""
    import hashlib

    for fname in ("feature_names.json", "features.json"):
        fpath = model_dir / fname
        if fpath.exists():
            return hashlib.sha256(fpath.read_bytes()).hexdigest()[:16]
    return "unknown"


def revalidate_equities_impl(
    *,
    tag: str,
    model_dir: str | None,
    skip_retrain: bool,
    horizon_days: int,
    notes: str | None,
    persist: bool,
) -> int:
    """Implementation of `sibyl revalidate-equities`.

    Returns the exit code (0=PASS, 1=WARN, 2=HALT). The CLI command
    (registered in cli/__init__.py) raises typer.Exit(code) on the
    return value so wrapping systemd reports the verdict as exit
    status.

    Args:
        tag: Revalidation label, e.g. "20260510_v7revalidation". Used
            for the model dir name (when retraining) and as part of the
            UNIQUE constraint on the persisted row.
        model_dir: Path to an already-trained model dir to evaluate.
            Mutually exclusive with the auto-retrain path. When None
            and skip_retrain=False, the script invokes
            scripts/retrain_equities_taskflow.sh with RETRAIN_TAG=tag.
        skip_retrain: Skip the retrain stage (model_dir must be set).
            For testing the gate against an existing model.
        horizon_days: Forward-return horizon used during training (90 by
            default — matches §5.1 methodology). Goes into config_hash.
        notes: Free-form note attached to the persisted row.
        persist: If False, applies the gate and prints the verdict but
            does NOT write to model_revalidations or halt.json. Useful
            for dry-run inspection on Mac.
    """
    import subprocess

    from sibyl.constants import IPC_BASE_DIR
    from sibyl.ipc.bridge import DXBridge
    from sibyl.models.revalidations import (
        RevalidationsRepository,
        apply_gate,
        compute_config_hash,
    )

    repo_root = Path(__file__).resolve().parents[3]

    if skip_retrain:
        if not model_dir:
            console.print("[red]--skip-retrain requires --model-dir.[/]")
            return 2
        target_dir = Path(model_dir)
    elif model_dir:
        # Caller provided a model dir AND wants the retrain skipped. Be
        # explicit: this is the gate-only path.
        target_dir = Path(model_dir)
        console.print(f"[dim]Using existing model dir {target_dir} (no retrain).[/]")
    else:
        # Full path: invoke the retrain taskflow with our tag.
        retrain_script = repo_root / "scripts" / "retrain_equities_taskflow.sh"
        if not retrain_script.exists():
            console.print(f"[red]retrain script not found: {retrain_script}[/]")
            return 2
        console.print(
            f"[bold green]sibyl revalidate-equities[/] — invoking retrain with RETRAIN_TAG={tag}"
        )
        env = {"RETRAIN_TAG": tag}
        try:
            subprocess.run(
                ["bash", str(retrain_script)],
                env={**dict(__import__("os").environ), **env},
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            console.print(f"[red]Retrain failed: exit {exc.returncode}[/]")
            return 2
        target_dir = repo_root / "models" / f"equities_v9_{tag}"

    if not target_dir.exists():
        console.print(f"[red]Model dir not found after retrain: {target_dir}[/]")
        return 2

    # Read metrics + apply gate.
    try:
        new_ic, new_ic_ir, new_hit = _read_metadata_metrics(target_dir)
    except (FileNotFoundError, KeyError) as exc:
        console.print(f"[red]Failed to read metrics from {target_dir}: {exc}[/]")
        return 2

    verdict = apply_gate(new_ic=new_ic, new_ic_ir=new_ic_ir, new_hit_rate=new_hit)

    # Tag for ranker/sample_freq match what the trainer uses by default.
    config_hash = compute_config_hash(
        horizon_days=horizon_days,
        ranker="lambdarank",
        features_sha=_features_sha(target_dir),
        sample_freq="weekly",
    )

    console.print(
        f"\n[bold]Verdict: {verdict.verdict}[/]  "
        f"new_ic={verdict.new_ic:.4f}  "
        f"ir={verdict.new_ic_ir:.4f}  "
        f"hit={verdict.new_hit_rate:.4f}\n"
        f"thresholds={verdict.threshold_pass}\n"
        f"config_hash={config_hash[:16]}...  model={target_dir}"
    )

    halt_artifact_path: str | None = None
    if verdict.verdict == "HALT" and persist:
        halt_path = Path(IPC_BASE_DIR) / "halt.json"
        try:
            bridge = DXBridge(base_dir=str(IPC_BASE_DIR))
            bridge.write_halt(f"equities_v7_revalidation: ic={verdict.new_ic:.4f} < halt_floor")
            halt_artifact_path = str(halt_path)
            console.print(f"[red]HALT written: {halt_path}[/]")
        except Exception as exc:  # noqa: BLE001 — fail loud
            console.print(f"[red]CRITICAL: HALT verdict but halt.json write failed: {exc}[/]")
            return _EXIT_HALT

    if persist:
        try:
            row_id = RevalidationsRepository().upsert(
                model_id="equities_v7",
                revalidation_tag=tag,
                verdict=verdict,
                config_hash=config_hash,
                new_model_path=str(target_dir),
                halt_artifact_path=halt_artifact_path,
                notes=notes,
            )
            console.print(f"[green]Persisted revalidation_id={row_id} to model_revalidations.[/]")
        except Exception as exc:  # noqa: BLE001 — CLI boundary
            console.print(f"[red]Persist failed: {exc}[/]")
            # Don't downgrade verdict on persist failure — exit reflects
            # the gate's actual decision.
            if verdict.verdict == "PASS":
                return _EXIT_WARN  # signal partial failure
            # WARN/HALT verdict already non-zero exit; just return same.
    else:
        console.print("[dim]--no-persist: skipping DB write and halt.json.[/]")

    return {"PASS": _EXIT_PASS, "WARN": _EXIT_WARN, "HALT": _EXIT_HALT}[verdict.verdict]
