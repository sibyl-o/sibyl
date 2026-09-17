"""Run only base-R data preparation, never Stan training or artifact promotion."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from sibyl.domains.economics.data.official_releases import parse_cpi_release

ROOT = Path(__file__).resolve().parents[4]
TRAIN_DIR = ROOT / "src/sibyl/domains/economics/bayesian"


def _dataset(path, offset_hours=0):
    rows = []
    for month, name, pub_month, pub_name, day, value in [
        (5, "MAY", 6, "June", 11, 0.1),
        (6, "JUNE", 7, "July", 15, 0.3),
        (7, "JULY", 8, "August", 12, 0.2),
    ]:
        html = f"""<pre>8:30 a.m. (ET) {pub_name} {day}, 2025
        CONSUMER PRICE INDEX - {name} 2025
        The Consumer Price Index for All Urban Consumers (CPI-U) increased {value:.1f} percent
        on a seasonally adjusted basis in {name.title()}.</pre>"""
        release = parse_cpi_release(
            html,
            f"https://www.bls.gov/news.release/archives/cpi_{pub_month:02d}{day:02d}2025.htm",
            2025,
            month,
        )
        row = asdict(release)
        row["published_at"] = release.published_at.astimezone(
            timezone(timedelta(hours=offset_hours))
        ).isoformat()
        rows.append(row)
    path.write_text(json.dumps(rows))


@pytest.mark.parametrize("offset_hours", [0, 14])
def test_r_preparation_uses_original_monthly_targets_and_exact_prior_period(tmp_path, offset_hours):
    rscript = shutil.which("Rscript")
    if not rscript:
        pytest.skip("Rscript unavailable; original-release Python tests still run")
    dataset = tmp_path / "original.json"
    _dataset(dataset, offset_hours)
    script = tmp_path / "prepare.R"
    helper = TRAIN_DIR / "cpi_original_releases.R"
    script.write_text(f"""source({json.dumps(str(helper))})
rows <- load_cpi_original_releases({json.dumps(str(dataset))})
prepared <- prepare_cpi_targets(rows)
stopifnot(identical(prepared$value, c(0.3, 0.2)))
stopifnot(identical(prepared$prior_cpi_mom, c(0.1, 0.3)))
stopifnot(all(prepared$feature_date < as.Date(prepared$published_at)))
stopifnot(identical(prepared$feature_date, as.Date(c("2025-07-14", "2025-08-11"))))
# Removing the reference predecessor cannot create a multi-month lag feature.
stopifnot(nrow(prepare_cpi_targets(rows[c(1, 3), ])) == 0)
cat("original-targets-ok\\n")
""")
    env = {**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "false", "SIBYL_PYTHON": sys.executable}
    result = subprocess.run(
        [rscript, "--vanilla", str(script)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "original-targets-ok" in result.stdout


def test_r_trainer_requires_original_records_before_loading_stan():
    rscript = shutil.which("Rscript")
    if not rscript:
        pytest.skip("Rscript unavailable; original-release Python tests still run")
    result = subprocess.run(
        [rscript, "--vanilla", str(TRAIN_DIR / "train_economics_cpi.R")],
        cwd=ROOT,
        env={**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "false"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "--original-releases is required" in result.stderr
    assert "Compiling Stan" not in result.stdout


def test_r_preparation_consumes_validated_per_release_vintages(tmp_path):
    from datetime import UTC, date, datetime

    from sibyl.domains.economics.data.vintage_archive import (
        VintageArchive,
        make_capture,
        request_parameters,
    )
    from sibyl.domains.economics.historical_context import CPI_SERIES

    rscript = shutil.which("Rscript")
    if not rscript:
        pytest.skip("Rscript unavailable")
    dataset = tmp_path / "original.json"
    _dataset(dataset)
    archive = VintageArchive(tmp_path / "vintages")
    for vintage in (date(2025, 7, 14), date(2025, 8, 11)):
        for series in CPI_SERIES:
            raw = json.dumps(
                {
                    "realtime_start": str(vintage),
                    "realtime_end": str(vintage),
                    "units": "lin",
                    "output_type": 1,
                    "count": 1,
                    "offset": 0,
                    "observations": [
                        {
                            "date": str(vintage),
                            "value": "3.5",
                            "realtime_start": str(vintage),
                            "realtime_end": str(vintage),
                        }
                    ],
                }
            ).encode()
            archive.store(
                make_capture(
                    request_parameters(series, vintage),
                    raw,
                    captured_at=datetime(2026, 9, 17, tzinfo=UTC),
                )
            )
    script = tmp_path / "prepare-vintages.R"
    script.write_text(f"""source({json.dumps(str(TRAIN_DIR / "cpi_original_releases.R"))})
data <- load_cpi_vintage_training({json.dumps(str(dataset))},
    {json.dumps(str(archive.directory))}, "2025-09-01T00:00:00+00:00", min_observations=2)
stopifnot(data$N == 2, data$P == 6)
stopifnot(abs(data$X_means["prior_cpi_mom"] - 0.2) < 1e-12)
stopifnot(abs(data$y_mean - 0.25) < 1e-12)
stopifnot(data$trained_through == "2025-08-12T12:30:00+00:00")
stopifnot(data$feature_vintage == "fred_point_vintage_v1")
stopifnot(nchar(data$training_input_sha256) == 64)
cat("vintage-inputs-ok\\n")
""")
    result = subprocess.run(
        [rscript, "--vanilla", str(script)],
        cwd=ROOT,
        env={
            **os.environ,
            "RENV_CONFIG_AUTOLOADER_ENABLED": "false",
            "SIBYL_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "vintage-inputs-ok" in result.stdout
