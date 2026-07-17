"""Content contracts for the Pulse Wave-0 design system (spec 2026-07-10).

These are static-file contracts, not behavior tests — the portal has no JS
test runner, so we pin the load-bearing facts: tokens exist, legacy geometry
is untouched, shared modules register the right names, and pulse.html no
longer carries private copies of the shared helpers.
"""

from pathlib import Path

import pytest

PORTAL = Path("src/sibyl/monitoring/static/portal")


@pytest.fixture
def portal_js() -> str:
    return (PORTAL / "js/portal.js").read_text()


def _read(rel: str) -> str:
    return (PORTAL / rel).read_text(encoding="utf-8")


class TestTokens:
    def test_semantic_tokens_defined(self):
        css = _read("css/portal.css")
        for token in (
            "--live: #3DD9C6",
            "--accrue: #E8A33D",
            "--warn-c: #E8713D",
            "--ink: #d0d0d8",
            "--faint: #5a6472",
            "--warn: #E8713D",
            "--breach: #E5534B",
            "--confirmed: #2BD97C",
            "--pnl-up: #2BD97C",
            "--pnl-down: #E5534B",
            "--surf: #161b22",
            "--hair: #242b34",
            "--fs-big:",
            "--fs-verdict:",
            "--fs-section:",
            "--t-fast: 120ms",
            "--t-data: 250ms",
            "--z-sticky: 100",
            "--z-modal: 400",
            "--z-toast: 500",
        ):
            assert token in css, f"missing token {token!r}"

    def test_legacy_token_names_survive(self):
        """Unmigrated pages reference --green/--red/--amber/--blue by name;
        the names must keep resolving (values re-pointed to Pulse hues)."""
        css = _read("css/portal.css")
        for name in ("--green:", "--red:", "--amber:", "--blue:"):
            assert name in css, f"legacy token {name!r} removed too early"

    def test_legacy_geometry_frozen(self):
        """Wave-0 blast-radius rule: color/type only on legacy shared
        classes — the geometry lines must stay byte-identical."""
        css = _read("css/portal.css")
        assert "padding: 1px 6px;" in css  # .badge
        assert "grid-template-rows: 32px 1fr;" in css  # .app-shell

    def test_pulse_component_classes_shared(self):
        css = _read("css/portal.css")
        for cls in (
            ".pu-hero",
            ".pu-eyebrow",
            ".pu-tile",
            ".pu-pill",
            ".pu-track",
            ".pu-big",
            ".pu-card",
            ".pu-money",
            ".pu-empty",
            ".pnl-up",
            ".pnl-down",
            ".pu-focusable",
        ):
            assert cls in css, f"missing shared class {cls}"

    def test_status_pill_states(self):
        css = _read("css/portal.css")
        for state in (
            ".pu-pill.ok",
            ".pu-pill.warn",
            ".pu-pill.fail",
            ".pu-pill.mute",
            ".pu-pill.accruing",
        ):
            assert state in css, f"missing pill state {state}"

    def test_healthy_badge_is_cyan_not_green(self):
        """Color law: a status *pill* that says healthy renders cyan.
        .badge.good re-points to --live; green stays reserved."""
        css = _read("css/portal.css")
        good = css.split(".badge.good", 1)[1].split("}", 1)[0]
        assert "--live" in good, ".badge.good must use var(--live), not green"
        # final-review regression guards: no old-palette hexes in shared widget JS,
        # and the active filter chip must not render white-on-cyan (contrast).
        lc = _read("js/widgets/line-chart.js")
        assert "#00d68f" not in lc and "#ff3d71" not in lc
        chip_active = css.split(".chip.active", 1)[1].split("}", 1)[0]
        assert "color: white" not in chip_active


class TestDomModule:
    def test_dom_js_registers_namespace(self):
        js = _read("js/widgets/dom.js")
        assert "window.SibylWidgets.dom" in js
        for fn in ("function el(", "function svgEl(", "function freshChip("):
            assert fn in js, f"dom.js missing {fn}"
        # lint-safe: builders must not use innerHTML
        assert "innerHTML" not in js

    def test_dom_js_loaded_before_spark_and_widgets(self):
        html = _read("index.html")
        i_dom = html.index("js/widgets/dom.js")
        i_spark = html.index("js/widgets/spark.js")
        i_stat = html.index("js/widgets/stat-card.js")
        assert i_dom < i_spark < i_stat


class TestSparkModule:
    def test_spark_js_registers_namespace(self):
        js = _read("js/widgets/spark.js")
        assert "window.SibylWidgets.Sparkline" in js
        assert "function sparkline(" in js and "function rail(" in js
        assert "innerHTML" not in js

    def test_spark_does_not_shadow_linechart(self):
        js = _read("js/widgets/spark.js")
        assert "SibylWidgets.Spark =" not in js  # line-chart.js owns .Spark

    def test_threshold_line_uses_breach_hue(self):
        js = _read("js/widgets/spark.js")
        assert "#E5534B" in js  # threshold dash stays breach-red


class TestShell:
    def test_pulse_migrated_set_exists(self):
        js = _read("js/portal.js")
        assert "PULSE_MIGRATED" in js
        assert '"pulse"' in js.split("PULSE_MIGRATED", 1)[1][:200]

    def test_navigate_injects_pre_pulse_chip(self):
        js = _read("js/portal.js")
        assert "pre-pulse-chip" in js

    def test_sidebar_group_labels_eyebrowed(self):
        css = _read("css/portal.css")
        # group labels adopt the eyebrow letterspacing treatment
        seg = css.split(".nav-group-label", 1)[1].split("}", 1)[0]
        assert "letter-spacing: 0.16em" in seg


class TestPulseDogfood:
    def test_pulse_no_local_builder_copies(self):
        page = _read("pages/pulse.html")
        for local in ("function el(", "function svgEl(", "function sparkline(", "function rail("):
            assert local not in page, f"pulse.html still defines local {local}"
        assert "SibylWidgets.dom" in page
        assert "SibylWidgets.Sparkline" in page
        # spec §2.1: accruing (expected immaturity) is a distinct pill state from warn
        assert '"accruing"' in page or "pu-pill accruing" in page

    def test_pulse_scoped_css_deduplicated(self):
        page = _read("pages/pulse.html")
        # the de-scoped shared classes must no longer be redefined locally
        for dup in (
            ".pu-pill {",
            ".pu-tile {",
            ".pu-hero {",
            ".pu-track {",
            ".pu-card {",
            ".pu-money {",
            ".pu-ops {",
        ):
            assert ("#pulse-root " + dup) not in page, f"duplicated shared CSS: {dup}"


class TestTopbarSplit:
    def test_topbar_splits_paper_from_real(self, portal_js: str) -> None:
        """The topbar must never render one blended NAV.

        The 2026-07-17 review: the app-shell topbar rendered a single
        total_nav_cents on all 23 pages, 18px above Pulse's "split, never
        blended" band, while the payload already carried the split.
        """
        assert "topbar-nav-sim" in portal_js
        assert "topbar-nav-real" in portal_js
        # The split fields the frontend used to throw away:
        assert "paper_day_pnl_cents" in portal_js
        assert "day_pnl_source" in portal_js

    def test_topbar_day_pnl_gated_on_source(self, portal_js: str) -> None:
        """A 'total'-sourced Day P&L may not render unqualified."""
        assert "day_pnl_source" in portal_js
        assert '"total"' in portal_js or "'total'" in portal_js

    def test_topbar_no_breakdown_renders_unknown(self, portal_js: str) -> None:
        """No breakdown ⇒ no split claim (review fix 2026-07-17).

        The WS topbar push and the /api/trading fallback carry only blended
        scalars. Treating an absent breakdown as {} computed sim=0 and
        real=total — labeling the fully blended NAV as 100% real every ~7s.
        Unknown realness must render as unknown ("—"), never as real.
        """
        assert "if (!navData.breakdown)" in portal_js
        # The guard branch writes the unknown glyph into BOTH split cells.
        branch = portal_js.split("if (!navData.breakdown)", 1)[1][:300]
        assert branch.count('"—"') >= 2, "guard must blank both sim and real"

    def test_topbar_ws_merges_cached_breakdown(self, portal_js: str) -> None:
        """The WS handler must merge push scalars over the cached full nav
        payload — never pass the breakdown-less push event bare (that would
        hit the unknown branch every ~7s and flicker the split cells)."""
        assert "_navBreakdownCache" in portal_js
        # refreshTopbar stores the full payload when it carries a breakdown:
        assert "this._navBreakdownCache = navData" in portal_js
        # WS handler spreads the cache under the fresh scalars:
        assert "...cached" in portal_js
        # and the literal bare-call form is gone (the ternary's else-branch
        # still passes the raw event when the cache is absent/expired — that
        # path is correctly caught by the no-breakdown "—" guard):
        assert "renderTopbarMoney(evt)" not in portal_js

    def test_topbar_incoherent_split_renders_unknown(self, portal_js: str) -> None:
        """Panel-review fix 2026-07-17: a stale-cache/topology-change split
        where realCents goes negative or simCents exceeds total must render
        unknown in BOTH split cells — never a negative "real"."""
        assert "splitIncoherent" in portal_js
        assert "realCents < 0 || simCents > total" in portal_js
        # The incoherent branch also suppresses the day-P&L note, which
        # otherwise implies a trustworthy split.
        assert "!splitIncoherent && navData.breakdown" in portal_js

    def test_nav_breakdown_cache_has_ttl(self, portal_js: str) -> None:
        """Panel-review fix 2026-07-17: if 60s polling fails persistently
        while the WS stays alive, _navBreakdownCache must not be merged
        forever — past NAV_BREAKDOWN_TTL_MS the WS handler falls through to
        the bare event (rendered unknown by the no-breakdown guard)."""
        assert "NAV_BREAKDOWN_TTL_MS" in portal_js
        assert "_navBreakdownCacheAt" in portal_js
        assert "this._navBreakdownCacheAt = Date.now()" in portal_js
        assert "cacheAge < NAV_BREAKDOWN_TTL_MS" in portal_js

    def test_money_guards_are_nan_proof(self, portal_js: str) -> None:
        """Panel review 2026-07-17 (Grok/Mistral): `typeof NaN === "number"`
        passes a typeof guard, and every NaN comparison is false — so a
        malformed payload could render "$NaN" on all 23 pages AND slip the
        incoherent-split guard. Money guards must use Number.isFinite, and
        the WS merge must not clobber cached scalars with non-finite pushes.
        """
        assert 'typeof total === "number"' not in portal_js
        assert 'typeof dayPnl === "number"' not in portal_js
        assert 'typeof paperPnl === "number"' not in portal_js
        assert "Number.isFinite(total)" in portal_js
        assert "Number.isFinite(dayPnl)" in portal_js
        assert "Number.isFinite(paperPnl)" in portal_js
        # The incoherent-split guard itself must trip on non-finite sums.
        assert "!Number.isFinite(total) || !Number.isFinite(simCents)" in portal_js
        # WS merge: only finite push scalars may overwrite the cached payload.
        assert "Number.isFinite(evt.total_nav_cents)" in portal_js
        assert "Number.isFinite(evt.day_pnl_cents)" in portal_js


class TestLiveHonesty:
    def test_ws_dot_does_not_claim_live(self, portal_js: str) -> None:
        """The connection dot means 'websocket up', not 'live capital'.

        2026-07-17 review RC-1: 'live' meant 5 things on one screen.
        """
        assert 'txt.textContent = live ? "connected" : "offline"' in portal_js
        assert 'txt.textContent = live ? "live" : "offline"' not in portal_js

    def test_no_bare_live_claims_on_models_or_markets(self) -> None:
        """'live' meant 5 things on one screen (review RC-1). Registry status is
        not live routing; --no-dry-run against a paper endpoint is not live."""
        models = _read("pages/models.html")
        markets = _read("pages/markets.html")
        assert '"live in trader"' not in models
        assert "registry: production (paper-routed)" in models
        assert "no-dry-run → paper endpoint" in markets

    def test_unknown_proxy_mode_stays_unknown(self) -> None:
        """The backend inits proxy_mode='unknown' and stays there when the
        systemctl probe throws — that must never render as 'dry-run'."""
        markets = _read("pages/markets.html")
        assert '"Mode: " + String(opt.proxy_mode || "unknown")' in markets

    def test_ws_dot_rule_is_not_green(self) -> None:
        """The ws-dot repaint is scoped to #ws-dot.live and must stay neutral —
        a future edit can't silently restore the green glow."""
        css = _read("css/portal.css")
        assert "#ws-dot.live" in css
        rule = css.split("#ws-dot.live", 1)[1].split("}", 1)[0]
        assert "var(--muted)" in rule
        assert "--green" not in rule and "--confirmed" not in rule


class TestDashboardHonesty:
    def test_pulse_money_band_has_three_tiers(self) -> None:
        """2026-07-17 Task 6: nav.py now splits paper: / broker-paper: /
        live:, so live_cash_cents/live_value_cents mean real capital only.
        The money band can render the precise three-tier split — replaces
        Task 4's interim 'Broker-connected NAV · mixed paper/live' hedge."""
        pulse = _read("pages/pulse.html")
        assert "Paper NAV · simulated" in pulse
        assert "Broker-paper NAV · simulated at a real broker" in pulse
        assert "Live NAV · real capital" in pulse
        assert "Live-confirmed alpha P&L" in pulse
        assert "Broker-connected NAV" not in pulse

    def test_live_money_band_has_three_tiers(self) -> None:
        """Same three-tier restoration for live.html's 'The book' card."""
        live = _read("pages/live.html")
        assert "Paper NAV · simulated" in live
        assert "Broker-paper NAV · simulated at a real broker" in live
        assert "Live NAV · real capital" in live
        assert "Live-confirmed alpha P&L" in live
        assert "Broker-connected NAV" not in live
