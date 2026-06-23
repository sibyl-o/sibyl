"""Persisted high-water-mark for the festina live equity sleeve (ADR-020 Item ②).

``sibyl festina execute --live`` is a one-shot CLI, so the drawdown-halt gate's
peak-equity reference has to survive across invocations. We persist a single
high-water-mark (integer cents) under ``SIBYL_DATA_DIR`` — the same data-dir
convention the file-backed kill switches use — and derive

    drawdown = (HWM - NAV) / HWM       in [0, 1]

on each run, feeding that fraction into ``FestinaRiskGate``'s drawdown layer
(it replaces a hardcoded ``current_drawdown_pct=0.0`` that made the layer dead).

NAV is the live broker's total account equity (``PublicClient.get_balance_cents``).
HWM is the running max of the NAV samples seen at each ``--live`` execute. That
undersamples intra-week peaks (execute runs ~weekly), so the measured drawdown is
a LOWER bound on the true peak-to-trough — it may under-report, never over-report,
i.e. the gate is less likely to false-trip than to miss a fast intra-week dip. It
is still strictly better than the dead ``0.0`` it replaces; a finer Public-equity
NAV feed can tighten it later. Money is integer cents end-to-end; only the
returned drawdown is a float fraction.

Fail-soft by design (mirrors ``DrawdownMonitor.should_halt`` and the
``strategy_kill_switch`` convention): a missing/corrupt HWM file is treated as a
cold start (drawdown 0.0), never raising — a torn state file must not wedge a
live run. The asymmetry is deliberate: NAV-now is fetched separately and a NAV
fetch failure already fails CLOSED at the CLI boundary (the order is refused),
whereas a missing *historical peak* simply means "no known drawdown yet".
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_HWM_FILENAME = "festina_live_hwm.json"


def _data_dir() -> Path:
    """Project ``data/`` dir — mirrors ``strategy_kill_switch._data_dir`` resolution."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env)
    cur = Path(__file__).resolve()
    for _ in range(8):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data"
        cur = cur.parent
    return Path.cwd() / "data"


def hwm_path() -> Path:
    """Absolute path to the persisted HWM state file."""
    return _data_dir() / _HWM_FILENAME


def load_hwm() -> int | None:
    """Return the persisted live-equity HWM in cents, or ``None`` if absent/unreadable.

    Fail-soft: a missing, unreadable, or corrupt state file returns ``None``
    (a cold start for :func:`update_live_drawdown`), logging a warning rather
    than raising. ``None`` is also returned for a non-positive stored value.
    """
    path = hwm_path()
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("festina live HWM unreadable at %s: %s", path, exc)
        return None
    try:
        hwm = int(json.loads(raw)["hwm_cents"])
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("festina live HWM corrupt at %s: %s", path, exc)
        return None
    return hwm if hwm > 0 else None


def _persist(hwm_cents: int, nav_cents: int) -> None:
    """Atomically write the HWM state (temp + rename — a reader never sees a torn file)."""
    path = hwm_path()
    payload = {
        "hwm_cents": int(hwm_cents),
        "nav_cents": int(nav_cents),
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(path)
    except OSError as exc:
        # Persistence is best-effort: a write failure must not block the gate.
        # The drawdown returned for THIS run is still correct from the in-hand
        # NAV + prior HWM; only the carry-forward is lost. Surface it loudly.
        logger.warning("festina live HWM write failed at %s: %s", path, exc)


def update_live_drawdown(nav_cents: int, *, persist: bool = True) -> tuple[float, int]:
    """Fold ``nav_cents`` into the HWM; return ``(drawdown_pct, hwm_cents)``.

    ``hwm_cents = max(prior_hwm, nav_cents)`` — a high-water-mark is monotonic
    non-decreasing. ``drawdown_pct = (hwm - nav) / hwm`` in [0, 1], 0.0 when NAV
    is at or above the prior peak (cold start → ``hwm = nav`` → 0.0).

    ``persist=False`` computes the drawdown read-only — it reads the stored HWM
    but writes nothing. Pass ``persist=not dry_run`` so a ``--dry-run`` preview
    is side-effect-free (a dry run must never advance the persisted peak).

    A non-positive ``nav_cents`` is treated as missing data: returns
    ``(0.0, prior_hwm)`` and leaves the HWM untouched, so a transient
    zero-equity read can neither reset the peak nor manufacture a 100% drawdown.
    """
    prior = load_hwm() or 0
    if nav_cents <= 0:
        logger.warning("festina live drawdown: non-positive NAV %s; skipping HWM update", nav_cents)
        return 0.0, prior
    hwm = max(prior, nav_cents)
    if persist:
        _persist(hwm, nav_cents)
    drawdown = (hwm - nav_cents) / hwm if hwm > 0 else 0.0
    return max(0.0, drawdown), hwm
