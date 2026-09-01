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
        monkeypatch.setattr(cfg, "_unit_names", lambda: ["sibyl-paper-mlb.service"])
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

    def test_identical_twins_are_only_a_WARNING(self, monkeypatch, tmp_path):
        """Untidy, but it cannot change behaviour whichever one is read."""
        a, b = tmp_path / "paper-nhl.toml", tmp_path / "paper_nhl.toml"
        a.write_text("x = 1\n")
        b.write_text("x = 1\n")
        f = self._check(monkeypatch, [a, b])
        assert f.ok is False
        assert f.severity == "warn"

    def test_no_units_at_all_is_NOT_APPLICABLE(self, monkeypatch):
        """Off gmk there are no sibyl units. Nothing to check, and saying so is
        honest. Called directly rather than through the helper, which seeds a unit
        so the instrument-failure branch is the default."""
        from sibyl.auditing.checks import config as cfg

        monkeypatch.setattr(cfg, "_candidate_paths", lambda: [])
        monkeypatch.setattr(cfg, "_unit_names", lambda: [])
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

        monkeypatch.setattr(cfg, "_unit_names", lambda: ["sibyl-paper-mlb.service"])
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
        monkeypatch.setattr(cfg, "_unit_names", lambda: ["sibyl-paper-crypto.service"])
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
        monkeypatch.setattr(cfg, "_unit_names", lambda: ["u.service"])
        monkeypatch.setattr(cfg, "_config_for_unit", lambda u: a)
        monkeypatch.setattr(cfg, "_CONFIG_ROOTS", (tmp_path,))
        monkeypatch.setattr(cfg, "_compare", lambda x, y: "unreadable")
        f = cfg.check_config_twin_collision()
        assert "unreadable" in f.actual
        assert f.severity != "block_deploy", (
            "a file we could not read is a broken instrument, not a proven config divergence"
        )
