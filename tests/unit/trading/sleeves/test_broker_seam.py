"""P5: the typed broker seam, and the ONE deliberate fake<->Protocol bridge.

The Protocol lives on the production side (`broker_seam.py`); the fake lives
in tests. Keeping them separate work items was the adjudicated plan, and this
file is the bridge the panel asked for: without it, P4's fake and P5's
Protocol are two contracts that can drift apart silently.

Conformance is asserted THREE ways, each catching a different drift class:
- a TYPED assignment (mypy verifies the full structural signature — the
  `legs: Sequence[OptionLeg]` / `side: Side` parameters that carried the
  production leg-conversion bug are checked, not just method names);
- `runtime_checkable` isinstance (method presence at runtime);
- the REAL adapter (`run_sleeve_producer._BrokerAdapter`) against the same
  Protocol, so the seam describes production, not just the fake.
"""

from __future__ import annotations

import pathlib
import sys

from sibyl.trading.sleeves.broker_seam import OrderReader, SleeveBroker
from unit.trading.sleeves.broker_fake import FakeAlpacaBroker

_SCRIPTS = pathlib.Path(__file__).resolve().parents[4] / "scripts"


def _typed_conformance(broker: SleeveBroker) -> SleeveBroker:
    """mypy checks the argument's full structural signature here."""
    return broker


# The typed assignment mypy verifies (module level, so it is ALWAYS checked):
_FAKE_CONFORMS: SleeveBroker = FakeAlpacaBroker()


class TestSeamConformance:
    def test_the_fake_satisfies_both_protocols_at_runtime(self):
        fake = FakeAlpacaBroker()
        assert isinstance(fake, SleeveBroker)
        assert isinstance(fake, OrderReader)
        assert _typed_conformance(fake) is fake

    def test_the_REAL_adapter_satisfies_both_protocols(self):
        """PRESENCE-ONLY at runtime (isinstance cannot check signatures, and
        the dynamic import makes the symbol Any to mypy here). The real
        adapter's full structural check is `_adapter_conforms` in
        run_sleeve_producer.py itself, where mypy actually sees the class —
        this test pins that the methods exist and the import path works."""
        sys.path.insert(0, str(_SCRIPTS))
        try:
            from run_sleeve_producer import _BrokerAdapter
        finally:
            sys.path.remove(str(_SCRIPTS))

        class _NullClient:  # constructor-only stand-in; no calls are made
            pass

        adapter = _BrokerAdapter(_NullClient())
        assert isinstance(adapter, SleeveBroker)
        assert isinstance(adapter, OrderReader)

    def test_the_reader_protocol_is_deliberately_narrow(self):
        """A reconciler holding an OrderReader must not be handed placement:
        an object with ONLY the lookup method satisfies OrderReader and NOT
        SleeveBroker — the capability split is real, not decorative."""

        class _ReadOnly:
            async def get_order_by_client_id(self, client_order_id: str) -> dict:
                return {}

        reader = _ReadOnly()
        assert isinstance(reader, OrderReader)
        assert not isinstance(reader, SleeveBroker)
