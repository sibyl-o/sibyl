"""Regression test for the `sibyl flow crypto-train` write-trap (AD-22).

`sibyl flow crypto-train` previously defaulted `--output` to `models/crypto_v6`
— a deprecated model dir. A manual run with no `--output` silently retrained
and regenerated that dead directory (the trainer does
`output_dir.mkdir(parents=True, exist_ok=True)` and writes a full model into
it). Repointing the default at the live production dir (`models/crypto_v16b`)
would be strictly worse: a no-arg run would clobber production with an ungated
retrain whose v6-era trainer rewrites `model.json`/`features.json` but does NOT
regenerate the v16b conformal/Venn-Abers/PSI/HMM calibration suite — a
calibration-mismatched, mis-priced production model.

The fix removes the default entirely: `--output` is REQUIRED. These tests pin
that contract so a future edit cannot silently re-introduce a model-dir default.
"""

from __future__ import annotations

import inspect
from unittest.mock import patch

import pytest
import typer


def test_flow_cli_output_default_is_none() -> None:
    """The `flow` CLI command must NOT default `--output` to a model dir.

    Guards against re-introducing the write-trap (`models/crypto_v6`,
    `models/crypto_v16b`, or any other concrete dir).
    """
    from sibyl.cli import flow

    output_param = inspect.signature(flow).parameters["output"]
    # Typer wraps the default in an OptionInfo whose `.default` is the value.
    default = getattr(output_param.default, "default", output_param.default)
    assert default is None, (
        f"`flow --output` default is {default!r}; it must be None so a no-arg "
        "crypto-train run cannot silently write to a deprecated or production "
        "model dir."
    )


@pytest.mark.parametrize("missing", [None, ""])
def test_crypto_train_flow_requires_output(missing: str | None) -> None:
    """`crypto_train_flow` rejects a missing/empty output before doing anything.

    The guard runs before `_get_decorators()`, so this holds even without
    Prefect installed.
    """
    from sibyl.integrations.prefect_flows import crypto_train_flow

    with pytest.raises(ValueError, match="requires an explicit"):
        crypto_train_flow(val_year=2025, output=missing)


def _flow_impl_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = dict(
        name="crypto-train",
        assets="BTC,ETH",
        start="2020-01-01",
        val_year=2025,
        output=None,
        data_dir="data/crypto",
        staleness_days=7,
        model_dir="models/crypto_latest",
        tune=False,
        mlflow_enabled=False,
        experiment="sibyl-training",
    )
    base.update(overrides)
    return base


def test_flow_impl_crypto_train_rejects_missing_output() -> None:
    """`sibyl flow crypto-train` with no --output exits without training."""
    from sibyl.cli.trading import flow_impl

    with (
        patch("sibyl.integrations.has_prefect", return_value=True),
        patch("sibyl.integrations.prefect_flows.crypto_train_flow") as mock_train,
        pytest.raises(typer.Exit),
    ):
        flow_impl(**_flow_impl_kwargs(output=None))

    mock_train.assert_not_called()


def test_flow_impl_crypto_train_passes_explicit_output() -> None:
    """An explicit --output is forwarded verbatim to the training flow."""
    from sibyl.cli.trading import flow_impl

    with (
        patch("sibyl.integrations.has_prefect", return_value=True),
        patch(
            "sibyl.integrations.prefect_flows.crypto_train_flow",
            return_value={"accuracy": 0.8},
        ) as mock_train,
    ):
        flow_impl(**_flow_impl_kwargs(output="models/crypto_v17"))

    mock_train.assert_called_once()
    assert mock_train.call_args.kwargs["output"] == "models/crypto_v17"
