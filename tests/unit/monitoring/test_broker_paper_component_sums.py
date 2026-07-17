"""Component sums must include the broker-paper tier (Task 6 review fixes).

Task 6 split the ledger into three realness tiers (paper: / broker-paper: /
live:), which narrowed what ``live_cash_cents``/``live_value_cents`` mean.
Review found the same bug class in three places: component sums that were
written against the two-tier world and never learned the new broker-paper
term, so they silently undercount by ~$99.7k while the totals next to them
are whole-book. These are source-text pins (no JS runner; the route math is
a one-expression fallback) so the term can't be dropped in a refactor.
"""

from pathlib import Path

ROUTES = Path("src/sibyl/monitoring/portal_routes.py")
LIVE_PAGE = Path("src/sibyl/monitoring/static/portal/pages/live.html")


def test_curve_pedestal_includes_broker_paper() -> None:
    """The reconstructed-curve pedestal must sum ALL ledger money.

    ``_read_portfolio_nav``'s fallback (``curve_source: "reconstructed"``)
    holds the non-paper book as a flat pedestal under the paper curve. With
    only live_* it disagrees with the same payload's total_nav_cents by the
    broker-paper amount.
    """
    src = ROUTES.read_text(encoding="utf-8")
    assert "snap.broker_paper_cash_cents" in src
    assert "snap.broker_paper_value_cents" in src
    # The pedestal expression itself carries all four ledger terms.
    start = src.index("ledger_offset = (")
    expr = src[start : src.index(")", start)]
    for term in (
        "snap.live_cash_cents",
        "snap.live_value_cents",
        "snap.broker_paper_cash_cents",
        "snap.broker_paper_value_cents",
    ):
        assert term in expr, f"curve pedestal lost the {term} term"


def test_live_hero_caption_includes_broker_paper() -> None:
    """The hero caption's components must account for the hero total.

    renderStats threads brokerPaperCents into the tile band; the hero's
    capBits (paper · bpaper · live · realized) must carry the same term or
    the caption omits money sitting inside the displayed NAV.
    """
    page = LIVE_PAGE.read_text(encoding="utf-8")
    assert "_verdict.brokerPaperCents = brokerPaperCents;" in page
    assert 'capBits.push("bpaper " + fmtUSDc(_verdict.brokerPaperCents))' in page
