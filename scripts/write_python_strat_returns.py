#!/usr/bin/env python3
"""Oneshot: Python-challenger returns → tournament + scoreboard (Phase-4 seed wave).

Two manifest-registered Python challengers, per-strategy fail-soft, exit 0:

* ``vrp_harvest_paper`` (domain=options) — measurement tap over the EXISTING
  scripts/paper_vrp.py checkpoint (data/paper_vrp_state.json): last
  pnl_history equity per day -> sleeve NAV history -> daily returns
  (returns_writer rails) -> options StrategyTournament round + one PSR point in
  model_performance_series. Wiring only; the VRP paper book is untouched.
  Tournament state: OWN file (VRP_STATE_PATH — W1-G; the 22:15 sleeves oneshot
  owns tournament_state_options.json).

* ``futures_tsmom_mop`` (domain=futures) — multi-horizon (21/63/252d)
  Moskowitz-Ooi-Pedersen TSMOM challenger vs the vanilla single-horizon paper
  book. PIT hypothetical: per root, signal from prices[:-1]
  (compute_mop_signal), daily return = sign(blend) x last-day fractional
  change; equal-weight across roots sharing the latest date; idempotent
  by-date ledger -> one PSR point (mirrors futures_efficacy.
  persist_futures_psr_point's calling convention: sim=True, dsr=None,
  window_anchor = last return date).

Honesty: min_observations=30 (points below the floor are REFUSED by
persist_strategy_series_point); n_trials = the DOMAIN-scoped ACTIVE manifest
family size (manifest.family_size — tournaments/selection are per-domain, so
the VRP tap deflates over the options family and the MOP challenger over the
futures family, consistent with write_options_sleeve_returns.py); ``:sim``
discriminator via sim=True. DB acquisition via get_db() (the
from_env-configured pool — see write_options_sleeve_returns._real_ports for
why a bare SibylDatabase() is wrong on gmk).
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point
from sibyl.research.strategy_tournament import (
    StrategyTournament,
    global_deflated_sharpe,
    probabilistic_sharpe_ratio,
    score_round_for_strategy_pnl,
)
from sibyl.research.tournament import ChallengerSpec, default_state_path
from sibyl.trading.futures.mop_signal import HORIZONS, compute_mop_signal
from sibyl.trading.futures.parquet_series_fetcher import build_parquet_series_fetcher
from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl

logger = logging.getLogger("python_strat_returns")

MIN_OBSERVATIONS = 30  # canonical floor (scoring.MIN_OBSERVATIONS / futures_min_returns)

VRP_MODEL_ID = "vrp_harvest_paper"
VRP_CHECKPOINT = "data/paper_vrp_state.json"
VRP_HISTORY = "data/sleeves/history_vrp_harvest_paper.jsonl"
VRP_RETURNS = "data/research/options_sleeve_returns/vrp_harvest_paper.jsonl"

# W1-G race fix: OWN tournament state file. The 22:15 options-sleeves oneshot
# owns tournament_state_options.json; this 22:30 writer previously loaded->
# recorded->saved the SAME file (non-atomic across processes — an overlapping
# slow run clobbered the other's rounds, last-writer-wins). PG
# model_performance_series is the SoT; tournament state is per-writer
# bookkeeping, so a sibling file loses nothing.
VRP_STATE_PATH = str(default_state_path("options_python"))

MOP_MODEL_ID = "futures_tsmom_mop"
MOP_ROOTS: tuple[str, ...] = ("ES", "MES", "ZN", "ZB", "VX")  # paper_futures.toml enabled_roots
MOP_LEDGER = "data/research/futures_mop_returns.jsonl"


# ── VRP tap ──────────────────────────────────────────────────────────────


def vrp_nav_point(state: dict) -> tuple[str, int] | None:
    """(date_iso, equity_cents) from the LAST pnl_history entry, or None."""
    hist = state.get("pnl_history") or []
    if not hist:
        return None
    last = hist[-1]
    ts = str(last.get("ts") or "")
    eq = last.get("equity_cents")
    if len(ts) < 10 or eq is None:
        return None
    return ts[:10], int(eq)


def run_vrp(
    *,
    as_of: str,
    db: Any,
    n_trials: int,
    checkpoint: str = VRP_CHECKPOINT,
    state_path: str = VRP_STATE_PATH,
) -> int:
    """Fold today's VRP equity into the NAV history, score, persist. Returns n_obs."""
    state = json.loads(Path(checkpoint).read_text())
    pt = vrp_nav_point(state)
    if pt is None:
        logger.warning("vrp tap: no usable pnl_history in %s — point withheld", checkpoint)
        return 0
    date_iso, nav = pt
    append_nav_point(Path(VRP_HISTORY), date_iso, nav)
    n: int = write_returns_jsonl(Path(VRP_HISTORY), Path(VRP_RETURNS))
    rr = score_round_for_strategy_pnl(
        challenger_name=VRP_MODEL_ID,
        as_of=as_of,
        domain="options",
        returns_path=VRP_RETURNS,
        n_trials=max(1, n_trials),
    )
    if rr.ic is None:
        return n  # <2 returns -> no PSR -> record nothing (no fake zero)
    tournament = StrategyTournament(domain="options", state_path=state_path)
    if VRP_MODEL_ID not in tournament.state.challengers:
        tournament.register_challenger(
            ChallengerSpec(name=VRP_MODEL_ID, parent_model_id=VRP_MODEL_ID)
        )
    tournament.record_round(rr)
    if db is not None:
        dsr = global_deflated_sharpe(returns_path=VRP_RETURNS, db=db)  # W1-B: fail-soft None
        persist_strategy_series_point(
            db,
            model_id=VRP_MODEL_ID,
            model_version=1,
            domain="options",
            metric_kind="psr",
            n_observations=rr.n_observations,
            min_observations=MIN_OBSERVATIONS,
            window_anchor=datetime.fromisoformat(date_iso).replace(tzinfo=UTC),
            window_days=90,
            sim=True,
            psr=rr.ic,
            dsr=dsr,
            low_sample=rr.n_observations < MIN_OBSERVATIONS,
            data_root=ScoreboardConfig().data_root,
        )
    return n


# ── MOP challenger ───────────────────────────────────────────────────────


def mop_daily_return(points: list, horizons=HORIZONS) -> float | None:
    """PIT hypothetical 1-risk-unit return for the LAST day of ``points``."""
    if len(points) < 2:
        return None
    prices: list[float] = [p.adjusted_settle_cents / 100.0 for p in points]
    sig = compute_mop_signal("family", prices[:-1], horizons)
    prev, cur = prices[-2], prices[-1]
    if prev <= 0:
        return None
    if sig.blended_strength == 0.0:
        return 0.0  # flat book that day — a REAL flat, not a fabricated one
    direction = 1.0 if sig.blended_strength > 0 else -1.0
    return direction * (cur - prev) / prev


def upsert_return_row(path: Path, date_iso: str, ret: float, n_families: int) -> None:
    """Idempotent by-date upsert; ascending; CONTRACT.md-compatible ('return' key)."""
    rows: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                rows[str(r["date"])] = r
            except (ValueError, KeyError):
                logger.warning("mop ledger: corrupt line skipped in %s", path)
    rows[date_iso] = {"date": date_iso, "return": round(ret, 8), "n_families": n_families}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(rows[d]) for d in sorted(rows)) + "\n")
    tmp.replace(path)


def run_mop(
    *, db: Any, n_trials: int, roots: tuple[str, ...] = MOP_ROOTS, parquet_dir: str = "data/futures"
) -> int:
    """One PIT day-return across roots -> ledger -> PSR point. Returns n_obs."""
    fetch = build_parquet_series_fetcher(Path(parquet_dir))
    per_root: dict[str, tuple[str, float]] = {}  # root -> (date_iso, ret)
    for root in roots:
        series = fetch(root)
        if not series or len(series) < 2:
            continue
        r = mop_daily_return(series)
        if r is None:
            continue
        per_root[root] = (series[-1].observation_date.isoformat(), r)
    if not per_root:
        logger.warning("mop: no root produced a return (parquet missing/short) — withheld")
        return 0
    latest = max(d for d, _ in per_root.values())
    todays = [r for d, r in per_root.values() if d == latest]
    ledger = Path(MOP_LEDGER)
    upsert_return_row(ledger, latest, sum(todays) / len(todays), len(todays))
    rets = [json.loads(x)["return"] for x in ledger.read_text().splitlines() if x.strip()]
    if db is not None and len(rets) >= 2:
        persist_strategy_series_point(
            db,
            model_id=MOP_MODEL_ID,
            model_version=1,
            domain="futures",
            metric_kind="psr",
            n_observations=len(rets),
            min_observations=MIN_OBSERVATIONS,
            window_anchor=datetime.fromisoformat(latest).replace(tzinfo=UTC),
            window_days=len(rets),
            sim=True,
            psr=probabilistic_sharpe_ratio(rets, n_trials=max(1, n_trials)),
            dsr=global_deflated_sharpe(rets, db=db),  # W1-B: global-counter deflation
            low_sample=len(rets) < MIN_OBSERVATIONS,
            data_root=ScoreboardConfig().data_root,
        )
    return len(rets)


# ── main ─────────────────────────────────────────────────────────────────


# ── Wave-3 (protocol §3, Family B #3): MOP vs the vanilla 252d TSMOM book ──
# The manifest pre-registered `futures_paper_book:sim` as MOP's benchmark; a
# 1/N control over the singleton futures family would be the member itself,
# so the benchmark PAIRED comparison is the pre-registered yardstick (the
# put-write pattern reused). Informational at looks — futures is declared
# NOT a fast domain and cannot trigger VALIDATED.
FUTURES_BENCHMARK_ID = "futures_paper_book:sim"
FUTURES_VANILLA_DATED = "data/research/futures_paper_book.jsonl"
FUTURES_PAIRED_ARTIFACT = "data/research/futures_paired.json"


def write_futures_paired_artifact(
    *,
    as_of: str,
    mop_path: str = MOP_LEDGER,
    vanilla_path: str = FUTURES_VANILLA_DATED,
    artifact_path: str = FUTURES_PAIRED_ARTIFACT,
) -> dict:
    """Paired MOP-vs-vanilla daily deltas → atomic JSON artifact.

    Mirrors the put-write benchmarks block (write_options_sleeve_returns):
    shared-DATE units via ``strategy_paired_daily`` (circular block bootstrap,
    one-sided p), ``published`` only at n ≥ MIN_OBSERVATIONS, no BH keys (the
    benchmarks-family correction happens at decision looks, per protocol §2).
    Fail-soft: a missing series records ``available: false``; an exception
    mid-comparison records ``available: false`` + ``error`` — the artifact is
    ALWAYS rewritten, so a failed run can never leave yesterday's file
    masquerading as today's. ``*_last_date`` fields make a lagging producer
    observable (the 21:45 MTM oneshot writes the vanilla twin; this pairer
    runs at 22:30 — a stale control leg stays statistically valid via
    shared-date pairing but must be VISIBLE, not inferred from n_obs).
    """
    from sibyl.monitoring.scoreboard_pairs import strategy_paired_daily

    def _last_date(path: Path) -> str | None:
        try:
            dates = [json.loads(x).get("date") for x in path.read_text().splitlines() if x.strip()]
            return max(d for d in dates if d) if dates else None
        except Exception:  # noqa: BLE001 — freshness field is best-effort metadata
            return None

    mop = Path(mop_path)
    vanilla = Path(vanilla_path)
    payload: dict = {
        "generated_at": datetime.now(UTC).isoformat(),
        "as_of": as_of,
        "control": FUTURES_BENCHMARK_ID,
        "challenger": MOP_MODEL_ID,
        "available": mop.exists() and vanilla.exists(),
        "min_publish_obs": MIN_OBSERVATIONS,
        "challenger_last_date": _last_date(mop) if mop.exists() else None,
        "control_last_date": _last_date(vanilla) if vanilla.exists() else None,
        "comparison": None,
        "informational_only": True,  # futures is NOT a fast domain (protocol §3)
    }
    if payload["available"]:
        try:
            cmp_ = strategy_paired_daily(
                challenger_returns_path=mop,
                control_returns_path=vanilla,
                challenger_id=MOP_MODEL_ID,
                control_id=FUTURES_BENCHMARK_ID,
                domain="futures",
            )
            payload["comparison"] = {
                "delta_mean": cmp_.mean_delta,
                "ci_low": cmp_.delta_ci_low,
                "ci_high": cmp_.delta_ci_high,
                "p_value": cmp_.p_value,
                "n_obs": cmp_.n_matched,
                "block_len": cmp_.verdict_inputs.get("block_len"),
                "published": cmp_.n_matched >= MIN_OBSERVATIONS,
            }
        except Exception as exc:  # noqa: BLE001 — record the failure, never a stale artifact
            logger.warning("futures paired comparison failed — recorded", exc_info=True)
            payload["available"] = False
            payload["error"] = f"{type(exc).__name__}: {exc}"
    ch_last, ct_last = payload["challenger_last_date"], payload["control_last_date"]
    if ch_last and ct_last and ct_last < ch_last:
        logger.warning(
            "futures paired: control series lags challenger (%s < %s) — "
            "stale vanilla producer? Pairing stays valid (shared dates only).",
            ct_last,
            ch_last,
        )
    out = Path(artifact_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(out)
    logger.info(
        "futures paired artifact: available=%s n=%s",
        payload["available"],
        (payload["comparison"] or {}).get("n_obs"),
    )
    return payload


def refresh_control_1n(
    as_of: str,
    *,
    out_dir: Path | None = None,
    artifact_path: Path | None = None,
) -> tuple[int, bool]:
    """Re-derive ``control_1n`` + the paired artifact AFTER this oneshot's writes.

    Freshness fix (2026-07-15): this oneshot (22:30 UTC) writes ``vrp_harvest_paper``
    AFTER the 22:15 options-sleeves oneshot computed ``control_1n``, and the
    control's dates are the INTERSECTION of every family series — so the day just
    written was always missing and ``control_1n`` ran one day stale (paired
    comparisons silently dropped the newest date). Re-derive it here with the SAME
    §3-named function (``compute_control_1n``) and the SAME frozen manifest
    membership — value-identical to what tomorrow's sleeves run would write;
    freshness only, no booking/membership/math change. Fail-soft; returns
    (rows_written, as_of_present) — the log proves whether TODAY actually landed.
    """
    from write_options_sleeve_returns import compute_control_1n, write_paired_artifact

    from sibyl.trading.sleeves.manifest import get_active, load_manifest

    out = out_dir if out_dir is not None else Path(VRP_RETURNS).parent
    artifact = artifact_path if artifact_path is not None else out.parent / "paired_vs_control.json"
    rows = load_manifest()
    stems = [f"ocaml_{r.name}" for r in get_active(rows, runner="ocaml", domain="options")] + [
        r.name for r in get_active(rows, runner="python", domain="options")
    ]
    control_rows = compute_control_1n(out, stems)
    if control_rows:
        write_paired_artifact(out, artifact, stems, as_of)
    today_present = any(r.get("date") == as_of for r in control_rows)
    return len(control_rows), today_present


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    p.add_argument("--no-db", action="store_true", help="skip scoreboard persistence")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = None
    if not args.no_db:
        try:
            from sibyl.db import get_db

            db = get_db()
        except Exception:  # noqa: BLE001 — scoreboard tap is fail-soft off the hot path
            logger.warning("python strat returns: DB unavailable — points skipped")
    # DOMAIN-scoped PSR families (manifest.family_size): the selection set is
    # per-domain/tournament — the VRP tap competes against the 11-arm options
    # family, the lone MOP challenger against the 1-arm futures family.
    # Fail-soft fallbacks pin today's pre-registered sizes.
    n_trials_options, n_trials_futures = 11, 1
    try:
        from sibyl.trading.sleeves.manifest import family_size, load_manifest

        rows = load_manifest()
        n_trials_options = family_size(rows, domain="options")
        n_trials_futures = family_size(rows, domain="futures")
    except Exception:  # noqa: BLE001 — measurement oneshot, off the hot path
        logger.warning(
            "manifest unreadable — n_trials falls back to options=11 / futures=1", exc_info=True
        )
    try:
        n = run_vrp(as_of=args.as_of, db=db, n_trials=n_trials_options)
        logger.info("vrp: %d observations in series", n)
    except Exception:  # noqa: BLE001 — per-strategy fail-soft (mirror options sleeves)
        logger.warning("vrp: tap failed — point withheld today", exc_info=True)
    try:
        n = run_mop(db=db, n_trials=n_trials_futures)
        logger.info("mop: %d observations in series", n)
    except Exception:  # noqa: BLE001 — per-strategy fail-soft (mirror options sleeves)
        logger.warning("mop: tap failed — point withheld today", exc_info=True)
    try:
        write_futures_paired_artifact(as_of=args.as_of)
    except Exception:  # noqa: BLE001 — paired artifact is measurement, off the hot path
        logger.warning("futures paired artifact failed — skipped today", exc_info=True)
    try:
        n, today_present = refresh_control_1n(args.as_of)
        logger.info(
            "control_1n refresh: %d rows; as_of=%s present=%s", n, args.as_of, today_present
        )
    except Exception:  # noqa: BLE001 — freshness-only; the sleeves oneshot re-derives tomorrow
        logger.warning("control_1n refresh failed — skipped today", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
