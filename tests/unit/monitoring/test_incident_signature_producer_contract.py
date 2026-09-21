"""The parsers are coupled to producer COPY. Drive the producers and prove it.

``_LEDGER_DRIFT_PREFIX_RE`` and ``_FROZEN_BOOKS_PREFIX_RE`` match exact wording
(``book(s)``, ``fold MISMATCH``, the ``- <book>: …`` bullet) that lives in two
other files. Every other test in this area uses frozen string literals
transcribed by hand, so a one-word copyedit in a producer — ``on 3 book(s):`` to
``on 3 books:`` — silently drops the family back to per-set forking and revives
the flood with the whole suite green. That is the exact failure mode this file
exists to catch, raised by the 2026-09-16 panel round as "the most instructive
mutation": it is invisible to every fixture-based test by construction.

So: call the REAL producers, capture what they actually send, and assert the
canonicalizer recognises it. A consumer never driven is never tested — and here
the producer is the half that drifts.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.incident_signature import canonical_membership_free, compute_signature

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SOAK = _REPO_ROOT / "scripts" / "paper_ledger_soak.py"


@pytest.fixture(scope="module")
def soak():
    """Load ``scripts/paper_ledger_soak.py`` — the repo does not import
    ``scripts.*`` as a package (same pattern as test_incident_reconcile.py)."""
    spec = importlib.util.spec_from_file_location("sibyl_paper_ledger_soak", _SOAK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sibyl_paper_ledger_soak"] = module
    spec.loader.exec_module(module)
    return module


class _CapturingNotifier:
    """Stands in for ``WebhookNotifier``; records what the producer sent."""

    sent: list[dict[str, Any]] = []

    @classmethod
    def from_env(cls) -> _CapturingNotifier:
        return cls()

    def notify_sync(
        self, event_type: str, message: str, details: Any = None, severity: str = "warning"
    ) -> bool:
        type(self).sent.append(
            {
                "event_type": event_type,
                "message": message,
                "details": details,
                "severity": severity,
            }
        )
        return True


@pytest.fixture
def capture(monkeypatch):
    """Both producers do a function-local ``from sibyl.monitoring.webhooks import
    WebhookNotifier``, so patching the attribute on that module reaches them.

    ``SIBYL_PAPER_LEDGER_CANONICAL`` decides the soak's shadow/canonical wording
    and is set in `/etc/sibyl/env` on the production host, so three panel legs
    independently called these tests non-hermetic. They are hermetic: the repo's
    autouse `_neutralize_operational_flags` in `tests/conftest.py` already names
    that variable in `_OPERATIONAL_FLAG_ENV_VARS` and `delenv`s it. Verified —
    `SIBYL_PAPER_LEDGER_CANONICAL=1 pytest <this file>` is 5 passed. The
    canonical-mode test below re-sets it with `monkeypatch.setenv`, which runs
    after that fixture and wins (conftest says so explicitly)."""
    _CapturingNotifier.sent = []
    monkeypatch.setattr(
        "sibyl.monitoring.webhooks.WebhookNotifier", _CapturingNotifier, raising=True
    )
    return _CapturingNotifier


def test_the_real_ledger_soak_message_is_recognised_by_its_parser(soak, capture):
    """Drive ``scripts/paper_ledger_soak.py::_fire_webhook`` and parse what it
    actually emits. Both producers swallow their own exceptions, so asserting a
    message was captured is part of the contract, not a formality."""
    soak._fire_webhook(
        [
            {"domain": "equities_252d", "cash_delta_cents": 0, "realized_delta_cents": 18901},
            {"domain": "vrp", "cash_delta_cents": 0, "realized_delta_cents": -177},
        ]
    )

    assert len(capture.sent) == 1
    sent = capture.sent[0]
    assert sent["event_type"] == "ledger_drift"

    parsed = canonical_membership_free(sent["message"])
    assert parsed is not None, (
        f"the ledger-drift parser no longer recognises its own producer's wording: "
        f"{sent['message']!r} — the family has silently reverted to per-set forking"
    )
    key, detail = parsed
    assert key == "paper-ledger shadow fold mismatch books=*"
    assert detail == "books=equities_252d,vrp"


def test_the_real_ledger_soak_message_collapses_across_book_sets(soak, capture):
    """The end the whole change is for, driven through the producer: two runs
    with different drifted books, one signature."""
    soak._fire_webhook([{"domain": "vrp", "cash_delta_cents": 0, "realized_delta_cents": -177}])
    soak._fire_webhook(
        [
            {"domain": "vrp", "cash_delta_cents": 0, "realized_delta_cents": -177},
            {"domain": "futures", "cash_delta_cents": 5130, "realized_delta_cents": 116},
        ]
    )

    assert len(capture.sent) == 2
    one, _ = compute_signature("ledger_drift", None, None, capture.sent[0]["message"])
    two, _ = compute_signature("ledger_drift", None, None, capture.sent[1]["message"])
    assert one == two


def test_the_real_canonical_mode_message_is_recognised_and_stays_distinct(
    soak, capture, monkeypatch
):
    """The mode is read from ``SIBYL_PAPER_LEDGER_CANONICAL`` by the producer, so
    the only way to know the parser matches its CANONICAL wording is to set the
    flag and drive it."""
    soak._fire_webhook([{"domain": "vrp", "cash_delta_cents": 0, "realized_delta_cents": -177}])
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
    soak._fire_webhook([{"domain": "vrp", "cash_delta_cents": 0, "realized_delta_cents": -177}])

    shadow_msg, canonical_msg = (s["message"] for s in capture.sent)
    assert capture.sent[0]["severity"] == "warning"
    assert capture.sent[1]["severity"] == "critical"

    assert canonical_membership_free(shadow_msg)[0] == "paper-ledger shadow fold mismatch books=*"
    assert (
        canonical_membership_free(canonical_msg)[0]
        == "paper-ledger canonical fold mismatch books=*"
    )
    shadow_sig, _ = compute_signature("ledger_drift", None, None, shadow_msg)
    canonical_sig, _ = compute_signature("ledger_drift", None, None, canonical_msg)
    assert shadow_sig != canonical_sig


def test_the_real_ledger_soak_message_parses_at_fleet_scale(soak, capture):
    """Every driven case above fires 1-2 books; the fleet has 18 paper books.
    A long book list is where a producer's formatting is most likely to differ
    from its short form, and where a transport-side length cap would bite
    (panel round 2). Drive it with the whole roster and assert every one of them
    survives the parse."""
    books = [
        "copy_trader",
        "crypto",
        "economics",
        "equities",
        "equities_30d",
        "equities_60d",
        "equities_90d",
        "equities_120d",
        "equities_250d",
        "equities_252d",
        "futures",
        "futures_commodity",
        "harvester",
        "mlb",
        "mm_economics",
        "nhl",
        "vrp",
        "weather_ensemble",
    ]
    soak._fire_webhook(
        [
            {"domain": b, "cash_delta_cents": i, "realized_delta_cents": -i}
            for i, b in enumerate(books, start=1)
        ]
    )

    assert len(capture.sent) == 1
    parsed = canonical_membership_free(capture.sent[0]["message"])
    assert parsed is not None
    assert parsed[1] == "books=" + ",".join(sorted(books))


def test_the_real_book_dormancy_message_is_recognised_by_its_parser(capture):
    """Drive ``cli.__init__._post_book_dormancy_alert`` on ``BookHealth`` rows
    produced by the real ``assess_book_health``, so the bullet wording, the book
    names and the counters all come from production code."""
    from sibyl.cli import _post_book_dormancy_alert
    from sibyl.monitoring.book_dormancy import assess_book_health

    now = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)
    flat = [
        {"ts": (now - timedelta(hours=i)).isoformat(), "equity_cents": 1_000_00}
        for i in range(48, 0, -1)
    ]
    frozen = [
        assess_book_health(book, flat, now=now, window_days=3.0) for book in ("mm_economics", "nhl")
    ]
    assert all(h.frozen for h in frozen), "fixture must actually be frozen or this proves nothing"

    _post_book_dormancy_alert(frozen, window_days=3.0)

    assert len(capture.sent) == 1
    sent = capture.sent[0]
    assert sent["event_type"] == "system"

    parsed = canonical_membership_free(sent["message"])
    assert parsed is not None, (
        f"the frozen-book parser no longer recognises its own producer's wording: "
        f"{sent['message']!r} — the family has silently reverted to per-set forking"
    )
    key, detail = parsed
    assert key == "paper books frozen=*"
    assert detail == "frozen_books=mm_economics,nhl"


def test_the_real_book_dormancy_message_collapses_across_book_sets(capture):
    from sibyl.cli import _post_book_dormancy_alert
    from sibyl.monitoring.book_dormancy import assess_book_health

    now = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)
    flat = [
        {"ts": (now - timedelta(hours=i)).isoformat(), "equity_cents": 1_000_00}
        for i in range(48, 0, -1)
    ]

    def health(*books):
        return [assess_book_health(b, flat, now=now, window_days=3.0) for b in books]

    _post_book_dormancy_alert(health("mm_economics", "nhl"), window_days=3.0)
    _post_book_dormancy_alert(health("mm_economics", "nhl", "vrp"), window_days=3.0)

    assert len(capture.sent) == 2
    two, _ = compute_signature("system", None, None, capture.sent[0]["message"])
    three, _ = compute_signature("system", None, None, capture.sent[1]["message"])
    assert two == three


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
