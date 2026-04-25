#!/usr/bin/env python3
"""Polymarket wallet behavioral clustering — LLM-powered labeling job.

Sibyl already tracks individual Polymarket wallets via
``PolymarketWalletMonitor`` (leaderboard polling, position diffing, IPC
writer for the OCaml copy trader) and computes quality profiles via
``WalletProfiler`` (win rate, holding period, trade frequency, domain
concentration, etc.) — those persist to ``data/wallet_profiles.parquet``
or to JSON in ``data/polymarket/`` depending on the operator's setup.

This job clusters wallets by *behavior signature* — not k-means in
feature space (we already have ``WalletClusterer`` for that), but a
qualitative LLM label so a human can read the clusters at a glance and
the copy trader can weight wallets by stable behavior class.

For each top-100 wallet by 30-day volume:
  1. Build a 30-day behavioral profile dict from existing parquet data.
  2. Pass it to the 70B with a prompt asking for up to three cluster
     labels from a fixed taxonomy: front_runner, contrarian, yolo,
     patient_value, market_maker, copy_trader, insider, noise.
  3. Write one JSON row per wallet to
     ``data/polymarket/wallet_clusters_{date}.jsonl``.

If a cluster has demonstrated 30-day edge (median win_rate >= 0.55 and
>= 5 members), an opt-in ``--write-config`` flag emits a TOML snippet
the existing copy trader can read to weight wallets in that cluster.

"No wallet data" → empty placeholder JSONL + exit 0. The 70B can take
30-60s per wallet; this job is overnight cadence (weekly Sunday 10:00
UTC), tokens/s is irrelevant.

Usage:
    uv run python scripts/polymarket_wallet_cluster.py
        [--profiles-path data/wallet_profiles.parquet]
        [--top-n 100]
        [--output-dir data/polymarket]
        [--write-config]
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("polymarket_wallet_cluster")

app = typer.Typer(add_completion=False, help="Polymarket wallet behavioral clustering.")


VALID_CLUSTERS = (
    "front_runner",
    "contrarian",
    "yolo",
    "patient_value",
    "market_maker",
    "copy_trader",
    "insider",
    "noise",
)


CLUSTER_PROMPT = """You are a quantitative trading analyst classifying Polymarket
wallet behavior. Below is a 30-day behavioral profile for a single
wallet. Label its cluster (max 3 from the taxonomy). Be skeptical:
"insider" needs a clear evidence-of-edge signature; "noise" is a fine
default for low-volume / low-edge wallets.

Cluster taxonomy (pick at most 3):
  - front_runner: trades quickly after news / odds shifts; short hold
  - contrarian: consistently fades market consensus
  - yolo: large position sizing relative to capital, low diversification
  - patient_value: long holds, high win rate, moderate sizing
  - market_maker: very high frequency, very small avg size, near-50% win rate
  - copy_trader: trade timing/sides correlate with other tracked wallets
  - insider: clear ex-ante edge — high win rate AND short holds AND niche markets
  - noise: low volume, low or random edge, sparse activity

Wallet behavioral profile:
  wallet:                    {wallet}
  total_trades_30d:          {total_trades}
  win_rate_30d:              {win_rate}
  avg_holding_period_hours:  {avg_holding_period_hours}
  trade_frequency_per_day:   {trade_frequency_per_day}
  avg_trade_size_usd:        {avg_trade_size_usd}
  domain_concentration_HHI:  {domain_concentration}
  top_domains:               {top_domains}
  max_consecutive_wins:      {max_consecutive_wins}
  max_consecutive_losses:    {max_consecutive_losses}
  edge_consistency_std:      {edge_consistency}

Return ONLY a single JSON object matching this schema:
{{
  "wallet_addr": "{wallet}",
  "primary_cluster": "<one of the taxonomy strings>",
  "secondary_clusters": [<zero, one, or two more taxonomy strings>],
  "confidence_0_100": <integer 0-100>,
  "rationale": "<one-sentence justification anchored to the profile numbers>"
}}
"""


def _load_profiles(profiles_path: Path) -> list[dict[str, Any]]:
    """Load wallet profiles from parquet OR JSON.

    Prefer the parquet produced by ``WalletProfiler`` (canonical). Fall
    back to a JSON list if the parquet is missing — handy in tests where
    we don't want a pandas/pyarrow dependency in the fixture.

    Returns a list of dict rows. Empty list if no data available.
    """
    if not profiles_path.exists():
        logger.warning("profiles file not found: %s", profiles_path)
        return []

    if profiles_path.suffix == ".parquet":
        try:
            import pandas as pd
        except ImportError:
            logger.warning("pandas not available; cannot read parquet")
            return []
        df = pd.read_parquet(profiles_path)
        return df.to_dict(orient="records")

    if profiles_path.suffix in (".json", ".jsonl"):
        text = profiles_path.read_text(encoding="utf-8").strip()
        if not text:
            return []
        if profiles_path.suffix == ".jsonl":
            rows: list[dict[str, Any]] = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))
            return rows
        data = json.loads(text)
        if isinstance(data, dict):
            # dict-of-wallets layout (e.g. ``WalletProfiler.load()`` shape)
            return [
                {**(v if isinstance(v, dict) else {}), "wallet": v.get("wallet", k) if isinstance(v, dict) else k}
                for k, v in data.items()
            ]
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        return []

    logger.warning("unknown profiles file extension: %s", profiles_path.suffix)
    return []


def _build_profile_dict(row: dict[str, Any]) -> dict[str, Any]:
    """Coerce a raw profile row into the prompt template variables.

    Tolerates either WalletProfile dict shape or freeform dict; missing
    fields fall back to safe defaults.
    """
    top_domains = row.get("top_domains", [])
    if isinstance(top_domains, str):
        top_domains = [d for d in top_domains.split(",") if d]
    if not isinstance(top_domains, list):
        top_domains = []
    return {
        "wallet": str(row.get("wallet", row.get("wallet_addr", "0x0"))),
        "total_trades": int(row.get("total_trades", 0) or 0),
        "win_rate": round(float(row.get("win_rate", 0.0) or 0.0), 4),
        "avg_holding_period_hours": round(
            float(row.get("avg_holding_period_hours", 0.0) or 0.0), 2
        ),
        "trade_frequency_per_day": round(
            float(row.get("trade_frequency_per_day", 0.0) or 0.0), 2
        ),
        "avg_trade_size_usd": round(
            float(row.get("avg_trade_size_usd", 0.0) or 0.0), 2
        ),
        "domain_concentration": round(
            float(row.get("domain_concentration", 0.0) or 0.0), 3
        ),
        "top_domains": ",".join(top_domains[:3]) if top_domains else "(none)",
        "max_consecutive_wins": int(row.get("max_consecutive_wins", 0) or 0),
        "max_consecutive_losses": int(row.get("max_consecutive_losses", 0) or 0),
        "edge_consistency": round(float(row.get("edge_consistency", 0.0) or 0.0), 3),
    }


def _select_top_n(rows: list[dict[str, Any]], top_n: int) -> list[dict[str, Any]]:
    """Pick top N wallets by recent volume (avg_trade_size_usd * total_trades)."""

    def _vol(r: dict[str, Any]) -> float:
        try:
            return float(r.get("avg_trade_size_usd", 0) or 0) * float(
                r.get("total_trades", 0) or 0
            )
        except (TypeError, ValueError):
            return 0.0

    sorted_rows = sorted(rows, key=_vol, reverse=True)
    return sorted_rows[:top_n]


def _sanitize_clusters(values: Any) -> list[str]:
    """Filter a model-returned list to known cluster names."""
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for v in values:
        if isinstance(v, str) and v in VALID_CLUSTERS and v not in out:
            out.append(v)
    return out


def _cluster_wallets(
    profiles: list[dict[str, Any]],
    *,
    model: str,
    client: Any | None = None,
) -> list[dict[str, Any]]:
    """Run the LLM over each wallet profile; return aggregated rows."""
    from sibyl.llm.batch_jobs import run_batch

    items = [_build_profile_dict(p) for p in profiles]

    results = run_batch(
        items=items,
        prompt_template=CLUSTER_PROMPT,
        schema={
            "wallet_addr": str,
            "primary_cluster": str,
            "confidence_0_100": int,
            "rationale": str,
        },
        model=model,
        client=client,
    )

    aggregated: list[dict[str, Any]] = []
    for r in results:
        wallet = r.item.get("wallet") if isinstance(r.item, dict) else "unknown"
        if r.parsed is not None:
            row = dict(r.parsed)
            primary = row.get("primary_cluster", "")
            if primary not in VALID_CLUSTERS:
                # Model invented a label — fail closed to "noise".
                primary = "noise"
            row["primary_cluster"] = primary
            row["secondary_clusters"] = _sanitize_clusters(row.get("secondary_clusters"))
            row["wallet_addr"] = wallet  # always anchor to actual wallet, not echoed
            try:
                row["confidence_0_100"] = max(0, min(100, int(row.get("confidence_0_100", 0))))
            except (TypeError, ValueError):
                row["confidence_0_100"] = 0
            row.setdefault("rationale", "")
        else:
            row = {
                "wallet_addr": wallet,
                "primary_cluster": "noise",
                "secondary_clusters": [],
                "confidence_0_100": 0,
                "rationale": "LLM output did not parse as JSON",
                "parse_error": True,
            }
        row["elapsed_s"] = round(r.elapsed_s, 2)
        aggregated.append(row)
    return aggregated


def _maybe_write_config(
    cluster_rows: list[dict[str, Any]],
    profile_lookup: dict[str, dict[str, Any]],
    output_dir: Path,
    *,
    min_members: int = 5,
    min_median_win_rate: float = 0.55,
) -> Path | None:
    """Write a TOML snippet for clusters with demonstrated edge.

    The OCaml copy trader can read this to weight wallets in
    proven-edge clusters. We deliberately only emit clusters with both a
    member-count floor (``min_members``) and a median-win-rate floor
    (``min_median_win_rate``) — single-wallet clusters are noise.
    """
    by_cluster: dict[str, list[dict[str, Any]]] = {}
    for r in cluster_rows:
        primary = r.get("primary_cluster", "noise")
        if primary == "noise":
            continue
        by_cluster.setdefault(primary, []).append(r)

    cluster_summaries: list[dict[str, Any]] = []
    for cluster, members in by_cluster.items():
        if len(members) < min_members:
            continue
        win_rates: list[float] = []
        for m in members:
            wallet = m.get("wallet_addr", "")
            prof = profile_lookup.get(wallet, {})
            try:
                win_rates.append(float(prof.get("win_rate", 0.0) or 0.0))
            except (TypeError, ValueError):
                continue
        if not win_rates:
            continue
        win_rates.sort()
        median_wr = win_rates[len(win_rates) // 2]
        if median_wr < min_median_win_rate:
            continue
        # The weight is a soft IR-style scaling — clusters with stronger
        # edge get a larger boost, capped at 2x.
        weight = round(min(2.0, 1.0 + (median_wr - 0.5) * 2.0), 3)
        cluster_summaries.append(
            {
                "cluster": cluster,
                "weight": weight,
                "median_win_rate": round(median_wr, 4),
                "member_count": len(members),
                "wallets": [m.get("wallet_addr", "") for m in members],
            }
        )

    if not cluster_summaries:
        return None

    out_path = output_dir / "wallet_cluster_weights.toml"
    lines: list[str] = [
        "# Auto-generated by scripts/polymarket_wallet_cluster.py.",
        "# Clusters with demonstrated 30d edge (median win_rate >= 0.55, >= 5 members).",
        "# Read by the OCaml copy trader to scale Kelly weights per cluster.",
        f'generated_at = "{datetime.now(timezone.utc).isoformat()}"',
        "",
    ]
    for s in cluster_summaries:
        lines.append(f"[clusters.{s['cluster']}]")
        lines.append(f"weight = {s['weight']}")
        lines.append(f"median_win_rate = {s['median_win_rate']}")
        lines.append(f"member_count = {s['member_count']}")
        joined = ", ".join(f'"{w}"' for w in s["wallets"])
        lines.append(f"wallets = [{joined}]")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info(
        "wrote cluster weights snippet: %d cluster(s) -> %s",
        len(cluster_summaries), out_path,
    )
    return out_path


def run_wallet_cluster(
    *,
    profiles_path: Path = Path("data/wallet_profiles.parquet"),
    top_n: int = 100,
    output_dir: Path = Path("data/polymarket"),
    write_config: bool = False,
    model: str = "claude-haiku-4-5-20251001",
    client: Any | None = None,
    profiles_loader: Any | None = None,
) -> Path:
    """Main entry point; returns the path of the JSONL report.

    ``client`` and ``profiles_loader`` are injected by tests so we don't
    need an actual parquet file or LLM during unit tests.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_path = output_dir / f"wallet_clusters_{date_tag}.jsonl"

    loader = profiles_loader or _load_profiles
    profiles = loader(profiles_path)
    if not profiles:
        # No wallet data — placeholder + exit 0.
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "wallet_addr": "__meta__",
                        "primary_cluster": "noise",
                        "secondary_clusters": [],
                        "confidence_0_100": 0,
                        "rationale": "no wallet data available",
                        "date": date_tag,
                    }
                )
                + "\n"
            )
        logger.info("no wallet data; wrote placeholder to %s", out_path)
        return out_path

    selected = _select_top_n(profiles, top_n)
    logger.info("clustering %d wallet(s) (of %d available)", len(selected), len(profiles))

    cluster_rows = _cluster_wallets(selected, model=model, client=client)

    with out_path.open("w", encoding="utf-8") as fh:
        for row in cluster_rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    if write_config:
        profile_lookup = {str(p.get("wallet", p.get("wallet_addr", ""))): p for p in selected}
        _maybe_write_config(cluster_rows, profile_lookup, output_dir)

    logger.info("wrote %d cluster row(s) to %s", len(cluster_rows), out_path)
    return out_path


@app.command()
def main(
    profiles_path: Path = typer.Option(
        Path("data/wallet_profiles.parquet"),
        "--profiles-path",
        help="Wallet profiles file (parquet/json/jsonl)",
    ),
    top_n: int = typer.Option(100, "--top-n", help="Cluster the top N wallets by volume"),
    output_dir: Path = typer.Option(
        Path("data/polymarket"), "--output-dir", help="Where to write the JSONL"
    ),
    write_config: bool = typer.Option(
        False,
        "--write-config",
        help="Also emit wallet_cluster_weights.toml for proven-edge clusters",
    ),
    model: str = typer.Option(
        "claude-haiku-4-5-20251001", "--model", help="Claude model name (translated for Ollama)"
    ),
) -> None:
    """Cluster Polymarket wallets by behavior using the local LLM."""
    out = run_wallet_cluster(
        profiles_path=profiles_path,
        top_n=top_n,
        output_dir=output_dir,
        write_config=write_config,
        model=model,
    )
    typer.echo(str(out))


if __name__ == "__main__":
    sys.exit(app())
