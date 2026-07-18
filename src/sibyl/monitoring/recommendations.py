"""Trade-recommendation pipeline: Sibyl → Slack → operator CLI → broker.

Per the hail-mary research consensus (2026-04-24), Sibyl should NOT run
fully autonomous in a taxable account. Instead:
  1. Strategy modules (Track A funding-harvest, Track B put-write, etc.)
     generate TradeRecommendation records.
  2. This module posts each recommendation to Slack with a unique
     request_id + rich context (reason, sizing, confidence, kill-switches).
  3. Recommendations are persisted to a local JSONL queue under
     ``data/recommendations/pending.jsonl`` with a status field.
  4. Operator reviews in Slack. Runs:
        sibyl rec approve <req_id>     # fills via broker
        sibyl rec reject  <req_id> [reason]
        sibyl rec list                  # shows pending
        sibyl rec status                # counts by status
  5. Approved orders route through the existing broker-client abstraction
     (Alpaca paper, Public.com live, IBKR, Kraken spot, Bybit perp).

No webhook receiver needed — approvals are CLI-driven, so the pipeline
is simple and fully under operator control. This matches the operator's
stated preference: Slack recs → operator confirms → fills happen.
Paper-only until live trust is earned.

Design choices
--------------
- **Persistence = JSONL queue**, same pattern as OrderLedger. Crash-safe,
  grep-able, fcntl-locked.
- **Status transitions**: ``pending`` → (``approved`` → ``filled`` | ``failed``) |
  ``rejected`` | ``expired`` (auto-stamped if older than TTL).
- **Idempotency**: request_id is the primary key. Re-approving an
  already-approved rec is a no-op.
- **TTL**: recommendations expire after ``ttl_hours`` (default 24h) —
  stale-price and stale-conviction risk. Expired recs log + drop.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)


def _default_queue_dir() -> Path:
    """Resolve the rec queue path robustly against the operator's cwd.

    Precedence:
      1. ``SIBYL_DATA_DIR`` env var + ``/recommendations``.
      2. Walk up from this module until we find ``pyproject.toml`` (repo root).
      3. Fallback: ``Path.cwd() / "data/recommendations"``.

    Prior behavior used a bare relative path, which silently broke when
    the operator ran ``sibyl rec show`` from ``~`` instead of the repo
    root (found 2026-04-24 during Slack-rec verification).
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "recommendations"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "recommendations"
        cur = cur.parent
    return Path.cwd() / "data" / "recommendations"


DEFAULT_QUEUE_DIR = _default_queue_dir()
DEFAULT_TTL_HOURS = 24.0

RecStatus = Literal["pending", "approved", "rejected", "filled", "failed", "expired"]


@dataclass
class TradeRecommendation:
    """A single proposed trade + context for operator review.

    Created by a strategy module (funding_harvest, put_write, festina,
    etc.). Serializable to JSON for both Slack display and disk
    persistence.
    """

    request_id: str  # unique, stable across posts
    strategy: str  # "funding_harvest" | "put_write" | "festina"
    ticker: str
    side: str  # "BUY" / "SELL" / "BUY_TO_CLOSE" / "SELL_TO_OPEN"
    qty: float
    est_price: float  # reference price at rec time
    est_notional_usd: float  # qty * price
    reason: str  # human-readable 1-sentence thesis
    confidence: float  # 0..1
    risk_cents: int  # max expected loss (per trade); 0 = unbounded
    kill_switches: list[str] = field(default_factory=list)
    status: RecStatus = "pending"
    created_at: str = ""
    updated_at: str = ""
    expires_at: str = ""
    notes: str = ""  # operator-provided on reject, etc.
    broker_order_id: str = ""  # populated after fill
    fill_price: float = 0.0
    fill_qty: float = 0.0
    realized_pnl_cents: int = 0
    # Effective Thompson lot multiplier applied to this rec's quantity at
    # signal time (scaled_qty / original_qty — rounding/floor-true), stamped by
    # the tournament publisher. 1.0 = unscaled (non-variant books, legacy rows).
    # The leaderboard divides per-fill PnL by this to compute unit-size
    # ("shadow") ranking metrics, restoring exact scale-invariance of the
    # Thompson posterior (task #104 / PR #1409 follow-up).
    lot_mult: float = 1.0

    @classmethod
    def create(
        cls,
        *,
        strategy: str,
        ticker: str,
        side: str,
        qty: float,
        est_price: float,
        reason: str,
        confidence: float,
        risk_cents: int,
        kill_switches: list[str] | None = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        lot_mult: float = 1.0,
    ) -> TradeRecommendation:
        now = datetime.now(UTC)
        return cls(
            request_id=f"rec-{strategy}-{uuid.uuid4().hex[:12]}",
            strategy=strategy,
            ticker=ticker,
            side=side,
            qty=qty,
            est_price=est_price,
            est_notional_usd=qty * est_price,
            reason=reason,
            confidence=confidence,
            risk_cents=risk_cents,
            kill_switches=kill_switches or [],
            status="pending",
            created_at=now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            updated_at=now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            expires_at=(now + timedelta(hours=ttl_hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            lot_mult=lot_mult if lot_mult and lot_mult > 0 else 1.0,
        )


class RecommendationQueue:
    """Disk-backed append-only queue of recommendations + their state.

    File: ``{queue_dir}/recommendations.jsonl``. Each line is a full
    snapshot of a recommendation at some point in time. The current
    state of a request_id is the LATEST line with that id.

    Used by both the publisher (append on create) and the approver
    (append on status change). fcntl-locked so multiple processes can
    safely write concurrently.
    """

    def __init__(self, queue_dir: Path | str | None = None) -> None:
        # Resolve the default lazily so SIBYL_DATA_DIR changes after
        # module import (e.g., test monkeypatching, late env load) are
        # honored. Pre-fix, `DEFAULT_QUEUE_DIR` baked at import time and
        # subsequent env overrides were silently ignored — the v8c
        # pipeline-diagnose test catches this regression.
        if queue_dir is None:
            queue_dir = _default_queue_dir()
        self._dir = Path(queue_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "recommendations.jsonl"

    def append(self, rec: TradeRecommendation) -> None:
        """Append a recommendation snapshot. Atomic within fcntl lock."""
        rec.updated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        line = json.dumps(asdict(rec), separators=(",", ":")) + "\n"
        fd = os.open(str(self._path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, line.encode())
            os.fsync(fd)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _all_snapshots(self) -> list[dict]:
        if not self._path.exists():
            return []
        rows: list[dict] = []
        for line in self._path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                logger.warning("corrupt rec line: %s", line[:100])
        return rows

    def current_state(self) -> dict[str, TradeRecommendation]:
        """Latest state per request_id — applies TTL expiration on read."""
        latest: dict[str, TradeRecommendation] = {}
        now = datetime.now(UTC)
        # Field-tolerant load: drop unknown keys so rows written by a NEWER
        # schema (extra fields) still parse after a rollback, and rows written
        # by an OLDER schema pick up dataclass defaults. Append-only JSONL
        # spans code versions by construction — strict **row was a latent
        # TypeError on any schema widening. Dropped keys are WARN-logged once
        # per key set so schema drift is observable, never silent (a renamed
        # field silently zero-defaulting a PnL column is the failure mode).
        known = {f.name for f in fields(TradeRecommendation)}
        warned_unknown: set[frozenset[str]] = set()
        for row in self._all_snapshots():
            unknown = frozenset(row.keys() - known)
            if unknown and unknown not in warned_unknown:
                warned_unknown.add(unknown)
                logger.warning(
                    "rec queue: dropping unknown keys %s (schema drift — rows from a "
                    "newer/older code version)",
                    sorted(unknown),
                )
            rec = TradeRecommendation(**{k: v for k, v in row.items() if k in known})
            latest[rec.request_id] = rec
        # Auto-expire pending recs past their TTL.
        for rec in latest.values():
            if rec.status == "pending" and rec.expires_at:
                try:
                    exp = datetime.strptime(rec.expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                        tzinfo=UTC
                    )
                    if now > exp:
                        rec.status = "expired"
                except ValueError:
                    pass
        return latest

    def pending(self) -> list[TradeRecommendation]:
        return [r for r in self.current_state().values() if r.status == "pending"]

    def get(self, request_id: str) -> TradeRecommendation | None:
        return self.current_state().get(request_id)

    def mark(
        self,
        request_id: str,
        new_status: RecStatus,
        *,
        notes: str = "",
        broker_order_id: str = "",
        fill_price: float = 0.0,
        fill_qty: float = 0.0,
        realized_pnl_cents: int = 0,
    ) -> TradeRecommendation | None:
        """Transition a request_id to a new status. Appends a fresh snapshot."""
        rec = self.get(request_id)
        if rec is None:
            logger.warning("rec %s not found", request_id)
            return None
        rec.status = new_status
        if notes:
            rec.notes = notes
        if broker_order_id:
            rec.broker_order_id = broker_order_id
        if fill_price:
            rec.fill_price = fill_price
        if fill_qty:
            rec.fill_qty = fill_qty
        if realized_pnl_cents:
            rec.realized_pnl_cents = realized_pnl_cents
        self.append(rec)
        return rec


def format_for_slack(rec: TradeRecommendation) -> str:
    """Render a pending recommendation as a Slack message body.

    Includes the request_id prominently so the operator can copy-paste
    into ``sibyl rec approve <id>`` without re-typing.
    """
    emoji = {
        "funding_harvest": ":gear:",
        "put_write": ":chart_with_downwards_trend:",
        "festina": ":crystal_ball:",
    }.get(rec.strategy, ":moneybag:")
    lines = [
        f"{emoji} *{rec.strategy.upper()}* — {rec.ticker} {rec.side} "
        f"qty={rec.qty:g} @ ${rec.est_price:.2f} (~${rec.est_notional_usd:,.0f})",
        f"*Reason:* {rec.reason}",
        f"*Confidence:* {rec.confidence:.0%}  |  *Max risk:* "
        f"{'unbounded' if rec.risk_cents == 0 else f'${rec.risk_cents / 100:,.0f}'}",
    ]
    if rec.kill_switches:
        lines.append("*Kill switches:* " + ", ".join(rec.kill_switches))
    lines.append(
        "```\n"
        f"approve: sibyl rec approve {rec.request_id}\n"
        f"reject:  sibyl rec reject  {rec.request_id} [reason]\n"
        "```"
    )
    lines.append(f"_expires {rec.expires_at} • created {rec.created_at}_")
    return "\n".join(lines)


def post_to_slack(rec: TradeRecommendation, webhook_url: str | None = None) -> bool:
    """Best-effort POST to a Slack incoming-webhook.

    Returns True if HTTP 200 reached, False otherwise. Never raises —
    failing to reach Slack must not block the strategy pipeline; the
    rec is already on disk and the operator can list pending recs
    via the CLI.
    """
    url = webhook_url or os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url:
        logger.info("no SLACK_WEBHOOK_URL — rec %s queued without slack", rec.request_id)
        return False
    try:
        import urllib.request

        body = json.dumps({"text": format_for_slack(rec)}).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            ok: bool = resp.status == 200
        if not ok:
            logger.warning("slack post %s returned %s", rec.request_id, resp.status)
        return ok
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.warning("slack post %s failed: %s", rec.request_id, exc)
        return False


def publish_recommendation(
    rec: TradeRecommendation,
    *,
    queue: RecommendationQueue | None = None,
    webhook_url: str | None = None,
) -> TradeRecommendation:
    """Top-level entry: persist + post. Returns the stored rec."""
    q = queue or RecommendationQueue()
    q.append(rec)
    post_to_slack(rec, webhook_url=webhook_url)
    return rec
