"""ADR-026 R4 for weather. Its tests drive the settle path (the scorer, the settler), so
they live here rather than under tests/unit/reality, whose runtime tripwire (#2425)
forbids sibyl.reality's own tests to load sibyl.research or sibyl.learning.

R4's runtime xfail check (``r4_xfail``) is registered for this directory; it acts only on
the R4 files' items (``r4_xfail.R4_PATHS``)."""

from unit.r4 import r4_xfail

pytest_runtest_makereport = r4_xfail.pytest_runtest_makereport
