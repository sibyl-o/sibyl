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

import os
from pathlib import Path

import pytest

from sibyl.constants import IPC_BASE_DIR
from sibyl.ipc.bridge import DXBridge, ProductionIPCWriteRefused

PRODUCTION_CONVICTION = Path(IPC_BASE_DIR) / "festina_conviction.json"


def _snapshot(path: Path) -> tuple[bool, int, bytes]:
    """(exists, mtime_ns, bytes) — enough to detect any write, including a
    rewrite of identical content followed by a rename (DXBridge writes
    atomically via mkstemp + os.rename, which always moves mtime)."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return (False, 0, b"")
    return (True, st.st_mtime_ns, path.read_bytes())


class TestDXBridgeRefusesProduction:
    def test_explicit_production_dir_is_refused(self):
        """The seal lives in the callee, so no amount of patching routes past it."""
        with pytest.raises(ProductionIPCWriteRefused):
            DXBridge(IPC_BASE_DIR)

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

    def test_a_sibling_of_production_is_allowed(self):
        """``/tmp/sibyl-dx-test`` is not ``/tmp/sibyl-dx`` — no prefix matching."""
        bridge = DXBridge(IPC_BASE_DIR + "-test-2249")
        assert bridge.base_dir == Path(IPC_BASE_DIR + "-test-2249")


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

    def test_publisher_leaves_production_byte_identical(self, _isolate_dx_ipc):
        from datetime import UTC, datetime

        from sibyl.cli.festina_cli import _publish_festina_conviction_ipc
        from sibyl.trading.festina import ConvictionScore

        before = _snapshot(PRODUCTION_CONVICTION)

        _publish_festina_conviction_ipc(
            run_id=9,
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

        # Half 1: production untouched.
        assert _snapshot(PRODUCTION_CONVICTION) == before, (
            f"a test process wrote {PRODUCTION_CONVICTION} — the IPC isolation "
            "in tests/conftest.py and/or the DXBridge seal is not holding"
        )
        # Half 2: the publisher actually ran (otherwise half 1 is vacuous).
        isolated = Path(_isolate_dx_ipc) / "festina_conviction.json"
        assert isolated.exists(), "the publisher never wrote anywhere — half 1 above proves nothing"
        assert '"ticker":"AAPL"' in isolated.read_text()


class TestFestinaExecuteCliCannotTouchProduction:
    """The regression itself: drive the real CLI the way the 2026-09-16 test
    did, and measure the production path."""

    def test_execute_cli_leaves_production_byte_identical(self, tmp_path, _isolate_dx_ipc):
        from datetime import UTC, datetime
        from unittest.mock import AsyncMock, MagicMock, patch

        from typer.testing import CliRunner

        from sibyl.cli.festina_cli import festina_app
        from sibyl.markets.base import MarketData, OrderStatus

        now = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)
        before = _snapshot(PRODUCTION_CONVICTION)

        fake_repo = MagicMock()
        fake_repo.get_latest.return_value = {
            "run_id": 9,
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
        # Half 1: the production IPC is untouched.
        assert _snapshot(PRODUCTION_CONVICTION) == before, (
            f"`festina execute` under pytest wrote {PRODUCTION_CONVICTION}"
        )
        # Half 2: the publisher DID run — into the isolated dir — so half 1 is
        # not passing merely because the code path was skipped.
        isolated = Path(_isolate_dx_ipc) / "festina_conviction.json"
        assert isolated.exists(), (
            "festina execute never published a conviction IPC anywhere; half 1 "
            "of this test proves nothing"
        )
