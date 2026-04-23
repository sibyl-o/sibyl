"""Signature regression fence for EquityDataStore + Festina CLI callers.

On 2026-04-21 the festina-backfill timer fired silently and did nothing
because EquityDataStore was being called with `base_dir=data_dir` but the
constructor accepted `data_dir=...`.  The kwarg mismatch raised a
TypeError the CLI caught silently.  This test catches the class of
regression by asserting:

 1. EquityDataStore accepts `data_dir=` positional or kwarg.
 2. The two CLI call-sites that build an EquityDataStore hand it a
    kwarg that matches the constructor's parameter name.

If either caller renames its `data_dir` variable back to `base_dir`
without updating the constructor, this test fails.
"""

from __future__ import annotations

import inspect

from sibyl.cli import festina_cli
from sibyl.domains.equities.data.store import EquityDataStore


class TestEquityDataStoreSignature:
    def test_accepts_data_dir_kwarg(self, tmp_path):
        # Must succeed with kwarg name `data_dir`.
        store = EquityDataStore(data_dir=str(tmp_path))
        assert store is not None

    def test_constructor_param_name_is_data_dir(self):
        sig = inspect.signature(EquityDataStore.__init__)
        params = list(sig.parameters)
        # Expect: ['self', 'data_dir'] (plus any new optional params after).
        assert params[1] == "data_dir", (
            f"EquityDataStore.__init__ first positional is {params[1]!r}, "
            "must be 'data_dir'. Both festina_cli call-sites pass "
            "data_dir=... and will silently break on a rename."
        )


class TestFestinaCliCallSites:
    def test_festina_cli_builds_store_with_data_dir_kwarg(self):
        # Source-level check: the CLI modules build EquityDataStore with
        # the data_dir= kwarg.  A future refactor that reverts to
        # base_dir= (the 2026-04-21 bug) fails the test.
        source = inspect.getsource(festina_cli)
        assert "EquityDataStore(" in source, "EquityDataStore not referenced"
        # Every construction must use data_dir=
        problematic_patterns = ["EquityDataStore(base_dir=", "EquityDataStore(path="]
        for pattern in problematic_patterns:
            assert pattern not in source, (
                f"Found forbidden pattern {pattern!r} in festina_cli — "
                "use EquityDataStore(data_dir=...) per signature contract."
            )
