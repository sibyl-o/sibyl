"""Unit tests for sibyl.learning.synthesis_panel (WS2-B).

Pure functions only — DB-free, CI-safe. Spec:
docs/superpowers/specs/2026-07-22-ws2b-panel-synthesis-design.md
"""

from __future__ import annotations

from sibyl.learning.synthesis_panel import (
    DATA_FRAMING,
    EXTENSION_INSTRUCTION,
    Candidate,
    build_anti_list_block,
    build_divergence_block,
    build_lens_prompt,
    candidate_tokens,
    cluster_candidates,
    extract_formula_identifiers,
    jaccard,
    normalize_title,
    select_representative,
    tokenize_prose,
    validate_leg_output,
)


def _hyp(**over):
    """Minimal valid formula-lens hypothesis dict."""
    base = {
        "title": "vol-ratio-signal",
        "rationale": "volume regime shift",
        "domain": "equities",
        "feature_additions": [{"name": "vol_ratio", "formula": "ratio(volume_30d, volume_90d)"}],
        "feature_subset": None,
        "source_lesson_ids": [42, 57],
    }
    base.update(over)
    return base


class TestNormalizeTitle:
    def test_already_kebab_passes_unchanged(self):
        assert normalize_title("rsi-breakout") == "rsi-breakout"

    def test_spaces_and_punct_collapse_to_kebab(self):
        assert normalize_title(" Foo--Bar_! ") == "foo-bar"

    def test_hyphens_survive_normalization(self):
        # replace-not-strip: stripping non-alnum would mangle kebab titles
        assert normalize_title("a-b-c") == "a-b-c"

    def test_60_char_boundary(self):
        assert normalize_title("a" * 60) == "a" * 60
        assert normalize_title("a" * 61) is None

    def test_empty_and_all_punct_dropped(self):
        assert normalize_title("") is None
        assert normalize_title("!!!") is None


class TestValidateLegOutput:
    def test_formula_leg_valid_candidate_minted(self):
        parsed = {"patterns": [], "hypotheses": [_hyp()]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert len(v.candidates) == 1
        c = v.candidates[0]
        assert c.candidate_id == "2026-07-27-formula-0"
        assert c.lens == "formula"
        assert c.contributing_lenses == ["formula"]
        assert c.source_lesson_ids == [42, 57]

    def test_axis_formula_rejects_feature_subset(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(feature_subset=["close_ret"])]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.candidates == [] and v.n_dropped_axis == 1

    def test_axis_pruner_requires_subset_forbids_additions(self):
        ok = _hyp(feature_additions=[], feature_subset=["stale_feat"])
        bad = _hyp()  # has additions, no subset
        parsed = {"patterns": [], "hypotheses": [ok, bad]}
        v = validate_leg_output("pruner", parsed, "2026-07-27", max_hypotheses=5)
        assert len(v.candidates) == 1 and v.n_dropped_axis == 1
        assert v.candidates[0].candidate_id == "2026-07-27-pruner-0"

    def test_transfer_exempt_from_axis(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(feature_additions=[], feature_subset=None)]}
        v = validate_leg_output("transfer", parsed, "2026-07-27", max_hypotheses=5)
        assert len(v.candidates) == 1 and v.n_dropped_axis == 0

    def test_feature_additions_truncated_at_5(self):
        adds = [{"name": f"f{i}", "formula": "abs(x)"} for i in range(7)]
        parsed = {"patterns": [], "hypotheses": [_hyp(feature_additions=adds)]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert len(v.candidates[0].feature_additions) == 5
        assert v.n_dropped_oversize == 1

    def test_source_lesson_ids_coerced_to_ints(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(source_lesson_ids=[1, "2", "x", None, 3.7])]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.candidates[0].source_lesson_ids == [1, 2]

    def test_bad_title_dropped_and_counted(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(title="!!!")]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.candidates == [] and v.n_dropped_title == 1

    def test_validation_order_axis_before_title(self):
        # candidate violating BOTH axis and title counts only as axis drop
        parsed = {"patterns": [], "hypotheses": [_hyp(title="!!!", feature_subset=["x"])]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.n_dropped_axis == 1 and v.n_dropped_title == 0

    def test_per_leg_cap_applied(self):
        hyps = [_hyp(title=f"t-{i}") for i in range(8)]
        parsed = {"patterns": [], "hypotheses": hyps}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=3)
        assert len(v.candidates) == 3

    def test_ids_sequential_over_survivors(self):
        hyps = [_hyp(title="keep-one"), _hyp(feature_subset=["x"]), _hyp(title="keep-two")]
        parsed = {"patterns": [], "hypotheses": hyps}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert [c.candidate_id for c in v.candidates] == [
            "2026-07-27-formula-0",
            "2026-07-27-formula-1",
        ]

    def test_patterns_passed_through(self):
        pat = {"kind": "pattern", "headline": "h", "evidence": ["lesson_id 42"], "detail": "d"}
        parsed = {"patterns": [pat], "hypotheses": []}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.patterns == [pat] and v.candidates == []

    def test_non_dict_hypotheses_skipped(self):
        parsed = {"patterns": [], "hypotheses": ["junk", None, _hyp()]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert len(v.candidates) == 1


def _cand(
    cid="2026-07-27-formula-0",
    lens="formula",
    title="vol-ratio-signal",
    rationale="volume regime shift",
    **over,
):
    base = dict(
        candidate_id=cid,
        lens=lens,
        title=title,
        rationale=rationale,
        domain="equities",
        feature_additions=[{"name": "vol_ratio", "formula": "ratio(volume_30d, volume_90d)"}],
        feature_subset=None,
        source_lesson_ids=[42],
        contributing_lenses=[lens],
    )
    base.update(over)
    return Candidate(**base)


class TestPromptBuilders:
    BASE = "You are the Sibyl trading system's weekly synthesizer.\nLESSONS: []"

    def test_blocks_empty_when_no_input(self):
        assert build_anti_list_block([]) == ""
        assert build_divergence_block([]) == ""

    def test_anti_list_caps_at_30(self):
        block = build_anti_list_block([f"t-{i}" for i in range(40)])
        assert "t-29" in block and "t-30" not in block
        assert "ALREADY PROPOSED" in block

    def test_divergence_block_lists_prior_titles_and_rationales(self):
        block = build_divergence_block([_cand()])
        assert "MUST NOT duplicate" in block
        assert "vol-ratio-signal" in block and "volume regime shift" in block

    def test_each_lens_prompt_contains_its_axis_constraint(self):
        p_formula = build_lens_prompt("formula", self.BASE, [], [])
        p_pruner = build_lens_prompt("pruner", self.BASE, [], [])
        p_regime = build_lens_prompt("regime", self.BASE, [], [])
        p_transfer = build_lens_prompt("transfer", self.BASE, [], [])
        assert "feature_subset` MUST be null" in p_formula
        assert "feature_additions` MUST be empty" in p_pruner
        assert "ALREADY exist" in p_regime
        assert "pattern-level" in p_transfer

    def test_prompt_contains_extension_framing_and_base(self):
        p = build_lens_prompt("formula", self.BASE, [], ["old-idea"])
        assert EXTENSION_INSTRUCTION in p
        assert DATA_FRAMING in p
        assert p.endswith(self.BASE)  # base prompt last, untouched
        assert "old-idea" in p

    def test_divergence_accumulates_across_legs(self):
        prior = [_cand(), _cand(cid="2026-07-27-pruner-0", lens="pruner", title="drop-stale")]
        p = build_lens_prompt("regime", self.BASE, prior, [])
        assert "vol-ratio-signal" in p and "drop-stale" in p


class TestTokenization:
    def test_prose_drops_short_words_and_stopwords(self):
        toks = tokenize_prose("The volume of the market is rising fast")
        assert "volume" in toks and "market" in toks and "rising" in toks
        assert "the" not in toks and "of" not in toks and "is" not in toks

    def test_formula_identifiers_exclude_dsl_functions(self):
        ids = extract_formula_identifiers("ratio(volume_30d, volume_90d) * sign(close_return_5d)")
        assert ids == frozenset({"volume_30d", "volume_90d", "close_return_5d"})

    def test_short_feature_names_survive_as_exact_tokens(self):
        c = _cand(feature_additions=["vix"], rationale="macro stress proxy")
        assert "vix" in candidate_tokens(c)  # would be dropped by prose ≤3-char rule

    def test_feature_subset_names_tokenized(self):
        c = _cand(lens="pruner", feature_additions=[], feature_subset=["dxy"])
        assert "dxy" in candidate_tokens(c)


class TestClustering:
    def test_near_identical_cluster_and_union_lenses(self):
        a = _cand()
        b = _cand(cid="2026-07-27-regime-0", lens="regime", contributing_lenses=["regime"])
        clusters = cluster_candidates([a, b])
        assert len(clusters) == 1
        rep = select_representative(clusters[0], evidence_ids={42})
        assert rep.contributing_lenses == ["formula", "regime"]

    def test_distinct_candidates_stay_separate(self):
        a = _cand()
        b = _cand(
            cid="2026-07-27-pruner-0",
            lens="pruner",
            title="drop-stale-macro",
            rationale="macro columns rotted since ingest change",
            feature_additions=[],
            feature_subset=["fed_funds_rate"],
            contributing_lenses=["pruner"],
        )
        assert len(cluster_candidates([a, b])) == 2

    def test_complete_link_resists_chaining(self):
        # Engineered sliding overlap: a~b = 4/8 = 0.5, b~c = 4/8 = 0.5,
        # a~c = 2/10 = 0.2. Single-link would chain all three through b;
        # complete-link must keep c out (c fails vs a).
        # feature_additions overridden to [] so ONLY prose tokens count.
        a = _cand(
            cid="x-a",
            title="wordaa-wordbb",
            rationale="wordcc worddd wordee wordff",
            feature_additions=[],
        )
        b = _cand(
            cid="x-b",
            title="wordcc-worddd",
            rationale="wordee wordff wordgg wordhh",
            feature_additions=[],
        )
        c = _cand(
            cid="x-c",
            title="wordee-wordff",
            rationale="wordgg wordhh wordii wordjj",
            feature_additions=[],
        )
        ta, tb, tc = (candidate_tokens(x) for x in (a, b, c))
        # Self-verifying scenario: if tokenization rules ever change and the
        # geometry degrades, fail loudly instead of passing vacuously.
        assert jaccard(ta, tb) >= 0.5
        assert jaccard(tb, tc) >= 0.5
        assert jaccard(ta, tc) < 0.5
        clusters = cluster_candidates([a, b, c], threshold=0.5)
        sizes = sorted(len(cl) for cl in clusters)
        assert sizes == [1, 2]
        for cl in clusters:  # invariant: every intra-cluster pair ≥ threshold
            for i, x in enumerate(cl):
                for y in cl[i + 1 :]:
                    assert jaccard(candidate_tokens(x), candidate_tokens(y)) >= 0.5

    def test_representative_most_citations_then_lowest_id(self):
        a = _cand(cid="2026-07-27-formula-1", source_lesson_ids=[42])
        b = _cand(
            cid="2026-07-27-regime-0",
            lens="regime",
            source_lesson_ids=[42, 57, 99],
            contributing_lenses=["regime"],
        )
        rep = select_representative([a, b], evidence_ids={42, 57})
        assert rep.candidate_id == "2026-07-27-regime-0"  # 2 valid vs 1 (99 invalid)
        tie_a = _cand(cid="2026-07-27-formula-0")
        tie_b = _cand(cid="2026-07-27-regime-0", lens="regime", contributing_lenses=["regime"])
        rep2 = select_representative([tie_b, tie_a], evidence_ids={42})
        assert rep2.candidate_id == "2026-07-27-formula-0"  # tie → lowest id
