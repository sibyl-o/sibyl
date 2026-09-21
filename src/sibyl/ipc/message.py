"""IPC message types matching OCaml lib/ipc/message.ml exactly.

Field names are 1:1 with OCaml's [@@deriving yojson] output.
All timestamps are ISO 8601 UTC strings.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

# ── Signal queue (Python writes, OCaml reads) ────────────────


@dataclass(frozen=True, slots=True)
class MLSignal:
    """ML prediction signal sent from Python to OCaml DX."""

    instrument: str
    side: str  # "BUY" / "SELL"
    confidence: float
    regime: int  # 0=bull, 1=neutral, 2=bear
    source: str  # "crypto_v11", "nfl_v3", etc.
    created_at: str  # ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class SignalQueue:
    """Wrapper matching OCaml signal_queue type.

    Audit R-P1-2: ``correlation_id`` is optional and propagates the
    request-scoped trace ID across the Python↔OCaml bridge so an operator
    can grep one ID across both sides — see :mod:`sibyl.ipc.bridge` for
    the contextvar-driven injection path. Backwards-compatible: older
    OCaml writers that don't emit the field still parse cleanly here
    (default None), and the JSON envelope omits it via ``_strip_none``.
    """

    signals: list[MLSignal]
    updated_at: str
    correlation_id: str | None = None


# ── Option execution intent / ack (Intent-Ack protocol) ──────
# OCaml is the brain (writes order_intent_<intent_id>.json, never calls a
# broker); Python is the hands (validates ADR-002/014 + the risk ladder,
# executes, writes an OptionAck). The shared wire contract is defined ONCE here
# and mirrored 1:1 in ocaml/lib/ipc/message.ml — a cross-language parity test
# pins the two together so the OptionsSignal/MLSignal-style drift can't recur.
# Schema-version registration in schema_versions.{py,ml} + the file IPC land
# with the OCaml consumer that reads/writes these messages (Phase 3 next PR).


@dataclass(frozen=True, slots=True)
class OptionIntentLeg:
    """One leg of a multi-leg option execution intent. All money integer cents.

    ``limit_price_cents`` is the OCaml-computed mid — intents are submitted as
    limit orders with a short TTL, never market (plan Phase 3 §3).
    """

    symbol: str  # OCC symbol, e.g. "AAPL250620C00150000"
    underlying: str
    option_type: str  # "call" / "put"
    strike_cents: int
    expiry: str  # ISO date
    side: str  # "BUY" / "SELL"
    quantity: int  # contracts
    limit_price_cents: int


@dataclass(frozen=True, slots=True)
class OptionIntent:
    """OCaml → Python option execution intent (Intent-Ack protocol).

    Versioned, idempotent, and **book-anchored**: ``book_sequence`` is the
    ``BookState.sequence`` the intent was computed against and
    ``spot_at_calc_cents`` the underlying spot at that moment, so Python aborts
    a **stale-spot** intent (``|spot_now − spot_at_calc| > ε``) or an expired one
    (``now > valid_until_ts``) *before* any broker submit. ``idempotency_key``
    makes a re-read of the same intent file exactly-once. ``leg_group_id`` ties
    the legs into one net-Greeks exposure unit (the correlated-bet trap,
    options edition).
    """

    schema_version: int
    intent_id: str  # uuid — the order_intent_<intent_id>.json key
    idempotency_key: str  # stable across retries → exactly-once execution
    leg_group_id: str
    legs: list[OptionIntentLeg]
    book_sequence: int  # BookState.sequence the intent was computed against
    spot_at_calc_cents: int  # underlying spot at calc → stale-spot abort
    valid_until_ts: str  # ISO — reject if now > valid_until (TTL)
    created_at: str  # ISO
    source: str = ""  # which OCaml strategy emitted it
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class OptionAck:
    """Python → OCaml acknowledgement of an :class:`OptionIntent`.

    ``status`` ∈ {accepted, rejected, filled, partial, expired}. ``reason`` is
    the rejection/abort explanation ("" on success) — Intent-Ack never silently
    drops an intent.
    """

    schema_version: int
    intent_id: str  # echoes the intent
    status: str
    broker_order_ids: list[str]
    filled_quantity: int  # contracts filled across all legs (0 if none)
    reason: str
    acked_at: str  # ISO
    correlation_id: str | None = None


# ── Position ledger (OCaml writes, Python reads) ─────────────


@dataclass(frozen=True, slots=True)
class PositionEntry:
    """Single derivative position from OCaml DX.

    ``asset_class`` is optional (added in v2 of the positions schema)
    so older OCaml writers that don't emit the field still parse cleanly.
    Python writers (the Alpaca/Public/etc. reconcilers) populate it with
    the broker-native string ("us_equity", "us_option", "crypto", ...)
    so the OCaml-side Greeks/deep-hedger consumers can route by exposure
    type even when the underlying instrument string doesn't disambiguate.
    """

    instrument: str
    quantity: int
    avg_price_cents: int
    delta: float
    updated_at: str
    asset_class: str | None = None


@dataclass(frozen=True, slots=True)
class PositionLedger:
    """Full position state from OCaml DX.

    Audit R-P1-2: ``correlation_id`` propagates the request trace ID
    across the bridge. See :class:`SignalQueue` for the rationale.
    """

    positions: list[PositionEntry]
    total_equity_cents: int
    net_delta: float
    updated_at: str
    source: str  # "dx" or "sibyl"
    correlation_id: str | None = None


# ── Halt sentinel (bidirectional) ─────────────────────────────


@dataclass(frozen=True, slots=True)
class HaltState:
    """Cross-system emergency stop.

    Audit R-P1-2: ``correlation_id`` propagates the originating trip
    trace ID so a halt that flowed from a Python-side ``KillSwitch._trigger``
    can be correlated with the OCaml-side observer (and vice versa).
    """

    halted: bool
    reason: str
    source: str  # "dx" or "sibyl"
    halted_at: str
    correlation_id: str | None = None


# ── Heartbeat (bidirectional, fields optional) ────────────────


@dataclass(slots=True)
class Heartbeat:
    """Liveness heartbeat. Fields are optional (omitted when None in OCaml).

    Audit R-P1-2: ``correlation_id`` lets an operator who's investigating
    a stale heartbeat trace the originating health-check across both
    sides of the bridge.
    """

    dx_last_seen: str | None = None
    sibyl_last_seen: str | None = None
    correlation_id: str | None = None


# ── Regime state (Python writes, OCaml reads) ────────────────


@dataclass(frozen=True, slots=True)
class RegimeIPC:
    """HMM regime state for OCaml's regime router.

    Audit R-P1-2: ``correlation_id`` ties a regime publication back to
    the upstream HMM forward-pass that produced it.
    """

    direction: int  # 0=bull, 1=neutral, 2=bear
    direction_probs: list[float]  # [P(bull), P(neutral), P(bear)]
    realized_vol_24h: float
    updated_at: str
    source: str  # "hmm_v1", etc.
    correlation_id: str | None = None


# ── Vol regime (OCaml writes, Python reads) ──────────────────


@dataclass(frozen=True, slots=True)
class VolRegimeIPC:
    """High-freq vol regime from OCaml DX (2-min Deribit tick mid-prices).

    Audit R-P1-2: ``correlation_id`` ties a vol-regime publication to the
    OCaml-side computation context that produced it.
    """

    vol_regime: str  # "low", "medium", "high"
    vol_percentile: float  # 0.0-1.0
    updated_at: str  # ISO 8601 UTC
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class PnlAttributionIPC:
    """Greeks-decomposed P&L attribution from OCaml DX (trading/pnl_attribution.ml).

    A book-level P&L feature for Python ML: how much of the P&L is theta-carry
    vs directional (delta/gamma) vs vol (vega)? All values in cents.
    """

    date: str
    total_pnl_cents: int
    delta_pnl_cents: int
    gamma_pnl_cents: int
    theta_pnl_cents: int
    vega_pnl_cents: int
    residual_cents: int
    cumulative_delta_cents: int
    cumulative_gamma_cents: int
    cumulative_theta_cents: int
    cumulative_vega_cents: int
    n_days: int
    updated_at: str


# ── Contract edges (Python writes, OCaml reads) ──────────────


@dataclass(frozen=True, slots=True)
class ContractEdge:
    """A single contract edge for OCaml's EdgeHarvester strategy."""

    contract_id: str  # "KXBTC-260315-T95000"
    domain: str  # "crypto", "economics"
    exchange: str  # "kalshi" or "polymarket"
    model_prob_cents: int  # 1-99
    market_mid_cents: int
    yes_bid_cents: int
    yes_ask_cents: int
    gross_edge_cents: int  # signed: positive = buy YES
    rt_cost_cents: int
    net_edge_cents: int  # |gross| - rt_cost
    kelly_fraction: float  # pre-capped
    confidence: float
    model_source: str  # "crypto_v11", etc.
    volume_24h: int
    open_interest: int


@dataclass(frozen=True, slots=True)
class EdgeQueue:
    """Batch of contract edges for OCaml consumption."""

    edges: list[ContractEdge]
    updated_at: str
    scan_cycle: int
    generated_at_epoch: float = 0.0  # Unix epoch seconds for staleness checks


# ── Arb opportunities (Python writes, OCaml reads) ──────────


@dataclass(frozen=True, slots=True)
class ArbOpportunity:
    """Cross-exchange arbitrage opportunity."""

    pair_id: str
    kalshi_ticker: str
    polymarket_token_id: str
    kalshi_yes_bid: int
    kalshi_yes_ask: int
    poly_yes_bid: int
    poly_yes_ask: int
    direction: str  # "buy_kalshi_sell_poly" or inverse
    gross_arb_cents: int
    net_arb_cents: int  # after both exchanges' costs
    max_quantity: int


@dataclass(frozen=True, slots=True)
class ArbQueue:
    """Batch of arb opportunities for OCaml consumption."""

    opportunities: list[ArbOpportunity]
    updated_at: str
    scan_cycle: int


# ── Festina conviction (Python writes, OCaml reads) ─────────
#
# ADR-002: OCaml DX is a Greeks library for overlays on Festina's
# HOLD conviction set — not an autonomous CSP engine. Festina writes
# this IPC after each execute() call so the OCaml CSP strategy knows
# which tickers are cleared for put-selling (sector cap + cardinality
# + min_conviction already applied by the Python allocator).


@dataclass(frozen=True, slots=True)
class FestinaConviction:
    """One ticker's conviction snapshot for OCaml strategy gating.

    Only HOLD/WATCH verdicts are written — TRIM/EXIT tickers are
    never in this IPC, so CSP cannot accidentally sell puts on a
    name Festina wants to exit.
    """

    ticker: str
    verdict: str  # "HOLD" | "WATCH" — TRIM/EXIT are not written
    composite: float  # Conviction composite ∈ [-1, 1]
    target_weight: float  # Allocator's target fraction (0..max_position)
    sector: str  # GICS sector ("Information Technology", etc.) or "_unmapped"


@dataclass(frozen=True, slots=True)
class FestinaConvictionQueue:
    """Batch of Festina convictions for OCaml consumption.

    `run_id` lets OCaml detect fresh runs and log when they rotate.
    `max_age_hours` is an advisory staleness threshold the reader uses.

    `updated_at` is stamped at WRITE time, so it ages the WRITE, not the
    decision. Any writer — including a stray one — therefore produces a
    "fresh" file, which is how a four-month-old ``run_id=9`` allocation wore a
    three-hour-old timestamp past a 168h staleness guard for weeks (#2249).
    `run_at` carries the allocation's OWN ``festina_runs.run_at`` so the reader
    can age the DECISION. Empty string means "the writer did not know", which
    the OCaml reader treats as stale (fail closed).
    """

    tickers: list[FestinaConviction]
    run_id: int
    updated_at: str
    run_at: str = ""


# ── Vol arb status (OCaml writes, Python reads) ─────────────


@dataclass(frozen=True, slots=True)
class VolArbIPC:
    """SVI fitter z-scores showing market IV vs fitted surface dislocation."""

    mean_zscore: float  # avg |z-score| across strikes
    net_skew: float  # signed skew direction
    n_expiries: int  # number of expiries in fit
    updated_at: str  # ISO 8601 UTC


# ── Order proxy (OCaml writes request, Python reads + executes) ─


@dataclass(frozen=True, slots=True)
class OrderLeg:
    """Single leg of a multi-leg options order."""

    symbol: str  # OCC symbol (e.g. "AAPL260620C00200000")
    side: str  # "BUY" / "SELL"
    quantity: int
    limit_price_cents: int


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """Options order request from OCaml → Python proxy."""

    request_id: str  # unique ID for request/response matching
    underlying: str  # e.g. "AAPL"
    strategy: str  # "covered_call" | "csp" | "vrp" | "iron_condor" | "protective_put"
    order_type: str  # "limit" | "market"
    legs: list[OrderLeg]  # 1 leg = single, 2+ = multi-leg
    created_at: str  # ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class OrderResponse:
    """Execution result from Python proxy → OCaml."""

    request_id: str
    status: str  # "filled" | "partial" | "rejected" | "error"
    order_id: str  # exchange order ID
    fill_price_cents: int
    filled_quantity: int
    error_message: str
    responded_at: str  # ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class GreeksRequest:
    """Greeks computation request from Python → OCaml."""

    request_id: str
    underlying: str
    spot_price_cents: int
    contracts: list[dict]  # [{symbol, strike, expiry, option_type}]
    created_at: str


@dataclass(frozen=True, slots=True)
class GreeksResponse:
    """Greeks computation response from OCaml → Python."""

    request_id: str
    greeks: list[dict]  # [{symbol, delta, gamma, vega, theta, rho, iv}]
    svi_params: dict | None  # SVI surface params if fitted
    responded_at: str


# ── Options market data (Python writes, OCaml reads) ──────────


@dataclass(frozen=True, slots=True)
class OptionChainGreek:
    """Per-strike Greeks snapshot from a broker (currently IBKR).

    Added 2026-05-09 (Phase 8 of ADR-004 fan-out): replaces the
    aggregate IV/GEX-only data flow with per-strike Greeks the OCaml
    covered_call / iron_condor strategies need for Israelov strike
    selection. NaN for any greek the broker could not compute.
    """

    expiry: str  # YYYYMMDD
    strike: float
    right: str  # 'C' or 'P'
    bid: float
    ask: float
    last: float
    iv: float
    delta: float
    gamma: float
    vega: float
    theta: float


@dataclass(frozen=True, slots=True)
class OptionsMarketData:
    """Per-ticker options context for OCaml strategy decisions."""

    ticker: str
    spot_price_cents: int
    iv_30d: float
    rv_30d: float
    iv_rank: float  # 0-100
    iv_rv_spread: float
    gex_sign: int  # +1 = vol suppression, -1 = trending
    gex_zscore: float
    max_pain_cents: int
    si_float_pct: float
    squeeze_score: float
    pc_ratio: float
    inst_net_buying: float
    insider_conviction: float
    analyst_consensus: float
    seasonal_return: float
    dcf_upside: float
    conviction: float  # ML model conviction 0-1
    shares_held: int
    updated_at: str
    # Per-strike chain Greeks from IBKR (Phase 8 / ADR-004). Empty list
    # when IBKR Gateway is unavailable or the writer wasn't configured
    # with an IBKR client. OCaml strategies fall back to the aggregate
    # iv_30d / gex fields when this is empty.
    chain_greeks: tuple[OptionChainGreek, ...] = ()


@dataclass(frozen=True, slots=True)
class OptionsMarketDataQueue:
    """Per-ticker options data for all portfolio tickers."""

    tickers: list[OptionsMarketData]
    updated_at: str


# ── Portfolio Greeks (OCaml writes, Python dashboard reads) ──


@dataclass(frozen=True, slots=True)
class PortfolioGreeksIPC:
    """Book-level Greeks snapshot published by the OCaml coordinator."""

    net_delta: float
    net_gamma: float
    net_vega: float
    net_theta: float
    n_options_positions: int
    n_equity_positions: int
    updated_at: str


# ── Earnings calendar (Python writes, OCaml reads) ──────────────


@dataclass(frozen=True, slots=True)
class EarningsEntry:
    ticker: str
    date: str  # "2026-04-28"
    time: str  # "bmo" | "amc"
    eps_estimate: float | None = None
    revenue_estimate: float | None = None


@dataclass(frozen=True, slots=True)
class EarningsCalendarIPC:
    earnings: list[EarningsEntry]
    n_upcoming: int
    updated_at: str


# ── Options chain (Python writes, OCaml reads) ──────────────────


@dataclass(frozen=True, slots=True)
class OptionsChainContract:
    """Single option contract snapshot."""

    occ_symbol: str
    underlying: str
    strike: float
    expiry: str  # ISO date "2026-05-08"
    contract_type: str  # "call" | "put" — JSON key is "type" in OCaml
    bid: float
    ask: float
    last: float
    volume: int
    oi: int
    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float


@dataclass(frozen=True, slots=True)
class OptionsChainTicker:
    underlying: str
    contracts: list[OptionsChainContract]


@dataclass(frozen=True, slots=True)
class OptionsChainQueue:
    tickers: list[OptionsChainTicker]
    total_contracts: int
    updated_at: str


# ── Leader signals (Python writes, OCaml reads for copy trader) ──


@dataclass(frozen=True, slots=True)
class LeaderSignal:
    """Signal from a leader wallet to the copy-trade executor."""

    contract_id: str
    action: str  # "enter" | "exit"
    side: str  # "YES" | "NO"
    leader_id: str
    leader_score: float
    conviction: float
    timestamp: str


@dataclass(frozen=True, slots=True)
class LeaderSignalQueue:
    signals: list[LeaderSignal]
    updated_at: str


# ── Serialization helpers ─────────────────────────────────────


def to_json(obj: Any) -> str:
    """Serialize dataclass to JSON string matching OCaml yojson output."""
    d = asdict(obj)
    # OCaml's [@yojson.option] omits None fields entirely (not null)
    d = _strip_none(d)
    return json.dumps(d, separators=(",", ":"))


def _strip_none(d: dict) -> dict:
    """Remove None values to match OCaml's [@yojson.option] behavior."""
    return {k: v for k, v in d.items() if v is not None}


def signal_queue_from_json(data: dict) -> SignalQueue:
    """Parse signal_queue JSON dict."""
    signals = [MLSignal(**s) for s in data["signals"]]
    return SignalQueue(
        signals=signals,
        updated_at=data["updated_at"],
        correlation_id=data.get("correlation_id"),
    )


def option_intent_from_json(data: dict) -> OptionIntent:
    """Parse an OptionIntent JSON dict (field-whitelisted, optional-tolerant).

    Whitelists known fields on each leg + the intent so a forward OCaml writer
    that adds a field doesn't TypeError here, and a missing optional
    (``source``/``correlation_id``) parses cleanly.
    """
    legs = [
        OptionIntentLeg(
            symbol=leg["symbol"],
            underlying=leg["underlying"],
            option_type=leg["option_type"],
            strike_cents=leg["strike_cents"],
            expiry=leg["expiry"],
            side=leg["side"],
            quantity=leg["quantity"],
            limit_price_cents=leg["limit_price_cents"],
        )
        for leg in data["legs"]
    ]
    return OptionIntent(
        schema_version=data["schema_version"],
        intent_id=data["intent_id"],
        idempotency_key=data["idempotency_key"],
        leg_group_id=data["leg_group_id"],
        legs=legs,
        book_sequence=data["book_sequence"],
        spot_at_calc_cents=data["spot_at_calc_cents"],
        valid_until_ts=data["valid_until_ts"],
        created_at=data["created_at"],
        source=data.get("source", ""),
        correlation_id=data.get("correlation_id"),
    )


def option_ack_from_json(data: dict) -> OptionAck:
    """Parse an OptionAck JSON dict (field-whitelisted, optional-tolerant)."""
    return OptionAck(
        schema_version=data["schema_version"],
        intent_id=data["intent_id"],
        status=data["status"],
        broker_order_ids=list(data["broker_order_ids"]),
        filled_quantity=data["filled_quantity"],
        reason=data["reason"],
        acked_at=data["acked_at"],
        correlation_id=data.get("correlation_id"),
    )


def position_ledger_from_json(data: dict) -> PositionLedger:
    """Parse position_ledger JSON dict.

    Uses an explicit field whitelist on each PositionEntry so older
    OCaml v1 payloads (no asset_class) parse cleanly via the dataclass
    default, and so any future fields added by OCaml that Python
    doesn't yet know about don't TypeError on construction.
    """
    positions = [
        PositionEntry(
            instrument=p["instrument"],
            quantity=p["quantity"],
            avg_price_cents=p["avg_price_cents"],
            delta=p["delta"],
            updated_at=p["updated_at"],
            asset_class=p.get("asset_class"),
        )
        for p in data["positions"]
    ]
    return PositionLedger(
        positions=positions,
        total_equity_cents=data["total_equity_cents"],
        net_delta=data["net_delta"],
        updated_at=data["updated_at"],
        source=data["source"],
        correlation_id=data.get("correlation_id"),
    )


def halt_state_from_json(data: dict) -> HaltState:
    """Parse halt_state JSON dict."""
    return HaltState(
        halted=data["halted"],
        reason=data["reason"],
        source=data["source"],
        halted_at=data["halted_at"],
        correlation_id=data.get("correlation_id"),
    )


def heartbeat_from_json(data: dict) -> Heartbeat:
    """Parse heartbeat JSON dict. Handles missing optional fields."""
    return Heartbeat(
        dx_last_seen=data.get("dx_last_seen"),
        sibyl_last_seen=data.get("sibyl_last_seen"),
        correlation_id=data.get("correlation_id"),
    )


def regime_ipc_from_json(data: dict) -> RegimeIPC:
    """Parse regime_ipc JSON dict."""
    return RegimeIPC(
        direction=data["direction"],
        direction_probs=data["direction_probs"],
        realized_vol_24h=data["realized_vol_24h"],
        updated_at=data["updated_at"],
        source=data["source"],
        correlation_id=data.get("correlation_id"),
    )


def vol_regime_ipc_from_json(data: dict) -> VolRegimeIPC:
    """Parse vol_regime_ipc JSON dict."""
    return VolRegimeIPC(
        vol_regime=data["vol_regime"],
        vol_percentile=float(data["vol_percentile"]),
        updated_at=data["updated_at"],
        correlation_id=data.get("correlation_id"),
    )


def pnl_attribution_ipc_from_json(data: dict) -> PnlAttributionIPC:
    """Parse pnl_attribution_ipc JSON dict."""
    return PnlAttributionIPC(
        date=data["date"],
        total_pnl_cents=int(data["total_pnl_cents"]),
        delta_pnl_cents=int(data["delta_pnl_cents"]),
        gamma_pnl_cents=int(data["gamma_pnl_cents"]),
        theta_pnl_cents=int(data["theta_pnl_cents"]),
        vega_pnl_cents=int(data["vega_pnl_cents"]),
        residual_cents=int(data["residual_cents"]),
        cumulative_delta_cents=int(data["cumulative_delta_cents"]),
        cumulative_gamma_cents=int(data["cumulative_gamma_cents"]),
        cumulative_theta_cents=int(data["cumulative_theta_cents"]),
        cumulative_vega_cents=int(data["cumulative_vega_cents"]),
        n_days=int(data["n_days"]),
        updated_at=data["updated_at"],
    )


def vol_arb_ipc_from_json(data: dict) -> VolArbIPC:
    """Parse vol_arb_ipc JSON dict."""
    return VolArbIPC(
        mean_zscore=float(data["mean_zscore"]),
        net_skew=float(data["net_skew"]),
        n_expiries=int(data["n_expiries"]),
        updated_at=data["updated_at"],
    )


def edge_queue_from_json(data: dict) -> EdgeQueue:
    """Parse edge_queue JSON dict."""
    edges = [ContractEdge(**e) for e in data["edges"]]
    return EdgeQueue(
        edges=edges,
        updated_at=data["updated_at"],
        scan_cycle=data["scan_cycle"],
    )


def arb_queue_from_json(data: dict) -> ArbQueue:
    """Parse arb_queue JSON dict."""
    opps = [ArbOpportunity(**o) for o in data["opportunities"]]
    return ArbQueue(
        opportunities=opps,
        updated_at=data["updated_at"],
        scan_cycle=data["scan_cycle"],
    )


def festina_conviction_queue_from_json(data: dict) -> FestinaConvictionQueue:
    """Parse festina_conviction queue JSON dict.

    Extracts known fields explicitly rather than `FestinaConviction(**t)`
    — the latter raises TypeError if OCaml ever adds a new field to the
    yojson record, breaking the Python side on a unilateral OCaml
    extension. Explicit extraction is forward-compatible.
    """
    tickers = [
        FestinaConviction(
            ticker=t["ticker"],
            verdict=t["verdict"],
            composite=float(t["composite"]),
            target_weight=float(t["target_weight"]),
            sector=t["sector"],
        )
        for t in data.get("tickers") or []
    ]
    return FestinaConvictionQueue(
        tickers=tickers,
        run_id=int(data["run_id"]),
        updated_at=data["updated_at"],
        # Tolerant: a file written before #2249 has no run_at. "" means
        # unknown, which every reader must treat as stale.
        run_at=str(data.get("run_at") or ""),
    )


def order_request_from_json(data: dict) -> OrderRequest:
    """Parse order_request JSON dict from OCaml."""
    legs = [OrderLeg(**leg) for leg in data.get("legs", [])]
    return OrderRequest(
        request_id=data["request_id"],
        underlying=data["underlying"],
        strategy=data["strategy"],
        order_type=data["order_type"],
        legs=legs,
        created_at=data["created_at"],
    )


def order_response_from_json(data: dict) -> OrderResponse:
    """Parse order_response JSON dict."""
    return OrderResponse(
        request_id=data["request_id"],
        status=data["status"],
        order_id=data.get("order_id", ""),
        fill_price_cents=data.get("fill_price_cents", 0),
        filled_quantity=data.get("filled_quantity", 0),
        error_message=data.get("error_message", ""),
        responded_at=data["responded_at"],
    )


def greeks_request_from_json(data: dict) -> GreeksRequest:
    """Parse greeks_request JSON dict from Python."""
    return GreeksRequest(
        request_id=data["request_id"],
        underlying=data["underlying"],
        spot_price_cents=data["spot_price_cents"],
        contracts=data.get("contracts", []),
        created_at=data["created_at"],
    )


def greeks_response_from_json(data: dict) -> GreeksResponse:
    """Parse greeks_response JSON dict from OCaml."""
    return GreeksResponse(
        request_id=data["request_id"],
        greeks=data.get("greeks", []),
        svi_params=data.get("svi_params"),
        responded_at=data["responded_at"],
    )


def portfolio_greeks_from_json(data: dict) -> PortfolioGreeksIPC:
    """Parse portfolio_greeks_ipc JSON dict written by OCaml coordinator."""
    return PortfolioGreeksIPC(
        net_delta=float(data.get("net_delta", 0.0)),
        net_gamma=float(data.get("net_gamma", 0.0)),
        net_vega=float(data.get("net_vega", 0.0)),
        net_theta=float(data.get("net_theta", 0.0)),
        n_options_positions=int(data.get("n_options_positions", 0)),
        n_equity_positions=int(data.get("n_equity_positions", 0)),
        updated_at=data.get("updated_at", ""),
    )


def earnings_calendar_from_json(data: dict) -> EarningsCalendarIPC:
    """Parse earnings_calendar_ipc JSON dict."""
    entries = [
        EarningsEntry(
            ticker=e["ticker"],
            date=e["date"],
            time=e.get("time", ""),
            eps_estimate=e.get("eps_estimate"),
            revenue_estimate=e.get("revenue_estimate"),
        )
        for e in data.get("earnings", [])
    ]
    return EarningsCalendarIPC(
        earnings=entries,
        n_upcoming=int(data.get("n_upcoming", len(entries))),
        updated_at=data.get("updated_at", ""),
    )


def options_chain_from_json(data: dict) -> OptionsChainQueue:
    """Parse options_chain_queue JSON dict.

    OCaml uses the JSON field 'type' for contract_type — preserve that mapping.
    """
    tickers = []
    for td in data.get("tickers", []):
        contracts = [
            OptionsChainContract(
                occ_symbol=c["occ_symbol"],
                underlying=c["underlying"],
                strike=float(c["strike"]),
                expiry=c["expiry"],
                contract_type=c.get("type") or c.get("contract_type", ""),
                bid=float(c.get("bid", 0.0)),
                ask=float(c.get("ask", 0.0)),
                last=float(c.get("last", 0.0)),
                volume=int(c.get("volume", 0)),
                oi=int(c.get("oi", 0)),
                iv=float(c.get("iv", 0.0)),
                delta=float(c.get("delta", 0.0)),
                gamma=float(c.get("gamma", 0.0)),
                theta=float(c.get("theta", 0.0)),
                vega=float(c.get("vega", 0.0)),
            )
            for c in td.get("contracts", [])
        ]
        tickers.append(OptionsChainTicker(underlying=td["underlying"], contracts=contracts))
    return OptionsChainQueue(
        tickers=tickers,
        total_contracts=int(data.get("total_contracts", sum(len(t.contracts) for t in tickers))),
        updated_at=data.get("updated_at", ""),
    )


def leader_signals_from_json(data: dict) -> LeaderSignalQueue:
    """Parse leader_signal_queue JSON dict."""
    signals = [LeaderSignal(**s) for s in data.get("signals", [])]
    return LeaderSignalQueue(signals=signals, updated_at=data.get("updated_at", ""))
