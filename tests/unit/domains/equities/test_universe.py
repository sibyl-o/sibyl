"""Tests for EquityUniverse."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from sibyl.domains.equities.data.universe import (
    _DEFAULT_TICKERS,
    _SECTOR_MAP,
    EquityUniverse,
)


@pytest.fixture
def universe() -> EquityUniverse:
    return EquityUniverse()


# ------------------------------------------------------------------ #
#  Default universe                                                   #
# ------------------------------------------------------------------ #


class TestDefaultUniverse:
    def test_ticker_count_above_400(self, universe: EquityUniverse) -> None:
        """Full S&P 500 universe should have > 400 tickers."""
        assert len(universe.get_tickers()) > 400

    def test_get_tickers_non_empty(self, universe: EquityUniverse) -> None:
        tickers = universe.get_tickers()
        assert len(tickers) > 0

    def test_contains_aapl(self, universe: EquityUniverse) -> None:
        assert "AAPL" in universe.get_tickers()

    def test_contains_msft(self, universe: EquityUniverse) -> None:
        assert "MSFT" in universe.get_tickers()

    def test_contains_brk_b(self, universe: EquityUniverse) -> None:
        assert "BRK.B" in universe.get_tickers()

    def test_returns_list_copy(self, universe: EquityUniverse) -> None:
        t1 = universe.get_tickers()
        t2 = universe.get_tickers()
        assert t1 == t2
        assert t1 is not t2  # Should be a copy


# ------------------------------------------------------------------ #
#  filter_by_sector                                                   #
# ------------------------------------------------------------------ #


class TestFilterBySector:
    def test_technology(self, universe: EquityUniverse) -> None:
        tech = universe.filter_by_sector(["Technology"])
        assert len(tech) > 0
        assert "AAPL" in tech
        assert "MSFT" in tech

    def test_healthcare(self, universe: EquityUniverse) -> None:
        health = universe.filter_by_sector(["Healthcare"])
        assert len(health) > 0
        assert "UNH" in health
        assert "JNJ" in health

    def test_multi_sector(self, universe: EquityUniverse) -> None:
        multi = universe.filter_by_sector(["Healthcare", "Financials"])
        assert "UNH" in multi
        assert "JPM" in multi

    def test_nonexistent_sector(self, universe: EquityUniverse) -> None:
        result = universe.filter_by_sector(["NonexistentSector"])
        assert result == []

    def test_empty_sectors_list(self, universe: EquityUniverse) -> None:
        result = universe.filter_by_sector([])
        assert result == []

    def test_energy_sector(self, universe: EquityUniverse) -> None:
        energy = universe.filter_by_sector(["Energy"])
        assert "XOM" in energy
        assert "CVX" in energy


# ------------------------------------------------------------------ #
#  from_config                                                        #
# ------------------------------------------------------------------ #


class TestFromConfig:
    def test_empty_config_default(self) -> None:
        u = EquityUniverse.from_config({})
        assert len(u.get_tickers()) > 0

    def test_override_tickers(self) -> None:
        u = EquityUniverse.from_config({"tickers": ["AAPL", "MSFT"]})
        assert u.get_tickers() == ["AAPL", "MSFT"]

    def test_filter_by_sectors(self) -> None:
        u = EquityUniverse.from_config({"sectors": ["Technology"]})
        tickers = u.get_tickers()
        assert "AAPL" in tickers
        # Should not contain non-tech stocks
        assert "JPM" not in tickers

    def test_tickers_overrides_sectors(self) -> None:
        # When both tickers and sectors are specified, tickers wins
        u = EquityUniverse.from_config(
            {
                "tickers": ["AAPL"],
                "sectors": ["Financials"],
            }
        )
        assert u.get_tickers() == ["AAPL"]

    def test_min_market_cap(self) -> None:
        u = EquityUniverse.from_config({"min_market_cap_millions": 100_000})
        assert len(u.get_tickers()) > 0


# ------------------------------------------------------------------ #
#  Sector coverage                                                    #
# ------------------------------------------------------------------ #


class TestSectorCoverage:
    def test_every_ticker_has_sector(self) -> None:
        """Every ticker in _DEFAULT_TICKERS must appear in _SECTOR_MAP."""
        unmapped = [t for t in _DEFAULT_TICKERS if t not in _SECTOR_MAP]
        assert unmapped == [], f"Unmapped tickers: {unmapped}"

    def test_all_11_gics_sectors(self, universe: EquityUniverse) -> None:
        sectors = set(universe.sector_map.values())
        expected = {
            "Information Technology",
            "Financials",
            "Health Care",
            "Consumer Discretionary",
            "Communication Services",
            "Industrials",
            "Consumer Staples",
            "Energy",
            "Utilities",
            "Real Estate",
            "Materials",
        }
        assert sectors == expected

    def test_gics_name_with_alias(self, universe: EquityUniverse) -> None:
        """Legacy 'Technology' alias resolves to 'Information Technology'."""
        old_style = universe.filter_by_sector(["Technology"])
        new_style = universe.filter_by_sector(["Information Technology"])
        assert old_style == new_style
        assert len(old_style) > 0


# ------------------------------------------------------------------ #
#  filter_by_market_cap (real implementation)                         #
# ------------------------------------------------------------------ #


class TestFilterByMarketCap:
    def test_no_data_dir_returns_full_universe(self, universe: EquityUniverse) -> None:
        """Missing data_dir falls back to full universe."""
        result = universe.filter_by_market_cap(
            100_000,
            data_dir="/nonexistent/path",
        )
        assert result == universe.get_tickers()

    def test_filters_based_on_parquet(self, tmp_path: Path) -> None:
        """Tickers below the cap threshold are excluded."""
        fundamentals_dir = tmp_path / "fundamentals"
        fundamentals_dir.mkdir()

        # AAPL: 3T market cap → above 1T threshold
        pd.DataFrame({"mktCap": [3_000_000_000_000]}).to_parquet(
            fundamentals_dir / "AAPL.parquet",
            index=False,
        )
        # TINY: 500M market cap → below 1T threshold
        pd.DataFrame({"mktCap": [500_000_000]}).to_parquet(
            fundamentals_dir / "TINY.parquet",
            index=False,
        )

        u = EquityUniverse(tickers=["AAPL", "TINY", "NODATA"])
        result = u.filter_by_market_cap(1_000_000, data_dir=str(tmp_path))

        assert "AAPL" in result
        assert "TINY" not in result
        # NODATA has no parquet — fail-open, included
        assert "NODATA" in result

    def test_empty_parquet_included(self, tmp_path: Path) -> None:
        """Empty parquet file → ticker is included (fail-open)."""
        fundamentals_dir = tmp_path / "fundamentals"
        fundamentals_dir.mkdir()
        pd.DataFrame({"mktCap": pd.Series([], dtype=float)}).to_parquet(
            fundamentals_dir / "EMPT.parquet",
            index=False,
        )

        u = EquityUniverse(tickers=["EMPT"])
        result = u.filter_by_market_cap(100, data_dir=str(tmp_path))
        assert "EMPT" in result


# ------------------------------------------------------------------ #
#  Liveness: dead vs stale vs outage                                  #
# ------------------------------------------------------------------ #

from datetime import date, timedelta  # noqa: E402

from sibyl.domains.equities.data.universe import (  # noqa: E402
    DELISTED,
    LIVE,
    MISSING,
    STALE,
    LivenessGate,
    classify_liveness,
)


def _bars(**kw) -> dict[str, date | None]:
    return dict(kw)


class TestClassifyLiveness:
    """The core rule. Two claims are load-bearing and tested separately:

    1. DELISTED requires positive corroboration (a vendor delisting record or a
       curated corporate action). It is NEVER inferred from staleness.
    2. Staleness is measured against the COHORT's newest bar, not wall clock —
       so a fetch outage (or a weekend, or a holiday) moves every ticker
       together and produces lag 0 for all of them.
    """

    def test_staleness_alone_never_means_delisted(self) -> None:
        """MMC is 198 days frozen and still listed; FROZEN is 1120 days frozen
        (RE's measured lag). NEITHER may be called delisted without vendor or
        curated corroboration — no lag threshold, however extreme, is evidence
        that a security stopped trading rather than that a fetch stopped."""
        v = classify_liveness(
            _bars(
                AAPL=date(2026, 7, 31),
                MMC=date(2026, 1, 14),
                FROZEN=date(2023, 7, 8),
            ),
            delisted={},
            curated=False,
        )
        assert v.entries["MMC"].status == STALE
        assert v.entries["MMC"].status != DELISTED
        assert v.entries["FROZEN"].status == STALE
        assert v.entries["FROZEN"].status != DELISTED
        assert v.entries["AAPL"].status == LIVE

    def test_corroborated_delisting_is_dead(self) -> None:
        v = classify_liveness(
            _bars(AAPL=date(2026, 7, 31), MRO=date(2024, 11, 22)),
            delisted={"MRO": date(2024, 11, 22)},
            curated=False,
        )
        assert v.entries["MRO"].status == DELISTED
        assert "MRO" in v.dropped
        assert v.live == ["AAPL"]

    def test_whole_cohort_behind_is_an_outage_not_staleness(self) -> None:
        """THE outage discriminator: every ticker's newest bar is 40 days old
        (the ingest job has been down). Against wall clock all 3 look stale;
        against the cohort's own reference date none of them is."""
        v = classify_liveness(
            _bars(AAPL=date(2026, 6, 22), MSFT=date(2026, 6, 22), NVDA=date(2026, 6, 22)),
            delisted={},
            curated=False,
        )
        assert v.reference == date(2026, 6, 22)
        assert v.dropped == []
        assert all(e.status == LIVE for e in v.entries.values())

    def test_one_name_lagging_its_peers_is_stale(self) -> None:
        v = classify_liveness(
            _bars(AAPL=date(2026, 7, 31), MSFT=date(2026, 7, 31), PARA=date(2025, 8, 6)),
            delisted={},
            curated=False,
        )
        assert v.entries["PARA"].status == STALE
        assert v.entries["PARA"].lag_days == 359
        assert "PARA" in v.dropped

    def test_weekend_gap_inside_the_window_stays_live(self) -> None:
        v = classify_liveness(
            _bars(AAPL=date(2026, 7, 31), KO=date(2026, 7, 28)),
            delisted={},
            curated=False,
            max_stale_days=5,
        )
        assert v.entries["KO"].status == LIVE

    def test_systemic_staleness_refuses_to_gate(self) -> None:
        """A broad failure is an infrastructure incident, not 3 delistings.
        Above the ceiling the gate drops ONLY corroborated-dead names and says
        so — silently deleting most of a cross-section would itself corrupt the
        ranking far worse than the stale inputs."""
        v = classify_liveness(
            _bars(
                A=date(2026, 7, 31),
                B=date(2026, 1, 2),
                C=date(2026, 1, 2),
                D=date(2026, 1, 2),
                MRO=date(2024, 11, 22),
            ),
            delisted={"MRO": date(2024, 11, 22)},
            curated=False,
            max_stale_fraction=0.25,
            min_cohort=4,
        )
        assert v.systemic is True
        assert v.dropped == ["MRO"]
        assert set(v.live) == {"A", "B", "C", "D"}

    def test_below_the_ceiling_stale_names_are_dropped(self) -> None:
        v = classify_liveness(
            {f"T{i}": date(2026, 7, 31) for i in range(9)} | {"BAD": date(2026, 1, 2)},
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
            min_cohort=4,
        )
        assert v.systemic is False
        assert v.dropped == ["BAD"]

    def test_small_cohort_never_trips_the_fraction_rule(self) -> None:
        """A 3-name cohort where one name is stale is 33% stale, but 1-of-3 is
        not evidence of a systemic outage. Below ``min_cohort`` the fraction
        rule is disabled so a tiny universe still gets its dead names dropped."""
        v = classify_liveness(
            _bars(A=date(2026, 7, 31), B=date(2026, 7, 31), OLD=date(2025, 1, 2)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is False
        assert v.dropped == ["OLD"]

    def test_missing_price_file_is_missing_not_delisted(self) -> None:
        v = classify_liveness(
            _bars(AAPL=date(2026, 7, 31), NEWCO=None),
            delisted={},
            curated=False,
        )
        assert v.entries["NEWCO"].status == MISSING
        assert v.entries["NEWCO"].status != DELISTED
        assert "NEWCO" in v.dropped

    def test_no_data_at_all_is_systemic(self) -> None:
        v = classify_liveness(_bars(A=None, B=None), delisted={}, curated=False)
        assert v.reference is None
        assert v.systemic is True
        assert v.dropped == []

    def test_delisting_after_the_reference_does_not_apply(self) -> None:
        """Point-in-time correctness: on 2026-01-05 JNPR was still trading."""
        v = classify_liveness(
            _bars(AAPL=date(2026, 1, 5), JNPR=date(2026, 1, 5)),
            delisted={"JNPR": date(2026, 7, 2)},
            curated=False,
        )
        assert v.entries["JNPR"].status == LIVE

    def test_every_dropped_ticker_carries_a_reason(self) -> None:
        v = classify_liveness(
            _bars(AAPL=date(2026, 7, 31), MRO=date(2024, 11, 22), OLD=date(2025, 1, 2), GH=None),
            delisted={"MRO": date(2024, 11, 22)},
            curated=False,
            max_stale_fraction=1.0,
        )
        for t in v.dropped:
            assert v.entries[t].reason, f"{t} dropped without a reason"
        assert "delist" in v.entries["MRO"].reason.lower()

    def test_curated_bootstrap_is_off_before_its_curation_date(self) -> None:
        from sibyl.domains.equities.data.universe import _CURATED_AS_OF, _CURATED_DELISTINGS

        ticker = next(iter(_CURATED_DELISTINGS))
        before = classify_liveness(
            {ticker: date(2020, 1, 2), "AAPL": date(2020, 1, 2)},
            delisted={},
            curated=True,
        )
        assert before.entries[ticker].status != DELISTED
        after = classify_liveness(
            {ticker: date(2024, 1, 2), "AAPL": _CURATED_AS_OF},
            delisted={},
            curated=True,
        )
        assert after.entries[ticker].status == DELISTED

    def test_curated_list_holds_no_merely_stale_name(self) -> None:
        """MMC (Marsh & McLennan) is 198 days stale and very much still listed.
        Anything whose only evidence is a frozen file must NOT be curated dead —
        that is precisely the outage-mistaken-for-delisting failure."""
        from sibyl.domains.equities.data.universe import _CURATED_DELISTINGS

        assert "MMC" not in _CURATED_DELISTINGS


class TestUniverseGate:
    def test_default_universe_is_ungated(self) -> None:
        """No gate configured ⇒ byte-identical to before."""
        assert EquityUniverse().get_tickers() == list(_DEFAULT_TICKERS)
        assert EquityUniverse().liveness is None

    def test_gate_drops_dead_and_stale_from_get_tickers(self, tmp_path: Path) -> None:
        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(data_dir=str(tmp_path))
        for ticker, dates in {
            "AAPL": ["2026-07-30", "2026-07-31"],
            "MSFT": ["2026-07-30", "2026-07-31"],
            "NVDA": ["2026-07-30", "2026-07-31"],
            "AMD": ["2026-07-30", "2026-07-31"],
            "MRO": ["2024-11-21", "2024-11-22"],
        }.items():
            store.save_prices(
                ticker,
                pd.DataFrame(
                    {
                        "date": pd.to_datetime(dates, utc=True),
                        "open": [1.0] * len(dates),
                        "high": [1.0] * len(dates),
                        "low": [1.0] * len(dates),
                        "close": [1.0] * len(dates),
                        "volume": [1.0] * len(dates),
                        "vwap": [1.0] * len(dates),
                    }
                ),
            )
        store.save_delistings(
            pd.DataFrame(
                {
                    "symbol": ["MRO"],
                    "companyName": ["Marathon Oil"],
                    "exchange": ["NYSE"],
                    "ipoDate": ["1962-01-02"],
                    "delistedDate": ["2024-11-22"],
                }
            )
        )
        u = EquityUniverse(
            tickers=["AAPL", "MSFT", "NVDA", "AMD", "MRO"],
            liveness=LivenessGate(data_dir=str(tmp_path), use_curated=False),
        )
        # Input order preserved; only MRO (corroborated dead) is removed.
        assert u.get_tickers() == ["AAPL", "MSFT", "NVDA", "AMD"]
        assert u.liveness_verdict().entries["MRO"].status == DELISTED

    def test_gate_is_computed_once(self, tmp_path: Path) -> None:
        u = EquityUniverse(
            tickers=["AAPL"],
            liveness=LivenessGate(data_dir=str(tmp_path), use_curated=False),
        )
        assert u.liveness_verdict() is u.liveness_verdict()

    def test_from_config_enables_the_gate(self, tmp_path: Path) -> None:
        u = EquityUniverse.from_config(
            {
                "tickers": ["AAPL", "MSFT"],
                "require_live_prices": True,
                "data_dir": str(tmp_path),
                "max_price_staleness_days": 3,
            }
        )
        assert u.liveness is not None
        assert u.liveness.max_stale_days == 3
        assert u.liveness.data_dir == str(tmp_path)

    def test_from_config_defaults_to_no_gate(self) -> None:
        assert EquityUniverse.from_config({"tickers": ["AAPL"]}).liveness is None


# ------------------------------------------------------------------ #
#  Partial-outage discrimination                                      #
# ------------------------------------------------------------------ #

FRESH = date(2026, 7, 31)


def _cohort(n_live: int, **degraded: date | None) -> dict[str, date | None]:
    """``n_live`` healthy names plus the named degraded ones."""
    bars: dict[str, date | None] = {f"OK{i:03d}": FRESH for i in range(n_live)}
    bars.update(degraded)
    return bars


def _synchronised(n: int, when: date | None, prefix: str = "OUT") -> dict[str, date | None]:
    """``n`` names that all stopped on the SAME day — a batch-failure signature."""
    return {f"{prefix}{i:03d}": when for i in range(n)}


class TestPartialOutage:
    """The middle case the cohort-fraction rule alone cannot see.

    A 100-of-455 transient fetch failure is 22% — under the 25% ceiling — so the
    fraction rule leaves it un-flagged and 100 perfectly live names get deleted
    from the cross-section as "stale". What actually separates "this one name
    stopped updating" from "a chunk of the ingest failed" is SYNCHRONISATION:
    independent securities do not stop on the same calendar day by coincidence,
    a broken batch job stops all of its victims at once.
    """

    def test_synchronised_cluster_under_the_fraction_ceiling_is_an_outage(self) -> None:
        """THE panel hole. 100 of 455 (22%) share one last bar, which the 25%
        fraction ceiling does not catch — the cluster does."""
        v = classify_liveness(
            _cohort(355) | _synchronised(100, date(2026, 7, 10)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is True
        assert v.dropped == []
        assert len(v.live) == 455

    def test_corroborated_dead_is_dropped_during_a_partial_outage(self) -> None:
        """Corroboration outranks the outage verdict in BOTH directions: the
        outage protects the uncorroborated, it never resurrects the dead."""
        v = classify_liveness(
            _cohort(355) | _synchronised(100, date(2026, 7, 10)) | {"MRO": date(2024, 11, 22)},
            delisted={"MRO": date(2024, 11, 22)},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is True
        assert v.dropped == ["MRO"]
        assert v.entries["OUT000"].status == STALE
        assert "OUT000" in v.live

    def test_an_outage_suspends_dropping_the_unclustered_stale_too(self) -> None:
        """Once the pipeline is demonstrably broken, its output stops being
        evidence about securities — including for a lone straggler that happens
        to sit on its own date. The response to a detected batch failure is a
        verdict about the CYCLE, not about the individual names."""
        v = classify_liveness(
            _cohort(355) | _synchronised(100, date(2026, 7, 10)) | {"LONER": date(2025, 3, 4)},
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is True
        assert "LONER" in v.live

    def test_the_outage_cluster_is_named_never_a_silent_count(self) -> None:
        v = classify_liveness(
            _cohort(355) | _synchronised(100, date(2026, 7, 10)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.outage_clusters == {"2026-07-10": sorted(f"OUT{i:03d}" for i in range(100))}
        assert "2026-07-10" in v.note

    def test_scattered_staleness_is_not_an_outage(self) -> None:
        """The rule must not over-fire: 3 names that stopped on 3 DIFFERENT days
        are 3 idiosyncratic events, and idiosyncratic staleness is exactly the
        case the gate exists to remove."""
        v = classify_liveness(
            _cohort(60, A=date(2026, 1, 2), B=date(2026, 2, 3), C=date(2026, 3, 4)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is False
        assert v.outage_clusters == {}
        assert sorted(v.dropped) == ["A", "B", "C"]

    def test_two_names_on_one_date_is_coincidence_not_a_batch(self) -> None:
        """A pair sharing a date is a birthday-paradox collision at this cohort
        size, not evidence of a batch job. Three is the smallest count that
        makes accidental synchronisation negligible."""
        v = classify_liveness(
            _cohort(60) | _synchronised(2, date(2026, 1, 2)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is False
        assert sorted(v.dropped) == ["OUT000", "OUT001"]

    def test_three_names_on_one_date_is_a_batch(self) -> None:
        v = classify_liveness(
            _cohort(60) | _synchronised(3, date(2026, 1, 2)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is True
        assert v.dropped == []

    def test_missing_price_files_cluster_on_their_own_key(self) -> None:
        """A batch of names with NO file at all is the same failure wearing a
        different hat — a partially-ingested host, not 5 simultaneous
        delistings. They have no last bar, so they cluster on its absence."""
        v = classify_liveness(
            _cohort(60) | _synchronised(5, None),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
        )
        assert v.systemic is True
        assert v.dropped == []
        assert "no-price-file" in v.outage_clusters

    def test_min_outage_cluster_below_two_is_clamped(self) -> None:
        """A cluster of one is what "idiosyncratic" MEANS. Honouring 1 would
        retain every stale name forever and silently disable the gate."""
        v = classify_liveness(
            _cohort(60, LONER=date(2026, 1, 2)),
            delisted={},
            curated=False,
            max_stale_fraction=0.25,
            min_outage_cluster=1,
        )
        assert v.systemic is False
        assert v.dropped == ["LONER"]

    def test_uncorroborated_drop_budget_defaults_to_five_percent(self) -> None:
        """Unsynchronised mass rot is the cluster rule's blind spot, so the
        cohort-fraction ceiling stays as a backstop — retuned from 25% (up to a
        QUARTER of a cross-section deleted on uncorroborated evidence) to 5%."""
        scattered = {f"BAD{i:03d}": date(2026, 1, 2) + timedelta(days=i) for i in range(6)}
        v = classify_liveness(
            _cohort(94) | scattered,
            delisted={},
            curated=False,
        )
        assert v.outage_clusters == {}  # every one on its own date
        assert v.systemic is True  # 6/100 = 6% > 5%
        assert v.dropped == []

    def test_just_inside_the_budget_still_drops(self) -> None:
        scattered = {f"BAD{i:03d}": date(2026, 1, 2) + timedelta(days=i) for i in range(5)}
        v = classify_liveness(
            _cohort(95) | scattered,
            delisted={},
            curated=False,
        )
        assert v.systemic is False
        assert sorted(v.dropped) == sorted(scattered)

    def test_gate_carries_the_cluster_knob_from_config(self) -> None:
        u = EquityUniverse.from_config(
            {
                "tickers": ["AAPL"],
                "require_live_prices": True,
                "min_outage_cluster": 7,
                "max_stale_fraction": 0.1,
            }
        )
        assert u.liveness is not None
        assert u.liveness.min_outage_cluster == 7
        assert u.liveness.max_stale_fraction == 0.1

    def test_gate_defaults_match_the_classifier_defaults(self) -> None:
        assert LivenessGate().max_stale_fraction == 0.05
        assert LivenessGate().min_outage_cluster == 3
