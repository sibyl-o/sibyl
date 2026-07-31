"""End-to-end round trip for the Aug-19 §4 kill path (2026-07-31).

WHY THIS FILE EXISTS
--------------------
The kill path was DEAD CODE. `_load_kill_states` returned `{}` on every run
because the writer and the reader disagreed FOUR independent ways:

  1. top-level key      writer `verdicts`            reader `strategies`
  2. value shape        writer a LIST                reader a DICT (`.items()`)
  3. field name         writer `kill_recommended`    reader `kill`/`recommend_kill`
  4. THE KEY ITSELF     writer the BARE manifest name (`KillVerdict.strategy =
                        row.name`), reader the STEM (`ocaml_{name}` for ocaml
                        runners). Every active options arm is runner="ocaml", so
                        the two key sets did not intersect AT ALL — meaning a fix
                        to (1)-(3) alone would still have matched nothing.

A fail-soft `except` made the result indistinguishable from a legitimate
"no kills" state, so nothing ever failed. It was found by reading the code.

Each side had tests. Neither side had a test that ran the REAL writer and the
REAL reader against each other — which is precisely the gap that let four
mismatches accumulate. That is what this file is: no hand-built payloads, no
reimplementation of either shape.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from sibyl.trading.sleeves.manifest import ManifestRow, sleeve_stem

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

import generate_decision_look as gdl  # noqa: E402
from write_options_sleeve_returns import run_once  # noqa: E402


def _ocaml_row(name: str) -> ManifestRow:
    return ManifestRow(
        name=name,
        runner="ocaml",  # the case where stem != name; every real arm is ocaml
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="sleeve drawdown > 20% of the $10k base",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )


def _blown_out_trade_log(tmp_path: Path) -> Path:
    """One short put marked far against us -> drawdown trips the kill criterion."""
    p = tmp_path / "trades.jsonl"
    p.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-01T00:00:00Z",
                "request_id": "r1",
                "strategy": "csp",
                "underlying": "AAPL",
                "legs": [
                    {
                        "symbol": "AAPL270117P00200000",
                        "side": "sell",
                        "qty": 1,
                        "limit_price_cents": 300,
                    }
                ],
                "status": "filled",
                "fill_price_cents": 300,
                "filled_quantity": 1,
                "order_id": "o1",
                "error": None,
            }
        )
        + "\n"
    )
    return p


def _run_writer(tmp_path: Path, row: ManifestRow) -> Path:
    class _Snap:  # the short put blew out to $25.00 -> mark 250_000c/contract
        bid_price, ask_price, last_price = 24.90, 25.10, 25.00

    async def blown_out(symbols):
        return {s: _Snap() for s in symbols}

    summary = asyncio.run(
        run_once(
            trade_log=_blown_out_trade_log(tmp_path),
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=blown_out,
            db=None,
            kill_rows={row.name: row},
        )
    )
    assert summary["kill_recommended"] == [row.name], "fixture did not trip the kill criterion"
    return tmp_path / "kill_recommendations.json"


class TestKillPathRoundTrip:
    def test_the_reader_actually_sees_a_kill_the_writer_recorded(self, tmp_path):
        """THE test whose absence let four mismatches accumulate.

        Real writer -> real artifact on disk -> real reader. If any of the four
        disagreements returns, this goes red.
        """
        row = _ocaml_row("csp")
        kill_path = _run_writer(tmp_path, row)

        states = gdl._load_kill_states(kill_path)

        stem = sleeve_stem(row)
        assert stem == "ocaml_csp", "fixture must exercise the stem != name case"
        assert states.get(stem) is True, (
            f"reader saw {states!r}; the writer recorded a kill for {row.name!r} "
            f"which the look looks up as {stem!r}"
        )

    def test_bare_name_is_NOT_the_key(self, tmp_path):
        """Mismatch (4), pinned directly: keying by the bare manifest name is
        what made the fix-the-field-name-only repair still match nothing."""
        row = _ocaml_row("csp")
        states = gdl._load_kill_states(_run_writer(tmp_path, row))
        assert "csp" not in states, "the look keys by stem; a bare-name key would never match"

    def test_portal_shape_is_preserved(self, tmp_path):
        """The fix had to be ADDITIVE.

        `GET /api/portal/kill-recommendations` returns this payload UNRESHAPED —
        the on-disk shape IS the API shape — and portal/pages/pulse.html's kill
        board requires `Array.isArray(kr.verdicts)`, filters
        `v.kill_recommended === true`, and prints `v.strategy`. Renaming
        `verdicts` to `strategies` would have failed that card silently to its
        empty state: fixing one dead readout by killing a live one.
        """
        row = _ocaml_row("csp")
        payload = json.loads(_run_writer(tmp_path, row).read_text())

        assert isinstance(payload["verdicts"], list)
        v = next(x for x in payload["verdicts"] if x["strategy"] == "csp")
        assert v["kill_recommended"] is True
        assert {"generated_at", "as_of"} <= payload.keys()

    def test_both_views_agree(self, tmp_path):
        """The added `strategies` map must be a re-KEYING of `verdicts`, never a
        second computation that could drift from it."""
        row = _ocaml_row("csp")
        payload = json.loads(_run_writer(tmp_path, row).read_text())

        by_stem = payload["strategies"]
        assert set(by_stem) == {sleeve_stem(row)}
        assert by_stem[sleeve_stem(row)] == next(
            v for v in payload["verdicts"] if v["strategy"] == row.name
        )

    def test_stale_pre_fix_artifact_is_REFUSED_not_read_as_no_kills(self, tmp_path):
        """The bug reappearing through a stale file.

        A pre-fix artifact has `verdicts` but no `strategies`, so the loop never
        runs and a REAL kill reads as {} — exactly the failure being repaired.
        Verified before the fix: an artifact recording a 193.4%-of-base drawdown
        returned {}.

        An earlier revision of THIS fix "handled" that with legacy field-name
        aliases, which were unreachable dead code (the loop iterates
        `strategies`, which such a file lacks) and merely looked defensive.

        Refuse rather than compensate: the artifact is regenerated daily, so a
        pre-fix file at look time means the pipeline is broken, and a broken
        pipeline must not read as "nothing to kill".
        """
        import pytest

        stale = tmp_path / "kill_recommendations.json"
        stale.write_text(
            json.dumps(
                {
                    "generated_at": "x",
                    "as_of": "y",
                    "verdicts": [
                        {"strategy": "csp", "kill_recommended": True, "reasons": ["drawdown"]}
                    ],
                }
            )
        )
        with pytest.raises(ValueError, match="predates the kill-path repair"):
            gdl._load_kill_states(stale)

    def test_no_kill_reads_as_no_kill(self, tmp_path):
        """The honest negative: a legitimate no-kill state must still read as
        no-kill. The bug's whole camouflage was being indistinguishable from
        this, so it needs its own assertion rather than being assumed."""
        empty = tmp_path / "kill_recommendations.json"
        empty.write_text(
            json.dumps({"generated_at": "x", "as_of": "y", "verdicts": [], "strategies": {}})
        )
        assert gdl._load_kill_states(empty) == {}

    def test_missing_file_never_fabricates_a_kill(self, tmp_path):
        assert gdl._load_kill_states(tmp_path / "nope.json") == {}


class TestFamilyIsEvaluatedAsAFamily:
    """A python-runner arm must be evaluated too (#1601, option b).

    Before: kill_rows was `get_active(rows, runner="ocaml", ...)` and the loop
    iterated `states` (the arms fed by the OPTIONS trade log, i.e. the ocaml
    ones). So `vrp_harvest_paper` was STRUCTURALLY unkillable — and per §5 a
    non-evaluable, non-killed sleeve permanently BLOCKS the campaign FALSIFIED
    branch, letting one arm hold the whole campaign in CONTINUATION.

    Repairing the ocaml arms alone would have created an intra-family asymmetry
    that did not previously exist. Uniformly-broken is at least uniform.
    """

    def _python_row(self, name: str) -> ManifestRow:
        # Mirrors the real vrp_harvest_paper row: a PSR floor, and NO
        # max_drawdown_pct — its manifest deliberately pre-registers only the
        # PSR criterion.
        return ManifestRow(
            name=name,
            runner="python",
            domain="options",
            status="active",
            thesis="t",
            benchmark="b",
            cost_model="c",
            min_sample=30,
            kill_criteria="PSR < 0.2 after 60 daily obs",
            psr_floor=0.2,
            kill_min_obs=60,
            max_drawdown_pct=None,
        )

    def test_a_python_arm_appears_in_the_artifact(self, tmp_path):
        """It need not be KILLED — it must be EVALUATED. Absence from the
        artifact is what made it permanently unkillable."""
        ocaml = _ocaml_row("csp")
        py = self._python_row("vrp_paper")

        class _Snap:
            bid_price, ask_price, last_price = 24.90, 25.10, 25.00

        async def blown_out(symbols):
            return {s: _Snap() for s in symbols}

        asyncio.run(
            run_once(
                trade_log=_blown_out_trade_log(tmp_path),
                sleeves_dir=tmp_path / "sleeves",
                out_dir=tmp_path / "returns",
                state_path=str(tmp_path / "state.json"),
                as_of="2026-07-01",
                snapshot_fn=blown_out,
                db=None,
                kill_rows={ocaml.name: ocaml, py.name: py},
            )
        )
        payload = json.loads((tmp_path / "kill_recommendations.json").read_text())
        names = {v["strategy"] for v in payload["verdicts"]}
        assert py.name in names, (
            "the python arm was not evaluated at all — it is structurally unkillable, "
            "and per §5 that permanently blocks the campaign FALSIFIED branch"
        )
        # And it is reachable under its STEM (bare, since runner != ocaml).
        assert sleeve_stem(py) in payload["strategies"]

    def test_a_row_declaring_no_drawdown_floor_is_not_killed_for_drawdown(self, tmp_path):
        """Widening WHO is evaluated must not widen WHAT they are evaluated
        against: the python row declares no max_drawdown_pct, so the drawdown
        criterion must stay silent for it even on a blown-out book."""
        from sibyl.trading.sleeves.kill_criteria import evaluate_kill

        py = self._python_row("vrp_paper")
        v = evaluate_kill(py, [1_000_000, 1], psr=None, n_obs=0)  # catastrophic NAV
        assert v.kill_recommended is False
        assert not any("drawdown" in r for r in v.reasons)
