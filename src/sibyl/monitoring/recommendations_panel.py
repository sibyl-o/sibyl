"""Recommended-Actions dashboard panel — operator worklist (display-only).

Builds the data payload for the ``/portal/recommendations`` page. The
page answers a single operator question: *"What equity trades would
Sibyl take right now, and how do they diff against what I actually hold
in Public.com?"* — rendered as a limit-order-ready worklist that the
operator places themselves. **Nothing here places or routes an order.**

Why conviction-rank, not expected value: Equities v7 is a LightGBM
LambdaRank *cross-sectional ranker* (CLAUDE.md). It emits a relative
ordering, not a probability or a dollar upside, so the only meaningful
sort is the Festina conviction composite (DESC). ``acceleration`` is the
secondary "is this strengthening?" axis. There is deliberately no EV/$
column — fabricating one would mis-represent the model.

Assembly (each sub-read soft-fails into ``errors[<section>]`` so one
broken source degrades that section to empty rather than 500-ing):

1. **Latest run + scores** — newest ``festina_runs`` row (run_id, run_at,
   scores JSONB) + its ``festina_shadow_positions`` rows (ticker, verdict,
   composite, acceleration). The shadow rows carry the per-name verdict
   and conviction directly; no recompute needed for the RANKING.

2. **Target weights** — reconstruct a ``ConvictionScore`` per ticker from
   the ``scores`` JSONB, run ``ConvictionAllocator.allocate`` to get a
   ``target_weight`` per name. ``min_conviction`` gates which names get an
   order; everything scored is still SHOWN (ranked) even when it doesn't
   clear the gate.

3. **Current holdings** — the operator's Public.com positions, reconciled
   into ``positions_ledger`` account ``live:public`` every ~10 min. We
   read ``{ticker: shares}`` + per-unit marks + the reconcile freshness
   from there. Ledger marks are preferred for ``prices_cents`` (avoids a
   broker call) — flagged via ``prices_are_reference``. A name with no
   ledger mark falls back to its score's last price if present, else it's
   shown (conviction only) but its order can't be sized.

4. **Order plan / diff** — ``plan_orders`` diffs target weights vs current
   shares to produce BUY-new / ADD / TRIM / EXIT / REBALANCE intents in
   limit-order-ready form (``allow_fractional=True`` — the operator trades
   fractional shares). The market limit is the ledger mark; a discounted
   limit (``market × (1 − discount_pct/100)``) is computed alongside.

The endpoint that consumes this is ``/api/portal/festina/worklist`` in
``portal_routes.py``. The payload is cached ~5 min keyed on
``(capital_dollars, discount_pct)`` since the underlying run is weekly.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.cache import TTLCache

logger = logging.getLogger(__name__)


# Default allocator constraints — mirror the production Festina gate
# (CLAUDE.md "Equities model version policy"): 10% per-name cap, 10 names,
# 0.3 min-conviction floor (the WATCH threshold). The operator can re-run
# the page with a different capital/discount, but the SIZING constraints
# are pinned to the production gate so the worklist matches what Festina
# would actually allocate.
ALLOCATOR_MAX_POSITION = 0.10
ALLOCATOR_MAX_POSITIONS = 10
ALLOCATOR_MIN_CONVICTION = 0.3

# Reconciler account label for the operator's live Public.com book
# (positions/reconcilers/public.py default).
LIVE_PUBLIC_ACCOUNT = "live:public"

# Staleness threshold — match the canonical FestinaStalenessCheck (10 days:
# at least two missed Tuesdays). A run older than this is flagged stale so
# the operator doesn't trade off a dead cadence.
STALE_THRESHOLD_HOURS = 10 * 24

# reason → operator-facing action verb. ``plan_orders`` emits reasons in
# {NEW_POSITION, INCREASE, TRIM, EXIT, REBALANCE}; HOLD is the "scored but
# no order" row (kept for context, never traded).
REASON_TO_ACTION: dict[str, str] = {
    "NEW_POSITION": "BUY",
    "INCREASE": "ADD",
    "TRIM": "TRIM",
    "EXIT": "EXIT",
    "REBALANCE": "REBALANCE",
}


def _offset_limit_cents(market_cents: int | None, discount_pct: float, side: str) -> int | None:
    """Direction-aware "favorable" limit, ``discount_pct`` percent off market, in cents.

    The offset is favorable to the operator in BOTH directions:
    - BUY  → ``market × (1 − pct/100)`` (buy *below* market — the dip-buy style).
    - SELL → ``market × (1 + pct/100)`` (sell *above* market — never below; a flat
      ``1 − pct`` discount would tell the operator to sell cheaper than the mark on
      a TRIM/EXIT, surrendering proceeds).

    None in ⇒ None out (no mark). A 0% offset returns the market price unchanged.
    """
    if market_cents is None:
        return None
    factor = (1.0 + discount_pct / 100.0) if side == "SELL" else (1.0 - discount_pct / 100.0)
    return int(round(market_cents * factor))


@dataclass
class WorklistPayload:
    """The complete /api/portal/festina/worklist payload, ready to render."""

    header: dict[str, Any] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "header": self.header,
            "rows": self.rows,
            "errors": self.errors,
            "generated_at": self.generated_at,
        }


# Module-level cache so it survives across reader instances (each request
# builds a fresh WorklistReader). Keyed on (capital_dollars, discount_pct).
_WORKLIST_CACHE: TTLCache[tuple[float, float], dict[str, Any]] = TTLCache(ttl_seconds=300.0)


def _reset_worklist_cache() -> None:
    """Test helper — drop the cached payloads so the next call recomputes."""
    _WORKLIST_CACHE.clear()


class WorklistReader:
    """Reads + diffs the latest Festina run vs live holdings into one payload.

    Every sub-read soft-fails into ``payload.errors[<section>]`` and an
    empty section, so a single missing source (no run yet, ledger
    unreachable, allocator import error) never blanks the whole page.
    """

    def __init__(
        self,
        project_root: Path,
        *,
        now: datetime | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self._now = now or datetime.now(UTC)

    # ── sub-reads ─────────────────────────────────────────────────────

    def read_latest_run(self) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
        """Return ``(run_meta, shadow_rows, scores_blob)`` for the newest run.

        ``run_meta`` = {run_id, run_at}; ``shadow_rows`` = list of
        {ticker, verdict, composite, acceleration}; ``scores_blob`` = the
        ``scores`` JSONB ({ticker: ConvictionScore.to_dict()}). Mirrors the
        ``/api/portal/festina/details`` direct-query path: ``get_db()`` +
        ``conn.get_connection()`` cursor. Raises on DB failure — the caller
        soft-fails it into ``errors``.
        """
        from sibyl.db import get_db

        with get_db().get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT run_id, run_at, scores FROM festina_runs ORDER BY run_at DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row is None:
                return None, [], {}
            run_id, run_at, scores_blob = row[0], row[1], (row[2] or {})
            run_meta = {
                "run_id": run_id,
                "run_at": run_at.isoformat() if hasattr(run_at, "isoformat") else str(run_at),
            }
            cur.execute(
                "SELECT ticker, verdict, composite, acceleration "
                "FROM festina_shadow_positions WHERE run_id = %s "
                "ORDER BY composite DESC",
                (run_id,),
            )
            shadow_rows = [
                {
                    "ticker": r[0],
                    "verdict": r[1],
                    "composite": float(r[2]) if r[2] is not None else 0.0,
                    "acceleration": float(r[3]) if r[3] is not None else 0.0,
                }
                for r in cur.fetchall()
            ]
        if not isinstance(scores_blob, dict):
            scores_blob = {}
        return run_meta, shadow_rows, scores_blob

    def read_target_weights(self, scores_blob: dict[str, Any]) -> dict[str, float]:
        """Reconstruct ConvictionScores from the JSONB and allocate target weights.

        The ``scores`` JSONB is ``{ticker: ConvictionScore.to_dict()}``. We
        rebuild a minimal ``ConvictionScore`` per ticker (``composite`` is the
        only field the allocator's sizing reads; the rest get neutral defaults)
        and run ``ConvictionAllocator.allocate`` under the production gate
        constraints. Returns ``{ticker: target_weight}`` for names that cleared
        ``min_conviction``; raises on import/allocate failure (caller soft-fails).
        """
        from sibyl.trading.festina import ConvictionScore
        from sibyl.trading.festina.allocator import AllocatorConfig, ConvictionAllocator

        scores: dict[str, ConvictionScore] = {}
        for ticker, blob in scores_blob.items():
            if not isinstance(blob, dict):
                continue
            composite = blob.get("composite")
            if composite is None:
                continue
            scores[str(ticker)] = ConvictionScore(
                ticker=str(ticker),
                composite=float(composite),
                by_source={},
                acceleration=float(blob.get("acceleration") or 0.0),
                missing_sources=(),
                n_sources=int(blob.get("n_sources") or 0),
                timestamp=self._now,
                uncertainty=float(blob.get("uncertainty") or 0.0),
            )
        if not scores:
            return {}
        allocator = ConvictionAllocator(
            AllocatorConfig(
                max_position=ALLOCATOR_MAX_POSITION,
                max_positions=ALLOCATOR_MAX_POSITIONS,
                min_conviction=ALLOCATOR_MIN_CONVICTION,
            )
        )
        return dict(allocator.allocate(scores).weights)

    def _store_close_cents(self, tickers: list[str]) -> dict[str, int]:
        """Last cached close (in cents) per ticker from ``EquityDataStore``.

        Reads the cached price parquet — NO broker call — so BUY-new recommendations
        (names not yet held, which therefore have no ledger mark) can still be sized.
        Fail-soft: a ticker with no parquet / no close is omitted (its order can't be
        sized; it is still shown ranked by conviction). Never raises.
        """
        out: dict[str, int] = {}
        try:
            from sibyl.domains.equities.data.store import EquityDataStore

            store = EquityDataStore()
        except Exception:  # noqa: BLE001 — store unavailable ⇒ no fallback prices
            return out
        for ticker in tickers:
            try:
                df = store.load_prices(ticker)
                if df is None or len(df) == 0 or "close" not in df:
                    continue
                close = df["close"].dropna()
                if len(close) == 0:
                    continue
                cents = int(round(float(close.iloc[-1]) * 100))
                if cents > 0:
                    out[ticker] = cents
            except Exception:  # noqa: BLE001 — skip a single unreadable ticker
                continue
        return out

    def read_live_holdings(
        self,
    ) -> tuple[dict[str, int], dict[str, int], dict[str, int], float | None]:
        """Read current Public.com holdings from the ``live:public`` ledger.

        Returns ``(shares, marks_cents, basis_cents, positions_age_s)``:
          - ``shares``: ticker → current share count (``local_qty``, falling
            back to ``broker_qty`` when local is unset).
          - ``marks_cents``: ticker → per-unit mark in cents (omitted when the
            row is unmarked).
          - ``basis_cents``: ticker → cost basis in cents (``local_basis_cents``)
            for the "you hold" value column.
          - ``positions_age_s``: seconds since the most recent reconcile
            (``broker_reconciled_ts``/``mark_ts``), or None when nothing is
            timestamped — the reconcile-freshness signal.

        Raises on ledger failure; caller soft-fails into ``errors``.
        """
        from sibyl.positions.ledger import PositionsLedger

        ledger = PositionsLedger()
        positions = ledger.snapshot(account=LIVE_PUBLIC_ACCOUNT, open_only=True)
        shares: dict[str, int] = {}
        marks_cents: dict[str, int] = {}
        basis_cents: dict[str, int] = {}
        newest_ts: datetime | None = None
        for pos in positions:
            ticker = pos.contract_id
            qty = pos.local_qty if pos.local_qty else (pos.broker_qty or 0)
            if qty <= 0:
                continue
            shares[ticker] = int(qty)
            basis_cents[ticker] = int(pos.local_basis_cents or 0)
            if pos.mark_cents is not None:
                marks_cents[ticker] = int(pos.mark_cents)
            for ts in (pos.broker_reconciled_ts, pos.mark_ts):
                if ts is not None and (newest_ts is None or ts > newest_ts):
                    newest_ts = ts
        positions_age_s: float | None = None
        if newest_ts is not None:
            # Both ledger timestamps are tz-aware (TIMESTAMPTZ); guard a naive
            # value defensively so the subtraction never raises.
            ref = newest_ts if newest_ts.tzinfo else newest_ts.replace(tzinfo=UTC)
            positions_age_s = max(0.0, (self._now - ref).total_seconds())
        return shares, marks_cents, basis_cents, positions_age_s

    # ── composer ──────────────────────────────────────────────────────

    def assemble(
        self,
        capital_dollars: float = 5000.0,
        discount_pct: float = 2.0,
    ) -> WorklistPayload:
        """Build the full worklist payload (cached ~5 min per (capital, discount)).

        Args:
            capital_dollars: total capital the order plan is sized against.
            discount_pct: percent below the market mark for the discounted
                limit column (0 ⇒ discounted == market).
        """
        cache_key = (float(capital_dollars), float(discount_pct))
        cached = _WORKLIST_CACHE.get(cache_key)
        if cached is not None:
            return WorklistPayload(
                header=cached["header"],
                rows=cached["rows"],
                errors=cached["errors"],
                generated_at=cached["generated_at"],
            )

        t0 = time.time()
        payload = self._assemble_uncached(capital_dollars, discount_pct)
        _WORKLIST_CACHE.set(cache_key, payload.to_dict())
        logger.debug(
            "worklist.assemble: %d rows, %d errors, %.3fs",
            len(payload.rows),
            len(payload.errors),
            time.time() - t0,
        )
        return payload

    def _assemble_uncached(
        self,
        capital_dollars: float,
        discount_pct: float,
    ) -> WorklistPayload:
        payload = WorklistPayload(generated_at=self._now.isoformat())

        # 1. Latest run + scores + shadow rows.
        run_meta: dict[str, Any] | None = None
        shadow_rows: list[dict[str, Any]] = []
        scores_blob: dict[str, Any] = {}
        try:
            run_meta, shadow_rows, scores_blob = self.read_latest_run()
        except Exception as exc:  # noqa: BLE001 — degrade, never crash the page
            logger.warning("worklist: read_latest_run failed: %s", exc)
            payload.errors["run"] = str(exc)

        # 2. Target weights from the scores JSONB.
        target_weights: dict[str, float] = {}
        if scores_blob:
            try:
                target_weights = self.read_target_weights(scores_blob)
            except Exception as exc:  # noqa: BLE001
                logger.warning("worklist: read_target_weights failed: %s", exc)
                payload.errors["allocator"] = str(exc)

        # 3. Live holdings + marks + reconcile freshness.
        current_shares: dict[str, int] = {}
        marks_cents: dict[str, int] = {}
        basis_cents: dict[str, int] = {}
        positions_age_s: float | None = None
        try:
            current_shares, marks_cents, basis_cents, positions_age_s = self.read_live_holdings()
        except Exception as exc:  # noqa: BLE001
            logger.warning("worklist: read_live_holdings failed: %s", exc)
            payload.errors["holdings"] = str(exc)

        # 4. Prices for sizing: prefer ledger marks (no broker call). Fall back
        # to the score's last price when the ledger has no mark for the name.
        prices_cents: dict[str, int] = dict(marks_cents)
        # price_source per ticker: "mark" = ~10-min ledger reconcile (fresh);
        # "score_fallback" = the (possibly days-old) price from the run's score blob.
        # Surfaced per row so the operator knows which limits are reference-stale.
        price_sources: dict[str, str] = {t: "mark" for t in marks_cents}
        for ticker, blob in scores_blob.items():
            if ticker in prices_cents or not isinstance(blob, dict):
                continue
            last = blob.get("last_price_cents") or blob.get("price_cents")
            if isinstance(last, (int, float)) and not isinstance(last, bool) and last > 0:
                prices_cents[str(ticker)] = int(last)
                price_sources[str(ticker)] = "score_fallback"
        # EquityDataStore last-close fallback for the TARGET names still unpriced.
        # The Festina score blob carries NO prices (verified: 0/302 on gmk), and
        # ledger marks only cover names already HELD — so without this, every
        # BUY-new rec (the whole point of the panel) shows conviction but no
        # suggested limit/size. plan_orders only sizes target ∪ held, so we only
        # need the allocator's target names (~10): cheap cached-parquet reads,
        # no broker call. Fail-soft per ticker (unpriceable → no order, still ranked).
        unpriced_targets = [t for t in target_weights if t not in prices_cents]
        if unpriced_targets:
            for ticker, cents in self._store_close_cents(unpriced_targets).items():
                prices_cents[ticker] = cents
                price_sources[ticker] = "store_close"
        prices_are_reference = bool(prices_cents)

        # 5. Order plan / diff (best-effort — sizing needs prices + weights).
        verdicts = {r["ticker"]: r["verdict"] for r in shadow_rows if r.get("verdict")}
        scored_tickers = {r["ticker"] for r in shadow_rows}
        # Restrict the planner's view of current holdings to names Festina SCORED
        # this run. plan_orders' closeout universe is target ∪ current_positions, so
        # passing the operator's FULL book would manufacture an EXIT for every
        # un-scored holding (e.g. all ~26 of their non-Festina positions). Filtering
        # here keeps closeout=True (so a scored EXIT/low-conviction held name still
        # gets its SELL) while leaving un-scored holdings untouched — Festina has no
        # opinion on names it didn't score. The display still shows the FULL holdings.
        scored_positions = {t: q for t, q in current_shares.items() if t in scored_tickers}
        orders_by_ticker: dict[str, Any] = {}
        if target_weights or scored_positions:
            try:
                from sibyl.trading.festina.executor import plan_orders

                plan = plan_orders(
                    target_weights=target_weights,
                    current_positions=scored_positions,
                    prices_cents=prices_cents,
                    capital_dollars=float(capital_dollars),
                    verdicts=verdicts,
                    allow_fractional=True,
                    min_trade_dollars=50.0,
                )
                orders_by_ticker = {o.ticker: o for o in plan.orders}
            except Exception as exc:  # noqa: BLE001
                logger.warning("worklist: plan_orders failed: %s", exc)
                payload.errors["plan"] = str(exc)

        # 6. Build the ranked rows: full scored list (composite DESC), each
        # LEFT-JOINED with its order (when any). `shadow_rows` already comes
        # back composite-DESC; re-sort defensively so the contract holds even
        # if the query ordering changes.
        payload.rows = self._build_rows(
            shadow_rows=shadow_rows,
            orders_by_ticker=orders_by_ticker,
            target_weights=target_weights,
            current_shares=current_shares,
            marks_cents=marks_cents,
            basis_cents=basis_cents,
            discount_pct=discount_pct,
            price_sources=price_sources,
        )

        # 7. Header.
        payload.header = self._build_header(
            run_meta=run_meta,
            rows=payload.rows,
            shadow_rows=shadow_rows,
            capital_dollars=capital_dollars,
            discount_pct=discount_pct,
            positions_age_s=positions_age_s,
            prices_are_reference=prices_are_reference,
        )
        return payload

    def _build_rows(
        self,
        *,
        shadow_rows: list[dict[str, Any]],
        orders_by_ticker: dict[str, Any],
        target_weights: dict[str, float],
        current_shares: dict[str, int],
        marks_cents: dict[str, int],
        basis_cents: dict[str, int],
        discount_pct: float,
        price_sources: dict[str, str],
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for sr in sorted(shadow_rows, key=lambda r: r.get("composite", 0.0), reverse=True):
            ticker = sr["ticker"]
            order = orders_by_ticker.get(ticker)
            current_q = int(current_shares.get(ticker, 0))
            mark = marks_cents.get(ticker)
            current_value_cents = mark * current_q if mark is not None else None

            if order is not None:
                limit_market = int(order.limit_price_cents)
                # quantity is int | Decimal — coerce to float for JSON.
                shares = float(order.quantity)
                row = {
                    "ticker": ticker,
                    "verdict": sr.get("verdict"),
                    "composite": sr.get("composite", 0.0),
                    "acceleration": sr.get("acceleration", 0.0),
                    "action": REASON_TO_ACTION.get(order.reason, order.reason),
                    "side": order.side,
                    "limit_market_cents": limit_market,
                    # Direction-aware: BUY → below market, SELL → above market.
                    "limit_offset_cents": _offset_limit_cents(
                        limit_market, discount_pct, order.side
                    ),
                    "shares": shares,
                    "notional_cents": int(order.notional_cents),
                    "target_weight": float(order.target_weight),
                    "current_shares": current_q,
                    "current_value_cents": current_value_cents,
                    "price_source": price_sources.get(ticker, "none"),
                    "has_order": True,
                }
            else:
                row = {
                    "ticker": ticker,
                    "verdict": sr.get("verdict"),
                    "composite": sr.get("composite", 0.0),
                    "acceleration": sr.get("acceleration", 0.0),
                    "action": "HOLD",
                    "side": None,
                    "limit_market_cents": None,
                    "limit_offset_cents": None,
                    "shares": None,
                    "notional_cents": None,
                    "target_weight": target_weights.get(ticker),
                    "current_shares": current_q,
                    "current_value_cents": current_value_cents,
                    "price_source": price_sources.get(ticker),
                    "has_order": False,
                }
            rows.append(row)
        return rows

    def _build_header(
        self,
        *,
        run_meta: dict[str, Any] | None,
        rows: list[dict[str, Any]],
        shadow_rows: list[dict[str, Any]],
        capital_dollars: float,
        discount_pct: float,
        positions_age_s: float | None,
        prices_are_reference: bool,
    ) -> dict[str, Any]:
        verdict_counts: dict[str, int] = {}
        for sr in shadow_rows:
            v = sr.get("verdict") or "?"
            verdict_counts[v] = verdict_counts.get(v, 0) + 1

        age_hours: float | None = None
        stale = run_meta is None
        if run_meta is not None:
            run_at_raw = run_meta.get("run_at")
            try:
                run_at = datetime.fromisoformat(str(run_at_raw))
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=UTC)
                age_hours = round(max(0.0, (self._now - run_at).total_seconds() / 3600.0), 2)
                stale = age_hours > STALE_THRESHOLD_HOURS
            except (TypeError, ValueError):
                age_hours = None
                stale = True

        n_actionable = sum(1 for r in rows if r.get("has_order"))
        return {
            "run_id": run_meta.get("run_id") if run_meta else None,
            "run_at": run_meta.get("run_at") if run_meta else None,
            "age_hours": age_hours,
            "stale": stale,
            "n_scored": len(rows),
            "n_actionable": n_actionable,
            "verdict_counts": verdict_counts,
            "capital_dollars": float(capital_dollars),
            "discount_pct": float(discount_pct),
            "positions_age_s": positions_age_s,
            "prices_are_reference": prices_are_reference,
            "generated_at": self._now.isoformat(),
        }
