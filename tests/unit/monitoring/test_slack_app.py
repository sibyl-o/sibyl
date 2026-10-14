"""Tests for the Sibyl Slack ops bot (Phase C).

These tests exercise the action implementations directly — the slack_bolt
handlers are thin wrappers around them — plus the parser, allowlist, and
Block Kit renderers. We mock all Slack API calls; this test module never
touches the network.
"""

from __future__ import annotations

import json
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_data_dir(tmp_path, monkeypatch):
    """Point SIBYL_DATA_DIR at a tmpdir so audit + rec writes are isolated."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture()
def slack_app_module(isolated_data_dir):
    """Import sibyl.monitoring.slack_app fresh for each test (env-dependent)."""
    if "sibyl.monitoring.slack_app" in sys.modules:
        del sys.modules["sibyl.monitoring.slack_app"]
    from sibyl.monitoring import slack_app

    return slack_app


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class TestParseCommand:
    def test_empty(self, slack_app_module):
        assert slack_app_module.parse_command("") == ("", "")

    def test_status_no_args(self, slack_app_module):
        assert slack_app_module.parse_command("status") == ("status", "")

    def test_halt_with_strategy(self, slack_app_module):
        assert slack_app_module.parse_command("halt momo_v3") == ("halt", "momo_v3")

    def test_strips_whitespace(self, slack_app_module):
        assert slack_app_module.parse_command("  approve   rec-abc  ") == ("approve", "rec-abc")

    def test_multi_word_args_preserved(self, slack_app_module):
        sub, rest = slack_app_module.parse_command("ask why is momo halted?")
        assert sub == "ask"
        assert rest == "why is momo halted?"


# ---------------------------------------------------------------------------
# Status block rendering
# ---------------------------------------------------------------------------


class TestRenderStatus:
    def test_renders_with_full_payload(self, slack_app_module):
        payload = {
            "status": {
                "nav_usd": "$103,400.21",
                "day_pnl_usd": "+$412.00",
                "gross_exposure_usd": "$45,000.00",
            },
            "trading": [
                {"status": "pending", "id": "rec-1"},
                {"status": "filled", "id": "rec-2"},
            ],
            "risk": {"kill_switch": {"triggered": False}},
        }
        blocks = slack_app_module.render_status_blocks(payload)
        assert isinstance(blocks, list)
        # Header + section + actions = at least 3 blocks
        assert len(blocks) >= 3
        # Find the section block — fields list should have NAV, Day PnL, etc.
        section = next(b for b in blocks if b["type"] == "section")
        labels = " ".join(f["text"] for f in section["fields"])
        assert "NAV" in labels
        assert "Day PnL" in labels
        assert "Gross exposure" in labels
        assert "*Open recs*\n1" in labels  # exactly one pending
        assert "armed" in labels

    def test_renders_with_tripped_kill_switch(self, slack_app_module):
        blocks = slack_app_module.render_status_blocks(
            {"risk": {"kill_switch": {"triggered": True}}}
        )
        section = next(b for b in blocks if b["type"] == "section")
        labels = " ".join(f["text"] for f in section["fields"])
        assert "TRIPPED" in labels

    def test_includes_open_live_ops_button(self, slack_app_module):
        blocks = slack_app_module.render_status_blocks({})
        actions = next(b for b in blocks if b["type"] == "actions")
        assert any("Open Live Ops" in e["text"]["text"] for e in actions["elements"])
        assert any(e.get("url", "").endswith("/d/sibyl-live") for e in actions["elements"])

    @pytest.mark.asyncio()
    async def test_status_fetches_three_endpoints(self, slack_app_module):
        """fetch_status_payload should hit /api/status, /api/trading, /api/risk."""
        calls: list[str] = []

        class FakeResp:
            def __init__(self, payload):
                self._p = payload

            def json(self):
                return self._p

            def raise_for_status(self):
                return None

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get(self, url):
                calls.append(url)
                return FakeResp({"url": url})

        fake_httpx = types.SimpleNamespace(AsyncClient=lambda timeout: FakeClient())
        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            payload = await slack_app_module.fetch_status_payload()
        assert any(c.endswith("/api/status") for c in calls)
        assert any(c.endswith("/api/trading") for c in calls)
        assert any(c.endswith("/api/risk") for c in calls)
        assert "status" in payload and "trading" in payload and "risk" in payload


# ---------------------------------------------------------------------------
# Confirmation modal
# ---------------------------------------------------------------------------


class TestConfirmModal:
    def test_halt_modal_shape(self, slack_app_module):
        view = slack_app_module.render_confirm_modal(
            action="halt", strategy="momo_v3", callback_id="sibyl_confirm_halt"
        )
        assert view["type"] == "modal"
        assert view["callback_id"] == "sibyl_confirm_halt"
        meta = json.loads(view["private_metadata"])
        assert meta == {"strategy": "momo_v3", "action": "halt"}
        assert "halt" in view["title"]["text"].lower()
        # Submit + Cancel buttons present
        assert view["submit"]["text"] == "Confirm"
        assert view["close"]["text"] == "Cancel"


# ---------------------------------------------------------------------------
# Halt / resume
# ---------------------------------------------------------------------------


class TestHaltResume:
    def test_halt_writes_halt_file_and_audit(self, slack_app_module, isolated_data_dir):
        result = slack_app_module.halt_strategy("momo_v3", actor="U0SLACK")
        assert result["ok"] is True
        # Halt file exists
        halt_file = isolated_data_dir / "kill_switches" / "momo_v3.halted"
        assert halt_file.exists()
        body = json.loads(halt_file.read_text())
        assert "manual via slack" in body["reason"]
        # Audit row written
        audit = isolated_data_dir / "audit_trail.jsonl"
        assert audit.exists()
        entry = json.loads(audit.read_text().splitlines()[-1])
        assert entry["event_type"] == "operator_override"
        assert entry["action"] == "halt"
        assert entry["target"] == "momo_v3"
        assert entry["actor"] == "U0SLACK"
        assert entry["source"] == "slack"
        assert "ts" in entry and "request_id" in entry

    def test_resume_clears_halt_and_audits(self, slack_app_module, isolated_data_dir):
        slack_app_module.halt_strategy("momo_v3", actor="U0SLACK")
        result = slack_app_module.resume_strategy("momo_v3", actor="U0SLACK")
        assert result["ok"] is True
        halt_file = isolated_data_dir / "kill_switches" / "momo_v3.halted"
        assert not halt_file.exists()
        audit_lines = (isolated_data_dir / "audit_trail.jsonl").read_text().splitlines()
        # Last line should be the resume audit row.
        last = json.loads(audit_lines[-1])
        assert last["action"] == "resume"


# ---------------------------------------------------------------------------
# Honest halt answer (#2520 side finding): the halt file is written, but no
# running trader reads it unless the key is one of four orchestrator keys.
# The texts are pinned LITERALLY so a reworded or dropped note fails here.
# The reader set itself is pinned by tests/unit/risk/test_halt_answers_honest.py.
# ---------------------------------------------------------------------------

_NO_READER_NOTE = (
    "halt file written, but no running trader reads it: no effect on trading until PO6"
)

_READER_NOTES = {
    "festina": (
        "halt file written; only `sibyl festina execute` (it refuses live execution) "
        "reads it. No book's trader reads it: no effect on any book until PO6"
    ),
    "basis_harvest": (
        "halt file written; only the basis-harvest orchestrator (it skips its cycle) "
        "reads it. No book's trader reads it: no effect on any book until PO6"
    ),
    "funding_harvest": (
        "halt file written; only the funding-harvest orchestrator (it skips its cycle) "
        "reads it. No book's trader reads it: no effect on any book until PO6"
    ),
    "put_write": (
        "halt file written; only the put-write orchestrator (it skips its cycle) "
        "reads it. No book's trader reads it: no effect on any book until PO6"
    ),
}


def _capture_views(slack_app_module) -> dict:
    """Register the REAL handlers on a fake bolt; return the view handlers."""
    views: dict = {}

    class FakeBolt:
        def command(self, name):
            return lambda fn: fn

        def action(self, pattern):
            return lambda fn: fn

        def view(self, name):
            def deco(fn):
                views[name] = fn
                return fn

            return deco

    slack_app_module._register_handlers(FakeBolt())
    return views


def _run_confirm_halt(slack_app_module, strategy: str, actor: str = "U0SLACK"):
    import asyncio

    handler = _capture_views(slack_app_module)["sibyl_confirm_halt"]
    ack = AsyncMock()
    client = AsyncMock()
    body = {
        "view": {"private_metadata": json.dumps({"strategy": strategy, "action": "halt"})},
        "user": {"id": actor},
    }
    asyncio.run(handler(ack, body, client))
    ack.assert_awaited_once()
    return client


class TestHaltAnswerIsHonest:
    def test_result_says_no_running_trader_reads_the_file(self, slack_app_module):
        result = slack_app_module.halt_strategy("momo_v3", actor="U0SLACK")
        assert result["effect"] == "none"
        assert result["note"] == _NO_READER_NOTE

    def test_result_for_each_reader_key_names_its_only_reader(self, slack_app_module):
        assert set(slack_app_module.STRATEGY_HALT_FILE_READERS) == set(_READER_NOTES)
        for key, note in _READER_NOTES.items():
            result = slack_app_module.halt_strategy(key, actor="U0SLACK")
            # "reader", not "orchestrator": festina's reader is a CLI
            # (`sibyl festina execute`), not an orchestrator (#2545 round 1).
            assert result["effect"] == "reader", key
            assert result["note"] == note, key

    def test_reader_key_match_is_exact(self, slack_app_module):
        # gmk's filesystem is case-sensitive: ``Festina.halted`` is not the
        # file ``is_halted("festina")`` reads, so it must not claim a reader.
        result = slack_app_module.halt_strategy("Festina", actor="U0SLACK")
        assert result["effect"] == "none"
        assert result["note"] == _NO_READER_NOTE

    def test_confirm_handler_posts_the_honest_text(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C0OPS")
        client = _run_confirm_halt(slack_app_module, "momo_v3")
        client.chat_postMessage.assert_awaited_once()
        kwargs = client.chat_postMessage.await_args.kwargs
        assert kwargs["channel"] == "C0OPS"
        assert kwargs["text"] == (
            ":warning: <@U0SLACK> /sibyl halt `momo_v3`: " + _NO_READER_NOTE + " "
            "(reason: manual via slack actor=U0SLACK)"
        )
        assert "halted strategy" not in kwargs["text"]

    def test_confirm_handler_posts_the_reader_note_for_a_reader_key(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C0OPS")
        client = _run_confirm_halt(slack_app_module, "put_write")
        kwargs = client.chat_postMessage.await_args.kwargs
        assert kwargs["text"] == (
            ":rotating_light: <@U0SLACK> /sibyl halt `put_write`: "
            + _READER_NOTES["put_write"]
            + " (reason: manual via slack actor=U0SLACK)"
        )

    def test_confirm_handler_still_writes_the_halt_file_and_audit(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        # Control: the honest text must not change what the halt DOES.
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C0OPS")
        _run_confirm_halt(slack_app_module, "momo_v3")
        halt_file = isolated_data_dir / "kill_switches" / "momo_v3.halted"
        assert halt_file.exists()
        assert json.loads(halt_file.read_text())["reason"] == "manual via slack actor=U0SLACK"
        audit = (isolated_data_dir / "audit_trail.jsonl").read_text().splitlines()
        entry = json.loads(audit[-1])
        assert (entry["action"], entry["target"], entry["actor"]) == ("halt", "momo_v3", "U0SLACK")

    def test_halt_modal_states_the_effect_before_confirm(self, slack_app_module):
        view = slack_app_module.render_confirm_modal(
            action="halt", strategy="momo_v3", callback_id="sibyl_confirm_halt"
        )
        assert f"*Effect:* {_NO_READER_NOTE}" in view["blocks"][0]["text"]["text"]
        view = slack_app_module.render_confirm_modal(
            action="halt", strategy="festina", callback_id="sibyl_confirm_halt"
        )
        assert f"*Effect:* {_READER_NOTES['festina']}" in view["blocks"][0]["text"]["text"]

    def test_resume_modal_carries_no_halt_effect(self, slack_app_module):
        view = slack_app_module.render_confirm_modal(
            action="resume", strategy="momo_v3", callback_id="sibyl_confirm_resume"
        )
        assert "*Effect:*" not in view["blocks"][0]["text"]["text"]


# ---------------------------------------------------------------------------
# Recommendation resolve
# ---------------------------------------------------------------------------


class TestResolveRecommendation:
    def _seed_rec(self, slack_app_module):
        from sibyl.monitoring.recommendations import (
            RecommendationQueue,
            TradeRecommendation,
        )

        rec = TradeRecommendation.create(
            strategy="festina",
            ticker="AAPL",
            side="BUY",
            qty=10,
            est_price=170.0,
            reason="strong conviction",
            confidence=0.7,
            risk_cents=10_000,
        )
        q = RecommendationQueue()
        q.append(rec)
        return rec.request_id

    def test_approve_marks_status_and_audits(self, slack_app_module, isolated_data_dir):
        rec_id = self._seed_rec(slack_app_module)
        result = slack_app_module.resolve_recommendation(rec_id, "approve", actor="U0SLACK")
        assert result == {
            "ok": True,
            "rec_id": rec_id,
            "decision": "approve",
            "strategy": "festina",
        }
        from sibyl.monitoring.recommendations import RecommendationQueue

        rec = RecommendationQueue().get(rec_id)
        assert rec is not None
        assert rec.status == "approved"
        # Audit
        audit = (isolated_data_dir / "audit_trail.jsonl").read_text().splitlines()
        entry = json.loads(audit[-1])
        assert entry["action"] == "approve"
        assert entry["target"] == rec_id

    def test_reject_marks_status(self, slack_app_module, isolated_data_dir):
        rec_id = self._seed_rec(slack_app_module)
        result = slack_app_module.resolve_recommendation(rec_id, "reject", actor="U0OP")
        assert result["ok"] is True
        from sibyl.monitoring.recommendations import RecommendationQueue

        rec = RecommendationQueue().get(rec_id)
        assert rec.status == "rejected"

    def test_unknown_rec_id(self, slack_app_module, isolated_data_dir):
        result = slack_app_module.resolve_recommendation("rec-nonexistent", "approve", actor="U0OP")
        assert result["ok"] is False

    def test_unknown_decision(self, slack_app_module, isolated_data_dir):
        result = slack_app_module.resolve_recommendation("rec-anything", "yolo", actor="U0OP")
        assert result["ok"] is False


# ---------------------------------------------------------------------------
# Dashboard allowlist
# ---------------------------------------------------------------------------


class TestDashboard:
    def test_live_allowed(self, slack_app_module):
        assert slack_app_module.validate_dashboard_name("live") == "live"

    def test_risk_allowed(self, slack_app_module):
        assert slack_app_module.validate_dashboard_name("risk") == "risk"

    def test_injection_rejected(self, slack_app_module):
        assert slack_app_module.validate_dashboard_name("injection") is None

    def test_url_path_attempt_rejected(self, slack_app_module):
        # Path traversal style — characters get stripped, "live" remains but
        # the slug "evillive" is not in the allowlist.
        assert slack_app_module.validate_dashboard_name("../evil-live") is None

    def test_url_format(self, slack_app_module):
        url = slack_app_module.dashboard_url("live")
        assert url.endswith("/d/live")


# ---------------------------------------------------------------------------
# Audit trail format
# ---------------------------------------------------------------------------


class TestAudit:
    def test_audit_entry_schema(self, slack_app_module, isolated_data_dir):
        slack_app_module.write_audit(
            actor="U0SLACK",
            action="halt",
            target="momo_v3",
            extra={"reason": "test"},
        )
        path = isolated_data_dir / "audit_trail.jsonl"
        entry = json.loads(path.read_text().splitlines()[-1])
        for key in ("event_type", "actor", "action", "target", "source", "ts", "request_id"):
            assert key in entry, f"missing {key}"
        assert entry["event_type"] == "operator_override"
        assert entry["source"] == "slack"
        assert entry["reason"] == "test"


# ---------------------------------------------------------------------------
# Env var validation / build_app
# ---------------------------------------------------------------------------


class TestBuildApp:
    def test_missing_env_raises_friendly_error(self, slack_app_module, monkeypatch):
        for v in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET"):
            monkeypatch.delenv(v, raising=False)
        with pytest.raises(RuntimeError) as exc:
            slack_app_module.build_app()
        msg = str(exc.value)
        assert "SLACK_BOT_TOKEN" in msg
        assert "SLACK_APP_TOKEN" in msg
        assert "SLACK_SIGNING_SECRET" in msg

    def test_check_env_returns_missing_list(self, slack_app_module, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
        missing = slack_app_module._check_env()
        assert "SLACK_APP_TOKEN" in missing
        assert "SLACK_SIGNING_SECRET" in missing
        assert "SLACK_BOT_TOKEN" not in missing

    def test_build_app_constructs_async_app(self, slack_app_module, monkeypatch):
        """All env present + slack_bolt mocked: build_app should succeed.

        We mock the slack_bolt.async_app module so the test does not require
        the optional [ops] extra to be installed. The signing-secret param
        is what AsyncApp uses to construct the SignatureVerifier internally
        — we just assert it is forwarded.
        """
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-stub")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "sig-stub")
        constructed: dict = {}

        class FakeAsyncApp:
            def __init__(self, *, token, signing_secret):
                constructed["token"] = token
                constructed["signing_secret"] = signing_secret
                self.handlers: list = []

            def command(self, name):
                def deco(fn):
                    self.handlers.append(("command", name, fn))
                    return fn

                return deco

            def view(self, name):
                def deco(fn):
                    self.handlers.append(("view", name, fn))
                    return fn

                return deco

            def action(self, pattern):
                def deco(fn):
                    self.handlers.append(("action", pattern, fn))
                    return fn

                return deco

        fake_async_app_module = types.ModuleType("slack_bolt.async_app")
        fake_async_app_module.AsyncApp = FakeAsyncApp
        fake_top = types.ModuleType("slack_bolt")
        fake_top.async_app = fake_async_app_module
        with patch.dict(
            sys.modules,
            {"slack_bolt": fake_top, "slack_bolt.async_app": fake_async_app_module},
        ):
            bolt = slack_app_module.build_app()
        assert constructed == {"token": "xoxb-stub", "signing_secret": "sig-stub"}
        # One slash command, two view submissions, one action handler.
        kinds = [h[0] for h in bolt.handlers]
        assert kinds.count("command") == 1
        assert kinds.count("view") == 2
        assert kinds.count("action") >= 1


# ---------------------------------------------------------------------------
# Block-action button shares the same code path as the slash command
# ---------------------------------------------------------------------------


class TestRecActionButton:
    """Exercise the slack_bolt action handler with a fake slack_bolt."""

    def test_button_click_delegates_to_resolve(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        from sibyl.monitoring.recommendations import (
            RecommendationQueue,
            TradeRecommendation,
        )

        rec = TradeRecommendation.create(
            strategy="festina",
            ticker="AAPL",
            side="BUY",
            qty=1,
            est_price=170.0,
            reason="x",
            confidence=0.5,
            risk_cents=100,
        )
        RecommendationQueue().append(rec)

        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "sig")

        registered: dict = {}

        class FakeAsyncApp:
            def __init__(self, **kwargs):
                pass

            def command(self, name):
                def deco(fn):
                    registered["command"] = fn
                    return fn

                return deco

            def view(self, name):
                def deco(fn):
                    registered.setdefault("view", []).append(fn)
                    return fn

                return deco

            def action(self, pattern):
                def deco(fn):
                    registered["action"] = fn
                    return fn

                return deco

        fake_async_app_module = types.ModuleType("slack_bolt.async_app")
        fake_async_app_module.AsyncApp = FakeAsyncApp
        fake_top = types.ModuleType("slack_bolt")
        fake_top.async_app = fake_async_app_module
        with patch.dict(
            sys.modules,
            {"slack_bolt": fake_top, "slack_bolt.async_app": fake_async_app_module},
        ):
            slack_app_module.build_app()

        action_handler = registered["action"]
        ack = AsyncMock()
        respond = AsyncMock()
        body = {"user": {"id": "U0SLACK"}}
        action = {"action_id": "rec_approve", "value": rec.request_id}

        import asyncio

        asyncio.run(action_handler(ack, body, action, respond))

        # Side effects
        ack.assert_awaited_once()
        respond.assert_awaited_once()
        kwargs = respond.await_args.kwargs
        assert kwargs.get("replace_original") is True
        assert "approve" in kwargs.get("text", "").lower()
        # Underlying queue state changed — same code path as the slash cmd.
        assert RecommendationQueue().get(rec.request_id).status == "approved"


# ---------------------------------------------------------------------------
# Audit trail path resolves under SIBYL_DATA_DIR
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# P1c: incident action buttons (ack/snooze/resolve/pin)
# ---------------------------------------------------------------------------


class TestIncidentActionButton:
    """Exercise the incident action handler with a fake slack_bolt.

    Uses its OWN FakeAsyncApp (captures every action handler by pattern, in
    a dict) — deliberately NOT the shared single-slot fixture other tests
    in this file use, so this test is independent of where in
    _register_handlers the new handler is placed relative to rec_decision.
    """

    def _build_app_capturing_all_actions(self, slack_app_module, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "sig")

        actions: dict = {}

        class FakeAsyncApp:
            def __init__(self, **kwargs):
                pass

            def command(self, name):
                def deco(fn):
                    return fn

                return deco

            def view(self, name):
                def deco(fn):
                    return fn

                return deco

            def action(self, pattern):
                def deco(fn):
                    actions[pattern] = fn
                    return fn

                return deco

        fake_async_app_module = types.ModuleType("slack_bolt.async_app")
        fake_async_app_module.AsyncApp = FakeAsyncApp
        fake_top = types.ModuleType("slack_bolt")
        fake_top.async_app = fake_async_app_module
        with patch.dict(
            sys.modules,
            {"slack_bolt": fake_top, "slack_bolt.async_app": fake_async_app_module},
        ):
            slack_app_module.build_app()
        return actions

    def _incident_handler(self, actions: dict):
        from sibyl.monitoring.slack_app import INCIDENT_ACTION_RE

        return actions[INCIDENT_ACTION_RE]

    def test_button_click_delegates_to_handle_incident_action(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        """Patch target note: ``resolve_incident_action`` (Step 3) does a
        LOCAL import of ``handle_incident_action`` inside its own function
        body (matching this file's existing lazy-import convention for
        ``RecommendationQueue``), not a module-level import in
        ``slack_app.py``. The local import re-resolves fresh on every call,
        so the correct patch target is the ORIGINAL defining module
        (``incident_slack_actions.handle_incident_action``), not
        ``slack_app.handle_incident_action`` — the latter doesn't exist as
        a module-level attribute and patching it would silently no-op."""
        import asyncio

        actions = self._build_app_capturing_all_actions(slack_app_module, monkeypatch)
        handler = self._incident_handler(actions)

        with patch(
            "sibyl.monitoring.incident_slack_actions.handle_incident_action",
            return_value={"ok": True, "text": ":white_check_mark: resolved by <@U0>"},
        ) as mock_handle:
            ack = AsyncMock()
            respond = AsyncMock()
            body = {"user": {"id": "U0"}}
            action = {"action_id": "incident_resolve", "value": "42"}

            asyncio.run(handler(ack, body, action, respond))

        ack.assert_awaited_once()
        respond.assert_awaited_once()
        mock_handle.assert_called_once()
        call_args = mock_handle.call_args[0]
        assert call_args[0] == "incident_resolve"
        assert call_args[1] == 42
        assert call_args[2] == "U0"
        kwargs = respond.await_args.kwargs
        assert kwargs.get("replace_original") is True
        assert "resolved" in kwargs.get("text", "").lower()

    def test_button_click_renders_error_result(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        import asyncio

        actions = self._build_app_capturing_all_actions(slack_app_module, monkeypatch)
        handler = self._incident_handler(actions)

        with patch(
            "sibyl.monitoring.incident_slack_actions.handle_incident_action",
            return_value={
                "ok": False,
                "error": "no GitHub ticket yet — try again in a few minutes",
            },
        ):
            ack = AsyncMock()
            respond = AsyncMock()
            body = {"user": {"id": "U0"}}
            action = {"action_id": "incident_pin", "value": "42"}

            asyncio.run(handler(ack, body, action, respond))

        kwargs = respond.await_args.kwargs
        assert "no github ticket yet" in kwargs.get("text", "").lower()

    def test_existing_rec_action_test_still_passes_unaffected(self):
        """Documents the ordering constraint this task must preserve — see
        TestRecActionButton.test_button_click_delegates_to_resolve, which
        is NOT modified by this task and must keep passing."""
        assert True  # enforced by running the full file in Step 4/5, not here


def test_audit_path_under_env_data_dir(monkeypatch, tmp_path):
    """Sanity: SIBYL_DATA_DIR controls where the audit JSONL lands."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    if "sibyl.monitoring.slack_app" in sys.modules:
        del sys.modules["sibyl.monitoring.slack_app"]
    from sibyl.monitoring import slack_app

    assert slack_app._audit_trail_path() == tmp_path / "audit_trail.jsonl"
