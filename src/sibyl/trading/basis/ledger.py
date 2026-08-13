"""src/sibyl/trading/basis/ledger.py — isolated paper-sleeve ledger + accounting.

This is where every number the ADR-021 measurement rail (PSR/capture series)
eventually reads is *produced*.  The ledger owns one basis-harvest paper sleeve
in complete isolation from the equities/festina books: its own cash, its own
:class:`~sibyl.trading.basis.margin.MarginState`, its own position map, its own
NAV history, and its own settled-round-trip log.  Persistence is a single
:class:`~sibyl.monitoring.paper_state_db.PaperTradingStateDB` row keyed
``state_id="basis_harvest"`` / ``domain="futures"``.

Accounting invariants (a double-count or sign slip here corrupts the PSR series)
--------------------------------------------------------------------------------
* Money is **integer cents**; every float→int conversion uses RHAFZ
  (:func:`~sibyl.trading.basis.margin._round_half_away`), never banker's round.
* ``apply_fill`` moves cash by **exactly** ``sum(line.amount_cents)`` — nothing
  more.  Futures fills and slippage lines carry ``amount_cents=0`` by contract
  (fills module), so futures P&L reaches cash **exclusively** via the daily VM
  sweep against settlement marks.  Applying a fill AND a VM sweep for the same
  futures move would double-count it — the fills module prevents this by design
  and this ledger preserves it.
* ``mark_to_market`` is **fail-closed**: if *any* held position lacks a matching
  quote, or its quote's ``prior_settlement_cents`` is ``None``, the whole cycle
  returns ``None`` and mutates nothing (no VM, no interest, no snapshot, no lock
  clearance).  Half-marking the book would poison the NAV series.
* VM per SHORT position: ``pnl_delta = RHAFZ((last_mark − settlement) × qty)`` —
  a short gains when the settlement mark falls.  The first mark of a freshly
  opened position uses ``entry_futures_cents`` as ``last_mark``.
* Interest accrues on the cash balance over the **elapsed fractional days** since
  the last successful mark: idle cash earns DTB3; negative cash pays
  DTB3 + ``debit_spread_bps``.  Both integer-cent RHAFZ, 365-day count.

Pure-ish: the only I/O is the injected ``state_db``; the clock is always injected
as ``now``.  No network, no global singletons.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sibyl.monitoring.paper_state_db import PaperTradingStateDB
from sibyl.trading.basis.config import BasisHarvestConfig
from sibyl.trading.basis.fills import PairedFill
from sibyl.trading.basis.margin import MarginState, _round_half_away, apply_vm_sweep
from sibyl.trading.basis.planner import BasisAction, BasisPosition, BasisQuote

_log = logging.getLogger(__name__)

_YEAR_DAYS = 365.0
_BPS = 10_000.0


def _ensure_utc(dt: datetime) -> datetime:
    """Return *dt* unchanged if tz-aware; attach UTC if naive.

    DB stores TIMESTAMPTZ so loaded datetimes always carry tz-info.  This is a
    belt-and-braces guard for callers that inject a naive ``now`` (e.g. via
    ``datetime.utcnow()`` in legacy code).  UTC is the correct assumption — all
    Sibyl timestamps are UTC.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Result records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MtmReport:
    """One mark-to-market cycle result (all money integer cents)."""

    nav_cents: int
    max_dd_pct: float  # monotone peak-to-trough % over full NAV history; feeds the evidence bar
    current_dd_from_peak_pct: (
        float  # (peak − last_nav)/peak × 100, 0.0 when at peak; feeds planner 7/10 gates
    )
    daily_return: float  # nav / prev_nav − 1 (0.0 for the first point)
    spot_value_cents: int
    cash_cents: int
    marks: dict[str, int]  # settlement mark applied per root this cycle


@dataclass(frozen=True)
class RoundTrip:
    """One settled cash-and-carry round-trip (capture-ratio record)."""

    root: str
    opened_at_iso: str
    closed_at_iso: str
    realized_net_cents: int
    holding_days: int
    entry_gross_basis_bps: float
    capture_ratio: float


# ---------------------------------------------------------------------------
# BasisLedger
# ---------------------------------------------------------------------------


class BasisLedger:
    """Isolated paper sleeve: cash + margin + positions + NAV/round-trip log.

    Construct fresh with ``BasisLedger(config, state_db)`` (cash seeded to
    ``RHAFZ(sleeve_equity_usd × 100)``) or rehydrate with the ``load`` classmethod.
    """

    def __init__(self, config: BasisHarvestConfig, state_db: PaperTradingStateDB) -> None:
        self.config = config
        self.state_db = state_db
        self.initial_equity_cents: int = _round_half_away(config.sleeve_equity_usd * 100)
        self.margin = MarginState(
            cash_cents=self.initial_equity_cents,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
        )
        self.positions: dict[str, BasisPosition] = {}  # keyed by root
        self.last_mark: dict[str, int] = {}  # last settlement mark per root
        self.pnl_history: list[dict[str, Any]] = []  # [{"ts": iso, "equity_cents": int}]
        self.cost_totals: dict[str, int] = {}  # cumulative cents per LedgerLine.kind
        self.shadow_total_cents: int = 0  # cumulative spot leg-risk shadow
        # Per-root running sum of cash movements ATTRIBUTED to that root's live
        # round-trip (B4): every fill line-sum + every VM sweep (daily marks +
        # terminal/near-leg sweeps). ``close_round_trip`` reads then clears it, so
        # realized net is roll-inclusive by construction. Interest is NOT attributed
        # to a root (it is cash-level, not position-level), so it stays out.
        self.realized_components_cents: dict[str, int] = {}
        # Per-ROLL fee record (spec §3.5): {root, ts, fee_cents_total}.
        self.roll_cost_series: list[dict[str, Any]] = []
        self.round_trips: list[RoundTrip] = []
        self.last_success_iso: str | None = None
        # Consecutive ERROR-skip cycles (skipped_reason set — the cycle never
        # evaluated). Dead-man input: reset by any healthy cycle (orchestrator).
        self.error_skip_streak: int = 0
        self.fills_applied: int = 0
        self.start_time_iso: str | None = None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @classmethod
    def load(cls, config: BasisHarvestConfig, state_db: PaperTradingStateDB) -> BasisLedger:
        """Rehydrate from ``state_db``; a fresh ledger when nothing is stored."""
        ledger = cls(config, state_db)
        raw = state_db.load()
        if raw is None:
            return ledger

        ledger.initial_equity_cents = raw["initial_equity_cents"]
        extras: dict[str, Any] = raw.get("extras") or {}

        m = extras.get("margin", {})
        locked_until_iso = m.get("locked_until")
        ledger.margin = MarginState(
            cash_cents=m.get("cash_cents", raw["cash_cents"]),
            im_reserved_cents=m.get("im_reserved_cents", 0),
            vm_net_cumulative_cents=m.get("vm_net_cumulative_cents", 0),
            locked_until=datetime.fromisoformat(locked_until_iso) if locked_until_iso else None,
            locked_cents=m.get("locked_cents", 0),
        )

        ledger.positions = {}
        for prow in (raw.get("positions") or {}).values():
            ex = prow.get("extras") or {}
            ledger.positions[ex["root"]] = BasisPosition(
                root=ex["root"],
                expiry=date.fromisoformat(ex["expiry"]),
                contracts=ex["contracts"],
                spot_qty_coin=ex["spot_qty_coin"],
                entry_futures_cents=ex["entry_futures_cents"],
                entry_spot_cents=ex["entry_spot_cents"],
                entry_gross_basis_bps=ex["entry_gross_basis_bps"],
                opened_at_iso=ex["opened_at_iso"],
            )

        ledger.pnl_history = list(raw.get("pnl_history") or [])
        ledger.cost_totals = dict(extras.get("cost_totals", {}))
        ledger.shadow_total_cents = extras.get("shadow_total_cents", 0)
        ledger.realized_components_cents = dict(extras.get("realized_components_cents", {}))
        ledger.roll_cost_series = list(extras.get("roll_cost_series", []))
        ledger.round_trips = [RoundTrip(**rt) for rt in extras.get("round_trips", [])]
        ledger.last_mark = dict(extras.get("last_mark", {}))
        ledger.last_success_iso = extras.get("last_success_iso")
        # ``or 0`` coerces a stored null (legacy/hand-edited row) — a None here
        # would TypeError on the += in the orchestrator (exit 1, not 2).
        ledger.error_skip_streak = int(extras.get("error_skip_streak") or 0)
        ledger.fills_applied = extras.get("fills_applied", 0)
        ledger.start_time_iso = extras.get("start_time_iso")
        return ledger

    def save(self) -> None:
        """Persist the full sleeve state in one ``PaperTradingStateDB.save`` call."""
        realized = sum(rt.realized_net_cents for rt in self.round_trips)
        if self.pnl_history:
            last_nav = self.pnl_history[-1]["equity_cents"]
            unrealized = last_nav - self.initial_equity_cents - realized
        else:
            unrealized = 0
        winning = sum(1 for rt in self.round_trips if rt.realized_net_cents > 0)

        positions_rows = [self._position_row(pos) for pos in self.positions.values()]
        extras: dict[str, Any] = {
            "margin": {
                "cash_cents": self.margin.cash_cents,
                "im_reserved_cents": self.margin.im_reserved_cents,
                "vm_net_cumulative_cents": self.margin.vm_net_cumulative_cents,
                "locked_until": (
                    self.margin.locked_until.isoformat() if self.margin.locked_until else None
                ),
                "locked_cents": self.margin.locked_cents,
            },
            "cost_totals": dict(self.cost_totals),
            "shadow_total_cents": self.shadow_total_cents,
            "realized_components_cents": dict(self.realized_components_cents),
            "roll_cost_series": list(self.roll_cost_series),
            "round_trips": [dataclasses.asdict(rt) for rt in self.round_trips],
            "last_mark": dict(self.last_mark),
            "last_success_iso": self.last_success_iso,
            "error_skip_streak": self.error_skip_streak,
            "fills_applied": self.fills_applied,
            "start_time_iso": self.start_time_iso,
        }

        self.state_db.save(
            initial_equity_cents=self.initial_equity_cents,
            cash_cents=self.margin.cash_cents,
            realized_pnl_cents=realized,
            unrealized_pnl_cents=unrealized,
            day_start_equity_cents=self.initial_equity_cents,
            trade_count=self.fills_applied,
            winning_trades=winning,
            start_time=self.start_time_iso,
            positions=positions_rows,
            pnl_history=list(self.pnl_history),
            tracked_orders=[],
            extras=extras,
        )

    @staticmethod
    def _position_row(pos: BasisPosition) -> dict[str, Any]:
        """One ``paper_trading_positions`` row; full state lives in ``extras``."""
        return {
            "contract_id": pos.root,  # one basis position per root
            "side": "short_basis",
            "quantity": pos.contracts,
            "avg_price": pos.entry_futures_cents,
            "entry_time": pos.opened_at_iso,
            "extras": {
                "root": pos.root,
                "expiry": pos.expiry.isoformat(),
                "contracts": pos.contracts,
                "spot_qty_coin": pos.spot_qty_coin,
                "entry_futures_cents": pos.entry_futures_cents,
                "entry_spot_cents": pos.entry_spot_cents,
                "entry_gross_basis_bps": pos.entry_gross_basis_bps,
                "opened_at_iso": pos.opened_at_iso,
            },
        }

    # ------------------------------------------------------------------
    # Fills
    # ------------------------------------------------------------------

    def apply_fill(
        self,
        fill: PairedFill,
        now: datetime,
        *,
        entry_gross_basis_bps: float | None = None,
    ) -> BasisPosition | None:
        """Apply a paper fill to the sleeve.

        Cash moves by **exactly** ``sum(line.amount_cents)``.  Then, by action:

        * OPEN  — create the :class:`BasisPosition` (entry prices from the fill;
                  ``entry_gross_basis_bps`` is **required**).
        * CLOSE — sweep the **terminal** futures segment (last VM baseline → exit
                  fill) into cash via ``apply_vm_sweep`` BEFORE popping, then
                  remove and **return** the held position and drop its VM baseline.
                  Without this sweep the futures P&L accrued since the last daily
                  mark would be lost from cash on a flatten day (money-conservation
                  bug B1): the ``futures_fill`` line is ``amount_cents=0`` (marked,
                  not paid) so only VM carries the futures leg's P&L to cash.
        * ROLL  — sweep the **near-leg** futures segment (last VM baseline → near
                  close fill) into cash BEFORE resetting the baseline, then swap the
                  held position's expiry + futures entry to the far leg (spot
                  untouched) and set the VM baseline to the far fill.

        Per-kind cost totals and the shadow leg-risk total are accumulated for
        every fill.  Returns the removed position on CLOSE, else ``None``.
        """
        order = fill.order
        root = order.root

        cash_delta = sum(line.amount_cents for line in fill.lines)
        self.margin = dataclasses.replace(
            self.margin, cash_cents=self.margin.cash_cents + cash_delta
        )

        for line in fill.lines:
            self.cost_totals[line.kind] = self.cost_totals.get(line.kind, 0) + line.amount_cents
        self.shadow_total_cents += fill.leg_risk_shadow_cents

        # Attribute the fill's line-sum to this root's live round-trip (B4). The
        # OPEN spot outflow, ROLL fees, and CLOSE spot proceeds all land here; the
        # VM sweeps below add the futures leg's realized cash.
        self.realized_components_cents[root] = (
            self.realized_components_cents.get(root, 0) + cash_delta
        )

        self.fills_applied += 1
        if self.start_time_iso is None:
            self.start_time_iso = now.isoformat()

        if order.action is BasisAction.OPEN:
            if entry_gross_basis_bps is None:
                raise ValueError("apply_fill(OPEN) requires entry_gross_basis_bps")
            spec = self.config.contracts[root]
            self.positions[root] = BasisPosition(
                root=root,
                expiry=order.expiry,
                contracts=order.contracts,
                spot_qty_coin=order.contracts * spec.contract_size_coin,
                entry_futures_cents=fill.futures_price_cents,
                entry_spot_cents=fill.spot_price_cents,
                entry_gross_basis_bps=entry_gross_basis_bps,
                opened_at_iso=now.isoformat(),
            )
            return None

        if order.action is BasisAction.CLOSE:
            removed = self.positions.get(root)
            if removed is not None:
                # Terminal VM sweep (B1): capture the futures segment from the last
                # daily mark to the exit fill. Short gains when exit is below mark.
                last_mark_for_root = self.last_mark.get(root, removed.entry_futures_cents)
                terminal_vm = _round_half_away(
                    (last_mark_for_root - fill.futures_price_cents) * removed.spot_qty_coin
                )
                self.margin = apply_vm_sweep(
                    self.margin, futures_pnl_delta_cents=terminal_vm, now=now
                )
                self.realized_components_cents[root] = (
                    self.realized_components_cents.get(root, 0) + terminal_vm
                )
            # Transfer-lag lock (§3.4): spot-sale proceeds are not usable margin
            # until the modeled cross-venue settlement clears. Lock the CLOSE spot
            # proceeds for ``transfer_lag_hours``. An existing unexpired lock is
            # COARSENED — sum the cents, take the LATER of the two deadlines.
            self._lock_spot_proceeds(fill, now)
            self.positions.pop(root, None)
            self.last_mark.pop(root, None)  # drop stale VM baseline
            return removed

        if order.action is BasisAction.ROLL:
            pos = self.positions.get(root)
            if pos is None:
                # The planner never emits a ROLL without an open position.  If it
                # arrives anyway, skip ONLY the position-dependent work (near-VM
                # sweep + expiry/entry swap + VM baseline reset).  The cash delta
                # (fees) already moved at the top of apply_fill, and the roll-cost
                # record below still fires unconditionally so
                # ``sum(roll_cost_series.fee_cents_total)`` stays reconcilable with
                # the ledger's roll-fee cash (defense-in-depth, no behavior change
                # vs the shipped unconditional append).
                _log.warning(
                    "apply_fill(ROLL): no live position for %s — skipping near-VM "
                    "sweep and position swap; cash delta (fees) already applied, "
                    "roll-cost record still emitted",
                    root,
                )
            else:
                far_price = fill.far_futures_price_cents  # set by fill_pair's ROLL branch
                # Near-leg VM sweep (B1): capture the futures segment from the last
                # daily mark to the near close fill BEFORE resetting the baseline.
                # ``fill.futures_price_cents`` is the near CLOSE price on a ROLL.
                last_mark_for_root = self.last_mark.get(root, pos.entry_futures_cents)
                near_vm = _round_half_away(
                    (last_mark_for_root - fill.futures_price_cents) * pos.spot_qty_coin
                )
                self.margin = apply_vm_sweep(self.margin, futures_pnl_delta_cents=near_vm, now=now)
                self.realized_components_cents[root] = (
                    self.realized_components_cents.get(root, 0) + near_vm
                )
                self.positions[root] = dataclasses.replace(
                    pos,
                    expiry=order.roll_to_expiry or pos.expiry,
                    entry_futures_cents=far_price,
                )
                self.last_mark[root] = far_price  # new short → new VM baseline
            # Roll-cost series (spec §3.5): the explicit fee cost of this roll —
            # recorded unconditionally (even on the orphaned no-position path) so
            # the series reconciles against the ledger's roll-fee cash.
            fee_cents_total = sum(
                line.amount_cents for line in fill.lines if line.kind == "futures_fee"
            )
            self.roll_cost_series.append(
                {"root": root, "ts": now.isoformat(), "fee_cents_total": fee_cents_total}
            )
            return None

        raise ValueError(f"apply_fill: unsupported action {order.action!r}")

    def _lock_spot_proceeds(self, fill: PairedFill, now: datetime) -> None:
        """Lock a CLOSE's spot-sale proceeds for the modeled transfer lag (§3.4).

        The positive ``spot_fill`` line (cash IN from the spot sale) is excluded
        from usable margin by ``margin.stressed_headroom_cents`` until
        ``locked_until``. If a lock is already active, the cents are summed and the
        later of the two deadlines is kept — a deliberate coarsening (one lock, not
        a per-sale schedule).
        """
        proceeds = sum(line.amount_cents for line in fill.lines if line.kind == "spot_fill")
        if proceeds <= 0:
            return
        now_utc = _ensure_utc(now)
        new_deadline = now_utc + timedelta(hours=self.config.transfer_lag_hours)
        existing = self.margin.locked_until
        if existing is not None and _ensure_utc(existing) > now_utc:
            locked_cents = self.margin.locked_cents + proceeds
            locked_until = max(_ensure_utc(existing), new_deadline)
        else:
            locked_cents = proceeds
            locked_until = new_deadline
        self.margin = dataclasses.replace(
            self.margin, locked_cents=locked_cents, locked_until=locked_until
        )

    # ------------------------------------------------------------------
    # Mark-to-market
    # ------------------------------------------------------------------

    def mark_to_market(
        self,
        quotes: list[BasisQuote],
        *,
        tbill_bps: float,
        now: datetime,
    ) -> MtmReport | None:
        """Daily VM sweep + interest accrual + NAV snapshot.

        Fail-closed: returns ``None`` and mutates nothing if any held position
        lacks a matching quote or a non-``None`` ``prior_settlement_cents``.
        """
        quote_by_key = {(q.root, q.expiry): q for q in quotes}

        # 1. Fail-closed gate — validate BEFORE any mutation.
        for pos in self.positions.values():
            q = quote_by_key.get((pos.root, pos.expiry))
            if q is None or q.prior_settlement_cents is None:
                return None

        # 2. Interest base = cash held over the elapsed whole days (pre-VM).
        interest = self._accrue_interest(self.margin.cash_cents, now, tbill_bps)

        # 3. Daily VM sweep per short position; refresh the VM baseline.
        marks: dict[str, int] = {}
        for root, pos in self.positions.items():
            q = quote_by_key[(pos.root, pos.expiry)]
            settlement = q.prior_settlement_cents
            assert settlement is not None  # guaranteed by the fail-closed gate above
            last_mark = self.last_mark.get(root, pos.entry_futures_cents)
            # Short gains when the mark falls: (last_mark − settlement) × qty.
            pnl_delta = _round_half_away((last_mark - settlement) * pos.spot_qty_coin)
            self.margin = apply_vm_sweep(self.margin, futures_pnl_delta_cents=pnl_delta, now=now)
            # The daily VM is realized cash per CME mechanics — attribute it to the
            # root's live round-trip so capture is measured net of every mark (B4).
            self.realized_components_cents[root] = (
                self.realized_components_cents.get(root, 0) + pnl_delta
            )
            self.last_mark[root] = settlement
            marks[root] = settlement

        # 4. Apply accrued interest.
        if interest:
            self.margin = dataclasses.replace(
                self.margin, cash_cents=self.margin.cash_cents + interest
            )

        # 5. Clear an expired transfer lock (the ledger owns lock clearance).
        if self.margin.locked_until is not None and self.margin.locked_until <= _ensure_utc(now):
            self.margin = dataclasses.replace(self.margin, locked_cents=0, locked_until=None)

        # 6. NAV = cash + Σ spot mid value. Maintain im_reserved_cents (informational,
        #    per the review's D note) as a floor-fraction estimate off the settlement
        #    marks — no sigma is available here, so this is a conservative lower bound.
        spot_value = 0
        im_reserved = 0
        for pos in self.positions.values():
            q = quote_by_key[(pos.root, pos.expiry)]
            spot_mid = _round_half_away((q.spot_bid_cents + q.spot_ask_cents) / 2.0)
            spot_value += _round_half_away(spot_mid * pos.spot_qty_coin)
            settlement_notional = _round_half_away(marks[pos.root] * pos.spot_qty_coin)
            im_reserved += _round_half_away(settlement_notional * self.config.im_floor_fraction)
        self.margin = dataclasses.replace(self.margin, im_reserved_cents=im_reserved)
        nav = self.margin.cash_cents + spot_value

        # 7. daily_return uses the prior snapshot; then append this point.
        prev_nav = self.pnl_history[-1]["equity_cents"] if self.pnl_history else None
        daily_return = (nav / prev_nav - 1.0) if prev_nav else 0.0
        self.pnl_history.append({"ts": now.isoformat(), "equity_cents": nav})

        max_dd_pct, current_dd_from_peak_pct = self._observed_drawdown_pct()

        return MtmReport(
            nav_cents=nav,
            max_dd_pct=max_dd_pct,
            current_dd_from_peak_pct=current_dd_from_peak_pct,
            daily_return=daily_return,
            spot_value_cents=spot_value,
            cash_cents=self.margin.cash_cents,
            marks=marks,
        )

    def _accrue_interest(self, cash_cents: int, now: datetime, tbill_bps: float) -> int:
        """Integer-cent interest over the elapsed fractional days since the last mark.

        Positive cash earns DTB3; negative cash pays DTB3 + ``debit_spread_bps``.
        Zero or negative elapsed time ⇒ no accrual (same-instant re-mark guard).
        Using ``total_seconds() / 86400`` instead of ``.days`` so that marks
        arriving <24 h apart (e.g. 23 h due to scheduling drift) still accrue
        their proportional interest rather than being silently zeroed.
        """
        prev_ts = self._last_mark_ts()
        if prev_ts is None:
            return 0
        # DB stores TIMESTAMPTZ; belt-and-braces: attach UTC if caller passes naive now.
        days = (_ensure_utc(now) - prev_ts).total_seconds() / 86400.0
        if days <= 0 or cash_cents == 0:
            return 0
        if cash_cents > 0:
            return _round_half_away(cash_cents * tbill_bps / _BPS * days / _YEAR_DAYS)
        rate = tbill_bps + self.config.debit_spread_bps
        return -_round_half_away(abs(cash_cents) * rate / _BPS * days / _YEAR_DAYS)

    def _last_mark_ts(self) -> datetime | None:
        """Timestamp of the previous MTM snapshot, or ``None`` if none yet.

        Always returns a tz-aware datetime (UTC attached if the stored ISO
        string is naive) so that ``_accrue_interest`` can safely subtract it
        from an aware ``now`` without a TypeError.
        """
        if not self.pnl_history:
            return None
        return _ensure_utc(datetime.fromisoformat(self.pnl_history[-1]["ts"]))

    def _observed_drawdown_pct(self) -> tuple[float, float]:
        """Max and current peak-to-trough decline (percent of peak) over the full NAV series.

        Returns
        -------
        tuple[float, float]
            ``(max_dd_pct, current_dd_from_peak_pct)``

            *max_dd_pct* is monotone — it only ever grows; feeds the evidence bar.
            *current_dd_from_peak_pct* is ``(peak − last_nav) / peak × 100``, 0.0
            when the last NAV is at or above the running peak; feeds the planner's
            recoverable 7/10 gates.
        """
        peak: int | None = None
        max_dd = 0.0
        current_dd = 0.0
        for entry in self.pnl_history:
            nav = entry["equity_cents"]
            if peak is None or nav > peak:
                peak = nav
            if peak and peak > 0:
                dd = (peak - nav) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd
                current_dd = dd
        return max_dd, current_dd

    # ------------------------------------------------------------------
    # Round-trip capture accounting
    # ------------------------------------------------------------------

    def close_round_trip(
        self,
        pos: BasisPosition,
        *,
        holding_days: int,
        now: datetime,
    ) -> RoundTrip:
        """Record a settled round-trip's capture ratio from the ledger accumulator.

        ``capture_ratio = realized annualized net yield ÷ entry gross annualized
        basis`` — i.e. what fraction of the basis we actually captured net of all
        costs.  Realized net is READ from ``realized_components_cents[root]`` (the
        running attribution the fills + marks + terminal/near VM sweeps built up)
        and then CLEARED for the root — so capture is roll-inclusive **by
        construction** (B4), with no re-derivation formula to drift.

        Call AFTER ``apply_fill(CLOSE)`` (which adds the CLOSE lines + terminal VM
        to the accumulator and pops the position, returning it as ``pos``).
        """
        if holding_days <= 0:
            raise ValueError(f"holding_days must be positive, got {holding_days}")
        root = pos.root
        if pos.entry_gross_basis_bps <= 0:
            raise ValueError(
                f"{root}: entry_gross_basis_bps must be > 0 to define a capture ratio"
                f" (got {pos.entry_gross_basis_bps})"
            )

        entry_spot_notional = _round_half_away(pos.entry_spot_cents * pos.spot_qty_coin)
        if entry_spot_notional == 0:
            raise ValueError(f"{root}: entry spot notional rounds to 0 — capture ratio undefined")

        realized_net_cents = self.realized_components_cents.pop(root, 0)
        annualized_net_yield_bps = (
            (realized_net_cents / entry_spot_notional) * _BPS * (_YEAR_DAYS / holding_days)
        )
        capture_ratio = annualized_net_yield_bps / pos.entry_gross_basis_bps

        rt = RoundTrip(
            root=root,
            opened_at_iso=pos.opened_at_iso,
            closed_at_iso=now.isoformat(),
            realized_net_cents=realized_net_cents,
            holding_days=holding_days,
            entry_gross_basis_bps=pos.entry_gross_basis_bps,
            capture_ratio=capture_ratio,
        )
        self.round_trips.append(rt)
        return rt

    # ------------------------------------------------------------------
    # Series + tripwire accessors
    # ------------------------------------------------------------------

    def daily_returns(self) -> list[float]:
        """Consecutive-NAV returns — the PSR input series."""
        navs = [entry["equity_cents"] for entry in self.pnl_history]
        out: list[float] = []
        for prev, cur in zip(navs, navs[1:], strict=False):
            out.append(cur / prev - 1.0 if prev else 0.0)
        return out

    def get_last_success(self) -> str | None:
        """ISO timestamp of the last operator-declared successful cycle."""
        return self.last_success_iso

    def set_last_success(self, now: datetime) -> None:
        """Record a successful cycle (starvation-tripwire input)."""
        self.last_success_iso = now.isoformat()

    def current_drawdown_pct(self) -> float:
        """Pre-mark current drawdown from peak (planner/halt input)."""
        return self._observed_drawdown_pct()[1]
