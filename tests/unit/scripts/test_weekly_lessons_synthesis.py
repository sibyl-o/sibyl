"""Tests for scripts/weekly_lessons_synthesis.py — the weekly flywheel closer."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weekly_lessons_synthesis.py"


@pytest.fixture(scope="module")
def synth_module():
    spec = importlib.util.spec_from_file_location("weekly_lessons_synthesis", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["weekly_lessons_synthesis"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── _parse_synthesis ──────────────────────────────────────────────


class TestParseSynthesis:
    def test_plain_json(self, synth_module) -> None:
        raw = '{"summary": "x", "patterns": [], "hypotheses": []}'
        out = synth_module._parse_synthesis(raw)
        assert out == {"summary": "x", "patterns": [], "hypotheses": []}

    def test_strips_json_fence(self, synth_module) -> None:
        raw = '```json\n{"summary": "fenced"}\n```'
        out = synth_module._parse_synthesis(raw)
        assert out == {"summary": "fenced"}

    def test_strips_bare_fence(self, synth_module) -> None:
        raw = '```\n{"summary": "bare"}\n```'
        out = synth_module._parse_synthesis(raw)
        assert out == {"summary": "bare"}

    def test_invalid_json_returns_none(self, synth_module) -> None:
        assert synth_module._parse_synthesis("not json") is None

    def test_array_not_dict_returns_none(self, synth_module) -> None:
        assert synth_module._parse_synthesis("[1, 2, 3]") is None


# ── _build_synthesis_prompt ───────────────────────────────────────


class TestBuildPrompt:
    def test_includes_lessons_and_max_hypotheses(self, synth_module) -> None:
        lessons = [{"id": 1, "summary": "x"}]
        tournament = {"present": False}
        prompt = synth_module._build_synthesis_prompt(lessons, tournament, max_hypotheses=3)
        assert "Max 3 hypotheses" in prompt
        assert '"summary": "x"' in prompt

    def test_caps_lesson_payload_size(self, synth_module) -> None:
        # 100 fat rows shouldn't blow past the 30k char cap.
        lessons = [{"id": i, "summary": "x" * 1000} for i in range(100)]
        prompt = synth_module._build_synthesis_prompt(lessons, {"present": False}, max_hypotheses=5)
        # The lessons block itself is capped at 30k; total prompt is bounded.
        assert len(prompt) < 50_000


# ── _enqueue_hypotheses ───────────────────────────────────────────


class TestEnqueueHypotheses:
    def test_dry_run_does_not_enqueue(self, synth_module, capsys) -> None:
        parsed = {
            "hypotheses": [
                {"title": "v8d-momentum", "rationale": "r"},
                {"title": "v8d-vol", "rationale": "r"},
            ]
        }
        ids = synth_module._enqueue_hypotheses(parsed, synth_lesson_id=42, dry_run=True)
        assert ids == []
        captured = capsys.readouterr()
        assert "would enqueue HYPOTHESIS: v8d-momentum" in captured.out

    def test_enqueues_via_research_queue(self, synth_module) -> None:
        parsed = {
            "hypotheses": [
                {
                    "title": "v8d-momentum",
                    "rationale": "PEAD signal looks unfilled",
                    "domain": "equities",
                    "feature_additions": ["pead_score"],
                },
            ]
        }
        with patch("sibyl.research.queue.ResearchQueue") as mock_cls:
            inst = mock_cls.return_value
            inst.enqueue.return_value = 7777
            ids = synth_module._enqueue_hypotheses(parsed, synth_lesson_id=99, dry_run=False)
        assert ids == [7777]
        inst.enqueue.assert_called_once()
        args = inst.enqueue.call_args
        assert args.args[0] == "HYPOTHESIS"
        payload = args.args[1]
        assert payload["origin"] == "weekly_synthesis"
        assert payload["title"] == "v8d-momentum"
        assert payload["source_synthesis_lesson_id"] == 99

    def test_caps_at_max_n(self, synth_module) -> None:
        parsed = {"hypotheses": [{"title": f"h-{i}"} for i in range(20)]}
        with patch("sibyl.research.queue.ResearchQueue") as mock_cls:
            inst = mock_cls.return_value
            inst.enqueue.return_value = 1
            ids = synth_module._enqueue_hypotheses(
                parsed, synth_lesson_id=None, max_n=3, dry_run=False
            )
        assert len(ids) == 3
        assert inst.enqueue.call_count == 3

    def test_skips_hypotheses_without_title(self, synth_module) -> None:
        parsed = {
            "hypotheses": [
                {"title": "", "rationale": "no title"},
                {"rationale": "no title field"},  # missing 'title' key
                {"title": "ok-one", "rationale": "fine"},
            ]
        }
        with patch("sibyl.research.queue.ResearchQueue") as mock_cls:
            inst = mock_cls.return_value
            inst.enqueue.return_value = 1
            ids = synth_module._enqueue_hypotheses(parsed, synth_lesson_id=None, dry_run=False)
        assert len(ids) == 1
        assert inst.enqueue.call_count == 1

    def test_enqueue_failure_continues(self, synth_module) -> None:
        parsed = {
            "hypotheses": [
                {"title": "h1"},
                {"title": "h2"},
                {"title": "h3"},
            ]
        }
        with patch("sibyl.research.queue.ResearchQueue") as mock_cls:
            inst = mock_cls.return_value
            # First two succeed, third raises
            inst.enqueue.side_effect = [10, 11, RuntimeError("PG flap")]
            ids = synth_module._enqueue_hypotheses(parsed, synth_lesson_id=None, dry_run=False)
        # Continues past the failure, returns the two successes
        assert ids == [10, 11]

    def test_enqueue_merges_extras_into_payload(self, synth_module) -> None:
        captured = []

        class FakeQueue:
            def enqueue(self, kind, payload, caused_by_lesson_id=None):
                captured.append(payload)
                return 1

        parsed = {
            "hypotheses": [
                {
                    "title": "vol-ratio-signal",
                    "rationale": "r",
                    "domain": "equities",
                    "feature_additions": [],
                    "feature_subset": None,
                }
            ]
        }
        extras = {
            "vol-ratio-signal": {
                "lens": "formula",
                "contributing_lenses": ["formula"],
                "origin_candidate_id": "2026-07-27-formula-0",
                "source_lesson_ids": [42],
            }
        }
        with patch("sibyl.research.queue.ResearchQueue", return_value=FakeQueue()):
            ids = synth_module._enqueue_hypotheses(
                parsed, synth_lesson_id=7, max_n=5, extras=extras
            )
        assert ids == [1]
        assert captured[0]["lens"] == "formula"
        assert captured[0]["origin_candidate_id"] == "2026-07-27-formula-0"
        assert captured[0]["source_lesson_ids"] == [42]
        assert captured[0]["origin"] == "weekly_synthesis"  # legacy fields intact


# ── _write_synthesis_lesson ───────────────────────────────────────


class TestWriteSynthesisLesson:
    def test_writes_with_correct_shape(self, synth_module) -> None:
        parsed = {
            "summary": "quiet week",
            "patterns": [
                {
                    "kind": "pattern",
                    "headline": "tournament still warming",
                    "evidence": ["lesson_id 5"],
                }
            ],
            "hypotheses": [{"title": "h1"}],
        }
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.return_value = 999
            lid = synth_module._write_synthesis_lesson(parsed, source_lesson_ids=[1, 2, 3])
        assert lid == 999
        kwargs = inst.write.call_args.kwargs
        assert kwargs["source"] == "auto:weekly_synthesizer"
        assert kwargs["kind"] == "synthesis"
        assert kwargs["summary"] == "quiet week"
        assert kwargs["domain"] == "meta"
        assert kwargs["detail"]["n_source_lessons"] == 3
        assert kwargs["links"]["source_lesson_ids"] == [1, 2, 3]

    def test_truncates_long_summary(self, synth_module) -> None:
        parsed = {
            "summary": "x" * 200,
            "patterns": [],
            "hypotheses": [],
        }
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.return_value = 1
            synth_module._write_synthesis_lesson(parsed, source_lesson_ids=[])
        kwargs = inst.write.call_args.kwargs
        assert len(kwargs["summary"]) <= 120

    def test_write_failure_returns_none(self, synth_module) -> None:
        parsed = {"summary": "x", "patterns": [], "hypotheses": []}
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            inst = mock_cls.return_value
            inst.write.side_effect = RuntimeError("PG down")
            lid = synth_module._write_synthesis_lesson(parsed, source_lesson_ids=[])
        assert lid is None


# ── End-to-end via --inject-synthesis-json ────────────────────────


class TestEndToEndViaInject:
    def test_inject_path_skips_claude_and_writes(self, synth_module, tmp_path) -> None:
        # Pre-built synthesis JSON
        synth_json = {
            "summary": "test synthesis",
            "patterns": [{"headline": "pattern A"}],
            "hypotheses": [{"title": "h-test", "rationale": "r"}],
        }
        synth_path = tmp_path / "synth.json"
        synth_path.write_text(json.dumps(synth_json))

        with (
            patch.object(
                synth_module,
                "_gather_lessons",
                return_value=[{"id": 1, "summary": "x"}],
            ),
            patch.object(synth_module, "_gather_tournament_state", return_value={"present": False}),
            patch("sibyl.learning.lessons.LessonsStore") as mock_lessons,
            patch("sibyl.research.queue.ResearchQueue") as mock_queue,
        ):
            mock_lessons.return_value.write.return_value = 555
            mock_queue.return_value.enqueue.return_value = 6666
            with patch.object(sys, "argv", ["x", "--inject-synthesis-json", str(synth_path)]):
                rc = synth_module.main()
        assert rc == 0
        mock_lessons.return_value.write.assert_called_once()
        mock_queue.return_value.enqueue.assert_called_once()


# ── WS2-B plumbing ────────────────────────────────────────────────


class TestGatherLessonsKinds:
    def test_default_call_omits_kinds_kwarg(self, synth_module) -> None:
        """Echo-loop regression guard: legacy path must NOT filter kinds."""
        calls = {}

        class FakeStore:
            def list_recent(self, **kw):
                calls.update(kw)
                return []

        with patch("sibyl.learning.lessons.LessonsStore", return_value=FakeStore()):
            synth_module._gather_lessons(7)
        assert "kinds" not in calls

    def test_kinds_forwarded_when_given(self, synth_module) -> None:
        calls = {}

        class FakeStore:
            def list_recent(self, **kw):
                calls.update(kw)
                return []

        with patch("sibyl.learning.lessons.LessonsStore", return_value=FakeStore()):
            synth_module._gather_lessons(7, kinds=["anomaly"])
        assert calls["kinds"] == ["anomaly"]


class TestGatherRecentSynthesisTitles:
    def test_extracts_titles_defensively_and_caps(self, synth_module) -> None:
        class FakeLesson:
            def __init__(self, detail):
                self._d = detail

            def to_dict(self):
                return {"detail": self._d}

        good = [FakeLesson({"hypotheses": [{"title": f"t-{i}"}]}) for i in range(35)]
        malformed = [
            FakeLesson({}),
            FakeLesson({"hypotheses": "junk"}),
            FakeLesson(None),
        ]
        # Malformed rows interleaved among the first 10 good rows so the
        # cap-break can't make them unreachable — they must actually be
        # skipped by the defensive isinstance checks, not just absent.
        rows = good[:5] + malformed + good[5:]

        class FakeStore:
            def list_recent(self, **kw):
                assert kw["kinds"] == ["synthesis"] and kw["days"] == 28
                return rows

        with patch("sibyl.learning.lessons.LessonsStore", return_value=FakeStore()):
            titles = synth_module._gather_recent_synthesis_titles()
        assert titles[:2] == ["t-0", "t-1"]  # newest-first order preserved
        assert len(titles) == 30  # capped, malformed rows skipped


class TestCallLlmOllamaTemp:
    def test_temp_forwarded_to_ollama_branch(self, synth_module) -> None:
        with (
            patch.object(synth_module, "_call_claude", return_value=None),
            patch.object(synth_module, "_call_ollama", return_value="ok") as ol,
            patch.object(synth_module, "_record_provider_use"),
        ):
            out, provider = synth_module._call_llm("p", ollama_temp=0.9)
        assert out == "ok" and provider == "ollama"
        assert ol.call_args.kwargs["temperature"] == 0.9

    def test_temp_none_preserves_default(self, synth_module) -> None:
        captured = {}

        def fake_urlopen(req, timeout):
            captured["body"] = json.loads(req.data.decode())
            raise OSError("stop here")  # short-circuit after capturing body

        import urllib.request

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            synth_module._call_ollama("p", temperature=None)
        assert captured["body"]["options"]["temperature"] == 0.2


# ── WS2-B panel orchestration ─────────────────────────────────────


def _leg_json(lens_i: int) -> str:
    """Distinct valid leg output per lens index (formula/pruner/regime/transfer)."""
    shapes = [
        {
            "feature_additions": [{"name": f"nf_{lens_i}", "formula": "abs(close_return_5d)"}],
            "feature_subset": None,
        },
        {"feature_additions": [], "feature_subset": [f"stale_{lens_i}"]},
        {
            "feature_additions": [{"name": f"rg_{lens_i}", "formula": "z_score(vix, 20)"}],
            "feature_subset": None,
        },
        {"feature_additions": [], "feature_subset": None},
    ]
    hyp = {
        "title": f"leg-{lens_i}-completely-distinct-idea-{'x' * lens_i}",
        "rationale": f"unique rationale body number {lens_i} "
        + " ".join(f"word{lens_i}{j}" for j in range(6)),
        "domain": "equities",
        "source_lesson_ids": [42],
        **shapes[lens_i],
    }
    return json.dumps({"summary": "s", "patterns": [], "hypotheses": [hyp]})


LESSONS_STUB = [{"id": 42, "summary": "x", "created_at": "2026-07-20T10:00:00+00:00"}]


def _run_main_panel(synth_module, argv_extra, llm_side_effect):
    """Drive main() with panel flags, everything below _call_llm mocked."""
    written = {}
    enqueued = []

    # **kwargs so a new writer kwarg (e.g. source_verdict_ids) does not break
    # every panel test that stubs this.
    def fake_write(parsed, *, source_lesson_ids, panel=None, **kwargs):
        written.update({"parsed": parsed, "panel": panel})
        return 77

    def fake_enqueue(parsed, *, synth_lesson_id, max_n, dry_run=False, extras=None):
        enqueued.append({"parsed": parsed, "extras": extras})
        return [1]

    with (
        patch.object(synth_module, "_gather_lessons", return_value=LESSONS_STUB) as gl,
        patch.object(synth_module, "_gather_tournament_state", return_value={"present": False}),
        patch.object(synth_module, "_gather_conditioning_eval", return_value={"present": False}),
        patch.object(synth_module, "_gather_recent_synthesis_titles", return_value=["old-t"]),
        patch.object(synth_module, "_call_llm", side_effect=llm_side_effect) as llm,
        patch.object(synth_module, "_write_synthesis_lesson", side_effect=fake_write),
        patch.object(synth_module, "_enqueue_hypotheses", side_effect=fake_enqueue),
        patch.object(sys, "argv", ["weekly_lessons_synthesis.py", *argv_extra]),
    ):
        rc = synth_module.main()
    return rc, written, enqueued, gl, llm


class TestPanelPath:
    def test_full_panel_end_to_end(self, synth_module) -> None:
        outs = [(_leg_json(i), "claude") for i in range(4)]
        rc, written, enqueued, gl, llm = _run_main_panel(synth_module, ["--panel", "4"], outs)
        assert rc == 0
        assert llm.call_count == 4
        # panel gather excludes synthesis kind
        # 2 calls: the unconditional legacy-shape gather at the top of
        # main() (kept for --panel-0 byte-identity) + the panel branch's
        # kinds-allowlisted re-gather. The kinds-aware call is the LAST one.
        panel_call = gl.call_args_list[-1]
        assert "synthesis" not in (panel_call.kwargs.get("kinds") or [])
        assert panel_call.kwargs.get("kinds")  # explicit allowlist present
        # provenance
        panel = written["panel"]
        assert panel["tier"] == "full_panel"
        assert len(panel["legs"]) == 4
        assert len(panel["candidates"]) == 4
        # final shape is legacy — no enrichment leakage
        for h in written["parsed"]["hypotheses"]:
            assert "source_lesson_ids" not in h and "lens" not in h
        # ticket extras carry enrichment
        extras = enqueued[0]["extras"]
        any_extra = next(iter(extras.values()))
        assert set(any_extra) == {
            "lens",
            "contributing_lenses",
            "origin_candidate_id",
            "source_lesson_ids",
        }

    def test_degraded_panel_two_legs(self, synth_module) -> None:
        outs = [(_leg_json(0), "claude"), (None, "none"), (_leg_json(2), "ollama"), (None, "none")]
        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4"], outs)
        assert rc == 0
        assert written["panel"]["tier"] == "degraded_panel"
        outcomes = [leg["outcome"] for leg in written["panel"]["legs"]]
        assert outcomes.count("provider_none") == 2
        legs = written["panel"]["legs"]
        ok_legs = [leg for leg in legs if leg["outcome"] == "ok"]
        assert all(leg["ollama_temp"] is None for leg in ok_legs if leg["provider"] == "claude")
        ollama_legs = [leg for leg in legs if leg["provider"] == "ollama"]
        assert all(isinstance(leg["ollama_temp"], float) for leg in ollama_legs)
        assert all(
            {"n_dropped_axis", "n_dropped_title", "n_dropped_oversize"} <= set(leg) for leg in legs
        )

    def test_zero_legs_exit_1(self, synth_module) -> None:
        outs = [(None, "none")] * 4
        rc, written, enqueued, *_ = _run_main_panel(synth_module, ["--panel", "4"], outs)
        assert rc == 1 and not written and not enqueued

    def test_quiet_week_two_parsed_zero_candidates(self, synth_module) -> None:
        empty = json.dumps({"summary": "q", "patterns": [], "hypotheses": []})
        outs = [(empty, "claude"), (empty, "claude"), (None, "none"), (None, "none")]
        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4"], outs)
        assert rc == 0
        assert written["parsed"]["summary"] == "quiet week, no new themes"
        assert written["panel"]["tier"] == "degraded_panel"

    def test_panel_0_byte_identical_legacy(self, synth_module) -> None:
        """THE regression guard: --panel 0 must produce exactly today's prompt."""
        captured = {}

        def fake_llm(prompt, **kw):
            captured["prompt"] = prompt
            captured.setdefault("n", 0)
            captured["n"] += 1
            return json.dumps({"summary": "s", "patterns": [], "hypotheses": []}), "claude"

        with (
            patch.object(synth_module, "_gather_lessons", return_value=LESSONS_STUB) as gl,
            patch.object(synth_module, "_gather_tournament_state", return_value={"present": False}),
            patch.object(
                synth_module, "_gather_conditioning_eval", return_value={"present": False}
            ),
            patch.object(synth_module, "_call_llm", side_effect=fake_llm),
            patch.object(synth_module, "_write_synthesis_lesson", return_value=1),
            patch.object(synth_module, "_enqueue_hypotheses", return_value=[]),
            patch.object(sys, "argv", ["weekly_lessons_synthesis.py"]),
        ):
            rc = synth_module.main()
        assert rc == 0 and captured["n"] == 1
        expected = synth_module._build_synthesis_prompt(
            LESSONS_STUB, {"present": False}, max_hypotheses=5, conditioning={"present": False}
        )
        assert captured["prompt"] == expected  # byte-identical
        assert gl.call_args.kwargs.get("kinds") is None or "kinds" not in gl.call_args.kwargs


class TestFallbackAndJudge:
    def test_one_leg_triggers_fallback_with_extension_and_antilist(self, synth_module) -> None:
        prompts = []

        def llm(prompt, **kw):
            prompts.append(prompt)
            if len(prompts) <= 4:
                # only leg 1 parses; legs 2-4 fail
                return (_leg_json(0), "claude") if len(prompts) == 1 else (None, "none")
            return json.dumps(
                {
                    "summary": "fb",
                    "patterns": [],
                    "hypotheses": [
                        {
                            "title": "fallback-idea",
                            "rationale": "r",
                            "domain": "equities",
                            "feature_additions": [],
                            "feature_subset": None,
                            "source_lesson_ids": [42],
                        }
                    ],
                }
            ), "claude"

        rc, written, enqueued, gl, _ = _run_main_panel(
            synth_module, ["--panel", "4", "--judge"], llm
        )
        assert rc == 0
        assert len(prompts) == 5  # 4 legs + 1 fallback call
        fb = prompts[4]
        assert synth_module.EXTENSION_INSTRUCTION in fb  # ticket contract survives
        assert "ALREADY PROPOSED" in fb  # anti-list survives
        panel = written["panel"]
        assert panel["tier"] == "single_shot_fallback"
        assert len(panel["legs"]) == 5  # 4 leg attempts + the fallback outcome
        assert panel["legs"][-1]["lens"] == "fallback"
        assert panel["legs"][-1]["outcome"] == "ok"
        assert panel["candidates"][0]["lens"] == "fallback"
        extras = enqueued[0]["extras"]
        assert extras["fallback-idea"]["lens"] == "fallback"
        assert extras["fallback-idea"]["origin_candidate_id"].endswith("-fallback-0")
        # --judge ignored on this tier: no 6th call happened
        assert len(prompts) == 5

    def test_one_leg_zero_candidates_still_falls_back(self, synth_module) -> None:
        """Kimi #1 precedence: exactly-1-parsed → fallback even with 0 candidates."""
        empty = json.dumps({"summary": "q", "patterns": [], "hypotheses": []})
        calls = {"n": 0}

        def llm(prompt, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return empty, "claude"
            if calls["n"] <= 4:
                return None, "none"
            return empty, "claude"  # fallback also quiet

        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4"], llm)
        assert rc == 0 and calls["n"] == 5
        assert written["panel"]["tier"] == "single_shot_fallback"

    def test_judge_fires_over_5_clusters_and_caps(self, synth_module) -> None:
        judge_prompts = []

        def llm(prompt, **kw):
            if prompt.startswith("You are a blind judge"):
                judge_prompts.append(prompt)
                # keep every label with flat scores → cap must trim to 5
                import re as _re

                labels = _re.findall(r'"(c\d+)"', prompt)
                return json.dumps(
                    {
                        lab: {
                            "novelty": 3,
                            "evidence": 3,
                            "computability": 3,
                            "keep": True,
                            "drop_reason": "",
                        }
                        for lab in set(labels)
                    }
                ), "claude"
            # each leg returns 2 distinct hypotheses → 8 candidates, 8 clusters
            i = min(llm.calls, 3)
            llm.calls += 1
            body = json.loads(_leg_json(i))
            h2 = dict(body["hypotheses"][0])
            h2["title"] = f"second-{i}-totally-other-thing"
            h2["rationale"] = f"other mechanism entirely {i} " + " ".join(
                f"tok{i}{j}" for j in range(6)
            )
            body["hypotheses"].append(h2)
            return json.dumps(body), "claude"

        llm.calls = 0

        rc, written, enqueued, *_ = _run_main_panel(synth_module, ["--panel", "4", "--judge"], llm)
        assert rc == 0
        assert len(judge_prompts) == 1
        assert len(written["parsed"]["hypotheses"]) <= 5
        assert written["panel"]["judge"] is not None
        assert written["panel"]["judge"]["provider"] == "claude"

    def test_judge_malformed_falls_back_to_ranker(self, synth_module) -> None:
        def llm(prompt, **kw):
            if prompt.startswith("You are a blind judge"):
                return "not json at all", "claude"
            i = min(llm.calls, 3)
            llm.calls += 1
            body = json.loads(_leg_json(i))
            h2 = dict(body["hypotheses"][0])
            h2["title"] = f"second-{i}-totally-other-thing"
            h2["rationale"] = f"other mechanism entirely {i} " + " ".join(
                f"tok{i}{j}" for j in range(6)
            )
            body["hypotheses"].append(h2)
            return json.dumps(body), "claude"

        llm.calls = 0

        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4", "--judge"], llm)
        assert rc == 0
        assert written["panel"]["judge"]["outcome"] == "parse_fail"
        assert len(written["parsed"]["hypotheses"]) <= 5  # ranker still capped

    def test_judge_with_panel_0_warns_and_noops(self, synth_module) -> None:
        def llm(prompt, **kw):
            return json.dumps({"summary": "s", "patterns": [], "hypotheses": []}), "claude"

        with (
            patch.object(synth_module, "_gather_lessons", return_value=LESSONS_STUB),
            patch.object(synth_module, "_gather_tournament_state", return_value={"present": False}),
            patch.object(
                synth_module, "_gather_conditioning_eval", return_value={"present": False}
            ),
            patch.object(synth_module, "_call_llm", side_effect=llm) as mock_llm,
            patch.object(synth_module, "_write_synthesis_lesson", return_value=1),
            patch.object(synth_module, "_enqueue_hypotheses", return_value=[]),
            patch.object(sys, "argv", ["weekly_lessons_synthesis.py", "--judge"]),
        ):
            rc = synth_module.main()
        assert rc == 0 and mock_llm.call_count == 1  # legacy single call, judge ignored

    def test_judge_all_keep_false_keeps_ranker_output(self, synth_module) -> None:
        def llm(prompt, **kw):
            if prompt.startswith("You are a blind judge"):
                import re as _re

                labels = set(_re.findall(r'"(c\d+)"', prompt))
                return json.dumps(
                    {
                        lab: {
                            "novelty": 1,
                            "evidence": 1,
                            "computability": 1,
                            "keep": False,
                            "drop_reason": "weak",
                        }
                        for lab in labels
                    }
                ), "claude"
            i = min(llm.calls, 3)
            llm.calls += 1
            body = json.loads(_leg_json(i))
            h2 = dict(body["hypotheses"][0])
            h2["title"] = f"second-{i}-totally-other-thing"
            h2["rationale"] = f"other mechanism entirely {i} " + " ".join(
                f"tok{i}{j}" for j in range(6)
            )
            body["hypotheses"].append(h2)
            return json.dumps(body), "claude"

        llm.calls = 0

        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4", "--judge"], llm)
        assert rc == 0
        # empty kept → reps unchanged → ranker still selects/caps
        assert written["panel"]["judge"]["outcome"] == "ok"
        assert 1 <= len(written["parsed"]["hypotheses"]) <= 5

    def test_judge_array_response_is_parse_fail(self, synth_module) -> None:
        def llm(prompt, **kw):
            if prompt.startswith("You are a blind judge"):
                return json.dumps([{"label": "c1", "keep": True}]), "claude"  # array, not object
            i = min(llm.calls, 3)
            llm.calls += 1
            body = json.loads(_leg_json(i))
            h2 = dict(body["hypotheses"][0])
            h2["title"] = f"second-{i}-totally-other-thing"
            h2["rationale"] = f"other mechanism entirely {i} " + " ".join(
                f"tok{i}{j}" for j in range(6)
            )
            body["hypotheses"].append(h2)
            return json.dumps(body), "claude"

        llm.calls = 0

        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4", "--judge"], llm)
        assert rc == 0
        assert written["panel"]["judge"]["outcome"] == "parse_fail"
        assert len(written["parsed"]["hypotheses"]) <= 5  # ranker fallback capped

    def test_judge_provider_failure_is_provider_none(self, synth_module) -> None:
        def llm(prompt, **kw):
            if prompt.startswith("You are a blind judge"):
                return None, "none"  # provider failure, not a parse failure
            i = min(llm.calls, 3)
            llm.calls += 1
            body = json.loads(_leg_json(i))
            h2 = dict(body["hypotheses"][0])
            h2["title"] = f"second-{i}-totally-other-thing"
            h2["rationale"] = f"other mechanism entirely {i} " + " ".join(
                f"tok{i}{j}" for j in range(6)
            )
            body["hypotheses"].append(h2)
            return json.dumps(body), "claude"

        llm.calls = 0

        rc, written, *_ = _run_main_panel(synth_module, ["--panel", "4", "--judge"], llm)
        assert rc == 0
        assert written["panel"]["judge"]["outcome"] == "provider_none"
        assert len(written["parsed"]["hypotheses"]) <= 5  # ranker fallback


class TestPanelGateRiders:
    def test_panel_rejects_out_of_range(self, synth_module) -> None:
        import pytest as _pytest

        for bad in ("-1", "5"):
            with (
                patch.object(sys, "argv", ["weekly_lessons_synthesis.py", "--panel", bad]),
                _pytest.raises(SystemExit) as exc,
            ):
                synth_module.main()
            assert exc.value.code == 2  # argparse usage error

    def test_panel_abort_emits_json_error_line(self, synth_module, capsys) -> None:
        outs = [(None, "none")] * 4
        rc, *_ = _run_main_panel(synth_module, ["--panel", "4"], outs)
        assert rc == 1
        out_lines = [ln for ln in capsys.readouterr().out.strip().splitlines() if ln]
        last = json.loads(out_lines[-1])
        assert last == {"synthesis_lesson_id": None, "error": "panel_abort"}
