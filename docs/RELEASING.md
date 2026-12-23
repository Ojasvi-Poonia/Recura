# Releasing

For maintainers. Nothing here runs by default.

## Publishing to the MCP registry

`server.json` at the repository root is the registry listing; `tests/test_server_json.py` keeps its name, version and package in step with `pyproject.toml` and the README's `mcp-name` marker.

Publish the package to PyPI first using trusted publishing (the repository owner must
set up the PyPI trusted publisher). Then log in and publish the registry listing:

```bash
mcp-publisher login github
mcp-publisher publish
```

Before publishing, run `mcp-publisher validate` against the registry schema. The
registry listing cannot be published until the matching package version is on PyPI.

## The Claude Code plugin

`plugins/recura/.mcp.json` starts the server with
`uvx --from "recura[mcp] @ git+https://github.com/Ojasvi-Poonia/Recura@<commit>" recura mcp`,
pinned to a full commit so an unchanged plugin always runs the same server. To ship a
server change to plugin users, move the pin to a commit on main that contains it. Once a
version is on PyPI, change the argument to `recura[mcp]==<version>`. `plugins/recura/.claude-plugin/plugin.json` carries the package
version; `tests/test_claude_plugin.py` fails when the two differ, and Claude Code offers
users the update when the version changes.
