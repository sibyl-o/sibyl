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
    """Score a universe with Equities v7, write the predictions artifact JSON.

    This is the scoring job that produces the predictions artifact the
    Festina EquitiesV7Source adapter consumes (ADR-002 Milestone 2).
    Reads point-in-time data from parquet (EquityDataStore) so no live
    API keys are required at inference time.

    The artifact also carries an optional per-name ``uncertainty`` map (EWMA
    annualized realized vol, from the same PIT close panel) for the Festina
    conviction-shrink lever. It is inert until the allocator's
    ``uncertainty_penalty_lambda`` > 0 (default 0), so emitting it does not
    change allocations or the composite-IC backtest.
    """
    import json
    from datetime import UTC, datetime
    from pathlib import Path

    import pandas as pd
    from rich.progress import Progress

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    from sibyl.domains.equities.festina.uncertainty import ewma_annualized_vol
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

    # Single scoring timestamp — used for both the gkx as_of and the
    # artifact's `as_of` so they cannot drift within one run.
    _score_as_of = datetime.now(UTC)

    # SPY series for gkx_* risk features (beta/coskewness/downside_beta).
    # Loaded once; compute_gkx_features filters to <= as_of per ticker.
    # This batch scorer builds feature vectors directly (not via
    # model._extract_features), so it needs its own gkx wiring — without it
    # the production Festina artifact serves all gkx_* (28% of v7 importance)
    # as NaN. See compute_gkx_features / the gkx-parity work.
    try:
        spy_prices = store.load_prices("SPY")
        if spy_prices.empty:
            spy_prices = None
    except Exception:
        spy_prices = None

    console.print(
        f"[bold green]sibyl score-equities-v7[/] -- scoring {len(tickers)} tickers with {model_dir}"
    )

    scores: dict[str, float] = {}
    # Per-name prediction-uncertainty widths (EWMA annualized realized vol) for
    # the already-plumbed-but-never-fed Festina `uncertainty` column. Computed
    # from the same PIT close panel loaded for features, so no extra I/O. Inert
    # until the allocator's `uncertainty_penalty_lambda` > 0 (default 0).
    uncertainty: dict[str, float] = {}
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

            # Prediction-uncertainty width from the same PIT close panel. None
            # (thin/degenerate history) ⇒ omit ⇒ reader defaults it to 0.0.
            width = ewma_annualized_vol(prices, _score_as_of)
            if width is not None:
                uncertainty[ticker] = width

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

            # gkx_* firm characteristics — the production Festina path. Scored
            # live (as_of=now, full-history prices → PIT-consistent). Restores
            # ~28% of v7 importance that this batch scorer served as NaN.
            try:
                from sibyl.domains.equities.firm_characteristics import compute_gkx_features

                features.update(
                    compute_gkx_features(
                        prices,
                        fund_dict,
                        ticker,
                        str(_score_as_of.date()),
                        spy_prices=spy_prices,
                    )
                )
            except Exception:
                logger.debug("gkx computation failed for %s", ticker, exc_info=True)

            # Earnings-event features — the production Festina path. Same
            # present-at-train / NaN-at-serve skew as gkx: build_feature_row
            # merges these at train+tournament time, but this batch scorer never
            # loaded earnings, so any earnings feature in a challenger's
            # feature_names served as NaN. Reuse the SAME producer (no
            # reimplementation → train==score). Scored as_of=now with
            # full-history prices → PIT-consistent.
            try:
                earn_df = store.load_earnings(ticker)
                if not earn_df.empty:
                    from sibyl.domains.equities.data.earnings_fetcher import (
                        EarningsFetcher,
                        naive_dates,
                        naive_ts,
                    )

                    # Store loads dates as tz-AWARE UTC; _score_as_of is tz-aware
                    # datetime.now(UTC). Strip BOTH the frames AND as_of to naive
                    # (ordering-preserving → train-identical) so the comparison
                    # doesn't raise → NaN. PIT-filter earnings AND prices (the FMP
                    # parquet carries the next *scheduled* earnings date).
                    as_of_norm = naive_ts(_score_as_of)
                    earn_n = naive_dates(earn_df) if "date" in earn_df.columns else earn_df
                    prices_n = naive_dates(prices) if "date" in prices.columns else prices
                    earn_pit = (
                        earn_n[earn_n["date"] <= as_of_norm] if "date" in earn_n.columns else earn_n
                    )
                    prices_pit = (
                        prices_n[prices_n["date"] <= as_of_norm]
                        if "date" in prices_n.columns
                        else prices_n
                    )
                    if not earn_pit.empty:
                        features.update(
                            EarningsFetcher.compute_earnings_event_signals(
                                earn_pit.to_dict("records"), prices_pit, as_of=as_of_norm
                            )
                        )
            except Exception:
                logger.debug("earnings-event computation failed for %s", ticker, exc_info=True)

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

    as_of = _score_as_of
    artifact: dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "source": "equities_v7",
        "model_version": Path(model_dir).name,
        "scores": scores,
    }
    # Emit uncertainty only for tickers that actually scored (a name can pass
    # the thin-history gate yet fail feature extraction / predict). Absent the
    # whole map, the reader's behaviour is byte-identical to a scores-only run.
    scored_uncertainty = {t: w for t, w in uncertainty.items() if t in scores}
    if scored_uncertainty:
        artifact["uncertainty"] = scored_uncertainty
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
