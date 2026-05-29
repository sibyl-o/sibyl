"""Reward bundle + eval-panel builder for the FOMC Fed-statement analyzer prompt.

Fitness = **Spearman rank correlation of ``hawkish_score`` vs the realized signed
monetary outcome** across FOMC events (a single time-series cross-section — FOMC
meetings are ~8/yr, so this is a *small-N, directional* signal, a different reward
shape from the equity analyst's cross-sectional Rank IC).

Data:
  * statements — ``data/economics/fomc_texts/<DATE>_statement.txt`` (persisted).
  * labels — a separate ``date → signed-outcome`` source the operator supplies
    (e.g. realized target-rate change in bps, or post-FOMC 2Y-yield move; positive
    = hawkish outcome). No persisted labels file is assumed; ``build_panel``
    errors clearly if it is missing.

Small-N caveat (flagged in the plan): with ~8 events/yr the correlation is noisy;
this artifact's reward is the weakest of the quantitative ones and should be read
as directional, not precise.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from sibyl.domains.economics.llm.fed_statement_analyzer import FedPrompts
from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle

logger = logging.getLogger(__name__)

DEFAULT_TEXTS_REL = "data/economics/fomc_texts"
DEFAULT_LABELS_REL = "data/economics/fomc_labels.parquet"
DEFAULT_PANEL_REL = "data/optim/fed_statement_prompt_eval_panel.parquet"
DEFAULT_HOLDOUT_FRACTION = 0.3
DEFAULT_TEXT_CHAR_CAP = 6000
_SMOKE_N = 3
_PANEL_COLUMNS = ["fomc_date", "text", "label"]


@dataclass(frozen=True)
class FedEvalRecord:
    """One FOMC event: statement text + realized signed outcome label."""

    fomc_date: str
    text: str
    label: float


class _AnalystProtocol(Protocol):
    def analyze(self, text: str, *, previous_score: float | None = ...) -> Any: ...


AnalystFactory = Callable[[FedPrompts], _AnalystProtocol]


def prompts_from_value(value: dict[str, str]) -> FedPrompts:
    return FedPrompts(instruction=value["FED_INSTRUCTION"], output_spec=value["FED_OUTPUT_SPEC"])


# ── pure assembly ──────────────────────────────────────────────────────


def assemble_panel(
    *, texts: dict[str, str], labels: dict[str, float], text_char_cap: int = DEFAULT_TEXT_CHAR_CAP
) -> list[FedEvalRecord]:
    """Pair statement texts with labels by date (pure, no I/O)."""
    records = []
    for date in sorted(set(texts) & set(labels)):
        text = (texts[date] or "").strip()[:text_char_cap]
        if text:
            records.append(FedEvalRecord(fomc_date=date, text=text, label=float(labels[date])))
    return records


def records_to_df(records: Sequence[FedEvalRecord]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"fomc_date": r.fomc_date, "text": r.text, "label": r.label} for r in records],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df: pd.DataFrame) -> list[FedEvalRecord]:
    return [
        FedEvalRecord(fomc_date=str(r["fomc_date"]), text=str(r["text"]), label=float(r["label"]))
        for _, r in df.iterrows()
    ]


def panel_hash(records: Sequence[FedEvalRecord]) -> str:
    keys = sorted(f"{r.fomc_date}:{r.label:.4f}" for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def split_by_date(
    records: Sequence[FedEvalRecord], *, holdout_fraction: float
) -> tuple[list[FedEvalRecord], list[FedEvalRecord]]:
    ordered = sorted(records, key=lambda r: r.fomc_date)
    if len(ordered) < 2:
        return list(ordered), []
    n_hold = max(1, round(holdout_fraction * len(ordered)))
    return ordered[:-n_hold], ordered[-n_hold:]


# ── scoring ────────────────────────────────────────────────────────────


def _score_records(records: Sequence[FedEvalRecord], analyst: _AnalystProtocol) -> ScoreResult:
    """Spearman(hawkish_score, realized signed outcome) across the FOMC events."""
    from sibyl.trading.festina._stats import rank_correlation

    scores: list[float] = []
    labels: list[float] = []
    traces: list[Trace] = []
    for r in records:
        signals = analyst.analyze(r.text)
        hawk = getattr(signals, "hawkish_score", None)
        numeric = float(hawk) if isinstance(hawk, (int, float)) else None
        ok = numeric is not None and -1.0 <= numeric <= 1.0
        value = numeric if ok and numeric is not None else 0.0
        scores.append(value)
        labels.append(r.label)
        traces.append(
            Trace(
                item_id=r.fomc_date,
                ok=bool(ok),
                score=value,
                detail={} if ok else {"hawkish_score": hawk},
            )
        )
    rc = rank_correlation(scores, labels) if len(scores) >= 2 else None
    return ScoreResult(reward=float(rc) if rc is not None else 0.0, traces=tuple(traces))


def _default_analyst_factory(prompts: FedPrompts) -> _AnalystProtocol:
    import os

    from sibyl.domains.economics.llm.fed_statement_analyzer import (
        FedAnalyzerConfig,
        FedStatementAnalyzer,
    )

    cfg = FedAnalyzerConfig(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
    return FedStatementAnalyzer(config=cfg, prompts=prompts)


def build_reward_from_records(
    records: Sequence[FedEvalRecord],
    *,
    analyst_factory: AnalystFactory | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    factory = analyst_factory or _default_analyst_factory
    train, holdout = split_by_date(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        return _score_records(list(items), factory(prompts_from_value(value)))

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        analyst = factory(prompts_from_value(value))
        n_ok = 0
        failures: list[dict[str, Any]] = []
        for r in smoke_items:
            hawk = getattr(analyst.analyze(r.text), "hawkish_score", None)
            if isinstance(hawk, (int, float)) and -1.0 <= float(hawk) <= 1.0:
                n_ok += 1
            else:
                failures.append({"date": r.fomc_date, "hawkish_score": hawk})
        return StructuralReport(len(smoke_items), n_ok, tuple(failures))

    return RewardBundle(
        score_fn=score_fn,
        eval_items=train,
        holdout_items=holdout,
        smoke_eval_fn=smoke_eval_fn,
    )


# ── I/O ────────────────────────────────────────────────────────────────


def _load_statements(texts_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(texts_dir.glob("*_statement.txt")):
        date = p.name.split("_statement.txt")[0]
        out[date] = p.read_text(errors="replace")
    return out


def _load_labels(labels_path: Path) -> dict[str, float]:
    df = pd.read_parquet(labels_path)
    date_col = "date" if "date" in df.columns else "fomc_date"
    return {str(r[date_col]): float(r["label"]) for _, r in df.iterrows()}


def build_panel(
    *,
    repo_dir: Path | str,
    texts_dir: Path | str | None = None,
    labels_path: Path | str | None = None,
) -> Path:
    repo_dir = Path(repo_dir)
    tdir = Path(texts_dir) if texts_dir is not None else repo_dir / DEFAULT_TEXTS_REL
    lpath = Path(labels_path) if labels_path is not None else repo_dir / DEFAULT_LABELS_REL
    if not tdir.is_dir():
        raise FileNotFoundError(f"no FOMC texts dir at {tdir}")
    if not lpath.is_file():
        raise FileNotFoundError(
            f"no FOMC labels at {lpath} — provide a parquet with columns date,label "
            f"(realized signed monetary outcome per FOMC date)"
        )
    records = assemble_panel(texts=_load_statements(tdir), labels=_load_labels(lpath))
    if not records:
        raise ValueError("no overlapping (statement, label) FOMC dates")
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info(
        "fed build_panel: %d events -> %s (hash=%s)", len(records), out, panel_hash(records)
    )
    return out


def build_reward(
    *,
    repo_dir: Path | str,
    panel_path: Path | str | None = None,
    analyst_factory: AnalystFactory | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    repo_dir = Path(repo_dir)
    path = Path(panel_path) if panel_path is not None else repo_dir / DEFAULT_PANEL_REL
    if not path.is_file():
        raise FileNotFoundError(
            f"eval panel not found at {path} — run `sibyl optimize build-panel "
            f"fed_statement_prompt` first (needs FOMC labels)"
        )
    records = df_to_records(pd.read_parquet(path))
    return build_reward_from_records(
        records, analyst_factory=analyst_factory, holdout_fraction=holdout_fraction
    )


__all__ = [
    "FedEvalRecord",
    "assemble_panel",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "panel_hash",
    "prompts_from_value",
    "records_to_df",
    "split_by_date",
]
