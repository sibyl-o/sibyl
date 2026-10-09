"""The reconcile verdict must be a conservative conjunction over ALL rows.

2026-07-10 flagged an OLDEST-row false alarm ("reconciled 35d ago · STALE").
The fix switched to the NEWEST row, which inverted it into a false ALL-CLEAR:
"0 · CLEAN · ledger matches all brokers" while 44/75 rows ($57,292.06) had not
been compared in 1-41.2 days. For a reconciliation verdict a false all-clear is
far worse than a false alarm, so CLEAN requires EVERY row to be fresh.
"""

import json
import math
import pathlib
import shutil
import subprocess
from datetime import UTC, datetime
from typing import Any

import pytest


def _js() -> str:
    return pathlib.Path("src/sibyl/monitoring/static/portal/pages/positions.html").read_text()


def test_verdict_is_not_derived_from_a_single_row() -> None:
    js = _js()
    assert "reconcileVerdict" in js
    # The distribution, not a representative:
    assert "staleValueCents" in js
    assert "maxAgeDays" in js


def test_clean_requires_every_row_fresh() -> None:
    js = _js()
    # CLEAN must be gated on a zero stale count, never on a newest timestamp.
    assert "stale === 0" in js or "stale == 0" in js


def test_stale_rows_render_their_count_and_value() -> None:
    js = _js()
    assert "NOT COMPARED" in js
    assert "unverified" in js


def test_verdict_fixtures_cover_the_distribution() -> None:
    """The panel was unanimous: any aggregation change needs all-fresh /
    all-stale / mixed / single-outlier / empty fixtures — the reducer must
    handle never-compared (Infinity age) and empty (no rows ⇒ STALE)."""
    js = _js()
    for marker in ("Infinity", "list.length === 0"):
        assert marker in js, f"missing {marker} — never-compared/empty unhandled"


def test_stale_drift_cell_never_prints_zero() -> None:
    """A `0` in a stale row's DRIFT cell asserts a comparison that never
    happened. Stale/never-compared rows must render an unknown glyph with
    a not-compared title instead."""
    js = _js()
    assert "not compared since" in js


# ── executed fixtures (review fast-follow, 2026-07-17) ─────────────────
#
# The pins above are source-text substrings — a regression that flips
# `ageDays <= thresholdDays` to `<`, swaps the stale/current branches, or
# accumulates staleValueCents from the wrong bucket keeps every pin intact.
# That is exactly the min/max-swap bug class Task 7 exists to kill, so the
# panel's five fixture classes are ALSO executed for real: the function
# bodies are extracted from positions.html and run under node, and the
# assertions are on the RETURNED objects.

_NODE = shutil.which("node")

# Deterministic clock: 2026-07-17T12:00:00Z, threshold 1 day.
_NOW_MS = int(datetime(2026, 7, 17, 12, 0, 0, tzinfo=UTC).timestamp() * 1000)


def _extract_js_function(src: str, name: str) -> str:
    """Cut `function <name>(...) {...}` out of the page via brace counting
    (regex-on-braces is not robust against nested blocks)."""
    start = src.index(f"function {name}")
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError(f"unbalanced braces extracting {name}")


def _run_verdict(rows: list[dict[str, Any]], threshold_days: float = 1.0) -> dict[str, Any]:
    """Execute the page's real reconcileVerdict under node; return its output.

    Infinity is not JSON-serializable — the replacer stringifies it and the
    Python side maps it back to math.inf.
    """
    html = _js()
    script = "\n".join(
        [
            _extract_js_function(html, "rowAgeDays"),
            _extract_js_function(html, "reconcileVerdict"),
            f"const rows = {json.dumps(rows)};",
            f"const out = reconcileVerdict(rows, {_NOW_MS}, {threshold_days});",
            'console.log(JSON.stringify(out, (k, v) => v === Infinity ? "Infinity" : v));',
        ]
    )
    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell, our own script
        [str(_NODE), "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    out: dict[str, Any] = json.loads(proc.stdout)
    if out.get("maxAgeDays") == "Infinity":
        out["maxAgeDays"] = math.inf
    return out


def _row(ts: str | None, mv: int | None = 0) -> dict[str, Any]:
    return {"broker_reconciled_ts": ts, "market_value_cents": mv}


@pytest.mark.skipif(_NODE is None, reason="node not available — executed fixtures skipped")
class TestExecutedFixtures:
    def test_all_fresh_is_clean(self) -> None:
        out = _run_verdict([_row("2026-07-17T06:00:00Z"), _row("2026-07-16T13:00:00Z")])
        assert out["verdict"] == "CLEAN"
        assert out["current"] == 2
        assert out["stale"] == 0
        assert out["staleValueCents"] == 0

    def test_age_exactly_at_threshold_counts_current(self) -> None:
        """<= vs < boundary — the swapped-comparison class the pins miss.
        A row exactly 24h old at a 1-day threshold is FRESH."""
        out = _run_verdict([_row("2026-07-16T12:00:00Z")])
        assert out["verdict"] == "CLEAN"
        assert out["current"] == 1
        assert out["stale"] == 0

    def test_all_stale_is_stale(self) -> None:
        # One row has a null market value — it must contribute 0, not NaN.
        out = _run_verdict([_row("2026-07-14T12:00:00Z", 2000), _row("2026-07-07T12:00:00Z", None)])
        assert out["verdict"] == "STALE"
        assert out["current"] == 0
        assert out["stale"] == 2
        assert out["staleValueCents"] == 2000
        assert out["maxAgeDays"] == pytest.approx(10.0)

    def test_mixed_is_partial_with_exact_distribution(self) -> None:
        # The fresh row carries a big value — it must NOT leak into
        # staleValueCents (accumulate-from-the-wrong-bucket regression).
        out = _run_verdict(
            [
                _row("2026-07-17T00:00:00Z", 99_999),
                _row("2026-07-15T12:00:00Z", 1000),
                _row("2026-07-12T12:00:00Z", 2500),
            ]
        )
        assert out["verdict"] == "PARTIAL"
        assert out["total"] == 3
        assert out["current"] == 1
        assert out["stale"] == 2
        assert out["staleValueCents"] == 3500
        assert out["maxAgeDays"] == pytest.approx(5.0)

    def test_never_compared_and_unparseable_are_stale(self) -> None:
        """Unknown freshness is not freshness: null ts and garbage ts are
        both stale, and maxAgeDays reports Infinity."""
        out = _run_verdict([_row(None, 700), _row("not-a-date", 300)])
        assert out["verdict"] == "STALE"
        assert out["stale"] == 2
        assert out["staleValueCents"] == 1000
        assert out["maxAgeDays"] == math.inf

    def test_empty_is_stale_never_clean(self) -> None:
        """No rows ⇒ nothing verified ⇒ default not-clean."""
        out = _run_verdict([])
        assert out["verdict"] == "STALE"
        assert out["total"] == 0
        assert out["current"] == 0
        assert out["stale"] == 0

    def test_a_stale_long_and_a_stale_short_never_net_toward_zero(self) -> None:
        """#2509 round 1 (Gemini): market_value_cents is side-signed since #2509, so the
        'unverified' figure sums magnitudes: a stale +10,000c long and a stale -10,000c
        short are 20,000c unverified, not 0. A fresh short stays out of it."""
        out = _run_verdict(
            [
                _row("2026-07-14T12:00:00Z", 10_000),
                _row("2026-07-14T12:00:00Z", -10_000),
                _row("2026-07-17T06:00:00Z", -99_999),
            ]
        )
        assert out["stale"] == 2
        assert out["staleValueCents"] == 20_000


def _run_absent_text(net: int | None, gross: int | None) -> str:
    """Execute the page's real absentValueText under node, with a plain formatter."""
    script = "\n".join(
        [
            _extract_js_function(_js(), "absentValueText"),
            "const fmt = (c) => '$' + (c / 100).toFixed(2);",
            f"console.log(absentValueText({json.dumps(net)}, {json.dumps(gross)}, fmt));",
        ]
    )
    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell, our own script
        [str(_NODE), "-e", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    return proc.stdout.strip()


@pytest.mark.skipif(_NODE is None, reason="node not available — executed fixtures skipped")
@pytest.mark.parametrize(
    ("net", "gross", "text"),
    [
        (344_280, 344_280, "$3442.80"),  # all long: the net is the gross
        (344_280 - 17_900, 344_280 + 17_900, "$3263.80 net, $3621.80 gross"),
        (-17_900, 17_900, "$-179.00"),  # all short: the sign says it
        (None, None, "$0.00"),
        (5, None, "$0.05"),  # a route without the gross field: the net alone
    ],
)
def test_the_absent_value_shows_the_gross_beside_the_deliberate_net(net, gross, text) -> None:
    """#2509 round 1: the route's absent value is a deliberate NET (a short ghost is a
    liability at its last mark); where a long and a short net down, the gross is shown
    too, so an absent long and short never read as nearly nothing."""
    assert _run_absent_text(net, gross) == text


def test_the_absent_label_reads_the_net_and_the_gross() -> None:
    js = _js()
    assert "summary.absent_at_broker_gross_value_cents" in js
    assert "absentValueText(" in js.split("function absentValueText", 1)[1]


def test_rows_absent_at_broker_have_their_own_pill_ahead_of_not_compared() -> None:
    """#2508: the hero says 'N absent at broker' from the route's summary, and ranks
    it above NOT COMPARED (an absent row is known wrong, not merely unverified)."""
    js = _js()
    assert "summary.n_absent_at_broker" in js
    assert '" ABSENT AT BROKER"' in js
    assert "summary.absent_at_broker_value_cents" in js
    assert js.index('" ABSENT AT BROKER"') < js.index('" NOT COMPARED"')


def test_a_refused_empty_snapshot_has_its_own_pill_and_never_says_not_held() -> None:
    """#2508 fold: 'broker returned 0 positions; close refused', ranked above the absent
    pill, so a refused empty answer never renders as 'not held by the broker'."""
    js = _js()
    assert "summary.n_refused_empty_snapshot" in js
    assert '"BROKER RETURNED 0 POSITIONS"' in js
    assert "broker returned 0 positions; close refused" in js
    assert js.index('"BROKER RETURNED 0 POSITIONS"') < js.index('" ABSENT AT BROKER"')
    # the label chain tests the refused case before the absent text
    assert js.index("broker returned 0 positions; close refused") < js.index(
        "at last mark, not held by the broker"
    )
