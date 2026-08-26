"""The price-cache seam auditor must actually RUN, and its finding must reach a human.

``scripts/audit_price_cache_adjustment.py`` is a correct four-leg split-vs-crash
discriminator that, until now, was wired to NOTHING: no timer in either systemd
scope, no CI job, no ``just`` target. It fired only when an operator remembered
to type it. The seam it detects is created by a corporate action (a split whose
re-adjustment covered only the bounded ingest window, leaving the older prefix
at the pre-split scale), so it RECURS at every split — on 2026-08-01 four names
(BKNG, KLAC, DD, CRWD) were carrying fabricated one-day returns of -96%, -89.8%,
-75.2% and +198.8%.

These tests pin the wiring, not the detector (detector behaviour is owned by
``tests/unit/scripts/test_audit_price_cache_adjustment.py``):

* the ``.service`` is a oneshot that runs the alerting wrapper, and accepts
  exit 1 (``SuccessExitStatus=0 1``) so a genuine FINDING is not indistinguishable
  from a crash — the same convention as ``sibyl-positions-reconcile.service``;
* the ``.timer`` is weekly and fires BEFORE ``sibyl-r-strategies.timer``, the
  consumer the auditor exists to gate (its module docstring calls itself a
  "BLOCKING gate for T14-T17", the volume/microstructure sleeves that multiply
  price x volume). A verdict that lands AFTER the panel run it gates is worth
  nothing, so the ordering is the load-bearing property — not the mere existence
  of a timer;
* a ``just`` target exists so the audit is one command for an operator too.

Parse-only; never starts a unit.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd-user"
SERVICE = UNIT_DIR / "sibyl-price-cache-seam-audit.service"
TIMER = UNIT_DIR / "sibyl-price-cache-seam-audit.timer"
RSTRAT_TIMER = UNIT_DIR / "sibyl-r-strategies.timer"


def _kv(path: Path) -> list[tuple[str, str]]:
    """All ``Key=Value`` pairs in a unit file (comments/sections stripped)."""
    out: list[tuple[str, str]] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            out.append((k.strip(), v.strip()))
    return out


def _values(path: Path, key: str) -> list[str]:
    return [v for k, v in _kv(path) if k == key]


def _sections(path: Path) -> set[str]:
    return {
        line.strip()[1:-1]
        for line in path.read_text().splitlines()
        if line.strip().startswith("[") and line.strip().endswith("]")
    }


def _weekday_seconds(oncalendar: str) -> tuple[str, int]:
    """(weekday, seconds-into-day) for a ``Dow *-*-* HH:MM:SS`` OnCalendar."""
    m = re.match(
        r"^(?P<dow>[A-Za-z]{3})\s+\*-\*-\*\s+(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})",
        oncalendar.strip(),
    )
    assert m, f"unrecognised OnCalendar form: {oncalendar!r}"
    return m["dow"], int(m["h"]) * 3600 + int(m["m"]) * 60 + int(m["s"])


def test_service_unit_exists_and_is_a_oneshot_wrapper_run() -> None:
    assert SERVICE.is_file(), (
        f"{SERVICE} missing — the seam auditor still runs nowhere. A correct "
        "detector nobody schedules is a detector that does not exist."
    )
    assert "Service" in _sections(SERVICE)
    assert _values(SERVICE, "Type") == ["oneshot"]
    execstart = _values(SERVICE, "ExecStart")
    assert execstart, "service has no ExecStart"
    assert any("scripts/price_cache_seam_watch.py" in e for e in execstart), (
        "the service must run the alerting wrapper (price_cache_seam_watch.py), not "
        "the bare auditor — the bare auditor prints a report and exits 0, so its "
        "findings would land in the journal and be read by nobody."
    )


def test_service_accepts_exit_42_as_a_finding_not_a_crash() -> None:
    """The wrapper exits 42 when it finds a seam (the house rule).

    Without ``SuccessExitStatus=0 42`` systemd marks the unit *failed* on every
    real finding, which is how a genuine detection becomes indistinguishable
    from a crashed run — and how operators learn to ignore the unit.

    It was ``0 1`` until 2026-08-26. That blessed the DEFAULT crash status:
    Python exits 1 on an uncaught exception, so a crashed audit rendered as a
    successful finding — the same ambiguity, in the opposite direction.
    """
    assert _values(SERVICE, "SuccessExitStatus") == ["0 42"], (
        "sibyl-price-cache-seam-audit.service must declare `SuccessExitStatus=0 42`: "
        "exit 42 means SEAM FOUND (webhook already fired); 1 means the script "
        "broke and must NOT be blessed."
    )


def test_timer_exists_is_weekly_and_installable() -> None:
    assert TIMER.is_file(), f"{TIMER} missing — the service can never fire."
    assert "Install" in _sections(TIMER), (
        "the .timer needs an [Install] block or it cannot be `systemctl --user enable`d."
    )
    assert _values(TIMER, "WantedBy") == ["timers.target"]
    assert _values(TIMER, "Unit") == ["sibyl-price-cache-seam-audit.service"]
    assert _values(TIMER, "Persistent") == ["true"], (
        "Persistent=true so a window missed (host down) fires on resume — a seam "
        "silently skipped for a week is exactly the failure mode being fixed."
    )
    oncal = _values(TIMER, "OnCalendar")
    assert len(oncal) == 1, f"expected exactly one OnCalendar, got {oncal}"
    dow, _ = _weekday_seconds(oncal[0])
    assert dow == "Sun", (
        f"expected a weekly Sunday fire (aligned to the rstrat consumer), got {oncal[0]!r}"
    )


def test_timer_fires_before_the_rstrat_panel_run_it_gates() -> None:
    """The audit must precede its consumer, not trail it.

    ``sibyl-r-strategies.timer`` (Sun 03:00 UTC) runs the volume/microstructure
    sleeves that multiply price x volume — the exact sleeves the auditor's
    docstring declares itself a BLOCKING gate for. An audit that fires after
    them reports on a panel that has already consumed the fabricated return.
    """
    assert RSTRAT_TIMER.is_file(), f"{RSTRAT_TIMER} missing — cadence anchor gone"
    audit_dow, audit_s = _weekday_seconds(_values(TIMER, "OnCalendar")[0])
    rstrat_dow, rstrat_s = _weekday_seconds(_values(RSTRAT_TIMER, "OnCalendar")[0])
    assert audit_dow == rstrat_dow, (
        f"audit fires {audit_dow}, rstrat panel runs {rstrat_dow} — the audit is no "
        "longer coupled to the run it gates; re-derive the cadence."
    )
    assert audit_s < rstrat_s, (
        f"audit fires at {audit_s}s, rstrat panel at {rstrat_s}s — the verdict lands "
        "AFTER the panel that consumes the cache. Move the audit earlier."
    )


def test_justfile_target_exists_and_runs_the_watcher() -> None:
    text = (REPO_ROOT / "justfile").read_text()
    assert re.search(r"^audit-price-cache\b", text, re.MULTILINE), (
        "no `audit-price-cache` target in the justfile — an operator has no one-liner."
    )
    assert "scripts/price_cache_seam_watch.py" in text, (
        "the justfile target must invoke the watcher wrapper."
    )
