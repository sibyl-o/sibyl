"""Tests for ``scripts/strategy_debate_league.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def debate_mod():
    path = _SCRIPTS_DIR / "strategy_debate_league.py"
    spec = importlib.util.spec_from_file_location("strategy_debate_league", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["strategy_debate_league"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("strategy_debate_league", None)


# ---------------------------------------------------------------------------
# Fake LLM client
# ---------------------------------------------------------------------------


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _ScriptedMessages:
    """Returns successive scripted responses from a queue.

    The debate flow makes calls in order PRO, CON, JUDGE per fill, so a
    plain FIFO list is enough.
    """

    queue: list[str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        if not self.queue:
            return _FakeResponse(content=[_FakeTextBlock(text="")])
        text = self.queue.pop(0)
        return _FakeResponse(content=[_FakeTextBlock(text=text)])


class _FakeClient:
    def __init__(self, queue: list[str]) -> None:
        self.messages = _ScriptedMessages(queue=list(queue))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_paper_state(dir_: Path, domain: str, state: dict) -> Path:
    path = dir_ / f"paper_{domain}_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Unit-level helpers
# ---------------------------------------------------------------------------


def test_extract_fills_windowing(debate_mod) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    within = (now - timedelta(hours=4)).isoformat()
    outside = (now - timedelta(hours=48)).isoformat()
    state = {
        "fills": [
            {"order_id": "in-window", "ts": within, "qty": 5},
            {"order_id": "old", "ts": outside, "qty": 3},
        ],
    }
    fills = debate_mod._extract_fills_from_state(
        state, domain="mlb", since=now - timedelta(hours=24)
    )
    assert len(fills) == 1
    assert fills[0]["order_id"] == "in-window"
    assert fills[0]["_domain"] == "mlb"
    assert fills[0]["_source"] == "paper_state"


def test_extract_fills_from_rec_queue_only_filled(debate_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    rec_dir = tmp_path / "rec_queue"
    rec_dir.mkdir()
    snapshot = rec_dir / "recommendations.jsonl"
    rows = [
        {
            "request_id": "r1",
            "status": "pending",
            "updated_at": (now - timedelta(hours=2)).isoformat(),
            "strategy": "festina",
        },
        {
            "request_id": "r1",
            "status": "filled",
            "updated_at": (now - timedelta(hours=1)).isoformat(),
            "strategy": "festina",
            "ticker": "AAPL",
        },
        {
            "request_id": "r2",
            "status": "rejected",
            "updated_at": (now - timedelta(hours=1)).isoformat(),
            "strategy": "festina",
        },
        {
            "request_id": "r3",
            "status": "filled",
            "updated_at": (now - timedelta(hours=72)).isoformat(),
            "strategy": "festina",
        },
    ]
    snapshot.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    out = debate_mod._extract_fills_from_rec_queue(rec_dir, since=now - timedelta(hours=24))
    assert len(out) == 1
    assert out[0]["request_id"] == "r1"
    assert out[0]["fill_id"] == "r1"
    assert out[0]["_source"] == "rec_queue"


def test_extract_json_handles_fenced_and_prose(debate_mod) -> None:
    fenced = '```json\n{"winner": "PRO", "pro_strength": 80}\n```'
    assert debate_mod._extract_json(fenced) == {"winner": "PRO", "pro_strength": 80}

    prose = 'Here is my answer: {"winner": "CON", "pro_strength": 10}.'
    assert debate_mod._extract_json(prose) == {"winner": "CON", "pro_strength": 10}

    assert debate_mod._extract_json("not json at all") is None


def test_coerce_judge_fills_defaults(debate_mod) -> None:
    out = debate_mod._coerce_judge(None, fill_id="abc")
    assert out["fill_id"] == "abc"
    assert out["winner"] == "TIE"
    assert out["pro_strength"] == 0

    out2 = debate_mod._coerce_judge(
        {
            "fill_id": "xyz",
            "winner": "pro",
            "pro_strength": "92",
            "con_strength": 30,
            "would_repeat_score": 200,  # clamped
            "rationale": "the data was clean",
            "blind_spots": ["staleness", "size"],
        },
        fill_id="abc",
    )
    assert out2["fill_id"] == "xyz"
    assert out2["winner"] == "PRO"
    assert out2["pro_strength"] == 92
    assert out2["con_strength"] == 30
    assert out2["would_repeat_score"] == 100  # clamp
    assert "staleness" in out2["blind_spots"]


# ---------------------------------------------------------------------------
# End-to-end (mocked LLM)
# ---------------------------------------------------------------------------


def test_run_strategy_debate_no_fills_writes_placeholder(debate_mod, tmp_path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    rec = tmp_path / "rec"
    out = debate_mod.run_strategy_debate(
        paper_dir=paper,
        rec_dir=rec,
        output_dir=tmp_path / "reports",
        hours=24,
        client=_FakeClient([]),
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 1
    assert rows[0].get("_meta") is True
    assert "no fills" in rows[0]["note"]


def test_run_strategy_debate_happy_path(debate_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    recent_ts = (now - timedelta(hours=2)).isoformat()
    _write_paper_state(
        paper,
        "mlb",
        {
            "fills": [
                {
                    "order_id": "abc123",
                    "ts": recent_ts,
                    "side": "buy",
                    "qty": 5,
                    "price_cents": 42,
                    "signal_features": {"glicko_diff": 12.5},
                },
            ]
        },
    )

    judge_payload = json.dumps(
        {
            "fill_id": "abc123",
            "winner": "PRO",
            "pro_strength": 80,
            "con_strength": 50,
            "would_repeat_score": 75,
            "rationale": "Signal was strong and price was right",
            "blind_spots": ["correlated bet"],
        }
    )
    queue = [
        "PRO: the trade was correct because the model edge was 12c.",
        "CON: the trade ignored stale book data.",
        judge_payload,
    ]
    client = _FakeClient(queue)
    out = debate_mod.run_strategy_debate(
        paper_dir=paper,
        rec_dir=tmp_path / "rec",
        output_dir=tmp_path / "reports",
        hours=24,
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 1
    row = rows[0]
    # Schema: top-level fields exist and judge verdict is structured.
    assert row["fill_id"] == "abc123"
    assert row["domain"] == "mlb"
    assert row["pro"]["text"].startswith("PRO:")
    assert row["con"]["text"].startswith("CON:")
    assert row["judge"]["verdict"]["winner"] == "PRO"
    assert row["judge"]["verdict"]["pro_strength"] == 80
    assert row["judge"]["verdict"]["would_repeat_score"] == 75
    assert "correlated bet" in row["judge"]["verdict"]["blind_spots"]
    assert row["judge"]["parse_error"] is False
    # Three calls were made: PRO, CON, JUDGE.
    assert len(client.messages.calls) == 3
    # Verify each turn used a fresh, single-message context (no shared history).
    for call in client.messages.calls:
        assert len(call["messages"]) == 1
    # Verify the system prompts are distinct (PRO vs CON vs JUDGE).
    systems = [c.get("system") for c in client.messages.calls]
    assert len({s for s in systems if s}) == 3


def test_run_strategy_debate_judge_parse_error(debate_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    recent_ts = (now - timedelta(hours=1)).isoformat()
    _write_paper_state(
        paper,
        "x",
        {"fills": [{"order_id": "1", "ts": recent_ts}]},
    )
    queue = ["pro text", "con text", "this is not JSON at all"]
    client = _FakeClient(queue)
    out = debate_mod.run_strategy_debate(
        paper_dir=paper,
        rec_dir=tmp_path / "rec",
        output_dir=tmp_path / "reports",
        hours=24,
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 1
    row = rows[0]
    assert row["judge"]["parse_error"] is True
    assert row["judge"]["verdict"]["winner"] == "TIE"
    assert row["judge"]["verdict"]["pro_strength"] == 0


def test_run_strategy_debate_paper_and_rec_combined(debate_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    recent_ts = (now - timedelta(hours=2)).isoformat()
    _write_paper_state(
        paper,
        "nhl",
        {"fills": [{"order_id": "p1", "ts": recent_ts}]},
    )

    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    (rec_dir / "queue.jsonl").write_text(
        json.dumps(
            {
                "request_id": "rec-festina-1",
                "status": "filled",
                "updated_at": recent_ts,
                "strategy": "festina",
                "ticker": "AAPL",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 6 responses: 2 fills * 3 turns each.
    judge = json.dumps(
        {"winner": "TIE", "pro_strength": 50, "con_strength": 50, "would_repeat_score": 50}
    )
    queue = ["pro1", "con1", judge, "pro2", "con2", judge]
    client = _FakeClient(queue)
    out = debate_mod.run_strategy_debate(
        paper_dir=paper,
        rec_dir=rec_dir,
        output_dir=tmp_path / "reports",
        hours=24,
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 2
    sources = {r.get("_source") for r in rows}
    assert sources == {"paper_state", "rec_queue"}
    assert len(client.messages.calls) == 6


def test_run_strategy_debate_max_fills_truncates_to_newest(debate_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    fills = [
        {
            "order_id": f"f{i}",
            "ts": (now - timedelta(hours=23 - i)).isoformat(),
        }
        for i in range(5)
    ]
    _write_paper_state(paper, "mlb", {"fills": fills})

    judge = json.dumps(
        {"winner": "TIE", "pro_strength": 0, "con_strength": 0, "would_repeat_score": 0}
    )
    # 2 fills * 3 turns each = 6 responses needed.
    client = _FakeClient(["p", "c", judge, "p", "c", judge])
    out = debate_mod.run_strategy_debate(
        paper_dir=paper,
        rec_dir=tmp_path / "rec",
        output_dir=tmp_path / "reports",
        hours=24,
        max_fills=2,
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 2
    # Newest first — order_ids f4 and f3 (largest indices have latest timestamps).
    seen = {r["fill_id"] for r in rows}
    assert seen == {"f4", "f3"}
