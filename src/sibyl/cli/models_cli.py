"""Model registry sub-app command implementations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.table import Table

if TYPE_CHECKING:
    from sibyl.autopilot.live_confirmation import LiveConfirmation

console = Console()
logger = logging.getLogger(__name__)


def _consult_live_verdict(
    domain: str, model_id: str | None, shadow: object | None
) -> LiveConfirmation | None:
    """Best-effort Layer-1 live verdict for the domain's shadow challenger.

    Restricted to domains the live gate actually MEASURES
    (:data:`~sibyl.autopilot.live_confirmation.LIVE_GATE_DOMAINS` — equities, crypto,
    weather and the binary-ledger domains mlb/nfl/nhl/economics). For any other domain there
    is no live verdict to override, so we return ``None`` and the existing soak-gate +
    ``--force`` governs unchanged: this is the OPERATOR sign-off path, so a human is
    the gate there (the automatic canary, by contrast, HOLDS such a domain under
    ``mandatory``). Fail-soft: any error (no DB, JSON backend) → ``None`` (no
    override enforced, behaviour byte-identical to pre-PR-D).
    """
    from sibyl.autopilot.live_confirmation import LIVE_GATE_DOMAINS

    if (domain or "").lower() not in LIVE_GATE_DOMAINS:
        return None
    if not model_id or shadow is None:
        return None
    try:
        from sibyl.autopilot.live_confirmation import live_confirmation
        from sibyl.db import get_db

        return live_confirmation(
            get_db(),
            domain=domain,
            challenger_id=model_id,
            challenger_version=int(getattr(shadow, "version", 0) or 0),
        )
    except Exception as exc:  # noqa: BLE001 — best-effort; live gate is advisory here
        logger.debug("live-verdict consult failed (best-effort): %s", exc)
        return None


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
    table.add_column("Live", justify="center")  # ADR-021 live-validation stamp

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
            "[green]✓[/]" if e.live_validated else "",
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


#: The registry tiers a book can be pointed at (``@production`` / ``@paper_active``).
_SERVING_TIERS = frozenset({"production", "paper_active"})


def _warn_weather_not_served(domain: str, model_id: str, to_status: str) -> None:
    """Loudly name what a manual weather promote into an UNSERVED tier does NOT do.

    RSI S2', per tier since RSI S3. The operator's command is an explicit override and
    proceeds as given: the autopilot is what refuses these writes
    (``retrain_loop._weather_serving_interlock``). The weather book serves its pinned
    ``model_dir`` and the registry's paper_active θ (``serving.SERVED_TIERS``), never the
    production row, so a promote into production names a model the book does not trade.
    """
    if (domain or "").lower() != "weather" or to_status not in _SERVING_TIERS:
        return
    # A warning must never stop the operator's command: a capability that cannot be read
    # is treated as NOT served (the interlock's reading), loudly, and the promote goes on.
    try:
        from sibyl.domains.weather import serving

        # The interlock's reading: exactly a frozenset of tier names, holding this tier.
        tiers = serving.SERVED_TIERS
        consequence = str(serving.NOT_SERVED_CONSEQUENCE)
        if isinstance(tiers, frozenset) and to_status in tiers:
            return
    except Exception as exc:  # noqa: BLE001 — every fault is a warning here, never a stop
        consequence = (
            f"serving capability unreadable ({type(exc).__name__}: {exc}): treated as NOT "
            "served, so the weather book is assumed to keep trading its pinned model_dir"
        )
    message = (
        f"WARNING: promoting weather model {model_id} to {to_status}: "
        f"{consequence}. Proceeding because the operator asked."
    )
    logger.warning(message)
    console.print(f"[bold red]{message}[/]")


def model_promote_impl(model_id: str, to_status: str, *, bypass_offline_gate: bool = False) -> None:
    from sibyl.domains.crypto.offline_gate import enforce_offline_gate_or_bypass
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    old_prod = registry.get_production(entry.domain)
    allowed, gate_reason = enforce_offline_gate_or_bypass(
        model_id,
        getattr(entry, "path", ""),
        to_status,
        bypass=bypass_offline_gate,
        actor="cli",
    )
    if not allowed:
        console.print(f"[red]REFUSED[/]: offline gate blocked {model_id}: {gate_reason}")
        raise typer.Exit(1)
    _warn_weather_not_served(entry.domain, model_id, to_status)
    registry.promote(model_id, to_status)

    console.print(f"[green]{model_id}[/] -> [bold]{to_status}[/]")
    if old_prod and old_prod.model_id != model_id and to_status == "production":
        console.print(f"[dim]{old_prod.model_id} -> deprecated[/]")


def model_validate_live_impl(model_id: str, note: str) -> None:
    """Stamp a model live-validated (ADR-021 two-stage gate verdict).

    Thin wrapper over ``ModelRegistry.mark_live_validated`` — the durable record
    that a model passed the backtest-entry + live-settled-confirmation gate and is
    worthy of live capital. ``--note`` carries the evidence provenance (required).
    """
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    try:
        entry = registry.mark_live_validated(model_id, note=note)
    except KeyError:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1) from None
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc

    console.print(
        f"[green]{entry.model_id}[/] live-validated [green]✓[/] "
        f"(at {entry.live_validated_at})\n[dim]{entry.live_validation_note}[/]"
    )


def model_demote_live_impl(model_id: str, reason: str) -> None:
    """Safe-demote a model's live-validation stamp (ADR-021).

    Thin wrapper over ``ModelRegistry.revoke_live_validation`` — clears the stamp
    but APPENDS "revoked <iso>: <reason>" to the note so the audit trail survives.
    ``--reason`` is required.
    """
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    try:
        entry = registry.revoke_live_validation(model_id, reason=reason)
    except KeyError:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1) from None
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc

    console.print(
        f"[yellow]{entry.model_id}[/] live-validation revoked "
        f"(live_validated={entry.live_validated})\n[dim]{entry.live_validation_note}[/]"
    )


def model_auto_promote_impl(domain: str, candidate: str | None, dry_run: bool) -> None:
    """Gate the freshest sports candidate for a domain and promote if it wins.

    Implements the documented ``retrain_sports_weekly.sh`` Phase-2 gate: compare
    a fresh candidate against the current production model and flip it to
    ``production`` iff it clears the accuracy/AUC/Brier thresholds. Fail-closed.
    """
    from sibyl.autopilot.sports_promotion import auto_promote_domain

    decision = auto_promote_domain(domain, candidate_id=candidate, dry_run=dry_run)

    if decision.deltas:
        d = decision.deltas
        console.print(
            f"[dim]Δacc {d.get('accuracy', 0):+.4f}  "
            f"ΔAUC {d.get('auc', 0):+.4f}  "
            f"ΔBrier {d.get('brier', 0):+.4f}[/]"
        )
    if decision.new_features:
        shown = ", ".join(decision.new_features[:8])
        n_extra = len(decision.new_features) - 8
        more = f" (+{n_extra} more)" if n_extra > 0 else ""
        console.print(f"[dim]new features vs prod: {shown}{more}[/]")

    if decision.promote and dry_run:
        console.print(f"[yellow]would promote[/] [cyan]{domain}[/]: {decision.reason}")
    elif decision.promote:
        console.print(f"[green]promoted[/] [cyan]{domain}[/] → production: {decision.reason}")
    else:
        console.print(f"[dim]held[/] [cyan]{domain}[/]: {decision.reason}")


def model_promote_from_shadow_impl(
    domain: str,
    *,
    model_id: str | None = None,
    force: bool = False,
    promote_registry: bool = False,
    dry_run: bool = False,
    justification: str | None = None,
) -> None:
    """Operator shadow→live sign-off for a domain (ADR-004 §7 / ADR-005).

    Records a ``PROMOTION_APPROVAL`` chat-action that the paper-soak board
    reads as ``approval='approved'`` — the missing exit that left every
    domain stuck at WAITING even after passing the measurable gates.

    Safety: refuses unless the domain's soak verdict is READY or
    READY_FOR_APPROVAL, so the operator can't approve a domain still behind
    on the clock / settlement-count / reconciliation gates. ``--force``
    overrides (logged in the approval payload).

    ADR-021 PR-D — informed sign-off + override audit: for domains the live gate
    MEASURES (equities today), this consults the Layer-1 live-settled verdict
    (:func:`~sibyl.autopilot.live_confirmation.live_confirmation`). If that verdict
    is non-passing (the gate said BLOCK or INSUFFICIENT) and the operator promotes
    anyway, a ``--justification`` is REQUIRED — without one the promotion is refused —
    and an immutable row is written to ``operator_override_audit`` (migration 045)
    so a challenger can never be silently shopped past a failing measurement. The
    live verdict is fail-soft: no DB / deferred domain → no override enforced
    (behaviour byte-identical to pre-PR-D).

    ``--promote-registry`` additionally flips the domain's shadow_production
    model to ``production`` in the registry; off by default because the
    approval (live routing) and the registry lifecycle status are distinct
    concerns and clobbering a frozen production model (e.g. equities v7)
    should be deliberate.
    """
    from sibyl.models.registry import ModelRegistry
    from sibyl.monitoring.paper_soak import PaperSoakProgress

    registry = ModelRegistry()

    # Resolve the shadow candidate (informational — the approval is
    # domain-level; a domain can be live-routed without a distinct shadow).
    shadow = registry.get_shadow_production(domain)
    resolved_model_id = model_id or (shadow.model_id if shadow else None)

    # Compute the soak verdict to gate the approval.
    try:
        report = PaperSoakProgress().report_one(domain)
    except Exception as exc:  # noqa: BLE001 — surface, don't crash
        console.print(f"[red]Could not compute soak report for '{domain}': {exc}[/]")
        raise typer.Exit(1) from exc

    verdict = report.gate_verdict
    console.print(
        f"[bold]{domain}[/] soak verdict: [bold]{verdict}[/] "
        f"(clock {report.days_elapsed}/{report.days_target}, "
        f"events {report.settlement_events}/{report.events_target}, "
        f"reconciliation {report.reconciliation_status})"
    )
    if report.blockers:
        for b in report.blockers:
            console.print(f"  [yellow]· {b}[/]")

    # ADR-021 PR-D — consult the Layer-1 live-settled verdict so the sign-off is
    # informed, not ceremonial. Measurable only for live-gate domains (equities);
    # None for deferred domains / no DB (no override enforced).
    live_lc = _consult_live_verdict(domain, resolved_model_id, shadow)
    override_against_live = live_lc is not None and not live_lc.passed
    if live_lc is not None:
        live_style = "green" if live_lc.passed else "yellow"
        console.print(
            f"[bold]{domain}[/] live verdict: [{live_style}]{live_lc.verdict}[/] "
            f"(n_matched={live_lc.n_matched}, passed={live_lc.passed}) — {live_lc.reason}"
        )

    if verdict == "LIVE":
        console.print(f"[green]{domain} is already live-routed; nothing to do.[/]")
        return

    approvable = verdict in ("READY", "READY_FOR_APPROVAL")
    if not approvable and not force:
        console.print(
            f"[red]Refusing: {domain} verdict is {verdict}, not READY/READY_FOR_APPROVAL. "
            f"Pass --force to override (the override is recorded in the audit trail).[/]"
        )
        raise typer.Exit(1)

    if dry_run:
        override_note = ""
        if override_against_live:
            assert live_lc is not None
            has_just = bool((justification or "").strip())
            override_note = f", OVERRIDE live verdict {live_lc.verdict} " + (
                "(justification provided)"
                if has_just
                else "(WOULD REFUSE: --justification required)"
            )
        console.print(
            f"[dim]dry-run: would record PROMOTION_APPROVAL for {domain} "
            f"(model_id={resolved_model_id}, forced={force and not approvable})"
            + (", promote-registry shadow→production" if promote_registry else "")
            + override_note
            + "[/]"
        )
        return

    # Record the operator sign-off — the PROMOTION_APPROVAL chat-action.
    from sibyl.chat_ops.actions import ChatActions

    payload_extra = {
        "verdict_at_approval": verdict,
        "days_elapsed": report.days_elapsed,
        "settlement_events": report.settlement_events,
        "reconciliation_status": report.reconciliation_status,
        "forced": bool(force and not approvable),
    }

    # ADR-021 PR-D — promoting against a non-passing measurable live verdict is an
    # override: it REQUIRES a justification and is recorded immutably (fail-closed —
    # if the audit row can't be written, the promotion is refused).
    if override_against_live:
        assert live_lc is not None
        just = (justification or "").strip()
        if not just:
            console.print(
                f"[red]Refusing: promoting {domain} against a non-passing live verdict "
                f"({live_lc.verdict}) requires --justification. The override is recorded "
                f"immutably in operator_override_audit.[/]"
            )
            raise typer.Exit(1)
        try:
            from sibyl.autopilot.promotion_candidates import record_operator_override
            from sibyl.db import get_db

            override_id = record_operator_override(
                get_db(),
                model_id=resolved_model_id or (shadow.model_id if shadow else ""),
                model_version=int(getattr(shadow, "version", 0) or 0),
                domain=domain,
                live_verdict=live_lc.verdict,
                live_reason=live_lc.reason,
                justification=just,
            )
        except Exception as exc:  # noqa: BLE001 — the audit is mandatory; fail closed
            console.print(
                f"[red]Failed to record operator-override audit; refusing to promote: {exc}[/]"
            )
            raise typer.Exit(1) from exc
        console.print(
            f"[yellow]⚠ override recorded[/] (operator_override_audit #{override_id}): {just}"
        )
        payload_extra["live_verdict_at_approval"] = live_lc.verdict
        payload_extra["override_against_live_verdict"] = True
        payload_extra["override_audit_id"] = override_id
    elif live_lc is not None:
        payload_extra["live_verdict_at_approval"] = live_lc.verdict

    try:
        action_id = ChatActions().record_promotion_approval(
            domain,
            model_id=resolved_model_id,
            payload_extra=payload_extra,
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Failed to record promotion approval: {exc}[/]")
        raise typer.Exit(1) from exc

    console.print(
        f"[green]✓ approved {domain} for promotion[/] "
        f"(chat_action #{action_id}, model_id={resolved_model_id or '—'})"
    )

    if promote_registry:
        if shadow is None:
            console.print(
                f"[yellow]--promote-registry skipped: no shadow_production model for {domain}.[/]"
            )
        else:
            old_prod = registry.get_production(domain)
            _warn_weather_not_served(domain, shadow.model_id, "production")
            registry.promote(shadow.model_id, "production")
            console.print(f"[green]{shadow.model_id}[/] -> [bold]production[/]")
            if old_prod and old_prod.model_id != shadow.model_id:
                console.print(f"[dim]{old_prod.model_id} -> deprecated[/]")

    console.print(
        "[dim]paper-soak will now read approval=approved for this domain. "
        "Live order routing remains gated until a live-routing signal is wired.[/]"
    )


def model_tag_impl(model_id: str, tags: list[str], *, remove: bool = False) -> None:
    """Add or remove free-form tags on a model entry.

    ``dl_expert`` is load-bearing (ADR-005 §5 gate). Re-registers via the
    backend, so it persists to PostgreSQL or JSON per SIBYL_REGISTRY_BACKEND
    (ADR-011 Phase 1). Idempotent — adding an existing tag is a no-op.
    """
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    current = set(entry.tags or [])
    updated = (current - set(tags)) if remove else (current | set(tags))
    entry.tags = sorted(updated)
    registry.register(entry)

    action = "removed" if remove else "added"
    console.print(
        f"[green]{model_id}[/] tags {action} {tags} -> now {entry.tags} "
        f"(via {registry._backend} backend)",
    )


def model_scan_impl(models_dir: str) -> None:
    from sibyl.models.registry import ModelRegistry

    console.print(f"[bold green]Scanning[/] {models_dir}/")
    registry = ModelRegistry.scan_models_dir(models_dir)
    entries = registry.list_all()

    console.print(f"  Found [cyan]{len(entries)}[/] models")
    for e in entries:
        console.print(f"    {e.model_id} ({e.domain}) -- {e.status}")
    console.print(f"\n[green]Registry saved to {registry._path}[/]")


def model_export_json_impl(output: str | None = None) -> None:
    """Regenerate models/registry.json from the registry backend (ADR-011).

    Backend-aware via ``list_all()``: under ``pg`` it materializes the
    gitignored convenience file from PostgreSQL (the source of truth) for the
    direct-file readers (audit/digest/dashboard); under ``json`` it rewrites
    the same file idempotently. Never commits.
    """
    import json
    from dataclasses import asdict
    from pathlib import Path

    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()  # honors SIBYL_REGISTRY_BACKEND
    out = {
        e.model_id: {k: v for k, v in asdict(e).items() if k != "model_id"}
        for e in registry.list_all()
    }
    path = Path(output) if output else Path("models/registry.json")
    path.write_text(json.dumps(out, indent=2, sort_keys=True))
    console.print(f"[green]Exported[/] {len(out)} models -> {path} (via {registry._backend})")


def model_feature_count_impl(
    model_id: str,
    *,
    diff_against: str | None = None,
    output_json: bool = False,
    top: int | None = None,
) -> None:
    """Answer 'how many features does this model use, and which ones?'.

    Closes audit finding F1: operator can't quickly compare features
    between two model versions (e.g. equities v7 → v8c) without diffing
    two metadata.json by hand. With ``--diff``, prints added/removed
    columns so the answer is one command, not three.
    """
    import json as _json

    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    features = list(entry.features or [])

    if diff_against is not None:
        other = registry.get(diff_against)
        if other is None:
            console.print(f"[red]Model '{diff_against}' not found.[/]")
            raise typer.Exit(1)

        a, b = set(features), set(other.features or [])
        added = sorted(b - a)  # features in `diff_against` not in `model_id`
        removed = sorted(a - b)  # features in `model_id` not in `diff_against`
        common = sorted(a & b)

        if output_json:
            payload = {
                "base": {
                    "model_id": entry.model_id,
                    "n_features": entry.n_features,
                    "features": features,
                },
                "diff_against": {
                    "model_id": other.model_id,
                    "n_features": other.n_features,
                    "features": other.features or [],
                },
                "added": added,
                "removed": removed,
                "common_count": len(common),
            }
            print(_json.dumps(payload, indent=2))
            return

        # Human-readable table
        console.print(
            f"\n[bold]{entry.model_id}[/] ([cyan]{entry.n_features}[/] features) "
            f"→ [bold]{other.model_id}[/] ([cyan]{other.n_features}[/] features)"
        )
        table = Table(show_header=True)
        table.add_column("change", style="bold")
        table.add_column("count", justify="right")
        table.add_column("sample (first 10)")
        table.add_row(
            "[green]added[/]",
            str(len(added)),
            ", ".join(added[:10]) + (" ..." if len(added) > 10 else ""),
        )
        table.add_row(
            "[red]removed[/]",
            str(len(removed)),
            ", ".join(removed[:10]) + (" ..." if len(removed) > 10 else ""),
        )
        table.add_row("[dim]common[/]", str(len(common)), "")
        console.print(table)
        return

    # Single-model view
    if output_json:
        payload = {
            "model_id": entry.model_id,
            "domain": entry.domain,
            "version": entry.version,
            "status": entry.status,
            "n_features": entry.n_features,
            "n_features_original": entry.n_features_original,
            "features": features,
        }
        print(_json.dumps(payload, indent=2))
        return

    console.print(f"\n[bold]{entry.model_id}[/] ({entry.domain} v{entry.version}, {entry.status})")
    console.print(f"  Features: [cyan]{entry.n_features}[/]", end="")
    if entry.n_features_original and entry.n_features_original != entry.n_features:
        console.print(f" (pruned from {entry.n_features_original})")
    else:
        console.print()

    if not features:
        console.print("  [dim](feature names not recorded in registry)[/]")
        return

    if top is None or top >= len(features):
        shown = features
        suffix = ""
    else:
        shown = features[:top]
        suffix = f" [dim](of {len(features)}; use --top 0 for all)[/]"

    console.print(f"\n[bold]Feature names[/]{suffix}")
    for name in shown:
        console.print(f"  {name}")
