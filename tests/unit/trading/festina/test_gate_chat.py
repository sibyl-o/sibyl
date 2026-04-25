"""Tests for gate_chat — Telegram-driven Festina gate."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.chat_ops.actions import ChatAction
from sibyl.trading.festina.gate_chat import (
    build_overrides,
    collect_resolved,
    request_gate_actions,
)


def _fake_action(
    action_id: int = 1,
    status: str = "confirmed",
    consumed_outcome: dict | None = None,
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind="GATE",
        payload={"ticker": "X", "engine_verdict": "HOLD"},
        requested_by="host:1:user",
        requested_at=now,
        expires_at=now,
        status=status,
        resolved_at=now if status != "pending" else None,
        consumed_outcome=consumed_outcome,
    )


# ---- request_gate_actions ------------------------------------------


class TestRequestGateActions:
    def test_one_action_per_ticker(self) -> None:
        ca = MagicMock()
        ca.request.side_effect = [101, 102, 103]
        positions = [
            {"ticker": "AAPL", "verdict": "HOLD"},
            {"ticker": "MSFT", "verdict": "WATCH"},
            {"ticker": "NVDA", "verdict": "TRIM"},
        ]
        result = request_gate_actions(positions, run_id="run-7", chat_actions=ca)
        assert result == {"AAPL": 101, "MSFT": 102, "NVDA": 103}
        assert ca.request.call_count == 3
        # First call payload includes engine verdict + candidate verdicts + run_id
        first_call = ca.request.call_args_list[0]
        payload = first_call[0][1]
        assert payload["ticker"] == "AAPL"
        assert payload["engine_verdict"] == "HOLD"
        assert payload["candidate_verdicts"] == ["HOLD", "WATCH", "TRIM", "EXIT"]
        assert payload["run_id"] == "run-7"
        # All actions share the same session_id
        session_ids = {c.kwargs.get("session_id") for c in ca.request.call_args_list}
        assert session_ids == {"festina-gate-run-7"}


# ---- collect_resolved ---------------------------------------------


class TestCollectResolved:
    def test_returns_immediately_when_all_resolved(self) -> None:
        ca = MagicMock()
        # Two tickers, both already confirmed with verdicts
        ca.get.side_effect = lambda aid: _fake_action(
            action_id=aid,
            status="confirmed",
            consumed_outcome={"verdict": "TRIM" if aid == 1 else "EXIT"},
        )
        result = collect_resolved(
            {"AAPL": 1, "MSFT": 2},
            timeout_seconds=60,
            poll_interval_seconds=0,
            chat_actions=ca,
        )
        assert result == {"AAPL": "TRIM", "MSFT": "EXIT"}

    def test_denied_action_returns_none(self) -> None:
        ca = MagicMock()
        ca.get.return_value = _fake_action(action_id=1, status="denied")
        result = collect_resolved(
            {"AAPL": 1},
            timeout_seconds=60,
            poll_interval_seconds=0,
            chat_actions=ca,
        )
        assert result == {"AAPL": None}

    def test_confirmed_with_invalid_verdict_treated_as_engine(self) -> None:
        ca = MagicMock()
        ca.get.return_value = _fake_action(
            action_id=1,
            status="confirmed",
            consumed_outcome={"verdict": "BOGUS"},
        )
        result = collect_resolved(
            {"AAPL": 1},
            timeout_seconds=60,
            poll_interval_seconds=0,
            chat_actions=ca,
        )
        assert result == {"AAPL": None}

    def test_timeout_returns_none_for_pending(self) -> None:
        ca = MagicMock()
        ca.get.return_value = _fake_action(action_id=1, status="pending")
        # Inject a clock that crosses the deadline immediately
        clock = [0.0]

        def fake_time() -> float:
            return clock[0]

        def fake_sleep(_secs: float) -> None:
            clock[0] += 100  # advance past 60s deadline on first sleep

        result = collect_resolved(
            {"AAPL": 1, "MSFT": 2},
            timeout_seconds=60,
            poll_interval_seconds=10,
            chat_actions=ca,
            sleep_fn=fake_sleep,
            time_fn=fake_time,
        )
        assert result == {"AAPL": None, "MSFT": None}

    def test_action_vanished_treated_as_engine(self) -> None:
        ca = MagicMock()
        ca.get.return_value = None
        result = collect_resolved(
            {"AAPL": 1},
            timeout_seconds=60,
            poll_interval_seconds=0,
            chat_actions=ca,
        )
        assert result == {"AAPL": None}

    def test_mixed_resolutions_in_one_pass(self) -> None:
        """Some tickers confirmed, some denied, some pending — one pass each."""
        ca = MagicMock()
        action_state = {
            1: _fake_action(action_id=1, status="confirmed", consumed_outcome={"verdict": "TRIM"}),
            2: _fake_action(action_id=2, status="denied"),
            3: _fake_action(action_id=3, status="pending"),
        }

        def get_side_effect(aid: int) -> ChatAction:
            # On first call, ticket 3 is pending; on second call, mark it confirmed.
            ret = action_state[aid]
            if aid == 3 and ret.status == "pending":
                action_state[aid] = _fake_action(
                    action_id=3,
                    status="confirmed",
                    consumed_outcome={"verdict": "EXIT"},
                )
            return ret

        ca.get.side_effect = get_side_effect
        result = collect_resolved(
            {"A": 1, "B": 2, "C": 3},
            timeout_seconds=60,
            poll_interval_seconds=0,
            chat_actions=ca,
        )
        assert result["A"] == "TRIM"
        assert result["B"] is None
        assert result["C"] == "EXIT"


# ---- build_overrides ------------------------------------------------


class TestBuildOverrides:
    def test_drops_engine_accepts(self) -> None:
        positions = [
            {"ticker": "AAPL", "verdict": "HOLD"},
            {"ticker": "MSFT", "verdict": "WATCH"},
        ]
        # Operator picked engine (None) for AAPL, override TRIM for MSFT
        resolved = {"AAPL": None, "MSFT": "TRIM"}
        overrides = build_overrides(positions, resolved)
        assert overrides == {"MSFT": "TRIM"}

    def test_chosen_equals_engine_drops(self) -> None:
        """If operator chose the same as engine, no override row needed."""
        positions = [{"ticker": "AAPL", "verdict": "HOLD"}]
        resolved = {"AAPL": "HOLD"}
        overrides = build_overrides(positions, resolved)
        assert overrides == {}

    def test_all_overrides_kept(self) -> None:
        positions = [
            {"ticker": "AAPL", "verdict": "HOLD"},
            {"ticker": "MSFT", "verdict": "WATCH"},
        ]
        resolved = {"AAPL": "EXIT", "MSFT": "TRIM"}
        overrides = build_overrides(positions, resolved)
        assert overrides == {"AAPL": "EXIT", "MSFT": "TRIM"}
