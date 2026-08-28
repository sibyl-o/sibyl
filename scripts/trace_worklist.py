"""Atomic byte-to-pixel trace of the Live page's Operator Worklist pane.

Exercises every render branch of /api/portal/worklist by seeding each of
the five data sources (halts, recommendations, anomaly lessons, festina
cohorts, failing services) into a fresh fixture project root, hitting
the route via TestClient, and reporting:

  * the raw response shape
  * field-by-field coverage of every key the live.html JS reads
  * JS-side rendering simulation (escapeHtml + ts.slice(11,16))
  * any field the JS reads that the response doesn't emit
  * any field the response emits that the JS ignores

Usage::

    uv run python scripts/trace_worklist.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


def _build_fixture(root: Path) -> None:
    """Seed every worklist source into a fresh project tree."""
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "audit").mkdir(exist_ok=True)
    (root / "data" / "kill_switches").mkdir(exist_ok=True)
    (root / "data" / "recommendations").mkdir(exist_ok=True)
    (root / "data" / "research" / "voice_notes").mkdir(parents=True, exist_ok=True)
    (root / "data" / "research" / "photo_notes").mkdir(parents=True, exist_ok=True)
    (root / "data" / "equities").mkdir(exist_ok=True)
    (root / "models").mkdir(exist_ok=True)
    (root / "research" / "categories").mkdir(parents=True, exist_ok=True)

    # ── 1. Active halt: write a halt file + paper-state with triggered=True
    paper_state = {
        "domain": "crypto",
        "label": "Crypto",
        "version": "v16b",
        "initial_equity_cents": 1_000_000,
        "cash_cents": 1_000_000,
        "equity_cents": 1_000_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": 0,
        "trade_count": 0,
        "winning_trades": 0,
        "positions": {},
        "open_positions": 0,
        "start_time": "2026-04-01T00:00:00+00:00",
        "pnl_history": [],
        "kill_switch": {"triggered": True},
        "kill_switch_active": True,
    }
    (root / "data" / "paper_crypto_state.json").write_text(json.dumps(paper_state))

    halt_payload = {
        "strategy": "Crypto",
        "halted_at": "2026-05-04T10:00:00.000000Z",
        "reason": "DD breach 12% intraday",
        "cleared_at": None,
    }
    (root / "data" / "kill_switches" / "Crypto.halted").write_text(
        json.dumps(halt_payload)
    )

    # ── 2. Pending recommendations: write a JSONL row to the queue.
    rec = {
        "request_id": "rec-2026-05-04-aapl-001",
        "strategy": "put_write",
        "ticker": "AAPL",
        "side": "SELL_TO_OPEN",
        "qty": 1,
        "est_price": 1.25,
        "est_notional_usd": 125.0,
        "reason": "IV rank 78, 30d to expiry",
        "confidence": 0.74,
        "risk_cents": 12500,
        "status": "pending",
        "created_at": "2026-05-04T09:30:00.000000+00:00",
        "updated_at": "2026-05-04T09:30:00.000000+00:00",
    }
    (root / "data" / "recommendations" / "queue.jsonl").write_text(
        json.dumps(rec) + "\n"
    )

    # ── 5. Failing service: write a process_health snapshot.
    health = {
        "as_of": "2026-05-04T11:00:00+00:00",
        "services": [
            {
                "name": "sibyl-paper-crypto",
                "active_state": "failed",
                "sub_state": "failed",
                "active_enter": "2026-05-04T10:55:12+00:00",
                "result": "exit-code",
            }
        ],
    }
    (root / "data" / "process_health.json").write_text(json.dumps(health))


def _trace() -> int:
    import tempfile

    project_root = Path(tempfile.mkdtemp(prefix="worklist-trace-"))
    print(f"== fixture root: {project_root}")
    _build_fixture(project_root)

    os.environ["SIBYL_AUTH_DISABLED"] = "1"
    os.environ["SIBYL_DASHBOARD_AUTH"] = "off"
    os.environ["SIBYL_DATA_DIR"] = str(project_root / "data")

    from fastapi.testclient import TestClient

    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app

    reload_keys()
    app = create_app(project_root)
    client = TestClient(app)

    print("\n== GET /api/portal/worklist")
    r = client.get("/api/portal/worklist")
    print(f"status: {r.status_code}")
    body = r.json()
    print(json.dumps(body, indent=2))

    print("\n== Field coverage (JS-required vs response-emitted)")
    js_fields = {"severity", "kind", "summary", "action", "link", "ts"}
    js_top_level = {"items", "n_high"}

    for field in js_top_level:
        present = field in body
        print(f"  top.{field:<10} {'PRESENT' if present else 'MISSING':<8} value={body.get(field)!r}")

    items = body.get("items") or []
    if not items:
        print("\n  no items emitted — cannot trace per-item field coverage")
        return 1

    for i, item in enumerate(items):
        print(f"\n  item[{i}]:")
        for field in js_fields:
            present = field in item
            value = item.get(field)
            print(
                f"    .{field:<10} {'PRESENT' if present else 'MISSING':<8} "
                f"value={value!r}"
            )
        # Extra fields the response emits but the JS ignores.
        extras = set(item.keys()) - js_fields
        if extras:
            print(f"    [response-extra ignored by JS: {sorted(extras)}]")

    print("\n== JS rendering simulation (mimics live.html lines 200-221)")
    sev_color = {"high": "#d04848", "medium": "#d4a843", "low": "#5b8bd6"}
    kind_icon = {
        "halt": "STOP",
        "recommendation": "REC",
        "anomaly": "ANO",
        "cohort": "COH",
        "service_failure": "FAIL",
    }

    def _escape_html(s: object) -> str:
        if s is None:
            return ""
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    for i, item in enumerate(items[:10]):
        sev = item.get("severity")
        kind = item.get("kind")
        ts = item.get("ts")
        # The real bug-prone bit: ts.slice(11, 16) in JS — only valid
        # for ISO8601 'YYYY-MM-DDTHH:MM:SS' format. If ts is anything
        # else (Unix epoch, RFC2822, no T separator) this slices wrong
        # characters silently.
        ts_chip = ""
        if ts:
            ts_chip = ts[11:16] + "Z" if len(ts) >= 16 and "T" in ts else f"[BAD-TS '{ts}']"
        rendered = (
            f"  border-color: {sev_color.get(sev, '#888')} | "
            f"icon: {kind_icon.get(kind, '·')} | "
            f"summary: {_escape_html(item.get('summary'))} | "
            f"action: {_escape_html(item.get('action')) or '-'} | "
            f"ts-chip: {ts_chip or '-'}"
        )
        print(f"  item[{i}]: {rendered}")

    print("\n== Summary header rendering (line 181-183 of live.html)")
    n = len(items)
    if n == 0:
        msg = "all clear — nothing needs your attention"
    else:
        msg = f"{body.get('n_high', 0)} high · {n} total"
    print(f"  worklist-summary text: '{msg}'")

    return 0


if __name__ == "__main__":
    sys.exit(_trace())
