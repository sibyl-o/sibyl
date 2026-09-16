"""Research training receipts and fresh-bundle publication, never target admission.

Supplied rows are reproducible inputs, not verified final reports or original
forecast vintages. This module cannot emit ``weather_target_basis.json``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


def require_fresh_output(path: Path) -> None:
    """Never mix a new fit with an existing model, posterior or attestation."""
    if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
        raise ValueError(f"Weather training requires a fresh or empty output directory: {path}")


@contextmanager
def fresh_artifact_directory(path: Path) -> Iterator[Path]:
    """Stage a complete bundle; failed fitting/writes leave the destination alone."""
    require_fresh_output(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{path.name}-training-", dir=path.parent) as tmp:
        staged = Path(tmp) / "bundle"
        staged.mkdir()
        yield staged
        require_fresh_output(path)
        # A concurrent completed bundle is nonempty, so rename also refuses it.
        staged.rename(path)


def valid_temperature_observations(observations: list[dict]) -> list[dict]:
    """Require finite binary-label inputs and explicit dates; skip missing pairs."""
    required = ("forecast_high_f", "forecast_low_f", "observed_high_f", "observed_low_f")
    valid = []
    for obs in observations:
        if any(obs.get(name) is None for name in required):
            continue
        for name in (*required, "observed_precip_in", "observed_snowfall_in"):
            value = obs.get(name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"Weather training requires finite numeric {name}")
        target = obs.get("target_date")
        if not isinstance(target, str) or date.fromisoformat(target).isoformat() != target:
            raise ValueError("Weather training requires ISO target dates")
        if not isinstance(obs.get("city"), str) or not obs["city"].strip():
            raise ValueError("Weather training requires a city for every observation")
        valid.append(dict(obs))
    # Fail before fitting if supplied rows cannot be retained exactly as JSON.
    json.dumps(valid, sort_keys=True, allow_nan=False)
    return sorted(valid, key=lambda obs: (obs["target_date"], obs["city"]))


def write_training_receipt(
    output: Path,
    observations: list[dict],
    *,
    partitions: dict[str, list[str]],
    metric_role: str,
) -> dict[str, Any]:
    """Record supplied inputs and resulting bytes without certifying their source."""
    raw = json.dumps(observations, sort_keys=True, indent=2, allow_nan=False).encode()
    (output / "training_observations.json").write_bytes(raw)
    receipt: dict[str, Any] = {
        "version": "weather_research_training_v1",
        "compact_target_eligible": False,
        "forecast_vintage_verified": False,
        "label_product_verified": False,
        "target_semantics": "synthetic_strict_exceedance_of_supplied_observation",
        "metric_role": metric_role,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "input_rows": len(observations),
        "observation_sources": sorted(
            {str(o.get("observation_source", "unverified")) for o in observations}
        ),
        "date_partitions": partitions,
        "artifact_sha256": {
            str(p.relative_to(output)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(output.rglob("*"))
            if p.is_file()
        },
    }
    (output / "training_receipt.json").write_text(json.dumps(receipt, indent=2))
    return receipt
