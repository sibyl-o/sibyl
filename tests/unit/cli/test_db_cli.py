"""Unit tests for `sibyl db` sub-app.

The status command's DB-connectivity path is exercised with a stubbed
SQLAlchemy engine + MigrationContext so we don't require a live DB.
The migrate + seed commands have thin coverage here — they're orchestrators
for alembic.command.upgrade and a single INSERT, both of which would
require a live DB to test meaningfully (see tests/integration/).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("alembic")

from typer.testing import CliRunner  # noqa: E402

from sibyl.cli.db_cli import db_app


class TestStatus:
    def test_prints_config_and_revisions(self):
        runner = CliRunner()
        # Stub the engine + migration context so we don't touch a real DB.
        fake_conn = MagicMock()
        fake_engine = MagicMock()
        fake_engine.connect.return_value.__enter__.return_value = fake_conn

        fake_ctx = MagicMock()
        fake_ctx.get_current_revision.return_value = "003"

        fake_script = MagicMock()
        fake_script.get_current_head.return_value = "007"

        with (
            patch("sqlalchemy.create_engine", return_value=fake_engine),
            patch(
                "alembic.runtime.migration.MigrationContext.configure",
                return_value=fake_ctx,
            ),
            patch(
                "alembic.script.ScriptDirectory.from_config",
                return_value=fake_script,
            ),
        ):
            result = runner.invoke(db_app, ["status"])

        assert result.exit_code == 0, result.output
        assert "Current revision: 003" in result.output
        assert "Head revision:    007" in result.output
        # When behind head, surfaces the migrate hint.
        assert "behind head" in result.output

    def test_at_head_does_not_show_behind_warning(self):
        runner = CliRunner()
        fake_engine = MagicMock()
        fake_engine.connect.return_value.__enter__.return_value = MagicMock()

        fake_ctx = MagicMock()
        fake_ctx.get_current_revision.return_value = "007"

        fake_script = MagicMock()
        fake_script.get_current_head.return_value = "007"

        with (
            patch("sqlalchemy.create_engine", return_value=fake_engine),
            patch(
                "alembic.runtime.migration.MigrationContext.configure",
                return_value=fake_ctx,
            ),
            patch(
                "alembic.script.ScriptDirectory.from_config",
                return_value=fake_script,
            ),
        ):
            result = runner.invoke(db_app, ["status"])

        assert result.exit_code == 0, result.output
        assert "behind head" not in result.output

    def test_connection_failure_exits_1_with_actionable_message(self):
        runner = CliRunner()
        with patch(
            "sqlalchemy.create_engine",
            side_effect=RuntimeError("could not connect to server"),
        ):
            result = runner.invoke(db_app, ["status"])

        assert result.exit_code == 1
        assert "DB connection failed" in result.output
        # Operator should see the env-var hint, not just a traceback.
        assert "DB_HOST" in result.output


class TestMigrate:
    def test_calls_alembic_upgrade_with_default_head(self):
        runner = CliRunner()
        with patch("alembic.command.upgrade") as fake_upgrade:
            result = runner.invoke(db_app, ["migrate"])

        assert result.exit_code == 0, result.output
        fake_upgrade.assert_called_once()
        # Second positional arg is the revision.
        assert fake_upgrade.call_args.args[1] == "head"

    def test_revision_arg_passed_through(self):
        runner = CliRunner()
        with patch("alembic.command.upgrade") as fake_upgrade:
            result = runner.invoke(db_app, ["migrate", "--revision", "005"])

        assert result.exit_code == 0
        assert fake_upgrade.call_args.args[1] == "005"

    def test_alembic_failure_exits_1(self):
        runner = CliRunner()
        with patch(
            "alembic.command.upgrade",
            side_effect=RuntimeError("table already exists"),
        ):
            result = runner.invoke(db_app, ["migrate"])

        assert result.exit_code == 1
        assert "Migration failed" in result.output


class TestSeed:
    def test_aborts_without_confirm(self):
        runner = CliRunner()
        # Provide "n" to the confirmation prompt.
        result = runner.invoke(db_app, ["seed"], input="n\n")
        assert result.exit_code == 1
        assert "Aborted" in result.output

    def test_yes_flag_skips_prompt_and_calls_db(self):
        runner = CliRunner()
        fake_db = MagicMock()
        fake_cur = MagicMock()
        fake_cur.fetchone.side_effect = [None, (42,)]  # no existing fixture, then run_id
        fake_conn = MagicMock()
        fake_conn.cursor.return_value.__enter__.return_value = fake_cur
        fake_db.transaction.return_value.__enter__.return_value = fake_conn

        with patch("sibyl.db.get_db", return_value=fake_db):
            result = runner.invoke(db_app, ["seed", "--yes"])

        assert result.exit_code == 0, result.output
        assert "Inserted fixture" in result.output
        assert "42" in result.output

    def test_idempotent_on_existing_fixture(self):
        runner = CliRunner()
        fake_db = MagicMock()
        fake_cur = MagicMock()
        fake_cur.fetchone.return_value = (7,)  # existing fixture row
        fake_conn = MagicMock()
        fake_conn.cursor.return_value.__enter__.return_value = fake_cur
        fake_db.transaction.return_value.__enter__.return_value = fake_conn

        with patch("sibyl.db.get_db", return_value=fake_db):
            result = runner.invoke(db_app, ["seed", "--yes"])

        assert result.exit_code == 0
        assert "Fixture run already exists" in result.output

    def test_db_error_suggests_migrate(self):
        runner = CliRunner()
        fake_db = MagicMock()
        fake_db.transaction.side_effect = RuntimeError("relation festina_runs does not exist")

        with patch("sibyl.db.get_db", return_value=fake_db):
            result = runner.invoke(db_app, ["seed", "--yes"])

        assert result.exit_code == 1
        assert "Seed failed" in result.output
        # Operator gets the actionable hint.
        assert "sibyl db migrate" in result.output


class TestSibylDatabaseConfigToUrl:
    def test_url_with_password(self):
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig(
            host="localhost", port=5433, dbname="sibyl", user="sibyl", password="secret"
        )
        assert cfg.to_url() == "postgresql://sibyl:secret@localhost:5433/sibyl"

    def test_url_without_password(self):
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig(
            host="localhost", port=5433, dbname="sibyl", user="sibyl", password=""
        )
        assert cfg.to_url() == "postgresql://sibyl@localhost:5433/sibyl"

    def test_password_special_chars_url_encoded(self):
        # Passwords with @ / ? would break the URL parser without encoding.
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig(
            host="localhost",
            port=5433,
            dbname="sibyl",
            user="sibyl",
            password="p@ss/word?",
        )
        url = cfg.to_url()
        assert "p%40ss%2Fword%3F" in url
        # And the structural anchor (@host) is still parseable.
        assert url.endswith("@localhost:5433/sibyl")
