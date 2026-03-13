"""Pandas 3.0 Copy-on-Write compatibility helpers.

Pandas 3.0 enforces CoW by default, meaning chained indexing like
``df[col][mask] = val`` silently fails (writes to a temporary copy).
This module provides utilities for CoW-safe DataFrame operations.

Usage::

    from sibyl.compat.cow_guard import safe_assign, safe_fillna, cow_info

    df = safe_assign(df, "col", mask, 0.0)  # Instead of df["col"][mask] = 0.0
    df = safe_fillna(df, "col", 0.0)        # Instead of df["col"].fillna(0.0, inplace=True)
    info = cow_info()                        # Check CoW status

Reference: pandas-3.0-cow-migration [infrastructure, P2].
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CoWInfo:
    """Information about Copy-on-Write status."""

    pandas_version: str
    cow_enabled: bool
    cow_default: bool
    migration_safe: bool


def cow_info() -> CoWInfo:
    """Check current pandas CoW configuration."""
    version = pd.__version__
    major = int(version.split(".")[0])

    # pandas >= 3.0: CoW is always on
    # pandas 2.x: CoW opt-in via pd.options.mode.copy_on_write
    cow_default = major >= 3

    try:
        cow_enabled = bool(pd.options.mode.copy_on_write)
    except AttributeError:
        cow_enabled = cow_default

    return CoWInfo(
        pandas_version=version,
        cow_enabled=cow_enabled or cow_default,
        cow_default=cow_default,
        migration_safe=True,
    )


def safe_assign(
    df: pd.DataFrame,
    column: str,
    mask: pd.Series | np.ndarray | None,
    value: Any,
) -> pd.DataFrame:
    """CoW-safe conditional assignment.

    Replaces the pattern ``df[column][mask] = value`` which silently
    fails under CoW.

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame to modify.
    column : str
        Column name.
    mask : pd.Series | np.ndarray | None
        Boolean mask. None → assign to entire column.
    value : Any
        Value to assign.

    Returns
    -------
    pd.DataFrame
        The modified DataFrame (same object, mutated via .loc).
    """
    if mask is None:
        df[column] = value
    else:
        df.loc[mask, column] = value
    return df


def safe_fillna(
    df: pd.DataFrame,
    column: str,
    fill_value: Any,
) -> pd.DataFrame:
    """CoW-safe fillna (replaces inplace=True pattern).

    Instead of ``df[col].fillna(val, inplace=True)`` which is deprecated
    and broken under CoW, use ``df[col] = df[col].fillna(val)``.

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame to modify.
    column : str
        Column name.
    fill_value : Any
        Value to fill NaN with.

    Returns
    -------
    pd.DataFrame
    """
    df[column] = df[column].fillna(fill_value)
    return df


def safe_clip(
    df: pd.DataFrame,
    column: str,
    lower: float | None = None,
    upper: float | None = None,
) -> pd.DataFrame:
    """CoW-safe clip (replaces inplace clip patterns).

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame to modify.
    column : str
        Column name.
    lower : float | None
        Lower bound.
    upper : float | None
        Upper bound.

    Returns
    -------
    pd.DataFrame
    """
    df[column] = df[column].clip(lower=lower, upper=upper)
    return df


def safe_replace(
    df: pd.DataFrame,
    column: str,
    to_replace: Any,
    replacement: Any,
) -> pd.DataFrame:
    """CoW-safe replace (replaces inplace replace patterns).

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame to modify.
    column : str
        Column name.
    to_replace : Any
        Value(s) to replace.
    replacement : Any
        Replacement value(s).

    Returns
    -------
    pd.DataFrame
    """
    df[column] = df[column].replace(to_replace, replacement)
    return df


def safe_rename_columns(
    df: pd.DataFrame,
    mapping: dict[str, str],
) -> pd.DataFrame:
    """CoW-safe column rename (returns new object).

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame to modify.
    mapping : dict[str, str]
        Old name → new name mapping.

    Returns
    -------
    pd.DataFrame
    """
    return df.rename(columns=mapping)


def safe_drop_columns(
    df: pd.DataFrame,
    columns: list[str],
) -> pd.DataFrame:
    """CoW-safe column drop (returns new object).

    Parameters
    ----------
    df : pd.DataFrame
        The DataFrame.
    columns : list[str]
        Columns to drop. Missing columns are silently ignored.

    Returns
    -------
    pd.DataFrame
    """
    existing = [c for c in columns if c in df.columns]
    if not existing:
        return df
    return df.drop(columns=existing)


def ensure_copy(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure we have an independent copy (safe for mutation).

    Under CoW, `df.copy()` is cheap (lazy), but guarantees that
    subsequent mutations won't affect the original.

    Parameters
    ----------
    df : pd.DataFrame

    Returns
    -------
    pd.DataFrame
        An independent copy.
    """
    return df.copy()
