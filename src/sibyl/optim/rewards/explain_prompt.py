"""Reward bundle for the explain/synthesizer root-cause prompt — LLM-judge reward.

Unlike the analyst (cross-sectional Rank IC) and Fed (directional Spearman)
artifacts, the explain prompt produces a *diagnosis*, not a prediction — it has no
direct quantitative outcome signal. Its only quantitative path is the long flywheel
``proposed_features → HYPOTHESIS → hypothesis_materializer → tournament IC``, far
too slow for an inner loop. So the inner-loop reward here is an **LLM-judge
rubric** — the same "human-review-as-reward" mode Hermes falls back to, here
automated and run on the *same* harness as the quantitative artifacts. (An optional
downstream tournament check of the winner's ``proposed_features`` is a future add.)

The reward replays ``explain_consumer.PROMPT_TEMPLATE`` standalone over a panel of
historical settlement-event payloads: run the (mutated) template → root-cause JSON
→ judge its quality in [0,1] → average. Both the explain LLM call and the judge LLM
call are injected seams (fully fake-tested offline).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle

logger = logging.getLogger(__name__)

DEFAULT_SOURCE_REL = "data/optim/explain_events_source.jsonl"
DEFAULT_PANEL_REL = "data/optim/explain_prompt_eval_panel.parquet"
DEFAULT_HOLDOUT_FRACTION = 0.3
_SMOKE_N = 3
_PANEL_COLUMNS = ["event_id", "payload_json", "prior"]

LlmFn = Callable[[str], str]

_JUDGE_PROMPT = (
    "You are grading a root-cause analysis produced by a trading system's "
    "settlement-loss diagnoser. Grade it 0.0-1.0 on four criteria, equally "
    "weighted: (1) grounded strictly in the EVENT payload (no unverifiable "
    "speculation), (2) specific and actionable, (3) schema-complete (has a clear "
    "root_cause and a calibrated confidence), (4) proposes a plausible, concrete "
    "feature only when warranted.\n\n"
    "EVENT:\n{payload}\n\nANALYSIS:\n{analysis}\n\n"
    'Respond with ONLY JSON: {{"score": <float 0-1>, "why": "<one sentence>"}}'
)


@dataclass(frozen=True)
class ExplainEvalRecord:
    """One settlement-event payload to diagnose (the explain prompt's input)."""

    event_id: str
    payload: dict[str, Any]
    prior: str = ""


def prompts_from_value(value: dict[str, str]) -> str:
    return value["PROMPT_TEMPLATE"]


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _run_explain(template: str, record: ExplainEvalRecord, llm_fn: LlmFn) -> dict[str, Any] | None:
    """Replay the (mutated) explain template over one event; return parsed JSON or None."""
    try:
        prompt = template.format(
            ticket_id=record.event_id,
            payload=json.dumps(record.payload, default=str)[:2000],
            prior=record.prior or "(no similar prior lessons)",
        )
    except (KeyError, IndexError, ValueError):
        return None  # mutated template broke the .format placeholders/escaping
    raw = llm_fn(prompt)
    try:
        data = json.loads(_strip_fences(raw))
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_valid_analysis(data: dict[str, Any] | None) -> bool:
    if not isinstance(data, dict):
        return False
    root = data.get("root_cause")
    conf = data.get("confidence")
    return (
        isinstance(root, str)
        and bool(root.strip())
        and isinstance(conf, (int, float))
        and 0.0 <= float(conf) <= 1.0
    )


def _judge(record: ExplainEvalRecord, analysis: dict[str, Any], judge_fn: LlmFn) -> float:
    rubric = _JUDGE_PROMPT.format(
        payload=json.dumps(record.payload, default=str)[:1500],
        analysis=json.dumps(analysis, default=str)[:1500],
    )
    try:
        data = json.loads(_strip_fences(judge_fn(rubric)))
        score = float(data.get("score", 0.0))
    except (json.JSONDecodeError, ValueError, TypeError):
        return 0.0
    return max(0.0, min(1.0, score))


def split_records(
    records: Sequence[ExplainEvalRecord], *, holdout_fraction: float
) -> tuple[list[ExplainEvalRecord], list[ExplainEvalRecord]]:
    """Index split (records assumed chronologically ordered); latest held out."""
    ordered = list(records)
    if len(ordered) < 2:
        return ordered, []
    n_hold = max(1, round(holdout_fraction * len(ordered)))
    return ordered[:-n_hold], ordered[-n_hold:]


def _default_llm(prompt: str) -> str:
    from sibyl.learning.claude_print_invoker import call_llm

    text, _ = call_llm(prompt)
    return text or ""


def build_reward_from_records(
    records: Sequence[ExplainEvalRecord],
    *,
    llm_fn: LlmFn | None = None,
    judge_fn: LlmFn | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    run_llm = llm_fn or _default_llm
    run_judge = judge_fn or _default_llm
    train, holdout = split_records(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        template = prompts_from_value(value)
        scores: list[float] = []
        traces: list[Trace] = []
        for r in items:
            analysis = _run_explain(template, r, run_llm)
            valid = _is_valid_analysis(analysis)
            score = _judge(r, analysis, run_judge) if valid and analysis is not None else 0.0
            scores.append(score)
            traces.append(
                Trace(
                    item_id=r.event_id,
                    ok=valid,
                    score=score,
                    detail={} if valid else {"reason": "invalid_or_unparseable_analysis"},
                )
            )
        reward = sum(scores) / len(scores) if scores else 0.0
        return ScoreResult(reward=reward, traces=tuple(traces))

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        template = prompts_from_value(value)
        n_ok = 0
        failures: list[dict[str, Any]] = []
        for r in smoke_items:
            if _is_valid_analysis(_run_explain(template, r, run_llm)):
                n_ok += 1
            else:
                failures.append({"event_id": r.event_id})
        return StructuralReport(len(smoke_items), n_ok, tuple(failures))

    return RewardBundle(
        score_fn=score_fn,
        eval_items=train,
        holdout_items=holdout,
        smoke_eval_fn=smoke_eval_fn,
    )


# ── I/O ────────────────────────────────────────────────────────────────


def records_to_df(records: Sequence[ExplainEvalRecord]):
    import pandas as pd

    return pd.DataFrame(
        [
            {
                "event_id": r.event_id,
                "payload_json": json.dumps(r.payload, default=str),
                "prior": r.prior,
            }
            for r in records
        ],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df) -> list[ExplainEvalRecord]:
    out = []
    for _, row in df.iterrows():
        payload = row.get("payload_json") or "{}"
        out.append(
            ExplainEvalRecord(
                event_id=str(row["event_id"]),
                payload=json.loads(payload) if isinstance(payload, str) else {},
                prior=str(row.get("prior") or ""),
            )
        )
    return out


def panel_hash(records: Sequence[ExplainEvalRecord]) -> str:
    keys = sorted(r.event_id for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def _load_source(source_path: Path) -> list[ExplainEvalRecord]:
    records = []
    for line in source_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        records.append(
            ExplainEvalRecord(
                event_id=str(obj.get("event_id", "")),
                payload=obj.get("payload", {}),
                prior=str(obj.get("prior", "")),
            )
        )
    return records


def build_panel(*, repo_dir: Path | str, source_path: Path | str | None = None) -> Path:
    repo_dir = Path(repo_dir)
    src = Path(source_path) if source_path is not None else repo_dir / DEFAULT_SOURCE_REL
    if not src.is_file():
        raise FileNotFoundError(
            f"no explain-events source at {src} — export historical settlement-event "
            f"payloads to a jsonl of {{event_id, payload, prior}} first"
        )
    records = _load_source(src)
    if not records:
        raise ValueError("explain-events source is empty")
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info(
        "explain build_panel: %d events -> %s (hash=%s)", len(records), out, panel_hash(records)
    )
    return out


def build_reward(
    *,
    repo_dir: Path | str,
    panel_path: Path | str | None = None,
    llm_fn: LlmFn | None = None,
    judge_fn: LlmFn | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    import pandas as pd

    repo_dir = Path(repo_dir)
    path = Path(panel_path) if panel_path is not None else repo_dir / DEFAULT_PANEL_REL
    if not path.is_file():
        raise FileNotFoundError(
            f"eval panel not found at {path} — run "
            f"`sibyl optimize build-panel explain_prompt` first"
        )
    records = df_to_records(pd.read_parquet(path))
    return build_reward_from_records(
        records, llm_fn=llm_fn, judge_fn=judge_fn, holdout_fraction=holdout_fraction
    )


__all__ = [
    "ExplainEvalRecord",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "panel_hash",
    "prompts_from_value",
    "records_to_df",
    "split_records",
]
