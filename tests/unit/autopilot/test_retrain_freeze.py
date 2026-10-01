"""A dated retrain freeze: ``[domains.<d>] retrain_frozen_until`` (monday audit S5).

``sibyl autopilot retrain --all`` fires Saturdays at 22:01 ET (system
``sibyl-autopilot-retrain``). ``[domains.weather]`` had no freeze, so weather_v2 stayed
frozen through look-1 only because the weather trainer registers no row ("Trainer
succeeded but no new model entry found", 2026-09-26). A trainer fix would have ended the
freeze silently. The freeze is now a dated config fact with its reason. It skips the
RETRAIN only: the canary carries the S3a-2a single-look lanes and runs untouched.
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


@pytest.mark.parametrize(
    ("now", "trains"),
    [
        (datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=UTC), False),
        (datetime(2026, 12, 1, 0, 0, tzinfo=UTC), True),
    ],
    ids=["last-instant-of-the-day-frozen", "the-next-day-trains"],
)
def test_the_freeze_runs_through_its_date_from_both_sides(
    registry: ModelRegistry, tmp_path: Path, now: datetime, trains: bool
) -> None:
    calls: list[list[str]] = []
    out = run_once(
        "weather",
        _cfg(tmp_path, _FROZEN),
        registry,
        train_runner=_recording_runner(calls),
        audit_path=tmp_path / "audit.jsonl",
        now=now,
    )
    assert bool(calls) is trains
    assert (out.decision == "frozen") is not trains


def test_the_freeze_reads_the_utc_date_of_an_aware_clock(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """19:00 EST on Nov 30 is Dec 1 in UTC: past a freeze through Nov 30."""
    calls: list[list[str]] = []
    local = datetime(2026, 11, 30, 19, 0, tzinfo=ZoneInfo("America/New_York"))
    assert local.date() == date(2026, 11, 30) and local.astimezone(UTC).day == 1
    run_once(
        "weather",
        _cfg(tmp_path, _FROZEN),
        registry,
        train_runner=_recording_runner(calls),
        audit_path=tmp_path / "audit.jsonl",
        now=local,
    )
    assert calls, "the freeze date is a UTC date"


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
        ('[domains.weather]\nretrain_frozen_reason = "r"\n', "without retrain_frozen_until"),
    ],
    ids=["no-reason", "blank-reason", "a-string", "a-datetime", "a-reason-alone"],
)
def test_a_freeze_without_a_reason_or_a_date_is_refused_at_load(
    tmp_path: Path, body: str, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        _cfg(tmp_path, body)
