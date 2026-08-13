"""Crypto bracket flywheel funnel — observability for the closed loop.

After the remediation (PR1-5), the crypto cohort flywheel is:

    decisions recorded  →  settled vs Kalshi (PR4 poller)  →  scored (tournament)

This module reports whether that loop is actually FLOWING: per-challenger
counts of decisions in, outcomes settled, and the resulting band-prediction IC,
plus a settlement-lag view (decided contracts with no outcome yet — the early
warning that the poller is missing Kalshi's ~2-3d window). It is read-only over
the two JSONL ledgers + the tournament scorer; safe to call from a dashboard
endpoint or a CLI.

TAIL-SCOPED since the jsonl-rotation change: both ledgers keep bounded live
tails (decisions 14d/96MiB, outcomes 45d/160MiB — ``sibyl-jsonl-rotate.timer``),
so the ``total_*``/``distinct_*``/``pending_settlement`` counts describe the
live tail, not all history. That is the honest funnel view anyway — the flow
being measured is the last few weeks, and an all-history pending count would
carry contracts nothing can ever clear. The IC window (30d) sits inside the
outcomes tail.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.parser import CRYPTO_PREFIXES
from sibyl.domains.crypto.training.bracket_validation import score_cohort

DEFAULT_DECISIONS_PATH = "data/validator_decisions.jsonl"
DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"


def _is_crypto(contract_id: str) -> bool:
    up = (contract_id or "").upper()
    return any(up.startswith(p) for p in CRYPTO_PREFIXES)


@dataclass
class ChallengerFunnel:
    model_id: str
    decisions: int  # decision rows (crypto) attributed to this challenger
    settled_outcomes: int  # outcome rows for this challenger
    ic: float | None  # band-prediction IC over the scoring window
    n_scored: int  # observations contributing to the IC
    last_settled_at: str | None


@dataclass
class FlywheelStatus:
    domain: str = "crypto"
    total_decisions: int = 0
    total_outcomes: int = 0
    distinct_contracts_decided: int = 0
    distinct_contracts_settled: int = 0
    pending_settlement: int = 0  # decided contracts with no outcome yet
    challengers: list[ChallengerFunnel] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["challengers"] = [asdict(c) for c in self.challengers]
        return d


def _iter_jsonl(path: Path):
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def compute_flywheel_status(
    *,
    model_ids: list[str],
    as_of: str,
    decisions_path: str | Path = DEFAULT_DECISIONS_PATH,
    outcomes_path: str | Path = DEFAULT_OUTCOMES_PATH,
    window_days: int = 30,
) -> FlywheelStatus:
    """Compute the crypto flywheel funnel for the given challengers.

    Args:
        model_ids: the cohort challengers to report (e.g. crypto_*_v17).
        as_of: ISO timestamp; the IC scoring window is [as_of-window_days, as_of].
        decisions_path / outcomes_path: the JSONL ledgers.
        window_days: IC scoring window.
    """
    dec_counts: dict[str, int] = {m: 0 for m in model_ids}
    decided_contracts: set[str] = set()
    for row in _iter_jsonl(Path(decisions_path)):
        cid = row.get("contract_id")
        if not cid or not _is_crypto(cid):
            continue
        mid = (row.get("signal") or {}).get("model_id")
        # Scope to the requested challengers only — a shared ledger may carry
        # rows from out-of-scope models (legacy/v16b) whose contracts the poller
        # for THIS cohort can't clear, which would inflate distinct_decided +
        # pending_settlement with an unclearable backlog.
        if mid in dec_counts:
            dec_counts[mid] += 1
            decided_contracts.add(cid)

    out_counts: dict[str, int] = {m: 0 for m in model_ids}
    last_settled: dict[str, str | None] = {m: None for m in model_ids}
    settled_contracts: set[str] = set()
    total_outcomes = 0
    for row in _iter_jsonl(Path(outcomes_path)):
        cid = row.get("contract_id")
        if not cid or not _is_crypto(cid):
            continue
        if (row.get("domain") or "") != "crypto":
            continue
        total_outcomes += 1
        settled_contracts.add(cid)
        mid = row.get("model_id")
        if mid in out_counts:
            out_counts[mid] += 1
            sat = row.get("settled_at")
            if sat and (last_settled[mid] is None or sat > last_settled[mid]):
                last_settled[mid] = sat

    scores = score_cohort(
        model_ids=model_ids,
        as_of=as_of,
        outcomes_path=str(outcomes_path),
        window_days=window_days,
    )

    challengers = [
        ChallengerFunnel(
            model_id=m,
            decisions=dec_counts.get(m, 0),
            settled_outcomes=out_counts.get(m, 0),
            ic=scores[m].ic,
            n_scored=scores[m].n_observations,
            last_settled_at=last_settled.get(m),
        )
        for m in model_ids
    ]

    total_decisions = sum(dec_counts.values())
    pending = len(decided_contracts - settled_contracts)
    return FlywheelStatus(
        domain="crypto",
        total_decisions=total_decisions,
        total_outcomes=total_outcomes,
        distinct_contracts_decided=len(decided_contracts),
        distinct_contracts_settled=len(settled_contracts),
        pending_settlement=pending,
        challengers=challengers,
    )
