"""Model registry sub-app command implementations."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def model_list_impl(domain: str | None, status: str | None) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entries = registry.list_all(domain=domain, status=status)

    if not entries:
        console.print("[yellow]No models registered.[/] Run [cyan]sibyl model scan[/] first.")
        return

    table = Table(title="Registered Models")
    table.add_column("Model", style="cyan")
    table.add_column("Domain")
    table.add_column("Features", justify="right")
    table.add_column("Accuracy", justify="right")
    table.add_column("AUC", justify="right")
    table.add_column("Brier", justify="right")
    table.add_column("Status", style="bold")

    for e in entries:
        acc = e.metrics.get("accuracy") or e.metrics.get("win_accuracy")
        auc = e.metrics.get("auc") or e.metrics.get("win_auc")
        brier = e.metrics.get("brier") or e.metrics.get("win_brier")

        status_style = {
            "production": "[green]production[/]",
            "staging": "[yellow]staging[/]",
            "deprecated": "[dim]deprecated[/]",
            "experimental": "[blue]experimental[/]",
        }.get(e.status, e.status)

        table.add_row(
            e.model_id,
            e.domain,
            str(e.n_features),
            f"{acc:.4f}" if acc else "-",
            f"{auc:.4f}" if auc else "-",
            f"{brier:.4f}" if brier else "-",
            status_style,
        )
    console.print(table)


def model_show_impl(model_id: str) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    console.print(f"\n[bold]{entry.model_id}[/] ({entry.domain} v{entry.version})")
    console.print(f"  Status:  {entry.status}")
    console.print(f"  Path:    {entry.path}")
    console.print(f"  Trained: {entry.trained_at}")
    if entry.description:
        console.print(f"  Notes:   {entry.description}")
    if entry.parent_version:
        console.print(f"  Parent:  {entry.parent_version}")

    console.print("\n[bold]Training[/]")
    console.print(f"  Features:   {entry.n_features}", end="")
    if entry.n_features_original:
        console.print(f" (pruned from {entry.n_features_original})")
    else:
        console.print()
    if entry.assets:
        console.print(f"  Assets:     {', '.join(entry.assets)}")
    if entry.val_year:
        console.print(f"  Val year:   {entry.val_year}")
    if entry.n_train:
        console.print(f"  N train:    {entry.n_train:,}")
    if entry.n_val:
        console.print(f"  N val:      {entry.n_val:,}")
    console.print(f"  Model size: {entry.model_size_bytes:,} bytes")

    if entry.metrics:
        console.print("\n[bold]Metrics[/]")
        metrics_table = Table(show_header=False, box=None, padding=(0, 2))
        metrics_table.add_column("Metric", style="cyan")
        metrics_table.add_column("Value", justify="right")
        for k, v in entry.metrics.items():
            metrics_table.add_row(k, f"{v:.4f}" if isinstance(v, float) else str(v))
        console.print(metrics_table)

    if entry.hyperparams:
        console.print("\n[bold]Hyperparameters[/]")
        hp_table = Table(show_header=False, box=None, padding=(0, 2))
        hp_table.add_column("Param", style="cyan")
        hp_table.add_column("Value", justify="right")
        for k, v in entry.hyperparams.items():
            hp_table.add_row(k, str(v))
        console.print(hp_table)

    if entry.platt:
        console.print("\n[bold]Platt Calibration[/]")
        console.print(f"  coef:      {entry.platt['coef']:.6f}")
        console.print(f"  intercept: {entry.platt['intercept']:.6f}")

    if entry.feature_importance:
        console.print("\n[bold]Feature Importance[/] (top 10)")
        imp_sorted = sorted(entry.feature_importance.items(), key=lambda x: x[1], reverse=True)
        imp_table = Table(show_header=False, box=None, padding=(0, 2))
        imp_table.add_column("Feature", style="cyan")
        imp_table.add_column("Importance", justify="right")
        for name, imp in imp_sorted[:10]:
            imp_table.add_row(name, f"{imp:.4f}")
        console.print(imp_table)


def model_compare_impl(model_ids: list[str]) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    comparison = registry.compare(*model_ids)

    if not comparison:
        console.print("[red]No matching models found.[/]")
        raise typer.Exit(1)

    all_keys: list[str] = []
    for row in comparison.values():
        for k in row:
            if k not in all_keys:
                all_keys.append(k)

    table = Table(title="Model Comparison")
    table.add_column("Metric", style="cyan")
    for mid in comparison:
        table.add_column(mid, justify="right")

    show_delta = len(comparison) == 2
    if show_delta:
        table.add_column("delta", justify="right")

    model_ids_list = list(comparison.keys())
    lower_is_better = {
        "brier",
        "log_loss",
        "spread_mae",
        "spread_rmse",
        "total_mae",
        "total_rmse",
        "win_brier",
    }

    for key in all_keys:
        row_values = []
        raw_values: list[float | None] = []
        for mid in model_ids_list:
            val = comparison[mid].get(key)
            if isinstance(val, float):
                row_values.append(f"{val:.4f}")
                raw_values.append(val)
            elif val is not None:
                row_values.append(str(val))
                raw_values.append(None)
            else:
                row_values.append("-")
                raw_values.append(None)

        if show_delta and len(raw_values) == 2 and all(isinstance(v, float) for v in raw_values):
            v1, v0 = raw_values[1], raw_values[0]
            assert isinstance(v1, float) and isinstance(v0, float)
            delta = v1 - v0
            is_improvement = (delta < 0) if key in lower_is_better else (delta > 0)
            color = "green" if is_improvement else "red"
            row_values.append(f"[{color}]{delta:+.4f}[/]")
        elif show_delta:
            row_values.append("")

        table.add_row(key, *row_values)

    console.print(table)


def model_promote_impl(model_id: str, to_status: str) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    old_prod = registry.get_production(entry.domain)
    registry.promote(model_id, to_status)

    console.print(f"[green]{model_id}[/] -> [bold]{to_status}[/]")
    if old_prod and old_prod.model_id != model_id and to_status == "production":
        console.print(f"[dim]{old_prod.model_id} -> deprecated[/]")


def model_scan_impl(models_dir: str) -> None:
    from sibyl.models.registry import ModelRegistry

    console.print(f"[bold green]Scanning[/] {models_dir}/")
    registry = ModelRegistry.scan_models_dir(models_dir)
    entries = registry.list_all()

    console.print(f"  Found [cyan]{len(entries)}[/] models")
    for e in entries:
        console.print(f"    {e.model_id} ({e.domain}) -- {e.status}")
    console.print(f"\n[green]Registry saved to {registry._path}[/]")
