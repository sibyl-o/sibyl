"""``sibyl.__version__`` must track the installed distribution metadata.

It was hardcoded ``"0.1.0"`` in ``src/sibyl/__init__.py`` and silently went
stale — ``sibyl version`` printed ``sibyl 0.1.0`` through the whole v0.2/0.3/0.4
release line because the literal was never bumped alongside pyproject. Deriving
``__version__`` from ``importlib.metadata`` makes pyproject the single source of
truth so it can never drift again.
"""

from __future__ import annotations

from importlib.metadata import version as _dist_version

import sibyl


def test_version_matches_distribution_metadata() -> None:
    assert sibyl.__version__ == _dist_version("sibyl")


def test_version_is_not_the_stale_placeholder() -> None:
    # Regression guard for the hardcoded "0.1.0" that lagged the real release.
    assert sibyl.__version__ != "0.1.0"
    assert sibyl.__version__[:1].isdigit()
