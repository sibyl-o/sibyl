"""Tests for :mod:`sibyl.dispatch.claude_resilient`.

The retry/backoff/reset-parse logic is the load-bearing part of the
autonomous dev loop's rate-limit survival, so it's tested in isolation
with injected ``runner`` / ``sleep_fn`` / ``now_fn`` / ``jitter_fn`` —
no real subprocesses, no real sleeping.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.dispatch import claude_resilient as cr

_NOW = datetime(2026, 6, 2, 13, 0, 0, tzinfo=UTC)  # 13:00 UTC


# ── classify_outcome ──────────────────────────────────────────────────


def test_classify_ok_on_json_success() -> None:
    env = '{"type":"result","subtype":"success","is_error":false,"result":"done"}'
    assert cr.classify_outcome(0, env, "") == ("ok", "")


def test_classify_no_output_on_empty_success() -> None:
    env = '{"type":"result","subtype":"success","is_error":false,"result":""}'
    kind, _ = cr.classify_outcome(0, env, "")
    assert kind == "no_output"


def test_classify_rate_limit_nonzero_stderr() -> None:
    kind, detail = cr.classify_outcome(1, "", "Claude usage limit reached. resets at 3pm")
    assert kind == "rate_limit"
    assert "usage limit" in detail.lower()


def test_classify_rate_limit_error_envelope() -> None:
    """A genuine usage limit comes back as an ERROR envelope (is_error/429)."""
    env = '{"type":"result","subtype":"error","is_error":true,"api_error_status":429,"result":"Approaching your usage limit; limit will reset at 11pm"}'
    kind, _ = cr.classify_outcome(0, env, "")
    assert kind == "rate_limit"


def test_classify_success_prose_with_error_keyword_is_ok() -> None:
    """REGRESSION: a SUCCESSFUL turn whose result prose mentions an error
    keyword (e.g. documenting 'timeout'/'connection' handling) must stay
    'ok' — we must not scan success prose for rate/overload keywords."""
    env = (
        '{"type":"result","subtype":"success","is_error":false,"api_error_status":null,'
        '"result":"AD-5 complete. Documented the autopilot loop, including its '
        'connection timeout and retry-on-overloaded behavior."}'
    )
    assert cr.classify_outcome(0, env, "")[0] == "ok"


def test_classify_overloaded() -> None:
    kind, _ = cr.classify_outcome(1, "", "API error: Overloaded (529)")
    assert kind == "overloaded"


def test_classify_rate_beats_overloaded() -> None:
    kind, _ = cr.classify_outcome(1, "", "overloaded, but also: usage limit reached")
    assert kind == "rate_limit"


def test_classify_hard_error_generic_nonzero() -> None:
    kind, detail = cr.classify_outcome(2, "", "TypeError: cannot edit file")
    assert kind == "hard_error"
    assert "TypeError" in detail


def test_classify_credit_balance_is_hard_error_not_ok() -> None:
    """The observed API-key-leak envelope: clean exit, is_error true,
    400 'Credit balance is too low' — must NOT look like success."""
    env = (
        '{"type":"result","subtype":"error","is_error":true,'
        '"api_error_status":400,"result":"Credit balance is too low"}'
    )
    kind, detail = cr.classify_outcome(0, env, "")
    assert kind == "hard_error"
    assert "credit balance" in detail.lower()


def test_classify_api_status_429_is_rate_limit() -> None:
    env = '{"type":"result","is_error":true,"api_error_status":429,"result":"slow down"}'
    assert cr.classify_outcome(0, env, "")[0] == "rate_limit"


def test_classify_api_status_5xx_is_overloaded() -> None:
    env = '{"type":"result","is_error":true,"api_error_status":503,"result":"upstream"}'
    assert cr.classify_outcome(0, env, "")[0] == "overloaded"


def test_classify_is_error_unclassified_is_hard_error() -> None:
    env = '{"type":"result","is_error":true,"api_error_status":null,"result":"weird"}'
    assert cr.classify_outcome(0, env, "")[0] == "hard_error"


def test_extract_result_text_raw_when_not_json() -> None:
    text, subtype = cr._extract_result_text("plain text, not json")
    assert text == "plain text, not json"
    assert subtype == ""


# ── parse_reset_seconds ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected_hours"),
    [
        ("limit will reset at 3pm", 2.0),  # 13:00 -> 15:00
        ("resets at 15:00", 2.0),
        ("reset at 3:30 pm", 2.5),
        ("resets at 1pm", 24.0),  # already 13:00 -> next day
    ],
)
def test_parse_reset_at(text: str, expected_hours: float) -> None:
    secs = cr.parse_reset_seconds(text, _NOW)
    assert secs == pytest.approx(expected_hours * 3600)


def test_parse_reset_in_relative() -> None:
    assert cr.parse_reset_seconds("resets in 2 hours 30 minutes", _NOW) == pytest.approx(9000)
    assert cr.parse_reset_seconds("will reset in 45 minutes", _NOW) == pytest.approx(2700)


def test_parse_reset_none_when_absent() -> None:
    assert cr.parse_reset_seconds("usage limit reached", _NOW) is None


# ── compute_sleep ─────────────────────────────────────────────────────


def test_compute_sleep_rate_uses_reset() -> None:
    assert cr.compute_sleep("rate_limit", 0, reset_seconds=1000.0, jitter=5.0) == 1005.0


def test_compute_sleep_rate_backoff_ladder_caps() -> None:
    vals = [cr.compute_sleep("rate_limit", i, reset_seconds=None, jitter=0.0) for i in range(6)]
    assert vals == [300, 600, 1200, 3600, 3600, 3600]


def test_compute_sleep_overloaded_ladder() -> None:
    vals = [cr.compute_sleep("overloaded", i, reset_seconds=None, jitter=0.0) for i in range(4)]
    assert vals == [30, 120, 300, 300]


# ── build_cmd ─────────────────────────────────────────────────────────


def test_build_cmd_fresh() -> None:
    cmd = cr.build_cmd("do the thing", resume=False, claude_bin="claude")
    assert cmd[0] == "claude"
    assert "--continue" not in cmd
    assert "-p" in cmd and "do the thing" in cmd
    assert "--output-format" in cmd and "json" in cmd
    assert "--dangerously-skip-permissions" in cmd


def test_build_cmd_resume() -> None:
    cmd = cr.build_cmd("fix it", resume=True, claude_bin="claude")
    assert "--continue" in cmd


def test_build_cmd_effort_appended_as_pair() -> None:
    cmd = cr.build_cmd("do it", resume=False, claude_bin="claude", effort="max")
    assert cmd[cmd.index("--effort") + 1] == "max"


def test_build_cmd_no_effort_omits_flag() -> None:
    cmd = cr.build_cmd("do it", resume=False, claude_bin="claude", effort=None)
    assert "--effort" not in cmd


# ── resolve_effort ────────────────────────────────────────────────────


def test_resolve_effort_defaults_to_max(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_AUTODEV_EFFORT", raising=False)
    assert cr.resolve_effort() == "max"


def test_resolve_effort_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIBYL_AUTODEV_EFFORT", "high")
    assert cr.resolve_effort() == "high"


@pytest.mark.parametrize("disabled", ["auto", "default", "none", "", "  "])
def test_resolve_effort_disabled_values_return_none(
    monkeypatch: pytest.MonkeyPatch, disabled: str
) -> None:
    monkeypatch.setenv("SIBYL_AUTODEV_EFFORT", disabled)
    assert cr.resolve_effort() is None


# ── run_claude_resilient orchestration ────────────────────────────────


def _scripted_runner(outcomes):
    """Return a runner that yields successive (rc, stdout, stderr) tuples."""
    seq = iter(outcomes)

    def _run(cmd, cwd, timeout_s):
        return next(seq)

    return _run


def _ok_env(text="done"):
    return f'{{"type":"result","subtype":"success","is_error":false,"result":"{text}"}}'


def test_run_immediate_ok_no_sleep() -> None:
    slept: list[float] = []
    res = cr.run_claude_resilient(
        "brief",
        runner=_scripted_runner([(0, _ok_env(), "")]),
        sleep_fn=slept.append,
        now_fn=lambda: _NOW,
        jitter_fn=lambda: 0.0,
    )
    assert res.status == "ok"
    assert res.text == "done"
    assert res.attempts == 1
    assert slept == []


def test_run_hard_error_returns_immediately() -> None:
    res = cr.run_claude_resilient(
        "brief",
        runner=_scripted_runner([(2, "", "boom: traceback")]),
        sleep_fn=lambda s: None,
        now_fn=lambda: _NOW,
        jitter_fn=lambda: 0.0,
    )
    assert res.status == "hard_error"
    assert res.attempts == 1


def test_run_rate_limit_then_ok_sleeps_once() -> None:
    slept: list[float] = []
    res = cr.run_claude_resilient(
        "brief",
        runner=_scripted_runner(
            [
                (1, "", "usage limit reached, resets in 1 hours"),
                (0, _ok_env("fixed"), ""),
            ]
        ),
        sleep_fn=slept.append,
        now_fn=lambda: _NOW,
        jitter_fn=lambda: 0.0,
    )
    assert res.status == "ok"
    assert res.text == "fixed"
    assert res.attempts == 2
    assert slept == [3600.0]  # honored the "resets in 1 hours" hint


def test_run_gives_up_past_wall_clock_budget() -> None:
    slept: list[float] = []
    # Every attempt rate-limits with no reset hint → backoff ladder.
    # Budget 700s: first sleep 300 (ok, waited=300), next needs 600 →
    # 300+600 > 700 → give up before sleeping the second time.
    res = cr.run_claude_resilient(
        "brief",
        max_wait_s=700,
        runner=_scripted_runner([(1, "", "rate limit") for _ in range(10)]),
        sleep_fn=slept.append,
        now_fn=lambda: _NOW,
        jitter_fn=lambda: 0.0,
    )
    assert res.status == "rate_limited_gaveup"
    assert slept == [300.0]
    assert res.waited_s == 300.0


def test_run_no_output_status() -> None:
    res = cr.run_claude_resilient(
        "brief",
        runner=_scripted_runner([(0, _ok_env(""), "")]),
        sleep_fn=lambda s: None,
        now_fn=lambda: _NOW,
        jitter_fn=lambda: 0.0,
    )
    assert res.status == "no_output"
