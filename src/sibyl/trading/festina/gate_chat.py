"""Festina gate over Telegram — chat-driven HOLD/WATCH/TRIM/EXIT review.

For each ticker the engine recommends, we write a GATE chat-action
with the candidate verdicts in the payload. OpenClaw renders 4
inline-keyboard buttons; the operator taps one; OpenClaw shells out
``sibyl chatops resolve <id> --confirm --outcome '{"verdict": "TRIM"}'``.
This module polls the action queue until all are resolved or the
session timeout fires, then returns the override dict in the same
shape that ``set_operator_override`` consumes.

Design choices (see plan ~/.claude/plans/make-a-plan-to-wondrous-lamport.md):
  - Default timeout 2h (locked 2026-04-25).
  - Unconsumed actions at timeout default to engine verdict (status quo).
  - DENY without an outcome is treated the same as engine accept.
  - Each ticker is one chat-action; a session can have N concurrent.

The producer (CLI) blocks-polls during the session. For cron-driven
runs this is fine — a 2h max-wait systemd unit + RemainAfterExit=no
is the natural shape. Interactive terminal use also works.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from sibyl.chat_ops.actions import ChatActions
from sibyl.trading.festina import VERDICT_TIERS

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 7200  # 2 hours (locked decision)
DEFAULT_POLL_INTERVAL_SECONDS = 15


def request_gate_actions(
    positions: list[dict[str, Any]],
    *,
    run_id: int | str,
    expires_in_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    chat_actions: ChatActions | None = None,
) -> dict[str, int]:
    """Drop one GATE pending action per ticker. Returns ``{ticker: action_id}``.

    Each payload includes the engine's verdict + acceleration so OpenClaw
    can render an informative Telegram message before the buttons.
    """
    chat_actions = chat_actions or ChatActions()
    session_id = f"festina-gate-{run_id}"
    action_ids: dict[str, int] = {}
    for pos in positions:
        ticker = pos.get("ticker") or "?"
        engine_verdict = (pos.get("verdict") or "HOLD").upper()
        payload = {
            "kind_subtype": "festina_gate",
            "ticker": ticker,
            "engine_verdict": engine_verdict,
            "candidate_verdicts": list(VERDICT_TIERS),
            "run_id": run_id,
            "composite": pos.get("composite"),
            "acceleration": pos.get("acceleration"),
        }
        aid = chat_actions.request(
            "GATE",
            payload,
            expires_in_seconds=expires_in_seconds,
            session_id=session_id,
        )
        action_ids[ticker] = aid
    logger.info(
        "festina-gate: queued %d GATE actions session=%s expires_in=%ds",
        len(action_ids),
        session_id,
        expires_in_seconds,
    )
    return action_ids


def collect_resolved(
    action_ids: dict[str, int],
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
    chat_actions: ChatActions | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
) -> dict[str, str | None]:
    """Block-poll until all actions resolve or timeout fires.

    Returns ``{ticker: verdict_or_None}``:
      - ``verdict`` is one of VERDICT_TIERS when the action was confirmed
        with a valid ``consumed_outcome.verdict``
      - ``None`` means the operator accepted the engine verdict — either
        explicit DENY without an outcome, or the action timed out

    ``sleep_fn`` and ``time_fn`` are injectable for tests.
    """
    chat_actions = chat_actions or ChatActions()
    valid_verdicts = {v.upper() for v in VERDICT_TIERS}
    resolved: dict[str, str | None] = {}
    pending = dict(action_ids)  # ticker → action_id
    deadline = time_fn() + timeout_seconds

    while pending:
        # Has the deadline passed? Anything still pending defaults to engine.
        if time_fn() >= deadline:
            for ticker in pending:
                resolved[ticker] = None
                logger.info(
                    "festina-gate timeout: ticker=%s action_id=%d → engine verdict",
                    ticker,
                    pending[ticker],
                )
            break

        # Drain any resolved actions
        consumed_this_pass = []
        for ticker, aid in pending.items():
            action = chat_actions.get(aid)
            if action is None:
                # Vanished? Treat as engine-accept rather than block forever.
                resolved[ticker] = None
                consumed_this_pass.append(ticker)
                logger.warning(
                    "festina-gate: action %d for %s vanished — defaulting to engine",
                    aid,
                    ticker,
                )
                continue
            if action.status == "confirmed":
                outcome = action.consumed_outcome or {}
                v = (outcome.get("verdict") or "").upper()
                if v in valid_verdicts:
                    resolved[ticker] = v
                else:
                    # Confirmed but no valid verdict in outcome — treat as engine
                    resolved[ticker] = None
                consumed_this_pass.append(ticker)
            elif action.status == "denied":
                resolved[ticker] = None  # explicit accept-engine
                consumed_this_pass.append(ticker)
            elif action.status in {"expired", "consumed"}:
                # Already terminal in some other way; preserve any known outcome.
                outcome = action.consumed_outcome or {}
                v = (outcome.get("verdict") or "").upper()
                resolved[ticker] = v if v in valid_verdicts else None
                consumed_this_pass.append(ticker)
            # status == "pending" → keep waiting

        for ticker in consumed_this_pass:
            pending.pop(ticker, None)

        if not pending:
            break

        sleep_fn(poll_interval_seconds)

    return resolved


def build_overrides(
    positions: list[dict[str, Any]],
    resolved: dict[str, str | None],
) -> dict[str, str]:
    """Build the operator_override dict that set_operator_override consumes.

    Only includes tickers whose chat-resolved verdict differs from the
    engine verdict. ``None`` (engine-accept) entries are dropped, matching
    the terminal-prompt gate's semantics.
    """
    overrides: dict[str, str] = {}
    engine_by_ticker = {
        p.get("ticker"): (p.get("verdict") or "HOLD").upper() for p in positions
    }
    for ticker, chosen in resolved.items():
        if chosen is None:
            continue
        engine = engine_by_ticker.get(ticker, "HOLD")
        if chosen != engine:
            overrides[ticker] = chosen
    return overrides
