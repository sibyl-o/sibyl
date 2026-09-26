"""The scorecard's ``R2/weather`` verdict, measured for the paired gate's G6 (RSI PR-3b).

ONE instrument. The weekly weather round runs the committed ``docs/adr/026-r2-weather.sql``
(HEAD's blob, byte for byte) through the SAME psql command the scorecard runs
(``scripts/r2_weather_psql.cmd``, read by ``scripts/verify_release_criteria.sh`` too), and
classifies its CSV with a port of the scorecard's ``r2_parse_csv`` + ``r2_classify``. A
parity test drives both on the same outputs and requires the same status on each.

The SQL uses psql meta-commands (``\\gset``, ``:'look'``), so a psycopg2 port would be a
second implementation of the measurement; running psql is what keeps it one.

Only ``R2/weather``'s status is ported; ``R2d`` gates scalar metrics, not R2 (ADR-026),
and is not an input to the gate. Any failure to run, a non-zero exit, or output that does
not parse is UNMEASURED (``status`` None): the gate then refuses ``R2_UNMEASURED``.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The committed measurement and the ONE command both callers run it through.
R2_SQL = "docs/adr/026-r2-weather.sql"
R2_PSQL_FILE = "scripts/r2_weather_psql.cmd"
#: The scorecard's floor (``R2_MIN_EVENTS`` / ``R2_MIN_DATES``).
R2_MIN_EVENTS = 60
R2_MIN_DATES = 7
#: ``off`` skips the measurement: UNMEASURED, so the gate refuses. It can only make the
#: gate refuse, never pass. tests/conftest.py sets it for every test process and the
#: processes they spawn, because CI runs on gmk, where the psql command's container IS
#: production.
DISABLE_ENV = "SIBYL_R2_MEASUREMENT"
#: Recorded with every measurement (D6), so a later reader can tell classifier versions
#: apart (#2349 will change what the verdict counts).
CLASSIFIER_VERSION = "r2-weather-classifier-v1"

_SECTIONS = (
    ("fully_settled_events", "floor"),
    ("inherited_rows", "R2a"),
    ("our_yes", "R2b"),
    ("derived_rows", "R2c"),
    ("events_with_venue_scalar", "R2d"),
)
_NUMERIC_KEYS = (
    "hdr_floor", "hdr_R2a", "hdr_R2b", "hdr_R2c", "hdr_R2d",
    "rows_floor", "rows_R2a", "rows_R2c", "rows_R2d",
    "floor_fully_settled_events", "floor_settle_dates",
    "R2a_inherited_rows", "R2a_unverifiable", "R2a_contradicted", "R2a_unreadable",
    "R2a_null_outcome", "R2a_copy_mismatch",
    "R2b_events", "R2b_fail_events", "R2b_over_events", "R2b_no_yes_events",
    "R2c_derived_rows", "R2c_no_usable_capture", "R2c_contradicted", "R2c_unreadable",
    "R2c_null_outcome", "R2c_mismatched",
    "R2d_events_with_venue_scalar", "R2d_equal_at_whole_units", "R2d_no_realized_value",
    "R2d_ambiguous",
)  # fmt: skip
_ONE_KEYS = (
    "hdr_floor", "hdr_R2a", "hdr_R2b", "hdr_R2c", "hdr_R2d",
    "rows_floor", "rows_R2a", "rows_R2c", "rows_R2d",
)  # fmt: skip
_DIGITS = re.compile(r"[0-9]+")
_KEY = re.compile(r"[A-Za-z0-9_]+")


def parse_r2_csv(text: str) -> dict[str, str]:
    """The scorecard's ``r2_parse_csv`` (an awk program), line for line.

    A result set is identified by its column names and read by NAME. A data row must
    carry its section's label in column ``c``. R2b is folded into event totals. Keys
    whose name the scorecard's ``read`` loop would skip are skipped here too, and a
    later value of a key replaces an earlier one, as ``printf -v`` does.
    """
    out: dict[str, str] = {}
    hdr: dict[str, int] = {}
    rows: dict[str, int] = {}
    sec = ""
    idx: dict[str, int] = {}
    names: dict[int, str] = {}
    ncol = 0
    ev = bad = over = none = r2b_bad = 0

    def emit(k: str, v: str) -> None:
        if _KEY.fullmatch(k):
            out[k] = v

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # awk reads no record after a final newline
    i = 0
    while i < len(lines):
        line = lines[i].removesuffix("\r")
        i += 1
        f = line.split(",")
        if line == "look_utc,window_start_utc":
            if i < len(lines):  # getline: the raw next record
                emit("look", lines[i].split(",")[0])
                i += 1
            continue
        if f[0] == "c":
            sec = ""
            idx = {}
            for n, col in enumerate(f, start=1):
                idx[col] = n
                names[n] = col
            ncol = len(f)
            for col, name in _SECTIONS:
                if col in idx:
                    sec = name
                    break
            if sec:
                hdr[sec] = hdr.get(sec, 0) + 1
                if sec == "R2b" and not {"our_yes", "venue_yes", "events"} <= idx.keys():
                    r2b_bad = 1
            continue
        if sec and f[0] == sec:
            rows[sec] = rows.get(sec, 0) + 1

            def field(n: int) -> str:
                return f[n - 1] if 1 <= n <= len(f) else ""

            if sec == "R2b":
                our_s = field(idx.get("our_yes", 0))
                ven_s = field(idx.get("venue_yes", 0))
                n_s = field(idx.get("events", 0))
                if not all(_DIGITS.fullmatch(x) for x in (our_s, ven_s, n_s)):
                    r2b_bad = 1
                    continue
                our, ven, n = int(our_s), int(ven_s), int(n_s)
                ev += n
                if our > 1:
                    over += n
                if ven >= 1 and our == 0:
                    none += n
                if our > 1 or (ven >= 1 and our != 1):
                    bad += n
            else:
                for n in range(2, ncol + 1):
                    emit(f"{sec}_{names.get(n, '')}", field(n))
    for s, c in hdr.items():
        emit(f"hdr_{s}", str(c))
    for s, c in rows.items():
        emit(f"rows_{s}", str(c))
    emit("R2b_events", str(ev))
    emit("R2b_fail_events", str(bad))
    emit("R2b_over_events", str(over))
    emit("R2b_no_yes_events", str(none))
    emit("R2b_bad", str(r2b_bad))
    return out


def classify_r2(v: Mapping[str, str]) -> tuple[str, str, bool]:
    """``(status, detail, parsed)``: the scorecard's ``R2/weather`` status, PASS or FAIL,
    and whether the output parsed at all (an unparseable one is FAIL there, and
    UNMEASURED to the gate)."""
    missing = [k for k in _NUMERIC_KEYS if not _DIGITS.fullmatch(v.get(k, ""))]
    missing += [f"{k}(≠1)" for k in _ONE_KEYS if v.get(k, "") != "1"]
    if v.get("R2b_bad", "") != "0":
        missing.append("R2b-columns")
    if missing:
        return "FAIL", "R2 output unparseable — missing/ambiguous: " + " ".join(missing), False

    def n(k: str) -> int:
        return int(v[k])

    fails: list[str] = []
    notes: list[str] = []
    part = [
        f"{n('R2a_' + k)} {k}"
        for k in ("unverifiable", "contradicted", "unreadable", "null_outcome", "copy_mismatch")
        if n("R2a_" + k) > 0
    ]
    if part:
        fails.append(f"R2a FAIL: {', '.join(part)} of {n('R2a_inherited_rows')} inherited rows")
    else:
        notes.append(f"R2a pass ({n('R2a_inherited_rows')} inherited rows)")
    if n("R2b_events") != n("floor_fully_settled_events"):
        fails.append(
            f"R2b and floor populations disagree (R2b judged {n('R2b_events')}, the floor "
            f"counted {n('floor_fully_settled_events')})"
        )
    elif n("R2b_fail_events") > 0:
        fails.append(
            f"R2b FAIL: {n('R2b_fail_events')}/{n('R2b_events')} fully settled events break "
            f"the partition ({n('R2b_over_events')} with >1 YES, {n('R2b_no_yes_events')} with "
            "no YES where the venue shows one)"
        )
    else:
        notes.append(f"R2b pass ({n('R2b_events')} events)")
    if n("R2c_derived_rows") == 0:
        notes.append("R2c not applicable (0 derived rows)")
    else:
        part = [
            f"{n('R2c_' + k)} {k}"
            for k in (
                "mismatched",
                "no_usable_capture",
                "contradicted",
                "unreadable",
                "null_outcome",
            )
            if n("R2c_" + k) > 0
        ]
        if part:
            fails.append(f"R2c FAIL: {', '.join(part)} of {n('R2c_derived_rows')} derived rows")
        else:
            notes.append(f"R2c pass ({n('R2c_derived_rows')} derived rows)")
    ev, dates = n("floor_fully_settled_events"), n("floor_settle_dates")
    if ev >= R2_MIN_EVENTS and dates >= R2_MIN_DATES:
        notes.append(f"floor {ev} fully settled events on {dates} settle dates")
        status = "PASS"
    else:
        fails.append(
            f"INSUFFICIENT: {ev} fully settled events on {dates} settle dates (need "
            f">={R2_MIN_EVENTS} on >={R2_MIN_DATES}); INSUFFICIENT is never PASS"
        )
        status = "FAIL"
    if fails:
        status = "FAIL"
    return status, "; ".join(fails + notes), True


@dataclass(frozen=True)
class R2Measurement:
    """One measurement at promotion time. ``status`` is the scorecard's ``R2/weather``
    (PASS or FAIL), or None when unmeasured."""

    status: str | None
    detail: str
    sql_blob: str | None
    look: str | None
    classifier: str = CLASSIFIER_VERSION

    def meta(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sql_blob": self.sql_blob,
            "look": self.look,
            "classifier": self.classifier,
            "detail": self.detail[:300],
        }


Runner = Callable[..., Any]


def measure_r2(
    repo_root: Path, *, run: Runner | None = None, timeout: float = 300
) -> R2Measurement:
    """Run the committed R2 SQL through the shared command and classify the output.

    The SQL is ``git show HEAD:<sql>`` in ``repo_root``, the scorecard's own bytes; the
    command is ``scripts/r2_weather_psql.cmd``, split with POSIX shell rules and run
    without a shell. Every failure is UNMEASURED, with the reason in ``detail``, and so is
    a run with :data:`DISABLE_ENV` set to ``off``.
    """
    if os.environ.get(DISABLE_ENV) == "off":
        return R2Measurement(None, f"not measured: {DISABLE_ENV}=off", None, None)
    if run is None:
        # F3: under pytest the DEFAULT runner never runs, whatever the environment says.
        # CI runs on gmk, where the command's container is production; a test that
        # removes DISABLE_ENV must inject its own runner. PYTEST_CURRENT_TEST is set in
        # os.environ, so a process a test spawns inherits the refusal too.
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return R2Measurement(
                None, "not measured: the default runner is refused under pytest (inject one)",
                None, None,
            )  # fmt: skip
        run = subprocess.run
    try:
        cmd = (repo_root / R2_PSQL_FILE).read_text().rstrip("\n")
    except OSError as exc:
        return R2Measurement(None, f"no shared R2 command ({R2_PSQL_FILE}): {exc}", None, None)
    if not cmd:
        return R2Measurement(None, f"{R2_PSQL_FILE} is empty", None, None)
    try:
        blob = run(["git", "rev-parse", "--short", f"HEAD:{R2_SQL}"], cwd=repo_root,
                   capture_output=True, text=True, timeout=30)  # fmt: skip
        sql = run(["git", "show", f"HEAD:{R2_SQL}"], cwd=repo_root, capture_output=True,
                  timeout=30)  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        return R2Measurement(None, f"git could not read {R2_SQL}: {exc}", None, None)
    if blob.returncode != 0 or sql.returncode != 0:
        return R2Measurement(None, f"{R2_SQL} is not in HEAD", None, None)
    sha = blob.stdout.strip()
    try:
        proc = run(shlex.split(cmd), input=sql.stdout, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return R2Measurement(None, f"R2 query did not run: {type(exc).__name__}: {exc}", sha, None)
    out = proc.stdout.decode(errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
    if proc.returncode != 0:
        err = (
            proc.stderr.decode(errors="replace") if isinstance(proc.stderr, bytes) else proc.stderr
        )
        line = next(
            (ln for ln in (err or "").splitlines() if re.search(r"ERROR|FATAL|psql:|Error", ln)), ""
        )
        return R2Measurement(
            None, f"R2 query failed (rc={proc.returncode}): {line[:160]}", sha, None
        )
    parsed = parse_r2_csv(out or "")
    status, detail, ok = classify_r2(parsed)
    look = parsed.get("look", "").split(".")[0] or None
    return R2Measurement(status if ok else None, detail, sha, look)
