#!/usr/bin/env python3
"""Oneshot: options trade log → per-strategy sleeve NAV → returns → tournament + scoreboard.

Phase 0 of the fast-domain flywheel (see docs/superpowers/specs/
2026-07-04-flywheel-fast-domain-design.md). SOLE WRITER of the sleeve
checkpoints. Per-sleeve fail-soft: an unmarkable sleeve WITHHOLDS today's point
(never fabricates a mark — ADR-021) but keeps its replayed checkpoint. Exit 0
unless the trade log itself is unreadable.

SOLE WRITER of data/research/tournament_state_options.json too — the 22:30
python-strat writer keeps its own tournament_state_options_python.json (W1-G
race fix).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.scoreboard import persist_strategy_series_point
from sibyl.research.strategy_tournament import (
    StrategyTournament,
    _load_returns,  # canonical CONTRACT reader (same one global_deflated_sharpe uses)
    global_deflated_sharpe,
    per_period_sharpe,
    probabilistic_sharpe_ratio,
)
from sibyl.research.tournament import default_state_path
from sibyl.trading.sleeves.kill_criteria import evaluate_kill
from sibyl.trading.sleeves.manifest import ManifestRow, sleeve_stem
from sibyl.trading.sleeves.options_sleeve import (
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    SleeveState,
    load_states,
    load_trade_log,
    mark_sleeve,
    save_state,
)
from sibyl.trading.sleeves.returns_writer import (
    append_nav_point,
    unattested_row_count,
    write_returns_jsonl,
)
from sibyl.trading.sleeves.scoring import (
    MIN_OBSERVATIONS,
    WINDOW_DAYS,
    persist_sleeve_point,
    score_sleeve,
)

logger = logging.getLogger("options_sleeves")

DEFAULT_TRADE_LOG = "data/options_trades.jsonl"
DEFAULT_SLEEVES_DIR = "data/sleeves"
DEFAULT_OUT_DIR = "data/research/options_sleeve_returns"
DEFAULT_STATE_PATH = str(default_state_path("options"))

# Phase-5 W1-D: the 1/N benchmark. NEVER a manifest row, NEVER a strategy_trials
# row, NEVER a tournament challenger — it is the yardstick, not a hypothesis.
CONTROL_MODEL_ID = "control_1n"

# Wave-3b's control (§9 amendment 2026-08-16). A DISTINCT name and file: the two
# controls compute different things and must never be confused for one another
# in a look table, a PSR series, or a paired comparison. Reserved exactly like
# CONTROL_MODEL_ID — never a manifest row, never a trial, never a challenger.
CONTROL_W3B_MODEL_ID = "control_1n_w3b"

# Phase-5 W2-B/E: the put-write benchmark series (scripts/write_benchmark_putwrite.py).
# Like control_1n it is a yardstick, never a hypothesis: RESERVED_NAMES blocks a
# manifest row; never in strategy_trials/the tournament; excluded from the 1/N mean.
BENCHMARK_MODEL_ID = "benchmark_putwrite"

# W2-E: the ONLY arms whose manifest `benchmark` prose pre-registered a put-write
# proxy (vrp_harvest :151 + vrp_harvest_paper :167 — verified; every other arm
# names a different benchmark and is deliberately NOT mapped here).
PUTWRITE_BENCHMARK_STEMS = ("ocaml_vrp_harvest", "vrp_harvest_paper")

# Phase-5 W2-C: PBO fold count. 6 contiguous equal blocks over >=30 daily obs
# (block >= 5 obs); probability_backtest_overfitting needs >= 4 folds.
PBO_N_BLOCKS = 6

# Board slack above the manifest family: the yardsticks never register, but a
# race between a manifest edit and this oneshot must degrade, not crash.
BOARD_SLACK = 2


def _board_cap(family_size: int | None) -> int:
    """Tournament board cap sized to the MANIFEST FAMILY, never below default.

    The 2026-08-04 crash: 10 ocaml sleeves filled the default 10-slot board
    exactly, so the 11th family arm (the python one, scored inside the kill
    loop) raised register_failed:max_active and the whole kill loop aborted.
    The family is pre-registered, not discovered — the cap must follow it.
    """
    from sibyl.research.tournament import MAX_ACTIVE_CHALLENGERS

    return max(MAX_ACTIVE_CHALLENGERS, (family_size or 0) + BOARD_SLACK)


def exit_code_from_summary(summary: dict[str, Any]) -> int:
    """Exit honesty (2026-08-05): systemd must not log "Finished" on a run
    that swallowed a failure or silently wrote nothing.

    1 iff (a) anything degraded (scoring/registration/kill-eval failures), or
    (b) the writer wrote zero points while some scored sleeve had reached the
    MIN_OBSERVATIONS floor — i.e. a point SHOULD have been written. The
    sub-floor accrual period (points REFUSED by design, n_obs < 30) exits 0.
    """
    if summary.get("degraded"):
        return 1
    if not summary.get("points_written") and int(summary.get("max_scored_n_obs") or 0) >= (
        MIN_OBSERVATIONS
    ):
        return 1
    return 0


def _by_stem(verdicts: list[dict], kill_rows: dict[str, ManifestRow]) -> dict[str, dict]:
    """Re-key verdicts by the decision look's JOIN KEY. Never silently drops one.

    The look reads ONLY this map, so a verdict missing from it is a kill the
    decision look can never see — the exact failure this whole change repairs.
    An earlier revision filtered with `if v.get("strategy") in kill_rows`, which
    made that omission SILENT.

    The filter was unreachable today (the writer only appends a verdict when
    `kill_rows.get(strategy)` is non-None), but it guarded the invariant rather
    than asserting it — and the obvious next change, evaluating kills for python
    runners too (so `vrp_harvest_paper` stops being unkillable), is exactly what
    would have started feeding it verdicts to drop. So: raise, loudly. A verdict
    without a manifest row has no computable stem, and a kill that cannot be
    keyed must not be quietly discarded.
    """
    missing = sorted({v.get("strategy") for v in verdicts if v.get("strategy") not in kill_rows})
    if missing:
        raise RuntimeError(
            f"kill verdicts with no manifest row: {missing} — their stem cannot be computed, "
            "and dropping them would hide a kill from the decision look"
        )
    return {sleeve_stem(kill_rows[v["strategy"]]): v for v in verdicts}


def admitted_strategies(trade_log_entries: Any) -> set[str]:
    """Strategies that have EVER placed an order — the accrual precondition.

    For 40 days this writer appended a flat NAV row every business day for 11
    arms, 9 of which had never placed a single order (`sibyl-strat@` was
    disabled with zero instances ever started). Those rows were the seeded
    capital base restated 29 times, and they counted toward M2's ">=30 rows"
    exactly as if they were evidence. A phantom's rows are worse than no rows,
    because they look like data.

    Admission asks only *did this thing ever attempt to produce*:

    * an arm that traded and later went quiet stays admitted — its silence is a
      real observation about a real producer, which is what the campaign
      exists to measure;
    * an arm that has never traded is unmeasured, not measured-as-flat;
    * ANY order status counts, including rejected. An order that errored still
      proves the producer tried, and narrowing to `filled` would reclassify a
      producer failing every submission — the likeliest real dead-ish state —
      as a phantom.

    Keyed on the trade log rather than process liveness on purpose: a process
    can be up and produce nothing, which is exactly what `sibyl-dx-paper` did
    for 390 cycles while reporting healthy.
    """
    admitted: set[str] = set()
    for entry in trade_log_entries or ():
        if not isinstance(entry, dict):
            continue
        strategy = entry.get("strategy")
        if isinstance(strategy, str) and strategy:
            admitted.add(strategy)
    return admitted


def producer_attestations(trade_log_entries: Any) -> dict[str, str]:
    """Per-strategy provenance for the NAV rows it will write.

    ``append_nav_point`` requires an ``attested_by`` string; this decides what
    the production caller puts in it. A constant marker would satisfy the type
    and re-open exactly the hole the field exists to close, so the string
    carries the two facts a reader needs to judge a row without leaving the
    file: *did this producer ever work* (``orders=N``) and *did it work
    recently* (``last=<date>``). An admitted-but-long-stale arm is otherwise
    indistinguishable from a healthy one — admission survives going quiet by
    design, which is right for the campaign and blind on its own.

    The date is the MAX over the arm's orders, not the last line seen: the
    trade log is append-only but not guaranteed sorted (concurrent writers,
    replayed archives), and reading position as recency would mis-date a
    producer in either direction.

    Degradation is visible rather than silent — an unparseable timestamp yields
    ``last=unknown`` instead of dropping the field, because a row missing the
    detail reads as a normal row.
    """
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}
    for entry in trade_log_entries or ():
        if not isinstance(entry, dict):
            continue
        strategy = entry.get("strategy")
        if not isinstance(strategy, str) or not strategy:
            continue
        counts[strategy] = counts.get(strategy, 0) + 1
        ts = entry.get("timestamp")
        if not isinstance(ts, str) or len(ts) < 10:
            continue
        day = ts[:10]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        if day > latest.get(strategy, ""):
            latest[strategy] = day
    return {s: f"orders={n};last={latest.get(s) or 'unknown'}" for s, n in sorted(counts.items())}


@dataclass(frozen=True)
class RosterJoin:
    """Campaign membership joined against who is actually producing.

    The admission gate is one-directional: it asks "is this roster member
    producing?" and never the converse. The converse is the dangerous one — an
    undeclared arm's returns join ``control_1n`` silently, and ``control_1n`` is
    the yardstick every other arm is measured against, so contaminating it
    biases the whole campaign rather than one series.
    """

    declared_but_silent: list[str]
    producing_but_undeclared: list[str]

    @property
    def clean(self) -> bool:
        return not self.declared_but_silent and not self.producing_but_undeclared


def roster_liveness_join(*, roster: Iterable[str], admitted: Iterable[str]) -> RosterJoin:
    """Both asymmetries between the declared campaign and the live producers."""
    declared = set(roster or ())
    live = set(admitted or ())
    return RosterJoin(
        declared_but_silent=sorted(declared - live),
        producing_but_undeclared=sorted(live - declared),
    )


def compute_control_1n(out_dir: Path, series_stems: list[str]) -> list[dict]:
    """Equal-weight mean of per-date returns across the family, SHARED dates only.

    Reads ``<out_dir>/<stem>.jsonl`` per stem (r_strategies CONTRACT shape);
    a missing/empty series is skipped fail-soft (an arm with no returns yet is
    simply not in the mean — its absence shrinks n_strategies, never fabricates
    a zero). Dates present in EVERY included series form the control's dates
    (a withheld day anywhere is withheld for the control too — a missing point,
    never a mislabeled one). Writes ``<out_dir>/control_1n.jsonl`` atomically;
    returns the rows written ([] -> nothing written).
    """
    series: list[dict[str, float]] = []
    for stem in series_stems:
        p = out_dir / f"{stem}.jsonl"
        if not p.exists():
            continue
        by_date: dict[str, float] = {}
        for i, line in enumerate(p.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                by_date[str(r["date"])] = float(r["return"])
            except (ValueError, KeyError, TypeError):
                logger.warning("control_1n: corrupt line %d in %s — skipped", i, p)
        if by_date:
            series.append(by_date)
    if not series:
        return []
    shared = sorted(set.intersection(*(set(s) for s in series)))
    rows = [
        {
            "date": d,
            "return": round(sum(s[d] for s in series) / len(series), 8),
            "n_strategies": len(series),
        }
        for d in shared
    ]
    if not rows:
        return []
    out = out_dir / f"{CONTROL_MODEL_ID}.jsonl"
    tmp = out.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    tmp.replace(out)
    return rows


def compute_control_evaluable_per_date(out_dir: Path, series_stems: list[str]) -> list[dict]:
    """Wave-3b control: equal-weight mean over members EVALUABLE ON EACH DATE.

    The §9 amendment of 2026-08-16. ``compute_control_1n`` (Wave 3, frozen and
    deliberately untouched) intersects dates across ALL members, which is a
    defensible convention until one member dies: `ocaml_butterfly` stopped
    emitting on 2026-07-16 and froze the control at 6 of 30 rows for the whole
    family, campaign-wide, for a month. One arm's death removed every
    subsequent date from every other arm.

    Here the date set is the UNION and each date averages the members present
    on it, so a dead member removes itself from later dates instead. The
    per-date ``n_strategies`` is recorded alongside so a shrinking family is
    VISIBLE in the series rather than inferred afterwards — a control whose
    membership silently changed would be a different yardstick each day with
    no record of which.

    This is NOT a fix applied to Wave 3. Wave 3's intersection semantics were
    correct for what they measured, its accrued series is untouched, and
    redefining a live campaign's yardstick is the one thing the protocol
    forbids outright. This function exists beside the frozen one, for a
    separate family.
    """
    series: list[dict[str, float]] = []
    for stem in series_stems:
        p = out_dir / f"{stem}.jsonl"
        if not p.exists():
            continue
        by_date: dict[str, float] = {}
        for i, line in enumerate(p.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                by_date[str(r["date"])] = float(r["return"])
            except (ValueError, KeyError, TypeError):
                logger.warning("control (w3b): corrupt line %d in %s — skipped", i, p)
        if by_date:
            series.append(by_date)
    if not series:
        return []
    all_dates = sorted(set().union(*(set(s) for s in series)))
    rows: list[dict] = []
    for d in all_dates:
        present = [s[d] for s in series if d in s]
        if not present:
            continue
        rows.append(
            {
                "date": d,
                "return": round(sum(present) / len(present), 8),
                "n_strategies": len(present),
            }
        )
    if not rows:
        return []
    out = out_dir / f"{CONTROL_W3B_MODEL_ID}.jsonl"
    tmp = out.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    tmp.replace(out)
    return rows


def _contiguous_block_sharpes(returns: list[float], n_blocks: int) -> list[float]:
    """Fold a return series into ``n_blocks`` CONTIGUOUS equal blocks; per-block Sharpe.

    The OLDEST ``len(returns) % n_blocks`` observations are dropped so every
    block is exactly equal-length over the MOST RECENT data — documented
    convention: recency kept, no ragged tail block (a short block's Sharpe is
    disproportionately noisy). ``per_period_sharpe`` returns 0.0 for a
    degenerate block, so a flat sleeve yields all-zero folds, not a crash.
    """
    block = len(returns) // n_blocks
    trimmed = returns[len(returns) - block * n_blocks :]
    return [per_period_sharpe(trimmed[i * block : (i + 1) * block]) for i in range(n_blocks)]


def write_paired_artifact(
    out_dir: Path, artifact_path: Path, stems: list[str], as_of: str
) -> dict[str, Any] | None:
    """data/research/paired_vs_control.json — per-strategy paired delta vs control_1n.

    Circular-block-bootstrap paired test (scoreboard_pairs.strategy_paired_daily).
    Entries below the 30-obs floor are RECORDED with published=false — the
    number exists, the claim doesn't (ADR-021). Fail-soft per strategy.
    Returns the payload, or None when there is no control series yet.
    """
    control_path = out_dir / f"{CONTROL_MODEL_ID}.jsonl"
    if not control_path.exists():
        return None
    from sibyl.monitoring.scoreboard_pairs import strategy_paired_daily

    strategies: dict[str, Any] = {}
    for stem in stems:
        if stem == CONTROL_MODEL_ID:
            continue
        p = out_dir / f"{stem}.jsonl"
        if not p.exists():
            continue
        try:
            cmp_ = strategy_paired_daily(
                challenger_returns_path=p,
                control_returns_path=control_path,
                challenger_id=stem,
            )
        except Exception:  # noqa: BLE001 — one bad series must not starve the artifact
            logger.warning("paired-vs-control: %s failed — skipped", stem, exc_info=True)
            continue
        strategies[stem] = {
            "delta_mean": cmp_.mean_delta,
            "ci_low": cmp_.delta_ci_low,
            "ci_high": cmp_.delta_ci_high,
            "p_value": cmp_.p_value,
            "n_obs": cmp_.n_matched,
            "block_len": cmp_.verdict_inputs.get("block_len"),
            "published": cmp_.n_matched >= MIN_OBSERVATIONS,
        }

    # ── Phase-5 W2-D: per-run BH-FDR annotation over the PUBLISHED family ──
    # Family = published entries with a p-value (one-sided block-bootstrap p vs
    # control_1n). Per-run scope only — the campaign-wide budget across daily
    # runs is an ADR-023 open question, deliberately NOT claimed here. The
    # Task-5 benchmark deltas are a DIFFERENT family and carry no BH keys.
    from sibyl.research.backtest_gate import DEFAULT_FDR_Q, benjamini_hochberg

    family = {
        stem: float(entry["p_value"])
        for stem, entry in strategies.items()
        if entry["published"] and entry["p_value"] is not None
    }
    significant: set[str] = set()
    qvalues: dict[str, float] = {}
    if family:
        significant, qvalues = benjamini_hochberg(family, q=DEFAULT_FDR_Q)
    for stem, entry in strategies.items():
        if stem in family:
            entry["q_value"] = qvalues.get(stem)
            entry["bh_significant"] = stem in significant
        else:
            entry["q_value"] = None
            entry["bh_significant"] = None

    # ── Phase-5 W2-E: paired deltas vs the PRE-REGISTERED put-write benchmark ──
    # A separate family from control_1n: separate top-level key, no BH keys.
    benchmark_path = out_dir / f"{BENCHMARK_MODEL_ID}.jsonl"
    putwrite: dict[str, Any] = {
        "control": BENCHMARK_MODEL_ID,
        "available": benchmark_path.exists(),
        "arms": [s for s in PUTWRITE_BENCHMARK_STEMS if s in stems],
        "strategies": {},
    }
    if putwrite["available"]:
        for stem in putwrite["arms"]:
            p = out_dir / f"{stem}.jsonl"
            if not p.exists():
                continue
            try:
                cmp_ = strategy_paired_daily(
                    challenger_returns_path=p,
                    control_returns_path=benchmark_path,
                    challenger_id=stem,
                    control_id=BENCHMARK_MODEL_ID,
                )
            except Exception:  # noqa: BLE001 — one bad series must not starve the artifact
                logger.warning("paired-vs-benchmark: %s failed — skipped", stem, exc_info=True)
                continue
            putwrite["strategies"][stem] = {
                "delta_mean": cmp_.mean_delta,
                "ci_low": cmp_.delta_ci_low,
                "ci_high": cmp_.delta_ci_high,
                "p_value": cmp_.p_value,
                "n_obs": cmp_.n_matched,
                "block_len": cmp_.verdict_inputs.get("block_len"),
                "published": cmp_.n_matched >= MIN_OBSERVATIONS,
            }

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "as_of": as_of,
        "control": CONTROL_MODEL_ID,
        "min_publish_obs": MIN_OBSERVATIONS,
        "strategies": strategies,
        "bh_scope": "per-run",
        "bh_q": DEFAULT_FDR_Q,
        "benchmarks": {"putwrite": putwrite},
    }
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = artifact_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(artifact_path)
    return payload


def _read_nav_history(sleeves_dir: Path, strategy: str) -> list[int]:
    """nav_cents series (ascending) from history_<strategy>.jsonl; fail-soft []."""
    p = sleeves_dir / f"history_{strategy}.jsonl"
    if not p.exists():
        return []
    out: list[int] = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(int(json.loads(line)["nav_cents"]))
        except (ValueError, KeyError, TypeError):
            continue
    return out


async def run_once(
    *,
    trade_log: Path,
    sleeves_dir: Path,
    out_dir: Path,
    state_path: str,
    as_of: str,
    snapshot_fn,
    settlement_price_cents_fn=None,
    db: Any,
    pre_registered: list[str] | None = None,
    family_size: int | None = None,
    data_root: Path = Path("data"),
    control_stems: list[str] | None = None,
    w3b_stems: list[str] | None = None,
    kill_rows: dict[str, ManifestRow] | None = None,
) -> dict[str, Any]:
    """One full pass; returns a summary dict (tested directly, ports injected)."""
    ledger = OptionsSleeveLedger(load_states(sleeves_dir))
    entries = list(load_trade_log(trade_log))
    states = ledger.replay(entries)
    admitted = admitted_strategies(entries)
    attestations = producer_attestations(entries)
    logger.info(
        "sleeve booking: %d legs at NBBO mid, %d at limit/fill (W2-A)",
        ledger.legs_mid_booked,
        ledger.legs_limit_booked,
    )
    # Phase-4 pre-registration seeds every ACTIVE manifest arm so the PSR family
    # covers the pre-registered family rather than just the traded arms.
    #
    # POLICY REVERSED 2026-08-17. This block used to end "an untraded arm still
    # accrues a (flat) NAV series" — and that is precisely what produced 40 days
    # of phantom evidence: 9 of 11 arms accrued 29 rows each, every row the
    # seeded capital base restated, while `sibyl-strat@` sat disabled with zero
    # instances ever started. M2 counted those rows toward its ">=30" floor.
    # Seeding still happens (an arm must exist to be admitted the day it trades)
    # but the admission gate below refuses to ACCRUE for an arm that has never
    # produced anything.
    for name in pre_registered or []:
        if name in (CONTROL_MODEL_ID, BENCHMARK_MODEL_ID):
            continue  # yardsticks are never sleeves
        states.setdefault(name, SleeveState(strategy=name))
    tournament = StrategyTournament(
        domain="options", state_path=state_path, max_active=_board_cap(family_size)
    )
    if admitted:
        logger.info("sleeve admission: %d strategies have ever traded", len(admitted))
    else:
        logger.warning(
            "sleeve admission: NO strategy has ever traded — no sleeve will accrue today"
        )
    processed: list[str] = []
    withheld: list[str] = []
    degraded: list[str] = []
    scored: list[tuple[str, str]] = []  # (strategy, returns_path)
    unadmitted: list[str] = []
    for strategy in sorted(states):
        state = states[strategy]
        # ADMISSION GATE. A sleeve whose producer has never placed an order has
        # not been measured flat — it has not been measured at all, and its row
        # would be the seeded capital base restated. Nine of eleven arms
        # accrued 29 such rows each while `sibyl-strat@` sat disabled with zero
        # instances ever started, and M2 counted them toward its ">=30 rows".
        #
        # No mark, no NAV point, no score. The checkpoint is still saved so
        # replay stays intact and the arm can start accruing the day it trades.
        if strategy not in admitted:
            unadmitted.append(strategy)
            save_state(state, sleeves_dir)
            continue
        try:
            nav = await mark_sleeve(
                state,
                snapshot_fn,
                as_of=as_of,
                settlement_price_cents_fn=settlement_price_cents_fn,
            )
        except SleeveMarkUnavailable as exc:
            logger.warning("sleeve %s: unmarkable (%s) — point WITHHELD today", strategy, exc)
            save_state(state, sleeves_dir)  # replay survives; the POINT is withheld
            withheld.append(strategy)
            continue
        except Exception:  # noqa: BLE001 — per-sleeve fail-soft: a mark error must not kill other sleeves
            logger.warning("sleeve %s: mark FAILED — point WITHHELD today", strategy, exc_info=True)
            save_state(state, sleeves_dir)
            withheld.append(strategy)
            continue
        save_state(state, sleeves_dir)
        hist = sleeves_dir / f"history_{strategy}.jsonl"
        # Provenance is REQUIRED, and it names the real producer: how many
        # orders this arm has ever placed and when it last placed one. Indexed,
        # not `.get`-defaulted — `attestations` and `admitted` are derived from
        # the same entries by the same filter, so a miss is an impossible state
        # that should fail loudly rather than write a row vouched for by "".
        append_nav_point(hist, as_of, nav, attested_by=attestations[strategy])
        rp = out_dir / f"ocaml_{strategy}.jsonl"
        n = write_returns_jsonl(hist, rp)
        processed.append(strategy)
        if n > 0:
            scored.append((strategy, str(rp)))
    # ROSTER vs LIVENESS. The admission gate above is one-directional — it asks
    # "is this roster member producing?" and never the converse. The converse is
    # the dangerous one: an undeclared arm's returns join `control_1n`, the
    # yardstick every other arm is measured against, so it biases the whole
    # campaign rather than one series. Yardsticks are excluded on both sides for
    # the same reason the seeding loop skips them — they are not hypotheses and
    # can never be "producing".
    roster = [n for n in (pre_registered or []) if n not in (CONTROL_MODEL_ID, BENCHMARK_MODEL_ID)]
    join = roster_liveness_join(
        roster=roster,
        admitted={s for s in admitted if s not in (CONTROL_MODEL_ID, BENCHMARK_MODEL_ID)},
    )
    if join.declared_but_silent:
        logger.warning(
            "roster/liveness: %d declared arm(s) have NEVER produced — %s",
            len(join.declared_but_silent),
            ", ".join(join.declared_but_silent),
        )
    # How much of the history predates attestation. History is never rewritten,
    # so the 29-row phantom series stay on disk exactly as written, and the only
    # thing that stops them reading as evidence is the run saying out loud how
    # many of them there are. Today's rows carry provenance and are not counted.
    unattested_rows = sum(
        unattested_row_count(sleeves_dir / f"history_{s}.jsonl") for s in sorted(states)
    )
    if unattested_rows:
        logger.warning(
            "sleeve history: %d NAV row(s) predate attestation and name no producer",
            unattested_rows,
        )
    if join.producing_but_undeclared:
        logger.warning(
            "roster/liveness: %d UNDECLARED producer(s) — %s — their returns would join "
            "control_1n without a manifest row",
            len(join.producing_but_undeclared),
            ", ".join(join.producing_but_undeclared),
        )
    # The hypothesis family is EVERY sleeve in the ledger, not just the ones that
    # scored today — a mark failure/withhold must shrink the family, and thus the
    # multiple-testing penalty, for NOTHING (PSR integrity: today's marking
    # failures must not make tomorrow's surviving sleeve look more significant).
    # `family_size` (the DOMAIN-scoped ACTIVE manifest family — includes the
    # Python vrp_harvest_paper arm competing in the SAME options tournament)
    # can only RAISE the deflation, never lower it below the observed sleeve
    # count — conservative direction.
    n_trials = max(1, len(states), family_size or 0)
    points_written = 0
    rr_by_strategy: dict[str, Any] = {}
    for strategy, returns_path in scored:
        # Per-sleeve isolation (panel review 2026-08-05): a malformed returns
        # file must not crash the whole oneshot before the kill loop and the
        # verdict artifact — the same family-abort class as the kill loop's.
        try:
            rr, deg = score_sleeve(
                tournament,
                strategy=strategy,
                returns_path=returns_path,
                as_of=as_of,
                n_trials=n_trials,
            )
        except Exception as exc:  # noqa: BLE001 — isolate the sleeve, keep the run
            degraded.append(f"{strategy}: scoring failed: {exc}")
            logger.warning("sleeve %s: scoring failed — skipped", strategy, exc_info=True)
            continue
        if deg:
            degraded.append(deg)
        if rr is None:
            continue
        rr_by_strategy[strategy] = rr
        if db is None:
            continue
        # Phase-5 W1-B: GLOBAL-counter DSR beside the family-deflated PSR.
        # global_deflated_sharpe is fail-soft (None on any failure) by contract.
        dsr = global_deflated_sharpe(returns_path=returns_path, db=db)
        anchor = datetime.fromisoformat(as_of).replace(tzinfo=UTC)
        if persist_sleeve_point(
            db,
            strategy=strategy,
            round_result=rr,
            window_anchor=anchor,
            n_observations=rr.n_observations,
            dsr=dsr,
            data_root=data_root,
        ):
            points_written += 1
    tournament.compute_leaderboard()

    # ── Phase-5 W2-C: PBO sidecar — OBSERVE-ONLY (nothing reads it this wave) ──
    # Per scored sleeve: 6 contiguous equal blocks -> per-block Sharpe -> LdP
    # PBO. Below the 30-obs floor the entry is RECORDED with pbo=None (the
    # number exists, the claim doesn't — ADR-021). Fail-soft like its siblings.
    pbo_recorded = 0
    try:
        from sibyl.autopilot.overfitting_gate import probability_backtest_overfitting

        pbo_sleeves: dict[str, Any] = {}
        for strategy, returns_path in scored:
            stem = f"ocaml_{strategy}"
            rets = _load_returns(returns_path)
            if len(rets) < MIN_OBSERVATIONS:
                pbo_sleeves[stem] = {
                    "pbo": None,
                    "n_obs": len(rets),
                    "n_blocks": None,
                    "fold_sharpes": None,
                    "reason": "insufficient_obs",
                }
                continue
            fold_sharpes = _contiguous_block_sharpes(rets, PBO_N_BLOCKS)
            pbo_sleeves[stem] = {
                "pbo": probability_backtest_overfitting(fold_sharpes),
                "n_obs": len(rets),
                "n_blocks": PBO_N_BLOCKS,
                "fold_sharpes": fold_sharpes,
            }
        if pbo_sleeves:
            pbo_path = out_dir.parent / "pbo_scoreboard.json"
            pbo_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = pbo_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.now(UTC).isoformat(),
                        "as_of": as_of,
                        "sleeves": pbo_sleeves,
                    },
                    indent=2,
                )
            )
            tmp.replace(pbo_path)
            pbo_recorded = sum(1 for v in pbo_sleeves.values() if v["pbo"] is not None)
    except Exception:  # noqa: BLE001 — observe-only sidecar, never the oneshot's exit
        logger.warning("pbo sidecar failed — skipped", exc_info=True)

    # ── Phase-5 W1-D: control_1n — equal-weight 1/N benchmark over the family ──
    # Excluded from n_trials BY CONSTRUCTION: not a manifest row (family_size
    # can't count it), never registered in strategy_trials or the tournament,
    # its own PSR uses n_trials=1 and dsr=None (a benchmark is not a hypothesis).
    stems = control_stems if control_stems is not None else [f"ocaml_{s}" for s in sorted(states)]
    stems = [
        s for s in stems if s not in (CONTROL_MODEL_ID, BENCHMARK_MODEL_ID)
    ]  # never inside the 1/N mean
    control_rows: list[dict] = []
    try:
        control_rows = compute_control_1n(out_dir, stems)
        if control_rows and db is not None:
            rets = [float(r["return"]) for r in control_rows]
            persist_strategy_series_point(
                db,
                model_id=CONTROL_MODEL_ID,
                model_version=1,
                domain="options",
                metric_kind="psr",
                n_observations=len(rets),
                min_observations=MIN_OBSERVATIONS,
                window_anchor=datetime.fromisoformat(str(control_rows[-1]["date"])).replace(
                    tzinfo=UTC
                ),
                window_days=WINDOW_DAYS,
                sim=True,
                psr=probabilistic_sharpe_ratio(rets, n_trials=1),
                dsr=None,  # a control is not a trial — never deflated, never counted
                low_sample=len(rets) < MIN_OBSERVATIONS,
                data_root=data_root,
            )
    except Exception:  # noqa: BLE001 — benchmark is observe-only, never the oneshot's exit
        logger.warning("control_1n: computation failed — control withheld today", exc_info=True)

    # ── Wave-3b successor control (§9 amendment 2026-08-16) ────────────────────
    # Computed ONLY for an explicitly declared membership. `w3b_stems=None` (the
    # default) means no successor campaign is pre-registered yet, so nothing is
    # written — a campaign must not begin accruing as a side effect of a code
    # deploy; §9 requires its membership and first look date to be filed BEFORE
    # the first observation.
    #
    # Wave 3's control above is untouched and keeps intersection semantics. The
    # successor writes a DISTINCT file so the two series can never be conflated.
    if w3b_stems:
        try:
            w3b_stems = [
                s
                for s in w3b_stems
                if s not in (CONTROL_MODEL_ID, CONTROL_W3B_MODEL_ID, BENCHMARK_MODEL_ID)
            ]
            w3b_rows = compute_control_evaluable_per_date(out_dir, w3b_stems)
            if w3b_rows and db is not None:
                w3b_rets = [float(r["return"]) for r in w3b_rows]
                persist_strategy_series_point(
                    db,
                    model_id=CONTROL_W3B_MODEL_ID,
                    model_version=1,
                    domain="options",
                    metric_kind="psr",
                    n_observations=len(w3b_rets),
                    min_observations=MIN_OBSERVATIONS,
                    window_anchor=datetime.fromisoformat(str(w3b_rows[-1]["date"])).replace(
                        tzinfo=UTC
                    ),
                    window_days=WINDOW_DAYS,
                    sim=True,
                    psr=probabilistic_sharpe_ratio(w3b_rets, n_trials=1),
                    dsr=None,  # a control is not a trial
                    low_sample=len(w3b_rets) < MIN_OBSERVATIONS,
                    data_root=data_root,
                )
        except Exception:  # noqa: BLE001 — observe-only, never the oneshot's exit
            logger.warning(
                "control_1n_w3b: computation failed — successor control withheld today",
                exc_info=True,
            )

    # ── Phase-5 W1-E: paired-vs-control artifact (observe-only, fail-soft) ──
    try:
        write_paired_artifact(out_dir, out_dir.parent / "paired_vs_control.json", stems, as_of)
    except Exception:  # noqa: BLE001 — observe-only artifact, never the oneshot's exit
        logger.warning("paired-vs-control artifact failed — skipped", exc_info=True)

    # ── Phase-5 W1-F: structured kill criteria — OBSERVE-ONLY (ADR-005) ──
    # A tripped criterion is logged + recorded; disabling the unit / flipping
    # the manifest row to `excluded` is the OPERATOR's move, never this code's.
    kill_recommended: list[str] = []
    if kill_rows:
        try:
            verdicts: list[dict] = []
            # Iterate the MANIFEST rows, not the sleeves this run happened to
            # process (2026-07-31). `states` holds only the arms fed by the
            # options trade log — i.e. the ocaml ones — so a runner-agnostic
            # Family-A member could never be evaluated, and `vrp_harvest_paper`
            # was therefore STRUCTURALLY unkillable. Per §5 a non-evaluable,
            # non-killed sleeve permanently BLOCKS the campaign FALSIFIED
            # branch, so one arm could hold the whole campaign in CONTINUATION.
            #
            # Repairing the kill path for the ocaml arms alone would have left
            # an intra-family asymmetry that did not previously exist —
            # uniformly-broken is at least uniform — so the family is evaluated
            # as a family.
            for strategy in sorted(kill_rows):
                row = kill_rows[strategy]
                # Per-arm isolation (2026-08-05): one arm's scoring failure must
                # not abort the FAMILY loop. On 2026-08-04 the python arm's
                # registration crash discarded every arm's verdict mid-loop —
                # during a 357%/670% drawdown event — and kill_recommendations
                # .json was silently never written. A failing arm now yields an
                # explicit non_evaluable verdict (visible; per §5 it blocks the
                # campaign FALSIFIED branch) and marks the run degraded.
                scoring_error: str | None = None
                rr = rr_by_strategy.get(strategy)
                try:
                    if rr is None:
                        # An arm this run did not score — the python arm, whose
                        # series is written by scripts/write_python_strat_returns.py
                        # at 22:30, 15 min AFTER this oneshot. Score it from the
                        # series already on disk so its pre-registered criterion can
                        # actually fire.
                        #
                        # DOCUMENTED STALENESS: that series is therefore one run old
                        # here. Immaterial to the criterion — the manifest
                        # pre-registers "PSR < 0.2 after 60 daily obs", so a single
                        # day's lag cannot flip a 60-observation window — and a kill
                        # recommendation is observe-only regardless. Stated rather
                        # than hidden.
                        #
                        # record=False (panel 2026-08-05): pure measurement — no
                        # board registration, no record_round. The python arm's
                        # tournament lives in its OWN state file (W1-G), and
                        # record_round appends blindly, so re-recording here on a
                        # same-day rerun would double-count rounds.
                        rp = out_dir / f"{sleeve_stem(row)}.jsonl"
                        if rp.exists():
                            rr, deg = score_sleeve(
                                tournament,
                                strategy=strategy,
                                returns_path=rp,
                                as_of=as_of,
                                n_trials=n_trials,
                                record=False,
                            )
                            if deg:
                                degraded.append(deg)
                            if rr is not None:
                                # Fold into the summary's max_scored_n_obs so the
                                # silent-zero tripwire also sees disk-scored arms
                                # (panel 2026-08-05). Persist/PBO passes are done
                                # by now — no double-write risk.
                                rr_by_strategy[strategy] = rr
                        else:
                            # A PSR-floor-only arm with NO series on disk would
                            # otherwise evaluate zero criteria and render a clean
                            # verdict (panel 2026-08-05). Missing series = the
                            # arm's own writer is broken — say so. (<2 returns
                            # with a present file stays unmarked: normal accrual.)
                            scoring_error = f"returns series missing: {rp.name}"
                            degraded.append(f"{strategy}: {scoring_error}")
                    # evaluate + assemble INSIDE the try (panel 2026-08-05): a
                    # corrupt NAV history or an evaluate_kill raise must degrade
                    # THIS arm, not abort the family via the outer except — the
                    # exact artifact-loss class the Aug-04 incident had.
                    verdict = evaluate_kill(
                        row,
                        _read_nav_history(sleeves_dir, strategy),
                        psr=rr.ic if rr is not None else None,
                        n_obs=rr.n_observations if rr is not None else 0,
                    )
                    verdict_dict = asdict(verdict)
                except Exception as exc:  # noqa: BLE001 — isolate the arm, keep the family
                    scoring_error = scoring_error or str(exc)
                    degraded.append(f"{strategy}: kill-eval failed: {exc}")
                    logger.warning(
                        "kill-eval: %s failed — arm marked non_evaluable",
                        strategy,
                        exc_info=True,
                    )
                    # Stub verdict: same key shape as asdict(KillVerdict) so
                    # _by_stem and every artifact consumer see a uniform row.
                    verdict = None
                    verdict_dict = {
                        "strategy": strategy,
                        "kill_recommended": False,
                        "reasons": [],
                        "psr": None,
                        "n_obs": 0,
                        "drawdown_cents": 0,
                        "drawdown_pct_of_base": 0.0,
                    }
                if scoring_error is not None:
                    # A PSR-floor-only arm with psr=None is silently unkillable;
                    # the artifact must SAY so rather than render a clean verdict.
                    verdict_dict["non_evaluable"] = True
                    verdict_dict["reasons"] = list(verdict_dict.get("reasons") or []) + [
                        f"scoring failed: {scoring_error}"
                    ]
                verdicts.append(verdict_dict)
                if verdict is not None and verdict.kill_recommended:
                    kill_recommended.append(strategy)
                    logger.warning(
                        "KILL RECOMMENDED (observe-only, nothing disabled): %s — %s",
                        strategy,
                        "; ".join(verdict.reasons),
                    )
                    # W2-F: name the exact actuation the machine WOULD take —
                    # DRY-RUN only, forever operator-gated (ADR-005). If a
                    # SIBYL_KILL_ENFORCE opt-in ever ships it is via ADR-023's
                    # staged policy, never a silent flip here.
                    logger.warning(
                        "DRY-RUN (operator-gated per ADR-005; staged policy ADR-023 §3-D4): "
                        "would disable sibyl-strat@%s — %s",
                        strategy,
                        "; ".join(verdict.reasons),
                    )
            kill_path = out_dir.parent / "kill_recommendations.json"
            kill_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = kill_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "generated_at": datetime.now(UTC).isoformat(),
                        "as_of": as_of,
                        # UNCHANGED, deliberately. `GET /api/portal/kill-recommendations`
                        # returns this payload UNRESHAPED — the on-disk shape IS the API
                        # shape — and portal/pages/pulse.html's kill board requires
                        # `Array.isArray(kr.verdicts)` and `v.kill_recommended`. Renaming
                        # it would fail that card silently to its empty state.
                        "verdicts": verdicts,
                        # ADDED 2026-07-31: the same verdicts keyed by the look's JOIN KEY.
                        # `KillVerdict.strategy` is the BARE manifest name, while
                        # generate_decision_look keys sleeves by STEM — and every active
                        # options arm is runner="ocaml", so the bare and stem key sets do
                        # not intersect AT ALL. That was one of four independent mismatches
                        # making the §4 kill path dead code, and the reason a fix to the
                        # field name alone would still have matched nothing.
                        #
                        # Additive rather than a reshape, so no existing consumer moves.
                        "strategies": _by_stem(verdicts, kill_rows),
                    },
                    indent=2,
                )
            )
            tmp.replace(kill_path)
        except Exception as exc:  # noqa: BLE001 — last resort: degrade, never crash the oneshot
            # Per-arm failures are handled inside the loop; reaching here means
            # the verdict ARTIFACT itself failed (e.g. the JSON write). That is
            # a degraded run — exit_code_from_summary turns it into a nonzero
            # exit so systemd pages instead of logging "Finished" (2026-08-05;
            # the old silent `skipped` hid the Aug-04 family abort for weeks).
            degraded.append(f"kill-criteria artifact failed: {exc}")
            logger.warning("kill-criteria evaluation failed — degraded", exc_info=True)

    return {
        "sleeves_processed": processed,
        "sleeves_withheld": withheld,
        # `unadmitted` was being collected into a list nothing ever read. A
        # finding computed and then dropped is indistinguishable from a finding
        # never made — which is how 9 phantom arms accrued for 40 days.
        "sleeves_unadmitted": sorted(unadmitted),
        "roster_declared_but_silent": join.declared_but_silent,
        "roster_producing_but_undeclared": join.producing_but_undeclared,
        "unattested_nav_rows": unattested_rows,
        "rounds_scored": len(scored),
        "points_written": points_written,
        "max_scored_n_obs": max((rr.n_observations for rr in rr_by_strategy.values()), default=0),
        "degraded": degraded,
        "control_points": len(control_rows),
        "pbo_recorded": pbo_recorded,
        "kill_recommended": kill_recommended,
        "legs_mid_booked": ledger.legs_mid_booked,
        "legs_limit_booked": ledger.legs_limit_booked,
    }


def _settlement_price_port(store: Any):
    """Build ``(root, expiry) -> underlying close in integer CENTS/share | None``.

    RCA carry-forward #2: an expired leg must settle deterministically instead
    of wedging the sleeve forever. ``mark_sleeve`` needs the underlying's close
    on the contract's OWN expiry date — never today's spot, which would re-price
    a settled contract every day.

    Every failure mode returns None, which makes the sleeve WITHHOLD that day.
    Withholding is recoverable; a wrong settlement is written into an
    append-only NAV history and flows straight into the PSR/DSR series.

    Two rules that look like edge cases and are not:

    * **The date must match EXACTLY.** No nearest-day fallback. An OCC expiry is
      normally a trading day, but if that row is missing, settling against the
      neighbouring close is a wrong number with no error attached — strictly
      worse than withholding.
    * **Integer cents, converted here.** ``mark_sleeve`` rejects a non-int
      outright, because dollars-as-float truncates (``int(240.70) -> 240`` read
      as CENTS) into a ~25x intrinsic overstatement that drives NAV negative —
      the exact condition that froze ``control_1n``.
    """

    async def settlement_price_cents_fn(root: str, expiry: date) -> int | None:
        try:
            day = datetime(expiry.year, expiry.month, expiry.day)
            df = store.load_prices(root, start=day, end=day)
            if df is None or df.empty or "close" not in df.columns:
                return None
            close = float(df["close"].iloc[0])
            if close != close:  # NaN
                return None
            cents = int(round(close * 100))
            return cents if cents > 0 else None
        except Exception:  # noqa: BLE001 — unavailable price, never a $0 settlement
            return None

    return settlement_price_cents_fn


def _real_ports(no_db: bool, no_mark: bool):
    """Wire production snapshot_fn + db (import here: keep run_once test-pure).

    DB acquisition uses ``get_db()`` (the ``from_env()``-configured shared
    singleton), NOT a bare ``SibylDatabase()`` — the latter defaults to
    host=localhost/password="" (db.py:97-101), which is refused on gmk
    (``DB_HOST=127.0.0.1`` + a real password) and silently produces "no
    password supplied" against production Postgres. Same footgun documented
    at ``scripts/backfill_settlement_event_orphans.py::_open_db``,
    ``src/sibyl/push/device_store.py::DeviceStore.__init__``, and the
    ``festina/shadow-pnl`` portal route's 2026-06-03 fix; mirrors the sibling
    scoreboard-tap writer's own acquisition (``csp_executor/measurement.py``).
    """
    if no_mark:

        async def _no_quotes(symbols):  # saved-mark fallback only
            return {}

        snapshot_fn = _no_quotes
    else:
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        client = AlpacaClient(auth=AlpacaAuth.from_env())  # options_proxy.py:108 pattern
        snapshot_fn = client.get_options_snapshot

    # Settlement source: the equities PIT parquet store, which carries a dated
    # `close` per ticker. Wired even under --no-mark: a saved-mark run still
    # must not wedge on an expired leg, and the port is read-only.
    #
    # An unavailable store leaves the port None, which makes mark_sleeve raise
    # its "no settlement price source wired" withhold on an expired leg —
    # loudly, rather than settling against a guess.
    settlement_fn = None
    try:
        from sibyl.domains.equities.data.store import EquityDataStore

        settlement_fn = _settlement_price_port(EquityDataStore())
    except Exception:  # noqa: BLE001 — no store, no settlement; the sleeve withholds
        logger.warning(
            "options sleeves: equities price store unavailable — expired legs will WITHHOLD"
        )
    db = None
    if not no_db:
        try:
            from sibyl.db import get_db

            db = get_db()
        except Exception:  # noqa: BLE001 — scoreboard tap is fail-soft off the hot path
            logger.warning("options sleeves: DB unavailable — scoreboard points skipped")
    return snapshot_fn, settlement_fn, db


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--trade-log", default=DEFAULT_TRADE_LOG)
    p.add_argument("--sleeves-dir", default=DEFAULT_SLEEVES_DIR)
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    p.add_argument("--state-path", default=DEFAULT_STATE_PATH)
    p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    p.add_argument("--no-db", action="store_true", help="skip scoreboard persistence")
    p.add_argument("--no-mark", action="store_true", help="saved-mark fallback only (no API)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    pre_registered: list[str] = []
    family: int | None = None
    control_stems: list[str] | None = None
    kill_rows: dict[str, ManifestRow] | None = None
    manifest_error: str | None = None
    try:
        from sibyl.trading.sleeves.manifest import family_size, get_active, load_manifest

        rows = load_manifest()
        pre_registered = [r.name for r in get_active(rows, runner="ocaml", domain="options")]
        # DOMAIN-scoped PSR family: every ACTIVE options hypothesis (OCaml arms
        # + the Python vrp_harvest_paper tap — same tournament, same selection set).
        family = family_size(rows, domain="options")
        # W1-D: the control averages the SAME family. OCaml arms are written by
        # this script as ocaml_<name>.jsonl; python options arms (vrp_harvest_paper)
        # are written by write_python_strat_returns.py into the same directory —
        # read if present, fail-soft absent (compute_control_1n skips missing).
        control_stems = [
            f"ocaml_{r.name}" for r in get_active(rows, runner="ocaml", domain="options")
        ] + [r.name for r in get_active(rows, runner="python", domain="options")]
        # W1-F: typed kill rows for the OCaml sleeves this oneshot owns.
        # ALL active options rows, every runner (2026-07-31). Restricting this to
        # runner="ocaml" is what made `vrp_harvest_paper` structurally unkillable
        # while the other ten arms were killable — an asymmetry inside a family
        # the decision look treats as one. Each row is still evaluated against
        # ITS OWN pre-registered criteria: the python arm's manifest row declares
        # only a PSR floor and no max_drawdown_pct, and `evaluate_kill` already
        # skips a criterion the row does not declare. So this widens WHO is
        # evaluated, never WHAT they are evaluated against.
        kill_rows = {r.name: r for r in get_active(rows, domain="options")}
    except Exception as exc:  # noqa: BLE001 — degrade LOUDLY; never crash the oneshot
        manifest_error = str(exc)
        logger.warning(
            "strategy manifest unreadable — sleeve family falls back to traded sleeves",
            exc_info=True,
        )
    # Wave-3b successor control: keyed on the FILED campaign record (§9 amendment
    # #2), never on which series files happen to exist — presence-selection was
    # proved forgeable (#1871: dormant arms scored without ever trading).
    from sibyl.trading.sleeves.campaign import WAVE_3B

    w3b_stems = list(WAVE_3B.member_series)
    snapshot_fn, settlement_fn, db = _real_ports(args.no_db, args.no_mark)
    summary = asyncio.run(
        run_once(
            trade_log=Path(args.trade_log),
            sleeves_dir=Path(args.sleeves_dir),
            out_dir=Path(args.out_dir),
            state_path=args.state_path,
            as_of=args.as_of,
            snapshot_fn=snapshot_fn,
            settlement_price_cents_fn=settlement_fn,
            db=db,
            pre_registered=pre_registered,
            family_size=family,
            control_stems=control_stems,
            w3b_stems=w3b_stems,
            kill_rows=kill_rows,
        )
    )
    if manifest_error is not None:
        # A broken manifest disables family sizing AND all kill evaluation —
        # the exact silent-zero class (panel 2026-08-05): during the sub-30-obs
        # accrual period nothing else would trip the exit code, and systemd
        # would log "Finished" on a run that evaluated no kills at all.
        summary.setdefault("degraded", []).append(f"manifest unreadable: {manifest_error}")
    logger.info("options sleeves: %s", summary)
    return exit_code_from_summary(summary)


if __name__ == "__main__":
    raise SystemExit(main())
