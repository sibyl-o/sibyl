"""Reflective mutator — proposes improved artifact values from failure traces.

This is GEPA's "reflect on why traces failed, then mutate" step. Given the
current optimizable values and the lowest-scoring eval traces, it asks an LLM for
improved replacement text and returns ``n`` candidate value-dicts.

Call path: the mutator uses the SDK-shaped client from
:func:`sibyl.llm.factory.get_llm_client` (not ``claude_print_invoker.call_llm``)
because reflective mutation needs ``temperature > 0`` for population diversity and
a dedicated system prompt — neither of which the ``--print``-only path exposes.
The actual LLM call is an injected seam (``llm_fn``) so unit tests run offline.
"""

from __future__ import annotations

import json
import logging
import os
import random
from collections.abc import Callable, Sequence

from sibyl.optim.candidate import Trace

logger = logging.getLogger(__name__)

# (system_prompt, user_prompt, temperature) -> raw model text.
LlmFn = Callable[[str, str, float], str]

DEFAULT_MUTATOR_MODEL = os.environ.get("SIBYL_OPTIM_MUTATOR_MODEL", "claude-haiku-4-5-20251001")
DEFAULT_TEMPERATURE = 0.8
DEFAULT_MAX_TOKENS = 4096

_SYSTEM_PROMPT = (
    "You are optimizing the text of prompt constants used inside a quantitative "
    "trading system. You receive the CURRENT constants and a digest of how they "
    "scored on a held-out evaluation set — including WHY low-scoring items failed "
    "(unparseable output, an out-of-range field, a missed signal). Propose improved "
    "constant text that would score better.\n\n"
    "Hard rules:\n"
    "1. Output ONLY a single JSON object mapping each constant name to its full "
    "replacement text. No prose, no markdown fences.\n"
    "2. Include EXACTLY the constant names you were given — no more, no fewer.\n"
    "3. Preserve every {placeholder} token verbatim (they are runtime-substituted).\n"
    "4. Preserve any instruction that demands strict/JSON-only output — downstream "
    "parsers depend on it.\n"
    "5. Improve clarity, specificity, and decision-usefulness; do not change the "
    "meaning of the requested output schema."
)


def _default_llm_fn(system: str, user: str, temperature: float) -> str:
    """Default LLM seam — routes through the Sibyl client factory."""
    from sibyl.llm.factory import get_llm_client

    client = get_llm_client()
    resp = client.messages.create(
        model=DEFAULT_MUTATOR_MODEL,
        max_tokens=DEFAULT_MAX_TOKENS,
        temperature=temperature,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    block = resp.content[0]
    return str(getattr(block, "text", "") or "")


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        # Drop the opening fence line and any trailing fence.
        t = t.split("\n", 1)[-1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _build_reflection_digest(failure_traces: Sequence[Trace], *, max_items: int) -> str:
    """Render the lowest-scoring traces as a human-readable failure digest."""
    scored = [t for t in failure_traces]
    # Worst first: failed-schema items, then lowest score.
    scored.sort(key=lambda t: (t.ok, t.score if t.score is not None else 0.0))
    lines: list[str] = []
    for t in scored[:max_items]:
        status = "ok" if t.ok else "INVALID-OUTPUT"
        score = "n/a" if t.score is None else f"{t.score:+.4f}"
        detail = json.dumps(t.detail, default=str)[:300] if t.detail else ""
        lines.append(f"- item={t.item_id} [{status}] score={score} {detail}")
    return "\n".join(lines) or "(no per-item failure detail available)"


class ReflectiveMutator:
    """Proposes ``n`` improved value-dicts per call via reflective LLM mutation."""

    def __init__(
        self,
        *,
        llm_fn: LlmFn | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        max_reflection_items: int = 8,
    ) -> None:
        self._llm_fn = llm_fn or _default_llm_fn
        self._temperature = temperature
        self._max_reflection_items = max_reflection_items

    def _build_user_prompt(
        self,
        current: dict[str, str],
        failure_traces: Sequence[Trace],
        *,
        variant_hint: str,
    ) -> str:
        const_blocks = "\n\n".join(f"### {name}\n{text}" for name, text in current.items())
        digest = _build_reflection_digest(failure_traces, max_items=self._max_reflection_items)
        names = ", ".join(current.keys())
        return (
            f"CURRENT CONSTANTS (names: {names}):\n\n{const_blocks}\n\n"
            f"EVALUATION FAILURE DIGEST (lowest-scoring items first):\n{digest}\n\n"
            f"Propose an improved version. {variant_hint}\n"
            f"Return ONLY the JSON object mapping each of [{names}] to its new text."
        )

    def _parse_variant(self, raw: str, current: dict[str, str]) -> dict[str, str] | None:
        try:
            data = json.loads(_strip_fences(raw))
        except (json.JSONDecodeError, ValueError):
            logger.warning("mutator: could not parse LLM JSON response")
            return None
        if not isinstance(data, dict):
            return None
        out: dict[str, str] = {}
        for name in current:
            val = data.get(name)
            # Keep the current value for any symbol the model omitted or blanked.
            out[name] = val if isinstance(val, str) and val.strip() else current[name]
        # A variant identical to current is not useful as a mutation.
        if out == current:
            return None
        return out

    def propose(
        self,
        current: dict[str, str],
        failure_traces: Sequence[Trace],
        n: int,
        *,
        rng: random.Random | None = None,
    ) -> list[dict[str, str]]:
        """Return up to ``n`` distinct improved value-dicts.

        Each variant is an independent LLM call at ``temperature`` (diversity via
        sampling). A deterministic per-variant hint (seeded by ``rng``) nudges the
        model toward different edits and keeps runs reproducible.
        """
        rng = rng or random.Random(0)
        hints = [
            "Focus on sharpening the most decision-relevant field descriptions.",
            "Tighten ambiguous wording and remove anything that invites hedging.",
            "Add concrete, checkable criteria where the current text is vague.",
            "Reduce length where it does not lose signal; keep it crisp.",
            "Emphasize skepticism toward management spin and rosy framing.",
        ]
        variants: list[dict[str, str]] = []
        seen: set[str] = set()
        for i in range(n):
            hint = hints[(i + rng.randrange(len(hints))) % len(hints)]
            user = self._build_user_prompt(current, failure_traces, variant_hint=hint)
            try:
                raw = self._llm_fn(_SYSTEM_PROMPT, user, self._temperature)
            except Exception:  # noqa: BLE001 — one bad call must not abort the loop
                logger.warning("mutator: llm_fn raised on variant %d", i, exc_info=True)
                continue
            parsed = self._parse_variant(raw, current)
            if parsed is None:
                continue
            key = "\x00".join(f"{k}={parsed[k]}" for k in sorted(parsed))
            if key in seen:
                continue
            seen.add(key)
            variants.append(parsed)
        return variants


__all__ = ["LlmFn", "ReflectiveMutator"]
