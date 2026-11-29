"""Webhook notification system for critical trading events.

Sends POST requests to configured webhook URLs when critical events
occur (kill switch, large trade, circuit breaker, model degradation).

Supports Slack, Discord, and generic webhook formats.  All sends are
fire-and-forget: failures are logged but never block the trading loop.

Configuration via environment variable ``SIBYL_WEBHOOK_URLS`` (comma-
separated) or programmatic ``WebhookConfig``.

Usage::

    notifier = WebhookNotifier.from_env()
    await notifier.notify(
        "kill_switch",
        "Kill switch triggered: drawdown -8%",
        {"equity_cents": 92000},
    )
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------

EVENT_KILL_SWITCH = "kill_switch"
EVENT_LARGE_TRADE = "large_trade"
EVENT_CIRCUIT_BREAKER = "circuit_breaker"
EVENT_MODEL_DEGRADATION = "model_degradation"
EVENT_DRAWDOWN = "drawdown"
EVENT_RISK_BREACH = "risk_breach"
EVENT_SYSTEM = "system"
EVENT_BROKER_CONNECTIVITY = "broker_connectivity"
# Registered 2026-07-16: these types were already passed by live callers but
# were missing from the registry, so ``notify()`` silently skipped them while
# returning True — every one of these alert paths was dark (the
# paper-daemon-down CRITICAL pager included). An unregistered type is a bug
# in the CALLER; see the loud-failure branch in ``notify()``.
EVENT_PAPER_DAEMON_DOWN = "paper_daemon_down"
EVENT_PAPER_DAEMON_RECOVERED = "paper_daemon_recovered"
EVENT_POSITIONS_RECONCILE_DRIFT = "positions_reconcile_drift"
# A positions-reconcile run whose reconcilers ERRORED with no drift breach (#H8
# split, 2026-11-28): it could not read every broker, so it found nothing and did
# not finish. Chronically the IBKR gateway being unreachable. It used to ride
# `positions_reconcile_drift` at critical, so a gateway outage paged as drift.
EVENT_POSITIONS_RECONCILE_ERROR = "positions_reconcile_error"
# The incident sweep's GitHub closes are failing (2026-11-28 review). Closes land in
# PG first, so a broken projection (a rejected SIBYL_INCIDENTS_GH_TOKEN) no longer
# shows as incidents that cannot close; this incident is how it shows. Recorded
# straight into the ingress by scripts/incident_sweep.py, never as a failed unit.
# Its recovery fires on a sweep whose GitHub closes all succeeded.
EVENT_INCIDENT_PROJECTION_FAILED = "incident_projection_failed"
EVENT_INCIDENT_PROJECTION_RECOVERED = "incident_projection_recovered"
EVENT_LEDGER_DRIFT = "ledger_drift"
EVENT_STAN_CONVERGENCE_FAILURE = "stan_convergence_failure"
EVENT_DISPATCH_DRAFT_STALE = "dispatch_draft_stale"
EVENT_MEMORY_PRESSURE = "memory_pressure"
# Festina operating-mode health (ADR-002). BOTH were emitted by
# `sibyl festina dormancy-check` for months WITHOUT being registered here —
# notify() rejects unregistered types and returns False, so the alerts were
# silently undeliverable: exactly the 3-week silent-dormancy class the check
# exists to catch (deferred-graduations sweep, 2026-07-30).
EVENT_FESTINA_DORMANT = "festina_dormant"
EVENT_FESTINA_EXECUTION_GAP = "festina_execution_gap"
# Equity price-cache scale seam (2026-08-01). A same-day close discontinuity at
# a dyadic ratio, left behind when a split's re-adjustment covered only the
# bounded ingest lookback window while the older prefix stayed at the pre-split
# scale. Emitted by `scripts/price_cache_seam_watch.py` on a weekly timer. It is
# SILENT corruption — the rows are present, so the R halt-gap guard passes and
# every rstrat panel books a fabricated -75%/+199% day — so it needs a tracked,
# closeable incident rather than a journal line nobody reads.
EVENT_PRICE_CACHE_SEAM = "price_cache_seam"
# A flip into shadow whose WRITE failed on consecutive rounds (#2427). RSI S3a-1 records
# each such failure INSUFFICIENT (infrastructure, not a verdict), so a PERMANENT cause
# would otherwise repeat silently. Emitted by `scripts/flip_write_watch.py` (daily) when a
# domain's streak of failed rounds first reaches 2 and on each new failure after that; its
# recovery fires once on a full clear (a PASS newer than the paged failures).
EVENT_FLIP_WRITE_FAILED = "flip_write_failed"
EVENT_FLIP_WRITE_RECOVERED = "flip_write_recovered"
# The single-look canary is STUCK (RSI S3a-2a, ruling (b) 2026-09-30): weather's shadow θ
# is held on every run by a state no later run clears by itself (its look-1 cannot be
# read, its pre-registration cannot be read, or its look-1 record never lands). The θ is
# never retired on a fault, so without a page it would hold the tier silently forever.
# One incident per θ (the cause is in the details), paged on entry and on new evidence;
# the recovery is re-sent on each clear run until the incident's close is scheduled.
EVENT_SINGLE_LOOK_STUCK = "single_look_stuck"
EVENT_SINGLE_LOOK_UNSTUCK = "single_look_unstuck"
# The same for weather's PAPER_ACTIVE θ (its first look-1 record cannot be read, or reads
# no known outcome): its own pair, so neither lane's page or recovery touches the other's.
EVENT_SINGLE_LOOK_PAPER_STUCK = "single_look_paper_stuck"
EVENT_SINGLE_LOOK_PAPER_UNSTUCK = "single_look_paper_unstuck"

# A doctor probe that must reach a human (2026-09-30, weather v4 R4). The daily doctor
# digest prints to the journal and pages no one, and its worst-of exit lets one broken
# probe mask another's CRITICAL, so such a probe runs alone under
# `scripts/doctor_probe_alert.py`, which pages with this type. The first user is the
# venue-rules check: a venue that moves its settlement station or source is a silent
# wrong-event fault (ADR-031).
EVENT_DOCTOR_PROBE = "doctor_probe"

ALL_EVENT_TYPES = frozenset(
    {
        EVENT_KILL_SWITCH,
        EVENT_LARGE_TRADE,
        EVENT_CIRCUIT_BREAKER,
        EVENT_MODEL_DEGRADATION,
        EVENT_DRAWDOWN,
        EVENT_RISK_BREACH,
        EVENT_SYSTEM,
        EVENT_BROKER_CONNECTIVITY,
        EVENT_PAPER_DAEMON_DOWN,
        EVENT_PAPER_DAEMON_RECOVERED,
        EVENT_POSITIONS_RECONCILE_DRIFT,
        EVENT_POSITIONS_RECONCILE_ERROR,
        EVENT_INCIDENT_PROJECTION_FAILED,
        EVENT_INCIDENT_PROJECTION_RECOVERED,
        EVENT_LEDGER_DRIFT,
        EVENT_STAN_CONVERGENCE_FAILURE,
        EVENT_DISPATCH_DRAFT_STALE,
        EVENT_MEMORY_PRESSURE,
        EVENT_FESTINA_DORMANT,
        EVENT_FESTINA_EXECUTION_GAP,
        EVENT_PRICE_CACHE_SEAM,
        EVENT_FLIP_WRITE_FAILED,
        EVENT_FLIP_WRITE_RECOVERED,
        EVENT_SINGLE_LOOK_STUCK,
        EVENT_SINGLE_LOOK_UNSTUCK,
        EVENT_SINGLE_LOOK_PAPER_STUCK,
        EVENT_SINGLE_LOOK_PAPER_UNSTUCK,
        EVENT_DOCTOR_PROBE,
    }
)

# ---------------------------------------------------------------------------
# Severity routing (Phase C — Sibyl Ops Console)
# ---------------------------------------------------------------------------

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

ALL_SEVERITIES = frozenset({SEVERITY_CRITICAL, SEVERITY_WARNING, SEVERITY_INFO})

# Default severity per event type. Callers can override via ``severity=`` kwarg.
DEFAULT_SEVERITY: dict[str, str] = {
    EVENT_KILL_SWITCH: SEVERITY_CRITICAL,
    EVENT_CIRCUIT_BREAKER: SEVERITY_CRITICAL,
    EVENT_RISK_BREACH: SEVERITY_CRITICAL,
    EVENT_DRAWDOWN: SEVERITY_CRITICAL,
    EVENT_MODEL_DEGRADATION: SEVERITY_WARNING,
    EVENT_LARGE_TRADE: SEVERITY_WARNING,
    EVENT_BROKER_CONNECTIVITY: SEVERITY_WARNING,
    EVENT_SYSTEM: SEVERITY_INFO,
    EVENT_PAPER_DAEMON_DOWN: SEVERITY_CRITICAL,
    EVENT_PAPER_DAEMON_RECOVERED: SEVERITY_INFO,
    EVENT_POSITIONS_RECONCILE_DRIFT: SEVERITY_WARNING,
    EVENT_POSITIONS_RECONCILE_ERROR: SEVERITY_WARNING,
    EVENT_INCIDENT_PROJECTION_FAILED: SEVERITY_WARNING,
    EVENT_INCIDENT_PROJECTION_RECOVERED: SEVERITY_INFO,
    EVENT_LEDGER_DRIFT: SEVERITY_CRITICAL,
    EVENT_STAN_CONVERGENCE_FAILURE: SEVERITY_WARNING,
    EVENT_DISPATCH_DRAFT_STALE: SEVERITY_WARNING,
    EVENT_MEMORY_PRESSURE: SEVERITY_WARNING,
    # A dormant Festina book is the production strategy placing NOTHING — the
    # same "it's quietly not working" class as paper_daemon_down, hence
    # critical. An execution gap is a narrower downstream failure: warning.
    EVENT_FESTINA_DORMANT: SEVERITY_CRITICAL,
    EVENT_FESTINA_EXECUTION_GAP: SEVERITY_WARNING,
    # Warning, not critical: the seam corrupts research/paper panels, never the
    # live order path, and the repair is a deliberate operator re-ingest — this
    # should open a tracked issue, not wake anyone at 3am.
    EVENT_PRICE_CACHE_SEAM: SEVERITY_WARNING,
    # Critical: the promotion loop's write path is broken, every round, and each
    # would-be θ's look-1 clock is lost meanwhile.
    EVENT_FLIP_WRITE_FAILED: SEVERITY_CRITICAL,
    EVENT_FLIP_WRITE_RECOVERED: SEVERITY_INFO,
    # Critical: the in-flight θ holds weather's shadow tier (the FREEZE) until a human acts.
    EVENT_SINGLE_LOOK_STUCK: SEVERITY_CRITICAL,
    EVENT_SINGLE_LOOK_UNSTUCK: SEVERITY_INFO,
    # Critical: the served paper_active θ is held with no readable decision until a human acts.
    EVENT_SINGLE_LOOK_PAPER_STUCK: SEVERITY_CRITICAL,
    EVENT_SINGLE_LOOK_PAPER_UNSTUCK: SEVERITY_INFO,
    EVENT_DOCTOR_PROBE: SEVERITY_CRITICAL,
}


def severity_for(event_type: str) -> str:
    """Return the default severity for an event type (warning if unknown)."""
    return DEFAULT_SEVERITY.get(event_type, SEVERITY_WARNING)


def channel_for_severity(severity: str) -> str | None:
    """Resolve a severity to a Slack channel ID via env vars.

    Looks up:
      - ``SLACK_CHANNEL_PAGES``  for ``critical``
      - ``SLACK_CHANNEL_OPS``    for ``warning``
      - ``SLACK_CHANNEL_DIGEST`` for ``info``

    Returns ``None`` when the env var is unset (caller should fall back to
    the legacy single-URL behavior).
    """
    env_var = {
        SEVERITY_CRITICAL: "SLACK_CHANNEL_PAGES",
        SEVERITY_WARNING: "SLACK_CHANNEL_OPS",
        SEVERITY_INFO: "SLACK_CHANNEL_DIGEST",
    }.get(severity)
    if env_var is None:
        return None
    val = os.environ.get(env_var, "").strip()
    return val or None


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class WebhookConfig:
    """Webhook notification settings.

    Attributes
    ----------
    urls:
        Webhook endpoint URLs (Slack, Discord, or generic JSON).
    enabled:
        Master switch; if False, no notifications are sent.
    timeout_s:
        HTTP request timeout per webhook URL.
    notify_events:
        Set of event types to notify on. Defaults to all.
    large_trade_threshold_cents:
        Trades above this value trigger a ``large_trade`` notification.
    fallback_path:
        JSONL file for persisting failed webhook payloads.
    """

    urls: list[str] = field(default_factory=list)
    enabled: bool = True
    timeout_s: float = 5.0
    notify_events: frozenset[str] = ALL_EVENT_TYPES
    large_trade_threshold_cents: int = 500  # $5
    fallback_path: str = "data/failed_webhooks.jsonl"
    require_https: bool = True  # Reject non-HTTPS URLs (security)

    # Tier-2 audit (2026-05-21): dedup layer. The IR-agent's #1 finding
    # was that webhooks.notify() has zero cross-call suppression — the
    # CI-Fail-Dispatcher loop and similar self-amplifying patterns can
    # fire the same alert dozens of times in minutes. Dedup key is
    # (event_type, severity, hash(message[:200])) with a 5-min TTL.
    # CRITICAL bypasses dedup so kill-switch trips always page through.
    dedup_enabled: bool = True
    dedup_ttl_s: float = 300.0
    dedup_bypass_severities: frozenset[str] = frozenset({"critical"})

    # Tier-2 audit γ-2 (2026-05-21): chat_actions integration. When a
    # severity in `chat_action_severities` alert is NOT a duplicate,
    # also invoke `chat_action_hook(event_type, message, severity,
    # details)` so the chatops portal can render + the operator can
    # ack. Default set: {"warning"}. Critical is NOT in the default
    # set because hard-safety events page directly via the webhook
    # channel and shouldn't queue behind ack workflow.
    #
    # The hook is a callable (not imported directly to avoid a
    # circular dependency between monitoring + chat_ops). Callers wire
    # it via `WebhookNotifier(config=..., chat_action_hook=fn)`.
    chat_action_severities: frozenset[str] = frozenset({"warning"})

    # NOTE: there is deliberately no `incident_severities` knob. It used to
    # gate the incident bridge here, which dropped info-severity recovery
    # events and made recovery-paired incidents immortal (#1723). The bridge
    # is now unconditional and `IncidentIngress` owns the severity policy —
    # a duplicate knob here would be a trap that silently does nothing.

    def __post_init__(self) -> None:
        if self.require_https:
            for url in self.urls:
                if not url.startswith("https://"):
                    raise ValueError(
                        f"Webhook URL must use HTTPS (got {url[:30]}...). "
                        f"Set require_https=False to allow HTTP (not recommended)."
                    )


# ---------------------------------------------------------------------------
# Payload formatters
# ---------------------------------------------------------------------------


def _format_slack(event_type: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    """Format payload for Slack incoming webhooks."""
    icon = {
        EVENT_KILL_SWITCH: ":rotating_light:",
        EVENT_LARGE_TRADE: ":moneybag:",
        EVENT_CIRCUIT_BREAKER: ":no_entry:",
        EVENT_MODEL_DEGRADATION: ":warning:",
        EVENT_DRAWDOWN: ":chart_with_downwards_trend:",
        EVENT_RISK_BREACH: ":shield:",
        EVENT_SYSTEM: ":gear:",
    }.get(event_type, ":bell:")

    text = f"{icon} *[{event_type.upper()}]* {message}"
    if details:
        detail_lines = [f"  {k}: {v}" for k, v in details.items()]
        text += "\n" + "\n".join(detail_lines)

    return {"text": text}


def _format_discord(event_type: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    """Format payload for Discord webhooks."""
    color = {
        EVENT_KILL_SWITCH: 0xFF0000,  # Red
        EVENT_LARGE_TRADE: 0x00FF00,  # Green
        EVENT_CIRCUIT_BREAKER: 0xFF6600,  # Orange
        EVENT_MODEL_DEGRADATION: 0xFFFF00,  # Yellow
        EVENT_DRAWDOWN: 0xFF3300,
        EVENT_RISK_BREACH: 0xFF9900,
        EVENT_SYSTEM: 0x3399FF,
    }.get(event_type, 0x999999)

    embed: dict[str, Any] = {
        "title": f"Sibyl: {event_type.replace('_', ' ').title()}",
        "description": message,
        "color": color,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    if details:
        embed["fields"] = [{"name": k, "value": str(v), "inline": True} for k, v in details.items()]

    return {"embeds": [embed]}


def _format_generic(event_type: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    """Format a generic JSON payload."""
    return {
        "event_type": event_type,
        "message": message,
        "details": details,
        "timestamp": datetime.now(UTC).isoformat(),
        "hostname": platform.node(),
        "source": "sibyl",
    }


def _detect_format(url: str) -> str:
    """Detect webhook format from URL pattern."""
    if "hooks.slack.com" in url or "slack.com/api" in url:
        return "slack"
    if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
        return "discord"
    return "generic"


def format_payload(
    url: str, event_type: str, message: str, details: dict[str, Any]
) -> dict[str, Any]:
    """Auto-detect webhook format and build the payload."""
    fmt = _detect_format(url)
    if fmt == "slack":
        return _format_slack(event_type, message, details)
    if fmt == "discord":
        return _format_discord(event_type, message, details)
    return _format_generic(event_type, message, details)


# ---------------------------------------------------------------------------
# WebhookNotifier
# ---------------------------------------------------------------------------


class WebhookNotifier:
    """Fire-and-forget webhook notification sender.

    All ``notify()`` calls are non-blocking.  HTTP errors are logged and
    the payload is persisted to a JSONL fallback file so no alert is
    silently lost.
    """

    def __init__(
        self,
        config: WebhookConfig | None = None,
        *,
        chat_action_hook: Any = None,
        incident_hook: Any = None,
    ) -> None:
        self.config = config or WebhookConfig()
        self._total_sent = 0
        self._total_failed = 0
        # Tier-2 audit dedup cache: maps (event_type, severity,
        # message_hash) → last-sent epoch. Pruned lazily on each notify().
        self._total_deduped = 0
        self._dedup_cache: dict[tuple[str, str, int], float] = {}
        # γ-2 hook: callable (event_type, message, severity, details) →
        # action_id|None. Invoked AFTER the webhook fires for severities
        # in config.chat_action_severities. Decoupled from chat_ops
        # imports — caller wires the hook to ChatActions().request_alert.
        self._chat_action_hook = chat_action_hook
        self._total_chat_actions = 0
        # Incident bridge hook: callable (event_type, message, severity, details)
        # fired fail-soft for severities in config.chat_action_severities.
        self._incident_hook = incident_hook

    # -- Factory ------------------------------------------------------------

    @classmethod
    def from_env(cls, *, incident_hook: Any = None) -> WebhookNotifier:
        """Create a notifier from environment variables.

        Reads:
        - ``SIBYL_WEBHOOK_URLS``: comma-separated webhook URLs
        - ``SLACK_WEBHOOK_URL``: single-URL fallback when the plural var is unset
        - ``SIBYL_WEBHOOK_ENABLED``: "0" or "false" to disable
        - ``SIBYL_WEBHOOK_TIMEOUT``: timeout in seconds (default 5)
        - ``SIBYL_WEBHOOK_LARGE_TRADE_CENTS``: threshold (default 500)

        ``incident_hook`` is not read from the environment. When the caller
        passes none, the process-singleton incident ingress is auto-attached
        via ``sibyl.monitoring.incident_hook.get_ingress()`` — this wires up
        the ~34 ``from_env()`` callers automatically. Flag-off (or PG
        unreachable) means ``get_ingress()`` returns None, so this stays
        inert and byte-identical to prior behavior. Callers that want a
        different hook (e.g. tests) still pass it explicitly.
        """
        urls_raw = os.environ.get("SIBYL_WEBHOOK_URLS", "")
        urls = [u.strip() for u in urls_raw.split(",") if u.strip()]
        # Fall back to the single-URL SLACK_WEBHOOK_URL when the plural list is unset.
        # Several direct callers (recommendations.py, strategy_kill_switch.py,
        # alpaca_fill_reconciler.py) already read SLACK_WEBHOOK_URL, so every from_env()
        # caller (festina dormancy-alert, ibkr_connectivity RED, memory_pressure,
        # positions_reconcile escalation, sec_scout, service_watchdog…) silently
        # no-op'd on any host that set only SLACK_WEBHOOK_URL — a split-brain where
        # some alerts paged and most did not. This closes it.
        if not urls:
            slack_url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
            if slack_url:
                urls = [slack_url]

        enabled_raw = os.environ.get("SIBYL_WEBHOOK_ENABLED", "1").lower()
        enabled = enabled_raw not in ("0", "false", "no", "off")

        timeout_s = float(os.environ.get("SIBYL_WEBHOOK_TIMEOUT", "5"))
        threshold = int(os.environ.get("SIBYL_WEBHOOK_LARGE_TRADE_CENTS", "500"))

        if incident_hook is None:
            try:
                from sibyl.monitoring.incident_hook import get_ingress

                ingress = get_ingress()
                if ingress is not None:
                    incident_hook = ingress.webhook_hook
            except Exception:  # noqa: BLE001 — incidents must never break notifier construction
                logger.warning("incident ingress auto-attach failed", exc_info=True)

        return cls(
            WebhookConfig(
                urls=urls,
                enabled=enabled,
                timeout_s=timeout_s,
                large_trade_threshold_cents=threshold,
            ),
            incident_hook=incident_hook,
        )

    # -- Core ---------------------------------------------------------------

    async def notify(
        self,
        event_type: str,
        message: str,
        details: dict[str, Any] | None = None,
        *,
        severity: str | None = None,
    ) -> bool:
        """Send notification to all configured webhooks.

        Phase C — when ``SLACK_CHANNEL_*`` env vars are set the notification
        is routed via ``chat.postMessage`` to the channel matching the
        severity:

        - ``critical`` → ``SLACK_CHANNEL_PAGES`` + ``<@OPERATOR_USER_ID>`` mention
        - ``warning``  → ``SLACK_CHANNEL_OPS`` (no mention)
        - ``info``     → ``SLACK_CHANNEL_DIGEST`` (no mention)

        If no channel env var is set for the resolved severity, falls back
        to the legacy single-URL webhook behavior. ``severity=None`` (the
        default) maps event types to their default severity via
        :func:`severity_for` so existing callers keep working.

        Returns True if at least one delivery succeeded (or if notifications
        are disabled/no URLs configured).  Never raises.
        """
        if not self.config.enabled:
            return True
        if event_type not in ALL_EVENT_TYPES:
            # A type missing from the registry is a bug in the CALLER, not an
            # operator opt-out — silently returning True here is how the
            # paper-daemon-down CRITICAL pager (and 6 sibling alert paths)
            # went dark until 2026-07-16. Loud + honest: warn and report
            # non-delivery so callers retry instead of stamping success.
            logger.warning(
                "Event type %r is not a registered event type — alert NOT "
                "delivered. Register it in ALL_EVENT_TYPES or use an "
                "EVENT_* constant.",
                event_type,
            )
            return False
        details = details or {}

        # Resolve severity → channel. If the env var is set, prefer that
        # routing path over the legacy webhook URLs. This is intentionally
        # backwards compatible: callers that pass no severity get the
        # default-by-event-type, and absent SLACK_CHANNEL_* env vars fall
        # back to the existing URL list so existing deployments keep working.
        sev = severity or severity_for(event_type)
        if sev not in ALL_SEVERITIES:
            sev = SEVERITY_WARNING

        # ── SYSTEM OF RECORD ─────────────────────────────────────────────
        # The incident bridge runs HERE — above `notify_events` and above the
        # dedup — because everything below this point is NOTIFICATION SHAPING
        # (which Slack channel, how chatty) while PG `incidents` is the
        # system of record. A projection preference must never decide what
        # the system remembers (#1726).
        #
        # This ordering bug has bitten three times on this one path. Each
        # gate `return True`, so every instance looked like success:
        #   1. FIXED (#1723) — an `incident_severities` check sat here and
        #      dropped `info`, so `paper_daemon_recovered` never reached the
        #      ingress. `ttl_due_closes` EXCLUDES every key of RECOVERY_PAIRS
        #      ("quiet != recovered"), so the recovery event is the ONLY close
        #      path — #1610/#1611 stayed open 5 days with
        #      `recovery_pending_since` NULL while the watchdog had logged a
        #      genuinely successful send.
        #   2. `notify_events` — narrowing it for Slack hygiene silently
        #      redefined what the tracker records.
        #   3. dedup — `dedup_bypass_severities` is {"critical"} and
        #      recoveries are `info`, so a duplicate recovery inside the 300s
        #      window was eaten and its fault stayed open forever.
        #
        # Exempting recoveries gate-by-gate was rejected (7/7 design consult):
        # it is how three gates accumulated, and every future notification
        # feature — quiet hours, batching, routing — would silently steal
        # events from the record if placed where those gates sit.
        #
        # Safe because the store dedups on its own, better than a message
        # hash: `ON CONFLICT (signature_hash) WHERE state IN (<active>) DO
        # UPDATE SET occurrence_count = occurrence_count + 1`. A re-fire is an
        # occurrence bump, never a duplicate row or duplicate GitHub issue.
        # And `IncidentIngress` keeps ALL its own policy — recovery early
        # close, severity gate, event-type allowlist, inhibition — so the
        # filtering layer did not disappear, it stopped being duplicated in
        # the wrong place. Matches `AlertManager`, which has always called its
        # incident hook unconditionally and let the ingress be the sole gate.
        #
        # Deliberately still BELOW the ALL_EVENT_TYPES check above: a wholly
        # unregistered event type is a caller bug and must not reach the SoR.
        if self._incident_hook is not None:
            try:
                self._incident_hook(event_type, message, sev, details)
            except Exception:  # noqa: BLE001 — never break webhook on hook failure
                # exc_info: these failures are swallowed by design, so the log
                # is the ONLY signal. This bug class already hid for 5 days;
                # a bare message without a traceback is how that happens.
                logger.warning("incident_hook raised", exc_info=True)

        # ── NOTIFICATION SHAPING (Slack only, below this line) ────────────
        if event_type not in self.config.notify_events:
            logger.debug("Event type %s not in notify_events, skipping", event_type)
            return True

        # Tier-2 audit (2026-05-21): dedup. Suppress identical alerts
        # fired within `dedup_ttl_s` of each other. Catches the
        # CI-Fail-Dispatcher / Notify-red-main feedback loop class
        # where a single underlying problem fires the same alert
        # dozens of times. CRITICAL severity bypasses (kill-switch +
        # other hard-safety alerts must always page through).
        if self.config.dedup_enabled and sev not in self.config.dedup_bypass_severities:
            if self._is_duplicate(event_type, sev, message):
                self._total_deduped += 1
                logger.debug(
                    "webhook dedup: suppressing duplicate %s/%s (within %ss)",
                    event_type,
                    sev,
                    self.config.dedup_ttl_s,
                )
                return True
            self._record_sent(event_type, sev, message)

        # γ-2 audit hook (2026-05-21): persist a chat_action row so the
        # chatops portal can render + the operator can ack. Fires only
        # for severities in config.chat_action_severities (default
        # {"warning"}). Critical bypasses to avoid queuing paging-grade
        # urgency. Best-effort — hook failures never break the webhook
        # send path below.
        if self._chat_action_hook is not None and sev in self.config.chat_action_severities:
            try:
                action_id = self._chat_action_hook(event_type, message, sev, details)
                if action_id is not None:
                    self._total_chat_actions += 1
                    logger.debug(
                        "webhook + chat_action: event=%s severity=%s action_id=%s",
                        event_type,
                        sev,
                        action_id,
                    )
            except Exception as exc:  # noqa: BLE001 — never break webhook on hook failure
                logger.warning("chat_action_hook raised: %s", exc)

        # (The incident bridge used to sit here. It now runs ABOVE the
        # notify_events and dedup gates — see the SYSTEM OF RECORD block.
        # `config.incident_severities` is no longer consulted on this path:
        # `IncidentIngress` applies the authoritative severity gate itself,
        # and duplicating it here is what dropped info-severity recoveries.)

        channel = channel_for_severity(sev)
        bot_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
        channel_send_ok = False

        if channel and bot_token:
            channel_send_ok = await self._send_to_channel(
                channel=channel,
                bot_token=bot_token,
                event_type=event_type,
                message=message,
                details=details,
                severity=sev,
            )
            if channel_send_ok:
                self._total_sent += 1
                return True
            self._total_failed += 1
            self._persist_failed(f"slack-channel:{channel}", event_type, message, details)
            # Fall through to webhook URLs as a backup if any are configured.

        if not self.config.urls:
            # No URLs configured — preserve legacy "no-op success" behavior
            # so existing callers without any Slack config don't see False.
            return True

        any_success = False

        # Fire all webhooks concurrently, don't wait for slow ones
        tasks = [self._send_one(url, event_type, message, details) for url in self.config.urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for url, result in zip(self.config.urls, results):
            if isinstance(result, Exception):
                logger.warning("Webhook to %s raised: %s", url, result)
                self._total_failed += 1
                self._persist_failed(url, event_type, message, details)
            elif result:
                any_success = True
                self._total_sent += 1
            else:
                self._total_failed += 1
                self._persist_failed(url, event_type, message, details)

        return any_success

    async def _send_to_channel(
        self,
        *,
        channel: str,
        bot_token: str,
        event_type: str,
        message: str,
        details: dict[str, Any],
        severity: str,
    ) -> bool:
        """POST to ``slack.com/api/chat.postMessage`` for severity-routed alerts.

        Critical alerts prepend an ``<@OPERATOR_USER_ID>`` mention so the
        on-call operator gets a push notification on their phone.
        """
        try:
            import httpx
        except ImportError:
            logger.warning("httpx not installed, cannot send to slack channel")
            return False

        text = _format_slack(event_type, message, details)["text"]
        if severity == SEVERITY_CRITICAL:
            operator = os.environ.get("OPERATOR_USER_ID", "").strip()
            if operator:
                text = f"<@{operator}> {text}"

        payload = {
            "channel": channel,
            "text": text,
        }
        try:
            async with httpx.AsyncClient(timeout=self.config.timeout_s) as client:
                resp = await client.post(
                    "https://slack.com/api/chat.postMessage",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {bot_token}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "chat.postMessage to %s returned %d: %s",
                        channel,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return False
                # Slack returns 200 even for application errors — check ok flag.
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                if not body.get("ok", False):
                    logger.warning(
                        "chat.postMessage to %s rejected: %s",
                        channel,
                        body.get("error", "unknown"),
                    )
                    return False
                return True
        except Exception as exc:
            logger.warning("chat.postMessage to %s failed: %s", channel, exc)
            return False

    def notify_sync(
        self,
        event_type: str,
        message: str,
        details: dict[str, Any] | None = None,
        *,
        severity: str | None = None,
    ) -> bool:
        """Synchronous wrapper for ``notify()``.

        Creates a new event loop if none is running (safe for non-async
        callers like the heartbeat monitor).  If an event loop IS running,
        schedules the coroutine as a fire-and-forget task.

        ``severity`` follows the same routing rules as :meth:`notify`.
        """
        if not self.config.enabled:
            return True
        # If there are no webhook URLs AND no severity-routed channel
        # available, there is nothing to do — preserve the original
        # short-circuit so callers without any Slack config remain free.
        if not self.config.urls:
            sev = severity or severity_for(event_type)
            if not (channel_for_severity(sev) and os.environ.get("SLACK_BOT_TOKEN", "").strip()):
                return True

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # We're inside an async context — schedule but don't block
            loop.create_task(self.notify(event_type, message, details, severity=severity))
            return True

        # No running loop — run synchronously
        return asyncio.run(self.notify(event_type, message, details, severity=severity))

    # -- Internal -----------------------------------------------------------

    async def _send_one(
        self,
        url: str,
        event_type: str,
        message: str,
        details: dict[str, Any],
    ) -> bool:
        """Send to a single webhook URL. Returns True on success."""
        try:
            import httpx
        except ImportError:
            logger.warning("httpx not installed, cannot send webhook")
            return False

        payload = format_payload(url, event_type, message, details)

        try:
            async with httpx.AsyncClient(timeout=self.config.timeout_s) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code >= 400:
                    logger.warning(
                        "Webhook POST to %s returned %d: %s",
                        url,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return False
                return True
        except httpx.TimeoutException:
            logger.warning("Webhook to %s timed out after %.1fs", url, self.config.timeout_s)
            return False
        except Exception as exc:
            logger.warning("Webhook to %s failed: %s", url, exc)
            return False

    def _persist_failed(
        self,
        url: str,
        event_type: str,
        message: str,
        details: dict[str, Any],
    ) -> None:
        """Write failed webhook payload to JSONL fallback file.

        File is created with mode 0o600 (owner-only) — failed webhook
        payloads include kill-switch reasons, equity numbers, and contract
        IDs that should not be world-readable on multi-user hosts.
        """
        try:
            path = Path(self.config.fallback_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "timestamp": datetime.now(UTC).isoformat(),
                "url": url,
                "event_type": event_type,
                "message": message,
                "details": details,
            }
            # Open with O_CREAT | O_APPEND and explicit 0o600 perms so the
            # file is owner-only on first write. chmod existing file too in
            # case umask was permissive when the file was first created.
            import os as _os

            fd = _os.open(
                str(path),
                _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND,
                0o600,
            )
            try:
                with _os.fdopen(fd, "a") as f:
                    f.write(json.dumps(entry, default=str) + "\n")
            finally:
                # Re-assert mode in case the file pre-existed with looser perms.
                try:
                    _os.chmod(str(path), 0o600)
                except OSError:
                    pass
        except OSError:
            logger.debug("Failed to write webhook fallback", exc_info=True)

    # -- Convenience methods ------------------------------------------------

    async def notify_kill_switch(self, reason: str, equity_cents: int = 0) -> bool:
        """Shorthand for kill switch notifications."""
        return await self.notify(
            EVENT_KILL_SWITCH,
            f"Kill switch triggered: {reason}",
            {"reason": reason, "equity_cents": equity_cents},
        )

    async def notify_large_trade(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
    ) -> bool:
        """Notify if trade exceeds the large-trade threshold."""
        value = price_cents * quantity
        if value < self.config.large_trade_threshold_cents:
            return True  # Below threshold, nothing to do
        return await self.notify(
            EVENT_LARGE_TRADE,
            f"{side} {quantity}x {contract_id} @{price_cents}c (${value / 100:.2f})",
            {
                "contract_id": contract_id,
                "side": side,
                "price_cents": price_cents,
                "quantity": quantity,
                "value_cents": value,
            },
        )

    async def notify_circuit_breaker(self, layer: str, reason: str) -> bool:
        """Notify when a risk layer trips."""
        return await self.notify(
            EVENT_CIRCUIT_BREAKER,
            f"Risk layer [{layer}] tripped: {reason}",
            {"layer": layer, "reason": reason},
        )

    async def notify_model_degradation(
        self, model_id: str, metric: str, value: float, threshold: float
    ) -> bool:
        """Notify when a model metric degrades past threshold."""
        return await self.notify(
            EVENT_MODEL_DEGRADATION,
            f"Model {model_id}: {metric}={value:.4f} (threshold {threshold:.4f})",
            {
                "model_id": model_id,
                "metric": metric,
                "value": value,
                "threshold": threshold,
            },
        )

    # -- Dedup helpers (Tier-2 audit, 2026-05-21) ---------------------------

    def _dedup_key(self, event_type: str, severity: str, message: str) -> tuple[str, str, int]:
        """Build the dedup cache key.

        Hash is over the FIRST 200 chars of message — bounds memory + makes
        near-identical alerts (same event with slightly different timestamp
        suffixes) collide. Full-message hash would suppress less, which
        defeats the purpose for the dispatcher-loop class of incidents.
        """
        return (event_type, severity, hash(message[:200]))

    def _is_duplicate(self, event_type: str, severity: str, message: str) -> bool:
        """True iff an identical (key) was sent within dedup_ttl_s."""
        import time as _time

        now = _time.monotonic()
        key = self._dedup_key(event_type, severity, message)
        prev = self._dedup_cache.get(key)
        if prev is None:
            return False
        if now - prev >= self.config.dedup_ttl_s:
            return False
        return True

    def _record_sent(self, event_type: str, severity: str, message: str) -> None:
        """Mark the (event_type, severity, message-hash) as just sent.

        Also prunes stale entries (lazy GC) so the cache doesn't grow
        unbounded across long-lived processes.
        """
        import time as _time

        now = _time.monotonic()
        key = self._dedup_key(event_type, severity, message)
        self._dedup_cache[key] = now
        cutoff = now - (self.config.dedup_ttl_s * 2)
        stale = [k for k, t in self._dedup_cache.items() if t < cutoff]
        for k in stale:
            del self._dedup_cache[k]

    # -- Stats --------------------------------------------------------------

    @property
    def stats(self) -> dict[str, int]:
        """Return send/fail/dedup/chat-action counters."""
        return {
            "total_sent": self._total_sent,
            "total_failed": self._total_failed,
            "total_deduped": self._total_deduped,
            "total_chat_actions": self._total_chat_actions,
            "dedup_cache_size": len(self._dedup_cache),
            "urls_configured": len(self.config.urls),
        }
