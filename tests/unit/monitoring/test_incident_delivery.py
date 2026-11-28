"""``monitoring/incident_delivery.py``: Slack AND the incident ingress, driven directly and
reported per side, and the incident store read as the truth (#2427's lessons)."""

from __future__ import annotations

import logging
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
    def __init__(self, *, raises: bool = False, rows: list[dict[str, Any]] | None = None,
                 read_raises: bool = False) -> None:  # fmt: skip
        self.raises, self.handled = raises, []
        outer = self

        class _S:
            def latest_incidents(self, event_type: str) -> list[dict[str, Any]]:
                if read_raises:
                    raise ConnectionError("incidents: statement timeout")
                outer.read = event_type
                return list(rows or [])

        self.store = _S()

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


def _on(monkeypatch: pytest.MonkeyPatch, ingress: Any) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)


def test_the_webhook_stack_s_own_incident_hook_is_disabled(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else ``from_env`` auto-attaches the ingress and every event is ingested twice."""
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    assert D.deliver("single_look_stuck", "m", _details(), "critical") == D.Delivery(
        slack=True, incident=False
    )
    assert slack["hook"] is D._no_hook


def test_the_ingress_is_driven_directly_with_the_entity(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ingress = _Ingress()
    _on(monkeypatch, ingress)
    assert D.deliver("single_look_stuck", "m", _details(), "critical") == D.Delivery(
        slack=True, incident=True
    )
    ((kw),) = ingress.handled
    assert (kw["event_type"], kw["domain"], kw["entity"]) == (
        "single_look_stuck",
        "weather",
        "weather_blend_x",
    )


def test_an_ingress_error_is_reported_as_not_reached_and_warned(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _on(monkeypatch, _Ingress(raises=True))
    with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.incident_delivery"):
        got = D.deliver("single_look_stuck", "m", _details(), "critical")
    assert got == D.Delivery(slack=True, incident=False)  # Slack's answer is kept
    assert any("ingress raised" in r.getMessage() for r in caplog.records)


def test_enabled_but_unreachable_is_not_reached(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, None)
    assert D.deliver("single_look_stuck", "m", _details(), "critical").incident is False


def test_a_slack_failure_is_reported_as_such(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, _Ingress())
    slack["notifier"].ok = False
    assert D.deliver("single_look_stuck", "m", _details(), "critical") == D.Delivery(
        slack=False, incident=True
    )


# ── latest_incident: the truth, never "none" when unreadable ─────────────────────


@pytest.mark.parametrize(("enabled", "ingress"), [("0", _Ingress()), ("1", None)],
                         ids=["disabled", "unreachable"])  # fmt: skip
def test_an_unavailable_truth_raises(
    monkeypatch: pytest.MonkeyPatch, enabled: str, ingress: Any
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", enabled)
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    with pytest.raises(D.IncidentTruthUnavailable):
        D.latest_incident("single_look_stuck", "weather")


def test_a_failed_read_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    _on(monkeypatch, _Ingress(read_raises=True))
    with pytest.raises(ConnectionError):
        D.latest_incident("single_look_stuck", "weather")


def test_the_domain_s_latest_row_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": 3, "domain": "crypto"}, {"id": 7, "domain": "weather"}]
    ingress = _Ingress(rows=rows)
    _on(monkeypatch, ingress)
    assert D.latest_incident("single_look_stuck", "weather") == {"id": 7, "domain": "weather"}
    assert ingress.read == "single_look_stuck"
    assert D.latest_incident("single_look_stuck", "nhl") is None


# ── the two halves, for a producer whose page and record differ ──────────────────


def test_record_incident_drives_only_the_ingress(
    slack: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ingress = _Ingress()
    _on(monkeypatch, ingress)
    assert D.record_incident("system", "m", _details(), "critical") is True
    assert slack["notifier"].sent == []
    assert ingress.handled[0]["severity"] == "critical"


def test_record_incident_is_false_when_incidents_are_off_or_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    assert D.record_incident("system", "m", {}, "critical") is False
    _on(monkeypatch, None)
    assert D.record_incident("system", "m", {}, "critical") is False


def test_notifier_without_incident_hook_disables_the_hook(slack: dict[str, Any]) -> None:
    D.notifier_without_incident_hook()
    assert slack["hook"] is D._no_hook
