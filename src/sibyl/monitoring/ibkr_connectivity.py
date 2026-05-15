"""IBKR Gateway connectivity probe.

Long-running async monitor that verifies the IB Gateway socket is alive
and the TWS API is responsive. Mirrors the staged checks in
``scripts/test_ibkr_connection.py`` (TCP reach + ib_async handshake +
``managedAccounts()`` non-empty) but on a 60-second cadence with
hysteresis-driven webhook alerting and a JSON state-file for the
ops dashboard to read.

Why a separate module:

  - ``GatewayConnection`` (``exchanges.ibkr.gateway``) tracks live-trader
    state for an *active* connection. This monitor probes from outside
    that connection, so a frozen-but-not-disconnected gateway is still
    detected.

  - LiveTrader's poll loop only runs while a strategy is active. The
    connectivity probe must keep ticking even when no strategy is
    trading (e.g., overnight, between sessions) so the dashboard can
    reflect broker health 24/7.

State machine::

    GREEN  ──── probe fails ────▶ GREEN (1 fail)
    GREEN (1 fail) ─── fails ──▶ YELLOW (≥3 fails) ── webhook WARNING
    YELLOW ─── fails ──────────▶ RED    (≥10 fails) ─ webhook CRITICAL
    RED   ─── probe succeeds ──▶ GREEN              ── webhook INFO recovery
    YELLOW ─── probe succeeds ─▶ GREEN              ── webhook INFO recovery

Usage as a long-running service::

    monitor = IbkrConnectivityMonitor.from_env()
    asyncio.run(monitor.run_forever())

Usage from the smoke test or one-off::

    result = await monitor.probe_once()
    print(result.ok, result.error, result.managed_accounts)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_STATE_PATH = "/tmp/sibyl-ibkr-connectivity.json"
DEFAULT_PROBE_INTERVAL_S = 60.0
DEFAULT_TCP_TIMEOUT_S = 2.0
DEFAULT_HANDSHAKE_TIMEOUT_S = 10.0
DEFAULT_WARNING_THRESHOLD = 3  # consecutive failures → webhook WARNING
DEFAULT_CRITICAL_THRESHOLD = 10  # consecutive failures → webhook CRITICAL
# Auto-restart cooldown — minimum seconds between two restart attempts. Five
# minutes gives the gateway enough time to start, exchange the IBC login
# handshake, and recover before we fire again on the next RED transition.
DEFAULT_AUTO_RESTART_COOLDOWN_S = 300.0
# systemd user unit that runs IB Gateway on gmk. Override via env if you
# rename the unit or run system-scope.
DEFAULT_AUTO_RESTART_UNIT = "ibgateway.service"

STATE_GREEN = "green"
STATE_YELLOW = "yellow"
STATE_RED = "red"


# ---------------------------------------------------------------------------
# Result + status types
# ---------------------------------------------------------------------------


@dataclass
class ProbeResult:
    """Outcome of a single connectivity probe."""

    ok: bool
    stage: str  # "tcp" | "handshake" | "accounts" | "ok"
    error: str = ""
    managed_accounts: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


@dataclass
class ConnectivityStatus:
    """Snapshot suitable for serialization to the dashboard state file."""

    state: str = STATE_GREEN
    host: str = ""
    port: int = 0
    last_probe_at: str | None = None
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_error: str = ""
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    managed_accounts: list[str] = field(default_factory=list)
    probe_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    last_elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class IbkrConnectivityMonitor:
    """Periodic IBKR gateway connectivity probe with hysteresis alerting.

    Designed to run as a standalone service; emits alerts via
    ``WebhookNotifier`` and writes its current snapshot to a JSON state
    file readable by the ops dashboard.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 4002,
        client_id: int = 99,
        probe_interval_s: float = DEFAULT_PROBE_INTERVAL_S,
        tcp_timeout_s: float = DEFAULT_TCP_TIMEOUT_S,
        handshake_timeout_s: float = DEFAULT_HANDSHAKE_TIMEOUT_S,
        warning_threshold: int = DEFAULT_WARNING_THRESHOLD,
        critical_threshold: int = DEFAULT_CRITICAL_THRESHOLD,
        state_path: str = DEFAULT_STATE_PATH,
        notifier: Any | None = None,  # WebhookNotifier; lazy import keeps tests light
        # PM #9 auto-restart wiring. Off by default — a stuck gateway is
        # better than an auto-restart loop. Operator opts in via env.
        auto_restart_enabled: bool = False,
        auto_restart_unit: str = DEFAULT_AUTO_RESTART_UNIT,
        auto_restart_cooldown_s: float = DEFAULT_AUTO_RESTART_COOLDOWN_S,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.probe_interval_s = probe_interval_s
        self.tcp_timeout_s = tcp_timeout_s
        self.handshake_timeout_s = handshake_timeout_s
        self.warning_threshold = warning_threshold
        self.critical_threshold = critical_threshold
        self.state_path = Path(state_path)
        self._notifier = notifier
        self._status = ConnectivityStatus(host=host, port=port)
        self._alert_state = STATE_GREEN  # last severity actually fired
        self.auto_restart_enabled = auto_restart_enabled
        self.auto_restart_unit = auto_restart_unit
        self.auto_restart_cooldown_s = auto_restart_cooldown_s
        # Monotonic timestamp of the last `systemctl restart` invocation,
        # used to enforce auto_restart_cooldown_s.
        self._last_restart_attempt: float = 0.0

    # -- Factory ------------------------------------------------------------

    @classmethod
    def from_env(cls) -> IbkrConnectivityMonitor:
        """Build from the same env vars Sibyl's IBKR auth uses."""
        host = os.environ.get("IBKR_HOST", "127.0.0.1")
        # Honor IBKR_PAPER toggle; default paper port (4002) matches our deploy.
        paper = os.environ.get("IBKR_PAPER", "true").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        default_port = 4002 if paper else 4001
        port = int(os.environ.get("IBKR_PORT", str(default_port)))
        # Use a high client_id to avoid colliding with LiveTrader's id=1.
        client_id = int(os.environ.get("IBKR_MONITOR_CLIENT_ID", "99"))
        interval = float(os.environ.get("IBKR_MONITOR_INTERVAL_S", str(DEFAULT_PROBE_INTERVAL_S)))
        state_path = os.environ.get("IBKR_MONITOR_STATE_PATH", DEFAULT_STATE_PATH)
        # PM #9 auto-restart wiring. Off by default — operator opts in via
        # IBKR_AUTO_RESTART=true. Honor the same truthy strings as IBKR_PAPER.
        auto_restart_enabled = os.environ.get("IBKR_AUTO_RESTART", "false").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        auto_restart_unit = os.environ.get("IBKR_AUTO_RESTART_UNIT", DEFAULT_AUTO_RESTART_UNIT)
        auto_restart_cooldown_s = float(
            os.environ.get("IBKR_AUTO_RESTART_COOLDOWN_S", str(DEFAULT_AUTO_RESTART_COOLDOWN_S))
        )
        return cls(
            host=host,
            port=port,
            client_id=client_id,
            probe_interval_s=interval,
            state_path=state_path,
            auto_restart_enabled=auto_restart_enabled,
            auto_restart_unit=auto_restart_unit,
            auto_restart_cooldown_s=auto_restart_cooldown_s,
        )

    # -- Public read API ----------------------------------------------------

    @property
    def status(self) -> ConnectivityStatus:
        return self._status

    def snapshot(self) -> dict[str, Any]:
        return self._status.to_dict()

    @classmethod
    def read_state_file(cls, path: str | Path = DEFAULT_STATE_PATH) -> dict[str, Any] | None:
        """Read the most recent snapshot written by a running monitor.

        Returns ``None`` if the file does not exist or is unparseable —
        the dashboard treats absence as ``state="unknown"``.
        """
        try:
            return cast(dict[str, Any], json.loads(Path(path).read_text()))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    # -- Probe --------------------------------------------------------------

    async def probe_once(self) -> ProbeResult:
        """Run one probe cycle: TCP → ib_async handshake → managedAccounts."""
        t0 = time.monotonic()

        # Stage 1: TCP reachable? Use asyncio.open_connection so we never
        # block the event loop on a slow DNS lookup or hung handshake.
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=self.tcp_timeout_s,
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        except (TimeoutError, OSError) as e:
            return ProbeResult(
                ok=False,
                stage="tcp",
                error=f"{type(e).__name__}: {e}",
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        # Stage 2: ib_async handshake
        try:
            from ib_async import IB
        except ImportError as e:
            return ProbeResult(
                ok=False,
                stage="handshake",
                error=f"ib_async import failed: {e}",
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        ib = IB()
        try:
            await asyncio.wait_for(
                ib.connectAsync(self.host, self.port, clientId=self.client_id),
                timeout=self.handshake_timeout_s,
            )
        except Exception as e:
            return ProbeResult(
                ok=False,
                stage="handshake",
                error=f"{type(e).__name__}: {e}",
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        # Stage 3: account list non-empty (else we're authed-but-broken)
        try:
            accounts = list(ib.managedAccounts())
            if not accounts:
                return ProbeResult(
                    ok=False,
                    stage="accounts",
                    error="managedAccounts() returned empty list",
                    elapsed_ms=(time.monotonic() - t0) * 1000.0,
                )
            return ProbeResult(
                ok=True,
                stage="ok",
                managed_accounts=accounts,
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )
        finally:
            try:
                ib.disconnect()
            except Exception:
                logger.debug("ib_async disconnect raised", exc_info=True)

    # -- Loop ---------------------------------------------------------------

    async def run_forever(self) -> None:
        """Probe-alert-write loop. Runs until cancelled."""
        logger.info(
            "IbkrConnectivityMonitor starting on %s:%d (interval=%.1fs)",
            self.host,
            self.port,
            self.probe_interval_s,
        )
        while True:
            result = await self.probe_once()
            self._update_status(result)
            self._write_state()
            await self._maybe_alert(result)
            await asyncio.sleep(self.probe_interval_s)

    # -- Internals ----------------------------------------------------------

    def _update_status(self, result: ProbeResult) -> None:
        s = self._status
        now = datetime.now(UTC).isoformat()
        s.last_probe_at = now
        s.last_elapsed_ms = result.elapsed_ms
        s.probe_count += 1

        if result.ok:
            s.success_count += 1
            s.consecutive_successes += 1
            s.consecutive_failures = 0
            s.last_success_at = now
            s.last_error = ""
            s.managed_accounts = result.managed_accounts
            s.state = STATE_GREEN
        else:
            s.failure_count += 1
            s.consecutive_failures += 1
            s.consecutive_successes = 0
            s.last_failure_at = now
            s.last_error = f"{result.stage}: {result.error}"
            if s.consecutive_failures >= self.critical_threshold:
                s.state = STATE_RED
            elif s.consecutive_failures >= self.warning_threshold:
                s.state = STATE_YELLOW
            # else: stay GREEN until we cross the warning threshold

    def _write_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._status.to_dict(), indent=2))
            tmp.replace(self.state_path)
        except OSError:
            logger.debug("ConnectivityStatus write failed", exc_info=True)

    async def _maybe_alert(self, result: ProbeResult) -> None:
        """Fire webhook only on state transitions to avoid alert storms."""
        new_state = self._status.state
        prev = self._alert_state
        if new_state == prev:
            return

        # Audit R-P1-4: emit a structured journald line on every state
        # transition with the probe stage that caused it. Without this,
        # journalctl shows only the startup line + webhook delivery
        # warnings — operators investigating "why did the panel go red?"
        # had to read the JSON state file. With grep-friendly tags
        # (`probe=<state> stage=<tcp|handshake|accounts|ok>`) the
        # transition reason surfaces at the unit-journal level.
        logger.warning(
            "IBKR probe state transition: probe=%s prev=%s stage=%s "
            "consecutive_failures=%d last_error=%r",
            new_state,
            prev,
            result.stage,
            self._status.consecutive_failures,
            self._status.last_error,
        )

        notifier = self._notifier
        if notifier is None:
            try:
                from sibyl.monitoring.webhooks import WebhookNotifier

                notifier = WebhookNotifier.from_env()
                self._notifier = notifier
            except Exception:
                logger.debug("WebhookNotifier unavailable", exc_info=True)
                self._alert_state = new_state
                return

        msg, severity = self._compose_alert(prev, new_state)
        details = {
            "host": self.host,
            "port": self.port,
            "consecutive_failures": self._status.consecutive_failures,
            "last_error": self._status.last_error,
            "last_success_at": self._status.last_success_at,
        }
        try:
            await notifier.notify(
                event_type="broker_connectivity",
                message=msg,
                details=details,
                severity=severity,
            )
        except Exception:
            logger.warning("broker_connectivity notify failed", exc_info=True)

        self._alert_state = new_state

        # PM #9 — auto-restart wiring. Fire `systemctl --user restart <unit>`
        # on RED transition iff:
        #   * the operator opted in (auto_restart_enabled),
        #   * the most recent probe failed at the TCP stage (gateway process
        #     dead, not handshake/auth — restarting wouldn't fix auth bugs),
        #   * we're past the cooldown window (avoids restart loop).
        # Same `try/except` discipline as the webhook path: a failed restart
        # must not crash the monitor.
        if new_state == STATE_RED and self.auto_restart_enabled and result.stage == "tcp":
            await self._maybe_auto_restart()

    async def _maybe_auto_restart(self) -> None:
        """Invoke `systemctl --user restart <unit>` if cooldown allows.

        Runs as a non-blocking subprocess so a hung systemctl can't pin the
        monitor's event loop. Logs both the attempt and the outcome with
        enough context to triage from journald.
        """
        now = time.monotonic()
        elapsed = now - self._last_restart_attempt
        if self._last_restart_attempt > 0 and elapsed < self.auto_restart_cooldown_s:
            logger.info(
                "IBKR auto-restart skipped: cooldown=%.0fs elapsed=%.0fs unit=%s",
                self.auto_restart_cooldown_s,
                elapsed,
                self.auto_restart_unit,
            )
            return
        self._last_restart_attempt = now
        logger.warning(
            "IBKR auto-restart firing: unit=%s reason=red_transition_tcp_stage host=%s:%s",
            self.auto_restart_unit,
            self.host,
            self.port,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl",
                "--user",
                "restart",
                self.auto_restart_unit,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            # Bounded wait — `systemctl restart` returns once the unit is
            # active (or active-ish for Type=simple). 30s covers the
            # gateway+IBC startup envelope on gmk; longer just delays the
            # next probe cycle without value.
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except (TimeoutError, FileNotFoundError, OSError) as exc:
            logger.warning(
                "IBKR auto-restart subprocess failed: unit=%s err=%r",
                self.auto_restart_unit,
                exc,
            )
            return
        if proc.returncode == 0:
            logger.info(
                "IBKR auto-restart OK: unit=%s rc=0 stdout=%r",
                self.auto_restart_unit,
                stdout.decode(errors="replace").strip()[:200],
            )
        else:
            logger.warning(
                "IBKR auto-restart non-zero exit: unit=%s rc=%s stderr=%r",
                self.auto_restart_unit,
                proc.returncode,
                stderr.decode(errors="replace").strip()[:200],
            )

    def _compose_alert(self, prev: str, new: str) -> tuple[str, str]:
        if new == STATE_RED:
            return (
                f"IBKR gateway DOWN at {self.host}:{self.port} — "
                f"{self._status.consecutive_failures} consecutive failures "
                f"({self._status.last_error})",
                "critical",
            )
        if new == STATE_YELLOW:
            return (
                f"IBKR gateway DEGRADED at {self.host}:{self.port} — "
                f"{self._status.consecutive_failures} consecutive failures "
                f"({self._status.last_error})",
                "warning",
            )
        # GREEN — recovery
        return (
            f"IBKR gateway RECOVERED at {self.host}:{self.port} (was {prev})",
            "info",
        )


# ---------------------------------------------------------------------------
# Module entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """``python -m sibyl.monitoring.ibkr_connectivity`` runs the monitor."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    monitor = IbkrConnectivityMonitor.from_env()
    try:
        asyncio.run(monitor.run_forever())
    except KeyboardInterrupt:
        logger.info("IbkrConnectivityMonitor stopped")


if __name__ == "__main__":
    main()
