"""Prometheus `/metrics` exposition for the Sibyl ops dashboard (T2.1).

Scraped by a local Prometheus instance (`deploy/docker-compose.observability.yml`),
visualized in Grafana. All metrics are computed on-demand from existing data
sources — no persistent collectors, no background threads.

Defensive by design: if any data source raises, the corresponding metric
samples are simply omitted from the response. A scrape that partially fails
still returns 200 with the healthy gauges populated, so Prometheus never
flatlines the whole dashboard just because (e.g.) the reconciliation directory
is missing on a fresh dev box.

The `/metrics` endpoint is exempt from the dashboard's Bearer auth
middleware — Prometheus scrapes over localhost (127.0.0.1:8271) with no
token. External exposure must continue to go through the Cloudflare Tunnel
path, which does not include `/metrics` in its public ACL.

Phase A expansion (2026-04): grew the registry from 8 metric families to
~25 to feed the new Grafana dashboards (live / risk / domain / infra). All
new collectors follow the same defensive contract — file-not-found,
parse-error, or unexpected schema simply omits the corresponding series.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-domain paper-state filename → domain key. Mirrors ops_dashboard.py's
# _PAPER_STATE_REGISTRY but kept local to avoid an import cycle.
# ---------------------------------------------------------------------------

_PAPER_STATE_FILES: dict[str, str] = {
    "economics": "paper_economics_state.json",
    "crypto": "paper_crypto_state.json",
    "nfl": "paper_nfl_state.json",
    "nhl": "paper_nhl_state.json",
    "mlb": "paper_mlb_state.json",
    "equities": "paper_equities_state.json",
    "weather": "paper_weather_fx_state.json",
    "vrp": "paper_vrp_state.json",
}


# Histogram buckets for fill latency (seconds). Matches plan spec.
_FILL_LATENCY_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0)


def _build_registry() -> tuple[CollectorRegistry, dict[str, Any]]:
    """Create a fresh CollectorRegistry + all Sibyl metric families.

    A new registry per scrape keeps the endpoint stateless: we never
    accumulate stale label series when a strategy is retired, and we
    never race against another thread updating the same gauge.

    Returns a dict of metric handles keyed by short name. Mixed types —
    Gauge / Counter / Histogram — are differentiated by call site.
    """
    registry = CollectorRegistry()
    metrics: dict[str, Any] = {
        # -- Existing 8 families (preserve names + signatures) ---------------
        "strategy_realized_pnl_cents": Gauge(
            "sibyl_strategy_realized_pnl_cents",
            "Trailing 30d realized P&L per strategy, in cents.",
            labelnames=("strategy",),
            registry=registry,
        ),
        "strategy_filled_total": Gauge(
            "sibyl_strategy_filled_total",
            "Cumulative filled recommendations per strategy (snapshot).",
            labelnames=("strategy",),
            registry=registry,
        ),
        "strategy_pending": Gauge(
            "sibyl_strategy_pending",
            "Pending recommendations per strategy.",
            labelnames=("strategy",),
            registry=registry,
        ),
        "kill_switch_halted": Gauge(
            "sibyl_kill_switch_halted",
            "1 if the strategy kill switch is tripped, 0 otherwise.",
            labelnames=("strategy",),
            registry=registry,
        ),
        "llm_budget_used_usd": Gauge(
            "sibyl_llm_budget_used_usd",
            "USD spent on LLM API calls in the current accounting period.",
            registry=registry,
        ),
        "heartbeat_age_seconds": Gauge(
            "sibyl_heartbeat_age_seconds",
            "Seconds since the named domain heartbeat was last written.",
            labelnames=("domain",),
            registry=registry,
        ),
        "open_positions": Gauge(
            "sibyl_open_positions",
            "Total open positions across all active paper states.",
            registry=registry,
        ),
        "reconciliation_drift_cents": Gauge(
            "sibyl_reconciliation_drift_cents",
            "Latest reconciliation balance drift (|exchange - internal|) in cents.",
            registry=registry,
        ),
        # -- PnL family -------------------------------------------------------
        "realized_pnl_usd_total": Counter(
            "sibyl_realized_pnl_usd_total",
            "Cumulative realized P&L per strategy in USD (signed).",
            labelnames=("strategy",),
            registry=registry,
        ),
        "drawdown_pct": Gauge(
            "sibyl_drawdown_pct",
            "Current drawdown as a fraction of peak equity (0..1) per strategy.",
            labelnames=("strategy",),
            registry=registry,
        ),
        "drawdown_usd": Gauge(
            "sibyl_drawdown_usd",
            "Current drawdown in USD (peak_equity - current_equity) per strategy.",
            labelnames=("strategy",),
            registry=registry,
        ),
        # -- Position + exposure ---------------------------------------------
        "open_positions_count": Gauge(
            "sibyl_open_positions_count",
            "Open position count per domain (positions dict size).",
            labelnames=("domain",),
            registry=registry,
        ),
        "gross_exposure_usd": Gauge(
            "sibyl_gross_exposure_usd",
            "Sum of |position notional| per domain in USD.",
            labelnames=("domain",),
            registry=registry,
        ),
        # -- Execution quality ------------------------------------------------
        "fill_latency_seconds": Histogram(
            "sibyl_fill_latency_seconds",
            "Order-to-fill latency in seconds (observed from trades.jsonl deltas).",
            buckets=_FILL_LATENCY_BUCKETS,
            registry=registry,
        ),
        # -- Model health -----------------------------------------------------
        # ECE (Expected Calibration Error) — read from each model's
        # calibration_audit.json. Lower is better; >0.10 = drift,
        # >0.25 = significant miscalibration.
        "model_calibration_ece": Gauge(
            "sibyl_model_calibration_ece",
            "Expected Calibration Error per model (lower=better; >0.10 drift, >0.25 severe).",
            labelnames=("model",),
            registry=registry,
        ),
        # Brier score from the same calibration_audit.json files. Brier is
        # mean squared error of probabilistic forecasts (0=perfect,
        # 0.25=max-entropy reference for binary). Wired 2026-05-02 (Phase J)
        # to feed the sibyl-risk dashboard's "Brier score (30d rolling)" panel.
        "model_brier": Gauge(
            "sibyl_model_brier",
            "Brier score per model (lower=better; 0.25 = max-entropy reference).",
            labelnames=("model",),
            registry=registry,
        ),
        # Sortino ratio per strategy, computed from paper_*_state.json
        # pnl_history. Same calculation as DashboardDataReader._compute_metrics.
        # Audit 2026-05-02 H6: Sortino is None (not float('inf')) when downside
        # is empty, so we skip the emission for those strategies.
        "strategy_sortino": Gauge(
            "sibyl_strategy_sortino",
            "Sortino ratio per strategy (downside-deviation-only Sharpe).",
            labelnames=("strategy",),
            registry=registry,
        ),
        # Median fill slippage in basis points per strategy. Reads from
        # data/<domain>/trades.jsonl entries that carry both `model_price`
        # and `fill_price`. No emission when no fills observed.
        "strategy_slippage_bps": Gauge(
            "sibyl_strategy_slippage_bps",
            "Median realized fill slippage per strategy in basis points.",
            labelnames=("strategy",),
            registry=registry,
        ),
        # -- Regime -----------------------------------------------------------
        # data/regime/state.json is a single global flat dict with per-axis
        # regime ints. Labels by dimension (vol_regime, hmm_regime, ...) so
        # each axis is a distinct series. Encoding is dimension-specific —
        # see _REGIME_DIMENSIONS for the int domain per dimension.
        "regime_state": Gauge(
            "sibyl_regime_state",
            "Regime state int by dimension (vol_regime, hmm_regime, correlation_regime, ...).",
            labelnames=("dimension",),
            registry=registry,
        ),
        # -- NAV --------------------------------------------------------------
        "account_nav_usd": Gauge(
            "sibyl_account_nav_usd",
            "Account NAV USD per domain (equity_cents, else initial+realized+unrealized).",
            labelnames=("domain",),
            registry=registry,
        ),
        # -- Ops --------------------------------------------------------------
        "timer_last_run_status": Gauge(
            "sibyl_timer_last_run_status",
            "Last-run exit status per systemd unit (0=ok, 1=failed).",
            labelnames=("unit",),
            registry=registry,
        ),
        "recommendation_queue_depth": Gauge(
            "sibyl_recommendation_queue_depth",
            "Pending recommendation count per strategy (from data/recommendations/pending.jsonl).",
            labelnames=("strategy",),
            registry=registry,
        ),
        "audit_trail_event_total": Counter(
            "sibyl_audit_trail_event_total",
            "Audit-trail event count by event_type (rolling window).",
            labelnames=("event_type",),
            registry=registry,
        ),
    }
    return registry, metrics


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_load_json(path: Path) -> Any | None:
    """Best-effort JSON load: return None on missing/parse-error, never raise."""
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("metrics: json load failed (%s): %s", path, exc)
        return None


def _read_paper_state(project_root: Path, domain: str) -> dict[str, Any] | None:
    filename = _PAPER_STATE_FILES.get(domain)
    if filename is None:
        return None
    raw = _safe_load_json(project_root / "data" / filename)
    return raw if isinstance(raw, dict) else None


def _drawdown_from_pnl_history(history: list[dict[str, Any]]) -> tuple[float, float]:
    """Return (drawdown_pct, drawdown_usd) from a pnl_history snapshot list.

    pnl_history rows are ``{"ts": ..., "equity_cents": int}``. Drawdown is
    computed against the running max equity. Empty / single-point history
    returns (0, 0).
    """
    peak = 0
    current = 0
    for row in history:
        try:
            eq = int(row.get("equity_cents") or 0)
        except (TypeError, ValueError):
            continue
        if eq > peak:
            peak = eq
        current = eq
    if peak <= 0:
        return 0.0, 0.0
    drawdown_cents = peak - current
    if drawdown_cents <= 0:
        return 0.0, 0.0
    return drawdown_cents / peak, drawdown_cents / 100.0


# ---------------------------------------------------------------------------
# Collectors — each wrapped in a permissive try/except so a single broken
# data source never breaks the full scrape.
# ---------------------------------------------------------------------------


def _collect_strategy_metrics(metrics: dict[str, Any]) -> None:
    """Per-strategy realized PnL, pending/filled counts, kill-switch flag."""
    try:
        from sibyl.monitoring.recommendations import RecommendationQueue
        from sibyl.monitoring.strategy_attribution import compute_attribution
        from sibyl.monitoring.strategy_kill_switch import is_halted

        rollups = compute_attribution(queue=RecommendationQueue())
    except Exception as exc:
        logger.warning("metrics: strategy attribution failed: %s", exc)
        return

    for strategy, rollup in rollups.items():
        try:
            metrics["strategy_realized_pnl_cents"].labels(strategy=strategy).set(
                rollup.realized_30d_cents
            )
            metrics["strategy_filled_total"].labels(strategy=strategy).set(rollup.n_filled)
            metrics["strategy_pending"].labels(strategy=strategy).set(rollup.n_pending)
            metrics["kill_switch_halted"].labels(strategy=strategy).set(
                1 if is_halted(strategy) else 0
            )
            # New: realized PnL counter in USD. Counter accepts only positive
            # increments, so we only emit the absolute USD when the strategy
            # is in the green; signed presentation lives on the gauge above
            # (kept for backward compatibility with sibyl-overview.json).
            usd = rollup.realized_30d_cents / 100.0
            if usd > 0:
                metrics["realized_pnl_usd_total"].labels(strategy=strategy).inc(usd)
        except Exception as exc:
            logger.warning("metrics: failed to set gauge for strategy=%s: %s", strategy, exc)


def _collect_llm_budget(metrics: dict[str, Any], project_root: Path) -> None:
    """LLM spend — read from data/llm_budget.json if the budget tracker writes it."""
    candidates = [
        project_root / "data" / "llm_budget.json",
        project_root / "data" / "llm" / "budget.json",
    ]
    for path in candidates:
        raw = _safe_load_json(path)
        if not isinstance(raw, dict):
            continue
        used = raw.get("used_usd")
        if used is None:
            used = raw.get("total_usd")
        if used is None:
            continue
        try:
            metrics["llm_budget_used_usd"].set(float(used))
            return
        except (TypeError, ValueError) as exc:
            logger.warning("metrics: llm budget value invalid: %s", exc)
            return


def _collect_heartbeat_ages(metrics: dict[str, Any], project_root: Path) -> None:
    """Heartbeat age in seconds per monitored domain."""
    pulse_path = Path("/tmp/sibyl-heartbeat")
    try:
        if pulse_path.is_file():
            age = time.time() - pulse_path.stat().st_mtime
            metrics["heartbeat_age_seconds"].labels(domain="live_trader").set(age)
    except OSError as exc:
        logger.warning("metrics: heartbeat pulse stat failed: %s", exc)

    now = time.time()
    for domain, filename in _PAPER_STATE_FILES.items():
        try:
            path = project_root / "data" / filename
            if not path.is_file():
                continue
            metrics["heartbeat_age_seconds"].labels(domain=domain).set(now - path.stat().st_mtime)
        except OSError as exc:
            logger.warning("metrics: heartbeat stat failed for domain=%s: %s", domain, exc)


def _collect_open_positions(metrics: dict[str, Any], reader: Any) -> None:
    """Total open positions across all non-deprecated paper states (legacy gauge)."""
    try:
        states = reader.read_paper_states()
    except Exception as exc:
        logger.warning("metrics: paper states read failed: %s", exc)
        return

    total = 0
    for state in states:
        try:
            if "open_positions" in state:
                total += int(state.get("open_positions") or 0)
            else:
                positions = state.get("positions") or {}
                if isinstance(positions, dict):
                    total += sum(
                        1 for p in positions.values() if isinstance(p, dict) and p.get("quantity")
                    )
        except (TypeError, ValueError) as exc:
            logger.warning("metrics: open_positions accumulate failed: %s", exc)
    metrics["open_positions"].set(total)


def _collect_reconciliation_drift(metrics: dict[str, Any], project_root: Path) -> None:
    """Latest reconciliation balance drift in cents."""
    try:
        recon_dir = project_root / "data" / "reconciliation"
        if not recon_dir.is_dir():
            return
        files = sorted(recon_dir.glob("*.json"))
        if not files:
            return
        latest = files[-1]
        raw = json.loads(latest.read_text())
        drift = raw.get("balance_diff_cents", 0)
        metrics["reconciliation_drift_cents"].set(abs(int(drift)))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("metrics: reconciliation drift read failed: %s", exc)


# ---- New collectors (Phase A expansion) -----------------------------------


def _collect_pnl_family(metrics: dict[str, Any], project_root: Path) -> None:
    """Realized PnL counter (per strategy) + drawdown gauges (per domain).

    Reads ``data/paper_<domain>_state.json``. ``total_pnl_cents`` is
    historical naming; current schema exposes ``realized_pnl_cents`` —
    we accept either. Drawdown is computed from the ``pnl_history`` array.
    """
    for domain in _PAPER_STATE_FILES:
        state = _read_paper_state(project_root, domain)
        if state is None:
            continue

        # Realized PnL counter — keyed by domain (treated as the strategy
        # name for paper-trading rollups). Only emit a positive increment;
        # Counter rejects negative deltas.
        try:
            cents = state.get("total_pnl_cents")
            if cents is None:
                cents = state.get("realized_pnl_cents")
            if cents is not None:
                usd = float(cents) / 100.0
                if usd > 0:
                    metrics["realized_pnl_usd_total"].labels(strategy=domain).inc(usd)
        except (TypeError, ValueError) as exc:
            logger.debug("metrics: realized_pnl skip for %s: %s", domain, exc)

        # Drawdown — computed from pnl_history.
        history = state.get("pnl_history")
        if isinstance(history, list):
            try:
                pct, usd_dd = _drawdown_from_pnl_history(history)
                metrics["drawdown_pct"].labels(strategy=domain).set(pct)
                metrics["drawdown_usd"].labels(strategy=domain).set(usd_dd)
            except Exception as exc:
                logger.debug("metrics: drawdown calc failed for %s: %s", domain, exc)


def _collect_open_positions_per_domain(metrics: dict[str, Any], project_root: Path) -> None:
    """Per-domain open position counts and gross USD exposure.

    Position notional comes from ``quantity * price_cents / 100`` if both
    are present; otherwise we fall back to ``notional_cents`` if exported.
    """
    for domain in _PAPER_STATE_FILES:
        state = _read_paper_state(project_root, domain)
        if state is None:
            continue
        positions = state.get("positions")
        if not isinstance(positions, dict):
            continue

        count = 0
        gross_cents = 0.0
        for pos in positions.values():
            if not isinstance(pos, dict):
                continue
            qty = pos.get("quantity")
            if not qty:
                continue
            count += 1
            # Best-effort notional. Different domains write different schemas;
            # try the common ones.
            notional = pos.get("notional_cents")
            if notional is None:
                price = (
                    pos.get("avg_price_cents")
                    or pos.get("entry_price_cents")
                    or pos.get("price_cents")
                )
                if price is not None:
                    try:
                        notional = abs(float(qty)) * abs(float(price))
                    except (TypeError, ValueError):
                        notional = None
            if notional is not None:
                try:
                    gross_cents += abs(float(notional))
                except (TypeError, ValueError):
                    pass

        try:
            metrics["open_positions_count"].labels(domain=domain).set(count)
            metrics["gross_exposure_usd"].labels(domain=domain).set(gross_cents / 100.0)
        except Exception as exc:
            logger.debug("metrics: per-domain position set failed for %s: %s", domain, exc)


def _collect_fill_latency(metrics: dict[str, Any], project_root: Path) -> None:
    """Fill latency histogram from logs/trading/trades.jsonl.

    Each row carries (at least) a ``submitted_ts`` and ``filled_ts`` in
    ISO-8601. We observe the delta in seconds. Rows missing either field
    are skipped silently. We tail at most the last 500 rows to keep the
    scrape O(constant).
    """
    path = project_root / "logs" / "trading" / "trades.jsonl"
    try:
        if not path.is_file():
            return
        with path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()[-500:]
    except OSError:
        return

    from datetime import datetime

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        submitted = row.get("submitted_ts") or row.get("submit_ts") or row.get("placed_ts")
        filled = row.get("filled_ts") or row.get("fill_ts")
        if not submitted or not filled:
            # Fall back to a numeric latency_seconds field if present.
            ls = row.get("fill_latency_seconds") or row.get("latency_seconds")
            if ls is None:
                continue
            try:
                metrics["fill_latency_seconds"].observe(max(0.0, float(ls)))
            except (TypeError, ValueError):
                pass
            continue
        try:
            t0 = datetime.fromisoformat(str(submitted).replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(str(filled).replace("Z", "+00:00"))
            delta = (t1 - t0).total_seconds()
        except (TypeError, ValueError):
            continue
        if delta < 0:
            continue
        try:
            metrics["fill_latency_seconds"].observe(delta)
        except Exception:
            pass


def _collect_calibration_ece(metrics: dict[str, Any], project_root: Path) -> None:
    """Per-model Expected Calibration Error from each model's audit JSON.

    Reads ``models/<model_id>/calibration_audit.json`` (CalibrationAuditResult
    serialization) and exposes the top-level ``ece`` field as a gauge labeled
    by model_id.
    """
    models_root = project_root / "models"
    try:
        if not models_root.is_dir():
            return
        audit_files = list(models_root.glob("*/calibration_audit.json"))
    except OSError:
        return
    if not audit_files:
        return

    for path in audit_files:
        model_id = path.parent.name
        raw = _safe_load_json(path)
        if not isinstance(raw, dict):
            continue
        ece = raw.get("ece")
        if ece is not None:
            try:
                metrics["model_calibration_ece"].labels(model=str(model_id)).set(float(ece))
            except (TypeError, ValueError):
                pass
        # Brier (mean squared error of probabilistic forecast). Same audit
        # file already carries this — wired 2026-05-02 (Phase J) to feed
        # the Risk dashboard's Brier panel.
        brier = raw.get("brier")
        if brier is not None:
            try:
                metrics["model_brier"].labels(model=str(model_id)).set(float(brier))
            except (TypeError, ValueError):
                pass


def _collect_strategy_sortino(metrics: dict[str, Any], project_root: Path) -> None:
    """Sortino ratio per strategy from paper_*_state.json pnl_history.

    Uses the shared ``return_stats.sortino_ratio`` so the Grafana panel and
    the dashboard P&L card agree (MEDIUM-2): un-annualized, matching the
    card's convention. None (too few obs / no downside) is skipped — we
    never emit Infinity or NaN to Prometheus.
    """
    from sibyl.monitoring.return_stats import returns_from_equity, sortino_ratio

    for domain in _PAPER_STATE_FILES:
        state = _read_paper_state(project_root, domain)
        if state is None:
            continue
        history = state.get("pnl_history")
        if not isinstance(history, list) or len(history) < 3:
            continue
        equities: list[float] = []
        for h in history:
            eq = h.get("equity_cents")
            if isinstance(eq, int | float):
                equities.append(float(eq))
        if len(equities) < 3:
            continue
        sortino = sortino_ratio(returns_from_equity(equities), periods_per_year=1.0, min_obs=2)
        if sortino is None:
            continue
        try:
            metrics["strategy_sortino"].labels(strategy=domain).set(sortino)
        except (TypeError, ValueError):
            continue


def _collect_strategy_slippage(metrics: dict[str, Any], project_root: Path) -> None:
    """Median realized slippage in bps per strategy from data/<domain>/trades.jsonl.

    Slippage = ``(fill_price - model_price) / model_price * 10000``, signed.
    Median over the last 200 fills per strategy. No emission when no fills
    carry both fields.
    """
    import statistics

    data_root = project_root / "data"
    if not data_root.is_dir():
        return
    for domain in _PAPER_STATE_FILES:
        path = data_root / domain / "trades.jsonl"
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        bps: list[float] = []
        lines = text.splitlines()[-200:]
        for raw in lines:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            mp = obj.get("model_price")
            fp = obj.get("fill_price")
            if not isinstance(mp, int | float) or not isinstance(fp, int | float):
                continue
            if mp <= 0:
                continue
            bps.append((fp - mp) / mp * 10_000.0)
        if not bps:
            continue
        try:
            metrics["strategy_slippage_bps"].labels(strategy=domain).set(statistics.median(bps))
        except (TypeError, ValueError):
            continue


# Regime dimensions known to be int-coded in data/regime/state.json. Non-int
# fields (e.g. probability floats, hy_oas_bps) are skipped.
_REGIME_INT_DIMENSIONS = {
    "hmm_regime",
    "vol_regime",
    "hurst_regime",
    "correlation_regime",
    "macro_regime",
    "rv_regime",
    "credit_regime",
    "inflation_regime",
    "crypto_hmm_regime",
}


def _collect_regime_state(metrics: dict[str, Any], project_root: Path) -> None:
    """Multi-axis regime state from ``data/regime/state.json``.

    The producer (scripts/regime_refresh.py) writes a single global flat
    dict where keys are regime *dimensions* (vol_regime, hmm_regime, ...)
    and values are ints, probabilities, or null. We expose one Prometheus
    series per int-valued dimension; nulls and float probabilities are
    skipped.
    """
    raw = _safe_load_json(project_root / "data" / "regime" / "state.json")
    if not isinstance(raw, dict):
        return
    for dim, val in raw.items():
        if dim not in _REGIME_INT_DIMENSIONS or val is None:
            continue
        try:
            encoded = int(val)
        except (TypeError, ValueError):
            continue
        try:
            metrics["regime_state"].labels(dimension=dim).set(encoded)
        except Exception:
            continue


def _collect_account_nav(metrics: dict[str, Any], project_root: Path) -> None:
    """Per-domain account NAV in USD from paper_<domain>_state.json.

    NAV uses the canonical equity figure: the persisted ``equity_cents``
    when present, else ``initial_equity_cents + realized + unrealized``.

    This is ``PnLTracker.total_equity_cents`` (monitoring/pnl_tracker.py),
    whose docstring warns AGAINST the ``cash + unrealized`` form because
    cash decreases on buys while unrealized only captures the *change* in
    position value — so ``cash + unrealized + realized`` understates NAV by
    the cost basis tied up in open positions. The portal card and CLI both
    report the equity figure; Grafana previously used the cash form, so the
    NAV gauge disagreed with every other surface for any book holding open
    positions (audit 2026-05-30 HIGH-1). Aligned here.
    """
    for domain in _PAPER_STATE_FILES:
        state = _read_paper_state(project_root, domain)
        if state is None:
            continue
        try:
            equity = state.get("equity_cents")
            if equity is not None:
                equity_cents = int(equity)
            else:
                initial = int(state.get("initial_equity_cents") or 0)
                unreal = int(state.get("unrealized_pnl_cents") or 0)
                real = int(state.get("realized_pnl_cents") or 0)
                equity_cents = initial + unreal + real
        except (TypeError, ValueError):
            continue
        nav_usd = equity_cents / 100.0
        try:
            metrics["account_nav_usd"].labels(domain=domain).set(nav_usd)
        except Exception:
            continue


def _collect_timer_status(metrics: dict[str, Any], project_root: Path) -> None:
    """Last-run exit status of monitored systemd timers.

    Resolution order:
      1. ``data/monitored_units.json`` (explicit config) — list of unit names
      2. Fallback: glob ``deploy/systemd/sibyl-*.timer`` and derive matching
         service unit names. This matches the production deployment layout
         and means new timers light up automatically without config edits.

    Uses ``systemctl show <unit> --property=ExecMainStatus``. Catches the
    common failure modes (binary missing, unit unknown, permission denied)
    and silently omits the corresponding gauge sample.
    """
    config = _safe_load_json(project_root / "data" / "monitored_units.json")
    units: list[str]
    if isinstance(config, dict) and isinstance(config.get("units"), list):
        units = [str(u) for u in config["units"]]
    elif isinstance(config, list):
        units = [str(u) for u in config]
    else:
        # Auto-discover from deploy/systemd/. Each .timer maps to a service
        # of the same stem — that's what carries ExecMainStatus from the
        # last run.
        try:
            timers = sorted((project_root / "deploy" / "systemd").glob("sibyl-*.timer"))
        except OSError:
            timers = []
        units = [t.stem + ".service" for t in timers]
    if not units:
        return

    for unit in units:
        try:
            proc = subprocess.run(  # noqa: S603 — caller-controlled unit list
                [
                    "systemctl",
                    "show",
                    unit,
                    "--property=Result",
                    "--property=ExecMainStatus",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
            logger.debug("metrics: systemctl show failed for %s: %s", unit, exc)
            continue

        props: dict[str, str] = {}
        for line in (proc.stdout or "").splitlines():
            key, sep, val = line.partition("=")
            if sep:
                props[key.strip()] = val.strip()
        # Judge health on ``Result``, not on the exit integer. B-1 gives research
        # units ``SuccessExitStatus=42`` so a completed-and-detected run stops
        # being rendered as a crash — but that leaves ``Result=success`` with
        # ``ExecMainStatus`` still 42 (measured, gmk systemd 257.13). Reading the
        # integer alone would re-raise the exact false alarm B-1 removes, one
        # surface over. ``Result`` is systemd's own verdict and already honours
        # every blessed code, so it needs no list of them here.
        result = props.get("Result", "")
        if not result:
            # Unknown unit, or systemctl emitted nothing parseable — stay silent
            # rather than guess a health value.
            continue
        try:
            metrics["timer_last_run_status"].labels(unit=unit).set(0 if result == "success" else 1)
        except Exception:
            continue


def _collect_recommendation_queue(metrics: dict[str, Any], project_root: Path) -> None:
    """Pending recommendation depth per strategy.

    Reads ``data/recommendations/recommendations.jsonl`` (the append-only
    queue produced by RecommendationQueue.append) and reduces to current
    state per ``request_id`` — the latest snapshot wins. Pending recs
    are counted per strategy.
    """
    path = project_root / "data" / "recommendations" / "recommendations.jsonl"
    try:
        if not path.is_file():
            return
        with path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return

    # Latest snapshot per request_id wins (the queue is append-only and
    # status transitions emit fresh rows).
    latest: dict[str, dict[str, Any]] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        rid = str(row.get("request_id") or "")
        if not rid:
            continue
        latest[rid] = row

    counts: dict[str, int] = {}
    for row in latest.values():
        if str(row.get("status") or "").lower() != "pending":
            continue
        strategy = str(row.get("strategy") or row.get("strategy_id") or "unknown")
        counts[strategy] = counts.get(strategy, 0) + 1

    for strategy, n in counts.items():
        try:
            metrics["recommendation_queue_depth"].labels(strategy=strategy).set(n)
        except Exception:
            continue


def _collect_audit_events(metrics: dict[str, Any], project_root: Path) -> None:
    """Audit-trail event counts keyed by event_type.

    Reads at most the last ``window`` rows of ``data/audit_trail.jsonl`` so
    a long-running daemon does not have its scrape latency dominated by
    file size. The counter is emitted as a snapshot — Counter only goes
    up across scrapes, but we recreate the registry on every scrape so this
    is effectively a per-scrape totalization (same pattern as
    ``realized_pnl_usd_total``).
    """
    path = project_root / "data" / "audit_trail.jsonl"
    try:
        if not path.is_file():
            return
        with path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return

    window = 5000
    if len(lines) > window:
        lines = lines[-window:]

    counts: dict[str, int] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        event_type = str(row.get("event_type") or row.get("event") or "unknown")
        counts[event_type] = counts.get(event_type, 0) + 1

    for event_type, n in counts.items():
        try:
            metrics["audit_trail_event_total"].labels(event_type=event_type).inc(n)
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Public render — called by the FastAPI route.
# ---------------------------------------------------------------------------


def render_metrics(reader: Any, project_root: Path) -> tuple[bytes, str]:
    """Build a Prometheus exposition payload for the current Sibyl state.

    Returns ``(body, content_type)``. Always returns 200-worthy output — if a
    data source fails, the corresponding metrics are simply absent.
    """
    registry, metrics = _build_registry()

    # -- existing collectors --------------------------------------------------
    _collect_strategy_metrics(metrics)
    _collect_llm_budget(metrics, project_root)
    _collect_heartbeat_ages(metrics, project_root)
    _collect_open_positions(metrics, reader)
    _collect_reconciliation_drift(metrics, project_root)

    # -- Phase A expansion ----------------------------------------------------
    _collect_pnl_family(metrics, project_root)
    _collect_open_positions_per_domain(metrics, project_root)
    _collect_fill_latency(metrics, project_root)
    _collect_calibration_ece(metrics, project_root)
    _collect_strategy_sortino(metrics, project_root)
    _collect_strategy_slippage(metrics, project_root)
    _collect_regime_state(metrics, project_root)
    _collect_account_nav(metrics, project_root)
    _collect_timer_status(metrics, project_root)
    _collect_recommendation_queue(metrics, project_root)
    _collect_audit_events(metrics, project_root)

    body = generate_latest(registry)
    return body, CONTENT_TYPE_LATEST


# Re-export for tests
__all__ = ["render_metrics", "CONTENT_TYPE_LATEST"]
