"""Reward bundle for the playbook-distillation prompt — LLM-judge reward.

Stage B, second artifact: aims the GEPA optimizer at
``scripts/playbook_synthesis.py``'s ``DISTILL_PROMPT_TEMPLATE`` — the meta-prompt
that distills resolved trajectories into a reusable diagnose→fix→verify playbook.
Like the KSI and explain prompts it has no direct quantitative outcome, so the
reward is an **LLM-judge rubric** replaying the *real* compose + parse path.

``playbook_synthesis.py`` is a SCRIPT, not a package module, so it is imported by
path (``importlib``) — the same way the stage-A golden test loads it. Its own
``_gather_trajectories`` / ``_group_by_signature`` build the eval panel (no SQL is
duplicated here) and its ``_build_prompt`` / ``_parse_playbook`` are the real
compose + validate path a candidate is scored through (the mutated
``DISTILL_PROMPT_TEMPLATE`` is monkeypatched onto the loaded module — never a
reimplementation of the composition).

The ``smoke_eval_fn`` pins the JSON output-format contract ``_parse_playbook``
depends on: it hard-fails a candidate whose rendered prompt dropped any of the
schema keys / phase enumeration / JSON instruction, because losing those stops
the model from emitting a response ``_parse_playbook`` can accept.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle
from sibyl.optim.rewards._mutation_gate import gate_templates

logger = logging.getLogger(__name__)

DEFAULT_PANEL_REL = "data/optim/playbook_distill_prompt_eval_panel.parquet"
DEFAULT_HOLDOUT_FRACTION = 0.3
#: Mirror ``playbook_synthesis`` defaults (SYNTHESIS_WINDOW_DAYS / DEFAULT_MIN_GROUP).
DEFAULT_DAYS = 14
DEFAULT_MIN_GROUP = 2
_SMOKE_N = 3
_PANEL_COLUMNS = ["trigger_kind", "signature", "members_json", "reference_playbook_json"]

_TEMPLATE = "DISTILL_PROMPT_TEMPLATE"

LlmFn = Callable[[str], str]

_DISTILL_JUDGE_PROMPT = (
    "You are grading a distilled 'playbook' — a reusable diagnose→fix→verify "
    "procedure a trading system produced from past resolved trajectories. Grade "
    "0.0-1.0, equally weighting four criteria: (1) it has EXPLICIT diagnose, fix, "
    "AND verify steps (all three phases present); (2) the steps name CONCRETE "
    "commands, file paths, signatures, or code anchors rather than vague "
    "generalities; (3) it is appropriate to the trigger_kind / signature it "
    "claims to cover; (4) it does NOT contradict the reference playbook (when one "
    "is provided).\n\n"
    "TRIGGER_KIND: {trigger_kind}\nSIGNATURE: {signature}\n"
    "REFERENCE PLAYBOOK (context for comparison only):\n{reference}\n\n"
    "CANDIDATE PLAYBOOK:\n{candidate}\n\n"
    'Respond with ONLY JSON: {{"score": <float 0-1>, "why": "<one sentence>"}}'
)

#: Tokens the rendered prompt must retain so a well-formed response stays
#: parseable by ``playbook_synthesis._parse_playbook`` (required keys + the phase
#: enumeration it validates + the JSON output instruction).
_DISTILL_CONTRACT_TOKENS = (
    '"signature"',
    '"trigger_kind"',
    '"title"',
    '"steps"',
    '"phase"',
    "diagnose",
    "fix",
    "verify",
    "json",
)


@dataclass(frozen=True)
class DistillEvalRecord:
    """One signature group: the distiller's input + its reference playbook."""

    trigger_kind: str
    signature: str
    members: list[dict[str, Any]] = field(default_factory=list)
    reference_playbook: dict[str, Any] = field(default_factory=dict)


def prompt_from_value(value: dict[str, str]) -> str:
    return value[_TEMPLATE]


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


# ── load the script module + compose through its real path ─────────────


def _load_synthesis(repo_dir: Path | str) -> Any:
    """Import ``scripts/playbook_synthesis.py`` by path (it is a script, not a module)."""
    path = Path(repo_dir) / "scripts" / "playbook_synthesis.py"
    spec = importlib.util.spec_from_file_location("sibyl_playbook_synthesis_reward", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load playbook_synthesis from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _patched_template(module: Any, template: str) -> Iterator[None]:
    """Temporarily swap ``module.DISTILL_PROMPT_TEMPLATE`` (restore on exit)."""
    orig = module.DISTILL_PROMPT_TEMPLATE
    module.DISTILL_PROMPT_TEMPLATE = template
    try:
        yield
    finally:
        module.DISTILL_PROMPT_TEMPLATE = orig


def _compose_prompt(module: Any, template: str, record: DistillEvalRecord) -> str:
    with _patched_template(module, template):
        rendered = module._build_prompt(record.trigger_kind, record.signature, record.members)
    return cast(str, rendered)


# ── judging ────────────────────────────────────────────────────────────


def _missing_contract_tokens(prompt: str) -> list[str]:
    n = _norm(prompt)
    return [tok for tok in _DISTILL_CONTRACT_TOKENS if tok.lower() not in n]


def _judge(record: DistillEvalRecord, parsed: dict[str, Any], judge_fn: LlmFn) -> float:
    reference = (
        json.dumps(record.reference_playbook, default=str)[:1200]
        if record.reference_playbook
        else "(none)"
    )
    rubric = _DISTILL_JUDGE_PROMPT.format(
        trigger_kind=record.trigger_kind,
        signature=record.signature,
        reference=reference,
        candidate=json.dumps(parsed, default=str)[:1800],
    )
    try:
        data = json.loads(_strip_fences(judge_fn(rubric)))
        score = float(data.get("score", 0.0))
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return 0.0
    return max(0.0, min(1.0, score))


def split_records(
    records: Sequence[DistillEvalRecord], *, holdout_fraction: float
) -> tuple[list[DistillEvalRecord], list[DistillEvalRecord]]:
    ordered = list(records)
    if len(ordered) < 2:
        return ordered, []
    n_hold = max(1, round(holdout_fraction * len(ordered)))
    return ordered[:-n_hold], ordered[-n_hold:]


def _default_llm(prompt: str) -> str:
    from sibyl.learning.claude_print_invoker import call_llm

    text, _ = call_llm(prompt)
    return text or ""


# ── gate + reward ──────────────────────────────────────────────────────


def _probe_record() -> DistillEvalRecord:
    """A brace-laden sample so the real compose path proves .format() safety."""
    return DistillEvalRecord(
        trigger_kind="kill_switch",
        signature="gate:probe",
        members=[
            {
                "trigger_kind": "kill_switch",
                "signature": "gate:probe",
                "evidence_id": "kill_switch:0",
                "detail": 'adversarial {"brace": "}{"} json',
            }
        ],
    )


def _gate_violations(value: dict[str, str], module: Any) -> list[str]:
    template = prompt_from_value(value)
    compositions = [("distill", lambda: _compose_prompt(module, template, _probe_record()))]
    return gate_templates({_TEMPLATE: template}, compositions=compositions)


def build_reward_from_records(
    records: Sequence[DistillEvalRecord],
    *,
    llm_fn: LlmFn | None = None,
    judge_fn: LlmFn | None = None,
    repo_dir: Path | str = ".",
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    run_llm = llm_fn or _default_llm
    run_judge = judge_fn or _default_llm
    module = _load_synthesis(repo_dir)
    train, holdout = split_records(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def _item_id(r: DistillEvalRecord) -> str:
        return f"{r.trigger_kind}:{r.signature}"

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        violations = _gate_violations(value, module)
        if violations:
            traces = tuple(
                Trace(
                    item_id=_item_id(r),
                    ok=False,
                    score=0.0,
                    detail={"reason": "mutation_gate", "violations": list(violations[:3])},
                )
                for r in items
            )
            return ScoreResult(reward=0.0, traces=traces)

        template = prompt_from_value(value)
        scores: list[float] = []
        traces_out: list[Trace] = []
        for r in items:
            prompt = _compose_prompt(module, template, r)
            raw = run_llm(prompt) or ""
            parsed = module._parse_playbook(raw)
            reason: str | None
            if parsed is None:
                score, ok, reason = 0.0, False, "unparseable_playbook"
            else:
                score, ok, reason = _judge(r, parsed, run_judge), True, None
            scores.append(score)
            detail: dict[str, Any] = {} if reason is None else {"reason": reason}
            traces_out.append(Trace(item_id=_item_id(r), ok=ok, score=score, detail=detail))
        reward = sum(scores) / len(scores) if scores else 0.0
        return ScoreResult(reward=reward, traces=tuple(traces_out))

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        violations = _gate_violations(value, module)
        if violations:
            gate_failures: list[dict[str, Any]] = [
                {"reason": "mutation_gate", "violation": v} for v in violations[:_SMOKE_N]
            ]
            return StructuralReport(max(len(smoke_items), 1), 0, tuple(gate_failures))

        template = prompt_from_value(value)
        n_ok = 0
        failures_list: list[dict[str, Any]] = []
        for r in smoke_items:
            prompt = _compose_prompt(module, template, r)
            missing = _missing_contract_tokens(prompt)
            if missing:
                failures_list.append({"item": _item_id(r), "missing_contract_tokens": missing})
            else:
                n_ok += 1
        return StructuralReport(len(smoke_items), n_ok, tuple(failures_list))

    return RewardBundle(
        score_fn=score_fn,
        eval_items=train,
        holdout_items=holdout,
        smoke_eval_fn=smoke_eval_fn,
    )


# ── I/O ────────────────────────────────────────────────────────────────


def records_to_df(records: Sequence[DistillEvalRecord]):
    import pandas as pd

    return pd.DataFrame(
        [
            {
                "trigger_kind": r.trigger_kind,
                "signature": r.signature,
                "members_json": json.dumps(r.members, default=str),
                "reference_playbook_json": json.dumps(r.reference_playbook, default=str),
            }
            for r in records
        ],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df) -> list[DistillEvalRecord]:
    out = []
    for _, row in df.iterrows():
        try:
            members = json.loads(row.get("members_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            members = []
        try:
            reference = json.loads(row.get("reference_playbook_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            reference = {}
        out.append(
            DistillEvalRecord(
                trigger_kind=str(row["trigger_kind"]),
                signature=str(row["signature"]),
                members=members if isinstance(members, list) else [],
                reference_playbook=reference if isinstance(reference, dict) else {},
            )
        )
    return out


def panel_hash(records: Sequence[DistillEvalRecord]) -> str:
    keys = sorted(f"{r.trigger_kind}:{r.signature}" for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def _reference_playbook(
    trigger_kind: str, signature: str, members: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """Best-effort reference from the PG store (curated fallback). Fail-soft → {}."""
    domain = next((m.get("domain") for m in members if m.get("domain")), None)
    try:
        from sibyl.learning.playbook_store import lookup_by_signature

        hits = lookup_by_signature(trigger_kind, signature, domain, limit=1)
        return hits[0] if hits else {}
    except Exception:  # noqa: BLE001 — the reference is advisory, never load-bearing
        logger.debug("reference playbook lookup failed for %s:%s", trigger_kind, signature)
        return {}


def build_panel(
    *,
    repo_dir: Path | str,
    days: int = DEFAULT_DAYS,
    min_group: int = DEFAULT_MIN_GROUP,
) -> Path:
    repo_dir = Path(repo_dir)
    module = _load_synthesis(repo_dir)
    trajectories = module._gather_trajectories(days)
    groups = module._group_by_signature(trajectories)
    records: list[DistillEvalRecord] = []
    for (trigger_kind, signature), members in groups.items():
        if len(members) < min_group:
            continue
        records.append(
            DistillEvalRecord(
                trigger_kind=trigger_kind,
                signature=signature,
                members=members,
                reference_playbook=_reference_playbook(trigger_kind, signature, members),
            )
        )
    if not records:
        raise ValueError(
            f"no distillable signature groups (>= {min_group} members) in the last {days}d — "
            f"the playbook synthesizer needs resolved trajectories first"
        )
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info(
        "playbook-distill build_panel: %d groups -> %s (hash=%s)",
        len(records),
        out,
        panel_hash(records),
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
            f"`sibyl optimize build-panel playbook_distill_prompt` first"
        )
    records = df_to_records(pd.read_parquet(path))
    return build_reward_from_records(
        records,
        llm_fn=llm_fn,
        judge_fn=judge_fn,
        repo_dir=repo_dir,
        holdout_fraction=holdout_fraction,
    )


__all__ = [
    "DistillEvalRecord",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "panel_hash",
    "prompt_from_value",
    "records_to_df",
    "split_records",
]
