"""Memory-pressure probe.

Mirrors ``ibkr_connectivity.IbkrConnectivityMonitor`` shape but cheaper —
reads ``/proc/meminfo`` + ``/proc/pressure/memory`` (PSI) on a 60-second
cadence, writes a JSON snapshot the dashboard can read, and emits a
webhook on state transitions with hysteresis.

State machine::

    GREEN  ─── MemAvailable < 1 GiB ────▶ YELLOW (≥3 consecutive)   webhook WARNING
    GREEN  ─── PSI some avg60 > 30% ────▶ YELLOW (≥3 consecutive)   webhook WARNING
    YELLOW ─── MemAvailable < 256 MiB ──▶ RED    (≥3 consecutive)   webhook CRITICAL
    YELLOW ─── PSI some avg60 > 50% ────▶ RED    (≥3 consecutive)   webhook CRITICAL
    RED    ─── back under thresholds ───▶ GREEN  (≥3 consecutive)   webhook INFO recovery

Linux only — ``/proc/pressure/memory`` requires kernel 4.20+ with
``CONFIG_PSI=y``. Returns ``state="unknown"`` and skips the PSI check when
the file is absent (e.g. macOS dev box). MemAvailable check always works.

Usage as a systemd-user service::

    monitor = MemoryPressureMonitor.from_env()
    monitor.run_forever()

Usage one-off::

    probe = monitor.probe_once()
    print(probe.mem_available_mib, probe.psi_some_avg60)
"""

from __future__ import annotations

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

DEFAULT_STATE_PATH = "/tmp/sibyl-memory-pressure.json"
DEFAULT_PROBE_INTERVAL_S = 60.0

# MemAvailable thresholds. YELLOW at 1 GiB, RED at 256 MiB. Conservative
# defaults; tune via env if the box's working set differs.
DEFAULT_YELLOW_MEM_MIB = 1024.0
DEFAULT_RED_MEM_MIB = 256.0

# PSI ``some avg60`` thresholds (percentage of time some task stalled on
# memory in the last 60s). PSI > 0 means *something* stalled — 30% is the
# "your machine is starting to thrash" line, 50% is "OOM is imminent".
DEFAULT_YELLOW_PSI_AVG60 = 30.0
DEFAULT_RED_PSI_AVG60 = 50.0

# Hysteresis — N consecutive samples must agree before transitioning.
# Smooths over the inevitable 1-cycle blips from ingest spikes or backup
# jobs without losing signal for sustained pressure.
DEFAULT_TRANSITION_SAMPLES = 3

MEMINFO_PATH = Path("/proc/meminfo")
PSI_PATH = Path("/proc/pressure/memory")

STATE_GREEN = "green"
STATE_YELLOW = "yellow"
STATE_RED = "red"
STATE_UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# Result + status types
# ---------------------------------------------------------------------------


@dataclass
class ProbeSample:
    """One read of /proc/meminfo + /proc/pressure/memory."""

    ok: bool
    mem_available_mib: float = 0.0
    mem_total_mib: float = 0.0
    psi_some_avg10: float = 0.0
    psi_some_avg60: float = 0.0
    psi_some_avg300: float = 0.0
    psi_available: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PressureStatus:
    """Snapshot suitable for serialization to the dashboard state file."""

    state: str = STATE_GREEN
    last_probe_at: str | None = None
    last_state_change_at: str | None = None
    last_sample: ProbeSample | None = None
    consecutive_at_state: int = 0
    probe_count: int = 0
    yellow_count: int = 0
    red_count: int = 0
    thresholds: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        # ProbeSample inside is also a dataclass, asdict handles it.
        return d


# ---------------------------------------------------------------------------
# Probe (pure functions — easy to test)
# ---------------------------------------------------------------------------


def parse_meminfo(text: str) -> dict[str, float]:
    """Parse /proc/meminfo content → mapping of key → value in KiB.

    Values stripped of the trailing ``" kB"``. Unknown lines skipped.
    """
    out: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        rest = rest.strip()
        if rest.endswith("kB"):
            rest = rest[:-2].strip()
        try:
            out[key.strip()] = float(rest)
        except ValueError:
            continue
    return out


def parse_psi(text: str) -> tuple[float, float, float]:
    """Parse /proc/pressure/memory ``some`` line → (avg10, avg60, avg300).

    The file has two lines, ``some`` and ``full``; we only care about
    ``some`` (any task stalled). Format::

        some avg10=0.00 avg60=0.00 avg300=0.00 total=0
        full avg10=0.00 avg60=0.00 avg300=0.00 total=0
    """
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != "some":
            continue
        kv: dict[str, float] = {}
        for tok in parts[1:]:
            if "=" not in tok:
                continue
            k, _, v = tok.partition("=")
            try:
                kv[k] = float(v)
            except ValueError:
                continue
        return (kv.get("avg10", 0.0), kv.get("avg60", 0.0), kv.get("avg300", 0.0))
    return (0.0, 0.0, 0.0)


def read_probe(
    *,
    meminfo_path: Path = MEMINFO_PATH,
    psi_path: Path = PSI_PATH,
) -> ProbeSample:
    """Read /proc files and return a ProbeSample. Fail-soft on missing files."""
    try:
        text = meminfo_path.read_text()
    except OSError as e:
        return ProbeSample(ok=False, error=f"meminfo read: {e}")

    info = parse_meminfo(text)
    mem_total_kib = info.get("MemTotal", 0.0)
    mem_avail_kib = info.get("MemAvailable", 0.0)
    if mem_total_kib <= 0:
        return ProbeSample(ok=False, error="MemTotal missing or zero")

    psi_available = False
    avg10 = avg60 = avg300 = 0.0
    if psi_path.exists():
        try:
            avg10, avg60, avg300 = parse_psi(psi_path.read_text())
            psi_available = True
        except OSError:
            psi_available = False

    return ProbeSample(
        ok=True,
        mem_available_mib=mem_avail_kib / 1024.0,
        mem_total_mib=mem_total_kib / 1024.0,
        psi_some_avg10=avg10,
        psi_some_avg60=avg60,
        psi_some_avg300=avg300,
        psi_available=psi_available,
    )


def classify(
    sample: ProbeSample,
    *,
    yellow_mem_mib: float,
    red_mem_mib: float,
    yellow_psi_avg60: float,
    red_psi_avg60: float,
) -> str:
    """Pure function: sample → state. Used by tests + the run loop."""
    if not sample.ok:
        return STATE_UNKNOWN
    if sample.mem_available_mib <= red_mem_mib:
        return STATE_RED
    if sample.psi_available and sample.psi_some_avg60 >= red_psi_avg60:
        return STATE_RED
    if sample.mem_available_mib <= yellow_mem_mib:
        return STATE_YELLOW
    if sample.psi_available and sample.psi_some_avg60 >= yellow_psi_avg60:
        return STATE_YELLOW
    return STATE_GREEN


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class MemoryPressureMonitor:
    """Periodic memory-pressure probe with hysteresis-driven webhook alerts."""

    def __init__(
        self,
        *,
        probe_interval_s: float = DEFAULT_PROBE_INTERVAL_S,
        yellow_mem_mib: float = DEFAULT_YELLOW_MEM_MIB,
        red_mem_mib: float = DEFAULT_RED_MEM_MIB,
        yellow_psi_avg60: float = DEFAULT_YELLOW_PSI_AVG60,
        red_psi_avg60: float = DEFAULT_RED_PSI_AVG60,
        transition_samples: int = DEFAULT_TRANSITION_SAMPLES,
        state_path: str = DEFAULT_STATE_PATH,
        notifier: Any | None = None,
        meminfo_path: Path = MEMINFO_PATH,
        psi_path: Path = PSI_PATH,
    ) -> None:
        self.probe_interval_s = probe_interval_s
        self.yellow_mem_mib = yellow_mem_mib
        self.red_mem_mib = red_mem_mib
        self.yellow_psi_avg60 = yellow_psi_avg60
        self.red_psi_avg60 = red_psi_avg60
        self.transition_samples = transition_samples
        self.state_path = Path(state_path)
        self._notifier = notifier
        self._meminfo_path = meminfo_path
        self._psi_path = psi_path
        self._status = PressureStatus(
            thresholds={
                "yellow_mem_mib": yellow_mem_mib,
                "red_mem_mib": red_mem_mib,
                "yellow_psi_avg60": yellow_psi_avg60,
                "red_psi_avg60": red_psi_avg60,
            }
        )
        self._candidate_state: str | None = None
        self._candidate_count = 0
        self._alert_state = STATE_GREEN  # last severity actually fired

    @classmethod
    def from_env(cls) -> MemoryPressureMonitor:
        interval = float(
            os.environ.get("SIBYL_MEMORY_PROBE_INTERVAL_S", str(DEFAULT_PROBE_INTERVAL_S))
        )
        return cls(
            probe_interval_s=interval,
            yellow_mem_mib=float(
                os.environ.get("SIBYL_MEMORY_YELLOW_MIB", str(DEFAULT_YELLOW_MEM_MIB))
            ),
            red_mem_mib=float(os.environ.get("SIBYL_MEMORY_RED_MIB", str(DEFAULT_RED_MEM_MIB))),
            yellow_psi_avg60=float(
                os.environ.get("SIBYL_MEMORY_YELLOW_PSI", str(DEFAULT_YELLOW_PSI_AVG60))
            ),
            red_psi_avg60=float(os.environ.get("SIBYL_MEMORY_RED_PSI", str(DEFAULT_RED_PSI_AVG60))),
            state_path=os.environ.get("SIBYL_MEMORY_STATE_PATH", DEFAULT_STATE_PATH),
        )

    @property
    def status(self) -> PressureStatus:
        return self._status

    def snapshot(self) -> dict[str, Any]:
        return self._status.to_dict()

    @classmethod
    def read_state_file(cls, path: str | Path = DEFAULT_STATE_PATH) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], json.loads(Path(path).read_text()))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def probe_once(self) -> ProbeSample:
        sample = read_probe(meminfo_path=self._meminfo_path, psi_path=self._psi_path)
        now_iso = datetime.now(UTC).isoformat()
        new_state = classify(
            sample,
            yellow_mem_mib=self.yellow_mem_mib,
            red_mem_mib=self.red_mem_mib,
            yellow_psi_avg60=self.yellow_psi_avg60,
            red_psi_avg60=self.red_psi_avg60,
        )

        # Hysteresis: only transition after `transition_samples` agreeing reads.
        if new_state == self._status.state:
            self._candidate_state = None
            self._candidate_count = 0
            self._status.consecutive_at_state += 1
        elif new_state == self._candidate_state:
            self._candidate_count += 1
            if self._candidate_count >= self.transition_samples:
                self._fire_transition(self._status.state, new_state, sample, now_iso)
                self._candidate_state = None
                self._candidate_count = 0
        else:
            self._candidate_state = new_state
            self._candidate_count = 1

        self._status.last_probe_at = now_iso
        self._status.last_sample = sample
        self._status.probe_count += 1
        if new_state == STATE_YELLOW:
            self._status.yellow_count += 1
        elif new_state == STATE_RED:
            self._status.red_count += 1

        self._write_state_file()
        return sample

    def _fire_transition(
        self, prev: str, new_state: str, sample: ProbeSample, now_iso: str
    ) -> None:
        self._status.state = new_state
        self._status.last_state_change_at = now_iso
        self._status.consecutive_at_state = 1

        logger.warning(
            "memory-pressure state transition: %s -> %s mem_available_mib=%.0f psi_avg60=%.2f",
            prev,
            new_state,
            sample.mem_available_mib,
            sample.psi_some_avg60,
        )

        notifier = self._notifier
        if notifier is None:
            try:
                from sibyl.monitoring.webhooks import WebhookNotifier

                notifier = WebhookNotifier.from_env()
                self._notifier = notifier
            except Exception:  # noqa: BLE001 — fail-soft, monitor must keep ticking
                logger.debug("WebhookNotifier unavailable", exc_info=True)
                self._alert_state = new_state
                return

        msg, severity = self._compose_alert(prev, new_state, sample)
        details = {
            "mem_available_mib": sample.mem_available_mib,
            "mem_total_mib": sample.mem_total_mib,
            "psi_some_avg10": sample.psi_some_avg10,
            "psi_some_avg60": sample.psi_some_avg60,
            "psi_some_avg300": sample.psi_some_avg300,
            "psi_available": sample.psi_available,
            "thresholds": self._status.thresholds,
        }
        try:
            notifier.notify(
                event_type="memory_pressure",
                message=msg,
                details=details,
                severity=severity,
            )
        except Exception:  # noqa: BLE001 — notifier failure must not crash monitor
            logger.warning("memory_pressure notify failed", exc_info=True)
        self._alert_state = new_state

    @staticmethod
    def _compose_alert(prev: str, new_state: str, sample: ProbeSample) -> tuple[str, str]:
        if new_state == STATE_RED:
            return (
                f"MEMORY RED: available={sample.mem_available_mib:.0f}MiB "
                f"PSI(some avg60)={sample.psi_some_avg60:.1f}% (prev={prev})",
                "critical",
            )
        if new_state == STATE_YELLOW:
            return (
                f"memory yellow: available={sample.mem_available_mib:.0f}MiB "
                f"PSI(some avg60)={sample.psi_some_avg60:.1f}% (prev={prev})",
                "warning",
            )
        if new_state == STATE_GREEN:
            return (
                f"memory recovered: available={sample.mem_available_mib:.0f}MiB "
                f"PSI(some avg60)={sample.psi_some_avg60:.1f}% (prev={prev})",
                "info",
            )
        return (f"memory state -> {new_state} (prev={prev})", "info")

    def _write_state_file(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._status.to_dict(), indent=2, default=str))
            tmp.replace(self.state_path)
        except OSError:
            logger.warning("failed to write memory-pressure state file", exc_info=True)

    def run_forever(self) -> None:  # pragma: no cover — long-running
        logger.info(
            "memory-pressure monitor starting: interval=%.0fs thresholds=%s state_path=%s",
            self.probe_interval_s,
            self._status.thresholds,
            self.state_path,
        )
        while True:
            try:
                self.probe_once()
            except Exception:  # noqa: BLE001 — never let a probe error kill the loop
                logger.exception("probe_once raised")
            time.sleep(self.probe_interval_s)


def main() -> int:  # pragma: no cover — CLI entry, exercised by smoke
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    MemoryPressureMonitor.from_env().run_forever()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
