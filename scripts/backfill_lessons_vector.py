"""Backfill historical lessons into the LanceDB vector index.

The LessonsStore.write hook indexes new lessons going forward. This
script bridges the gap: pulls every PG row, skips already-indexed ids,
embeds the rest via Ollama (nomic-embed-text), and writes to
data/lessons_vector.lance.

Idempotent: re-runs cleanly even if the PG table grows. Resilient:
keeps going past individual embedding failures (logs and skips).

Usage:
    uv run python scripts/backfill_lessons_vector.py
    uv run python scripts/backfill_lessons_vector.py --limit 50  # one batch
    uv run python scripts/backfill_lessons_vector.py --rebuild    # nuke + rebuild
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
logger = logging.getLogger("backfill")


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=0, help="cap rows per run (0 = all)")
    p.add_argument(
        "--rebuild",
        action="store_true",
        help="drop the lessons table and re-index from scratch (destroys index!)",
    )
    p.add_argument("--batch-log-every", type=int, default=20)
    return p.parse_args()


def main() -> int:
    args = _parse_args()

    sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
    from sibyl.db import get_db
    from sibyl.learning.lessons_vector import index_lesson, _open_table

    if args.rebuild:
        try:
            import lancedb

            from sibyl.learning.lessons_vector import DEFAULT_LANCE_DIR

            ldb = lancedb.connect(str(DEFAULT_LANCE_DIR))
            raw = ldb.list_tables()
            tables = list(getattr(raw, "tables", raw))
            if "lessons" in tables:
                ldb.drop_table("lessons")
                logger.warning("dropped existing lessons table (--rebuild)")
        except Exception as exc:  # noqa: BLE001
            logger.warning("rebuild drop failed: %s", exc)

    table = _open_table()
    if table is None:
        logger.error("lancedb table unavailable; aborting")
        return 1

    # Build the set of already-indexed ids (single SELECT — much faster
    # than per-row checks).
    indexed_ids: set[int] = set()
    try:
        df = table.to_pandas()
        if "id" in df.columns:
            indexed_ids = {int(x) for x in df.id.tolist()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not read existing ids: %s", exc)

    db = get_db()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, source, kind, domain, summary, detail FROM lessons ORDER BY id ASC")
        rows = cur.fetchall()

    logger.info(
        "PG=%d rows; already indexed=%d; backfilling=%d",
        len(rows),
        len(indexed_ids),
        len([r for r in rows if int(r[0]) not in indexed_ids]),
    )

    indexed = 0
    skipped = 0
    failed = 0
    for row in rows:
        lesson_id = int(row[0])
        if lesson_id in indexed_ids:
            skipped += 1
            continue
        if args.limit and indexed >= args.limit:
            break
        source = row[1]
        kind = row[2]
        domain = row[3]
        summary = row[4]
        detail = row[5] or {}
        # PG returns dict for jsonb columns; coerce defensively.
        if not isinstance(detail, dict):
            try:
                import json

                detail = json.loads(detail)
            except Exception:
                detail = {"_raw": str(detail)[:1024]}

        ok = index_lesson(
            lesson_id=lesson_id,
            source=source or "(unknown)",
            kind=kind,
            domain=domain,
            summary=summary or "",
            detail=detail,
        )
        if ok:
            indexed += 1
            if indexed % args.batch_log_every == 0:
                logger.info("progress: indexed %d / failed %d", indexed, failed)
        else:
            failed += 1

    logger.info(
        "done. indexed=%d skipped=%d failed=%d",
        indexed,
        skipped,
        failed,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
