"""The look-reader tests pass when collection order splits ``hunt_build_packets`` in two.

Three test files load ``scripts/hunt/build_packets.py`` under the one name
``hunt_build_packets``. test_hunt_forward_look_daily.py binds look_reader to the copy
registered at its collection, and test_hunt_build_packets.py then registers its own copy
under the same name. Collected in that order, ``bp`` (the registered copy) and
``lr.bp`` (the one look_reader raises from) are different modules with different
``BuildError`` classes. A sorted file list never collects them in that order, so a CI
shard did not hit it, but a shard split is not a sort contract. This runs the order in
a fresh interpreter, checks the split really happened, and requires every test to pass.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BAD_ORDER = [
    "tests/unit/scripts/test_hunt_forward_look_daily.py",
    "tests/unit/scripts/test_hunt_build_packets.py",
    "tests/unit/scripts/test_hunt_look_reader_v4.py",
]

_RUN = """
import sys
import pytest

class Probe:
    def pytest_sessionfinish(self):
        lr = sys.modules.get("hunt_look_reader")
        split = lr is not None and sys.modules.get("hunt_build_packets") is not lr.bp
        print(f"MODULE-SPLIT={split}")

sys.exit(int(pytest.main(
    [*sys.argv[1:], "-q", "-n", "0", "-p", "no:randomly", "-p", "no:cacheprovider"],
    plugins=[Probe()],
)))
"""


# The nested run is a whole pytest session in a fresh interpreter, and the global 60 s
# timeout cut it off first under CI load (2026-11-29, three times). Just above the
# subprocess's own 300 s, so a real hang surfaces as its TimeoutExpired.
@pytest.mark.timeout(330)
def test_the_look_reader_tests_pass_with_build_packets_split_in_two() -> None:
    assert all((REPO / f).is_file() for f in BAD_ORDER)
    run = subprocess.run(
        [sys.executable, "-c", _RUN, *BAD_ORDER],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
    )
    tail = run.stdout[-3000:] + run.stderr[-2000:]
    # Control: the order still produces two copies, or this test proves nothing.
    assert "MODULE-SPLIT=True" in run.stdout, tail
    assert run.returncode == 0, tail
