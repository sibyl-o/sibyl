"""Migration 076 (#2676, PM ruling B): ``weather_research_determination`` is a schema CLONE of
``venue_determination`` as 069 + 070 + 073 + 074 leave it, and never a view over it.

Static: the column definitions, the CHECK, the indexes and the append-only trigger are read
out of the migration files' own DDL and compared, so a column added to one table and not the
other fails here. The catalog-level comparison against real Postgres is
``tests/integration/test_weather_research_determination_pg.py``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
VERSIONS = REPO / "migrations" / "versions"
M076 = VERSIONS / "076_weather_research_determination.py"


def _module(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def _assign(path: Path, name: str) -> object:
    for node in _module(path).body:
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                assert node.value is not None
                return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not in {path.name}")


def _sql(path: Path, fn: str) -> str:
    """Every string literal passed to ``op.execute`` in ``fn``, joined, comments stripped."""
    out: list[str] = []
    for node in _module(path).body:
        if isinstance(node, ast.FunctionDef) and node.name == fn:
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "execute"
                    and call.args
                    and isinstance(call.args[0], ast.Constant)
                ):
                    out.append(str(call.args[0].value))
    text = "\n".join(out)
    return re.sub(r"--[^\n]*", "", text)


def _norm(s: str) -> str:
    return " ".join(s.split())


def _create_body(sql: str, table: str) -> str:
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\s*\)\s*$", sql, re.S | re.M)
    assert m, f"no CREATE TABLE {table}"
    return m.group(1)


def _columns(body: str) -> dict[str, str]:
    cols: dict[str, str] = {}
    for part in (p.strip() for p in body.split(",\n")):
        if not part or part.upper().startswith("CONSTRAINT"):
            continue
        name, _, rest = part.partition(" ")
        cols[name] = _norm(rest)
    return cols


def _checks(body: str) -> list[str]:
    return [_norm(c) for c in re.findall(r"CHECK \((.*?)\)\s*(?:,|$)", body, re.S)]


def _venue_columns_after_074() -> dict[str, str]:
    cols = _columns(_create_body(_sql(VERSIONS / "069_venue_determination.py", "upgrade"),
                                 "venue_determination"))  # fmt: skip
    for f in (
        "070_venue_determination_expiration_value.py",
        "073_venue_determination_settlement_value.py",
        "074_venue_determination_rules_primary.py",
    ):
        for name, typ in re.findall(
            r"ALTER TABLE venue_determination\s+ADD COLUMN IF NOT EXISTS (\w+) (\w+)",
            _sql(VERSIONS / f, "upgrade"),
        ):
            cols[name] = typ
    return cols


def _index_columns(sql: str, table: str) -> list[str]:
    return sorted(_norm(c) for c in re.findall(rf"ON {table} \(([^)]*)\)", sql))


def test_076_chains_off_075():
    assert _assign(M076, "revision") == "076"
    assert _assign(M076, "down_revision") == _assign(
        VERSIONS / "075_nfl_prop_market_terms.py", "revision"
    )


def test_the_column_set_and_every_definition_is_the_venue_tables_after_074():
    venue = _venue_columns_after_074()
    research = _columns(_create_body(_sql(M076, "upgrade"), "weather_research_determination"))
    assert len(venue) == 16  # 13 at 069, then 070, 073 and 074 add one each
    assert list(research) == list(venue)  # same columns, same order
    assert research == venue  # same type, NOT NULL, PRIMARY KEY and DEFAULT, per column


def test_the_check_constraint_is_the_same_under_a_new_name():
    v_body = _create_body(_sql(VERSIONS / "069_venue_determination.py", "upgrade"),
                          "venue_determination")  # fmt: skip
    r_body = _create_body(_sql(M076, "upgrade"), "weather_research_determination")
    assert _checks(r_body) == _checks(v_body) and _checks(v_body)
    assert "CONSTRAINT weather_research_determination_attachment_ck" in r_body
    assert "venue_determination_attachment_ck" not in r_body


def test_the_indexes_are_the_same_columns_under_new_names():
    v_sql = _sql(VERSIONS / "069_venue_determination.py", "upgrade")
    r_sql = _sql(M076, "upgrade")
    assert _index_columns(r_sql, "weather_research_determination") == _index_columns(
        v_sql, "venue_determination"
    ) == ["domain, fetched_at", "requested_ticker"]  # fmt: skip
    for name in re.findall(r"CREATE INDEX IF NOT EXISTS (\w+)", r_sql):
        assert name.startswith("ix_weather_research_determination_"), name


def test_it_is_append_only_like_the_venue_table():
    r_sql = _norm(_sql(M076, "upgrade"))
    assert "BEFORE UPDATE OR DELETE ON weather_research_determination" in r_sql
    assert "EXECUTE FUNCTION weather_research_determination_append_only()" in r_sql


def test_it_is_a_table_never_a_view_and_never_touches_the_venue_table():
    up = _sql(M076, "upgrade")
    assert not re.search(r"\bVIEW\b", up, re.I)
    assert not re.search(r"\bLIKE\b|\bAS\s+SELECT\b|\bINHERITS\b", up, re.I)
    assert not re.search(r"\bvenue_determination\b", up)  # no ALTER, no reference at all
    assert not re.search(r"\bvenue_determination\b", _sql(M076, "downgrade"))


def test_the_downgrade_drops_the_table():
    down = _norm(_sql(M076, "downgrade"))
    assert "DROP TABLE IF EXISTS weather_research_determination" in down
    assert "DROP FUNCTION IF EXISTS weather_research_determination_append_only()" in down
