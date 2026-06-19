"""Tests for the new-WARN delta + the ``sibyl audit notify-warns`` command."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from sibyl.auditing import warn_delta
from sibyl.cli.audit_cli import notify_warns


def _f(surface, check_id, *, severity="warn", ok=False, summary="", detail=None):
    return {
        "surface": surface,
        "check_id": check_id,
        "severity": severity,
        "ok": ok,
        "summary": summary,
        "expected": "",
        "actual": "",
        "detail": detail or {},
        "remediation": "",
    }


def _report(findings, *, git_sha="abc123", audit_run_id="run-1"):
    return {
        "audit_run_id": audit_run_id,
        "git_sha": git_sha,
        "totals": {},
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Pure: warn_signatures
# ---------------------------------------------------------------------------


class TestWarnSignatures:
    def test_excludes_ok_and_block_deploy(self):
        rep = _report(
            [
                _f("flywheel/rec_queue", "not_frozen"),
                _f("flywheel/promotion", "advances"),
                _f("config/units", "no_drift", ok=True, severity="info"),
                _f("deploy/migrations", "applied", severity="block_deploy"),
            ]
        )
        assert warn_delta.warn_signatures(rep) == {
            "flywheel/rec_queue::not_frozen",
            "flywheel/promotion::advances",
        }

    def test_excludes_auditor_self_bug_rows(self):
        rep = _report(
            [
                _f("flywheel/x", "real_warn"),
                _f("flywheel/y", "crashed_check", detail={"check_error": True}),
            ]
        )
        assert warn_delta.warn_signatures(rep) == {"flywheel/x::real_warn"}

    def test_signature_stable_across_volatile_fields(self):
        # Same surface+check_id, different summary/actual/detail/audit_run_id → same sig.
        r1 = _report([_f("a/b", "c", summary="frozen 46d", detail={"age": 46})], audit_run_id="u1")
        r2 = _report([_f("a/b", "c", summary="frozen 53d", detail={"age": 53})], audit_run_id="u2")
        assert warn_delta.warn_signatures(r1) == warn_delta.warn_signatures(r2) == {"a/b::c"}


class TestComputeNew:
    def test_set_difference(self):
        assert warn_delta.compute_new({"B", "C", "D"}, {"A", "B"}) == {"C", "D"}

    def test_resolved_warn_is_not_new(self):
        # A resolved (in prior, gone from current) yields nothing new.
        assert warn_delta.compute_new({"B"}, {"A", "B"}) == set()


# ---------------------------------------------------------------------------
# Pure: sidecar IO
# ---------------------------------------------------------------------------


class TestSeenSidecar:
    def test_absent_is_none_bootstrap(self, tmp_path):
        assert warn_delta.load_seen(tmp_path / "nope.json") is None

    def test_corrupt_is_none(self, tmp_path):
        p = tmp_path / "seen.json"
        p.write_text("{not valid json")
        assert warn_delta.load_seen(p) is None

    def test_wrong_shape_is_none(self, tmp_path):
        p = tmp_path / "seen.json"
        p.write_text(json.dumps({"nope": 1}))
        assert warn_delta.load_seen(p) is None

    def test_valid_empty_is_empty_set_not_bootstrap(self, tmp_path):
        p = tmp_path / "seen.json"
        p.write_text(json.dumps({"sigs": []}))
        assert warn_delta.load_seen(p) == set()  # NOT None — a real "0 warns last run"

    def test_save_then_load_roundtrip(self, tmp_path):
        p = tmp_path / "seen.json"
        warn_delta.save_seen(p, {"a/b::c", "d/e::f"})
        assert warn_delta.load_seen(p) == {"a/b::c", "d/e::f"}
        assert p.is_file()  # atomic replace left the real file, not the .tmp

    def test_seen_path_precedence(self, tmp_path, monkeypatch):
        root = tmp_path / "proj"
        override = tmp_path / "override.json"
        assert warn_delta.seen_path(root, override) == override
        monkeypatch.setenv("SIBYL_AUDIT_WARN_SEEN", str(tmp_path / "env.json"))
        assert warn_delta.seen_path(root, None) == tmp_path / "env.json"
        monkeypatch.delenv("SIBYL_AUDIT_WARN_SEEN", raising=False)
        assert warn_delta.seen_path(root, None) == root / "data" / "audit_warn_seen.json"


class TestFormatMessage:
    def test_findings_in_body_with_summaries(self):
        rep = _report([_f("a/b", "c", summary="rec queue frozen")])
        msg = warn_delta.format_warn_message(rep, {"a/b::c"}, cap=10)
        assert "1 new WARN" in msg
        assert "- a/b::c — rec queue frozen" in msg

    def test_caps_with_more_line(self):
        sigs = {f"s{i}::c{i}" for i in range(15)}
        rep = _report([_f(f"s{i}", f"c{i}") for i in range(15)])
        msg = warn_delta.format_warn_message(rep, sigs, cap=10)
        assert msg.count("\n- ") == 10  # only 10 listed
        assert "(+5 more)" in msg


# ---------------------------------------------------------------------------
# CLI: notify_warns (fail-open orchestration)
# ---------------------------------------------------------------------------


class _RecordingNotifier:
    """Stand-in for WebhookNotifier.from_env(); records sends + simulates delivery.

    ``urls`` empty → mirrors the dark/unconfigured no-op (the CLI checks config.urls
    before sending). ``result`` is what notify_sync returns (True=delivered).
    """

    def __init__(self, *, urls=("https://hooks.slack.test/x",), result=True):
        self.calls = []
        self.config = SimpleNamespace(urls=list(urls))
        self._result = result

    def notify_sync(self, event_type, message, details=None, *, severity=None):
        self.calls.append(
            {"event_type": event_type, "message": message, "details": details, "severity": severity}
        )
        return self._result


def _patch_notifier(monkeypatch, obj):
    import sibyl.monitoring.webhooks as wh

    monkeypatch.setattr(wh.WebhookNotifier, "from_env", classmethod(lambda cls: obj))


def _write_report(path: Path, findings):
    path.write_text(json.dumps(_report(findings)))


class TestNotifyWarnsCommand:
    def test_bootstrap_writes_baseline_without_alerting(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        _write_report(rep, [_f("a/b", "c"), _f("d/e", "f")])
        seen = tmp_path / "seen.json"

        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)

        assert rec.calls == []  # first run never pages all standing WARNs
        assert warn_delta.load_seen(seen) == {"a/b::c", "d/e::f"}

    def test_new_warn_alerts_and_advances_baseline(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"

        _write_report(rep, [_f("a/b", "c")])
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)  # bootstrap
        assert rec.calls == []

        _write_report(rep, [_f("a/b", "c"), _f("new/surface", "boom", summary="freshly broken")])
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)

        assert len(rec.calls) == 1
        call = rec.calls[0]
        assert call["event_type"] == "system"  # EVENT_SYSTEM, in ALL_EVENT_TYPES
        assert call["severity"] == "warning"  # ops channel, dedup, no @-mention
        assert "new/surface::boom" in call["message"]
        assert call["details"]["n_new"] == 1
        # Full details shape is part of the contract the dashboard/Slack render.
        assert set(call["details"]) == {"n_new", "n_warn_total", "report_path", "git_sha"}
        # Delivered (result=True) → both WARNs now in the baseline.
        assert warn_delta.load_seen(seen) == {"a/b::c", "new/surface::boom"}

    def test_no_new_warn_does_not_alert(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        _write_report(rep, [_f("a/b", "c")])
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)  # bootstrap
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)  # same → no new
        assert rec.calls == []

    def test_no_alert_flag_is_readonly_dry_run(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        _write_report(rep, [_f("a/b", "c")])
        warn_delta.save_seen(seen, set())  # valid empty baseline → "c" would be new
        notify_warns(report=rep, alert=False, seen_path=seen, cap=10)
        assert rec.calls == []  # --no-alert suppresses the post
        # A dry-run must NOT mutate the baseline (else preview permanently suppresses).
        assert warn_delta.load_seen(seen) == set()

    def test_undelivered_new_warn_is_retained_when_webhook_raises(self, tmp_path, monkeypatch):
        def boom(cls):
            raise RuntimeError("slack down")

        import sibyl.monitoring.webhooks as wh

        monkeypatch.setattr(wh.WebhookNotifier, "from_env", classmethod(boom))
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        warn_delta.save_seen(seen, set())  # valid empty → "c" is new → triggers alert path
        _write_report(rep, [_f("a/b", "c")])

        # Must not raise, and must NOT mark the undelivered WARN seen (it re-alerts next run).
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)
        assert warn_delta.load_seen(seen) == set()

    def test_dark_no_channel_retains_new_without_sending(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier(urls=())  # no webhook URL configured
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        warn_delta.save_seen(seen, set())
        _write_report(rep, [_f("a/b", "c")])

        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)
        assert rec.calls == []  # never even attempts notify_sync when no URL
        assert warn_delta.load_seen(seen) == set()  # retained, not silently marked seen

    def test_failed_delivery_retains_new(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier(result=False)  # configured but the POST fails
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        warn_delta.save_seen(seen, set())
        _write_report(rep, [_f("a/b", "c")])

        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)
        assert len(rec.calls) == 1  # it tried
        assert warn_delta.load_seen(seen) == set()  # but did not mark seen

    def test_reappearing_warn_realerts(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        rep = tmp_path / "r.json"
        seen = tmp_path / "seen.json"
        warn_delta.save_seen(seen, set())  # established empty baseline (not bootstrap)

        _write_report(rep, [_f("a/b", "c")])
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)  # A new → alert
        assert len(rec.calls) == 1
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)  # A standing → no alert
        assert len(rec.calls) == 1

        _write_report(rep, [])  # A resolved → dropped from baseline
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)
        assert len(rec.calls) == 1
        assert warn_delta.load_seen(seen) == set()

        _write_report(rep, [_f("a/b", "c")])  # A returns → must re-alert
        notify_warns(report=rep, alert=True, seen_path=seen, cap=10)
        assert len(rec.calls) == 2

    def test_missing_report_is_noop(self, tmp_path, monkeypatch):
        rec = _RecordingNotifier()
        _patch_notifier(monkeypatch, rec)
        seen = tmp_path / "seen.json"
        # Nonexistent report path → fail-open no-op, no baseline write, no raise.
        notify_warns(report=tmp_path / "absent.json", alert=True, seen_path=seen, cap=10)
        assert rec.calls == []
        assert not seen.exists()
