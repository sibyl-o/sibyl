"""Sleeve NAV history → daily fractional returns.jsonl (r_strategies CONTRACT shape).

History is OURS (unlike the OCaml snapshot the ocaml_paper_returns accumulator
wraps), so no reset detection is needed: one {"date","nav_cents"} line per date,
ascending, same-date re-append overwrites (intraday re-runs update today's
point). Output feeds strategy_tournament._load_returns verbatim.

A return is only emitted between two NAV points that are exactly ONE business
day apart (weekends skipped). A withheld day (an unmarkable sleeve, see
options_sleeve.mark_sleeve) would otherwise make the next return silently span
multiple days while being scored as a single daily observation — the
gap-spanning return is instead withheld too: a missing point, never a
mislabeled one.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _business_days_between(d1: str, d2: str) -> int:
    """Business days from d1 to d2 exclusive of d1, inclusive of d2 (weekends skipped)."""
    a, b = date.fromisoformat(d1), date.fromisoformat(d2)
    days = 0
    while a < b:
        a += timedelta(days=1)
        if a.weekday() < 5:
            days += 1
    return days


def _read_history_lines(history_path: Path) -> list[str]:
    """Non-blank lines of a history, or raise if it cannot be read at all.

    The refusal is the point. Silently treating an unreadable history as empty
    lets the writer start a FRESH single-row file, destroying the series while
    looking like a perfectly normal day.
    """
    try:
        text = history_path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise HistoryUnreadableError(
            f"{history_path} exists but is unreadable ({exc}). Refusing to treat it as "
            "empty: that would silently restart the series and look like a normal day."
        ) from exc
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


class NavAttestationError(RuntimeError):
    """A NAV row was offered without provenance. Refused."""


class HistoryUnreadableError(RuntimeError):
    """A NAV history exists but cannot be read. Never treated as empty.

    Panel finding, 7/7 legs, 2026-08-17: returning 0 for an unreadable file
    means chmod, truncation or one non-UTF8 byte reads as "nothing unattested"
    — a measurement-honesty counter reporting PERFECT HONESTY exactly when it
    cannot see. Treating unknown as clean is the same epistemic error that let
    the phantom rows pass M2. Absent and unreadable stay distinguishable: an
    arm with no history genuinely has no unattested rows.
    """


def unattested_row_count(history_path: Path) -> int:
    """How many rows in this history carry no ``attested_by``.

    History is NEVER rewritten — the pre-2026-08-17 rows stay exactly as
    written — but "how much of this series was ever attested?" has to have an
    answer. Nine arms hold 29 rows each that no producer produced; without this
    they are indistinguishable from 29 real observations of a flat producer.
    """
    if not history_path.exists():
        return 0
    n = 0
    for line in _read_history_lines(history_path):
        try:
            row = json.loads(line)
        except ValueError:
            # A line that cannot be parsed certainly carries no provenance.
            # Skipping it made it INVISIBLE to the honesty counter.
            n += 1
            continue
        if not str(row.get("attested_by") or "").strip():
            n += 1
    return n


def append_nav_point(
    history_path: Path, date_iso: str, nav_cents: int, *, attested_by: str
) -> None:
    """Upsert one (date, nav) into the ascending JSONL history.

    ``attested_by`` is REQUIRED and must be non-empty. It records what makes
    this row trustworthy — e.g. ``"smoke:filled:<order_id>"``.

    Why a required argument rather than an optional annotation: the 40 days of
    phantom evidence were not corrupt rows, they were WELL-FORMED rows that no
    producer had produced. `{"date": ..., "nav_cents": 1000000}` is
    indistinguishable from a real observation, and there was no provenance
    field to be absent. Making it a keyword with no default means a caller that
    has nothing to attest cannot write a row at all, and an empty string is
    refused as loudly as a missing argument — "attested by nothing" is the
    phantom case wearing the field.

    Refusal is fail-safe as well as fail-closed: an existing history is left
    untouched when today's row is rejected.
    """
    if not isinstance(attested_by, str) or not attested_by.strip():
        raise NavAttestationError(
            f"refusing to write a NAV row for {history_path.name} on {date_iso}: "
            "attested_by is empty. A row no producer can vouch for is a phantom, "
            "and phantom rows are worse than missing ones because they look like data."
        )
    history_path.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, dict[str, Any]] = {}
    if history_path.exists():
        for i, line in enumerate(_read_history_lines(history_path), 1):
            # Panel finding (kimi, unprompted) — the highest-blast-radius one in
            # the review. Only `json.loads` used to be wrapped, so a legacy row
            # with a missing `date` or a non-numeric `nav_cents` raised
            # KeyError/ValueError straight out of here, killing the DAILY WRITER
            # mid-loop: no NAV row for ANY arm that day, and a gap in every
            # return series. A row that cannot be understood is dropped with a
            # warning, exactly like one that cannot be parsed.
            try:
                r = json.loads(line)
                row_date = str(r["date"])
                row: dict[str, Any] = {"date": row_date, "nav_cents": int(r["nav_cents"])}
            except (ValueError, KeyError, TypeError):
                logger.warning(
                    "options sleeve: unusable history line %d in %s — skipped", i, history_path
                )
                continue
            # Legacy rows carry no provenance and are NOT retro-attested here:
            # re-writing them with today's attestation would launder exactly the
            # evidence this field exists to expose.
            prior = str(r.get("attested_by") or "").strip()
            if prior:
                row["attested_by"] = prior
            rows[row_date] = row
    rows[date_iso] = {
        "date": date_iso,
        "nav_cents": int(nav_cents),
        "attested_by": attested_by.strip(),
    }
    lines = [json.dumps(rows[d]) for d in sorted(rows)]
    tmp = history_path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(history_path)


def write_returns_jsonl(history_path: Path, out_path: Path) -> int:
    """Derive daily fractional returns from consecutive NAV points; return count."""
    navs: list[tuple[str, int]] = []
    if history_path.exists():
        for i, line in enumerate(history_path.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                logger.warning(
                    "options sleeve: corrupt history line %d in %s — skipped", i, history_path
                )
                continue
            navs.append((str(r["date"]), int(r["nav_cents"])))
    navs.sort()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for (prev_date, prev), (cur_date, cur) in zip(navs, navs[1:]):
        if prev <= 0:
            continue  # never divide by a non-positive NAV
        if _business_days_between(prev_date, cur_date) != 1:
            continue  # gap (a withheld day) — the spanning return is withheld too
        lines.append(json.dumps({"date": cur_date, "return": round((cur - prev) / prev, 8)}))
    tmp = out_path.with_suffix(".jsonl.tmp")
    tmp.write_text(("\n".join(lines) + "\n") if lines else "")
    tmp.replace(out_path)
    return len(lines)
