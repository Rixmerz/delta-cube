"""The version is written in two places, so the two have to agree.

They did not: `__init__.__version__` read 1.0.0 while `pyproject.toml` read
0.1.0, which is not a near miss — one of them claimed a stable release of a
package the other called an early alpha. Anyone reading the installed module
got a different answer from anyone reading the manifest, and nothing said so.
"""

import re
import tomllib
from pathlib import Path

import delta_cube

REPO = Path(__file__).resolve().parents[1]


def test_the_module_and_the_manifest_agree():
    manifest = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert delta_cube.__version__ == manifest["project"]["version"]


def test_the_changelog_has_an_entry_for_this_version():
    """A release nobody wrote down is a release nobody can read the diff of."""
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = re.compile(rf"^## \[{re.escape(delta_cube.__version__)}\]", re.M)
    assert heading.search(changelog), (
        f"CHANGELOG.md has no `## [{delta_cube.__version__}]` heading"
    )


def test_no_document_still_claims_the_old_dimension_count():
    """63 was the count before the lexical axis grew from 50 to 65. It outlived
    the code in four files; a test is cheaper than finding the fifth by hand."""
    from delta_cube.cube.code_point import TOTAL_DIMS

    assert TOTAL_DIMS == 86
    for name in ("README.md", "pyproject.toml", "docs/skill/SKILL.md"):
        text = (REPO / name).read_text(encoding="utf-8")
        assert "63D" not in text, f"{name} still says 63D; the code says {TOTAL_DIMS}"
