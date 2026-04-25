"""Tests for ``scripts/polymarket_wallet_cluster.py``.

Strategy: build synthetic wallet profiles (3 archetypes), feed them to
the script with a mocked LLM client that returns scripted cluster
labels, and verify:
  - JSONL one row per wallet, anchored to actual wallet addr
  - top-N selection sorts by volume
  - sanitization rejects invalid cluster labels (model can't invent)
  - --write-config emits a TOML snippet only for proven-edge clusters
  - "no wallet data" path writes a placeholder + exits cleanly
  - malformed LLM output → parse_error row defaulting to 'noise'
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def cluster_mod():
    path = _SCRIPTS_DIR / "polymarket_wallet_cluster.py"
    spec = importlib.util.spec_from_file_location("polymarket_wallet_cluster", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["polymarket_wallet_cluster"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("polymarket_wallet_cluster", None)


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    """Returns scripted JSON keyed by wallet substring inside the prompt."""

    scripted: dict[str, str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        for key, resp in self.scripted.items():
            if key in content:
                return _FakeResponse(content=[_FakeTextBlock(text=resp)])
        return _FakeResponse(
            content=[_FakeTextBlock(text='{"primary_cluster": "noise"}')]
        )


class _FakeClient:
    def __init__(self, scripted: dict[str, str]) -> None:
        self.messages = _FakeMessagesProxy(scripted=scripted)


def _synthetic_profiles() -> list[dict[str, Any]]:
    """Three archetypal wallets:
    - 0xPATIENT: high win rate, long holds, large size  → patient_value
    - 0xMM:     ~50% win rate, sub-second hold, tiny size → market_maker
    - 0xYOLO:   medium win rate, large size, low domain HHI → yolo
    """
    return [
        {
            "wallet": "0xPATIENT",
            "total_trades": 80,
            "win_rate": 0.62,
            "avg_holding_period_hours": 48.0,
            "trade_frequency_per_day": 2.0,
            "avg_trade_size_usd": 5000.0,
            "domain_concentration": 0.7,
            "top_domains": ["politics-2024", "fed-rate-decision"],
            "max_consecutive_wins": 8,
            "max_consecutive_losses": 2,
            "edge_consistency": 0.05,
            "first_trade_ts": "2026-03-25T00:00:00Z",
            "last_trade_ts": "2026-04-23T00:00:00Z",
            "profiled_at": "2026-04-24T00:00:00Z",
        },
        {
            "wallet": "0xMM",
            "total_trades": 9000,
            "win_rate": 0.51,
            "avg_holding_period_hours": 0.05,
            "trade_frequency_per_day": 300.0,
            "avg_trade_size_usd": 25.0,
            "domain_concentration": 0.4,
            "top_domains": ["sports", "crypto-prices"],
            "max_consecutive_wins": 12,
            "max_consecutive_losses": 11,
            "edge_consistency": 0.02,
            "first_trade_ts": "2026-03-25T00:00:00Z",
            "last_trade_ts": "2026-04-23T00:00:00Z",
            "profiled_at": "2026-04-24T00:00:00Z",
        },
        {
            "wallet": "0xYOLO",
            "total_trades": 25,
            "win_rate": 0.40,
            "avg_holding_period_hours": 6.0,
            "trade_frequency_per_day": 0.8,
            "avg_trade_size_usd": 8000.0,
            "domain_concentration": 0.2,
            "top_domains": ["everything"],
            "max_consecutive_wins": 3,
            "max_consecutive_losses": 6,
            "edge_consistency": 0.20,
            "first_trade_ts": "2026-03-25T00:00:00Z",
            "last_trade_ts": "2026-04-23T00:00:00Z",
            "profiled_at": "2026-04-24T00:00:00Z",
        },
    ]


# ──────────────────────────────────────────────────────────────────────
# unit-level helpers
# ──────────────────────────────────────────────────────────────────────


def test_select_top_n_orders_by_volume(cluster_mod) -> None:
    profiles = _synthetic_profiles()
    top = cluster_mod._select_top_n(profiles, top_n=2)
    # 0xMM has 9000 * 25 = 225k; 0xYOLO has 25 * 8000 = 200k; 0xPATIENT
    # has 80 * 5000 = 400k → patient ranks first.
    addrs = [p["wallet"] for p in top]
    assert addrs[0] == "0xPATIENT"
    assert "0xMM" in addrs or "0xYOLO" in addrs
    assert len(top) == 2


def test_build_profile_dict_handles_missing_fields(cluster_mod) -> None:
    sparse = {"wallet": "0xSPARSE"}
    out = cluster_mod._build_profile_dict(sparse)
    assert out["wallet"] == "0xSPARSE"
    assert out["total_trades"] == 0
    assert out["win_rate"] == 0.0
    assert out["top_domains"] == "(none)"


def test_build_profile_dict_string_top_domains(cluster_mod) -> None:
    """top_domains may arrive as comma-joined string from parquet."""
    out = cluster_mod._build_profile_dict({"wallet": "0xX", "top_domains": "a,b,c,d"})
    # Top 3 only.
    assert out["top_domains"] == "a,b,c"


def test_sanitize_clusters_rejects_unknown_labels(cluster_mod) -> None:
    sane = cluster_mod._sanitize_clusters(["yolo", "made_up_cluster", "yolo", "insider"])
    # Drops invalid + dedupes.
    assert sane == ["yolo", "insider"]


def test_sanitize_clusters_handles_non_list(cluster_mod) -> None:
    assert cluster_mod._sanitize_clusters("not a list") == []
    assert cluster_mod._sanitize_clusters(None) == []


def test_load_profiles_from_jsonl(cluster_mod, tmp_path) -> None:
    profiles = _synthetic_profiles()
    p = tmp_path / "profiles.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in profiles), encoding="utf-8")
    loaded = cluster_mod._load_profiles(p)
    assert len(loaded) == 3
    assert loaded[0]["wallet"] == "0xPATIENT"


def test_load_profiles_missing_file(cluster_mod, tmp_path) -> None:
    out = cluster_mod._load_profiles(tmp_path / "nonexistent.jsonl")
    assert out == []


# ──────────────────────────────────────────────────────────────────────
# end-to-end (mocked LLM)
# ──────────────────────────────────────────────────────────────────────


def test_run_no_data_writes_placeholder(cluster_mod, tmp_path) -> None:
    """No wallet profiles → placeholder + exit 0 (no LLM call)."""
    out_dir = tmp_path / "reports"
    fake = _FakeClient({})
    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "missing.parquet",
        top_n=10,
        output_dir=out_dir,
        client=fake,
        profiles_loader=lambda _p: [],
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["wallet_addr"] == "__meta__"
    assert rows[0]["primary_cluster"] == "noise"
    assert fake.messages.calls == []


def test_run_classifies_three_archetypes(cluster_mod, tmp_path) -> None:
    """Each scripted wallet → expected cluster + valid JSONL row."""
    out_dir = tmp_path / "reports"
    profiles = _synthetic_profiles()

    scripted = {
        "0xPATIENT": json.dumps(
            {
                "wallet_addr": "0xPATIENT",
                "primary_cluster": "patient_value",
                "secondary_clusters": ["insider"],
                "confidence_0_100": 78,
                "rationale": "long holds, win rate 62%, niche markets",
            }
        ),
        "0xMM": json.dumps(
            {
                "wallet_addr": "0xMM",
                "primary_cluster": "market_maker",
                "secondary_clusters": [],
                "confidence_0_100": 90,
                "rationale": "300 trades/day, sub-second holds, near-50% win",
            }
        ),
        "0xYOLO": json.dumps(
            {
                "wallet_addr": "0xYOLO",
                "primary_cluster": "yolo",
                "secondary_clusters": ["noise"],
                "confidence_0_100": 65,
                "rationale": "large size, low HHI, sub-50% win rate",
            }
        ),
    }

    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "irrelevant.parquet",
        top_n=10,
        output_dir=out_dir,
        client=_FakeClient(scripted),
        profiles_loader=lambda _p: profiles,
    )

    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 3
    by_addr = {r["wallet_addr"]: r for r in rows}
    assert by_addr["0xPATIENT"]["primary_cluster"] == "patient_value"
    assert by_addr["0xPATIENT"]["secondary_clusters"] == ["insider"]
    assert by_addr["0xMM"]["primary_cluster"] == "market_maker"
    assert by_addr["0xYOLO"]["primary_cluster"] == "yolo"
    # Confidence is clamped to 0-100.
    assert all(0 <= r["confidence_0_100"] <= 100 for r in rows)


def test_run_clamps_invalid_cluster_label(cluster_mod, tmp_path) -> None:
    """Model invents a label → falls back to 'noise' (fail closed)."""
    out_dir = tmp_path / "reports"
    profiles = [_synthetic_profiles()[0]]
    scripted = {
        "0xPATIENT": json.dumps(
            {
                "wallet_addr": "0xPATIENT",
                "primary_cluster": "lunar_warlord",  # not in taxonomy
                "secondary_clusters": ["definitely_not_real", "yolo"],
                "confidence_0_100": 99,
                "rationale": "model went rogue",
            }
        )
    }
    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "x",
        top_n=1,
        output_dir=out_dir,
        client=_FakeClient(scripted),
        profiles_loader=lambda _p: profiles,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["primary_cluster"] == "noise"
    # Sanitization keeps only valid entries.
    assert rows[0]["secondary_clusters"] == ["yolo"]


def test_run_handles_unparseable_llm_output(cluster_mod, tmp_path) -> None:
    """Malformed JSON → row flagged with parse_error, primary 'noise'."""
    out_dir = tmp_path / "reports"
    profiles = [_synthetic_profiles()[0]]
    scripted = {"0xPATIENT": "definitely not json"}
    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "x",
        top_n=1,
        output_dir=out_dir,
        client=_FakeClient(scripted),
        profiles_loader=lambda _p: profiles,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0].get("parse_error") is True
    assert rows[0]["primary_cluster"] == "noise"
    assert rows[0]["confidence_0_100"] == 0


def test_run_clamps_confidence_out_of_range(cluster_mod, tmp_path) -> None:
    out_dir = tmp_path / "reports"
    profiles = [_synthetic_profiles()[0]]
    scripted = {
        "0xPATIENT": json.dumps(
            {
                "wallet_addr": "0xPATIENT",
                "primary_cluster": "patient_value",
                "secondary_clusters": [],
                "confidence_0_100": 9999,
                "rationale": "huge",
            }
        )
    }
    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "x",
        top_n=1,
        output_dir=out_dir,
        client=_FakeClient(scripted),
        profiles_loader=lambda _p: profiles,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["confidence_0_100"] == 100


def test_write_config_emits_proven_edge_only(cluster_mod, tmp_path) -> None:
    """Cluster with median win_rate >= 0.55 + >= 5 members → TOML written."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # Build 5 patient_value wallets with high win rate, plus 5 yolo wallets
    # with low win rate (should be filtered out), plus 1 lone insider.
    profiles: list[dict[str, Any]] = []
    cluster_rows: list[dict[str, Any]] = []
    for i in range(5):
        addr = f"0xPATIENT{i}"
        profiles.append(
            {
                "wallet": addr,
                "total_trades": 50,
                "win_rate": 0.60 + i * 0.01,
                "avg_holding_period_hours": 24.0,
                "trade_frequency_per_day": 1.0,
                "avg_trade_size_usd": 1000.0,
                "domain_concentration": 0.6,
                "top_domains": [],
                "max_consecutive_wins": 5,
                "max_consecutive_losses": 1,
                "edge_consistency": 0.05,
                "first_trade_ts": "x",
                "last_trade_ts": "x",
                "profiled_at": "x",
            }
        )
        cluster_rows.append(
            {
                "wallet_addr": addr,
                "primary_cluster": "patient_value",
                "secondary_clusters": [],
                "confidence_0_100": 80,
                "rationale": "ok",
            }
        )
    for i in range(5):
        addr = f"0xYOLO{i}"
        profiles.append(
            {
                "wallet": addr,
                "total_trades": 50,
                "win_rate": 0.40,
                "avg_holding_period_hours": 1.0,
                "trade_frequency_per_day": 5.0,
                "avg_trade_size_usd": 200.0,
                "domain_concentration": 0.2,
                "top_domains": [],
                "max_consecutive_wins": 3,
                "max_consecutive_losses": 6,
                "edge_consistency": 0.20,
                "first_trade_ts": "x",
                "last_trade_ts": "x",
                "profiled_at": "x",
            }
        )
        cluster_rows.append(
            {
                "wallet_addr": addr,
                "primary_cluster": "yolo",
                "secondary_clusters": [],
                "confidence_0_100": 70,
                "rationale": "yolo",
            }
        )
    profiles.append(
        {
            "wallet": "0xLONEINSIDER",
            "total_trades": 10,
            "win_rate": 0.95,
            "avg_holding_period_hours": 1.0,
            "trade_frequency_per_day": 0.3,
            "avg_trade_size_usd": 10000.0,
            "domain_concentration": 0.9,
            "top_domains": [],
            "max_consecutive_wins": 8,
            "max_consecutive_losses": 0,
            "edge_consistency": 0.02,
            "first_trade_ts": "x",
            "last_trade_ts": "x",
            "profiled_at": "x",
        }
    )
    cluster_rows.append(
        {
            "wallet_addr": "0xLONEINSIDER",
            "primary_cluster": "insider",
            "secondary_clusters": [],
            "confidence_0_100": 95,
            "rationale": "rare edge",
        }
    )

    profile_lookup = {p["wallet"]: p for p in profiles}
    written = cluster_mod._maybe_write_config(
        cluster_rows, profile_lookup, out_dir, min_members=5, min_median_win_rate=0.55
    )
    assert written is not None and written.exists()
    body = written.read_text(encoding="utf-8")
    # Patient cluster qualifies, yolo doesn't (below win-rate floor),
    # lone insider doesn't (below member-count floor).
    assert "[clusters.patient_value]" in body
    assert "[clusters.yolo]" not in body
    assert "[clusters.insider]" not in body
    # Weight is in the soft IR-style range.
    assert "weight = " in body


def test_write_config_skipped_when_no_qualifying_clusters(cluster_mod, tmp_path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    cluster_rows = [
        {
            "wallet_addr": "0xLOWQ",
            "primary_cluster": "yolo",
            "secondary_clusters": [],
            "confidence_0_100": 50,
            "rationale": "x",
        }
    ]
    profile_lookup = {"0xLOWQ": {"wallet": "0xLOWQ", "win_rate": 0.4}}
    written = cluster_mod._maybe_write_config(cluster_rows, profile_lookup, out_dir)
    assert written is None
    assert not (out_dir / "wallet_cluster_weights.toml").exists()


def test_run_with_write_config_end_to_end(cluster_mod, tmp_path) -> None:
    """Full pipeline including TOML emit when --write-config is on."""
    out_dir = tmp_path / "out"
    profiles: list[dict[str, Any]] = []
    scripted: dict[str, str] = {}
    for i in range(5):
        addr = f"0xWIN{i}"
        profiles.append(
            {
                "wallet": addr,
                "total_trades": 50,
                "win_rate": 0.65,
                "avg_holding_period_hours": 24.0,
                "trade_frequency_per_day": 1.0,
                "avg_trade_size_usd": 1000.0,
                "domain_concentration": 0.6,
                "top_domains": [],
                "max_consecutive_wins": 5,
                "max_consecutive_losses": 1,
                "edge_consistency": 0.05,
                "first_trade_ts": "x",
                "last_trade_ts": "x",
                "profiled_at": "x",
            }
        )
        scripted[addr] = json.dumps(
            {
                "wallet_addr": addr,
                "primary_cluster": "patient_value",
                "secondary_clusters": [],
                "confidence_0_100": 80,
                "rationale": "ok",
            }
        )
    out = cluster_mod.run_wallet_cluster(
        profiles_path=tmp_path / "x",
        top_n=10,
        output_dir=out_dir,
        write_config=True,
        client=_FakeClient(scripted),
        profiles_loader=lambda _p: profiles,
    )
    assert out.exists()
    cfg = out_dir / "wallet_cluster_weights.toml"
    assert cfg.exists()
    body = cfg.read_text(encoding="utf-8")
    assert "[clusters.patient_value]" in body
    assert "member_count = 5" in body
