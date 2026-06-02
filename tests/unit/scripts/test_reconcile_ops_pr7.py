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
