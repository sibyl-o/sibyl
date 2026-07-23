"""Tests for the R-strategy retirement CLI (wave-2 P0 T13).

Retire moves the sleeve out of the weekly glob, deactivates its tournament
challenger, and enqueues a theme-autopsy AUDIT ticket (deduped caller-side).
It must NEVER touch the append-only ``strategy_trials`` ledger — Task 5's
ever-tried floor is what makes culling honest, and a retirement path that
decremented it would let a re-registered dud dodge the DSR multiple-testing
penalty it already accrued.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

# scripts/ is not an importable package — load the retire module by path.
_RETIRE = Path(__file__).resolve().parents[3] / "scripts" / "retire_r_strategy.py"
_spec = importlib.util.spec_from_file_location("retire_r_strategy", _RETIRE)
assert _spec and _spec.loader
retire_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(retire_mod)


def test_retire_moves_deactivates_and_tickets(tmp_path, monkeypatch):
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    (r_dir / "roster.toml").write_text('[dud]\nkind = "strategy"\ntheme = "xsec"\n')
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="dud", parent_model_id=""))

    tickets = []

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            tickets.append((kind, payload))
            return 1

    retire_mod.retire(
        "dud",
        reason="8 rounds PSR<0.30",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=FakeQueue(),
        dedup=None,
    )
    assert not (r_dir / "dud.R").exists()
    assert (r_dir / "retired" / "dud.R").exists()
    t2 = StrategyTournament(domain="rstrat", state_path=state)
    assert t2.state.challengers["dud"]["active"] is False
    assert tickets and tickets[0][0] == "AUDIT"
    assert tickets[0][1]["theme"] == "xsec"
    assert tickets[0][1]["verdict_required"] == ["abandon", "mutate", "successor"]


def test_retire_without_queue_still_moves(tmp_path):
    from sibyl.research.strategy_tournament import StrategyTournament

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    StrategyTournament(domain="rstrat", state_path=state)  # empty state
    retire_mod.retire(
        "dud", reason="x", r_dir=str(r_dir), state_path=str(state), queue=None, dedup=None
    )
    assert (r_dir / "retired" / "dud.R").exists()


def test_retire_dedup_skips_ticket_when_recently_seen(tmp_path):
    """A recently-seen dedup key must skip the enqueue — no duplicate autopsy."""
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="dud", parent_model_id=""))

    tickets = []

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            tickets.append((kind, payload))
            return 1

    class FakeDedup:
        def is_recently_seen(self, key, window_s):
            assert key == "rstrat_cull:dud"
            return True

        def record(self, **kw):
            raise AssertionError("record() must not be called when already seen")

    retire_mod.retire(
        "dud",
        reason="x",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=FakeQueue(),
        dedup=FakeDedup(),
    )
    assert tickets == []


def test_retire_dedup_records_after_successful_enqueue(tmp_path):
    """Not-recently-seen -> ticket enqueued -> dedup.record() called with the
    real PgDedupStore.record keyword-only signature (key/ticket_id/kind/origin/
    payload), not positionally."""
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="dud", parent_model_id=""))

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            return 42

    recorded = {}

    class FakeDedup:
        def is_recently_seen(self, key, window_s):
            return False

        def record(self, *, key, ticket_id, kind=None, origin=None, payload=None):
            recorded["key"] = key
            recorded["ticket_id"] = ticket_id
            recorded["kind"] = kind
            recorded["origin"] = origin
            recorded["payload"] = payload

    retire_mod.retire(
        "dud",
        reason="x",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=FakeQueue(),
        dedup=FakeDedup(),
    )
    assert recorded["key"] == "rstrat_cull:dud"
    assert recorded["ticket_id"] == 42
    assert recorded["kind"] == "AUDIT"
    assert recorded["origin"] == "rstrat_cull"


def test_retire_missing_challenger_warns_and_continues(tmp_path, capsys):
    """No registered challenger for the name -> warn, still move + still ticket."""
    from sibyl.research.strategy_tournament import StrategyTournament

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    StrategyTournament(domain="rstrat", state_path=state)  # empty state, no challenger

    tickets = []

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            tickets.append((kind, payload))
            return 7

    retire_mod.retire(
        "dud",
        reason="x",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=FakeQueue(),
        dedup=None,
    )
    assert (r_dir / "retired" / "dud.R").exists()
    assert tickets and tickets[0][0] == "AUDIT"
    out = capsys.readouterr().out
    assert "not in tournament state" in out.lower() or "warning" in out.lower()


def test_retire_missing_source_file_warns_and_continues(tmp_path, capsys):
    """Sleeve already moved / typo'd name -> warn, don't crash; other actions
    (deactivate, ticket) still proceed."""
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="ghost", parent_model_id=""))

    retire_mod.retire(
        "ghost",
        reason="x",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=None,
        dedup=None,
    )
    t2 = StrategyTournament(domain="rstrat", state_path=state)
    assert t2.state.challengers["ghost"]["active"] is False
    out = capsys.readouterr().out
    assert "warning" in out.lower()


def test_retire_never_touches_strategy_trials(tmp_path, monkeypatch):
    """The ever-tried ledger is append-only — retirement must never read or
    write it. Guard both entry points with a sentinel that fails loudly on
    ANY attribute access."""
    import sibyl.research.strategy_trials as strategy_trials
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    def _forbidden(*a, **kw):
        raise AssertionError("retire must not touch strategy_trials")

    monkeypatch.setattr(strategy_trials, "register_seed_trial", _forbidden)
    monkeypatch.setattr(strategy_trials, "domain_n_trials", _forbidden)

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "dud.R").write_text("# sleeve")
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="dud", parent_model_id=""))

    retire_mod.retire(
        "dud",
        reason="x",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=None,
        dedup=None,
    )

    assert (r_dir / "retired" / "dud.R").exists()
    t2 = StrategyTournament(domain="rstrat", state_path=state)
    assert t2.state.challengers["dud"]["active"] is False


def test_retire_refuses_null_kind(tmp_path):
    """Frozen nulls/metas are non-cullable by design: a `kind="null"` roster
    row must make retire() refuse before it moves the file, deactivates the
    challenger, or enqueues an autopsy ticket."""
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "nullish.R").write_text("# frozen null sleeve")
    (r_dir / "roster.toml").write_text('[nullish]\nkind = "null"\ntheme = "xsec"\n')
    state = tmp_path / "state.json"
    t = StrategyTournament(domain="rstrat", state_path=state)
    t.register_challenger(ChallengerSpec(name="nullish", parent_model_id=""))

    tickets = []

    class FakeQueue:
        def enqueue(self, kind, payload, **kw):
            tickets.append((kind, payload))
            return 1

    retire_mod.retire(
        "nullish",
        reason="8 rounds PSR<0.30",
        r_dir=str(r_dir),
        state_path=str(state),
        queue=FakeQueue(),
        dedup=None,
    )

    assert (r_dir / "nullish.R").exists()
    assert not (r_dir / "retired" / "nullish.R").exists()
    t2 = StrategyTournament(domain="rstrat", state_path=state)
    assert t2.state.challengers["nullish"]["active"] is True
    assert tickets == []
