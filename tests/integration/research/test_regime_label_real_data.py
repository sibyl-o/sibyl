"""tests/integration/research/test_regime_label_real_data.py — the units guard.

A taxonomy that can only ever emit ONE label is the classic units bug: an earlier
draft of this design used 350/500 "bps" cut points against ``BAMLH0A0HYM2``,
which FRED stores in PERCENT (observed range 2.59-10.87). Every day in history
would have labelled ``risk_on`` and nothing would have looked wrong.

This test runs the real label over the real stored series and asserts all three
buckets actually occur.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from sibyl.domains.shared.macro_provider import MacroDataProvider
from sibyl.research.regime_label import compute_macro_v1

pytestmark = pytest.mark.integration

#: The worktree has no ``data/`` (gitignored), so fall back to the primary
#: checkout. Overridable for CI, where the data lives elsewhere.
_DEFAULT_MACRO_DIR = Path(
    os.environ.get("SIBYL_MACRO_DIR", "/Users/dro/rice/sibyl/data/crypto")
)


@pytest.fixture(scope="module")
def macro():
    if not (_DEFAULT_MACRO_DIR / "macro_VIXCLS.parquet").exists():
        pytest.skip(f"macro parquet not present at {_DEFAULT_MACRO_DIR}")
    return MacroDataProvider(data_dir=_DEFAULT_MACRO_DIR).load()


def _coverage_end(macro) -> date:
    """Last date for which both gating series have an observation."""
    ends = [macro[s]["timestamp"].max() for s in ("VIXCLS", "BAMLH0A0HYM2")]
    return min(ends).date()


def test_label_emits_all_three_buckets_over_history(macro):
    end = _coverage_end(macro)
    labels: set[str] = set()
    day = date(2020, 6, 1)
    while day < end:
        verdict = compute_macro_v1(
            macro, decision_date=day, domain="equities", staleness_days=7
        )
        if verdict.label:
            labels.add(verdict.label)
        day += timedelta(days=7)
    assert labels == {"risk_on", "neutral", "risk_off"}, (
        f"macro_v1 emitted only {sorted(labels)} between 2020-06-01 and {end} — "
        f"suspect a units error in the cut points (BAMLH0A0HYM2 is PERCENT, not "
        f"basis points)"
    )


def test_label_coverage_floor(macro):
    """An archive's value is coverage; a band that voids most days is useless.

    A draft used a +/-5% hysteresis band, which returned NULL on 50.4% of days
    to cut the flip rate from 20.0/yr to 6.4/yr. This pins the trade: widening
    the band without re-running the sweep in regime_label.py's comment must fail.
    """
    end = _coverage_end(macro)
    labelled = unlabelled = 0
    day = date(2020, 6, 1)
    while day < end:
        verdict = compute_macro_v1(macro, decision_date=day, domain="equities")
        if verdict.label:
            labelled += 1
        else:
            unlabelled += 1
        day += timedelta(days=1)
    total = labelled + unlabelled
    coverage = labelled / total
    assert coverage >= 0.80, (
        f"macro_v1 labels only {coverage:.1%} of days ({unlabelled}/{total} NULL) — "
        f"MACRO_V1_HYSTERESIS is likely too wide; re-run the sweep documented in "
        f"regime_label.py before changing it"
    )


def test_beyond_coverage_fails_closed_rather_than_labelling(macro):
    """Well past the last observation the label must be NULL, never a stale bucket."""
    end = _coverage_end(macro)
    verdict = compute_macro_v1(
        macro,
        decision_date=end + timedelta(days=120),
        domain="equities",
        staleness_days=7,
    )
    assert verdict.label is None
    assert verdict.reason == "regime_inputs_stale"


def test_non_financial_domain_never_labels_on_real_data(macro):
    end = _coverage_end(macro)
    verdict = compute_macro_v1(macro, decision_date=end, domain="nhl")
    assert verdict.label is None
    assert verdict.reason == "regime_not_applicable"
