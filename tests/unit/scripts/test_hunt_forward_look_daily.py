"""scripts/hunt/forward_look_daily.py: the daily forward look (tau 2026-10-23, gap 10).

Driven with a fake ledger runner and a fake subprocess runner (every command is recorded;
each step answers what run_spec / the extract would print). Pins: a charge with no
runnable bundle is UNRUNNABLE and fails the run (never skipped), the real look runs ONLY
after a dry run that hunt_forward.ready_to_look accepts, a v4 charge's extract lands in a
private dir that is gone afterwards, and the commands are the ones run_spec accepts.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research import hunt_forward as hf

REPO = Path(__file__).resolve().parents[3]


def _load(name: str, rel: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


daily = _load("hunt_forward_look_daily", "scripts/hunt/forward_look_daily.py")
lr = daily._look_reader()

FP = "c" * 64
RULE = "sibyl.research.hunt_rules:buy_low"
SPEC = {"domain": "weather", "name": "s", "signal": {"rule_ref": RULE}}
CARD = {"season_id": "wx-fwd"}
V4 = {"kind": "v4_book_replay", "cadence_s": 3600, "max_ttc_h": 48.0,
      "clock_source_sha256": "b" * 64, "extract_file": "t.csv.gz", "extract_sha256": "a" * 64}  # fmt: skip
TODAY = "2026-11-20"


def _bundle(root: Path, fp: str = FP, **over: Any) -> str:
    kw = {"fingerprint": fp, "spec": SPEC, "card": CARD, "rule_ref": RULE}
    kw.update(over)
    data = hf.bundle_bytes(**kw)
    root.mkdir(parents=True, exist_ok=True)
    hf.bundle_path(fp, root).write_bytes(data)
    return hf.sha256(data)


def _charge(sha: str | None, fp: str = FP, n: int = 50, source: Any = None) -> dict[str, Any]:
    detail: dict[str, Any] = {"n": n, "j": 1, "clock_end": None,
                              "wx_quotes_source": source or {"kind": "ledger_export"}}  # fmt: skip
    if sha is not None:
        detail["registration_bundle_sha256"] = sha
    return {"subject_fingerprint": fp, "stage": hunt.STAGE_FWD_CHARGE, "verdict_id": 7,
            "reason_detail": detail,
            "bar": {"span": {"start": "2026-11-02", "end": None, "start_ts": "x"}}}  # fmt: skip


class Ledger:
    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail = rows, fail

    def __call__(self, *, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        assert name == lr.LEDGER_QUERY
        if self.fail:
            raise lr.bp.BuildError("ssh: connection refused")
        # the real read is one domain's rows (look_reader.ledger_sql's WHERE); a fixture row
        # without a domain is a weather row
        (domain,) = re.findall(r"domain = '(\w+)'", sql)
        rows = [r for r in self.rows if r.get("domain", "weather") == domain]
        return "".join(json.dumps(r) + "\n" for r in rows)


def _census(settled: int, n: int = 50) -> dict[str, Any]:
    return {"mode": "forward_look_dry_run", "readiness": {
        "n": n, "decisions": 10, "clusters_filled": settled, "clusters_settled": settled,
        "ready": settled >= n}}  # fmt: skip


class Steps:
    """The fake subprocess runner: records every argv; answers by step."""

    def __init__(self, *, dry: Any = None, dry_rc: int = 0, look_rc: int = 0,
                 extract_rc: int = 0, partial: bool = False) -> None:  # fmt: skip
        self.calls: list[list[str]] = []
        self.dry = _census(50) if dry is None else dry
        self.dry_rc, self.look_rc, self.extract_rc = dry_rc, look_rc, extract_rc
        self.partial = partial  # a failed extract that still left its --out file
        self.dirs: list[Path] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        if argv[1].endswith("_book_extract.py"):
            out = Path(argv[argv.index("--out") + 1])
            self.dirs.append(out.parent)
            if self.extract_rc == 0 or self.partial:
                out.write_bytes(b"\x1f\x8b fake extract")
            return subprocess.CompletedProcess(argv, self.extract_rc, "", "remote exited")
        self.dirs.append(Path(argv[argv.index("--spec") + 1]).parent)
        if "--dry-run" in argv:
            text = json.dumps(self.dry) if self.dry is not ... else "not json"
            return subprocess.CompletedProcess(argv, self.dry_rc, text, "")
        return subprocess.CompletedProcess(argv, self.look_rc, json.dumps(
            {"mode": "forward_look", "result": {"pass": False}}), "")  # fmt: skip

    def kinds(self) -> list[str]:
        return ["extract" if a[1].endswith("_book_extract.py")
                else "dry" if "--dry-run" in a else "look" for a in self.calls]  # fmt: skip


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr(hunt, "_utcnow", lambda: datetime(2026, 11, 20, 2, 0, tzinfo=UTC))


def _main(tmp: Path, rows: list[dict[str, Any]], steps: Steps, capsys: Any,
          fail: bool = False, ledger: Sequence[str] = ("--ledger", "gmk"),
          ) -> tuple[int, list[dict[str, Any]]]:  # fmt: skip
    rc = daily.main(["--bundle-dir", str(tmp / "b"), "--lock", str(tmp / "lock"), *ledger],
                    run=steps, runner=Ledger(rows, fail))  # fmt: skip
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    return rc, lines


# ── a charge the look cannot run is never skipped silently ─────────────────────


def test_a_charge_with_no_bundle_is_unrunnable_and_fails_the_run(tmp_path, capsys) -> None:
    steps = Steps()
    rc, lines = _main(tmp_path, [_charge("a" * 64)], steps, capsys)
    assert rc == 1 and steps.calls == []
    assert lines[0]["status"] == "UNRUNNABLE" and "no registration bundle" in lines[0]["why"]
    assert lines[-1] == {"status": "DONE", "charges": 1, "failed": 1}


@pytest.mark.parametrize("case", ["sha", "no-sha", "fp", "domain", "rule", "malformed"])
def test_a_bundle_that_is_not_the_charges_is_unrunnable(
    tmp_path, capsys, monkeypatch, case: str
) -> None:
    root = tmp_path / "b"
    sha = _bundle(root)
    charge = _charge(sha)
    if case == "sha":
        charge = _charge("0" * 64)
    elif case == "no-sha":
        charge = _charge(None)
    elif case == "fp":  # the file at FP's path names another fingerprint
        data = hf.bundle_bytes(fingerprint="d" * 64, spec=SPEC, card=CARD, rule_ref=RULE)
        hf.bundle_path(FP, root).write_bytes(data)
        charge = _charge(hf.sha256(data))
    elif case == "domain":
        charge = _charge(_bundle(root, spec={**SPEC, "domain": "nfl"}))
    elif case == "rule":
        charge = _charge(_bundle(root, rule_ref="/Users/dro/r.py:f"))
    else:
        hf.bundle_path(FP, root).write_text("{}")
    steps = Steps()
    rc, lines = _main(tmp_path, [charge], steps, capsys)
    assert rc == 1 and lines[0]["status"] == "UNRUNNABLE" and steps.calls == []
    why = {"sha": "not the charged", "no-sha": "records no registration_bundle_sha256",
           "fp": "names fingerprint", "domain": "runs ['weather', 'crypto'] only", "rule": "relative",
           "malformed": "not a bundle"}[case]  # fmt: skip
    assert why in lines[0]["why"]


def test_a_looked_charge_is_not_asked_again(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    looked = {"subject_fingerprint": FP, "stage": hunt.STAGE_FORWARD, "verdict_id": 9,
              "reason_detail": {}, "bar": {}}  # fmt: skip
    steps = Steps()
    rc, lines = _main(tmp_path, [_charge(sha), looked], steps, capsys)
    assert rc == 0 and steps.calls == [] and lines == [{"status": "DONE", "charges": 0,
                                                        "failed": 0}]  # fmt: skip


# ── the ONE gate: the real look only after a dry run that says ready ───────────


def test_a_ready_charge_gets_its_dry_run_then_its_one_look(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=_census(50))
    rc, lines = _main(tmp_path, [_charge(sha)], steps, capsys)
    assert rc == 0 and steps.kinds() == ["dry", "look"]
    dry, look = steps.calls
    assert dry[:-1] == look and dry[-1] == "--dry-run"
    flags = dict(zip(look[2::2], look[3::2], strict=False))
    assert flags["--forward-look"] == FP and flags["--rule"] == RULE
    assert flags["--ledger"] == "gmk" and flags["--ssh-host"] == "local"
    assert not Path(flags["--spec"]).parent.exists()  # the private dir is gone afterwards
    assert lines[0] == {"fingerprint": FP, "bundle_sha256": sha, "readiness": _census(50)["readiness"],
                        "status": "LOOKED", "result": {"pass": False}}  # fmt: skip


@pytest.mark.parametrize(
    ("dry", "dry_rc", "status"),
    [
        (_census(49), 0, "NOT_READY"),
        (_census(0), 0, "NOT_READY"),
        (_census(60, n=40), 0, "NOT_READY"),  # a census for another n
        ({"mode": "forward_look_dry_run", "refused": "QUOTE_SOURCE_CHANGED: x"}, 2, "ERROR"),
        (_census(50), 1, "ERROR"),
        (..., 0, "ERROR"),  # unparseable stdout
    ],
)  # fmt: skip
def test_no_look_unless_ready(tmp_path, capsys, dry: Any, dry_rc: int, status: str) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=dry, dry_rc=dry_rc)
    rc, lines = _main(tmp_path, [_charge(sha)], steps, capsys)
    assert steps.kinds() == ["dry"]  # never the look
    assert lines[0]["status"] == status and rc == (0 if status == "NOT_READY" else 1)


def test_the_gate_is_hunt_forwards(tmp_path, capsys, monkeypatch) -> None:
    sha = _bundle(tmp_path / "b")
    seen: list[Any] = []
    monkeypatch.setattr(hf, "ready_to_look", lambda rc, out, n: seen.append((rc, n)) or False)
    steps = Steps(dry=_census(50))
    _main(tmp_path, [_charge(sha, n=50)], steps, capsys)
    assert seen == [(0, 50)] and steps.kinds() == ["dry"]


def test_a_failed_look_is_an_error(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    rc, lines = _main(tmp_path, [_charge(sha)], Steps(look_rc=1), capsys)
    assert rc == 1 and lines[0]["status"] == "ERROR" and lines[0]["look_exit"] == 1


# ── v4: a fresh extract in a private dir, gone afterwards ──────────────────────


def test_a_v4_charge_is_read_from_a_fresh_local_extract(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=_census(50))
    rc, lines = _main(tmp_path, [_charge(sha, source=V4)], steps, capsys)
    assert rc == 0 and steps.kinds() == ["extract", "dry", "look"]
    ex = steps.calls[0]
    flags = dict(zip(ex[2::2], ex[3::2], strict=False))
    assert (flags["--start"], flags["--end"], flags["--grid-s"]) == ("2026-11-02", TODAY, "3600")
    assert ex[-1] == "--local" and "--ssh-host" not in ex
    out = flags["--out"]
    assert all(c[c.index("--wx-quotes-v4") + 1] == out for c in steps.calls[1:])
    import hashlib

    assert lines[0]["extract_sha256"] == hashlib.sha256(b"\x1f\x8b fake extract").hexdigest()
    (d,) = set(steps.dirs)
    assert not d.exists()  # the private dir and its extract are deleted


def test_the_private_dir_is_this_users_only(tmp_path, capsys, monkeypatch) -> None:
    sha = _bundle(tmp_path / "b")
    modes: list[int] = []

    class Peek(Steps):
        def __call__(self, argv):
            d = Path(argv[argv.index("--out") + 1]).parent if "--out" in argv else None
            if d is not None:
                modes.append(d.stat().st_mode & 0o777)
            return super().__call__(argv)

    _main(tmp_path, [_charge(sha, source=V4)], Peek(), capsys)
    assert modes == [0o700]


@pytest.mark.parametrize("cadence", [30, 7200, "3600", None])
def test_a_v4_charge_with_an_unusable_cadence_is_an_error(tmp_path, capsys, cadence) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps()
    rc, lines = _main(tmp_path, [_charge(sha, source={**V4, "cadence_s": cadence})], steps, capsys)
    assert rc == 1 and lines[0]["status"] == "ERROR" and steps.calls == []


@pytest.mark.parametrize("partial", [False, True])
def test_a_failed_extract_is_an_error_and_no_look(tmp_path, capsys, partial: bool) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(extract_rc=1, partial=partial)
    rc, lines = _main(tmp_path, [_charge(sha, source=V4)], steps, capsys)
    assert rc == 1 and steps.kinds() == ["extract"] and lines[0]["status"] == "ERROR"
    assert not any(d.exists() for d in steps.dirs)


# ── the run ────────────────────────────────────────────────────────────────────


def test_an_unreadable_ledger_fails_the_run(tmp_path, capsys) -> None:
    rc, lines = _main(tmp_path, [], Steps(), capsys, fail=True)
    assert rc == 1 and lines[0]["status"] == "ERROR" and "ledger read" in lines[0]["why"]


def test_an_overlapping_run_exits_5(tmp_path, capsys) -> None:
    import fcntl

    with open(tmp_path / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc, lines = _main(tmp_path, [], Steps(), capsys)
    assert rc == 5 and lines[0]["status"] == "LOCKED"


def test_one_bad_charge_does_not_stop_the_others(tmp_path, capsys) -> None:
    good = "a" * 64
    sha = _bundle(tmp_path / "b", fp=good)
    steps = Steps(dry=_census(50))
    rc, lines = _main(tmp_path, [_charge("1" * 64, fp="b" * 64), _charge(sha, fp=good)],
                      steps, capsys)  # fmt: skip
    assert rc == 1 and [x.get("status") for x in lines] == ["LOOKED", "UNRUNNABLE", "DONE"]


def test_every_flag_the_daily_look_passes_is_run_specs() -> None:
    """The commands are run_spec's and the extract's own flags (no typo becomes argparse's
    exit 2, an ERROR every day)."""
    text = (REPO / "scripts/hunt/run_spec.py").read_text()
    body = text[text.index("def forward_look_main") : text.index("def _main")]
    declared = set(re.findall(r'"(--[a-z0-9-]+)"', body)) | {"--ledger", "--ssh-host"}
    src = (REPO / "scripts/hunt/forward_look_daily.py").read_text()
    used = set(
        re.findall(r'"(--[a-z0-9-]+)"', src[src.index("def look_one") : src.index("def main")])
    )

    def flags(rel: str) -> set[str]:
        return set(re.findall(r'"(--[a-z0-9-]+)"', (REPO / rel).read_text()))

    extract = flags("scripts/hunt/wx20_book_extract.py")
    crypto = flags("scripts/hunt/crypto_book_extract.py")
    assert used <= declared | extract | crypto, used - declared - extract - crypto
    assert {"--start", "--end", "--grid-s", "--out", "--local"} <= extract
    assert {"--start", "--end", "--grid-s", "--out", "--local", "--series"} <= crypto


# ── the ledger is named, never defaulted (tau 2026-10-24, the canary) ──────────


def test_the_daily_look_names_its_ledger(tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock")],
                   run=lambda a: pytest.fail("no step"),
                   runner=lambda **k: pytest.fail("no read"))  # fmt: skip
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("ledger", "want"),
    [(("--ledger", "gmk"), ["--ledger", "gmk", "--ssh-host", "local"]),
     (("--ledger", "dev", "--dev-database", "sibyl_gmk_test", "--ssh-host", "gmk-ts"),
      ["--ledger", "dev", "--ssh-host", "gmk-ts", "--dev-database", "sibyl_gmk_test"])],
)  # fmt: skip
def test_run_spec_gets_the_named_ledger(tmp_path, capsys, ledger, want) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=_census(50))
    rc, _ = _main(tmp_path, [_charge(sha)], steps, capsys, ledger=ledger)
    assert rc == 0 and steps.kinds() == ["dry", "look"]
    for argv in steps.calls:
        tail = argv[argv.index("--ledger") :]
        assert [a for a in tail if a != "--dry-run"] == want


@pytest.mark.parametrize(
    ("argv", "want"),
    [(["--ledger", "gmk"], ("psql", (), {})),
     (["--ledger", "gmk", "--ssh-host", "gmk-ts"], ("ssh", "gmk-ts")),
     (["--ledger", "dev"], ("psql", (), {"container": "sibyl-mac-db-1", "database": "sibyl_gmk"})),
     (["--ledger", "dev", "--dev-database", "sibyl_gmk_test"],
      ("psql", (), {"container": "sibyl-mac-db-1", "database": "sibyl_gmk_test"}))],
)  # fmt: skip
def test_the_ledger_is_read_from_the_copy_run_spec_reads(tmp_path, monkeypatch, capsys,
                                                         argv, want) -> None:  # fmt: skip
    seen: list[Any] = []
    monkeypatch.setattr(lr.bp, "psql_runner",
                        lambda prefix, **kw: seen.append(("psql", tuple(prefix), kw)) or Ledger([]))  # fmt: skip
    monkeypatch.setattr(lr.bp, "ssh_runner", lambda host: seen.append(("ssh", host)) or Ledger([]))
    rc = daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock"),
                     *argv], run=lambda a: pytest.fail("no charge"))  # fmt: skip
    assert rc == 0 and seen == [want]
    # and it is run_spec's own read path for the same flags
    import argparse

    rs = _load("hunt_run_spec", "scripts/hunt/run_spec.py")
    seen.clear()
    flags = dict(zip(argv[::2], argv[1::2], strict=True))
    rs.look_runner(argparse.Namespace(ledger=flags["--ledger"],
                                      dev_database=flags.get("--dev-database", "sibyl_gmk"),
                                      ssh_host=flags.get("--ssh-host", "local"),
                                      data_ssh_host=None))  # fmt: skip
    assert seen == [want]


def test_the_unit_runs_the_daily_look_against_gmk() -> None:
    unit = (REPO / "deploy/systemd-user/sibyl-hunt-forward-look.service").read_text()
    (line,) = [x for x in unit.splitlines() if x.startswith("ExecStart=")]
    args = line.split()[2:]
    assert line.split()[1].endswith("scripts/hunt/forward_look_daily.py")
    assert args == ["--ledger", "gmk", "--ssh-host", "local"]


def test_extract_local_is_the_ssh_programs_command_without_ssh() -> None:
    ex = _load("hunt_wx20_book_extract", "scripts/hunt/wx20_book_extract.py")
    import shlex

    remote = ex.remote_argv("2026-11-02", TODAY, 3600, "gmk")
    local = ex.remote_argv("2026-11-02", TODAY, 3600, None)
    assert remote[:4] == ["ssh", "-o", "BatchMode=yes", "gmk"]
    assert shlex.split(remote[4]) == local and local[:3] == ["nice", "-n", "19"]


# ── the data host (--data-ssh-host): run_spec reads the rows there; the daily look's own
# read is the LEDGER, and stays on the --ledger target ──────────────────────────────


def _split_targets(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> list[Any]:
    seen: list[Any] = []

    def psql(prefix: Any, **kw: Any) -> Any:
        seen.append(("psql", tuple(prefix), kw))
        return Ledger(rows)

    def ssh(host: str) -> Any:
        seen.append(("ssh", host))
        return lambda **k: pytest.fail(f"{k['name']} ran on the data host")

    monkeypatch.setattr(lr.bp, "psql_runner", psql)
    monkeypatch.setattr(lr.bp, "ssh_runner", ssh)
    return seen


def test_the_data_host_reaches_run_spec_and_the_ledger_read_stays_on_the_ledger(
    tmp_path, monkeypatch, capsys
) -> None:
    sha = _bundle(tmp_path / "b")
    seen = _split_targets(monkeypatch, [_charge(sha)])
    steps = Steps(dry=_census(50))
    rc = daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock"),
                     "--ledger", "dev", "--ssh-host", "gmk", "--data-ssh-host", "gmk-ts"],
                    run=steps)  # fmt: skip
    assert rc == 0 and steps.kinds() == ["dry", "look"]
    # the ledger read: the dev copy (a call on the data host fails the test)
    assert seen == [("psql", (), {"container": "sibyl-mac-db-1", "database": "sibyl_gmk"}),
                    ("ssh", "gmk-ts")]  # fmt: skip
    for argv in steps.calls:
        tail = [a for a in argv[argv.index("--ledger") :] if a != "--dry-run"]
        assert tail == ["--ledger", "dev", "--ssh-host", "gmk", "--dev-database", "sibyl_gmk",
                        "--data-ssh-host", "gmk-ts"]  # fmt: skip


def test_a_v4_extract_reads_the_data_host(tmp_path, monkeypatch, capsys) -> None:
    """The v4 book is gmk's data too: with a data host the extract reads it there."""
    sha = _bundle(tmp_path / "b")
    _split_targets(monkeypatch, [_charge(sha, source=V4)])
    steps = Steps(dry=_census(50))
    rc = daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock"),
                     "--ledger", "dev", "--data-ssh-host", "gmk-ts"], run=steps)  # fmt: skip
    assert rc == 0 and steps.kinds() == ["extract", "dry", "look"]
    ex = steps.calls[0]
    assert ex[ex.index("--ssh-host") + 1] == "gmk-ts" and "--local" not in ex


def test_without_a_data_host_run_spec_gets_no_data_host_flag(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=_census(50))
    rc, _ = _main(tmp_path, [_charge(sha)], steps, capsys)
    assert rc == 0 and all("--data-ssh-host" not in a for a in steps.calls)


def test_a_daily_ledger_query_on_neither_list_is_refused(tmp_path, monkeypatch, capsys) -> None:
    """The daily look's ledger read goes through the same router: an unknown name runs
    nowhere and the run fails (exit 1), with no step run."""
    seen = _split_targets(monkeypatch, [])
    monkeypatch.setattr(lr, "LEDGER_QUERY", "look_mystery")
    rc = daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock"),
                     "--ledger", "dev", "--data-ssh-host", "gmk-ts"],
                    run=lambda a: pytest.fail("no step"))  # fmt: skip
    line = json.loads(capsys.readouterr().out.splitlines()[0])
    assert rc == 1 and line["status"] == "ERROR" and "UNROUTED" in line["why"]
    assert len(seen) == 2  # both runners made, neither called (Ledger asserts its name)


# ── crypto charges (crypto plan step 6) ──────────────────────────────────────────


CRYPTO_SPEC = {"domain": "crypto", "name": "c", "signal": {"rule_ref": RULE}}
CRYPTO_SRC = {"kind": "crypto_book_replay", "cadence_s": 300, "k_bands": 2,
              "anchor_public_lag_s": 900, "extract_file": "c.csv.gz", "extract_sha256": "a" * 64,
              "series": ["KXETH", "KXBTC"]}  # fmt: skip


@pytest.fixture()
def scored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness scores crypto one exposure unit per event (tau B1)."""
    monkeypatch.setattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset({"crypto"}), raising=False)


def _crypto_charge(sha: str, fp: str = FP) -> dict[str, Any]:
    row = _charge(sha, fp)
    detail = dict(row["reason_detail"])
    del detail["wx_quotes_source"]
    detail["crypto_quotes_source"] = CRYPTO_SRC
    return {**row, "reason_detail": detail, "domain": "crypto"}


def test_a_crypto_charge_is_read_from_a_fresh_crypto_recorder_extract(
    tmp_path, capsys, scored
) -> None:
    sha = _bundle(tmp_path / "b", spec=CRYPTO_SPEC)
    steps = Steps(dry=_census(50))
    rc, lines = _main(tmp_path, [_crypto_charge(sha)], steps, capsys)
    assert rc == 0 and steps.kinds() == ["extract", "dry", "look"], lines
    ex = steps.calls[0]
    assert ex[1].endswith("crypto_book_extract.py")
    flags = dict(zip(ex[2::2], ex[3::2], strict=False))
    assert (flags["--start"], flags["--end"], flags["--grid-s"]) == ("2026-11-02", TODAY, "300")
    assert flags["--series"] == "KXBTC,KXETH"  # the charge's, sorted
    assert ex[-1] == "--local"
    out = flags["--out"]
    for call in steps.calls[1:]:
        assert call[call.index("--crypto-quotes") + 1] == out and "--wx-quotes-v4" not in call
    assert lines[0]["status"] == "LOOKED" and "extract_sha256" in lines[0]


def test_both_domains_ledgers_are_read_and_each_charge_runs_once(tmp_path, capsys, scored) -> None:
    wsha = _bundle(tmp_path / "b")
    csha = _bundle(tmp_path / "b", fp="d" * 64, spec=CRYPTO_SPEC)
    steps = Steps(dry=_census(50))
    rows = [_charge(wsha), _crypto_charge(csha, fp="d" * 64)]
    rc, lines = _main(tmp_path, rows, steps, capsys)
    assert rc == 0 and [x["status"] for x in lines[:-1]] == ["LOOKED", "LOOKED"]
    assert lines[-1] == {"status": "DONE", "charges": 2, "failed": 0}


def test_a_bundle_of_another_domain_than_its_charge_is_unrunnable(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")  # a weather bundle
    steps = Steps()
    rc, lines = _main(tmp_path, [_crypto_charge(sha)], steps, capsys)
    assert rc == 1 and lines[0]["status"] == "UNRUNNABLE" and steps.calls == []
    assert "is not the charge's 'crypto'" in lines[0]["why"]


def test_a_crypto_charge_the_harness_cannot_score_is_not_ready_and_extracts_nothing(
    tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.delattr(hunt, "EXPOSURE_SCORING_DOMAINS", raising=False)
    sha = _bundle(tmp_path / "b", spec=CRYPTO_SPEC)
    steps = Steps()
    rc, lines = _main(tmp_path, [_crypto_charge(sha)], steps, capsys)
    assert rc == 0 and lines[0]["status"] == "NOT_READY" and steps.calls == []
    assert lines[0]["why"].startswith("EXPOSURE_SCORING_ABSENT")


def test_a_crypto_charge_without_a_series_is_an_error_not_an_extract(
    tmp_path, capsys, scored
) -> None:
    sha = _bundle(tmp_path / "b", spec=CRYPTO_SPEC)
    charge = _crypto_charge(sha)
    src = {k: v for k, v in CRYPTO_SRC.items() if k != "series"}
    charge["reason_detail"] = {**charge["reason_detail"], "crypto_quotes_source": src}
    steps = Steps()
    rc, lines = _main(tmp_path, [charge], steps, capsys)
    assert rc == 1 and lines[0]["status"] == "ERROR" and steps.calls == []


class OneDomainDown(Ledger):
    def __call__(self, *, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        if "domain = 'crypto'" in sql:
            raise lr.bp.BuildError("crypto ledger read: timeout")
        return super().__call__(name=name, sql=sql, variables=variables, timeout_s=timeout_s)


def test_a_failed_crypto_ledger_read_still_runs_the_weather_looks(tmp_path, capsys) -> None:
    sha = _bundle(tmp_path / "b")
    steps = Steps(dry=_census(50))
    rc = daily.main(["--bundle-dir", str(tmp_path / "b"), "--lock", str(tmp_path / "lock"),
                     "--ledger", "gmk"], run=steps, runner=OneDomainDown([_charge(sha)]))  # fmt: skip
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert rc == 1  # the unreadable domain fails the run
    assert lines[0] == {"status": "ERROR", "domain": "crypto",
                        "why": "ledger read: crypto ledger read: timeout"}  # fmt: skip
    assert [x["status"] for x in lines[1:]] == ["LOOKED", "DONE"]
    assert lines[-1] == {"status": "DONE", "charges": 1, "failed": 1}
