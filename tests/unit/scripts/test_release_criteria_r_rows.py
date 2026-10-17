"""ADR-026 R1–R4 rows on the v1.1 scorecard (#2318).

The 2026-09-17 amendment demoted M1–M9 to consequences: v1.1 needs R1–R4 on at
least one domain, every other domain is reported NOT INSTRUMENTED, and an
M-criterion bound to an unanchored domain is VOID — not a failure, not a pass.
The 2026-09-24 adjudication of the READY rule (ADR-026 Decision: "ships when,
and only when, all nine M-criteria below pass", never struck) makes a VOID
M-row hold the verdict at NOT READY.

These tests drive the SHIPPED shell. End-to-end cases run the whole scorecard
with fake `ssh`/`gh`/`uv` on PATH, fed VERBATIM production captures. The
classification matrix sources the script (its `main` is guarded) and calls the
real functions, because three branches — ANCHOR PASS, READY, and a VOID
verdict on an anchored domain — are unreachable end-to-end while R3/R4 have no
instrument anywhere.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
_R2_SQL = "docs/adr/026-r2-weather.sql"
_DOMAINS = ["weather", "nfl", "crypto", "economics", "mlb", "nhl", "equities", "futures", "options"]

# CAPTURED VERBATIM from production on 2026-09-24T22:25:32Z, read-only: the
# R1 probe's output (gmk's scripts/check_determination_agreement.py, PGOPTIONS
# default_transaction_read_only=on) and docs/adr/026-r2-weather.sql's CSV
# (psql in sibyl-db-1 after SET default_transaction_read_only = on).
PROD_R1 = """\
{"expected_rows": 4096, "state_counts": {"inherited_from_venue": 2018, "agree": 2017, "mismatch": 61}, "capture_age_hours": 7.4400218038888895, "capture_age_unmeasurable": false, "domain": "weather"}
{"expected_rows": 448, "state_counts": {"missing:no_capture": 448}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "nfl"}
{"expected_rows": 85832, "state_counts": {"missing:no_capture": 85832}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "crypto"}
{"expected_rows": 118, "state_counts": {"missing:no_capture": 118}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "economics"}
{"expected_rows": 0, "state_counts": {}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "mlb"}
{"expected_rows": 0, "state_counts": {}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "nhl"}
{"expected_rows": 0, "state_counts": {}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "equities"}
{"expected_rows": 0, "state_counts": {}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "futures"}
{"expected_rows": 0, "state_counts": {}, "capture_age_hours": null, "capture_age_unmeasurable": false, "domain": "options"}
"""

PROD_R2 = """\
look_utc,window_start_utc
2026-09-24 22:25:35.248696,2026-08-25 22:25:35.248696
c,fully_settled_events,settle_dates
floor,155,22
c,inherited_rows,of_which_quarantined,unverifiable,contradicted,unreadable,null_outcome,copy_mismatch
R2a,2018,0,0,0,0,0,0
c,population,our_yes,venue_yes,events,with_quarantined_rung
R2b,all inherited,1,1,16,0
R2b,some derived,1,1,133,0
R2b,some derived,2,1,4,0
R2b,some derived,3,1,2,0
c,derived_rows,no_usable_capture,contradicted,unreadable,null_outcome,compared,mismatched
R2c,2078,0,0,0,0,2078,61
c,events_with_venue_scalar,equal_at_whole_units,no_realized_value,ambiguous
R2d,5,1,0,0
"""

_PROD_R2B = [
    ("all inherited", 1, 1, 16, 0),
    ("some derived", 1, 1, 133, 0),
    ("some derived", 2, 1, 4, 0),
    ("some derived", 3, 1, 2, 0),
]
_CLEAN_R2B = [("all inherited", 1, 1, 16, 0), ("some derived", 1, 1, 139, 0)]


# REPLAYED, not captured: scripts/check_r3.py is not deployed on gmk yet, so this is the
# probe's JSON line computed by the real check_r3 over gmk's read-only extract of
# 2026-09-29T18:58:11Z (the #2358 replay's extract; handoff/2026-09-27/check-r3/
# r3_probe_replay_20260929T1858Z.json). paper-weather re-baselined at the #2358 apply, so
# it is below the floor; the ensemble was restated in place and passes.
PROD_R3 = """\
{"check": "R3/weather", "look": "2026-09-29T18:58:11.278011+00:00", "state": "INSUFFICIENT", "floor": {"settles": 60, "dates": 7}, "books": [{"book": "paper-weather", "state": "INSUFFICIENT", "reasons": ["below the floor: 19 reconciled settle(s) on 2 date(s); needs 60 on 7"], "counts": {"agree": 19, "reconciled": 19, "restated": 0}, "settle_dates": 2, "newest_settle": "2026-09-29T14:32:19.238588+00:00", "failing": [], "stranded": [], "unresolved": [], "identity": {"initial_equity_cents": 241397, "bankroll_cents": 100000, "bankroll_reseeded_cents": 141397, "fold_cash_cents": 87055, "checkpoint_cash_cents": 87055, "fold_realized_cents": -144393, "checkpoint_realized_cents": -144393}}, {"book": "paper-weather-ensemble", "state": "PASS", "reasons": [], "counts": {"disagree": 78, "agree": 174, "reconciled": 252, "restated": 78}, "settle_dates": 17, "newest_settle": "2026-09-29T14:32:23.423383+00:00", "failing": [], "stranded": [], "unresolved": [], "identity": {"initial_equity_cents": -117644, "bankroll_cents": 100000, "bankroll_reseeded_cents": -217644, "fold_cash_cents": 89469, "checkpoint_cash_cents": 89469, "fold_realized_cents": 217386, "checkpoint_realized_cents": 217386}}]}
"""


def _r2_csv(
    *,
    events: int = 155,
    dates: int = 22,
    r2a: dict | None = None,
    r2b: list | None = None,
    r2c: dict | None = None,
    r2d: tuple = (5, 1, 0, 0),
) -> str:
    """The committed SQL's CSV shape, with chosen numbers. Defaults are the
    production capture's; test_the_csv_builder_models_the_production_capture
    holds the two together, so the builder cannot drift from the source."""
    a = {
        "inherited_rows": 2018,
        "of_which_quarantined": 0,
        "unverifiable": 0,
        "contradicted": 0,
        "unreadable": 0,
        "null_outcome": 0,
        "copy_mismatch": 0,
    } | (r2a or {})
    c = {
        "derived_rows": 2078,
        "no_usable_capture": 0,
        "contradicted": 0,
        "unreadable": 0,
        "null_outcome": 0,
        "compared": 2078,
        "mismatched": 61,
    } | (r2c or {})
    lines = [
        "look_utc,window_start_utc",
        "2026-09-24 22:25:35.248696,2026-08-25 22:25:35.248696",
        "c,fully_settled_events,settle_dates",
        f"floor,{events},{dates}",
        "c," + ",".join(a),
        "R2a," + ",".join(str(v) for v in a.values()),
        "c,population,our_yes,venue_yes,events,with_quarantined_rung",
        *[f"R2b,{p},{o},{v},{n},{q}" for p, o, v, n, q in (_PROD_R2B if r2b is None else r2b)],
        "c," + ",".join(c),
        "R2c," + ",".join(str(v) for v in c.values()),
        "c,events_with_venue_scalar,equal_at_whole_units,no_realized_value,ambiguous",
        "R2d," + ",".join(str(v) for v in r2d),
    ]
    return "\n".join(lines) + "\n"


def _clean_r2(**overrides) -> str:
    """An R2 that passes: the production population with the stranded rows fixed."""
    r2c = {"mismatched": 0} | overrides.pop("r2c", {})
    return _r2_csv(**({"r2b": _CLEAN_R2B, "r2c": r2c} | overrides))


# CAPTURED VERBATIM: GET /api/portal/measurement-health on gmk, 2026-09-24T22:38:32Z.
PROD_MH = (
    _REPO / "tests/unit/scripts/fixtures/measurement_health_live_2026-09-24.json"
).read_text()


def _stub_bin(
    tmp_path: Path,
    *,
    r1: str = PROD_R1,
    r2: str = PROD_R2,
    r2_rc: int = 0,
    r2_err: str = "",
    mh: str = PROD_MH,
    r3: str = PROD_R3,
    r3_rc: int = 0,
) -> Path:
    """Fake ssh (answers the R1 probe, the R2 query and measurement-health,
    records argv + stdin), and fake gh/uv that fail fast so the run is hermetic."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "r1.out").write_text(r1)
    (tmp_path / "r2.out").write_text(r2)
    (tmp_path / "r2.err").write_text(r2_err)
    (tmp_path / "mh.out").write_text(mh)
    (tmp_path / "r3.out").write_text(r3)
    t = str(tmp_path)
    ssh = bindir / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{t}/ssh_calls.log"\n'
        'case "$*" in\n'
        f'  *sibyl-db-1*) cat > "{t}/r2.stdin"; cat "{t}/r2.out"; cat "{t}/r2.err" >&2; exit {r2_rc} ;;\n'
        f'  *r1-coverage*) cat > "{t}/r1.stdin"; cat "{t}/r1.out"; exit 0 ;;\n'
        f'  *measurement-health*) cat "{t}/mh.out"; exit 0 ;;\n'
        f'  *r3-weather*) cat > "{t}/r3.stdin"; cat "{t}/r3.out"; exit {r3_rc} ;;\n'
        "esac\n"
        "exit 0\n"
    )
    for name in ("gh", "uv"):
        (bindir / name).write_text("#!/usr/bin/env bash\nexit 1\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    return bindir


def _env(bindir: Path) -> dict:
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    return env


_ROW = re.compile(r"^(\S+)\s+(NOT INSTRUMENTED|PASS|FAIL|WARN|SKIP|VOID)\s+(.*)$")


def _rows(stdout: str) -> dict[str, tuple[str, str]]:
    rules = [i for i, line in enumerate(stdout.splitlines()) if line.startswith("────")]
    assert len(rules) >= 2, stdout
    table = stdout.splitlines()[rules[0] + 1 : rules[1]]
    rows = {}
    for line in table:
        if line.startswith("▸ ") or not line.strip():
            continue
        m = _ROW.match(line)
        assert m, f"unparseable table line: {line!r}"
        rows[m.group(1)] = (m.group(2), m.group(3))
    return rows


def _full(tmp_path: Path, *args: str, **stub) -> tuple[subprocess.CompletedProcess, dict]:
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--v11", "--remote", "fakehost", *args],
        capture_output=True,
        text=True,
        env=_env(_stub_bin(tmp_path, **stub)),
        cwd=str(_REPO),
        timeout=180,
    )
    return proc, _rows(proc.stdout)


def _sourced(tmp_path: Path, snippet: str, **stub) -> str:
    """Source the scorecard (main does not run) and execute `snippet`."""
    proc = subprocess.run(
        ["bash", "-c", 'source "$0" --v11 --remote fakehost\n' + snippet, str(_SCRIPT)],
        capture_output=True,
        text=True,
        env=_env(_stub_bin(tmp_path, **stub)),
        cwd=str(_REPO),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _r(tmp_path: Path, crit: str, domain: str, snippet: str, **stub) -> tuple[str, str]:
    out = _sourced(
        tmp_path,
        snippet + f'\nprintf "%s\\t%s\\n" "$(r_get {crit} {domain})" "$(r_detail {crit} {domain})"',
        **stub,
    )
    status, detail = out.rstrip("\n").split("\t", 1)
    return status, detail


# --------------------------------------------------------------------------
# End to end, on the production capture
# --------------------------------------------------------------------------


def test_the_csv_builder_models_the_production_capture() -> None:
    assert _r2_csv() == PROD_R2


def test_production_capture_reads_as_measured(tmp_path: Path) -> None:
    """Weather: R1 PASS, R2 FAIL on R2b + R2c (the #2325 stranded rows), R2d
    voids CRPS, R3 FAIL (INSUFFICIENT: paper-weather is below the floor, on the replayed
    R3 line), R4 PASS (derived from HEAD's R4 fixture registry: B9 #2397 was the last
    unhandled branch). Nothing anchors, so ANCHOR FAILs."""
    proc, rows = _full(tmp_path)
    assert rows["R1/weather"][0] == "PASS", rows["R1/weather"]
    assert "4096/4096" in rows["R1/weather"][1]
    status, detail = rows["R2/weather"]
    assert status == "FAIL"
    assert "R2b FAIL: 6/155" in detail and "6 with >1 YES" in detail
    assert "R2c FAIL: 61 mismatched of 2078" in detail
    assert "R2a pass" in detail and "155 fully settled events on 22 settle dates" in detail
    assert "look 2026-09-24 22:25:35Z" in detail
    assert rows["R2d/weather"][0] == "VOID" and "4 of 5" in rows["R2d/weather"][1]
    assert rows["R3/weather"][0] == "FAIL", rows["R3/weather"]
    assert rows["R3/weather"][1].startswith("INSUFFICIENT — never PASS: paper-weather INSUFFICIENT")
    # R4/weather is DERIVED from the R4 fixture registry (tau's ruling, 2026-09-30), never
    # a hard-coded string. B9 (#2397) was the last unhandled branch: it PASSes now.
    assert rows["R4/weather"][0] == "PASS", rows["R4/weather"]
    assert "every enumerated settlement-rule branch is handled" in rows["R4/weather"][1]
    for d in _DOMAINS:
        if d != "weather":
            assert rows[f"R4/{d}"][0] == "NOT INSTRUMENTED", d
            assert rows[f"R3/{d}"][0] == "NOT INSTRUMENTED", d
            assert rows[f"R1/{d}"][0] == "NOT INSTRUMENTED", d
            assert rows[f"R2/{d}"][0] == "NOT INSTRUMENTED", d
    assert rows["ANCHOR"][0] == "FAIL"
    assert "weather: R2 FAIL, R3 FAIL" in rows["ANCHOR"][1]
    assert "R4 FAIL" not in rows["ANCHOR"][1]
    assert proc.returncode == 1
    assert "VERDICT: NOT READY" in proc.stdout


def test_domain_bound_m_rows_read_void_and_keep_their_measurement(tmp_path: Path) -> None:
    """v1.1.1 binds M1–M5 to weather (ADR-026 Amendment 2026-09-26), which is not
    anchored on the production capture (R2/R3; R4 PASSes since B9 #2397), so all five read
    VOID and keep their measurement as a labelled diagnostic."""
    proc, rows = _full(tmp_path)
    for m in ("M1", "M2", "M3", "M4", "M5"):
        status, detail = rows[m]
        assert status == "VOID", (m, rows[m])
        assert "bound to weather, which is not anchored (R2 FAIL, R3 FAIL) — " in detail, rows[m]
        assert "Diagnostic only, not a verdict: " in detail
    assert rows["M5"][1].endswith("Diagnostic only, not a verdict: WARN — weather=warn"), rows["M5"]
    # ...and every domain the report names is LISTED, never gating.
    assert rows["M5/mlb"] == (
        "VOID",
        "measured fail — not gating: M5 is bound to weather in v1.1.1 (ADR-026 Amendment 2026-09-26)",
    )
    assert rows["M5/weather"][0] == "VOID"
    assert rows["M5/weather"][1].startswith("measured warn — not gating: weather is not anchored")
    # The released bindings print one uncounted line each and no longer run.
    for b in ("M1/options", "M2/options", "M4/mlb"):
        assert rows[b][0] == "VOID" and rows[b][1].startswith("released: not bound in v1.1.1"), b
    # Release hygiene binds no domain: never VOID.
    for m in ("M6", "C8", "C10", "C11", "M8", "M9"):
        assert rows[m][0] != "VOID", (m, rows[m])
    verdict = next(line for line in proc.stdout.splitlines() if line.startswith("VERDICT:"))
    for m in ("M1", "M2", "M3", "M4", "M5"):
        assert f"{m} VOID: weather not anchored" in verdict
    assert "5 M-criteria VOID" in verdict
    assert "REMEDY: " in proc.stdout and "ADR-026 Amendment 2026-09-26" in proc.stdout
    # The M tally counts M-rows, not the per-domain rows.
    assert re.search(r"^M: \d+ PASS · \d+ WARN · \d+ FAIL · \d+ SKIP · 5 VOID", proc.stdout, re.M)


def test_m5_asks_for_a_long_enough_timeout(tmp_path: Path) -> None:
    """The endpoint takes ~4–5 s; the old 5 s limit made M5 a coin-flip SKIP."""
    _full(tmp_path)
    call = next(
        c
        for c in (tmp_path / "ssh_calls.log").read_text().splitlines()
        if "measurement-health" in c
    )
    assert "curl -fsS -m 60 " in call


def test_r2_runs_the_committed_sql_byte_for_byte_and_read_only(tmp_path: Path) -> None:
    _full(tmp_path)
    committed = subprocess.run(
        ["git", "show", f"HEAD:{_R2_SQL}"], capture_output=True, cwd=str(_REPO), check=True
    ).stdout
    assert (tmp_path / "r2.stdin").read_bytes() == committed
    call = next(
        c for c in (tmp_path / "ssh_calls.log").read_text().splitlines() if "sibyl-db-1" in c
    )
    assert "SET default_transaction_read_only = on" in call
    assert "ON_ERROR_STOP=1" in call and "--csv" in call


def test_r1_probe_is_read_only_and_asks_for_every_domain(tmp_path: Path) -> None:
    _full(tmp_path)
    probe = (tmp_path / "r1.stdin").read_text()
    assert "PGOPTIONS='-c default_transaction_read_only=on " in probe
    assert "check_determination_agreement.py" in probe
    call = next(
        c for c in (tmp_path / "ssh_calls.log").read_text().splitlines() if "r1-coverage" in c
    )
    assert call.split()[-len(_DOMAINS) :] == _DOMAINS
    assert " 720 " in call


# --------------------------------------------------------------------------
# R3/weather: scripts/check_r3.py on gmk, in R1's pattern
# --------------------------------------------------------------------------


#: ADR-026 §R3 (accepted text): "PENDING (the R3 check): the scorecard is to print it by
#: name". The R3/weather row names leg (a) on EVERY outcome it prints (tau, 2026-09-30).
LEG_A = "leg (a), the venue statement: NOT APPLICABLE for paper books"


def _r3_line(state: str = "PASS", books: list | None = None, **over) -> str:
    base = json.loads(PROD_R3)
    base["state"] = state
    if books is not None:
        base["books"] = books
    base.update(over)
    return json.dumps(base) + "\n"


def _book(name: str, state: str, reconciled: int, dates: int, *reasons: str) -> dict:
    return {"book": name, "state": state, "reasons": list(reasons),
            "counts": {"reconciled": reconciled}, "settle_dates": dates}  # fmt: skip


def _r3(tmp_path: Path, line: str, **stub) -> tuple[str, str]:
    return _r(tmp_path, "R3", "weather", "check_r3", r3=line, **stub)


def test_r3_probe_runs_gmks_deployed_check_read_only(tmp_path: Path) -> None:
    """R1's pattern: gmk's DEPLOYED scripts/check_r3.py (its library is gmk's, so script
    and engine are one deploy), env sourced, read-only, its report on fd 3."""
    _full(tmp_path)
    probe = (tmp_path / "r3.stdin").read_text()
    assert "PGOPTIONS='-c default_transaction_read_only=on'" in probe
    assert "scripts/check_r3.py" in probe and "--json /dev/fd/3" in probe
    # #1627: the env file the preflight checks, tracing off right after sourcing it.
    assert probe.startswith("env_file=/etc/sibyl/env\n"), probe[:80]
    assert '. "$env_file" 2>/dev/null; set +a; set +x' in probe and "</dev/null" in probe
    call = next(
        c for c in (tmp_path / "ssh_calls.log").read_text().splitlines() if "r3-weather" in c
    )
    assert call.endswith("bash -s -- r3-weather /home/sibyl/sibyl"), call


def test_r3_passes_only_when_every_book_passes(tmp_path: Path) -> None:
    books = [
        _book("paper-weather", "PASS", 71, 8),
        _book("paper-weather-ensemble", "PASS", 252, 17),
    ]
    status, detail = _r3(tmp_path, _r3_line("PASS", books))
    assert status == "PASS", detail
    assert detail.startswith(
        "paper-weather PASS: 71 reconciled on 8 dates; "
        "paper-weather-ensemble PASS: 252 reconciled on 17 dates"
    ), detail
    assert "floor 60 on 7" in detail and detail.endswith(LEG_A)


def test_r3_insufficient_is_never_pass(tmp_path: Path) -> None:
    """R2's convention: an INSUFFICIENT population prints FAIL, named."""
    status, detail = _r3(tmp_path, PROD_R3)
    assert status == "FAIL"
    assert detail.startswith(
        "INSUFFICIENT — never PASS: paper-weather INSUFFICIENT: 19 reconciled on 2 dates "
        "(below the floor: 19 reconciled settle(s) on 2 date(s); needs 60 on 7); "
        "paper-weather-ensemble PASS: 252 reconciled on 17 dates"
    ), detail


def test_r3_fail_names_the_failing_book_and_why(tmp_path: Path) -> None:
    books = [_book("paper-weather", "FAIL", 261, 28, "184 settle(s) in the window fail (listed)"),
             _book("paper-weather-ensemble", "PASS", 252, 17)]  # fmt: skip
    status, detail = _r3(tmp_path, _r3_line("FAIL", books))
    assert status == "FAIL"
    assert "paper-weather FAIL: 261 reconciled on 28 dates (184 settle(s) in the window fail" in (
        detail
    )


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (_r3_line("GREEN"), "unknown R3 state 'GREEN'"),
        (_r3_line("PASS", [_book("paper-weather", "PASS", 71, 8),
                           _book("paper-weather-ensemble", "INSUFFICIENT", 30, 3)]),
         "does not agree with itself"),  # fmt: skip
        (_r3_line("PASS", []), "unparseable R3 report"),
        (_r3_line("PASS", books="x"), "unparseable R3 report"),
        ('{"error": "no JSON report (Expecting value: line 1 column 1 (char 0))"}\n',
         "scripts/check_r3.py wrote no report on fakehost: no JSON report"),
    ],
    ids=["unknown-state", "overall-pass-over-a-non-passing-book", "no-books", "books-not-a-list",
         "no-report"],
)  # fmt: skip
def test_r3_a_reachable_instrument_answering_badly_fails(
    tmp_path: Path, line: str, why: str
) -> None:
    status, detail = _r3(tmp_path, line)
    assert status == "FAIL" and why in detail, detail


def test_r3_reads_the_probes_last_json_line(tmp_path: Path) -> None:
    """As R1 does: anything the remote shell prints first (a login banner that happens to
    be JSON) is ignored; the probe's line is the last."""
    status, detail = _r3(tmp_path, '{"banner": "welcome"}\n' + PROD_R3)
    assert status == "FAIL" and detail.startswith("INSUFFICIENT — never PASS"), detail


@pytest.mark.parametrize(
    ("line", "rc", "status"),
    [
        (json.dumps(dict(json.loads(PROD_R3), state="PASS", books=[
            {"book": "paper-weather", "state": "PASS", "reasons": [],
             "counts": {"reconciled": 71}, "settle_dates": 8},
            {"book": "paper-weather-ensemble", "state": "PASS", "reasons": [],
             "counts": {"reconciled": 252}, "settle_dates": 17}])) + "\n", 0, "PASS"),
        (json.dumps(dict(json.loads(PROD_R3), state="FAIL")) + "\n", 0, "FAIL"),
        (PROD_R3, 0, "FAIL"),  # INSUFFICIENT
        (json.dumps(dict(json.loads(PROD_R3), state="GREEN")) + "\n", 0, "FAIL"),
        ('{"error": "no JSON report (x)"}\n', 0, "FAIL"),
        ('{"books": 1}\n', 0, "FAIL"),
        ('{"error": "not deployed"}\n', 0, "NOT INSTRUMENTED"),
        ("", 255, "SKIP"),
        ("", 0, "SKIP"),
    ],
    ids=["pass", "fail", "insufficient", "unknown-state", "no-report", "unparseable",
         "not-deployed", "unreachable", "silent"],
)  # fmt: skip
def test_the_r3_row_names_leg_a_on_every_outcome(
    tmp_path: Path, line: str, rc: int, status: str
) -> None:
    """ADR-026's accepted text: the scorecard prints leg (a) by name. Every R3/weather row
    the scorecard can print ends by naming it, never only on a PASS."""
    got, detail = _r3(tmp_path, line, r3_rc=rc)
    assert got == status, detail
    assert detail.endswith(f"; {LEG_A}"), detail
    assert detail.count(LEG_A) == 1


# ── round 2 (tau, 2026-09-30): the population, the transport, the named tickers ─────────

_PW = _book("paper-weather", "PASS", 71, 8)
_PWE = _book("paper-weather-ensemble", "PASS", 252, 17)


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (_r3_line("PASS", [_PW]), "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [_PW, _PW]), "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [_PW, _book("paper-weather-v3", "PASS", 252, 17)]),
         "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [_PW, _PWE, _book("paper-weather-extra", "PASS", 60, 7)]),
         "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [dict(_PW, book="paper-weather, paper-weather-ensemble")]),
         "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [_PW, _PW, _PWE]),
         "does not grade exactly paper-weather and paper-weather-ensemble"),
        (_r3_line("PASS", [_PW, _PWE], check="R4/weather"), "not R3/weather's"),
        (_r3_line("PASS", [_PW, _PWE], check=None), "not R3/weather's"),
    ],
    ids=["one-book", "duplicate", "unexpected-name", "a-third-book", "one-book-named-for-both",
         "a-book-graded-twice", "wrong-check", "no-check"],
)  # fmt: skip
def test_r3_passes_only_on_exactly_the_two_weather_books(
    tmp_path: Path, line: str, why: str
) -> None:
    """OpenAI + Kimi: an overall PASS that graded only paper-weather read PASS, the
    ensemble ungraded. The report must grade exactly the two books, under R3/weather."""
    status, detail = _r3(tmp_path, line)
    assert status == "FAIL" and why in detail, detail
    assert _r3(tmp_path / "ok", _r3_line("PASS", [_PWE, _PW]))[0] == "PASS"  # order is free


#: GLM's line, verbatim (round 3): a PASS book listing a failing settle.
GLM_SELF_CONTRADICTION = (
    '{"check":"R3/weather","look":"2026-09-30T00:00:00+00:00","state":"PASS","floor":'
    '{"settles":60,"dates":7},"books":[{"book":"paper-weather","state":"PASS","reasons":[],'
    '"counts":{"reconciled":71},"settle_dates":8,"failing":[{"ticker":"KXHIGHNY-26SEP25-B80.5",'
    '"class":"disagree"}]},{"book":"paper-weather-ensemble","state":"PASS","reasons":[],'
    '"counts":{"reconciled":252},"settle_dates":17}]}\n'
)


@pytest.mark.parametrize(
    "line",
    [
        GLM_SELF_CONTRADICTION,
        _r3_line("PASS", [dict(_PW, stranded=["KXHIGHNY-26JUL09-B80.5"]), _PWE]),
        _r3_line("PASS", [_PW, dict(_PWE, unresolved=["KXHIGHNY-26JUL09-B80.5 (no determination in the store)"])]),
    ],
    ids=["glm-failing-under-pass", "stranded-under-pass", "unresolved-under-pass"],
)  # fmt: skip
def test_r3_a_pass_book_over_its_own_failing_list_fails(tmp_path: Path, line: str) -> None:
    """GLM (round 3): the real instrument cannot emit a PASS book with a failing settle, a
    stranded or an unresolved position (its own fails make the book FAIL), so such a
    report names a broken or stale deploy: FAIL, never PASS."""
    status, detail = _r3(tmp_path, line)
    assert status == "FAIL", detail
    assert detail.startswith("the R3 report does not agree with itself: "), detail


@pytest.mark.parametrize(
    ("reconciled", "dates", "status"),
    [
        (60, 7, "PASS"),
        (59, 7, "FAIL"),
        (60, 6, "FAIL"),
        (None, 7, "FAIL"),
        (60, None, "FAIL"),
        ("71", 8, "FAIL"),
        (71, "8", "FAIL"),
    ],
    ids=[
        "at-the-floor",
        "one-settle-short",
        "one-date-short",
        "no-counts",
        "no-dates",
        "string-count",
        "string-dates",
    ],
)
def test_r3_a_pass_book_must_carry_the_floors_evidence(
    tmp_path: Path, reconciled, dates, status
) -> None:
    """tau's verify (round 3): a PASS book must carry numeric reconciled settles and settle
    dates at or above the report's floor (60 on 7); exactly at it passes, one short fails
    from either side, and a PASS book with no counts reads FAIL. jq sorts a string after
    every number, so a string count would clear the floor without the type check."""
    pw = _book("paper-weather", "PASS", reconciled, dates)
    if reconciled is None:
        pw["counts"] = {}
    if dates is None:
        del pw["settle_dates"]
    got, detail = _r3(tmp_path, _r3_line("PASS", [pw, _PWE]))
    assert got == status, detail
    if status == "FAIL":
        assert detail.startswith("the R3 report does not agree with itself: paper-weather"), detail


@pytest.mark.parametrize(
    ("out", "why"),
    [
        ("Permission denied (publickey)\nnot json either\n",
         "fakehost answered the R3 probe without a JSON report"),
        (PROD_R3 + "[]\n", "the R3 probe's last JSON answer from fakehost is not an object"),
        ('"PASS"\n', "the R3 probe's last JSON answer from fakehost is not an object"),
    ],
    ids=["non-json-rc0", "pass-then-array", "a-bare-string"],
)  # fmt: skip
def test_r3_a_reachable_host_answering_without_a_report_object_fails(
    tmp_path: Path, out: str, why: str
) -> None:
    """OpenAI + GLM: non-JSON output with rc 0 read SKIP ("no output"), and a PASS object
    followed by `[]` read PASS. A reachable host answering badly is FAIL; the last JSON
    VALUE wins, and it must be an object."""
    status, detail = _r3(tmp_path, out)
    assert status == "FAIL" and detail.startswith(why), detail


def test_r3_names_the_first_ten_failing_tickers_of_a_failing_book(tmp_path: Path) -> None:
    """Kimi: a red row should name what failed. The probe line already carries every
    book's failing list; the row now names the first ten per book and counts the rest."""
    failing = [
        {"ticker": f"KXHIGHNY-26SEP{i:02d}-B70.5", "class": "disagree"} for i in range(1, 13)
    ]
    book = dict(_book("paper-weather", "FAIL", 261, 28, "12 settle(s) in the window fail (listed)"),
                failing=failing)  # fmt: skip
    status, detail = _r3(tmp_path, _r3_line("FAIL", [book, _PWE]))
    assert status == "FAIL"
    assert (
        "failing: " + ", ".join(f"{f['ticker']} disagree" for f in failing[:10]) + ", +2 more"
        in detail
    )
    assert failing[10]["ticker"] not in detail


def test_r3_not_deployed_on_gmk_is_not_instrumented(tmp_path: Path) -> None:
    status, detail = _r3(tmp_path, '{"error": "not deployed"}\n')
    assert status == "NOT INSTRUMENTED"
    assert detail.startswith("scripts/check_r3.py is not deployed on fakehost"), detail


@pytest.mark.parametrize(("out", "rc", "why"), [
    ("", 255, "fakehost unreachable for the R3 probe (ssh rc=255)"),
    ("", 0, "fakehost R3 probe produced no output (ssh/env/venv?)"),
    ('{"state": "PASS"}\n', 255, "fakehost unreachable for the R3 probe (ssh rc=255)"),
], ids=["unreachable", "silent", "unreachable-wins"])  # fmt: skip
def test_r3_could_not_run_is_skip(tmp_path: Path, out: str, rc: int, why: str) -> None:
    status, detail = _r3(tmp_path, out, r3_rc=rc)
    assert (status, detail) == ("SKIP", f"{why}; {LEG_A}")


def test_r3_no_remote_is_skip_and_other_domains_are_not_instrumented(tmp_path: Path) -> None:
    out = _sourced(
        tmp_path,
        "USE_REMOTE=0; check_r3\n"
        + "\n".join(
            f'printf "%s\\t%s\\n" "$(r_get R3 {d})" "$(r_detail R3 {d})"' for d in _DOMAINS
        ),
    )
    rows = dict(zip(_DOMAINS, (line.split("\t", 1) for line in out.splitlines())))
    assert rows["weather"] == ["SKIP", f"R3 probe skipped (--no-remote); {LEG_A}"]
    for d in _DOMAINS[1:]:
        assert (
            rows[d][0] == "NOT INSTRUMENTED"
            and "reconciles the paper weather books only" in (rows[d][1])
        ), d


def _probe_repo(tmp_path: Path, script: str | None) -> Path:
    repo = tmp_path / "repo"
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
    if script is not None:
        (repo / "scripts").mkdir()
        (repo / "scripts" / "check_r3.py").write_text(script)
    return repo


def _run_probe(tmp_path: Path, repo: Path) -> str:
    probe = _sourced(tmp_path, "r3_probe_script")
    proc = subprocess.run(["bash", "-s", "--", "r3-weather", str(repo)], input=probe,
                          capture_output=True, text=True, timeout=60)  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_the_probe_script_itself_reports_read_only_and_keeps_the_report(tmp_path: Path) -> None:
    """Run the shipped probe for real against a stand-in check_r3.py that records what it
    was given and writes a report to the --json path."""
    report = {"check": "R3/weather", "look": "L", "state": "PASS", "floor": {"settles": 60},
              "books": [], "leg_a": "A", "extra": "dropped"}  # fmt: skip
    stand_in = (
        "import json, os, sys\n"
        "p = sys.argv[sys.argv.index('--json') + 1]\n"
        f"doc = {report!r}\n"
        "doc['pgoptions'] = os.environ.get('PGOPTIONS')\n"
        "print('human text is discarded')\n"
        "open(p, 'w').write(json.dumps(doc))\n"
    )
    out = _run_probe(tmp_path, _probe_repo(tmp_path, stand_in))
    (line,) = out.splitlines()
    got = json.loads(line)
    assert got == {k: report[k] for k in ("check", "look", "state", "floor", "books")}
    # the PGOPTIONS it ran under is not in the kept keys; prove it with a second stand-in
    out2 = _run_probe(tmp_path / "b", _probe_repo(tmp_path / "b", stand_in.replace(
        "doc['pgoptions']", "doc['state']")))  # fmt: skip
    assert json.loads(out2)["state"] == "-c default_transaction_read_only=on"


@pytest.mark.parametrize("report", ["[]", '"PASS"', "7"], ids=["array", "string", "number"])
def test_the_probe_script_itself_names_a_non_object_report(tmp_path: Path, report: str) -> None:
    """GLM: a JSON report that is not an object crashed the post-processor (no stdout →
    SKIP). It now prints an error, so the row reads FAIL."""
    stand_in = (
        f"import sys\np = sys.argv[sys.argv.index('--json') + 1]\nopen(p, 'w').write({report!r})\n"
    )
    got = json.loads(_run_probe(tmp_path, _probe_repo(tmp_path, stand_in)))
    assert got["error"].startswith("the report is not a JSON object"), got


@pytest.mark.parametrize(("script", "expect"), [
    (None, {"error": "not deployed"}),
    ("raise SystemExit(1)\n", "no JSON report"),
], ids=["not-deployed", "crashed"])  # fmt: skip
def test_the_probe_script_itself_says_why_there_is_no_report(
    tmp_path: Path, script, expect
) -> None:
    got = json.loads(_run_probe(tmp_path, _probe_repo(tmp_path, script)))
    if isinstance(expect, dict):
        assert got == expect
    else:
        assert got["error"].startswith(expect)


@pytest.mark.parametrize(
    ("stdout", "rc", "want"),
    [
        ("PASS\tevery branch handled\n", 0, ("PASS", "every branch handled")),
        ("FAIL\tB3 #2393 (1 test)\n", 0, ("FAIL", "B3 #2393 (1 test)")),
        (
            "NOT INSTRUMENTED\tno R4 fixture registry\n",
            0,
            ("NOT INSTRUMENTED", "no R4 fixture registry"),
        ),
        # Anything else is a broken reader, and a broken reader is never a PASS.
        ("garbage\n", 0, ("FAIL", "the R4 registry reader")),
        ("SKIP\tx\n", 0, ("FAIL", "the R4 registry reader")),
        ("PASS\tx\nPASS\ty\n", 0, ("FAIL", "the R4 registry reader")),
        ("PASS\tprinted, then crashed\n", 1, ("FAIL", "the R4 registry reader")),
        ("", 1, ("FAIL", "the R4 registry reader")),
    ],
    ids=[
        "pass",
        "fail",
        "not-instrumented",
        "garbage",
        "unknown-state",
        "two-lines",
        "rc1",
        "empty",
    ],
)
def test_check_r4_maps_the_registry_readers_one_line_and_nothing_else(
    tmp_path: Path, stdout: str, rc: int, want: tuple[str, str]
) -> None:
    """R4/weather is the reader's row; every other domain keeps its no-fixtures row."""
    stub = tmp_path / "r4_stub.py"
    stub.write_text(f"import sys\nsys.stdout.write({stdout!r})\nsys.exit({rc})\n")
    out = _sourced(
        tmp_path,
        f"R4_PROBE={stub}; check_r4\n"
        'printf "%s\\t%s\\n" "$(r_get R4 weather)" "$(r_detail R4 weather)"\n'
        'printf "%s\\t%s\\n" "$(r_get R4 nfl)" "$(r_detail R4 nfl)"',
    )
    weather, nfl = out.splitlines()
    state, detail = weather.split("\t", 1)
    assert state == want[0], weather
    assert detail.startswith(want[1]), weather
    assert nfl.startswith("NOT INSTRUMENTED\t"), nfl


def test_no_remote_skips_r1_r3_and_leaves_the_anchor_unverifiable(tmp_path: Path) -> None:
    """Offline, R1, R2 and R3 cannot be verified (SKIP). R4 needs no remote: it is derived
    from HEAD's R4 fixture registry, which has no unhandled branch since B9 (#2397), so it
    PASSes. Only SKIPs block weather, so ANCHOR is a SKIP (unverifiable), never a PASS."""
    proc, rows = _full(tmp_path, "--no-remote")
    assert rows["R1/weather"][0] == "SKIP"
    assert rows["R2/weather"][0] == "SKIP"
    assert rows["R3/weather"][0] == "SKIP"
    assert rows["R4/weather"][0] == "PASS", rows["R4/weather"]
    assert rows["ANCHOR"][0] == "SKIP", rows["ANCHOR"]
    assert "unverifiable (only SKIPs block): weather" in rows["ANCHOR"][1], rows["ANCHOR"]
    # With weather unanchored M5 is VOID offline too, like M1–M4.
    assert rows["M5"][0] == "VOID" and "skipped (--no-remote)" in rows["M5"][1]
    for m in ("M1", "M2", "M3", "M4"):
        assert rows[m][0] == "VOID", (m, rows[m])
    assert proc.returncode == 1
    assert not (tmp_path / "ssh_calls.log").exists()


def test_no_remote_with_an_anchored_domain_m5_is_skip(tmp_path: Path) -> None:
    out = _sourced(
        tmp_path,
        "USE_REMOTE=0; ANCHORED=(weather); check_m5\n"
        'printf "%s\\t%s\\n" "${STATUSES[0]}" "${DETAILS[0]}"',
    )
    assert out.startswith("SKIP\tmeasurement-health check skipped (--no-remote)"), out


def test_the_v10_scorecard_is_untouched(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "--no-remote"],
        capture_output=True,
        text=True,
        env=_env(_stub_bin(tmp_path)),
        cwd=str(_REPO),
        timeout=180,
    )
    lines = proc.stdout.splitlines()
    rules = [i for i, line in enumerate(lines) if line.startswith("────")]
    table = lines[rules[0] + 1 : rules[1]]
    assert [line.split()[0] for line in table] == [f"C{i}" for i in range(1, 13)]
    # The original fixed widths: a 4-wide gate and a 5-wide status column.
    assert all(re.match(r"^C\d+ {1,3}(PASS|FAIL|WARN|SKIP) {1,2}\S", line) for line in table), table
    assert all(len(line.split()[0].ljust(4)) == 4 and line[4] == " " for line in table)
    assert not any(line.startswith(("R:", "M:", "REMEDY")) for line in lines)


# --------------------------------------------------------------------------
# R2 classification (weather), through the real check_r2 + fake ssh
# --------------------------------------------------------------------------


def _r2(tmp_path: Path, csv: str, **stub) -> tuple[str, str]:
    return _r(tmp_path, "R2", "weather", "check_r2", r2=csv, **stub)


def _r2d(tmp_path: Path, csv: str) -> tuple[str, str]:
    return _r(tmp_path, "R2d", "weather", "check_r2", r2=csv)


def test_r2_passes_on_a_clean_population(tmp_path: Path) -> None:
    status, detail = _r2(tmp_path, _clean_r2())
    assert status == "PASS", detail


@pytest.mark.parametrize(
    ("events", "dates", "status"),
    [(60, 7, "PASS"), (59, 7, "FAIL"), (60, 6, "FAIL"), (0, 0, "FAIL")],
)
def test_r2_floor_is_60_events_on_7_dates_and_insufficient_is_never_pass(
    tmp_path: Path, events: int, dates: int, status: str
) -> None:
    csv = _clean_r2(events=events, dates=dates, r2b=[("all inherited", 1, 1, events, 0)])
    got, detail = _r2(tmp_path, csv)
    assert got == status, detail
    if status == "FAIL":
        assert "INSUFFICIENT" in detail and "never PASS" in detail


@pytest.mark.parametrize(
    "column", ["unverifiable", "contradicted", "unreadable", "null_outcome", "copy_mismatch"]
)
def test_every_r2a_failure_column_fails_r2(tmp_path: Path, column: str) -> None:
    status, detail = _r2(tmp_path, _clean_r2(r2a={column: 1}))
    assert status == "FAIL" and f"R2a FAIL: 1 {column}" in detail


def test_r2a_quarantine_count_is_informational(tmp_path: Path) -> None:
    status, detail = _r2(tmp_path, _clean_r2(r2a={"of_which_quarantined": 40}))
    assert status == "PASS", detail


@pytest.mark.parametrize(
    "column", ["mismatched", "no_usable_capture", "contradicted", "unreadable", "null_outcome"]
)
def test_every_r2c_failure_column_fails_r2(tmp_path: Path, column: str) -> None:
    """Zero tolerance, and "could not compare" fails — it does not leave the
    population."""
    status, detail = _r2(tmp_path, _clean_r2(r2c={column: 1}))
    assert status == "FAIL" and f"R2c FAIL: 1 {column}" in detail


def test_r2c_is_not_applicable_without_derived_rows(tmp_path: Path) -> None:
    csv = _clean_r2(r2c={"derived_rows": 0, "compared": 0}, r2b=[("all inherited", 1, 1, 155, 0)])
    status, detail = _r2(tmp_path, csv)
    assert status == "PASS" and "R2c not applicable (0 derived rows)" in detail


@pytest.mark.parametrize(
    ("our_yes", "venue_yes", "status"),
    [
        (1, 1, "PASS"),
        (2, 1, "FAIL"),  # two YES on a partition
        (2, 0, "FAIL"),  # "at most one" needs no venue evidence
        (0, 1, "FAIL"),  # the venue shows a YES, we settled none
        (0, 0, "PASS"),  # the venue settles no YES on the rungs we hold
        (1, 0, "PASS"),  # at most one, and no venue YES to match (verbatim rule)
    ],
)
def test_r2b_partition_rule(tmp_path: Path, our_yes: int, venue_yes: int, status: str) -> None:
    csv = _clean_r2(
        r2b=[("all inherited", 1, 1, 154, 0), ("some derived", our_yes, venue_yes, 1, 0)]
    )
    got, detail = _r2(tmp_path, csv)
    assert got == status, detail
    if status == "FAIL":
        assert "R2b FAIL: 1/155" in detail


def test_r2b_counts_failing_events_not_failing_groups(tmp_path: Path) -> None:
    csv = _clean_r2(r2b=[("all inherited", 1, 1, 100, 0), ("some derived", 2, 1, 55, 0)])
    status, detail = _r2(tmp_path, csv)
    assert status == "FAIL" and "R2b FAIL: 55/155" in detail


@pytest.mark.parametrize(
    "r2b",
    [
        [("all inherited", 1, 1, 100, 0)],  # R2b saw fewer events than the floor
        [],  # header, no data: "R2b pass (0 events)" beside a 155-event floor
        [("all inherited", 1, 1, 200, 0)],  # more
    ],
)
def test_r2b_must_judge_exactly_the_floor_population(tmp_path: Path, r2b: list) -> None:
    """#2327 r1: R2b's partition verdict counts only if it judged the same fully
    settled events the floor counted — a mismatch (a correction between the
    statements, or an empty R2b) is not a pass."""
    status, detail = _r2(tmp_path, _clean_r2(r2b=r2b))
    assert status == "FAIL", detail
    assert "R2b and floor populations disagree — re-run" in detail


def test_r2b_equal_to_the_floor_still_passes(tmp_path: Path) -> None:
    """Must SURVIVE: the equality rule does not tighten a consistent run."""
    status, detail = _r2(tmp_path, _clean_r2(r2b=[("all inherited", 1, 1, 155, 0)]))
    assert status == "PASS", detail


def test_r2_reads_columns_by_name_not_position(tmp_path: Path) -> None:
    """A reordered result set must mean the same thing (#2326 will edit this SQL)."""
    csv = _clean_r2(r2a={"copy_mismatch": 3}).replace(
        "c,inherited_rows,of_which_quarantined,unverifiable,contradicted,unreadable,null_outcome,copy_mismatch\n"
        "R2a,2018,0,0,0,0,0,3\n",
        "c,copy_mismatch,inherited_rows,of_which_quarantined,unverifiable,contradicted,unreadable,null_outcome\n"
        "R2a,3,2018,0,0,0,0,0\n",
    )
    assert "c,copy_mismatch" in csv  # the swap happened
    # Read by position, column 2 would be inherited_rows=3 and the last column
    # copy_mismatch=0 — a PASS. By name it is 3 copy mismatches of 2018.
    status, detail = _r2(tmp_path, csv)
    assert status == "FAIL", detail
    assert "R2a FAIL: 3 copy_mismatch of 2018 inherited rows" in detail


@pytest.mark.parametrize(
    "mangle",
    [
        lambda s: s.replace(",copy_mismatch", ",copy_mismatch_renamed"),  # a column vanished
        lambda s: s.replace("c,events_with_venue_scalar", "c,events_renamed"),  # a section vanished
        lambda s: s + "c,derived_rows,x\nR2c,1,0\n",  # a section twice
        lambda s: s.replace("R2a,2018", "R2a,lots"),  # a non-number
        lambda s: s.replace("R2b,some derived,1,1,139,0", "R2b,some derived,1,x,139,0"),
    ],
)
def test_an_unparseable_r2_result_fails_rather_than_skips(tmp_path: Path, mangle) -> None:
    status, detail = _r2(tmp_path, mangle(_clean_r2()))
    assert status == "FAIL" and "unparseable" in detail
    assert _r2d(tmp_path, mangle(_clean_r2()))[0] == "VOID"


def test_r2_ssh_unreachable_is_skip(tmp_path: Path) -> None:
    status, _ = _r2(tmp_path, "", r2_rc=255)
    assert status == "SKIP"


def test_r2_psql_error_is_fail_with_its_text(tmp_path: Path) -> None:
    status, detail = _r2(
        tmp_path, "", r2_rc=3, r2_err='psql:<stdin>:31: ERROR:  column "x" does not exist\n'
    )
    assert status == "FAIL" and "rc=3" in detail and "does not exist" in detail


@pytest.mark.parametrize(
    ("r2d", "status", "text"),
    [
        ((5, 1, 0, 0), "VOID", "R2d FAIL: 4 of 5"),
        ((60, 60, 0, 0), "PASS", "R2d pass: 60/60"),
        ((59, 59, 0, 0), "VOID", "R2d UNMEASURED"),
        ((60, 59, 0, 0), "VOID", "R2d FAIL: 1 of 60"),  # one disagreement fails
        ((61, 60, 0, 1), "VOID", "R2d UNMEASURED"),  # ambiguous: reported, not judged
        ((61, 59, 1, 0), "VOID", "R2d FAIL: at least 1 of 61"),
        ((0, 0, 0, 0), "VOID", "R2d UNMEASURED"),
    ],
)
def test_r2d_voids_scalar_metrics(tmp_path: Path, r2d: tuple, status: str, text: str) -> None:
    got, detail = _r2d(tmp_path, _clean_r2(r2d=r2d))
    assert got == status and text in detail, detail
    if status == "PASS":
        assert "MANUAL:" in detail


def test_r2d_gates_scalar_metrics_not_r2(tmp_path: Path) -> None:
    csv = _clean_r2(r2d=(5, 1, 0, 0))
    assert _r2d(tmp_path, csv)[0] == "VOID"
    assert _r2(tmp_path, csv)[0] == "PASS"


def test_r2_is_not_instrumented_outside_weather(tmp_path: Path) -> None:
    for d in _DOMAINS[1:]:
        assert _r(tmp_path, "R2", d, "check_r2")[0] == "NOT INSTRUMENTED"


# --------------------------------------------------------------------------
# R1 classification, through the real r1_classify / check_r1
# --------------------------------------------------------------------------


def _r1_line(**kw) -> str:
    rep = {
        "expected_rows": 10,
        "state_counts": {"agree": 10},
        "capture_age_hours": 1.0,
        "capture_age_unmeasurable": False,
        "domain": "weather",
    } | kw
    return json.dumps(rep)


def _r1(tmp_path: Path, line: str) -> tuple[str, str]:
    return _r(tmp_path, "R1", "weather", f"r1_classify weather {json.dumps(line)}")


def test_r1_passes_at_full_coverage_and_fresh_capture(tmp_path: Path) -> None:
    status, detail = _r1(tmp_path, _r1_line())
    assert status == "PASS" and "10/10" in detail and "threshold 100%" in detail


@pytest.mark.parametrize(
    "state",
    [
        "missing:no_capture",
        "missing:fetch_error",
        "missing:unverifiable_attachment",
        "missing:venue_reported_no_verdict",
        "inherited_but_unverifiable",
    ],
)
def test_one_uncovered_row_is_below_coverage(tmp_path: Path, state: str) -> None:
    status, detail = _r1(tmp_path, _r1_line(state_counts={"agree": 9, state: 1}))
    assert status == "NOT INSTRUMENTED" and "9/10" in detail


@pytest.mark.parametrize(
    "state", ["unreadable_verdict", "captures_contradict", "our_outcome_is_null"]
)
def test_a_present_but_bad_determination_is_r2s_problem_not_r1s(tmp_path: Path, state: str) -> None:
    """Must SURVIVE: these rows HAVE a determination. Counting them against R1
    would label an R2 defect as a coverage failure."""
    status, _ = _r1(tmp_path, _r1_line(state_counts={"agree": 9, state: 1}))
    assert status == "PASS"


def test_no_settled_rows_is_not_instrumented(tmp_path: Path) -> None:
    status, _ = _r1(tmp_path, _r1_line(expected_rows=0, state_counts={}))
    assert status == "NOT INSTRUMENTED"


@pytest.mark.parametrize(("age", "status"), [(48.0, "PASS"), (48.1, "FAIL"), (0.0, "PASS")])
def test_capture_age_limit_is_48h_inclusive(tmp_path: Path, age: float, status: str) -> None:
    got, detail = _r1(tmp_path, _r1_line(capture_age_hours=age))
    assert got == status, detail


@pytest.mark.parametrize(
    "kw",
    [{"capture_age_unmeasurable": True}, {"capture_age_hours": None}],
)
def test_unmeasurable_capture_age_fails(tmp_path: Path, kw: dict) -> None:
    status, detail = _r1(tmp_path, _r1_line(**kw))
    assert status == "FAIL" and "unmeasurable" in detail


@pytest.mark.parametrize(
    "line",
    [
        "",
        json.dumps({"domain": "weather", "error": "no JSON report (Expecting value)"}),
        json.dumps({"domain": "weather", "expected_rows": "4096", "state_counts": {}}),
        json.dumps({"domain": "weather", "expected_rows": 4, "state_counts": []}),
        # counts that reconcile only by being non-integer or negative
        json.dumps(
            {
                "domain": "weather",
                "expected_rows": 10,
                "capture_age_hours": 1.0,
                "state_counts": {"agree": 9.5, "mismatch": 0.5},
            }
        ),
        json.dumps(
            {
                "domain": "weather",
                "expected_rows": 10,
                "capture_age_hours": 1.0,
                "state_counts": {"agree": 12, "mismatch": -2},
            }
        ),
    ],
)
def test_a_missing_or_malformed_report_fails(tmp_path: Path, line: str) -> None:
    assert _r1(tmp_path, line)[0] == "FAIL"


def test_a_renamed_uncovered_state_cannot_pass(tmp_path: Path) -> None:
    """#2327 r1: the uncovered states are read by name with `// 0` (the check's
    Counter omits zero states), so a state the check RENAMED would count 0 and
    R1 would pass. Any key outside the known vocabulary is an unknown shape."""
    line = _r1_line(state_counts={"agree": 9, "missing:no_capture_v2": 1})
    status, detail = _r1(tmp_path, line)
    assert status == "FAIL" and "unknown shape" in detail and "missing:no_capture_v2" in detail


@pytest.mark.parametrize("counts", [{"agree": 8}, {"agree": 11}, {"agree": 9, "mismatch": 2}])
def test_state_counts_must_reconcile_to_the_settled_rows(tmp_path: Path, counts: dict) -> None:
    """#2327 r1: every settled row lands in exactly one state, so the counts sum
    to expected_rows; anything else means the report is not what R1 assumes."""
    status, detail = _r1(tmp_path, _r1_line(expected_rows=10, state_counts=counts))
    assert status == "FAIL" and "do not reconcile" in detail


def test_every_known_state_is_accepted(tmp_path: Path) -> None:
    """Must SURVIVE: the seven states that HAVE a determination (the five uncovered
    ones are exercised above), reconciled and with none uncovered → PASS."""
    counts = {
        "agree": 1,
        "mismatch": 1,
        "unreadable_verdict": 1,
        "captures_contradict": 1,
        "our_outcome_is_null": 1,
        "inherited_from_venue": 1,
        "inherited_but_disagrees": 1,
    }
    status, detail = _r1(tmp_path, _r1_line(expected_rows=7, state_counts=counts))
    assert status == "PASS", detail


@pytest.mark.parametrize("age", [-0.1, -30.0])
def test_a_negative_capture_age_is_unmeasurable_not_fresh(tmp_path: Path, age: float) -> None:
    status, detail = _r1(tmp_path, _r1_line(capture_age_hours=age))
    assert status == "FAIL" and "unmeasurable" in detail


def test_the_state_vocabulary_mirrors_the_check(tmp_path: Path) -> None:
    """The scorecard's mirror of the check's row states must equal the check's
    own: every failing state plus the two passing ones (agree, inherited)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_determination_agreement", _REPO / "scripts" / "check_determination_agreement.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # its dataclasses resolve their module by name
    spec.loader.exec_module(mod)
    theirs = set(mod._FAILING_STATES) | {mod.AGREE, mod.INHERITED}
    ours = set(json.loads(_sourced(tmp_path, 'printf "%s" "$R1_KNOWN_STATES"')))
    assert ours == theirs
    uncovered = set(json.loads(_sourced(tmp_path, 'printf "%s" "$R1_UNCOVERED_STATES"')))
    assert uncovered <= ours


def test_check_r1_fails_a_domain_the_probe_did_not_answer_for(tmp_path: Path) -> None:
    partial = "".join(line + "\n" for line in PROD_R1.splitlines() if '"nfl"' not in line)
    assert _r(tmp_path, "R1", "nfl", "check_r1", r1=partial)[0] == "FAIL"
    assert _r(tmp_path, "R1", "weather", "check_r1", r1=partial)[0] == "PASS"


# #2393 round 1 (F1): a finalized last-fair-price capture must not turn R1 red. The real
# agreement check runs end to end (its own SQL constants answered by a fake db), its JSON
# goes through the probe's own key filter (r1_probe_script's ``keep``), and the real
# r1_classify reads it.


def _agreement_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_determination_agreement", _REPO / "scripts" / "check_determination_agreement.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # its dataclasses resolve their module by name
    spec.loader.exec_module(mod)
    return mod


def _r1_probe_line_through_main(
    monkeypatch, tmp_path: Path, *, with_scalar: bool, review: str = "none"
):
    from datetime import UTC, datetime, timedelta

    mod = _agreement_module()
    now = datetime(2026, 10, 1, 12, tzinfo=UTC)

    def cap(ticker, result, did, status="finalized", hours_ago=2.0):
        return {
            "determination_id": did, "requested_ticker": ticker, "venue_ticker": ticker,
            "venue_result": result, "venue_status": status, "attachment": "confirmed",
            "fetched_at": now - timedelta(hours=hours_ago), "http_status": 200,
            "fetch_error": None,
        }  # fmt: skip

    def row(cid, outcome, pid):
        return {
            "prediction_id": pid, "contract_id": cid, "model_id": "m", "model_version": "1",
            "outcome": outcome, "settled_at": now - timedelta(hours=3),
            "settle_reason": "forecast", "quarantined": False, "quarantine_reason": None,
        }  # fmt: skip

    ledger = [
        row("KXHIGHMIA-26SEP29-B76.5", False, "p1"),
        row("KXHIGHMIA-26SEP29-B78.5", True, "p2"),
        row("KXHIGHCHI-26SEP29-B70.5", False, "p3"),
        row("KXHIGHCHI-26SEP29-B72.5", True, "p4"),
    ]
    joined = [
        cap("KXHIGHMIA-26SEP29-B76.5", "no", "d1"),
        cap("KXHIGHMIA-26SEP29-B78.5", "yes", "d2"),
        cap("KXHIGHCHI-26SEP29-B70.5", "no", "d3"),
        cap("KXHIGHCHI-26SEP29-B72.5", "yes", "d4"),
    ]
    if review != "none":
        # #2394 G1: the venue reviews B78.5 an hour after finalizing it YES (the review
        # capture's result is ''); "released" adds a finalized YES half an hour later.
        joined.append(cap("KXHIGHMIA-26SEP29-B78.5", "", "r1", status="disputed", hours_ago=1))
        if review == "released":
            joined.append(cap("KXHIGHMIA-26SEP29-B78.5", "yes", "r2", hours_ago=0.5))
        if review == "released-empty":
            # round 2 H1: the committee finalized with an EMPTY result after the review.
            joined.append(cap("KXHIGHMIA-26SEP29-B78.5", "", "r2", hours_ago=0.5))
    freshness = list(joined)
    if with_scalar:
        # A last-fair-price cell: its record-only row is excluded (never settled), so only
        # the domain-wide freshness read sees its capture.
        freshness.append(cap("KXHIGHNY-26SEP29-B80.5", "scalar", "d5"))

    class _Db:
        def fetch_all_dicts(self, sql, params=None):
            if sql is mod._LEDGER_SQL:
                return [dict(r) for r in ledger]
            if sql is mod._DETERMINATION_SQL:
                return [dict(d) for d in joined if d["requested_ticker"] in params[0]]
            if sql is mod._FRESHNESS_SQL:
                return [dict(d) for d in freshness]
            if sql is mod._VENUE_SETTLED_SQL:
                return []
            raise AssertionError(sql)

    import sibyl.db as sibyl_db

    monkeypatch.setattr(sibyl_db, "get_db", lambda: _Db())
    monkeypatch.setattr(mod, "_utcnow", lambda: now)
    out = tmp_path / "r1.json"
    mod.main(["--domain", "weather", "--since-hours", "720", "--json", str(out)])
    report = json.loads(out.read_text())
    keep = ("expected_rows", "state_counts", "capture_age_hours", "capture_age_unmeasurable")
    script_keep = (
        'keep = ("expected_rows", "state_counts", "capture_age_hours", "capture_age_unmeasurable")'
    )
    assert script_keep in _SCRIPT.read_text(), "the R1 probe's key filter moved"
    assert script_keep == "keep = " + json.dumps(list(keep)).replace("[", "(").replace("]", ")")
    return json.dumps(dict({k: report.get(k) for k in keep}, domain="weather")), report


@pytest.mark.parametrize("with_scalar", [False, True], ids=["control", "scalar-capture"])
def test_a_finalized_scalar_capture_keeps_r1_passing(monkeypatch, tmp_path, with_scalar):
    line, report = _r1_probe_line_through_main(monkeypatch, tmp_path, with_scalar=with_scalar)
    assert report["verdict"] == "PASS", report["reasons"]
    assert sum(report["state_counts"].values()) == report["expected_rows"] == 4
    assert report["venue_settled_scalar"] == (1 if with_scalar else 0)
    status, detail = _r1(tmp_path, line)
    assert status == "PASS", (status, detail, line)


def test_check_r1_with_no_probe_output_is_skip(tmp_path: Path) -> None:
    assert _r(tmp_path, "R1", "weather", "check_r1", r1="")[0] == "SKIP"


def test_check_r1_survives_a_garbage_line(tmp_path: Path) -> None:
    noisy = "Warning: something on stdout\n" + PROD_R1
    assert _r(tmp_path, "R1", "weather", "check_r1", r1=noisy)[0] == "PASS"


# --------------------------------------------------------------------------
# ANCHOR and the verdict, through the real main() with stubbed inputs
# --------------------------------------------------------------------------

# M1–M4 and M6–M9 are stubbed (their own logic is covered elsewhere). M5 is NOT:
# its anchored-domain evaluation is the thing under test, so the real check_m5
# reads a synthetic measurement-health report through the fake ssh.
_STUB_M = "\n".join(
    [f"check_m{i}() {{ record M{i} ${{M{i}:-PASS}} stub; }}" for i in (1, 2, 3, 4, 6, 8, 9)]
    + [
        "check_m7() { record C8 ${C8:-PASS} stub; record C10 ${C10:-PASS} stub;"
        " record C11 ${C11:-PASS} stub; }"
    ]
)


def _mh(statuses: dict[str, str] | None = None, *, default: str = "pass", **extra) -> str:
    """A measurement-health report: one series entry per domain (default: all
    nine domains `pass`), overridable per domain; `extra` merges top-level keys."""
    per = {d: default for d in _DOMAINS} | (statuses or {})
    rep = {
        "status": "pass",
        "series": [{"domain": d, "status": s} for d, s in per.items() if s is not None],
        "coverage": [],
        "bracket_coherence": [],
        "unscored_ledger_domains": [],
        "producer_liveness": [{"producer": "iron_condor", "status": "warn"}],
        "degraded": False,
        "errors": [],
    } | extra
    return json.dumps(rep)


def _main(
    tmp_path: Path,
    statuses: dict[tuple[str, str], str],
    m: dict | None = None,
    default: str = "NOT INSTRUMENTED",
    mh: str | None = None,
) -> tuple[int, dict, str]:
    """Run the real main() with R statuses injected and M1–M4/M6–M9 stubbed."""
    puts = [
        f'r_put {c} {d} "{statuses.get((c, d), default)}" "stub {c} {d}"'
        for d in _DOMAINS
        for c in ("R1", "R2", "R3", "R4")
    ]
    env_m = " ".join(f"{k}={v}" for k, v in (m or {}).items())
    snippet = "\n".join(
        [
            "check_r1() { :; }; check_r2() { :; }; check_r3() { :; }; check_r4() { :; }",
            _STUB_M,
            *puts,
            f'{env_m + " " if env_m else ""}main; echo "rc=$?"',
        ]
    )
    out = _sourced(tmp_path, snippet, mh=_mh() if mh is None else mh)
    rc = int(re.search(r"^rc=(\d+)$", out, re.M).group(1))
    return rc, _rows(out), out


def _anchored(*domains: str) -> dict[tuple[str, str], str]:
    return {(c, d): "PASS" for d in domains for c in ("R1", "R2", "R3", "R4")}


def _verdict(out: str) -> str:
    return next(line for line in out.splitlines() if line.startswith("VERDICT:"))


def test_anchor_passes_on_one_domain_with_r1_to_r4_pass(tmp_path: Path) -> None:
    _, rows, _ = _main(tmp_path, _anchored("weather"))
    assert rows["ANCHOR"][0] == "PASS" and "anchored (R1–R4 PASS): weather" in rows["ANCHOR"][1]


@pytest.mark.parametrize("crit", ["R1", "R2", "R3", "R4"])
def test_any_one_r_criterion_short_blocks_the_anchor(tmp_path: Path, crit: str) -> None:
    statuses = _anchored("weather") | {(crit, "weather"): "FAIL"}
    _, rows, _ = _main(tmp_path, statuses)
    assert rows["ANCHOR"][0] == "FAIL"
    assert f"weather: {crit} FAIL" in rows["ANCHOR"][1]


def test_an_unverifiable_r_criterion_makes_anchor_skip_not_fail(tmp_path: Path) -> None:
    statuses = _anchored("weather") | {("R2", "weather"): "SKIP"}
    _, rows, _ = _main(tmp_path, statuses)
    assert rows["ANCHOR"][0] == "SKIP"


def test_another_anchored_domain_does_not_satisfy_the_release(tmp_path: Path) -> None:
    """nfl anchored, every M measures PASS — still NOT READY: v1.1.1 is bound to
    weather, so ANCHOR FAILs and M1–M5 read VOID. M6–M9 (unbound) pass."""
    rc, rows, out = _main(tmp_path, _anchored("nfl"))
    assert rc == 1
    assert rows["ANCHOR"][0] == "FAIL", rows["ANCHOR"]
    assert "v1.1.1 needs R1–R4 PASS on weather" in rows["ANCHOR"][1]
    assert rows["ANCHOR"][1].endswith("anchored (R1–R4 PASS): nfl")
    for m in ("M1", "M2", "M3", "M4", "M5"):
        assert rows[m][0] == "VOID", (m, rows[m])
    assert rows["M6"] == ("PASS", "stub")
    assert _verdict(out).startswith(
        "VERDICT: NOT READY — 1 gate(s) FAIL, 0 unverifiable, 5 M-criteria VOID "
        "(M1 VOID: weather not anchored; M2 VOID: weather not anchored; M3 VOID: weather not "
        "anchored; M4 VOID: weather not anchored; M5 VOID: weather not anchored)"
    )
    assert "READY — all verifiable" not in out


def test_void_outranks_incomplete(tmp_path: Path) -> None:
    """A VOID criterion is unmet, not unverifiable: NOT READY even with SKIPs."""
    rc, _, out = _main(tmp_path, _anchored("nfl"), m={"M6": "SKIP"})
    assert rc == 1 and "VERDICT: NOT READY" in out


def test_ready_on_the_release_domain_alone(tmp_path: Path) -> None:
    """Anchoring weather alone is enough for v1.1.1: M1–M5 read weather, and no
    other domain has to anchor (ADR-026 Amendment 2026-09-26)."""
    rc, rows, out = _main(tmp_path, _anchored("weather"))
    for m in ("M1", "M2", "M3", "M4"):
        assert rows[m] == ("PASS", "stub"), (m, rows[m])
    assert rows["M5"] == ("PASS", "weather=pass (no failing invariant)")
    assert rows["ANCHOR"][0] == "PASS"
    assert rc == 0 and "VERDICT: READY" in out


def test_ready_with_every_domain_anchored(tmp_path: Path) -> None:
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS))
    assert rc == 0 and "VERDICT: READY" in out
    # No COUNTED row is VOID; the per-domain rows (M5/nfl, M1/options) are listings.
    assert all(s != "VOID" for g, (s, _) in rows.items() if "/" not in g)


def test_ready_with_the_adr_sanctioned_m5_warn(tmp_path: Path) -> None:
    """ADR-026 M5: "warn → WARN row, non-blocking" — READY, exit 0."""
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS), mh=_mh({"weather": "warn"}))
    assert rows["M5"][0] == "WARN"
    assert rc == 0 and _verdict(out) == "VERDICT: READY — all verifiable gates green"


def test_ready_with_the_adr_sanctioned_m6_dev_warn(tmp_path: Path) -> None:
    """ADR-026 M6: "a -dev version WARNs pre-cut" — READY, exit 0."""
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS), m={"M6": "WARN"})
    assert rows["M6"][0] == "WARN"
    assert rc == 0 and _verdict(out) == "VERDICT: READY — all verifiable gates green"


def test_an_m_fail_on_an_anchored_domain_counts(tmp_path: Path) -> None:
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS), m={"M4": "FAIL"})
    assert rows["M4"][0] == "FAIL" and rc == 1
    assert "VERDICT: NOT READY — 1 gate(s) FAIL" in out


@pytest.mark.parametrize("m", ["M1", "M2", "M3", "M4", "M6", "C8", "C10", "C11", "M8", "M9"])
def test_a_skip_never_counts_as_a_pass(tmp_path: Path, m: str) -> None:
    """Everything else green, one M/C row unverifiable: not READY, nonzero exit,
    and the row is counted as unverifiable (INCOMPLETE — the scorecard's
    existing verdict for "no FAILs, but SKIPs"; the board ceiling is SKIP)."""
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS), m={m: "SKIP"})
    assert rows[m][0] == "SKIP"
    assert rc == 2
    assert _verdict(out) == "VERDICT: INCOMPLETE — no FAILs, but 1 gate(s) unverifiable"
    assert "VERDICT: READY" not in out


@pytest.mark.parametrize(
    "mh",
    [
        _mh(degraded=True, errors=["series read failed"]),
        _mh({"weather": None}),  # an anchored domain the report does not cover
    ],
)
def test_an_m5_skip_never_counts_as_a_pass(tmp_path: Path, mh: str) -> None:
    rc, rows, out = _main(tmp_path, _anchored(*_DOMAINS), mh=mh)
    assert rows["M5"][0] == "SKIP"
    assert rc == 2
    assert _verdict(out) == "VERDICT: INCOMPLETE — no FAILs, but 1 gate(s) unverifiable"


def test_a_red_r_row_on_an_unanchored_domain_is_not_counted(tmp_path: Path) -> None:
    """v1.1 ships on ONE anchored domain: nfl's R1 FAIL is ANCHOR's input, not a
    gate of its own."""
    statuses = _anchored("weather") | {("R1", "nfl"): "FAIL"}
    rc, rows, out = _main(tmp_path, statuses)
    assert rows["R1/nfl"][0] == "FAIL"
    assert rc == 0 and _verdict(out) == "VERDICT: READY — all verifiable gates green"


def test_unbound_m_rows_never_go_void(tmp_path: Path) -> None:
    """M6–M9 are release hygiene: they read no domain's data, so with NO domain
    anchored they still gate normally. M3 reads weather's K chain now, so it is
    bound (tau's ruling) and goes VOID with the rest."""
    _, rows, _ = _main(tmp_path, {})
    for m in ("M6", "C8", "C10", "C11", "M8", "M9"):
        assert rows[m] == ("PASS", "stub"), (m, rows[m])
    assert rows["M3"][0] == "VOID"
    assert rows["ANCHOR"][0] == "FAIL"


# --------------------------------------------------------------------------
# M5 on the anchored domains (tau's clarification of the READY ruling)
# --------------------------------------------------------------------------


def _m5(tmp_path: Path, anchored: tuple[str, ...], mh: str) -> tuple[dict, str]:
    rc, rows, out = _main(tmp_path, _anchored(*anchored), mh=mh)
    return rows, out


def test_m5_passes_on_the_release_domain_while_another_one_fails(tmp_path: Path) -> None:
    rows, out = _m5(tmp_path, ("weather",), _mh({"mlb": "fail"}))
    assert rows["M5"][0] == "PASS", rows["M5"]
    assert rows["M5/mlb"][0] == "VOID" and rows["M5/mlb"][1].startswith(
        "measured fail — not gating"
    )
    assert _verdict(out) == "VERDICT: READY — all verifiable gates green"


def test_m5_fails_when_the_anchored_domain_fails(tmp_path: Path) -> None:
    rows, out = _m5(tmp_path, ("weather",), _mh({"weather": "fail"}))
    assert rows["M5"][0] == "FAIL" and "weather=fail" in rows["M5"][1]
    assert rows["M5/weather"] == ("FAIL", "measured fail — folded into M5")
    assert "1 gate(s) FAIL" in _verdict(out)


def test_m5_reads_the_release_domain_only_even_when_another_is_anchored(tmp_path: Path) -> None:
    """tau's ruling (2026-09-26): M5 on the release's domain only. An anchored
    mlb failing is listed, not folded."""
    rows, _ = _m5(tmp_path, ("weather", "mlb"), _mh({"mlb": "fail"}))
    assert rows["M5"] == ("PASS", "weather=pass (no failing invariant)")
    assert rows["M5/mlb"][0] == "VOID" and "M5 is bound to weather" in rows["M5/mlb"][1]


@pytest.mark.parametrize(("status", "row"), [("warn", "WARN"), ("info", "PASS"), ("pass", "PASS")])
def test_m5_maps_the_report_statuses(tmp_path: Path, status: str, row: str) -> None:
    rows, _ = _m5(tmp_path, ("weather",), _mh({"weather": status}))
    assert rows["M5"][0] == row


def test_m5_folds_every_section_of_the_report(tmp_path: Path) -> None:
    """series pass, but coverage warns → WARN; a bracket-coherence fail → FAIL."""
    mh = _mh(coverage=[{"domain": "weather", "status": "warn"}])
    assert _m5(tmp_path, ("weather",), mh)[0]["M5"][0] == "WARN"
    mh = _mh(bracket_coherence=[{"domain": "weather", "status": "fail"}])
    assert _m5(tmp_path, ("weather",), mh)[0]["M5"][0] == "FAIL"


def test_m5_an_unscored_anchored_domain_is_info(tmp_path: Path) -> None:
    mh = _mh({"weather": None}, unscored_ledger_domains=[{"domain": "weather", "settled_rows": 3}])
    rows, _ = _m5(tmp_path, ("weather",), mh)
    assert rows["M5"][0] == "PASS" and "weather=info" in rows["M5"][1]
    # The anchored domain's own listed row maps info the same way.
    assert rows["M5/weather"] == ("PASS", "measured info — folded into M5")


def test_m5_producer_liveness_does_not_gate(tmp_path: Path) -> None:
    mh = _mh(producer_liveness=[{"producer": "iron_condor", "status": "fail"}])
    assert _m5(tmp_path, ("weather",), mh)[0]["M5"][0] == "PASS"


@pytest.mark.parametrize(
    ("mh", "text"),
    [
        (_mh(degraded=True, errors=["series read failed"]), "degraded"),
        (_mh({"weather": None}), "no measurement-health entry for weather"),
        (_mh({"weather": "bogus"}), "unrecognised measurement-health status"),
        ("", "unreachable/unparseable"),
        ("{not json", "unreachable/unparseable"),
    ],
)
def test_m5_cannot_attest_an_anchored_domain(tmp_path: Path, mh: str, text: str) -> None:
    rows, _ = _m5(tmp_path, ("weather",), mh)
    assert rows["M5"][0] == "SKIP" and text in rows["M5"][1], rows["M5"]


def test_m5_an_unknown_status_sticks_even_after_a_known_one(tmp_path: Path) -> None:
    mh = _mh({"weather": "bogus"}, coverage=[{"domain": "weather", "status": "pass"}])
    assert _m5(tmp_path, ("weather",), mh)[0]["M5"][0] == "SKIP"


def test_m5_is_void_while_the_release_domain_is_unanchored(tmp_path: Path) -> None:
    rc, rows, out = _main(tmp_path, _anchored("mlb"), mh=_mh({"weather": "fail"}))
    assert rows["M5"][0] == "VOID" and "bound to weather, which is not anchored" in rows["M5"][1]
    assert rows["M5"][1].endswith("Diagnostic only, not a verdict: FAIL — weather=fail")
    assert "M5 VOID: weather not anchored" in _verdict(out)


def test_m5_reads_a_report_wrapper(tmp_path: Path) -> None:
    mh = json.dumps({"report": json.loads(_mh({"weather": "warn"}))})
    assert _m5(tmp_path, ("weather",), mh)[0]["M5"][0] == "WARN"


def test_m5_on_the_production_report(tmp_path: Path) -> None:
    """Weather anchored on the 22:38Z report: series warn + coverage pass → WARN;
    mlb and economics fail there, and must not gate."""
    rows, out = _m5(tmp_path, ("weather",), PROD_MH)
    assert rows["M5"][0] == "WARN" and "weather=warn" in rows["M5"][1]
    assert rows["M5/mlb"][0] == "VOID" and rows["M5/economics"][0] == "VOID"


# --------------------------------------------------------------------------
# R2 PARITY (RSI PR-3b): the Python classifier the paired gate's G6 reads
# (sibyl.research.weather_r2) and the real check_r2 agree on every status
# --------------------------------------------------------------------------


def _without_section(csv: str, label: str) -> str:
    """The CSV with one result set (its header and rows) removed."""
    out, skip = [], False
    for line in csv.splitlines():
        if line.startswith("c,"):
            skip = line.split(",")[1] == label
        if not skip:
            out.append(line)
    return "\n".join(out) + "\n"


_R2B_CASES = [(0, 0), (0, 1), (1, 1), (2, 1), (1, 0), (2, 0), (3, 2)]
_PARITY = [
    ("clean", _clean_r2()),
    ("production capture", PROD_R2),
    ("floor 60/7", _clean_r2(events=60, dates=7, r2b=[("all inherited", 1, 1, 60, 0)])),
    ("floor 59/7", _clean_r2(events=59, dates=7, r2b=[("all inherited", 1, 1, 59, 0)])),
    ("floor 60/6", _clean_r2(events=60, dates=6, r2b=[("all inherited", 1, 1, 60, 0)])),
    ("floor 0/0", _clean_r2(events=0, dates=0, r2b=[("all inherited", 1, 1, 0, 0)])),
    *[
        (f"R2a {c}", _clean_r2(r2a={c: 1}))
        for c in ("unverifiable", "contradicted", "unreadable", "null_outcome", "copy_mismatch")
    ],
    ("R2a quarantine is informational", _clean_r2(r2a={"of_which_quarantined": 40})),
    *[
        (f"R2c {c}", _clean_r2(r2c={c: 1}))
        for c in ("mismatched", "no_usable_capture", "contradicted", "unreadable", "null_outcome")
    ],
    (
        "R2c not applicable",
        _clean_r2(r2c={"derived_rows": 0, "compared": 0}, r2b=[("all inherited", 1, 1, 155, 0)]),
    ),
    *[
        (
            f"R2b our={o} venue={v}",
            _clean_r2(r2b=[("all inherited", 1, 1, 100, 0), ("some derived", o, v, 55, 0)]),
        )
        for o, v in _R2B_CASES
    ],
    ("R2b and floor disagree", _clean_r2(r2b=[("all inherited", 1, 1, 10, 0)])),
    # Round 1 (T9): each bound from both sides. One failing event is a FAIL (zero: clean).
    ("R2b one failing event", _clean_r2(r2b=[("all inherited", 1, 1, 154, 0), ("some derived", 2, 1, 1, 0)])),
    # One derived row: judged, not "not applicable" (zero rows: the case above).
    ("R2c one derived row mismatched", _clean_r2(r2c={"derived_rows": 1, "compared": 1, "mismatched": 1})),
    ("R2c one derived row agreeing", _clean_r2(r2c={"derived_rows": 1, "compared": 1, "mismatched": 0})),
    ("unparseable: a malformed floor row", _clean_r2().replace("floor,155,22", "floor,155x,22")),
    ("unparseable: a floor row short a column", _clean_r2().replace("floor,155,22", "floor,155")),
    ("unparseable: two floor rows", _clean_r2().replace("floor,155,22\n", "floor,155,22\nfloor,155,22\n")),
    ("unparseable: no R2d section", _without_section(_clean_r2(), "events_with_venue_scalar")),
    ("unparseable: no R2c", _without_section(_clean_r2(), "derived_rows")),
    ("unparseable: no floor", _without_section(_clean_r2(), "fully_settled_events")),
    ("unparseable: a second floor", _clean_r2() + "c,fully_settled_events,settle_dates\nfloor,1,1\n"),
    (
        "unparseable: R2b without venue_yes",
        _clean_r2().replace("c,population,our_yes,venue_yes,events", "c,population,our_yes,venue,events"),
    ),
    ("unparseable: a non-numeric count", _clean_r2().replace("R2a,2018,", "R2a,x2018,")),
    ("empty", ""),
]  # fmt: skip


@pytest.mark.parametrize(("name", "csv"), _PARITY, ids=[n for n, _ in _PARITY])
def test_the_python_r2_classifier_agrees_with_check_r2(tmp_path: Path, name: str, csv: str) -> None:
    """PARITY (DESIGN §4): the same CSV through the real bash ``check_r2`` and through
    ``weather_r2.parse_r2_csv`` + ``classify_r2`` gives the same ``R2/weather`` status:
    pass, each sub-FAIL, the floor at 59/60 events and 6/7 dates, the R2b/floor mismatch,
    and every unparseable shape (FAIL on both; the gate treats that as UNMEASURED)."""
    from sibyl.research.weather_r2 import classify_r2, parse_r2_csv

    bash_status, detail = _r2(tmp_path, csv)
    py_status, py_detail, parsed = classify_r2(parse_r2_csv(csv))
    assert py_status == bash_status, (name, detail, py_detail)
    assert parsed is (not name.startswith(("unparseable", "empty")))


def _with_unparseable(csv: str, n: int) -> str:
    """The guarded R2 SQL's CSV (tau's ruling 2026-10-02): its R2d result set carries
    ``venue_scalar_unparseable`` as its LAST column, the prose expiration_values the cast
    no longer reads."""
    head = "c,events_with_venue_scalar,equal_at_whole_units,no_realized_value,ambiguous\n"
    i = csv.index(head)
    row, tail = csv[i + len(head) :].split("\n", 1)
    assert row.startswith("R2d,"), row
    return f"{csv[:i]}{head[:-1]},venue_scalar_unparseable\n{row},{n}\n{tail}"


@pytest.mark.parametrize("n", [0, 1, 7])
@pytest.mark.parametrize(
    "base",
    [
        lambda: PROD_R2,
        lambda: _clean_r2(),
        lambda: _clean_r2(r2d=(60, 60, 0, 0)),
        lambda: _clean_r2(r2d=(60, 59, 0, 0)),
    ],
    ids=["production-capture", "r2-pass-r2d-unmeasured", "r2d-pass", "r2d-fail"],
)
def test_an_appended_unparseable_count_never_moves_a_scorecard_status(
    tmp_path: Path, base, n: int
) -> None:
    """Every parser of the R2 output tolerates the appended key, and the count is
    INFORMATIONAL (tau's ruling): through the REAL bash ``check_r2`` (which reads by
    column name, ``r2_parse_csv``) and through ``weather_r2.parse_r2_csv`` +
    ``classify_r2``, R2/weather and R2d/weather (status AND detail) are identical with
    ``venue_scalar_unparseable`` at 0, 1 or 7 and without the column at all. The key
    itself is parsed, by name."""
    from sibyl.research.weather_r2 import classify_r2, parse_r2_csv

    csv = base()
    guarded = _with_unparseable(csv, n)
    assert _r2(tmp_path, guarded) == _r2(tmp_path, csv)
    assert _r2d(tmp_path, guarded) == _r2d(tmp_path, csv)
    assert classify_r2(parse_r2_csv(guarded)) == classify_r2(parse_r2_csv(csv))
    assert parse_r2_csv(guarded)["R2d_venue_scalar_unparseable"] == str(n)


def test_the_parity_cases_cover_both_statuses() -> None:
    from sibyl.research.weather_r2 import classify_r2, parse_r2_csv

    statuses = {classify_r2(parse_r2_csv(csv))[0] for _, csv in _PARITY}
    assert statuses == {"PASS", "FAIL"}


def test_the_r2_command_has_one_definition(tmp_path: Path) -> None:
    """The scorecard and the weekly round run ONE command (never a second hardcoded
    copy): the scorecard's R2_PSQL is the shared file's line, and neither source
    carries the command text itself."""
    shared = (_REPO / "scripts" / "r2_weather_psql.cmd").read_text().rstrip("\n")
    assert shared.startswith("docker exec -i sibyl-db-1 psql ")
    assert "SET default_transaction_read_only = on" in shared
    assert _sourced(tmp_path, 'printf "%s" "$R2_PSQL"') == shared
    for src in (_SCRIPT, _REPO / "src" / "sibyl" / "research" / "weather_r2.py"):
        assert "psql -U sibyl -d sibyl" not in src.read_text(), src


def test_a_missing_r2_command_fails_r2(tmp_path: Path) -> None:
    status, detail = _r(tmp_path, "R2", "weather", 'R2_PSQL=""; check_r2')
    assert status == "FAIL" and "r2_weather_psql.cmd is missing or empty" in detail


@pytest.mark.parametrize(
    ("review", "r1", "verdict"),
    [
        ("none", "PASS", "PASS"),
        ("open", "NOT INSTRUMENTED", "FAIL"),
        ("released", "PASS", "PASS"),
        ("released-empty", "NOT INSTRUMENTED", "FAIL"),
    ],
)
def test_a_market_under_outcome_review_is_uncovered_through_the_real_report(
    monkeypatch, tmp_path, review, r1, verdict
):
    """#2394 panel R1 G1: the real agreement check (its own SQL answered by a fake db),
    its JSON through the probe's own key filter, and the real r1_classify. A market the
    venue reviewed after finalizing is ``venue_under_review``: the report FAILs naming it,
    the counts still reconcile, and R1 counts the row UNCOVERED. A later finalized capture
    releases it (CONTROL), and no review is the baseline (CONTROL)."""
    line, report = _r1_probe_line_through_main(
        monkeypatch, tmp_path, with_scalar=False, review=review
    )
    assert report["verdict"] == verdict, report["reasons"]
    assert sum(report["state_counts"].values()) == report["expected_rows"] == 4
    assert report["state_counts"].get("venue_under_review", 0) == (review == "open")
    # round 2 H1: released by an EMPTY finalization the row has no verdict, never the
    # pre-review YES: the check's own verdict FAILs on it. Round 3 (R3-REG-1): it is named
    # apart from an unreadable verdict, and R1 counts it UNCOVERED like an open review (no
    # determination of record exists after the review).
    assert report["state_counts"].get("venue_review_released_no_verdict", 0) == (
        review == "released-empty"
    )
    assert report["state_counts"].get("unreadable_verdict", 0) == 0
    assert report["state_counts"].get("agree", 0) == (
        3 if review in ("open", "released-empty") else 4
    )
    status, detail = _r1(tmp_path, line)
    assert status == r1, (status, detail, line)
    if review in ("open", "released-empty"):
        assert "3/4 settled rows" in detail
