#!/usr/bin/env python3
"""The daily forward look (tau 2026-10-23, audit gap 10): every open weather or crypto
forward charge gets an outcome-blind dry run, and its ONE real look only when the dry run
says it is ready.

Run on gmk by ``sibyl-hunt-forward-look.service`` (a oneshot after the 18:30 ET
determinations capture; NOT enabled by the change that adds it), or by hand.

The ledger is named, never defaulted: ``--ledger gmk`` (of record; the unit passes it, with
``--ssh-host local`` on gmk) or ``--ledger dev`` (a Mac copy, ``--dev-database``, read from
the dev container and handed to run_spec, whose writes must then be to that same copy).
``--data-ssh-host H`` is handed to run_spec, which then reads the look's DATA (the exports)
from H's ``sibyl-db-1`` (and a v4 extract reads H's book); without it the data comes from
the ledger's target, as before. This script's own read is the ledger, routed by name
(``build_packets.LEDGER_SQL_NAMES``), so it stays on the ``--ledger`` target.

For each weather or crypto (:data:`DOMAINS`) ``forward_charge`` in the ledger with no
``forward`` verdict yet (read through the look reader's read-only path, run_spec's own for
the same flags, one ledger read per domain):

1. its REGISTRATION BUNDLE (:mod:`sibyl.research.hunt_forward`,
   ``data/hunt/forward/<fingerprint>.json``, committed by the operator) must exist, hash to
   the charge's ``registration_bundle_sha256``, name the charge's fingerprint and a rule the
   repository can run. Otherwise the charge is UNRUNNABLE: logged, and the run exits 1 (the
   fleet's failed-unit alert), never skipped silently;
2. the bundle's spec and card are written to a private temp dir (0700), deleted afterwards;
3. a v4 charge (``wx_quotes_source.kind == v4_book_replay``) gets a fresh extract of the v4
   recorder's book over [span start, today UTC] (``wx20_book_extract.py --local``, at the
   charge's cadence) into that dir; its sha256 is in the log line. A crypto charge
   (``crypto_quotes_source.kind == crypto_book_replay``) gets the same from the crypto
   recorder (``crypto_book_extract.py``), handed to run_spec as ``--crypto-quotes``;
4. ``run_spec.py --forward-look FP ... --dry-run`` (outcome-blind readiness);
5. the real ``--forward-look`` runs ONLY when :func:`hunt_forward.ready_to_look` holds for
   the dry run (exit 0, a readiness census for this charge, settled clusters >= the charged
   n). Every other outcome is NOT_READY or ERROR, and no look.

One JSON line per charge on stdout (the journal). Exit 0 when every charge was handled
(looked or not ready), 1 when any is UNRUNNABLE or ERRORED, 5 when another run holds the
lock. No Slack or paging (dro: delivery is ancillary): the journal and the failed-unit
state are the alert.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.research import hunt
from sibyl.research import hunt_forward as hf

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
RUN_SPEC = HERE / "run_spec.py"
EXTRACT = HERE / "wx20_book_extract.py"
CRYPTO_EXTRACT = HERE / "crypto_book_extract.py"
#: the domains whose forward charges this runs (each read from its own ledger rows)
DOMAINS = ("weather", "crypto")
LOCK = REPO / "data" / "hunt" / "forward_look_daily.lock"
STEP_TIMEOUT_S = 3600
#: ``--ledger dev``: the copy read by default (run_spec's own; the container is
#: ``build_packets.DEV_CONTAINER``)
DEV_DATABASE = "sibyl_gmk"

Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _look_reader() -> Any:
    name = "hunt_look_reader"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "look_reader.py")
        if spec is None or spec.loader is None:
            raise ImportError("scripts/hunt/look_reader.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=REPO, capture_output=True, text=True,
                          timeout=STEP_TIMEOUT_S, check=False)  # fmt: skip


def open_charges(ledger: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Every forward charge with no forward verdict, by fingerprint."""
    looked = {str(r.get("subject_fingerprint")) for r in ledger
              if r.get("stage") == hunt.STAGE_FORWARD}  # fmt: skip
    out = [dict(r) for r in ledger if r.get("stage") == hunt.STAGE_FWD_CHARGE
           and str(r.get("subject_fingerprint")) not in looked]  # fmt: skip
    return sorted(out, key=lambda r: str(r.get("subject_fingerprint")))


def _detail(charge: Mapping[str, Any]) -> dict[str, Any]:
    d = charge.get("reason_detail")
    if isinstance(d, str):
        d = json.loads(d)
    return dict(d) if isinstance(d, Mapping) else {}


def _bar(charge: Mapping[str, Any]) -> dict[str, Any]:
    b = charge.get("bar")
    if isinstance(b, str):
        b = json.loads(b)
    return dict(b) if isinstance(b, Mapping) else {}


def check_bundle(charge: Mapping[str, Any], root: Path) -> tuple[dict[str, Any], str]:
    """The charge's bundle and its sha256, or BundleError naming why it cannot run."""
    fp = str(charge.get("subject_fingerprint"))
    path = hf.bundle_path(fp, root)
    if not path.exists():
        raise hf.BundleError(f"no registration bundle {path.name} (commit it from the"
                             " --forward-register run)")  # fmt: skip
    bundle, sha = hf.load_bundle(path)
    want = _detail(charge).get("registration_bundle_sha256")
    if want is None:
        raise hf.BundleError("the charge records no registration_bundle_sha256")
    if sha != want:
        raise hf.BundleError(f"{path.name} hashes to {sha}, not the charged {want}")
    if bundle["fingerprint"] != fp:
        raise hf.BundleError(f"{path.name} names fingerprint {bundle['fingerprint']}")
    problem = hf.rule_ref_problem(bundle["rule_ref"])
    if problem:
        raise hf.BundleError(problem)
    domain = bundle["spec"].get("domain")
    if domain not in DOMAINS:
        raise hf.BundleError(f"domain {domain!r}: the daily look runs {list(DOMAINS)} only")
    if charge.get("domain", domain) != domain:
        raise hf.BundleError(f"the bundle's domain {domain!r} is not the charge's"
                             f" {charge.get('domain')!r}")  # fmt: skip
    return bundle, sha


def _json(proc: subprocess.CompletedProcess[str]) -> Any:
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


@contextlib.contextmanager
def _private_dir() -> Iterator[Path]:
    d = Path(tempfile.mkdtemp(prefix="hunt-fwd-"))  # mkdtemp: 0700, this user only
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def look_one(
    charge: Mapping[str, Any], *, bundles: Path, ledger: str, ssh_host: str, today_utc: str,
    dev_database: str = DEV_DATABASE, data_ssh_host: str | None = None, run: Run = _run,
    python: str = sys.executable,
) -> dict[str, Any]:  # fmt: skip
    """One charge: its log record (``status`` LOOKED, NOT_READY, UNRUNNABLE or ERROR)."""
    fp = str(charge.get("subject_fingerprint"))
    rec: dict[str, Any] = {"fingerprint": fp}
    try:
        bundle, sha = check_bundle(charge, bundles)
    except hf.BundleError as exc:
        return {**rec, "status": "UNRUNNABLE", "why": str(exc)}
    rec["bundle_sha256"] = sha
    detail, bar = _detail(charge), _bar(charge)
    n = detail.get("n")
    source = detail.get("wx_quotes_source") or {}
    crypto = detail.get("crypto_quotes_source") or {}
    with _private_dir() as d:
        (d / "spec.json").write_text(json.dumps(bundle["spec"]))
        (d / "card.json").write_text(json.dumps(bundle["card"]))
        base = [python, str(RUN_SPEC), "--forward-look", fp, "--spec", str(d / "spec.json"),
                "--card", str(d / "card.json"), "--rule", bundle["rule_ref"],
                "--ledger", ledger, "--ssh-host", ssh_host]  # fmt: skip
        if ledger == "dev":
            base += ["--dev-database", dev_database]  # the copy this run read the ledger from
        if data_ssh_host is not None:
            base += ["--data-ssh-host", data_ssh_host]  # run_spec reads the rows there
        if isinstance(source, Mapping) and source.get("kind") == hunt.QUOTE_SOURCE_V4:
            cadence = source.get("cadence_s")
            start = (bar.get("span") or {}).get("start")
            if not (type(cadence) is int and 60 <= cadence <= 3600) or not start:
                return {**rec, "status": "ERROR", "why": f"v4 charge: cadence {cadence!r},"
                        f" span start {start!r}"}  # fmt: skip
            out = d / "extract.csv.gz"
            ex = [python, str(EXTRACT), "--start", str(start), "--end", today_utc,
                  "--grid-s", str(cadence), "--out", str(out)]  # fmt: skip
            host = ssh_host if data_ssh_host is None else data_ssh_host  # the v4 book is DATA
            ex += ["--local"] if host == "local" else ["--ssh-host", host]
            proc = run(ex)
            if proc.returncode != 0 or not out.exists():
                return {**rec, "status": "ERROR", "why": f"extract exited {proc.returncode}:"
                        f" {proc.stderr[-300:]}"}  # fmt: skip
            rec["extract_sha256"] = hashlib.sha256(out.read_bytes()).hexdigest()
            base += ["--wx-quotes-v4", str(out)]
        if bundle["spec"].get("domain") == "crypto":
            # before any extract: a crypto look the harness cannot score yet is not ready
            # (tau B1), and the extract would be wasted work on gmk
            problem = _look_reader().exposure_scoring_problem("crypto")
            if problem:
                return {**rec, "status": "NOT_READY", "why": f"EXPOSURE_SCORING_ABSENT: {problem}"}
            if not (isinstance(crypto, Mapping)
                    and crypto.get("kind") == hunt.QUOTE_SOURCE_CRYPTO_REPLAY):  # fmt: skip
                return {**rec, "status": "ERROR", "why": f"crypto charge: source {crypto!r}"}
            cadence = crypto.get("cadence_s")
            start = (bar.get("span") or {}).get("start")
            series = hunt.crypto_series(crypto.get("series"))
            if not (type(cadence) is int and 60 <= cadence <= 3600) or not start:
                return {**rec, "status": "ERROR", "why": f"crypto charge: cadence {cadence!r},"
                        f" span start {start!r}"}  # fmt: skip
            if isinstance(series, str):
                return {**rec, "status": "ERROR", "why": f"crypto charge: {series}"}
            out = d / "crypto_extract.csv.gz"
            ex = [python, str(CRYPTO_EXTRACT), "--start", str(start), "--end", today_utc,
                  "--grid-s", str(cadence), "--series", ",".join(series),
                  "--out", str(out)]  # fmt: skip
            host = ssh_host if data_ssh_host is None else data_ssh_host  # the book is DATA
            ex += ["--local"] if host == "local" else ["--ssh-host", host]
            proc = run(ex)
            if proc.returncode != 0 or not out.exists():
                return {**rec, "status": "ERROR", "why": f"crypto extract exited"
                        f" {proc.returncode}: {proc.stderr[-300:]}"}  # fmt: skip
            rec["extract_sha256"] = hashlib.sha256(out.read_bytes()).hexdigest()
            base += ["--crypto-quotes", str(out)]
        dry = run([*base, "--dry-run"])
        census = _json(dry)
        rec["readiness"] = (census or {}).get("readiness") if isinstance(census, dict) else None
        if not hf.ready_to_look(dry.returncode, census, n if type(n) is int else -1):
            why = (census or {}).get("refused") if isinstance(census, dict) else None
            status = "NOT_READY" if dry.returncode == 0 and isinstance(census, dict) else "ERROR"
            return {**rec, "status": status, "dry_run_exit": dry.returncode,
                    **({"why": why} if why else {}),
                    **({} if status == "NOT_READY" else {"stderr": dry.stderr[-300:]})}  # fmt: skip
        look = run(base)
        result = _json(look)
        if look.returncode != 0 or not isinstance(result, dict) or "result" not in result:
            return {**rec, "status": "ERROR", "look_exit": look.returncode,
                    "stderr": look.stderr[-300:]}  # fmt: skip
        return {**rec, "status": "LOOKED", "result": result.get("result")}


def main(argv: list[str] | None = None, *, run: Run = _run, runner: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--ledger", choices=("dev", "gmk"), required=True,
                    help="gmk (the ledger of record) or dev (a Mac copy)")  # fmt: skip
    ap.add_argument("--dev-database", default=DEV_DATABASE,
                    help="--ledger dev: the copy read (and handed to run_spec)")  # fmt: skip
    ap.add_argument(
        "--ssh-host", default="local",
        help="'local' on gmk; an ssh alias by hand (the ledger's host with --ledger gmk)",
    )  # fmt: skip
    ap.add_argument("--data-ssh-host", default=None,
                    help="where run_spec reads the look's DATA (and the v4 extract): gmk's ssh"
                    " alias (default: the ledger's target)")  # fmt: skip
    ap.add_argument("--bundle-dir", type=Path, default=hf.BUNDLE_DIR)
    ap.add_argument("--lock", type=Path, default=LOCK)
    args = ap.parse_args(argv)
    lr = _look_reader()
    args.lock.parent.mkdir(parents=True, exist_ok=True)
    with open(args.lock, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "LOCKED", "lock": str(args.lock)}))
            return 5
        # run_spec.look_runner's read path for the same flags, routed by query name: this
        # run's one read is the LEDGER, so it stays on the --ledger target whatever the data
        # host (an injected ``runner``, tests, stands in for both targets, still routed)
        if runner is None:
            runner = lr.bp.routed_runner(*lr.bp.route_targets(
                args.ledger, ssh_host=args.ssh_host, dev_database=args.dev_database,
                data_ssh_host=args.data_ssh_host,
            ))  # fmt: skip
        else:
            runner = lr.bp.RoutedRunner(runner, runner)
        # each domain's ledger is read on its own: one unreadable domain is a failed run,
        # never a reason to skip the other domain's looks
        charges: list[dict[str, Any]] = []
        bad = 0
        for domain in DOMAINS:
            try:
                charges += [{**c, "domain": domain}
                            for c in open_charges(lr.read_ledger(runner, domain))]  # fmt: skip
            except Exception as exc:  # noqa: BLE001 — an unreadable ledger is a failed run
                print(json.dumps({"status": "ERROR", "domain": domain,
                                  "why": f"ledger read: {exc}"}), flush=True)  # fmt: skip
                bad += 1
        # the v4 recorder's parquet folders are UTC dates (its storage choice): the extract's
        # last folder is today's, on that basis
        today = civil_day(hunt._utcnow(), Basis.INTERNAL_UTC).isoformat()
        for charge in charges:
            rec = look_one(charge, bundles=args.bundle_dir, ledger=args.ledger,
                           ssh_host=args.ssh_host, today_utc=today,
                           dev_database=args.dev_database, data_ssh_host=args.data_ssh_host,
                           run=run)  # fmt: skip
            bad += rec["status"] in ("UNRUNNABLE", "ERROR")
            print(json.dumps(rec, default=str), flush=True)
        print(json.dumps({"status": "DONE", "charges": len(charges), "failed": bad}))
        return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
