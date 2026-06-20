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
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.r_strategy_runner import score_r_strategy
from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.research.tournament import ChallengerSpec, RoundResult

logger = logging.getLogger(__name__)

DEFAULT_R_DIR = "r_strategies"
DEFAULT_DATA_DIR = "data/equities/prices"
DEFAULT_OUT_DIR = "data/research/r_strategy_returns"
DOMAIN = "rstrat"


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
    scorer: Callable[..., RoundResult | None] = score_r_strategy,
) -> RoundResult | None:
    """Register (if new), run, and record one strategy's round. Returns the round
    (or ``None`` when the run failed / was too short — then nothing is recorded)."""
    if name not in tournament.state.challengers:
        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id="r_strategy"))
    out_path = str(Path(out_dir) / f"{name}.jsonl")
    result = scorer(
        script,
        challenger_name=name,
        as_of=as_of,
        out_path=out_path,
        domain=DOMAIN,
        data_dir=data_dir,
    )
    if result is not None:
        tournament.record_round(result)
    return result


def run(
    *,
    as_of: str,
    r_dir: str = DEFAULT_R_DIR,
    data_dir: str = DEFAULT_DATA_DIR,
    out_dir: str = DEFAULT_OUT_DIR,
    state_path: str | None = None,
    scorer: Callable[..., RoundResult | None] = score_r_strategy,
) -> StrategyTournament:
    """Score all discovered strategies into the ``rstrat`` tournament + recompute
    the leaderboard. Returns the tournament (for inspection/tests)."""
    tournament = StrategyTournament(domain=DOMAIN, state_path=state_path)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    for name, script in discover_strategies(r_dir):
        rr = score_into_tournament(
            tournament, name, script, as_of=as_of, data_dir=data_dir, out_dir=out_dir, scorer=scorer
        )
        if rr is None:
            logger.warning("run_r_strategies: %s — skipped (run failed/too short)", name)
        else:
            logger.info(
                "run_r_strategies: %s PSR=%.4f n=%d", name, rr.ic or float("nan"), rr.n_observations
            )
    tournament.compute_leaderboard()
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
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    t = run(
        as_of=args.as_of,
        r_dir=args.r_dir,
        data_dir=args.data_dir,
        out_dir=args.out_dir,
        state_path=args.state_path,
    )
    for entry in t.compute_leaderboard():
        logger.info("leaderboard: %s", entry)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
