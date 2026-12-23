# Releasing

For maintainers. Nothing here runs by default.

## Publishing to PyPI

`.github/workflows/release.yml` publishes with PyPI trusted publishing, so no token is
stored. PyPI's publisher for `recura` is: owner `Ojasvi-Poonia`, repository `Recura`,
workflow `release.yml`, environment `pypi`. Renaming the file or the environment stops
publishing until the publisher on PyPI is changed to match.

1. On a branch, set the version in `pyproject.toml`, `src/__init__.py`, `server.json`
   (twice) and `plugins/recura/.claude-plugin/plugin.json`, and move the CHANGELOG's
   Unreleased lines under the new version. Tests fail if these disagree. Merge it.
2. Publish a GitHub release from main whose tag is `v` plus the version (`v0.2.0`). The
   workflow refuses any other tag, builds the sdist and wheel, checks them with
   `twine check --strict`, installs the wheel and asks it one question, then uploads.
3. A file on PyPI can never be uploaded again, even after it is deleted. If the package
   is wrong after upload, fix it and release the next patch version. If only one of the
   two files went up, re-run the failed publish job: the missing file can still be added.

Optionally, require a reviewer on the `pypi` environment (repository Settings,
Environments), so each upload waits for a click.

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
