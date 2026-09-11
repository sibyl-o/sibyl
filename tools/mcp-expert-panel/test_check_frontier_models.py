"""Tests for the frontier-model drift checker.

Every catalog below is REAL data, captured from the providers on 2026-09-11 (ids, `created`
stamps and alias arrays as returned). The script is advisory and always exits 0, so nothing
else in CI notices when its verdict goes wrong — these tests are the only thing standing
between a quiet logic regression and a human acting on confidently wrong advice.
"""

from __future__ import annotations

import check_frontier_models as cfm
import pytest


def _rec(mid: str, created: object = None, aliases: list[str] | None = None) -> dict:
    return {"id": mid, "created": created, "aliases": list(aliases or [])}


# Captured 2026-09-11. z.ai ships the flagship and its cheap tier on the SAME day.
GLM_CATALOG = [
    _rec("glm-4.7", 1766275200),
    _rec("glm-5", 1770681600),
    _rec("glm-5.2", 1781568000),
    _rec("glm-5.3", 1786924800),
    _rec("glm-5.3-flash", 1786924800),
]
# x.ai: grok-4.20-* is a MARCH build; grok-4.6 is August. The higher-looking number is older.
GROK_CATALOG = [
    _rec("grok-4.20-0309-reasoning", 1772928000),
    _rec("grok-4.3", 1776297600),
    _rec("grok-4.5", 1782604800),
    _rec("grok-4.6", 1786060800),
]
# Mistral returns six ids for ONE model: identical stamp, each listing the others as aliases.
_MISTRAL_IDS = [
    "mistral-medium-latest",
    "mistral-medium",
    "mistral-medium-3-5",
    "mistral-medium-3.5",
    "mistral-medium-3",
    "mistral-medium-2604",
]
MISTRAL_CATALOG = [
    _rec(mid, 1789084800, [o for o in _MISTRAL_IDS if o != mid]) for mid in _MISTRAL_IDS
]
# Google's catalog carries no `created` at all.
GEMINI_CATALOG = [_rec("gemini-2.5-pro"), _rec("gemini-3.1-pro-preview")]


def _run(monkeypatch, capsys, catalog: list[dict], default: str, fam_re: str) -> str:
    """Run main() against one fake provider and return its line for that provider."""
    monkeypatch.setattr(cfm, "_load_env", lambda: {"FAKE_KEY": "not-a-real-key"})
    monkeypatch.setattr(cfm, "_fetch_models", lambda url, key, auth: catalog)
    monkeypatch.setattr(
        cfm,
        "_PROVIDERS",
        [("fake", "FAKE_KEY", "https://example.invalid", "bearer", fam_re, default)],
    )
    cfm.main()
    return next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("fake"))


def test_the_same_day_cheap_tier_is_not_nominated_over_the_flagship(monkeypatch, capsys):
    # glm-5.3 and glm-5.3-flash share a release day. Nominating the cheap tier would invite
    # a downgrade dressed as an upgrade.
    line = _run(monkeypatch, capsys, GLM_CATALOG, "glm-5.3", r"^glm-\d")
    assert "glm-5.3-flash" not in line
    assert "ok" in line and "NEWER" not in line


def test_real_drift_is_still_reported_and_names_the_flagship(monkeypatch, capsys):
    line = _run(monkeypatch, capsys, GLM_CATALOG, "glm-5.2", r"^glm-\d")
    assert "NEWER" in line
    assert "glm-5.3 " in line and "glm-5.3-flash" not in line


def test_a_same_day_successor_is_shown_but_not_called_drift(monkeypatch, capsys):
    # Pins the strict `>`: on a release-date oracle, sharing a day is not being newer. The
    # cost is a real same-day successor reading `ok`, so the report must still NAME it —
    # that display is the only thing standing between this rule and a silent miss.
    catalog = [*GLM_CATALOG, _rec("glm-5.4", 1786924800)]
    line = _run(monkeypatch, capsys, catalog, "glm-5.3", r"^glm-\d")
    assert "glm-5.4" in line
    assert "NEWER" not in line


def test_an_older_build_with_a_higher_version_number_does_not_win(monkeypatch, capsys):
    # grok-4.20-0309 is five months older than grok-4.6. Release date is the authority.
    line = _run(monkeypatch, capsys, GROK_CATALOG, "grok-4.6", r"^grok-\d")
    assert "grok-4.20" not in line
    assert "NEWER" not in line


def test_one_model_under_six_names_is_not_drift(monkeypatch, capsys):
    # The standing false alarm this replaced: every mistral-medium-* id is the same model.
    line = _run(monkeypatch, capsys, MISTRAL_CATALOG, "mistral-medium-3.5", r"^mistral-medium")
    assert "NEWER" not in line
    assert "alias" in line


def test_a_catalog_without_timestamps_falls_back_and_says_so(monkeypatch, capsys):
    line = _run(monkeypatch, capsys, GEMINI_CATALOG, "gemini-3.1-pro-preview", r"gemini-\d.*pro")
    assert "version heuristic" in line
    assert "NEWER" not in line


def test_a_configured_model_absent_from_the_catalog_is_called_out(monkeypatch, capsys):
    line = _run(monkeypatch, capsys, GLM_CATALOG, "glm-9.9", r"^glm-\d")
    assert "not in catalog" in line


@pytest.mark.parametrize("stamp", [1786924800, "1786924800", " 1786924800 ", 1786924800.0])
def test_a_timestamp_serialised_as_a_string_is_still_a_timestamp(stamp):
    # `dated` is an all(), so ONE stringy record would drop a whole family back to the
    # version heuristic — quietly, since the script always exits 0.
    assert cfm._released(_rec("m", stamp)) == 1786924800.0


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "latest",
        True,
        False,
        {},
        [],
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "1e999",
        # The NATIVE floats, not only their spellings: json.loads decodes a bare NaN /
        # Infinity token straight to these, so the numeric branch needs its own cases. With
        # only the strings listed, `if isinstance(c, float): return float(c)` inserted above
        # the guard passed 166/166 — the string path stayed green while the branch the
        # docstring claims to cover was reopened.
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_junk_in_the_created_field_is_not_mistaken_for_a_date(bad):
    # float() parses "nan"/"inf"/"1e999" without raising, so widening to strings admits
    # non-timestamps unless finiteness is checked. They are worse than junk here: `dated` is
    # an all(... is not None) so they count as dated, `inf` sorts above every real release,
    # and `_day` then raises (ValueError / OverflowError) — at the `basis` line when the bad
    # record sorted newest, at the family listing otherwise. Both sit OUTSIDE main()'s only
    # try/except (it wraps _fetch_models), so the advisory checker dies on a traceback.
    assert cfm._released(_rec("m", bad)) is None


def test_one_stringy_stamp_does_not_drop_the_family_to_the_version_heuristic(monkeypatch, capsys):
    catalog = [dict(r, created=str(r["created"])) for r in GLM_CATALOG]
    line = _run(monkeypatch, capsys, catalog, "glm-5.3", r"^glm-\d")
    assert "released" in line and "version heuristic" not in line


def test_an_alias_is_recognised_in_both_directions():
    newest = _rec("mistral-medium-2604", 1, ["mistral-medium-3.5"])
    assert cfm._same_model(newest, "mistral-medium-3.5")
    assert cfm._same_model(newest, "mistral-medium-2604")
    assert not cfm._same_model(newest, "mistral-large-2")


@pytest.mark.parametrize("rec", [{"id": "m"}, {"id": "m", "aliases": None}])
def test_a_record_with_no_usable_alias_list_does_not_explode(rec):
    # _fetch_models always supplies the key as a list; a hand-built record or a gateway that
    # serialises the field as JSON null may not. Both shapes are covered: `.get(...) or []`
    # and `.get(..., [])` agree on a MISSING key, so the missing-key case alone leaves the
    # null case as a live TypeError (that mutation passed 166/166).
    #
    # The id must DIFFER from the one asked about, or `other_id == rec["id"]` short-circuits
    # and the alias lookup is never reached — which is what made the first version of this
    # test pass while asserting nothing. main() walks the family with next(), so it calls
    # _same_model until one matches, and every member when none does.
    assert not cfm._same_model(rec, "other")
    assert cfm._same_model(rec, "m")
