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
import shutil
from pathlib import Path

import pytest

GMK_DATA = "/home/sibyl/sibyl/data"  # the conftest's GMK_DATA (tests/ is not a package)
TRIP = f"{GMK_DATA}/crypto_forward/crypto_determinations.429-TRIPPED"


def _aliased_utime() -> None:
    from os import utime  # an aliased binding: only the AUDIT hook can see this call

    utime(TRIP, None)


#: Each entry point, named (CI reported the first gmk miss as an opaque ``<lambda>7``).
TOUCHES = {
    "Path.exists": lambda: Path(TRIP).exists(),  # os.stat (patched: no audit event)
    "Path.is_file": lambda: Path(TRIP).is_file(),
    "os.path.exists": lambda: os.path.exists(TRIP),
    "os.lstat": lambda: os.lstat(TRIP),
    "os.access": lambda: os.access(TRIP, os.R_OK),
    "os.readlink": lambda: os.readlink(TRIP),
    "Path.read_text": lambda: Path(TRIP).read_text(),  # the audit event "open"
    "builtins.open": lambda: builtins.open(TRIP),
    "io.open-bytes": lambda: io.open(TRIP.encode()),  # noqa: UP020 — the io entry point
    # an EXISTING file's touch is os.utime and never os.open: the gmk miss (#2751, 10-29)
    "Path.touch": lambda: Path(TRIP).touch(),
    "os.utime": lambda: os.utime(TRIP, None),
    "aliased-utime": _aliased_utime,
    "os.chmod": lambda: os.chmod(TRIP, 0o644),
    "os.truncate": lambda: os.truncate(TRIP, 0),
    "os.link": lambda: os.link("/tmp/never", TRIP),
    "os.symlink": lambda: os.symlink("/tmp/never", TRIP),
    "shutil.copy-dst": lambda: shutil.copy("/tmp/never", TRIP),
    "os.listdir": lambda: os.listdir(GMK_DATA),
    "os.scandir": lambda: list(os.scandir(GMK_DATA)),
    "Path.mkdir": lambda: Path(GMK_DATA, "x").mkdir(),
    "os.unlink": lambda: os.unlink(TRIP),
    "os.replace-dst": lambda: os.replace("/tmp/never", TRIP),  # the destination counts too
    "os.rmdir": lambda: os.rmdir(GMK_DATA),
    "normalised": lambda: os.stat("/home/sibyl/sibyl/x/../data/crypto_forward/f"),
    "double-slash": lambda: os.stat("/home/sibyl//sibyl/data/f"),
    "keyword": lambda: os.stat(path=TRIP),
}


@pytest.mark.parametrize("name", sorted(TOUCHES))
def test_every_touch_of_the_live_tree_raises_and_is_recorded(
    gmk_data_guard: list[str], name: str
) -> None:
    with pytest.raises(AssertionError, match="use tmp_path"):
        TOUCHES[name]()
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


def test_a_gmk_path_as_a_value_is_not_a_touch(
    gmk_data_guard: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``os.putenv`` (an ``os.*`` audit event) with the path as its VALUE touches nothing."""
    monkeypatch.setenv("SIBYL_SOME_ROOT", TRIP)
    assert gmk_data_guard == []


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


_REPO = Path(__file__).resolve().parents[2]


def test_the_live_gmk_data_opt_out_is_used_only_under_the_ops_tests() -> None:
    """The guard's one exemption is an explicit mark, legal only under tests/integration/ops/
    (the root conftest fails a marked test elsewhere at setup; this pins every file)."""
    allowed = {"tests/conftest.py", "tests/unit/test_gmk_data_guard.py"}
    users = []
    for path in sorted((_REPO / "tests").rglob("*.py")):
        rel = path.relative_to(_REPO).as_posix()
        if "live_gmk_data" in path.read_text(errors="replace") and rel not in allowed:
            users.append(rel)
    assert users, "the ops test that needs the opt-out no longer carries it"
    assert [u for u in users if not u.startswith("tests/integration/ops/")] == []
