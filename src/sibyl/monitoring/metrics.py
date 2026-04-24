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
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, Gauge, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

logger = logging.getLogger(__name__)


def _build_registry() -> tuple[CollectorRegistry, dict[str, Gauge]]:
    """Create a fresh CollectorRegistry + all Sibyl metric families.

    A new registry per scrape keeps the endpoint stateless: we never
    accumulate stale label series when a strategy is retired, and we
    never race against another thread updating the same gauge.
    """
    registry = CollectorRegistry()
    gauges: dict[str, Gauge] = {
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
    }
    return registry, gauges


# ---------------------------------------------------------------------------
# Collectors — each wrapped in a permissive try/except so a single broken
# data source never breaks the full scrape.
# ---------------------------------------------------------------------------


def _collect_strategy_metrics(gauges: dict[str, Gauge]) -> None:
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
            gauges["strategy_realized_pnl_cents"].labels(strategy=strategy).set(
                rollup.realized_30d_cents
            )
            gauges["strategy_filled_total"].labels(strategy=strategy).set(rollup.n_filled)
            gauges["strategy_pending"].labels(strategy=strategy).set(rollup.n_pending)
            gauges["kill_switch_halted"].labels(strategy=strategy).set(
                1 if is_halted(strategy) else 0
            )
        except Exception as exc:
            logger.warning("metrics: failed to set gauge for strategy=%s: %s", strategy, exc)


def _collect_llm_budget(gauges: dict[str, Gauge], project_root: Path) -> None:
    """LLM spend — read from data/llm_budget.json if the budget tracker writes it.

    The canonical budget tracker (if any) exports a JSON document of the form
    ``{"used_usd": <float>, "limit_usd": <float>, ...}`` under the data dir.
    We treat its absence as a non-error (no gauge emitted) — this is still a
    nascent subsystem. See T1.1 (Ollama backend) for the budget writer.
    """
    candidates = [
        project_root / "data" / "llm_budget.json",
        project_root / "data" / "llm" / "budget.json",
    ]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            raw = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("metrics: llm budget read failed (%s): %s", path, exc)
            continue

        used = raw.get("used_usd")
        if used is None:
            used = raw.get("total_usd")
        if used is None:
            continue
        try:
            gauges["llm_budget_used_usd"].set(float(used))
            return
        except (TypeError, ValueError) as exc:
            logger.warning("metrics: llm budget value invalid: %s", exc)
            return


def _collect_heartbeat_ages(gauges: dict[str, Gauge], project_root: Path) -> None:
    """Heartbeat age in seconds per monitored domain.

    Sources:
      - `/tmp/sibyl-heartbeat` (canonical LiveTrader pulse, single file)
      - `data/paper_{domain}_state.json` mtime (per-domain staleness proxy)
    """
    # Canonical pulse file — HeartbeatMonitor.DEFAULT_HEARTBEAT_PATH.
    pulse_path = Path("/tmp/sibyl-heartbeat")
    try:
        if pulse_path.is_file():
            age = time.time() - pulse_path.stat().st_mtime
            gauges["heartbeat_age_seconds"].labels(domain="live_trader").set(age)
    except OSError as exc:
        logger.warning("metrics: heartbeat pulse stat failed: %s", exc)

    # Per-domain paper state age.
    state_files = {
        "economics": "paper_economics_state.json",
        "crypto": "paper_crypto_state.json",
        "nfl": "paper_nfl_state.json",
        "nhl": "paper_nhl_state.json",
        "mlb": "paper_mlb_state.json",
        "equities": "paper_equities_state.json",
        "weather": "paper_weather_fx_state.json",
        "vrp": "paper_vrp_state.json",
    }
    now = time.time()
    for domain, filename in state_files.items():
        try:
            path = project_root / "data" / filename
            if not path.is_file():
                continue
            gauges["heartbeat_age_seconds"].labels(domain=domain).set(now - path.stat().st_mtime)
        except OSError as exc:
            logger.warning("metrics: heartbeat stat failed for domain=%s: %s", domain, exc)


def _collect_open_positions(gauges: dict[str, Gauge], reader: Any) -> None:
    """Total open positions across all non-deprecated paper states."""
    try:
        states = reader.read_paper_states()
    except Exception as exc:
        logger.warning("metrics: paper states read failed: %s", exc)
        return

    total = 0
    for state in states:
        try:
            # read_paper_states computes open_positions via _parse_paper_state;
            # fall back to counting the positions dict directly if absent.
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
    gauges["open_positions"].set(total)


def _collect_reconciliation_drift(gauges: dict[str, Gauge], project_root: Path) -> None:
    """Latest reconciliation balance drift in cents.

    DailyReconciler writes ``data/reconciliation/YYYY-MM-DD.json``. We read
    the newest file, take |balance_diff_cents|, emit as a single gauge value.
    """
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
        gauges["reconciliation_drift_cents"].set(abs(int(drift)))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("metrics: reconciliation drift read failed: %s", exc)


# ---------------------------------------------------------------------------
# Public render — called by the FastAPI route.
# ---------------------------------------------------------------------------


def render_metrics(reader: Any, project_root: Path) -> tuple[bytes, str]:
    """Build a Prometheus exposition payload for the current Sibyl state.

    Returns ``(body, content_type)``. Always returns 200-worthy output — if a
    data source fails, the corresponding gauges are simply absent.
    """
    registry, gauges = _build_registry()
    _collect_strategy_metrics(gauges)
    _collect_llm_budget(gauges, project_root)
    _collect_heartbeat_ages(gauges, project_root)
    _collect_open_positions(gauges, reader)
    _collect_reconciliation_drift(gauges, project_root)

    body = generate_latest(registry)
    return body, CONTENT_TYPE_LATEST


# Re-export for tests
__all__ = ["render_metrics", "CONTENT_TYPE_LATEST"]
