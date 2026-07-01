"""Per-(config_id, params_version) expectancy series for the CSP overlay.

The measurement bridge from the ``csp_trades.jsonl`` ledger to the ADR-021
longitudinal store: group the closed trades per config, run the per-trade
expectancy scorer (``expectancy.py`` — the panel's trade-level metric; a daily
Sharpe lies on lumpy negative-skew premium P&L), and persist ONE
``metric_kind='expectancy'`` point per config to ``model_performance_series``
(+ the ``data/options/rolling_ic.jsonl`` headline mirror).

The current stream is the NoopBroker SIMULATION (real Public.com chains + real
spot at settle, simulated execution) — an honest measurement OF A SIM, so every
point carries ``sim=True`` and the ':sim' model_id discriminator. Never hidden;
a future live PublicBroker stream persists under the un-suffixed identity and
the two series never blend.

Fail-soft, off the executor's order path: a persistence failure is logged and
swallowed — measurement must never abort a run that already settled trades.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.execution.csp_executor.expectancy import (
    MIN_TRADES_FOR_FITNESS,
    CSPTrade,
    expectancy_report,
    group_by_config,
)
from sibyl.execution.csp_executor.ledger import DEFAULT_LEDGER_PATH, read_closed_trades

logger = logging.getLogger(__name__)


def _parse_ts(ts: str) -> datetime | None:
    """Parse a ledger timestamp (``%Y-%m-%dT%H:%M:%S.%fZ``). None on failure."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def persist_csp_expectancy_points(
    trades: list[CSPTrade] | None = None,
    *,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
    db: Any = None,
    sim: bool = True,
) -> list[dict]:
    """Persist one expectancy series point per (config_id, params_version).

    ``trades`` defaults to :func:`read_closed_trades` over the ledger. Groups
    with an empty ``config_id`` (legacy pre-stamping rows — forward-only, no
    backfill) are counted and skipped, mirroring the scoreboard's
    ``skipped_no_identity`` convention: an unattributable outcome must never be
    silently pooled into some config's series. The writer's honesty gates then
    refuse any group below ``MIN_TRADES_FOR_FITNESS`` (the existing expectancy
    noise floor — no new threshold invented). ``window_anchor`` = the group's
    last ``settled_at``, so a weekly re-run over the same settled set upserts in
    place. Fail-soft throughout; returns the persisted sidecar records.
    """
    persisted: list[dict] = []
    try:
        from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point

        if trades is None:
            trades = read_closed_trades(ledger_path)
        if not trades:
            return []
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        data_root = ScoreboardConfig().data_root

        n_no_identity = 0
        for (config_id, params_version), group in sorted(group_by_config(trades).items()):
            if not config_id:
                n_no_identity += len(group)
                continue
            settle_times = [t for t in (_parse_ts(g.settled_at) for g in group) if t is not None]
            open_times = [t for t in (_parse_ts(g.opened_at) for g in group) if t is not None]
            if not settle_times:
                logger.debug("csp expectancy: no parseable settled_at for %s — skip", config_id)
                continue
            anchor = max(settle_times).astimezone(UTC)
            first = min(open_times) if open_times else min(settle_times)
            window_days = max(1, (anchor - first.astimezone(UTC)).days)
            report = expectancy_report(group)
            record = persist_strategy_series_point(
                db,
                model_id=config_id,
                model_version=params_version,
                domain="options",
                metric_kind="expectancy",
                n_observations=report.n_trades,
                min_observations=MIN_TRADES_FOR_FITNESS,
                window_anchor=anchor,
                window_days=window_days,
                sim=sim,
                expectancy_cents=report.expectancy_cents,
                profit_factor=report.profit_factor,
                cvar5_cents=report.cvar5_cents,
                data_root=data_root,
            )
            if record is not None:
                persisted.append(record)
                logger.info(
                    "csp expectancy point persisted: %s v%d n=%d E=%.0fc CVaR5=%.0fc",
                    record["model_id"],
                    params_version,
                    report.n_trades,
                    report.expectancy_cents,
                    report.cvar5_cents,
                )
        if n_no_identity:
            logger.warning(
                "csp expectancy: %d closed trade(s) lack a config_id (legacy pre-stamping "
                "rows) — skipped, never pooled into a config's series",
                n_no_identity,
            )
    except Exception:  # noqa: BLE001 — measurement must never abort the executor run
        logger.warning("persist_csp_expectancy_points: failed (non-fatal)", exc_info=True)
    return persisted
