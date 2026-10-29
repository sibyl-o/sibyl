"""The root conftest's ``gmk_data_guard``: no test may touch gmk's live data tree.

On 2026-10-29 the capture's real ``crypto_determinations.429-TRIPPED`` existed on gmk, where CI
runs, and every PR went red: 77 crypto-backfill tests stat'ed it through the backfill's one-way
yield, and 2 recorder tests stopped on it through the registry's ``peer_trip_files``. The fix
points the defaults at tmp_path; this guard makes the next leak fail on any machine, not only
on gmk while a live file happens to exist.
"""

from __future__ import annotations

import builtins
import io
import os
from pathlib import Path

import pytest

GMK_DATA = "/home/sibyl/sibyl/data"  # the conftest's GMK_DATA (tests/ is not a package)
TRIP = f"{GMK_DATA}/crypto_forward/crypto_determinations.429-TRIPPED"


@pytest.mark.parametrize("touch", [
    lambda: Path(TRIP).exists(),  # os.stat
    lambda: Path(TRIP).is_file(),
    lambda: os.path.exists(TRIP),
    lambda: os.lstat(TRIP),
    lambda: Path(TRIP).read_text(),  # io.open
    lambda: builtins.open(TRIP),
    lambda: io.open(TRIP.encode()),  # noqa: UP020 — the io entry point (Path.open), bytes path
    lambda: Path(TRIP).touch(),  # os.open
    lambda: os.listdir(GMK_DATA),
    lambda: list(os.scandir(GMK_DATA)),
    lambda: Path(GMK_DATA, "x").mkdir(),
    lambda: os.unlink(TRIP),
    lambda: os.replace("/tmp/never", TRIP),  # the destination counts too
    lambda: os.access(TRIP, os.R_OK),
    lambda: os.stat("/home/sibyl/sibyl/x/../data/crypto_forward/f"),  # normalised first
    lambda: os.stat("/home/sibyl//sibyl/data/f"),
    lambda: os.stat(path=TRIP),  # a keyword argument
])  # fmt: skip
def test_every_touch_of_the_live_tree_raises_and_is_recorded(
    gmk_data_guard: list[str], touch
) -> None:
    with pytest.raises(AssertionError, match="use tmp_path"):
        touch()
    assert gmk_data_guard  # recorded, so teardown fails the test even if the raise is swallowed
    gmk_data_guard.clear()


def test_a_swallowed_touch_is_still_recorded(gmk_data_guard: list[str]) -> None:
    """Code under test that catches the raise (``except Exception``) cannot hide the touch:
    teardown fails on any recorded one."""
    try:
        Path(TRIP).exists()
    except Exception:  # noqa: BLE001 — what careless code under test would do
        pass
    assert gmk_data_guard == [f"os.stat({TRIP})"]
    gmk_data_guard.clear()


@pytest.mark.parametrize("path", [
    "/home/sibyl/sibyl/datax/f",  # a boundary, not a string prefix
    "/home/sibyl/sibyl/configs/x",
    "data/crypto_forward/f",  # relative: the test's cwd, never gmk's tree
])  # fmt: skip
def test_paths_outside_the_live_tree_pass_through(gmk_data_guard: list[str], path: str) -> None:
    assert Path(path).exists() is False
    assert gmk_data_guard == []


def test_the_recorder_subprocess_is_hermetic_too() -> None:
    """A subprocess is outside the guard's reach: the recorder's stalled-writer child builds
    its Recorder with its own peer trip file, never the registry's real one (on gmk it
    stopped on the live file, exit 5)."""
    src = (Path(__file__).parent / "scripts" / "test_weather_v4_book_recorder.py").read_text()
    start = src.index("_STALLED_WRITER = ")
    child = src[start : src.index('"""', start + len('_STALLED_WRITER = r"""'))]
    assert child.count("m.Recorder(") == 1
    assert 'peer_trip_files=(root / "no-capture-trip-file",)' in child
