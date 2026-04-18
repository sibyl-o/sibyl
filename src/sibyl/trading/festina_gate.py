"""Interactive decision gate — operator review of the latest Festina run.

The gate is the "human accountability" half of Festina-Lente's weekly
cadence: the engine recommends, the operator accepts or overrides per
ticker, and the override is persisted so execution-alpha analysis can
tell what the operator diverged from the engine.

Pure logic lives in `prompt_overrides` which takes a prompt callable —
the CLI supplies `typer.prompt`, tests supply a mock that returns a
scripted sequence. No direct I/O here; the CLI module wires it up.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sibyl.trading.festina import VERDICT_TIERS

logger = logging.getLogger(__name__)


PromptFn = Callable[[str], str]


def prompt_overrides(
    positions: list[dict[str, Any]],
    prompt_fn: PromptFn,
) -> dict[str, str]:
    """Walk the operator through each position and collect overrides.

    For every position, the prompt shows the ticker, the engine's verdict,
    and the composite + acceleration, then asks for the operator's
    decision. The valid responses are any element of `VERDICT_TIERS`
    (case-insensitive) or an empty string to accept the engine's verdict.

    Only overrides that *differ* from the engine verdict are returned.
    This keeps festina_runs.operator_override sparse — a full agreement
    run writes {} not {ticker: "HOLD", ...} with every row.

    Args:
        positions: Iterable of dicts with keys `ticker`, `verdict`,
            `composite`, `acceleration` — as produced by
            `FestinaShadowPortfolio.get_positions`.
        prompt_fn: Callable taking the prompt string and returning the
            operator's response. Typically `typer.prompt` in the CLI.

    Returns:
        Dict mapping ticker -> operator verdict (only divergences).
    """
    valid = {tier.upper() for tier in VERDICT_TIERS}
    overrides: dict[str, str] = {}

    for pos in positions:
        ticker = pos["ticker"]
        engine_verdict = pos["verdict"]
        composite = pos["composite"]
        accel = pos["acceleration"]

        question = (
            f"\n{ticker}: engine says {engine_verdict} "
            f"(composite={composite:+.3f}, accel={accel:+.2f})\n"
            f"Your call [{'/'.join(VERDICT_TIERS)} or Enter to accept]"
        )
        raw = prompt_fn(question).strip().upper()

        if raw == "" or raw == engine_verdict.upper():
            continue

        if raw not in valid:
            logger.warning(
                "Invalid override %r for %s — skipping (engine verdict retained)",
                raw,
                ticker,
            )
            continue

        overrides[ticker] = raw

    return overrides
