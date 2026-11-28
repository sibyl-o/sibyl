"""PR7 ops-hardening: soak all-skipped → YELLOW (M2) + reconcile drift escalation (H8)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


soak = _load("paper_ledger_soak")
reconcile = _load("positions_reconcile")


# ── M2: all-skipped soak is a visible YELLOW, not silent green ─────────


def test_soak_all_skipped_is_yellow(monkeypatch, capsys):
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: [
            {"book": "crypto", "ok": True, "skipped": "empty log"},
            {"book": "nfl", "ok": True, "skipped": "empty log"},
        ],
    )
    rc = soak.main(["--json", "--no-webhook"])
    out = json.loads(capsys.readouterr().out)
    assert out["all_skipped"] is True
    assert out["health"] == "yellow"
    assert rc == 0  # vacuous, not a failure — but no longer silently "green"


def test_soak_with_an_active_book_is_green(monkeypatch, capsys):
    monkeypatch.setattr(
        soak,
        "run_soak",
        lambda *a, **k: [
            {"book": "crypto", "ok": True, "skipped": "empty log"},
            {
                "book": "nfl",
                "ok": True,
                "n_events": 5,
                "cash_delta_cents": 0,
                "realized_delta_cents": 0,
            },
        ],
    )
    rc = soak.main(["--json", "--no-webhook"])
    out = json.loads(capsys.readouterr().out)
    assert out["all_skipped"] is False
    assert out["health"] == "green"
    assert rc == 0


# ── H8: positions-reconcile escalates breaches/errors ──────────────────


def test_escalate_fires_on_breach(monkeypatch):
    fired = {}

    class _FakeNotifier:
        @classmethod
        def from_env(cls):
            return cls()

        def notify_sync(self, event, msg, data, severity="info"):
            fired["event"] = event
            fired["severity"] = severity

    monkeypatch.setattr("sibyl.monitoring.webhooks.WebhookNotifier", _FakeNotifier)
    escalated = reconcile._escalate({"total_errors": 0}, {"n_breaches": 2})
    assert escalated is True
    assert fired["event"] == "positions_reconcile_drift"
    assert fired["severity"] == "critical"


def test_escalate_noop_when_clean(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("must not alert on a clean reconcile")

    monkeypatch.setattr("sibyl.monitoring.webhooks.WebhookNotifier.from_env", _boom)
    assert reconcile._escalate({"total_errors": 0}, {"n_breaches": 0}) is False


def test_escalate_failsoft_on_webhook_error(monkeypatch):
    class _Boom:
        @classmethod
        def from_env(cls):
            raise RuntimeError("webhook down")

    monkeypatch.setattr("sibyl.monitoring.webhooks.WebhookNotifier", _Boom)
    # Still reports escalation happened (the finding is real) even if dispatch fails.
    assert reconcile._escalate({"total_errors": 3}, {"n_breaches": 0}) is True


# ── 2026-11-28: errors with no breach are a warning of their own type ──


class _Recorder:
    fired: list[tuple[str, str, dict, str]] = []

    @classmethod
    def from_env(cls):
        return cls()

    def notify_sync(self, event, msg, data, severity="info"):
        type(self).fired.append((event, msg, data, severity))


def test_errors_without_breach_are_a_warning_not_drift(monkeypatch):
    """The chronic case: the IBKR gateway is unreachable, so a reconciler errors
    and nothing is found. That used to page CRITICAL as positions_reconcile_drift
    ("0 drift breach(es)")."""
    _Recorder.fired = []
    monkeypatch.setattr("sibyl.monitoring.webhooks.WebhookNotifier", _Recorder)
    summary = {
        "total_errors": 2,
        "cash_unreadable": [{"account": "ibkr:paper", "error": "gateway unreachable"}],
        "reconcilers": [
            {"reconciler_name": "ibkr", "errors": ["connect refused 127.0.0.1:4002"]},
            {"reconciler_name": "kalshi", "errors": []},
        ],
    }
    assert reconcile._escalate(summary, {"n_breaches": 0}) is True
    [(event, msg, data, severity)] = _Recorder.fired
    assert (event, severity) == ("positions_reconcile_error", "warning")
    assert "no drift breach" in msg
    # The failing reconciler is in the details, not the message: a name in the
    # message would fork the incident signature whenever the failing set changes.
    assert "ibkr" not in msg.lower()
    assert data["errored"] == [
        {"reconciler": "ibkr", "errors": ["connect refused 127.0.0.1:4002"]}
    ]
    assert data["cash_unreadable"] == summary["cash_unreadable"]


def test_breach_with_errors_stays_critical_drift():
    escalation = reconcile.escalation_for({"total_errors": 3}, {"n_breaches": 1})
    assert escalation is not None
    event, severity, msg = escalation
    assert (event, severity) == ("positions_reconcile_drift", "critical")
    assert "1 drift breach(es), 3 error(s)" in msg


def test_clean_run_has_no_escalation():
    assert reconcile.escalation_for({"total_errors": 0}, {"n_breaches": 0}) is None


def test_reconcile_error_event_is_registered_and_an_incident_type():
    from sibyl.monitoring import incident_policy, webhooks

    assert webhooks.EVENT_POSITIONS_RECONCILE_ERROR == "positions_reconcile_error"
    assert "positions_reconcile_error" in webhooks.ALL_EVENT_TYPES
    assert webhooks.severity_for("positions_reconcile_error") == "warning"
    assert incident_policy.is_known_incident_type("positions_reconcile_error")
    # No recovery event exists for it, so it must ride the TTL close.
    assert incident_policy.recovery_for("positions_reconcile_error") is None


def test_error_message_signature_is_stable_across_error_counts():
    from sibyl.monitoring.incident_signature import compute_signature

    one = reconcile.escalation_for({"total_errors": 1}, {"n_breaches": 0})
    five = reconcile.escalation_for({"total_errors": 5}, {"n_breaches": 0})
    assert one is not None and five is not None
    assert compute_signature(one[0], None, None, one[2]) == compute_signature(
        five[0], None, None, five[2]
    )
