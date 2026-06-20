"""Phase F-UX-C portal polish tests.

Verify the visual polish layer (decay-flash, conditional formatting,
density refinements, empty/error states, latency overlay) is wired up:

- New CSS components exist and are imported from portal.css.
- New JS helpers exist and are referenced from index.html.
- Per-page wiring uses `flashIfChanged` / `applyPnLClass` at least once.

These are static-asset assertions (file existence + grep) — there is no
JS test framework in this project.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PORTAL_DIR = (
    Path(__file__).resolve().parents[3] / "src" / "sibyl" / "monitoring" / "static" / "portal"
)


@pytest.fixture(scope="module")
def portal_root() -> Path:
    if not PORTAL_DIR.exists():
        pytest.skip(f"Portal static dir not found: {PORTAL_DIR}")
    return PORTAL_DIR


# ─────────────────────────────────────────────────────────────────────
# CSS components exist
# ─────────────────────────────────────────────────────────────────────


class TestCSSComponentFiles:
    @pytest.mark.parametrize(
        "name",
        [
            "decay_flash.css",
            "conditional_formatting.css",
            "density.css",
            "empty_states.css",
            "latency_overlay.css",
        ],
    )
    def test_component_file_exists(self, portal_root: Path, name: str) -> None:
        path = portal_root / "css" / "components" / name
        assert path.exists(), f"missing component CSS: {path}"
        text = path.read_text()
        # Sanity: non-empty and contains at least one selector or @keyframes.
        assert len(text) > 50, f"{name} appears stub-empty"
        assert "{" in text, f"{name} has no CSS rules"


class TestCSSImports:
    def test_portal_css_imports_components(self, portal_root: Path) -> None:
        # W3-T1 ORIGIN-05: @import statements were moved from portal.css to
        # explicit <link> tags in index.html so browsers can fetch all component
        # sheets in parallel over HTTP/2 (parse-then-discover waterfall removed).
        # This test now checks index.html instead of portal.css.
        index_html = (portal_root / "index.html").read_text()
        expected = [
            "components/decay_flash.css",
            "components/conditional_formatting.css",
            "components/density.css",
            "components/empty_states.css",
            "components/latency_overlay.css",
        ]
        for path in expected:
            assert path in index_html, (
                f"index.html missing <link> for {path} "
                "(W3-T1 ORIGIN-05: component CSS loaded as parallel <link> tags)"
            )


# ─────────────────────────────────────────────────────────────────────
# JS helper files exist + referenced from index.html
# ─────────────────────────────────────────────────────────────────────


class TestJSHelperFiles:
    @pytest.mark.parametrize(
        "name,expected_symbol",
        [
            ("decay_flash.js", "flashIfChanged"),
            ("conditional_formatting.js", "applyPnLClass"),
        ],
    )
    def test_js_helper_exists_and_exposes_symbol(
        self, portal_root: Path, name: str, expected_symbol: str
    ) -> None:
        path = portal_root / "js" / name
        assert path.exists(), f"missing JS helper: {path}"
        text = path.read_text()
        assert expected_symbol in text, f"{name} does not expose {expected_symbol}"


class TestIndexScriptTags:
    def test_index_html_includes_decay_flash(self, portal_root: Path) -> None:
        index_html = (portal_root / "index.html").read_text()
        assert "/static/js/decay_flash.js" in index_html, (
            "index.html missing <script src=/static/js/decay_flash.js>"
        )

    def test_index_html_includes_conditional_formatting(self, portal_root: Path) -> None:
        index_html = (portal_root / "index.html").read_text()
        assert "/static/js/conditional_formatting.js" in index_html, (
            "index.html missing <script src=/static/js/conditional_formatting.js>"
        )


# ─────────────────────────────────────────────────────────────────────
# Wiring — at least one page or shell uses the helpers
# ─────────────────────────────────────────────────────────────────────


class TestWiring:
    def _all_text(self, portal_root: Path) -> str:
        """Concatenate portal.js + every page fragment for grep checks."""
        chunks: list[str] = []
        chunks.append((portal_root / "js" / "portal.js").read_text())
        for page in (portal_root / "pages").glob("*.html"):
            chunks.append(page.read_text())
        return "\n".join(chunks)

    def test_flash_if_changed_referenced(self, portal_root: Path) -> None:
        text = self._all_text(portal_root)
        assert "flashIfChanged" in text, (
            "Expected at least one reference to flashIfChanged in portal.js or a page fragment"
        )

    def test_apply_pnl_class_referenced(self, portal_root: Path) -> None:
        text = self._all_text(portal_root)
        assert "applyPnLClass" in text, (
            "Expected at least one reference to applyPnLClass in portal.js or a page fragment"
        )

    def test_dev_mode_toggle_present(self, portal_root: Path) -> None:
        portal_js = (portal_root / "js" / "portal.js").read_text()
        # `?` keypress toggles dev-mode latency overlay.
        assert "dev-mode" in portal_js or "toggleDevMode" in portal_js


# ─────────────────────────────────────────────────────────────────────
# Sanity: CSS classes referenced in helpers actually exist
# ─────────────────────────────────────────────────────────────────────


class TestClassesDefined:
    def test_pnl_classes_defined(self, portal_root: Path) -> None:
        css = (portal_root / "css" / "components" / "conditional_formatting.css").read_text()
        for cls in [
            "pnl-strong-positive",
            "pnl-positive",
            "pnl-flat",
            "pnl-negative",
            "pnl-strong-negative",
        ]:
            assert f".{cls}" in css, f"missing CSS class .{cls}"

    def test_risk_classes_defined(self, portal_root: Path) -> None:
        css = (portal_root / "css" / "components" / "conditional_formatting.css").read_text()
        for cls in [
            "risk-cell--ok",
            "risk-cell--warning",
            "risk-cell--critical",
            "risk-cell--breached",
        ]:
            assert f".{cls}" in css, f"missing CSS class .{cls}"

    def test_flash_keyframes_defined(self, portal_root: Path) -> None:
        css = (portal_root / "css" / "components" / "decay_flash.css").read_text()
        assert "@keyframes flash-up" in css
        assert "@keyframes flash-down" in css
        assert ".flash-up" in css
        assert ".flash-down" in css

    def test_empty_state_classes_defined(self, portal_root: Path) -> None:
        css = (portal_root / "css" / "components" / "empty_states.css").read_text()
        assert ".empty-state" in css
        assert ".error-state" in css
        assert ".btn-retry" in css

    def test_latency_overlay_classes_defined(self, portal_root: Path) -> None:
        css = (portal_root / "css" / "components" / "latency_overlay.css").read_text()
        assert ".latency-badge" in css
        assert ".fast" in css
        assert ".mid" in css
        assert ".slow" in css
        assert "body.dev-mode" in css
