#!/usr/bin/env python3
"""Run one weather spec's PREFLIGHT, with its (c) size certificate on parallel workers: the
overnight certificate job (PLAN §20, tau 2026-10-22).

It is ``scripts/hunt/run_spec.py``'s preflight, unchanged in what it computes: the
refusals, controls (a)/(b) and the TRAIN checks, then :func:`hunt._size_n` (the path freeze
runs) at ``alpha_i(--slot)``, with the bootstrap-t's size checks by multinomial counts. The
only differences are how it runs: the count path's reps go to ``--workers`` processes
(every worker count gives bit-identical checks: each rep has its own seed), and a progress
log goes to ``--log``.

Inputs (files only; no venue, no network, no database is opened):

* ``--spec`` / ``--card``: JSON. The spec names the rule it is judged with in
  ``signal.rule_ref``, which must equal ``--rule``, and carries its ``calibration`` block
  and ``detectable_effect`` n.
* ``--rule``: ``path/to/file.py:function`` or ``package.module:function``.
* ``--train-sqlite``: the cycle packet's TRAIN sandbox (``train.sqlite``), read READ-ONLY
  through :func:`sibyl.research.hunt_weather.train_book`.

Resumable: every finished check is written to ``--cache`` (the same file ``run_spec.py``
reads by default, so a later preflight or validate of the same spec hits it). A restart
re-reads the finished checks and continues with the next one; a check cut off mid-way
reruns from its first rep. The final preflight JSON is written to ``--out`` (and stdout).

Usage::

    scripts/hunt/certify_spec.py --spec G1.spec.json --card W43.card.json \\
        --rule sibyl.research.hunt_rules:band_ttc_side \\
        --train-sqlite data/hunt/packets/2026-W43/weather/train.sqlite \\
        --workers 8 --log reports/hunt/cert/G1.log --out reports/hunt/cert/G1.json

Exit: 0 the preflight passed, 2 refused (its reason is in the JSON).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from sibyl.research import hunt

DEFAULT_CACHE = Path("data/hunt/calibration_cache.json")
#: A progress line every this many reps of a count-path check (and at its end).
DEFAULT_LOG_EVERY = 2_048


def _run_spec() -> Any:
    """``scripts/hunt/run_spec.py`` (a script, not a package), whose ``load_rule`` is the ONE
    loader: a catalog ref is bound to the spec's params by ``hunt_rules.rule_for``."""
    import importlib.util

    # Not a "hunt…spec" literal: ADR-032 A16 lets only verdicts.py spell the subject kind
    # (test_the_hunt_subject_kind_is_one_literal).
    name = "_certify_run_spec_cli"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("run_spec.py"))
    if spec is None or spec.loader is None:
        raise ImportError("scripts/hunt/run_spec.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class ProgressLog:
    """The certificate's progress, one timestamped line per event: each check's start,
    cache hit and result, and every ``every`` reps of a count-path check its reps done of
    the total, the rate, the ETA and the near-ties so far."""

    def __init__(self, out: TextIO, *, every: int = DEFAULT_LOG_EVERY,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:  # fmt: skip
        self.out = out
        self.every = every
        self.clock = clock
        self._next = every
        self._label = ""

    def line(self, text: str) -> None:
        self.out.write(f"{self.clock().isoformat(timespec='seconds')} {text}\n")
        self.out.flush()

    def __call__(self, e: dict[str, Any]) -> None:
        kind = e.get("event")
        if kind in ("check_start", "check_cached", "check_done"):
            self._label = (f"{e['kind']}@{e['alpha']:.6g} p={e['price']} "
                           f"method={e['method']}")  # fmt: skip
        if kind == "check_start":
            self._next = self.every
            self.line(f"START {self._label}")
        elif kind == "check_cached":
            self.line(f"CACHED {self._label} rate={e['rate']:.6f}")
        elif kind == "check_done":
            self.line(f"DONE {self._label} rate={e['rate']:.6f} ok={e['ok']} "
                      f"near_ties={e['near_ties']}")  # fmt: skip
        elif kind == "reps":
            done, total = int(e["done"]), int(e["total"])
            if done < self._next and done < total:
                return
            while self._next <= done:
                self._next += self.every
            rate = done / e["elapsed_s"] if e["elapsed_s"] > 0 else float("inf")
            eta = (total - done) / rate if rate > 0 else float("inf")
            self.line(f"REPS {self._label} {done}/{total} {rate:.2f} reps/s "
                      f"eta={eta / 60:.1f} min near_ties={e['near_ties']}")  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--card", type=Path, required=True)
    p.add_argument("--rule", required=True)
    p.add_argument("--train-sqlite", type=Path, required=True)
    p.add_argument("--slot", type=int, default=1, help="the prospective slot (alpha_i)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--log", type=Path, required=True, help="the progress log (appended)")
    p.add_argument("--log-every", type=int, default=DEFAULT_LOG_EVERY)
    p.add_argument("--out", type=Path, required=True, help="the final preflight JSON")
    args = p.parse_args(argv)

    from sibyl.research import hunt_weather

    spec = json.loads(args.spec.read_text())
    card = json.loads(args.card.read_text())
    try:
        rule = _run_spec().load_rule(args.rule, spec)
    except hunt.SpecRefused as exc:
        text = json.dumps({"mode": "preflight", "refused": str(exc), "result": None}, indent=1)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n")
        print(text)
        return 2
    train, outcomes = hunt_weather.train_book(spec, args.train_sqlite)
    cache = hunt.CalibrationCache(args.cache)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    with args.log.open("a") as fh:
        log = ProgressLog(fh, every=args.log_every)
        log.line(f"BEGIN spec={args.spec} slot={args.slot} alpha={hunt.alpha_i(args.slot)!r} "
                 f"workers={args.workers} cache={args.cache}")  # fmt: skip
        with hunt.certificate_runtime(workers=args.workers, progress=log):
            pre = hunt.preflight(
                spec, card, rule, train=train, train_outcomes=outcomes, cache=cache,
                slot=args.slot, rule_ref=args.rule,
            )  # fmt: skip
        wall = time.monotonic() - t0
        log.line(f"END n={pre.n} refused={pre.refused!r} wall_s={wall:.0f}")
    out = {
        "mode": "preflight", "digest": pre.digest, "fingerprint": pre.fingerprint,
        "slot": pre.slot, "alpha": pre.alpha, "n": pre.n,
        "controls": [c.__dict__ for c in pre.controls],
        "calibration": [c.__dict__ for c in pre.calibration], "refused": pre.refused,
        "result": None, "workers": args.workers, "wall_s": round(wall, 1),
        # the sd-ratio guard's measurement, run before any (c)/(d) check
        "sd_ratio": pre.sd_ratio.detail() if pre.sd_ratio else None,
    }  # fmt: skip
    if hunt.size_unverified(spec):
        out["size_unverified"] = True
    text = json.dumps(out, indent=1, default=str)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text + "\n")
    print(text)
    return 2 if pre.refused else 0


if __name__ == "__main__":
    sys.exit(main())
