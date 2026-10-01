"""A dated retrain freeze: ``[domains.<d>] retrain_frozen_until`` (monday audit S5).

``sibyl autopilot retrain --all`` fires Saturdays at 22:01 ET (system
``sibyl-autopilot-retrain``). ``[domains.weather]`` had no freeze, so weather_v2 stayed
frozen through look-1 only because the weather trainer registers no row ("Trainer
succeeded but no new model entry found", 2026-09-26). A trainer fix would have ended the
freeze silently. The freeze is now a config fact with its reason and a date. The date
only renames it (``frozen`` before, ``freeze_expired`` on or after, with a WARNING); it
never resumes training, since look-1 can slip past any date. It skips the RETRAIN only:
the canary carries the S3a-2a single-look lanes and runs untouched.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sibyl.autopilot.retrain_loop import AutopilotConfig, run_once
from sibyl.models.registry import ModelRegistry

REPO = Path(__file__).resolve().parents[3]
REAL_CONFIG = REPO / "configs" / "autopilot.toml"
#: The next scheduled fire: Sat 2026-10-03 22:01 EDT.
NEXT_FIRE = datetime(2026, 10, 4, 2, 1, tzinfo=UTC)
#: Look-1 is about Oct 31 if the flip is the earliest one the code allows (Oct 19).
LOOK1_EARLIEST = date(2026, 10, 31)


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


def _recording_runner(calls: list[list[str]]):
    def run(cmd, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(cmd))
        # rc 1 ends the run as train_failed: enough to prove the trainer was called.
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="boom")

    return run


def _cfg(tmp_path: Path, body: str) -> AutopilotConfig:
    p = tmp_path / "ap.toml"
    p.write_text(body)
    return AutopilotConfig.load(p)


def test_the_real_config_freezes_the_weather_retrain_through_look1() -> None:
    w = AutopilotConfig.load(REAL_CONFIG).for_domain("weather")
    assert w.retrain_frozen_until is not None and w.retrain_frozen_until > LOOK1_EARLIEST
    assert "look-1" in w.retrain_frozen_reason


def test_control_no_other_domain_is_frozen_by_the_real_config() -> None:
    cfg = AutopilotConfig.load(REAL_CONFIG)
    others = ("nfl", "crypto", "economics", "mlb", "nhl", "equities")
    assert {d: cfg.for_domain(d).retrain_frozen_until for d in others} == dict.fromkeys(others)


def test_the_next_weather_fire_never_calls_the_trainer(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    calls: list[list[str]] = []
    audit = tmp_path / "audit.jsonl"
    out = run_once(
        "weather",
        AutopilotConfig.load(REAL_CONFIG),
        registry,
        train_runner=_recording_runner(calls),
        audit_path=audit,
        now=NEXT_FIRE,
    )
    assert calls == []
    assert out.decision == "frozen" and "look-1" in out.reason
    row = json.loads(audit.read_text().splitlines()[-1])
    assert row["event"] == "autopilot_retrain" and row["decision"] == "frozen"
    assert registry.list_all(domain="weather") == []


_FROZEN = '[domains.weather]\nretrain_frozen_until = 2026-11-30\nretrain_frozen_reason = "r"\n'
_UNFROZEN = "[domains.weather]\ntrain_timeout_seconds = 1800\n"


def _run(tmp_path: Path, registry: ModelRegistry, body: str, now: datetime):
    calls: list[list[str]] = []
    audit = tmp_path / "audit.jsonl"
    out = run_once(
        "weather",
        _cfg(tmp_path, body),
        registry,
        train_runner=_recording_runner(calls),
        audit_path=audit,
        now=now,
    )
    return out, calls, audit


@pytest.mark.parametrize(
    ("now", "decision"),
    [
        (datetime(2026, 11, 29, 23, 59, 59, 999999, tzinfo=UTC), "frozen"),
        (datetime(2026, 11, 30, 0, 0, tzinfo=UTC), "freeze_expired"),
        (datetime(2027, 6, 1, 2, 1, tzinfo=UTC), "freeze_expired"),
    ],
    ids=["last-instant-before-the-date", "on-the-date", "months-later"],
)
def test_the_date_changes_the_name_and_never_resumes_training(
    registry: ModelRegistry,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    now: datetime,
    decision: str,
) -> None:
    """tau, 2026-10-01: a date that resumed training by itself is a time bomb (look-1 can
    slip past it). Before the date: ``frozen``. On or after it: ``freeze_expired``, a
    WARNING, and still no training."""
    out, calls, audit = _run(tmp_path, registry, _FROZEN, now)
    assert calls == []
    assert out.decision == decision
    assert json.loads(audit.read_text().splitlines()[-1])["decision"] == decision
    warned = [r for r in caplog.records if r.levelname == "WARNING" and "EXPIRED" in r.message]
    assert bool(warned) is (decision == "freeze_expired")


def test_control_deleting_the_keys_is_what_resumes_training(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    out, calls, _ = _run(tmp_path, registry, _UNFROZEN, datetime(2027, 6, 1, tzinfo=UTC))
    assert calls and out.decision == "train_failed"


def test_the_date_is_read_as_the_utc_date_of_an_aware_clock(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """19:00 EST on Nov 29 is Nov 30 in UTC: on the date, so expired."""
    local = datetime(2026, 11, 29, 19, 0, tzinfo=ZoneInfo("America/New_York"))
    assert local.date() == date(2026, 11, 29) and local.astimezone(UTC).day == 30
    out, calls, _ = _run(tmp_path, registry, _FROZEN, local)
    assert calls == [] and out.decision == "freeze_expired"


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[domains.weather]\nretrain_frozen_until = 2026-11-30\n", "reason"),
        (
            '[domains.weather]\nretrain_frozen_until = 2026-11-30\nretrain_frozen_reason = " "\n',
            "reason",
        ),
        ('[domains.weather]\nretrain_frozen_until = "soon"\nretrain_frozen_reason = "r"\n', "date"),
        (
            "[domains.weather]\nretrain_frozen_until = 2026-11-30T00:00:00Z\n"
            'retrain_frozen_reason = "r"\n',
            "date",
        ),
        ('[domains.weather]\nretrain_frozen_reason = "r"\n', "retrain_frozen_reason without"),
        # R1 W5: PRESENCE decides, so a present but blank reason alone is not "no freeze".
        ('[domains.weather]\nretrain_frozen_reason = ""\n', "retrain_frozen_reason without"),
        ('[domains.weather]\nretrain_frozen_reason = "  "\n', "retrain_frozen_reason without"),
        (
            "[domains.weather]\nretrain_frozen_until = 2026-11-30\nretrain_frozen_reason = 7\n",
            "reason",
        ),
    ],
    ids=[
        "no-reason",
        "blank-reason",
        "a-string",
        "a-datetime",
        "a-reason-alone",
        "an-empty-reason-alone",
        "a-blank-reason-alone",
        "a-non-string-reason",
    ],
)
def test_a_freeze_without_a_reason_or_a_date_is_refused_at_load(
    tmp_path: Path, body: str, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        _cfg(tmp_path, body)
