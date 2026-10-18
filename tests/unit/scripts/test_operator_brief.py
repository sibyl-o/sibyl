"""Unit tests for ``scripts/operator_brief.py``.

Synthetic data per source → markdown schema, webhook call, and
graceful "no data" placeholder behavior.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "operator_brief.py"


@pytest.fixture
def brief_mod():
    spec = importlib.util.spec_from_file_location("operator_brief", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["operator_brief"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("operator_brief", None)


# ── helpers ─────────────────────────────────────────────────────────────


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _populate_all_sources(data_dir: Path, date: str) -> None:
    """Seed every source so the brief renders a fully-populated section set."""
    # SEC alerts
    _write_jsonl(
        data_dir / "research" / "alerts" / f"{date}.jsonl",
        [
            {
                "ts": "2026-04-23T09:00:00+00:00",
                "ticker": "AAPL",
                "form_type": "8-K",
                "anomaly_score": 85,
                "llm": {"summary": "CFO departure announced"},
            },
            {
                "ts": "2026-04-23T10:00:00+00:00",
                "ticker": "TSLA",
                "form_type": "10-Q",
                "anomaly_score": 42,
                "llm": {"summary": "ordinary quarterly filing"},
            },
        ],
    )

    # Fill rationale
    _write_jsonl(
        data_dir / "llm_reports" / f"fill_rationale_{date}.jsonl",
        [
            {
                "fill_id": "F-1",
                "domain": "crypto",
                "decision_quality": 25,
                "rationale": "took fill against trend; predicted prob barely above market",
            },
            {
                "fill_id": "F-2",
                "domain": "equities",
                "decision_quality": 80,
                "rationale": "high-conviction value entry",
            },
        ],
    )

    # Log review
    _write_jsonl(
        data_dir / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {
                "service": "sibyl-paper-crypto",
                "anomaly_score": 75,
                "summary": "OOM-killer fired twice on trader",
            },
            {
                "service": "sibyl-monitor",
                "anomaly_score": 12,
                "summary": "nominal",
            },
            {"service": "__meta__"},
        ],
    )

    # Strategy debate
    _write_jsonl(
        data_dir / "llm_reports" / f"strategy_debate_{date}.jsonl",
        [
            {
                "fill_id": "F-1",
                "domain": "crypto",
                "judge": {
                    "verdict": {
                        "would_repeat_score": 20,
                        "rationale": "marginal edge eaten by costs",
                    },
                },
            }
        ],
    )

    # Commit review
    _write_jsonl(
        data_dir / "llm_reports" / f"commit_review_{date}.jsonl",
        [
            {"sha": "abcdef1234", "risk_score": 65, "summary": "touches risk hierarchy"},
        ],
    )

    # Whale narrator
    _write_jsonl(
        data_dir / "llm_reports" / f"whale_narrative_{date}.jsonl",
        [
            {
                "address": "0x1234567890abcdef1234567890abcdef12345678",
                "significance": 70,
                "narrative": "wallet rotated from BTC to ETH",
            },
        ],
    )

    # Regime
    regime_dir = data_dir / "regime"
    regime_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "vol_regime": 1,
        "vol_percentile": 0.42,
        "hmm_regime": 0,
        "hmm_bull_prob": 0.71,
        "recession_prob": 0.18,
    }
    (regime_dir / "state.json").write_text(json.dumps(state))
    history = [
        {**state, "vol_regime": 0},
        {**state, "vol_regime": 0},
        {**state, "vol_regime": 1},  # flip
        {**state, "vol_regime": 1},
    ]
    _write_jsonl(regime_dir / "history.jsonl", history)

    # Audit trail (kill switch)
    now_iso = datetime.now(UTC).isoformat()
    _write_jsonl(
        data_dir / "audit_trail.jsonl",
        [
            {
                "timestamp": now_iso,
                "event_type": "KILL_SWITCH",
                "reason": "drawdown -8%",
            },
            {
                "timestamp": now_iso,
                "event_type": "MODEL_PROMOTION",
                "model_id": "equities-v8c",
            },
            # An old event that should be excluded.
            {
                "timestamp": "2020-01-01T00:00:00+00:00",
                "event_type": "KILL_SWITCH",
                "reason": "ancient",
            },
        ],
    )

    # Weekly PM letter
    letter = data_dir / "llm_reports" / "weekly_letter_2026-04-20.md"
    letter.write_text(
        "# Weekly PM Letter — 2026-04-20\n\n"
        "Equities v7 had a strong week with 1.8% excess return over VTI. "
        "We rotated out of two financials into healthcare on conviction signal "
        "decay. Risk gates remained green throughout.\n\n"
        "Looking ahead: earnings season concentration risk peaks Tuesday.\n",
        encoding="utf-8",
    )

    # Active learner queries
    _write_jsonl(
        data_dir / "active_learner" / f"queries_{date}.jsonl",
        [
            {
                "trade_id": "T-1",
                "contract": "KXBTC-2026APR25",
                "predicted_prob": 0.51,
                "uncertainty_score": 0.69,
            },
            {
                "trade_id": "T-2",
                "contract": "KXETH-2026APR25",
                "predicted_prob": 0.48,
                "uncertainty_score": 0.72,
            },
        ],
    )

    # Tournament leaderboard
    (data_dir / "tournament").mkdir(parents=True, exist_ok=True)
    (data_dir / "tournament" / "leaderboard_latest.json").write_text(
        json.dumps(
            {
                "v7-prod": {
                    "name": "v7-prod",
                    "domain": "equities",
                    "realized_30d_cents": 2500,
                    "sharpe_30d": 1.42,
                },
                "v8c-shadow": {
                    "name": "v8c-shadow",
                    "domain": "equities",
                    "realized_30d_cents": 1800,
                    "sharpe_30d": 1.21,
                },
            }
        )
    )


# ── headline ────────────────────────────────────────────────────────────


class TestHeadline:
    def test_kill_switch_wins(self, brief_mod) -> None:
        line = brief_mod.build_headline(
            sec_rows=[{"anomaly_score": 99, "ticker": "X", "form_type": "8-K"}],
            log_rows=[],
            audit_rows=[{"event_type": "KILL_SWITCH", "reason": "drawdown -8%"}],
        )
        assert "Kill switch" in line
        assert "drawdown -8%" in line

    def test_sec_high_score_when_no_kill(self, brief_mod) -> None:
        line = brief_mod.build_headline(
            sec_rows=[{"anomaly_score": 85, "ticker": "AAPL", "form_type": "8-K"}],
            log_rows=[],
            audit_rows=[],
        )
        assert "SEC alert" in line
        assert "AAPL" in line

    def test_log_anomaly_when_no_sec(self, brief_mod) -> None:
        line = brief_mod.build_headline(
            sec_rows=[],
            log_rows=[{"service": "sibyl-x", "anomaly_score": 80}],
            audit_rows=[],
        )
        assert "Log anomaly" in line
        assert "sibyl-x" in line

    def test_default_when_quiet(self, brief_mod) -> None:
        line = brief_mod.build_headline(sec_rows=[], log_rows=[], audit_rows=[])
        assert "Nothing screaming" in line


# ── sections ────────────────────────────────────────────────────────────


class TestSections:
    def test_sec_section_sorted_by_score(self, brief_mod, tmp_path) -> None:
        date = "2026-04-23"
        _write_jsonl(
            tmp_path / "research" / "alerts" / f"{date}.jsonl",
            [
                {
                    "ticker": "TSLA",
                    "form_type": "10-Q",
                    "anomaly_score": 30,
                    "llm": {"summary": "low"},
                },
                {
                    "ticker": "AAPL",
                    "form_type": "8-K",
                    "anomaly_score": 90,
                    "llm": {"summary": "high"},
                },
            ],
        )
        lines = brief_mod.section_sec_alerts(tmp_path, date)
        # AAPL first (higher score), TSLA second.
        joined = "\n".join(lines)
        assert joined.index("AAPL") < joined.index("TSLA")

    def test_fills_section_worst_first(self, brief_mod, tmp_path) -> None:
        date = "2026-04-23"
        _write_jsonl(
            tmp_path / "llm_reports" / f"fill_rationale_{date}.jsonl",
            [
                {"fill_id": "ok", "decision_quality": 90, "rationale": "good"},
                {"fill_id": "bad", "decision_quality": 10, "rationale": "very bad"},
            ],
        )
        lines = brief_mod.section_fills(tmp_path, date)
        joined = "\n".join(lines)
        assert joined.index("bad") < joined.index("ok")

    def test_regime_detects_flip(self, brief_mod, tmp_path) -> None:
        regime_dir = tmp_path / "regime"
        regime_dir.mkdir()
        state = {"vol_regime": 1, "hmm_regime": 0, "hmm_bull_prob": 0.6}
        (regime_dir / "state.json").write_text(json.dumps(state))
        _write_jsonl(
            regime_dir / "history.jsonl",
            [
                {"vol_regime": 0, "hmm_regime": 0},
                {"vol_regime": 1, "hmm_regime": 0},  # flip in vol
                {"vol_regime": 1, "hmm_regime": 1},  # flip in hmm
            ],
        )
        lines = brief_mod.section_regime(tmp_path, history_lookback=10)
        joined = "\n".join(lines)
        assert "vol_regime" in joined
        assert "flip" in joined

    def test_audit_kill_switch_within_window(self, brief_mod, tmp_path) -> None:
        now = datetime.now(UTC).isoformat()
        _write_jsonl(
            tmp_path / "audit_trail.jsonl",
            [
                {"timestamp": now, "event_type": "KILL_SWITCH", "reason": "test"},
            ],
        )
        lines = brief_mod.section_audit(tmp_path, hours=24)
        joined = "\n".join(lines)
        assert "KILL_SWITCH" in joined

    def test_audit_excludes_old_events(self, brief_mod, tmp_path) -> None:
        old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        _write_jsonl(
            tmp_path / "audit_trail.jsonl",
            [{"timestamp": old, "event_type": "KILL_SWITCH", "reason": "ancient"}],
        )
        lines = brief_mod.section_audit(tmp_path, hours=24)
        joined = "\n".join(lines)
        assert "no kill switches" in joined.lower() or "no audit" in joined.lower()

    def test_pm_letter_picks_latest(self, brief_mod, tmp_path) -> None:
        reports = tmp_path / "llm_reports"
        reports.mkdir()
        (reports / "weekly_letter_2026-04-13.md").write_text(
            "# Old letter\n\nFirst paragraph old.\n"
        )
        (reports / "weekly_letter_2026-04-20.md").write_text(
            "# Latest letter\n\nFirst paragraph new.\n\nSecond paragraph.\n"
        )
        lines = brief_mod.section_pm_letter(tmp_path)
        joined = "\n".join(lines)
        assert "weekly_letter_2026-04-20" in joined
        assert "First paragraph new" in joined

    def test_open_questions_sorted_by_uncertainty(self, brief_mod, tmp_path) -> None:
        date = "2026-04-23"
        _write_jsonl(
            tmp_path / "active_learner" / f"queries_{date}.jsonl",
            [
                {"contract": "low", "predicted_prob": 0.51, "uncertainty_score": 0.10},
                {"contract": "high", "predicted_prob": 0.49, "uncertainty_score": 0.99},
            ],
        )
        lines = brief_mod.section_open_questions(tmp_path, date)
        joined = "\n".join(lines)
        assert joined.index("high") < joined.index("low")

    def test_tournament_sorted_by_pnl(self, brief_mod, tmp_path) -> None:
        (tmp_path / "tournament").mkdir()
        (tmp_path / "tournament" / "leaderboard_latest.json").write_text(
            json.dumps(
                {
                    "loser": {
                        "name": "loser",
                        "domain": "x",
                        "realized_30d_cents": 100,
                        "sharpe_30d": 0.1,
                    },
                    "winner": {
                        "name": "winner",
                        "domain": "x",
                        "realized_30d_cents": 5000,
                        "sharpe_30d": 2.5,
                    },
                }
            )
        )
        lines = brief_mod.section_tournament(tmp_path)
        joined = "\n".join(lines)
        assert joined.index("winner") < joined.index("loser")


# ── full brief ──────────────────────────────────────────────────────────


class TestBuildBrief:
    def test_full_brief_renders_all_required_sections(self, brief_mod, tmp_path) -> None:
        date = "2026-04-23"
        _populate_all_sources(tmp_path, date)
        markdown = brief_mod.build_brief(date=date, data_dir=tmp_path)
        # Required sections per spec.
        for header in (
            "Headline",
            "SEC Alerts",
            "Notable Fills",
            "Regime",
            "Anomalies",
            "Top Debate Verdicts",
            "This Week's PM Letter Excerpt",
            "Open Questions",
        ):
            assert f"## {header}" in markdown, f"missing {header} section"

        assert markdown.startswith(f"# Sibyl Operator Brief — {date}")
        assert "Sources: 12 jobs aggregated" in markdown
        # Spot-check content from synthetic data.
        assert "AAPL" in markdown  # SEC
        assert "F-1" in markdown  # fill / debate
        assert "OOM-killer" in markdown  # log anomaly
        assert "Kill switch" in markdown  # headline (audit kill_switch)
        assert "Equities v7" in markdown  # PM letter excerpt
        assert "winner" not in markdown.lower() or "tournament" in markdown.lower()
        # Active learner section content
        assert "KXBTC" in markdown or "KXETH" in markdown

    def test_no_data_renders_placeholders(self, brief_mod, tmp_path) -> None:
        date = "2026-04-23"
        # Empty data_dir — every source missing.
        markdown = brief_mod.build_brief(date=date, data_dir=tmp_path)
        # Required sections still present.
        for header in (
            "Headline",
            "SEC Alerts",
            "Notable Fills",
            "Regime",
            "Anomalies",
            "Top Debate Verdicts",
            "This Week's PM Letter Excerpt",
            "Open Questions",
        ):
            assert f"## {header}" in markdown
        # Headline degrades gracefully.
        assert "Nothing screaming" in markdown
        # Placeholders are surfaced, never crashes.
        assert "no SEC alerts" in markdown
        assert "no fill reviews" in markdown.lower() or "no fill" in markdown.lower()
        assert "no regime data" in markdown
        assert "no pm letter" in markdown.lower() or "empty letter" in markdown.lower()
        assert "no open" in markdown.lower()
        assert "Sources: 12 jobs aggregated" in markdown


# ── webhook + persistence ───────────────────────────────────────────────


class _StubConfig:
    def __init__(self, urls: list[str]) -> None:
        self.urls = urls


class _StubNotifier:
    def __init__(self, urls: list[str] | None = None) -> None:
        if urls is None:
            urls = ["https://example.test/webhook"]
        self.config = _StubConfig(urls)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def notify_sync(self, event_type: str, message: str, details: dict[str, Any]) -> bool:
        self.calls.append((event_type, message, details))
        return True


class TestPushWebhook:
    def test_push_invokes_notify_sync(self, brief_mod) -> None:
        notifier = _StubNotifier()
        ok = brief_mod.push_to_webhook("# brief\n\nbody.", notifier=notifier)
        assert ok is True
        assert len(notifier.calls) == 1
        event_type, body, details = notifier.calls[0]
        assert event_type == "system"
        assert "brief" in body
        assert details["source"] == "operator_brief"

    def test_push_skipped_when_no_urls(self, brief_mod) -> None:
        notifier = _StubNotifier(urls=[])
        ok = brief_mod.push_to_webhook("body", notifier=notifier)
        assert ok is False
        assert notifier.calls == []

    def test_long_body_truncated(self, brief_mod) -> None:
        notifier = _StubNotifier()
        big = "x" * 5000
        brief_mod.push_to_webhook(big, notifier=notifier)
        _, body, _ = notifier.calls[0]
        assert len(body) <= 1900 + 60  # truncation note budget
        assert "truncated" in body


class TestPersistence:
    def test_write_brief_creates_file(self, brief_mod, tmp_path) -> None:
        out = brief_mod.write_brief(
            "# Sibyl Operator Brief — 2026-04-23\n\nbody\n",
            data_dir=tmp_path,
            date="2026-04-23",
        )
        assert out.exists()
        assert out.name == "operator_brief_2026-04-23.md"
        assert out.parent.name == "llm_reports"
        text = out.read_text()
        assert "Sibyl Operator Brief" in text


# ── helpers and CLI ─────────────────────────────────────────────────────


class TestUtils:
    def test_yesterday_utc(self, brief_mod) -> None:
        now = datetime(2026, 4, 24, 10, 0, tzinfo=UTC)
        assert brief_mod._yesterday_utc(now) == "2026-04-23"

    def test_truncate_short_passthrough(self, brief_mod) -> None:
        assert brief_mod._truncate("hello", 10) == "hello"

    def test_truncate_long_appends_ellipsis(self, brief_mod) -> None:
        out = brief_mod._truncate("a" * 100, 20)
        assert len(out) <= 20
        assert out.endswith("…")

    def test_count_flips_sees_change(self, brief_mod) -> None:
        rows = [{"x": 0}, {"x": 0}, {"x": 1}, {"x": 1}, {"x": 0}]
        flips = brief_mod._count_flips(rows, ("x",))
        assert flips == {"x": 2}

    def test_parse_iso_handles_z(self, brief_mod) -> None:
        dt = brief_mod._parse_iso("2026-04-23T10:00:00Z")
        assert dt is not None
        assert dt.tzinfo is not None

    def test_read_jsonl_skips_bad_lines(self, brief_mod, tmp_path) -> None:
        p = tmp_path / "x.jsonl"
        p.write_text('{"ok": 1}\nnot-json\n{"ok": 2}\n')
        rows = brief_mod._read_jsonl(p)
        assert rows == [{"ok": 1}, {"ok": 2}]

    def test_read_jsonl_missing_returns_empty(self, brief_mod, tmp_path) -> None:
        rows = brief_mod._read_jsonl(tmp_path / "missing.jsonl")
        assert rows == []


def test_log_anomalies_section_shows_coverage_even_with_high_scores(brief_mod, tmp_path) -> None:
    # #2578: a partial overnight review now exits 0, so the unit no longer goes
    # red. The not-reviewed count must stay visible in the brief, and a high
    # anomaly score (which wins the headline) must not hide it.
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {"service": "sibyl-a", "anomaly_score": 90, "summary": "OOM"},
            {"service": "sibyl-b", "anomaly_score": None, "aborted": True},
            {
                "type": "run_summary",
                "status": "partial",
                "units_total": 77,
                "units_reviewed": 55,
                "units_aborted": 22,
                "aborted_reasons": ["llm_error", "time_budget"],
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any(
        "22 of 77" in line and "not reviewed" in line and "partial" in line for line in lines
    ), lines
    assert any("sibyl-a" in line for line in lines)


def test_log_anomalies_section_clean_run_has_no_coverage_line(brief_mod, tmp_path) -> None:
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {"service": "sibyl-a", "anomaly_score": 5, "summary": "fine"},
            {
                "type": "run_summary",
                "status": "complete",
                "units_total": 1,
                "units_reviewed": 1,
                "units_aborted": 0,
                "aborted_reasons": [],
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert not any("not reviewed" in line for line in lines), lines


def test_log_anomalies_section_shows_failed_zero_unit_run(brief_mod, tmp_path) -> None:
    # A run that found no unit to review (no aborted rows at all) is failed and
    # must still show, not fall back to the "no anomalies" placeholder.
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {"service": "__meta__", "anomaly_score": 0, "summary": "no journalctl output"},
            {
                "type": "run_summary",
                "status": "failed",
                "units_total": 0,
                "units_reviewed": 0,
                "units_aborted": 0,
                "aborted_reasons": [],
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("status=failed" in line for line in lines), lines


# Fold of the #2578 verify round (fold.md). Each test below failed on 21c8dac79.


def test_log_anomalies_coverage_line_names_the_reasons(brief_mod, tmp_path) -> None:
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {
                "type": "run_summary",
                "status": "partial",
                "units_total": 77,
                "units_reviewed": 55,
                "units_aborted": 22,
                "aborted_reasons": ["llm_error", "time_budget"],
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("reasons=llm_error,time_budget" in line for line in lines), lines


def test_log_anomalies_legacy_summary_without_status_is_unknown(brief_mod, tmp_path) -> None:
    # A report written before #2578 has no status; it must never read as complete.
    date = "2026-10-12"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {
                "type": "run_summary",
                "units_total": 72,
                "units_reviewed": 53,
                "units_aborted": 19,
                "aborted_reasons": ["llm_error"],
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("19 of 72" in line and "status=unknown" in line for line in lines), lines


def test_log_anomalies_zero_unit_failure_names_its_reason(brief_mod, tmp_path) -> None:
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {
                "type": "run_summary",
                "status": "failed",
                "units_total": 0,
                "units_reviewed": 0,
                "units_aborted": 0,
                "aborted_reasons": [],
                "failure_reason": "no_journal_output",
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("reasons=no_journal_output" in line for line in lines), lines


def test_log_anomalies_postflight_reason_is_shown(brief_mod, tmp_path) -> None:
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {
                "type": "run_summary",
                "status": "failed",
                "units_total": 20,
                "units_reviewed": 16,
                "units_aborted": 4,
                "aborted_reasons": ["llm_error"],
                "postflight_reason": "backend_down",
            },
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("postflight=backend_down" in line for line in lines), lines


def test_brief_shows_the_latest_run_coverage_the_same_day(brief_mod, tmp_path) -> None:
    # verify fail-open MED-2: the brief (12:00 UTC) covers YESTERDAY's UTC file,
    # so this morning's partial run (exit 0, unit green) would first show ~27h
    # later. The latest run's coverage must show in today's brief.
    from datetime import UTC, datetime

    _write_jsonl(
        tmp_path / "llm_reports" / "log_review_2026-10-19.jsonl",
        [
            {"service": "sibyl-a", "anomaly_score": 3, "summary": "fine"},
            {
                "type": "run_summary",
                "status": "partial",
                "units_total": 77,
                "units_reviewed": 55,
                "units_aborted": 22,
                "aborted_reasons": ["llm_error", "time_budget"],
            },
        ],
    )
    brief = brief_mod.build_brief_struct(
        date="2026-10-18",
        data_dir=tmp_path,
        now=datetime(2026, 10, 19, 12, 0, tzinfo=UTC),
    )
    (anomalies,) = [lines for header, lines in brief.sections if header == "Anomalies"]
    hits = [line for line in anomalies if "22 of 77" in line]
    assert len(hits) == 1, anomalies
    assert "2026-10-19" in hits[0]
    # Must-survive: the per-date anomaly rows of the brief's own date are not
    # replaced by the latest run's (sibyl-a lives only in the 10-19 file).
    assert not any("sibyl-a" in line for line in anomalies), anomalies


def test_brief_latest_run_line_not_duplicated_when_in_range(brief_mod, tmp_path) -> None:
    from datetime import UTC, datetime

    _write_jsonl(
        tmp_path / "llm_reports" / "log_review_2026-10-18.jsonl",
        [
            {
                "type": "run_summary",
                "status": "partial",
                "units_total": 10,
                "units_reviewed": 7,
                "units_aborted": 3,
                "aborted_reasons": ["time_budget"],
            },
        ],
    )
    brief = brief_mod.build_brief_struct(
        date="2026-10-18",
        data_dir=tmp_path,
        now=datetime(2026, 10, 18, 23, 0, tzinfo=UTC),
    )
    (anomalies,) = [lines for header, lines in brief.sections if header == "Anomalies"]
    assert len([line for line in anomalies if "3 of 10" in line]) == 1, anomalies


# Fold of #2592 panel round 1 (ADJUDICATION.md). Each test below failed on
# e64ace854 unless its comment says it pins behavior that was already right.


def _summary_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "type": "run_summary",
        "status": "partial",
        "units_total": 20,
        "units_reviewed": 16,
        "units_aborted": 4,
        "aborted_reasons": ["llm_error"],
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


@pytest.mark.parametrize(
    "outcome",
    [
        "backend_unresponsive",
        "inconclusive:raised",
        "inconclusive:unstructured",
        "inconclusive:http_500",
        "inconclusive:transport_error",
        "inconclusive:unparseable",
        # Round 2 (R2-1): a pass that needed the retry is loud, as is a timeout.
        "ok_after_retry:timeout",
        "ok_after_retry:backend_down",
        "timeout",
    ],
)
def test_log_anomalies_shows_any_postflight_outcome_but_ok(brief_mod, tmp_path, outcome) -> None:
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [_summary_row(postflight_outcome=outcome)],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any(f"postflight={outcome}" in line for line in lines), lines


@pytest.mark.parametrize("outcome", ["ok", "not_run"])
def test_log_anomalies_hides_a_quiet_postflight_outcome(brief_mod, tmp_path, outcome) -> None:
    # Must-survive: the coverage line still shows, without a postflight note.
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [_summary_row(postflight_outcome=outcome)],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("4 of 20" in line for line in lines), lines
    assert not any("postflight=" in line for line in lines), lines


def test_log_anomalies_legacy_complete_summary_is_not_flagged(brief_mod, tmp_path) -> None:
    # Row 5: a pre-#2578 summary with no status, nothing aborted and every unit
    # reviewed is a complete run, not "status=unknown".
    date = "2026-10-12"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            {"service": "sibyl-a", "anomaly_score": 2, "summary": "fine"},
            _summary_row(
                status=None, units_total=72, units_reviewed=72, units_aborted=0, aborted_reasons=[]
            ),
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert not any("not reviewed" in line for line in lines), lines


@pytest.mark.parametrize(
    ("total", "reviewed", "aborted"),
    [(0, 0, 0), (72, 71, 0), (None, 72, 0), (72, None, 0), (72, 72, 3)],
)
def test_log_anomalies_legacy_summary_not_provably_complete_still_shows(
    brief_mod, tmp_path, total, reviewed, aborted
) -> None:
    # Must-survive for row 5: only reviewed == total > 0 with 0 aborted counts.
    date = "2026-10-12"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [
            _summary_row(
                status=None,
                units_total=total,
                units_reviewed=reviewed,
                units_aborted=aborted,
                aborted_reasons=[],
            ),
        ],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("status=unknown" in line for line in lines), lines


def test_log_anomalies_coverage_line_is_bulleted_with_anomaly_rows(brief_mod, tmp_path) -> None:
    # Row 6. Pins behavior that was already right on e64ace854: every line of
    # the section, the coverage line included, is a bullet.
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [{"service": "sibyl-a", "anomaly_score": 90, "summary": "OOM"}, _summary_row()],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    (cov,) = [line for line in lines if "not reviewed" in line]
    assert cov.startswith("- **log review coverage"), lines
    assert all(line.startswith("- ") for line in lines), lines


def test_log_anomalies_in_range_coverage_line_names_its_date(brief_mod, tmp_path) -> None:
    # Row 10: with --coverage-days 3 the per-day lines were indistinguishable.
    date = "2026-10-18"
    _write_jsonl(tmp_path / "llm_reports" / f"log_review_{date}.jsonl", [_summary_row()])
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any("log review coverage (2026-10-18)" in line for line in lines), lines


def test_brief_multi_day_coverage_lines_are_labeled(brief_mod, tmp_path) -> None:
    from datetime import UTC, datetime

    for d in ("2026-10-16", "2026-10-17", "2026-10-18"):
        _write_jsonl(tmp_path / "llm_reports" / f"log_review_{d}.jsonl", [_summary_row()])
    brief = brief_mod.build_brief_struct(
        date="2026-10-18",
        data_dir=tmp_path,
        now=datetime(2026, 10, 18, 23, 0, tzinfo=UTC),
        coverage_days=3,
    )
    (anomalies,) = [lines for header, lines in brief.sections if header == "Anomalies"]
    for d in ("2026-10-16", "2026-10-17", "2026-10-18"):
        assert len([ln for ln in anomalies if f"({d})" in ln]) == 1, anomalies


def test_brief_latest_run_keeps_the_in_range_placeholder(brief_mod, tmp_path) -> None:
    # Row 9: the brief's own date had no review at all; the latest run's line is
    # prepended and that day's "no overnight log review" placeholder is kept.
    from datetime import UTC, datetime

    _write_jsonl(tmp_path / "llm_reports" / "log_review_2026-10-19.jsonl", [_summary_row()])
    brief = brief_mod.build_brief_struct(
        date="2026-10-18",
        data_dir=tmp_path,
        now=datetime(2026, 10, 19, 12, 0, tzinfo=UTC),
    )
    (anomalies,) = [lines for header, lines in brief.sections if header == "Anomalies"]
    assert "latest run, 2026-10-19" in anomalies[0], anomalies
    assert any("no overnight log review" in line for line in anomalies), anomalies


@pytest.mark.parametrize("status", ["failed", "partial", "bogus"])
def test_log_anomalies_a_stated_status_is_never_overridden_by_the_legacy_rule(
    brief_mod, tmp_path, status
) -> None:
    # Must-survive for row 5: the legacy rule applies only when status is absent.
    # A row that says it is not complete shows, even if its counts look full.
    date = "2026-10-18"
    _write_jsonl(
        tmp_path / "llm_reports" / f"log_review_{date}.jsonl",
        [_summary_row(status=status, units_total=10, units_reviewed=10, units_aborted=0)],
    )
    lines = brief_mod.section_log_anomalies(tmp_path, date)
    assert any(f"status={status}" in line for line in lines), lines
