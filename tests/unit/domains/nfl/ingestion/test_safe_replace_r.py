"""`_safe_replace.R` — the delete-then-insert season replace must be non-destructive.

Reordering `_ingest_all` alone is not enough. It leaves the ingest ONE
failed-pbp-after-successful-schedule away from an empty season, because the
DELETE has already happened by the time the fetch turns out to be empty.

The specific hole in the pre-fix scripts: every guard tested ``is.null(x)``.
``nflreadr``/``nflfastR`` do not only return NULL on a bad day — they also
return a well-formed **zero-row** frame (upstream file published but empty,
season not yet released, a filtered join that matched nothing). A zero-row frame
is not NULL, so it sailed past the guard, straight into
``DELETE FROM ... ; dbWriteTable(<0 rows>)`` — a committed, successful-looking
run that destroyed the season.

These tests drive the real R helper in a subprocess with the DBI verbs shimmed,
so no database is touched.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

HELPER = (
    Path(__file__).resolve().parents[5]
    / "src"
    / "sibyl"
    / "domains"
    / "nfl"
    / "ingestion"
    / "_safe_replace.R"
)

_RSCRIPT = shutil.which("Rscript")
_needs_r = pytest.mark.skipif(_RSCRIPT is None, reason="Rscript not installed")

# Records every DBI verb the helper reaches for. `dbGetQuery` answers the
# existing-row-count probe used by the shrink guard.
_HARNESS = """
source("{helper}")

calls <- character(0)
rec <- function(x) calls <<- c(calls, x)

dbBegin      <- function(con) rec("begin")
dbExecute    <- function(con, sql) {{ rec(paste0("delete:", sql)); 0L }}
dbWriteTable <- function(con, name, value, ...) {{
  rec(paste0("write:", name, ":", nrow(value)))
  invisible(TRUE)
}}
dbCommit     <- function(con) rec("commit")
dbRollback   <- function(con) rec("rollback")
dbGetQuery   <- function(con, sql) data.frame(count = {existing}L)

new_data <- {new_data}

res <- sibyl_safe_replace_season(
  con          = NULL,
  table        = "plays",
  delete_sql   = "DELETE FROM plays WHERE game_id IN (SELECT game_id FROM games WHERE season = 2026)",
  new_data     = new_data,
  count_sql    = "SELECT COUNT(*) FROM plays",
  label        = "plays season 2026"
)

cat("STATUS=", res$status, "\\n", sep = "")
cat("ROWS=", res$rows, "\\n", sep = "")
cat("CALLS=", paste(calls, collapse = "|"), "\\n", sep = "")
"""

_FULL_FRAME = "data.frame(game_id = rep('2026_01_AAA_BBB', 100L), play_id = 1:100)"
_EMPTY_FRAME = "data.frame(game_id = character(0), play_id = integer(0))"
_TINY_FRAME = "data.frame(game_id = rep('2026_01_AAA_BBB', 10L), play_id = 1:10)"


def _run_helper(tmp_path: Path, *, new_data: str, existing: int, env: dict | None = None) -> dict:
    script = tmp_path / "harness.R"
    script.write_text(
        _HARNESS.format(helper=HELPER.as_posix(), new_data=new_data, existing=existing)
    )
    proc = subprocess.run(
        [_RSCRIPT, "--vanilla", str(script)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path), **(env or {})},
    )
    assert proc.returncode == 0, f"harness failed:\nSTDOUT{proc.stdout}\nSTDERR\n{proc.stderr}"
    out = {}
    for line in proc.stdout.splitlines():
        if "=" in line and line.split("=", 1)[0] in {"STATUS", "ROWS", "CALLS"}:
            k, v = line.split("=", 1)
            out[k] = v
    out["_stdout"] = proc.stdout
    return out


@_needs_r
def test_empty_but_not_null_frame_does_not_delete_stored_rows(tmp_path: Path) -> None:
    """THE regression: a 0-row frame is not NULL, and must not trigger the DELETE."""
    res = _run_helper(tmp_path, new_data=_EMPTY_FRAME, existing=49_492)

    assert res["STATUS"] == "refused_empty"
    assert "delete:" not in res["CALLS"], (
        f"an empty fetch still issued a DELETE (calls: {res['CALLS']})"
    )
    assert "begin" not in res["CALLS"], "no transaction should even be opened for an empty fetch"


@_needs_r
def test_null_frame_does_not_delete_stored_rows(tmp_path: Path) -> None:
    res = _run_helper(tmp_path, new_data="NULL", existing=49_492)

    assert res["STATUS"] == "refused_empty"
    assert "delete:" not in res["CALLS"]


@_needs_r
def test_populated_frame_replaces_the_season_in_one_transaction(tmp_path: Path) -> None:
    """Idempotent delete-then-insert is PRESERVED — just made non-destructive."""
    res = _run_helper(tmp_path, new_data=_FULL_FRAME, existing=0)

    assert res["STATUS"] == "ok"
    assert res["ROWS"] == "100"
    calls = res["CALLS"].split("|")
    assert calls[0] == "begin", "the delete must be inside a transaction"
    assert any(c.startswith("delete:") for c in calls)
    assert "write:plays:100" in calls
    assert calls[-1] == "commit"
    # delete must precede the write, and both must precede the commit
    assert calls.index("begin") < next(i for i, c in enumerate(calls) if c.startswith("delete:"))
    assert next(i for i, c in enumerate(calls) if c.startswith("delete:")) < calls.index(
        "write:plays:100"
    )


@_needs_r
def test_implausible_shrink_is_refused(tmp_path: Path) -> None:
    """10 rows offered against 1000 stored is a broken fetch, not a real revision."""
    res = _run_helper(tmp_path, new_data=_TINY_FRAME, existing=1000)

    assert res["STATUS"] == "refused_shrink"
    assert "delete:" not in res["CALLS"]


@_needs_r
def test_modest_shrink_is_allowed(tmp_path: Path) -> None:
    """Real upstream revisions move counts by a few percent — those must pass."""
    res = _run_helper(tmp_path, new_data=_TINY_FRAME, existing=11)

    assert res["STATUS"] == "ok"


@_needs_r
def test_first_load_of_an_empty_table_is_allowed(tmp_path: Path) -> None:
    """The shrink guard must not deadlock a season that has nothing stored yet."""
    res = _run_helper(tmp_path, new_data=_FULL_FRAME, existing=0)

    assert res["STATUS"] == "ok"


@_needs_r
def test_shrink_guard_has_a_documented_operator_override(tmp_path: Path) -> None:
    res = _run_helper(
        tmp_path,
        new_data=_TINY_FRAME,
        existing=1000,
        env={"SIBYL_INGEST_ALLOW_SHRINK": "1"},
    )

    assert res["STATUS"] == "ok"
    assert "OVERRIDE" in res["_stdout"], "an overridden guard must say so loudly"


def test_helper_exists_and_is_sourced_by_both_destructive_scripts() -> None:
    """Structural check — runs even where Rscript is unavailable (e.g. a lean CI image)."""
    assert HELPER.exists(), f"{HELPER} is missing"
    helper_src = HELPER.read_text()
    assert "sibyl_safe_replace_season" in helper_src

    ingestion_dir = HELPER.parent
    for script_name in ("ingest_pbp.R", "ingest_current_season.R"):
        src = (ingestion_dir / script_name).read_text()
        assert "_safe_replace.R" in src, f"{script_name} does not source the safe-replace helper"
        assert "sibyl_safe_replace_season" in src, (
            f"{script_name} does not call sibyl_safe_replace_season"
        )
        # The mutating verbs must live ONLY inside the helper. A `DELETE FROM`
        # literal is fine here (it is the `delete_sql` argument); executing one
        # is not.
        for verb in ("dbExecute(", "dbWriteTable(", "dbBegin(", "dbCommit("):
            assert verb not in src, (
                f"{script_name} calls {verb} directly — the write path must go "
                "through sibyl_safe_replace_season, which is what guards it"
            )


def test_both_scripts_guard_on_row_count_not_just_null() -> None:
    """`is.null(x)` alone was the hole — a zero-row frame is not NULL.

    Matches a real zero-row guard on the fetched frame (``nrow(x) == 0``), not
    merely the characters ``== 0`` appearing anywhere in the file (the
    ``nchar(p) == 0`` password check would satisfy that).
    """
    zero_row_guard = re.compile(r"nrow\(\s*[A-Za-z_.][A-Za-z0-9_.]*\s*\)\s*==\s*0")
    ingestion_dir = HELPER.parent
    for script_name in ("ingest_pbp.R", "ingest_current_season.R"):
        src = (ingestion_dir / script_name).read_text()
        assert zero_row_guard.search(src), (
            f"{script_name} has no zero-row guard on the fetched frame "
            "(an is.null check alone lets an empty-but-not-null frame through)"
        )
