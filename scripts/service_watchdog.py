#!/usr/bin/env python3
"""Sibyl service watchdog — auto-remediation for stuck systemd units.

Detects ``sibyl-*`` units stuck in restart loops (real-world example:
``sibyl-paper-crypto.service`` activating/auto-restart since 17:50 EDT
yesterday — main process exits 0/SUCCESS in 2.6s, ``Restart=on-failure``
keeps re-firing). For each detected unit:

  1. Pulls the last 200 lines of ``journalctl -u <unit>``.
  2. Sends them to the local 70B (translated from
     ``claude-haiku-4-5-20251001`` — see ``sibyl.llm.local_client``)
     with a prompt asking for a one-paragraph postmortem in JSON.
  3. Appends the postmortem to
     ``data/watchdog/postmortems_<YYYY-MM-DD>.jsonl``.
  4. If ``should_auto_disable=true`` AND severity is ``high`` or
     ``critical`` AND the unit is NOT in the essential allowlist
     (``configs/watchdog.toml``), runs ``sudo systemctl disable --now``
     and alerts via ``WebhookNotifier.from_env()``.
  5. Otherwise: alerts without disabling.

``--dry-run`` skips both the systemctl mutation and the webhook call.

Designed to be invoked by ``deploy/systemd/sibyl-service-watchdog.timer``
every 15 min. The service unit must run with sudo/root privileges to
disable failing units; see the unit file's comment block for details.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from sibyl.monitoring.webhooks import (
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
)

logger = logging.getLogger("sibyl.service_watchdog")

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


app = typer.Typer(
    add_completion=False,
    help="Sibyl service watchdog — detect restart loops, write postmortems, auto-disable.",
)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_RETRY_THRESHOLD = 5
DEFAULT_TIME_WINDOW_S = 3600  # 1 hour
DEFAULT_JOURNAL_LINES = 200
DEFAULT_MODEL = "claude-haiku-4-5-20251001"

# Severity strings that trigger auto-disable when allowed.
DISABLE_SEVERITIES = frozenset({"high", "critical"})

# This watchdog runs every 15 min. Auto-disable self-limits the page storm
# (disabled unit -> stops looping), but an ESSENTIAL unit is exempt from
# disable (`... and not is_essential`), so a high-severity essential
# restart-looper would page every 15 min forever — critical bypasses the
# notifier's dedup (panel review, 2026-07-30). Page on the first detection and
# on any escalation, then at most once per this window per unit.
PAGE_COOLDOWN_SECONDS = int(os.environ.get("SIBYL_WATCHDOG_PAGE_COOLDOWN_S", "21600"))  # 6h


def _page_state_path(output_dir: Path) -> Path:
    return output_dir / "watchdog_page_state.json"


def _should_page(unit: str, severity: str, output_dir: Path, *, now: datetime) -> bool:
    """First detection / escalation always pages; repeats respect the cooldown.

    Fail-OPEN on any state error: a cooldown that suppresses because its own
    bookkeeping broke is worse than a duplicate page.
    """
    try:
        path = _page_state_path(output_dir)
        raw = json.loads(path.read_text()) if path.exists() else {}
        prev = raw.get(unit) or {}
        last_at, last_sev = prev.get("at"), prev.get("severity")
        if not last_at:
            return True
        if severity != last_sev:
            return True  # escalation (or change) — always worth a page
        return (now - datetime.fromisoformat(last_at)).total_seconds() >= PAGE_COOLDOWN_SECONDS
    except Exception:  # noqa: BLE001 — SAFETY: never suppress on a state error
        return True


def _record_page(unit: str, severity: str, output_dir: Path, *, now: datetime) -> None:
    """Stamp the per-unit page marker. Advisory only; failures are ignored."""
    try:
        path = _page_state_path(output_dir)
        raw = json.loads(path.read_text()) if path.exists() else {}
        raw[unit] = {"at": now.isoformat(), "severity": severity}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, indent=1))
        tmp.replace(path)
    except Exception:  # noqa: BLE001 — SAFETY: advisory bookkeeping only
        pass


# Postmortem severity (low/medium/high/critical) -> webhook routing severity.
# The postmortem vocabulary is the LLM's; the webhook's is the router's.
_WATCHDOG_SEVERITY_MAP: dict[str, str] = {
    "low": SEVERITY_INFO,
    "medium": SEVERITY_WARNING,
    "high": SEVERITY_CRITICAL,
    "critical": SEVERITY_CRITICAL,
}
KNOWN_SEVERITIES = frozenset({"low", "medium", "high", "critical"})


POSTMORTEM_PROMPT = """You are a Linux SRE writing a postmortem for a systemd
service that has been stuck in a restart loop. Below are the most recent
journal lines and the parsed unit state.

Write ONE paragraph (3-5 sentences) identifying the root cause and
proposing a fix. Then output a single JSON object on its own line with
EXACTLY these keys:

  - root_cause: string (1-2 sentences, what's actually broken).
  - severity: one of "low", "medium", "high", "critical".
  - proposed_fix: string (concrete, actionable; e.g. "patch X.py to handle Y").
  - should_auto_disable: bool (true ONLY if leaving the unit running causes
    ongoing damage — log spam, resource leak, repeated failed external
    calls, persistent dependency failure that won't self-heal).

Format:
```
<your one-paragraph analysis>

{{"root_cause": "...", "severity": "...", "proposed_fix": "...", "should_auto_disable": true}}
```

Do NOT wrap the JSON in code fences. Output the prose paragraph then a
newline then the JSON object — nothing else.

Unit: {unit}
ActiveState: {active_state}
SubState: {sub_state}
NRestarts: {n_restarts}
Result: {result}
ExecMainStatus: {exec_main_status}

Recent journal (last {n_journal} lines):
```
{journal}
```
"""


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnitState:
    """Parsed systemctl-show snapshot for a single unit."""

    unit: str
    active_state: str
    sub_state: str
    n_restarts: int
    result: str
    exec_main_status: str

    def is_restart_loop(self, threshold: int) -> bool:
        """True if ActiveState=activating, SubState=auto-restart, restarts >= threshold."""
        return (
            self.active_state == "activating"
            and self.sub_state == "auto-restart"
            and self.n_restarts >= threshold
        )


@dataclass
class WatchdogConfig:
    """Loaded from ``configs/watchdog.toml`` (with safe defaults)."""

    retry_threshold: int = DEFAULT_RETRY_THRESHOLD
    time_window_s: int = DEFAULT_TIME_WINDOW_S
    journal_lines: int = DEFAULT_JOURNAL_LINES
    essential_units: frozenset[str] = field(
        default_factory=lambda: frozenset({"sibyl-monitor.service", "sibyl-tournament-rank.timer"})
    )

    def is_essential(self, unit: str) -> bool:
        return unit in self.essential_units


@dataclass
class Postmortem:
    """LLM-generated postmortem record."""

    unit: str
    timestamp: str
    root_cause: str
    severity: str
    proposed_fix: str
    should_auto_disable: bool
    raw_response: str
    parse_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "timestamp": self.timestamp,
            "root_cause": self.root_cause,
            "severity": self.severity,
            "proposed_fix": self.proposed_fix,
            "should_auto_disable": self.should_auto_disable,
            "raw_response": self.raw_response,
            "parse_ok": self.parse_ok,
        }


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def load_config(path: Path) -> WatchdogConfig:
    """Load ``configs/watchdog.toml``; fall back to defaults on missing/bad file."""
    if not path.is_file():
        logger.info("config %s missing; using defaults", path)
        return WatchdogConfig()

    try:
        import tomllib
    except ImportError:  # pragma: no cover - py<3.11 fallback
        import tomli as tomllib  # type: ignore[no-redef]

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("config %s unreadable: %s — using defaults", path, exc)
        return WatchdogConfig()

    defaults = raw.get("defaults", {}) if isinstance(raw, dict) else {}
    # Accept ``essential_units`` either at the top level or inside the
    # ``[defaults]`` table — TOML parsing puts a key declared after
    # ``[defaults]`` into that table, so the bundled config file lands
    # there. Top-level wins if both are set (explicit override).
    essential = None
    if isinstance(raw, dict):
        essential = raw.get("essential_units")
    if essential is None and isinstance(defaults, dict):
        essential = defaults.get("essential_units")
    if not isinstance(essential, list):
        essential = []

    return WatchdogConfig(
        retry_threshold=int(defaults.get("retry_threshold", DEFAULT_RETRY_THRESHOLD)),
        time_window_s=int(defaults.get("time_window_s", DEFAULT_TIME_WINDOW_S)),
        journal_lines=int(defaults.get("journal_lines", DEFAULT_JOURNAL_LINES)),
        essential_units=frozenset(str(u) for u in essential if isinstance(u, str)),
    )


# ---------------------------------------------------------------------------
# systemctl interaction
# ---------------------------------------------------------------------------


def run_systemctl(args: list[str], *, timeout: float = 15.0) -> tuple[int, str, str]:
    """Run a systemctl command. Returns (returncode, stdout, stderr).

    Wrapped for easy mocking in tests. Never raises — caller decides
    how to interpret a non-zero exit.
    """
    cmd = ["systemctl", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        logger.warning("systemctl not on PATH: %s", exc)
        return 127, "", str(exc)
    except subprocess.TimeoutExpired as exc:
        logger.warning("systemctl %s timed out after %.1fs", args, timeout)
        return 124, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def list_sibyl_units() -> list[str]:
    """Return the names of all sibyl-* units currently loaded."""
    rc, out, _ = run_systemctl(
        ["list-units", "sibyl-*", "--all", "--no-pager", "--no-legend", "--plain"]
    )
    if rc != 0:
        return []
    units: list[str] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        # The first column is the unit name. Subsequent columns are
        # LOAD/ACTIVE/SUB/DESCRIPTION; we only need the name here since
        # show_unit() does the real parsing.
        first = line.split()[0]
        if first.startswith("sibyl-"):
            units.append(first)
    return units


def parse_show_output(text: str, unit_name: str) -> UnitState:
    """Parse the output of ``systemctl show <unit>`` into a UnitState.

    ``systemctl show`` prints ``Key=value`` per line. Keys we care about
    are tolerant of missing values — restart counters in particular are
    only present once the unit has actually restarted.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        fields[k.strip()] = v.strip()

    try:
        n_restarts = int(fields.get("NRestarts", "0") or 0)
    except ValueError:
        n_restarts = 0

    return UnitState(
        unit=unit_name,
        active_state=fields.get("ActiveState", ""),
        sub_state=fields.get("SubState", ""),
        n_restarts=n_restarts,
        result=fields.get("Result", ""),
        exec_main_status=fields.get("ExecMainStatus", ""),
    )


def show_unit(unit: str) -> UnitState | None:
    """Return parsed state for ``unit``, or None on systemctl error."""
    rc, out, _ = run_systemctl(
        [
            "show",
            unit,
            "--property=ActiveState,SubState,NRestarts,Result,ExecMainStatus",
            "--no-pager",
        ]
    )
    if rc != 0:
        return None
    return parse_show_output(out, unit)


def journalctl_lines(unit: str, *, lines: int, since: str = "1 hour ago") -> str:
    """Return the last ``lines`` of journalctl output for the unit."""
    cmd = [
        "journalctl",
        "-u",
        unit,
        "--since",
        since,
        "-n",
        str(lines),
        "--no-pager",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("journalctl failed for %s: %s", unit, exc)
        return ""
    if proc.returncode != 0:
        logger.warning("journalctl %s exit=%d stderr=%s", unit, proc.returncode, proc.stderr[:200])
        return ""
    return proc.stdout


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def detect_restart_loops(
    units: list[str],
    *,
    threshold: int,
    show_fn: Any = show_unit,
) -> list[UnitState]:
    """Return UnitStates for every unit currently in a restart loop."""
    out: list[UnitState] = []
    for u in units:
        state = show_fn(u)
        if state is None:
            continue
        if state.is_restart_loop(threshold):
            out.append(state)
    return out


# ---------------------------------------------------------------------------
# LLM postmortem
# ---------------------------------------------------------------------------


def _coerce_should_disable(raw: Any) -> bool:
    """Tolerate string truthy values from less-disciplined model output."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "yes", "1"}
    return False


def _coerce_severity(raw: Any) -> str:
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in KNOWN_SEVERITIES:
            return s
    return "medium"


def parse_llm_response(text: str, unit: str) -> Postmortem:
    """Extract the JSON object from the LLM response.

    The prompt asks for ``<paragraph>\\n<json>`` so we scan for the last
    JSON object in the text. On parse failure we record the raw response
    and return a postmortem with ``parse_ok=False`` and conservative
    defaults (severity=medium, should_auto_disable=False) so the watchdog
    falls back to alerting only.
    """
    timestamp = datetime.now(UTC).isoformat()
    text = text or ""

    # Find the last balanced { ... } block in the text.
    json_obj: dict[str, Any] | None = None
    end = len(text)
    while True:
        rb = text.rfind("}", 0, end)
        if rb < 0:
            break
        # Walk left to find a matching '{'
        depth = 0
        start = -1
        for i in range(rb, -1, -1):
            ch = text[i]
            if ch == "}":
                depth += 1
            elif ch == "{":
                depth -= 1
                if depth == 0:
                    start = i
                    break
        if start < 0:
            break
        candidate = text[start : rb + 1]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                json_obj = parsed
                break
        except json.JSONDecodeError:
            pass
        end = start  # try an earlier closer

    if json_obj is None:
        logger.warning("failed to parse LLM response for %s; fallback to alert-only", unit)
        return Postmortem(
            unit=unit,
            timestamp=timestamp,
            root_cause="LLM response unparseable; manual review required.",
            severity="medium",
            proposed_fix="Review journalctl output manually.",
            should_auto_disable=False,
            raw_response=text[:4000],
            parse_ok=False,
        )

    return Postmortem(
        unit=unit,
        timestamp=timestamp,
        root_cause=str(json_obj.get("root_cause", "unknown")),
        severity=_coerce_severity(json_obj.get("severity")),
        proposed_fix=str(json_obj.get("proposed_fix", "investigate")),
        should_auto_disable=_coerce_should_disable(json_obj.get("should_auto_disable")),
        raw_response=text[:4000],
        parse_ok=True,
    )


def call_llm(
    *,
    state: UnitState,
    journal: str,
    model: str = DEFAULT_MODEL,
    client: Any | None = None,
) -> Postmortem:
    """Build the prompt, call the LLM, parse the response."""
    if client is None:
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()

    prompt = POSTMORTEM_PROMPT.format(
        unit=state.unit,
        active_state=state.active_state,
        sub_state=state.sub_state,
        n_restarts=state.n_restarts,
        result=state.result,
        exec_main_status=state.exec_main_status,
        n_journal=DEFAULT_JOURNAL_LINES,
        journal=journal[-12_000:],  # tail so the most recent crash is intact
    )

    try:
        resp = client.messages.create(
            model=model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:  # noqa: BLE001 - LLM backend can raise anything
        logger.warning("LLM call failed for %s: %s", state.unit, exc)
        return Postmortem(
            unit=state.unit,
            timestamp=datetime.now(UTC).isoformat(),
            root_cause=f"LLM unreachable: {exc}",
            severity="medium",
            proposed_fix="Investigate manually; LLM backend is down.",
            should_auto_disable=False,
            raw_response="",
            parse_ok=False,
        )

    text = ""
    try:
        text = resp.content[0].text  # anthropic-shaped
    except (AttributeError, IndexError, TypeError):
        text = str(resp)

    return parse_llm_response(text, state.unit)


# ---------------------------------------------------------------------------
# Postmortem persistence
# ---------------------------------------------------------------------------


def append_postmortem(pm: Postmortem, output_dir: Path, *, now: datetime | None = None) -> Path:
    """Append the postmortem as JSONL keyed by unit name. Returns the path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(UTC)
    target = output_dir / f"postmortems_{now.strftime('%Y-%m-%d')}.jsonl"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(pm.to_dict()) + "\n")
    return target


def ensure_empty_postmortem_file(output_dir: Path, *, now: datetime | None = None) -> Path:
    """Create (touch) the day's postmortem file even if no units failed.

    Keeps the contract that ``data/watchdog/postmortems_<date>.jsonl``
    always exists after a watchdog run, so downstream tooling never has
    to special-case "no file yet today".
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(UTC)
    target = output_dir / f"postmortems_{now.strftime('%Y-%m-%d')}.jsonl"
    target.touch(exist_ok=True)
    return target


# ---------------------------------------------------------------------------
# Remediation
# ---------------------------------------------------------------------------


def disable_unit(unit: str) -> tuple[bool, str]:
    """Run ``sudo systemctl disable --now <unit>``. Returns (success, stderr)."""
    cmd = ["sudo", "systemctl", "disable", "--now", unit]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return proc.returncode == 0, proc.stderr


def alert(
    *,
    pm: Postmortem,
    state: UnitState,
    disabled: bool,
    notifier: Any | None = None,
    output_dir: Path | None = None,
) -> None:
    """Send a webhook alert via ``WebhookNotifier.from_env()``.

    Errors are swallowed — alerting is best-effort and must never abort
    the watchdog loop.
    """
    if notifier is None:
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            notifier = WebhookNotifier.from_env()
        except Exception as exc:  # noqa: BLE001
            logger.warning("WebhookNotifier.from_env() failed: %s", exc)
            return

    action = "auto-disabled" if disabled else "alert-only"
    message = (
        f"sibyl-watchdog: {pm.unit} stuck in restart loop "
        f"(NRestarts={state.n_restarts}, severity={pm.severity}, action={action})"
    )
    details = {
        "unit": pm.unit,
        "active_state": state.active_state,
        "sub_state": state.sub_state,
        "n_restarts": state.n_restarts,
        "severity": pm.severity,
        "root_cause": pm.root_cause,
        "proposed_fix": pm.proposed_fix,
        "auto_disabled": disabled,
        "parse_ok": pm.parse_ok,
    }
    # Carry the postmortem's OWN severity into the alert. Posting the
    # registry default for `system` (info) buried restart-loops — including
    # auto-DISABLED units — in the digest channel, and a restart-looping unit
    # is never "failed", so the liveness sweeper doesn't page for it either
    # (sweep, 2026-07-30). An auto-disable is always at least critical: the
    # watchdog just stopped a service.
    severity = _WATCHDOG_SEVERITY_MAP.get(pm.severity, SEVERITY_WARNING)
    if disabled:
        severity = SEVERITY_CRITICAL
    # Only CRITICAL needs the local cooldown — warning/info stay inside the
    # notifier's own 5-min dedup, which critical deliberately bypasses. An
    # auto-disable is a one-shot state change and always pages.
    now = datetime.now(UTC)
    state_dir = output_dir if output_dir is not None else REPO_ROOT / "data" / "watchdog"
    if severity == SEVERITY_CRITICAL and not disabled:
        if not _should_page(pm.unit, severity, state_dir, now=now):
            logger.info(
                "watchdog: suppressing repeat critical page for %s (cooldown %ss)",
                pm.unit,
                PAGE_COOLDOWN_SECONDS,
            )
            return
    try:
        notifier.notify_sync("system", message, details, severity=severity)
        if severity == SEVERITY_CRITICAL:
            _record_page(pm.unit, severity, state_dir, now=now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notifier.notify_sync failed: %s", exc)


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------


@dataclass
class WatchdogResult:
    units_scanned: int
    units_failing: int
    postmortems_written: int
    units_disabled: int
    artifact: str
    actions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "units_scanned": self.units_scanned,
            "units_failing": self.units_failing,
            "postmortems_written": self.postmortems_written,
            "units_disabled": self.units_disabled,
            "artifact": self.artifact,
            "actions": self.actions,
        }


def run_watchdog(
    *,
    config: WatchdogConfig,
    output_dir: Path,
    dry_run: bool = False,
    model: str = DEFAULT_MODEL,
    list_fn: Any = list_sibyl_units,
    show_fn: Any = show_unit,
    journal_fn: Any = journalctl_lines,
    llm_fn: Any | None = None,
    disable_fn: Any = disable_unit,
    notifier: Any | None = None,
    now: datetime | None = None,
) -> WatchdogResult:
    """End-to-end pipeline. All systemctl/LLM/network calls are injectable."""
    now = now or datetime.now(UTC)
    units = list_fn()
    failing = detect_restart_loops(units, threshold=config.retry_threshold, show_fn=show_fn)

    artifact = ensure_empty_postmortem_file(output_dir, now=now)

    actions: list[dict[str, Any]] = []
    n_disabled = 0
    n_postmortems = 0

    for state in failing:
        journal = journal_fn(state.unit, lines=config.journal_lines)

        if llm_fn is not None:
            pm = llm_fn(state=state, journal=journal, model=model)
        else:
            pm = call_llm(state=state, journal=journal, model=model)

        artifact = append_postmortem(pm, output_dir, now=now)
        n_postmortems += 1

        is_essential = config.is_essential(state.unit)
        wants_disable = (
            pm.should_auto_disable and pm.severity in DISABLE_SEVERITIES and not is_essential
        )

        disabled = False
        disable_err = ""
        if wants_disable and not dry_run:
            ok, err = disable_fn(state.unit)
            disabled = ok
            disable_err = err
            if ok:
                n_disabled += 1
            else:
                logger.warning("disable %s failed: %s", state.unit, err)

        if not dry_run:
            alert(
                pm=pm,
                state=state,
                disabled=disabled,
                notifier=notifier,
                output_dir=output_dir,
            )

        actions.append(
            {
                "unit": state.unit,
                "n_restarts": state.n_restarts,
                "severity": pm.severity,
                "essential": is_essential,
                "should_auto_disable": pm.should_auto_disable,
                "wants_disable": wants_disable,
                "disabled": disabled,
                "disable_err": disable_err,
                "dry_run": dry_run,
                "parse_ok": pm.parse_ok,
            }
        )

    return WatchdogResult(
        units_scanned=len(units),
        units_failing=len(failing),
        postmortems_written=n_postmortems,
        units_disabled=n_disabled,
        artifact=str(artifact),
        actions=actions,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@app.command()
def run(
    config_path: Path = typer.Option(
        REPO_ROOT / "configs" / "watchdog.toml",
        "--config",
        "-c",
        help="Path to watchdog.toml.",
    ),
    output_dir: Path = typer.Option(
        REPO_ROOT / "data" / "watchdog",
        "--output-dir",
        "-o",
        help="Directory for postmortems_<date>.jsonl.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Skip systemctl mutations and webhook calls.",
    ),
    model: str = typer.Option(
        DEFAULT_MODEL,
        "--model",
        help="LLM model name (translated to local 70B by sibyl.llm.local_client).",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Scan sibyl-* units, write postmortems for restart loops, optionally disable."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if dry_run:
        # Belt-and-suspenders: explicitly tell the env-aware notifier
        # to short-circuit. ``run_watchdog`` already skips notify in
        # dry-run mode, but this prevents accidental side-effects from
        # any future code path that builds a notifier eagerly.
        os.environ.setdefault("SIBYL_WEBHOOK_ENABLED", "0")

    config = load_config(config_path)
    result = run_watchdog(
        config=config,
        output_dir=output_dir,
        dry_run=dry_run,
        model=model,
    )
    typer.echo(json.dumps(result.to_dict(), indent=2))


if __name__ == "__main__":
    app()
