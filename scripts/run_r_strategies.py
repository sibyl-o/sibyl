#!/usr/bin/env python3
"""Score every R strategy in ``r_strategies/`` into the StrategyTournament.

Each ``r_strategies/*.R`` (except the ``_`` helpers) is run through the harness,
its PSR recorded as a continuous-PnL tournament round under the ``rstrat`` domain,
and the leaderboard recomputed — so the paper flywheel tracks the R strategies
over time and the autonomous promote-to-shadow machinery considers the winners.

**Display / paper / research only — nothing here routes capital.** A strategy
whose run fails (e.g. a missing R package on this host) is skipped loudly, never
recorded as a zero round (see ``r_strategy_runner``).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import logging
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.r_strategy_runner import load_weights, score_r_strategy
from sibyl.research.rstrat_roster import RosterRow, load_roster, roster_row
from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.research.tournament import MAX_ACTIVE_CHALLENGERS, ChallengerSpec, RoundResult

logger = logging.getLogger(__name__)

DEFAULT_R_DIR = "r_strategies"
DEFAULT_DATA_DIR = "data/equities/prices"
DEFAULT_OUT_DIR = "data/research/r_strategy_returns"
DOMAIN = "rstrat"
MODEL_ID_PREFIX = "rstrat_"


def strategy_model_id(name: str) -> str:
    """Canonical model-registry id for an R strategy challenger."""
    return f"{MODEL_ID_PREFIX}{name}"


def discover_strategies(r_dir: str) -> list[tuple[str, str]]:
    """(name, path) for each strategy script, skipping ``_``-prefixed helpers."""
    out: list[tuple[str, str]] = []
    for path in sorted(Path(r_dir).glob("*.R")):
        if path.name.startswith("_"):
            continue
        out.append((path.stem, str(path)))
    return out


def score_into_tournament(
    tournament: StrategyTournament,
    name: str,
    script: str,
    *,
    as_of: str,
    data_dir: str,
    out_dir: str,
    model_id: str | None = None,
    scorer: Callable[..., RoundResult | None] = score_r_strategy,
    timeout_s: int | None = None,
    cost_bps: float = 0.0,
    assumed_daily_turnover: float = 0.0,
    weights_out: str | None = None,
) -> RoundResult | None:
    """Register (if new), run, and record one strategy's round. Returns the round
    (or ``None`` when the run failed / was too short — then nothing is recorded).

    ``timeout_s``/``cost_bps``/``assumed_daily_turnover``/``weights_out`` are the
    per-sleeve roster params (wave-2 P0 T8); their defaults (``None``/0.0/0.0/
    ``None``) preserve the old fixed-kwarg call to ``scorer`` bit-identically
    when the caller doesn't pass them (``timeout_s=None`` in particular is never
    forwarded — the scorer keeps its own 900s default).
    """
    if name not in tournament.state.challengers:
        # R sleeves have no parent/incumbent — empty lineage. (The old
        # parent_model_id=rstrat_<name> equalled the promotion target after the
        # B2 prefix fix and tripped the incumbent self-promotion refusal.)
        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=""))
    out_path = str(Path(out_dir) / f"{name}.jsonl")
    extra: dict[str, object] = {
        "cost_bps": cost_bps,
        "assumed_daily_turnover": assumed_daily_turnover,
        "weights_out": weights_out,
    }
    if timeout_s is not None:
        extra["timeout_s"] = timeout_s
    result = scorer(
        script,
        challenger_name=name,
        as_of=as_of,
        out_path=out_path,
        domain=DOMAIN,
        data_dir=data_dir,
        **extra,
    )
    if result is not None:
        tournament.record_round(result)
    return result


def _ensure_registry_entry(
    registry: object | None,
    *,
    name: str,
    script_path: str,
) -> str:
    """Ensure the strategy has a model-registry row; return its model_id.

    The tournament's auto-promote path promotes by
    ``model_id_for(challenger_name)`` (= ``rstrat_<name>``), so the registry
    row registered here is the promotion target. R strategies are
    script-based, so we register lightweight entries once (experimental
    status) to give the gate a real id to promote to shadow.
    """
    model_id = strategy_model_id(name)
    if registry is None:
        return model_id
    try:
        existing = registry.get(model_id) if hasattr(registry, "get") else None
        if existing is not None:
            return model_id
        from sibyl.models.registry import ModelEntry

        now = datetime.now(UTC).isoformat()
        registry.register(
            ModelEntry(
                model_id=model_id,
                domain=DOMAIN,
                version=1,
                path=script_path,
                status="experimental",
                trained_at=now,
                registered_at=now,
                n_features=0,
                features=[],
                metrics={},
                description=f"R strategy script: {name}",
            )
        )
    except Exception:  # noqa: BLE001 — best-effort registry; never block scoring
        logger.warning(
            "run_r_strategies: failed to ensure model-registry entry for %s", name, exc_info=True
        )
    return model_id


def _get_db():
    from sibyl.db import get_db

    return get_db()


def _seed_trials_and_floor(strategies: list[tuple[str, str]]) -> int:
    """Best-effort: seed the append-only trial ledger for each discovered
    sleeve and return the domain's ever-tried count (the DSR floor).
    Fail-soft to 0 — a missing DB must never block the weekly scoring."""
    try:
        from sibyl.research import strategy_trials

        db = _get_db()
        for name, _ in strategies:
            try:
                strategy_trials.register_seed_trial(db, strategy=name, domain=DOMAIN)
            except Exception:  # noqa: BLE001 — per-row dedup/infra noise is fine
                logger.debug("trial seed skipped for %s", name, exc_info=True)
        return strategy_trials.domain_n_trials(db, DOMAIN)
    except Exception:  # noqa: BLE001 — no PG on this host
        logger.warning("run_r_strategies: strategy_trials unavailable — n_trials floor = 0")
        return 0


def _reconcile_state(tournament: StrategyTournament, discovered: set[str]) -> None:
    """Repair persisted tournament state against the on-disk suite.

    (a) Ghost challengers: a deleted/retired ``.R`` file left its challenger
    active=True forever — stale leaderboard rows AND a permanently inflated
    n_active → DSR n_trials for every live sleeve. Deactivate them (rounds and
    the trial-ledger entry survive; only the ACTIVE flag drops).

    (b) Bogus lineage: wave-1 registered parent_model_id = rstrat_<name>,
    which equals the (fixed) promotion target and trips the incumbent
    self-promotion refusal. R sleeves have no parent — clear it.
    """
    changed = False
    for name, spec in tournament.state.challengers.items():
        if spec.get("active", True) and name not in discovered:
            spec["active"] = False
            changed = True
            logger.info("run_r_strategies: deactivated ghost challenger %s (no .R on disk)", name)
        if spec.get("parent_model_id") == strategy_model_id(name):
            spec["parent_model_id"] = ""
            changed = True
            logger.info("run_r_strategies: cleared bogus parent lineage on %s", name)
    if changed:
        tournament.state.save(tournament.state_path)


def _maybe_auto_promote(
    tournament: StrategyTournament,
    registry: object | None,
    *,
    roster: dict[str, RosterRow] | None = None,
    weights_emitted: dict[str, int] | None = None,
) -> None:
    """Strict-gate promotion, with the wave-2 eligibility pre-filter: only
    kind=strategy, pit_confidence=high, weights-emitting sleeves may reach the
    gate (spec §3.2). Nulls/metas measure; they never promote."""
    if registry is None:
        logger.warning("run_r_strategies: model registry unavailable — skipping auto-promote")
        return
    roster = roster or {}
    weights_emitted = weights_emitted or {}
    leaderboard = tournament.compute_leaderboard()
    if leaderboard and not roster:
        # Fail-closed on the DECISION path (measurement above already ran):
        # an empty roster with a non-empty board means roster.toml is missing/
        # unreadable — every row would silently default to a promotable
        # kind="strategy", stripping the nulls' protection. Skip promotion
        # this run rather than decide on defaulted metadata.
        logger.warning(
            "run_r_strategies: roster empty but %d challengers on the board — "
            "skipping auto-promote (roster.toml missing on this host?)",
            len(leaderboard),
        )
        return
    eligible = []
    for entry in leaderboard:
        row = roster_row(roster, entry.challenger_name)
        if row.kind != "strategy":
            logger.info("promotion-ineligible: %s (kind=%s)", entry.challenger_name, row.kind)
            continue
        if row.pit_confidence != "high":
            logger.info(
                "promotion-ineligible: %s (pit_confidence=%s)",
                entry.challenger_name,
                row.pit_confidence,
            )
            continue
        if weights_emitted.get(entry.challenger_name, 0) <= 0:
            logger.info(
                "promotion-ineligible: %s (no contract-v2 weights this run)",
                entry.challenger_name,
            )
            continue
        eligible.append(entry)
    if not eligible:
        return
    # Ratchet the Sidak floor by the FULL unfiltered leaderboard size before
    # calling auto_promote_eligible (which derives effective_n_active from
    # len(<passed list>) — i.e. len(eligible) here). The concurrent-hypothesis
    # count for the multiple-testing correction is the full scored board:
    # eligibility filtering changes WHO may promote, never HOW MANY hypotheses
    # were tested. When PG is reachable, Task 5's n_trials_floor (ever-tried
    # count >= full roster) already backstops this; when PG is down (fail-soft
    # floor=0), the correction would otherwise shrink to len(eligible) — weaker
    # than pre-filter behavior. This line keeps the correction honest either way.
    tournament.n_trials_floor = max(tournament.n_trials_floor, len(leaderboard))
    decisions = tournament.auto_promote_eligible(eligible, registry)
    promoted = [d.model_id for d in decisions if d.promoted and d.model_id]
    if promoted:
        logger.info("run_r_strategies: auto-promoted to shadow: %s", ", ".join(promoted))


def snapshot_returns(out_dir: str, as_of: str, ok_names: set[str]) -> Path:
    """Append-only vintage snapshot (wave-2 §3.5): the weekly JSONLs are
    REGENERATED by current code each run — code-PIT for any cross-sleeve
    consumer (the meta entrant) exists only in these frozen copies. ONLY
    sleeves that succeeded THIS run are copied: a failed/timed-out sleeve
    leaves LAST week's file in out_dir, and copying it would stamp stale
    output into this vintage as fresh (panel finding — the mixed-vintage
    leak). Same-as_of re-runs replace their own vintage; prior vintages
    are immutable."""
    src = Path(out_dir)
    snap = src / "snapshots" / f"asof={as_of}"
    if snap.exists():
        shutil.rmtree(snap)
    snap.mkdir(parents=True)
    for name in sorted(ok_names):
        f = src / f"{name}.jsonl"
        if f.exists():
            shutil.copy2(f, snap / f.name)
        wf = src / "weights" / f"{name}.jsonl"
        if wf.exists():
            (snap / "weights").mkdir(exist_ok=True)
            shutil.copy2(wf, snap / "weights" / wf.name)
    logger.info("run_r_strategies: snapshot %s written (%d sleeves)", snap, len(ok_names))
    return snap


def run(
    *,
    as_of: str,
    r_dir: str = DEFAULT_R_DIR,
    data_dir: str = DEFAULT_DATA_DIR,
    out_dir: str = DEFAULT_OUT_DIR,
    state_path: str | None = None,
    auto_promote: bool = True,
    scorer: Callable[..., RoundResult | None] = score_r_strategy,
    workers: int = 4,
) -> StrategyTournament:
    """Score all discovered strategies into the ``rstrat`` tournament + recompute
    the leaderboard. Returns the tournament (for inspection/tests).

    Three stages (``workers=1`` reproduces the old sequential behavior exactly —
    same rounds, same order, same state):

    * **A (sequential):** register every discovered sleeve + its model-registry
      row — single-threaded so Stage C always finds a registered challenger and
      the concurrent scorers never touch shared tournament state.
    * **B (parallel):** a ``ThreadPoolExecutor(max_workers=workers)`` runs the
      SCORER ONLY over every sleeve (each is a blocking ``subprocess.run``). Each
      call carries the roster timeout tier + a per-worker thread-partitioning env
      (``SIBYL_RSTRAT_CORES`` for the R-side ``mclapply`` fan-outs plus the BLAS
      ``OMP/OPENBLAS/MKL_NUM_THREADS`` pins, all one value) so W concurrent
      sleeves don't oversubscribe the box or reorder BLAS FP reductions.
    * **C (sequential, DISCOVERY order):** ``record_round`` for non-None results
      in the already-sorted discovery order — state mutation stays
      single-threaded and deterministic even when scoring finishes out of order.
    """
    strategies = discover_strategies(r_dir)
    # Size the roster cap to the DISCOVERED suite (+headroom), never below the
    # class default. The default max_active=10 was sized for the original
    # 6-strategy suite; wave-1's 26 strategies hit the cap mid-run and the 11th
    # register_challenger raised, crashing the weekly scoring loop (gmk,
    # 2026-07-21). A larger concurrent roster honestly RAISES the DSR
    # multiple-testing n_trials — that is the correct semantic, not a loophole.
    cap = max(len(strategies) + 4, MAX_ACTIVE_CHALLENGERS)
    floor = _seed_trials_and_floor(strategies)
    tournament = StrategyTournament(
        domain=DOMAIN,
        state_path=state_path,
        max_active=cap,
        model_id_prefix=MODEL_ID_PREFIX,
        n_trials_floor=floor,
    )
    _reconcile_state(tournament, discovered={name for name, _ in strategies})
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    # Sidecar manifest (wave-2 §3.3/§3.5): per-sleeve cost/timeout/weights params.
    # Fail-open on a missing roster.toml or an unlisted sleeve — roster_row()
    # falls back to the pre-registered RosterRow defaults, so an unmanifested
    # strategy still scores (net of the default cost model), never wedges.
    roster = load_roster(Path(r_dir) / "roster.toml")
    registry = None
    if auto_promote:
        try:
            from sibyl.models.registry import ModelRegistry

            registry = ModelRegistry()
        except Exception:  # noqa: BLE001 — registry init is best-effort
            logger.warning("run_r_strategies: could not init model registry", exc_info=True)
            registry = None
    # ---- Stage A (sequential): register every discovered sleeve -----------
    # Registration + model-registry rows are single-threaded and precede all
    # scoring, so Stage C's record_round always finds a registered challenger
    # (it raises KeyError otherwise) and the concurrent scorers in Stage B never
    # mutate shared tournament state. This is registration pulled OUT of
    # score_into_tournament's path — the wrapper keeps its own copy for the
    # wave-1 direct callers.
    for name, script in strategies:
        _ensure_registry_entry(registry, name=name, script_path=script)
        if name not in tournament.state.challengers:
            # R sleeves have no parent/incumbent — empty lineage (the old
            # parent_model_id=rstrat_<name> equalled the promotion target and
            # tripped the incumbent self-promotion refusal).
            tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=""))

    # ---- Stage B (parallel): score-only, no tournament mutation -----------
    # SIBYL_RSTRAT_CORES governs the R-side mclapply fan-outs (rstrat_cores());
    # the *_NUM_THREADS pins govern BLAS — unpinned BLAS both oversubscribes and
    # changes FP reduction order across --workers settings (panel finding). All
    # four share one per-worker value.
    cores_s = str(max(1, (os.cpu_count() or 4) // max(workers, 1)))
    extra_env = {
        "SIBYL_RSTRAT_CORES": cores_s,
        "OMP_NUM_THREADS": cores_s,
        "OPENBLAS_NUM_THREADS": cores_s,
        "MKL_NUM_THREADS": cores_s,
    }

    def _score_one(name: str, script: str) -> tuple[str, RoundResult | None]:
        row = roster_row(roster, name)
        weights_out = str(Path(out_dir) / "weights" / f"{name}.jsonl") if row.weights else None
        return name, scorer(
            script,
            challenger_name=name,
            as_of=as_of,
            out_path=str(Path(out_dir) / f"{name}.jsonl"),
            domain=DOMAIN,
            data_dir=data_dir,
            timeout_s=row.timeout_s,
            cost_bps=row.cost_bps,
            assumed_daily_turnover=row.assumed_daily_turnover,
            weights_out=weights_out,
            extra_env=extra_env,
        )

    results: dict[str, RoundResult | None] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        futures = {pool.submit(_score_one, name, script): name for name, script in strategies}
        for fut in concurrent.futures.as_completed(futures):
            name, rr = fut.result()
            results[name] = rr

    # ---- Stage C (sequential, DISCOVERY order): record deterministically --
    # ``strategies`` is already sorted (discover_strategies), so recording in
    # this order — NOT scoring-completion order — keeps state files reproducible
    # and workers=1 bit-identical to the old sequential loop.
    ok_names: set[str] = set()
    # Promotion-eligibility pre-filter input (wave-2 P0 T10, spec §3.2): how
    # many contract-v2 weight rows THIS RUN actually emitted per sleeve.
    # score_r_strategy returns a RoundResult, not the RStrategyResult carrying
    # n_weights, so read the count back off disk directly rather than threading
    # it through the scorer's return shape.
    weights_emitted: dict[str, int] = {}
    for name, _script in strategies:
        rr = results.get(name)
        row = roster_row(roster, name)
        weights_out = str(Path(out_dir) / "weights" / f"{name}.jsonl") if row.weights else None
        # Gate the count on THIS run's success (same ok_names discipline the
        # snapshot call below uses, for the same panel-finding reason): a
        # failed/timed-out sleeve leaves LAST week's weights file on disk, and
        # counting it here would make a failed run look weights-emitting.
        weights_emitted[name] = (
            len(load_weights(weights_out)) if (row.weights and rr is not None) else 0
        )
        if rr is None:
            logger.warning("run_r_strategies: %s — skipped (run failed/too short)", name)
        else:
            tournament.record_round(rr)
            logger.info(
                "run_r_strategies: %s PSR=%.4f n=%d", name, rr.ic or float("nan"), rr.n_observations
            )
            ok_names.add(name)
    # Append-only vintage snapshots of the weekly JSONLs (wave-2 §3.5).
    # ONLY sleeves that succeeded this run are copied — a failed/timed-out
    # sleeve leaves last week's file in out_dir, and copying it would stamp
    # stale output into this vintage as fresh (panel finding).
    try:
        snapshot_returns(out_dir, as_of, ok_names)
    except Exception:  # noqa: BLE001 — snapshots must never block scoring
        logger.warning("run_r_strategies: snapshot failed", exc_info=True)
    # Persist the board to the rstrat-namespaced path (tournament_leaderboard_rstrat.json)
    # — NOT the bare equities file. Without this the rstrat leaderboard was
    # computed each run then discarded (only raw rounds survived in state).
    board = tournament.compute_leaderboard()
    leaderboard_path = tournament.save_leaderboard(board)
    # Write survivorship-bias metadata sidecar next to the leaderboard.
    try:
        import tempfile

        meta_path = leaderboard_path.with_suffix(".meta.json")
        meta = {
            "universe": "survivor",
            "note": (
                "455-ticker Alpaca-actives cache; membership is as-of-today "
                "(survivor-shaped) — PSRs are optimistic vs a delisted-inclusive "
                "universe (spec 2026-07-23 §4.3)"
            ),
            "as_of": as_of,
            "n_scored": len(ok_names),
        }
        # Atomic write: tmp+rename
        with tempfile.NamedTemporaryFile(
            mode="w", dir=leaderboard_path.parent, delete=False, suffix=".tmp"
        ) as tmp:
            import json

            json.dump(meta, tmp)
            tmp_path = tmp.name
        Path(tmp_path).replace(meta_path)
        logger.info("run_r_strategies: survivorship-bias sidecar written to %s", meta_path)
    except Exception:  # noqa: BLE001 — sidecar must never block scoring
        logger.warning("run_r_strategies: failed to write survivorship-bias sidecar", exc_info=True)
    if auto_promote:
        _maybe_auto_promote(tournament, registry, roster=roster, weights_emitted=weights_emitted)
    return tournament


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--as-of",
        default=datetime.now(UTC).date().isoformat(),
        help="PIT cutoff date YYYY-MM-DD (default: today UTC)",
    )
    parser.add_argument("--r-dir", default=DEFAULT_R_DIR)
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument("--state-path", default=None)
    parser.add_argument(
        "--skip-promote",
        action="store_true",
        help="Score rounds and recompute leaderboard, but skip auto-promotion to shadow.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Parallel scoring workers (threads). 1 = sequential (deploy-verification path).",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    t = run(
        as_of=args.as_of,
        r_dir=args.r_dir,
        data_dir=args.data_dir,
        out_dir=args.out_dir,
        state_path=args.state_path,
        auto_promote=not args.skip_promote,
        workers=args.workers,
    )
    for entry in t.compute_leaderboard():
        logger.info("leaderboard: %s", entry)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
