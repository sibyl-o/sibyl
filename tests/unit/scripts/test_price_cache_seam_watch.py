"""The seam auditor's finding must reach a HUMAN, not just stdout.

``scripts/audit_price_cache_adjustment.py`` prints a report and always exits 0.
Scheduling that alone would move the failure from "runs nowhere" to "runs into
the journal", which is the same class of failure this repo keeps hitting (a
detector that fires into a channel nobody reads).

``scripts/price_cache_seam_watch.py`` is the consumer wrapper: it runs the
detector unchanged, persists a machine-readable artifact, and — when a ticker is
flagged — fires ``price_cache_seam`` through ``WebhookNotifier``, which routes to
Slack **and** (via ``WebhookNotifier.from_env``'s auto-attached incident hook)
into ``IncidentIngress`` → the incident store → a deduped GitHub issue. It then
exits 1 so the systemd unit records the finding.

These tests pin the consumption contract, including the two ways it can go
silently dark:

* an event type missing from ``webhooks.ALL_EVENT_TYPES`` makes ``notify()``
  return False and deliver NOTHING (the 2026-07-16 paper-daemon-down class);
* an event type missing from ``incident_policy.INCIDENT_EVENT_TYPES`` still
  delivers, but is never *tracked* — it can't open or dedupe a GitHub issue.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_WATCH = REPO_ROOT / "scripts" / "price_cache_seam_watch.py"


def _load_watch() -> Any:
    """Load the watcher by path (``scripts/`` is not an importable package)."""
    spec = importlib.util.spec_from_file_location("price_cache_seam_watch", _WATCH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["price_cache_seam_watch"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeNotifier:
    """Stand-in for WebhookNotifier — records notify_sync calls."""

    calls: list[dict[str, Any]] = []

    @classmethod
    def from_env(cls) -> _FakeNotifier:
        return cls()

    def notify_sync(
        self,
        event_type: str,
        message: str,
        details: dict | None = None,
        *,
        severity: str | None = None,
    ) -> bool:
        type(self).calls.append(
            {
                "event_type": event_type,
                "message": message,
                "details": details or {},
                "severity": severity,
            }
        )
        return True


@pytest.fixture()
def notifier(monkeypatch: pytest.MonkeyPatch) -> type[_FakeNotifier]:
    _FakeNotifier.calls = []
    import sibyl.monitoring.webhooks as webhooks

    monkeypatch.setattr(webhooks, "WebhookNotifier", _FakeNotifier)
    return _FakeNotifier


def _seam_frame() -> pd.DataFrame:
    """A 4:1 un-back-adjusted seam: close /4, volume x4, $-volume continuous.

    Satisfies all four detector legs (ratio ~= 1/4, volume >= 2x inverse, no
    >=50% retrace within 3 bars, dollar-volume ratio 1.0).
    """
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-02", periods=10)]
    closes = [400.0] * 5 + [100.0] * 5
    volumes = [1_000_000.0] * 5 + [4_000_000.0] * 5
    return pd.DataFrame({"date": pd.to_datetime(dates), "close": closes, "volume": volumes})


def _clean_frame() -> pd.DataFrame:
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-02", periods=10)]
    closes = [100.0 + i for i in range(10)]
    volumes = [1_000_000.0] * 10
    return pd.DataFrame({"date": pd.to_datetime(dates), "close": closes, "volume": volumes})


def test_seam_fires_a_webhook_and_exits_42(tmp_path: Path, notifier: type[_FakeNotifier]) -> None:
    prices = tmp_path / "prices"
    prices.mkdir()
    _seam_frame().to_parquet(prices / "CRWD.parquet")

    mod = _load_watch()
    artifact = tmp_path / "seam.json"
    rc = mod.main(["--data-dir", str(prices), "--artifact", str(artifact)])

    assert rc == 42, "a seam finding must exit 42 so the systemd unit records it"
    assert len(notifier.calls) == 1, f"expected exactly one alert, got {notifier.calls}"
    call = notifier.calls[0]
    assert call["event_type"] == "price_cache_seam"
    assert call["severity"] == "warning"
    assert "CRWD" in call["message"]
    assert "CRWD" in call["details"]["tickers"]


def test_clean_cache_is_silent_and_exits_0(tmp_path: Path, notifier: type[_FakeNotifier]) -> None:
    prices = tmp_path / "prices"
    prices.mkdir()
    _clean_frame().to_parquet(prices / "AAPL.parquet")

    mod = _load_watch()
    rc = mod.main(["--data-dir", str(prices), "--artifact", str(tmp_path / "s.json")])

    assert rc == 0
    assert notifier.calls == [], "a clean cache must not page anybody"


def test_artifact_records_the_verdict_for_the_dashboard(
    tmp_path: Path, notifier: type[_FakeNotifier]
) -> None:
    prices = tmp_path / "prices"
    prices.mkdir()
    _seam_frame().to_parquet(prices / "CRWD.parquet")
    _clean_frame().to_parquet(prices / "AAPL.parquet")

    mod = _load_watch()
    artifact = tmp_path / "nested" / "seam.json"
    mod.main(["--data-dir", str(prices), "--artifact", str(artifact)])

    record = json.loads(artifact.read_text())
    assert record["n_tickers_audited"] == 2
    assert record["flagged"]["CRWD"][0]["date"] == "2024-01-09"
    assert "AAPL" not in record["flagged"]
    assert record["generated_at"]


def test_webhook_failure_does_not_swallow_the_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alerting is best-effort; the FINDING is not.

    If Slack/PG is down the wrapper must still exit 1 (and print the report) —
    an unreachable notifier must never make a real seam look like a clean run.
    """
    prices = tmp_path / "prices"
    prices.mkdir()
    _seam_frame().to_parquet(prices / "CRWD.parquet")

    import sibyl.monitoring.webhooks as webhooks

    class _Exploding:
        @classmethod
        def from_env(cls):  # noqa: ANN206
            raise RuntimeError("slack down")

    monkeypatch.setattr(webhooks, "WebhookNotifier", _Exploding)

    mod = _load_watch()
    rc = mod.main(["--data-dir", str(prices), "--artifact", str(tmp_path / "s.json")])
    assert rc == 42


def test_event_type_is_deliverable_and_trackable() -> None:
    """Registration is what separates an alert from a silent no-op.

    ``notify()`` rejects anything outside ALL_EVENT_TYPES and returns False —
    that is how six alert paths (paper_daemon_down included) were dark until
    2026-07-16. The incident allowlist is the second half: it is what turns the
    alert into a deduped, closeable GitHub issue rather than one more Slack line.
    """
    from sibyl.monitoring import incident_policy
    from sibyl.monitoring.webhooks import (
        ALL_EVENT_TYPES,
        DEFAULT_SEVERITY,
        EVENT_PRICE_CACHE_SEAM,
        severity_for,
    )

    assert EVENT_PRICE_CACHE_SEAM == "price_cache_seam"
    assert EVENT_PRICE_CACHE_SEAM in ALL_EVENT_TYPES
    assert EVENT_PRICE_CACHE_SEAM in DEFAULT_SEVERITY
    assert severity_for(EVENT_PRICE_CACHE_SEAM) == "warning"
    assert incident_policy.is_actionable(severity_for(EVENT_PRICE_CACHE_SEAM))
    assert incident_policy.is_known_incident_type(EVENT_PRICE_CACHE_SEAM), (
        "price_cache_seam is not on INCIDENT_EVENT_TYPES — it would still be "
        "projected (the allowlist fails open) but logged as an unrecognized "
        "source every single week."
    )
