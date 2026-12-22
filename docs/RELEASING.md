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
