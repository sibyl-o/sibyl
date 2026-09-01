"""Task 3 (B-6/B-9): research slice + collector joins it with OnFailure.

The research verdict collector must run under a dedicated slice with CPU prioritization
(B-6), and its own failure must trigger a page alert (B-9, the fail-open layer all other
instruments assume exists).

Parse-only: this NEVER starts the units — it guards the unit-file contract so a future
edit can't silently delete the slice, forget the Slice= directive, or drop the OnFailure
that makes collection failures visible to paging.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SLICE_FILE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-research.slice"
COLLECTOR_FILE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-verdict-collect.service"


def _section_lines(content: str, section: str) -> list[str]:
    """Lines inside a named INI section (raw, not via configparser)."""
    lines: list[str] = []
    in_section = False
    for raw in content.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == f"[{section}]"
            continue
        if in_section:
            lines.append(raw)
    return lines


def _directive(lines: list[str], key: str) -> list[str]:
    """Every value assigned to a systemd directive, in file order."""
    prefix = f"{key}="
    return [s[len(prefix) :] for line in lines if (s := line.strip()).startswith(prefix)]


def test_slice_file_exists() -> None:
    """The research slice must exist as a file on disk."""
    assert SLICE_FILE.is_file(), f"{SLICE_FILE} missing — create it with CPUWeight=500"


def test_slice_has_description() -> None:
    """Slice must have a Description explaining its purpose (B-6)."""
    content = SLICE_FILE.read_text()
    unit_lines = _section_lines(content, "Unit")
    descriptions = _directive(unit_lines, "Description")
    assert descriptions, "sibyl-research.slice must have [Unit] Description"
    # Check that the description mentions the purpose
    desc = " ".join(descriptions)
    assert "research" in desc.lower(), "Description must mention research (the slice's purpose)"


def test_slice_cpu_weight_is_pinned() -> None:
    """CPUWeight must be EXACTLY 500 — RSI work outranks CI (bootstrap spec B-6).

    The slice prioritizes the verdict collector against background CI/compute jobs.
    This value is deliberate and must not be changed without a specification update.
    """
    content = SLICE_FILE.read_text()
    slice_lines = _section_lines(content, "Slice")
    weights = _directive(slice_lines, "CPUWeight")
    assert weights, "sibyl-research.slice [Slice] must have CPUWeight set"
    assert weights[-1] == "500", (
        f"CPUWeight={weights[-1]!r} != the pinned '500' — this prioritizes RSI work "
        "over CI jobs. Change deliberately or not at all (bootstrap spec B-6)."
    )


def test_collector_service_exists() -> None:
    """The verdict collector service must exist."""
    assert COLLECTOR_FILE.is_file(), f"{COLLECTOR_FILE} missing"


def test_collector_joins_research_slice() -> None:
    """Collector [Service] must set Slice=sibyl-research.slice (B-6).

    The slice ensures the collector runs under CPU weight 500, prioritizing its work
    over background CI jobs. Without this, the collector could starve under load.
    """
    content = COLLECTOR_FILE.read_text()
    service_lines = _section_lines(content, "Service")
    slices = _directive(service_lines, "Slice")
    assert slices == ["sibyl-research.slice"], (
        f"collector [Service] must set Slice=sibyl-research.slice, got {slices!r}"
    )


def test_collector_has_onfailure_alert() -> None:
    """Collector [Unit] must set OnFailure=sibyl-alert@%N.service (B-9).

    The collector is the fail-open layer that surfaces research verdicts. Its own
    failure must page the operator immediately — a silent collection failure defeats
    the entire research loop. This directive ensures systemd runs the alert template
    if the collector exits non-zero.
    """
    content = COLLECTOR_FILE.read_text()
    unit_lines = _section_lines(content, "Unit")
    failures = _directive(unit_lines, "OnFailure")
    assert failures == ["sibyl-alert@%N.service"], (
        f"collector [Unit] must set OnFailure=sibyl-alert@%N.service, got {failures!r}"
    )


def test_collector_onfailure_has_b9_comment() -> None:
    """The OnFailure directive must have a B-9 comment explaining why.

    The comment provides rationale for future maintainers: this is not a cosmetic
    directive, but essential infrastructure for the fail-open contract.
    """
    content = COLLECTOR_FILE.read_text()
    # Look for the comment line before or on the OnFailure line
    has_comment = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# B-9:"):
            has_comment = True
            break
    assert has_comment, (
        "collector unit must have a '# B-9: ...' comment explaining the OnFailure directive"
    )


def test_collector_onfailure_comment_mentions_fail_open() -> None:
    """The B-9 comment must mention that the collector is the fail-open layer."""
    content = COLLECTOR_FILE.read_text()
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# B-9:"):
            assert "fail-open" in line.lower(), (
                "B-9 comment must explain that the collector is the fail-open layer"
            )
            break
