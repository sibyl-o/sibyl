"""Per-variant leaderboard for the paper-trading A/B tournament.

Mirrors :mod:`sibyl.monitoring.strategy_attribution` but keys by
*variant name* rather than strategy. Each row in the leaderboard
corresponds to one ``[[variants.<domain>]]`` entry from
``configs/tournament.toml``.

This is a pure rollup — no I/O, no side effects. The runner
(``scripts/tournament_rank.py``) supplies a parsed config + a
``RecommendationQueue`` snapshot and gets back a dict keyed by variant
name. The runner is responsible for persistence, halt-file writes, and
promotion calls.

Design
------
- The rec queue is the single source of truth for filled/pending counts.
  We tag each rec by its variant by reading the ``strategy`` field, which
  the trader sets to the variant name when running under the tournament
  systemd unit. (Variant names are required to be unique across domains
  precisely so this lookup is unambiguous.)

- ``compute_leaderboard`` walks the queue exactly once and produces:

    * realized 7d/30d cents (sum of ``realized_pnl_cents`` over filled
      recs whose ``updated_at`` falls inside the window)
    * Sharpe 7d/30d (annualized via ~52*N events/year)
    * max drawdown over a rolling 30d window of cumulative PnL
    * last fill timestamp

- Variants declared in the config but with zero recs in the queue
  appear in the output with all-zero stats (so the dashboard always
  shows the full slate, not just active variants).

- Variants present in the queue but absent from the config are dropped
  silently — the config is the canonical roster for ranking purposes.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.monitoring.recommendations import RecommendationQueue


@dataclass
class VariantStats:
    """Per-variant rollup. Cents for PnL, decimal for Sharpe and DD."""

    name: str
    domain: str
    model_id: str
    n_filled: int = 0
    realized_7d_cents: int = 0
    realized_30d_cents: int = 0
    sharpe_7d: float = 0.0
    sharpe_30d: float = 0.0
    max_dd_pct: float = 0.0
    last_fill_at: str = ""
    # Count of 30d fills with realized_pnl_cents > 0. Drives the
    # autopilot canary `hit_rate` lookup which scans
    # data/tournament/leaderboard_latest.json by model_id (§3).
    wins_30d: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------- helpers


def _parse_ts(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


def _sharpe(pnls: list[float], bankroll_usd: float, periods_per_year: float) -> float:
    """Annualized Sharpe — same convention as ``strategy_attribution``."""
    if len(pnls) < 2:
        return 0.0
    returns = [p / 100.0 / bankroll_usd for p in pnls]
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    if var <= 0:
        return 0.0
    return mean / math.sqrt(var) * math.sqrt(periods_per_year)


def _max_dd_pct(pnls_with_ts: list[tuple[datetime, int]], bankroll_usd: float) -> float:
    """Peak-to-trough on cumulative PnL, expressed as a positive fraction."""
    if not pnls_with_ts:
        return 0.0
    pnls_with_ts = sorted(pnls_with_ts, key=lambda x: x[0])
    cum = 0
    peak = 0
    worst = 0.0
    for _, p in pnls_with_ts:
        cum += p
        peak = max(peak, cum)
        dd = (peak - cum) / (bankroll_usd * 100.0)
        worst = max(worst, dd)
    return worst


def _flatten_variants(variants_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten the nested ``{"variants": {"crypto": [...], ...}}`` shape.

    Accepts either:
      * the full parsed TOML: ``{"variants": {"crypto": [..]}}``
      * the variants section directly: ``{"crypto": [..]}``
    """
    section = variants_config.get("variants", variants_config)
    out: list[dict[str, Any]] = []
    if not isinstance(section, dict):
        return out
    for domain, rows in section.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            out.append({**row, "domain": domain})
    return out


# ------------------------------------------------------------------ public API


def compute_leaderboard(
    variants_config: dict[str, Any],
    queue: RecommendationQueue | None = None,
    *,
    bankroll_usd: float = 100_000.0,
    now: datetime | None = None,
) -> dict[str, VariantStats]:
    """Build per-variant rollups from the rec queue + config roster.

    Args:
        variants_config: parsed ``configs/tournament.toml`` (or just the
            ``variants`` sub-dict).
        queue: rec queue; defaults to the global one.
        bankroll_usd: per-variant denominator for Sharpe / DD scaling.
        now: clock override for deterministic tests.
    """
    q = queue or RecommendationQueue()
    now = now or datetime.now(UTC)
    cutoff_7 = now - timedelta(days=7)
    cutoff_30 = now - timedelta(days=30)

    declared = _flatten_variants(variants_config)
    by_name: dict[str, dict[str, Any]] = {
        v["name"]: {
            "domain": v["domain"],
            "model_id": v.get("model_id", ""),
            "n_filled": 0,
            "fills_7d": [],
            "fills_7d_unit": [],
            "fills_30d_with_ts": [],
            "fills_30d_amounts": [],
            "fills_30d_unit": [],
            "last_fill_at": "",
        }
        for v in declared
    }

    for rec in q.current_state().values():
        bucket = by_name.get(rec.strategy)
        if bucket is None or rec.status != "filled":
            continue
        ts = _parse_ts(rec.updated_at)
        if ts is None:
            continue
        bucket["n_filled"] += 1
        if rec.updated_at > bucket["last_fill_at"]:
            bucket["last_fill_at"] = rec.updated_at
        # Unit-size ("shadow") PnL: divide by the Thompson lot multiplier the
        # trader applied at signal time (rec.lot_mult, 1.0 for unscaled/legacy
        # rows — the field-tolerant loader guarantees the field exists). The
        # SHARPE series uses this, so the ranking metric stays scale-invariant
        # as nightly multipliers change across the 30d window (task #104).
        # Cents totals and max-DD stay BOOK-REAL below — the halt gate must
        # trip on the actual book, not a shadow one; a variant can therefore
        # be skill-promotable AND book-halted simultaneously (intentional:
        # orthogonal gates).
        #
        # Residual limitations (documented, accepted): (a) unit-PnL assumes
        # linear size-scaling — under size-dependent slippage a high-mult fill's
        # divided-back PnL overstates unit skill (paper fills: negligible);
        # (b) the ranking is honest CONDITIONAL on the observed fill set — the
        # multiplier can shape which fills exist at the margins (floor-at-1);
        # (c) the realized_30d_cents sort TIEBREAK stays book-real and thus
        # scale-dependent (tiebreak only).
        mult = rec.lot_mult if rec.lot_mult and rec.lot_mult > 0 else 1.0
        unit_pnl = rec.realized_pnl_cents / mult
        if ts >= cutoff_7:
            bucket["fills_7d"].append(rec.realized_pnl_cents)
            bucket["fills_7d_unit"].append(unit_pnl)
        if ts >= cutoff_30:
            bucket["fills_30d_with_ts"].append((ts, rec.realized_pnl_cents))
            bucket["fills_30d_amounts"].append(rec.realized_pnl_cents)
            bucket["fills_30d_unit"].append(unit_pnl)

    out: dict[str, VariantStats] = {}
    for name, b in by_name.items():
        sharpe_7d = _sharpe(b["fills_7d_unit"], bankroll_usd, periods_per_year=52 * 7)
        sharpe_30d = _sharpe(b["fills_30d_unit"], bankroll_usd, periods_per_year=52 * 30 / 7)
        out[name] = VariantStats(
            name=name,
            domain=b["domain"],
            model_id=b["model_id"],
            n_filled=b["n_filled"],
            realized_7d_cents=sum(b["fills_7d"]),
            realized_30d_cents=sum(b["fills_30d_amounts"]),
            sharpe_7d=sharpe_7d,
            sharpe_30d=sharpe_30d,
            max_dd_pct=_max_dd_pct(b["fills_30d_with_ts"], bankroll_usd),
            last_fill_at=b["last_fill_at"],
            wins_30d=sum(1 for p in b["fills_30d_amounts"] if p > 0),
        )
    return out
