"""ADR-026 v1.1.1 (weather) on the v1.1 scorecard (Amendment 2026-09-26).

The v1.1 line ships per anchored domain. The scorecard carries ONE release table
(``V11_RELEASES``), pinned here to the ADR's binding table. For the chosen release:
ANCHOR needs the release's domain, and every earlier release's domain, R1–R4 PASS;
M1–M5 read the release's domain (M1–M3 through one read-only gmk probe, M4 not built
yet, M5 with the scalar-basis rule on BOTH of Amendment 2026-09-23's clauses); M6 takes
the release's version; M9 also needs the binding amendment's status line to read
Accepted. These tests drive the SHIPPED shell, sourced (its ``main`` is guarded) or
run whole, with a fake ``ssh`` on PATH.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "verify_release_criteria.sh"
_ADR = _REPO / "docs" / "adr" / "026-v1.1-readiness.md"
_DOMAINS = ["weather", "nfl", "crypto", "economics", "mlb", "nhl", "equities", "futures", "options"]
_ROW = re.compile(r"^(\S+)\s+(NOT INSTRUMENTED|PASS|FAIL|WARN|SKIP|VOID)\s+(.*)$")


def _probe_json(
    m1=("PASS", "run x: 1 of 12 judged"),
    m2=("PASS", "m2 ok"),
    m3=("PASS", "m3 ok"),
    m4=("FAIL", "no bar-v3 paired-gate promotion yet"),
):
    return json.dumps(
        {
            "m1": {"status": m1[0], "detail": m1[1]},
            "m2": {"status": m2[0], "detail": m2[1]},
            "m3": {"status": m3[0], "detail": m3[1]},
            "m4": {"status": m4[0], "detail": m4[1]},
            "facts": {},
        }
    )


def _stub_bin(
    tmp_path: Path, *, probe: str = "", mh: str = "", probe_rc: int = 0, mh_rc: int = 0
) -> Path:
    """A fake ssh that answers the v1.1.1 probe and measurement-health, logging argv
    and the probe's stdin; gh/uv fail fast so a run is hermetic."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "probe.out").write_text(probe)
    (tmp_path / "mh.out").write_text(mh)
    t = str(tmp_path)
    (bindir / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{t}/ssh_calls.log"\n'
        'case "$*" in\n'
        f'  *v111-weather*) cat > "{t}/probe.stdin"; cat "{t}/probe.out"; exit {probe_rc} ;;\n'
        f'  *measurement-health*) cat "{t}/mh.out"; exit {mh_rc} ;;\n'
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


def _sourced(tmp_path: Path, snippet: str, *args: str, cwd: Path = _REPO,
             script: Path = _SCRIPT, **stub) -> subprocess.CompletedProcess:  # fmt: skip
    return subprocess.run(
        [
            "bash",
            "-c",
            f'source "$0" {" ".join(args) or "--v11 --remote fakehost"}\n' + snippet,
            str(script),
        ],  # fmt: skip
        capture_output=True,
        text=True,
        env=_env(_stub_bin(tmp_path, **stub)),
        cwd=str(cwd),
        timeout=120,
    )


def _rows(stdout: str) -> dict[str, tuple[str, str]]:
    out = {}
    for line in stdout.splitlines():
        m = _ROW.match(line)
        if m:
            out[m.group(1)] = (m.group(2), m.group(3))
    return out


_PRINT_ROWS = 'for ((i = 0; i < ${#GATES[@]}; i++)); do printf "%s %s %s\\n" "${GATES[i]}" "${STATUSES[i]}" "${DETAILS[i]}"; done'


# --------------------------------------------------------------------------
# The release table
# --------------------------------------------------------------------------


def test_the_release_table_is_the_adrs_binding_table(tmp_path: Path) -> None:
    """ONE table: every row of the amendment's binding table is a V11_RELEASES entry
    (release, domain, binding-amendment date), in order, and each named amendment
    exists in the ADR."""
    proc = _sourced(tmp_path, 'printf "%s\\n" "${V11_RELEASES[@]}"')
    assert proc.returncode == 0, proc.stderr
    script_rows = [tuple(line.split(":")) for line in proc.stdout.split()]
    adr = _ADR.read_text()
    table = re.search(
        r"^\s*\| Release \| Domain \| Decided \|\n\s*\|---\|---\|---\|\n((?:[ \t]*\|.*\|\n)+)",
        adr,
        re.M,
    )
    assert table, "the binding table is missing from ADR-026"
    adr_rows = [tuple(c.strip() for c in line.strip().strip("|").split("|"))
                for line in table.group(1).strip().splitlines()]  # fmt: skip
    assert script_rows == adr_rows == [("1.1.1", "weather", "2026-09-26")]
    for _, _, date in script_rows:
        assert re.search(rf"^## Amendment {date} ", adr, re.M), date


def test_release_defaults_to_the_newest_and_resolves_its_domain(tmp_path: Path) -> None:
    proc = _sourced(tmp_path, 'printf "%s|%s|%s|%s\\n" "$RELEASE" "$RELEASE_DOMAIN" '
                    '"$RELEASE_AMENDMENT" "${V11_EARLIER_DOMAINS[*]}"')  # fmt: skip
    assert proc.stdout.strip() == "1.1.1|weather|2026-09-26|"


@pytest.mark.parametrize(
    ("args", "text"),
    [
        (["--v11", "--release", "1.1.0"], "unknown --release 1.1.0 (ADR-026 binds: 1.1.1)"),
        (["--release", "1.1.1"], "--release needs --v11"),
    ],  # fmt: skip
)
def test_an_unknown_or_misplaced_release_is_a_usage_error(tmp_path: Path, args, text) -> None:
    proc = subprocess.run(["bash", str(_SCRIPT), *args], capture_output=True, text=True,
                          env=_env(_stub_bin(tmp_path)), cwd=str(_REPO), timeout=60)  # fmt: skip
    assert proc.returncode == 64 and text in proc.stderr


# --------------------------------------------------------------------------
# ANCHOR: the release's domain, and anti-rot over earlier releases
# --------------------------------------------------------------------------


def _anchor(tmp_path: Path, statuses: dict, *, releases: list[str] | None = None,
            release: str | None = None) -> tuple[str, str]:  # fmt: skip
    puts = "\n".join(
        f'r_put {c} {d} "{statuses.get((c, d), "NOT INSTRUMENTED")}" "stub"'
        for d in _DOMAINS
        for c in ("R1", "R2", "R3", "R4")
    )
    table = ""
    if releases:
        table = "V11_RELEASES=(" + " ".join(f'"{r}"' for r in releases) + ")\n"
        table += f'RELEASE="{release}"; resolve_release\n'
    proc = _sourced(tmp_path, table + puts + "\nevaluate_anchor\n" + _PRINT_ROWS)
    assert proc.returncode == 0, proc.stderr
    return _rows(proc.stdout)["ANCHOR"]


def _pass(*domains: str) -> dict:
    return {(c, d): "PASS" for d in domains for c in ("R1", "R2", "R3", "R4")}


_TWO = ["1.1.1:weather:2026-09-26", "1.1.2:nfl:2026-12-01"]


def test_anchor_needs_the_release_domain_not_any_domain(tmp_path: Path) -> None:
    status, detail = _anchor(tmp_path, _pass("nfl"))
    assert status == "FAIL" and "v1.1.1 needs R1–R4 PASS on weather" in detail
    assert _anchor(tmp_path, _pass("weather"))[0] == "PASS"


def test_anti_rot_a_later_release_needs_every_earlier_domain_still_anchored(tmp_path: Path) -> None:
    """A hypothetical v1.1.2 on nfl: nfl anchored is not enough once weather (shipped
    in v1.1.1) has lost its anchoring."""
    status, detail = _anchor(tmp_path, _pass("nfl"), releases=_TWO, release="1.1.2")
    assert status == "FAIL"
    assert "and on every earlier v1.1.x domain (weather)" in detail
    assert "anti-rot: lost its anchoring since an earlier v1.1.x shipped on it: weather" in detail
    assert _anchor(tmp_path, _pass("nfl", "weather"), releases=_TWO, release="1.1.2")[0] == "PASS"
    # Scoring v1.1.1 from the same table never looks at later releases.
    assert _anchor(tmp_path, _pass("weather"), releases=_TWO, release="1.1.1")[0] == "PASS"


def test_anchor_is_skip_when_only_skips_block_the_release_domain(tmp_path: Path) -> None:
    statuses = _pass("weather") | {("R2", "weather"): "SKIP"}
    assert _anchor(tmp_path, statuses)[0] == "SKIP"


# --------------------------------------------------------------------------
# M1–M3: the read-only probe
# --------------------------------------------------------------------------


def _m123(tmp_path: Path, probe: str, *args: str) -> dict:
    snippet = "check_m1; check_m2; check_m3; check_m4\n" + _PRINT_ROWS
    proc = _sourced(tmp_path, snippet, *args, probe=probe)
    assert proc.returncode == 0, proc.stderr
    return _rows(proc.stdout)


def test_m1_to_m4_take_the_probes_classification(tmp_path: Path) -> None:
    probe = _probe_json(
        m2=("FAIL", "no judged θ"), m3=("SKIP", "unread"), m4=("PASS", "weather_blend_x: look-1")
    )
    rows = _m123(tmp_path, "noise\n" + probe)
    assert rows["M1"] == ("PASS", "run x: 1 of 12 judged")
    assert rows["M2"] == ("FAIL", "no judged θ")
    assert rows["M3"] == ("SKIP", "unread")
    assert rows["M4"] == ("PASS", "weather_blend_x: look-1")


def test_a_probe_line_without_m4_is_not_the_probes_answer(tmp_path: Path) -> None:
    """An older probe's line (no m4) is not parsed as this probe's result."""
    old = json.dumps({m: {"status": "PASS", "detail": "x"} for m in ("m1", "m2", "m3")})
    rows = _m123(tmp_path, old)
    assert rows["M4"][0] == "SKIP" and "no parseable result" in rows["M4"][1]


_E2E_RUN = "2026-10-12T06:42:05+00:00"


@pytest.mark.parametrize(
    ("facts", "text"),
    [
        ({"row": {"reason_detail": {"as_of": _E2E_RUN, "refused": "no_baseline_round",
                                    "detail": "no baseline round"}, "bar": {}}},
         "refused: no baseline round"),
        ({"row": None,
          "corrupt_row": {"verdict_id": 11, "as_of": "not-a-date", "newer_than": 10}},
         "corrupt family_run record: verdict 11"),
    ],
    ids=["refused-run", "corrupt-newest-write"],
)  # fmt: skip
def test_a_failed_run_reaches_the_scorecard_as_fail_through_the_real_probe(
    tmp_path: Path, monkeypatch, capsys, facts, text
) -> None:
    """The REAL probe's output for a refused run, and for a corrupt newest write, fed to
    the shell: M1-M3 FAIL naming it and M4 is the probe's own. A probe line missing m4
    would read as "no parseable result" and SKIP all four (the PR-B restacks onto PR-A
    rounds 3 and 4)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_v111_weather_e2e", _REPO / "scripts" / "check_v111_weather.py"
    )
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    facts = {**facts, "registry": {}, "k_registry": 12, "newest_weekly_run": _E2E_RUN,
             "now": _E2E_RUN, "m4": {"promotions": []}}  # fmt: skip
    monkeypatch.setattr(probe, "gather", lambda: facts)
    assert probe.main() == 0
    rows = _m123(tmp_path, capsys.readouterr().out)
    for m in ("M1", "M2", "M3"):
        assert rows[m][0] == "FAIL" and text in rows[m][1], rows[m]
    assert rows["M4"] == ("FAIL", probe.classify_m4(facts["m4"])["detail"])


def test_the_probe_runs_once_read_only_from_heads_blob(tmp_path: Path) -> None:
    _m123(tmp_path, _probe_json())
    calls = (tmp_path / "ssh_calls.log").read_text().splitlines()
    probe_calls = [c for c in calls if "v111-weather" in c]
    assert len(probe_calls) == 1, calls
    assert "PGOPTIONS='-c default_transaction_read_only=on'" in probe_calls[0]
    assert ". /etc/sibyl/env" in probe_calls[0]
    head = subprocess.run(["git", "show", "HEAD:scripts/check_v111_weather.py"],
                          capture_output=True, text=True, cwd=str(_REPO), check=True).stdout  # fmt: skip
    assert (tmp_path / "probe.stdin").read_text() == head


@pytest.mark.parametrize("probe", ["", "not json\n", '{"m1": {"status": "PASS"}}'])
def test_an_unparseable_probe_is_skip_never_a_verdict(tmp_path: Path, probe: str) -> None:
    rows = _m123(tmp_path, probe)
    for m in ("M1", "M2", "M3", "M4"):
        assert rows[m][0] == "SKIP" and "no parseable result" in rows[m][1], rows[m]


def test_an_unknown_probe_status_is_skip_and_its_text_is_not_shown(tmp_path: Path) -> None:
    rows = _m123(tmp_path, _probe_json(m1=("GREEN; rm -rf", "x")))
    assert rows["M1"][0] == "SKIP" and "GREEN" not in rows["M1"][1]


def test_no_remote_skips_the_probe_without_ssh(tmp_path: Path) -> None:
    rows = _m123(tmp_path, _probe_json(), "--v11", "--no-remote")
    assert rows["M1"] == ("SKIP", "v1.1.1 weather probe skipped (--no-remote)")
    assert not (tmp_path / "ssh_calls.log").exists()


def test_m4_runs_on_the_same_single_probe_call(tmp_path: Path) -> None:
    _m123(tmp_path, _probe_json())
    calls = (tmp_path / "ssh_calls.log").read_text().splitlines()
    assert len([c for c in calls if "v111-weather" in c]) == 1


# --------------------------------------------------------------------------
# M5: the release domain, and the scalar-basis rule on BOTH clauses
# --------------------------------------------------------------------------


def _mh(crps_checks: dict[str, str] | None, *, crps_status: str = "warn", **extra) -> str:
    """A report with a passing weather brier series and a weather crps series whose
    checks are ``crps_checks`` (None: no checks array at all)."""
    crps: dict = {"domain": "weather", "metric_kind": "crps", "status": crps_status}
    if crps_checks is not None:
        crps["checks"] = [{"name": n, "status": s} for n, s in crps_checks.items()]
    rep = {
        "status": "pass",
        "series": [
            {
                "domain": "weather",
                "metric_kind": "brier",
                "status": "pass",
                "checks": [{"name": "accounting", "status": "pass"}],
            },
            crps,
        ]  # fmt: skip
        + [{"domain": d, "status": "pass"} for d in _DOMAINS if d != "weather"],
        "coverage": [],
        "bracket_coherence": [],
        "unscored_ledger_domains": [],
        "degraded": False,
    } | extra
    return json.dumps(rep)


_CLEAN = {"reemission": "pass", "cardinality": "pass", "accounting": "pass",
          "cost_accounting": "pass", "freshness": "pass", "maturity": "info",
          "stale_open": "pass"}  # fmt: skip


def _m5(tmp_path: Path, mh: str, *, r2d: str, basis: str | None) -> dict:
    anchor = "\n".join(f'r_put {c} weather PASS "stub"' for c in ("R1", "R2", "R3", "R4"))
    basis_fn = f"m5_scalar_basis() {{ printf '%s' '{basis or ''}'; }}"
    proc = _sourced(tmp_path, f'{anchor}\nr_put R2d weather "{r2d}" "stub"\n{basis_fn}\n'
                    "evaluate_anchor\nGATES=(); STATUSES=(); DETAILS=()\ncheck_m5\n" + _PRINT_ROWS,
                    mh=mh)  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return _rows(proc.stdout)


_BOTH = [("PASS", "venue_expiration_value")]
_VOID = [("FAIL", "venue_expiration_value"), ("PASS", None), ("FAIL", None)]


@pytest.mark.parametrize(("r2d", "basis"), _VOID)
def test_a_void_crps_series_level_failure_does_not_fail_m5(tmp_path: Path, r2d, basis) -> None:
    """While EITHER clause fails (R2d not PASS, or the metric names no scalar), the crps
    series' series-level checks are listed, not folded."""
    rows = _m5(tmp_path, _mh(_CLEAN | {"cardinality": "fail"}, crps_status="fail"),
               r2d=r2d, basis=basis)  # fmt: skip
    assert rows["M5"] == ("PASS", "weather=pass (no failing invariant)"), rows["M5"]
    status, detail = rows["M5/weather_crps"]
    assert status == "VOID" and "cardinality=fail" in detail
    if r2d != "PASS":
        assert f"R2d/weather {r2d}" in detail
    if basis is None:
        assert "the metric names no scalar" in detail


@pytest.mark.parametrize(("r2d", "basis"), _BOTH)
def test_only_both_clauses_passing_fold_the_crps_series_back(tmp_path: Path, r2d, basis) -> None:
    rows = _m5(tmp_path, _mh(_CLEAN | {"cardinality": "fail"}, crps_status="fail"),
               r2d=r2d, basis=basis)  # fmt: skip
    assert rows["M5"][0] == "FAIL" and "weather=fail" in rows["M5"][1]
    assert "M5/weather_crps" not in rows


@pytest.mark.parametrize(("r2d", "basis"), _BOTH + _VOID)
@pytest.mark.parametrize("check", ["cost_accounting", "accounting", "stale_open", "reemission"])
def test_a_ledger_level_failure_on_the_crps_series_always_fails_m5(tmp_path: Path, check,
                                                                   r2d, basis) -> None:  # fmt: skip
    """tau's round-1 finding 5: every ledger-level check folds, whichever series carries
    it, in every state of the two clauses."""
    rows = _m5(tmp_path, _mh(_CLEAN | {check: "fail"}, crps_status="fail"), r2d=r2d, basis=basis)
    assert rows["M5"][0] == "FAIL", (check, rows["M5"])


def test_a_check_added_later_folds_by_default(tmp_path: Path) -> None:
    """The exclusion is a NAMED list of series-level checks, so an unknown check folds."""
    rows = _m5(tmp_path, _mh(_CLEAN | {"new_invariant": "fail"}, crps_status="fail"),
               r2d="FAIL", basis=None)  # fmt: skip
    assert rows["M5"][0] == "FAIL"


def test_a_crps_series_without_checks_folds_whole(tmp_path: Path) -> None:
    rows = _m5(tmp_path, _mh(None, crps_status="fail"), r2d="FAIL", basis=None)
    assert rows["M5"][0] == "FAIL" and "M5/weather_crps" not in rows


def test_an_unknown_check_status_on_the_crps_series_is_skip(tmp_path: Path) -> None:
    rows = _m5(tmp_path, _mh(_CLEAN | {"accounting": "bogus"}), r2d="FAIL", basis=None)
    assert rows["M5"][0] == "SKIP" and "unrecognised" in rows["M5"][1]


def test_the_real_metric_names_no_scalar_today(tmp_path: Path) -> None:
    """weather_crps.SCALAR_BASIS is None, so crps stays VOID whatever R2d says, and the
    scorecard reads the module's one declaration line as unnamed."""
    from sibyl.monitoring import weather_crps

    assert weather_crps.SCALAR_BASIS is None
    proc = _sourced(tmp_path, 'printf "[%s]\\n" "$(m5_scalar_basis)"')
    assert proc.stdout.strip() == "[]"


def _basis_repo(tmp_path: Path, committed: str, working: str | None = None) -> Path:
    """A scratch repo whose weather_crps.py declares ``committed`` at HEAD, and optionally
    ``working`` in the working tree only."""
    root = _repo(tmp_path, changelog="## [Unreleased]\n- a\n", version="1.1.2-dev", tag=None,
                 adr=_ADR_OK.format(s="Proposed"))  # fmt: skip
    decl = root / "src" / "sibyl" / "monitoring" / "weather_crps.py"
    decl.parent.mkdir(parents=True)
    decl.write_text(f"SCALAR_BASIS: str | None = {committed}\n")
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True, env=env, timeout=30)
    subprocess.run([*git, "commit", "-qm", "decl"], check=True, env=env, timeout=30)
    if working is not None:
        decl.write_text(f"SCALAR_BASIS: str | None = {working}\n")
    return root


def _basis(tmp_path: Path, root: Path) -> str:
    script = root / "scripts" / "verify_release_criteria.sh"
    proc = _sourced(tmp_path, 'printf "[%s]" "$(m5_scalar_basis)"', cwd=root, script=script)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_the_scorecard_reads_the_declaration_the_module_defines(tmp_path: Path) -> None:
    """Parity: the scorecard's allowed bases are the module's, and a named basis in the
    module's one-line form is read back, from HEAD."""
    from sibyl.monitoring import weather_crps

    proc = _sourced(
        tmp_path, 'printf "%s\\n" "${M5_SCALAR_BASES[@]}"; echo "$M5_SCALAR_BASIS_FILE"'
    )
    *bases, path = proc.stdout.split()
    assert tuple(bases) == weather_crps.SCALAR_BASES
    src = (_REPO / path).read_text()
    assert len(re.findall(r"^SCALAR_BASIS: str \| None = ", src, re.M)) == 1
    for i, basis in enumerate(weather_crps.SCALAR_BASES):
        assert (
            _basis(tmp_path / f"n{i}", _basis_repo(tmp_path / f"n{i}", f'"{basis}"'))
            == f"[{basis}]"
        )
    assert _basis(tmp_path / "x", _basis_repo(tmp_path / "x", '"our_raw_value"')) == "[]", (
        "a basis outside SCALAR_BASES names nothing"
    )


def test_f19_the_basis_is_read_from_head_not_the_working_tree(tmp_path: Path) -> None:
    """A dirty working copy naming a basis does not re-fold crps; HEAD's None stands."""
    root = _basis_repo(tmp_path, "None", working='"venue_expiration_value"')
    assert _basis(tmp_path, root) == "[]"


# --------------------------------------------------------------------------
# M6 and M9, in a scratch repository
# --------------------------------------------------------------------------


def _repo(tmp_path: Path, *, changelog: str, version: str, tag: str | None, adr: str) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "docs" / "adr").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "verify_release_criteria.sh")
    (root / "CHANGELOG.md").write_text(changelog)
    (root / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    (root / "docs" / "adr" / "026-v1.1-readiness.md").write_text(adr)
    # A scratch repo must not inherit the operator's git config (signing, hooks).
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    for cmd in (
        ["init", "-q"],
        ["add", "-A"],
        ["commit", "-qm", "x"],
        *([["tag", tag]] if tag else []),
    ):
        subprocess.run([*git, *cmd], check=True, env=env, timeout=30)
    return root


_ADR_OK = "**Status:** Accepted (2026-07-24)\n\n## Amendment 2026-09-26 — x\n\ntext\n\n**Amendment status:** {s}\n"


def _m(tmp_path: Path, fn: str, **repo) -> tuple[str, str]:
    root = _repo(tmp_path, **({"changelog": "## [Unreleased]\n\n- a change\n", "version": "1.1.2-dev",
                               "tag": None, "adr": _ADR_OK.format(s="Proposed 2026-09-26")} | repo))  # fmt: skip
    script = root / "scripts" / "verify_release_criteria.sh"
    proc = _sourced(tmp_path, f"{fn}\n" + _PRINT_ROWS, cwd=root, script=script)
    assert proc.returncode == 0, proc.stderr
    (row,) = _rows(proc.stdout).values()
    return row


def test_m6_scores_the_release_version(tmp_path: Path) -> None:
    status, detail = _m(tmp_path, "check_m6", changelog="## [1.1.1] — 2026-11-02\n\n- a\n",
                        version="1.1.1", tag="v1.1.1")  # fmt: skip
    assert (status, detail) == ("PASS", "dated [1.1.1] entry present (post-cut form); "
                                "pyproject 1.1.1 == tag v1.1.1")  # fmt: skip


def test_m6_a_1_1_0_heading_does_not_count(tmp_path: Path) -> None:
    status, detail = _m(tmp_path / "a", "check_m6", changelog="## [1.1.0] — 2026-11-02\n",
                        version="1.1.0", tag="v1.1.0")  # fmt: skip
    assert status == "FAIL" and "[Unreleased] empty" in detail


@pytest.mark.parametrize(
    ("line", "status", "text"),
    [
        (
            'Accepted 2026-10-01 (operator: "accepted")',
            "PASS",
            "Amendment 2026-09-26 (v1.1.1's binding): Accepted",
        ),
        (
            "Proposed 2026-09-26. It becomes Accepted only when",
            "FAIL",
            "is not accepted: 'Proposed 2026-09-26",
        ),
        (None, "FAIL", "has no '**Amendment status:**' line"),
    ],  # fmt: skip
)
def test_m9_reads_the_binding_amendments_status_line(tmp_path: Path, line, status, text) -> None:
    adr = (
        _ADR_OK.format(s=line) if line else "**Status:** Accepted\n\n## Amendment 2026-09-26 — x\n"
    )
    got = _m(tmp_path, "check_m9", adr=adr)
    assert got[0] == status and text in got[1], got


def test_m9_another_amendments_accepted_line_does_not_count(tmp_path: Path) -> None:
    adr = ("**Status:** Accepted\n\n## Amendment 2026-09-26 — x\n\n**Amendment status:** Proposed\n\n"
           "## Amendment 2026-12-01 — y\n\n**Amendment status:** Accepted\n")  # fmt: skip
    assert _m(tmp_path, "check_m9", adr=adr)[0] == "FAIL"


def test_m9_a_later_amendments_line_never_stands_in_for_a_missing_one(tmp_path: Path) -> None:
    """The binding section has NO status line; a later amendment's Accepted must not be
    read as its own."""
    adr = ("**Status:** Accepted\n\n## Amendment 2026-09-26 — x\n\ntext\n\n"
           "## Amendment 2026-12-01 — y\n\n**Amendment status:** Accepted\n")  # fmt: skip
    status, detail = _m(tmp_path, "check_m9", adr=adr)
    assert status == "FAIL" and "has no '**Amendment status:**' line" in detail


def test_the_probe_is_heads_blob_not_the_working_copy(tmp_path: Path) -> None:
    """A scratch repo whose probe file is edited after its commit: the scorecard pipes the
    COMMITTED bytes, never the working copy."""
    root = _repo(tmp_path, changelog="## [Unreleased]\n- a\n", version="1.1.2-dev", tag=None,
                 adr=_ADR_OK.format(s="Proposed"))  # fmt: skip
    probe = root / "scripts" / "check_v111_weather.py"
    probe.write_text("print('committed')\n")
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True, env=env, timeout=30)
    subprocess.run([*git, "commit", "-qm", "probe"], check=True, env=env, timeout=30)
    probe.write_text("print('EDITED, uncommitted')\n")
    script = root / "scripts" / "verify_release_criteria.sh"
    proc = _sourced(tmp_path, "check_m1", cwd=root, script=script, probe=_probe_json())
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "probe.stdin").read_text() == "print('committed')\n"


def test_r3_m9_an_empty_quote_is_no_quote(tmp_path: Path) -> None:
    status, detail = _m(tmp_path, "check_m9", adr=_ADR_OK.format(s='Accepted 2026-10-01 "".'))
    assert status == "FAIL" and "quotes no operator words" in detail


@pytest.mark.parametrize(
    ("rc", "text"),
    [(255, "unreachable (ssh rc 255)"), (7, "fetch failed (rc 7)")],
    ids=["ssh-255", "curl-or-remote-7"],
)
def test_r3_m5_an_unreachable_or_failed_fetch_is_skip(tmp_path: Path, rc, text) -> None:
    """tau (#1627): the unreachable-host rule reaches M5 too. A fetch that fails is SKIP
    naming the cause, even when valid JSON came back."""
    anchor = "\n".join(f'r_put {c} weather PASS "stub"' for c in ("R1", "R2", "R3", "R4"))
    snippet = (f"{anchor}\nr_put R2d weather PASS stub\nevaluate_anchor\n"
               "GATES=(); STATUSES=(); DETAILS=()\ncheck_m5\n" + _PRINT_ROWS)  # fmt: skip
    proc = _sourced(tmp_path, snippet, mh=_mh(_CLEAN), mh_rc=rc)
    status, detail = _rows(proc.stdout)["M5"]
    assert status == "SKIP" and text in detail, (status, detail)


def test_f20_m9_needs_the_operators_words_quoted_not_a_bare_accepted(tmp_path: Path) -> None:
    status, detail = _m(tmp_path / "bare", "check_m9", adr=_ADR_OK.format(s="Accepted 2026-10-01."))
    assert status == "FAIL" and "quotes no operator words" in detail
    quoted = _ADR_OK.format(s='Accepted 2026-10-01. The operator selected "Accept as written".')
    assert _m(tmp_path / "quoted", "check_m9", adr=quoted)[0] == "PASS"


def _m5_two(tmp_path: Path, mh: str, *, earlier_status: str | None) -> dict:
    """check_m5 scoring a hypothetical v1.1.2 on nfl, whose earlier release shipped on
    weather: anti-rot folds weather's health too."""
    anchor = "\n".join(f'r_put {c} {d} PASS "stub"' for d in ("weather", "nfl")
                       for c in ("R1", "R2", "R3", "R4"))  # fmt: skip
    table = 'V11_RELEASES=("1.1.1:weather:2026-09-26" "1.1.2:nfl:2026-12-01")\nRELEASE=1.1.2; resolve_release\n'
    proc = _sourced(tmp_path, f"{table}{anchor}\nr_put R2d weather PASS stub\n"
                    "evaluate_anchor\nGATES=(); STATUSES=(); DETAILS=()\ncheck_m5\n" + _PRINT_ROWS,
                    mh=mh)  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return _rows(proc.stdout)


def _mh_two(weather: str | None) -> str:
    series = [{"domain": "nfl", "status": "pass"}]
    if weather is not None:
        series.append({"domain": "weather", "status": weather})
    return json.dumps({"status": "pass", "series": series, "coverage": [], "bracket_coherence": [],
                       "unscored_ledger_domains": [], "degraded": False})  # fmt: skip


@pytest.mark.parametrize(
    ("weather", "status"),
    [("fail", "FAIL"), (None, "SKIP"), ("pass", "PASS")],
    ids=["earlier-domain-fails", "earlier-domain-missing", "clean"],
)
def test_f15_m5_folds_every_earlier_releases_domain(tmp_path: Path, weather, status) -> None:
    rows = _m5_two(tmp_path, _mh_two(weather), earlier_status=weather)
    assert rows["M5"][0] == status, rows["M5"]
    if weather == "fail":
        assert "weather=fail" in rows["M5"][1]


def test_f16_a_void_crps_series_with_no_checks_left_folds_its_own_status(tmp_path: Path) -> None:
    rows = _m5(tmp_path, _mh({}, crps_status="fail"), r2d="FAIL", basis=None)
    assert rows["M5"][0] == "FAIL", rows["M5"]


def test_f17_a_report_jq_cannot_finish_is_skip_never_a_partial_pass(tmp_path: Path) -> None:
    mh = json.loads(_mh(_CLEAN | {"cardinality": "fail"}, crps_status="fail"))
    crps = next(s for s in mh["series"] if s.get("metric_kind") == "crps")
    crps["checks"].append(7)  # a check that is not an object: jq errors mid-report
    rows = _m5(tmp_path, json.dumps(mh), r2d="FAIL", basis=None)
    assert rows["M5"][0] == "SKIP" and "unparseable" in rows["M5"][1], rows["M5"]


@pytest.mark.parametrize(
    ("probe", "rc", "text"),
    [
        ("", 255, "unreachable (ssh rc 255)"),
        (_probe_json(), 255, "unreachable (ssh rc 255)"),
        ("", 1, "pipeline failed"),
    ],  # fmt: skip
    ids=["255-empty", "255-with-output", "rc1-empty"],
)
def test_an_unreachable_host_is_skip_naming_the_cause(tmp_path: Path, probe, rc, text) -> None:
    """tau (2026-09-27, #1627): the self-hosted runner could not ssh to itself (publickey,
    rc 255), and run_remote's 2>/dev/null hid it. An unreachable host is SKIP, naming
    the cause: never FAIL, never PASS."""
    proc = _sourced(tmp_path, "check_m1; check_m2; check_m3\n" + _PRINT_ROWS,
                    probe=probe, probe_rc=rc)  # fmt: skip
    rows = _rows(proc.stdout)
    for m in ("M1", "M2", "M3"):
        assert rows[m][0] == "SKIP" and text in rows[m][1], rows[m]


def test_f18_a_probe_pipeline_that_fails_is_skip_whatever_it_printed(tmp_path: Path) -> None:
    proc = _sourced(tmp_path, "check_m1; check_m2; check_m3\n" + _PRINT_ROWS,
                    probe=_probe_json(), probe_rc=42)  # fmt: skip
    rows = _rows(proc.stdout)
    for m in ("M1", "M2", "M3"):
        assert rows[m][0] == "SKIP" and "pipeline failed" in rows[m][1], rows[m]


def test_m9_passes_on_the_real_adr_the_operator_accepted(tmp_path: Path) -> None:
    """The operator accepted Amendment 2026-09-26 on 2026-09-27 (#2391): the real ADR's
    status line reads Accepted, quoting the operator, so M9 passes on it."""
    proc = _sourced(tmp_path, "check_m9\n" + _PRINT_ROWS)
    status, detail = _rows(proc.stdout)["M9"]
    assert status == "PASS", detail
    assert "Amendment 2026-09-26 (v1.1.1's binding): Accepted 2026-09-27" in detail


# --------------------------------------------------------------------------
# The whole card: released bindings, the tally, the remedy
# --------------------------------------------------------------------------


def test_the_released_bindings_print_uncounted_and_do_not_run(tmp_path: Path) -> None:
    proc = subprocess.run(["bash", str(_SCRIPT), "--v11", "--remote", "fakehost"],
                          capture_output=True, text=True, timeout=180, cwd=str(_REPO),
                          env=_env(_stub_bin(tmp_path, probe=_probe_json(), mh=_mh(_CLEAN))))  # fmt: skip
    rows = _rows(proc.stdout)
    for b in ("M1/options", "M2/options", "M4/mlb"):
        assert rows[b][0] == "VOID" and "released: not bound in v1.1.1" in rows[b][1]
    calls = (tmp_path / "ssh_calls.log").read_text()
    assert "decision_look" not in calls and "options_sleeve_returns" not in calls
    assert "check_mlb_live_secondary" not in calls
    assert "ADR-026 v1.1.1 (weather) readiness scorecard" in proc.stdout
    assert "REMEDY: M1–M5 are bound to weather for v1.1.1" in proc.stdout
    assert re.search(r"^M: \d+ PASS · \d+ WARN · \d+ FAIL · \d+ SKIP · 5 VOID", proc.stdout, re.M)


# ── PR-A round 4 (tau's rulings on the round-3 delta panel, 2026-09-29) ──────────────


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ('Accepted 2026-10-01 " ".', "FAIL"),
        ('Accepted 2026-10-01 "   ".', "FAIL"),
        ('Accepted 2026-10-01 "\t".', "FAIL"),
        ('Accepted 2026-10-01 "" "".', "FAIL"),
        ('Accepted 2026-10-01 """.', "FAIL"),
        # the text BETWEEN two empty pairs is not inside a quote pair
        ('Accepted 2026-10-01 "" words "".', "FAIL"),
        ('Accepted 2026-10-01. The operator selected "Accept as written".', "PASS"),
        ('Accepted 2026-10-01 "" then "Accept as written".', "PASS"),
    ],
    ids=[
        "space",
        "spaces",
        "tab",
        "two-empty",
        "three-quotes",
        "text-between-pairs",
        "phrase",
        "empty-then-phrase",
    ],  # fmt: skip
)
def test_r4_m9_needs_one_quote_pair_holding_a_visible_character(tmp_path: Path, line, status):
    """Ruling 5: one quote pair, in order, containing at least one character that is
    neither space nor a quote."""
    got = _m(tmp_path, "check_m9", adr=_ADR_OK.format(s=line))
    assert got[0] == status, got
    if status == "FAIL":
        assert "quotes no operator words" in got[1]


@pytest.mark.parametrize("rc", [255, 7], ids=["ssh-255", "curl-or-remote-7"])
def test_r4_m5_a_failed_fetch_names_the_host_and_prints_nothing_from_its_output(
    tmp_path: Path, rc
) -> None:
    """Ruling 7: the SKIP names the host, and a failed fetch's output never becomes a row
    (the report below is valid JSON listing every domain)."""
    anchor = "\n".join(f'r_put {c} weather PASS "stub"' for c in ("R1", "R2", "R3", "R4"))
    snippet = (f"{anchor}\nr_put R2d weather PASS stub\nevaluate_anchor\n"
               "GATES=(); STATUSES=(); DETAILS=()\ncheck_m5\n" + _PRINT_ROWS)  # fmt: skip
    proc = _sourced(tmp_path, snippet, mh=_mh(_CLEAN), mh_rc=rc)
    rows = _rows(proc.stdout)
    status, detail = rows["M5"]
    assert status == "SKIP" and detail.startswith("fakehost "), (status, detail)
    assert not [g for g in rows if g.startswith("M5/")], rows


# ── PR-A round 5 (tau's rulings on the round-4 delta panel, 2026-09-29) ──────────────


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ('Accepted 2026-10-01 "​".', "FAIL"),
        ('Accepted 2026-10-01 " ​ ".', "FAIL"),
        ('Accepted 2026-10-01 "—".', "FAIL"),
        ('Accepted 2026-10-01 "...".', "FAIL"),
        ('Accepted 2026-10-01 "​" then "Accept as written".', "PASS"),
        ('Accepted 2026-10-01 "OK".', "PASS"),
    ],
    ids=[
        "zero-width-space",
        "spaced-zero-width",
        "dash-only",
        "dots-only",
        "zws-then-phrase",
        "two-letters",
    ],  # fmt: skip
)
def test_r5_m9_the_quote_pair_holds_an_alphanumeric(tmp_path: Path, line, status):
    """Ruling 5: a quote pair that holds no letter or digit quotes no operator words."""
    got = _m(tmp_path, "check_m9", adr=_ADR_OK.format(s=line))
    assert got[0] == status, got
    if status == "FAIL":
        assert "quotes no operator words" in got[1]
