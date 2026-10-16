"""Daily P&L summary push for the sibyl-ios app.

Timer-driven oneshot (``sibyl-pnl-digest.timer``): reads every paper-trading
book via the dashboard's own ``read_paper_states`` and sends one aggregate
alert — total NAV, total P&L, and a per-book line. Reuses the APNs fan-out /
dead-token pruning in :class:`ApnsNotifier`.

Run: python -m sibyl.push.pnl_digest
"""

from __future__ import annotations

import os
from pathlib import Path

from sibyl.push.apns_notifier import ApnsNotifier


def _fmt_cents(cents: int) -> str:
    sign = "+" if cents >= 0 else "-"
    return f"{sign}${abs(cents) / 100:,.2f}"


def _project_root() -> Path:
    env = os.environ.get("SIBYL_PROJECT_ROOT")
    return Path(env) if env else Path.cwd()


def build_message(states: list[dict]) -> tuple[str, str] | None:
    """Return (title, body) for the digest, or None if there's nothing to report."""
    books = [s for s in states if isinstance(s.get("equity_cents"), int)]
    # A book whose state could not be read is named, never silently left out of the
    # NAV it is short of (R1 fold-4 F2).
    unreadable = [
        str(s.get("label") or s.get("book") or "book") for s in states if s.get("state_unreadable")
    ]
    if not books and not unreadable:
        return None
    if not books:
        # Every book unreadable: there is no figure, so none is printed. A sum over
        # nothing would read as a real "+$0.00" (R1 fold-5).
        title = f"📊 Sibyl P&L: unknown ({len(unreadable)} unreadable)"
        lines = [f"NAV unknown: every book unreadable ({len(unreadable)})"]
        lines.append("unreadable: " + ", ".join(unreadable))
        return title, "\n".join(lines)
    total_nav = sum(int(s.get("equity_cents", 0)) for s in books)
    total_pnl = sum(int(s.get("total_pnl_cents", 0)) for s in books)
    title = f"📊 Sibyl P&L: {_fmt_cents(total_pnl)}"
    lines = [f"NAV ${total_nav / 100:,.2f} across {len(books)} books"]
    if unreadable:
        # The title is all a lock-screen push shows: a total short of a book says so.
        title += " (partial)"
        lines[0] += f" (partial: {len(unreadable)} unreadable)"
        lines.append("unreadable: " + ", ".join(unreadable))
    for s in sorted(books, key=lambda b: int(b.get("total_pnl_cents", 0))):
        label = s.get("label") or s.get("domain") or "book"
        lines.append(f"{label}: {_fmt_cents(int(s.get('total_pnl_cents', 0)))}")
    return title, "\n".join(lines)


def main() -> int:
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    states = DashboardDataReader(_project_root()).read_paper_states()
    msg = build_message(states)
    if msg is None:
        print("pnl_digest: no paper states; nothing to push")
        return 0
    title, body = msg
    n = ApnsNotifier().push(title, body, extra={"kind": "pnl_digest"})
    print(f"pnl_digest: pushed to {n} device(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
