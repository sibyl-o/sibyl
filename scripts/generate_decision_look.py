#!/usr/bin/env python3
"""Generate the pre-registered wave-3 DECISION LOOK verdict.

Protocol: ``docs/preregistration/2026-08-19-decision-protocol.md`` (§3-§5).
This is the dated, decision-authoritative monthly look — DISTINCT from the daily
``paired_vs_control.json`` which §2 declares monitoring-only. It composes the
shipped primitives, unchanged:
  - ``monitoring.scoreboard_pairs.strategy_paired_daily`` — paired daily returns
    vs ``control_1n``, circular-block bootstrap → validation_p (means ≤ 0) and its
    mirror falsification_p (means ≥ 0);
  - ``research.backtest_gate.benjamini_hochberg`` — BH q=0.10, run SEPARATELY per
    direction over the FROZEN Family-A membership (m; non-evaluable enter at p=1.0);
  - ``research.strategy_tournament.deflated_sharpe_ratio`` — Gate 2 DSR on the
    sleeve's OWN net-of-cost returns with the global ``strategy_trials`` count;
  - manifest kill states (from ``kill_recommendations.json``) — the §4 kill path.

Then renders §5: VALIDATED / FALSIFIED / CONTINUATION (+ per-sleeve C-a/b/c/d) and
persists the full look table. READ-ONLY over the frozen returns series — never
mutates a sleeve or the control.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("generate_decision_look")

from sibyl.build import build_provenance
from sibyl.monitoring.scoreboard_pairs import strategy_paired_daily
from sibyl.research.backtest_gate import benjamini_hochberg
from sibyl.research.strategy_tournament import (
    deflated_sharpe_ratio,
    probabilistic_sharpe_ratio,
    sharpe_moments,
)

# `sleeve_stem` used to be DEFINED in this file. That is exactly why the writer
# of kill_recommendations.json could not call it and keyed its verdicts by bare
# `row.name` instead — one of the four mismatches that made the §4 kill path
# dead code. It now lives beside ManifestRow so both sides share one join key.
from sibyl.trading.sleeves.manifest import ManifestRow, load_manifest, sleeve_stem

#: The count named in the frozen protocol, with the date it was true.
#: A RECORD, not the governing value — amendment 02 §2 binds Gate 2 to the LIVE
#: non-quarantined count. Emitted in every look artifact beside the live number
#: so the frozen-vs-live tension stays visible instead of collapsing into one
#: unlabelled integer. Named for the EVENT rather than for look 1, because it is
#: emitted at every look and "look1" would read as stale by look 2.
N_TRIALS_AT_PREREGISTRATION_FREEZE = 12
FREEZE_DATE = "2026-07-09"

AMENDMENT_02 = "docs/preregistration/2026-08-19-decision-protocol-amendment-02.md"

CONTROL_STEM = "control_1n"
DEFAULT_RETURNS_DIR = Path("data/research/options_sleeve_returns")
DEFAULT_OUT_DIR = Path("data/research")
MIN_OBS = 30  # §4 evaluability floor (ADR-023 invariant 5)
BH_Q = 0.10  # §4 Gate 1 / falsification-path threshold
DSR_GATE = 0.95  # §4 Gate 2

# Family B — benchmarks (§3, m=3, INFORMATIONAL: reported in full, contribute to
# learning, but can NEVER trigger VALIDATED). No BH, no gates, no verdict impact.
# DELIBERATELY still the v1 name. The v1 series was invalidated 2026-08-19
# (lookahead engine; see scripts/write_benchmark_putwrite.py) and is frozen on
# disk — nothing extends it. This Wave-3 Family-B comparator is part of a
# FROZEN campaign, so it is neither re-pointed to `benchmark_putwrite_v2` nor
# silently fed repaired data under the old name: as the sleeves accrue dates
# the shared-date intersection with the frozen file shrinks below MIN_OBS and
# Family B degrades to non-evaluable, which the look's own note reports.
# Re-pointing requires a Wave-3 §9 entry, not a code edit.
PUTWRITE_BENCHMARK = "benchmark_putwrite"  # lives alongside the sleeves in returns_dir
PUTWRITE_ARMS = ("ocaml_vrp_harvest", "vrp_harvest_paper")  # §3 B-1, B-2
FUTURES_CHALLENGER = "futures_tsmom_mop"  # §3 B-3
FUTURES_BENCHMARK_ID = "futures_paper_book:sim"  # the :sim discriminator names the series
FUTURES_CHALLENGER_FILE = "futures_mop_returns.jsonl"  # in returns_dir.parent (data/research)
FUTURES_BENCHMARK_FILE = "futures_paper_book.jsonl"


__all__ = ["sleeve_stem"]  # re-exported; see the import above


def _load_returns(path: Path) -> dict[str, float]:
    """{date -> return} from a returns JSONL (fail-soft; skips corrupt/non-finite)."""
    if not path.exists():
        return {}
    out: dict[str, float] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            val = float(r["return"])
        except (ValueError, KeyError, TypeError):
            continue
        if math.isfinite(val):
            out[str(r["date"])] = val
    return out


@dataclass
class SleeveRow:
    """One Family-A sleeve's look row (persisted verbatim into the look table)."""

    stem: str
    n_obs: int
    evaluable: bool
    mean_delta: float | None
    validation_p: float | None
    falsification_p: float | None
    validation_q: float | None = None
    falsification_q: float | None = None
    dsr: float | None = None
    psr_diagnostic: float | None = None
    killed: bool = False
    gate1_excess: bool = False  # BH validation q < 0.10 AND evaluable
    gate2_deflated: bool = False  # DSR ≥ 0.95
    falsified: bool = False  # falsification BH q < 0.10 (evaluable) OR kill path
    branch: str = "PENDING"  # VALIDATED / FALSIFIED / C-a / C-b / C-c / C-d


def compute_sleeve_row(
    stem: str,
    *,
    returns_dir: Path,
    control_path: Path,
    n_trials: int,
    killed: bool,
    min_obs: int = MIN_OBS,
) -> SleeveRow:
    """Per-sleeve stats BEFORE the family-level BH pass. Evaluability = ≥min_obs
    paired obs on shared dates AND nonzero-variance paired-excess series (§4)."""
    path = returns_dir / f"{stem}.jsonl"
    cmp_ = strategy_paired_daily(
        challenger_returns_path=path,
        control_returns_path=control_path,
        challenger_id=stem,
    )
    n = cmp_.n_matched
    val_p = cmp_.p_value
    fal_p = cmp_.verdict_inputs.get("falsification_p")
    # §4(ii) nonzero-variance of the paired-excess series — read from the SAME
    # strategy_paired_daily computation as n (one authoritative source; no local
    # reload that could drift from the primitive's matching).
    excess_var = cmp_.verdict_inputs.get("excess_variance")
    evaluable = (n >= min_obs) and (excess_var is not None and excess_var > 0.0)

    # Gate 2 DSR + PSR-diagnostic on the sleeve's OWN net-of-cost returns (§4:
    # "not the excess series"). deflated_sharpe_ratio is exactly what
    # global_deflated_sharpe wraps once strategy_trials → n_trials is resolved.
    own = [v for _d, v in sorted(_load_returns(path).items())]
    dsr: float | None = None
    psr: float | None = None
    moments = sharpe_moments(own)
    if moments is not None and n_trials >= 1:
        sharpe, skew, kurt, nn = moments
        dsr = deflated_sharpe_ratio(sharpe, nn, n_trials, skew=skew, kurtosis=kurt)
        psr = probabilistic_sharpe_ratio(own, n_trials=n_trials)

    return SleeveRow(
        stem=stem,
        n_obs=n,
        evaluable=evaluable,
        mean_delta=cmp_.mean_delta,
        validation_p=val_p,
        falsification_p=fal_p,
        dsr=dsr,
        psr_diagnostic=psr,
        killed=killed,
        # §4: a non-evaluable sleeve cannot pass ANY gate — enforce in the data model.
        gate2_deflated=(evaluable and dsr is not None and dsr >= DSR_GATE),
    )


def _bh_direction(rows: list[SleeveRow], *, which: str, q: float) -> dict[str, float]:
    """BH q-values over the FROZEN family (§3 m frozen): a non-evaluable sleeve
    enters at p=1.0 (§4 — m never shrinks). Returns {stem: q}. `which` ∈
    {validation, falsification}."""
    pvals: dict[str, float] = {}
    for r in rows:
        p = r.validation_p if which == "validation" else r.falsification_p
        # Non-evaluable OR missing p → enters at p=1.0 (cannot pass, never shrinks m).
        pvals[r.stem] = 1.0 if (not r.evaluable or p is None) else float(p)
    _sig, qvalues = benjamini_hochberg(pvals, q=q)
    return qvalues


def apply_gates_and_branches(
    rows: list[SleeveRow], *, bh_q: float = BH_Q, dsr_gate: float = DSR_GATE
) -> None:
    """Fill BH q's, gates, falsified flags, and each sleeve's §5 sub-branch in place.
    Both BH runs use the frozen m = len(rows) (never the evaluable count)."""
    val_q = _bh_direction(rows, which="validation", q=bh_q)
    fal_q = _bh_direction(rows, which="falsification", q=bh_q)
    for r in rows:
        r.validation_q = val_q.get(r.stem)
        r.falsification_q = fal_q.get(r.stem)
        r.gate1_excess = r.evaluable and r.validation_q is not None and r.validation_q < bh_q
        # falsified: statistical path (evaluable AND falsification BH q < 0.10) OR kill path
        stat_falsified = r.evaluable and r.falsification_q is not None and r.falsification_q < bh_q
        r.falsified = bool(stat_falsified or r.killed)
        if r.killed:
            # Kill path (§4): an operator-executed kill IS falsification — a killed
            # sleeve can never validate the campaign, checked before the gates.
            r.branch = "FALSIFIED"
        elif r.gate1_excess and r.gate2_deflated:
            r.branch = "VALIDATED"
        elif r.falsified:
            r.branch = "FALSIFIED"
        elif not r.evaluable:
            r.branch = "C-d"  # non-evaluable
        elif r.gate1_excess and not r.gate2_deflated:
            r.branch = "C-a"  # real excess, not yet deflation-significant
        elif (not r.gate1_excess) and r.gate2_deflated:
            r.branch = "C-b"  # absolute perf without relative excess
        else:
            r.branch = "C-c"  # neither gate


def classify_look(rows: list[SleeveRow]) -> tuple[str, str]:
    """§5 campaign verdict from the per-sleeve branches. Returns (verdict, reason)."""
    validated = [r.stem for r in rows if r.branch == "VALIDATED"]
    if validated:
        return "VALIDATED", f"Family-A sleeve(s) passed Gate 1 AND Gate 2: {validated}"
    # FALSIFIED requires EVERY sleeve individually falsified. A non-evaluable sleeve
    # that was NOT kill-path falsified BLOCKS this branch → CONTINUATION (§5).
    blockers = [r.stem for r in rows if not r.falsified]
    if not blockers:
        return "FALSIFIED", "every Family-A sleeve individually falsified"
    non_eval_blockers = [r.stem for r in rows if (not r.falsified and not r.evaluable)]
    reason = "CONTINUATION (expected at look 1: VALIDATED near-impossible at n≈30, §4)"
    if non_eval_blockers:
        reason += f"; non-evaluable non-killed sleeves block FALSIFIED: {non_eval_blockers}"
    return "CONTINUATION", reason


@dataclass
class BenchmarkRow:
    """One Family-B benchmark comparison (informational; no gates, no verdict)."""

    challenger: str
    benchmark: str
    available: bool
    n_obs: int = 0
    evaluable: bool = False
    mean_delta: float | None = None
    validation_p: float | None = None
    falsification_p: float | None = None
    diagnostic_only: bool = False  # §3 futures fallback (series not wired at this look)


def compute_benchmark_row(
    *,
    challenger_path: Path,
    benchmark_path: Path,
    challenger_id: str,
    benchmark_id: str,
    min_obs: int = MIN_OBS,
) -> BenchmarkRow:
    """Informational paired comparison vs a Family-B benchmark. Same primitive as
    Family A, but NO BH / gates / falsification — §3 forbids Family B from triggering
    VALIDATED. A missing series → available=False (never fabricated)."""
    if not challenger_path.exists() or not benchmark_path.exists():
        return BenchmarkRow(challenger=challenger_id, benchmark=benchmark_id, available=False)
    try:
        # benchmark_id is a reporting label only — the SERIES come from the explicit
        # paths; strategy_paired_daily never path-constructs from control_id. Family B
        # is informational, so a degenerate series fails SOFT to available=False and
        # must NEVER crash the verdict-bearing look (Family A, in contrast, fails loud).
        cmp_ = strategy_paired_daily(
            challenger_returns_path=challenger_path,
            control_returns_path=benchmark_path,
            challenger_id=challenger_id,
            control_id=benchmark_id,
        )
    except Exception:  # noqa: BLE001 — informational family, never block the look
        logger.warning(
            "family-B comparison %s vs %s failed — reported unavailable",
            challenger_id,
            benchmark_id,
            exc_info=True,
        )
        return BenchmarkRow(challenger=challenger_id, benchmark=benchmark_id, available=False)
    n = cmp_.n_matched
    excess_var = cmp_.verdict_inputs.get("excess_variance")
    return BenchmarkRow(
        challenger=challenger_id,
        benchmark=benchmark_id,
        available=True,
        n_obs=n,
        evaluable=(n >= min_obs) and (excess_var is not None and excess_var > 0.0),
        mean_delta=cmp_.mean_delta,
        validation_p=cmp_.p_value,
        falsification_p=cmp_.verdict_inputs.get("falsification_p"),
    )


def compute_family_b(
    returns_dir: Path,
    *,
    futures_challenger_path: Path | None = None,
    futures_benchmark_path: Path | None = None,
    min_obs: int = MIN_OBS,
) -> tuple[list[BenchmarkRow], int, str]:
    """§3 Family B: (rows, m_family_b, note). The two put-write arms live alongside the
    sleeves; the futures singleton compares against its own PSR benchmark (in
    returns_dir.parent by default). §3 FALLBACK: if the futures series is not wired,
    futures_tsmom_mop is diagnostic-only and m drops to 2 for this look."""
    pw = returns_dir / f"{PUTWRITE_BENCHMARK}.jsonl"
    rows = [
        compute_benchmark_row(
            challenger_path=returns_dir / f"{arm}.jsonl",
            benchmark_path=pw,
            challenger_id=arm,
            benchmark_id=PUTWRITE_BENCHMARK,
            min_obs=min_obs,
        )
        for arm in PUTWRITE_ARMS
    ]
    fut_c = futures_challenger_path or (returns_dir.parent / FUTURES_CHALLENGER_FILE)
    fut_b = futures_benchmark_path or (returns_dir.parent / FUTURES_BENCHMARK_FILE)
    note = ""
    if fut_c.exists() and fut_b.exists():
        rows.append(
            compute_benchmark_row(
                challenger_path=fut_c,
                benchmark_path=fut_b,
                challenger_id=FUTURES_CHALLENGER,
                benchmark_id=FUTURES_BENCHMARK_ID,
                min_obs=min_obs,
            )
        )
        m = 3
    else:
        rows.append(
            BenchmarkRow(
                challenger=FUTURES_CHALLENGER,
                benchmark=FUTURES_BENCHMARK_ID,
                available=False,
                diagnostic_only=True,
            )
        )
        m = 2
        note = "§3 fallback: futures comparison not wired → diagnostic-only, Family B m=2"
        # Surface it loudly: §3 sanctions the m=2 fallback at look 1, but a missing
        # futures series at a LATER look is a §8 data-quality defect the operator must
        # handle (move the look date) — never let it degrade to m=2 silently.
        logger.warning("family-B futures fallback fired (missing %s / %s) — %s", fut_c, fut_b, note)
    return rows, m, note


@dataclass
class DecisionLook:
    look_date: str
    generated_at: str
    n_trials: int
    m_family_a: int
    bh_q: float
    dsr_gate: float
    min_obs: int
    verdict: str
    verdict_reason: str
    m_family_b: int = 0
    family_a: list[dict[str, Any]] = field(default_factory=list)
    family_a_stems: list[str] = field(default_factory=list)
    family_b: list[dict[str, Any]] = field(default_factory=list)
    notes: str = ""


def generate_decision_look(
    *,
    look_date: str,
    returns_dir: Path = DEFAULT_RETURNS_DIR,
    manifest_path: Path | None = None,
    n_trials: int,
    kill_states: dict[str, bool] | None = None,
    min_obs: int = MIN_OBS,
    bh_q: float = BH_Q,
    dsr_gate: float = DSR_GATE,
) -> DecisionLook:
    """Compute the full §3-§5 look. `kill_states[stem]=True` marks a §4 kill-path
    falsification (from the daily kill_recommendations pipeline). n_trials is the
    global strategy_trials count as of the look date (frozen 12 at look 1, §3)."""
    rows_manifest = load_manifest(manifest_path) if manifest_path is not None else load_manifest()
    # Family A = active options-domain sleeves (m frozen at the look; §3).
    family_a_rows = [r for r in rows_manifest if r.domain == "options" and r.status == "active"]
    stems = [sleeve_stem(r) for r in family_a_rows]
    kill_states = kill_states or {}
    control_path = returns_dir / f"{CONTROL_STEM}.jsonl"

    sleeve_rows = [
        compute_sleeve_row(
            stem,
            returns_dir=returns_dir,
            control_path=control_path,
            n_trials=n_trials,
            killed=bool(kill_states.get(stem, False)),
            min_obs=min_obs,
        )
        for stem in stems
    ]
    apply_gates_and_branches(sleeve_rows, bh_q=bh_q, dsr_gate=dsr_gate)
    verdict, reason = classify_look(sleeve_rows)

    bench_rows, m_b, fb_note = compute_family_b(returns_dir, min_obs=min_obs)

    notes = "Family B is informational (§3): reported in full, cannot trigger VALIDATED."
    if fb_note:
        notes += " " + fb_note
    return DecisionLook(
        look_date=look_date,
        generated_at=datetime.now(UTC).isoformat(),
        n_trials=n_trials,
        m_family_a=len(sleeve_rows),
        m_family_b=m_b,
        bh_q=bh_q,
        dsr_gate=dsr_gate,
        min_obs=min_obs,
        verdict=verdict,
        verdict_reason=reason,
        family_a=[asdict(r) for r in sleeve_rows],
        family_a_stems=stems,
        family_b=[asdict(r) for r in bench_rows],
        notes=notes,
    )


def _load_kill_states(kill_path: Path) -> dict[str, bool]:
    """Read stem→killed from a kill_recommendations.json (the daily evaluate_kill
    artifact). Fail-soft to no kills (a missing file must not fabricate a kill)."""
    if not kill_path.exists():
        return {}
    try:
        payload = json.loads(kill_path.read_text())
    except (OSError, ValueError):
        return {}
    # A PRE-FIX artifact has `verdicts` but no `strategies`, so the loop below
    # would never run and a REAL kill would read as "no kills" — the exact bug
    # being repaired, reappearing via a stale file. Verified: an artifact
    # recording a 193.4%-of-base drawdown returned {}.
    #
    # An earlier revision of this fix instead accepted legacy field-name aliases
    # here, which was useless: a pre-fix artifact has no `strategies` key at all,
    # so the aliases were unreachable dead code that merely looked defensive.
    #
    # Refuse rather than compensate. The artifact is regenerated daily by
    # sibyl-options-sleeves.timer, so a pre-fix file at look time means the
    # pipeline is broken — and a broken pipeline must not be silently read as
    # "nothing to kill". An unanswerable question is not a negative answer.
    if "strategies" not in payload:
        raise ValueError(
            f"{kill_path} predates the kill-path repair (has 'verdicts', no 'strategies'). "
            "Reading it would report NO KILLS regardless of content. Re-run "
            "scripts/write_options_sleeve_returns.py to regenerate it."
        )

    states: dict[str, bool] = {}
    # `kill_recommended` is the ACTUAL KillVerdict field (kill_criteria.py). This
    # read used to ask for `kill` / `recommend_kill` — names that never existed —
    # under a top-level key `strategies` the writer never emitted, over a value
    # shape (dict) the writer never used (it wrote a list). Four independent
    # mismatches, so `_load_kill_states` returned {} on every run.
    for stem, entry in (payload.get("strategies") or {}).items():
        if isinstance(entry, dict):
            states[stem] = bool(entry.get("kill_recommended"))
    return states


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--look-date", required=True, help="the look date, YYYY-MM-DD")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "diagnostic run: writes decision_look_<date>.dryrun.json with "
            "status=dry_run, and is exempt from the amendment-02 §4a registry "
            "requirement. NEVER a look of record."
        ),
    )
    ap.add_argument("--returns-dir", type=Path, default=DEFAULT_RETURNS_DIR)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument(
        "--n-trials",
        type=int,
        default=None,
        help="global strategy_trials count (default: read from PG; 12 at look 1)",
    )
    ap.add_argument(
        "--kill-recommendations",
        type=Path,
        default=None,
        help="path to kill_recommendations.json for the §4 kill path",
    )
    args = ap.parse_args()

    # n_trials resolution — amendment 02 (2026-07-31).
    #
    # The protocol contains BOTH "Frozen for look 1: global strategy_trials = 12"
    # and "DSR at any look uses the count AS OF THAT LOOK DATE". Amendment 02
    # resolves that toward the LIVE non-quarantined count on three independent
    # grounds: the frozen text's own rule is dynamic; amendment 01's doctrine
    # that a knowingly-false statistic is dishonest in EITHER direction; and the
    # anti-gaming test (a frozen numeral would reward unbounded post-freeze
    # searching). The live count is also the HARDER bar, consistent with
    # amendment 02's standing rule that an ambiguity discovered by the operator
    # resolves AGAINST the operator's preferred outcome.
    #
    # Then: trust neither a bare default nor a bare argument. A value chosen by
    # a DEFAULT cites no rule — had the default been the frozen 12 it would have
    # been accepted just as silently in the other direction. So recount at
    # runtime and HARD-FAIL on disagreement; an integrity control that can
    # deviate silently is not a control.
    live_n_trials: int | None = None
    registry_error: str | None = None
    try:
        from sibyl.db import SibylDatabase
        from sibyl.research.strategy_trials import current_n_trials

        live_n_trials = current_n_trials(SibylDatabase())
    except Exception as exc:  # noqa: BLE001 — a dry-run must not require PG
        registry_error = f"{type(exc).__name__}: {exc}"
        print(f"WARN: strategy_trials read failed ({registry_error})", flush=True)

    # §4a — an unreadable registry POSTPONES a look of record; it never proceeds
    # on a pin. The governing value is definitionally unknown, pin or no pin: a
    # typed integer is a COMPARISON DEVICE, never an alternate source of truth.
    #
    # The first draft failed exactly here, and the asymmetry gave it away —
    # unpinned+unreadable errored while pinned+unreadable warned and PROCEEDED,
    # which is only coherent if a pin can substitute for the registry.
    if live_n_trials is None and not args.dry_run:
        print(
            "POSTPONED: the strategy_trials registry is unreadable, so the governing "
            f"n_trials is unknown ({registry_error}).\n"
            f"  {AMENDMENT_02} §4a: a look of record is POSTPONED and re-run when the\n"
            "  registry is readable; the count is taken as of the postponed look's own\n"
            "  date. Record the postponement in the campaign log. A pin cannot stand in\n"
            "  for the registry — it is the thing being checked, not the source of truth.",
            flush=True,
        )
        return 2

    n_trials = args.n_trials
    if n_trials is None:
        if live_n_trials is None:  # dry-run only, by the guard above
            print("ERROR: no --n-trials and the registry is unreadable", flush=True)
            return 2
        n_trials = live_n_trials
        print(
            f"NOTE: --n-trials not passed; using the live count ({n_trials}) per amendment 02. "
            "An unpinned run is a DIAGNOSTIC — the pin is the device that makes the operator "
            "state an expectation before the machine answers, and a run in which one could not "
            "have been surprised is not a look of record.",
            flush=True,
        )
    elif live_n_trials is not None and n_trials != live_n_trials:
        print(
            f"ERROR: --n-trials={n_trials} disagrees with the live non-quarantined registry "
            f"count ({live_n_trials}).\n"
            f"  {AMENDMENT_02} binds Gate 2 to the live count as of the look date. Either the\n"
            "  pin is stale or the registry moved — resolve that deliberately rather than\n"
            "  letting a look of record run on a number nothing verified.",
            flush=True,
        )
        return 2

    # §4b — the artifact's authority, computed at write time and NEVER null.
    # `live_non_quarantined: null` alone was ambiguous (unreadable? not
    # applicable? pre-amendment schema?) and nothing was bound to check it.
    if args.dry_run:
        status = "dry_run"
    elif args.n_trials is not None and live_n_trials == n_trials:
        status = "verified_pinned"
    else:
        # §4a returned early for every non-dry-run path where the registry was
        # unreadable, so `live_n_trials` is necessarily non-None here, and a
        # disagreeing pin already exited. The remaining case is exactly
        # "no pin, registry read fine".
        #
        # There USED to be a fourth `else: status = "unverified"` branch. A
        # truth-table walk proved it unreachable — and a dead branch in an
        # integrity control is not free: it advertises an operational state the
        # code cannot actually produce, so a reader trusts a case that was never
        # handled. The assertion below states the invariant instead, so if a
        # future edit to §4a makes this reachable it fails loudly rather than
        # silently labelling an artifact.
        assert live_n_trials is not None, "unreachable: §4a guarantees a readable registry here"
        status = "verified_unpinned"

    kill_path = args.kill_recommendations or (args.returns_dir.parent / "kill_recommendations.json")
    look = generate_decision_look(
        look_date=args.look_date,
        returns_dir=args.returns_dir,
        n_trials=n_trials,
        kill_states=_load_kill_states(kill_path),
    )

    # A dry-run must be NAME-distinguishable from a look of record. They used to
    # share `decision_look_<date>.json`, so an August diagnostic was
    # indistinguishable from the real thing on disk.
    suffix = ".dryrun.json" if args.dry_run else ".json"
    out_path = args.out_dir / f"decision_look_{args.look_date}{suffix}"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    # decision_look_<date>.json is the only look artifact that is not gitignored,
    # so it is the one place a reviewer can check the arithmetic without being on
    # the box — and the one place the frozen-vs-live tension stays visible
    # instead of collapsing into a single unlabelled integer.
    #
    # `status` is REQUIRED and never null: it is what makes §4b enforceable.
    # Gate 2 may only be evaluated from an artifact whose status is
    # `verified_pinned`; anything else is a diagnostic. Note also that the
    # EXISTENCE of an artifact for a date is not evidence a look of record ran
    # for it — a hard-fail leaves any earlier same-date artifact in place.
    #
    # The rule is CITED, not paraphrased: prose drifts from the document it
    # summarises, citations do not.
    payload = asdict(look)
    payload["n_trials_provenance"] = {
        "status": status,
        "governing": n_trials,
        "count_at_freeze": N_TRIALS_AT_PREREGISTRATION_FREEZE,
        "count_at_freeze_as_of": FREEZE_DATE,
        "live_non_quarantined": live_n_trials,
        "registry_error": registry_error,
        "amendment": AMENDMENT_02,
    }
    # Stamp the build that COMPUTED this verdict. decision_look_<date>.json is
    # the only look artifact that is NOT gitignored — the one thing a reviewer
    # can inspect after the fact without being on the box — so provenance
    # belongs here even though the upstream carriers are all local JSONL.
    # `source` travels with the sha because source="stamp_file" can over-claim
    # while source="env" cannot; conflating them would launder the caveat away.
    payload["build"] = build_provenance()
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(out_path)

    print(
        f"DECISION_LOOK {args.look_date}: {look.verdict} "
        f"(A m={look.m_family_a}, B m={look.m_family_b}, n_trials={look.n_trials}) → {out_path}",
        flush=True,
    )
    print(f"  {look.verdict_reason}", flush=True)
    print("  Family A (verdict-bearing):", flush=True)
    for r in look.family_a:
        print(
            f"    {r['stem']:<26} n={r['n_obs']:<3} eval={str(r['evaluable']):<5} "
            f"branch={r['branch']}",
            flush=True,
        )
    print("  Family B (informational — cannot trigger VALIDATED):", flush=True)
    for r in look.family_b:
        tag = (
            "diagnostic-only"
            if r["diagnostic_only"]
            else ("eval" if r["evaluable"] else "non-eval")
        )
        print(
            f"    {r['challenger']:<20} vs {r['benchmark']:<24} n={r['n_obs']:<3} {tag}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
