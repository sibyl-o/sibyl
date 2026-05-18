"""Tests for scripts/check_migration_safety.py — A12 (v1.0 GA) coverage
plus F5 extension for ``op.execute("...DROP...")`` string-SQL detection.

The lint is a CI gatekeeper (`.github/workflows/test.yml` per PR #199), so
exercising every branch of `scan_file` directly keeps regressions visible
without standing up a real alembic migration tree.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# Path-load the script (scripts/ isn't a package).
_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_migration_safety.py"
_spec = importlib.util.spec_from_file_location("check_migration_safety", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_migration_safety = importlib.util.module_from_spec(_spec)
sys.modules["check_migration_safety"] = check_migration_safety
_spec.loader.exec_module(check_migration_safety)


def _write(tmp_path: Path, source: str) -> Path:
    p = tmp_path / "migration.py"
    p.write_text(source)
    return p


class TestTypedDestructiveOps:
    """Pre-F5 behaviour: AST-form op.drop_*(...) calls."""

    def test_drop_table_in_upgrade_flagged(self, tmp_path: Path) -> None:
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.drop_table('foo')\n"
            "def downgrade() -> None:\n"
            "    op.create_table('foo')\n"
        )
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1
        assert "op.drop_table" in findings[0]
        assert "SAFETY" in findings[0]

    def test_drop_table_in_downgrade_exempt(self, tmp_path: Path) -> None:
        """downgrade() bodies are revert-by-design — destructive ops there
        are expected and don't require SAFETY justifications."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.create_table('foo')\n"
            "def downgrade() -> None:\n"
            "    op.drop_table('foo')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_drop_table_with_safety_comment_passes(self, tmp_path: Path) -> None:
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    # SAFETY: table created in 003 and never populated.\n"
            "    op.drop_table('legacy')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_alter_column_nullable_false_flagged(self, tmp_path: Path) -> None:
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.alter_column('t', 'c', nullable=False)\n"
        )
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1
        assert "alter_column" in findings[0]

    def test_alter_column_nullable_true_ignored(self, tmp_path: Path) -> None:
        """Loosening nullability is non-destructive — the kwarg filter
        only fires on nullable=False."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.alter_column('t', 'c', nullable=True)\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []


class TestExecuteStringSQL:
    """F5 (v1.0 GA): catch op.execute('...DROP...') string-SQL forms that
    the original AST-only lint silently allowed through."""

    @pytest.mark.parametrize(
        "sql,expected_label",
        [
            ("DROP TABLE foo", "DROP TABLE"),
            ("drop table foo", "DROP TABLE"),
            ("DROP TABLE IF EXISTS foo CASCADE", "DROP TABLE"),
            ("ALTER TABLE t DROP COLUMN c", "DROP COLUMN"),
            ("DROP INDEX idx_foo", "DROP INDEX"),
            ("ALTER TABLE t DROP CONSTRAINT pk_t", "DROP CONSTRAINT"),
            ("DROP SCHEMA s CASCADE", "DROP SCHEMA"),
            ("DROP VIEW v", "DROP VIEW"),
            ("DROP MATERIALIZED VIEW mv", "DROP MATERIALIZED VIEW"),
            ("TRUNCATE TABLE foo", "TRUNCATE"),
            ("DELETE FROM foo WHERE x=1", "DELETE FROM"),
        ],
    )
    def test_each_destructive_keyword_flagged(
        self, tmp_path: Path, sql: str, expected_label: str
    ) -> None:
        src = f"from alembic import op\ndef upgrade() -> None:\n    op.execute({sql!r})\n"
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1, f"expected one finding for {sql!r}, got {findings!r}"
        assert expected_label in findings[0]

    @pytest.mark.parametrize(
        "sql",
        [
            "CREATE TABLE foo (id INT)",
            "CREATE INDEX idx_foo ON foo (id)",
            "ALTER TABLE foo ADD COLUMN c INT",
            "INSERT INTO foo VALUES (1)",
            "UPDATE foo SET x = 1",
            "SELECT * FROM foo",
            "GRANT SELECT ON foo TO sibyl",
        ],
    )
    def test_non_destructive_sql_ignored(self, tmp_path: Path, sql: str) -> None:
        src = f"from alembic import op\ndef upgrade() -> None:\n    op.execute({sql!r})\n"
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_drop_in_downgrade_exempt(self, tmp_path: Path) -> None:
        """Same scope rule as the AST path — DROPs in downgrade() are the
        whole point of downgrade()."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute('CREATE TABLE foo (id INT)')\n"
            "def downgrade() -> None:\n"
            "    op.execute('DROP TABLE foo')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_safety_comment_passes(self, tmp_path: Path) -> None:
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    # SAFETY: legacy index never populated, verified via pg_stat_user_indexes.\n"
            "    op.execute('DROP INDEX idx_legacy')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_sa_text_wrapper_unwrapped(self, tmp_path: Path) -> None:
        """op.execute(sa.text('DROP TABLE foo')) — must unwrap the text() call."""
        src = (
            "import sqlalchemy as sa\n"
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute(sa.text('DROP TABLE foo'))\n"
        )
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1
        assert "DROP TABLE" in findings[0]

    def test_bare_text_wrapper_unwrapped(self, tmp_path: Path) -> None:
        """``from sqlalchemy import text; op.execute(text('DROP ...'))``."""
        src = (
            "from sqlalchemy import text\n"
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute(text('DROP TABLE foo'))\n"
        )
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1

    def test_fstring_literal_portion_scanned(self, tmp_path: Path) -> None:
        """An f-string with a variable interpolation still has its literal
        portions scanned — catches ``f'DROP TABLE {name}'``."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    name = 'foo'\n"
            "    op.execute(f'DROP TABLE {name}')\n"
        )
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        assert len(findings) == 1
        assert "DROP TABLE" in findings[0]

    def test_dynamic_string_arg_skipped(self, tmp_path: Path) -> None:
        """When the arg is a variable reference (not a literal), we can't
        statically prove destructiveness — skip rather than false-positive.
        The cost is a real DROP-in-variable that slips through, but those
        are vanishingly rare in migrations."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    sql = 'DROP TABLE foo'\n"
            "    op.execute(sql)\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_drop_inside_sql_comment_ignored(self, tmp_path: Path) -> None:
        """``-- DROP TABLE foo`` inside a SQL comment is not a destructive op."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute('-- DROP TABLE foo\\nCREATE TABLE bar (id INT)')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_drop_inside_block_comment_ignored(self, tmp_path: Path) -> None:
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute('/* DROP TABLE foo */ CREATE TABLE bar (id INT)')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_word_boundary_avoids_false_positives(self, tmp_path: Path) -> None:
        """``dropdown_table`` and ``droplet`` don't trigger ``DROP TABLE``."""
        src = (
            "from alembic import op\n"
            "def upgrade() -> None:\n"
            "    op.execute('CREATE TABLE dropdown_options (id INT)')\n"
        )
        assert check_migration_safety.scan_file(_write(tmp_path, src)) == []

    def test_module_level_destructive_still_flagged(self, tmp_path: Path) -> None:
        """Top-level (non-function) destructive ops still fire — they would
        run on every upgrade attempt."""
        src = "from alembic import op\nop.execute('DROP TABLE foo')\n"
        findings = check_migration_safety.scan_file(_write(tmp_path, src))
        # Module-level call has no enclosing function, so it doesn't get
        # the downgrade exemption.
        assert len(findings) == 1


class TestRepoIsClean:
    """Smoke test: the actual migrations directory must pass the extended
    lint. If you add a destructive op without SAFETY, this is what fails
    in CI."""

    def test_real_migrations_directory_clean(self) -> None:
        versions_dir = check_migration_safety.VERSIONS_DIR
        if not versions_dir.is_dir():
            pytest.skip("migrations/versions not present in this checkout")
        findings: list[str] = []
        for path in sorted(versions_dir.glob("*.py")):
            findings.extend(check_migration_safety.scan_file(path))
        assert findings == [], "real migrations failed extended lint:\n" + "\n".join(findings)
