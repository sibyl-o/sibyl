"""The venue-scalar lexemes (#2464, r2guard): ONE table both readers of the venue's
``expiration_value`` are tested against. The readers are the R2d guard in
``docs/adr/026-r2-weather.sql`` and ``determination_store.venue_realized_value``. They
read by one bounded grammar, an unpadded finite decimal or scientific number:

    ^[+-]?([0-9]{1,30}(\\.[0-9]{0,30})?|\\.[0-9]{1,30})([eE][+-]?[0-9]{1,2})?$

So they must accept and refuse exactly the same strings. Each bound appears AT it
(ACCEPT) and one past it (REJECT). Each LOWER bound appears too: an empty mantissa or
exponent is refused, and accepting one would make the SQL's cast error
(r2guard round 2)."""

from __future__ import annotations

ACCEPT: list[str] = [
    ".5", "84.", "+5", "-3", "1e3", "1e+3", "70.00", "1E3", "1E5", "1E+5",
    # each upper bound AT it: 30 digits each side of the point, a 2-digit exponent
    "1" * 30, "0." + "1" * 30, "." + "1" * 30, "1e99", "1e-99",
]  # fmt: skip

REJECT: list[str] = [
    # PostgreSQL's (and Python's) wider grammar: padding, NaN, Infinity, separators
    " 70", "70 ", "NaN", "Infinity", "-Infinity", "1,000", "1_000", "No",
    # a trailing newline: PostgreSQL's $ is absolute; Python's is not, hence fullmatch
    "70\n", "70\r\n",
    # each upper bound one PAST it, and the overflows it exists for
    "1" * 31, "0." + "1" * 31, "." + "1" * 31, "1e100", "1e400", "1e131072",
    # each LOWER bound: an empty exponent, an empty mantissa
    "1e", "1e+", "1e-", "1E", "+", "-", ".", "+.", "e5",
]  # fmt: skip
