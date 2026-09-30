"""``monitoring/incident_delivery.py``: Slack AND the incident ingress, driven directly,
and a recovery's acknowledgement read back from the store (#2427 round 2's lessons)."""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.monitoring import incident_delivery as D
from sibyl.monitoring import incident_hook


class _Notifier:
    def __init__(self, ok: bool = True) -> None:
        self.ok, self.sent = ok, []

    def notify_sync(self, event_type: str, message: str, details: dict, *, severity: str) -> bool:
        self.sent.append((event_type, severity))
        return self.ok


class _Ingress:
    def __init__(self, *, raises: bool = False, unacked: list[int] | None = None) -> None:
        self.raises, self.handled = raises, []
        self.store = type("S", (), {"unacknowledged_incidents": lambda s, e, d: unacked or []})()

    def handle(self, **kw: Any) -> None:
        if self.raises:
            raise ConnectionError("incidents: connection reset")
        self.handled.append(kw)


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from sibyl.monitoring import webhooks

    seen: dict[str, Any] = {"notifier": _Notifier()}

    def from_env(*, incident_hook: Any = None) -> _Notifier:
        seen["hook"] = incident_hook
        return seen["notifier"]

    monkeypatch.setattr(webhooks.WebhookNotifier, "from_env", staticmethod(from_env))
    return seen


def _details() -> dict[str, Any]:
    return {"domain": "weather", "model": "weather_blend_x", "cause": "look1_unreadable"}


def test_the_webhook_stack_s_own_incident_hook_is_disabled(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else ``from_env`` auto-attaches the ingress and every event is ingested twice."""
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    assert D.deliver("single_look_stuck", "m", _details(), "critical") is True
    assert slack["hook"] is D._no_hook


def test_the_ingress_is_driven_directly_with_the_entity(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ingress = _Ingress()
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    assert D.deliver("single_look_stuck", "m", _details(), "critical") is True
    ((kw),) = ingress.handled
    assert (kw["event_type"], kw["domain"], kw["entity"]) == (
        "single_look_stuck",
        "weather",
        "weather_blend_x",
    )


def test_an_ingress_error_propagates(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: _Ingress(raises=True))
    with pytest.raises(ConnectionError):
        D.deliver("single_look_stuck", "m", _details(), "critical")


def test_enabled_but_unreachable_is_not_delivered(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: None)
    assert D.deliver("single_look_stuck", "m", _details(), "critical") is False


def test_a_slack_failure_is_not_delivered(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    slack["notifier"].ok = False
    assert D.deliver("single_look_stuck", "m", _details(), "critical") is False


@pytest.mark.parametrize(
    ("enabled", "ingress", "expected"),
    [
        ("0", None, True),
        ("1", None, None),
        ("1", _Ingress(unacked=[]), True),
        ("1", _Ingress(unacked=[7]), False),
    ],
    ids=["disabled", "unreachable", "all-closing", "one-open"],
)
def test_acknowledged(
    monkeypatch: pytest.MonkeyPatch, enabled: str, ingress: Any, expected: Any
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", enabled)
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    assert D.acknowledged("single_look_stuck", "weather") is expected
