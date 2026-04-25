"""Validation tests for Sibyl Grafana dashboards (Phase B of Ops Console plan).

Each new dashboard JSON must:
  * Be valid JSON.
  * Have a non-empty `panels` array.
  * Each panel must declare `id`, `gridPos`, `targets`, and `datasource`.
  * Per-domain dashboard must declare a `templating` variable named `domain`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

DASHBOARDS_DIR = (
    Path(__file__).resolve().parents[3]
    / "deploy"
    / "observability"
    / "grafana"
    / "dashboards"
)

NEW_DASHBOARDS = [
    "sibyl-live.json",
    "sibyl-risk.json",
    "sibyl-domain.json",
    "sibyl-infra.json",
]


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_dashboard_loads(filename: str) -> None:
    """Every new dashboard JSON file is loadable."""
    path = DASHBOARDS_DIR / filename
    assert path.exists(), f"missing dashboard {path}"
    with path.open() as fh:
        data = json.load(fh)
    assert isinstance(data, dict), f"{filename} must decode to a dict"


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_dashboard_has_panels(filename: str) -> None:
    """Every new dashboard has a non-empty panels list."""
    with (DASHBOARDS_DIR / filename).open() as fh:
        data = json.load(fh)
    assert "panels" in data, f"{filename} missing top-level 'panels'"
    assert isinstance(data["panels"], list)
    assert len(data["panels"]) > 0, f"{filename} has no panels"


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_panels_have_required_fields(filename: str) -> None:
    """Every panel declares id, gridPos, targets, datasource."""
    with (DASHBOARDS_DIR / filename).open() as fh:
        data = json.load(fh)
    panels = data["panels"]
    for panel in panels:
        title = panel.get("title", "<untitled>")
        assert "id" in panel, f"{filename}:{title} missing 'id'"
        assert "gridPos" in panel, f"{filename}:{title} missing 'gridPos'"
        assert "targets" in panel, f"{filename}:{title} missing 'targets'"
        assert "datasource" in panel, f"{filename}:{title} missing 'datasource'"
        # gridPos must declare h, w, x, y
        for key in ("h", "w", "x", "y"):
            assert key in panel["gridPos"], (
                f"{filename}:{title} gridPos missing '{key}'"
            )
        # at least one target
        assert isinstance(panel["targets"], list)
        assert len(panel["targets"]) >= 1, (
            f"{filename}:{title} has empty 'targets'"
        )


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_panel_ids_unique(filename: str) -> None:
    """Panel ids are unique within a dashboard."""
    with (DASHBOARDS_DIR / filename).open() as fh:
        data = json.load(fh)
    ids = [p["id"] for p in data["panels"]]
    assert len(ids) == len(set(ids)), f"{filename} has duplicate panel ids"


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_dashboard_metadata(filename: str) -> None:
    """Every dashboard declares editable, style, timezone, uid, title."""
    with (DASHBOARDS_DIR / filename).open() as fh:
        data = json.load(fh)
    assert data.get("editable") is True
    assert data.get("style") == "dark"
    assert data.get("timezone") == "browser"
    assert data.get("uid"), f"{filename} missing 'uid'"
    assert data.get("title"), f"{filename} missing 'title'"


def test_domain_dashboard_templating() -> None:
    """sibyl-domain.json must declare a `domain` template variable."""
    with (DASHBOARDS_DIR / "sibyl-domain.json").open() as fh:
        data = json.load(fh)
    templating = data.get("templating", {})
    assert isinstance(templating, dict), "templating must be a dict"
    var_list = templating.get("list", [])
    assert isinstance(var_list, list)
    assert len(var_list) >= 1, "sibyl-domain.json needs at least one variable"
    domain_vars = [v for v in var_list if v.get("name") == "domain"]
    assert len(domain_vars) == 1, "sibyl-domain.json must define `domain` variable"
    domain_var = domain_vars[0]
    assert domain_var.get("type") == "query"
    assert domain_var.get("multi") is False
    ds = domain_var.get("datasource", {})
    assert ds.get("type") == "prometheus"
    # query references label_values on a sibyl_ metric
    query = domain_var.get("query")
    if isinstance(query, dict):
        query_text = query.get("query", "")
    else:
        query_text = str(query)
    assert "label_values" in query_text
    assert "domain" in query_text


@pytest.mark.parametrize("filename", NEW_DASHBOARDS)
def test_dashboard_inputs(filename: str) -> None:
    """Every dashboard declares __inputs referencing the Prometheus datasource."""
    with (DASHBOARDS_DIR / filename).open() as fh:
        data = json.load(fh)
    inputs = data.get("__inputs")
    assert isinstance(inputs, list) and len(inputs) >= 1, (
        f"{filename} missing __inputs"
    )
    prom_input = next(
        (inp for inp in inputs if inp.get("pluginId") == "prometheus"), None
    )
    assert prom_input is not None, (
        f"{filename} __inputs must include a Prometheus datasource entry"
    )
