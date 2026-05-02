"""LLM-driven candidate feature autopilot.

Daily scheduled job (see ``deploy/systemd/sibyl-feature-autopilot.*``)
that:

1. Pulls recent news / headlines / transcripts from whatever the
   research scout has cached locally.
2. Asks an LLM (Ollama by default — see ``sibyl.llm.factory``) to
   propose a small handful of candidate features specified as DSL
   formulas (see :mod:`sibyl.autopilot.formula_parser`).
3. Validates each candidate (variance, KS stability, look-ahead) via
   :class:`sibyl.learning.feature_validator.FeatureValidator`.
4. Registers passers in the FeatureStore tagged
   ``["candidate", "llm", domain]`` so the next walk-forward retrain
   can score them by SHAP delta.

The whole pipeline is best-effort: a malformed LLM response, unreachable
LLM server, or missing historical parquet *cannot* crash the scheduler.
We log and skip.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from sibyl.autopilot.formula_parser import FormulaError, parse_and_evaluate
from sibyl.learning.feature_store import FeatureStore
from sibyl.learning.feature_validator import FeatureValidator, ValidationReport

logger = logging.getLogger(__name__)

# Match the constraint stated in the spec: lower-case identifier
# starting with a letter, 3-64 chars total.
_FEATURE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


# ---------------------------------------------------------------------------
# Config + dataclasses
# ---------------------------------------------------------------------------


@dataclass
class FeatureAutopilotConfig:
    """Runtime configuration for one autopilot pass."""

    max_candidates: int = 3
    target_col: str = "target"
    historical_data_path: str | None = None  # If unset, infer from domain.
    news_dir: str | None = None  # If unset, try data/research/ then data/{domain}/news/.
    # Path to the research scout's pending-review digest (Wedge 3B).
    # When present, the autopilot prompt is enriched with the latest
    # scout findings so Ollama proposes formulas grounded in published
    # research instead of just headlines.
    scout_digest_path: str | None = "research/scout-pending.md"
    scout_digest_max_chars: int = 6_000
    log_path: str = "data/feature_autopilot/log.jsonl"
    feature_tags: list[str] = field(default_factory=lambda: ["candidate", "llm"])
    # SIBYL_OLLAMA_MODEL env override lets ops swap the autopilot model
    # without a code change. Default kept at llama3.1:8b for back-compat;
    # qwen2.5:7b is the Phase 1 stabilization default if the env var is
    # set to it (already pulled to gmk for the synthesizer fallback).
    llm_model: str = field(
        default_factory=lambda: os.environ.get("SIBYL_OLLAMA_MODEL", "llama3.1:8b")
    )
    llm_max_tokens: int = 1024
    llm_temperature: float = 0.2


@dataclass
class CandidateFeature:
    """A single LLM-proposed feature, post-JSON-parse."""

    name: str
    formula: str
    rationale: str = ""
    expected_sign: int = 0
    horizon_days: int = 1


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_once(
    domain: str,
    config: FeatureAutopilotConfig | None = None,
    llm_client: Any | None = None,
    feature_store: FeatureStore | None = None,
) -> list[ValidationReport]:
    """Run a single autopilot pass for *domain*.

    Returns the list of :class:`ValidationReport` objects (one per
    candidate processed). The list is empty when the LLM call fails,
    when JSON parsing fails, or when no historical data is available.
    """
    cfg = config or FeatureAutopilotConfig()
    store = feature_store or FeatureStore()

    # 1. Load LLM client lazily so the function is testable without env.
    if llm_client is None:
        try:
            from sibyl.llm.factory import get_llm_client

            llm_client = get_llm_client()
        except Exception as exc:  # noqa: BLE001 — we deliberately swallow.
            logger.warning("Could not initialise LLM client: %s", exc)
            return []

    # 2. Load historical feature data.
    df = _load_historical_data(domain, cfg)
    if df is None or df.empty:
        logger.warning("No historical data for domain %r — skipping autopilot", domain)
        return []

    # 3. Build prompt + call LLM.
    news_blob = _load_recent_news(domain, cfg)
    scout_digest = _load_scout_digest(cfg)
    prompt = _build_prompt(domain, df, news_blob, scout_digest, cfg)
    try:
        raw = _call_llm(llm_client, prompt, cfg)
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM call failed: %s — skipping autopilot run", exc)
        return []

    # 4. Parse JSON candidates.
    try:
        candidates = _parse_candidates(raw, cfg.max_candidates)
    except ValueError as exc:
        logger.warning("LLM returned malformed JSON: %s — skipping run", exc)
        _append_log(cfg.log_path, {"event": "skip_malformed_json", "domain": domain})
        return []

    # 5. Per-candidate validate + register.
    validator = FeatureValidator()
    reports: list[ValidationReport] = []
    existing_names = {m.name for m in store.list_features()}

    for cand in candidates:
        report = _process_candidate(
            cand=cand,
            domain=domain,
            df=df,
            cfg=cfg,
            store=store,
            validator=validator,
            existing_names=existing_names,
        )
        reports.append(report)

    return reports


# ---------------------------------------------------------------------------
# Per-candidate handling
# ---------------------------------------------------------------------------


def _process_candidate(
    *,
    cand: CandidateFeature,
    domain: str,
    df: pd.DataFrame,
    cfg: FeatureAutopilotConfig,
    store: FeatureStore,
    validator: FeatureValidator,
    existing_names: set[str],
) -> ValidationReport:
    """Validate a single candidate and (on pass) register it in the store."""
    # 1. Name validation.
    if not _FEATURE_NAME_RE.match(cand.name):
        report = ValidationReport(
            passed=False,
            reasons=[f"name {cand.name!r} fails feature_name regex"],
            checks={"name": False},
        )
        _append_log(
            cfg.log_path,
            {
                "event": "reject",
                "domain": domain,
                "name": cand.name,
                "reason": report.reasons[0],
            },
        )
        return report

    if cand.name in existing_names:
        report = ValidationReport(
            passed=False,
            reasons=[f"name {cand.name!r} already exists in FeatureStore"],
            checks={"name_unique": False},
        )
        _append_log(
            cfg.log_path,
            {
                "event": "reject",
                "domain": domain,
                "name": cand.name,
                "reason": report.reasons[0],
            },
        )
        return report

    # 2. Compute via the safe DSL.
    try:
        series = parse_and_evaluate(cand.formula, df)
    except FormulaError as exc:
        report = ValidationReport(
            passed=False,
            reasons=[f"formula error: {exc}"],
            checks={"formula": False},
        )
        _append_log(
            cfg.log_path,
            {
                "event": "reject",
                "domain": domain,
                "name": cand.name,
                "reason": report.reasons[0],
            },
        )
        return report

    enriched = df.copy()
    enriched[cand.name] = series.reindex(enriched.index)

    # 3. Run validator.
    target_col = cfg.target_col
    if target_col not in enriched.columns:
        report = ValidationReport(
            passed=False,
            reasons=[f"target column {target_col!r} not in historical data"],
            checks={"target_present": False},
        )
        _append_log(
            cfg.log_path,
            {
                "event": "reject",
                "domain": domain,
                "name": cand.name,
                "reason": report.reasons[0],
            },
        )
        return report

    report = validator.validate_all(enriched, target_col, cand.name)
    if not report.passed:
        _append_log(
            cfg.log_path,
            {
                "event": "reject",
                "domain": domain,
                "name": cand.name,
                "reasons": report.reasons,
                "checks": report.checks,
            },
        )
        return report

    # 4. Register. The DSL formula is persisted on FeatureMetadata so
    # downstream trainers can re-evaluate it against current data via
    # sibyl.learning.feature_injection (avoids the cached-parquet
    # row-alignment problem on every retrain).
    feature_df = pd.DataFrame({cand.name: enriched[cand.name].astype(float)})
    tags = list(dict.fromkeys([*cfg.feature_tags, domain]))
    store.register(
        name=cand.name,
        df=feature_df,
        domain=domain,
        description=f"LLM autopilot candidate: {cand.rationale}".strip(),
        extractor_class="sibyl.autopilot.feature_autopilot",
        tags=tags,
        formula=cand.formula,
    )
    existing_names.add(cand.name)
    _append_log(
        cfg.log_path,
        {
            "event": "accept",
            "domain": domain,
            "name": cand.name,
            "formula": cand.formula,
            "rationale": cand.rationale,
            "expected_sign": cand.expected_sign,
            "horizon_days": cand.horizon_days,
            "tags": tags,
        },
    )
    return report


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_historical_data(
    domain: str,
    cfg: FeatureAutopilotConfig,
) -> pd.DataFrame | None:
    """Best-effort load of the most recent parquet under the domain's data dir."""
    if cfg.historical_data_path:
        path = Path(cfg.historical_data_path)
        if path.is_file():
            try:
                return pd.read_parquet(path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not read %s: %s", path, exc)
                return None
        return None

    # Fall back to data/<domain>/*.parquet — pick the most recent.
    domain_dir = Path("data") / domain
    if not domain_dir.is_dir():
        return None
    parquets = sorted(domain_dir.glob("*.parquet"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not parquets:
        return None
    try:
        return pd.read_parquet(parquets[0])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read %s: %s", parquets[0], exc)
        return None


def _load_recent_news(domain: str, cfg: FeatureAutopilotConfig) -> str:
    """Concatenate up to ~50 KB of recent news headlines for prompt context."""
    candidates: list[Path] = []
    if cfg.news_dir:
        candidates.append(Path(cfg.news_dir))
    candidates.extend(
        [
            Path("data") / "research",
            Path("data") / domain / "news",
        ],
    )

    chunks: list[str] = []
    budget = 50_000
    for base in candidates:
        if not base.is_dir():
            continue
        for f in sorted(base.rglob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if not f.is_file():
                continue
            if f.suffix.lower() not in {".jsonl", ".json", ".txt", ".md"}:
                continue
            try:
                text = f.read_text(errors="ignore")[:5_000]
            except OSError:
                continue
            chunks.append(text)
            if sum(len(c) for c in chunks) >= budget:
                break
        if chunks:
            break

    if not chunks:
        # Canned fallback so the flow stays testable when no news exists.
        return "[no recent news cache available — reason about general macro conditions]"
    return "\n\n---\n\n".join(chunks)[:budget]


def _load_scout_digest(cfg: FeatureAutopilotConfig) -> str:
    """Read the scout's pending-review digest (Wedge 3B).

    Returns an empty string when the digest is absent or unreadable —
    autopilot must never crash when this best-effort enrichment fails.
    The digest is capped at ``cfg.scout_digest_max_chars`` so it never
    blows out the prompt budget.
    """
    if not cfg.scout_digest_path:
        return ""
    path = Path(cfg.scout_digest_path)
    try:
        if not path.exists():
            return ""
        text = path.read_text(errors="ignore")
    except OSError:
        return ""
    return text[: cfg.scout_digest_max_chars]


def _build_prompt(
    domain: str,
    df: pd.DataFrame,
    news: str,
    scout_digest: str,
    cfg: FeatureAutopilotConfig,
) -> str:
    """Render the LLM prompt with column hints + DSL spec + JSON schema."""
    cols = [c for c in df.columns if c != cfg.target_col][:60]
    col_block = ", ".join(cols) if cols else "<no columns>"

    # Wedge 3B: surface scout findings if a digest exists. The autopilot
    # used to propose features grounded only in headlines; with this
    # block, Ollama also sees the latest research papers / repos /
    # discussions the scout pulled, which lifts the signal ceiling for
    # idea genesis without changing the validation pipeline.
    scout_block = ""
    if scout_digest.strip():
        scout_block = f"""
## Recent research scout digest
The research scout flagged these papers / repos / posts in the last
sweep. Use them to inform feature ideas — prefer formulas that
operationalize a mechanism the scout-discovered work points to.

{scout_digest}
"""

    return f"""You are a quantitative researcher proposing candidate features for a
{domain} trading model.

## Data columns available
{col_block}

## Recent news context
{news[:8_000]}
{scout_block}
## Allowed DSL
You may only use these operators: + - * / < <= > >= == and or not (and unary -).
You may only call these functions:
  ratio(a, b)
  sign(a)
  log(a)
  abs(a)
  clip(a, lo, hi)
  rolling_mean(col, window)
  rolling_std(col, window)
  pct_change(col, n)
  z_score(col, window)
Identifiers must be DataFrame columns (listed above) and numeric literals.

## Task
Propose at most {cfg.max_candidates} candidate features as a JSON object with
schema:

{{
  "features": [
    {{
      "name": "snake_case_feature_name",
      "formula": "<DSL expression>",
      "rationale": "<why this should predict the target>",
      "expected_sign": -1,
      "horizon_days": 1
    }}
  ]
}}

Return ONLY the JSON object, no prose. Names must match
^[a-z][a-z0-9_]{{2,63}}$. Each formula must compile against the columns above.
"""


def _call_llm(client: Any, prompt: str, cfg: FeatureAutopilotConfig) -> str:
    """Invoke the LLM client and extract the assistant text."""
    resp = client.messages.create(
        model=cfg.llm_model,
        max_tokens=cfg.llm_max_tokens,
        temperature=cfg.llm_temperature,
        messages=[{"role": "user", "content": prompt}],
    )
    # Both anthropic SDK and our OllamaClient expose ``content[0].text``.
    content = getattr(resp, "content", None)
    if content and isinstance(content, list):
        first = content[0]
        text = getattr(first, "text", None)
        if isinstance(text, str):
            return text
    raise ValueError("LLM response had no text content")


def _parse_candidates(raw: str, max_candidates: int) -> list[CandidateFeature]:
    """Strict JSON parse. Raises ``ValueError`` on any structural problem."""
    snippet = _extract_json_object(raw)
    obj = json.loads(snippet)
    if not isinstance(obj, dict):
        raise ValueError("Top-level JSON must be an object")
    feats = obj.get("features")
    if not isinstance(feats, list):
        raise ValueError("Missing 'features' list")

    out: list[CandidateFeature] = []
    for entry in feats[:max_candidates]:
        if not isinstance(entry, dict):
            raise ValueError("feature entry must be an object")
        name = entry.get("name")
        formula = entry.get("formula")
        if not isinstance(name, str) or not isinstance(formula, str):
            raise ValueError("feature entry missing 'name'/'formula' string")
        rationale = entry.get("rationale", "")
        sign = entry.get("expected_sign", 0)
        horizon = entry.get("horizon_days", 1)
        out.append(
            CandidateFeature(
                name=name,
                formula=formula,
                rationale=str(rationale),
                expected_sign=int(sign) if isinstance(sign, (int, float)) else 0,
                horizon_days=int(horizon) if isinstance(horizon, (int, float)) else 1,
            ),
        )
    return out


def _extract_json_object(text: str) -> str:
    """Pull the first balanced ``{...}`` block out of *text*.

    Tolerant of LLM responses that wrap JSON in markdown code fences.
    Raises ``ValueError`` if no object is found.
    """
    text = text.strip()
    # Strip a leading ```json fence if present.
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1 :]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found in LLM output")
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError("Unbalanced braces in LLM output")


def _append_log(log_path: str | os.PathLike[str], record: dict[str, Any]) -> None:
    """Append a JSONL record atomically (best-effort, never raises)."""
    try:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {**record, "ts": datetime.now(UTC).isoformat()}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        logger.warning("Could not append to autopilot log %s: %s", log_path, exc)


# ---------------------------------------------------------------------------
# Module entry point (so systemd ExecStart can `python -m`).
# ---------------------------------------------------------------------------


def main() -> int:  # pragma: no cover — thin CLI shim.
    import argparse

    parser = argparse.ArgumentParser(description="Run the LLM feature autopilot once.")
    parser.add_argument("--domain", default="all", help="Domain to scan (or 'all').")
    args = parser.parse_args()

    if args.domain == "all":
        domains = ["crypto", "equities", "nfl", "nhl", "mlb", "weather", "economics"]
    else:
        domains = [args.domain]

    for d in domains:
        try:
            run_once(d)
        except Exception as exc:  # noqa: BLE001 — never crash the scheduler.
            logger.warning("Autopilot run failed for %s: %s", d, exc)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
