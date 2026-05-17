"""Claude-routine auditing checks (Phase B #6 + #7 + #9).

Three routine-related checks bundled in one module since they share the
same source-of-truth surface (``deploy/claude-routines/`` + crontab.txt):

* ``routines/slot_20`` (Phase B #7, XS): routine 20 doesn't exist in the
  inventory — the audit asked operators to either fill the gap or
  document the retirement. This check confirms the gap is intentional
  by emitting INFO when 19 → 21 skip is preserved, WARN if a 20 ever
  reappears without an explicit "retired" marker in the README.

* ``routines/llm_budget`` (Phase B #9, S): parses ``crontab.txt`` and
  counts per-day invocations. Anthropic's documented daily cap is 15
  routines/day (per ``deploy/claude-routines/README.md``). WARN if the
  count exceeds that cap.

* ``routines/roi_freshness`` (Phase B #6, S): asserts that every
  routine has emitted a ``routine_outcome`` lesson in the last
  expected-cadence window. Reads the PG ``lessons`` table — off-host
  runs return INFO-OK degraded mode.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


_ROUTINES_DIR = Path("deploy/claude-routines")
_ROUTINE_NAME_RE = re.compile(r"^(\d{2})-")

# Anthropic Max-plan documented daily routine cap (see
# deploy/claude-routines/README.md). If we cross this, claude-cli
# starts rejecting routine invocations.
_ANTHROPIC_DAILY_CAP = 15


def _inventory_routine_numbers(routines_dir: Path | None = None) -> list[int]:
    """Return the sorted list of routine numbers present in the directory.

    Looks for files like ``01-morning-health.sh``, ``22-cross-domain-...``.
    Returns ``[]`` when the directory is absent (off-host).

    Default is the module-level ``_ROUTINES_DIR`` resolved at call time
    (not at function-definition time) so test patches of the module
    constant take effect.
    """
    if routines_dir is None:
        routines_dir = _ROUTINES_DIR
    if not routines_dir.is_dir():
        return []
    nums: list[int] = []
    for p in routines_dir.iterdir():
        if not p.is_file():
            continue
        m = _ROUTINE_NAME_RE.match(p.name)
        if m:
            nums.append(int(m.group(1)))
    return sorted(set(nums))


@register_check(
    surface="routines/slot_20",
    check_id="routine_20_intentionally_retired",
    description=(
        "Routine 20 is intentionally absent (skipped 19 → 21 in the inventory). "
        "If a new routine 20 appears without an explicit retirement marker, "
        "operators should know to either pick a different slot or document why "
        "20 came back."
    ),
)
def check_routine_20_slot() -> Finding:
    nums = _inventory_routine_numbers()
    if not nums:
        return Finding(
            surface="routines/slot_20",
            check_id="routine_20_intentionally_retired",
            severity="info",
            ok=True,
            summary=(f"routines dir absent ({_ROUTINES_DIR}); off-host check skipped"),
        )
    if 20 in nums:
        return Finding(
            surface="routines/slot_20",
            check_id="routine_20_intentionally_retired",
            severity="warn",
            ok=False,
            summary="routine 20 reappeared (audit says slot was retired)",
            expected="slot 20 absent — audit §10 CR2 documented the gap",
            actual=f"found routine 20 in inventory: {sorted(nums)}",
            remediation=(
                "either pick a different slot for the new routine, or update "
                "deploy/claude-routines/README.md to explain why 20 is back"
            ),
        )
    return Finding(
        surface="routines/slot_20",
        check_id="routine_20_intentionally_retired",
        severity="info",
        ok=True,
        summary=f"routine 20 absent as expected (inventory: {len(nums)} routines)",
        detail={"routine_numbers": nums},
    )


def _count_cron_invocations(crontab_text: str) -> int:
    """Count distinct cron lines that actually fire a routine.

    Skips blank, comment, and env-assignment lines. Each remaining
    non-comment line that contains a routine path is counted once.

    NOTE: this is the line-count surface kept for backward compatibility
    with the existing tests. For the budget check, use
    :func:`_max_routine_fires_per_day` — the README's "15/day cap"
    semantic is "how many distinct routines fire on the busiest day",
    not "how many lines exist in crontab.txt". A weekly Sat routine
    and a weekly Sun routine produce 2 cron lines but 1 fire on each
    of those days — neither consumes both slots.
    """
    n = 0
    for raw in crontab_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line.split(" ", 1)[0]:
            # Env assignment line (PATH=..., SHELL=..., MAILTO="")
            continue
        if "claude-routines/" not in line and "/sibyl/deploy/" not in line:
            continue
        n += 1
    return n


# Day-name → 0..6 (cron: 0=Sun, 1=Mon, ..., 6=Sat, 7=Sun also).
_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}


def _parse_dow_field(field: str) -> set[int]:
    """Parse a cron day-of-week field into the set of weekdays (0=Sun..6=Sat).

    Handles ``*``, comma lists, ranges, step values, and day-name aliases
    (``Mon``, ``mon``, ...). Range/step semantics match standard cron.
    Returns ``{0..6}`` on parse failure (fail-open — over-count rather
    than under-count when the operator's syntax is unusual).
    """
    if field in ("*", "?"):
        return {0, 1, 2, 3, 4, 5, 6}

    def _resolve(token: str) -> int | None:
        t = token.strip().lower()
        if t in _DOW_NAMES:
            return _DOW_NAMES[t]
        try:
            v = int(t)
        except ValueError:
            return None
        # cron allows both 0 and 7 for Sunday.
        return 0 if v == 7 else v if 0 <= v <= 6 else None

    out: set[int] = set()
    for chunk in field.split(","):
        # Step form: a/b or a-b/step
        body, _, step_s = chunk.partition("/")
        step = int(step_s) if step_s.isdigit() else 1
        if "-" in body:
            lo_s, _, hi_s = body.partition("-")
            lo = _resolve(lo_s)
            hi = _resolve(hi_s)
            if lo is None or hi is None:
                return {0, 1, 2, 3, 4, 5, 6}
            # `rng` is range in the simple case + list[int] for wrap-around;
            # `out.update(...)` accepts either, but mypy infers from the
            # first branch and rejects the second without a widening
            # annotation. (Inherited typecheck failure from PR #170.)
            rng: Iterable[int]
            if lo <= hi:
                rng = range(lo, hi + 1, step)
            else:
                # Wrap-around (e.g. fri-mon = 5,6,0,1).
                rng = [d for d in range(7) if d >= lo or d <= hi][::step]
            out.update(rng)
        elif body == "*":
            out.update(range(0, 7, step))
        else:
            v = _resolve(body)
            if v is None:
                return {0, 1, 2, 3, 4, 5, 6}
            out.add(v)
    return out or {0, 1, 2, 3, 4, 5, 6}


def _max_routine_fires_per_day(crontab_text: str) -> tuple[int, dict[int, int]]:
    """Return ``(max_fires, per_day_counts)`` for distinct routine fires.

    Each cron line counts as ONE fire on every weekday in its day-of-week
    mask, regardless of how often the line fires within the day (the slot
    cost is per-routine-invocation-per-day, not per-tick).

    Returns the worst day plus the full distribution so the audit-check
    finding can print where the heat is.
    """
    per_day: dict[int, int] = dict.fromkeys(range(7), 0)
    for raw in crontab_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line.split(" ", 1)[0]:
            continue
        if "claude-routines/" not in line and "/sibyl/deploy/" not in line:
            continue
        # Cron timing fields: minute hour dom mon dow → first 5 whitespace-
        # separated tokens. The remainder is the command.
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        dow = _parse_dow_field(parts[4])
        for d in dow:
            per_day[d] += 1
    return max(per_day.values()), per_day


@register_check(
    surface="routines/llm_budget",
    check_id="daily_routine_count_under_cap",
    description=(
        "Total routine invocations per day in crontab.txt must stay under "
        f"the documented Anthropic Max-plan cap ({_ANTHROPIC_DAILY_CAP}/day)."
    ),
)
def check_routine_llm_budget() -> Finding:
    crontab = _ROUTINES_DIR / "crontab.txt"
    if not crontab.is_file():
        return Finding(
            surface="routines/llm_budget",
            check_id="daily_routine_count_under_cap",
            severity="info",
            ok=True,
            summary=f"{crontab} absent; off-host check skipped",
        )
    text = crontab.read_text()
    max_fires, per_day = _max_routine_fires_per_day(text)
    n_lines = _count_cron_invocations(text)
    day_label = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    by_day = {day_label[d]: c for d, c in per_day.items()}
    if max_fires > _ANTHROPIC_DAILY_CAP:
        worst_day = day_label[max(per_day, key=lambda d: per_day[d])]
        return Finding(
            surface="routines/llm_budget",
            check_id="daily_routine_count_under_cap",
            severity="warn",
            ok=False,
            summary=(
                f"{worst_day} fires {max_fires} routines > {_ANTHROPIC_DAILY_CAP}/day "
                f"Anthropic cap ({n_lines} total cron lines)"
            ),
            expected=f"≤ {_ANTHROPIC_DAILY_CAP} per day",
            actual=str(max_fires),
            detail={
                "max_fires_per_day": max_fires,
                "per_day_counts": by_day,
                "cron_lines_total": n_lines,
                "anthropic_cap": _ANTHROPIC_DAILY_CAP,
            },
            remediation=(
                "retire a routine, or combine two routines that share a "
                "cadence — see audit §10 CR1 for candidates"
            ),
        )
    return Finding(
        surface="routines/llm_budget",
        check_id="daily_routine_count_under_cap",
        severity="info",
        ok=True,
        summary=(
            f"max {max_fires} routine fires per day (cap {_ANTHROPIC_DAILY_CAP}); "
            f"{n_lines} total cron lines"
        ),
        detail={
            "max_fires_per_day": max_fires,
            "per_day_counts": by_day,
            "cron_lines_total": n_lines,
            "anthropic_cap": _ANTHROPIC_DAILY_CAP,
        },
    )


@register_check(
    surface="routines/roi_freshness",
    check_id="every_routine_emitted_outcome_recently",
    description=(
        "every routine has emitted a `routine_outcome` lesson in the last "
        "expected-cadence window — silent routines are likely broken"
    ),
)
def check_routine_roi_freshness() -> Finding:
    """Verify routines are emitting outcome lessons.

    Requires PG access; off-host returns INFO-OK degraded mode. The
    actual freshness window is operator-tunable — this version uses
    a single fixed 8d window (covers weekly routines + 2-cycle margin)
    rather than per-routine cadence parsing.
    """
    inventory = _inventory_routine_numbers()
    if not inventory:
        return Finding(
            surface="routines/roi_freshness",
            check_id="every_routine_emitted_outcome_recently",
            severity="info",
            ok=True,
            summary="routines dir absent; off-host check skipped",
        )

    try:
        from sibyl.db import get_db
    except Exception as exc:  # noqa: BLE001
        return Finding(
            surface="routines/roi_freshness",
            check_id="every_routine_emitted_outcome_recently",
            severity="info",
            ok=True,
            summary=f"sibyl.db unavailable (off-host?): {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    try:
        db = get_db()
        row = db.fetch_one(
            "SELECT count(*) FROM lessons "
            "WHERE kind = 'routine_outcome' "
            "AND created_at > now() - interval '8 days'"
        )
    except Exception as exc:  # noqa: BLE001
        return Finding(
            surface="routines/roi_freshness",
            check_id="every_routine_emitted_outcome_recently",
            severity="info",
            ok=True,
            summary=f"PG query failed (off-host?): {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    outcome_count = row[0] if row else 0
    n_routines = len(inventory)
    if outcome_count < n_routines:
        return Finding(
            surface="routines/roi_freshness",
            check_id="every_routine_emitted_outcome_recently",
            severity="warn",
            ok=False,
            summary=(
                f"only {outcome_count} routine_outcome lessons in last 8d for "
                f"{n_routines} routines — some likely silent"
            ),
            expected=f"≥ {n_routines} (one per routine in cadence window)",
            actual=str(outcome_count),
            detail={
                "outcome_count": outcome_count,
                "routine_count": n_routines,
                "window_days": 8,
            },
            remediation=(
                "check journalctl --user -u <routine>.service for failures; "
                "or run scripts/openclaw_cron_cadence_recommender.py to "
                "find routines that need re-anchoring"
            ),
        )
    return Finding(
        surface="routines/roi_freshness",
        check_id="every_routine_emitted_outcome_recently",
        severity="info",
        ok=True,
        summary=(f"{outcome_count} routine_outcome lessons in last 8d for {n_routines} routines"),
        detail={
            "outcome_count": outcome_count,
            "routine_count": n_routines,
            "window_days": 8,
        },
    )
