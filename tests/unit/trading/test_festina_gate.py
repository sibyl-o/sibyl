"""Unit tests for the Festina interactive decision gate (pure logic)."""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.trading.festina_gate import prompt_overrides

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _pos(ticker: str, verdict: str, composite: float = 0.0, accel: float = 0.0) -> dict:
    return {
        "ticker": ticker,
        "verdict": verdict,
        "composite": composite,
        "acceleration": accel,
    }


class TestPromptOverrides:
    def test_empty_positions_empty_overrides(self):
        assert prompt_overrides([], prompt_fn=lambda _: "") == {}

    def test_all_empty_responses_no_overrides(self):
        # Accepting every engine verdict should produce {}.
        positions = [_pos("AAPL", "HOLD"), _pos("XOM", "EXIT")]
        assert prompt_overrides(positions, prompt_fn=lambda _: "") == {}

    def test_same_verdict_response_is_not_an_override(self):
        # Typing the engine's own verdict back is not a divergence.
        positions = [_pos("AAPL", "HOLD")]
        assert prompt_overrides(positions, prompt_fn=lambda _: "HOLD") == {}

    def test_divergent_response_captured(self):
        positions = [_pos("AAPL", "HOLD"), _pos("XOM", "EXIT")]
        answers = iter(["TRIM", ""])  # downgrade AAPL, accept XOM
        overrides = prompt_overrides(positions, prompt_fn=lambda _: next(answers))
        assert overrides == {"AAPL": "TRIM"}

    def test_case_insensitive_input(self):
        positions = [_pos("AAPL", "HOLD")]
        assert prompt_overrides(positions, prompt_fn=lambda _: "trim") == {"AAPL": "TRIM"}

    def test_whitespace_stripped(self):
        positions = [_pos("AAPL", "HOLD")]
        assert prompt_overrides(positions, prompt_fn=lambda _: "  TRIM  ") == {"AAPL": "TRIM"}

    def test_invalid_response_skipped_with_warning(self, caplog):
        import logging

        positions = [_pos("AAPL", "HOLD")]
        with caplog.at_level(logging.WARNING):
            overrides = prompt_overrides(positions, prompt_fn=lambda _: "BUY")
        assert overrides == {}
        assert any("BUY" in rec.message for rec in caplog.records)

    def test_prompt_includes_ticker_composite_accel(self):
        # Smoke test that the prompt text contains enough context for the
        # operator to make an informed call.
        captured: list[str] = []

        def capture(prompt: str) -> str:
            captured.append(prompt)
            return ""

        positions = [_pos("AAPL", "HOLD", composite=0.42, accel=1.23)]
        prompt_overrides(positions, prompt_fn=capture)
        assert "AAPL" in captured[0]
        assert "HOLD" in captured[0]
        assert "0.42" in captured[0] or "+0.420" in captured[0]
        assert "1.23" in captured[0] or "+1.23" in captured[0]
