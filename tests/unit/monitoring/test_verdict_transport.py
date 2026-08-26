"""B-7: the Telegram transport adapter.

Panel F5 chose Telegram (7/7), explicitly NOT the GitHub incident pipeline while
the B-4 coalescer forks a fresh issue per failing-unit-subset — routing verdicts
through it would inherit that.

`chat_ops.telegram_sender.send_telegram_text` is the primitive: best-effort,
never raises, returns SendResult(ok, message_id, error). This adapter turns it
into the collector's `Transport` protocol — and handles two hazards specific to
carrying *verdict text* rather than prose.
"""

from __future__ import annotations

from typing import Any


class _Result:
    def __init__(self, ok: bool, error: str | None = None) -> None:
        self.ok = ok
        self.message_id = 1 if ok else None
        self.error = error


class TestTelegramTransport:
    def test_a_confirmed_send_is_true(self, monkeypatch) -> None:
        from sibyl.monitoring import verdict_transport as vt

        monkeypatch.setattr(vt, "send_telegram_text", lambda *a, **k: _Result(True))

        assert vt.TelegramTransport().send("HALT", "body") is True

    def test_a_failed_send_is_false_and_does_not_raise(self, monkeypatch) -> None:
        """False leaves the verdict pending, which is the safe direction."""
        from sibyl.monitoring import verdict_transport as vt

        monkeypatch.setattr(
            vt, "send_telegram_text", lambda *a, **k: _Result(False, "missing token")
        )

        assert vt.TelegramTransport().send("HALT", "body") is False

    def test_a_raising_primitive_is_contained(self, monkeypatch) -> None:
        """The primitive documents 'never raises', but a transport that trusts
        that and is wrong takes the whole tick down."""
        from sibyl.monitoring import verdict_transport as vt

        def boom(*a: Any, **k: Any):
            raise RuntimeError("network on fire")

        monkeypatch.setattr(vt, "send_telegram_text", boom)

        assert vt.TelegramTransport().send("HALT", "body") is False

    def test_parse_mode_is_disabled_so_verdict_text_cannot_break_the_send(
        self, monkeypatch
    ) -> None:
        """Verdict headlines carry statistics: `crit3 per-event KS p=0.0000 > 0.01`,
        `pass_fraction_endpoint_inviable_at_feasible_scale`. Underscores and
        asterisks are Markdown syntax — Telegram REJECTS a malformed entity, so a
        Markdown send would fail forever on exactly the verdicts that matter most
        and retry every tick."""
        from sibyl.monitoring import verdict_transport as vt

        seen: dict[str, Any] = {}

        def capture(text: str, **kwargs: Any):
            seen.update(kwargs)
            seen["text"] = text
            return _Result(True)

        monkeypatch.setattr(vt, "send_telegram_text", capture)
        vt.TelegramTransport().send(
            "TERMINAL", "derivation TERMINAL — pass_fraction_endpoint_inviable_at_scale"
        )

        assert seen.get("parse_mode") is None

    def test_the_message_carries_the_headline_not_just_a_ping(self, monkeypatch) -> None:
        from sibyl.monitoring import verdict_transport as vt

        seen: dict[str, Any] = {}
        monkeypatch.setattr(
            vt,
            "send_telegram_text",
            lambda text, **k: (seen.update(text=text), _Result(True))[1],
        )

        vt.TelegramTransport().send("HALT", "canary HALT — crit2 False; crit3 False")

        assert "crit3" in seen["text"], "a bare ping recreates the read-latency problem"

    def test_an_over_long_message_is_truncated_to_telegram_s_limit(self, monkeypatch) -> None:
        """Telegram rejects >4096 chars. An over-long verdict would fail every
        tick forever — silence on the one channel that exists."""
        from sibyl.monitoring import verdict_transport as vt

        seen: dict[str, Any] = {}
        monkeypatch.setattr(
            vt,
            "send_telegram_text",
            lambda text, **k: (seen.update(text=text), _Result(True))[1],
        )

        vt.TelegramTransport().send("BIG", "x" * 9000)

        assert len(seen["text"]) <= vt.TELEGRAM_MAX_CHARS
        assert "truncated" in seen["text"].lower(), "say so rather than silently cutting"
