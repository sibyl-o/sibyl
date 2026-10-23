"""Extract the committed W43 weather fixture (``quotes.json``, ``verdicts.json``) from the
cycle's real TRAIN sandbox.

Source: the 2026-W43 weather packet's ``train.sqlite`` (packets_A, pr3_cycle1b), sha256
``b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815``. Run::

    uv run python tests/unit/research/fixtures/hunt_weather_w43/extract.py \
        .claude/handoff/2026-10-22/pr3_cycle1b/packets_A/2026-W43/weather/train.sqlite

The slice is EVERY ``wx_quotes`` row (and every ``wx_verdicts`` row) of the 13 events that
hold a locked G1-band book (``yes_bid = yes_ask``, ask 41-60c, 24 <= ttc_h < 48): so it
carries G1-like and G2-like trades, out-of-band quotes, and the one-sided quotes on which
``require_two_sided`` changes the count. ``rules_primary`` is dropped. The sandbox is opened
read-only; the sha is checked before anything is read.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

SOURCE_SHA256 = "b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815"
HERE = Path(__file__).resolve().parent
#: The venue's rules prose (2/3 of the verdict bytes): the view never reads it.
DROPPED = frozenset({"rules_primary"})
EVENTS_SQL = """
SELECT DISTINCT event_ticker FROM wx_quotes
WHERE yes_ask BETWEEN 41 AND 60 AND ttc_h >= 24 AND ttc_h < 48 AND yes_bid = yes_ask
ORDER BY event_ticker
"""


def main(src: str) -> int:
    path = Path(src)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != SOURCE_SHA256:
        print(f"refused: {path} sha256 {digest} is not {SOURCE_SHA256}", file=sys.stderr)
        return 2
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        events = [r[0] for r in con.execute(EVENTS_SQL)]
        marks = ", ".join("?" for _ in events)
        for table, order in (("wx_quotes", "prediction_id"), ("wx_verdicts", "ticker")):
            rows = con.execute(
                f"SELECT * FROM {table} WHERE event_ticker IN ({marks}) ORDER BY {order}",
                events,
            )
            out = HERE / f"{table.removeprefix('wx_')}.json"
            keep = [json.dumps({k: r[k] for k in r.keys() if k not in DROPPED}, sort_keys=True)
                    for r in rows]  # fmt: skip
            out.write_text("[\n" + ",\n".join(keep) + "\n]\n")  # one row per line
    finally:
        con.close()
    print(json.dumps({"events": len(events)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
