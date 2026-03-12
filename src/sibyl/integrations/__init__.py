"""Optional integrations: MLflow, DuckDB, Prefect.

All integrations are opt-in via optional dependency groups:
    uv pip install 'sibyl[mlflow]'
    uv pip install 'sibyl[duckdb]'
    uv pip install 'sibyl[prefect]'
    uv pip install 'sibyl[integrations]'  # all three
"""

from __future__ import annotations


def has_mlflow() -> bool:
    """Check if MLflow is installed."""
    try:
        import mlflow  # noqa: F401

        return True
    except ImportError:
        return False


def has_duckdb() -> bool:
    """Check if DuckDB is installed."""
    try:
        import duckdb  # noqa: F401

        return True
    except ImportError:
        return False


def has_prefect() -> bool:
    """Check if Prefect is installed."""
    try:
        import prefect  # noqa: F401

        return True
    except ImportError:
        return False
