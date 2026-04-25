"""Tests for chat_ops.themes — Telegram message visual presets."""

from __future__ import annotations

import pytest

from sibyl.chat_ops.themes import (
    ALERT,
    BLOOMBERG,
    COMPACT,
    DEFAULT_THEME_NAME,
    DIGEST,
    HTML,
    THEMES,
    Theme,
    _md_escape,
    get_theme,
)

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_all_themes_registered(self) -> None:
        assert set(THEMES) == {"bloomberg", "alert", "digest", "compact", "html"}

    def test_default_is_bloomberg(self) -> None:
        assert DEFAULT_THEME_NAME == "bloomberg"
        assert get_theme(None) is BLOOMBERG

    def test_unknown_falls_back_to_default(self) -> None:
        # Operator passes a typo; we don't crash, we render as default.
        assert get_theme("does-not-exist") is BLOOMBERG

    def test_lookup_by_name(self) -> None:
        assert get_theme("alert") is ALERT
        assert get_theme("digest") is DIGEST
        assert get_theme("compact") is COMPACT
        assert get_theme("html") is HTML

    def test_themes_are_frozen(self) -> None:
        with pytest.raises(Exception):
            BLOOMBERG.name = "mutated"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Bloomberg theme — terminal density
# ---------------------------------------------------------------------------


class TestBloombergTheme:
    def test_parse_mode_is_markdown(self) -> None:
        assert BLOOMBERG.parse_mode == "Markdown"

    def test_header_has_arrow_prefix_and_bold(self) -> None:
        out = BLOOMBERG.header("Equity status")
        assert out.startswith("▸ ")
        assert "*Equity status*" in out

    def test_bullet_uses_indented_dot(self) -> None:
        out = BLOOMBERG.bullet("equities_v7 ARMED")
        assert out.startswith("  · ")

    def test_pill_emits_traffic_light_emoji(self) -> None:
        assert BLOOMBERG.pill("ok", "armed") == "🟢 *ARMED*"
        assert BLOOMBERG.pill("warn", "drift") == "🟡 *DRIFT*"
        assert BLOOMBERG.pill("crit", "halt") == "🔴 *HALT*"
        assert BLOOMBERG.pill("idle", "soak") == "⚪ *SOAK*"

    def test_code_wraps_in_backticks(self) -> None:
        assert BLOOMBERG.code("AAPL") == "`AAPL`"


# ---------------------------------------------------------------------------
# Alert theme — page severity, MarkdownV2 with escapes
# ---------------------------------------------------------------------------


class TestAlertTheme:
    def test_parse_mode_is_markdown_v2(self) -> None:
        assert ALERT.parse_mode == "MarkdownV2"

    def test_header_has_siren(self) -> None:
        assert ALERT.header("Risk").startswith("🚨 ")

    def test_pill_uses_alert_palette(self) -> None:
        # crit becomes 🔥 (fire), not 🔴 — Alert escalates the visual.
        assert ALERT.pill("crit", "halt").startswith("🔥")
        assert ALERT.pill("warn", "drift").startswith("⚠️")
        assert ALERT.pill("ok", "armed").startswith("✅")

    def test_inputs_are_escaped_for_markdown_v2(self) -> None:
        # MarkdownV2 reserved chars must be backslash-escaped.
        # ``.`` ``!`` ``-`` etc. would otherwise be interpreted.
        out = ALERT.header("PnL -$17.12 (warn!)")
        assert r"\-" in out
        assert r"\!" in out
        assert r"\." in out

    def test_code_span_skips_escape(self) -> None:
        # Inside backticks, `_` and `*` etc. are literal — should NOT
        # be escaped (Telegram treats code spans differently).
        assert ALERT.code("equities_v7") == "`equities_v7`"

    def test_escape_input_helper_preserves_code_spans(self) -> None:
        # Composition pattern: pre-format a code span, then sanitize the
        # surrounding free text. The backticks must survive verbatim.
        composed = f"{ALERT.code('AAPL')} drift -0.5%"
        sanitized = ALERT.escape_input(composed)
        assert "`AAPL`" in sanitized
        assert r"\-" in sanitized
        assert r"\." in sanitized

    def test_bullet_does_not_re_escape_pre_formatted_parts(self) -> None:
        # bullet() is verbatim: pre-formatted code/pill substrings flow
        # through unchanged. This is the primary composition pattern.
        composed = ALERT.bullet(f"{ALERT.code('AAPL')} ARMED")
        assert composed == "❗ `AAPL` ARMED"


# ---------------------------------------------------------------------------
# Digest theme — calm summary
# ---------------------------------------------------------------------------


class TestDigestTheme:
    def test_header_has_chart_emoji(self) -> None:
        assert DIGEST.header("Sibyl digest").startswith("📊 ")

    def test_pill_uses_calm_emoji_lowercase(self) -> None:
        # Digest doesn't shout — labels stay in original case.
        out = DIGEST.pill("ok", "healthy")
        assert "✅" in out
        assert "healthy" in out  # not uppercased
        assert "HEALTHY" not in out

    def test_bullet_is_simple_dot(self) -> None:
        assert DIGEST.bullet("3 promotions").startswith("• ")


# ---------------------------------------------------------------------------
# Compact theme — plain text fallback
# ---------------------------------------------------------------------------


class TestCompactTheme:
    def test_no_parse_mode(self) -> None:
        # Empty parse_mode → caller doesn't pass parse_mode to sendMessage.
        assert COMPACT.parse_mode == ""

    def test_header_has_no_emoji_no_markdown(self) -> None:
        out = COMPACT.header("Status")
        assert out == "Status"  # plain

    def test_pill_uses_bracket_tags(self) -> None:
        # No emoji — useful for SMS / plain-text bridges.
        assert COMPACT.pill("ok", "armed") == "[OK] armed"
        assert COMPACT.pill("crit", "halt") == "[CRIT] halt"

    def test_bullet_uses_dash(self) -> None:
        assert COMPACT.bullet("item").startswith("- ")

    def test_code_still_wraps_in_backticks(self) -> None:
        # SMS bridges typically render backticks fine; HTML clients
        # would need a separate ``html`` theme.
        assert COMPACT.code("AAPL") == "`AAPL`"


# ---------------------------------------------------------------------------
# MarkdownV2 escape helper
# ---------------------------------------------------------------------------


class TestMdEscape:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("hello", "hello"),
            ("a-b", r"a\-b"),
            ("v1.0", r"v1\.0"),
            ("warn!", r"warn\!"),
            ("(parens)", r"\(parens\)"),
            ("|pipe|", r"\|pipe\|"),
            ("*bold*", r"\*bold\*"),
        ],
    )
    def test_reserved_chars_escaped(self, raw: str, expected: str) -> None:
        assert _md_escape(raw) == expected

    def test_plain_text_passthrough(self) -> None:
        # No reserved chars → no transformation.
        assert _md_escape("PnL up 10 percent") == "PnL up 10 percent"


# ---------------------------------------------------------------------------
# Custom theme construction (extension surface)
# ---------------------------------------------------------------------------


class TestCustomTheme:
    def test_can_build_theme_dataclass(self) -> None:
        # Operators or downstream tools can assemble their own theme
        # without monkeypatching the registry.
        custom = Theme(
            name="ascii",
            parse_mode="",
            header_prefix=">> ",
            bullet_prefix="* ",
        )
        assert custom.header("Hi") == ">> Hi"
        assert custom.bullet("x") == "* x"
        # Status pill defaults still apply.
        assert custom.pill("ok", "armed") == "🟢 ARMED"


# ---------------------------------------------------------------------------
# HTML theme — for clients that prefer parse_mode=HTML
# ---------------------------------------------------------------------------


class TestHtmlTheme:
    def test_parse_mode_is_html(self) -> None:
        assert HTML.parse_mode == "HTML"

    def test_header_uses_b_tag(self) -> None:
        out = HTML.header("Status")
        assert "<b>Status</b>" in out
        # Same arrow prefix as bloomberg for visual continuity.
        assert out.startswith("▸ ")

    def test_pill_uses_b_tag(self) -> None:
        out = HTML.pill("ok", "armed")
        assert "🟢" in out
        assert "<b>ARMED</b>" in out

    def test_pill_escapes_html_chars_in_label(self) -> None:
        # `<script>` would be a real injection vector if not escaped.
        # Pill uppercases the label first, then escapes — both stages
        # required for safe rendering.
        out = HTML.pill("warn", "<script>")
        assert "<script>" not in out
        assert "&lt;SCRIPT&gt;" in out

    def test_code_uses_code_tag(self) -> None:
        # ``<code>`` is the HTML equivalent of Markdown backticks.
        assert HTML.code("AAPL") == "<code>AAPL</code>"

    def test_bullet_keeps_markdown_style_prefix(self) -> None:
        # HTML in Telegram still uses the prefix convention (no <ul>/<li>
        # — Telegram's HTML mode is intentionally limited).
        assert HTML.bullet("x").startswith("  · ")
