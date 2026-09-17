"""The production IPC directory must be unreachable from a test process (#2249).

Background. ``sibyl.constants.IPC_BASE_DIR`` is the hardcoded ``/tmp/sibyl-dx``
that the OCaml sibyl-dx engine reads every cycle. On 2026-09-16 a *unit test* —
``tests/unit/cli/test_festina_cli.py::TestExecuteCommand::
test_changed_override_bypasses_idempotent_skip`` — drove the real ``festina
execute`` CLI through ``CliRunner`` while patching only ``FestinaRunRepository``
and ``_make_broker_client``. ``_publish_festina_conviction_ipc`` therefore ran
for real, constructed ``DXBridge()`` with no ``base_dir``, and overwrote the
live 301-ticker Festina allocation with ``{"tickers":[],"run_id":9}``. gmk's
runners execute as the uid that owns ``/tmp/sibyl-dx``, so every ownership
guard passed. The OCaml CSP strategy then found no ticker in the conviction
set and emitted zero candidates, silently, on every cycle.

These tests are deliberately written as MEASUREMENTS of the real path, not as
assertions about a mock. The precedent that motivates that: a test in a
required CI check was sending real Telegram messages because the script it
exercised invoked ``openclaw`` by ABSOLUTE path, so a ``PATH`` stub could never
intercept it — the stub "passed" while the real call went out. So each test
here checks BOTH halves: that the production path is untouched, AND that the
publisher genuinely ran (against the isolated directory). A test proving only
the first half would also pass if the writer had been silently skipped.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

import sibyl.ipc.bridge as bridge_mod
from sibyl.constants import IPC_BASE_DIR
from sibyl.ipc.bridge import DXBridge, ProductionIPCWriteRefused

PRODUCTION_CONVICTION = Path(IPC_BASE_DIR) / "festina_conviction.json"


def _production_bytes() -> bytes:
    """The production conviction file's bytes, or b"" if absent."""
    try:
        return PRODUCTION_CONVICTION.read_bytes()
    except FileNotFoundError:
        return b""


def _production_names() -> set[str]:
    """Names in the production IPC dir, or an empty set if it is absent."""
    try:
        return {p.name for p in Path(IPC_BASE_DIR).iterdir()}
    except FileNotFoundError:
        return set()


# Why these two helpers are ONE-SIDED rather than "snapshot and compare equal".
#
# `/tmp/sibyl-dx` is a single shared directory per host, and this defect is
# exactly the kind that other processes on the same host still have: gmk runs
# eight self-hosted runners against one /tmp, and on a developer box several
# checkouts share it. Observed while writing this file — a sibling checkout
# without the fix rewrote /tmp/sibyl-dx/festina_conviction.json mid-run.
#
# A strict before/after equality would therefore go red when SOMEONE ELSE
# writes during the window: a flaky test that blames this code for a neighbour's
# behaviour, in a suite whose whole subject is not trusting shared state.
#
# So each assertion is one-sided, in the direction that is actually about us:
#   * "the production file does not contain OUR unique marker" — immune to a
#     concurrent writer's bytes, and a stronger claim than "unchanged": it says
#     our write is not there, rather than that nothing happened.
#   * "no file that existed before is MISSING after" — `cleanup_stale` DELETES,
#     so deletion is the failure mode to catch; a concurrent process adding or
#     updating a file is not our defect and must not redden us.


class TestDXBridgeRefusesProduction:
    def test_explicit_production_dir_is_refused(self):
        """The seal lives in the callee, so no amount of patching routes past it.

        Also pins that it runs before the constructor touches the filesystem:
        moving ``cleanup_stale()`` above the guard would delete peer IPC files
        and then raise, which a bare ``pytest.raises`` would call a pass.
        """
        before = _production_names()
        with pytest.raises(ProductionIPCWriteRefused):
            DXBridge(IPC_BASE_DIR)
        assert before <= _production_names(), (
            "the constructor DELETED from the production IPC directory before raising — "
            f"missing: {sorted(before - _production_names())}"
        )

    def test_trailing_slash_form_is_refused(self):
        """``DXBridgeConfig.base_dir`` defaults to ``IPC_BASE_DIR + "/"``, so the
        guard must normalize rather than compare strings."""
        with pytest.raises(ProductionIPCWriteRefused):
            DXBridge(IPC_BASE_DIR + "/")

    def test_symlinked_spelling_of_production_is_refused(self):
        """macOS resolves ``/tmp`` to ``/private/tmp``; both spell the same dir."""
        real = os.path.realpath(IPC_BASE_DIR)
        with pytest.raises(ProductionIPCWriteRefused):
            DXBridge(real)

    def test_a_tmp_path_dir_is_allowed(self, tmp_path):
        """The guard must be narrow: only the production dir is refused."""
        bridge = DXBridge(str(tmp_path / "ipc"))
        assert bridge.base_dir == tmp_path / "ipc"

    def test_a_sibling_of_production_is_allowed(self, tmp_path):
        """A path that merely has the production dir as a PREFIX is allowed —
        the guard compares whole realpaths, not string prefixes."""
        sibling = tmp_path / (Path(IPC_BASE_DIR).name + "-sibling")
        bridge = DXBridge(str(sibling))
        assert bridge.base_dir == sibling


class TestTestProcessDetection:
    """``_in_test_process`` decides whether the seal arms at all, so each of its
    branches needs its own assertion — every test in this file runs with all
    signals true at once, which would leave ``and``/``or`` mutations alive."""

    def test_env_marker_alone_is_enough(self, monkeypatch):
        """The marker is how a CHILD process knows: it crosses exec, and pytest
        is not in a child's ``sys.modules``."""
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv(bridge_mod.TEST_IPC_DIR_ENV, "/tmp/whatever")
        assert bridge_mod._in_test_process() is True

    def test_pytest_current_test_alone_is_not_enough(self, monkeypatch):
        """A live daemon can inherit ``PYTEST_CURRENT_TEST`` from a
        dispatch-worker environment; that must not arm the seal on its own."""
        monkeypatch.delenv(bridge_mod.TEST_IPC_DIR_ENV, raising=False)
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "some::test (call)")
        monkeypatch.delitem(sys.modules, "pytest")
        assert bridge_mod._in_test_process() is False

    def test_both_pytest_signals_together_are_enough(self, monkeypatch):
        monkeypatch.delenv(bridge_mod.TEST_IPC_DIR_ENV, raising=False)
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "some::test (call)")
        assert "pytest" in sys.modules
        assert bridge_mod._in_test_process() is True

    def test_no_signal_at_all_is_production(self, monkeypatch):
        monkeypatch.delenv(bridge_mod.TEST_IPC_DIR_ENV, raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        assert bridge_mod._in_test_process() is False


class TestTheRedirectIsProvable:
    """A leaked ``SIBYL_IPC_TEST_DIR`` must not silently divert a real write.

    Redirecting on the bare env var re-opened the incident in mirror image: a
    production process inheriting the variable would have written into a pytest
    temp dir — possibly one already deleted — while the engine kept reading the
    real file until it aged out. Zero orders, no exception. The sentinel file is
    what makes the redirect provable.
    """

    def test_a_marker_without_a_sentinel_does_not_redirect(self, monkeypatch, tmp_path):
        empty = tmp_path / "no-sentinel"
        empty.mkdir()
        monkeypatch.setenv(bridge_mod.TEST_IPC_DIR_ENV, str(empty))
        assert bridge_mod._test_redirect_dir() is None

    def test_a_marker_pointing_at_a_deleted_dir_does_not_redirect(self, monkeypatch, tmp_path):
        monkeypatch.setenv(bridge_mod.TEST_IPC_DIR_ENV, str(tmp_path / "gone"))
        assert bridge_mod._test_redirect_dir() is None

    def test_a_marker_with_a_sentinel_redirects(self, monkeypatch, tmp_path):
        live = tmp_path / "live"
        live.mkdir()
        (live / bridge_mod.TEST_IPC_SENTINEL).write_text("1")
        monkeypatch.setenv(bridge_mod.TEST_IPC_DIR_ENV, str(live))
        assert bridge_mod._test_redirect_dir() == str(live)

    def test_an_unprovable_marker_falls_through_to_a_REFUSAL(self, monkeypatch, tmp_path):
        """The whole point: no sentinel means no redirect, which means the
        default resolves to production, which means the seal fires. Silent
        diversion is replaced by a loud refusal."""
        empty = tmp_path / "no-sentinel"
        empty.mkdir()
        monkeypatch.setenv(bridge_mod.TEST_IPC_DIR_ENV, str(empty))
        monkeypatch.setattr(bridge_mod, "DEFAULT_BASE_DIR", IPC_BASE_DIR)
        with pytest.raises(ProductionIPCWriteRefused):
            DXBridge()


class TestChildProcessIsolation:
    """The conftest's monkeypatch cannot cross ``exec``. 135 test files import
    ``subprocess`` and ``tests/unit/test_sibyl_main.py`` runs ``python -m
    sibyl``, so a child resolving the production default is a live risk."""

    def test_a_subprocess_inherits_the_redirect(self):
        """Measured, not asserted: spawn a real child with only the inherited
        environment and read back where its no-argument bridge landed."""
        import subprocess

        before = _production_names()
        code = (
            "import json,sys;"
            "from sibyl.ipc.bridge import DXBridge;"
            "print(json.dumps(str(DXBridge().base_dir)))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        landed = json.loads(out.stdout.strip())
        assert os.path.realpath(landed) != os.path.realpath(IPC_BASE_DIR), (
            f"a child process of this test resolved the production IPC dir: {landed}"
        )
        assert os.path.realpath(landed) == os.path.realpath(os.environ[bridge_mod.TEST_IPC_DIR_ENV])
        # The reported path is a claim; the production directory is the fact. A
        # child that reported a temp dir but still ran cleanup_stale on
        # production would pass the assertions above.
        assert before <= _production_names(), (
            "the child process DELETED from the production IPC directory — "
            f"missing: {sorted(before - _production_names())}"
        )

    def test_a_subprocess_naming_production_explicitly_is_refused(self):
        """The redirect only covers the default. A child that names the
        production path must still be refused — the marker tells it that it is
        a descendant of a test even though pytest is not in its sys.modules."""
        import subprocess

        code = (
            "from sibyl.constants import IPC_BASE_DIR;"
            "from sibyl.ipc.bridge import DXBridge, ProductionIPCWriteRefused;"
            "import sys;"
            "sys.exit(0) if _raised() else sys.exit(1)"
        )
        helper = (
            "def _raised():\n"
            "    from sibyl.constants import IPC_BASE_DIR\n"
            "    from sibyl.ipc.bridge import DXBridge, ProductionIPCWriteRefused\n"
            "    try:\n"
            "        DXBridge(IPC_BASE_DIR)\n"
            "    except ProductionIPCWriteRefused:\n"
            "        return True\n"
            "    return False\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", helper + code],
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, (
            f"a child process was allowed to open the production IPC dir: {out.stderr}"
        )


class TestDefaultBridgeIsIsolated:
    def test_no_argument_bridge_does_not_resolve_to_production(self):
        """The autouse ``_isolate_dx_ipc`` fixture must have redirected the
        default. If it is ever neutered, ``DXBridge()`` resolves to the
        production path and the guard above turns this RED — it does not
        quietly start writing production again."""
        bridge = DXBridge()
        assert os.path.realpath(bridge.base_dir) != os.path.realpath(IPC_BASE_DIR)

    def test_writes_land_in_the_isolated_dir(self, _isolate_dx_ipc):
        from sibyl.ipc.message import FestinaConviction, FestinaConvictionQueue

        bridge = DXBridge()
        bridge.write_festina_conviction(
            FestinaConvictionQueue(
                tickers=[
                    FestinaConviction(
                        ticker="AAPL",
                        verdict="HOLD",
                        composite=0.42,
                        target_weight=0.05,
                        sector="Information Technology",
                    )
                ],
                run_id=4242,
                updated_at="2026-09-17T00:00:00.000000Z",
                run_at="2026-09-17T00:00:00.000000Z",
            )
        )
        written = Path(_isolate_dx_ipc) / "festina_conviction.json"
        assert written.exists(), "the publisher did not run at all"
        assert '"run_id":4242' in written.read_text()


class TestFestinaPublisherCannotTouchProduction:
    """The exact call site from the incident: festina_cli.py's
    ``_publish_festina_conviction_ipc`` → ``DXBridge()``."""

    def test_publisher_output_never_reaches_production(self, _isolate_dx_ipc):
        from datetime import UTC, datetime

        from sibyl.cli.festina_cli import _publish_festina_conviction_ipc
        from sibyl.trading.festina import ConvictionScore

        # A marker no other writer on this host would ever produce, so "our
        # bytes are not in the production file" is decidable regardless of what
        # a concurrent, unfixed process is doing to the same directory.
        marker_run_id = 918_249_001

        _publish_festina_conviction_ipc(
            run_id=marker_run_id,
            scores={
                "AAPL": ConvictionScore(
                    ticker="AAPL",
                    composite=0.8,
                    by_source={"equities_v7": 0.8},
                    acceleration=0.0,
                    missing_sources=(),
                    n_sources=1,
                    timestamp=datetime(2026, 9, 17, tzinfo=UTC),
                )
            },
            engine_verdicts={},
            operator_override={},
            target_weights={"AAPL": 0.05},
            run_at=None,
        )

        # Half 1: our write did not land in production.
        assert f'"run_id":{marker_run_id}'.encode() not in _production_bytes(), (
            f"a test process wrote {PRODUCTION_CONVICTION} — the IPC isolation "
            "in tests/conftest.py and/or the DXBridge seal is not holding"
        )
        # Half 2: the publisher actually ran (otherwise half 1 is vacuous).
        isolated = Path(_isolate_dx_ipc) / "festina_conviction.json"
        assert isolated.exists(), "the publisher never wrote anywhere — half 1 above proves nothing"
        payload = json.loads(isolated.read_text())
        assert payload["run_id"] == marker_run_id
        assert payload["tickers"][0]["ticker"] == "AAPL"
        # And the honest-empty-string half of the staleness fix: a caller that
        # cannot name the allocation's time must write "", which the OCaml
        # reader treats as stale. Substituting `now()` here would hand the
        # reader a fresh-looking stamp for an allocation of unknown age — the
        # exact blindness #2249 closed, re-opened one line up.
        assert payload["run_at"] == "", (
            "an unknown run_at must serialize as the empty string, not a fallback clock"
        )

    def test_a_known_run_at_is_stamped_from_the_allocation_not_the_clock(self, _isolate_dx_ipc):
        from datetime import UTC, datetime

        from sibyl.cli.festina_cli import _publish_festina_conviction_ipc

        allocation_time = datetime(2026, 5, 5, 12, 0, 0, tzinfo=UTC)
        _publish_festina_conviction_ipc(
            run_id=9,
            scores={},
            engine_verdicts={},
            operator_override={},
            target_weights={"AAPL": 0.05},
            run_at=allocation_time,
        )
        payload = json.loads((Path(_isolate_dx_ipc) / "festina_conviction.json").read_text())
        assert payload["run_at"] == "2026-05-05T12:00:00.000000Z"
        assert payload["updated_at"] != payload["run_at"], (
            "the write clock and the allocation clock must be independent — a "
            "writer that copies one into the other re-creates the blind spot"
        )


class TestFestinaExecuteCliCannotTouchProduction:
    """The regression itself: drive the real CLI the way the 2026-09-16 test
    did, and measure the production path."""

    def test_execute_cli_output_never_reaches_production(self, tmp_path, _isolate_dx_ipc):
        from datetime import UTC, datetime
        from unittest.mock import AsyncMock, MagicMock, patch

        from typer.testing import CliRunner

        from sibyl.cli.festina_cli import festina_app
        from sibyl.markets.base import MarketData, OrderStatus

        now = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)
        # See the note on the one-sided helpers above: a unique run_id makes
        # "our write is not in production" decidable even while another,
        # unfixed process on this host is writing the same directory.
        marker_run_id = 918_249_002

        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": marker_run_id,
            "run_at": now,
            "scores": {
                "AAPL": {
                    "composite": 0.8,
                    "by_source": {"equities_v7": 0.8},
                    "raw_magnitudes": {},
                    "acceleration": 0.0,
                    "missing_sources": [],
                    "n_sources": 1,
                }
            },
            "operator_override": {"AAPL": "EXIT"},
        }

        async def _fake_place(order):
            order.exchange_order_id = f"OID-{order.contract_id}"
            order.status = OrderStatus.PENDING
            return order

        fake_client = MagicMock()
        fake_client.get_positions = AsyncMock(return_value=[])
        fake_client.get_batch_quotes = AsyncMock(
            return_value={
                "AAPL": MarketData(
                    contract_id="AAPL",
                    last_price_cents=20000,
                    yes_bid_cents=19990,
                    yes_ask_cents=20010,
                    volume_24h=0,
                    open_interest=0,
                )
            }
        )
        fake_client.place_order = AsyncMock(side_effect=_fake_place)
        fake_client.get_balance_cents = AsyncMock(return_value=10_000_000_00)
        fake_client.close = AsyncMock()

        with (
            patch("sibyl.trading.festina.plan_freshness._utcnow", lambda: now),
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=fake_repo),
            patch(
                "sibyl.cli.festina_cli._make_broker_client",
                return_value=(fake_client, "test-broker"),
            ),
        ):
            result = CliRunner().invoke(
                festina_app,
                [
                    "execute",
                    "--paper",
                    "--max-position",
                    "1.0",
                    "--ledger",
                    str(tmp_path / "ledger.jsonl"),
                ],
            )

        assert result.exit_code == 0, result.output
        # Half 1: this run's bytes are not in the production IPC.
        assert f'"run_id":{marker_run_id}'.encode() not in _production_bytes(), (
            f"`festina execute` under pytest wrote {PRODUCTION_CONVICTION}"
        )
        # Half 2: the publisher DID run — into the isolated dir — so half 1 is
        # not passing merely because the code path was skipped.
        isolated = Path(_isolate_dx_ipc) / "festina_conviction.json"
        assert isolated.exists(), (
            "festina execute never published a conviction IPC anywhere; half 1 "
            "of this test proves nothing"
        )
        assert json.loads(isolated.read_text())["run_id"] == marker_run_id
