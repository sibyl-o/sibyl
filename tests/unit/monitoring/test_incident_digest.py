"""Tests for :mod:`sibyl.monitoring.incident_digest`.

Pure-builder coverage only: every test constructs a ``DigestSnapshot``
directly (no DB). ``load_snapshot`` is a thin read-only PG loader exercised
by Task 7's script tests (a fake loader is injected there); real-PG
integration coverage would live under ``tests/integration/`` and is
deliberately out of scope here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.incident_digest import DigestSnapshot, build_digest

SIG = "risk_breach|||liquidity block: ..."


def _snap(**kw: Any) -> DigestSnapshot:
    base: dict[str, Any] = dict(
        as_of=datetime(2026, 7, 29, 13, 0, tzinfo=UTC),
        open_by_severity={"critical": 1, "warning": 3},
        top_open=[
            {
                "signature_debug": SIG,
                "severity": "warning",
                "occurrence_count": 716,
                "first_seen_at": datetime(2026, 7, 26, 1, 0, tzinfo=UTC),
                "last_seen_at": datetime(2026, 7, 29, 12, 59, tzinfo=UTC),
                "muted_until": None,
            }
        ],
        opened_24h=2,
        escalated_24h=1,
        mutes_expiring=[],
    )
    base.update(kw)
    return DigestSnapshot(**base)


class TestBuildDigest:
    def test_full_digest_shape(self) -> None:
        out = build_digest(_snap())
        assert out is not None
        text, blocks = out
        assert "4 open" in text  # 1 critical + 3 warning
        assert "716" in str(blocks)  # top-open occurrence
        assert "1 escalation" in str(blocks)  # escalations section
        # Finding B (spec §3.2): each top-open line carries its age range.
        assert "07-26 01:00Z" in str(blocks)  # first_seen_at
        assert "07-29 12:59Z" in str(blocks)  # last_seen_at

        # A missing first_seen_at (defensive -- the loader's column is NOT
        # NULL today, but this builder shouldn't rely on that) must render as
        # "?" rather than crash.
        snap_none_first = _snap(top_open=[{**_snap().top_open[0], "first_seen_at": None}])
        out2 = build_digest(snap_none_first)
        assert out2 is not None
        _, blocks2 = out2
        assert "(first ? → last 07-29 12:59Z)" in str(blocks2)

    def test_empty_day_suppressed(self) -> None:
        assert (
            build_digest(
                _snap(
                    open_by_severity={},
                    top_open=[],
                    opened_24h=0,
                    escalated_24h=0,
                    mutes_expiring=[],
                )
            )
            is None
        )

    def test_open_but_quiet_day_still_posts(self) -> None:
        # something open => post even if nothing new in the last 24h
        out = build_digest(_snap(opened_24h=0, escalated_24h=0))
        assert out is not None

    def test_muted_incident_listed_with_mute(self) -> None:
        snap = _snap(
            top_open=[
                {
                    **_snap().top_open[0],
                    "muted_until": datetime(2026, 7, 30, 13, 0, tzinfo=UTC),
                }
            ]
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "muted" in str(blocks).lower()

    def test_signature_is_redact_escaped(self) -> None:
        # signature text passes redact() then mrkdwn-escape (reuse incident_slack helpers)
        snap = _snap(
            top_open=[
                {
                    **_snap().top_open[0],
                    "signature_debug": "a & b <c> TOKEN=" + "x" * 45,
                }
            ]
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        s = str(blocks)
        assert "&amp;" in s
        assert "TOKEN=" not in s

    def test_no_open_incidents_line_present_when_top_open_empty_but_posting(self) -> None:
        # opened_24h alone must be enough to post even with an empty top_open list
        snap = _snap(top_open=[], open_by_severity={}, opened_24h=1, escalated_24h=0)
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "no open incidents" in str(blocks).lower()

    def test_mutes_expiring_only_still_posts(self) -> None:
        # a mute expiring today is on its own enough to break empty-day suppression
        snap = _snap(
            open_by_severity={},
            top_open=[],
            opened_24h=0,
            escalated_24h=0,
            mutes_expiring=[
                {
                    "signature_debug": "some_sig",
                    "muted_until": datetime(2026, 7, 29, 18, 0, tzinfo=UTC),
                }
            ],
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "mutes expiring" in str(blocks).lower()
