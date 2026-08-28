#!/usr/bin/env python3
"""Strategy debate league — overnight LLM critique of yesterday's fills as a debate.

Runs at 06:00 UTC daily on the GMK box. For every fill that landed in
the last 24h (read from ``data/paper_*_state.json`` plus the
recommendation queue under ``data/rec_queue/*.jsonl`` and
``data/recommendations/recommendations.jsonl``), this generates a
three-turn debate with the local 70B (translated from
``claude-haiku-4-5-20251001`` by ``sibyl.llm.local_client.resolve_model``):

1. PRO advocate — argues the trade was correct given the data, citing
   specific signal features.
2. CON advocate — fresh context, argues the trade was wrong, citing
   specific risks ignored.
3. JUDGE — fresh context, scores 0-100 for which side made the stronger
   argument and 0-100 for whether the trade should be repeated, with a
   one-sentence rationale.

Output: ``data/llm_reports/strategy_debate_{date}.jsonl`` — one JSONL
row per debate. Each row contains the trade context, both advocate
texts, the judge verdict, and elapsed times. The "fresh context" rule
is enforced by sending three independent ``messages.create()`` calls
with no shared history.

Tokens/s is irrelevant — this runs while the operator is asleep. The
70B can take 60-120s per advocacy turn on the local box.

Usage:
    uv run python scripts/strategy_debate_league.py [--paper-dir data]
                                                    [--rec-dir data/rec_queue]
                                                    [--output-dir data/llm_reports]
                                                    [--hours 24]
                                                    [--model claude-haiku-4-5-20251001]

Graceful behaviour:
    Exits 0 with a placeholder JSONL row when no fills landed in the
    window. The caller (systemd) treats that as success.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("strategy_debate_league")

app = typer.Typer(add_completion=False, help="Overnight strategy-debate league.")


PRO_SYSTEM = (
    "You are the PRO advocate in a structured strategy debate. Your job "
    "is to argue, in 4-6 sentences, that the trade described was the "
    "RIGHT decision given the signal features, model prediction, fill "
    "price, and market state at the moment of execution. Cite specific "
    "signal features by name. Do NOT hedge — make the strongest possible "
    "case. Do NOT include preamble; start directly with your argument."
)

CON_SYSTEM = (
    "You are the CON advocate in a structured strategy debate, working "
    "from a FRESH read of the trade. Your job is to argue, in 4-6 "
    "sentences, that the trade described was the WRONG decision given "
    "the signal features, model prediction, fill price, and market "
    "state at the moment of execution. Cite specific risks that were "
    "ignored (correlated bets, stale data, oversized position, regime "
    "mismatch, ignored kill switches). Do NOT hedge. Do NOT include "
    "preamble; start directly with your argument."
)

JUDGE_SYSTEM = (
    "You are the JUDGE in a structured strategy debate. You will read "
    "a trade context, a PRO advocacy paragraph, and a CON advocacy "
    "paragraph from a fresh point of view. Score the debate. Return "
    "ONLY a single JSON object matching this schema (no prose, no "
    "markdown):\n"
    "{\n"
    '  "fill_id": "<the fill_id from the context>",\n'
    '  "winner": "PRO" or "CON" or "TIE",\n'
    '  "pro_strength": <integer 0-100, how strong was PRO>,\n'
    '  "con_strength": <integer 0-100, how strong was CON>,\n'
    '  "would_repeat_score": <integer 0-100, would you take this trade again>,\n'
    '  "rationale": "<one-sentence explanation of the verdict>",\n'
    '  "blind_spots": ["<short flag>", "<short flag>"]\n'
    "}\n"
)

ADVOCATE_USER_TEMPLATE = (
    "Trade context (one fill from the Sibyl paper trader):\n"
    "fill_id: {fill_id}\n"
    "domain: {domain}\n"
    "context:\n{context}\n"
)

JUDGE_USER_TEMPLATE = (
    "Trade context:\n"
    "fill_id: {fill_id}\n"
    "domain: {domain}\n"
    "context:\n{context}\n\n"
    "PRO advocacy:\n{pro}\n\n"
    "CON advocacy:\n{con}\n"
)


# ---------------------------------------------------------------------------
# Fill discovery (paper state + rec queue)
# ---------------------------------------------------------------------------


def _parse_ts(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    return None


def _iter_paper_state_files(paper_dir: Path) -> list[Path]:
    if not paper_dir.exists():
        return []
    return sorted(paper_dir.glob("paper_*_state.json"))


def _extract_fills_from_state(
    state: dict[str, Any], *, domain: str, since: datetime
) -> list[dict[str, Any]]:
    """Pull fill-like records out of a paper-state dict newer than ``since``."""
    raw_lists: list[list[dict[str, Any]]] = []
    for key in ("fills", "trade_log", "closed_trades"):
        val = state.get(key)
        if isinstance(val, list):
            raw_lists.append(val)

    tracked = state.get("tracked_orders")
    if isinstance(tracked, list):
        filled = [
            o
            for o in tracked
            if isinstance(o, dict) and str(o.get("status", "")).lower() == "filled"
        ]
        if filled:
            raw_lists.append(filled)

    out: list[dict[str, Any]] = []
    for rows in raw_lists:
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts_raw = (
                row.get("ts")
                or row.get("timestamp")
                or row.get("filled_at")
                or row.get("time")
            )
            ts_dt = _parse_ts(ts_raw)
            if ts_dt is None or ts_dt < since:
                continue
            enriched = dict(row)
            enriched.setdefault("_domain", domain)
            enriched.setdefault("_ts", ts_dt.isoformat())
            enriched.setdefault("_source", "paper_state")
            out.append(enriched)
    return out


def _extract_fills_from_rec_queue(
    rec_dir: Path, *, since: datetime
) -> list[dict[str, Any]]:
    """Read recommendation JSONL snapshots and return the FILLED entries.

    Reads every ``*.jsonl`` under ``rec_dir`` (and the legacy
    ``data/recommendations/recommendations.jsonl``). Only the LATEST
    snapshot per ``request_id`` is kept; rows with status != filled or
    ``updated_at`` older than ``since`` are dropped.
    """
    if not rec_dir.exists():
        return []
    files = sorted(rec_dir.glob("*.jsonl"))
    latest: dict[str, dict[str, Any]] = {}
    for path in files:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("request_id") or row.get("id") or "")
                if not rid:
                    continue
                latest[rid] = row
        except OSError:
            continue

    out: list[dict[str, Any]] = []
    for rid, row in latest.items():
        if str(row.get("status", "")).lower() != "filled":
            continue
        ts_dt = _parse_ts(row.get("updated_at") or row.get("filled_at"))
        if ts_dt is None or ts_dt < since:
            continue
        enriched = dict(row)
        enriched.setdefault("_domain", str(row.get("strategy") or row.get("ticker") or "unknown"))
        enriched.setdefault("_ts", ts_dt.isoformat())
        enriched.setdefault("_source", "rec_queue")
        enriched.setdefault("fill_id", rid)
        out.append(enriched)
    return out


def _build_context(fill: dict[str, Any]) -> str:
    """Render a fill dict to a bounded JSON-pretty context block."""
    dump = json.dumps(fill, default=str, sort_keys=True, indent=2)
    if len(dump) > 4000:
        dump = dump[:4000] + "\n... [truncated]"
    return dump


def _fill_id(fill: dict[str, Any], idx: int) -> str:
    for key in ("fill_id", "order_id", "request_id", "id"):
        val = fill.get(key)
        if val:
            return str(val)
    return f"fill-{idx}"


# ---------------------------------------------------------------------------
# LLM debate orchestration
# ---------------------------------------------------------------------------


def _extract_text(resp: Any) -> str:
    try:
        if not resp.content:
            return ""
        return str(resp.content[0].text or "")
    except (AttributeError, IndexError):
        return ""


def _extract_json(text: str) -> dict[str, Any] | None:
    """Best-effort JSON object extraction, mirroring run_batch behaviour."""
    if not text:
        return None
    candidate = text.strip()
    # Strip optional ```json fences.
    if candidate.startswith("```"):
        candidate = candidate.strip("`")
        if candidate.lower().startswith("json"):
            candidate = candidate[4:]
        candidate = candidate.strip()
        if candidate.endswith("```"):
            candidate = candidate[:-3].strip()
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        # Find first balanced object.
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(candidate[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            return None
    return parsed if isinstance(parsed, dict) else None


def _coerce_judge(parsed: dict[str, Any] | None, *, fill_id: str) -> dict[str, Any]:
    """Coerce the judge JSON into a stable schema; fill defaults on miss."""
    base = {
        "fill_id": fill_id,
        "winner": "TIE",
        "pro_strength": 0,
        "con_strength": 0,
        "would_repeat_score": 0,
        "rationale": "",
        "blind_spots": [],
    }
    if not isinstance(parsed, dict):
        return base
    out = dict(base)
    out["fill_id"] = str(parsed.get("fill_id") or fill_id)
    winner = str(parsed.get("winner") or "TIE").upper()
    if winner not in {"PRO", "CON", "TIE"}:
        winner = "TIE"
    out["winner"] = winner
    for key in ("pro_strength", "con_strength", "would_repeat_score"):
        try:
            out[key] = max(0, min(100, int(parsed.get(key, 0))))
        except (TypeError, ValueError):
            out[key] = 0
    out["rationale"] = str(parsed.get("rationale") or "")
    bs = parsed.get("blind_spots")
    if isinstance(bs, list):
        out["blind_spots"] = [str(x) for x in bs][:5]
    elif isinstance(bs, str) and bs:
        out["blind_spots"] = [bs]
    return out


def _debate_one_fill(
    *,
    client: Any,
    model: str,
    fill_id: str,
    domain: str,
    context: str,
    max_tokens: int = 1024,
) -> dict[str, Any]:
    """Run PRO → CON → JUDGE turns. Each call uses a FRESH messages list."""
    import time

    user = ADVOCATE_USER_TEMPLATE.format(fill_id=fill_id, domain=domain, context=context)

    # PRO turn
    started = time.monotonic()
    pro_text = ""
    pro_error: str | None = None
    try:
        pro_resp = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": user}],
            temperature=0.2,
            system=PRO_SYSTEM,
        )
        pro_text = _extract_text(pro_resp)
    except Exception as exc:  # pragma: no cover - exercised in tests via injection
        pro_error = f"pro_call: {exc}"
        logger.exception("PRO call failed for %s", fill_id)
    pro_elapsed = time.monotonic() - started

    # CON turn — fresh context, no history shared with PRO.
    started = time.monotonic()
    con_text = ""
    con_error: str | None = None
    try:
        con_resp = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": user}],
            temperature=0.2,
            system=CON_SYSTEM,
        )
        con_text = _extract_text(con_resp)
    except Exception as exc:
        con_error = f"con_call: {exc}"
        logger.exception("CON call failed for %s", fill_id)
    con_elapsed = time.monotonic() - started

    # JUDGE turn — fresh context that bundles both advocacies.
    started = time.monotonic()
    judge_text = ""
    judge_error: str | None = None
    try:
        judge_user = JUDGE_USER_TEMPLATE.format(
            fill_id=fill_id,
            domain=domain,
            context=context,
            pro=pro_text or "(PRO failed to produce text)",
            con=con_text or "(CON failed to produce text)",
        )
        judge_resp = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": judge_user}],
            temperature=0.0,
            system=JUDGE_SYSTEM,
        )
        judge_text = _extract_text(judge_resp)
    except Exception as exc:
        judge_error = f"judge_call: {exc}"
        logger.exception("JUDGE call failed for %s", fill_id)
    judge_elapsed = time.monotonic() - started

    judge_parsed = _extract_json(judge_text)
    verdict = _coerce_judge(judge_parsed, fill_id=fill_id)
    parse_error = judge_parsed is None and judge_error is None

    return {
        "fill_id": fill_id,
        "domain": domain,
        "pro": {
            "text": pro_text,
            "elapsed_s": round(pro_elapsed, 2),
            "error": pro_error,
        },
        "con": {
            "text": con_text,
            "elapsed_s": round(con_elapsed, 2),
            "error": con_error,
        },
        "judge": {
            "raw": judge_text,
            "elapsed_s": round(judge_elapsed, 2),
            "error": judge_error,
            "parse_error": parse_error,
            "verdict": verdict,
        },
    }


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------


def collect_fills(
    *,
    paper_dir: Path,
    rec_dir: Path,
    since: datetime,
) -> list[dict[str, Any]]:
    """Aggregate fills from paper_*_state.json and the rec queue."""
    fills: list[dict[str, Any]] = []
    for state_file in _iter_paper_state_files(paper_dir):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("skipping %s: %s", state_file.name, exc)
            continue
        domain = state_file.stem.replace("paper_", "").replace("_state", "")
        fills.extend(_extract_fills_from_state(state, domain=domain, since=since))
    fills.extend(_extract_fills_from_rec_queue(rec_dir, since=since))
    return fills


def run_strategy_debate(
    *,
    paper_dir: Path = Path("data"),
    rec_dir: Path = Path("data/rec_queue"),
    output_dir: Path = Path("data/llm_reports"),
    hours: int = 24,
    model: str = "claude-haiku-4-5-20251001",
    max_tokens: int = 1024,
    max_fills: int | None = None,
    client: Any | None = None,
    now: datetime | None = None,
) -> Path:
    """Main entry point. Returns the path of the JSONL debate report."""
    now = now or datetime.now(UTC)
    since = now - timedelta(hours=hours)
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = now.strftime("%Y-%m-%d")
    out_path = output_dir / f"strategy_debate_{date_tag}.jsonl"

    fills = collect_fills(paper_dir=paper_dir, rec_dir=rec_dir, since=since)

    if not fills:
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "_meta": True,
                        "note": "no fills in window",
                        "since": since.isoformat(),
                        "date": date_tag,
                    },
                    sort_keys=True,
                )
                + "\n"
            )
        logger.info("no fills in last %dh; wrote placeholder %s", hours, out_path)
        return out_path

    if max_fills is not None and len(fills) > max_fills:
        # Keep the most recent fills if we have to truncate.
        fills = sorted(fills, key=lambda f: str(f.get("_ts", "")), reverse=True)[:max_fills]
        logger.info("truncated to %d fills (cap=%d)", len(fills), max_fills)

    if client is None:
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()

    n = len(fills)
    with out_path.open("w", encoding="utf-8") as fh:
        for idx, fill in enumerate(fills, start=1):
            fill_id = _fill_id(fill, idx)
            domain = str(fill.get("_domain") or "unknown")
            context = _build_context(fill)
            logger.info("debate %d/%d fill_id=%s domain=%s", idx, n, fill_id, domain)
            row = _debate_one_fill(
                client=client,
                model=model,
                fill_id=fill_id,
                domain=domain,
                context=context,
                max_tokens=max_tokens,
            )
            row["_ts"] = fill.get("_ts")
            row["_source"] = fill.get("_source")
            fh.write(json.dumps(row, default=str, sort_keys=True) + "\n")
            fh.flush()

    logger.info("wrote %d debate(s) to %s", n, out_path)
    return out_path


@app.command()
def main(
    paper_dir: Path = typer.Option(
        Path("data"), "--paper-dir", help="Directory holding paper_*_state.json"
    ),
    rec_dir: Path = typer.Option(
        Path("data/rec_queue"),
        "--rec-dir",
        help="Directory holding recommendation queue JSONL files",
    ),
    output_dir: Path = typer.Option(
        Path("data/llm_reports"), "--output-dir", help="Where to write the debate JSONL"
    ),
    hours: int = typer.Option(24, "--hours", help="Look-back window in hours"),
    model: str = typer.Option(
        "claude-haiku-4-5-20251001",
        "--model",
        help="Model name (translated for Ollama by sibyl.llm.local_client)",
    ),
    max_tokens: int = typer.Option(1024, "--max-tokens", help="Per-turn token cap"),
    max_fills: int = typer.Option(
        50,
        "--max-fills",
        help="Hard cap on debates per night (0 = no cap, oldest-first dropped)",
    ),
) -> None:
    """Run the overnight strategy debate league."""
    out = run_strategy_debate(
        paper_dir=paper_dir,
        rec_dir=rec_dir,
        output_dir=output_dir,
        hours=hours,
        model=model,
        max_tokens=max_tokens,
        max_fills=None if max_fills <= 0 else max_fills,
    )
    typer.echo(str(out))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("strategy_debate_league failed: %s", exc)
        sys.exit(1)
