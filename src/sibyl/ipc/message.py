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
    """Wrapper matching OCaml signal_queue type."""

    signals: list[MLSignal]
    updated_at: str


# ── Position ledger (OCaml writes, Python reads) ─────────────


@dataclass(frozen=True, slots=True)
class PositionEntry:
    """Single derivative position from OCaml DX."""

    instrument: str
    quantity: int
    avg_price_cents: int
    delta: float
    updated_at: str


@dataclass(frozen=True, slots=True)
class PositionLedger:
    """Full position state from OCaml DX."""

    positions: list[PositionEntry]
    total_equity_cents: int
    net_delta: float
    updated_at: str
    source: str  # "dx" or "sibyl"


# ── Halt sentinel (bidirectional) ─────────────────────────────


@dataclass(frozen=True, slots=True)
class HaltState:
    """Cross-system emergency stop."""

    halted: bool
    reason: str
    source: str  # "dx" or "sibyl"
    halted_at: str


# ── Heartbeat (bidirectional, fields optional) ────────────────


@dataclass(slots=True)
class Heartbeat:
    """Liveness heartbeat. Fields are optional (omitted when None in OCaml)."""

    dx_last_seen: str | None = None
    sibyl_last_seen: str | None = None


# ── Regime state (Python writes, OCaml reads) ────────────────


@dataclass(frozen=True, slots=True)
class RegimeIPC:
    """HMM regime state for OCaml's regime router."""

    direction: int  # 0=bull, 1=neutral, 2=bear
    direction_probs: list[float]  # [P(bull), P(neutral), P(bear)]
    realized_vol_24h: float
    updated_at: str
    source: str  # "hmm_v1", etc.


# ── Vol regime (OCaml writes, Python reads) ──────────────────


@dataclass(frozen=True, slots=True)
class VolRegimeIPC:
    """High-freq vol regime from OCaml DX (2-min Deribit tick mid-prices)."""

    vol_regime: str  # "low", "medium", "high"
    vol_percentile: float  # 0.0-1.0
    updated_at: str  # ISO 8601 UTC


# ── Vol arb status (OCaml writes, Python reads) ─────────────


@dataclass(frozen=True, slots=True)
class VolArbIPC:
    """SVI fitter z-scores showing market IV vs fitted surface dislocation."""

    mean_zscore: float  # avg |z-score| across strikes
    net_skew: float  # signed skew direction
    n_expiries: int  # number of expiries in fit
    updated_at: str  # ISO 8601 UTC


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
    return SignalQueue(signals=signals, updated_at=data["updated_at"])


def position_ledger_from_json(data: dict) -> PositionLedger:
    """Parse position_ledger JSON dict."""
    positions = [PositionEntry(**p) for p in data["positions"]]
    return PositionLedger(
        positions=positions,
        total_equity_cents=data["total_equity_cents"],
        net_delta=data["net_delta"],
        updated_at=data["updated_at"],
        source=data["source"],
    )


def halt_state_from_json(data: dict) -> HaltState:
    """Parse halt_state JSON dict."""
    return HaltState(**data)


def heartbeat_from_json(data: dict) -> Heartbeat:
    """Parse heartbeat JSON dict. Handles missing optional fields."""
    return Heartbeat(
        dx_last_seen=data.get("dx_last_seen"),
        sibyl_last_seen=data.get("sibyl_last_seen"),
    )


def regime_ipc_from_json(data: dict) -> RegimeIPC:
    """Parse regime_ipc JSON dict."""
    return RegimeIPC(**data)


def vol_regime_ipc_from_json(data: dict) -> VolRegimeIPC:
    """Parse vol_regime_ipc JSON dict."""
    return VolRegimeIPC(
        vol_regime=data["vol_regime"],
        vol_percentile=float(data["vol_percentile"]),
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
