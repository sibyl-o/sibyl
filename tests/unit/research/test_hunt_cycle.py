"""hunt_cycle: the DRY generator -> validate -> kill query -> red team -> adjudicate cycle.

Offline: every LLM and panel call is a Fake or a Recorded fixture, the Live backends are
driven with an injected client factory / subprocess runner, and the packet is a tiny real
one (``hunt_packets.write_packet`` + a real ``TrainSandbox`` file). Nothing here touches a
DB, a network or a model.

The cycle test (``test_cycle_*``) builds one five-spec batch whose specs each end at a
different stage:

- G1 ``wx-survivor``: valid, kill query does not kill, its red-team kill is REFUTED (and a
  second CONFIRMED ruling on it quotes a line that is not in the result, so it is
  downgraded): survives to the report;
- G2 ``wx-confirmed``: valid, killed by a CONFIRMED objection;
- G3 ``wx-uncited``: an uncited number (V1) voids it;
- G4 ``wx-graveyard``: its fingerprint is already in the graveyard (V2);
- G5 ``wx-killed``: its own kill query returns ``killed = 1``.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_rules, hunt_weather
from sibyl.research import hunt_cycle as hc
from sibyl.research import hunt_packets as hp
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_packets import SEED_PATH, GraveyardIndex
from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox

TE = "2026-10-11"
AS_OF = "2026-10-12T06:00:00Z"
WEEK = "2026-W42"
LABELS = ("Gemini", "OpenAI", "Grok", "DeepSeek", "GLM", "Kimi", "Mistral")


# ── the fixture packet ────────────────────────────────────────────────────────


def _fact_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "series": "*ALL", "side": "YES", "band": "85-95", "ttc": "*ALL",
        "n_quotes": 120, "n_tickers": 40, "n_clusters": 30, "n_two_sided": 118,
        "sp_p10": 1, "sp_p50": 2, "sp_p90": 4, "age_p10": 5, "age_p50": 40, "age_p90": 300,
        "fee1_p50": 1, "fee10_pc_p50": 0.4, "n_settled_quotes": 120, "n_settled_tickers": 40,
        "side_win_rate_q": 0.91, "mean_px_settled": 89.5, "max_cluster_date": "2026-10-10",
    }  # fmt: skip
    row.update(over)
    return row


def _term_row() -> dict[str, Any]:
    return {
        "series": "KXHIGHCHI", "n": 28, "td_first": "2026-08-14", "td_last": "2026-10-10",
        "ex_ticker": "KXHIGHCHI-26AUG14-B70.5", "geom": "between", "src": "TWC",
        "station_code": "CLIMDW", "template": "between #-#", "example_text": "between 70-71",
    }  # fmt: skip


#: The real weather sandbox schema (hunt_weather.QUOTE_COLUMNS), so the TRAIN check builds
#: the harness's own weather view from the fixture.
QUOTE_COLUMNS = (
    ("prediction_id", "TEXT"), ("ticker", "TEXT"), ("event_ticker", "TEXT"),
    ("series", "TEXT"), ("target_date", "TEXT"), ("predicted_at", "TEXT"),
    ("quote_observed_at", "TEXT"), ("yes_bid", "INTEGER"), ("yes_ask", "INTEGER"),
    ("quote_age_s", "INTEGER"), ("ttc_h", "REAL"), ("cluster_key", "TEXT"),
)  # fmt: skip
VERDICT_COLUMNS = (
    ("ticker", "TEXT"), ("event_ticker", "TEXT"), ("series", "TEXT"), ("target_date", "TEXT"),
    ("venue_result", "TEXT"),
)  # fmt: skip
SEEN = "2026-10-04T06:00:00+00:00"
#: Four KXHIGHCHI quotes outside the catalog band (ttc_h 10): the rows Q_ROWS counts.
CHI = [
    ("KXHIGHCHI-26OCT05-B70.5", 86, 88, 30), ("KXHIGHCHI-26OCT05-B72.5", 89, 91, 45),
    ("KXHIGHCHI-26OCT05-B74.5", 12, 14, 60), ("KXHIGHCHI-26OCT05-T76", 87, 89, 90),
]  # fmt: skip
#: The catalog band's population: one two-sided YES quote at 48/50c, ttc_h 30, in each of
#: 60 events (all on one target date), so a kill query counts n_rows = n_units = 60 and the
#: rule's TRAIN fills are exactly those 60 rows over 60 clusters.
N_BAND = 60
BAND_TICKERS = [f"KXHIGHX{i:02d}-26OCT05-B70.5" for i in range(N_BAND)]
QUOTES = [
    (f"p{k}", t, t.rsplit("-", 1)[0], "KXHIGHCHI", "2026-10-05", SEEN, SEEN, bid, ask, age, 10.0,
     t.rsplit("-", 1)[0])
    for k, (t, bid, ask, age) in enumerate(CHI)
] + [
    (f"q{i}", t, t.rsplit("-", 1)[0], t.split("-")[0], "2026-10-05", SEEN, SEEN, 48, 50, 20, 30.0,
     t.rsplit("-", 1)[0])
    for i, t in enumerate(BAND_TICKERS)
]  # fmt: skip
#: 40 of the 60 band tickers settle YES: R_train = (40 x 47 - 20 x 53) / 60 c (ask 50, fee
#: 2, slippage 1) > 0.
VERDICTS = [
    (t, t.rsplit("-", 1)[0], t.split("-")[0], "2026-10-05", "yes" if i < 40 else "no")
    for i, t in enumerate(BAND_TICKERS)
]  # fmt: skip
#: The catalog rule every fixture spec names, and its parameters (the G1 shape).
RULE_REF = "sibyl.research.hunt_rules:band_ttc_side"
BAND_PARAMS = {
    "side": "YES", "ask_lo_c": 41, "ask_hi_c": 60, "ttc_lo_h": 24, "ttc_hi_h": 48,
    "require_two_sided": True,
}  # fmt: skip
VCOLS = ", ".join(f"{n} {t}" for n, t in VERDICT_COLUMNS)
BAND_WHERE = (
    "yes_ask BETWEEN 41 AND 60 AND ttc_h >= 24 AND ttc_h < 48 "
    "AND yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid"
)


def build_packet(
    root: Path,
    *,
    week: str = WEEK,
    train_end: str = TE,
    quotes: list[tuple[Any, ...]] | None = None,
    partition: dict[str, Any] | None = None,
    charged: tuple[str, ...] = (),
) -> Path:
    """A one-domain weather packet with a real TRAIN sandbox file; returns its dir.
    ``quotes`` replace :data:`QUOTES` (another cluster key); ``partition`` is the data card's
    ``cluster_partition``."""
    facts = hp.build_facts(
        "weather", week, [_fact_row(), _fact_row(side="NO")], train_end=train_end
    )
    terms = hp.build_terms("weather", week, [_term_row()], train_end=train_end)
    cards = {
        "data_card": hp.data_card("weather", week, train_end, AS_OF, facts, coverage=[], inputs={}),
        "terms_card": hp.terms_card("weather", week, train_end, AS_OF, terms),
        "anomalies": hp.anomalies_card("weather", week, train_end, AS_OF, []),
        "graveyard": hp.graveyard_digest(
            GraveyardIndex.load(SEED_PATH, charged=charged), "weather"
        ),
    }
    root.mkdir(parents=True, exist_ok=True)
    sb_file = root / "train.build.sqlite"
    manifest = TrainSandbox.build(
        sb_file,
        [
            SandboxTable("wx_quotes", QUOTE_COLUMNS, QUOTES if quotes is None else quotes),
            SandboxTable("wx_verdicts", VERDICT_COLUMNS, VERDICTS),
        ],
    )
    if partition is not None:
        cards["data_card"]["cluster_partition"] = partition
    d = root / week / "weather"
    hp.write_packet(
        d,
        domain="weather",
        week=week,
        train_end=train_end,
        as_of=AS_OF,
        cards=cards,
        sandbox=manifest,
        sql_sha256={"wx_facts.sql": "f" * 64},
        build_meta={"built_at_utc": "2026-10-12T06:01:00Z", "host": "fixture"},
        sandbox_file=sb_file,
    )
    return d


# ── the fixture batch ─────────────────────────────────────────────────────────

Q_REFUTE = "SELECT count(*) AS n FROM wx_quotes WHERE quote_age_s > 600"
Q_CONFIRM = "SELECT 'dates' AS what, count(DISTINCT target_date) AS n FROM wx_quotes"
Q_ROWS = "SELECT 'rows' AS what, count(*) AS n FROM wx_quotes WHERE series = 'KXHIGHCHI'"
#: Every kill query reports its population's clusters (audit #10) and rows (the population
#: gate): over the catalog band, the fixture's 60 and 60.
N_UNITS = "count(DISTINCT cluster_key) AS n_units, count(*) AS n_rows"
KQ_SURVIVE = (
    f"SELECT CASE WHEN count(*) = 0 THEN 1 ELSE 0 END AS killed, {N_UNITS} "
    f"FROM wx_quotes WHERE {BAND_WHERE}"
)
KQ_KILL = (
    f"SELECT CASE WHEN max(yes_ask) < 95 THEN 1 ELSE 0 END AS killed, {N_UNITS} "
    f"FROM wx_quotes WHERE {BAND_WHERE}"
)

MECH = {
    "wx-survivor": "A stale maker quote on the certain side survives our latency (P001).",
    "wx-confirmed": "Thin cells lag the liquid cells of the same event (P002).",
    "wx-uncited": "A quote survives 40 seconds after the report.",
    "wx-graveyard": "Settlement source mismatch between station and city (T001).",
    "wx-killed": "Certain cells trade at 95 or above (P001).",
}


def spec(name: str, *, logic: str, kill_query: str = KQ_SURVIVE) -> dict[str, Any]:
    """A spec that passes every hunt_spec rule (cf. test_hunt_spec._spec)."""
    return {
        "spec_version": "hunt-spec-1",
        "name": name,
        "rank": 1,
        "lens": "microstructure",
        "domain": "weather",
        "venue_series": ["KXHIGHCHI"],
        "venue_terms_checked": ["T001"],
        "population": {"view": "wx_quotes", "filter": "age_s <= 120"},
        # weather's canonical decision_time and fill (PLAN §20; hunt.decision_time_problems)
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "signal": {
            "kind": "rule_ref",
            "rule_ref": RULE_REF,
            "params": dict(BAND_PARAMS),
            "logic": logic,
        },  # fmt: skip
        "trade_rule": {
            "size": 1,
            "fee": "kalshi_fee_cents(ask,size)",
            "slippage_c": 1,
            "fill_mode": "size_unverified",
            "legs": [{"side": "rule", "price": "ask"}],
            "exit": "settlement",
        },
        "unit": {"stat": "ratio_per_contract", "cluster": "cluster_key"},
        "bar": {"name": "venue-net-v1", "test": "bootstrap_t", "lb_gt_c": 0.0},
        "target_effect_c": 2.0,
        "calibration": {"price_band": [40, 60], "rho": 0.0, "trades_per_cluster": 1},
        "detectable_effect": [
            {
                "n_clusters": 60,
                "sd_c": 4.2,
                "alpha": 0.0304,
                "n_for_target": 55,
                "date_reached": "2026-11-30",
                "decidable": True,
            }
        ],  # fmt: skip
        "mechanism": MECH[name],
        "counterparty": "A resting maker.",
        "why_not_arbitraged": "Bots compete; survival is short.",
        "second_cell_prediction": "Same sign on the less cells.",
        "falsifier": "Median survival below our latency (P002).",
        "numbers": [{"value": 40, "cite": "P001"}],
        "kill_query": kill_query,
        "provenance": {
            "generator": "fixture",
            "inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}],
        },
    }


def batch_specs() -> list[dict[str, Any]]:
    return [
        spec("wx-survivor", logic="running max >= floor + 2"),
        spec("wx-confirmed", logic="thin cell deviates from the liquid curve"),
        spec("wx-uncited", logic="survival after report"),
        spec("wx-graveyard", logic="station vs centroid"),
        spec("wx-killed", logic="certain cell at 95", kill_query=KQ_KILL),
    ]


def generator_text(specs: list[dict[str, Any]] | None = None) -> str:
    body = json.dumps({"specs": batch_specs() if specs is None else specs}, indent=1)
    return f"Here are my specs.\n\n```json\n{body}\n```\n"


def graveyard_extra(tmp: Path) -> Path:
    """A prior run's graveyard row holding G4's exact fingerprint (a different mechanism,
    so only the exact-fingerprint refusal fires)."""
    fp = hs.spec_fingerprint(batch_specs()[3])
    p = tmp / "prior_graveyard.jsonl"
    row = {
        "id": "prior-run:G9", "domain": "weather", "mechanism": "an older phrasing",
        "fingerprint": fp, "outcome": "NON_PASS", "stage": "kill_query",
    }  # fmt: skip
    p.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return p


def _labels_by_name(req: hc.ConsultRequest) -> dict[str, str]:
    ctx = json.loads(req.context)
    out: dict[str, str] = {}
    for item in ctx["specs"]:
        for name, mech in MECH.items():
            if item["spec"]["mechanism"] == mech:
                out[name] = item["label"]
    return out


def _fence(obj: Any) -> str:
    return f"Objections follow.\n```json\n{json.dumps(obj)}\n```\n"


def make_legs(req: hc.ConsultRequest) -> dict[str, str]:
    lab = _labels_by_name(req)
    s1, s2 = lab["wx-survivor"], lab["wx-confirmed"]

    def obj(label: str, *, kill: bool = True, code: str = "OTHER", q: str | None = None) -> dict:
        return {
            "spec": label, "kill": kill, "reason_code": code, "citation": "P001",
            "confirming_query": q, "confidence": 0.6,
        }  # fmt: skip

    return {
        "Gemini": _fence(
            {
                "objections": [
                    obj(s1, code="LOOKAHEAD", q=Q_REFUTE),
                    obj(s2, code="DEPENDENCE", q=Q_CONFIRM),
                ]
            }
        ),
        "OpenAI": _fence({"objections": [obj(s2, code="DEPENDENCE", q=Q_CONFIRM)]}),
        "Grok": "[ERROR] Grok raised: ReadTimeout('')",
        "DeepSeek": _fence({"objections": [obj(s1, code="VENUE_RULE", q=None)]}),
        "GLM": _fence({"objections": [obj(s1, kill=False, code="OTHER", q=Q_ROWS)]}),
        "Kimi": _fence({"objections": [obj(s1, code="ALREADY_ARBITRAGED", q=Q_ROWS)]}),
        "Mistral": _fence({"objections": [obj("S9", code="OTHER", q=Q_ROWS)]}),
    }


_BLOCK_RE = re.compile(
    r"=== OBJECTION (O\d+) ===\n.*?--- RESULT \(verbatim\) ---\n(.*?)\n=== END \1 ===",
    re.DOTALL,
)


def adjudicate_text(req: hc.LlmRequest) -> str:
    """CONFIRMED on the dates result, REFUTED on a zero count, and a CONFIRMED on the rows
    result that misquotes it (must be downgraded)."""
    rulings = []
    for oid, result in _BLOCK_RE.findall(req.prompt):
        lines = result.splitlines()
        if "dates | 1" in lines:
            rulings.append((oid, "CONFIRMED", "dates | 1"))
        elif "rows | 4" in lines:
            rulings.append((oid, "CONFIRMED", "rows | 5"))
        else:
            rulings.append((oid, "REFUTED", "0"))
    body = {
        "rulings": [
            {"objection_id": o, "label": lab, "quoted_result_line": q, "why": "fixture"}
            for o, lab, q in rulings
        ],
        "summary": {"confirmed": 0, "refuted": 0, "inconclusive": 0, "n": len(rulings)},
    }
    return f"```json\n{json.dumps(body)}\n```\n"


def run(
    tmp: Path,
    *,
    run_name: str = "2026-W42-c1",
    llm: Any = None,
    redteam: Any = None,
    gen: str | None = None,
    extra: bool = True,
    parent: str = "runs",
    graveyard_root: Path | None = None,
) -> tuple[hc.CycleResult, Any, Any]:
    packet = tmp / "packets" / WEEK / "weather"
    if not packet.exists():
        build_packet(tmp / "packets")
    llm = llm or hc.FakeHuntLLM(generate=gen or generator_text(), adjudicate=adjudicate_text)
    redteam = redteam or hc.FakeRedTeam(make_legs)
    result = hc.run_cycle(
        packet,
        tmp / parent / run_name,
        llm=llm,
        redteam=redteam,
        generator_model="fixture-gen",
        adjudicator_model="fixture-adj",
        graveyard_extra=[graveyard_extra(tmp)] if extra else [],
        graveyard_root=graveyard_root,
    )
    return result, llm, redteam


def _manifest(run_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (run_dir / "manifest.jsonl").read_text().splitlines()]


def _graveyard_rows(run_dir: Path) -> dict[str, dict[str, Any]]:
    rows = [json.loads(x) for x in (run_dir / "graveyard.jsonl").read_text().splitlines()]
    return {r["spec_name"]: r for r in rows}


# ── RunDir ────────────────────────────────────────────────────────────────────


def test_rundir_write_is_exclusive_readonly_fsynced_and_manifested(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    sha = rd.write("generate", "generate/reply.text.md", "héllo\n")
    p = tmp_path / "r" / "generate" / "reply.text.md"
    assert p.read_bytes() == "héllo\n".encode()
    assert sha == hashlib.sha256("héllo\n".encode()).hexdigest()
    assert p.stat().st_mode & 0o777 == 0o444
    (row,) = _manifest(tmp_path / "r")
    assert row["seq"] == 1 and row["stage"] == "generate"
    assert row["path"] == "generate/reply.text.md" and row["sha256"] == sha
    assert row["bytes"] == len("héllo\n".encode())
    with pytest.raises(FileExistsError):
        rd.write("generate", "generate/reply.text.md", "other")
    rd.write("kill", "kill/a.txt", "x")
    assert [r["seq"] for r in _manifest(tmp_path / "r")] == [1, 2]


def test_rundir_read_verifies_the_manifest_sha(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    rd.write("s", "a.txt", "original")
    assert rd.read("a.txt") == "original"
    p = tmp_path / "r" / "a.txt"
    p.chmod(0o644)
    p.write_text("tampered", encoding="utf-8")
    with pytest.raises(hc.RunDirIntegrityError):
        rd.read("a.txt")


def test_rundir_refuses_an_unmanifested_file_and_a_path_outside_it(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    (tmp_path / "r" / "stray.txt").write_text("x", encoding="utf-8")
    assert rd.exists("stray.txt")
    with pytest.raises(hc.RunDirIntegrityError):
        rd.read("stray.txt")
    with pytest.raises(ValueError):
        rd.write("s", "../escape.txt", "x")
    with pytest.raises(ValueError):
        rd.write("s", "/abs.txt", "x")


def test_rundir_ensure_resumes_identical_content_and_refuses_different(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    a = rd.ensure("s", "a.json", "{}\n")
    assert rd.ensure("s", "a.json", "{}\n") == a
    assert len(_manifest(tmp_path / "r")) == 1
    with pytest.raises(hc.RunDirIntegrityError):
        rd.ensure("s", "a.json", '{"x":1}\n')


# ── requests and backends ─────────────────────────────────────────────────────


def test_request_digests_cover_every_field() -> None:
    base = hc.LlmRequest(role="generator", model="m", system="s", prompt="p")
    assert base.digest() == hc.LlmRequest("generator", "m", "s", "p").digest()
    for change in (
        {"role": "adjudicator"}, {"model": "m2"}, {"system": "s2"}, {"prompt": "p2"},
    ):  # fmt: skip
        assert hc.LlmRequest(**{**base.to_json(), **change}).digest() != base.digest()
    c = hc.ConsultRequest(question="q", context="c")
    for change in (
        {"question": "q2"}, {"context": "c2"}, {"state_brief": "b"}, {"providers": "gemini"},
        {"reasoning_effort": "max"},
    ):  # fmt: skip
        assert hc.ConsultRequest(**{**c.to_json(), **change}).digest() != c.digest()
    assert (
        base.digest()
        == hashlib.sha256(
            json.dumps(base.to_json(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def test_recorded_llm_replays_by_digest_and_a_miss_raises(tmp_path: Path) -> None:
    req = hc.LlmRequest("generator", "m", "s", "p")
    hc.save_llm_fixture(tmp_path, req, "the reply")
    rec = hc.RecordedHuntLLM(tmp_path)
    assert rec.generate(req) == "the reply"
    with pytest.raises(hc.FixtureMiss):
        rec.generate(hc.LlmRequest("generator", "m", "s", "p changed"))
    with pytest.raises(hc.FixtureMiss):  # a generator fixture never answers an adjudicator
        rec.adjudicate(hc.LlmRequest("adjudicator", "m", "s", "p"))
    with pytest.raises(FileExistsError):  # fixtures are write-once
        hc.save_llm_fixture(tmp_path, req, "another reply")


def test_recorded_redteam_replays_by_digest_and_a_miss_raises(tmp_path: Path) -> None:
    req = hc.ConsultRequest(question="q", context="c")
    legs = {lab: f"{lab} says" for lab in LABELS}
    hc.save_consult_fixture(tmp_path, req, hc.ConsultResult(legs=legs, rendered="R"))
    got = hc.RecordedRedTeam(tmp_path).consult(req)
    assert dict(got.legs) == legs and got.rendered == "R"
    with pytest.raises(hc.FixtureMiss):
        hc.RecordedRedTeam(tmp_path).consult(hc.ConsultRequest(question="q", context="c2"))


def test_fakes_record_every_request() -> None:
    llm = hc.FakeHuntLLM(generate="G", adjudicate=lambda r: f"A:{r.prompt}")
    assert llm.generate(hc.LlmRequest("generator", "m", "s", "p")) == "G"
    assert llm.adjudicate(hc.LlmRequest("adjudicator", "m", "s", "x")) == "A:x"
    assert [r.role for r in llm.calls] == ["generator", "adjudicator"]
    rt = hc.FakeRedTeam({lab: "t" for lab in LABELS})
    res = rt.consult(hc.ConsultRequest(question="q", context="c"))
    assert len(rt.calls) == 1 and set(res.legs) == set(LABELS) and res.rendered


class _Resp:
    def __init__(self, text: str) -> None:
        self.content = [type("B", (), {"text": text})()]


class _Client:
    made: list[dict[str, Any]] = []

    def __init__(self, **kw: Any) -> None:
        _Client.made.append(kw)
        self.messages = self
        self.calls: list[dict[str, Any]] = []

    def create(self, **kw: Any) -> _Resp:
        _Client.made.append({"create": kw})
        return _Resp("live text")


def test_live_llm_is_a_bare_strict_client_in_a_fresh_empty_cwd(tmp_path: Path) -> None:
    _Client.made = []
    llm = hc.LiveHuntLLM(client_factory=_Client, max_tokens=1234)
    req = hc.LlmRequest("generator", "claude-pinned", "SYS", "USER")
    assert llm.generate(req) == "live text"
    ctor, call = _Client.made
    assert ctor["bare"] is True and ctor["strict_budget"] is True
    cwd = Path(ctor["cwd"])
    assert cwd.is_absolute() and Path.cwd() not in [cwd, *cwd.parents]
    assert not (cwd / "CLAUDE.md").exists()
    kw = call["create"]
    assert kw["model"] == "claude-pinned" and kw["system"] == "SYS"
    assert kw["max_tokens"] == 1234
    assert kw["messages"] == [{"role": "user", "content": "USER"}]
    _Client.made = []
    assert llm.adjudicate(hc.LlmRequest("adjudicator", "claude-pinned", "S", "U")) == "live text"
    assert Path(_Client.made[0]["cwd"]) != cwd  # a fresh dir per call


def test_live_llm_default_factory_is_claude_cli_client() -> None:
    from sibyl.claude_cli import ClaudeCliClient

    assert hc.LiveHuntLLM()._factory is ClaudeCliClient


def _shim_reply(**over: Any) -> dict[str, Any]:
    reply = {
        "rendered": "## External Consultation\nR",
        "legs": {lab: f"{lab} text" for lab in LABELS},
        "selected": ["gemini", "openai", "grok", "deepseek", "glm", "kimi", "mistral"],
        "models": {},
        "effort": "high",
        "state_status": "NONE",
        "started_at": "a",
        "finished_at": "b",
        "status": {"available": []},
    }
    reply.update(over)
    return reply


def test_live_panel_runs_the_shim_under_its_own_uv_project(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 0, json.dumps(_shim_reply()), "")

    rt = hc.LivePanelRedTeam(panel_dir=tmp_path / "panel", runner=runner)
    req = hc.ConsultRequest(question="Q", context="C", state_brief="B", reasoning_effort="high")
    res = rt.consult(req)
    assert seen["argv"] == [
        "uv", "run", "--directory", str(tmp_path / "panel"), "python", "panel_cli.py",
    ]  # fmt: skip
    kw = seen["kw"]
    payload = json.loads(kw["input"])
    assert payload == {
        "question": "Q", "context": "C", "state_brief": "B", "providers": "",
        "reasoning_effort": "high", "require_all": True,
    }  # fmt: skip
    assert kw["timeout"] > 1500 and kw["capture_output"] is True
    assert kw["encoding"] == "utf-8" and kw["errors"] == "replace" and "text" not in kw
    assert kw.get("shell", False) is False
    assert dict(res.legs) == {lab: f"{lab} text" for lab in LABELS}
    assert res.rendered == "## External Consultation\nR"
    assert res.meta["selected"] == _shim_reply()["selected"]


def test_live_panel_default_dir_is_the_repo_tool() -> None:
    d = hc.LivePanelRedTeam().panel_dir
    assert d.name == "mcp-expert-panel" and (d / "server.py").is_file()


@pytest.mark.parametrize(
    ("rc", "out"),
    [(3, json.dumps({"error": "SELECTION"})), (0, "not json"), (0, json.dumps({"legs": {}}))],
)
def test_live_panel_fails_loudly(tmp_path: Path, rc: int, out: str) -> None:
    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, rc, out, "stderr tail")

    with pytest.raises(hc.PanelError):
        hc.LivePanelRedTeam(panel_dir=tmp_path, runner=runner).consult(
            hc.ConsultRequest(question="q", context="c")
        )


# ── pure helpers ──────────────────────────────────────────────────────────────


def test_render_result_is_a_header_rows_and_a_count() -> None:
    text = hc.render_result(("what", "n"), [("dates", 1), (None, 2.5)])
    assert text == "what | n\ndates | 1\nNULL | 2.5\n(2 rows)\n"
    assert hc.render_result(("n",), []) == "n\n(0 rows)\n"


KU = ("killed", "n_units")


@pytest.mark.parametrize(
    ("cols", "rows", "want", "code"),
    [
        (KU, [(1, 50)], True, "KILLED_BY_KILL_QUERY"),
        (KU, [(0, 50)], False, None),
        (("n", "killed", "n_units"), [(5, 1, 60)], True, "KILLED_BY_KILL_QUERY"),
        (KU, [(1, 50), (0, 50)], None, "KILL_QUERY_SHAPE"),  # two rows
        (KU, [], None, "KILL_QUERY_SHAPE"),  # no row
        (("dead", "n_units"), [(1, 50)], None, "KILL_QUERY_SHAPE"),  # no killed column
        (KU, [(2, 50)], None, "KILL_QUERY_SHAPE"),  # not 0/1
        (KU, [(None, 50)], None, "KILL_QUERY_SHAPE"),
        (KU, [("1", 50)], None, "KILL_QUERY_SHAPE"),
        (KU, [(1.0, 50)], None, "KILL_QUERY_SHAPE"),
    ],
)
def test_kill_decision_needs_one_row_with_an_integer_killed(
    cols: tuple[str, ...], rows: list[tuple[Any, ...]], want: bool | None, code: str | None
) -> None:
    got = hc.kill_decision(cols, rows)
    assert (got.killed, got.code) == (want, code)


@pytest.mark.parametrize(
    ("cols", "rows", "code"),
    [
        (("killed",), [(0,)], "KILL_QUERY_NO_N_UNITS"),
        (("killed",), [(1,)], "KILL_QUERY_NO_N_UNITS"),
        (("killed", "n_unit"), [(0, 60)], "KILL_QUERY_NO_N_UNITS"),
        (KU, [(0, None)], "KILL_QUERY_N_UNITS_NULL"),
        (KU, [(0, "60")], "KILL_QUERY_N_UNITS_NOT_INT"),
        (KU, [(0, 60.0)], "KILL_QUERY_N_UNITS_NOT_INT"),
        (KU, [(0, b"60")], "KILL_QUERY_N_UNITS_NOT_INT"),
        (KU, [(0, 49)], "KILL_QUERY_BELOW_CLUSTER_FLOOR"),
        (KU, [(1, 49)], "KILL_QUERY_BELOW_CLUSTER_FLOOR"),  # an unpowered kill never buries
        (KU, [(0, 0)], "KILL_QUERY_BELOW_CLUSTER_FLOOR"),
        (KU, [(0, -1)], "KILL_QUERY_BELOW_CLUSTER_FLOOR"),
    ],
)
def test_kill_decision_needs_an_integer_n_units_at_the_cluster_floor(
    cols: tuple[str, ...], rows: list[tuple[Any, ...]], code: str
) -> None:
    got = hc.kill_decision(cols, rows)
    assert (got.killed, got.code) == (None, code)
    assert not hc.buries_fingerprint("kill_query", code)


def test_kill_decision_floor_is_the_validators_cluster_floor_from_both_sides() -> None:
    floor = hs.CLUSTER_FLOOR_N
    assert floor == 50  # ADR-032 §6; the cycle reads hs.CLUSTER_FLOOR_N, never a literal
    assert hc.kill_decision(KU, [(0, floor - 1)]).code == "KILL_QUERY_BELOW_CLUSTER_FLOOR"
    assert hc.kill_decision(KU, [(0, floor)]) == (False, f"killed=0, n_units={floor}", None)
    assert hc.kill_decision(KU, [(1, floor)]).code == "KILLED_BY_KILL_QUERY"


# ── audit #10: a kill query over an empty population must not survive ───────

#: The prompt's own template (generator.md) over a population that matches no TRAIN row:
#: ``AVG`` is NULL, so ``CASE ... ELSE 0`` returns ``killed = 0``.
KQ_EMPTY_TEMPLATE = (
    "SELECT CASE WHEN avg(yes_ask) <= 0 THEN 1 ELSE 0 END AS killed FROM wx_quotes "
    "WHERE quote_age_s > 100000"
)
#: The same query with the n_units column the contract now requires (it counts 0 units).
KQ_EMPTY_WITH_UNITS = (
    "SELECT CASE WHEN avg(yes_ask) <= 0 THEN 1 ELSE 0 END AS killed, "
    "count(DISTINCT series || target_date) AS n_units FROM wx_quotes WHERE quote_age_s > 100000"
)


def test_kill_query_over_zero_rows_does_not_survive(tmp_path: Path) -> None:
    # the real TRAIN sandbox file: both queries return killed = 0 over zero rows
    empty = spec("wx-survivor", logic="empty, counted", kill_query=KQ_EMPTY_WITH_UNITS)
    bare = spec("wx-confirmed", logic="empty, template", kill_query=KQ_EMPTY_TEMPLATE)
    res, _llm, rt = run(tmp_path, gen=generator_text([empty, bare]))
    assert res.summary["survivors"] == []
    assert rt.calls == []  # nothing reaches the red team
    gy = _graveyard_rows(res.run_dir)
    assert set(gy) == {"wx-survivor", "wx-confirmed"}
    assert {r["stage"] for r in gy.values()} == {"kill_query"}
    assert (res.run_dir / "kill" / "G1.result.txt").read_text() == (
        "killed | n_units\n0 | 0\n(1 rows)\n"
    )
    assert (res.run_dir / "kill" / "G2.result.txt").read_text() == "killed\n0\n(1 rows)\n"
    assert gy["wx-survivor"]["reason_code"] == "KILL_QUERY_BELOW_CLUSTER_FLOOR"
    assert gy["wx-confirmed"]["reason_code"] == "KILL_QUERY_NO_N_UNITS"
    # neither stop says anything about the trade: no fingerprint is buried
    assert {r["fingerprint"] for r in gy.values()} == {None}
    assert res.summary["kill_query_reasons"] == {
        "KILL_QUERY_BELOW_CLUSTER_FLOOR": 1, "KILL_QUERY_NO_N_UNITS": 1,
    }  # fmt: skip
    report = (res.run_dir / "report.md").read_text()
    assert "Killed by their own kill query: 2 of 2" in report
    assert "  - KILL_QUERY_BELOW_CLUSTER_FLOOR: 1 of 2" in report
    assert "  - KILL_QUERY_NO_N_UNITS: 1 of 2" in report


@pytest.mark.parametrize(
    ("n_units", "killed", "survives", "code"),
    [
        (49, 0, False, "KILL_QUERY_BELOW_CLUSTER_FLOOR"),
        (50, 0, True, None),
        (50, 1, False, "KILLED_BY_KILL_QUERY"),
        ("NULL", 0, False, "KILL_QUERY_N_UNITS_NULL"),
        ("'fifty'", 0, False, "KILL_QUERY_N_UNITS_NOT_INT"),
        ("50.0", 0, False, "KILL_QUERY_N_UNITS_NOT_INT"),
    ],
)
def test_cycle_kill_query_n_units_boundary_through_the_sandbox(
    tmp_path: Path, n_units: Any, killed: int, survives: bool, code: str | None
) -> None:
    kq = (
        f"SELECT CASE WHEN count(*) > 0 THEN {killed} ELSE 1 END AS killed, "
        f"{n_units} AS n_units FROM wx_quotes"
    )
    silent = hc.FakeRedTeam(lambda req: {k: _fence({"objections": []}) for k in hc.PANEL_LABELS})
    one = [spec("wx-survivor", logic="b", kill_query=kq)]
    res, _llm, _rt = run(tmp_path, gen=generator_text(one), redteam=silent)
    decision = json.loads((res.run_dir / "kill" / "decisions.json").read_text())["G1"]
    if survives:
        assert (decision["stage"], decision["reason"]) == ("dry_survivor", None)
        assert res.summary["kill_query_reasons"] == {}
    else:
        assert (decision["stage"], decision["reason"]) == ("kill_query", code)
        row = _graveyard_rows(res.run_dir)["wx-survivor"]
        assert (row["stage"], row["reason_code"]) == ("kill_query", code)
        assert (row["fingerprint"] is not None) is (code == "KILLED_BY_KILL_QUERY")
        assert res.summary["kill_query_reasons"] == {code: 1}


def test_generator_prompt_states_the_n_units_contract_the_cycle_enforces() -> None:
    addendum = hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1]
    flat = " ".join(addendum.split())
    assert f"`{hc.UNITS_COLUMN}`" in flat and "integer" in flat
    assert f"or < {hs.CLUSTER_FLOOR_N} (the cluster floor)" in flat
    assert f"only at `n_units` >= {hs.CLUSTER_FLOOR_N} does `killed` decide" in flat
    assert "missing, NULL, not an integer" in flat
    # the prompt's own example query emits both columns
    assert (
        "END AS killed, COUNT(DISTINCT ...) AS n_units, COUNT(*) AS n_rows FROM wx_quotes" in flat
    )


def test_parse_objections_takes_exactly_one_json_fence() -> None:
    good = _fence({"objections": [{"spec": "S1", "kill": True, "confirming_query": "SELECT 1"}]})
    assert hc.parse_objections(good) == [
        {"spec": "S1", "kill": True, "confirming_query": "SELECT 1"}
    ]
    assert hc.parse_objections("[ERROR] Grok raised: x") is None
    assert hc.parse_objections(good + good) is None
    assert hc.parse_objections(_fence({"objections": "no"})) is None
    assert hc.parse_objections(_fence([1, 2])) is None
    assert hc.parse_objections("```json\n{bad\n```") is None


def test_check_rulings_quotes_verbatim_or_downgrades() -> None:
    results = {"O001": "n\n0\n(1 rows)\n", "O002": "what | n\ndates | 1\n(1 rows)\n"}
    reply = (
        "```json\n"
        + json.dumps(
            {
                "rulings": [
                    {"objection_id": "O001", "label": "REFUTED", "quoted_result_line": "0"},
                    {"objection_id": "O002", "label": "CONFIRMED", "quoted_result_line": "n"},
                ]
            }
        )
        + "\n```"
    )
    got = hc.check_rulings(reply, results)
    assert got["O001"]["label"] == "REFUTED" and got["O001"]["downgraded"] is None
    # the header line names columns: quoting it is not evidence
    assert got["O002"]["label"] == "INCONCLUSIVE"
    assert got["O002"]["downgraded"] == "QUOTE_NOT_IN_RESULT"


def test_check_rulings_missing_bad_label_and_unparseable() -> None:
    results = {"O001": "n\n0\n(1 rows)\n", "O002": "n\n0\n(1 rows)\n"}
    one = {"objection_id": "O001", "label": "MAYBE", "quoted_result_line": "0"}
    reply = "```json\n" + json.dumps({"rulings": [one]}) + "\n```"
    got = hc.check_rulings(reply, results)
    assert got["O001"] == {
        "label": "INCONCLUSIVE", "claimed": "MAYBE", "quoted_result_line": "0",
        "downgraded": "BAD_LABEL", "why": "",
    }  # fmt: skip
    assert got["O002"]["label"] == "INCONCLUSIVE" and got["O002"]["downgraded"] == "NO_RULING"
    bad = hc.check_rulings("no json here", results)
    assert {v["downgraded"] for v in bad.values()} == {"UNPARSEABLE_REPLY"}
    # a quote that is a substring of a line is not the line
    part = {"objection_id": "O001", "label": "REFUTED", "quoted_result_line": "(1 rows"}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [part]}) + "\n```", results)
    assert got["O001"]["downgraded"] == "QUOTE_NOT_IN_RESULT"
    # a duplicate ruling for one objection is ambiguous: downgraded
    dup = {"objection_id": "O001", "label": "REFUTED", "quoted_result_line": "0"}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [dup, dup]}) + "\n```", results)
    assert got["O001"]["downgraded"] == "DUPLICATE_RULING"


def test_summary_line() -> None:
    assert hc.summary_line(2, 1, 1, 4) == "2 confirmed, 1 refuted, 1 other of 4"


# ── the cycle ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("charged", [True, False])
def test_gap11_the_cycle_refuses_a_spec_the_ledger_charged(tmp_path: Path, charged: bool) -> None:
    """Audit gap 11: run_cycle's V2 reads the packet graveyard card's charged generator
    fingerprints (the build's ledger read): with G4's in it and no earlier run's row, G4 is
    refused at V2; without it (must SURVIVE V2), it is not."""
    fp = hs.spec_fingerprint(batch_specs()[3])
    build_packet(tmp_path / "packets", charged=(fp,) if charged else ())
    res, _, _ = run(tmp_path, extra=False)
    row = _graveyard_rows(res.run_dir).get("wx-graveyard")
    refused = row is not None and (row["stage"], row["reason_code"]) == (
        "spec_validate", "GRAVEYARD_FINGERPRINT",
    )  # fmt: skip
    assert refused is charged


def test_cycle_end_to_end_stages_and_report(tmp_path: Path) -> None:
    res, llm, rt = run(tmp_path)
    rd = res.run_dir
    report = (rd / "report.md").read_text(encoding="utf-8")
    gy = _graveyard_rows(rd)
    # every spec that did not survive has exactly one graveyard row with one non-PASS
    # value + its stage; the dry survivor is not a graveyard row (fix_C F8b)
    assert set(gy) == set(MECH) - {"wx-survivor"}
    assert {r["outcome"] for r in gy.values()} == {"NON_PASS"}
    assert (gy["wx-confirmed"]["stage"], gy["wx-confirmed"]["reason_code"]) == (
        "adjudicate", "DEPENDENCE",
    )  # fmt: skip
    assert (gy["wx-uncited"]["stage"], gy["wx-uncited"]["reason_code"]) == (
        "spec_validate", "UNCITED_NUMBER",
    )  # fmt: skip
    assert (gy["wx-graveyard"]["stage"], gy["wx-graveyard"]["reason_code"]) == (
        "spec_validate", "GRAVEYARD_FINGERPRINT",
    )  # fmt: skip
    assert (gy["wx-killed"]["stage"], gy["wx-killed"]["reason_code"]) == (
        "kill_query", "KILLED_BY_KILL_QUERY",
    )  # fmt: skip
    buried = {"wx-confirmed", "wx-killed"}  # falsified on data (fix_C F8a)
    for s in batch_specs()[1:]:
        r = gy[s["name"]]
        fp = hs.spec_fingerprint(s)
        assert (r["fingerprint"], r["unburied_fingerprint"]) == (
            (fp, None) if s["name"] in buried else (None, fp)
        )
        assert r["mechanism_key"] == hs.mechanism_key(s["mechanism"])
        assert r["mechanism"] == s["mechanism"] and r["domain"] == "weather"
    # the report: the survivor, every stage as X of N, the adjudication line
    assert "Adjudication: 2 confirmed, 1 refuted, 1 other of 4" in report
    assert "Batch check (>= 1 REFUTED; informational, does not block): PASS" in report
    assert "Generated: 5 specs" in report
    assert "Refused at validation: 2 of 5" in report
    assert "Killed by their own kill query: 1 of 3" in report
    assert "Killed by a CONFIRMED objection: 1 of 2" in report
    assert "Survived (DRY; no alpha spent, nothing written to research_verdicts): 1 of 5" in report
    assert "G1 wx-survivor" in report
    assert "UNCITED_NUMBER:40" in report
    # one generate, one consult, one adjudicate
    assert [r.role for r in llm.calls] == ["generator", "adjudicator"]
    assert len(rt.calls) == 1
    assert res.summary["confirmed"] == 2 and res.summary["n"] == 4
    assert res.summary["survivors"] == ["wx-survivor"]


def test_cycle_objection_bookkeeping(tmp_path: Path) -> None:
    res, _llm, _rt = run(tmp_path)
    objs = json.loads((res.run_dir / "adjudicate" / "objections.json").read_text())
    by_leg: dict[str, list[dict[str, Any]]] = {}
    for o in objs["objections"]:
        by_leg.setdefault(o["leg"], []).append(o)
    assert objs["legs"]["Grok"] == "UNPARSEABLE"
    assert [o["status"] for o in by_leg["DeepSeek"]] == ["UNTESTABLE"]
    assert [o["status"] for o in by_leg["GLM"]] == ["NO_KILL_CLAIM"]
    assert [o["status"] for o in by_leg["Mistral"]] == ["UNKNOWN_SPEC_LABEL"]
    tested = [o for o in objs["objections"] if o["status"] == "TESTED"]
    assert len(tested) == 4
    # identical SQL from two legs runs once
    assert len({o["query_id"] for o in tested}) == 3
    q_dir = res.run_dir / "adjudicate" / "queries"
    assert sorted(p.name for p in q_dir.iterdir()) == [
        "Q001.result.txt", "Q001.sql", "Q002.result.txt", "Q002.sql", "Q003.result.txt",
        "Q003.sql",
    ]  # fmt: skip
    verdicts = json.loads((res.run_dir / "adjudicate" / "verdicts.json").read_text())
    labels = sorted(v["label"] for v in verdicts["rulings"].values())
    assert labels == ["CONFIRMED", "CONFIRMED", "INCONCLUSIVE", "REFUTED"]
    assert verdicts["summary_line"] == "2 confirmed, 1 refuted, 1 other of 4"
    assert verdicts["batch_check_passed"] is True


def test_cycle_writes_and_hashes_raw_panel_output_before_adjudication(tmp_path: Path) -> None:
    raw_seen: list[bool] = []
    run_dir = tmp_path / "runs" / "2026-W42-c1"

    def adj(req: hc.LlmRequest) -> str:
        m = {r["path"]: r for r in _manifest(run_dir)}
        legs = [p for p in m if p.startswith("redteam/legs/")]
        raw_seen.append(
            "redteam/panel_raw.md" in m
            and (run_dir / "redteam" / "panel_raw.md").read_text(encoding="utf-8")
            and len(legs) == 7
        )
        return adjudicate_text(req)

    res, _llm, _rt = run(tmp_path, llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adj))
    assert raw_seen == [True]
    rows = _manifest(res.run_dir)
    seq = {r["path"]: r["seq"] for r in rows}
    raw = seq["redteam/panel_raw.md"]
    legs = [s for p, s in seq.items() if p.startswith("redteam/legs/")]
    first_adj = min(s for p, s in seq.items() if p.startswith("adjudicate/"))
    assert len(legs) == 7 and raw < first_adj and max(legs) < first_adj
    for r in rows:  # every manifest sha is the file on disk
        assert hashlib.sha256((res.run_dir / r["path"]).read_bytes()).hexdigest() == r["sha256"]
    raw_text = (res.run_dir / "redteam" / "panel_raw.md").read_text(encoding="utf-8")
    for lab in LABELS:
        leg = (res.run_dir / "redteam" / "legs" / f"{lab}.txt").read_text(encoding="utf-8")
        assert leg in raw_text


def _crash_in_adjudicate(tmp_path: Path) -> Path:
    """A crash after the panel and before the adjudicator call (fold r1: a crash INSIDE the
    adjudicator call leaves an intent and refuses on resume, see
    test_r1_a1_an_adjudicator_call_killed_in_flight_is_never_made_again)."""

    def boom(*a: Any, **k: Any) -> str:
        raise RuntimeError("crash after the panel")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hc, "_adjudicator_prompt", boom)
        with pytest.raises(RuntimeError, match="crash after the panel"):
            run(tmp_path, llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=boom))
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    assert not (run_dir / "adjudicate" / "intent.json").exists()
    assert (run_dir / "redteam" / "panel_raw.md").is_file()
    assert not (run_dir / "report.md").exists()
    return run_dir


def test_cycle_adjudication_refuses_a_tampered_leg_file(tmp_path: Path) -> None:
    run_dir = _crash_in_adjudicate(tmp_path)
    leg = run_dir / "redteam" / "legs" / "Kimi.txt"
    leg.chmod(0o644)
    leg.write_text(leg.read_text(encoding="utf-8").replace("rows", "dates"), encoding="utf-8")
    rt = hc.FakeRedTeam(make_legs)
    llm = hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text)
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path, llm=llm, redteam=rt)
    assert e.value.code == "RAW_TAMPERED"
    assert rt.calls == [] and llm.calls == []
    assert not (run_dir / "adjudicate" / "reply.text.md").exists()


def test_cycle_adjudication_refuses_a_tampered_panel_raw_and_an_extra_leg(
    tmp_path: Path,
) -> None:
    run_dir = _crash_in_adjudicate(tmp_path)
    raw = run_dir / "redteam" / "panel_raw.md"
    raw.chmod(0o644)
    raw.write_text("edited", encoding="utf-8")
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path)
    assert e.value.code == "RAW_TAMPERED"


def test_cycle_adjudication_refuses_an_unmanifested_leg_file(tmp_path: Path) -> None:
    run_dir = _crash_in_adjudicate(tmp_path)
    (run_dir / "redteam" / "legs" / "Claude.txt").write_text("planted", encoding="utf-8")
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path)
    assert e.value.code == "RAW_TAMPERED"


def test_cycle_adjudication_refuses_a_deleted_leg_file(tmp_path: Path) -> None:
    run_dir = _crash_in_adjudicate(tmp_path)
    (run_dir / "redteam" / "legs" / "GLM.txt").unlink()
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path)
    assert e.value.code == "RAW_TAMPERED"


def test_cycle_resume_does_not_call_consult_or_generate_again(tmp_path: Path) -> None:
    _crash_in_adjudicate(tmp_path)
    rt = hc.FakeRedTeam(make_legs)
    llm = hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text)
    res, _, _ = run(tmp_path, llm=llm, redteam=rt)
    assert rt.calls == []
    assert [r.role for r in llm.calls] == ["adjudicator"]
    # the resumed run's report is byte-identical to an uninterrupted one
    straight, _, _ = run(tmp_path, parent="straight")
    for name in ("report.md", "graveyard.jsonl", "adjudicate/verdicts.json"):
        assert (res.run_dir / name).read_bytes() == (straight.run_dir / name).read_bytes()


def test_cycle_rerun_of_a_finished_run_calls_nothing(tmp_path: Path) -> None:
    run(tmp_path)
    rt = hc.FakeRedTeam(make_legs)
    llm = hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text)
    before = (tmp_path / "runs" / "2026-W42-c1" / "manifest.jsonl").read_bytes()
    run(tmp_path, llm=llm, redteam=rt)
    assert rt.calls == [] and llm.calls == []
    assert (tmp_path / "runs" / "2026-W42-c1" / "manifest.jsonl").read_bytes() == before


def test_cycle_refuses_a_resume_with_a_different_configuration(tmp_path: Path) -> None:
    run(tmp_path)
    with pytest.raises(hc.RunDirIntegrityError):
        hc.run_cycle(
            tmp_path / "packets" / WEEK / "weather",
            tmp_path / "runs" / "2026-W42-c1",
            llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text),
            redteam=hc.FakeRedTeam(make_legs),
            generator_model="a-different-model",
            adjudicator_model="fixture-adj",
        )


def test_cycle_requests_carry_the_committed_prompts_and_packets_only(tmp_path: Path) -> None:
    res, llm, rt = run(tmp_path)
    gen, adj = llm.calls
    assert gen.system == hs.load_prompt("generator") and gen.model == "fixture-gen"
    assert adj.system == hs.load_prompt("adjudicator") and adj.model == "fixture-adj"
    packet = tmp_path / "packets" / WEEK / "weather"
    for card in ("data_card.json", "terms_card.json", "anomalies.json"):
        assert (packet / card).read_text(encoding="utf-8").strip() in gen.prompt
    # the decision-time block rendered from the harness ends the generator's user text (it
    # overrides any other decision_time shape the generator may have seen, PLAN §20 #8)
    block = hs.decision_time_block()
    assert gen.prompt.endswith("\n\n" + block)
    assert hs.DECISION_TIME_OVERRIDE.format(keys="anchor, offset_s, quote_max_age_s") in block
    # the graveyard the generator sees is the seed PLUS earlier runs' rows (pass bit only)
    digest = hp.graveyard_digest(
        GraveyardIndex.load(SEED_PATH, [tmp_path / "prior_graveyard.jsonl"]), "weather"
    )
    assert hp.canonical_json(digest).strip() in gen.prompt and "prior-run:G9" in gen.prompt
    assert "build_meta" not in gen.prompt and 'fixture"' not in gen.prompt
    (consult,) = rt.calls
    assert consult.question == hs.load_prompt("redteam")
    assert consult.providers == "" and consult.reasoning_effort == "high"
    ctx = json.loads(consult.context)
    labels = [s["label"] for s in ctx["specs"]]
    assert sorted(labels) == ["S1", "S2"]
    for item in ctx["specs"]:  # anonymised: no name, rank or provenance
        assert not {"name", "rank", "provenance"} & set(item["spec"])
    assert "wx-survivor" not in consult.context
    assert re.search(r"\bG[0-9]+\b", consult.context) is None  # no generator ids
    anon = json.loads((res.run_dir / "redteam" / "anon_map.json").read_text())
    assert sorted(anon["map"].values()) == ["G1", "G2"]
    # the request files on disk are the requests the backends saw
    on_disk = json.loads((res.run_dir / "generate" / "request.json").read_text())
    assert on_disk["digest"] == gen.digest()
    on_disk = json.loads((res.run_dir / "redteam" / "request.json").read_text())
    assert on_disk["digest"] == consult.digest()


def test_cycle_refuses_too_many_specs_as_a_batch(tmp_path: Path) -> None:
    six = [spec("wx-survivor", logic=f"variant {i}") for i in range(6)]
    res, llm, rt = run(tmp_path, gen=generator_text(six))
    gy = _graveyard_rows(res.run_dir)
    rows = [json.loads(x) for x in (res.run_dir / "graveyard.jsonl").read_text().splitlines()]
    assert len(rows) == 6 and len(gy) == 1
    assert {r["reason_code"] for r in rows} == {"TOO_MANY_SPECS"}
    assert {r["stage"] for r in rows} == {"spec_validate"}
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    assert "TOO_MANY_SPECS:6 > 5" in (res.run_dir / "report.md").read_text()


def test_cycle_unparseable_generator_output_is_a_reported_refusal(tmp_path: Path) -> None:
    res, llm, rt = run(tmp_path, gen="I could not write any specs.")
    report = (res.run_dir / "report.md").read_text()
    assert "GENERATOR_OUTPUT" in report and "Generated: 0 specs" in report
    assert (res.run_dir / "graveyard.jsonl").read_text() == ""
    assert rt.calls == []


def test_cycle_no_survivor_skips_the_panel(tmp_path: Path) -> None:
    only_bad = [spec("wx-killed", logic="certain cell at 95", kill_query=KQ_KILL)]
    res, llm, rt = run(tmp_path, gen=generator_text(only_bad))
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    report = (res.run_dir / "report.md").read_text()
    assert "Red team: not called (0 specs survived the kill queries and the TRAIN check)" in report


def test_cycle_kill_query_shape_and_sandbox_refusals_void_the_spec(tmp_path: Path) -> None:
    shape = spec("wx-survivor", logic="a", kill_query="SELECT count(*) AS n FROM wx_quotes")
    err = spec("wx-confirmed", logic="b", kill_query="SELECT nosuchcol AS killed FROM wx_quotes")
    res, _llm, rt = run(tmp_path, gen=generator_text([shape, err]))
    gy = _graveyard_rows(res.run_dir)
    assert gy["wx-survivor"]["reason_code"] == "KILL_QUERY_SHAPE"
    assert gy["wx-confirmed"]["reason_code"] == "KILL_QUERY_SQL_ERROR"
    assert {r["stage"] for r in gy.values()} == {"kill_query"}
    assert rt.calls == []
    result = (res.run_dir / "kill" / "G2.result.txt").read_text()
    assert result.startswith("REFUSED SQL_ERROR:")


def test_cycle_needs_seven_legs(tmp_path: Path) -> None:
    def six(req: hc.ConsultRequest) -> dict[str, str]:
        legs = make_legs(req)
        legs.pop("Mistral")
        return legs

    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path, redteam=hc.FakeRedTeam(six))
    assert e.value.code == "LEGS_INCOMPLETE"
    # the raw output of the short panel is still on disk
    assert (tmp_path / "runs" / "2026-W42-c1" / "redteam" / "panel_raw.md").is_file()


def test_cycle_refuses_a_week_dir_with_two_domains(tmp_path: Path) -> None:
    build_packet(tmp_path / "packets")
    with pytest.raises(hc.CycleError) as e:
        hc.run_cycle(
            tmp_path / "packets" / WEEK,
            tmp_path / "r",
            llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text),
            redteam=hc.FakeRedTeam(make_legs),
            generator_model="g",
            adjudicator_model="a",
            dry=True,
        )
    assert e.value.code in {"ONE_DOMAIN", "NOT_A_PACKET_DIR"}


def test_cycle_is_dry_only(tmp_path: Path) -> None:
    build_packet(tmp_path / "packets")
    with pytest.raises(hc.CycleError) as e:
        hc.run_cycle(
            tmp_path / "packets" / WEEK / "weather",
            tmp_path / "r",
            llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text),
            redteam=hc.FakeRedTeam(make_legs),
            generator_model="g",
            adjudicator_model="a",
            dry=False,
        )
    assert e.value.code == "DRY_ONLY"
    assert not (tmp_path / "r").exists()


def test_cycle_never_writes_research_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.research import verdicts

    def forbidden(*a: Any, **k: Any) -> None:
        raise AssertionError("the DRY cycle wrote a research verdict")

    monkeypatch.setattr(verdicts, "record_verdict", forbidden)
    run(tmp_path)
    src = Path(hc.__file__).read_text(encoding="utf-8")
    assert "record_verdict" not in src and "research_verdicts (" not in src
    assert "psycopg" not in src and "get_connection" not in src


def test_cycle_graveyard_feeds_the_next_cycle(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    gy = GraveyardIndex.load(SEED_PATH, [res.run_dir / "graveyard.jsonl"])
    assert hs.spec_fingerprint(batch_specs()[4]) in gy.fingerprints  # killed by its query
    # the generator's digest of it shows the stage and pass bit only (no survivor row)
    digest = hp.graveyard_digest(gy, "weather")
    ours = [r for r in digest["rows"] if r["id"].startswith("2026-W42-c1:")]
    assert len(ours) == 4 and {r["outcome"] for r in ours} == {"NON_PASS"}
    # a second cycle that resubmits the spec its kill query killed is refused at V2
    prior = [res.run_dir / "graveyard.jsonl"]
    res3 = hc.run_cycle(
        tmp_path / "packets" / WEEK / "weather",
        tmp_path / "runs3" / "2026-W42-c3",
        llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text),
        redteam=hc.FakeRedTeam({lab: _fence({"objections": []}) for lab in LABELS}),
        generator_model="fixture-gen",
        adjudicator_model="fixture-adj",
        graveyard_extra=prior,
    )
    rows3 = _graveyard_rows(res3.run_dir)
    assert rows3["wx-killed"]["reason_code"] == "GRAVEYARD_FINGERPRINT"
    assert rows3["wx-confirmed"]["reason_code"] == "GRAVEYARD_FINGERPRINT"
    # ... while the dry survivor is not buried: it is not refused at V2
    assert "wx-survivor" not in rows3


# ── survivors.jsonl: the freeze handoff ──────────────────────────────────────


def _survivors(run_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (run_dir / "survivors.jsonl").read_text().splitlines()]


def test_cycle_writes_one_survivors_row_per_dry_survivor(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    rd = res.run_dir
    assert res.survivors_path == rd / "survivors.jsonl"
    (row,) = _survivors(rd)
    info = json.loads((rd / "run.json").read_text())
    card = json.loads((rd / "packets" / "data_card.json").read_text())
    spec_ = json.loads((rd / row["spec_path"]).read_text())
    assert row["spec_path"] == "generate/specs/G1.spec.json" and spec_["name"] == "wx-survivor"
    assert row["fingerprint"] == hs.spec_fingerprint(spec_)
    assert row["spec_sha256"] == hashlib.sha256((rd / row["spec_path"]).read_bytes()).hexdigest()
    by_path = {r["path"]: r["sha256"] for r in _manifest(rd)}
    assert row["spec_sha256"] == by_path[row["spec_path"]]
    assert row["packet_content_sha256"] == info["packet_content_sha256"]
    assert (row["run"], row["spec_id"], row["spec_name"], row["domain"]) == (
        "2026-W42-c1", "G1", "wx-survivor", "weather",
    )  # fmt: skip
    assert (row["week"], row["train_end"]) == (WEEK, TE)
    assert row["card"] == {
        "cluster_partition": card.get("cluster_partition"),
        "holdout_rule": card["holdout_rule"],
        "train_end": TE,
    }
    assert row["operator_fields"] == ["window_id", "holdout", "season_id"]
    train = json.loads((rd / "train" / "checks.json").read_text())["G1"]
    assert row["target_effect_c"] == spec_["target_effect_c"]
    assert row["train"] == {k: train[k] for k in ("r_train", "cap_c", "rule_clusters",
                                                  "train_days")}  # fmt: skip
    assert "survivors.jsonl" in by_path


def test_cycle_with_no_survivor_writes_an_empty_survivors_file(tmp_path: Path) -> None:
    shape = spec("wx-survivor", logic="a", kill_query="SELECT count(*) AS n FROM wx_quotes")
    res, _, _ = run(tmp_path, gen=generator_text([shape]))
    assert (res.run_dir / "survivors.jsonl").read_text() == ""
    assert res.summary["survivors"] == []


def test_a_panel_outage_is_not_a_survivor(tmp_path: Path) -> None:
    dead = hc.FakeRedTeam({lab: "[ERROR] down" for lab in LABELS})
    res, _, _ = run(tmp_path, redteam=dead)
    assert res.summary["panel_quorum_failed"] is True
    assert _survivors(res.run_dir) == []


# ── the graveyard root: prior run dirs load themselves ───────────────────────


def _quiet_panel() -> hc.FakeRedTeam:
    """No objections: the fixture legs name wx-confirmed, which a buried run never sends."""
    return hc.FakeRedTeam({lab: _fence({"objections": []}) for lab in LABELS})


def test_a_run_dir_begun_without_a_root_resumes_without_one(tmp_path: Path) -> None:
    """An in-flight run dir from before the root (the CLI now always passes one) resumes:
    its run.json says no root, so none is read."""
    root = tmp_path / "hunt"
    run(tmp_path, parent="hunt", run_name="c1")
    first = tmp_path / "hunt" / "c1"
    before = (first / "report.md").read_bytes()
    run(tmp_path, parent="hunt", run_name="c0", graveyard_root=root, redteam=_quiet_panel())
    again, _, _ = run(tmp_path, parent="hunt", run_name="c1", graveyard_root=root)
    assert (again.run_dir / "report.md").read_bytes() == before
    assert "graveyard_root" not in json.loads((first / "run.json").read_text())


def test_a_cycle_loads_every_prior_run_dirs_graveyard_from_the_root(tmp_path: Path) -> None:
    root = tmp_path / "hunt"
    first, _, _ = run(tmp_path, parent="hunt", run_name="c1", graveyard_root=root)
    # a stray graveyard.jsonl in a dir with no run.json is not a run dir: never loaded
    (root / "stray").mkdir()
    (root / "stray" / "graveyard.jsonl").write_text("not json\n")
    second, _, _ = run(
        tmp_path,
        parent="hunt",
        run_name="c2",
        extra=False,
        graveyard_root=root,
        redteam=_quiet_panel(),
    )
    rows = _graveyard_rows(second.run_dir)
    assert rows["wx-killed"]["reason_code"] == "GRAVEYARD_FINGERPRINT"  # c1 buried it
    info = json.loads((second.run_dir / "run.json").read_text())
    assert info["graveyard_root"] == str(root)
    assert info["graveyard_root_files"] == ["c1/graveyard.jsonl"]
    assert info["graveyard_root_sha256"] == [
        hashlib.sha256((first.run_dir / "graveyard.jsonl").read_bytes()).hexdigest()
    ]
    seen = json.loads((second.run_dir / "packets" / "graveyard_digest_seen.json").read_text())
    assert any(r["id"].startswith("c1:") for r in seen["rows"])


def test_the_graveyard_root_is_off_by_default_in_the_library(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    info = json.loads((res.run_dir / "run.json").read_text())
    assert not {"graveyard_root", "graveyard_root_files", "graveyard_root_sha256"} & set(info)


def test_a_resume_reads_the_graveyard_files_its_run_json_recorded(tmp_path: Path) -> None:
    """Its own graveyard.jsonl is never loaded, and a run dir finished after it started is
    not read on resume (run.json would differ): the recorded list is the one read."""
    root = tmp_path / "hunt"
    first, _, _ = run(tmp_path, parent="hunt", run_name="c1", graveyard_root=root)
    before = (first.run_dir / "report.md").read_bytes()
    run(tmp_path, parent="hunt", run_name="c2", graveyard_root=root, redteam=_quiet_panel())
    again, _, _ = run(tmp_path, parent="hunt", run_name="c1", graveyard_root=root)
    assert (again.run_dir / "report.md").read_bytes() == before
    assert json.loads((again.run_dir / "run.json").read_text())["graveyard_root_files"] == []


def test_an_extra_that_is_a_root_file_is_loaded_once(tmp_path: Path) -> None:
    root = tmp_path / "hunt"
    first, _, _ = run(tmp_path, parent="hunt", run_name="c1", graveyard_root=root)
    res = hc.run_cycle(
        tmp_path / "packets" / WEEK / "weather",
        root / "c2",
        llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text),
        redteam=_quiet_panel(),
        generator_model="fixture-gen",
        adjudicator_model="fixture-adj",
        graveyard_extra=[first.run_dir / "graveyard.jsonl"],
        graveyard_root=root,
    )  # a duplicate graveyard id would raise ValueError
    info = json.loads((res.run_dir / "run.json").read_text())
    assert info["graveyard_root_files"] == []  # already an explicit extra
    assert len(info["graveyard_extra_sha256"]) == 1


def test_a_missing_graveyard_root_loads_nothing(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path, graveyard_root=tmp_path / "nowhere")
    assert json.loads((res.run_dir / "run.json").read_text())["graveyard_root_files"] == []


def test_cycle_run_dir_files_are_all_manifested_and_read_only(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    listed = {r["path"] for r in _manifest(res.run_dir)}
    on_disk = {
        str(p.relative_to(res.run_dir))
        for p in res.run_dir.rglob("*")
        if p.is_file() and p.name not in ("manifest.jsonl", hc.LOCK_NAME)
    }
    assert on_disk == listed
    for rel in listed:
        assert (res.run_dir / rel).stat().st_mode & 0o222 == 0
    assert {"run.json", "report.md", "graveyard.jsonl", "packets/packet.json"} <= listed


def test_recorded_replay_reproduces_the_fake_run(tmp_path: Path) -> None:
    res, llm, rt = run(tmp_path)
    fixtures = tmp_path / "fixtures"
    record_fake_run(fixtures, llm, rt)
    res2, _, _ = run(
        tmp_path,
        parent="replay",
        llm=hc.RecordedHuntLLM(fixtures),
        redteam=hc.RecordedRedTeam(fixtures),
    )
    for rel in ("report.md", "graveyard.jsonl", "adjudicate/verdicts.json", "redteam/panel_raw.md"):
        assert (res.run_dir / rel).read_bytes() == (res2.run_dir / rel).read_bytes()


def record_fake_run(fixtures: Path, llm: hc.FakeHuntLLM, rt: hc.FakeRedTeam) -> None:
    """Turn a Fake run's request log into Recorded fixtures (what a live first cycle does)."""
    for req in list(llm.calls):
        text = llm.generate(req) if req.role == "generator" else llm.adjudicate(req)
        hc.save_llm_fixture(fixtures, req, text)
    for creq in list(rt.calls):
        hc.save_consult_fixture(fixtures, creq, rt.consult(creq))


# ── sweep-1 additions (each kills a mutant that survived the first sweep) ─────


def test_check_rulings_accepts_an_inconclusive_without_a_quote() -> None:
    results = {"O001": "n\n0\n(1 rows)\n"}
    one = {"objection_id": "O001", "label": "INCONCLUSIVE", "quoted_result_line": None}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [one]}) + "\n```", results)
    assert got["O001"]["label"] == "INCONCLUSIVE" and got["O001"]["downgraded"] is None


def test_render_result_keeps_one_line_per_row() -> None:
    text = hc.render_result(("a",), [("x\ny",), ("p\rq",)])
    assert text.splitlines() == ["a", "x\\ny", "p\\rq", "(2 rows)"]


def test_parse_legs_statuses_and_exact_text_dedupe(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    objs = [
        {"spec": "S1", "kill": None, "confirming_query": "SELECT 1"},
        {"spec": "S1", "kill": "yes", "confirming_query": "SELECT 1"},
        {"spec": "S1", "kill": True, "confirming_query": "   "},
        {"spec": "S1", "kill": True, "confirming_query": "SELECT  count(*)\nFROM wx_quotes"},
        {"spec": "S1", "kill": True, "confirming_query": "\n SELECT  count(*)\nFROM wx_quotes "},
        "not an object",
    ]
    sha = rd.write("red_team", "redteam/legs/Gemini.txt", _fence({"objections": objs}))
    legs_status, out, queries = hc._parse_legs(rd, {"Gemini": sha}, ["S1"])
    assert legs_status == {"Gemini": "PARSED"}
    assert [o["status"] for o in out] == [
        "NO_KILL_CLAIM", "NO_KILL_CLAIM", "UNTESTABLE", "TESTED", "TESTED", "INVALID",
    ]  # fmt: skip
    assert out[3]["query_id"] == out[4]["query_id"] == "Q001" and len(queries) == 1


def test_recorded_fixture_holding_another_request_is_a_miss(tmp_path: Path) -> None:
    req = hc.LlmRequest("generator", "m", "s", "p")
    path = hc.save_llm_fixture(tmp_path, req, "reply")
    body = json.loads(path.read_text(encoding="utf-8"))
    body["request"]["prompt"] = "something else"
    path.chmod(0o644)
    path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(hc.FixtureMiss):
        hc.RecordedHuntLLM(tmp_path).generate(req)


def test_live_panel_nonzero_exit_fails_even_with_a_well_formed_reply(tmp_path: Path) -> None:
    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, json.dumps(_shim_reply()), "")

    with pytest.raises(hc.PanelError):
        hc.LivePanelRedTeam(panel_dir=tmp_path, runner=runner).consult(
            hc.ConsultRequest(question="q", context="c")
        )


def test_cycle_a_mechanism_warning_does_not_refuse_and_no_refuted_fails_the_batch(
    tmp_path: Path,
) -> None:
    """WARN_GRAVEYARD_MECHANISM is reported, not refused; a panel whose legs are all
    unparseable is PANEL_QUORUM_FAILED (fold 2 T2a): nothing survives, nothing is buried,
    the spec is retryable and the batch FAILS."""
    build_packet(tmp_path / "packets")
    survivor = spec("wx-survivor", logic="running max >= floor + 2")
    prior = tmp_path / "prior_mech.jsonl"
    row = {"id": "old:G1", "domain": "weather", "mechanism": MECH["wx-survivor"].upper(),
           "outcome": "NON_PASS", "stage": "red_team"}  # fmt: skip
    prior.write_text(json.dumps(row) + "\n", encoding="utf-8")
    rt = hc.FakeRedTeam({lab: f"[ERROR] {lab} raised: x" for lab in LABELS})
    llm = hc.FakeHuntLLM(generate=generator_text([survivor]), adjudicate=adjudicate_text)
    res = hc.run_cycle(
        tmp_path / "packets" / WEEK / "weather", tmp_path / "r" / "c1", llm=llm, redteam=rt,
        generator_model="g", adjudicator_model="a", graveyard_extra=[prior],
    )  # fmt: skip
    val = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    assert val["specs"][0]["problems"] == ["WARN_GRAVEYARD_MECHANISM:old:G1"]
    assert val["specs"][0]["refused"] is False
    assert (res.run_dir / "graveyard.jsonl").read_text() == ""
    assert res.summary["panel_quorum_failed"] is True
    assert res.summary["retryable"] == ["wx-survivor"]
    assert len(rt.calls) == 1 and [r.role for r in llm.calls] == ["generator"]
    report = (res.run_dir / "report.md").read_text()
    assert "Adjudication: not run (PANEL_QUORUM_FAILED: parseable legs 0 of 7)" in report
    assert "panel outage, not a verdict" in report
    assert "Batch check (>= 1 REFUTED; informational, does not block): FAIL" in report
    assert res.summary["batch_check_passed"] is False


def test_check_rulings_never_accepts_the_header_line_or_a_non_list() -> None:
    results = {"O001": "what | n\ndates | 1\n(1 rows)\n"}
    hdr = {"objection_id": "O001", "label": "CONFIRMED", "quoted_result_line": "what | n"}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [hdr]}) + "\n```", results)
    assert got["O001"]["downgraded"] == "QUOTE_NOT_IN_RESULT"
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": "x"}) + "\n```", results)
    assert got["O001"]["downgraded"] == "UNPARSEABLE_REPLY"


def test_preflight_without_legs_json_is_legs_incomplete(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    rd.write("red_team", "redteam/panel_raw.md", "raw")
    rd.write("red_team", "redteam/legs/Gemini.txt", "leg")
    with pytest.raises(hc.AdjudicationRefused) as e:
        hc._preflight_raw(rd, 7)
    assert e.value.code == "LEGS_INCOMPLETE"


# ── review fixes (fix_C): each test reproduced its finding red before the fix ────

EMPTY_LEG = _fence({"objections": []})


def _one_survivor() -> str:
    return generator_text([spec("wx-survivor", logic="running max >= floor + 2")])


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _runner(
    stdout: str, rc: int = 0, stderr: str = "", calls: list[dict[str, Any]] | None = None
) -> Any:
    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append(kw)
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)

    return runner


def _good_shim_stdout() -> str:
    return json.dumps(_shim_reply(legs={lab: EMPTY_LEG for lab in LABELS}))


# F1 RAW-BEFORE-PARSE


def test_fixc_live_panel_raw_stdout_is_on_disk_before_a_shape_error(tmp_path: Path) -> None:
    legs: dict[str, Any] = {lab: EMPTY_LEG for lab in LABELS}
    legs["Kimi"] = None  # a shape error: the shim answered, the parse must fail
    stdout = json.dumps({"rendered": "## External Consultation (7 paid legs)", "legs": legs})
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(stdout, stderr="leg warn"))
    with pytest.raises(hc.PanelError):
        run(tmp_path, gen=_one_survivor(), redteam=rt)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    m = {r["path"]: r for r in _manifest(run_dir)}
    raw = "redteam/shim/attempt-1.stdout.txt"
    assert raw in m and (run_dir / raw).read_text(encoding="utf-8") == stdout
    assert m[raw]["sha256"] == _sha(stdout)
    rec = json.loads((run_dir / "redteam/shim/attempt-1.json").read_text(encoding="utf-8"))
    assert rec["returncode"] == 0 and rec["stderr"] == "leg warn"
    assert rec["stdout_sha256"] == _sha(stdout)
    assert m[raw]["seq"] < m["redteam/shim/attempt-1.json"]["seq"]
    # resuming the same run dir never pays again: the recorded answer is re-parsed
    calls: list[dict[str, Any]] = []
    rt2 = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(_good_shim_stdout(), calls=calls))
    with pytest.raises(hc.PanelError):
        run(tmp_path, gen=_one_survivor(), redteam=rt2)
    assert calls == []


def test_fixc_a_paid_failed_panel_call_is_recorded_and_never_repaid(tmp_path: Path) -> None:
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner('{"error": "x"}', rc=1, stderr="E"))
    with pytest.raises(hc.PanelError):
        run(tmp_path, gen=_one_survivor(), redteam=rt)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    rec = json.loads((run_dir / "redteam/shim/attempt-1.json").read_text(encoding="utf-8"))
    assert rec["returncode"] == 1 and rec["stderr"] == "E"
    calls: list[dict[str, Any]] = []
    rt2 = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(_good_shim_stdout(), calls=calls))
    with pytest.raises(hc.PanelError, match="PANEL_ALREADY_CALLED"):
        run(tmp_path, gen=_one_survivor(), redteam=rt2)
    assert calls == []


def test_fixc_a_refused_before_spending_panel_call_may_be_retried(tmp_path: Path) -> None:
    refused = json.dumps({"error": "SELECTION"})
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(refused, rc=3))
    with pytest.raises(hc.PanelError):
        run(tmp_path, gen=_one_survivor(), redteam=rt)
    calls: list[dict[str, Any]] = []
    rt2 = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(_good_shim_stdout(), calls=calls))
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=rt2)
    assert len(calls) == 1 and (res.run_dir / "report.md").is_file()
    assert (res.run_dir / "redteam/shim/attempt-1.json").is_file()
    assert (res.run_dir / "redteam/shim/attempt-2.stdout.txt").is_file()


# F2 RED-TEAM FAIL-CLOSED


def _k_parseable(k: int) -> dict[str, str]:
    return {lab: EMPTY_LEG if i < k else f"[ERROR] {lab} raised: x" for i, lab in enumerate(LABELS)}


def test_fixc_min_parseable_legs_is_five_of_seven() -> None:
    assert hc.MIN_PARSEABLE_LEGS == 5 and hc.REQUIRED_LEGS == 7


@pytest.mark.parametrize("k", [0, 4])
def test_fixc_too_few_parseable_legs_kills_the_batch(tmp_path: Path, k: int) -> None:
    llm = hc.FakeHuntLLM(generate=_one_survivor(), adjudicate=adjudicate_text)
    res, _, _ = run(tmp_path, llm=llm, redteam=hc.FakeRedTeam(_k_parseable(k)))
    assert res.summary["survivors"] == [] and res.summary["retryable"] == ["wx-survivor"]
    assert "wx-survivor" not in _graveyard_rows(res.run_dir)
    report = (res.run_dir / "report.md").read_text(encoding="utf-8")
    assert f"parseable legs {k} of 7" in report and "PANEL_QUORUM_FAILED" in report
    assert [r.role for r in llm.calls] == ["generator"]


def test_fixc_five_parseable_legs_is_enough(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=hc.FakeRedTeam(_k_parseable(5)))
    assert res.summary["survivors"] == ["wx-survivor"]
    assert "parseable legs 5 of 7" in (res.run_dir / "report.md").read_text(encoding="utf-8")


def test_fixc_an_error_leg_is_unparseable_even_with_a_json_fence() -> None:
    leg = "[ERROR] Grok raised: x\n" + EMPTY_LEG
    assert hc.parse_objections(leg) is None
    assert hc.parse_objections("  \n" + leg) is None
    assert hc.parse_objections(EMPTY_LEG) == []


# F3 RUN-DIR LOCK


def test_fixc_a_second_run_on_a_locked_run_dir_refuses_before_any_call(tmp_path: Path) -> None:
    import threading

    entered, release = threading.Event(), threading.Event()
    calls: list[int] = []

    class Slow(hc.FakeRedTeam):
        def _hold(self) -> None:
            calls.append(1)
            if len(calls) == 1:  # only the first caller blocks
                entered.set()
                release.wait(30)

        def consult_raw(self, req: hc.ConsultRequest) -> Any:
            self._hold()
            return super().consult_raw(req)

        def consult(self, req: hc.ConsultRequest) -> hc.ConsultResult:
            self._hold()
            return super().consult(req)

    errors: list[BaseException] = []

    def first() -> None:
        try:
            run(tmp_path, gen=_one_survivor(), redteam=Slow({lab: EMPTY_LEG for lab in LABELS}))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    build_packet(tmp_path / "packets")
    graveyard_extra(tmp_path)
    t = threading.Thread(target=first)
    t.start()
    try:
        assert entered.wait(30)
        second_llm = hc.FakeHuntLLM(generate=_one_survivor())
        with pytest.raises(hc.CycleError) as e:
            run(tmp_path, llm=second_llm, redteam=Slow({lab: EMPTY_LEG for lab in LABELS}))
        assert e.value.code == "RUN_DIR_LOCKED"
        assert second_llm.calls == []
    finally:
        release.set()
        t.join(30)
    assert errors == [] and len(calls) == 1
    # the lock is released when the cycle ends: a re-run resumes
    run(tmp_path, gen=_one_survivor(), redteam=hc.FakeRedTeam({lab: EMPTY_LEG for lab in LABELS}))


# F4 RESUME


@pytest.mark.parametrize(
    "crash_at",
    [
        "redteam/panel_raw.md",
        "redteam/legs/Kimi.txt",
        "redteam/legs.json",
        # T4: the panel is paid and its raw legs are on disk; the verdict is not yet.
        "adjudicate/objections.json",
        "adjudicate/verdicts.json",
        "graveyard.jsonl",
        "report.md",
    ],
)
def test_fixc_a_crash_between_red_team_writes_resumes_without_paying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_at: str
) -> None:
    original = hc.RunDir.write

    def crashing(self: hc.RunDir, stage: str, rel: str, text: str) -> str:
        if rel == crash_at:
            raise KeyboardInterrupt(f"crash before {rel}")
        return original(self, stage, rel, text)

    monkeypatch.setattr(hc.RunDir, "write", crashing)
    first = hc.FakeRedTeam(make_legs)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, redteam=first)
    assert len(first.calls) == 1
    monkeypatch.setattr(hc.RunDir, "write", original)
    rt = hc.FakeRedTeam(make_legs)
    res, _, _ = run(tmp_path, redteam=rt)
    assert rt.calls == []  # the consult is paid exactly once over both runs
    straight, _, _ = run(tmp_path, parent="straight")
    for name in ("report.md", "graveyard.jsonl", "adjudicate/verdicts.json", "redteam/legs.json"):
        assert (res.run_dir / name).read_bytes() == (straight.run_dir / name).read_bytes()


# F5 ADJUDICATION evidence lines


def test_fixc_the_row_count_footer_is_not_evidence() -> None:
    results = {"O001": hc.render_result(("n",), [(0,)])}
    for quote in ("(1 rows)", "n"):
        one = {"objection_id": "O001", "label": "CONFIRMED", "quoted_result_line": quote}
        got = hc.check_rulings("```json\n" + json.dumps({"rulings": [one]}) + "\n```", results)
        assert got["O001"]["label"] == "INCONCLUSIVE", quote
        assert got["O001"]["downgraded"] == "QUOTE_NOT_IN_RESULT"
    one = {"objection_id": "O001", "label": "CONFIRMED", "quoted_result_line": "0"}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [one]}) + "\n```", results)
    assert got["O001"]["label"] == "CONFIRMED"


def test_fixc_a_refused_query_has_no_quotable_line() -> None:
    results = {"O001": "REFUSED SQL_ERROR: no such column: x\n"}
    one = {
        "objection_id": "O001", "label": "CONFIRMED",
        "quoted_result_line": "REFUSED SQL_ERROR: no such column: x",
    }  # fmt: skip
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [one]}) + "\n```", results)
    assert got["O001"]["downgraded"] == "QUOTE_NOT_IN_RESULT"


# F6 OBJECTION SQL DEDUPE


def test_fixc_sql_dedupe_keys_on_the_exact_text(tmp_path: Path) -> None:
    rd = hc.RunDir(tmp_path / "r")
    a = "SELECT count(*) AS n FROM wx_quotes WHERE series = 'a  b'"
    b = "SELECT count(*) AS n FROM wx_quotes WHERE series = 'a b'"
    objs = [
        {"spec": "S1", "kill": True, "confirming_query": a},
        {"spec": "S1", "kill": True, "confirming_query": b},
        {"spec": "S1", "kill": True, "confirming_query": f"  {b}\n"},
    ]
    sha = rd.write("red_team", "redteam/legs/Gemini.txt", _fence({"objections": objs}))
    _, out, queries = hc._parse_legs(rd, {"Gemini": sha}, ["S1"])
    assert sorted(queries.values()) == sorted([a, b])
    assert out[0]["query_id"] != out[1]["query_id"] == out[2]["query_id"]


# F7 SECRETS


def test_fixc_live_panel_env_is_an_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = {
        "KALSHI_TEST_SECRET": "k", "ANTHROPIC_API_KEY": "a", "ALPACA_API_SECRET_KEY": "p",
        "SLACK_BOT_TOKEN": "s", "DB_PASSWORD": "d", "OPENAI_API_KEY": "o",
        "SIBYL_DASHBOARD_ADMIN_KEY": "x",
    }  # fmt: skip
    for k, v in {**secrets, "GEMINI_API_KEY": "g", "MOONSHOT_API_KEY": "m"}.items():
        monkeypatch.setenv(k, v)
    calls: list[dict[str, Any]] = []
    hc.LivePanelRedTeam(
        panel_dir=tmp_path, runner=_runner(_good_shim_stdout(), calls=calls)
    ).consult(hc.ConsultRequest(question="q", context="c"))
    env = calls[0].get("env")
    assert isinstance(env, dict)
    assert not set(secrets) & set(env)
    assert env["GEMINI_API_KEY"] == "g" and env["MOONSHOT_API_KEY"] == "m"
    assert env["PATH"] == __import__("os").environ["PATH"]
    allowed = set(hc.PANEL_ENV_BASE) | set(hc.PANEL_KEY_NAMES)
    assert set(env) <= allowed


def test_fixc_panel_key_names_are_exactly_the_servers() -> None:
    import ast

    tree = ast.parse((hc.PANEL_DIR / "server.py").read_text(encoding="utf-8"))
    names: tuple[str, ...] = ()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_KEY_NAMES" for t in node.targets
        ):
            names = tuple(ast.literal_eval(node.value))
    assert names and tuple(hc.PANEL_KEY_NAMES) == names
    assert "ANTHROPIC_API_KEY" not in hc.PANEL_KEY_NAMES + hc.PANEL_ENV_BASE
    assert "OPENAI_API_KEY" not in hc.PANEL_KEY_NAMES + hc.PANEL_ENV_BASE


# F8 GRAVEYARD semantics


def test_fixc_a_prose_void_spec_does_not_bury_its_fingerprint(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    gy = _graveyard_rows(res.run_dir)
    uncited = gy["wx-uncited"]
    assert uncited["stage"] == "spec_validate" and uncited["fingerprint"] is None
    assert uncited["unburied_fingerprint"] == hs.spec_fingerprint(batch_specs()[2])
    # the same trade with its citation fixed is not refused by the graveyard
    fixed = dict(batch_specs()[2], mechanism="A quote survives 40 seconds (P001).")
    assert hs.spec_fingerprint(fixed) == uncited["unburied_fingerprint"]
    res2 = hc.run_cycle(
        tmp_path / "packets" / WEEK / "weather",
        tmp_path / "runs2" / "c2",
        llm=hc.FakeHuntLLM(generate=generator_text([fixed])),
        redteam=hc.FakeRedTeam({lab: EMPTY_LEG for lab in LABELS}),
        generator_model="g",
        adjudicator_model="a",
        graveyard_extra=[res.run_dir / "graveyard.jsonl"],
    )
    val = json.loads((res2.run_dir / "generate" / "validation.json").read_text())
    assert hs.refusals(val["specs"][0]["problems"]) == []
    assert res2.summary["survivors"] == ["wx-uncited"]


def test_fixc_a_dry_survivor_is_not_a_graveyard_row(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path)
    gy = _graveyard_rows(res.run_dir)
    assert "wx-survivor" not in gy
    index = GraveyardIndex.load(SEED_PATH, [res.run_dir / "graveyard.jsonl"])
    assert hs.spec_fingerprint(batch_specs()[0]) not in index.fingerprints
    # specs killed on evidence ARE buried
    assert gy["wx-killed"]["fingerprint"] == hs.spec_fingerprint(batch_specs()[4])
    assert gy["wx-confirmed"]["fingerprint"] == hs.spec_fingerprint(batch_specs()[1])
    assert hs.spec_fingerprint(batch_specs()[4]) in index.fingerprints
    report = (res.run_dir / "report.md").read_text(encoding="utf-8")
    assert "- G1 wx-survivor: dry_survivor" in report


# F10 KILL_QUERY_SHAPE stays enforced (pinned by test_kill_decision_* and
# test_cycle_kill_query_shape_and_sandbox_refusals_void_the_spec).


# F11 LiveHuntLLM timeout


def test_fixc_live_llm_scopes_the_cli_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    seen: list[str | None] = []

    class C(_Client):
        def __init__(self, **kw: Any) -> None:
            seen.append(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT"))
            super().__init__(**kw)

        def create(self, **kw: Any) -> _Resp:
            seen.append(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT"))
            return super().create(**kw)

    assert hc.GENERATOR_TIMEOUT_S == 900.0
    monkeypatch.setenv("SIBYL_CLAUDE_CLI_TIMEOUT", "120")
    llm = hc.LiveHuntLLM(client_factory=C)
    llm.generate(hc.LlmRequest("generator", "m", "s", "p"))
    assert seen == ["900", "900"] and os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"] == "120"
    monkeypatch.delenv("SIBYL_CLAUDE_CLI_TIMEOUT")
    seen.clear()

    class Boom(C):
        def create(self, **kw: Any) -> _Resp:
            raise RuntimeError("cli died")

    with pytest.raises(RuntimeError):
        hc.LiveHuntLLM(client_factory=Boom).adjudicate(hc.LlmRequest("adjudicator", "m", "s", "p"))
    assert seen == ["900"] and "SIBYL_CLAUDE_CLI_TIMEOUT" not in os.environ


# ── fix_C sweep: each kills a mutant of the fixes that survived the first sweep ──


def test_fixc_a_multiline_refusal_has_no_quotable_line() -> None:
    # kills quotable-no-footer-check: only a render_result table (footer last) has rows
    results = {"O001": "REFUSED SQL_ERROR: near x\nsecond line\nthird line\n"}
    one = {"objection_id": "O001", "label": "CONFIRMED", "quoted_result_line": "second line"}
    got = hc.check_rulings("```json\n" + json.dumps({"rulings": [one]}) + "\n```", results)
    assert got["O001"]["downgraded"] == "QUOTE_NOT_IN_RESULT"


def test_fixc_a_bad_kill_query_shape_does_not_bury_the_fingerprint(tmp_path: Path) -> None:
    # kills bury-kq-any-reason: only KILLED_BY_KILL_QUERY buries at the kill_query stage
    shape = spec("wx-survivor", logic="a", kill_query="SELECT count(*) AS n FROM wx_quotes")
    res, _, _ = run(tmp_path, gen=generator_text([shape]))
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert (row["stage"], row["reason_code"]) == ("kill_query", "KILL_QUERY_SHAPE")
    assert row["fingerprint"] is None and row["unburied_fingerprint"] == hs.spec_fingerprint(shape)
    assert hc.buries_fingerprint("kill_query", "KILLED_BY_KILL_QUERY")
    assert hc.buries_fingerprint("adjudicate", "DEPENDENCE")
    for stage, reason in (
        ("kill_query", "KILL_QUERY_SHAPE"), ("spec_validate", "KILLED_BY_KILL_QUERY"),
        ("red_team", hc.PANEL_QUORUM_FAILED), ("spec_validate", "UNCITED_NUMBER"),
    ):  # fmt: skip
        assert not hc.buries_fingerprint(stage, reason)


def test_fixc_an_unmanifested_derived_file_is_raw_tampered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # kills derive-rewrite: a planted file where a derived one goes is tampering, not data
    original = hc.RunDir.write

    def crashing(self: hc.RunDir, stage: str, rel: str, text: str) -> str:
        if rel == "redteam/panel_raw.md":
            raise KeyboardInterrupt("crash")
        return original(self, stage, rel, text)

    monkeypatch.setattr(hc.RunDir, "write", crashing)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path)
    monkeypatch.setattr(hc.RunDir, "write", original)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    (run_dir / "redteam" / "panel_raw.md").write_text("planted", encoding="utf-8")
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path)
    assert e.value.code == "RAW_TAMPERED"


def test_fixc_a_consistently_edited_derived_file_and_manifest_is_raw_tampered(
    tmp_path: Path,
) -> None:
    # kills derive-no-sha-check: the derivation from the recorded stdout is the oracle
    run_dir = _crash_in_adjudicate(tmp_path)
    raw = run_dir / "redteam" / "panel_raw.md"
    raw.chmod(0o644)
    raw.write_text("edited", encoding="utf-8")
    man = run_dir / "manifest.jsonl"
    rows = [json.loads(x) for x in man.read_text().splitlines()]
    for r in rows:
        if r["path"] == "redteam/panel_raw.md":
            r["sha256"] = _sha("edited")
    man.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path)
    assert e.value.code == "RAW_TAMPERED"


def test_fixc_a_nonzero_exit_with_a_well_formed_reply_still_fails(tmp_path: Path) -> None:
    # kills nonzero-not-raised: the shim's exit 5 (every leg errored) carries legs too
    stdout = json.dumps(
        _shim_reply(error="ALL_LEGS_ERRORED", legs={lab: "[ERROR] x" for lab in LABELS})
    )
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(stdout, rc=5))
    with pytest.raises(hc.PanelError, match="exited 5"):
        run(tmp_path, gen=_one_survivor(), redteam=rt)
    assert not (tmp_path / "runs" / "2026-W42-c1" / "report.md").exists()


# Re-check: run_cycle drives the batch validator and bounds the seen ranges by the packet


def _empty_panel() -> hc.FakeRedTeam:
    return hc.FakeRedTeam({lab: EMPTY_LEG for lab in LABELS})


def test_cycle_refuses_the_second_spec_of_a_duplicate_fingerprint(tmp_path: Path) -> None:
    first = spec("wx-survivor", logic="running max >= floor + 2")
    twin = copy.deepcopy(first)
    twin["name"] = "wx-survivor-twin"
    assert hs.spec_fingerprint(twin) == hs.spec_fingerprint(first)
    res, _, _ = run(tmp_path, gen=generator_text([first, twin]), redteam=_empty_panel())
    v = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    assert [s["refused"] for s in v["specs"]] == [False, True]
    assert v["specs"][1]["problems"][0].startswith("DUPLICATE_IN_BATCH:G1 ")
    assert res.summary["survivors"] == ["wx-survivor"]


def test_cycle_refuses_data_seen_after_the_packets_train_end(tmp_path: Path) -> None:
    late = spec("wx-survivor", logic="running max >= floor + 2")
    late["provenance"]["inspired_by_data_seen"] = [{"start": "2026-10-12", "end": "2026-10-12"}]
    res, _, rt = run(tmp_path, gen=generator_text([late]), redteam=_empty_panel())
    v = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    assert v["specs"][0]["refused"] is True
    problems = v["specs"][0]["problems"]
    assert any(p.startswith("SEEN_NOT_A_RANGE:item 0 2026-10-12..2026-10-12") for p in problems)
    assert rt.calls == [] and res.summary["survivors"] == []


def test_cycle_accepts_data_seen_up_to_the_train_end(tmp_path: Path) -> None:
    edge = spec("wx-survivor", logic="running max >= floor + 2")
    edge["provenance"]["inspired_by_data_seen"] = [{"start": "2026-10-01", "end": TE}]
    res, _, _ = run(tmp_path, gen=generator_text([edge]), redteam=_empty_panel())
    v = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    assert v["specs"][0]["problems"] == [] and res.summary["survivors"] == ["wx-survivor"]


def test_panel_quorum_failure_is_retryable_and_never_buried(tmp_path: Path) -> None:  # T2a
    rt = hc.FakeRedTeam({lab: f"[ERROR] {lab} raised: x" for lab in LABELS})
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=rt)
    assert res.summary["panel_quorum_failed"] is True and res.summary["survivors"] == []
    assert (res.run_dir / "graveyard.jsonl").read_text() == ""
    # a retry in a new run dir is not refused by anything the outage left behind
    retry, _, rt2 = run(tmp_path, gen=_one_survivor(), redteam=_empty_panel(), run_name="c2")
    assert len(rt2.calls) == 1 and retry.summary["survivors"] == ["wx-survivor"]
    assert retry.summary["panel_quorum_failed"] is False and retry.summary["retryable"] == []


def test_panel_env_keeps_what_the_legs_need() -> None:  # T2b
    # The codex (OpenAI) leg authenticates from HOME / CODEX_HOME; the six paid legs read
    # their keys from this env, because server.py's walk-up .env is found only when the
    # tool dir sits under a checkout that has one (a worktree has none).
    src = {"HOME": "/h", "CODEX_HOME": "/h/.codex", "PATH": "/bin", "TMPDIR": "/t"}
    src |= {k: "v" for k in hc.PANEL_KEY_NAMES}
    env = hc.panel_env(src)
    assert {"HOME", "CODEX_HOME", "PATH", "TMPDIR", *hc.PANEL_KEY_NAMES} <= set(env)
    assert env["HOME"] == "/h" and env["CODEX_HOME"] == "/h/.codex"


# ── panel round 1 fold (A1, A7, A9, A10, A11): each test was red before its fix ──────


class _Interrupted(BaseException):
    """Stands in for SIGTERM / Ctrl-C arriving while a paid call is in flight."""


class _PaidThenDies:
    """A red team whose legs are called (and billed), then the process dies before
    anything is recorded."""

    def __init__(self) -> None:
        self.calls = 0

    def consult_raw(self, req: hc.ConsultRequest) -> hc.RawConsult:
        self.calls += 1
        raise _Interrupted()


def test_r1_a1_a_panel_call_killed_in_flight_is_never_paid_again(tmp_path: Path) -> None:
    first = _PaidThenDies()
    with pytest.raises(_Interrupted):
        run(tmp_path, gen=_one_survivor(), redteam=first, extra=False)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    intent = json.loads((run_dir / "redteam/shim/attempt-1.intent.json").read_text())
    assert intent["backend"] == "_PaidThenDies" and len(intent["request_digest"]) == 64
    assert "redteam/shim/attempt-1.intent.json" in {r["path"] for r in _manifest(run_dir)}
    second = _empty_panel()
    with pytest.raises(hc.CycleError) as e:
        run(tmp_path, gen=_one_survivor(), redteam=second, extra=False)
    assert e.value.code == "PANEL_ATTEMPT_INCOMPLETE"
    assert first.calls + len(second.calls) == 1


def test_r1_a1_the_panel_intent_is_manifested_before_the_reply(tmp_path: Path) -> None:
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=_empty_panel(), extra=False)
    seq = {r["path"]: r["seq"] for r in _manifest(res.run_dir)}
    shim = "redteam/shim/attempt-1"
    assert seq[f"{shim}.intent.json"] < seq[f"{shim}.stdout.txt"] < seq[f"{shim}.json"]
    req = json.loads((res.run_dir / "redteam/request.json").read_text())
    intent = json.loads((res.run_dir / f"{shim}.intent.json").read_text())
    assert intent["request_digest"] == req["digest"] and intent["attempt"] == 1


class _LlmPaidThenDies:
    def __init__(self, die_on: str, adjudicate: Any = None) -> None:
        self.die_on = die_on
        self.calls: list[str] = []
        self._adj = adjudicate

    def generate(self, req: hc.LlmRequest) -> str:
        self.calls.append("generator")
        if self.die_on == "generator":
            raise _Interrupted()
        return _one_survivor() if self._adj is None else generator_text()

    def adjudicate(self, req: hc.LlmRequest) -> str:
        self.calls.append("adjudicator")
        raise _Interrupted()


def test_r1_a1_a_generator_call_killed_in_flight_is_never_made_again(tmp_path: Path) -> None:
    first = _LlmPaidThenDies("generator")
    with pytest.raises(_Interrupted):
        run(tmp_path, llm=first)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    assert (run_dir / "generate/intent.json").is_file()
    second = hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text)
    with pytest.raises(hc.CycleError) as e:
        run(tmp_path, llm=second)
    assert e.value.code == "GENERATOR_ATTEMPT_INCOMPLETE"
    assert first.calls == ["generator"] and second.calls == []


def test_r1_a1_an_adjudicator_call_killed_in_flight_is_never_made_again(tmp_path: Path) -> None:
    first = _LlmPaidThenDies("adjudicator", adjudicate=True)
    with pytest.raises(_Interrupted):
        run(tmp_path, llm=first)
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    seq = {r["path"]: r["seq"] for r in _manifest(run_dir)}
    assert seq["adjudicate/request.json"] < seq["adjudicate/intent.json"]
    second = hc.FakeHuntLLM(generate=generator_text(), adjudicate=adjudicate_text)
    with pytest.raises(hc.CycleError) as e:
        run(tmp_path, llm=second)
    assert e.value.code == "ADJUDICATOR_ATTEMPT_INCOMPLETE"
    assert first.calls == ["generator", "adjudicator"] and second.calls == []


def test_r1_a1_live_panel_decodes_undecodable_shim_bytes_with_replacement(tmp_path: Path) -> None:
    def runner(argv: Any, **kw: Any) -> subprocess.CompletedProcess[Any]:
        code = (
            'import sys; sys.stdout.buffer.write(b\'{"legs": "\\xff"}\');'
            " sys.stderr.buffer.write(b'warn \\xfe')"
        )
        return subprocess.run([sys.executable, "-c", code], **kw)

    raw = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=runner).consult_raw(
        hc.ConsultRequest(question="q", context="c")
    )
    assert raw.returncode == 0
    assert raw.stdout == '{"legs": "\ufffd"}' and raw.stderr == "warn \ufffd"


def test_r1_a1_a_lone_surrogate_leg_is_recorded_and_derived(tmp_path: Path) -> None:
    # The shim emits ensure_ascii JSON, so a lone surrogate arrives as the escape \ud800;
    # the derived leg file must still be writable as UTF-8.
    legs = {lab: EMPTY_LEG for lab in LABELS}
    legs["Kimi"] = "ok \ud800 " + EMPTY_LEG
    stdout = json.dumps(_shim_reply(legs=legs), ensure_ascii=True)
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(stdout))
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=rt, extra=False)
    kimi = (res.run_dir / "redteam/legs/Kimi.txt").read_text(encoding="utf-8")
    assert kimi.startswith("ok ? ") and res.summary["survivors"] == ["wx-survivor"]


def test_2635_f2_a_lone_surrogate_in_meta_is_scrubbed_in_keys_and_values(tmp_path: Path) -> None:
    # #2635 F2: meta is scrubbed like the legs (every string, keys too, at any depth), so
    # reply_meta.json derives as UTF-8 and the resume re-derives it without a second call.
    legs = {lab: EMPTY_LEG for lab in LABELS}
    status = {"binary": "/opt/\udcff/codex", "k\ud800": ["a\udfff", {"n": 1}]}
    reply = _shim_reply(legs=legs, status=status, **{"top\udcfe": "v\ud801"})
    stdout = json.dumps(reply, ensure_ascii=True)
    calls: list[dict[str, Any]] = []
    rt = hc.LivePanelRedTeam(panel_dir=tmp_path, runner=_runner(stdout, calls=calls))
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=rt, extra=False)
    run(tmp_path, gen=_one_survivor(), redteam=rt, extra=False)  # the resume is clean too
    meta = json.loads((res.run_dir / "redteam/reply_meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == {"binary": "/opt/?/codex", "k?": ["a?", {"n": 1}]}
    assert meta["top?"] == "v?" and len(calls) == 1


def test_2635_f8_a_ctrl_c_during_the_panel_kills_the_whole_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #2635 F8: KeyboardInterrupt out of communicate() while a grandchild is alive. On a
    # KeyboardInterrupt, Popen.__exit__ waits only 0.25 s for the DIRECT child, so without
    # run_in_new_session's BaseException arm the whole group keeps running (and paying).
    child = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "print(p.pid, flush=True); p.wait()"
    )
    seen: dict[str, Any] = {}

    class _CtrlC(subprocess.Popen):  # type: ignore[type-arg]
        def communicate(self, input: Any = None, timeout: Any = None) -> Any:  # noqa: A002
            assert self.stdout is not None
            seen["child"], seen["grandchild"] = self, int(self.stdout.readline().split()[0])
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", _CtrlC)
    try:
        with pytest.raises(KeyboardInterrupt):
            hc.run_in_new_session([sys.executable, "-c", child], input="", timeout=30.0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            alive = [] if seen["child"].poll() is not None else ["child"]
            try:
                os.kill(seen["grandchild"], 0)
                alive.append("grandchild")
            except ProcessLookupError:
                pass
            if not alive:
                break
            time.sleep(0.05)
        assert not alive, f"process group {seen['child'].pid} survived Ctrl-C: {alive} alive"
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError, KeyError):
            os.killpg(seen["child"].pid, signal.SIGKILL)


def test_r1_a11_live_panel_timeout_kills_the_whole_process_group() -> None:
    child = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "print(p.pid, flush=True); p.wait()"
    )
    with pytest.raises(subprocess.TimeoutExpired) as e:
        hc.run_in_new_session([sys.executable, "-c", child], input="", timeout=2.0, env=None)
    out = e.value.stdout or e.value.output
    grandchild = int((out.decode() if isinstance(out, bytes) else out).split()[0])
    deadline = time.monotonic() + 5
    alive = True
    while alive and time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
    assert not alive, f"grandchild {grandchild} survived the timeout"


def test_r1_a11_the_live_panel_runs_the_shim_in_its_own_session() -> None:
    assert hc.LivePanelRedTeam()._runner is hc.run_in_new_session


def test_r1_a7_legs_that_are_not_the_panel_labels_are_refused(tmp_path: Path) -> None:
    legs = {f"Bogus{i}": EMPTY_LEG for i in range(7)}
    with pytest.raises(hc.AdjudicationRefused) as e:
        run(tmp_path, gen=_one_survivor(), redteam=hc.FakeRedTeam(legs), extra=False)
    assert e.value.code == "LEGS_INCOMPLETE" and "Bogus0" in str(e.value)


def test_r1_a9_a_line_separator_inside_a_cell_is_not_a_line_break() -> None:
    text = hc.render_result(("a", "b"), [("left\u2028FAKE", 1)])
    assert "FAKE | 1" not in hc._quotable(text)
    assert hc._quotable(text) == {"left\u2028FAKE | 1"}


def test_r1_a10_a_quorum_failure_lists_specs_as_unjudged_not_killed(tmp_path: Path) -> None:
    legs = {lab: "[ERROR] down" for lab in LABELS}
    legs["Gemini"] = EMPTY_LEG
    res, _, _ = run(tmp_path, gen=_one_survivor(), redteam=hc.FakeRedTeam(legs), extra=False)
    v = json.loads((res.run_dir / "adjudicate" / "verdicts.json").read_text())
    assert v["panel_quorum_failed"] is True
    assert v["killed_specs"] == {} and v["unjudged_specs"] == ["S1"]


def test_r1_a11_objections_and_queries_are_capped_and_the_overflow_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hc, "MAX_OBJECTIONS_PER_LEG", 3)
    monkeypatch.setattr(hc, "MAX_DISTINCT_QUERIES", 4)
    rd = hc.RunDir(tmp_path / "r")

    def objs(prefix: str, n: int) -> str:
        return _fence({"objections": [
            {"spec": "S1", "kill": True, "confirming_query": f"SELECT {prefix}{i}"}
            for i in range(n)
        ]})  # fmt: skip

    legs = {
        "Gemini": rd.write("red_team", "redteam/legs/Gemini.txt", objs("g", 5)),
        "Kimi": rd.write("red_team", "redteam/legs/Kimi.txt", objs("k", 3)),
    }
    _status, out, queries = hc._parse_legs(rd, legs, ["S1"])
    assert [o["status"] for o in out if o["leg"] == "Gemini"] == [
        "TESTED", "TESTED", "TESTED", "OVER_LEG_CAP", "OVER_LEG_CAP",
    ]  # fmt: skip
    assert [o["status"] for o in out if o["leg"] == "Kimi"] == [
        "TESTED", "OVER_QUERY_CAP", "OVER_QUERY_CAP",
    ]  # fmt: skip
    assert len(queries) == 4
    assert all(o["query_id"] is None for o in out if o["status"].startswith("OVER_"))


def test_adjudicator_prompt_calls_the_batch_check_informational() -> None:
    """PLAN §20 #14: the batch check is reported, never a gate, and the prompt says so."""
    text = (Path(hc.__file__).parent / "hunt_prompts" / "adjudicator.md").read_text()
    assert "fails the batch check" not in text
    flat = " ".join(text.split())
    assert (
        "The batch check (at least one REFUTED objection) is informational: it is reported and does not block."
        in flat
    )


# ── the generator sees every sandbox column (cycle 1b attempt 2: `v.result`) ──────────


def test_sandbox_schema_renders_every_column_in_packet_order() -> None:
    packet = {
        "sandbox": {
            "tables": {
                "wx_verdicts": {"columns": [["ticker", "TEXT"], ["venue_result", "TEXT"]]},
                "wx_quotes": {"columns": [["yes_ask", "INTEGER"], ["ttc_h", "REAL"]]},
            }
        }
    }
    assert hc._sandbox_schema(json.dumps(packet)) == (
        "- wx_verdicts(ticker TEXT, venue_result TEXT)\n- wx_quotes(yes_ask INTEGER, ttc_h REAL)"
    )


@pytest.mark.parametrize(
    "packet",
    [
        "not json",
        "[]",
        json.dumps({}),
        json.dumps({"sandbox": None}),
        json.dumps({"sandbox": {"tables": {}}}),
        json.dumps({"sandbox": {"tables": []}}),
        json.dumps({"sandbox": {"tables": {"t": {}}}}),
        json.dumps({"sandbox": {"tables": {"t": {"columns": []}}}}),
        json.dumps({"sandbox": {"tables": {"t": {"columns": [["a"]]}}}}),
        json.dumps({"sandbox": {"tables": {"t": {"columns": [["a", ""]]}}}}),
        json.dumps({"sandbox": {"tables": {"t": {"columns": ["a TEXT"]}}}}),
        json.dumps({"sandbox": {"tables": {"t": {"columns": [["a", 1]]}}}}),
        json.dumps({"sandbox": {"tables": {"": {"columns": [["a", "TEXT"]]}}}}),
    ],
)
def test_sandbox_schema_fails_closed_on_no_tables_or_a_malformed_shape(packet: str) -> None:
    with pytest.raises(hc.CycleError) as exc:
        hc._sandbox_schema(packet)
    assert exc.value.code == "SANDBOX_SCHEMA"


def test_cycle_generator_prompt_carries_the_fixture_packets_sandbox_columns(
    tmp_path: Path,
) -> None:
    _, llm, _ = run(tmp_path)
    gen = llm.calls[0]
    for name, _type in QUOTE_COLUMNS:
        assert re.search(rf"\b{name}\b", gen.prompt.split("DATA CARD", 1)[0]), name
    assert f"- wx_verdicts({VCOLS})" in gen.prompt


def test_cycle_red_team_context_carries_the_fixture_packets_sandbox_columns(
    tmp_path: Path,
) -> None:
    _, _, rt = run(tmp_path)
    (consult,) = rt.calls
    ctx = json.loads(consult.context)
    cols = ", ".join(f"{n} {t}" for n, t in QUOTE_COLUMNS)
    assert ctx["sandbox_schema"] == [
        f"- wx_quotes({cols})",
        f"- wx_verdicts({VCOLS})",
    ]
    assert "sandbox_schema" in hs.load_prompt("redteam").split(hs.ADDENDUM_MARKER, 1)[1]


# ── PLAN §20 #3 + tau's population gate: TRAIN check after the kill query ──────────
#
# The gate runs the spec's catalog rule once on TRAIN (the harness's own weather view) and
# requires its fills to be EXACTLY the kill query's population: n_rows rows AND n_units
# clusters. Only then is R_train computed. The W43 fixture (13 events, every row) is the
# real view; the cluster floor is the kill query's business, so the gate is driven directly.

W43_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hunt_weather_w43"
W43_SANDBOX = (
    Path(__file__).resolve().parents[3].parent / "sibyl" / ".claude" / "handoff"
    / "2026-10-22" / "pr3_cycle1b" / "packets_A" / "2026-W43" / "weather" / "train.sqlite"
)  # fmt: skip
W43_SHA256 = "b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815"
W43_DDL = (
    "CREATE TABLE wx_quotes (prediction_id TEXT, ticker TEXT, event_ticker TEXT, series TEXT,"
    " target_date TEXT, predicted_at TEXT, quote_observed_at TEXT, yes_bid INTEGER,"
    " yes_ask INTEGER, quote_age_s INTEGER, ttc_h REAL, cluster_key TEXT) STRICT",
    "CREATE TABLE wx_verdicts (ticker TEXT, event_ticker TEXT, series TEXT, target_date TEXT,"
    " venue_result TEXT, venue_expiration_value REAL, venue_value_label TEXT, geometry TEXT)"
    " STRICT",
)  # fmt: skip
G1_WHERE = (
    "yes_ask BETWEEN 41 AND 60 AND ttc_h >= 24 AND ttc_h < 48"
    " AND yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid"
)
#: The generator's kill-query shape over the G1 band; ``{rows}`` / ``{units}`` let a test
#: shift either count by one while the other stays exact.
KQ_G1 = (
    "SELECT 0 AS killed, count(DISTINCT cluster_key){units} AS n_units,"
    " count(*){rows} AS n_rows FROM wx_quotes WHERE " + G1_WHERE
)


def _w43_db(tmp_path: Path, *, edit: str | None = None) -> Path:
    import sqlite3

    db = tmp_path / "w43.sqlite"
    con = sqlite3.connect(db)
    for ddl in W43_DDL:
        con.execute(ddl)
    for table in ("quotes", "verdicts"):
        rows = json.loads((W43_FIXTURE / f"{table}.json").read_text())
        cols = sorted(rows[0])
        con.executemany(
            f"INSERT INTO wx_{table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [tuple(r[c] for c in cols) for r in rows],
        )
    # the fixture predates the cluster key: e2's reference is per event (partition "event")
    con.execute("UPDATE wx_quotes SET cluster_key = event_ticker")
    if edit:
        con.execute(edit)
    con.commit()
    con.close()
    return db


def _event_keyed_copy(src: Path, tmp_path: Path) -> Path:
    """A copy of a pre-cluster-key sandbox with ``cluster_key = event_ticker`` (the
    ``event`` partition), so a reference measured per event still reproduces."""
    import shutil
    import sqlite3

    db = tmp_path / "keyed.sqlite"
    shutil.copyfile(src, db)
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE wx_quotes ADD COLUMN cluster_key TEXT")
    con.execute("UPDATE wx_quotes SET cluster_key = event_ticker")
    con.commit()
    con.close()
    return db


def _kill_row(db: Path, sql: str) -> tuple[list[str], tuple[Any, ...]]:
    import sqlite3

    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description]
        (row,) = cur.fetchall()
    finally:
        con.close()
    return cols, row


def _g1_spec(**params: Any) -> dict[str, Any]:
    s = spec("wx-survivor", logic="G1")
    s["signal"]["params"].update(params)
    return s


@pytest.fixture
def no_estimate(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """hunt.train_estimate replaced by a tripwire: a call is recorded and fails the test."""
    calls: list[Any] = []

    def boom(*a: Any, **k: Any) -> float:
        calls.append(a)
        raise AssertionError("train_estimate called on an unmatched population")

    monkeypatch.setattr(hunt, "train_estimate", boom)
    return calls


def test_train_check_matched_population_computes_r_train_and_the_cap(tmp_path: Path) -> None:
    db = _w43_db(tmp_path)
    s = _g1_spec()
    check = hc.train_check("weather", s, db, *_kill_row(db, KQ_G1.format(rows="", units="")))
    want = hunt_weather.r_train(s, hunt_rules.rule_for(s), db)
    assert want is not None and want > 0
    assert check.code is None
    assert (check.rule_rows, check.rule_clusters) == (30, 11)
    assert (check.kill_rows, check.kill_units) == (30, 11)
    assert check.r_train == want
    assert check.cap_c == min(hs.TARGET_CAP_C, 0.5 * want)


@pytest.mark.parametrize("delta", ["+1", "-1"])
def test_train_check_off_by_one_rows_refuses_without_r_train(
    tmp_path: Path, delta: str, no_estimate: list[Any]
) -> None:
    db = _w43_db(tmp_path)
    check = hc.train_check(
        "weather", _g1_spec(), db, *_kill_row(db, KQ_G1.format(rows=f" {delta}", units=""))
    )
    assert check.code == hc.POP_MISMATCH
    assert (check.rule_rows, check.rule_clusters) == (30, 11)
    assert (check.kill_rows, check.kill_units) == (30 + int(delta), 11)
    assert check.r_train is None and check.cap_c is None and no_estimate == []


@pytest.mark.parametrize("delta", ["+1", "-1"])
def test_train_check_off_by_one_clusters_with_equal_rows_refuses_without_r_train(
    tmp_path: Path, delta: str, no_estimate: list[Any]
) -> None:
    db = _w43_db(tmp_path)
    check = hc.train_check(
        "weather", _g1_spec(), db, *_kill_row(db, KQ_G1.format(rows="", units=f" {delta}"))
    )
    assert check.code == hc.POP_MISMATCH
    assert (check.kill_rows, check.kill_units) == (30, 11 + int(delta))
    assert check.r_train is None and check.cap_c is None and no_estimate == []


def test_train_check_a_different_two_sidedness_is_a_mismatch(
    tmp_path: Path, no_estimate: list[Any]
) -> None:
    """The kill query requires a two-sided book; the rule does not (48 / 13 vs 30 / 11)."""
    db = _w43_db(tmp_path)
    check = hc.train_check(
        "weather", _g1_spec(require_two_sided=False), db,
        *_kill_row(db, KQ_G1.format(rows="", units="")),
    )  # fmt: skip
    assert check.code == hc.POP_MISMATCH
    assert (check.rule_rows, check.rule_clusters, check.kill_rows) == (48, 13, 30)
    assert no_estimate == []


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        ("SELECT 0 AS killed, 11 AS n_units FROM wx_quotes LIMIT 1", "no 'n_rows' column"),
        ("SELECT 0 AS killed, 11 AS n_units, NULL AS n_rows", "n_rows=None"),
        ("SELECT 0 AS killed, 11 AS n_units, 30.0 AS n_rows", "n_rows=30.0"),
        ("SELECT 0 AS killed, 30 AS n_rows", "no 'n_units' column"),
    ],
)
def test_train_check_needs_integer_row_and_unit_counts(
    tmp_path: Path, sql: str, why: str, no_estimate: list[Any]
) -> None:
    db = _w43_db(tmp_path)
    check = hc.train_check("weather", _g1_spec(), db, *_kill_row(db, sql))
    assert check.code == hc.POP_NO_COUNTS and why in check.detail
    assert check.rule_rows is None and no_estimate == []


def test_train_check_nfl_has_no_train_book_here_and_refuses(
    tmp_path: Path, no_estimate: list[Any]
) -> None:
    db = _w43_db(tmp_path)
    check = hc.train_check("nfl", _g1_spec(), db, *_kill_row(db, KQ_G1.format(rows="", units="")))
    assert check.code == hc.POP_UNAVAILABLE and "nfl" in check.detail
    assert check.r_train is None and no_estimate == []


def test_train_check_a_rule_ref_refusal_is_recorded_not_raised(
    tmp_path: Path, no_estimate: list[Any]
) -> None:
    db = _w43_db(tmp_path)
    s = _g1_spec(ask_lo_c=70)  # an inverted band: rule_for refuses
    check = hc.train_check("weather", s, db, *_kill_row(db, KQ_G1.format(rows="", units="")))
    assert check.code == "RULE_REF" and "inverted" in check.detail
    assert no_estimate == []


def test_train_check_a_rule_bug_is_recorded_not_raised(
    tmp_path: Path, no_estimate: list[Any]
) -> None:
    """A G1-band quote with no ttc_h: the rule refuses the run (no ttc_h, no close_ts)."""
    db = _w43_db(
        tmp_path,
        edit="UPDATE wx_quotes SET ttc_h = NULL WHERE rowid = (SELECT min(rowid) FROM wx_quotes"
        " WHERE yes_ask BETWEEN 41 AND 60)",
    )
    check = hc.train_check(
        "weather", _g1_spec(), db, (["killed", "n_units", "n_rows"]), (0, 11, 30)
    )
    assert check.code == hc.RULE_RUN_REFUSED and "ttc_h" in check.detail
    assert no_estimate == []


@pytest.mark.parametrize(
    ("edit", "code"),
    [
        ("DELETE FROM wx_verdicts", hc.R_TRAIN_NONE),
        ("UPDATE wx_verdicts SET venue_result = 'no'", hc.R_TRAIN_NOT_POSITIVE),
    ],
)
def test_train_check_r_train_none_or_not_positive_refuses_never_defaults(
    tmp_path: Path, edit: str, code: str
) -> None:
    db = _w43_db(tmp_path, edit=edit)
    check = hc.train_check(
        "weather", _g1_spec(), db, *_kill_row(db, KQ_G1.format(rows="", units=""))
    )
    assert check.code == code
    assert (check.rule_rows, check.rule_clusters) == (30, 11)  # the population matched
    assert check.cap_c is None


@pytest.mark.skipif(not W43_SANDBOX.exists(), reason="the W43 handoff sandbox is not here")
@pytest.mark.parametrize(
    ("two", "counts", "r_train"), [(False, (597, 178), 8.31), (True, (579, 176), 7.64)]
)
def test_train_check_on_the_full_w43_sandbox_reproduces_e2s_reference(
    two: bool, counts: tuple[int, int], r_train: float, tmp_path: Path
) -> None:
    """e2's #2662 reference on real W43 TRAIN (band_ttc_side, YES 41-60c, ttc [24, 48))."""
    assert hashlib.sha256(W43_SANDBOX.read_bytes()).hexdigest() == W43_SHA256
    db = _event_keyed_copy(W43_SANDBOX, tmp_path)
    where = "yes_ask BETWEEN 41 AND 60 AND ttc_h >= 24 AND ttc_h < 48"
    if two:
        where += " AND yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid"
    sql = (
        "SELECT 0 AS killed, count(DISTINCT cluster_key) AS n_units, count(*) AS n_rows"
        f" FROM wx_quotes WHERE {where}"
    )
    check = hc.train_check("weather", _g1_spec(require_two_sided=two), db, *_kill_row(db, sql))
    assert check.code is None
    assert (check.rule_rows, check.rule_clusters) == counts
    assert check.r_train is not None and round(check.r_train, 2) == r_train
    assert check.cap_c == 0.5 * check.r_train  # below 5c: half the TRAIN edge binds


def test_cycle_survivors_carry_r_train_and_the_cap_in_the_report(tmp_path: Path) -> None:
    res, _llm, rt = run(tmp_path)
    checks = json.loads((res.run_dir / "train" / "checks.json").read_text())
    assert sorted(checks) == ["G1", "G2"]  # the two kill-query survivors
    want = (40 * 47 - 20 * 53) / 60
    for c in checks.values():
        assert c["code"] is None
        assert (c["rule_rows"], c["rule_clusters"]) == (N_BAND, N_BAND)
        assert (c["kill_rows"], c["kill_units"]) == (N_BAND, N_BAND)
        assert c["r_train"] == pytest.approx(want) and c["cap_c"] == 5.0
    report = (res.run_dir / "report.md").read_text()
    assert "## TRAIN check: population gate, R_train and the cap" in report
    assert f"R_train={want:.4f}c; cap=5.0000c" in report
    assert "rule fills rows=60, clusters=60; kill query n_rows=60, n_units=60" in report
    assert "Stopped at the TRAIN check (population gate, R_train): 0 of 2" in report
    assert len(rt.calls) == 1  # matched survivors still reach the red team


def test_cycle_population_mismatch_stops_before_the_panel_and_never_estimates(
    tmp_path: Path, no_estimate: list[Any]
) -> None:
    kq = KQ_SURVIVE.replace("count(*) AS n_rows", "count(*) + 1 AS n_rows")
    one = [spec("wx-survivor", logic="off by one", kill_query=kq)]
    res, llm, rt = run(tmp_path, gen=generator_text(one))
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    assert no_estimate == []
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert (row["stage"], row["reason_code"]) == (hc.TRAIN_STAGE, hc.POP_MISMATCH)
    assert row["fingerprint"] is None  # the trade was not falsified: never buried
    assert res.summary["train_check_reasons"] == {hc.POP_MISMATCH: 1}
    assert res.summary["killed_by_query"] == 0
    report = (res.run_dir / "report.md").read_text()
    assert "rule fills rows=60, clusters=60; kill query n_rows=61, n_units=60" in report
    assert "R_train=NA; cap=NA" in report
    assert f"  - {hc.POP_MISMATCH}: 1 of 1" in report


def test_cycle_refuses_an_out_of_catalog_rule_ref_at_v7_and_unbound_params_at_train(
    tmp_path: Path,
) -> None:
    """The ref is hunt_spec V7's (spec_validate); the params bind in train_check. Each is
    RULE_REF once, at one stage: never the same check twice under two codes."""
    outside = spec("wx-survivor", logic="not in the catalog")
    outside["signal"]["rule_ref"] = "sibyl.research.hunt_rules:no_such_rule"
    unbound = spec("wx-confirmed", logic="missing a param")
    del unbound["signal"]["params"]["require_two_sided"]
    res, _llm, rt = run(tmp_path, gen=generator_text([outside, unbound]))
    assert rt.calls == []
    gy = _graveyard_rows(res.run_dir)
    assert (gy["wx-survivor"]["stage"], gy["wx-survivor"]["reason_code"]) == (
        "spec_validate", "RULE_REF"
    )  # fmt: skip
    assert (gy["wx-confirmed"]["stage"], gy["wx-confirmed"]["reason_code"]) == (
        hc.TRAIN_STAGE, "RULE_REF"
    )  # fmt: skip
    assert gy["wx-confirmed"]["fingerprint"] is None  # never buried
    validation = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    problems = {v["name"]: v["problems"] for v in validation["specs"]}
    assert [p for p in problems["wx-survivor"] if p.startswith("RULE_REF:")] == [
        p for p in problems["wx-survivor"] if "no_such_rule" in p and "catalog" in p
    ]
    assert len([p for p in problems["wx-survivor"] if p.startswith("RULE_REF:")]) == 1
    assert problems["wx-confirmed"] == []  # V7 checks the name, not the params
    checks = json.loads((res.run_dir / "train" / "checks.json").read_text())
    assert list(checks) == ["G2"] and "require_two_sided" in checks["G2"]["detail"]


# ── TARGET_ABOVE_CAP: a DRY survivor must be freeze-viable ─────────────────────


def _cap_case(tmp_path: Path) -> tuple[Path, dict[str, Any], float, float]:
    db = _w43_db(tmp_path)
    s = _g1_spec()
    want = hunt_weather.r_train(s, hunt_rules.rule_for(s), db)
    assert want is not None and want > 0
    return db, s, want, min(hs.TARGET_CAP_C, 0.5 * want)


def _freeze_cap_problems(s: dict[str, Any], db: Path) -> list[str]:
    """hunt.train_problems' own cap refusal for ``s`` (freeze's comparison)."""
    book, outcomes = hunt_weather.train_book(s, db)
    problems = hunt.train_problems(s, hunt_rules.rule_for(s), book, outcomes)
    return [p for p in problems if "exceeds min(5, 0.5 x the" in p]


def test_train_check_a_target_equal_to_the_cap_passes_as_freeze_passes_it(
    tmp_path: Path,
) -> None:
    """hunt.train_problems refuses only ``target > cap`` (hunt.py, train_problems)."""
    db, s, want, cap = _cap_case(tmp_path)
    s["target_effect_c"] = cap
    check = hc.train_check("weather", s, db, *_kill_row(db, KQ_G1.format(rows="", units="")))
    assert check.code is None, check.detail
    assert (check.r_train, check.cap_c) == (want, cap)
    assert _freeze_cap_problems(s, db) == []


def test_train_check_a_target_just_above_the_cap_is_refused_as_freeze_refuses_it(
    tmp_path: Path,
) -> None:
    db, s, want, cap = _cap_case(tmp_path)
    s["target_effect_c"] = math.nextafter(cap, math.inf)
    check = hc.train_check("weather", s, db, *_kill_row(db, KQ_G1.format(rows="", units="")))
    assert check.code == hc.TARGET_ABOVE_CAP
    assert (check.r_train, check.cap_c) == (want, cap)  # the report needs both
    assert repr(s["target_effect_c"]) in check.detail
    assert len(_freeze_cap_problems(s, db)) == 1


def test_cycle_a_target_above_the_cap_stops_before_the_panel_with_all_three_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R_train 3.0c -> cap 1.5c < the spec's 2.0c target: refused, never buried."""
    monkeypatch.setattr(hunt, "train_estimate", lambda *a, **k: 3.0)
    one = [spec("wx-survivor", logic="target above the cap")]
    res, llm, rt = run(tmp_path, gen=generator_text(one))
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert (row["stage"], row["reason_code"]) == (hc.TRAIN_STAGE, hc.TARGET_ABOVE_CAP)
    assert row["fingerprint"] is None  # the trade was not falsified: never buried
    assert res.summary["train_check_reasons"] == {hc.TARGET_ABOVE_CAP: 1}
    checks = json.loads((res.run_dir / "train" / "checks.json").read_text())
    c = checks["G1"]
    assert (c["code"], c["r_train"], c["cap_c"], c["target_effect_c"]) == (
        hc.TARGET_ABOVE_CAP, 3.0, 1.5, 2.0
    )  # fmt: skip
    report = (res.run_dir / "report.md").read_text()
    assert "R_train=3.0000c; cap=1.5000c" in report
    assert (
        "target_effect_c=2.0 vs cap=1.5000c (R_train=3.0000c): REFUSED TARGET_ABOVE_CAP" in report
    )
    assert f"  - {hc.TARGET_ABOVE_CAP}: 1 of 1" in report


def test_generator_prompt_renders_every_catalog_entry_from_code(tmp_path: Path) -> None:
    _, llm, _ = run(tmp_path)
    prompt = llm.calls[0].prompt
    block = prompt.split("RULE CATALOG", 1)[1].split("DATA CARD", 1)[0]
    for entry in hunt_rules.catalog():
        assert f'- {entry["name"]}: rule_ref "{entry["rule_ref"]}"' in block
        assert entry["doc"] in block
        for name, schema in entry["params"].items():
            assert f"    - {name} (" in block and schema["doc"] in block
    flat = " ".join(block.split())
    assert "(inclusive)" in flat and "100 - yes_bid" in flat  # the bought side's ask band
    assert "(half-open)" in flat and "ttc_h" in flat
    assert "require_two_sided (bool, required)" in flat
    addendum = " ".join(hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1].split())
    assert "RULE CATALOG" in addendum and "(RULE_REF)" in addendum
    assert f"`{hc.ROWS_COLUMN}`" in addendum and "POPULATION_MISMATCH" in addendum


# ── PLAN §20 #7: the red team sees only the cited card rows, plus the schema ─────────


def _cards(facts: list[str], terms: list[str], anomalies: list[str]) -> dict[str, str]:
    def rows(ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": i, "text": f"fact {i}"} for i in ids]

    packet = {"sandbox": {"tables": {"wx_quotes": {"columns": [["ticker", "TEXT"]]}}}}
    return {
        "packet": json.dumps(packet),
        "data_card": json.dumps({"holdout_rule": "secret", "notes": ["n"], "facts": rows(facts)}),
        "terms_card": json.dumps({"terms": rows(terms)}),
        "anomalies": json.dumps({"anomalies": rows(anomalies)}),
    }


def test_redteam_context_carries_only_the_cited_facts_and_the_schema() -> None:
    s = spec("wx-survivor", logic="x")  # cites P001 (mechanism), P002 (falsifier), T001
    s["kill_query"] = "SELECT 1 AS killed FROM wx_quotes WHERE ticker LIKE '%-T110'"
    s["venue_series"] = ["P999"]
    cards = _cards(["P001", "P002", "P003"], ["T001", "T002", "T110"], ["A001"])
    ctx = json.loads(hc._redteam_context([{"label": "S1", "spec": s}], cards))
    assert set(ctx) == {"specs", "sandbox_schema", "cited_facts"}
    assert [f["id"] for f in ctx["cited_facts"]] == ["P001", "P002", "T001"]
    assert ctx["sandbox_schema"] == ["- wx_quotes(ticker TEXT)"]
    text = json.dumps({k: v for k, v in ctx.items() if k != "specs"})
    for absent in ("P003", "T002", "T110", "A001", "secret", "holdout_rule"):
        assert absent not in text


def test_redteam_context_fails_closed_on_a_cited_id_missing_from_the_packet() -> None:
    s = spec("wx-survivor", logic="x")
    with pytest.raises(hc.CycleError) as exc:
        hc._redteam_context([{"label": "S1", "spec": s}], _cards(["P001"], ["T001"], []))
    assert exc.value.code == "REDTEAM_CITE_MISSING" and "P002" in exc.value.detail


def test_cycle_red_team_context_drops_the_full_cards(tmp_path: Path) -> None:
    _, _, rt = run(tmp_path)
    (consult,) = rt.calls
    ctx = json.loads(consult.context)
    assert "data_card" not in ctx and "terms_card" not in ctx
    assert [f["id"] for f in ctx["cited_facts"]] == ["P001", "P002", "T001"]
    assert "holdout_rule" not in consult.context and "suppression" not in consult.context


# ── N_FOR_TARGET_UNDERPOWERED: n_for_target at the row's own alpha ─────────────

ALPHA_1 = 0.0303964  # the slot-1 level 0.05*6/(pi^2) the G1 spec declared


def _floor_spec(*rows: dict[str, Any], target: float = 4.0) -> dict[str, Any]:
    s = spec("wx-survivor", logic="floor")
    s["target_effect_c"] = target
    s["detectable_effect"] = [
        {"n_clusters": 60, "sd_c": 44.7, "alpha": ALPHA_1, "date_reached": "2026-11-30",
         "decidable": True, **r}
        for r in rows
    ]  # fmt: skip
    return s


def test_n_floor_is_922_at_alpha_1_and_563_only_at_alpha_point_one() -> None:
    assert hc.n_floor(44.7, 4, ALPHA_1) == 922
    assert hc.n_floor(44.7, 4, 0.1) == 563  # the defect: sized at 0.1, declared alpha_1
    assert hc.FLOOR_POWER == 0.80


def test_power_floor_922_passes_and_921_refuses() -> None:
    assert hc.power_floor_check(_floor_spec({"n_for_target": 922})).code is None
    check = hc.power_floor_check(_floor_spec({"n_for_target": 921}))
    assert check.code == hc.N_FOR_TARGET_UNDERPOWERED
    assert "n_for_target=921 < floor_n=922" in check.detail


def test_power_floor_refuses_the_g1_shape() -> None:
    """alpha_1 declared, n sized at alpha 0.1 (563), sd 44.7, target 4: refused."""
    check = hc.power_floor_check(_floor_spec({"n_for_target": 563}))
    assert check.code == hc.N_FOR_TARGET_UNDERPOWERED
    assert "row 1: n_for_target=563 < floor_n=922" in check.detail
    assert check.rows == [
        {"row": 1, "alpha": ALPHA_1, "sd_c": 44.7, "n_for_target": 563, "floor_n": 922,
         "refused": True}
    ]  # fmt: skip


def test_power_floor_checks_every_decidable_row_and_skips_undecidable_ones() -> None:
    """Must-survive control: a comfortable decidable row passes, and an undecidable row
    with a low n is never refused; a second decidable row below its floor refuses."""
    ok = _floor_spec({"n_for_target": 2000}, {"n_for_target": 60, "decidable": False})
    check = hc.power_floor_check(ok)
    assert check.code is None, check.detail
    assert [r["row"] for r in check.rows] == [1]
    bad = _floor_spec({"n_for_target": 2000}, {"n_for_target": 900, "alpha": 0.007599})
    check = hc.power_floor_check(bad)
    assert check.code == hc.N_FOR_TARGET_UNDERPOWERED
    assert check.detail.startswith("row 2: n_for_target=900 < floor_n=")


def test_cycle_refuses_an_underpowered_spec_before_the_panel_unburied(tmp_path: Path) -> None:
    one = [_floor_spec({"n_for_target": 563}, target=2.0)]
    one[0]["detectable_effect"][0]["sd_c"] = 22.35  # floor 922 at target 2.0, as at 44.7 / 4
    res, llm, rt = run(tmp_path, gen=generator_text(one))
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert (row["stage"], row["reason_code"]) == (hc.TRAIN_STAGE, hc.N_FOR_TARGET_UNDERPOWERED)
    assert row["fingerprint"] is None  # the trade was not falsified: never buried
    assert not hc.buries_fingerprint(hc.TRAIN_STAGE, hc.N_FOR_TARGET_UNDERPOWERED)
    assert res.summary["train_check_reasons"] == {hc.N_FOR_TARGET_UNDERPOWERED: 1}
    c = json.loads((res.run_dir / "train" / "checks.json").read_text())["G1"]
    assert c["code"] is None  # the population gate passed; the floor alone refused
    assert c["power_floor"]["code"] == hc.N_FOR_TARGET_UNDERPOWERED
    assert c["power_floor"]["rows"][0]["floor_n"] == 922
    report = (res.run_dir / "report.md").read_text()
    assert f"REFUSED {hc.N_FOR_TARGET_UNDERPOWERED}: row 1: n_for_target=563 < floor_n=922" in (
        report
    )
    assert f"  - {hc.N_FOR_TARGET_UNDERPOWERED}: 1 of 1" in report


def test_cycle_power_floor_runs_without_a_matched_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POPULATION_UNAVAILABLE (a non-weather domain's state) still meets the floor, and
    the reach line says the rate is unavailable."""

    def unavailable(domain: str, s: Any, path: Path, cols: Any, row: Any) -> hc.TrainCheck:
        return hc.TrainCheck(hc.POP_UNAVAILABLE, "no TRAIN book", 60, 60)

    monkeypatch.setattr(hc, "train_check", unavailable)
    one = [_floor_spec({"n_for_target": 563})]
    one[0]["target_effect_c"] = 2.0
    one[0]["detectable_effect"][0]["sd_c"] = 22.35
    res, _, rt = run(tmp_path, gen=generator_text(one))
    assert rt.calls == []
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert row["reason_code"] == hc.N_FOR_TARGET_UNDERPOWERED
    report = (res.run_dir / "report.md").read_text()
    assert "floor_n=922; rate unavailable" in report


# ── the report-only reach line (gates nothing) ───────────────────────────────


def _floor_rows(*ns: int) -> list[dict[str, Any]]:
    return [{"row": k, "n_for_target": n, "floor_n": 100} for k, n in enumerate(ns, start=1)]


@pytest.fixture
def timebox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retired 2027-01-11 deadline, set again: the dormant gate's mechanism."""
    monkeypatch.setattr(hc, "TIMEBOX_DECISION_DATE", date(2027, 1, 11))


def test_the_time_box_is_retired_by_default() -> None:
    """dro 2026-10-23 18:19: "we dont have a firm deadline". No date gates a spec."""
    assert hc.TIMEBOX_DECISION_DATE is None
    line = hc.reach_line(_floor_rows(90, 10**6), 60, 30, date(2026, 11, 1))
    assert "n reached" in line and "date >" not in line  # reported, never flagged


@pytest.mark.usefixtures("timebox")
def test_reach_line_after_the_timebox_says_so_literally() -> None:
    """60 clusters over 30 days = 2/day; n 150 -> +75 days from the RUN date."""
    line = hc.reach_line(_floor_rows(90, 150), 60, 30, date(2026, 11, 1))
    assert "row 2 declares the largest n_for_target=150 of 2 decidable rows" in line
    assert "run_date=2026-11-01; n reached 2027-01-15 (run_date + 75 days)" in line
    assert line.endswith("date > 2027-01-11")


@pytest.mark.usefixtures("timebox")
def test_reach_line_on_or_before_the_timebox_has_no_flag() -> None:
    line = hc.reach_line(_floor_rows(150), 60, 30, date(2026, 10, 28))
    assert "n reached 2027-01-11" in line  # equal to the decision date: not after it
    assert "date > 2027-01-11" not in line


def test_reach_line_ceils_n_over_rate_exactly() -> None:
    line = hc.reach_line(_floor_rows(61), 60, 1, date(2026, 10, 1))
    assert "(run_date + 2 days)" in line  # ceil(61 / 60) = 2, not round
    assert "rate unavailable" in hc.reach_line(_floor_rows(61), None, None, date(2026, 10, 1))


def test_decision_span_days_is_first_to_last_decision_day_inclusive() -> None:
    def dec(i: str, day: int) -> hunt.Decision:
        return hunt.Decision(i, datetime(2026, 9, day, 16, tzinfo=UTC), f"c{i}", ("T",))

    book = hunt.Book([dec("a", 3), dec("b", 9), dec("x", 20)], {})
    fills = [hunt.Fill(i, f"c{i}", "T", "YES", 1, 50, 2) for i in ("a", "b")]
    assert hc._decision_span_days(book, fills) == 7  # 09-03..09-09; the unfilled 09-20 is out


def _q(ck: str, seen: str) -> dict[str, str]:
    return {"cluster_key": ck, "quote_observed_at": seen}


def test_the_cluster_rate_counts_clusters_over_hunt_days_with_no_horizon() -> None:
    quotes = [
        _q("2026-10-07|eastern", "2026-10-07T15:00:00Z"),
        _q("2026-10-07|eastern", "2026-10-07T16:00:00Z"),  # same cluster: one, not two
        _q("2026-10-08|central", "2026-10-08T15:00:00Z"),
        # 03:00Z on 10-12 is 10-11 on the hunt day basis (Kalshi ET): the span is 5, not 6
        _q("2026-10-11|western", "2026-10-12T03:00:00Z"),
    ]
    got = hc.cluster_rate(quotes, "nws")
    assert {k: v for k, v in got.items() if k != "note"} == {
        "partition": "nws", "clusters": 3, "train_days": 5, "clusters_per_day": 0.6,
    }  # fmt: skip
    assert "UPPER BOUND" in got["note"] and "not whether it may run" in got["note"]


def test_the_cluster_rate_rounds_to_four_places_and_no_quote_refuses() -> None:
    quotes = [_q(f"k{i}", f"2026-10-0{1 + i % 3}T15:00:00Z") for i in range(2)]
    quotes.append(_q("k2", "2026-10-03T15:00:00Z"))
    assert hc.cluster_rate(quotes, "event")["clusters_per_day"] == 1.0  # 3 over 3 days
    one = hc.cluster_rate([_q("a", "2026-10-01T15:00:00Z"), _q("b", "2026-10-03T15:00:00Z"),
                           _q("c", "2026-10-03T16:00:00Z"), _q("d", "2026-10-02T16:00:00Z"),
                           _q("e", "2026-10-02T17:00:00Z")], "event")  # fmt: skip
    assert one["clusters_per_day"] == 1.6667  # 5 / 3, rounded: not 1.67 nor 1.666
    with pytest.raises(hc.CycleError, match="CLUSTER_RATE"):
        hc.cluster_rate([], "nws")


def _pin_clock(monkeypatch: pytest.MonkeyPatch, stamp: str) -> None:
    monkeypatch.setattr(hc, "_utc_stamp", lambda: stamp)


@pytest.mark.usefixtures("timebox")
def test_cycle_reach_line_counts_from_the_run_date_not_train_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture's population is 60 clusters over 1 day, n 55 -> +1 day. From run.json's
    manifested day 2027-01-11 that is 2027-01-12 (after the time box); from the packet's
    train_end 2026-10-11 it would be 2026-10-12 (before it)."""
    _pin_clock(monkeypatch, "2027-01-11T23:59:59Z")
    res, _, _ = run(tmp_path)
    report = (res.run_dir / "report.md").read_text()
    assert "run_date=2027-01-11; n reached 2027-01-12 (run_date + 1 days); date > 2027-01-11" in (
        report
    )
    assert TE not in [ln for ln in report.splitlines() if "reach" in ln][0]


@pytest.mark.usefixtures("timebox")
def test_cycle_reach_line_the_day_before_has_no_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_clock(monkeypatch, "2027-01-10T00:00:00Z")
    res, _, _ = run(tmp_path)
    report = (res.run_dir / "report.md").read_text()
    assert "run_date=2027-01-10; n reached 2027-01-11" in report
    assert "date > 2027-01-11" not in report


def test_cycle_resume_on_a_later_day_renders_the_same_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_date is read back from run.json's manifest row, never the resume's clock."""
    _pin_clock(monkeypatch, "2026-10-22T10:00:00Z")
    res, _, _ = run(tmp_path)
    before = (res.run_dir / "report.md").read_bytes()
    _pin_clock(monkeypatch, "2026-12-31T10:00:00Z")
    res2, _, _ = run(tmp_path)  # resume: ensure() refuses a report that differs
    assert (res2.run_dir / "report.md").read_bytes() == before
    assert b"run_date=2026-10-22" in before


# ── CALENDAR_INFEASIBLE: dormant since 10-23 (TIMEBOX_DECISION_DATE None); set, it gates ──


def test_calendar_retired_never_refuses_and_still_reports_the_reach() -> None:
    cal = hc.calendar_check(_floor_rows(10**6, 150), 60, 30, date(2026, 10, 28))
    assert (cal.code, cal.checked, cal.deadline) == (None, False, None)
    assert (cal.row, cal.n_for_target, cal.reach, cal.days) == (2, 150, "2027-01-11", 75)
    assert cal.detail.startswith("calendar gate retired (no deadline): row 2 declares")
    assert "n reached 2027-01-11 (run_date + 75 days)" in cal.detail
    # no rate: still unchecked, with the rate wording
    assert (
        "rate unavailable" in hc.calendar_check(_floor_rows(9), None, 30, date(2026, 10, 28)).detail
    )


def test_cycle_with_no_deadline_sends_a_far_n_to_the_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """n 10**6 at 60 clusters/day is years away: n_for_target sets how long the forward
    test runs, not whether it may run."""
    _pin_clock(monkeypatch, "2026-10-23T12:00:00Z")
    res, _, rt = run(tmp_path, gen=generator_text(_calendar_pair(10**6)))
    c = json.loads((res.run_dir / "train" / "checks.json").read_text())["G1"]
    assert (c["code"], c["calendar"]["code"], c["calendar"]["checked"]) == (None, None, False)
    assert c["calendar"]["reach"] == "2072-06-10"  # reported as information
    assert len(rt.calls) == 1
    report = (res.run_dir / "report.md").read_text()
    assert "  - calendar gate retired (no deadline): row 1 declares" in report
    assert "CALENDAR_INFEASIBLE" not in report


@pytest.mark.usefixtures("timebox")
def test_calendar_reached_exactly_on_the_timebox_passes_and_one_day_later_refuses() -> None:
    """60 clusters / 30 days = 2/day from 2026-10-28: n 150 -> +75 days = 2027-01-11."""
    on = hc.calendar_check(_floor_rows(150), 60, 30, date(2026, 10, 28))
    assert (on.code, on.checked, on.reach, on.days) == (None, True, "2027-01-11", 75)
    assert on.deadline == hc.TIMEBOX_DECISION_DATE.isoformat() == "2027-01-11"
    late = hc.calendar_check(_floor_rows(150), 60, 30, date(2026, 10, 29))
    assert (late.code, late.reach) == ("CALENDAR_INFEASIBLE", "2027-01-12")
    assert late.code == hc.CALENDAR_INFEASIBLE
    assert "n reached 2027-01-12 (run_date + 75 days); deadline 2027-01-11: after it" in (
        late.detail
    )
    # the ceil is exact: n 151 at 2/day is 76 days, one day past from the passing run date
    assert hc.calendar_check(_floor_rows(151), 60, 30, date(2026, 10, 28)).code == (
        hc.CALENDAR_INFEASIBLE
    )


def test_calendar_rate_unavailable_is_unchecked_never_refused() -> None:
    for clusters, days in ((None, None), (60, None), (None, 30), (0, 30)):
        cal = hc.calendar_check(_floor_rows(10**9), clusters, days, date(2026, 12, 31))
        assert (cal.code, cal.checked) == (None, False)
        assert cal.detail == "calendar unchecked: rate unavailable (no matched TRAIN population)"
    assert hc.calendar_check([], 60, 30, date(2026, 10, 1)).checked is False


@pytest.mark.usefixtures("timebox")
def test_calendar_uses_the_smallest_decidable_n_one_reachable_row_is_enough() -> None:
    """Row 1 (n 150) lands 2027-01-11, row 2 (n 900) years later: passes on row 1, while
    the report-only reach line still reports row 2, the largest."""
    rows = _floor_rows(900, 150)
    cal = hc.calendar_check(rows, 60, 30, date(2026, 10, 28))
    assert (cal.code, cal.row, cal.n_for_target, cal.reach) == (None, 2, 150, "2027-01-11")
    assert "row 2 declares the smallest n_for_target=150 of 2 decidable rows" in cal.detail
    line = hc.reach_line(rows, 60, 30, date(2026, 10, 28))
    assert "row 1 declares the largest n_for_target=900" in line
    assert line.endswith("date > 2027-01-11")
    # both rows unreachable: refused, on the smallest
    both = hc.calendar_check(_floor_rows(900, 151), 60, 30, date(2026, 10, 28))
    assert (both.code, both.n_for_target) == (hc.CALENDAR_INFEASIBLE, 151)


def test_calendar_and_reach_line_share_one_date_helper() -> None:
    assert hc.reach_date(150, 60, 30, date(2026, 10, 28)) == (75, date(2027, 1, 11))
    assert hc.reach_date(61, 60, 1, date(2026, 10, 1)) == (2, date(2026, 10, 3))


def _calendar_spec(n_for_target: int) -> dict[str, Any]:
    s = spec("wx-survivor", logic="calendar")
    s["detectable_effect"][0]["n_for_target"] = n_for_target
    return s


def _calendar_pair(n_for_target: int) -> list[dict[str, Any]]:
    """G1 wx-survivor and G2 wx-confirmed (the fixture panel's legs name both), same n."""
    two = [_calendar_spec(n_for_target), spec("wx-confirmed", logic="calendar pair")]
    two[1]["detectable_effect"][0]["n_for_target"] = n_for_target
    return two


@pytest.mark.usefixtures("timebox")
@pytest.mark.parametrize(("n", "refused"), [(4800, False), (4801, True)])
def test_cycle_calendar_infeasible_stops_before_the_panel_unburied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n: int, refused: bool
) -> None:
    """The fixture's population is 60 clusters over 1 day. From run date 2026-10-23,
    2027-01-11 is +80 days: n 4800 lands on it (passes, to the panel), 4801 a day later."""
    _pin_clock(monkeypatch, "2026-10-23T12:00:00Z")
    res, llm, rt = run(tmp_path, gen=generator_text(_calendar_pair(n)))
    c = json.loads((res.run_dir / "train" / "checks.json").read_text())["G1"]
    assert c["code"] is None and c["power_floor"]["code"] is None
    cal = c["calendar"]
    assert (cal["checked"], cal["n_for_target"], cal["clusters"], cal["train_days"]) == (
        True, n, 60, 1,
    )  # fmt: skip
    report = (res.run_dir / "report.md").read_text()
    if not refused:
        assert cal["code"] is None and cal["reach"] == "2027-01-11"
        assert len(rt.calls) == 1  # survived the TRAIN check: the panel is called
        assert "calendar (gates CALENDAR_INFEASIBLE; the SMALLEST decidable" in report
        assert ": PASS: row 1 declares the smallest n_for_target=4800" in report
        return
    assert cal["code"] == "CALENDAR_INFEASIBLE" and cal["reach"] == "2027-01-12"
    assert rt.calls == [] and [r.role for r in llm.calls] == ["generator"]
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert (row["stage"], row["reason_code"]) == (hc.TRAIN_STAGE, "CALENDAR_INFEASIBLE")
    assert row["fingerprint"] is None  # never buried
    assert res.summary["train_check_reasons"] == {"CALENDAR_INFEASIBLE": 2}
    assert "  - CALENDAR_INFEASIBLE: 2 of 2" in report
    assert ": REFUSED CALENDAR_INFEASIBLE: row 1 declares the smallest n_for_target=4801" in (
        report
    )
    assert "- G1 wx-survivor: train_check CALENDAR_INFEASIBLE" in report


@pytest.mark.usefixtures("timebox")
def test_cycle_calendar_is_the_last_stop_reason_and_every_code_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Underpowered AND unreachable: the floor is the stop reason; checks.json still
    carries the calendar's refusal."""
    _pin_clock(monkeypatch, "2026-10-23T12:00:00Z")
    s = _calendar_spec(5000)
    s["detectable_effect"][0]["sd_c"] = 500.0  # floor far above 5000
    res, _, rt = run(tmp_path, gen=generator_text([s]))
    c = json.loads((res.run_dir / "train" / "checks.json").read_text())["G1"]
    assert c["power_floor"]["code"] == hc.N_FOR_TARGET_UNDERPOWERED
    assert c["calendar"]["code"] == hc.CALENDAR_INFEASIBLE
    assert rt.calls == []
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert row["reason_code"] == hc.N_FOR_TARGET_UNDERPOWERED


def test_cycle_calendar_rate_unavailable_passes_with_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No matched population (POPULATION_UNAVAILABLE stops it on its own code): the
    calendar is unchecked, never the refusal, and report.md says so."""

    def unavailable(domain: str, s: Any, path: Path, cols: Any, row: Any) -> hc.TrainCheck:
        return hc.TrainCheck(hc.POP_UNAVAILABLE, "no TRAIN book", 60, 60)

    monkeypatch.setattr(hc, "train_check", unavailable)
    res, _, _ = run(tmp_path, gen=generator_text([_calendar_spec(10**6)]))
    c = json.loads((res.run_dir / "train" / "checks.json").read_text())["G1"]
    assert (c["calendar"]["code"], c["calendar"]["checked"]) == (None, False)
    row = _graveyard_rows(res.run_dir)["wx-survivor"]
    assert row["reason_code"] == hc.POP_UNAVAILABLE
    report = (res.run_dir / "report.md").read_text()
    assert "  - calendar unchecked: rate unavailable (no matched TRAIN population); " in report


def test_cycle_calendar_unchecked_alone_does_not_stop_a_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matched-shape check with no rate (train_days None) and no other code: the spec
    goes to the panel; the calendar never refuses without a rate."""

    def no_rate(domain: str, s: Any, path: Path, cols: Any, row: Any) -> hc.TrainCheck:
        return hc.TrainCheck(None, "matched; no rate", 60, 60, 60, 60, 10.0, 5.0, None)

    monkeypatch.setattr(hc, "train_check", no_rate)
    res, _, rt = run(tmp_path, gen=generator_text(_calendar_pair(10**6)))
    assert len(rt.calls) == 1
    assert "calendar unchecked: rate unavailable" in (res.run_dir / "report.md").read_text()


def test_generator_prompt_states_the_n_floor_formula_and_that_it_is_a_floor() -> None:
    addendum = " ".join(hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1].split())
    formula = "n_floor = ceil(((z(1 - alpha) + z(0.80)) * sd_c / target_effect_c) ** 2)"
    assert formula in addendum
    assert f"z({hc.FLOOR_POWER:.2f})" in formula  # the literal tracks the code's constant
    for part in (
        "one-sided", "z is the standard normal quantile", f"power {hc.FLOOR_POWER:.2f}",
        "alpha = the row's slot alpha", "sd_c = the row's `sd_c`",
        "target_effect_c = the spec's `target_effect_c`", "rounded up",
        hc.N_FOR_TARGET_UNDERPOWERED, "This is a FLOOR",
        "freeze's simulated power_check, which models `rho` and your rule's TRAIN cluster "
        "sizes (not `trades_per_cluster`), is the binding test",
        f"gives n_floor {hc.n_floor(44.7, 4, 0.0304)}",
        f"would give {hc.n_floor(44.7, 4, 0.1)}",
    ):  # fmt: skip
        assert part in addendum, part


# ── respec: one generator run, every spec read under another partition (tau 10-23) ──


def _two_region_quotes() -> list[tuple[Any, ...]]:
    """:data:`QUOTES` with the 60 band events keyed into TWO region-day clusters."""
    return [(*q[:-1], f"2026-10-05|r{i % 2}") for i, q in enumerate(QUOTES)]


def test_respec_on_the_cycles_own_packet_reproduces_its_kill_and_train_stages(
    tmp_path: Path,
) -> None:
    res, _llm, _rt = run(tmp_path)
    out = hc.respec(res.run_dir, tmp_path / "packets" / WEEK / "weather")
    validation = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    kill = json.loads((res.run_dir / "kill" / "decisions.json").read_text())
    checks = json.loads((res.run_dir / "train" / "checks.json").read_text())
    assert [r["id"] for r in out["specs"]] == [v["id"] for v in validation["specs"]
                                               if not v["refused"]]  # fmt: skip
    for row in out["specs"]:
        assert row["kill_result"] == (res.run_dir / "kill" / f"{row['id']}.result.txt").read_text()
        if row["stage"] == "kill_query":
            assert (kill[row["id"]]["stage"], kill[row["id"]]["reason"]) == ("kill_query",
                                                                          row["reason"])  # fmt: skip
        else:
            assert kill[row["id"]]["stage"] == hc.SURVIVOR_STAGE
            assert row["train"] == checks[row["id"]]
    assert sorted(r["id"] for r in out["specs"] if "train" in r) == sorted(checks)
    info = json.loads((res.run_dir / "run.json").read_text())
    assert out["cycle_packet_content_sha256"] == out["packet_content_sha256"]
    assert out["cycle_run_id"] == info["run_id"] and out["cluster_partition"] is None
    assert out["run_date"] == hc._run_date(hc.RunDir(res.run_dir)).isoformat()


def test_respec_counts_the_other_packets_cluster_key(tmp_path: Path) -> None:
    res, _llm, _rt = run(tmp_path)
    region = build_packet(tmp_path / "region", quotes=_two_region_quotes(),
                          partition={"name": "two-regions"})  # fmt: skip
    out = hc.respec(res.run_dir, region)
    checks = json.loads((res.run_dir / "train" / "checks.json").read_text())
    rows = {r["id"]: r for r in out["specs"]}
    # the cycle's two TRAIN survivors cover 60 event clusters but only 2 region-days: the
    # same SQL now counts n_units = 2, under the cluster floor
    for sid in checks:
        assert (rows[sid]["stage"], rows[sid]["reason"]) == ("kill_query", hc.KQ_BELOW_FLOOR)
        assert "n_units=2 < 50" in rows[sid]["detail"] and "train" not in rows[sid]
    assert out["cluster_partition"] == {"name": "two-regions"}
    assert out["packet_content_sha256"] != out["cycle_packet_content_sha256"]


def test_respec_population_gate_reads_the_other_key(tmp_path: Path) -> None:
    # a kill query that still counts event_ticker under a region key is a different
    # population from the rule's fills (clusters by cluster_key): POPULATION_MISMATCH
    res, _llm, _rt = run(tmp_path)
    region = build_packet(tmp_path / "region", quotes=_two_region_quotes())
    with TrainSandbox.open(region / "train.sqlite") as sb:
        cols, rows = sb.run(KQ_SURVIVE.replace("cluster_key", "event_ticker"))
    check = hc.train_check("weather", spec("wx-survivor", logic="y"), region / "train.sqlite",
                           cols, rows[0])  # fmt: skip
    assert check.code == hc.POP_MISMATCH and check.rule_clusters == 2
    assert check.kill_units == N_BAND and res.run_dir.exists()


@pytest.mark.parametrize("what", ["week", "train_end", "run_dir"])
def test_respec_refuses_another_cut_or_a_non_run_dir(tmp_path: Path, what: str) -> None:
    res, _llm, _rt = run(tmp_path)
    if what != "run_dir":
        over = {"week": "2026-W41"} if what == "week" else {"train_end": "2026-10-10"}
        other = build_packet(tmp_path / "other", **over)
        with pytest.raises(hc.CycleError) as exc:
            hc.respec(res.run_dir, other)
        assert exc.value.code == "RESPEC_PACKET" and what in str(exc.value)
    else:
        with pytest.raises(hc.CycleError) as exc:
            hc.respec(tmp_path / "nowhere", tmp_path / "packets" / WEEK / "weather")
        assert exc.value.code == "NOT_A_RUN_DIR"
        assert not (tmp_path / "nowhere").exists()


def test_respec_refuses_a_tampered_spec_file(tmp_path: Path) -> None:
    res, _llm, _rt = run(tmp_path)
    f = res.run_dir / "generate" / "specs" / "G1.spec.json"
    f.chmod(0o644)
    f.write_text(f.read_text().replace("cluster_key", "event_ticker"))
    with pytest.raises(hc.RunDirIntegrityError):
        hc.respec(res.run_dir, tmp_path / "packets" / WEEK / "weather")


def _forge(run_dir: Path, rel: str, text: str | None = None, **row: Any) -> None:
    """Rewrite ``rel`` (and its manifest row) as a consistent forger would."""
    f = run_dir / rel
    if text is not None:
        f.chmod(0o644)
        f.write_text(text)
    rows = _manifest(run_dir)
    for r in rows:
        if r["path"] == rel:
            r.update(row)
            if text is not None:
                r["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    (run_dir / "manifest.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_respec_reads_the_cycles_run_date_never_today(tmp_path: Path) -> None:
    res, _llm, _rt = run(tmp_path)
    _forge(res.run_dir, "run.json", written_at_utc="2026-10-12T06:30:00Z")
    out = hc.respec(res.run_dir, tmp_path / "packets" / WEEK / "weather")
    assert out["run_date"] == "2026-10-12"
    for row in out["specs"]:
        cal = row.get("train", {}).get("calendar", {})
        if cal.get("checked"):
            assert f"run_date={out['run_date']}" in cal["detail"]


def test_respec_refuses_a_spec_that_is_not_validation_jsons(tmp_path: Path) -> None:
    res, _llm, _rt = run(tmp_path)
    rel = "generate/specs/G1.spec.json"
    spec_ = json.loads((res.run_dir / rel).read_text())
    spec_["signal"]["params"]["ask_lo_c"] = 42  # another trade: another fingerprint
    _forge(res.run_dir, rel, hc._canon(spec_))
    with pytest.raises(hc.CycleError) as exc:
        hc.respec(res.run_dir, tmp_path / "packets" / WEEK / "weather")
    assert exc.value.code == "RESPEC_FINGERPRINT"
