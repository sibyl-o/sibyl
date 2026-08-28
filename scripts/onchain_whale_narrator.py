#!/usr/bin/env python3
"""Daily on-chain whale narrator.

Pulls the top wallet movements from the wallet monitor IPC file
(``/tmp/sibyl-dx/leader_signals.json`` written by
``PolymarketWalletMonitor``), filters them by significance ($1M+ USD
or 5%+ wallet position change), and asks the local 70B (via
``sibyl.llm.factory.get_llm_client``) to narrate what each move
signals about market sentiment, with a 0-100 significance score.

Output:
  - ``data/llm_reports/whale_narrative_{date}.jsonl`` — one record per
    significant movement
  - ``data/llm_reports/whale_narrative_{date}.md`` — human-readable
    digest sorted by significance

If the IPC file is missing or no movements clear the threshold, both
files are written with empty placeholders and the script exits 0.

Usage::

    SIBYL_LLM_BACKEND=ollama \\
      uv run python scripts/onchain_whale_narrator.py run \\
        --ipc-path /tmp/sibyl-dx/leader_signals.json \\
        --output-dir data/llm_reports
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

# Make ``src/`` importable when run directly.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("onchain_whale_narrator")

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Daily LLM-narrated whale wallet movements.")


DEFAULT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_MIN_USD = 1_000_000.0
DEFAULT_MIN_PCT = 0.05  # 5% of wallet


WHALE_PROMPT = """You are an on-chain market analyst. The wallet movement below was
detected by a Polymarket wallet monitor that tracks the top public
leaderboard wallets. Given the leader's profile and the size of this
move, narrate what this signals about market sentiment in 1-2
sentences, then assign an integer significance score 0-100.

Wallet movement context:
{context}

Return ONLY a single JSON object:
{{
  "narrative": "1-2 sentence interpretation",
  "significance": <integer 0-100>,
  "sentiment": "bullish" | "bearish" | "neutral"
}}
"""

NARRATIVE_SCHEMA: dict[str, type] = {
    "narrative": str,
    "significance": int,
    "sentiment": str,
}

_ALLOWED_SENTIMENT = {"bullish", "bearish", "neutral"}


def _load_signals(path: Path) -> dict[str, Any]:
    """Read the IPC file. Missing/unparseable returns empty payload."""
    if not path.exists():
        logger.info("IPC path %s does not exist", path)
        return {"signals": [], "exits": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("could not read %s: %s", path, exc)
        return {"signals": [], "exits": []}


def _movement_usd(sig: dict[str, Any]) -> float:
    """Estimate USD-equivalent size of a leader signal.

    Uses ``leader_size`` (shares) * ``leader_price_cents``/100 (USD per
    share). Polymarket positions are denominated in USDC, so each share
    settles for $1, and the cents price is the cost basis.
    """
    size = float(sig.get("leader_size", 0) or 0)
    price_cents = float(sig.get("leader_price_cents", 0) or 0)
    return size * (price_cents / 100.0)


def _wallet_pct(sig: dict[str, Any]) -> float:
    """Approximate fraction of wallet committed to this position.

    Best-effort using ``leader_roi`` as a proxy when no explicit pct is
    available — high-ROI wallets that take a position at all have
    typically sized it conservatively, so we use confidence as a floor.
    """
    pct = sig.get("position_pct_of_wallet")
    if pct is not None:
        try:
            return float(pct)
        except (TypeError, ValueError):
            pass
    # Fall back to leader_confidence (0..1) as a proxy.
    try:
        return float(sig.get("leader_confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def filter_significant(
    payload: dict[str, Any],
    *,
    min_usd: float = DEFAULT_MIN_USD,
    min_pct: float = DEFAULT_MIN_PCT,
    top_n: int = 10,
) -> list[dict[str, Any]]:
    """Return up to ``top_n`` most significant movements.

    Significance criteria (movement is kept if EITHER holds):
      - USD value >= min_usd
      - wallet position fraction >= min_pct

    Movements are ranked by (USD desc, then convergence_count desc, then
    leader_rank asc) before truncation.
    """
    signals = payload.get("signals") or []
    if not isinstance(signals, list):
        return []

    significant: list[dict[str, Any]] = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        usd = _movement_usd(sig)
        pct = _wallet_pct(sig)
        if usd >= min_usd or pct >= min_pct:
            sig = dict(sig)
            sig["_usd_value"] = usd
            sig["_wallet_pct"] = pct
            significant.append(sig)

    significant.sort(
        key=lambda s: (
            -float(s.get("_usd_value", 0)),
            -int(s.get("convergence_count", 0)),
            int(s.get("leader_rank", 999_999)),
        )
    )
    return significant[:top_n]


def _build_context(sig: dict[str, Any]) -> str:
    """Build a short human-readable context block for the LLM prompt."""
    usd = sig.get("_usd_value", 0.0)
    pct = sig.get("_wallet_pct", 0.0)
    lines = [
        f"- Leader: {sig.get('leader_name', '?')} "
        f"(rank #{sig.get('leader_rank', '?')}, "
        f"bucket={sig.get('leader_bucket', '?')}, "
        f"ROI={float(sig.get('leader_roi', 0.0)):.1%})",
        f"- Market: {sig.get('market_title', '?')}",
        f"- Side: {sig.get('side', '?')} @ "
        f"{int(sig.get('leader_price_cents', 0))}¢",
        f"- Size: {int(sig.get('leader_size', 0))} shares "
        f"(~${usd:,.0f} USD)",
        f"- Position fraction of wallet: {pct:.1%}",
        f"- Convergence: {int(sig.get('convergence_count', 1))} "
        "leader(s) on this side",
        f"- Domain: {sig.get('domain', 'general')}",
    ]
    return "\n".join(lines)


def _normalize_narrative(parsed: dict[str, Any] | None) -> dict[str, Any]:
    p = dict(parsed or {})
    narrative = str(p.get("narrative", "")).strip() or "no narrative"
    try:
        sig = int(p.get("significance", 0))
    except (TypeError, ValueError):
        sig = 0
    sig = max(0, min(100, sig))
    sent = str(p.get("sentiment", "")).strip().lower()
    if sent not in _ALLOWED_SENTIMENT:
        sent = "neutral"
    return {"narrative": narrative, "significance": sig, "sentiment": sent}


def _write_empty_outputs(
    output_dir: Path,
    *,
    reason: str,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(UTC).strftime("%Y-%m-%d")
    jsonl_path = output_dir / f"whale_narrative_{date_tag}.jsonl"
    md_path = output_dir / f"whale_narrative_{date_tag}.md"
    placeholder = {
        "type": "__meta__",
        "date": date_tag,
        "status": "empty",
        "reason": reason,
        "generated_at": datetime.now(UTC).isoformat(),
    }
    jsonl_path.write_text(json.dumps(placeholder) + "\n", encoding="utf-8")
    md_path.write_text(
        f"# Whale Narrative — {date_tag}\n\n"
        f"_No significant movements ({reason})._\n",
        encoding="utf-8",
    )
    return jsonl_path, md_path


def _render_markdown(records: list[dict[str, Any]], date_tag: str) -> str:
    lines = [f"# Whale Narrative — {date_tag}", ""]
    if not records:
        lines.append("_No significant movements today._")
        return "\n".join(lines) + "\n"
    lines.append(
        f"{len(records)} significant movement(s), sorted by LLM significance score."
    )
    lines.append("")
    for rec in records:
        sig = rec.get("significance", 0)
        sentiment = rec.get("sentiment", "neutral")
        leader = rec.get("leader_name", "?")
        market = rec.get("market_title", "?")
        usd = rec.get("usd_value", 0.0)
        narrative = rec.get("narrative", "")
        lines.append(f"## [{sig}/100] {leader} — {market} ({sentiment})")
        lines.append(f"- ${usd:,.0f} USD on {rec.get('side', '?')} "
                     f"@ {rec.get('price_cents', 0)}¢")
        lines.append(f"- {narrative}")
        lines.append("")
    return "\n".join(lines)


def run_whale_narrator(
    *,
    ipc_path: Path,
    output_dir: Path,
    min_usd: float = DEFAULT_MIN_USD,
    min_pct: float = DEFAULT_MIN_PCT,
    top_n: int = 10,
    model: str = DEFAULT_MODEL,
    payload: dict[str, Any] | None = None,
    client: Any | None = None,
) -> tuple[Path, Path]:
    """Build the day's whale narrative report. Tests inject ``payload``
    (skipping the IPC read) and ``client`` (skipping the LLM call).

    Returns the ``(jsonl_path, md_path)`` tuple.
    """
    if payload is None:
        payload = _load_signals(ipc_path)

    movements = filter_significant(
        payload, min_usd=min_usd, min_pct=min_pct, top_n=top_n
    )
    if not movements:
        return _write_empty_outputs(output_dir, reason="no_significant_movements")

    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(UTC).strftime("%Y-%m-%d")
    jsonl_path = output_dir / f"whale_narrative_{date_tag}.jsonl"
    md_path = output_dir / f"whale_narrative_{date_tag}.md"

    items = [{"context": _build_context(sig), "_signal": sig} for sig in movements]

    from sibyl.llm.batch_jobs import run_batch

    results = run_batch(
        items=items,
        prompt_template=WHALE_PROMPT,
        schema=NARRATIVE_SCHEMA,
        model=model,
        client=client,
    )

    records: list[dict[str, Any]] = []
    for r in results:
        item = r.item if isinstance(r.item, dict) else {}
        sig = item.get("_signal", {})
        n = _normalize_narrative(r.parsed)
        rec = {
            "leader_wallet": sig.get("leader_wallet", ""),
            "leader_name": sig.get("leader_name", ""),
            "leader_rank": int(sig.get("leader_rank", 0) or 0),
            "leader_bucket": sig.get("leader_bucket", ""),
            "token_id": sig.get("token_id", ""),
            "market_title": sig.get("market_title", ""),
            "side": sig.get("side", ""),
            "price_cents": int(sig.get("leader_price_cents", 0) or 0),
            "size": int(sig.get("leader_size", 0) or 0),
            "usd_value": float(sig.get("_usd_value", 0.0)),
            "wallet_pct": float(sig.get("_wallet_pct", 0.0)),
            "convergence_count": int(sig.get("convergence_count", 0) or 0),
            "domain": sig.get("domain", "general"),
            "narrative": n["narrative"],
            "significance": n["significance"],
            "sentiment": n["sentiment"],
            "parse_error": r.parsed is None,
            "elapsed_s": round(r.elapsed_s, 2),
            "generated_at": datetime.now(UTC).isoformat(),
        }
        records.append(rec)

    # Sort final records by LLM-assigned significance, descending.
    records.sort(key=lambda r: -int(r.get("significance", 0)))

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    md_path.write_text(_render_markdown(records, date_tag), encoding="utf-8")
    logger.info(
        "wrote %d whale narrative record(s) to %s and %s",
        len(records), jsonl_path, md_path,
    )
    return jsonl_path, md_path


@app.command()
def run(
    ipc_path: Path = typer.Option(
        Path("/tmp/sibyl-dx/leader_signals.json"),
        "--ipc-path",
        help="PolymarketWalletMonitor IPC file",
    ),
    output_dir: Path = typer.Option(
        Path("data/llm_reports"),
        "--output-dir",
        help="Where to write JSONL + Markdown",
    ),
    min_usd: float = typer.Option(
        DEFAULT_MIN_USD,
        "--min-usd",
        help="Significance threshold: USD value of the move",
    ),
    min_pct: float = typer.Option(
        DEFAULT_MIN_PCT,
        "--min-pct",
        help="Significance threshold: fraction of wallet (0..1)",
    ),
    top_n: int = typer.Option(
        10, "--top-n", help="Cap movements processed per run"
    ),
    model: str = typer.Option(
        DEFAULT_MODEL,
        "--model",
        help="Claude-style model name; routed by SIBYL_LLM_BACKEND.",
    ),
) -> None:
    """Build the daily whale narrative report."""
    jsonl, md = run_whale_narrator(
        ipc_path=ipc_path,
        output_dir=output_dir,
        min_usd=min_usd,
        min_pct=min_pct,
        top_n=top_n,
        model=model,
    )
    typer.echo(json.dumps({"jsonl": str(jsonl), "md": str(md)}))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("onchain_whale_narrator failed: %s", exc)
        sys.exit(1)
