"""Unit tests for sibyl.learning.synthesis_panel (WS2-B).

Pure functions only — DB-free, CI-safe. Spec:
docs/superpowers/specs/2026-07-22-ws2b-panel-synthesis-design.md
"""

from __future__ import annotations

import random
from datetime import UTC, datetime

from sibyl.learning.synthesis_panel import (
    DATA_FRAMING,
    EXTENSION_INSTRUCTION,
    QUIET_WEEK_SUMMARY,
    Candidate,
    assemble_final,
    blind_labels,
    build_anti_list_block,
    build_divergence_block,
    build_judge_prompt,
    build_lens_prompt,
    candidate_tokens,
    cluster_candidates,
    dedupe_patterns,
    evidence_maps,
    extract_formula_identifiers,
    jaccard,
    normalize_title,
    parse_judge_response,
    quorum_tier,
    rank_representatives,
    select_by_judge,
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


class TestEvidenceMaps:
    def test_maps_ids_and_created_at(self):
        lessons = [
            {"id": 42, "created_at": "2026-07-20T10:00:00+00:00"},
            {"id": "57", "created_at": "2026-07-21T10:00:00+00:00"},
            {"summary": "no id"},
        ]
        ids, created = evidence_maps(lessons)
        assert ids == {42, 57}
        assert created[57] > created[42]

    def test_naive_iso_string_coerced_to_utc(self):
        # A naive ISO stamp must not poison max() with naive/aware mixing
        lessons = [
            {"id": 1, "created_at": "2026-07-20T10:00:00"},  # naive
            {"id": 2, "created_at": "2026-07-21T10:00:00+00:00"},  # aware
        ]
        ids, created = evidence_maps(lessons)
        assert created[1].tzinfo is not None
        assert created[2] > created[1]  # comparison must not raise


class TestRanker:
    def _rep(self, cid, lenses, ids, subset=None):
        return _cand(
            cid=cid, contributing_lenses=lenses, source_lesson_ids=ids, feature_subset=subset
        )

    def test_lens_count_dominates(self):
        a = self._rep("d-formula-0", ["formula", "regime"], [])
        b = self._rep("d-formula-1", ["formula"], [42, 57])
        out = rank_representatives([b, a], {42, 57}, {})
        assert out[0].candidate_id == "d-formula-0"

    def test_citations_break_lens_tie(self):
        a = self._rep("d-formula-0", ["formula"], [42])
        b = self._rep("d-formula-1", ["formula"], [42, 57])
        out = rank_representatives([a, b], {42, 57}, {})
        assert out[0].candidate_id == "d-formula-1"

    def test_prune_bonus_breaks_citation_tie(self):
        a = self._rep("d-formula-0", ["formula"], [42])
        b = self._rep("d-pruner-0", ["pruner"], [42], subset=["stale"])
        out = rank_representatives([a, b], {42}, {})
        assert out[0].candidate_id == "d-pruner-0"

    def test_zero_citation_recency_sentinel_sorts_last(self):
        created = {42: datetime(2026, 7, 20, tzinfo=UTC)}
        a = self._rep("d-formula-0", ["formula"], [42])
        b = self._rep("d-formula-1", ["formula"], [999])  # invalid → 0 valid, sentinel
        out = rank_representatives([b, a], {42}, created)
        assert out[0].candidate_id == "d-formula-0"

    def test_final_tie_stable_by_candidate_id(self):
        a = self._rep("d-formula-1", ["formula"], [])
        b = self._rep("d-formula-0", ["formula"], [])
        out = rank_representatives([a, b], set(), {})
        assert [c.candidate_id for c in out] == ["d-formula-0", "d-formula-1"]


class TestPatternsAndAssembly:
    def _pat(self, headline, detail="", evidence=()):
        return {
            "kind": "pattern",
            "headline": headline,
            "detail": detail,
            "evidence": list(evidence),
        }

    def test_dedupe_patterns_keeps_most_evidenced(self):
        p1 = self._pat(
            "drift alarms firing weekly again", "conformal drift alarms firing", ["lesson_id 1"]
        )
        p2 = self._pat(
            "drift alarms firing weekly again",
            "conformal drift alarms firing",
            ["lesson_id 1", "lesson_id 2"],
        )
        out = dedupe_patterns([p1, p2])
        assert len(out) == 1 and len(out[0]["evidence"]) == 2

    def test_dedupe_patterns_caps_at_10(self):
        # 14 token-disjoint patterns (zero pairwise overlap) → all survive
        # dedup → cap trims to MAX_PATTERNS.
        pats = [
            self._pat(
                f"headline{i}a headline{i}b headline{i}c",
                f"detail{i}d detail{i}e detail{i}f",
            )
            for i in range(14)
        ]
        out = dedupe_patterns(pats)
        assert len(out) == 10
        # cap keeps first-seen order: patterns 0..9 survive
        assert out[0]["headline"].startswith("headline0")
        assert out[-1]["headline"].startswith("headline9")

    def test_assemble_final_strips_enrichment_and_caps(self):
        cands = [_cand(cid=f"d-formula-{i}", title=f"idea-{i}") for i in range(7)]
        final, extras = assemble_final(
            cands, [], tier="full_panel", n_raw_candidates=12, n_lenses=4
        )
        assert len(final["hypotheses"]) == 5
        for h in final["hypotheses"]:
            assert "source_lesson_ids" not in h and "lens" not in h
            assert set(h) == {"title", "rationale", "domain", "feature_additions", "feature_subset"}
        assert "full_panel" in final["summary"]
        ex = extras["idea-0"]
        assert ex["lens"] == "formula"
        assert ex["origin_candidate_id"] == "d-formula-0"
        assert ex["contributing_lenses"] == ["formula"]
        assert ex["source_lesson_ids"] == [42]
        # selected flag set on the enqueued 5 only
        assert all(c.selected for c in cands[:5]) and not any(c.selected for c in cands[5:])

    def test_assemble_final_respects_lower_cap(self):
        cands = [_cand(cid=f"d-formula-{i}", title=f"idea-{i}") for i in range(5)]
        final, extras = assemble_final(
            cands, [], tier="full_panel", n_raw_candidates=5, n_lenses=4, cap=2
        )
        assert len(final["hypotheses"]) == 2 and len(extras) == 2
        assert sum(c.selected for c in cands) == 2

    def test_assemble_final_quiet_week(self):
        final, extras = assemble_final(
            [], [], tier="degraded_panel", n_raw_candidates=0, n_lenses=2
        )
        assert final == {"summary": QUIET_WEEK_SUMMARY, "patterns": [], "hypotheses": []}
        assert extras == {}


class TestQuorumTier:
    def test_table(self):
        assert quorum_tier(4) == "full_panel"
        assert quorum_tier(3) == "degraded_panel"
        assert quorum_tier(2) == "degraded_panel"
        assert quorum_tier(1) == "single_shot_fallback"
        assert quorum_tier(0) == "abort"


class TestJudge:
    def _labeled(self, n=7):
        reps = [_cand(cid=f"d-formula-{i}", title=f"idea-{i}") for i in range(n)]
        return blind_labels(reps, random.Random("2026-07-27"))

    def test_blind_labels_shuffled_deterministically_and_complete(self):
        l1 = self._labeled()
        l2 = self._labeled()
        # labels are always sequential c1..cN; the SHUFFLE is of candidates
        assert [lab for lab, _ in l1] == [f"c{i}" for i in range(1, 8)]
        # order actually shuffled vs input (7! = 5040, seed chosen non-identity)
        assert [c.candidate_id for _, c in l1] != [f"d-formula-{i}" for i in range(7)]
        # same seed → same order (deterministic for provenance/tests)
        assert [c.candidate_id for _, c in l1] == [c.candidate_id for _, c in l2]

    def test_judge_prompt_blind_no_lens_or_candidate_id(self):
        prompt = build_judge_prompt(self._labeled())
        assert "formula" not in prompt and "d-formula-0" not in prompt
        assert "novelty" in prompt and "keep" in prompt and '"c1"' in prompt

    def test_parse_fills_unscored_labels(self):
        labels = ["c1", "c2", "c3"]
        parsed = {
            "c1": {"novelty": 5, "evidence": 4, "computability": 5, "keep": True, "drop_reason": ""}
        }
        scores = parse_judge_response(parsed, labels)
        assert scores["c2"]["keep"] is False
        assert scores["c2"]["drop_reason"] == "unscored"

    def test_select_by_judge_keep_filter_then_total_desc_top5(self):
        labeled = self._labeled(7)
        scores = {}
        for i, (lab, _) in enumerate(labeled):
            scores[lab] = {
                "novelty": i % 6,
                "evidence": 3,
                "computability": 3,
                "keep": lab != "c1",
                "drop_reason": "",
            }
        out = select_by_judge(labeled, scores)
        assert len(out) == 5
        assert all(lab != "c1" for lab, c in labeled if c in out)


class TestHardeningBatch:
    def test_assemble_final_title_collision_dedupes(self):
        a = _cand(cid="d-formula-0", title="same-title")
        b = _cand(
            cid="d-pruner-0",
            lens="pruner",
            title="same-title",
            rationale="different mechanism entirely",
            contributing_lenses=["pruner"],
        )
        c = _cand(
            cid="d-regime-0", lens="regime", title="other-title", contributing_lenses=["regime"]
        )
        final, extras = assemble_final(
            [a, b, c], [], tier="full_panel", n_raw_candidates=3, n_lenses=3
        )
        titles = [h["title"] for h in final["hypotheses"]]
        assert titles == ["same-title", "other-title"]  # b deduped, a kept (rank order)
        assert extras["same-title"]["origin_candidate_id"] == "d-formula-0"

    def test_parse_judge_keep_string_false_is_false(self):
        scores = parse_judge_response(
            {
                "c1": {
                    "novelty": 5,
                    "evidence": 5,
                    "computability": 5,
                    "keep": "false",
                    "drop_reason": "dup",
                }
            },
            ["c1"],
        )
        assert scores["c1"]["keep"] is False
        scores2 = parse_judge_response(
            {
                "c1": {
                    "novelty": 1,
                    "evidence": 1,
                    "computability": 1,
                    "keep": "true",
                    "drop_reason": "",
                }
            },
            ["c1"],
        )
        assert scores2["c1"]["keep"] is True

    def test_select_by_judge_numeric_label_tiebreak(self):
        reps = [_cand(cid=f"d-formula-{i}", title=f"idea-{i}") for i in range(12)]
        labeled = [(f"c{i + 1}", c) for i, c in enumerate(reps)]  # no shuffle: direct
        scores = {
            lab: {"novelty": 3, "evidence": 3, "computability": 3, "keep": True, "drop_reason": ""}
            for lab, _ in labeled
        }
        out = select_by_judge(labeled, scores)
        # numeric tie-break: c1..c5 win, NOT c1,c10,c11,c12,c2
        assert [c.candidate_id for c in out] == [f"d-formula-{i}" for i in range(5)]

    def test_representative_numeric_id_tiebreak_double_digit(self):
        a = _cand(cid="2026-07-27-formula-10")
        b = _cand(cid="2026-07-27-formula-2")
        rep = select_representative([a, b], evidence_ids={42})
        assert rep.candidate_id == "2026-07-27-formula-2"  # 2 < 10 numerically

    def test_validate_non_list_feature_additions_dropped(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(feature_additions="vol_ratio")]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        # non-list additions -> [] -> formula axis requires non-empty -> axis drop
        assert v.candidates == [] and v.n_dropped_axis == 1

    def test_validate_empty_dict_elements_fail_axis(self):
        parsed = {"patterns": [], "hypotheses": [_hyp(feature_additions=[{}])]}
        v = validate_leg_output("formula", parsed, "2026-07-27", max_hypotheses=5)
        assert v.candidates == [] and v.n_dropped_axis == 1

    def test_evidence_maps_rejects_bool_ids(self):
        ids, _ = evidence_maps([{"id": True, "created_at": "2026-07-20T10:00:00+00:00"}])
        assert ids == set()

    def test_duplicate_citations_count_once(self):
        c = _cand(source_lesson_ids=[42, 42, 42])
        d = _cand(cid="d-formula-1", source_lesson_ids=[42, 57])
        rep = select_representative([c, d], evidence_ids={42, 57})
        assert rep.candidate_id == "d-formula-1"  # 2 unique beats 3 duplicated

    def test_empty_token_candidates_do_not_cluster(self):
        a = _cand(cid="d-formula-0", title="a-b", rationale="", feature_additions=[])
        b = _cand(
            cid="d-pruner-0",
            lens="pruner",
            title="c-d",
            rationale="",
            feature_additions=[],
            contributing_lenses=["pruner"],
        )
        assert len(cluster_candidates([a, b])) == 2  # not merged via jaccard(∅,∅)=1.0

    def test_judge_prompt_reprs_feature_items(self):
        c = _cand(feature_additions=[{"name": "weird, name"}])
        prompt = build_judge_prompt([("c1", c)])
        assert "'weird, name'" in prompt
