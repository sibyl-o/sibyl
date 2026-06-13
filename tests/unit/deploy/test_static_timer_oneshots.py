"""OPS_TICKET #1739 (and the #1734/#1737/#1738 cluster): a ``static``
timer-driven oneshot ``.service`` is idle by design between its ``.timer``
fires — NOT a failure.

``sibyl-festina-run.service`` (the weekly Festina production run, ADR-002)
and ``sibyl-festina-backfill.service`` have no ``[Install]`` block — their
sibling ``.timer`` carries it — so they sit ``UnitFileState=static`` /
``inactive (dead)`` between fires. The service-failure digest's
``is_failure`` skips ``static`` + ``inactive`` (PR #908), so on current
``main`` these are never ticketed; the recurring OPS_TICKETs (#1734-#1739)
came from gmk running pre-#908 digest code (see
``deploy/SYSTEM_UNITS_TRIAGE.md`` -> "A ``static`` ``.service`` is idle by
design").

This guards the *premise* of that suppression for the real production
units. ``is_failure`` keys purely on ``UnitFileState=static``; that property
is a *consequence* of the unit having no ``[Install]`` block. If a future
edit gives one of these services its own ``[Install]`` (making it
``enabled``/``disabled`` — no longer skipped) or drops the sibling
``.timer`` (making it un-runnable, ``inactive`` *forever*), the suppression
silently changes meaning: a genuinely-stuck run could be masked, or the
false-positive re-opened. Both are plausible "fix the static unit" edits, so
lock the invariant here. Parse-only; never starts a unit.

Digest *behaviour* for the ``static`` + ``inactive`` shape is owned by
``tests/unit/research/test_service_failure_digest.py`` (PR #908/#912) — this
file deliberately does not duplicate it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd"

# The festina-family ``.service`` units deliberately left ``static`` (no
# ``[Install]``) so they run ONLY when their sibling ``.timer`` fires. Both
# festina units that have hit the digest cluster live here (#1738 backfill,
# #1739 run). The non-festina static timer-oneshots (equities-rebalance,
# ingest-*, pretrain-*, train) share the shape but are covered narratively in
# the triage doc; keep this list in sync with that doc's named examples.
#
# Do NOT add ``sibyl-ingest-bulk`` here: despite the ``sibyl-ingest-*`` prefix it
# is timer-LESS (operator/manual-triggered, OPS_TICKET #1740), so it has no
# sibling ``.timer`` and would fail ``test_sibling_timer_carries_install``. Its
# digest-hint behaviour is guarded by ``test_ticket_1740_shape_static_manual_oneshot``
# in ``tests/unit/research/test_service_failure_digest.py`` instead.
STATIC_TIMER_ONESHOTS = ["sibyl-festina-run", "sibyl-festina-backfill"]


def _section_names(path: Path) -> set[str]:
    """systemd section headers (``[Service]`` etc.) in a unit file.

    Line-scan rather than configparser: the festina ``.service`` files carry
    backslash-continued multi-line ``ExecStart`` commands that trip strict INI
    parsing, and we only need the section/key *presence*, not full values.
    """
    out: set[str] = set()
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]") and " " not in line:
            out.add(line[1:-1])
    return out


def _has_kv(path: Path, key: str, value: str) -> bool:
    target = f"{key}={value}"
    return any(raw.strip() == target for raw in path.read_text().splitlines())


@pytest.mark.parametrize("base", STATIC_TIMER_ONESHOTS)
def test_service_is_static_oneshot(base: str) -> None:
    svc = UNIT_DIR / f"{base}.service"
    assert svc.is_file(), f"{svc} missing"
    sections = _section_names(svc)
    # No [Install] -> UnitFileState=static -> the digest's is_failure skips it
    # (PR #908). Adding an [Install] block would make it enabled/disabled and
    # re-expose the OPS #1734/#1737/#1738/#1739 false-positive class.
    assert "Install" not in sections, (
        f"{base}.service grew an [Install] block — it is no longer `static`, so the "
        f"service-failure digest's static-skip (PR #908) no longer suppresses it. "
        f"Revert, or update deploy/SYSTEM_UNITS_TRIAGE.md + the digest expectations."
    )
    assert _has_kv(svc, "Type", "oneshot"), (
        f"{base}.service is not Type=oneshot — it is documented as a timer-driven "
        f"oneshot in deploy/SYSTEM_UNITS_TRIAGE.md."
    )


@pytest.mark.parametrize("base", STATIC_TIMER_ONESHOTS)
def test_sibling_timer_carries_install(base: str) -> None:
    timer = UNIT_DIR / f"{base}.timer"
    assert timer.is_file(), (
        f"{timer} missing — a `static` oneshot with no sibling timer can never run "
        f"on a schedule; it would sit inactive forever (un-runnable, not merely idle)."
    )
    sections = _section_names(timer)
    assert "Install" in sections, (
        f"{base}.timer has no [Install] block — it cannot be `systemctl enable`d, so "
        f"nothing fires the static `.service`."
    )
    assert _has_kv(timer, "WantedBy", "timers.target"), (
        f"{base}.timer must `WantedBy=timers.target` to be enabled into the timer set."
    )
