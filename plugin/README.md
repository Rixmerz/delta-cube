# delta-cube: Claude Code plugin

Packages the delta-cube MCP server and a skill that tells an agent which single
call answers which structural-quality question.

Install through a marketplace that lists this plugin (source `git-subdir`, path
`plugin` of `https://github.com/Rixmerz/delta-cube`):

```
/plugin marketplace add <marketplace>
/plugin install delta-cube@<marketplace>
```

Contents:

- `.claude-plugin/plugin.json`: the manifest. Its version matches the package.
- `.mcp.json`: runs `uvx delta-cube@<same version>` over stdio as the
  `deltacodecube` server. Requires `uv`.
- `skills/delta-cube/SKILL.md`: hotspots, review of a change, and the other
  `cube_*` tools in one compact table.

The index is a local database.
