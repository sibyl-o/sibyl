"""Filter dashboard /api/portal/lessons response → fresh anomaly summaries.

Helper for sibyl_anomaly_triage.sh. Reads ENV inputs:
    SIBYL_TRIAGE_RESP        — raw JSON body from /api/portal/lessons
    SIBYL_TRIAGE_WINDOW_MIN  — staleness window (minutes)
    SIBYL_TRIAGE_LAST_IDS    — newline-joined IDs already alerted on (dedup)

Stdout is one of:
    "OK"                     — no fresh anomalies; bash treats as no-op
    multi-line summary + "__IDS__:1,2,3" trailer when fresh ones exist

Pulled out of the bash script because Python 3.13 made f-string quoting
strict enough that escaped-double-quote inline interpolation broke
silently under `python3 -c '...'`. A real .py file is easier to lint.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta


def main() -> int:
    raw = os.environ.get("SIBYL_TRIAGE_RESP", "")
    if not raw:
        # Fall back to stdin for ad-hoc runs.
        raw = sys.stdin.read()
    if not raw.strip():
        print("OK")
        return 0

    try:
        d = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"ERROR: bad JSON from /api/portal/lessons: {exc}", file=sys.stderr)
        print("OK")  # bash treats OK as no-op
        return 0

    window = int(os.environ.get("SIBYL_TRIAGE_WINDOW_MIN", "15"))
    last_ids = os.environ.get("SIBYL_TRIAGE_LAST_IDS", "")
    already_alerted = {line.strip() for line in last_ids.splitlines() if line.strip()}
    cutoff = datetime.now(UTC) - timedelta(minutes=window)

    fresh: list[dict] = []
    for lesson in d.get("lessons", []):
        lid = str(lesson.get("id"))
        if lid in already_alerted:
            continue
        ts = lesson.get("created_at")
        if not ts:
            continue
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if when < cutoff:
            continue
        fresh.append(
            {
                "id": lid,
                "source": lesson.get("source") or "?",
                "summary": (lesson.get("summary") or "")[:160],
                "domain": lesson.get("domain") or "?",
                "confidence": lesson.get("confidence"),
            }
        )

    if not fresh:
        print("OK")
        return 0

    out: list[str] = []
    for a in fresh:
        c = a["confidence"]
        conf_s = f" (conf={c:.2f})" if c is not None else ""
        out.append(f"  • [{a['id']}] {a['source']} / {a['domain']}{conf_s}: {a['summary']}")
    out.append("")
    out.append("Suggested next steps:")
    out.append("  /investigate <id> -- pull the anomaly detail JSON via sibyl_recent_lessons")
    out.append("  /halt <strategy>  -- circuit-break if anomaly indicates active loss")
    out.append("  /skip <id>        -- acknowledge as benign, no further action")
    print("\n".join(out))
    print("__IDS__:" + ",".join(a["id"] for a in fresh))
    return 0


if __name__ == "__main__":
    sys.exit(main())
