"""Option Intent-Ack execution engine (Phase 3 / WS-D).

The Intent-Ack protocol: **OCaml is the brain** — it writes
``order_intent_<intent_id>.json`` (the :class:`~sibyl.ipc.message.OptionIntent`
schema, #798) and never calls a broker. **Python is the hands** — this engine
reads each intent and, *in order*, enforces the safety gates before any submit:

1. **Idempotency** — a re-read of an already-processed intent never re-executes
   (exactly-once via an :class:`IdempotencyStore`).
2. **TTL** — an intent past ``valid_until_ts`` is rejected (fail-closed: an
   unparseable TTL counts as expired).
3. **Stale-spot abort** — if the underlying moved more than ``stale_spot_bps``
   from ``spot_at_calc_cents``, abort (fail-closed: no spot ⇒ reject — never
   submit blind hoping the move was favorable).
4. **Risk** — route the intent through an injected ``risk_check`` (wired to
   ``RiskManager.check_signal`` + the multi-leg net-Greeks checker later);
   a block quarantines the intent with a reason, **never silently drops** it.

Only then are the legs submitted (limit orders at the OCaml mid, never market),
and an :class:`~sibyl.ipc.message.OptionAck` is written for OCaml to read.

The risk / spot / broker dependencies are **injected ports**, so the engine has
no hard coupling to the risk hierarchy, the canonical book, or a concrete broker
— it stacks on the #798 wire contract alone and is fully stub-testable. Wiring
the ports to ``RiskManager`` + ``book_state`` spot + a ``TradeExecutor`` (and
the OCaml writer side) is the follow-on integration step.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from sibyl.constants import IPC_BASE_DIR
from sibyl.ipc.message import (
    OptionAck,
    OptionIntent,
    OptionIntentLeg,
    option_intent_from_json,
    to_json,
)

logger = logging.getLogger(__name__)

ACK_SCHEMA_VERSION = 1
_TS_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _now_iso(now: datetime) -> str:
    return now.strftime(_TS_FMT)


# ── Ports (injected) ─────────────────────────────────────────


@dataclass(frozen=True)
class RiskVerdict:
    """Outcome of the injected risk check."""

    approved: bool
    reason: str = ""


@dataclass(frozen=True)
class LegFill:
    """Broker outcome for one leg."""

    accepted: bool
    broker_order_id: str = ""
    filled_quantity: int = 0
    reason: str = ""


#: Route an intent through the risk hierarchy (KillSwitch → … → multi-leg
#: net-Greeks). Wired to ``RiskManager.check_signal`` later.
RiskCheck = Callable[[OptionIntent], RiskVerdict]
#: Current underlying spot in cents (None if unavailable → fail-closed abort).
SpotProvider = Callable[[str], "int | None"]
#: Submit one leg as a limit order; returns the broker outcome.
BrokerSubmit = Callable[[OptionIntentLeg, OptionIntent], LegFill]


class IdempotencyStore(Protocol):
    """Records terminal intent outcomes so a re-read never double-executes."""

    def status_of(self, intent_id: str) -> str | None: ...
    def record(self, intent_id: str, status: str) -> None: ...


class InMemoryIdempotencyStore:
    """Process-local store (tests / single-run)."""

    def __init__(self) -> None:
        self._d: dict[str, str] = {}

    def status_of(self, intent_id: str) -> str | None:
        return self._d.get(intent_id)

    def record(self, intent_id: str, status: str) -> None:
        self._d[intent_id] = status


class SqliteIdempotencyStore:
    """Durable exactly-once store — survives an engine restart (plan Phase 3 §3)."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        with self._conn() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS option_intents "
                "(intent_id TEXT PRIMARY KEY, status TEXT NOT NULL, acked_at TEXT NOT NULL)"
            )

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path)

    def status_of(self, intent_id: str) -> str | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT status FROM option_intents WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        return row[0] if row else None

    def record(self, intent_id: str, status: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO option_intents (intent_id, status, acked_at) "
                "VALUES (?, ?, ?)",
                (intent_id, status, datetime.now(UTC).strftime(_TS_FMT)),
            )


@dataclass(frozen=True)
class ExecutionConfig:
    """Engine thresholds."""

    stale_spot_bps: float = 200.0  # abort if |spot_now − spot_at_calc| > 2%


def _atomic_write(target: Path, content: str) -> None:
    """tmp + os.rename — a reader never sees a torn ack."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        os.write(fd, content.encode())
        if not str(target).startswith("/tmp"):
            os.fsync(fd)
        os.close(fd)
        fd = -1
        os.rename(tmp, str(target))
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class OptionExecutionEngine:
    """Validates + executes :class:`OptionIntent`s, writing an :class:`OptionAck`."""

    def __init__(
        self,
        *,
        risk_check: RiskCheck,
        spot_provider: SpotProvider,
        broker_submit: BrokerSubmit,
        store: IdempotencyStore,
        config: ExecutionConfig | None = None,
        ipc_dir: str = IPC_BASE_DIR,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._risk_check = risk_check
        self._spot_provider = spot_provider
        self._broker_submit = broker_submit
        self._store = store
        self._config = config or ExecutionConfig()
        self._ipc_dir = Path(ipc_dir)
        self._now_fn = now_fn or (lambda: datetime.now(UTC))

    # ── core pipeline (file-free, testable) ──────────────────

    def process_intent(self, intent: OptionIntent) -> OptionAck:
        """Run the gates → execute → ack. Always returns an ack (never silent)."""
        prior = self._store.status_of(intent.intent_id)
        if prior is not None:
            # Exactly-once: already terminal — do NOT re-submit.
            logger.info(
                "intent %s already processed (%s); idempotent replay", intent.intent_id, prior
            )
            return self._ack(intent, prior, "idempotent_replay")

        now = self._now_fn()
        if self._is_expired(intent, now):
            return self._terminal(intent, "expired", "ttl_expired")

        stale = self._stale_spot_reason(intent)
        if stale is not None:
            return self._terminal(intent, "rejected", stale)

        verdict = self._risk_check(intent)
        if not verdict.approved:
            # Quarantine with a reason — never a silent drop.
            logger.warning("intent %s blocked by risk: %s", intent.intent_id, verdict.reason)
            return self._terminal(intent, "rejected", verdict.reason or "risk_blocked")

        fills = [self._broker_submit(leg, intent) for leg in intent.legs]
        return self._finalize(intent, fills)

    def _finalize(self, intent: OptionIntent, fills: list[LegFill]) -> OptionAck:
        broker_ids = [f.broker_order_id for f in fills if f.broker_order_id]
        filled = sum(f.filled_quantity for f in fills)
        total = sum(leg.quantity for leg in intent.legs)
        rejected_reasons = "; ".join(f.reason for f in fills if not f.accepted and f.reason)
        if all(f.accepted for f in fills) and filled >= total:
            status, reason = "filled", ""
        elif any(f.accepted for f in fills):
            # A partially-filled multi-leg is a real exposure asymmetry — surface
            # it loudly so the caller can hedge/unwind; never report it as clean.
            status = "partial"
            reason = rejected_reasons or "partial_fill"
            logger.warning(
                "intent %s PARTIAL (%d/%d filled): %s", intent.intent_id, filled, total, reason
            )
        else:
            status = "rejected"
            reason = rejected_reasons or "all_legs_rejected"
        return self._terminal(intent, status, reason, broker_ids, filled)

    # ── gates ────────────────────────────────────────────────

    def _is_expired(self, intent: OptionIntent, now: datetime) -> bool:
        try:
            valid_until = datetime.strptime(intent.valid_until_ts, _TS_FMT).replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return True  # unparseable TTL → fail-closed
        return now > valid_until

    def _stale_spot_reason(self, intent: OptionIntent) -> str | None:
        """``None`` if the spot is fresh enough; a reason string to abort."""
        if not intent.legs:
            return None  # nothing to price against; risk layer handles empty intents
        underlying = intent.legs[0].underlying
        spot_now = self._spot_provider(underlying)
        if spot_now is None:
            return f"stale_spot:no_spot_for_{underlying}"  # can't verify → fail-closed
        ref = intent.spot_at_calc_cents
        if ref <= 0:
            return None
        bps = abs(spot_now - ref) / ref * 10_000
        if bps > self._config.stale_spot_bps:
            return f"stale_spot:{bps:.0f}bps>{self._config.stale_spot_bps:.0f}bps"
        return None

    # ── ack construction / recording ─────────────────────────

    def _terminal(
        self,
        intent: OptionIntent,
        status: str,
        reason: str,
        broker_ids: list[str] | None = None,
        filled: int = 0,
    ) -> OptionAck:
        self._store.record(intent.intent_id, status)
        return self._ack(intent, status, reason, broker_ids or [], filled)

    def _ack(
        self,
        intent: OptionIntent,
        status: str,
        reason: str,
        broker_ids: list[str] | None = None,
        filled: int = 0,
    ) -> OptionAck:
        return OptionAck(
            schema_version=ACK_SCHEMA_VERSION,
            intent_id=intent.intent_id,
            status=status,
            broker_order_ids=broker_ids or [],
            filled_quantity=filled,
            reason=reason,
            acked_at=_now_iso(self._now_fn()),
            correlation_id=intent.correlation_id,
        )

    # ── file IPC (glob order_intent_*.json → order_ack_*.json) ─

    def process_pending(self) -> list[OptionAck]:
        """Process every ``order_intent_*.json`` in the IPC dir, writing acks.

        Intent files are **left in place** (don't delete a peer writer's files —
        DXBridge producer-id discipline); the idempotency store makes the next
        sweep a no-op. The OCaml writer reaps acked intents.
        """
        acks: list[OptionAck] = []
        for path in sorted(self._ipc_dir.glob("order_intent_*.json")):
            raw = self._read_json(path)
            if raw is None:
                continue
            try:
                intent = option_intent_from_json(raw)
            except (KeyError, ValueError, TypeError) as exc:
                logger.warning("skipping unparseable intent %s: %s", path.name, exc)
                continue
            ack = self.process_intent(intent)
            _atomic_write(self._ipc_dir / f"order_ack_{ack.intent_id}.json", to_json(ack))
            acks.append(ack)
        return acks

    @staticmethod
    def _read_json(path: Path) -> dict | None:
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        if not raw.strip():
            return None
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            logger.warning("intent file %s is corrupt; skipping", path.name)
            return None
        return obj if isinstance(obj, dict) else None
