"""Tests for the provider-agnostic secret-value canary (src/sibyl/security/secret_canary.py).

The canary greps the working tree for the *actual live values* of known
credentials and reports matches WITHOUT ever surfacing the value — the
belt-and-suspenders that catches an opaque key gitleaks' pattern rules miss
(the #1435 CryptoCompare class). It runs only in a trusted context (post-merge /
self-hosted) where the live values already exist, never in a PR-authored job.
"""

from __future__ import annotations

from sibyl.security.secret_canary import (
    collect_secret_env,
    find_leaked_secrets,
    load_env_file,
    run,
)

_SECRET = "cc_live_9f3aQ7bZ2xR8nK4wL6pT0yV"  # 26-char opaque token, no branded prefix


def test_finds_planted_secret_value(tmp_path):
    (tmp_path / "fixture.json").write_text(f'{{"api_key": "{_SECRET}"}}\n')
    leaks = find_leaked_secrets({"CRYPTOCOMPARE_API_KEY": _SECRET}, tmp_path)
    assert len(leaks) == 1
    assert leaks[0].env_var == "CRYPTOCOMPARE_API_KEY"
    assert leaks[0].path == "fixture.json"
    assert leaks[0].line == 1


def test_leak_never_exposes_the_secret_value(tmp_path):
    (tmp_path / "f.txt").write_text(_SECRET)
    leak = find_leaked_secrets({"K": _SECRET}, tmp_path)[0]
    # Redaction guarantee: no attribute, and the repr, must contain the raw value.
    assert _SECRET not in repr(leak)
    for value in vars(leak).values():
        assert _SECRET not in str(value)


def test_ignores_short_and_empty_values(tmp_path):
    # Non-secret config (ports, booleans, usernames) must never false-positive.
    (tmp_path / "config.txt").write_text("port=5433\nsandbox=true\nuser=sibyl\n")
    leaks = find_leaked_secrets(
        {"DB_PORT": "5433", "TRADIER_SANDBOX": "true", "DB_USER": "sibyl", "EMPTY": ""},
        tmp_path,
    )
    assert leaks == []


def test_no_leak_when_value_absent(tmp_path):
    (tmp_path / "f.txt").write_text("nothing sensitive here\n")
    assert find_leaked_secrets({"K": "absent_live_value_1234567890"}, tmp_path) == []


def test_skips_dot_git_directory(tmp_path):
    gitdir = tmp_path / ".git"
    gitdir.mkdir()
    (gitdir / "COMMIT_EDITMSG").write_text(_SECRET)  # git internals may hold the value
    (tmp_path / "clean.txt").write_text("ok\n")
    assert find_leaked_secrets({"K": _SECRET}, tmp_path) == []


def test_reports_every_offending_file(tmp_path):
    (tmp_path / "a.py").write_text(f"KEY = '{_SECRET}'\n")
    (tmp_path / "b.env").write_text(f"line0\nCRYPTOCOMPARE_API_KEY={_SECRET}\n")
    leaks = find_leaked_secrets({"CRYPTOCOMPARE_API_KEY": _SECRET}, tmp_path)
    assert {(lk.path, lk.line) for lk in leaks} == {("a.py", 1), ("b.env", 2)}


def test_collect_secret_env_selects_credentials_with_real_values():
    env = {
        "KALSHI_PRIVATE_KEY": "-----BEGIN KEY-----\n" + "a" * 40,  # substring: private_key
        "KALSHI_KEY_ID": "b" * 20,  # no secret substring -> matched via known-names set
        "CRYPTOCOMPARE_API_KEY": "cc_" + "c" * 24,  # substring: api_key
        "PUBLIC_API_SECRET": "s" * 20,  # substring: secret
    }
    assert set(collect_secret_env(env)) == {
        "KALSHI_PRIVATE_KEY",
        "KALSHI_KEY_ID",
        "CRYPTOCOMPARE_API_KEY",
        "PUBLIC_API_SECRET",
    }


def test_collect_secret_env_skips_non_secret_names_and_short_values():
    env = {
        "DB_HOST": "localhost",
        "DB_PORT": "5433",
        "TRADIER_SANDBOX": "true",
        "PATH": "/usr/local/bin:/usr/bin",  # long, but not a secret name
        "HOME": "/home/sibyl",
        "FMP_API_KEY": "short",  # secret name, value too short -> skipped as noise
        "ANTHROPIC_API_KEY": "",  # empty -> skipped
    }
    assert collect_secret_env(env) == {}


def test_run_exits_nonzero_and_redacts_on_leak(tmp_path, capsys):
    (tmp_path / "fixture.json").write_text(f'{{"api_key": "{_SECRET}"}}\n')
    rc = run(root=tmp_path, environ={"CRYPTOCOMPARE_API_KEY": _SECRET})
    out = capsys.readouterr().out
    assert rc == 1
    assert "CRYPTOCOMPARE_API_KEY" in out  # names the offending var
    assert "fixture.json:1" in out  # and the location
    assert _SECRET not in out  # but NEVER the value


def test_run_exits_zero_when_clean(tmp_path, capsys):
    (tmp_path / "code.py").write_text("value = os.environ['CRYPTOCOMPARE_API_KEY']\n")
    rc = run(root=tmp_path, environ={"CRYPTOCOMPARE_API_KEY": _SECRET})
    assert rc == 0
    assert _SECRET not in capsys.readouterr().out


def test_collect_secret_env_keeps_short_known_credential():
    # KALSHI_KEY_ID is a real credential that may be a short ID — the substring
    # heuristic min_len (12) must NOT silently drop it (the panel's H1 gap).
    env = {"KALSHI_KEY_ID": "a1b2c3d4"}  # 8 chars
    assert collect_secret_env(env) == {"KALSHI_KEY_ID": "a1b2c3d4"}


def test_collect_secret_env_still_drops_short_heuristic_credential():
    # A heuristic-matched (non-known) name keeps the higher floor, so a truncated
    # value doesn't become noise.
    assert collect_secret_env({"SOME_API_KEY": "a1b2c3d4"}) == {}  # 8 < 12


def test_run_leak_survives_for_short_known_credential(tmp_path):
    (tmp_path / "f.env").write_text("KALSHI_KEY_ID=a1b2c3d4\n")
    rc = run(root=tmp_path, environ={"KALSHI_KEY_ID": "a1b2c3d4"})
    assert rc == 1  # the short known value is scanned for, not dropped by run()


def test_run_fails_closed_when_required_and_no_secrets(tmp_path, capsys):
    rc = run(root=tmp_path, environ={"HOME": "/home/x"}, require_secrets=True)
    assert rc == 2
    assert "no credentials" in capsys.readouterr().out.lower()


def test_load_env_file_parses_key_values(tmp_path):
    p = tmp_path / "env"
    p.write_text(
        "# comment\n\nFOO=bar\nexport BAZ=qux\nQUOTED=\"quoted value\"\nSINGLE='sv'\nNOEQUALS\n"
    )
    assert load_env_file(p) == {
        "FOO": "bar",
        "BAZ": "qux",
        "QUOTED": "quoted value",
        "SINGLE": "sv",
    }


def test_load_env_file_missing_returns_empty(tmp_path):
    assert load_env_file(tmp_path / "does-not-exist") == {}


def test_load_env_file_strips_inline_comment_on_unquoted_value(tmp_path):
    # A whitespace-preceded '#' begins a comment (shell semantics). Keeping it in
    # the value would make the canary search the wrong string and MISS a leak.
    p = tmp_path / "env"
    p.write_text("KEY=abc123def456ghi # rotate quarterly\n")
    assert load_env_file(p) == {"KEY": "abc123def456ghi"}


def test_load_env_file_keeps_hash_without_leading_space(tmp_path):
    # '#' NOT preceded by whitespace is a literal part of the value.
    p = tmp_path / "env"
    p.write_text("KEY=abc#123def456\n")
    assert load_env_file(p) == {"KEY": "abc#123def456"}


def test_load_env_file_strips_comment_after_quoted_value(tmp_path):
    p = tmp_path / "env"
    p.write_text('KEY="abc 123 value" # note\n')
    assert load_env_file(p) == {"KEY": "abc 123 value"}


def test_load_env_file_keeps_hash_inside_quotes(tmp_path):
    p = tmp_path / "env"
    p.write_text('KEY="pa#ss word here"\n')
    assert load_env_file(p) == {"KEY": "pa#ss word here"}


def test_load_env_file_handles_export_with_tab_or_multi_space(tmp_path):
    p = tmp_path / "env"
    p.write_text("export\tKEY=val_1234567890\nexport   KEY2=val_2345678901\n")
    assert load_env_file(p) == {"KEY": "val_1234567890", "KEY2": "val_2345678901"}


def test_load_env_file_skips_empty_values(tmp_path):
    # An empty file value must not shadow a real value in the process env on merge.
    p = tmp_path / "env"
    p.write_text("EMPTY=\nSET=realvalue1234567\n")
    assert load_env_file(p) == {"SET": "realvalue1234567"}
