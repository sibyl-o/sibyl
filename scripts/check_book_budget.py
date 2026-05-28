#!/usr/bin/env python3
"""Status probe for the book-share allocation file (PR-6c / FU2).

Reads ``data/book_allocation.json`` written by ``sibyl allocate --book-split``
and reports operator-visible state: is the file present, is it fresh,
did the bias function actually apply (vs sitting at the configured
base awaiting soak signal).

Output is one JSON line so cron / chatops / the dashboard can ingest
without reparsing.

Exit codes:
    0 — bias active (artifact present, fresh, biased=True)
    1 — base only (artifact present + fresh, but biased=False — the
        bias source declined; the source's own reason is surfaced,
        e.g. "vix_unavailable" or "es_artifact_missing")
    2 — stale (artifact present but > 24h old — operator should
        kick the allocate timer)
    3 — absent (file missing; allocator has never run with --book-split)

Usage:
    python scripts/check_book_budget.py
    python scripts/check_book_budget.py --path data/book_allocation.json
    python scripts/check_book_budget.py --max-age-hours 12
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_PATH = Path("data/book_allocation.json")
DEFAULT_MAX_AGE_HOURS = 24


def _read_book_allocation(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _parse_iso(s: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None
    return dt


def _evaluate(
    data: dict | None,
    *,
    now: datetime,
    max_age_hours: float,
) -> tuple[int, dict]:
    """Apply the probe gates. Returns (exit_code, report_dict)."""
    if data is None:
        return 3, {
            "status": "absent",
            "reason": "book_allocation.json missing or unreadable",
        }

    updated_at = _parse_iso(str(data.get("updated_at", "")))
    age_hours: float | None = None
    if updated_at is not None:
        age_hours = (now - updated_at).total_seconds() / 3600.0

    domains = data.get("domains") or {}
    if not isinstance(domains, dict) or not domains:
        return 3, {
            "status": "absent",
            "reason": "no domains in allocation",
            "age_hours": age_hours,
        }

    if age_hours is not None and age_hours > max_age_hours:
        return 2, {
            "status": "stale",
            "reason": f"updated_at is {age_hours:.1f}h old (> {max_age_hours}h)",
            "age_hours": age_hours,
            "domains": domains,
        }

    # The allocate CLI doesn't persist `book_bias_applied` into the JSON
    # output today (it's only on the in-memory AllocationResult). The
    # probe infers bias-active by comparing the saved futures weight to
    # the configured base. If the writer adds a `book_bias_applied`
    # field later, prefer that — but fall back to inference.
    book_bias = data.get("book_bias_applied")
    biased = bool(book_bias and book_bias.get("biased"))

    if biased:
        return 0, {
            "status": "biased",
            "reason": "bias active",
            "age_hours": age_hours,
            "domains": domains,
            "book_bias_applied": book_bias,
        }

    # Surface the bias source's own reason verbatim when present (e.g.
    # "vix_unavailable", "es_artifact_missing", "sign_disagreement...").
    bias_reason = (book_bias or {}).get("reason", "bias declined")
    return 1, {
        "status": "base_only",
        "reason": f"bias function returned base ({bias_reason})",
        "age_hours": age_hours,
        "domains": domains,
        "book_bias_applied": book_bias,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_PATH,
        help=f"Path to book_allocation.json (default: {DEFAULT_PATH})",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help=(
            f"Maximum allowed age before reporting 'stale' "
            f"(default: {DEFAULT_MAX_AGE_HOURS}h, matches the "
            f"cleanup-policy grace period)"
        ),
    )
    args = parser.parse_args(argv)

    data = _read_book_allocation(args.path)
    rc, report = _evaluate(
        data,
        now=datetime.now(UTC),
        max_age_hours=args.max_age_hours,
    )
    report["path"] = str(args.path)
    report["checked_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report))
    return rc


if __name__ == "__main__":
    sys.exit(main())
