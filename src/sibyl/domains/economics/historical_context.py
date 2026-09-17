"""Original monthly CPI truth and decision-specific, retained FRED inputs."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.domains.economics.data.official_releases import CPIRelease, validate_cpi_release
from sibyl.domains.economics.data.vintage_archive import VintageArchive
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.targets import CPI_MOM_TARGET, cpi_matches

CPI_SERIES = ("T10YIE", "T5YIFR", "DTWEXBGS", "BAMLH0A0HYM2", "VIXCLS")
CPI_FEATURES = ("breakeven_10y", "breakeven_5y5y", "prior_cpi_mom", "dxy", "hy_spread", "vix")


class CPIHistoricalContext:
    """Never fall back to today's macro cache or an unsupported target family.

    This proves the upstream vintage of the input data. It does not prove that
    a model was fitted before the decision, or that a historical trade occurred.
    Missing evidence fails the cohort instead of selecting only scorable rows.
    """

    def __init__(self, releases: list[CPIRelease], archive: VintageArchive):
        self._releases: dict[tuple[int, int], CPIRelease] = {}
        for release in releases:
            validated = validate_cpi_release(release)
            period = (validated.year, validated.month)
            if period in self._releases:
                raise ValueError("duplicate original CPI release")
            self._releases[period] = validated
        self._archive = archive
        self._parser = EconomicsContractParser()

    def for_event(self, event: Any) -> dict[str, Any]:
        parsed = self._parser.parse(event.contract_id)
        if parsed is None or parsed.extra.get("target_contract") != CPI_MOM_TARGET:
            raise ValueError("historical context supports exact monthly CPI contracts only")
        year, month = parsed.extra["year"], parsed.extra["month"]
        period = (year, month)
        previous = (year - 1, 12) if month == 1 else (year, month - 1)
        release = self._releases.get(period)
        prior = self._releases.get(previous)
        if release is None or prior is None:
            raise ValueError("original target and prior CPI releases are required")
        if (
            event.target_contract != CPI_MOM_TARGET
            or event.source_url != release.source_url
            or event.event_date != release.published_at - timedelta(seconds=1)
            or type(event.outcome) is not int
            or event.outcome != int(cpi_matches(parsed.extra["threshold"], release.value))
            or prior.published_at > event.event_date
        ):
            raise ValueError("event does not match original CPI release and decision boundary")
        context = self._archive.context(event.event_date, series_ids=list(CPI_SERIES))
        context["cpi_prior_release"] = prior
        context["historical_input_proof"] = {
            "target_contract": CPI_MOM_TARGET,
            "contract_id": event.contract_id,
            "decision_at": event.event_date.isoformat(),
            "outcome_release_sha256": release.content_sha256,
            "prior_release_sha256": prior.content_sha256,
            "macro": context["historical_macro_provenance"],
        }
        return context

    def training_payload(self, fit_before: datetime) -> dict[str, Any]:
        """Prepare data only, using the serving extractor and an explicit cutoff."""
        from sibyl.domains.economics.backtest import EconomicsBacktester
        from sibyl.domains.economics.features import EconomicsFeatureExtractor

        if fit_before.tzinfo is None:
            raise ValueError("fit cutoff must include timezone")
        extractor = EconomicsFeatureExtractor()
        rows = []
        for period, release in sorted(self._releases.items()):
            year, month = period
            prior = (year - 1, 12) if month == 1 else (year, month - 1)
            if prior not in self._releases or release.published_at >= fit_before:
                continue
            event = EconomicsBacktester.generate_cpi_events([release], thresholds=[0.0])[0]
            context = self.for_event(event)
            features = extractor.extract(
                context["macro"],
                event.event_date,
                cpi_reference_period=period,
                cpi_prior_release=context["cpi_prior_release"],
            )
            vector = {name: features[name] for name in CPI_FEATURES}
            if not all(math.isfinite(value) for value in vector.values()):
                raise ValueError("incomplete CPI training vector")
            rows.append(
                {
                    "year": year,
                    "month": month,
                    "value": release.value,
                    "published_at": release.published_at.isoformat(),
                    "features": vector,
                    "proof": context["historical_input_proof"],
                }
            )
        if not rows:
            raise ValueError("no eligible training releases before cutoff")
        return {
            "version": "cpi_point_vintage_training_v1",
            "target_contract": CPI_MOM_TARGET,
            "feature_vintage": "fred_point_vintage_v1",
            "training_provenance": "bls_original_release",
            "feature_names": list(CPI_FEATURES),
            "rows": rows,
            "fit_before": fit_before.astimezone(UTC).isoformat(),
            "trained_through": max(row["published_at"] for row in rows),
            "input_sha256": hashlib.sha256(
                json.dumps(rows, sort_keys=True, allow_nan=False).encode()
            ).hexdigest(),
        }


def _main() -> None:
    import argparse
    from pathlib import Path

    from sibyl.domains.economics.data.official_releases import load_cpi_releases

    parser = argparse.ArgumentParser(description="Prepare source-validated CPI training inputs")
    parser.add_argument("--original-releases", type=Path, required=True)
    parser.add_argument("--vintage-dir", type=Path, required=True)
    parser.add_argument("--fit-before", required=True)
    args = parser.parse_args()
    history = CPIHistoricalContext(
        load_cpi_releases(args.original_releases), VintageArchive(args.vintage_dir)
    )
    print(
        json.dumps(
            history.training_payload(datetime.fromisoformat(args.fit_before)), allow_nan=False
        )
    )


if __name__ == "__main__":
    _main()
