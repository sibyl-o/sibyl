"""Tests for the research digest parsing, conversion, and dedup module."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from sibyl.research.digest import (
    DigestItem,
    _file_specificity_score,
    _infer_domains,
    check_duplicates,
    digest_to_registry_entry,
    effort_to_enum,
    format_digest_item,
    infer_category,
    parse_digest_markdown,
    slugify,
    tier_to_ev_impact,
    tier_to_priority,
)

# ---------------------------------------------------------------------------
# slugify tests
# ---------------------------------------------------------------------------


class TestSlugify:
    def test_basic(self):
        assert slugify("VRP Regime Conditioning") == "vrp-regime-conditioning"

    def test_special_chars(self):
        result = slugify("Delta-Hedging P&L Decomposition (Ahmad-Wilmott)")
        assert result == "delta-hedging-pl-decomposition"

    def test_plus_sign(self):
        assert (
            slugify("Foo + Bar Baz") == "foo--bar-baz" or slugify("Foo + Bar Baz") == "foo-bar-baz"
        )
        # After stripping non-alphanum: "Foo  Bar Baz" -> "foo--bar-baz" -> "foo-bar-baz"
        assert slugify("Foo + Bar Baz") == "foo-bar-baz"

    def test_collapse_hyphens(self):
        assert slugify("foo--bar") == "foo-bar"
        assert slugify("a---b----c") == "a-b-c"

    def test_trailing_parens_stripped(self):
        assert slugify("Hello World (v2)") == "hello-world"

    def test_already_kebab(self):
        assert slugify("simple-item") == "simple-item"

    def test_numbers_preserved(self):
        assert slugify("Phase 2 Kelly Sizing") == "phase-2-kelly-sizing"


# ---------------------------------------------------------------------------
# parse_digest_markdown tests
# ---------------------------------------------------------------------------

_SAMPLE_DIGEST = textwrap.dedent("""\
    # Unified Research Digest

    ## Category 1: Volatility Risk Premium (VRP)

    ### 1.1 VRP Regime Conditioning by VIX Level [Tier 1]
    **Sources**: Elite Trader #1, Seeking Alpha #7
    **Finding**: VRP segments by VIX regime.
    **Action**: Add VIX-regime-conditional thresholds.
    **Files**: `src/sibyl/trading/vrp_harvest.py`, `scripts/paper_vrp.py`
    **Effort**: ~2 hrs

    ### 1.2 VRP Sign Convention Audit [Tier 1]
    **Sources**: Quant SE #2
    **Finding**: Canonical VRP = RV^2 - IV^2.
    **Action**: Audit paper_vrp.py sign convention.
    **Files**: `src/sibyl/trading/vrp_harvest.py`
    **Effort**: ~1.5 hrs

    ---

    ## Category 2: Regime Detection

    ### 2.1 Hurst Exponent Regime Detection [Tier 2]
    **Sources**: Ernie Chan #1
    **Finding**: H via log-log variance regression.
    **Action**: Add HurstRegimeDetector.
    **Files**: `src/sibyl/learning/regime_detector.py`,
    `src/sibyl/domains/crypto/feature_extractor.py`
    **Effort**: ~2 hrs
""")


class TestParseDigestMarkdown:
    def test_parse_sample(self, tmp_path: Path):
        md = tmp_path / "digest.md"
        md.write_text(_SAMPLE_DIGEST)
        items = parse_digest_markdown(md)
        assert len(items) == 3

    def test_item_fields(self, tmp_path: Path):
        md = tmp_path / "digest.md"
        md.write_text(_SAMPLE_DIGEST)
        items = parse_digest_markdown(md)

        first = items[0]
        assert first.number == "1.1"
        assert first.title == "VRP Regime Conditioning by VIX Level"
        assert first.tier == 1
        assert "Elite Trader" in first.sources
        assert first.finding.startswith("VRP segments")
        assert first.action.startswith("Add VIX")
        assert len(first.files) == 2
        assert first.files[0] == "src/sibyl/trading/vrp_harvest.py"
        assert first.effort == "~2 hrs"
        assert first.section == "Volatility Risk Premium"

    def test_section_tracking(self, tmp_path: Path):
        md = tmp_path / "digest.md"
        md.write_text(_SAMPLE_DIGEST)
        items = parse_digest_markdown(md)

        assert items[0].section == "Volatility Risk Premium"
        assert items[1].section == "Volatility Risk Premium"
        assert items[2].section == "Regime Detection"

    def test_all_tiers_parsed(self, tmp_path: Path):
        md = tmp_path / "digest.md"
        md.write_text(_SAMPLE_DIGEST)
        items = parse_digest_markdown(md)
        tiers = {item.tier for item in items}
        assert 1 in tiers
        assert 2 in tiers

    def test_parse_real_file(self):
        """Parse the production unified digest if available."""
        digest_path = Path("research/unified-research-digest.md")
        if not digest_path.exists():
            pytest.skip("unified digest not found (running from non-project root)")

        items = parse_digest_markdown(digest_path)
        # We know there are ~101 items
        assert len(items) >= 90, f"Expected >=90 items, got {len(items)}"
        # All items should have non-empty titles and numbers
        for item in items:
            assert item.title, f"Item {item.number} has empty title"
            assert item.number, f"Item '{item.title}' has empty number"
            assert item.tier in (1, 2, 3, 4), f"Item {item.number} has invalid tier {item.tier}"


# ---------------------------------------------------------------------------
# infer_category tests
# ---------------------------------------------------------------------------


class TestInferCategory:
    def test_section_direct_match(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Volatility Risk Premium",
        )
        assert infer_category(item) == "strategy"

    def test_section_regime(self):
        item = DigestItem(
            number="2.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Regime Detection",
        )
        assert infer_category(item) == "regime"

    def test_section_execution(self):
        item = DigestItem(
            number="5.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Execution & Microstructure",
        )
        assert infer_category(item) == "execution"

    def test_section_deep_learning(self):
        item = DigestItem(
            number="11.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Deep Learning",
        )
        assert infer_category(item) == "deep_learning"

    def test_file_path_fallback(self):
        item = DigestItem(
            number="99.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/risk/kill_switch.py"],
            effort="",
            section="Unknown Section",
        )
        assert infer_category(item) == "risk"

    def test_fallback_monitoring(self):
        item = DigestItem(
            number="99.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Completely Unknown",
        )
        assert infer_category(item) == "monitoring"

    def test_section_equities(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="",
            section="Equities-Specific",
        )
        assert infer_category(item) == "equities"

    def test_section_sports(self):
        for section in ("Sports Analytics", "NFL Analytics", "MLB Analytics", "NHL Analytics"):
            item = DigestItem(
                number="1.1",
                title="X",
                tier=1,
                sources="",
                finding="",
                action="",
                files=[],
                effort="",
                section=section,
            )
            assert infer_category(item) == "sports", f"Failed for section: {section}"

    def test_section_infrastructure(self):
        for section in (
            "Infrastructure",
            "Tooling",
            "OCaml",
            "MCP Servers",
            "Architecture",
            "Data Engineering",
            "Languages",
        ):
            item = DigestItem(
                number="1.1",
                title="X",
                tier=1,
                sources="",
                finding="",
                action="",
                files=[],
                effort="",
                section=section,
            )
            assert infer_category(item) == "infrastructure", f"Failed for: {section}"

    def test_file_path_equities(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/domains/equities/model.py"],
            effort="",
            section="Unknown",
        )
        assert infer_category(item) == "equities"

    def test_file_path_nfl_sports(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/domains/nfl/model.py"],
            effort="",
            section="Unknown",
        )
        assert infer_category(item) == "sports"


# ---------------------------------------------------------------------------
# _infer_domains tests
# ---------------------------------------------------------------------------


class TestInferDomains:
    def test_crypto_from_files(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/domains/crypto/feature_extractor.py"],
            effort="",
            section="",
        )
        assert _infer_domains(item) == ["crypto"]

    def test_multiple_domains(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[
                "src/sibyl/domains/nfl/model.py",
                "src/sibyl/domains/mlb/model.py",
            ],
            effort="",
            section="",
        )
        assert _infer_domains(item) == ["mlb", "nfl"]

    def test_no_domain_from_core_files(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/trading/strategy.py"],
            effort="",
            section="",
        )
        assert _infer_domains(item) == []

    def test_all_seven_domains(self):
        item = DigestItem(
            number="1.1",
            title="X",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[
                "src/sibyl/domains/nfl/x.py",
                "src/sibyl/domains/crypto/x.py",
                "src/sibyl/domains/mlb/x.py",
                "src/sibyl/domains/nhl/x.py",
                "src/sibyl/domains/weather/x.py",
                "src/sibyl/domains/economics/x.py",
                "src/sibyl/domains/equities/x.py",
            ],
            effort="",
            section="",
        )
        domains = _infer_domains(item)
        assert len(domains) == 7
        assert domains == sorted(domains)


# ---------------------------------------------------------------------------
# domains parsing tests
# ---------------------------------------------------------------------------


class TestDomainsParsing:
    def test_domains_field_parsed(self, tmp_path: Path):
        md = textwrap.dedent("""\
            ## Category 1: Test

            ### 1.1 Item With Domains [Tier 1]
            **Sources**: Source
            **Finding**: Found.
            **Action**: Do.
            **Files**: `a.py`
            **Effort**: ~1 hr
            **Domains**: equities, nfl
        """)
        p = tmp_path / "d.md"
        p.write_text(md)
        items = parse_digest_markdown(p)
        assert len(items) == 1
        assert items[0].domains == ["equities", "nfl"]

    def test_no_domains_field(self, tmp_path: Path):
        md = textwrap.dedent("""\
            ## Category 1: Test

            ### 1.1 Item Without Domains [Tier 1]
            **Sources**: Source
            **Finding**: Found.
            **Action**: Do.
            **Files**: `a.py`
            **Effort**: ~1 hr
        """)
        p = tmp_path / "d.md"
        p.write_text(md)
        items = parse_digest_markdown(p)
        assert items[0].domains == []

    def test_domains_propagated_to_registry(self):
        item = DigestItem(
            number="1.1",
            title="Test",
            tier=1,
            sources="",
            finding="",
            action="",
            files=[],
            effort="~1 hr",
            section="Test",
            domains=["equities", "nfl"],
        )
        entry = digest_to_registry_entry(item)
        assert entry["domains"] == ["equities", "nfl"]

    def test_domains_inferred_when_empty(self):
        item = DigestItem(
            number="1.1",
            title="Test",
            tier=1,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/domains/crypto/x.py"],
            effort="~1 hr",
            section="Test",
        )
        entry = digest_to_registry_entry(item)
        assert entry["domains"] == ["crypto"]


# ---------------------------------------------------------------------------
# effort / tier conversion tests
# ---------------------------------------------------------------------------


class TestEffortToEnum:
    def test_low(self):
        assert effort_to_enum("~1 hr") == "low"
        assert effort_to_enum("~0.5 hrs") == "low"
        assert effort_to_enum("~1.5 hrs") == "low"

    def test_medium(self):
        assert effort_to_enum("~2 hrs") == "medium"
        assert effort_to_enum("~3 hrs") == "medium"

    def test_medium_high(self):
        assert effort_to_enum("~4 hrs") == "medium-high"
        assert effort_to_enum("~5 hrs") == "medium-high"

    def test_high(self):
        assert effort_to_enum("~6 hrs") == "high"
        assert effort_to_enum("~6+ hrs") == "high"
        assert effort_to_enum("~10 hrs") == "high"

    def test_no_number_defaults_medium(self):
        assert effort_to_enum("a lot") == "medium"


class TestTierToPriority:
    def test_tier_1(self):
        assert tier_to_priority(1) == 2

    def test_tier_2(self):
        assert tier_to_priority(2) == 3

    def test_tier_3(self):
        assert tier_to_priority(3) == 4


class TestTierToEvImpact:
    def test_tier_1(self):
        assert tier_to_ev_impact(1) == "significant"

    def test_tier_2(self):
        assert tier_to_ev_impact(2) == "moderate"

    def test_tier_3(self):
        assert tier_to_ev_impact(3) == "marginal"


# ---------------------------------------------------------------------------
# digest_to_registry_entry tests
# ---------------------------------------------------------------------------


class TestDigestToRegistryEntry:
    def test_full_mapping(self):
        item = DigestItem(
            number="1.1",
            title="VRP Regime Conditioning by VIX Level",
            tier=1,
            sources="Elite Trader #1",
            finding="VRP segments by VIX regime",
            action="Add VIX thresholds",
            files=["src/sibyl/trading/vrp_harvest.py", "scripts/paper_vrp.py"],
            effort="~2 hrs",
            section="Volatility Risk Premium",
        )
        entry = digest_to_registry_entry(item)

        assert entry["item_id"] == "vrp-regime-conditioning-by-vix-level"
        assert entry["title"] == "VRP Regime Conditioning by VIX Level"
        assert entry["category"] == "strategy"
        assert entry["status"] == "proposed"
        assert entry["priority"] == 2  # tier 1 → priority 2
        assert entry["effort"] == "medium"  # ~2 hrs → medium
        assert entry["ev_impact"] == "significant"  # tier 1 → significant
        assert len(entry["code_targets"]) == 2
        assert entry["code_targets"][0]["file"] == "src/sibyl/trading/vrp_harvest.py"
        assert entry["proposed_at"]  # non-empty timestamp

    def test_auto_category(self):
        item = DigestItem(
            number="2.1",
            title="Hurst Detector",
            tier=2,
            sources="",
            finding="",
            action="",
            files=["src/sibyl/learning/regime_detector.py"],
            effort="~2 hrs",
            section="Regime Detection",
        )
        entry = digest_to_registry_entry(item)
        assert entry["category"] == "regime"

    def test_explicit_category_override(self):
        item = DigestItem(
            number="2.1",
            title="Hurst Detector",
            tier=2,
            sources="",
            finding="",
            action="",
            files=[],
            effort="~2 hrs",
            section="Regime Detection",
        )
        entry = digest_to_registry_entry(item, category="drift")
        assert entry["category"] == "drift"


# ---------------------------------------------------------------------------
# check_duplicates tests
# ---------------------------------------------------------------------------


class TestCheckDuplicates:
    @pytest.fixture()
    def registry_dir(self, tmp_path: Path) -> Path:
        """Create a minimal multi-file registry for dupe checking."""
        reg_dir = tmp_path / "research"
        reg_dir.mkdir()
        cats_dir = reg_dir / "categories"
        cats_dir.mkdir()

        cal_data = {
            "venn-abers": {
                "title": "Venn-ABERS Calibration",
                "category": "calibration",
                "status": "implemented",
                "priority": 2,
                "effort": "low",
                "ev_impact": "moderate",
                "papers": [],
                "code_targets": [
                    {"file": "src/sibyl/learning/venn_abers.py", "symbol": "VennAbers"},
                    {"file": "src/sibyl/learning/calibration.py", "symbol": ""},
                ],
                "depends_on": [],
                "blocks": [],
                "new_deps": [],
                "domains": ["crypto"],
                "notes_file": "",
                "proposed_at": "2026-01-01",
            },
        }
        (cats_dir / "calibration.json").write_text(json.dumps(cal_data, indent=2) + "\n")
        index = {"categories": {"calibration": "calibration.json"}}
        (reg_dir / "index.json").write_text(json.dumps(index, indent=2) + "\n")
        return reg_dir

    def test_exact_id_match(self, registry_dir: Path):
        new_items = [{"item_id": "venn-abers", "title": "Something Else", "code_targets": []}]
        flagged = check_duplicates(new_items, registry_dir=registry_dir)
        assert len(flagged) == 1
        assert "already exists" in flagged[0][1][0]

    def test_code_target_overlap(self, registry_dir: Path):
        """Specific files (low frequency) still flagged as duplicates."""
        new_items = [
            {
                "item_id": "new-calibrator",
                "title": "New Calibrator Module",
                "code_targets": [
                    {"file": "src/sibyl/learning/venn_abers.py"},
                    {"file": "src/sibyl/learning/calibration.py"},
                ],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=registry_dir)
        assert len(flagged) == 1
        reason = flagged[0][1][0]
        assert "code_target overlap" in reason
        # Enriched output includes file details and frequencies
        assert "freq=" in reason
        assert "specificity=" in reason

    def test_title_jaccard_similarity(self, registry_dir: Path):
        new_items = [
            {
                "item_id": "venn-abers-improved",
                "title": "Improved Venn-ABERS Calibration Method",
                "code_targets": [],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=registry_dir)
        assert len(flagged) == 1
        reason = flagged[0][1][0]
        assert "Jaccard" in reason
        # Enriched output includes the existing item's title for comparison
        assert "Venn-ABERS Calibration" in reason

    def test_no_false_positives(self, registry_dir: Path):
        new_items = [
            {
                "item_id": "totally-new-thing",
                "title": "Quantum Machine Learning for Portfolio",
                "code_targets": [{"file": "src/sibyl/trading/new.py"}],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=registry_dir)
        assert len(flagged) == 0

    def test_domain_filter_excludes_other_domains(self, registry_dir: Path):
        """domain_filter='equities' should skip crypto-only items."""
        new_items = [
            {
                "item_id": "venn-abers-improved",
                "title": "Improved Venn-ABERS Calibration Method",
                "code_targets": [],
            }
        ]
        # Without filter: flagged (title similar to existing "Venn-ABERS Calibration")
        flagged_no_filter = check_duplicates(new_items, registry_dir=registry_dir)
        assert len(flagged_no_filter) == 1

        # With equities filter: existing item has domain ["crypto"], so it's excluded
        flagged_filtered = check_duplicates(
            new_items,
            registry_dir=registry_dir,
            domain_filter="equities",
        )
        assert len(flagged_filtered) == 0


class TestFileSpecificityScore:
    """Tests for the IDF-weighted file overlap scoring."""

    def test_empty_overlap(self):
        assert _file_specificity_score(set(), {}) == 0.0

    def test_unique_files_high_score(self):
        """Files appearing in only 1 item contribute 1.0 each."""
        overlap = {"a.py", "b.py"}
        freq = {"a.py": 1, "b.py": 1}
        assert _file_specificity_score(overlap, freq) == 2.0

    def test_hub_files_low_score(self):
        """Files appearing in many items contribute little."""
        overlap = {"feature_extractor.py", "model.py"}
        freq = {"feature_extractor.py": 10, "model.py": 8}
        score = _file_specificity_score(overlap, freq)
        assert score < 0.3  # 1/10 + 1/8 = 0.225

    def test_mixed_specificity(self):
        """Mix of hub and specific files."""
        overlap = {"feature_extractor.py", "svi_surface.py"}
        freq = {"feature_extractor.py": 10, "svi_surface.py": 2}
        score = _file_specificity_score(overlap, freq)
        assert 0.5 < score < 0.7  # 1/10 + 1/2 = 0.6

    def test_unknown_file_gets_freq_1(self):
        """Files not in frequency map are treated as unique (freq=1)."""
        overlap = {"new_file.py"}
        freq = {}
        assert _file_specificity_score(overlap, freq) == 1.0


class TestCheckDuplicatesSpecificity:
    """Tests that hub-file overlap doesn't cause false positives."""

    @pytest.fixture()
    def sports_registry(self, tmp_path: Path) -> Path:
        """Registry with multiple sports items sharing hub files."""
        reg_dir = tmp_path / "research"
        reg_dir.mkdir()
        cats_dir = reg_dir / "categories"
        cats_dir.mkdir()

        # 5 items all targeting the same hub files — simulates real sports registry
        sports_data = {}
        hub_files = [
            "domains/nfl/feature_extractor.py",
            "domains/mlb/feature_extractor.py",
            "domains/nhl/feature_extractor.py",
        ]
        for i in range(5):
            sports_data[f"sports-item-{i}"] = {
                "title": f"Sports Research Item {i}",
                "category": "sports",
                "status": "proposed",
                "priority": 2,
                "effort": "medium",
                "ev_impact": "moderate",
                "papers": [],
                "code_targets": [{"file": f} for f in hub_files],
                "depends_on": [],
                "blocks": [],
                "new_deps": [],
                "domains": ["nfl", "mlb", "nhl"],
                "notes_file": "",
                "proposed_at": "2026-03-12",
            }

        # Also add one item with specific (non-hub) files
        sports_data["specific-item"] = {
            "title": "Specific SVI Surface Research",
            "category": "calibration",
            "status": "implemented",
            "priority": 2,
            "effort": "medium",
            "ev_impact": "moderate",
            "papers": [],
            "code_targets": [
                {"file": "domains/crypto/svi_surface.py"},
                {"file": "domains/crypto/options_implied.py"},
            ],
            "depends_on": [],
            "blocks": [],
            "new_deps": [],
            "domains": ["crypto"],
            "notes_file": "",
            "proposed_at": "2026-03-12",
        }

        (cats_dir / "sports.json").write_text(json.dumps(sports_data, indent=2) + "\n")
        index = {"categories": {"sports": "sports.json"}}
        (reg_dir / "index.json").write_text(json.dumps(index, indent=2) + "\n")
        return reg_dir

    def test_hub_file_overlap_not_flagged(self, sports_registry: Path):
        """New sports item sharing hub files with 5 existing items → NOT flagged."""
        new_items = [
            {
                "item_id": "new-sports-research",
                "title": "Novel Network Hierarchy Approach",
                "code_targets": [
                    {"file": "domains/nfl/feature_extractor.py"},
                    {"file": "domains/mlb/feature_extractor.py"},
                    {"file": "domains/nhl/feature_extractor.py"},
                ],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=sports_registry)
        # Should NOT be flagged — these are hub files (freq=5 each)
        # specificity = 1/5 + 1/5 + 1/5 = 0.6 < 1.0
        assert len(flagged) == 0

    def test_specific_file_overlap_still_flagged(self, sports_registry: Path):
        """New item sharing specific (low-frequency) files → still flagged."""
        new_items = [
            {
                "item_id": "another-svi-thing",
                "title": "Different SVI Research Direction",
                "code_targets": [
                    {"file": "domains/crypto/svi_surface.py"},
                    {"file": "domains/crypto/options_implied.py"},
                ],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=sports_registry)
        # Should be flagged — these files appear in only 1 existing item
        # specificity = 1/1 + 1/1 = 2.0 ≥ 1.0
        assert len(flagged) == 1
        reason = flagged[0][1][0]
        assert "code_target overlap" in reason
        # Enriched output includes per-file frequencies
        assert "svi_surface.py (freq=1)" in reason
        assert "options_implied.py (freq=1)" in reason

    def test_mixed_hub_and_specific_below_threshold(self, sports_registry: Path):
        """One hub file + one specific file, but total score < 1.0 → not flagged."""
        new_items = [
            {
                "item_id": "mixed-overlap",
                "title": "Completely Different Topic",
                "code_targets": [
                    {"file": "domains/nfl/feature_extractor.py"},  # hub (freq=5)
                    {"file": "domains/crypto/svi_surface.py"},  # specific (freq=1)
                ],
            }
        ]
        # This new item doesn't share 2 files with any SINGLE existing item,
        # so it won't trigger — layer 2 checks per-item overlap, not global
        flagged = check_duplicates(new_items, registry_dir=sports_registry)
        assert len(flagged) == 0

    def test_enriched_reason_contains_all_details(self, sports_registry: Path):
        """Flagged items include file names, frequencies, and score for review."""
        new_items = [
            {
                "item_id": "svi-overlap",
                "title": "Unrelated Title",
                "code_targets": [
                    {"file": "domains/crypto/svi_surface.py"},
                    {"file": "domains/crypto/options_implied.py"},
                ],
            }
        ]
        flagged = check_duplicates(new_items, registry_dir=sports_registry)
        assert len(flagged) == 1
        reason = flagged[0][1][0]
        # Should contain: overlap partner, specificity score, threshold, file details
        assert "specific-item" in reason  # the existing item_id it matched
        assert "specificity=" in reason
        assert "threshold=1.0" in reason
        assert "2 files:" in reason
        assert "freq=" in reason


# ---------------------------------------------------------------------------
# format_digest_item tests
# ---------------------------------------------------------------------------


class TestFormatDigestItem:
    def test_basic_format(self):
        result = format_digest_item(
            title="Test Item",
            sources="Source #1",
            finding="Found something.",
            action="Do the thing.",
            files=["a.py", "b.py"],
            effort="~2 hrs",
            tier=1,
            number="1.1",
        )
        assert "### 1.1 Test Item [Tier 1]" in result
        assert "**Sources**: Source #1" in result
        assert "**Finding**: Found something." in result
        assert "**Action**: Do the thing." in result
        assert "**Files**: `a.py`, `b.py`" in result
        assert "**Effort**: ~2 hrs" in result

    def test_with_domains(self):
        result = format_digest_item(
            title="Equity Factor",
            sources="AQR",
            finding="Factor works.",
            action="Add factor.",
            files=["eq.py"],
            effort="~1 hr",
            tier=1,
            number="1.1",
            domains=["equities", "crypto"],
        )
        assert "**Domains**: equities, crypto" in result

    def test_without_domains(self):
        result = format_digest_item(
            title="No Domain",
            sources="Source",
            finding="Found.",
            action="Do.",
            files=["a.py"],
            effort="~1 hr",
            tier=2,
            number="2.1",
        )
        assert "**Domains**" not in result

    def test_roundtrip(self, tmp_path: Path):
        """Format → write → parse → verify fields match."""
        md_text = format_digest_item(
            title="Roundtrip Test Item",
            sources="RT Source",
            finding="RT Finding.",
            action="RT Action.",
            files=["src/foo.py"],
            effort="~3 hrs",
            tier=2,
            number="9.1",
        )
        # Wrap with a section header so parse_digest_markdown works
        full_md = "## Category 9: Test Section\n\n" + md_text
        md_path = tmp_path / "rt.md"
        md_path.write_text(full_md)

        items = parse_digest_markdown(md_path)
        assert len(items) == 1
        item = items[0]
        assert item.number == "9.1"
        assert item.title == "Roundtrip Test Item"
        assert item.tier == 2
        assert item.sources == "RT Source"
        assert item.finding == "RT Finding."
        assert item.action == "RT Action."
        assert item.files == ["src/foo.py"]
        assert item.effort == "~3 hrs"

    def test_roundtrip_with_domains(self, tmp_path: Path):
        """Format with domains → parse → verify domains parsed."""
        md_text = format_digest_item(
            title="Domain RT",
            sources="S",
            finding="F.",
            action="A.",
            files=["a.py"],
            effort="~1 hr",
            tier=1,
            number="1.1",
            domains=["equities", "nfl"],
        )
        full_md = "## Category 1: Test\n\n" + md_text
        md_path = tmp_path / "rt_domains.md"
        md_path.write_text(full_md)

        items = parse_digest_markdown(md_path)
        assert len(items) == 1
        assert items[0].domains == ["equities", "nfl"]
