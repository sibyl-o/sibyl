"""A live config must have no twin that could be mistaken for it.

/etc/sibyl carries hyphen/underscore pairs of LIVE files whose contents differ by
whole eras of configuration, and only `ExecStart` says which is real:

    paper-mlb.toml     bayesian_blend = 0.0   # ADR-025: leak-era posterior
    paper_mlb.toml     bayesian_blend = 0.4   + model_dir = models/mlb_v2

Copying the orphan over the live file would silently re-enable the leak-era
posterior that ADR-025 deliberately disabled. The equities pair flips
`exchange = "paper"` to `"alpaca"` and `enforce_feature_health` to false. The
crypto pair differs by 188 lines.

The repo already documents the trap in CLAUDE.md and carries `_live_config_path`
to navigate it. Neither prevented me from reading the wrong twin on 2026-09-01
and publishing "zero blast radius — the flag is off fleet-wide" in a PR
description and a review comment; the live twin had it ON. Documentation and a
helper are things a reader must remember. This is the mechanical form.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.auditing.checks.config import twin_collisions


class TestTwinDetection:
    def test_a_hyphen_underscore_pair_is_a_collision(self):
        got = twin_collisions(
            [Path("/etc/sibyl/paper-mlb.toml"), Path("/etc/sibyl/paper_mlb.toml")]
        )
        assert got == [(Path("/etc/sibyl/paper-mlb.toml"), Path("/etc/sibyl/paper_mlb.toml"))]

    def test_mixed_separators_still_collide(self):
        """`paper-crypto-v17-cohort` vs `paper_crypto_v17_cohort` — a real pair."""
        got = twin_collisions(
            [
                Path("/etc/sibyl/paper-crypto-v17-cohort.toml"),
                Path("/etc/sibyl/paper_crypto_v17_cohort.toml"),
            ]
        )
        assert len(got) == 1

    def test_distinct_names_do_not_collide(self):
        got = twin_collisions([Path("/x/paper_mlb.toml"), Path("/x/paper_nhl.toml")])
        assert got == []

    def test_the_same_basename_in_DIFFERENT_roots_collides(self):
        """The variant that actually bit me: `/etc/sibyl/paper_equities.toml` and
        `configs/paper_equities.toml` share a name across roots, and only the repo
        copy is live. Eight such pairs exist, six with differing contents."""
        got = twin_collisions(
            [
                Path("/etc/sibyl/paper_equities.toml"),
                Path("/home/s/sibyl/configs/paper_equities.toml"),
            ]
        )
        assert len(got) == 1

    def test_a_file_never_collides_with_itself(self):
        p = Path("/etc/sibyl/paper_mlb.toml")
        assert twin_collisions([p, p]) == []

    def test_collisions_are_reported_deterministically(self):
        """Sorted output, so a CI failure message is stable across runs."""
        a = twin_collisions([Path("/x/a-b.toml"), Path("/x/a_b.toml"), Path("/y/a_b.toml")])
        b = twin_collisions([Path("/y/a_b.toml"), Path("/x/a_b.toml"), Path("/x/a-b.toml")])
        assert a == b and len(a) == 3


class TestTheCheckItselfIsExercised:
    """The unit tests above cover `twin_collisions` — a pure function — and none
    of them construct a `Finding`. That gap let a wrong `Finding(...)` signature
    ship: every test passed and the check raised `TypeError` the first time it ran
    on the real host. A pure core with an untested wrapper is the same shape as a
    consumer whose producer was never wired.
    """

    def _check(self, monkeypatch, paths):
        from sibyl.auditing.checks import config as cfg

        monkeypatch.setattr(cfg, "_candidate_paths", lambda: paths)
        # Default to "units exist" so the empty-candidate branch under test is the
        # instrument-failure one unless a test says otherwise.
        monkeypatch.setattr(cfg, "_unit_names", lambda: (["sibyl-paper-mlb.service"], []))
        return cfg.check_config_twin_collision()

    def test_a_clean_host_passes_and_builds_a_real_Finding(self, monkeypatch):
        f = self._check(monkeypatch, [Path("/etc/sibyl/paper_nfl.toml")])
        assert f.ok is True
        assert f.check_id == "config_twin_collision"
        assert f.summary

    def test_differing_twins_are_CRITICAL(self, monkeypatch, tmp_path):
        a, b = tmp_path / "paper-mlb.toml", tmp_path / "paper_mlb.toml"
        a.write_text("bayesian_blend = 0.0\n")
        b.write_text("bayesian_blend = 0.4\n")
        f = self._check(monkeypatch, [a, b])
        assert f.ok is False
        assert f.severity == "warn", (
            "WARN until the fleet is clean — a gate that fails every PR for a "
            "pre-existing condition gets bypassed, not obeyed. Escalates to "
            "block_deploy in the migration PR."
        )
        assert "(differs)" in f.actual

    def test_identical_twins_are_INFO_not_a_warning(self, monkeypatch, tmp_path):
        """Untidy, but it cannot change behaviour whichever one is read.

        Downgraded from `warn` after panel review. On the live host most pairs
        are byte-identical: 47 warns for a condition that cannot change
        behaviour is how a check earns a permanent ignore, and then the ONE pair
        that matters — `bayesian_blend` 0.0 vs 0.4, the incident this check was
        born from — arrives indistinguishable from the noise. Grading by what a
        twin can DO keeps the signal legible.
        """
        a, b = tmp_path / "paper-nhl.toml", tmp_path / "paper_nhl.toml"
        a.write_text("x = 1\n")
        b.write_text("x = 1\n")
        f = self._check(monkeypatch, [a, b])
        assert f.severity == "info"
        assert f.ok is True, "an identical twin is reported, not failed"

    def test_a_DIFFERING_twin_still_warns(self, monkeypatch, tmp_path):
        """The grading must not mute the case that matters."""
        a, b = tmp_path / "paper-nhl.toml", tmp_path / "paper_nhl.toml"
        a.write_text("bayesian_blend = 0.0\n")
        b.write_text("bayesian_blend = 0.4\n")
        f = self._check(monkeypatch, [a, b])
        assert f.severity == "warn"
        assert f.ok is False

    def test_no_units_at_all_is_NOT_APPLICABLE(self, monkeypatch):
        """Off gmk there are no sibyl units. Nothing to check, and saying so is
        honest. Called directly rather than through the helper, which seeds a unit
        so the instrument-failure branch is the default."""
        from sibyl.auditing.checks import config as cfg

        monkeypatch.setattr(cfg, "_candidate_paths", lambda: [])
        monkeypatch.setattr(cfg, "_unit_names", lambda: ([], []))
        f = cfg.check_config_twin_collision()
        assert f.ok is True
        assert "no sibyl units" in f.summary

    def test_units_EXIST_but_none_resolve_is_an_INSTRUMENT_FAILURE(self, monkeypatch):
        """The one that matters, and the one I first pinned backwards.

        On gmk a transient systemctl failure, a permissions change, or a systemd
        restart yields zero candidates — identical to 'off gmk'. Reporting ok=True
        there is a false all-clear from a check whose whole purpose is preventing
        one, and my original test asserted exactly that behaviour as correct.

        Units present + zero configs resolved means the instrument is broken, not
        that the fleet is clean.
        """
        from sibyl.auditing.checks import config as cfg

        monkeypatch.setattr(cfg, "_unit_names", lambda: (["sibyl-paper-mlb.service"], []))
        f = self._check(monkeypatch, [])
        assert f.ok is False, "an unrun check must never render as a passing one"
        assert f.severity == "block_deploy"
        assert "could not resolve" in f.summary


class TestDisabledUnitsAreCoveredToo:
    """The check missed the very pair that caused it.

    The crypto twins differ by 188 lines — a v11-era config with no
    touchable-edge, no require_real_quotes and no VPIN gates — and reading the
    wrong one is what produced my false "flag is off fleet-wide" claim. The first
    version enumerated eleven ENABLED units, so crypto (deliberately disabled) was
    invisible to it.

    A disabled unit's config is not harmless: re-enabling reads it, and the whole
    hazard is that a name resolves to more than one file.
    """

    def test_a_disabled_units_config_is_still_scanned(self, monkeypatch, tmp_path):
        from sibyl.auditing.checks import config as cfg

        live = tmp_path / "paper-crypto.toml"
        twin = tmp_path / "paper_crypto.toml"
        live.write_text("use_touchable_edge = true\n")
        twin.write_text("# v11 era, no touchable edge\n")
        monkeypatch.setattr(cfg, "_unit_names", lambda: (["sibyl-paper-crypto.service"], []))
        monkeypatch.setattr(cfg, "_config_for_unit", lambda u: live)
        monkeypatch.setattr(cfg, "_CONFIG_ROOTS", (tmp_path,))
        f = cfg.check_config_twin_collision()
        assert f.ok is False


class TestUnreadableIsNotTheSameAsDifferent:
    """An unreadable file is an instrument failure, not a config defect.

    `_same_bytes` returning False on OSError silently upgrades a permissions
    problem to block_deploy under the label "DIFFERENT CONTENT" — a claim about
    the config that was never actually measured.
    """

    def test_an_unreadable_pair_is_reported_as_unreadable(self, monkeypatch, tmp_path):
        from sibyl.auditing.checks import config as cfg

        a, b = tmp_path / "x-y.toml", tmp_path / "x_y.toml"
        a.write_text("k = 1\n")
        b.write_text("k = 2\n")
        monkeypatch.setattr(cfg, "_unit_names", lambda: (["u.service"], []))
        monkeypatch.setattr(cfg, "_config_for_unit", lambda u: a)
        monkeypatch.setattr(cfg, "_CONFIG_ROOTS", (tmp_path,))
        monkeypatch.setattr(cfg, "_compare", lambda x, y: "unreadable")
        f = cfg.check_config_twin_collision()
        assert "unreadable" in f.actual
        assert f.severity != "block_deploy", (
            "a file we could not read is a broken instrument, not a proven config divergence"
        )


class TestADegradedScopeIsNeverAPass:
    """A scope that did not ANSWER is a broken instrument, not an empty scope.

    The first version swallowed every failure and skipped the scope, collapsing
    three states into one verdict: no systemd here, systemd did not answer, and
    this scope has no units. So a `TimeoutExpired` on the system scope — a hung
    D-Bus during a deploy, which is exactly when audits run — produced a clean
    "no twins" pass over a fleet half of which was never walked. An audit born
    from a false fleet-wide CLAIM had a path that issued false fleet-wide
    ALL-CLEARS.

    These drive the real `_unit_names` through a patched `subprocess.run`, which
    is the only way to reach the branch: every other test in this file supplies
    the roster directly and so cannot see enumeration fail.
    """

    def _run(self, monkeypatch, side_effect):
        import subprocess as sp

        from sibyl.auditing.checks import config as cfg

        monkeypatch.setattr(sp, "run", side_effect)
        return cfg.check_config_twin_collision()

    def test_a_TIMEOUT_blocks_rather_than_passing(self, monkeypatch):
        import subprocess as sp

        def boom(*a, **k):
            raise sp.TimeoutExpired("systemctl", 15)

        f = self._run(monkeypatch, boom)
        assert f.ok is False, "a half-enumerated fleet must never render as clean"
        assert f.severity == "block_deploy"
        assert "did not answer" in f.summary

    def test_a_NONZERO_exit_blocks_rather_than_passing(self, monkeypatch):
        class _Proc:
            returncode = 1
            stdout = ""

        f = self._run(monkeypatch, lambda *a, **k: _Proc())
        assert f.ok is False
        assert f.severity == "block_deploy"

    def test_NO_SYSTEMCTL_is_not_applicable_not_degraded(self, monkeypatch):
        """The CI container. Absence is a real answer; degradation is not.

        Collapsing these two is what made the check structurally incapable of
        failing in CI — its green said nothing about it.
        """

        def missing(*a, **k):
            raise FileNotFoundError("no systemctl")

        f = self._run(monkeypatch, missing)
        assert f.ok is True
        assert f.severity == "info"
        assert "not applicable" in f.summary

    def test_ONE_degraded_scope_is_enough_to_block(self, monkeypatch):
        """The named live case: user scope answers, system scope flakes.

        `candidates` is non-empty from the half that answered, so the
        pre-existing "could not run" guard never fires — it validates a
        different invariant ("units found but no config resolved") and cannot
        see an incomplete roster.
        """
        import subprocess as sp

        class _Ok:
            returncode = 0
            stdout = "sibyl-paper-mlb.service enabled\n"

        calls = {"n": 0}

        def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                return _Ok()
            raise sp.TimeoutExpired("systemctl", 15)

        f = self._run(monkeypatch, flaky)
        assert f.ok is False, "one answering scope is not a fleet"
        assert f.severity == "block_deploy"


class TestTwinKeyExtensionHandling:
    """`_twin_key` must strip only a trailing `.toml`, never "pathlib's suffix".

    The asymmetric version (exact 5-char strip for `.toml`, `Path(...).stem` for
    everything else) was wrong in BOTH directions on one named input, and no
    test saw it — reverting the fix left the whole suite green until this class
    existed.

    A backup of a v2 experiment collided with the live config while missing its
    own sibling. At the planned `block_deploy` escalation the false twin is a
    deploy halt over nothing, and the missed pair is the hazard going unreported.
    """

    @staticmethod
    def _k(name: str) -> str:
        from pathlib import Path

        from sibyl.auditing.checks import config as cfg

        return cfg._twin_key(Path(name))

    def test_a_backup_does_not_collide_with_a_DIFFERENT_config(self):
        # paper_mlb.v2.bak -> ".bak" off -> "paper_mlb.v2"; the old code then ran
        # Path(...).stem, ate ".v2", and produced "paper_mlb" — the LIVE config.
        assert self._k("paper_mlb.v2.bak") != self._k("paper_mlb.toml")

    def test_a_backup_DOES_pair_with_its_own_sibling(self):
        assert self._k("paper_mlb.v2.bak") == self._k("paper_mlb.v2.toml")

    def test_the_hyphen_underscore_pair_still_collides(self):
        # The case the whole check exists for must survive the fix.
        assert self._k("paper-mlb.toml") == self._k("paper_mlb.toml")

    def test_an_editor_swapfile_is_not_a_twin(self):
        assert self._k(".paper_mlb.toml.swp") != self._k("paper_mlb.toml")
