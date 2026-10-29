"""wx20_export_verdicts.sql on REAL Postgres: the union of venue_determination
(domain='weather') and the weather-20 research table, latest fetched_at < as_of per ticker.

A fake runner cannot run DISTINCT ON or psql's ``:"identifier"`` binding, so this pipes the
committed query to ``psql`` in the local dev container (``SIBYL_TEST_PG_CONTAINER``, default
``sibyl-mac-db-1``; database ``SIBYL_TEST_PG_DB``, default ``sibyl_gmk_test``) with the same
``-v`` bindings the builder uses. Both tables are TEMP tables shadowing the real names
(``LIKE public.venue_determination``) inside ONE transaction that is rolled back: nothing is
written to the database.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "hunt_build_packets_pg", REPO / "scripts" / "hunt" / "build_packets.py"
)
assert _spec is not None and _spec.loader is not None
bp = importlib.util.module_from_spec(_spec)
sys.modules["hunt_build_packets_pg"] = bp
_spec.loader.exec_module(bp)

CONTAINER = os.environ.get("SIBYL_TEST_PG_CONTAINER", "sibyl-mac-db-1")
DB = os.environ.get("SIBYL_TEST_PG_DB", "sibyl_gmk_test")
RESEARCH = "wx20_test_research_determination"
AS_OF = "2026-10-22T20:50:00Z"
TE = "2026-10-21"
RULES = "If the maximum temperature recorded at Chicago (CLIMDW) for Oct 10, 2026, is between 75-76"


def _run(rows: list[tuple[str, ...]], sql: str = bp.WX20_VERDICTS_SQL) -> dict[str, dict]:
    """rows: (table, requested_ticker, venue_result, fetched_at[, domain[, expiration_value]]);
    returns ticker -> exported row of the committed query ``sql``."""
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    inserts = "".join(
        f"INSERT INTO {r[0]} (determination_id, requested_ticker, venue_result, fetched_at, "
        f"domain, venue_expiration_value, venue_rules_primary, source_url, venue, attachment, created_at) VALUES ("
        f"gen_random_uuid(), '{r[1]}', '{r[2]}', '{r[3]}', '{r[4] if len(r) > 4 else 'weather'}',"
        f" '{r[5] if len(r) > 5 else '75'}', '{RULES}', 'test', 'kalshi', 'none', now());\n"
        for r in rows
    )
    body = bp.load_sql(sql)
    script = (
        "BEGIN;\n"
        "CREATE TEMP TABLE venue_determination (LIKE public.venue_determination);\n"
        f"CREATE TEMP TABLE {RESEARCH} (LIKE public.venue_determination);\n"
        f"{inserts}"
        f"SELECT row_to_json(z)::text FROM (\n{body}\n) z;\n"
        "ROLLBACK;\n"
    )
    argv = ["docker", "exec", "-i", CONTAINER, "psql", "-U", "sibyl", "-d", DB, "-X", "-q",
            "-A", "-t", "-v", "ON_ERROR_STOP=1", "-v", f"train_end={TE}", "-v", f"as_of={AS_OF}",
            "-v", f"wx20_verdict_table={RESEARCH}"]  # fmt: skip
    proc = subprocess.run(argv, input=script, capture_output=True, text=True, check=False)
    if proc.returncode != 0 and "No such container" in proc.stderr:
        pytest.skip(f"container {CONTAINER} not running")
    assert proc.returncode == 0, proc.stderr
    out = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return {r["ticker"]: r for r in out}


VD, RT = "venue_determination", RESEARCH
A, B, C, D = (f"KXHIGHCHI-26OCT10-B{x}" for x in ("75.5", "77.5", "79.5", "81.5"))


def test_the_latest_row_before_as_of_wins_from_either_table() -> None:
    got = _run([
        (VD, A, "yes", "2026-10-11T12:00:00Z"), (RT, A, "no", "2026-10-11T11:00:00Z"),  # VD newer
        (VD, B, "yes", "2026-10-11T11:00:00Z"), (RT, B, "no", "2026-10-11T12:00:00Z"),  # RT newer
        (VD, C, "yes", "2026-10-11T12:00:00Z"), (RT, C, "no", AS_OF),  # == as_of: excluded
        (RT, D, "no", AS_OF),  # its only row is at as_of: the ticker is absent
    ])  # fmt: skip
    assert got[A]["venue_result"] == "yes"
    assert got[B]["venue_result"] == "no"
    assert got[C]["venue_result"] == "yes"
    assert D not in got
    assert got[A]["geometry"] == "between" and got[A]["target_date"] == "2026-10-10"


def test_a_newer_non_weather_venue_determination_row_never_wins() -> None:
    got = _run([(VD, A, "yes", "2026-10-11T11:00:00Z"),
                (VD, A, "no", "2026-10-11T12:00:00Z", "crypto")])  # fmt: skip
    assert got[A]["venue_result"] == "yes"


LABEL = (
    "70° to 71°"  # KXHIGHLAX-26OCT22's venue expiration_value (finalized 2026-10-27, all 6 rungs)
)


@pytest.mark.parametrize("sql", [bp.WX20_VERDICTS_SQL, "wx_export_verdicts.sql"])
def test_a_bracket_label_exports_as_null_plus_the_label_and_a_number_as_a_number(sql: str) -> None:
    """Both verdict exports: the real label is NULL in venue_expiration_value and kept verbatim in
    venue_value_label; a number stays a number with no label; an empty value is neither."""
    got = _run([(VD, A, "yes", "2026-10-11T11:00:00Z", "weather", LABEL),
                (VD, B, "no", "2026-10-11T11:00:00Z", "weather", "74.00"),
                (VD, C, "no", "2026-10-11T11:00:00Z", "weather", "")], sql=sql)  # fmt: skip
    assert (got[A]["venue_expiration_value"], got[A]["venue_value_label"]) == (None, LABEL)
    assert (got[B]["venue_expiration_value"], got[B]["venue_value_label"]) == (74.00, None)
    assert (got[C]["venue_expiration_value"], got[C]["venue_value_label"]) == (None, None)
