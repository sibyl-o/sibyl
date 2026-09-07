"""Task 5: shepherd context pack — manifest, byte budget, contamination
tripwire.

`assemble()` is the Python-as-allowlist step (design doc §3.2): the campaign's
document set is `CAMPAIGN_DOCS`, a hardcoded constant — never agent search.
Every file it reads is hashed + size-counted into the manifest, tripwire-
scanned for `TRADING_MARKERS`, and the whole pack refuses (never truncates)
over `PACK_BYTE_BUDGET`.

The boundary-pin tests build fixture files whose EXACT byte size lands on
262,144/262,145 (`PACK_BYTE_BUDGET` and one over) — a coarse ~300 KB fixture
would fail under either a `>` or a `>=` comparison and wouldn't tell them
apart; only an exact-byte fixture does.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from sibyl.monitoring.shepherd_pack import (
    CAMPAIGN_DOCS,
    PACK_BYTE_BUDGET,
    TRADING_MARKERS,
    PackContaminated,
    PackEntry,
    PackTooLarge,
    assemble,
)
from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES, Adjudication
from sibyl.monitoring.verdict_ledger import Verdict

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _v(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        source="data/research/rsi_run4_a7/derivation_report.json",
        run="rsi_run4_a7",
        attempt="-",
        kind="derivation_report",
        outcome="TERMINAL",
        actionable=True,
        headline="derivation TERMINAL — terminal_non_powerable",
        content_sha256=("3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a"),
        provenance={"base_seed": 20260828},
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


def _adj(**kw: object) -> Adjudication:
    base: dict[str, object] = dict(
        identity=PILOT_IDENTITIES["a7"],
        campaign="RSI-A7",
        decided_at=2000.0,
        decision="adopt",
        chosen_option="option_a",
        pr_url="https://github.com/sibyl-o/sibyl/pull/9001",
        merge_commit_sha="deadbeef",
        operator_note="fine",
    )
    base.update(kw)
    return Adjudication(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# CAMPAIGN_DOCS / PACK_BYTE_BUDGET / TRADING_MARKERS — pinned constants
# ---------------------------------------------------------------------------


class TestPinnedConstants:
    def test_campaign_docs_pinned_verbatim(self) -> None:
        assert CAMPAIGN_DOCS == {
            "RSI-A7": [
                "docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
                "docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md",
            ],
            "RSI-A8": [
                "docs/preregistration/2026-08-07-rsi-kernel-v1.1.md",
                "docs/preregistration/2026-08-27-a8-regate-preregistration.md",
                "docs/preregistration/2026-08-30-a8-path-forward.md",
            ],
        }

    def test_pack_byte_budget_pinned(self) -> None:
        assert PACK_BYTE_BUDGET == 262144

    def test_trading_markers_pinned(self) -> None:
        assert TRADING_MARKERS == (
            "nfl_prop_ladder_snapshots",
            "model_performance_series",
            "exchanges.kalshi",
            "exchanges.alpaca",
            "festina_runs",
            "paper_trading_state",
            "KALSHI_",
            "ALPACA_",
        )

    def test_real_campaign_docs_exist_on_disk(self) -> None:
        for paths in CAMPAIGN_DOCS.values():
            for rel in paths:
                assert (_REPO_ROOT / rel).is_file(), rel


# ---------------------------------------------------------------------------
# Manifest: sha256 + bytes pinned on tmp fixtures
# ---------------------------------------------------------------------------


class TestManifest:
    def test_manifest_sha256_and_bytes_pinned_on_tmp_fixtures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        doc_content = b"kernel doc fixture content\n"
        (doc_dir / "kernel.md").write_bytes(doc_content)

        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-MANIFEST", ["docs/preregistration/kernel.md"])

        artifact_dir = tmp_path / "data" / "research" / "rsi_run4_a7"
        artifact_dir.mkdir(parents=True)
        artifact_content = b'{"terminal_finding": "x"}\n'
        artifact_path = artifact_dir / "derivation_report.json"
        artifact_path.write_bytes(artifact_content)

        pack = assemble(
            "TEST-MANIFEST",
            _v(),
            [artifact_path],
            [],
            root=tmp_path,
        )

        assert pack.campaign == "TEST-MANIFEST"
        assert len(pack.entries) == 2

        doc_entry = pack.entries[0]
        assert doc_entry == PackEntry(
            path="docs/preregistration/kernel.md",
            sha256=hashlib.sha256(doc_content).hexdigest(),
            nbytes=len(doc_content),
        )

        artifact_entry = pack.entries[1]
        assert artifact_entry == PackEntry(
            path="data/research/rsi_run4_a7/derivation_report.json",
            sha256=hashlib.sha256(artifact_content).hexdigest(),
            nbytes=len(artifact_content),
        )

        # text carries the manifest, the verdict identity, and the doc body.
        assert doc_entry.sha256 in pack.text
        assert "derivation TERMINAL" in pack.text
        assert "kernel doc fixture content" in pack.text

    def test_artifact_paths_sorted_for_determinism_regardless_of_input_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-SORT", [])
        art_dir = tmp_path / "artifacts"
        art_dir.mkdir()
        paths = []
        for name in ("zzz.json", "aaa.json", "mmm.json"):
            p = art_dir / name
            p.write_text('{"outcome": "VIABLE"}')
            paths.append(p)

        pack_forward = assemble("TEST-SORT", _v(), paths, [], root=tmp_path)
        pack_reversed = assemble("TEST-SORT", _v(), list(reversed(paths)), [], root=tmp_path)

        assert pack_forward.text == pack_reversed.text
        assert [e.path for e in pack_forward.entries] == [
            "artifacts/aaa.json",
            "artifacts/mmm.json",
            "artifacts/zzz.json",
        ]

    def test_prior_adjudications_sorted_for_determinism_regardless_of_input_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-ADJ-SORT", [])
        adj1 = _adj(decided_at=1000.0, merge_commit_sha="aaa")
        adj2 = _adj(decided_at=2000.0, merge_commit_sha="bbb")

        pack_a = assemble("TEST-ADJ-SORT", _v(), [], [adj1, adj2], root=tmp_path)
        pack_b = assemble("TEST-ADJ-SORT", _v(), [], [adj2, adj1], root=tmp_path)

        assert pack_a.text == pack_b.text
        assert pack_a.text.index("aaa") < pack_a.text.index("bbb")

    def test_no_prior_adjudications_renders_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-NO-ADJ", [])
        pack = assemble("TEST-NO-ADJ", _v(), [], [], root=tmp_path)
        assert "(none)" in pack.text


# ---------------------------------------------------------------------------
# Determinism: same verdict + same repo state => byte-identical pack
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_repeated_assemble_is_byte_identical(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        (doc_dir / "kernel.md").write_text("stable content")
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-DETERMINISM", ["docs/preregistration/kernel.md"])

        adj = _adj()
        pack1 = assemble("TEST-DETERMINISM", _v(), [], [adj], root=tmp_path)
        pack2 = assemble("TEST-DETERMINISM", _v(), [], [adj], root=tmp_path)

        assert pack1.text == pack2.text
        assert pack1.entries == pack2.entries

    def test_no_wall_clock_timestamp_in_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-NO-CLOCK", [])
        import time

        before = assemble("TEST-NO-CLOCK", _v(), [], [], root=tmp_path).text
        time.sleep(0.01)
        after = assemble("TEST-NO-CLOCK", _v(), [], [], root=tmp_path).text
        assert before == after


# ---------------------------------------------------------------------------
# Boundary pins: 262,144 passes, 262,145 raises
# ---------------------------------------------------------------------------


class TestByteBudgetBoundary:
    def test_total_262144_bytes_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        (doc_dir / "kernel.md").write_bytes(b"x" * PACK_BYTE_BUDGET)
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-BOUNDARY-OK", ["docs/preregistration/kernel.md"])

        pack = assemble("TEST-BOUNDARY-OK", _v(), [], [], root=tmp_path)
        assert sum(e.nbytes for e in pack.entries) == PACK_BYTE_BUDGET

    def test_total_262145_bytes_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        (doc_dir / "kernel.md").write_bytes(b"x" * (PACK_BYTE_BUDGET + 1))
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-BOUNDARY-OVER", ["docs/preregistration/kernel.md"])

        with pytest.raises(PackTooLarge) as exc_info:
            assemble("TEST-BOUNDARY-OVER", _v(), [], [], root=tmp_path)
        assert exc_info.value.total_nbytes == PACK_BYTE_BUDGET + 1
        assert exc_info.value.budget == PACK_BYTE_BUDGET

    def test_budget_measured_on_raw_entry_bytes_not_formatted_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pack whose raw file bytes sit exactly at budget must not be
        pushed over by the surrounding prose (headers, verdict block,
        manifest listing) — the budget applies to entry bytes only."""
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        (doc_dir / "kernel.md").write_bytes(b"x" * PACK_BYTE_BUDGET)
        monkeypatch.setitem(
            CAMPAIGN_DOCS, "TEST-BOUNDARY-PROSE", ["docs/preregistration/kernel.md"]
        )

        pack = assemble("TEST-BOUNDARY-PROSE", _v(), [], [], root=tmp_path)
        assert len(pack.text.encode("utf-8")) > PACK_BYTE_BUDGET


# ---------------------------------------------------------------------------
# Contamination tripwire
# ---------------------------------------------------------------------------


class TestTripwire:
    def test_kalshi_marker_in_doc_raises_pack_contaminated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        doc_dir = tmp_path / "docs" / "preregistration"
        doc_dir.mkdir(parents=True)
        (doc_dir / "kernel.md").write_text("this mentions KALSHI_TICKER by accident")
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-CONTAM-DOC", ["docs/preregistration/kernel.md"])

        with pytest.raises(PackContaminated) as exc_info:
            assemble("TEST-CONTAM-DOC", _v(), [], [], root=tmp_path)
        assert exc_info.value.marker == "KALSHI_"
        assert exc_info.value.path == "docs/preregistration/kernel.md"

    def test_trading_marker_in_artifact_raises_pack_contaminated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-CONTAM-ARTIFACT", [])
        art_dir = tmp_path / "artifacts"
        art_dir.mkdir()
        art_path = art_dir / "leaked.json"
        art_path.write_text('{"note": "festina_runs joined the query"}')

        with pytest.raises(PackContaminated) as exc_info:
            assemble("TEST-CONTAM-ARTIFACT", _v(), [art_path], [], root=tmp_path)
        assert exc_info.value.marker == "festina_runs"
        assert exc_info.value.path == "artifacts/leaked.json"

    def test_trading_marker_in_verdict_headline_raises_pack_contaminated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-CONTAM-VERDICT", [])
        v = _v(headline="ALPACA_KEY leaked into the headline")

        with pytest.raises(PackContaminated) as exc_info:
            assemble("TEST-CONTAM-VERDICT", v, [], [], root=tmp_path)
        assert exc_info.value.marker == "ALPACA_"

    def test_trading_marker_in_prior_adjudication_note_raises_pack_contaminated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-CONTAM-ADJ", [])
        adj = _adj(operator_note="checked model_performance_series for context")

        with pytest.raises(PackContaminated) as exc_info:
            assemble("TEST-CONTAM-ADJ", _v(), [], [adj], root=tmp_path)
        assert exc_info.value.marker == "model_performance_series"

    def test_dry_run_real_a7_docs_pass_tripwire(self) -> None:
        pack = assemble("RSI-A7", _v(), [], [], root=_REPO_ROOT)
        assert len(pack.entries) == 2

    def test_dry_run_real_a8_docs_pass_tripwire(self) -> None:
        pack = assemble(
            "RSI-A8",
            _v(run="rsi_run4_a8", headline="a8 identification memo"),
            [],
            [],
            root=_REPO_ROOT,
        )
        assert len(pack.entries) == 3

    def test_dry_run_zero_hits_across_all_four_unique_docs(self) -> None:
        """The adjudicator's pre-verified claim, replayed directly: grep every
        unique doc across both campaigns for every marker and assert none
        hit — independent of assemble()'s own tripwire, so a bug in the
        tripwire call site can't hide a real contamination."""
        unique_docs: set[str] = set()
        for paths in CAMPAIGN_DOCS.values():
            unique_docs.update(paths)
        assert len(unique_docs) == 4

        for rel in unique_docs:
            text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
            for marker in TRADING_MARKERS:
                assert marker not in text, f"{marker!r} found in {rel}"


# ---------------------------------------------------------------------------
# Unknown campaign
# ---------------------------------------------------------------------------


class TestUnknownCampaign:
    def test_unknown_campaign_raises_key_error(self, tmp_path: Path) -> None:
        with pytest.raises(KeyError):
            assemble("RSI-NOT-A-REAL-CAMPAIGN", _v(), [], [], root=tmp_path)


# ---------------------------------------------------------------------------
# artifact_path outside root
# ---------------------------------------------------------------------------


class TestArtifactPathOutsideRoot:
    def test_absolute_artifact_path_outside_root_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-OUTSIDE-ABS", [])
        outside = tmp_path.parent / "definitely_outside_root.json"
        outside.write_text("{}")
        try:
            with pytest.raises(ValueError, match="outside root"):
                assemble("TEST-OUTSIDE-ABS", _v(), [outside], [], root=tmp_path)
        finally:
            outside.unlink()

    def test_dotdot_artifact_path_outside_root_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-OUTSIDE-DOTDOT", [])
        escaping = Path("..") / "definitely_outside_root_dotdot.json"
        sibling = tmp_path.parent / "definitely_outside_root_dotdot.json"
        sibling.write_text("{}")
        try:
            with pytest.raises(ValueError, match="outside root"):
                assemble("TEST-OUTSIDE-DOTDOT", _v(), [escaping], [], root=tmp_path)
        finally:
            sibling.unlink()

    def test_artifact_path_inside_root_via_relative_dotdot_is_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `..` that still resolves inside `root` (e.g. from a nested
        subdir back up to a sibling still under root) is not a violation —
        only escaping `root` itself is."""
        monkeypatch.setitem(CAMPAIGN_DOCS, "TEST-INSIDE-DOTDOT", [])
        (tmp_path / "sub").mkdir()
        (tmp_path / "artifact.json").write_text("{}")
        relative = Path("sub") / ".." / "artifact.json"

        pack = assemble("TEST-INSIDE-DOTDOT", _v(), [relative], [], root=tmp_path)
        assert pack.entries[0].path == "artifact.json"


# ---------------------------------------------------------------------------
# Mutation: disable tripwire -> contamination test reddens
# ---------------------------------------------------------------------------
# Run manually per the task brief (not part of the standing green suite):
#
#   In shepherd_pack._check_tripwire, replace the body with `return` (a
#   no-op), then re-run:
#
#     ./.venv/bin/pytest tests/unit/monitoring/test_shepherd_pack.py -q \
#       -p no:cacheprovider
#
#   Expected: exactly the four TestTripwire::test_*_raises_pack_contaminated
#   tests redden (contamination is no longer detected), all others stay
#   green. Revert; confirm the file is byte-identical to its pre-mutation
#   state and the suite is fully green again.
