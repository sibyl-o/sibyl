"""Festina live-sleeve NAV — the marked equity of festina's OWN positions.

Exact for whole-cent fills (cumulative notional is stored, not a rounded average,
so partial-fill deltas carry no *accumulated* rounding); a fractional VWAP fill
price rounds to ≤0.5¢ per share at PnLTracker's integer-cents-per-share boundary
(≤~0.5×qty cents on one delta, never compounding across deltas) — immaterial to a
percentage drawdown gate.

ADR-020 follow-up. The live drawdown gates (Item ② hard halt + the 15-min
auto-trip) must measure festina's SLEEVE drawdown, not the whole Public account:
festina runs ``--additive`` (commingled), so whole-account equity false-trips on
deposits/withdrawals + non-festina position moves. The broker can't separate
festina's positions, so the sleeve is reconstructed from festina's OWN fills:

  membership : festina's live order_ids from the OrderLedger (status=='placed',
               paper is False) — which broker orders are festina's.
  truth      : ``PublicClient.get_fills(order_id)`` → realized side/qty/avg-price.
  accounting : replay the fills through ``PnLTracker`` (FIFO cost basis + realized
               PnL folded into cash) seeded with the sleeve's ``--capital``.
  marking    : ``EquityDataStore`` latest close (PIT, parquet, no broker rate-limit).
  NAV        : ``tracker.total_equity_cents`` == initial + realized + unrealized
               == sleeve_cash + Σ(net_qty × mark).

NAV is cost-basis-convention-invariant for festina's long-only, reduce-only book
(cash flows + share counts are convention-free; convention only splits
realized/unrealized, which the drawdown gate never reads), so reusing PnLTracker's
FIFO engine is exact.

State lives in a PnLTracker checkpoint at ``data/festina_sleeve_pnl.json``
(LIVE-ONLY, never written on paper, mirroring ``festina_live_hwm.json``).
Checkpoint presence / a non-empty booked-fills map ⟺ the sleeve has booked ≥1
live fill ⟺ NOT empty. The booked-fills map (order_id → cumulative qty/avg, for
incremental, idempotent reconcile) piggy-backs on the checkpoint's
``tracked_orders`` slot, so PnLTracker's accounting is unmodified. The weekly
``festina execute --live`` is the SOLE writer; the auto-trip is PURE-READ.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

logger = logging.getLogger(__name__)

_CHECKPOINT_FILENAME = "festina_sleeve_pnl.json"


class SleeveMarkUnavailable(RuntimeError):
    """Raised when an open sleeve position cannot be marked (no store bar, no fallback)."""


def _data_dir() -> Path:
    """Project ``data/`` dir — mirrors the live_hwm / strategy_kill_switch resolver."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env)
    cur = Path(__file__).resolve()
    for _ in range(8):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data"
        cur = cur.parent
    return Path.cwd() / "data"


def sleeve_checkpoint_path() -> Path:
    """Absolute path to the persisted sleeve PnL checkpoint (live-only)."""
    return _data_dir() / _CHECKPOINT_FILENAME


@dataclass(frozen=True)
class SleeveNavResult:
    """Marked festina-sleeve state for the drawdown gates."""

    nav_cents: int
    is_empty: bool
    n_open_positions: int
    realized_cents: int
    unrealized_cents: int


def _close_cents(store: Any, ticker: str) -> int | None:
    """Latest close for ``ticker`` in cents (PIT parquet), or None if unavailable.

    A non-positive close (a blank/corrupt parquet bar) is treated as UNAVAILABLE
    (returns None) — not a $0 mark — so it falls through to the live-quote fallback
    (CLI) or skips (auto-trip) rather than collapsing the position to zero and
    manufacturing a spurious non-positive-sleeve refusal / drawdown halt.
    """
    try:
        df = store.load_prices(ticker)
        if df is None or df.empty or "close" not in df.columns:
            return None
        last = df["close"].iloc[-1]
        if last != last:  # NaN
            return None
        cents = int(round(float(last) * 100))
        return cents if cents > 0 else None
    except (OSError, ValueError, KeyError, IndexError):
        # corrupt/unreadable parquet only — a structural error (wrong store object,
        # renamed method, NameError) must propagate to the caller, which holds the
        # correct posture (CLI refuses fail-closed; auto-trip skips fail-soft),
        # rather than be hidden here as a benign None that fakes "no bar".
        return None


class FestinaSleeveLedger:
    """A PnLTracker + booked-fills map reconstructing festina's live sleeve."""

    def __init__(
        self,
        tracker: PnLTracker,
        booked: dict[str, tuple[int, int]],
        path: Path,
        saved_marks: dict[str, int] | None = None,
    ) -> None:
        self._tracker = tracker
        # order_id -> (cumulative booked qty, cumulative booked NOTIONAL cents).
        # Storing exact notional (not a rounded avg price) means re-deriving an
        # incremental partial-fill delta carries no accumulated per-share rounding.
        self._booked = booked
        self._path = path
        # Last-known per-ticker marks from the checkpoint — a read-only fallback so
        # the auto-trip backstop doesn't go dark when the parquet lacks a current bar.
        self._saved_marks = saved_marks or {}

    @classmethod
    def load_or_seed(cls, path: Path, initial_capital_cents: int) -> FestinaSleeveLedger:
        """Restore the sleeve checkpoint, or seed a fresh tracker at the capital base.

        The seed (initial_capital) is pinned by the checkpoint at the first booked
        fill and read by everyone thereafter — a later ``--capital`` change affects
        SIZING only, never the equity-curve base the HWM tracks.
        """
        saved_marks: dict[str, int] = {}
        if path.exists():
            tracker = PnLTracker.from_checkpoint(str(path))
            raw = tracker.auxiliary_state.get("tracked_orders") or []
            booked: dict[str, tuple[int, int]] = {}
            for b in raw:
                oid = b.get("order_id")
                if oid is None:
                    continue
                try:
                    booked[str(oid)] = (int(b["qty"]), int(b["notional_cents"]))
                except (KeyError, ValueError, TypeError):
                    continue
            # Stash the checkpoint's saved per-position marks as a read-only fallback.
            try:
                state = json.loads(path.read_text())
                for cid, pdata in (state.get("positions") or {}).items():
                    m = pdata.get("mark_cents")
                    if m is not None and int(m) > 0:
                        saved_marks[cid] = int(m)
            except (OSError, ValueError, TypeError, AttributeError):
                # marks fallback is best-effort: corrupt/partial checkpoint, not a
                # programming error (a NameError/ImportError must surface, not hide).
                pass
        else:
            # log_flips=False: this replays historical fills (same rationale as
            # paper_ledger.fold_to_tracker) — flips already warned when live.
            tracker = PnLTracker(
                initial_equity_cents=max(int(initial_capital_cents), 1), log_flips=False
            )
            booked = {}
        return cls(tracker, booked, path, saved_marks)

    @property
    def is_empty(self) -> bool:
        """True until the first live fill is booked (pre-go-live cold start)."""
        return not self._booked

    async def reconcile_from_broker(
        self, client: Any, ledger_records: list[dict], *, strict: bool = False
    ) -> None:
        """Book festina's incremental realized fills from the broker.

        ``ledger_records`` is OrderLedger.all_records(); membership = live
        (``paper`` is False) ``placed`` orders. An order already fully booked (the
        booked qty has reached the ledger-recorded order qty) is SKIPPED before the
        broker call — bounding ``get_fills`` to open/unsettled orders. For the rest,
        query ``get_fills(order_id)`` for the cumulative realized (qty, exact
        notional) and book the DELTA (idempotent: ``delta_qty <= 0`` is a no-op).
        A reduce-only SELL is clamped to the held long.

        ``strict=True`` (the capital-at-risk CLI path) RE-RAISES a ``get_fills``
        failure on an unbooked membership order — the caller refuses the live order
        rather than trade on a possibly-undercounted sleeve. ``strict=False`` (the
        auto-trip is pure-read and never reconciles) swallows + skips.
        """
        for rec in ledger_records:
            if rec.get("status") != "placed" or rec.get("paper") is not False:
                continue
            order_id = rec.get("order_id")
            ticker = rec.get("ticker")
            if not order_id or not ticker:
                continue
            booked_qty, booked_notional = self._booked.get(order_id, (0, 0))
            placed_qty = int(rec.get("qty") or 0)
            if placed_qty and booked_qty >= placed_qty:
                continue  # fully booked — no broker call needed (bounds get_fills)
            try:
                fills = await client.get_fills(order_id)
            except Exception as exc:  # noqa: BLE001
                if strict:
                    raise
                logger.debug("festina sleeve: get_fills(%s) failed: %s", order_id, exc)
                continue
            own = [f for f in (fills or []) if getattr(f, "order_id", None) == order_id]
            if not own:
                continue  # pending / no fills yet — not an error
            cum_qty = sum(int(f.quantity) for f in own)
            if cum_qty <= 0:
                continue
            cum_notional = sum(int(f.price_cents) * int(f.quantity) for f in own)
            side = own[0].side
            delta_qty = cum_qty - booked_qty
            if delta_qty <= 0:
                continue  # already fully booked (idempotent)
            delta_notional = cum_notional - booked_notional
            delta_price = round(delta_notional / delta_qty)
            if side == Side.SELL:
                held = self._tracker.position_quantity(ticker)
                if delta_qty > held:
                    logger.warning(
                        "festina sleeve: SELL %s qty %d exceeds held %d — clamping "
                        "(reduce-only; possible corrupt fill)",
                        ticker,
                        delta_qty,
                        held,
                    )
                    delta_qty = held
            if delta_qty > 0:
                self._tracker.record_fill(ticker, side, int(delta_price), int(delta_qty))
            self._booked[order_id] = (cum_qty, cum_notional)

    def mark(self, store: Any, fallback_marks: dict[str, int] | None = None) -> int:
        """Mark every open position to the latest close; return n_open_positions.

        Raises :class:`SleeveMarkUnavailable` if an open position has no store bar
        and no fallback mark — the CLI fails CLOSED; the auto-trip catches + skips.
        """
        fallback_marks = fallback_marks or {}
        market_prices: dict[str, int] = {}
        open_ids = self._tracker.open_contract_ids()
        for ticker in open_ids:
            # store close → live-quote fallback (CLI) → last checkpoint mark
            # (keeps the read-only auto-trip backstop alive for a held ticker the
            # parquet can't currently mark) → raise (CLI fails closed; auto-trip skips).
            mark = _close_cents(store, ticker) if store is not None else None
            if mark is None:
                fb = fallback_marks.get(ticker)
                mark = fb if (fb is not None and fb > 0) else None  # never mark to 0/neg
            if mark is None:
                mark = self._saved_marks.get(ticker)
            if mark is None:
                raise SleeveMarkUnavailable(ticker)
            market_prices[ticker] = mark
        self._tracker.update_unrealized_from_market(market_prices)
        return len(open_ids)

    def save(self) -> None:
        """Atomically persist the sleeve checkpoint (PnL state + booked-fills map)."""
        tracked = [
            {"order_id": oid, "qty": qty, "notional_cents": notional}
            for oid, (qty, notional) in self._booked.items()
        ]
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._tracker.save_checkpoint(str(self._path), tracked_orders=tracked)

    def result(self, n_open: int) -> SleeveNavResult:
        return SleeveNavResult(
            nav_cents=self._tracker.total_equity_cents,
            is_empty=self.is_empty,
            n_open_positions=n_open,
            realized_cents=self._tracker.realized_pnl_cents,
            unrealized_cents=self._tracker.unrealized_pnl_cents,
        )


async def compute_sleeve_nav(
    *,
    client: Any,
    ledger_path: str,
    store: Any,
    initial_capital_cents: int,
    reconcile: bool = True,
    persist: bool = True,
    fallback_marks: dict[str, int] | None = None,
) -> SleeveNavResult:
    """Reconcile festina's fills, mark the sleeve, and return its NAV.

    The CLI Item ② entry: reconciles from the broker, marks via the store (with a
    live-quote fallback), persists the checkpoint (``persist=not dry_run``), and
    returns the marked sleeve NAV. Fails CLOSED (raises) on a hard error — the CLI
    refuses the live order rather than trade on an unknown sleeve value.
    """
    from sibyl.execution.order_ledger import OrderLedger

    path = sleeve_checkpoint_path()
    ledger = FestinaSleeveLedger.load_or_seed(path, initial_capital_cents)
    if reconcile:
        # strict=True: a get_fills failure on an unbooked order raises → the CLI
        # refuses the live order rather than trade on a possibly-undercounted sleeve.
        await ledger.reconcile_from_broker(
            client, OrderLedger(ledger_path).all_records(), strict=True
        )
    n_open = ledger.mark(store, fallback_marks)
    if persist and not ledger.is_empty:
        ledger.save()
    return ledger.result(n_open)


def load_sleeve_nav_readonly(*, store: Any) -> SleeveNavResult | None:
    """PURE-READ sleeve NAV for the 15-min auto-trip (no broker, no write).

    Loads the checkpoint the weekly execute wrote (absent → ``None`` = empty sleeve
    = skip the tick), marks via the local price parquet, and returns the NAV. Any
    failure (corrupt checkpoint, unmarkable position) returns ``None`` → the
    auto-trip skips this tick (it is a backstop under the in-process Item ② gate).
    """
    path = sleeve_checkpoint_path()
    if not path.exists():
        return None
    try:
        ledger = FestinaSleeveLedger.load_or_seed(path, initial_capital_cents=1)
        if ledger.is_empty:
            return None
        n_open = ledger.mark(store)
        return ledger.result(n_open)
    except Exception as exc:  # noqa: BLE001 — backstop: never crash the shared check
        logger.warning("festina sleeve-NAV read failed: %s", exc)
        return None
