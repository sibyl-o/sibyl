"""Tests for ``scripts/overnight_log_review.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def log_review_mod():
    path = _SCRIPTS_DIR / "overnight_log_review.py"
    spec = importlib.util.spec_from_file_location("overnight_log_review", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["overnight_log_review"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("overnight_log_review", None)


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    scripted: dict[str, str]  # keyed by service name substring
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        for key, resp in self.scripted.items():
            if key in content:
                return _FakeResponse(content=[_FakeTextBlock(text=resp)])
        return _FakeResponse(content=[_FakeTextBlock(text='{"anomaly_score": 0}')])


class _FakeClient:
    def __init__(self, scripted: dict[str, str]) -> None:
        self.messages = _FakeMessagesProxy(scripted=scripted)


class _BoomClient:
    """Client whose every ``messages.create`` raises — simulates Ollama down.

    Mirrors what ``OllamaClient`` does when the backend is unreachable
    (``sibyl.llm.local_client.OllamaError``), the failure mode behind
    OPS_TICKET #2817.
    """

    def __init__(self, exc: Exception | None = None) -> None:
        from sibyl.llm.local_client import OllamaError

        self._exc = exc or OllamaError("Ollama connection refused at http://localhost:11434")
        outer = self

        class _Proxy:
            def create(self, **_kw: Any) -> Any:
                raise outer._exc

        self.messages = _Proxy()


def _sample_journal() -> str:
    return (
        "2026-04-24T05:00:01+00:00 gmk sibyl-alpha[101]: startup ok\n"
        "2026-04-24T05:00:02+00:00 gmk sibyl-alpha[101]: tick\n"
        "2026-04-24T05:00:03+00:00 gmk sibyl-beta[201]: OOM killer invoked\n"
        "2026-04-24T05:00:04+00:00 gmk sibyl-beta[201]: process died\n"
    )


def test_chunk_by_service_splits_units(log_review_mod) -> None:
    chunks = log_review_mod._chunk_by_service(_sample_journal())
    assert set(chunks) == {"sibyl-alpha", "sibyl-beta"}
    assert "startup ok" in chunks["sibyl-alpha"]
    assert "OOM killer invoked" in chunks["sibyl-beta"]


def test_chunk_by_service_truncates_to_tail(log_review_mod) -> None:
    # Build 30k chars of lines for one unit.
    lines = [f"2026-04-24T05:00:{i:02d}+00:00 gmk sibyl-alpha[1]: {'x' * 200}" for i in range(200)]
    raw = "\n".join(lines)
    chunks = log_review_mod._chunk_by_service(raw, max_chars=5_000)
    assert len(chunks["sibyl-alpha"]) <= 5_000
    # Tail-preserving: the last line should still be there.
    assert "sibyl-alpha[1]" in chunks["sibyl-alpha"]


def test_run_log_review_no_data_writes_placeholder(log_review_mod, tmp_path) -> None:
    out = log_review_mod.run_log_review(
        since="24 hours ago",
        output_dir=tmp_path,
        journalctl_impl=lambda *a, **kw: "",
        client=_FakeClient({}),
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["service"] == "__meta__"


def test_run_log_review_anomaly_detected_triggers_webhook(log_review_mod, tmp_path) -> None:
    scripted = {
        "sibyl-alpha": '{"service": "sibyl-alpha", "anomaly_score": 5, "summary": "fine", "action_recommended": "none"}',
        "sibyl-beta": '{"service": "sibyl-beta", "anomaly_score": 92, "summary": "OOM", "action_recommended": "investigate"}',
    }
    webhook_calls: list[dict] = []

    def _fake_post(url: str, payload: dict) -> bool:
        webhook_calls.append({"url": url, "payload": payload})
        return True

    with patch.object(log_review_mod, "_post_webhook", _fake_post):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient(scripted),
        )

    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    by_svc = {r["service"]: r for r in rows if r.get("type") != "run_summary"}
    assert by_svc["sibyl-alpha"]["anomaly_score"] == 5
    assert by_svc["sibyl-beta"]["anomaly_score"] == 92
    # Webhook fired once with both services' full info + alert subset.
    assert len(webhook_calls) == 1
    payload = webhook_calls[0]["payload"]
    assert payload["alert_count"] == 1
    assert payload["alerts"][0]["service"] == "sibyl-beta"


def test_run_log_review_no_alerts_skips_webhook(log_review_mod, tmp_path) -> None:
    scripted = {
        "sibyl-alpha": '{"service": "sibyl-alpha", "anomaly_score": 5, "summary": "fine", "action_recommended": "none"}',
        "sibyl-beta": '{"service": "sibyl-beta", "anomaly_score": 20, "summary": "fine", "action_recommended": "none"}',
    }
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient(scripted),
        )
    assert webhook_calls == []


def test_review_chunks_time_budget_marks_unreviewed_units(log_review_mod) -> None:
    # A zero budget aborts before any LLM call. Un-reviewed units must be flagged
    # honestly, NOT rendered as clean (score 0) reviews — otherwise a real
    # anomaly in a skipped unit hides behind an all-clear.
    chunks = {"sibyl-alpha": "log a", "sibyl-beta": "log b"}
    rows = log_review_mod._review_chunks(
        chunks, model="m", client=_FakeClient({}), time_budget_s=0.0
    )
    assert len(rows) == 2
    for row in rows:
        assert row["aborted"] is True
        assert row["aborted_reason"] == "time_budget"
        assert "not reviewed" in row["summary"]
        assert not row.get("parse_error")
        # None, not 0: a score-only reader must not count an un-reviewed unit
        # as reviewed-and-clean (panel review of #1776).
        assert row["anomaly_score"] is None


def test_review_chunks_backend_error_marks_unreviewed_not_clean(log_review_mod) -> None:
    # A backend outage (OllamaError on every call) fails each LLM call BEFORE the
    # circuit breaker trips (<= its threshold of units). Those units must NOT be
    # rendered as clean score-0 "parse error" reviews — a real anomaly would hide
    # behind an all-clear. They must land in the not-reviewed machinery instead.
    chunks = {"sibyl-alpha": "log a", "sibyl-beta": "log b"}
    rows = log_review_mod._review_chunks(chunks, model="m", client=_BoomClient())
    assert len(rows) == 2
    for row in rows:
        # None, not 0: an un-reviewed unit must never count as reviewed-and-clean.
        assert row["anomaly_score"] is None
        assert row["aborted"] is True
        assert row["aborted_reason"] == "llm_error"
        assert not row.get("parse_error")
        assert "not reviewed" in row["summary"]


def test_unparseable_output_is_not_reviewed_and_counted_aborted(log_review_mod) -> None:
    # A truncated prompt makes the model answer in prose (19-22 of 71 units a night
    # under Ollama's 4k default context, 2026-10-10). That is not a review: it must
    # never count as reviewed-and-clean (score 0), and it must be counted as aborted.
    chunks = {"sibyl-alpha": "log a", "sibyl-beta": "log b"}
    client = _FakeClient(scripted={"sibyl-alpha": "I could not read the whole log."})
    rows = {
        r["service"]: r for r in log_review_mod._review_chunks(chunks, model="m", client=client)
    }
    bad, good = rows["sibyl-alpha"], rows["sibyl-beta"]
    assert bad["anomaly_score"] is None
    assert bad["parse_error"] is True
    assert bad["aborted"] is True
    assert bad["aborted_reason"] == "parse_error"
    assert "not reviewed" in bad["summary"]
    # Control: a parseable reply is a review, not an abort.
    assert good["anomaly_score"] == 0
    assert not good.get("aborted")


def test_run_log_review_every_call_fails_writes_aborted_and_status_failed(
    log_review_mod, tmp_path, sleeps
) -> None:
    # End-to-end: every LLM call failing (llm_error on both units; too few to trip
    # the breaker) must produce an honest partial report (every service row
    # flagged aborted, run_summary units_reviewed=0), must NOT fire the anomaly
    # webhook off un-reviewed units, and must be a FAILED run (zero reviewed,
    # #2578), never a silent green all-clear (OPS #2817).
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_BoomClient(),
        )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    service_rows = [r for r in rows if r.get("type") != "run_summary"]
    assert service_rows
    assert all(r.get("aborted") for r in service_rows)
    assert all(r.get("aborted_reason") == "llm_error" for r in service_rows)
    assert all(r.get("anomaly_score") is None for r in service_rows)
    # No false alert off an un-reviewed (score None) unit.
    assert webhook_calls == []
    # Run-level completeness signal: nothing was actually reviewed.
    summaries = [r for r in rows if r.get("type") == "run_summary"]
    assert len(summaries) == 1
    assert summaries[0]["units_reviewed"] == 0
    assert summaries[0]["units_aborted"] == len(service_rows)
    assert summaries[0]["aborted_reasons"] == ["llm_error"]
    # Zero reviewed: the run is failed (exit 2), NOT green.
    assert summaries[0]["status"] == "failed"
    assert log_review_mod._run_status(out) == "failed"
    assert log_review_mod._count_aborted_rows(out) == len(service_rows)


def test_review_chunks_genuine_parse_failure_is_its_own_not_reviewed_reason(log_review_mod) -> None:
    # Regression guard: the backend-error branch must NOT swallow a genuine parse
    # failure: a model that DID respond (non-empty text) but not with JSON keeps its
    # own parse_error label and reason, never "llm_error". It is NOT a review,
    # though: the 2026-10-10 triage found every such reply came from a prompt the
    # 4k context had truncated (19 of 19 parse errors, 0 of 49 normal rows), so it
    # was scored 0 for a log the model never saw. It is counted as not reviewed.
    chunks = {"sibyl-gamma": "log g"}
    client = _FakeClient({"sibyl-gamma": "I cannot answer in JSON, sorry."})
    rows = log_review_mod._review_chunks(chunks, model="m", client=client)
    assert len(rows) == 1
    row = rows[0]
    assert row["anomaly_score"] is None
    assert row.get("parse_error") is True
    assert row["aborted"] is True
    assert row["aborted_reason"] == "parse_error"


def test_run_log_review_time_budget_writes_partial_and_no_false_alert(
    log_review_mod, tmp_path, sleeps
) -> None:
    # A blown budget must still write a file (partial output beats a SIGTERM's
    # zero output) and must NOT fire the anomaly webhook off un-reviewed units.
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient({}),
            time_budget_s=0.0,
        )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows
    service_rows = [r for r in rows if r.get("type") != "run_summary"]
    assert service_rows
    assert all(r.get("aborted") for r in service_rows)
    assert webhook_calls == []
    # The run-level completeness signal: one summary row with honest counts.
    summaries = [r for r in rows if r.get("type") == "run_summary"]
    assert len(summaries) == 1
    assert summaries[0]["units_aborted"] == len(service_rows)
    assert summaries[0]["units_reviewed"] == 0
    assert summaries[0]["aborted_reasons"] == ["time_budget"]
    assert summaries[0]["status"] == "failed"


def test_run_log_review_reviewed_anomaly_still_alerts(log_review_mod, tmp_path) -> None:
    # Guard the alert path in the OTHER direction from the no-false-alert test:
    # the None-tolerant score coercion must not suppress a genuinely anomalous
    # reviewed unit — an over-eager "skip aborted" filter that swallows real
    # alerts would be worse than the false-positive it prevents.
    webhook_calls: list[dict] = []
    client = _FakeClient(
        {"sibyl-beta": '{"anomaly_score": 95, "summary": "OOM loop", "action_recommended": "page"}'}
    )
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=client,
            time_budget_s=None,
        )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert any((r.get("anomaly_score") or 0) >= 70 for r in rows)
    assert len(webhook_calls) == 1
    alerted_services = [a["service"] for a in webhook_calls[0]["p"]["alerts"]]
    assert "sibyl-beta" in alerted_services


def test_count_aborted_rows_counts_only_aborted_service_rows(log_review_mod, tmp_path) -> None:
    # The CLI's not-reviewed count counts aborted SERVICE rows; the run_summary
    # row and reviewed rows never count, and junk lines are skipped.
    report = tmp_path / "log_review_2026-08-10.jsonl"
    report.write_text(
        "\n".join(
            [
                json.dumps({"service": "sibyl-a", "anomaly_score": 12}),
                json.dumps({"service": "sibyl-b", "anomaly_score": None, "aborted": True}),
                json.dumps({"service": "sibyl-c", "anomaly_score": None, "aborted": True}),
                json.dumps({"type": "run_summary", "units_aborted": 2, "units_reviewed": 1}),
                "not json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert log_review_mod._count_aborted_rows(report) == 2


def test_count_aborted_rows_clean_run_is_zero(log_review_mod, tmp_path) -> None:
    report = tmp_path / "log_review_2026-08-10.jsonl"
    report.write_text(
        json.dumps({"service": "sibyl-a", "anomaly_score": 0})
        + "\n"
        + json.dumps({"type": "run_summary", "units_aborted": 0, "units_reviewed": 1})
        + "\n",
        encoding="utf-8",
    )
    assert log_review_mod._count_aborted_rows(report) == 0


def test_run_log_review_non_sibyl_lines_filtered(log_review_mod, tmp_path) -> None:
    mixed = _sample_journal() + "2026-04-24T05:00:10+00:00 gmk sshd[999]: login\n"
    out = log_review_mod.run_log_review(
        since="24 hours ago",
        output_dir=tmp_path,
        journalctl_impl=lambda *a, **kw: mixed,
        client=_FakeClient(
            {
                "sibyl-": '{"service": "x", "anomaly_score": 0, "summary": "s", "action_recommended": "n"}'
            }
        ),
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    services = {r["service"] for r in rows if r.get("type") != "run_summary"}
    assert "sshd" not in services


def test_run_log_review_first_unit_reviewed_rest_backend_down(
    log_review_mod, tmp_path, sleeps
) -> None:
    # Regression for OPS_TICKET #2876: Ollama was available for the first unit
    # in the batch then crashed. The reviewed unit must carry its real
    # anomaly_score; the remaining units must be flagged aborted
    # (anomaly_score=None, NOT a score-0 parse-error clean review that would
    # hide a real anomaly behind an all-clear). 1 of 3 reviewed is below the
    # 0.5 floor, so the run is failed (exit 2) and the incident pipeline sees it.
    from sibyl.llm.local_client import OllamaError

    calls: list[int] = []
    _boom = OllamaError("Ollama connection refused at http://localhost:11434")

    class _Proxy:
        def create(self, **_kw: Any) -> _FakeResponse:
            calls.append(1)
            if len(calls) == 1:
                # First call (sibyl-alpha, alphabetically first): answer OK.
                return _FakeResponse(
                    content=[
                        _FakeTextBlock(
                            text=(
                                '{"service": "sibyl-alpha", "anomaly_score": 5,'
                                ' "summary": "ok", "action_recommended": "none"}'
                            )
                        )
                    ]
                )
            raise _boom

    class _FirstOkThenBoomClient:
        def __init__(self) -> None:
            self.messages = _Proxy()

    # Three services in the journal; _chunk_by_service sorts them alphabetically
    # so sibyl-alpha is processed first and gets the successful call.
    journal = (
        "2026-08-17T05:03:01+00:00 gmk sibyl-alpha[101]: startup ok\n"
        "2026-08-17T05:03:02+00:00 gmk sibyl-beta[201]: some error\n"
        "2026-08-17T05:03:03+00:00 gmk sibyl-gamma[301]: another error\n"
    )
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod,
        "_post_webhook",
        lambda u, p: webhook_calls.append(p) or True,
    ):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: journal,
            client=_FirstOkThenBoomClient(),
        )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    service_rows = [r for r in rows if r.get("type") != "run_summary"]
    assert len(service_rows) == 3
    by_svc = {r["service"]: r for r in service_rows}
    # sibyl-alpha (alphabetically first) was reviewed — real score, not aborted.
    assert by_svc["sibyl-alpha"]["anomaly_score"] == 5
    assert not by_svc["sibyl-alpha"].get("aborted")
    # sibyl-beta and sibyl-gamma were not reviewed after the backend went down —
    # anomaly_score must be None (never 0), flagged aborted so the run is NOT
    # counted as a silent all-clear by any score-only aggregator.
    for svc in ("sibyl-beta", "sibyl-gamma"):
        assert by_svc[svc]["anomaly_score"] is None, f"{svc} must not be scored clean"
        assert by_svc[svc].get("aborted") is True
        assert by_svc[svc].get("aborted_reason") == "llm_error"
    # No false webhook alert from aborted (un-reviewed) units — anomaly_score=None
    # must never reach the alert path.
    assert webhook_calls == []
    # Run-level completeness signal: 1 reviewed, 2 aborted.
    summaries = [r for r in rows if r.get("type") == "run_summary"]
    assert len(summaries) == 1
    assert summaries[0]["units_reviewed"] == 1
    assert summaries[0]["units_aborted"] == 2
    # Below the floor: failed (exit 2), not a silent green.
    assert summaries[0]["status"] == "failed"
    assert log_review_mod._run_status(out) == "failed"
    assert log_review_mod._count_aborted_rows(out) == 2


# ---------------------------------------------------------------------------
# #2578: the exit-code contract, driven through the real CLI (``main()``).
#
# Operator decision ("Both"): partial coverage is a WARNING (exit 0) while the
# reviewed share is at or above ``--coverage-floor`` (default 0.5); the run is
# still a FAILURE (exit 2) when fewer than that share was reviewed, when zero
# units were reviewed, or when the backend was down (``backend_down`` or
# ``model_missing`` in the abort reasons) — whatever the ratio. Boundary: the
# operator's wording is "fail when FEWER than half were reviewed", so exactly
# at the floor PASSES (reviewed >= floor * total).
# ---------------------------------------------------------------------------


def _journal_n(n: int) -> str:
    """A journal with ``n`` distinct sibyl-* units, named so sort order == index."""
    return "".join(
        f"2026-10-18T05:00:{i % 60:02d}+00:00 gmk sibyl-u{i:03d}[{100 + i}]: tick\n"
        for i in range(n)
    )


def _outcomes(**counts: int) -> list[str]:
    """Ordered outcome list, e.g. ``_outcomes(ok=55, llm_error=20, time_budget=2)``."""
    out: list[str] = []
    for kind, n in counts.items():
        out.extend([kind] * n)
    return out


def _fake_run_batch(outcomes: list[str]):
    """A ``run_batch`` stand-in returning the real ``BatchResult`` shapes.

    Each shape mirrors what ``sibyl.llm.batch_jobs.llm_batch_runner.run_batch``
    emits for that outcome (read from its source): a parsed reply; a failed call
    (``raw=""``, an error, no ``aborted`` flag); unparseable prose; and the
    runner's own aborts, which carry ``extra={"aborted": True, "aborted_reason":
    <time_budget|backend_down|model_missing>}``.
    """
    from sibyl.llm.batch_jobs.llm_batch_runner import BatchResult

    def _run_batch(*, items, **_kw):
        items = list(items)
        assert len(items) == len(outcomes), (len(items), len(outcomes))
        results = []
        for item, kind in zip(items, outcomes, strict=True):
            svc = item["service"]
            if kind == "ok":
                results.append(
                    BatchResult(
                        item=item,
                        raw="{}",
                        parsed={
                            "service": svc,
                            "anomaly_score": 3,
                            "summary": "fine",
                            "action_recommended": "none",
                        },
                    )
                )
            elif kind == "llm_error":
                results.append(
                    BatchResult(
                        item=item,
                        raw="",
                        error="llm_call: Ollama read timeout after 300.0s",
                    )
                )
            elif kind == "parse_error":
                results.append(BatchResult(item=item, raw="I could not read the whole log."))
            elif kind in ("time_budget", "backend_down", "model_missing"):
                results.append(
                    BatchResult(
                        item=item,
                        raw="",
                        error=f"aborted: {kind}",
                        extra={"aborted": True, "aborted_reason": kind},
                    )
                )
            else:  # pragma: no cover - test bug
                raise AssertionError(kind)
        return results

    return _run_batch


def _invoke_main(log_review_mod, tmp_path: Path, outcomes: list[str], *extra_args: str):
    """Run the real CLI over a journal of ``len(outcomes)`` units."""
    from typer.testing import CliRunner

    journal = _journal_n(len(outcomes))
    with (
        patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal),
        patch("sibyl.llm.batch_jobs.run_batch", _fake_run_batch(outcomes)),
        # run_log_review resolves the client itself (for its post-flight probe).
        # Only an ok probe passes (round 2, R2-1), so the stub answers ok: these
        # tests are about coverage, not the post-flight.
        patch("sibyl.llm.factory.get_llm_client", lambda *a, **kw: _ProbeOnlyClient([])),
        patch.object(log_review_mod, "_post_webhook", lambda u, p: True),
        patch.object(log_review_mod, "_postflight_sleep", lambda s: None),
    ):
        result = CliRunner().invoke(
            log_review_mod.app, ["--output-dir", str(tmp_path), *extra_args]
        )
    return result


def _summary(tmp_path: Path) -> dict[str, Any]:
    (report,) = sorted(tmp_path.glob("log_review_*.jsonl"))
    rows = [json.loads(line) for line in report.read_text().splitlines() if line]
    summaries = [r for r in rows if r.get("type") == "run_summary"]
    assert len(summaries) == 1, summaries
    return summaries[0]


def _incomplete_records(caplog) -> list[Any]:
    return [r for r in caplog.records if "OVERNIGHT_REVIEW_INCOMPLETE" in r.getMessage()]


def test_main_partial_above_floor_warns_and_exits_0(log_review_mod, tmp_path, caplog) -> None:
    # (a) Last night's real shape (2026-10-18): 55 reviewed, 22 not, reasons
    # llm_error + time_budget. A partial run above the floor is a WARNING.
    caplog.set_level("INFO")
    outcomes = _outcomes(ok=55, llm_error=20, time_budget=2)
    result = _invoke_main(log_review_mod, tmp_path, outcomes)
    assert result.exit_code == 0, result.output
    recs = _incomplete_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelname == "WARNING"
    assert "reviewed=55" in recs[0].getMessage()
    assert "aborted=22" in recs[0].getMessage()
    summary = _summary(tmp_path)
    assert summary["status"] == "partial"
    assert summary["units_total"] == 77
    assert summary["units_reviewed"] == 55
    assert summary["units_aborted"] == 22
    assert summary["aborted_reasons"] == ["llm_error", "time_budget"]
    assert summary["coverage_floor"] == 0.5


def test_main_coverage_below_floor_fails(log_review_mod, tmp_path, caplog) -> None:
    # (b) 30 of 70 reviewed is below half: still a failure.
    caplog.set_level("INFO")
    result = _invoke_main(log_review_mod, tmp_path, _outcomes(ok=30, llm_error=40))
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["status"] == "failed"
    assert summary["units_aborted"] == 40
    recs = _incomplete_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelname == "ERROR"


@pytest.mark.parametrize("down_reason", ["backend_down", "model_missing"])
def test_main_backend_down_fails_regardless_of_coverage(
    log_review_mod, tmp_path, down_reason
) -> None:
    # (c) 60 of 71 reviewed (85%) is well above the floor, but the backend was
    # declared down: on 10-15 a backend_down night still reviewed 40 of 71 (56%),
    # so a ratio-only floor would have passed it. It must fail.
    outcomes = _outcomes(ok=60, llm_error=5, **{down_reason: 6})
    result = _invoke_main(log_review_mod, tmp_path, outcomes)
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["status"] == "failed"
    assert down_reason in summary["aborted_reasons"]


def test_main_real_circuit_breaker_trip_fails_despite_coverage(log_review_mod, tmp_path) -> None:
    # (c, real runner) 14 of 20 units answer, then the backend dies: the REAL
    # run_batch records 5 llm_error rows and trips its breaker (5 consecutive
    # failures) into backend_down for the rest. 14/20 = 0.7 >= 0.5, yet exit 2.
    from typer.testing import CliRunner

    from sibyl.llm.local_client import OllamaError

    calls: list[int] = []

    class _Proxy:
        def create(self, **_kw: Any) -> _FakeResponse:
            calls.append(1)
            if len(calls) <= 14:
                return _FakeResponse(
                    content=[
                        _FakeTextBlock(
                            text='{"anomaly_score": 1, "summary": "ok", "action_recommended": "none"}'
                        )
                    ]
                )
            raise OllamaError("Ollama connection refused at http://localhost:11434")

    class _Client:
        def __init__(self) -> None:
            self.messages = _Proxy()

    journal = _journal_n(20)
    with (
        patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal),
        patch("sibyl.llm.factory.get_llm_client", lambda *a, **kw: _Client()),
        patch.object(log_review_mod, "_post_webhook", lambda u, p: True),
    ):
        result = CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["units_reviewed"] == 14
    assert summary["aborted_reasons"] == ["backend_down", "llm_error"]
    assert summary["status"] == "failed"


def test_main_real_preflight_backend_down_fails(log_review_mod, tmp_path) -> None:
    # (c, real runner) The pre-flight check reports backend_down: every unit is
    # aborted before any call.
    from types import SimpleNamespace

    from typer.testing import CliRunner

    class _Client:
        messages = None

        def check_available(self, *, model: str) -> Any:
            return SimpleNamespace(reason="backend_down", message="connection refused")

    journal = _journal_n(3)
    with (
        patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal),
        patch("sibyl.llm.factory.get_llm_client", lambda *a, **kw: _Client()),
        patch.object(log_review_mod, "_post_webhook", lambda u, p: True),
    ):
        result = CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert result.exit_code == 2, result.output
    assert _summary(tmp_path)["aborted_reasons"] == ["backend_down"]


def test_main_zero_reviewed_fails_even_with_floor_zero(log_review_mod, tmp_path) -> None:
    # (d) Nothing reviewed is a failure — even with --coverage-floor 0, where the
    # ratio test alone (0 >= 0 * total) would pass.
    result = _invoke_main(
        log_review_mod, tmp_path, _outcomes(time_budget=4), "--coverage-floor", "0"
    )
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["units_reviewed"] == 0
    assert summary["status"] == "failed"


@pytest.mark.parametrize(
    "journal",
    [
        "",  # journalctl produced nothing (missing, timed out, or broken)
        "2026-10-18T05:00:01+00:00 gmk sshd[9]: login\n",  # no sibyl-* lines
    ],
)
def test_main_no_units_in_journal_fails(log_review_mod, tmp_path, journal) -> None:
    # (d) A run that reviewed no unit because the journal had none is not a
    # review: it used to write a __meta__ placeholder and exit 0 (green).
    from typer.testing import CliRunner

    with patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal):
        result = CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["units_total"] == 0
    assert summary["units_reviewed"] == 0
    assert summary["status"] == "failed"


@pytest.mark.parametrize(
    ("reviewed", "expected_exit", "expected_status"),
    [
        (4, 2, "failed"),  # just below the floor
        (5, 0, "partial"),  # exactly AT the floor: not "fewer than half" -> passes
        (6, 0, "partial"),  # just above
    ],
)
def test_main_floor_boundary_default(
    log_review_mod, tmp_path, reviewed, expected_exit, expected_status
) -> None:
    # (e) Floor 0.5 over 10 units, pinned from both sides of the exact boundary.
    outcomes = _outcomes(ok=reviewed, llm_error=10 - reviewed)
    result = _invoke_main(log_review_mod, tmp_path, outcomes)
    assert result.exit_code == expected_exit, result.output
    assert _summary(tmp_path)["status"] == expected_status


@pytest.mark.parametrize(
    ("reviewed", "expected_exit"),
    [(7, 2), (8, 0), (9, 0)],
)
def test_main_floor_boundary_custom_option(
    log_review_mod, tmp_path, reviewed, expected_exit
) -> None:
    # (e) The CLI option is wired: --coverage-floor 0.8 over 10 units.
    outcomes = _outcomes(ok=reviewed, time_budget=10 - reviewed)
    result = _invoke_main(log_review_mod, tmp_path, outcomes, "--coverage-floor", "0.8")
    assert result.exit_code == expected_exit, result.output
    assert _summary(tmp_path)["coverage_floor"] == 0.8


@pytest.mark.parametrize("bad", ["-0.1", "1.01"])
def test_main_rejects_out_of_range_floor(log_review_mod, tmp_path, bad) -> None:
    result = _invoke_main(log_review_mod, tmp_path, _outcomes(ok=2), "--coverage-floor", bad)
    assert result.exit_code == 2
    assert not list(tmp_path.glob("log_review_*.jsonl"))


@pytest.mark.parametrize(
    ("ok", "bad", "expected_exit"),
    [(50, 27, 0), (30, 40, 2)],
)
def test_main_parse_errors_count_as_not_reviewed(
    log_review_mod, tmp_path, ok, bad, expected_exit
) -> None:
    # (f) Unparseable replies stay not-reviewed (#2530): they reduce coverage
    # exactly like a timeout does, and are counted as aborted.
    result = _invoke_main(log_review_mod, tmp_path, _outcomes(ok=ok, parse_error=bad))
    assert result.exit_code == expected_exit, result.output
    summary = _summary(tmp_path)
    assert summary["units_reviewed"] == ok
    assert summary["units_aborted"] == bad
    assert summary["aborted_reasons"] == ["parse_error"]


def test_main_clean_run_exits_0_without_warning(log_review_mod, tmp_path, caplog) -> None:
    # (g) Must-survive: a fully reviewed run is green and silent.
    caplog.set_level("INFO")
    result = _invoke_main(log_review_mod, tmp_path, _outcomes(ok=12))
    assert result.exit_code == 0, result.output
    assert _incomplete_records(caplog) == []
    assert not [r for r in caplog.records if r.levelno >= 30]
    summary = _summary(tmp_path)
    assert summary["status"] == "complete"
    assert summary["units_aborted"] == 0
    assert summary["units_reviewed"] == 12


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([{"type": "run_summary", "status": "complete"}], "complete"),
        ([{"type": "run_summary", "status": "partial"}], "partial"),
        ([{"type": "run_summary", "status": "failed"}], "failed"),
        ([{"service": "sibyl-a", "anomaly_score": 1}], "failed"),  # no summary row
        ([{"type": "run_summary"}], "failed"),  # no status
        ([{"type": "run_summary", "status": "bogus"}], "failed"),
        (
            [
                {"type": "run_summary", "status": "complete"},
                {"type": "run_summary", "status": "complete"},
            ],
            "failed",
        ),
    ],
)
def test_run_status_fails_closed(log_review_mod, tmp_path, lines, expected) -> None:
    report = tmp_path / "log_review_2026-10-18.jsonl"
    report.write_text("".join(json.dumps(r) + "\n" for r in lines) + "junk\n", encoding="utf-8")
    assert log_review_mod._run_status(report) == expected


@pytest.mark.parametrize(("reviewed", "expected_exit"), [(9, 2), (10, 0)])
def test_main_floor_one_is_accepted_and_demands_full_coverage(
    log_review_mod, tmp_path, reviewed, expected_exit
) -> None:
    # The top of the valid range: --coverage-floor 1 is accepted (not a usage
    # error) and makes any not-reviewed unit a failure.
    outcomes = _outcomes(ok=reviewed, time_budget=10 - reviewed)
    result = _invoke_main(log_review_mod, tmp_path, outcomes, "--coverage-floor", "1")
    assert result.exit_code == expected_exit, result.output
    assert _summary(tmp_path)["coverage_floor"] == 1.0


# ---------------------------------------------------------------------------
# Fold of the #2578 verify round (fold.md). Each test below failed on 21c8dac79.
# ---------------------------------------------------------------------------


class _TailDeathClient:
    """Answers ``ok_first`` calls, then every call fails like a refused connection.

    ``check_available`` is the pre/post-flight probe (``OllamaClient``'s
    structured contract): ``verdicts`` is consumed one per probe, so the first
    entry answers the pre-flight and the second the post-flight.
    """

    def __init__(self, ok_first: int, verdicts: list[Any]) -> None:
        from sibyl.llm.local_client import OllamaError

        self.calls = 0
        self.probes: list[str] = []
        self.probe_kwargs: list[dict[str, Any]] = []
        self._verdicts = list(verdicts)
        outer = self

        class _Proxy:
            def create(self, **_kw: Any) -> _FakeResponse:
                outer.calls += 1
                if outer.calls <= ok_first:
                    return _FakeResponse(
                        content=[
                            _FakeTextBlock(
                                text='{"anomaly_score": 1, "summary": "ok", '
                                '"action_recommended": "none"}'
                            )
                        ]
                    )
                raise OllamaError("Ollama connection refused at http://localhost:11434")

        self.messages = _Proxy()

    def check_available(self, *, model: str, **kw: Any) -> Any:
        self.probes.append(model)
        self.probe_kwargs.append(kw)
        verdict = self._verdicts.pop(0) if self._verdicts else None
        if isinstance(verdict, Exception):
            raise verdict
        return verdict


def _invoke_real_runner(log_review_mod, tmp_path: Path, client: Any, n: int, *args: str):
    from typer.testing import CliRunner

    journal = _journal_n(n)
    with (
        patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal),
        patch("sibyl.llm.factory.get_llm_client", lambda *a, **kw: client),
        patch.object(log_review_mod, "_post_webhook", lambda u, p: True),
    ):
        return CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path), *args])


def test_main_backend_dead_in_last_units_fails_via_postflight(
    log_review_mod, tmp_path, sleeps
) -> None:
    # verify LOW-2 / fail-open LOW-1: the backend dies with 4 units left, so the
    # 5-in-a-row breaker never trips and the rows stay llm_error (16/20 = 0.8).
    # The post-flight probe (and its one retry) sees the refused connection:
    # the run must fail.
    from types import SimpleNamespace

    down = SimpleNamespace(reason="backend_down", message="connection refused")
    client = _TailDeathClient(ok_first=16, verdicts=[None, down, down])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["units_reviewed"] == 16
    assert summary["aborted_reasons"] == ["llm_error"]
    assert summary["postflight_reason"] == "backend_down"
    assert summary["status"] == "failed"
    assert len(client.probes) == 3


@pytest.mark.parametrize("verdict", ["model_missing"])
def test_main_postflight_model_missing_fails(log_review_mod, tmp_path, sleeps, verdict) -> None:
    from types import SimpleNamespace

    gone = SimpleNamespace(reason=verdict, message="gone")
    client = _TailDeathClient(ok_first=16, verdicts=[None, gone, gone])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 2, result.output
    assert _summary(tmp_path)["postflight_reason"] == verdict


@pytest.mark.parametrize(
    "postflight",
    [None, RuntimeError("probe blew up"), "legacy-string-verdict"],
)
def test_main_inconclusive_postflight_stays_partial(
    log_review_mod, tmp_path, sleeps, postflight
) -> None:
    # Must-survive control: an alive backend leaves a tail of llm_error timeouts
    # partial, as on the real 10-16 and 10-18 nights. Since round 2 (R2-1) an
    # inconclusive / raising first probe passes only because the retry is ok.
    # The probe never crashes the run.
    client = _TailDeathClient(ok_first=16, verdicts=[None, postflight, None])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 0, result.output
    summary = _summary(tmp_path)
    assert summary["status"] == "partial"
    assert summary["postflight_reason"] is None
    assert len(client.probes) == (2 if postflight is None else 3)


def test_main_no_postflight_probe_without_llm_errors(log_review_mod, tmp_path) -> None:
    # Only the pre-flight probes a clean run; the post-flight is for llm_error.
    client = _TailDeathClient(ok_first=99, verdicts=[None])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 6)
    assert result.exit_code == 0, result.output
    assert len(client.probes) == 1
    assert _summary(tmp_path)["postflight_reason"] is None


@pytest.mark.parametrize(
    ("total", "reviewed", "floor", "expected_exit"),
    [
        (75, 42, "0.56", 0),  # exactly 56%: float 0.56 * 75 = 42.00000000000001
        (75, 41, "0.56", 2),
        (100, 29, "0.29", 0),  # 0.29 * 100 = 28.999999999999996 (must still pass at 29)
        (100, 28, "0.29", 2),
    ],
)
def test_main_floor_is_compared_exactly(
    log_review_mod, tmp_path, total, reviewed, floor, expected_exit
) -> None:
    # verify-correctness LOW-1: "exactly at the floor passes" must hold for
    # non-default floors too, not only where floor * total is exact in binary.
    outcomes = _outcomes(ok=reviewed, time_budget=total - reviewed)
    result = _invoke_main(log_review_mod, tmp_path, outcomes, "--coverage-floor", floor)
    assert result.exit_code == expected_exit, result.output


@pytest.mark.parametrize(
    ("journal", "reason"),
    [
        ("", "no_journal_output"),
        ("2026-10-18T05:00:01+00:00 gmk sshd[9]: login\n", "no_sibyl_units"),
    ],
)
def test_no_units_run_logs_error_and_names_its_reason(
    log_review_mod, tmp_path, caplog, journal, reason
) -> None:
    # verify-correctness LOW-3/LOW-4: the empty-run ERROR line was unpinned, and
    # the summary carried no reason (the brief printed "reasons=none").
    from typer.testing import CliRunner

    caplog.set_level("INFO")
    with patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal):
        result = CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert result.exit_code == 2, result.output
    recs = _incomplete_records(caplog)
    assert len(recs) == 1
    assert recs[0].levelname == "ERROR"
    assert f"reasons={reason}" in recs[0].getMessage()
    assert _summary(tmp_path)["failure_reason"] == reason


def test_main_partial_names_the_count_on_stderr(log_review_mod, tmp_path) -> None:
    # verify-correctness LOW-3: the partial stderr line was unpinned.
    result = _invoke_main(log_review_mod, tmp_path, _outcomes(ok=7, time_budget=3))
    assert result.exit_code == 0
    assert "INCOMPLETE: 3 unit(s) not reviewed" in result.stderr
    assert "partial" in result.stderr


def _timer_and_service() -> tuple[str, str]:
    deploy = Path(__file__).resolve().parents[3] / "deploy" / "systemd"
    timer = (deploy / "sibyl-overnight-log-review.timer").read_text(encoding="utf-8")
    service = (deploy / "sibyl-overnight-log-review.service").read_text(encoding="utf-8")
    return timer, service


def test_lookback_covers_the_longest_gap_between_runs() -> None:
    # verify-deploy LOW-2: a timer in America/New_York fires 25h apart on the
    # night DST ends; a 24h lookback leaves an hour of logs never reviewed.
    # Panel round 1 row 8: RandomizedDelaySec adds up to its bound on top
    # (gap = 25h + d2 - d1, each d in [0, RandomizedDelaySec]).
    import re

    timer, service = _timer_and_service()
    (calendar,) = re.findall(r"^OnCalendar=(.+)$", timer, flags=re.M)
    delays = re.findall(r"^RandomizedDelaySec=(\d+)s?$", timer, flags=re.M)
    assert len(delays) <= 1, delays
    delay_s = int(delays[0]) if delays else 0
    m = re.search(r'--since "(\d+) hours ago"', service)
    assert m, "ExecStart must pass --since as 'N hours ago'"
    base_h = 24 if calendar.strip().endswith("UTC") else 25
    needed_s = base_h * 3600 + delay_s
    assert int(m.group(1)) * 3600 >= needed_s, (calendar, delay_s, m.group(0))


# ---------------------------------------------------------------------------
# Fold of panel round 1 (ADJUDICATION.md). Each test below failed on e64ace854.
# ---------------------------------------------------------------------------


def test_script_since_default_matches_the_unit(log_review_mod) -> None:
    # Row 7: the script default and its docs said 24h while the unit passed 25h.
    import inspect
    import re

    _, service = _timer_and_service()
    m = re.search(r'--since "([^"]+)"', service)
    assert m
    unit_since = m.group(1)
    assert inspect.signature(log_review_mod.run_log_review).parameters["since"].default == (
        unit_since
    )
    assert inspect.signature(log_review_mod.main).parameters["since"].default.default == (
        unit_since
    )
    assert f'[--since "{unit_since}"]' in (log_review_mod.__doc__ or "")


@pytest.fixture
def sleeps(log_review_mod) -> list[float]:
    """Records the post-flight retry waits instead of sleeping."""
    calls: list[float] = []
    with patch.object(log_review_mod, "_postflight_sleep", calls.append):
        yield calls


def _probe_timeout() -> Exception:
    from sibyl.llm.local_client import ProbeTimeout

    return ProbeTimeout("Ollama /api/tags probe timed out (ReadTimeout)")


def test_postflight_two_timeouts_are_backend_unresponsive_and_fail(
    log_review_mod, tmp_path, sleeps
) -> None:
    # Row 1: the probe runs after the serial batch, so a timeout on it means a
    # hung server. One retry after a wait; two timeouts in a row fail the run.
    client = _TailDeathClient(ok_first=16, verdicts=[None, _probe_timeout(), _probe_timeout()])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    assert summary["postflight_reason"] == "backend_unresponsive"
    assert summary["postflight_outcome"] == "backend_unresponsive"
    assert summary["status"] == "failed"
    assert len(client.probes) == 3  # pre-flight + post-flight + exactly one retry
    assert sleeps == [log_review_mod.POSTFLIGHT_RETRY_WAIT_S]
    assert log_review_mod.POSTFLIGHT_RETRY_WAIT_S == 30.0


@pytest.mark.parametrize(
    ("retry_verdict", "outcome", "expected_exit"),
    [
        (None, "ok_after_retry:timeout", 0),
        ("down", "backend_down", 2),
        (RuntimeError("probe blew up"), "inconclusive:raised", 2),
        ("legacy-string-verdict", "inconclusive:unstructured", 2),
    ],
)
def test_postflight_one_timeout_then_the_retry_decides(
    log_review_mod, tmp_path, sleeps, retry_verdict, outcome, expected_exit
) -> None:
    # Must-survive: a single timeout is not unresponsive; the retry decides,
    # and only an ok retry passes (round 2, R2-1).
    from types import SimpleNamespace

    if retry_verdict == "down":
        retry_verdict = SimpleNamespace(reason="backend_down", message="refused")
    client = _TailDeathClient(ok_first=16, verdicts=[None, _probe_timeout(), retry_verdict])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == expected_exit, result.output
    summary = _summary(tmp_path)
    assert summary["postflight_outcome"] == outcome
    assert len(client.probes) == 3
    assert sleeps == [30.0]


@pytest.mark.parametrize(
    ("verdict", "outcome", "reason"),
    [
        (None, "ok", None),
        (RuntimeError("probe blew up"), "inconclusive:raised", None),
        ("legacy-string-verdict", "inconclusive:unstructured", None),
        ("down", "backend_down", "backend_down"),
    ],
)
def test_postflight_outcome_is_recorded_and_only_ok_skips_the_retry(
    log_review_mod, tmp_path, sleeps, verdict, outcome, reason
) -> None:
    # Row 1: every probe outcome is recorded. Round 2 (R2-1): only ok skips the
    # retry; any other first outcome is retried, and an ok retry records it.
    from types import SimpleNamespace

    if verdict == "down":
        verdict = SimpleNamespace(reason="backend_down", message="refused")
    client = _TailDeathClient(ok_first=16, verdicts=[None, verdict, None])
    _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    summary = _summary(tmp_path)
    assert summary["postflight_reason"] is None
    if outcome == "ok":
        assert summary["postflight_outcome"] == "ok"
        assert len(client.probes) == 2
        assert sleeps == []
    else:
        assert summary["postflight_outcome"] == f"ok_after_retry:{outcome}"
        assert len(client.probes) == 3
        assert sleeps == [30.0]


def test_postflight_asks_for_timeouts_but_the_preflight_does_not(
    log_review_mod, tmp_path, sleeps
) -> None:
    # Row 1: the pre-flight (#1851) contract is unchanged: run_batch never asks
    # the probe to raise on a timeout; only the post-flight does.
    client = _TailDeathClient(ok_first=16, verdicts=[None, None])
    _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert client.probe_kwargs == [{}, {"raise_on_timeout": True, "raise_on_inconclusive": True}]


@pytest.mark.parametrize(
    ("get_kwargs", "outcome"),
    [
        ({"status": 500}, "inconclusive:http_500"),
        ({"status": 503}, "inconclusive:http_503"),
        ({"status": 200, "body": "not json"}, "inconclusive:unparseable"),
        ({"exc": "read_error"}, "inconclusive:transport_error"),
        ({"exc": "protocol_error"}, "inconclusive:transport_error"),
    ],
)
def test_postflight_records_what_the_real_client_swallowed(
    log_review_mod, sleeps, get_kwargs, outcome
) -> None:
    # #2592 fold-1 verify F2: the real OllamaClient returned None (recorded as
    # "ok", so the brief stayed quiet) for a 5xx, an unparseable body and a
    # non-timeout transport error. Each is now its own inconclusive outcome;
    # since round 2 (R2-1) it is retried once and, repeated, fails the run.
    import httpx

    from sibyl.llm.local_client import OllamaClient

    def fake_get(self: Any, url: str, **_kw: Any) -> httpx.Response:
        req = httpx.Request("GET", url)
        if get_kwargs.get("exc") == "read_error":
            raise httpx.ReadError("reset by peer", request=req)
        if get_kwargs.get("exc") == "protocol_error":
            raise httpx.RemoteProtocolError("bad framing", request=req)
        return httpx.Response(get_kwargs["status"], text=get_kwargs.get("body", ""), request=req)

    with patch.object(httpx.Client, "get", fake_get):
        assert log_review_mod._postflight(OllamaClient(), "llama3.1:8b") == (outcome, outcome)
    assert sleeps == [30.0]


@pytest.mark.parametrize(
    ("get_kwargs", "expected"),
    [
        ({"status": 200, "json": {"models": [{"name": "llama3.1:8b"}]}}, (None, "ok")),
        ({"status": 200, "json": {"models": [{"name": "other:1b"}]}}, ("model_missing",) * 2),
        ({"exc": "connect"}, ("backend_down",) * 2),
    ],
)
def test_postflight_real_client_conclusive_answers_are_unchanged(
    log_review_mod, sleeps, get_kwargs, expected
) -> None:
    # Must-survive controls for the test above: ok is unchanged and not retried;
    # a conclusive failure is retried once (R2-1) and keeps its name.
    import httpx

    from sibyl.llm.local_client import OllamaClient

    def fake_get(self: Any, url: str, **_kw: Any) -> httpx.Response:
        req = httpx.Request("GET", url)
        if get_kwargs.get("exc") == "connect":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(get_kwargs["status"], json=get_kwargs["json"], request=req)

    with patch.object(httpx.Client, "get", fake_get):
        assert log_review_mod._postflight(OllamaClient(), "llama3.1:8b") == expected
    assert sleeps == ([] if expected == (None, "ok") else [30.0])


def test_clean_run_records_postflight_not_run(log_review_mod, tmp_path) -> None:
    client = _TailDeathClient(ok_first=99, verdicts=[None])
    _invoke_real_runner(log_review_mod, tmp_path, client, 6)
    assert _summary(tmp_path)["postflight_outcome"] == "not_run"


@pytest.mark.parametrize("journal", ["", "2026-10-18T05:00:01+00:00 gmk sshd[9]: login\n"])
def test_zero_unit_run_records_postflight_not_run(log_review_mod, tmp_path, journal) -> None:
    from typer.testing import CliRunner

    with patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal):
        CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert _summary(tmp_path)["postflight_outcome"] == "not_run"


class _ProbeOnlyClient:
    """A client for the fake run_batch: only the post-flight probe is real."""

    def __init__(self, verdicts: list[Any]) -> None:
        self.probes = 0
        self._verdicts = list(verdicts)

    def check_available(self, *, model: str, **_kw: Any) -> Any:
        self.probes += 1
        return self._verdicts.pop(0) if self._verdicts else None


def _invoke_fake_batch(log_review_mod, tmp_path: Path, outcomes: list[str], client: Any):
    from typer.testing import CliRunner

    journal = _journal_n(len(outcomes))
    with (
        patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal),
        patch("sibyl.llm.batch_jobs.run_batch", _fake_run_batch(outcomes)),
        patch("sibyl.llm.factory.get_llm_client", lambda *a, **kw: client),
        patch.object(log_review_mod, "_post_webhook", lambda u, p: True),
        patch.object(log_review_mod, "_postflight_sleep", lambda s: None),
    ):
        return CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])


@pytest.mark.parametrize("kind", ["parse_error", "time_budget", "llm_error"])
def test_postflight_probes_on_any_aborted_row(log_review_mod, tmp_path, kind) -> None:
    # Row 2: a parse_error (or time_budget) tail never probed; the backend that
    # died behind it passed.
    from types import SimpleNamespace

    down = SimpleNamespace(reason="backend_down", message="refused")
    client = _ProbeOnlyClient([down, down])
    result = _invoke_fake_batch(log_review_mod, tmp_path, _outcomes(ok=8, **{kind: 2}), client)
    assert client.probes == 2
    assert result.exit_code == 2, result.output
    assert _summary(tmp_path)["postflight_reason"] == "backend_down"


@pytest.mark.parametrize("down", ["backend_down", "model_missing"])
def test_postflight_skipped_when_a_backend_reason_is_recorded(
    log_review_mod, tmp_path, down
) -> None:
    # Must-survive: the run already fails on the recorded reason.
    client = _ProbeOnlyClient([None])
    result = _invoke_fake_batch(log_review_mod, tmp_path, _outcomes(ok=8, **{down: 2}), client)
    assert client.probes == 0
    assert result.exit_code == 2
    assert _summary(tmp_path)["postflight_outcome"] == "not_run"


def test_postflight_skipped_on_a_clean_run(log_review_mod, tmp_path) -> None:
    client = _ProbeOnlyClient([None])
    result = _invoke_fake_batch(log_review_mod, tmp_path, _outcomes(ok=10), client)
    assert client.probes == 0
    assert result.exit_code == 0


@pytest.mark.parametrize("reason", ["aborted", "None", "backend_unresponsive", "rate_limited"])
def test_unknown_abort_reason_fails_whatever_the_coverage(log_review_mod, reason) -> None:
    # Row 3: the consumer is an allowlist. 9 of 10 reviewed, one unknown reason.
    status = log_review_mod._coverage_status(
        units_total=10, units_reviewed=9, aborted_reasons=[reason], coverage_floor=0.5
    )
    assert status == "failed"


@pytest.mark.parametrize("reason", ["llm_error", "parse_error", "time_budget"])
@pytest.mark.parametrize("reviewed", [5, 9])
def test_each_benign_abort_reason_above_the_floor_is_partial(
    log_review_mod, reason, reviewed
) -> None:
    # Must-survive for row 3: every allowlisted reason, at and above the floor.
    status = log_review_mod._coverage_status(
        units_total=10, units_reviewed=reviewed, aborted_reasons=[reason], coverage_floor=0.5
    )
    assert status == "partial"


def test_benign_abort_reasons_are_exactly_the_runner_s_soft_reasons(log_review_mod) -> None:
    assert log_review_mod.BENIGN_ABORT_REASONS == frozenset(
        {"llm_error", "parse_error", "time_budget"}
    )


@pytest.mark.parametrize(
    ("postflight", "expected"),
    [
        ("backend_unresponsive", "failed"),
        ("backend_down", "failed"),
        ("model_missing", "failed"),
        (None, "partial"),
    ],
)
def test_postflight_failing_reasons(log_review_mod, postflight, expected) -> None:
    status = log_review_mod._coverage_status(
        units_total=10,
        units_reviewed=9,
        aborted_reasons=["llm_error"],
        coverage_floor=0.5,
        postflight_reason=postflight,
    )
    assert status == expected


@pytest.mark.parametrize(
    ("journal", "reason"),
    [
        ("", "no_journal_output"),
        ("2026-10-18T05:00:01+00:00 gmk sshd[9]: login\n", "no_sibyl_units"),
    ],
)
def test_zero_unit_failure_names_its_reason_on_stderr(
    log_review_mod, tmp_path, journal, reason
) -> None:
    # Row 11: "0 unit(s) not reviewed" said nothing about why.
    from typer.testing import CliRunner

    with patch.object(log_review_mod, "_run_journalctl", lambda since, units: journal):
        result = CliRunner().invoke(log_review_mod.app, ["--output-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert reason in result.stderr
    assert "0 unit(s) not reviewed" not in result.stderr


# ---------------------------------------------------------------------------
# Fold of panel round 2 (ADJUDICATION.md, Round 2). The post-flight is an
# allowlist: only "ok" passes, and any other first outcome gets ONE retry.
# ---------------------------------------------------------------------------


def _first_outcome(kind: str) -> tuple[Any, str]:
    """A scripted probe answer and the per-probe outcome it must be recorded as."""
    from types import SimpleNamespace

    from sibyl.llm.local_client import ProbeInconclusive

    return {
        "backend_down": (SimpleNamespace(reason="backend_down", message="refused"), "backend_down"),
        "model_missing": (SimpleNamespace(reason="model_missing", message="gone"), "model_missing"),
        "timeout": (_probe_timeout(), "timeout"),
        "raised": (RuntimeError("probe blew up"), "inconclusive:raised"),
        "type_error": (
            TypeError("check_available() got an unexpected keyword argument 'raise_on_timeout'"),
            "inconclusive:raised",
        ),
        "http_500": (
            ProbeInconclusive("Ollama /api/tags HTTP 500", kind="http_500"),
            "inconclusive:http_500",
        ),
        "transport_error": (
            ProbeInconclusive("reset by peer", kind="transport_error"),
            "inconclusive:transport_error",
        ),
        "legacy_string": ("legacy-string-verdict", "inconclusive:unstructured"),
        "unknown_reason": (
            SimpleNamespace(reason="rate_limited", message="?"),
            "inconclusive:unstructured",
        ),
    }[kind]


_NON_OK_KINDS = [
    "backend_down",
    "model_missing",
    "timeout",
    "raised",
    "type_error",
    "http_500",
    "transport_error",
    "legacy_string",
    "unknown_reason",
]


@pytest.mark.parametrize("kind", _NON_OK_KINDS)
def test_postflight_twice_not_ok_fails_the_run(log_review_mod, tmp_path, sleeps, kind) -> None:
    # R2-1: a non-ok first outcome is retried once; a second non-ok fails the
    # run with the second outcome as its reason. Two timeouts keep their name.
    first, outcome = _first_outcome(kind)
    second, _ = _first_outcome(kind)
    client = _TailDeathClient(ok_first=16, verdicts=[None, first, second])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 2, result.output
    summary = _summary(tmp_path)
    expected = "backend_unresponsive" if kind == "timeout" else outcome
    assert summary["postflight_reason"] == expected
    assert summary["postflight_outcome"] == expected
    assert summary["status"] == "failed"
    # Worst case stays 2 probes + 1 wait (the 30-min margin in the unit).
    assert len(client.probes) == 3
    assert sleeps == [log_review_mod.POSTFLIGHT_RETRY_WAIT_S]


@pytest.mark.parametrize("kind", _NON_OK_KINDS)
def test_postflight_ok_on_the_retry_passes_and_is_loud(
    log_review_mod, tmp_path, sleeps, caplog, kind
) -> None:
    # R2-1 must-survive: a non-ok first probe followed by ok does not fail the
    # run, but the first outcome is recorded and shown on every channel.
    caplog.set_level("INFO")
    first, outcome = _first_outcome(kind)
    client = _TailDeathClient(ok_first=16, verdicts=[None, first, None])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 0, result.output
    summary = _summary(tmp_path)
    assert summary["postflight_reason"] is None
    assert summary["postflight_outcome"] == f"ok_after_retry:{outcome}"
    assert summary["status"] == "partial"
    assert len(client.probes) == 3
    assert sleeps == [30.0]
    (rec,) = _incomplete_records(caplog)
    assert rec.levelname == "WARNING"
    assert f"postflight=ok_after_retry:{outcome}" in rec.getMessage()


def test_postflight_mixed_outcomes_fail_on_the_second(log_review_mod, tmp_path, sleeps) -> None:
    # A down server that hangs on the retry is not ok: the second outcome names it.
    first, _ = _first_outcome("backend_down")
    client = _TailDeathClient(ok_first=16, verdicts=[None, first, _probe_timeout()])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 2, result.output
    assert _summary(tmp_path)["postflight_reason"] == "timeout"


def test_postflight_ok_first_try_passes_without_a_retry(log_review_mod, tmp_path, sleeps) -> None:
    # Must-survive control: ok on the first probe passes, with no wait.
    client = _TailDeathClient(ok_first=16, verdicts=[None, None])
    result = _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    assert result.exit_code == 0, result.output
    summary = _summary(tmp_path)
    assert summary["postflight_outcome"] == "ok"
    assert summary["postflight_reason"] is None
    assert len(client.probes) == 2
    assert sleeps == []


def test_postflight_retry_uses_the_same_kwargs_and_preflight_is_unchanged(
    log_review_mod, tmp_path, sleeps
) -> None:
    # #1851 pin: run_batch's pre-flight is called with no kwargs; only the two
    # post-flight probes ask the client to raise.
    client = _TailDeathClient(ok_first=16, verdicts=[None, _probe_timeout(), None])
    _invoke_real_runner(log_review_mod, tmp_path, client, 20)
    kw = {"raise_on_timeout": True, "raise_on_inconclusive": True}
    assert client.probe_kwargs == [{}, kw, kw]


def test_postflight_client_without_check_available_fails(log_review_mod, tmp_path) -> None:
    # R2-1: a client with no structured probe cannot prove the backend alive.
    result = _invoke_fake_batch(
        log_review_mod, tmp_path, _outcomes(ok=8, llm_error=2), SimpleNamespaceClient()
    )
    assert result.exit_code == 2, result.output
    assert _summary(tmp_path)["postflight_reason"] == "inconclusive:unstructured"


class SimpleNamespaceClient:
    """A client with no ``check_available`` at all."""


@pytest.mark.parametrize(
    "postflight",
    ["inconclusive:raised", "inconclusive:unstructured", "timeout", "anything-else", ""],
)
def test_coverage_status_fails_on_any_postflight_reason(log_review_mod, postflight) -> None:
    status = log_review_mod._coverage_status(
        units_total=10,
        units_reviewed=9,
        aborted_reasons=["llm_error"],
        coverage_floor=0.5,
        postflight_reason=postflight,
    )
    assert status == "failed"


def _stderr_incomplete_lines(result: Any) -> list[str]:
    # Only the CLI's own line: log records can also reach the captured stderr.
    return [ln for ln in result.stderr.splitlines() if ln.startswith("INCOMPLETE:")]


def test_failed_run_stderr_names_the_postflight_outcome(log_review_mod, tmp_path) -> None:
    # R2-4: the failed-run stderr omitted the post-flight outcome.
    from types import SimpleNamespace

    down = SimpleNamespace(reason="backend_down", message="refused")
    client = _ProbeOnlyClient([down, down])
    result = _invoke_fake_batch(log_review_mod, tmp_path, _outcomes(ok=8, llm_error=2), client)
    assert result.exit_code == 2
    (line,) = _stderr_incomplete_lines(result)
    assert "postflight=backend_down" in line


def test_failed_run_stderr_is_quiet_on_an_ok_postflight(log_review_mod, tmp_path) -> None:
    # Must-survive for R2-4: a below-floor failure with an ok probe says nothing
    # about the post-flight.
    client = _ProbeOnlyClient([None])
    result = _invoke_fake_batch(log_review_mod, tmp_path, _outcomes(ok=2, llm_error=8), client)
    assert result.exit_code == 2
    assert _summary(tmp_path)["postflight_outcome"] == "ok"
    (line,) = _stderr_incomplete_lines(result)
    assert "postflight" not in line


def test_brief_quiet_postflight_outcomes_match_the_script(log_review_mod) -> None:
    # R2-5: the quiet set lives in both files; they must agree.
    path = _SCRIPTS_DIR / "operator_brief.py"
    spec = importlib.util.spec_from_file_location("operator_brief", path)
    assert spec and spec.loader
    brief = importlib.util.module_from_spec(spec)
    sys.modules["operator_brief"] = brief
    try:
        spec.loader.exec_module(brief)
        assert brief._QUIET_POSTFLIGHT_OUTCOMES == log_review_mod.POSTFLIGHT_QUIET_OUTCOMES
    finally:
        sys.modules.pop("operator_brief", None)
    assert frozenset({"ok", "not_run"}) == log_review_mod.POSTFLIGHT_QUIET_OUTCOMES


def _report_rows(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    (summary,) = [r for r in rows if r.get("type") == "run_summary"]
    return [r for r in rows if r.get("type") != "run_summary"], summary


def _four_unit_journal() -> str:
    return "".join(f"2026-10-18T05:00:0{i}+00:00 gmk sibyl-u{i}[1{i}]: line\n" for i in range(4))


@pytest.mark.parametrize("path_kind", ["budget", "error", "parse"])
def test_every_not_reviewed_unit_is_an_aborted_row(
    log_review_mod, tmp_path, sleeps, path_kind
) -> None:
    # R2-2: units_reviewed < units_total exactly when an aborted row exists, so
    # the aborted_rows trigger is the coverage trigger. Every unit the batch did
    # not review (budget, LLM error, parse failure) must be written as a row.
    kwargs: dict[str, Any] = {}
    if path_kind == "budget":
        client: Any = _TailDeathClient(ok_first=99, verdicts=[None, None])
        kwargs["time_budget_s"] = 0.0
    elif path_kind == "error":
        client = _TailDeathClient(ok_first=2, verdicts=[None, None])
    else:
        client = _FakeClient({"sibyl-u1": "prose, not JSON", "sibyl-u3": "also prose"})
    with patch.object(log_review_mod, "_post_webhook", lambda u, p: True):
        out = log_review_mod.run_log_review(
            output_dir=tmp_path,
            journalctl_impl=lambda *a, **kw: _four_unit_journal(),
            client=client,
            **kwargs,
        )
    service_rows, summary = _report_rows(out)
    aborted = [r for r in service_rows if r.get("aborted")]
    assert summary["units_total"] == len(service_rows) == 4
    assert aborted, "each path must leave at least one unit not reviewed"
    assert summary["units_reviewed"] == summary["units_total"] - len(aborted)
    assert summary["units_aborted"] == len(aborted)
    for row in service_rows:
        # A row is either a review (an int score) or an aborted row (None).
        assert (row["anomaly_score"] is None) == bool(row.get("aborted")), row
