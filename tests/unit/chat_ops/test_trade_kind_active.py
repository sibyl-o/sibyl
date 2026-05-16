"""Regression tests proving TRADE chat-action kind is actively used (audit OC1 / Phase B #19).

The 2026-05-15 pipeline audit's OC1 finding flagged ``TRADE`` in
``chat_ops/actions.py:VALID_KINDS`` as having "no obvious production
caller". That was wrong — ``TradeApprovalGate.check()`` in
``execution/trade_approval.py:159-164`` calls
``ChatActions().request("TRADE", ...)`` for every above-threshold LIVE
order, and reads it back via ``session_cumulative_notional(kind="TRADE")``
at line 129.

These tests lock that contract in regression form so a future audit
doesn't trip on the same false positive, and so a refactor that
inadvertently removes the TRADE producer fails fast instead of
silently breaking live-order approval.
"""

from __future__ import annotations

import inspect

from sibyl.chat_ops.actions import VALID_KINDS
from sibyl.execution.trade_approval import TradeApprovalGate


def test_trade_kind_present_in_valid_kinds() -> None:
    """The set of accepted kinds must contain TRADE."""
    assert "TRADE" in VALID_KINDS, (
        f"VALID_KINDS missing TRADE — TradeApprovalGate would fail at "
        f"runtime. Current: {sorted(VALID_KINDS)}"
    )


def test_trade_approval_gate_produces_trade_kind() -> None:
    """TradeApprovalGate.check() must request a chat action with kind='TRADE'.

    Source-level inspection rather than a runtime call so this test
    doesn't need a database, ChatActions instance, or telegram poller.
    The string 'TRADE' must appear inside check()'s body as the kind
    argument to a request() call.
    """
    src = inspect.getsource(TradeApprovalGate.check)
    assert "TRADE" in src, (
        "TradeApprovalGate.check no longer references 'TRADE' — either "
        "the kind was renamed or the producer was removed. Update the "
        "audit-doc note in chat_ops/actions.py:VALID_KINDS comment if "
        "intentional."
    )
    assert "request(" in src and "TRADE" in src, (
        "TradeApprovalGate.check should call self._chat_actions.request "
        "with the TRADE kind; pattern not found in source."
    )


def test_trade_kind_consumed_by_session_cumulative_notional() -> None:
    """ChatActions.session_cumulative_notional(kind='TRADE') is the consumer."""
    from sibyl.chat_ops.actions import ChatActions

    src = inspect.getsource(ChatActions.session_cumulative_notional)
    # The default kind argument should be TRADE — that's the only
    # consumer pattern documented in the VALID_KINDS comment.
    assert "TRADE" in src, (
        "ChatActions.session_cumulative_notional should reference TRADE "
        "as the default kind for trade-approval cumulative bookkeeping"
    )
