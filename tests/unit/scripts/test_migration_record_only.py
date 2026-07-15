import pathlib


def test_record_only_migration_declares_column():
    src = pathlib.Path("migrations/versions/054_alpha_ledger_record_only.py").read_text()
    assert 'down_revision: str | None = "053"' in src
    assert "ADD COLUMN IF NOT EXISTS record_only BOOLEAN NOT NULL DEFAULT FALSE" in src
    assert "DROP COLUMN IF EXISTS record_only" in src
