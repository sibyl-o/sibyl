"""Unit tests for scripts/incident_digest.py.

Pure driver coverage via the injectable ``_run(post, load, build, env, sleep)``
core (mirrors ``scripts/incident_sweep.py``'s style but no lock/DB — this
script is a thin flag-gate + retry wrapper around Task 6's ``load_snapshot``/
``build_digest`` and ``SlackClient.post``). ``main()`` itself is not exercised
here — it only wires real ``SlackClient``/PG collaborators into ``_run``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "incident_digest.py"

spec = importlib.util.spec_from_file_location("incident_digest_script", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["incident_digest_script"] = mod
spec.loader.exec_module(mod)

_run = mod._run


class _SlackError(RuntimeError):
    """Local stand-in — ``_run`` catches ``Exception`` broadly, so it need not
    be the real ``sibyl.monitoring.incident_slack.SlackError``."""


def _noop_load(as_of):
    raise AssertionError("load must not be called when the flag is off")


def _noop_build(snap):
    raise AssertionError("build must not be called when the flag is off")


class TestFlagOff:
    def test_flag_off_exits_zero_without_posting(self) -> None:
        calls: list[int] = []
        rc = _run(
            post=lambda t, b: calls.append(1),
            load=_noop_load,
            build=_noop_build,
            env={},
        )
        assert rc == 0
        assert calls == []

    def test_flag_off_falsy_value_still_off(self) -> None:
        calls: list[int] = []
        rc = _run(
            post=lambda t, b: calls.append(1),
            load=_noop_load,
            build=_noop_build,
            env={"SIBYL_INCIDENTS_SLACK": "0"},
        )
        assert rc == 0
        assert calls == []

    def test_flag_on_true_string_proceeds(self) -> None:
        # sanity: "true"/"yes" are accepted spellings, not just "1"
        calls: list[int] = []
        rc = _run(
            post=lambda t, b: calls.append((t, b)),
            load=lambda as_of: "snap",
            build=lambda snap: None,
            env={"SIBYL_INCIDENTS_SLACK": "true"},
        )
        assert rc == 0
        assert calls == []  # empty day — build returned None, post never called

    def test_flag_on_case_insensitive_on_alias_proceeds(self) -> None:
        # mirrors scripts/incident_sweep.py's _truthy: case-insensitive, and
        # "on" is an accepted alias alongside "1"/"true"/"yes"
        loaded: list[object] = []
        rc = _run(
            post=lambda t, b: None,
            load=lambda as_of: loaded.append(as_of) or "snap",
            build=lambda snap: None,
            env={"SIBYL_INCIDENTS_SLACK": "ON"},
        )
        assert rc == 0
        assert loaded  # proceeded past the flag gate (empty day suppressed the rest)


class TestEmptyDay:
    def test_empty_day_exits_zero_without_posting(self) -> None:
        calls: list[int] = []
        rc = _run(
            post=lambda t, b: calls.append(1),
            load=lambda as_of: "snap",
            build=lambda snap: None,
            env={"SIBYL_INCIDENTS_SLACK": "1"},
        )
        assert rc == 0
        assert calls == []


class TestPostRetries:
    def test_post_retries_then_succeeds(self) -> None:
        attempts = {"n": 0}
        sleeps: list[float] = []

        def flaky(t, b):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise _SlackError("boom")

        rc = _run(
            post=flaky,
            load=lambda as_of: "snap",
            build=lambda snap: ("text", [{"type": "section"}]),
            env={"SIBYL_INCIDENTS_SLACK": "1"},
            sleep=sleeps.append,
        )
        assert rc == 0
        assert attempts["n"] == 3
        assert len(sleeps) == 2  # backoff only between attempts, not after the last

    def test_post_succeeds_first_try_no_sleep(self) -> None:
        sleeps: list[float] = []
        rc = _run(
            post=lambda t, b: None,
            load=lambda as_of: "snap",
            build=lambda snap: ("text", []),
            env={"SIBYL_INCIDENTS_SLACK": "1"},
            sleep=sleeps.append,
        )
        assert rc == 0
        assert sleeps == []

    def test_post_exhausted_exits_nonzero(self) -> None:
        sleeps: list[float] = []

        def always_fails(t, b):
            raise _SlackError("down")

        rc = _run(
            post=always_fails,
            load=lambda as_of: "snap",
            build=lambda snap: ("text", []),
            env={"SIBYL_INCIDENTS_SLACK": "1"},
            sleep=sleeps.append,
        )
        assert rc == 1
        assert len(sleeps) == 2  # 3 attempts, backoff before attempt 2 and 3

    def test_post_receives_built_text_and_blocks(self) -> None:
        captured = {}

        def capture(t, b):
            captured["text"] = t
            captured["blocks"] = b

        rc = _run(
            post=capture,
            load=lambda as_of: "snap",
            build=lambda snap: ("hello digest", [{"type": "section"}]),
            env={"SIBYL_INCIDENTS_SLACK": "1"},
        )
        assert rc == 0
        assert captured == {"text": "hello digest", "blocks": [{"type": "section"}]}
