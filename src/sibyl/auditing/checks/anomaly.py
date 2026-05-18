"""Anomaly-publisher coverage check (Phase B #4, audit W3).

The 2026-05-15 audit's W3 finding said "drift / alpha_decay / regime
publishers NOT wired through PgEventBus". That was outdated by the
time the audit shipped — by commits `4edba5c0` (flywheel stage 1) and
`d743eb92` (flywheel stage 2):

  * drift: `learning/drift_detector.py:111` →
            `subscriber.handle("drift_detected", payload)`
            (also in `learning/online_feature_selection.py:367`)
  * alpha_decay: `scripts/alpha_decay_watcher.py:231` →
            `subscriber.handle("alpha_decay", payload)`
  * regime: `learning/regime_transition_publisher.py:194` →
            `subscriber.handle("regime_change", payload)`
  * flash_crash: `risk/risk_manager.py:_publish_flash_crash_anomaly` →
            `subscriber.handle("flash_crash", payload)`

This check verifies all 4 publishers are wired in the source tree. If
a future refactor accidentally removes one, the check fires WARN with
the missing publisher pointed out — the silent-failure mode is bad
because the autonomous-loop's auto-promotion depends on tickets being
enqueued via anomaly→subscriber→ResearchQueue.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


# (anomaly_type, source_file, expected_string_in_source)
_EXPECTED_PUBLISHERS: list[tuple[str, Path, str]] = [
    (
        "drift",
        Path("src/sibyl/learning/drift_detector.py"),
        'subscriber.handle("drift_detected"',
    ),
    (
        "alpha_decay",
        Path("scripts/alpha_decay_watcher.py"),
        'subscriber.handle("alpha_decay"',
    ),
    (
        "regime_change",
        Path("src/sibyl/learning/regime_transition_publisher.py"),
        'subscriber.handle("regime_change"',
    ),
    (
        "flash_crash",
        Path("src/sibyl/risk/risk_manager.py"),
        "_publish_flash_crash_anomaly",
    ),
]


@register_check(
    surface="flywheel/anomaly_publisher_coverage",
    check_id="every_anomaly_type_has_publisher",
    description=(
        "every routed anomaly type (drift, alpha_decay, regime_change, "
        "flash_crash) has a publisher wired in the source tree — catches "
        "the case where a refactor silently removes a publisher and "
        "breaks the autonomous-loop's auto-promotion path"
    ),
)
def check_anomaly_publisher_coverage() -> list[Finding]:
    """Emit one Finding per anomaly type — WARN if publisher missing."""
    findings: list[Finding] = []
    for anomaly_type, src_path, expected in _EXPECTED_PUBLISHERS:
        if not src_path.is_file():
            findings.append(
                Finding(
                    surface="flywheel/anomaly_publisher_coverage",
                    check_id=f"publisher:{anomaly_type}",
                    severity="warn",
                    ok=False,
                    summary=f"{anomaly_type!r} publisher source file missing",
                    expected=f"{src_path} present",
                    actual="(file not found)",
                    detail={
                        "anomaly_type": anomaly_type,
                        "expected_path": str(src_path),
                    },
                    remediation=(
                        f"restore {src_path} or update the expected path "
                        f"in auditing/checks/anomaly.py"
                    ),
                )
            )
            continue
        try:
            src = src_path.read_text()
        except OSError as exc:
            findings.append(
                Finding(
                    surface="flywheel/anomaly_publisher_coverage",
                    check_id=f"publisher:{anomaly_type}",
                    severity="warn",
                    ok=False,
                    summary=f"{anomaly_type!r} publisher source unreadable",
                    actual=f"{type(exc).__name__}: {exc}"[:200],
                    detail={"anomaly_type": anomaly_type, "path": str(src_path)},
                )
            )
            continue
        if expected not in src:
            findings.append(
                Finding(
                    surface="flywheel/anomaly_publisher_coverage",
                    check_id=f"publisher:{anomaly_type}",
                    severity="warn",
                    ok=False,
                    summary=f"{anomaly_type!r} publisher pattern removed",
                    expected=f"`{expected}` in {src_path}",
                    actual="(pattern not found)",
                    detail={
                        "anomaly_type": anomaly_type,
                        "path": str(src_path),
                        "expected_pattern": expected,
                    },
                    remediation=(
                        f"restore the {anomaly_type} publisher pattern, or "
                        f"update the expected string in auditing/checks/anomaly.py "
                        f"if the call site was intentionally renamed"
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="flywheel/anomaly_publisher_coverage",
                    check_id=f"publisher:{anomaly_type}",
                    severity="info",
                    ok=True,
                    summary=f"{anomaly_type!r} publisher wired",
                    detail={
                        "anomaly_type": anomaly_type,
                        "path": str(src_path),
                    },
                )
            )
    return findings


# ── Runtime attachment checks (W3 of 2026-05-18) ───────────────────────────
# The publisher-coverage check above is *source-pattern*: it asserts the
# publish call sites exist in the source tree. It can't catch the
# silent-disable bug where:
#   * The AnomalyToTicketSubscriber singleton is None at process start
#     (no orchestrator called set_subscriber), or
#   * The PgEventBus singleton is None (no orchestrator called
#     set_pg_event_bus).
# Either condition makes the publishers no-op silently. These runtime
# checks emit WARN when the singletons are unattached so audit shows the
# actual blast radius, not the source-tree shape.


@register_check(
    surface="flywheel/anomaly_publisher_coverage",
    check_id="anomaly_subscriber_attached",
    description=(
        "AnomalyToTicketSubscriber is attached at process start — without "
        "set_subscriber() being called, drift / regime / alpha_decay / "
        "flash_crash publishers all no-op silently and the autonomous "
        "loop's auto-promotion path stops compounding"
    ),
)
def check_anomaly_subscriber_attached() -> list[Finding]:
    """WARN when ``get_subscriber()`` returns None at audit time."""
    try:
        from sibyl.learning.anomaly_to_ticket import get_subscriber
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/anomaly_publisher_coverage",
                check_id="anomaly_subscriber_attached",
                severity="warn",
                ok=False,
                summary="anomaly_to_ticket module unimportable",
                actual=f"{type(exc).__name__}: {exc}"[:200],
            )
        ]
    sub = get_subscriber()
    if sub is None:
        return [
            Finding(
                surface="flywheel/anomaly_publisher_coverage",
                check_id="anomaly_subscriber_attached",
                severity="warn",
                ok=False,
                summary="AnomalyToTicketSubscriber unattached",
                expected="set_subscriber() called by an orchestrator at boot",
                actual="get_subscriber() returned None",
                remediation=(
                    "wire AnomalyToTicketSubscriber.set_subscriber(...) into "
                    "the process boot path (autopilot, retrainer, festina "
                    "executor) — without it, publishers silently no-op"
                ),
            )
        ]
    return [
        Finding(
            surface="flywheel/anomaly_publisher_coverage",
            check_id="anomaly_subscriber_attached",
            severity="info",
            ok=True,
            summary="AnomalyToTicketSubscriber attached",
        )
    ]


@register_check(
    surface="flywheel/anomaly_publisher_coverage",
    check_id="anomaly_pg_event_bus_attached",
    description=(
        "PgEventBus is attached at process start — without "
        "set_pg_event_bus() being called, the W3 (2026-05-18) anomaly "
        "mirroring to sibyl_events silently no-ops and cross-process "
        "replayers / the audit trail miss drift / regime / alpha_decay"
    ),
)
def check_anomaly_pg_event_bus_attached() -> list[Finding]:
    """WARN when ``get_pg_event_bus()`` returns None at audit time."""
    try:
        from sibyl.learning.pg_event_bus import get_pg_event_bus
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/anomaly_publisher_coverage",
                check_id="anomaly_pg_event_bus_attached",
                severity="warn",
                ok=False,
                summary="pg_event_bus module unimportable",
                actual=f"{type(exc).__name__}: {exc}"[:200],
            )
        ]
    bus = get_pg_event_bus()
    if bus is None:
        return [
            Finding(
                surface="flywheel/anomaly_publisher_coverage",
                check_id="anomaly_pg_event_bus_attached",
                severity="warn",
                ok=False,
                summary="PgEventBus unattached (anomaly mirror disabled)",
                expected="set_pg_event_bus() called by an orchestrator at boot",
                actual="get_pg_event_bus() returned None",
                remediation=(
                    "wire pg_event_bus.set_pg_event_bus(PgEventBus()) into "
                    "the process boot path so drift / regime / alpha_decay "
                    "anomalies land in sibyl_events for cross-process replay"
                ),
            )
        ]
    return [
        Finding(
            surface="flywheel/anomaly_publisher_coverage",
            check_id="anomaly_pg_event_bus_attached",
            severity="info",
            ok=True,
            summary="PgEventBus attached for anomaly mirror",
        )
    ]
