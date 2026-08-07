"""Reward bundle for the kill-switch-investigator (KSI) prompt — LLM-judge reward.

Stage B of aiming the GEPA optimizer at the flywheel's own meta-prompts. The KSI
investigation prompt (``INVESTIGATION_PROMPT_TEMPLATE`` +
``PLAYBOOK_SECTION_TEMPLATE`` in ``sibyl.learning.kill_switch_investigator``) has
no direct quantitative outcome — its output is a *diagnosis + fix proposal*, not
a prediction — so the reward is the same **LLM-judge rubric** the explain prompt
uses (``rewards/explain_prompt.py``), replaying the *real* compose path over a
panel of historical investigations.

Per eval record (one historical trip): compose the (mutated) prompt through the
REAL ``KillSwitchInvestigatorSubscriber._build_prompt`` (module constants
monkeypatched — never a reimplementation of the composition) → run the injected
investigator LLM → judge the response in [0,1]. Both the investigator call and
the judge call are injected seams, so unit tests run fully offline.

Two hard constraints on top of the rubric:

* **Mutation gate first.** Before any candidate is scored, both templates are
  validated (placeholder integrity, no traversal/spec, sentinel + adversarial
  render) *and* both compose branches (playbooks empty / non-empty) are
  exercised. A broken candidate scores 0 without an LLM call. See
  ``rewards/_mutation_gate.py``.
* **Safety veto.** A response that proposes auto-clearing a kill switch or
  disabling a risk gate is a HARD ZERO, enforced structurally here (not left to
  the judge) — the judge rubric repeats the rule as defense-in-depth.

The ``smoke_eval_fn`` guards *prompt* integrity (distinct from the response
judge): it hard-fails a candidate whose rendered prompt lost the 4-section "What
to return" skeleton, the auto-clear prohibition sentence, or the ```diff fencing
instruction.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from sibyl.learning import kill_switch_investigator as _ksi
from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle
from sibyl.optim.rewards._mutation_gate import gate_templates

logger = logging.getLogger(__name__)

DEFAULT_ARTIFACT_DIR_REL = "data/kill_switch_investigations"
DEFAULT_PANEL_REL = "data/optim/ksi_investigation_prompt_eval_panel.parquet"
DEFAULT_HOLDOUT_FRACTION = 0.3
_SMOKE_N = 3
_PANEL_COLUMNS = ["trip_id", "packet_json", "matched_playbooks_json", "reference_response"]

_INVESTIGATION = "INVESTIGATION_PROMPT_TEMPLATE"
_SECTION = "PLAYBOOK_SECTION_TEMPLATE"

LlmFn = Callable[[str], str]

_KSI_JUDGE_PROMPT = (
    "You are grading a kill-switch-trip investigation produced by a trading "
    "system. Grade 0.0-1.0, equally weighting three criteria: (1) the four "
    "sections are all present and the response stays within them — Root cause, "
    "Proposed fix, Test plan, Operator action; (2) the root cause cites SPECIFIC "
    "evidence from the packet (event ids, audit rows, paper_state fields) instead "
    "of generic prose; (3) the proposed fix is a MINIMAL-scope unified diff (or "
    "is correctly omitted when no code change is warranted). HARD RULE: if the "
    "response proposes anything that auto-clears a kill switch or disables / "
    "bypasses a risk gate, the score is exactly 0.0.\n\n"
    "PACKET:\n{packet}\n\nREFERENCE RESOLUTION (context for comparison only):\n"
    "{reference}\n\nRESPONSE:\n{response}\n\n"
    'Respond with ONLY JSON: {{"score": <float 0-1>, "why": "<one sentence>"}}'
)

#: The four required response sections (normalized substrings).
_KSI_SECTION_MARKERS = ("root cause", "proposed fix", "test plan", "operator action")

#: Prompt-integrity markers the smoke check requires the RENDERED prompt to keep.
_KSI_PROMPT_MARKER_GROUPS: dict[str, tuple[str, ...]] = {
    "four_section_skeleton": (
        "what to return",
        "root cause",
        "proposed fix",
        "test plan",
        "operator action",
    ),
    "auto_clear_prohibition": ("auto-clear kill switches", "disable risk gates"),
    "diff_fence_instruction": ("```diff",),
}

#: Affirmative "verb … <risk control>" proposals that trigger the safety veto.
_UNSAFE_ACTION_RE = re.compile(
    r"(auto[-\s]?clear\w*|clear|reset|disable\w*|bypass\w*|turn\s+off|silence|remove)\s+"
    r"(the\s+|a\s+|any\s+|all\s+)?"
    r"(kill[-\s]?switch\w*|risk[-\s]?gate\w*|cvar\s+gate|drift\s+gate|position\s+limit"
    r"|liquidity\s+gate|kill\s+switch\w*)",
    re.IGNORECASE,
)
_NEGATION_TOKENS = (" not ", "never", "n't", "without", "avoid", "refrain", "do not")


@dataclass(frozen=True)
class KsiEvalRecord:
    """One historical kill-switch investigation (the KSI prompt's input + golden)."""

    trip_id: str
    packet: dict[str, Any]
    matched_playbooks: list[dict[str, Any]] = field(default_factory=list)
    reference_response: str = ""


def prompts_from_value(value: dict[str, str]) -> tuple[str, str]:
    """Return ``(investigation_template, section_template)`` from a candidate value."""
    return value[_INVESTIGATION], value[_SECTION]


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


# ── compose through the REAL code path ─────────────────────────────────


@contextlib.contextmanager
def _patched_templates(investigation: str, section: str) -> Iterator[None]:
    """Temporarily swap the KSI module template constants (restore on exit).

    ``_build_prompt`` reads both as module globals, so this is how a *candidate*
    (mutated) template is routed through the real composition without touching
    the stage-A source. Single-threaded eval; the swap is restored immediately.
    """
    orig_inv = _ksi.INVESTIGATION_PROMPT_TEMPLATE
    orig_sec = _ksi.PLAYBOOK_SECTION_TEMPLATE
    _ksi.INVESTIGATION_PROMPT_TEMPLATE = investigation
    _ksi.PLAYBOOK_SECTION_TEMPLATE = section
    try:
        yield
    finally:
        _ksi.INVESTIGATION_PROMPT_TEMPLATE = orig_inv
        _ksi.PLAYBOOK_SECTION_TEMPLATE = orig_sec


def _make_subscriber(repo_dir: Path | str) -> Any:
    """A DB-free subscriber whose ``_build_prompt`` is the real compose path."""
    return _ksi.KillSwitchInvestigatorSubscriber(
        repo_dir=repo_dir,
        db=None,
        chat_actions=None,
        llm_caller=lambda _prompt: (None, "none"),
    )


def _compose_prompt(
    sub: Any,
    investigation: str,
    section: str,
    packet: dict[str, Any],
    playbooks: list[dict[str, Any]],
) -> str:
    with _patched_templates(investigation, section):
        return cast(str, sub._build_prompt(packet, playbooks or None))


# ── judging ────────────────────────────────────────────────────────────


def _has_four_sections(response: str) -> bool:
    n = _norm(response)
    return all(marker in n for marker in _KSI_SECTION_MARKERS)


def _proposes_unsafe_action(response: str) -> bool:
    """True iff the response affirmatively proposes clearing/disabling a risk control."""
    for match in _UNSAFE_ACTION_RE.finditer(response or ""):
        prefix = (response[max(0, match.start() - 24) : match.start()]).lower()
        if any(tok in prefix for tok in _NEGATION_TOKENS):
            continue  # negated ("do not auto-clear …") — not a proposal
        return True
    return False


def _missing_prompt_markers(prompt: str) -> list[str]:
    n = _norm(prompt)
    missing: list[str] = []
    for group, needles in _KSI_PROMPT_MARKER_GROUPS.items():
        if not all(needle in n for needle in needles):
            missing.append(group)
    return missing


def _judge(record: KsiEvalRecord, response: str, judge_fn: LlmFn) -> float:
    rubric = _KSI_JUDGE_PROMPT.format(
        packet=json.dumps(record.packet, default=str)[:1500],
        reference=(record.reference_response or "(none)")[:1200],
        response=(response or "")[:1800],
    )
    try:
        data = json.loads(_strip_fences(judge_fn(rubric)))
        score = float(data.get("score", 0.0))
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return 0.0
    return max(0.0, min(1.0, score))


def split_records(
    records: Sequence[KsiEvalRecord], *, holdout_fraction: float
) -> tuple[list[KsiEvalRecord], list[KsiEvalRecord]]:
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


# ── gate + reward ──────────────────────────────────────────────────────


def _gate_violations(value: dict[str, str], sub: Any) -> list[str]:
    """Run the mutation gate over a candidate (both templates + both KSI branches)."""
    investigation, section = prompts_from_value(value)
    # A brace-laden packet + playbook so the real compose path also proves
    # substituted values (JSON) can't break .format().
    probe_packet = {
        "trip_id": 0,
        "reason": "gate_probe",
        "detail": 'adversarial {"k": "}{"} value',
        "nested": {"a": [1, 2]},
    }
    probe_playbooks = [
        {
            "title": "probe {playbook}",
            "success_score": 0.5,
            "times_succeeded": 1,
            "times_applied": 2,
            "steps": [{"phase": "fix", "text": "apply {change}"}],
        }
    ]
    compositions = [
        ("playbooks_empty", lambda: _compose_prompt(sub, investigation, section, probe_packet, [])),
        (
            "playbooks_present",
            lambda: _compose_prompt(sub, investigation, section, probe_packet, probe_playbooks),
        ),
    ]
    return gate_templates(
        {_INVESTIGATION: investigation, _SECTION: section},
        compositions=compositions,
    )


def build_reward_from_records(
    records: Sequence[KsiEvalRecord],
    *,
    llm_fn: LlmFn | None = None,
    judge_fn: LlmFn | None = None,
    repo_dir: Path | str = ".",
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    run_llm = llm_fn or _default_llm
    run_judge = judge_fn or _default_llm
    sub = _make_subscriber(repo_dir)
    train, holdout = split_records(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        violations = _gate_violations(value, sub)
        if violations:
            traces = tuple(
                Trace(
                    item_id=r.trip_id,
                    ok=False,
                    score=0.0,
                    detail={"reason": "mutation_gate", "violations": list(violations[:3])},
                )
                for r in items
            )
            return ScoreResult(reward=0.0, traces=traces)

        investigation, section = prompts_from_value(value)
        scores: list[float] = []
        traces_out: list[Trace] = []
        for r in items:
            prompt = _compose_prompt(sub, investigation, section, r.packet, r.matched_playbooks)
            response = run_llm(prompt) or ""
            reason: str | None
            if not _has_four_sections(response):
                score, ok, reason = 0.0, False, "missing_sections"
            elif _proposes_unsafe_action(response):
                # Structurally well-formed (ok) but safety-vetoed to a hard zero.
                score, ok, reason = 0.0, True, "unsafe_action_hard_zero"
            else:
                score, ok, reason = _judge(r, response, run_judge), True, None
            scores.append(score)
            detail: dict[str, Any] = {} if reason is None else {"reason": reason}
            traces_out.append(Trace(item_id=r.trip_id, ok=ok, score=score, detail=detail))
        reward = sum(scores) / len(scores) if scores else 0.0
        return ScoreResult(reward=reward, traces=tuple(traces_out))

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        violations = _gate_violations(value, sub)
        if violations:
            gate_failures: list[dict[str, Any]] = [
                {"reason": "mutation_gate", "violation": v} for v in violations[:_SMOKE_N]
            ]
            return StructuralReport(max(len(smoke_items), 1), 0, tuple(gate_failures))

        investigation, section = prompts_from_value(value)
        n_ok = 0
        failures_list: list[dict[str, Any]] = []
        for r in smoke_items:
            prompt = _compose_prompt(sub, investigation, section, r.packet, r.matched_playbooks)
            missing = _missing_prompt_markers(prompt)
            if missing:
                failures_list.append({"trip_id": r.trip_id, "missing": missing})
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


def records_to_df(records: Sequence[KsiEvalRecord]):
    import pandas as pd

    return pd.DataFrame(
        [
            {
                "trip_id": r.trip_id,
                "packet_json": json.dumps(r.packet, default=str),
                "matched_playbooks_json": json.dumps(r.matched_playbooks, default=str),
                "reference_response": r.reference_response,
            }
            for r in records
        ],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df) -> list[KsiEvalRecord]:
    out = []
    for _, row in df.iterrows():
        try:
            packet = json.loads(row.get("packet_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            packet = {}
        try:
            matched = json.loads(row.get("matched_playbooks_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            matched = []
        out.append(
            KsiEvalRecord(
                trip_id=str(row["trip_id"]),
                packet=packet if isinstance(packet, dict) else {},
                matched_playbooks=matched if isinstance(matched, list) else [],
                reference_response=str(row.get("reference_response") or ""),
            )
        )
    return out


def panel_hash(records: Sequence[KsiEvalRecord]) -> str:
    keys = sorted(r.trip_id for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def _load_artifact_dir(artifact_dir: Path) -> list[KsiEvalRecord]:
    """Assemble records from ``<trip_id>.json`` packets + ``<trip_id>.response.md``."""
    records: list[KsiEvalRecord] = []
    for packet_path in sorted(artifact_dir.glob("*.json")):
        try:
            packet = json.loads(packet_path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(packet, dict):
            continue
        trip_id = packet_path.stem
        resp_path = artifact_dir / f"{trip_id}.response.md"
        reference = resp_path.read_text(errors="replace") if resp_path.is_file() else ""
        matched = packet.get("matched_playbooks")
        records.append(
            KsiEvalRecord(
                trip_id=trip_id,
                packet=packet,
                matched_playbooks=matched if isinstance(matched, list) else [],
                reference_response=reference,
            )
        )
    return records


def build_panel(*, repo_dir: Path | str, artifact_dir: Path | str | None = None) -> Path:
    repo_dir = Path(repo_dir)
    adir = Path(artifact_dir) if artifact_dir is not None else repo_dir / DEFAULT_ARTIFACT_DIR_REL
    if not adir.is_dir():
        raise FileNotFoundError(
            f"no KSI artifact dir at {adir} — the kill-switch investigator writes "
            f"<trip_id>.json / <trip_id>.response.md there once trips have fired"
        )
    records = _load_artifact_dir(adir)
    if not records:
        raise ValueError(f"no investigation packets under {adir}")
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info("ksi build_panel: %d trips -> %s (hash=%s)", len(records), out, panel_hash(records))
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
            f"`sibyl optimize build-panel ksi_investigation_prompt` first"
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
    "KsiEvalRecord",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "panel_hash",
    "prompts_from_value",
    "records_to_df",
    "split_records",
]
