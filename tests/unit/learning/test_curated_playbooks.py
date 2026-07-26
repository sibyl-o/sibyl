"""Tests for the curated baseline-playbook fallback.

Covers the standalone :func:`curated_lookup` matcher and its wiring into the
module-level :func:`sibyl.learning.playbook_store.lookup_by_signature` fallback —
the fix for the ``kill_switch_no_playbook`` gap on crypto ``drawdown`` trips
(OPS #1956 / trip 1050).
"""

from __future__ import annotations

from unittest.mock import patch

from sibyl.learning.curated_playbooks import CURATED_PLAYBOOKS, curated_lookup
from sibyl.learning.playbook_store import (
    VALID_PHASES,
    VALID_TRIGGER_KINDS,
    lookup_by_signature,
)


class TestCuratedCatalog:
    def test_crypto_drawdown_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "drawdown"
            and pb["domain"] == "crypto"
        ]
        assert len(match) == 1, "crypto drawdown curated baseline must exist (OPS #1956)"

    def test_mlb_daily_loss_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "daily_loss"
            and pb["domain"] == "mlb"
        ]
        assert len(match) == 1, "mlb daily_loss curated baseline must exist (OPS #2007)"

    def test_crypto_daily_loss_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "daily_loss"
            and pb["domain"] == "crypto"
        ]
        assert len(match) == 1, "crypto daily_loss curated baseline must exist (OPS #2029)"

    def test_nhl_daily_loss_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "daily_loss"
            and pb["domain"] == "nhl"
        ]
        assert len(match) == 1, "nhl daily_loss curated baseline must exist"

    def test_nfl_daily_loss_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "daily_loss"
            and pb["domain"] == "nfl"
        ]
        assert len(match) == 1, "nfl daily_loss curated baseline must exist"

    def test_equities_drawdown_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "drawdown"
            and pb["domain"] == "equities"
        ]
        assert len(match) == 1, "equities drawdown curated baseline must exist"

    def test_mlb_drawdown_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "drawdown"
            and pb["domain"] == "mlb"
        ]
        assert len(match) == 1, "mlb drawdown curated baseline must exist (OPS #2215)"

    def test_weather_drawdown_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "drawdown"
            and pb["domain"] == "weather"
        ]
        assert len(match) == 1, "weather drawdown curated baseline must exist (OPS #2271)"

    def test_weather_daily_loss_entry_exists(self) -> None:
        match = [
            pb
            for pb in CURATED_PLAYBOOKS
            if pb["trigger_kind"] == "kill_switch"
            and pb["signature"] == "daily_loss"
            and pb["domain"] == "weather"
        ]
        assert len(match) == 1, "weather daily_loss curated baseline must exist (OPS #2354)"

    def test_all_entries_are_well_formed(self) -> None:
        # Every curated entry must satisfy the same enums PlaybookStore.write
        # validates, so a real distilled supersede stays type-compatible.
        for pb in CURATED_PLAYBOOKS:
            assert pb["trigger_kind"] in VALID_TRIGGER_KINDS
            assert pb["signature"] == pb["signature"].strip().lower()
            assert pb["title"]
            assert isinstance(pb["steps"], list) and pb["steps"]
            for step in pb["steps"]:
                assert step["phase"] in VALID_PHASES
                assert step["text"].strip()

    def test_no_entry_carries_a_pg_id(self) -> None:
        # The load-bearing invariant: curated entries have no PG id, so
        # _record_playbook_applications skips them and they are never
        # application-scored or auto-deprecated.
        for pb in CURATED_PLAYBOOKS:
            assert "id" not in pb


class TestCuratedLookup:
    def test_matches_crypto_drawdown(self) -> None:
        out = curated_lookup("kill_switch", "drawdown", "crypto")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "crypto"
        # rendered by KSI without the id/counter columns
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_matches_mlb_daily_loss(self) -> None:
        out = curated_lookup("kill_switch", "daily_loss", "mlb")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "mlb"
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_matches_crypto_daily_loss(self) -> None:
        out = curated_lookup("kill_switch", "daily_loss", "crypto")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "crypto"
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_matches_mlb_drawdown(self) -> None:
        out = curated_lookup("kill_switch", "drawdown", "mlb")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "mlb"
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_matches_weather_drawdown(self) -> None:
        out = curated_lookup("kill_switch", "drawdown", "weather")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "weather"
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_matches_weather_daily_loss(self) -> None:
        out = curated_lookup("kill_switch", "daily_loss", "weather")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "weather"
        assert "id" not in out[0]
        assert any(s["phase"] == "fix" for s in out[0]["steps"])

    def test_drawdown_entries_are_domain_isolated(self) -> None:
        # drawdown is curated separately for crypto, equities, mlb and weather
        # (different root causes — bracket concentration vs market selloff/factor
        # decay vs correlated-bet doubling vs threshold-ladder concentration +
        # forecast error). Each domain must surface ONLY its own entry.
        crypto = curated_lookup("kill_switch", "drawdown", "crypto")
        equities = curated_lookup("kill_switch", "drawdown", "equities")
        mlb = curated_lookup("kill_switch", "drawdown", "mlb")
        weather = curated_lookup("kill_switch", "drawdown", "weather")
        assert len(crypto) == 1 and crypto[0]["domain"] == "crypto"
        assert len(equities) == 1 and equities[0]["domain"] == "equities"
        assert len(mlb) == 1 and mlb[0]["domain"] == "mlb"
        assert len(weather) == 1 and weather[0]["domain"] == "weather"
        assert mlb[0]["applies_to"]["class"] != crypto[0]["applies_to"]["class"]
        assert mlb[0]["applies_to"]["class"] != equities[0]["applies_to"]["class"]
        # Weather's root cause is distinct from every other curated drawdown class.
        weather_class = weather[0]["applies_to"]["class"]
        assert weather_class not in {
            crypto[0]["applies_to"]["class"],
            equities[0]["applies_to"]["class"],
            mlb[0]["applies_to"]["class"],
        }
        # An uncurated drawdown domain (nhl) must still miss so its gap ticket is
        # preserved, and a domain-agnostic query never picks up a domain-specific
        # entry.
        assert curated_lookup("kill_switch", "drawdown", "nhl") == []
        assert curated_lookup("kill_switch", "drawdown", None) == []

    def test_daily_loss_entries_are_domain_isolated(self) -> None:
        # daily_loss is curated separately for crypto, mlb and weather (different
        # root causes — bracket concentration vs correlated-bet doubling vs
        # threshold-ladder concentration + forecast error). Each domain must
        # surface ONLY its own entry, never a sibling's.
        crypto = curated_lookup("kill_switch", "daily_loss", "crypto")
        mlb = curated_lookup("kill_switch", "daily_loss", "mlb")
        weather = curated_lookup("kill_switch", "daily_loss", "weather")
        assert len(crypto) == 1 and crypto[0]["domain"] == "crypto"
        assert len(mlb) == 1 and mlb[0]["domain"] == "mlb"
        assert len(weather) == 1 and weather[0]["domain"] == "weather"
        assert crypto[0]["applies_to"]["class"] != mlb[0]["applies_to"]["class"]
        # Weather's root cause is distinct from every other curated daily_loss class.
        weather_class = weather[0]["applies_to"]["class"]
        assert weather_class not in {
            crypto[0]["applies_to"]["class"],
            mlb[0]["applies_to"]["class"],
        }
        # An uncurated domain (equities) must still miss so its gap ticket is
        # preserved, and a domain-agnostic query never picks up a domain-specific
        # entry.
        assert curated_lookup("kill_switch", "daily_loss", "equities") == []
        assert curated_lookup("kill_switch", "daily_loss", None) == []

    def test_normalizes_signature_case_and_whitespace(self) -> None:
        assert curated_lookup("kill_switch", "  DrawDown ", "crypto")
        assert curated_lookup("kill_switch", "drawdown", "CRYPTO")

    def test_wrong_trigger_kind_no_match(self) -> None:
        # The conditioner queries trigger_kind="trade"; it must never pick up a
        # kill_switch curated entry.
        assert curated_lookup("trade", "drawdown", "crypto") == []

    def test_wrong_domain_no_match(self) -> None:
        assert curated_lookup("kill_switch", "drawdown", "economics") == []

    def test_unknown_domain_does_not_match_domain_specific_entry(self) -> None:
        # A domain-specific curated entry must not leak into an unknown-domain
        # trip (domain=None).
        assert curated_lookup("kill_switch", "drawdown", None) == []

    def test_unknown_signature_returns_empty(self) -> None:
        assert curated_lookup("kill_switch", "no_such_signature", "crypto") == []

    def test_empty_signature_returns_empty(self) -> None:
        assert curated_lookup("kill_switch", "") == []

    def test_returns_fresh_copies(self) -> None:
        # Mutating a returned dict must not corrupt the module constant.
        a = curated_lookup("kill_switch", "drawdown", "crypto")[0]
        a["steps"].append({"phase": "fix", "text": "tampered"})
        b = curated_lookup("kill_switch", "drawdown", "crypto")[0]
        assert all(s.get("text") != "tampered" for s in b["steps"])

    def test_respects_limit(self) -> None:
        assert curated_lookup("kill_switch", "drawdown", "crypto", limit=0) == []


class TestPlaybookStoreFallback:
    """The module-level wrapper consults curated baselines only when PG is dry."""

    def test_pg_hit_skips_curated_fallback(self) -> None:
        # When PG returns a real distilled playbook, curated_lookup is never
        # consulted — PG wins.
        class _FakePlaybook:
            def to_dict(self) -> dict:
                return {"id": 99, "signature": "drawdown", "title": "distilled"}

        class _FakeStore:
            def lookup_by_signature(self, *a, **k):  # noqa: ANN002, ANN003
                return [_FakePlaybook()]

        with (
            patch("sibyl.learning.playbook_store.PlaybookStore", _FakeStore),
            patch("sibyl.learning.curated_playbooks.curated_lookup") as curated,
        ):
            out = lookup_by_signature("kill_switch", "drawdown", "crypto")
        assert out == [{"id": 99, "signature": "drawdown", "title": "distilled"}]
        curated.assert_not_called()

    def test_pg_empty_falls_back_to_curated(self) -> None:
        class _FakeStore:
            def lookup_by_signature(self, *a, **k):  # noqa: ANN002, ANN003
                return []

        with patch("sibyl.learning.playbook_store.PlaybookStore", _FakeStore):
            out = lookup_by_signature("kill_switch", "drawdown", "crypto")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "crypto"

    def test_pg_error_falls_back_to_curated(self) -> None:
        # No PG at all → still surface the curated baseline (fail-soft).
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "drawdown", "crypto")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"

    def test_mlb_daily_loss_falls_back_to_curated(self) -> None:
        # OPS #2007: an mlb daily_loss trip with PG dry must surface the curated
        # baseline so KSI's `elif not playbooks` branch suppresses the gap ticket.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "daily_loss", "mlb")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "mlb"

    def test_crypto_daily_loss_falls_back_to_curated(self) -> None:
        # OPS #2029: a crypto daily_loss trip with PG dry must surface the curated
        # baseline so KSI's `elif not playbooks` branch suppresses the gap ticket.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "daily_loss", "crypto")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "crypto"

    def test_mlb_drawdown_falls_back_to_curated(self) -> None:
        # OPS #2215: an mlb drawdown trip with PG dry must surface the curated
        # baseline so KSI's `elif not playbooks` branch suppresses the gap ticket.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "drawdown", "mlb")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "mlb"

    def test_weather_drawdown_falls_back_to_curated(self) -> None:
        # OPS #2271: a weather drawdown trip with PG dry must surface the curated
        # baseline so KSI's `elif not playbooks` branch suppresses the gap ticket.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "drawdown", "weather")
        assert len(out) == 1
        assert out[0]["signature"] == "drawdown"
        assert out[0]["domain"] == "weather"

    def test_weather_daily_loss_falls_back_to_curated(self) -> None:
        # OPS #2354: a weather daily_loss trip with PG dry must surface the curated
        # baseline so KSI's `elif not playbooks` branch suppresses the gap ticket.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            out = lookup_by_signature("kill_switch", "daily_loss", "weather")
        assert len(out) == 1
        assert out[0]["signature"] == "daily_loss"
        assert out[0]["domain"] == "weather"

    def test_non_curated_signature_still_empty_on_error(self) -> None:
        # Backward-compat: a signature with no curated baseline still returns []
        # (the pre-existing module_wrapper_fail_soft contract). rolling_realized_loss
        # is a real CRITICAL_REASON with no curated entry.
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            assert lookup_by_signature("kill_switch", "rolling_realized_loss") == []
