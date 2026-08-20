"""tests/unit/trading/basis/test_brr.py — offline tests for BRR fetcher.

All tests are fixture-driven; no network calls (enforced by --disable-socket).
Fixture provenance: trimmed real __NEXT_DATA__ captured from
https://www.cfbenchmarks.com/data/indices/BRR on 2026-07-03 and
https://www.cfbenchmarks.com/data/indices/ETHUSD_RTI on 2026-08-10.
Key paths: props.pageProps.indexConfig.rrs on RR pages —
[{value: str, time: int_ms, star: null}], trimmed to 5 rows (first 2 old
~108k + last 3 ~60-61k) — and props.pageProps.indexConfig.rtis on RTI pages —
[{value: str, time: int_ms}], trimmed to 3 rows (the 2026-08-06 breakage:
RTI pages carry no ``rrs`` key at all).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.trading.basis.brr import BRRValue, parse_brr_next_data, validate_brr

FIXTURE = Path(__file__).parent / "fixtures" / "brr_page_next_data.json"
RTI_FIXTURE = Path(__file__).parent / "fixtures" / "ethusd_rti_page_next_data.json"


def _html_from_fixture(fixture: Path = FIXTURE) -> str:
    payload = fixture.read_text()
    return f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'


def raw_values(raw: dict) -> list[dict]:
    """Return the rrs list from the fixture.

    Real structure: props.pageProps.indexConfig.rrs
    Each entry: {"value": "<float_str>", "time": <int_ms>, "star": null}
    """
    return raw["props"]["pageProps"]["indexConfig"]["rrs"]  # type: ignore[no-any-return]


class TestParse:
    def test_extracts_newest_value_and_timestamp(self) -> None:
        brr = parse_brr_next_data(_html_from_fixture(), "BRR")
        assert brr.value_cents > 0
        assert brr.as_of.tzinfo is not None
        raw = json.loads(FIXTURE.read_text())
        # Newest entry by int_ms timestamp; time is milliseconds since epoch.
        assert brr.as_of == max(
            datetime.fromtimestamp(v["time"] / 1000, tz=UTC) for v in raw_values(raw)
        )

    def test_value_cents_matches_newest_entry(self) -> None:
        brr = parse_brr_next_data(_html_from_fixture(), "BRR")
        # Fixture newest: value="61905.85" → 6_190_585 cents
        assert brr.value_cents == round(61905.85 * 100)

    def test_raises_on_missing_next_data(self) -> None:
        with pytest.raises(ValueError, match="__NEXT_DATA__"):
            parse_brr_next_data("<html><body>no script here</body></html>", "BRR")

    def test_raises_on_wrong_index_id(self) -> None:
        with pytest.raises(ValueError, match="externalIndexId"):
            parse_brr_next_data(_html_from_fixture(), "BRTI")


class TestParseRti:
    """RTI-type pages (e.g. ETHUSD_RTI) publish under ``indexConfig.rtis``.

    Live regression captured 2026-08-10: since ~2026-08-06 the ETHUSD_RTI page
    carries NO ``indexConfig.rrs`` key — the real-time series lives at
    ``props.pageProps.indexConfig.rtis`` ([{value: str, time: int_ms}], no
    ``star`` field). The parser must read both shapes; the basis-harvest ETH
    leg broke on this for 4 days (hourly fail-closed skips).
    """

    def test_extracts_newest_rti_value_and_timestamp(self) -> None:
        brr = parse_brr_next_data(_html_from_fixture(RTI_FIXTURE), "ETHUSD_RTI")
        # Fixture newest: value="1872.72" at time=1786408456000 → 187_272 cents
        assert brr.value_cents == round(1872.72 * 100)
        assert brr.as_of == datetime.fromtimestamp(1786408456000 / 1000, tz=UTC)

    def test_newest_wins_over_earlier_entries(self) -> None:
        brr = parse_brr_next_data(_html_from_fixture(RTI_FIXTURE), "ETHUSD_RTI")
        raw = json.loads(RTI_FIXTURE.read_text())
        rtis = raw["props"]["pageProps"]["indexConfig"]["rtis"]
        assert brr.as_of == max(datetime.fromtimestamp(v["time"] / 1000, tz=UTC) for v in rtis)

    def test_raises_on_wrong_index_id(self) -> None:
        with pytest.raises(ValueError, match="externalIndexId"):
            parse_brr_next_data(_html_from_fixture(RTI_FIXTURE), "BRR")

    def test_raises_when_neither_rrs_nor_rtis_present(self) -> None:
        # Fail-closed: an indexConfig with neither key must still raise, never
        # silently return a value (per global constraints §3).
        payload = json.dumps(
            {
                "props": {
                    "pageProps": {"externalIndexId": "BRR", "indexConfig": {"family": "CME-CF"}}
                }
            }
        )
        html = f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'
        with pytest.raises(ValueError, match="rrs"):
            parse_brr_next_data(html, "BRR")


def _page(
    *,
    index_id: str = "BRR",
    index_type: str | None = None,
    **config_keys: object,
) -> str:
    """Build a minimal __NEXT_DATA__ page for series-selection tests."""
    page_props: dict = {"externalIndexId": index_id, "indexConfig": dict(config_keys)}
    if index_type is not None:
        page_props["indexType"] = index_type
    payload = json.dumps({"props": {"pageProps": page_props}})
    return f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'


RRS_ROW = {"value": "61905.85", "time": 1751554800000, "star": None}
RTI_ROW = {"value": "1872.72", "time": 1786408456000}


class TestSeriesSelection:
    """The precedence matrix (panel review of #1780): the page's declared
    ``indexType`` picks the series key; ambiguity and shape drift fail closed
    instead of silently substituting a different economic series."""

    def test_declared_rti_with_both_keys_uses_rtis_not_rrs(self) -> None:
        # The anti-silent-switch case: an RTI page that GAINS an rrs key must
        # keep serving the real-time series, not switch to a daily print.
        html = _page(index_id="ETHUSD_RTI", index_type="RTI", rrs=[RRS_ROW], rtis=[RTI_ROW])
        brr = parse_brr_next_data(html, "ETHUSD_RTI")
        assert brr.value_cents == round(1872.72 * 100)

    def test_declared_rr_with_both_keys_uses_rrs(self) -> None:
        html = _page(index_type="RR", rrs=[RRS_ROW], rtis=[RTI_ROW])
        brr = parse_brr_next_data(html, "BRR")
        assert brr.value_cents == round(61905.85 * 100)

    def test_declared_rti_missing_rtis_never_falls_through_to_rrs(self) -> None:
        html = _page(index_id="ETHUSD_RTI", index_type="RTI", rrs=[RRS_ROW])
        with pytest.raises(ValueError, match=r"indexConfig\.rtis"):
            parse_brr_next_data(html, "ETHUSD_RTI")

    def test_unrecognized_declared_type_refuses_to_guess(self) -> None:
        html = _page(index_type="SR", rrs=[RRS_ROW])
        with pytest.raises(ValueError, match="refusing to guess"):
            parse_brr_next_data(html, "BRR")

    def test_undeclared_wrong_typed_rrs_is_an_error_not_a_fallthrough(self) -> None:
        # Present-but-wrong-type is page-structure corruption — a LOUDER
        # signal than absence; it must never silently select rtis.
        html = _page(rrs={"entries": [RRS_ROW]}, rtis=[RTI_ROW])
        with pytest.raises(ValueError, match=r"indexConfig\.rrs is dict"):
            parse_brr_next_data(html, "BRR")

    def test_undeclared_empty_rrs_fails_never_substitutes_rtis(self) -> None:
        html = _page(rrs=[], rtis=[RTI_ROW])
        with pytest.raises(ValueError, match=r"indexConfig\.rrs is empty"):
            parse_brr_next_data(html, "BRR")

    def test_undeclared_both_populated_prefers_rrs(self) -> None:
        # Pin the legacy-probe precedence so a future edit can't invert it.
        html = _page(rrs=[RRS_ROW], rtis=[RTI_ROW])
        brr = parse_brr_next_data(html, "BRR")
        assert brr.value_cents == round(61905.85 * 100)


class TestValidate:
    def _fresh(self, value_cents: int) -> BRRValue:
        return BRRValue(value_cents=value_cents, as_of=datetime.now(UTC))

    def test_accepts_fresh_in_band(self) -> None:
        assert (
            validate_brr(
                self._fresh(6_195_000),
                spot_price_cents=6_191_000,
                now=datetime.now(UTC),
                max_age_s=129_600,
            )
            is None
        )

    def test_rejects_stale(self) -> None:
        old = BRRValue(
            value_cents=6_195_000,
            as_of=datetime.now(UTC) - timedelta(days=3),
        )
        reason = validate_brr(
            old,
            spot_price_cents=6_191_000,
            now=datetime.now(UTC),
            max_age_s=129_600,
        )
        assert reason is not None and "stale" in reason

    def test_accepts_age_exactly_at_max(self) -> None:
        # BRRValue with as_of = now − 129_600 seconds exactly → age == max_age_s → accept (strict >)
        now = datetime.now(UTC)
        as_of = now - timedelta(seconds=129_600)
        brr = BRRValue(value_cents=6_195_000, as_of=as_of)
        assert (
            validate_brr(
                brr,
                spot_price_cents=6_191_000,
                now=now,
                max_age_s=129_600,
            )
            is None
        )

    def test_rejects_the_observed_phase0_mismatch(self) -> None:
        # Phase-0 finding: __NEXT_DATA__ can contain stale pre-rendered value.
        # Observed ~108,214.20 vs live spot ~61,910.00 — 75% deviation >> 2% band.
        reason = validate_brr(
            self._fresh(10_821_420),  # 108_214.20 * 100
            spot_price_cents=6_191_000,  # 61_910.00 * 100
            now=datetime.now(UTC),
            max_age_s=129_600,
        )
        assert reason is not None and "sanity" in reason

    def test_accepts_exactly_at_sanity_band(self) -> None:
        # spot=6_000_000 cents; BRR at 6_120_000 cents → delta=120_000 exactly == 0.02 × spot.
        # Integer comparison: 120_000 > 120_000.0 is False → accept (strict >).
        spot = 6_000_000
        brr_at_band = 6_120_000  # delta = 120_000 = 0.02 × 6_000_000 exactly
        assert (
            validate_brr(
                self._fresh(brr_at_band),
                spot_price_cents=spot,
                now=datetime.now(UTC),
                max_age_s=129_600,
            )
            is None
        )

    def test_rejects_just_over_sanity_band(self) -> None:
        # spot=6_000_000 cents; BRR at 6_120_001 cents → delta=120_001 > 120_000.0 → reject.
        # One cent over the exact band boundary: unambiguously rejected.
        spot = 6_000_000
        brr_over_band = 6_120_001  # delta = 120_001 > 0.02 × 6_000_000
        reason = validate_brr(
            self._fresh(brr_over_band),
            spot_price_cents=spot,
            now=datetime.now(UTC),
            max_age_s=129_600,
        )
        assert reason is not None and "sanity" in reason

    def test_accepts_brr_at_discount_to_spot(self) -> None:
        # BRR slightly below spot — still within band
        spot = 6_191_000
        brr_below = round(spot * 0.995)
        assert (
            validate_brr(
                self._fresh(brr_below),
                spot_price_cents=spot,
                now=datetime.now(UTC),
                max_age_s=129_600,
            )
            is None
        )

    def test_5pct_deviation_fails_2pct_band_passes_20pct_band(self) -> None:
        # Regression guard for OPS #2925 / amendment #1908: the BRR is a
        # once-daily print; BTC moves 2-5 % intraday, so a 5 % deviation is a
        # normal market move, NOT a parse error. The hardcoded 2 % band was
        # false-tripping on every hourly cycle after BTC drifted from the print.
        spot = 6_000_000  # $60,000.00
        brr_5pct_above = round(spot * 1.05)  # $63,000 — 5 % above spot
        reason_tight = validate_brr(
            self._fresh(brr_5pct_above),
            spot_price_cents=spot,
            now=datetime.now(UTC),
            max_age_s=129_600,
            sanity_band=0.02,  # the old hardcoded value
        )
        assert reason_tight is not None and "sanity" in reason_tight  # fails with 2 %

        reason_wide = validate_brr(
            self._fresh(brr_5pct_above),
            spot_price_cents=spot,
            now=datetime.now(UTC),
            max_age_s=129_600,
            sanity_band=0.20,  # amendment #1908 value
        )
        assert reason_wide is None  # passes with 20 %

    def test_25pct_deviation_still_rejected_by_20pct_band(self) -> None:
        # A 25 % deviation is well outside the 20 % amendment band — still caught.
        spot = 6_000_000
        brr_25pct_above = round(spot * 1.25)  # $75,000
        reason = validate_brr(
            self._fresh(brr_25pct_above),
            spot_price_cents=spot,
            now=datetime.now(UTC),
            max_age_s=129_600,
            sanity_band=0.20,
        )
        assert reason is not None and "sanity" in reason
