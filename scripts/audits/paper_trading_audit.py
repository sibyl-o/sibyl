"""Paper-trading & dashboard audit report generator.

Usage:
    uv run python scripts/audits/paper_trading_audit.py
    uv run python scripts/audits/paper_trading_audit.py --out docs/audits/paper_trading_audit_2026-05-21.md

Probes local state to render a one-shot audit answering:

* Which paper traders are wired (configs, units, models)?
* Which data feeds are present + fresh (FMP / UW / CryptoQuant / Polygon / ...)?
* Which DX strategies are deployed (Alpaca options + Deribit crypto)?
* What's the Festina IC trend, and (separately) what about NAV?
* Which `/api/*` endpoints answer "are we improving?"

Pure read-only. No DB writes, no network calls. Reads filesystem + parses
existing JSON/TOML/registry artifacts. Falls back gracefully when a source
is missing — the report is the deliverable, holes in it are themselves
audit findings.
"""

from __future__ import annotations

import argparse
import json
import re
import time
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
CONFIGS_DIR = REPO_ROOT / "configs"
MODELS_DIR = REPO_ROOT / "models"
DEPLOY_SYS = REPO_ROOT / "deploy" / "systemd"
DEPLOY_USER = REPO_ROOT / "deploy" / "systemd-user"
SRC_DIR = REPO_ROOT / "src" / "sibyl"

DEFAULT_OUT = REPO_ROOT / "docs" / "audits" / "paper_trading_audit_2026-05-21.md"


# ─── helpers ────────────────────────────────────────────────────────────────


def _age_human(ts: float | None) -> str:
    if ts is None:
        return "—"
    delta = time.time() - ts
    if delta < 60:
        return f"{int(delta)}s"
    if delta < 3600:
        return f"{int(delta / 60)}m"
    if delta < 86400:
        return f"{delta / 3600:.1f}h"
    return f"{delta / 86400:.1f}d"


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text())
    except Exception:
        return {}


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def _md_table(headers: list[str], rows: Iterable[list[str]]) -> str:
    sep = "| " + " | ".join(headers) + " |\n"
    sep += "|" + "|".join(["---"] * len(headers)) + "|\n"
    for r in rows:
        cells = ["" if c is None else str(c) for c in r]
        sep += "| " + " | ".join(cells) + " |\n"
    return sep


# ─── paper trader inventory ─────────────────────────────────────────────────


@dataclass
class PaperUnit:
    domain: str
    scope: str  # "system" or "user"
    unit: str
    config_path: str | None
    model_dir: str | None
    cohort: bool
    state_path: str | None
    state_mtime: float | None
    equity_cents: int | None
    open_positions: int | None
    bankroll_cents: int | None


def _extract_config_from_execstart(unit_text: str) -> str | None:
    m = re.search(r"--config\s+(\S+)", unit_text)
    if m:
        return m.group(1)
    m = re.search(r"-config\s+(\S+)", unit_text)
    if m:
        return m.group(1)
    return None


def _extract_domain_from_unit(name: str) -> str:
    # sibyl-paper-mlb.service → mlb; sibyl-paper-crypto-v17-cohort.service → crypto
    base = name.replace("sibyl-paper-", "").replace(".service", "")
    base = base.replace("-cohort", "")
    return base.split("-")[0]


def _scan_paper_units() -> list[PaperUnit]:
    out: list[PaperUnit] = []
    for scope, root in [("system", DEPLOY_SYS), ("user", DEPLOY_USER)]:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("sibyl-paper-*.service")):
            text = path.read_text()
            domain = _extract_domain_from_unit(path.name)
            cohort = "cohort" in path.name
            cfg = _extract_config_from_execstart(text)
            cfg_data: dict[str, Any] = {}
            if cfg:
                # Resolve /etc/sibyl/* configs to local equivalents
                resolved = cfg
                if resolved.startswith("/etc/sibyl/"):
                    base = resolved.split("/")[-1].replace("-", "_")
                    cand = CONFIGS_DIR / f"{base}"
                    if not cand.exists():
                        cand = CONFIGS_DIR / f"paper_{domain}.toml"
                    resolved = str(cand)
                if not resolved.startswith("/"):
                    resolved = str(REPO_ROOT / resolved)
                cfg_data = _load_toml(Path(resolved))
            model_dir = (
                cfg_data.get("domains", {}).get(domain, {}).get("model_dir") if cfg_data else None
            )
            bankroll = cfg_data.get("risk", {}).get("bankroll_cents") if cfg_data else None
            ckpt_path = (
                cfg_data.get("trader", {}).get("checkpoint_path") if cfg_data else None
            ) or f"data/paper_{domain}_state.json"
            ckpt = REPO_ROOT / ckpt_path if not ckpt_path.startswith("/") else Path(ckpt_path)
            ckpt_mtime = _mtime(ckpt)
            equity = positions = None
            if ckpt_mtime is not None:
                blob = _load_json(ckpt) or {}
                equity = (
                    blob.get("initial_equity_cents", 0)
                    + blob.get("realized_pnl_cents", 0)
                    + blob.get("unrealized_pnl_cents", 0)
                ) or None
                positions = (
                    len(blob.get("positions") or {})
                    if isinstance(blob.get("positions"), dict)
                    else len(blob.get("positions") or [])
                )
            out.append(
                PaperUnit(
                    domain=domain,
                    scope=scope,
                    unit=path.name,
                    config_path=cfg,
                    model_dir=model_dir,
                    cohort=cohort,
                    state_path=ckpt_path,
                    state_mtime=ckpt_mtime,
                    equity_cents=equity,
                    open_positions=positions,
                    bankroll_cents=bankroll,
                )
            )
    return out


def _render_paper_inventory(units: list[PaperUnit]) -> str:
    rows: list[list[str]] = []
    for u in sorted(units, key=lambda x: (x.domain, x.scope, x.unit)):
        rows.append(
            [
                u.domain,
                u.scope,
                u.unit,
                "yes" if u.cohort else "—",
                u.model_dir or "—",
                f"${u.bankroll_cents / 100:,.0f}" if u.bankroll_cents else "—",
                f"${u.equity_cents / 100:,.0f}" if u.equity_cents else "—",
                str(u.open_positions) if u.open_positions is not None else "—",
                _age_human(u.state_mtime),
            ]
        )
    return _md_table(
        [
            "Domain",
            "Scope",
            "Unit",
            "Cohort",
            "Model",
            "Bankroll",
            "Equity",
            "Pos",
            "State age",
        ],
        rows,
    )


# ─── model lineage ──────────────────────────────────────────────────────────


def _render_model_lineage(units: list[PaperUnit]) -> str:
    registry_path = MODELS_DIR / "registry.json"
    registry = _load_json(registry_path) or {}
    if isinstance(registry, dict):
        models_list = registry.get("models", [])
    else:
        models_list = registry
    by_dir = {m.get("model_dir") or m.get("model_id"): m for m in models_list}

    rows: list[list[str]] = []
    seen: set[str] = set()
    for u in units:
        md = u.model_dir
        if not md or md in seen:
            continue
        seen.add(md)
        mdir = REPO_ROOT / md
        meta = _load_json(mdir / "metadata.json") or _load_json(mdir / "metrics.json") or {}
        metrics = meta.get("metrics", meta)
        reg = by_dir.get(md) or by_dir.get(Path(md).name) or {}
        rows.append(
            [
                md,
                reg.get("status", "—"),
                str(metrics.get("rank_ic") or metrics.get("auc") or metrics.get("accuracy") or "—")[
                    :8
                ],
                str(metrics.get("rank_ic_ir") or metrics.get("brier") or "—")[:8],
                str(metrics.get("n_features") or meta.get("n_features") or "—"),
                _age_human(_mtime(mdir / "metadata.json") or _mtime(mdir / "model.json")),
            ]
        )
    return _md_table(
        ["Model dir", "Status", "IC / AUC / acc", "ICIR / Brier", "n_feat", "Trained"], rows
    )


# ─── data feed status ───────────────────────────────────────────────────────


DATA_FEEDS: list[dict[str, Any]] = [
    {
        "source": "FMP",
        "env": "FMP_API_KEY",
        "probes": ["data/festina/fundamentals.json"],
    },
    {
        "source": "UnusualWhales",
        "env": "UW_API_KEY",
        "probes": [
            "data/festina/insider.json",
            "data/festina/dark_pool.json",
            "data/festina/options_flow.json",
        ],
    },
    {
        "source": "CryptoQuant",
        "env": "CRYPTOQUANT_API_KEY",
        "probes": [
            "data/crypto/exchange_flow_btc_reserve.parquet",
            "data/crypto/exchange_flow_btc_inflow.parquet",
        ],
    },
    {
        "source": "Polygon",
        "env": "POLYGON_API_KEY",
        "probes": ["data/equities/splits.parquet", "data/equities/dividends.parquet"],
    },
    {
        "source": "FRED",
        "env": "FRED_API_KEY",
        "probes": ["data/crypto/macro_vix.parquet", "data/crypto/macro_dgs10.parquet"],
    },
    {
        "source": "Finnhub",
        "env": "FINNHUB_API_KEY",
        "probes": ["data/equities/earnings_calendar.parquet", "data/equities/news_finnhub"],
    },
    {
        "source": "Alpaca IEX",
        "env": "APCA_API_KEY_ID",
        "probes": ["data/equities/prices"],
    },
    {
        "source": "Kraken",
        "env": "KRAKEN_API_KEY",
        "probes": ["data/crypto/kraken"],
    },
    {
        "source": "Kalshi",
        "env": "KALSHI_KEY_ID",
        "probes": [],
    },
    {
        "source": "Deribit",
        "env": "DERIBIT_CLIENT_ID",
        "probes": ["/tmp/sibyl-dx/deribit_edges.json"],
    },
    {
        "source": "nflfastR",
        "env": "—",
        "probes": ["data/nfl"],
    },
    {
        "source": "Statcast (MLB)",
        "env": "—",
        "probes": ["data/mlb"],
    },
]


def _render_data_feeds() -> str:
    import os

    rows: list[list[str]] = []
    for feed in DATA_FEEDS:
        env_var = feed["env"]
        env_present = "—" if env_var == "—" else ("yes" if os.environ.get(env_var) else "no")
        newest = None
        for p in feed["probes"]:
            cand = Path(p) if p.startswith("/") else REPO_ROOT / p
            if cand.is_dir():
                for f in cand.rglob("*"):
                    if f.is_file():
                        m = _mtime(f)
                        if m and (newest is None or m > newest):
                            newest = m
            else:
                m = _mtime(cand)
                if m and (newest is None or m > newest):
                    newest = m
        rows.append(
            [
                feed["source"],
                env_var,
                env_present,
                _age_human(newest) if newest else "MISSING",
            ]
        )
    return _md_table(["Source", "Env var", "Env set?", "Last fetch"], rows)


# ─── DX coverage ────────────────────────────────────────────────────────────


def _scan_dx_units() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for scope, root in [("system", DEPLOY_SYS), ("user", DEPLOY_USER)]:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("sibyl-dx-*.service")):
            text = path.read_text()
            cfg = _extract_config_from_execstart(text)
            cfg_path = (
                Path(cfg) if cfg and cfg.startswith("/") else (REPO_ROOT / cfg if cfg else None)
            )
            cfg_data = _load_toml(cfg_path) if cfg_path else {}
            strategy = (cfg_data.get("strategy") or {}).get("name") or "—"
            instruments = (cfg_data.get("general") or {}).get("instruments") or cfg_data.get(
                "instruments"
            )
            checkpoint = (cfg_data.get("general") or {}).get("checkpoint_path")
            ckpt_path = (
                REPO_ROOT / checkpoint if checkpoint and not checkpoint.startswith("/") else None
            )
            ckpt_mtime = _mtime(ckpt_path) if ckpt_path else None
            rows.append(
                {
                    "unit": path.name,
                    "scope": scope,
                    "strategy": strategy,
                    "instruments": (
                        ",".join(instruments[:3])
                        + ("…" if isinstance(instruments, list) and len(instruments) > 3 else "")
                        if instruments
                        else "—"
                    ),
                    "config": cfg,
                    "checkpoint_age": _age_human(ckpt_mtime),
                }
            )
    return rows


def _render_dx_coverage() -> str:
    rows = _scan_dx_units()
    return _md_table(
        ["Unit", "Scope", "Strategy", "Instruments", "Config", "Checkpoint age"],
        [
            [
                r["unit"],
                r["scope"],
                r["strategy"],
                r["instruments"],
                r["config"] or "—",
                r["checkpoint_age"],
            ]
            for r in rows
        ],
    )


# ─── Festina IC trend ───────────────────────────────────────────────────────


def _render_festina_status() -> str:
    """Pull most-recent composite IC stats — soft-fails to a note."""
    out: list[str] = []
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT run_at, horizon_days, rank_ic, hit_rate, n_tickers "
                "FROM festina_composite_stats ORDER BY run_at DESC LIMIT 8"
            )
            rows = cur.fetchall()
        if rows:
            out.append(
                _md_table(
                    ["Run at", "Horizon", "Rank IC", "Hit rate", "n_tickers"],
                    [
                        [
                            str(r[0])[:19],
                            str(r[1]),
                            f"{r[2]:.4f}" if r[2] is not None else "—",
                            f"{r[3]:.3f}" if r[3] is not None else "—",
                            str(r[4]),
                        ]
                        for r in rows
                    ],
                )
            )
        else:
            out.append(
                "_No `festina_composite_stats` rows. Run `sibyl festina backtest-composite`._\n"
            )
    except Exception as exc:
        out.append(f"_Festina IC probe failed: {exc}_\n")

    out.append(
        "**Synthetic NAV / profitability**: not yet tracked. "
        "`festina_shadow_positions` records verdicts only — no equity ledger exists. "
        "Migration 022 (this audit) adds `festina_shadow_equity` so the dashboard can answer "
        "_is Festina profitable?_ end-to-end.\n"
    )
    return "\n".join(out)


# ─── progress instruments ───────────────────────────────────────────────────


def _render_progress_instruments() -> str:
    rows = [
        [
            "/api/portal/paper_soak",
            "Per-domain ADR-004 promotion gate (4-week clock, 100+ events, recon, approval)",
        ],
        [
            "/api/tournament",
            "A/B variant leaderboard (Brier / win-rate / promoted set)",
        ],
        [
            "/api/portal/festina/details",
            "Festina latest verdicts + composite IC trend (`festina_composite_stats`)",
        ],
        [
            "/api/portal/risk/series",
            "Per-strategy equity / drawdown / Sortino from `paper_*_state.json::pnl_history`",
        ],
        [
            "/api/portal/positions/ledger",
            "Unified positions across paper + brokers (`positions_ledger`)",
        ],
        [
            "/api/trades",
            "Last N trade-log rows (paper + live, all domains)",
        ],
        [
            "/api/portfolio-greeks",
            "OCaml DX portfolio Greeks snapshot (`/tmp/sibyl-dx/portfolio_greeks.json`)",
        ],
        [
            "/api/portal/paper-book/* (new, this audit)",
            "Per-domain paper book + DX strategy P&L + data freshness matrix",
        ],
        [
            "/api/portal/festina/shadow-pnl (new, this audit)",
            "Festina synthetic NAV vs SPY — directly answers _profitable?_",
        ],
    ]
    return _md_table(["Endpoint", "Answers"], rows)


# ─── gaps + punch list ──────────────────────────────────────────────────────


def _render_gaps() -> str:
    return """
- **NFL standalone paper unit missing**: `configs/paper_nfl.toml` + `models/nfl_v3` exist;
  `deploy/systemd-user/sibyl-paper-nfl-cohort.service` exists but **no standalone paper trader unit**.
  Phase 2.1 adds `sibyl-paper-nfl.service`.
- **Equities only paper-traded at 252d**. `HorizonEnsemble` code blends siblings but only
  `equities_v7_5d` (IC≈0) and `equities_v7_63d` (IC<0) exist as siblings. Phase 2.2 trains
  21 / 42 / 63 / 84 / 175 / 252 trading-day heads (≈30/60/90/120/250 calendar days) and
  ships one paper trader per horizon.
- **Crypto DX = vol-arb only**. `sibyl-dx-deribit-paper.service` runs OCaml vol arb on BTC
  options + perp. Phase 2.3 adds delta-hedge + market-maker variants from
  `ocaml/configs/paper_{delta_hedge,market_maker}.toml`.
- **Equity DX = CSP only**. Phase 2.4 adds iron-condor + vol-arb variants.
- **No Festina P&L**. Phase 4 adds migration 022 (`festina_shadow_equity`) +
  `shadow_pnl.py` (synthetic NAV via `excess_forward_return`) + dashboard widget that
  answers _profitable?_ with a green/red badge.
- **Operator can't see per-domain paper book at a glance**. Dashboard has live/risk/sports
  panels scattered. Phase 3 adds `paper-book.html` consolidating domain strip + positions
  table + activity feed + DX panel + data freshness matrix + progress scoreboard.
- **CryptoQuant wiring**: `CryptoQuantFetcher` is implemented + called by
  `sibyl fetch-data --all` (daily ingest). Whether `CRYPTOQUANT_API_KEY` is set on gmk
  shows up in the data-feeds table above — fix it operationally if "no".
- **UW operational mode**: `sibyl-festina-uw-scoring.service` is fail-closed unless
  `FESTINA_UW_MODE=--live` (or `--stub`) is set in `/etc/sibyl/env`. Verify on gmk.
"""


# ─── render ─────────────────────────────────────────────────────────────────


def render(out_path: Path) -> str:
    units = _scan_paper_units()
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    md = f"""# Paper-Trading & Dashboard Audit — {now}

> Generated by `scripts/audits/paper_trading_audit.py`. Re-run any time.

## 1. Paper-trader inventory

{_render_paper_inventory(units)}

## 2. Model lineage (referenced by paper traders)

{_render_model_lineage(units)}

## 3. Data feed status

{_render_data_feeds()}

## 4. SibylDX coverage (paper)

{_render_dx_coverage()}

## 5. Festina — IC trend + profitability

{_render_festina_status()}

## 6. Progress instruments — `/api/*` endpoints

{_render_progress_instruments()}

## 7. Open gaps + punch list

{_render_gaps()}
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md)
    return md


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    out_path = Path(args.out)
    md = render(out_path)
    print(f"Wrote {out_path} ({len(md)} bytes)")


if __name__ == "__main__":
    main()
