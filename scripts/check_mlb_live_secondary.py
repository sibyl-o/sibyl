#!/usr/bin/env python3
"""ADR-025 §4 live-secondary validation check (MLB) — manual-run report.

Compares the promoted candidate's live Brier over its first N settled GAMES
against the incumbent's Brier over the preceding same-length window (tolerance
+0.01 — candidate may be at most 0.01 worse). Read-only; the verdict is
operator input, not an automatic demotion.

Two ledger hazards are filtered (see sibyl.autopilot.live_secondary):
  1. re-scoring — one game has dozens of correlated rows → collapse to one
     pre-game forecast per game;
  2. non-forecasts — rows "predicted" at/after game start (incl. a 2026-07-12
     backfill burst that re-scored already-SETTLED June/July markets) are
     dropped, since scoring a known outcome is lookahead.
Before either runs, the fetch excludes rows the ledger has quarantined
(migration 052: lookahead, wrong-day settlement; #2333).
The game start is parsed from the Kalshi ticker (ET). Both windows are anchored
on that game start, not settled_at (scrambled by backfill) or predicted_at
(a re-scan-cadence artifact). Dropped-row counts are reported.

Domains: MLB (default) and NHL. MLB embeds the start time in the ticker; NHL is
date-only, so ``--domain nhl`` resolves the start from ``nhl_games.game_start_utc``
(2026-07-17 wiring). ``--baseline forward --domain nhl`` requires an explicit
``--anchor-excess`` (the default anchor is mlb_v1's). Until NHL accrues a live
paired window (post-Oct-7), a forward run honestly returns ACCUMULATING/INSUFFICIENT.

Run on gmk (needs /etc/sibyl/env for PG):
    set -a; . /etc/sibyl/env; set +a
    uv run python scripts/check_mlb_live_secondary.py
    # explicit ids / knobs:
    uv run python scripts/check_mlb_live_secondary.py \
        --candidate mlb_20260712 --incumbent mlb_honest2_20260711 \
        --n-target 100 --tolerance 0.01 --json /tmp/adr025_check.json

Exit codes: 0 = PASS or INSUFFICIENT_N (report-only), 2 = REGRESSION.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sibyl.autopilot.live_secondary import (  # noqa: E402
    DEFAULT_N_TARGET,
    DEFAULT_TOLERANCE,
    build_windows,
    evaluate_live_secondary,
    make_nhl_game_start_resolver,
    reduce_pregame_events,
)


def _open_db():
    """SibylDatabase.from_env() — the bare constructor defaults to an empty
    password and fails against gmk's Postgres (same footgun as
    scripts/backfill_settlement_event_orphans.py::_open_db)."""
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def _resolve_one(db, domain: str, status: str, before_reg=None):
    """Resolve (model_id, version) for the newest registration of `status`,
    optionally registered before `before_reg`. Returns None if none."""
    if before_reg is None:
        return db.fetch_one_dict(
            "SELECT model_id, version FROM model_registry "
            "WHERE domain = %s AND status = %s "
            "ORDER BY registered_at DESC, model_id DESC LIMIT 1",
            (domain, status),
        )
    return db.fetch_one_dict(
        "SELECT model_id, version FROM model_registry "
        "WHERE domain = %s AND status = %s AND registered_at < %s "
        "ORDER BY registered_at DESC, model_id DESC LIMIT 1",
        (domain, status, before_reg),
    )


def _resolve_candidate(db, domain: str, candidate: str | None) -> tuple[str, int]:
    """Resolve the candidate (model_id, version) only — no incumbent needed.

    Default = newest registry 'production'. The market-baseline path uses this
    directly (its whole point is that no valid incumbent exists)."""
    if candidate is None:
        row = _resolve_one(db, domain, "production")
        if row is None:
            raise SystemExit(f"no production model in registry for domain={domain}")
        return row["model_id"], int(row["version"])
    row = db.fetch_one_dict("SELECT version FROM model_registry WHERE model_id = %s", (candidate,))
    return candidate, int(row["version"]) if row else 0


def _resolve_models(db, domain: str, candidate: str | None, incumbent: str | None):
    """Resolve (model_id, version) for both sides.

    Default candidate = newest registry 'production'. Default incumbent = the
    most recently REGISTERED 'deprecated' model registered before the
    candidate — the registry keeps no durable promotion audit, so this
    heuristic reconstructs "the model the promotion demoted". `updated_at` is
    NOT used: unrelated registry sweeps touch it (observed: mlb_v2 outranked
    the real incumbent mlb_honest2_20260711). Override either with --candidate
    / --incumbent. Versions are pinned so ledger rows from a same-model_id
    different-version (or an unrelated identity like mlb_v1) can't leak in.
    """
    candidate, cand_ver = _resolve_candidate(db, domain, candidate)

    # registered_at of the candidate, used to bound the incumbent search
    cand_reg = db.fetch_one_dict(
        "SELECT registered_at FROM model_registry WHERE model_id = %s", (candidate,)
    )
    before = cand_reg["registered_at"] if cand_reg else None

    if incumbent is None:
        row = _resolve_one(db, domain, "deprecated", before_reg=before)
        if row is None:
            raise SystemExit(
                f"no deprecated model registered before {candidate}; pass --incumbent explicitly"
            )
        incumbent, inc_ver = row["model_id"], int(row["version"])
        print(
            f"  note: incumbent auto-resolved to {incumbent} (most recent "
            "deprecated registration before the candidate; heuristic — "
            "override with --incumbent if wrong)"
        )
    else:
        row = db.fetch_one_dict(
            "SELECT version FROM model_registry WHERE model_id = %s", (incumbent,)
        )
        inc_ver = int(row["version"]) if row else 0

    return (candidate, cand_ver), (incumbent, inc_ver)


def _game_start_resolver(db, domain):
    """The (event_ticker, contract_id) -> game_start resolver for `domain`.

    None means "use reduce_pregame_events' MLB default" (start parsed from the
    event_ticker). NHL resolves from nhl_games.game_start_utc keyed on the full
    contract_id — so every fetcher below carries contract_id as the 6th element.
    """
    if domain == "nhl":
        return make_nhl_game_start_resolver(db.fetch_one_dict)
    return None


def _reduce(raw, resolver):
    """reduce_pregame_events with the domain resolver (None → MLB default)."""
    if resolver is None:
        return reduce_pregame_events(raw)
    return reduce_pregame_events(raw, game_start_resolver=resolver)


def _fetch_settled_rows(db, domain, model_id, version):
    """All settled, non-backtest ledger rows for a (model_id, version), as
    (event_ticker, predicted_prob, outcome, predicted_at, None, contract_id)
    tuples (market slot None; contract_id carries the NHL resolution key).
    Bounded by a model's lifetime; the pure reduce_pregame_events collapses
    re-scores and drops non-forecasts."""
    rows = db.fetch_all_dicts(
        "SELECT event_ticker, predicted_prob AS p, outcome AS y, predicted_at, contract_id "
        "FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version = %s "
        "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND NOT COALESCE(quarantined, FALSE) "  # migration 052: unfit for measurement
        # deterministic order → reduce_pregame_events' tie-break on equal
        # predicted_at within a game is reproducible run-to-run
        "ORDER BY predicted_at ASC, contract_id ASC",
        (domain, model_id, version),
    )
    return [
        (r["event_ticker"], r["p"], r["y"], r["predicted_at"], None, r["contract_id"]) for r in rows
    ]


def _fetch_settled_rows_with_market(db, domain, model_id, version):
    """Like _fetch_settled_rows, plus the market-implied P(YES) per row.

    market_price_cents is the TRADED side's price, so P(YES) = price/100 for a
    'yes' row and (100-price)/100 for a 'no' row. Rows with side_known false,
    an unknown side, or a NULL price yield market=None (the pure evaluator
    counts them as n_no_market — never guessed).
    """
    rows = db.fetch_all_dicts(
        "SELECT event_ticker, predicted_prob AS p, outcome AS y, predicted_at, "
        "market_price_cents AS mkt, side, side_known, contract_id "
        "FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version = %s "
        "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND NOT COALESCE(quarantined, FALSE) "  # migration 052: unfit for measurement
        "ORDER BY predicted_at ASC, contract_id ASC",
        (domain, model_id, version),
    )
    out = []
    for r in rows:
        market = None
        side = (r.get("side") or "").lower()
        if r.get("mkt") is not None and r.get("side_known") and side in ("yes", "no"):
            price = float(r["mkt"])
            market = price / 100.0 if side == "yes" else (100.0 - price) / 100.0
        out.append((r["event_ticker"], r["p"], r["y"], r["predicted_at"], market, r["contract_id"]))
    return out


def _run_market_baseline(db, domain, candidate, n_target, tolerance, brier_ceiling):
    """ADR-025 look-1 amendment (operator sign-off 2026-07-15): same-game paired
    model-vs-market Brier over the candidate's first n_target genuine pre-game
    settled games. Runbook: docs/runbooks/jul20-checkpoint-2026.md §1."""
    from sibyl.autopilot.live_secondary import evaluate_market_baseline

    cand_id, cand_ver = candidate
    raw = _fetch_settled_rows_with_market(db, domain, cand_id, cand_ver)
    events, n_nf, n_unp = _reduce(raw, _game_start_resolver(db, domain))
    verdict = evaluate_market_baseline(
        events, n_target=n_target, tolerance=tolerance, brier_ceiling=brier_ceiling
    )
    return verdict, events, (len(raw), len(events), n_nf, n_unp)


def _run_forward_gate(db, domain, candidate, anchor_excess, tolerance, brier_ceiling):
    """ADR-025 §4 codification (2026-07-16): checkpointed market-paired excess
    vs the last-valid-production anchor. Governs look-2+ / NHL Oct-7 / all
    future sports promotions — NOT look-1 of mlb_20260712 (that stays under
    the deployed market-baseline rule). Domain-aware pre-game reduction: MLB
    parses the start from the ticker; NHL resolves it from nhl_games.game_start_utc
    (2026-07-17 wiring). The anchor for a non-MLB domain must be passed
    explicitly (its default is mlb_v1's — see main())."""
    from sibyl.autopilot.live_secondary import evaluate_forward_gate

    cand_id, cand_ver = candidate
    raw = _fetch_settled_rows_with_market(db, domain, cand_id, cand_ver)
    events, n_nf, n_unp = _reduce(raw, _game_start_resolver(db, domain))
    verdict = evaluate_forward_gate(
        events,
        anchor_excess=anchor_excess,
        base_tolerance=tolerance,
        brier_ceiling=brier_ceiling,
    )
    return verdict, events, (len(raw), len(events), n_nf, n_unp)


def _fetch_windows(db, domain, candidate, incumbent, n_target):
    """Fetch + reduce both sides to pre-game, per-game forecasts, then window.

    Returns (cand_pairs, inc_pairs, boundary_game_start, cand_stats, inc_stats)
    where *_stats = (n_raw_rows, n_games, n_nonforecast_dropped,
    n_unparseable_dropped). The drop counts surface the lookahead
    contamination + any ticker-parse gaps to the operator.
    """
    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent
    resolver = _game_start_resolver(db, domain)

    cand_raw = _fetch_settled_rows(db, domain, cand_id, cand_ver)
    inc_raw = _fetch_settled_rows(db, domain, inc_id, inc_ver)
    cand_events, cand_nf, cand_unp = _reduce(cand_raw, resolver)
    inc_events, inc_nf, inc_unp = _reduce(inc_raw, resolver)

    cand_pairs, inc_pairs = build_windows(cand_events, inc_events, n_target)
    boundary = cand_events[0].game_start if cand_events else None
    cand_stats = (len(cand_raw), len(cand_events), cand_nf, cand_unp)
    inc_stats = (len(inc_raw), len(inc_events), inc_nf, inc_unp)
    return cand_pairs, inc_pairs, boundary, cand_stats, inc_stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--domain", default="mlb")
    ap.add_argument("--candidate", default=None, help="default: registry production")
    ap.add_argument("--incumbent", default=None, help="default: most recently deprecated")
    ap.add_argument("--n-target", type=int, default=DEFAULT_N_TARGET)
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    ap.add_argument(
        "--baseline",
        choices=("incumbent", "market", "forward"),
        default="incumbent",
        help=(
            "incumbent = the original ADR-025 comparison; market = the look-1 "
            "amendment (operator sign-off 2026-07-15): same-game paired "
            "model-vs-market Brier — use when the incumbent has no valid live "
            "window (runbook docs/runbooks/jul20-checkpoint-2026.md §1); "
            "forward = the §4 codification (2026-07-16): checkpointed "
            "(19/50/100) market-paired excess vs the last-valid-production "
            "anchor — governs look-2+ and NHL from Oct-7 (ignores --n-target)"
        ),
    )
    ap.add_argument(
        "--brier-ceiling",
        type=float,
        default=0.25,
        help="absolute-skill guardrail for --baseline market/forward (amendment §1)",
    )
    ap.add_argument(
        "--anchor-excess",
        type=float,
        default=None,
        help=(
            "--baseline forward only: the anchor live excess "
            "(Brier_model - Brier_market) of the last VALID production model; "
            "default = mlb_v1's -0.0096 (ADR-025 §4 codification)"
        ),
    )
    ap.add_argument("--json", default=None, help="also write the verdict JSON here")
    args = ap.parse_args()

    db = _open_db()

    if args.baseline == "forward":
        from sibyl.autopilot.live_secondary import DEFAULT_ANCHOR_EXCESS

        if args.anchor_excess is None and args.domain != "mlb":
            # The default anchor is mlb_v1's live excess — meaningless for
            # another sport. Refuse to run against a silently-wrong anchor
            # (panel catch, 2026-07-16 review): each domain's anchor must be
            # derived from ITS last valid production window and passed
            # explicitly (NHL: part of the pre-Oct-7 wiring check).
            raise SystemExit(
                f"--baseline forward for domain={args.domain!r} requires an explicit "
                "--anchor-excess (the default -0.0096 is mlb_v1's anchor, MLB-only)"
            )
        anchor = args.anchor_excess if args.anchor_excess is not None else DEFAULT_ANCHOR_EXCESS
        candidate = _resolve_candidate(db, args.domain, args.candidate)
        cand_id, cand_ver = candidate
        verdict, events, (c_rows, c_games, c_nf, c_unp) = _run_forward_gate(
            db, args.domain, candidate, anchor, args.tolerance, args.brier_ceiling
        )
        print(f"ADR-025 §4 forward gate (codified 2026-07-16) — domain={args.domain}")
        print(
            f"  candidate: {cand_id} v{cand_ver} — {c_games} pre-game forecast GAMES "
            f"(from {c_rows} settled rows; dropped {c_nf} non-forecast, {c_unp} unparseable)"
        )
        print(
            f"  paired: {verdict.n_paired} games with a usable market quote "
            f"({verdict.n_no_market} unquoted); anchor excess {anchor:+.4f}; "
            f"checkpoints {verdict.checkpoints}"
        )
        for r in verdict.results:
            status = "FAIL" if (r.breach or r.ceiling_breach) else "held"
            print(
                f"    n={r.n}: model {r.brier_model:.4f} market {r.brier_market:.4f} "
                f"excess {r.excess:+.4f} vs bound {r.bound:+.4f} (τ={r.tolerance:.4f}) → {status}"
            )
        print(f"  VERDICT: {verdict.verdict}")
        print(f"  {verdict.reason}")
        if args.json:
            payload = verdict.to_dict() | {
                "domain": args.domain,
                "candidate": cand_id,
                "candidate_version": cand_ver,
                "baseline": "forward",
                "unit": "game",
            }
            Path(args.json).write_text(json.dumps(payload, indent=2, default=str) + "\n")
            print(f"  json → {args.json}")
        # forward path emits PASS | FAIL | ACCUMULATING
        return 2 if verdict.verdict == "FAIL" else 0

    if args.baseline == "market":
        candidate = _resolve_candidate(db, args.domain, args.candidate)
        cand_id, cand_ver = candidate
        verdict, events, (c_rows, c_games, c_nf, c_unp) = _run_market_baseline(
            db, args.domain, candidate, args.n_target, args.tolerance, args.brier_ceiling
        )
        print(
            f"ADR-025 live-secondary check (MARKET baseline, look-1 amendment) — domain={args.domain}"
        )
        print(
            f"  candidate: {cand_id} v{cand_ver} — {c_games} pre-game forecast GAMES "
            f"(from {c_rows} settled rows; dropped {c_nf} non-forecast, {c_unp} unparseable)"
        )
        print(
            f"  paired window: first {verdict.n_used}/{args.n_target} games with a usable "
            f"market quote ({verdict.n_no_market} total pre-game games had no usable quote)"
        )
        print(
            f"  model Brier: {verdict.brier_model}  market Brier: {verdict.brier_market}  "
            f"delta: {verdict.delta}"
        )
        print(f"  VERDICT: {verdict.verdict}")
        print(f"  {verdict.reason}")
        if args.json:
            import dataclasses

            payload = dataclasses.asdict(verdict) | {
                "domain": args.domain,
                "candidate": cand_id,
                "candidate_version": cand_ver,
                "baseline": "market",
                "unit": "game",
            }
            Path(args.json).write_text(json.dumps(payload, indent=2, default=str))
            print(f"  json → {args.json}")
        # market path emits PASS | FAIL | INSUFFICIENT_N (never REGRESSION)
        return 2 if verdict.verdict == "FAIL" else 0

    candidate, incumbent = _resolve_models(db, args.domain, args.candidate, args.incumbent)
    cand, inc, boundary, cand_stats, inc_stats = _fetch_windows(
        db, args.domain, candidate, incumbent, args.n_target
    )
    verdict = evaluate_live_secondary(cand, inc, n_target=args.n_target, tolerance=args.tolerance)

    cand_id, cand_ver = candidate
    inc_id, inc_ver = incumbent
    c_rows, c_games, c_nf, c_unp = cand_stats
    i_rows, i_games, i_nf, i_unp = inc_stats
    print(f"ADR-025 live-secondary check — domain={args.domain}")
    print(
        f"  candidate: {cand_id} v{cand_ver} — {c_games} pre-game forecast GAMES "
        f"(from {c_rows} settled rows; dropped {c_nf} non-forecast "
        f"[in-play/post-settle], {c_unp} unparseable-ticker)"
    )
    print(
        f"  incumbent: {inc_id} v{inc_ver} — {i_games} pre-game forecast GAMES "
        f"(from {i_rows} settled rows; dropped {i_nf} non-forecast, "
        f"{i_unp} unparseable-ticker)"
    )
    print(f"  boundary (candidate's first live game start, UTC): {boundary}")
    print(f"  compared over {verdict.n_compared} games (Brier per game, pre-game only)")
    print(
        "  note: candidate & incumbent windows are DIFFERENT game sets (first-N vs "
        "preceding-N across the handover) — delta reflects skill + market drift"
    )
    if c_nf or i_nf:
        print(
            f"  ⚠ {c_nf + i_nf} ledger rows were non-forecasts (predicted at/after "
            "game start — a paper-trader backfill re-scored already-settled markets); "
            "excluded so they can't corrupt Brier. Worth a data-quality look."
        )
    print(f"  VERDICT: {verdict.verdict}")
    print(f"  {verdict.reason}")

    if args.json:
        payload = verdict.to_dict() | {
            "domain": args.domain,
            "candidate": cand_id,
            "candidate_version": cand_ver,
            "incumbent": inc_id,
            "incumbent_version": inc_ver,
            "candidate_rows_settled": c_rows,
            "candidate_games_pregame": c_games,
            "candidate_nonforecast_dropped": c_nf,
            "candidate_unparseable_dropped": c_unp,
            "incumbent_rows_settled": i_rows,
            "incumbent_games_pregame": i_games,
            "incumbent_nonforecast_dropped": i_nf,
            "incumbent_unparseable_dropped": i_unp,
            "unit": "game",
            "boundary_game_start_utc": str(boundary) if boundary else None,
        }
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
        print(f"  json → {args.json}")

    return 2 if verdict.verdict == "REGRESSION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
