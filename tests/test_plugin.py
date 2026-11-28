"""The Claude Code plugin in plugin/ must stay in step with the package."""

import asyncio
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugin"
SKILL = PLUGIN / "skills" / "delta-cube" / "SKILL.md"


def _pyproject_version() -> str:
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    assert match, "pyproject.toml has no version line"
    return match.group(1)


def _pinned_versions() -> list[str]:
    config = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))
    pins = []
    for server in config["mcpServers"].values():
        for arg in server["args"]:
            match = re.fullmatch(r"delta-cube@(.+)", arg)
            if match:
                pins.append(match.group(1))
    return pins


def _skill_parts() -> tuple[dict[str, str], str]:
    text = SKILL.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, "SKILL.md has no frontmatter"
    fields: dict[str, str] = {}
    key = None
    for line in match.group(1).splitlines():
        top = re.match(r"^([a-z-]+):\s*(.*)$", line)
        if top:
            key, value = top.group(1), top.group(2)
            fields[key] = "" if value in (">-", ">", "|") else value
        elif key:
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields, match.group(2)


def test_plugin_version_matches_the_package():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "delta-cube"
    assert manifest["version"] == _pyproject_version()


def test_mcp_server_is_pinned_to_the_package_version():
    assert _pinned_versions() == [_pyproject_version()]


def test_skill_frontmatter_is_valid():
    fields, _ = _skill_parts()
    assert fields["name"] == SKILL.parent.name == "delta-cube"
    description = fields["description"]
    assert 0 < len(description) < 1024
    assert "<" not in description and ">" not in description


def test_skill_stays_short():
    assert len(SKILL.read_text(encoding="utf-8").splitlines()) < 150


def test_every_tool_the_skill_names_is_registered():
    from delta_cube.server import mcp

    registered = {tool.name for tool in asyncio.run(mcp.list_tools())}
    _, body = _skill_parts()
    mentioned = set(re.findall(r"(?<![\w-])cube_[a-z_]+", body))
    assert mentioned, "the skill names no cube_* tool"
    unknown = {name for name in mentioned if name not in registered}
    # 
    # A trailing underscore is a prefix or wildcard (`cube_*`, `cube_export_*`).
    unknown = {name for name in unknown if not name.endswith("_")}
    assert not unknown, f"SKILL.md names tools the server does not register: {sorted(unknown)}"


def test_the_server_name_the_skill_states_is_the_real_one():
    from delta_cube.server import mcp

    assert mcp.name == "deltacodecube"
    config = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))
    assert list(config["mcpServers"]) == [mcp.name]
