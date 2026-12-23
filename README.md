# patchwork-mcp-server

A Model Context Protocol (MCP) server that exposes the
[Patchwork](https://patchwork.kernel.org) REST API to LLM-based coding
agents (Claude Code, Claude Desktop, Cursor, etc.).

It is a **read-only** wrapper that works with any number of Patchwork sites: by
default patchwork.kernel.org (`kernel`) and patchwork.ozlabs.org (`ozlabs`,
U-Boot and others). You can ask the agent things like:

- "What's the state of my latest `seg6:` series on netdev?"
- "Show me failing CI checks on patch 14553325."
- "List the cover-letter thread for series 1089407."
- "What happened to everything I sent since December 1?"
- "Find the patch with Message-Id `20260505-seg6-mobile-v2-0-...`."

Without this server, the same questions either require a working
`~/.pwclientrc` (which has trouble with CI checks and comment threads)
or hand-rolled `curl` against the REST API.

## Install

Requires Python 3.10+. Install with [uv](https://docs.astral.sh/uv/):

```bash
# From PyPI (preferred once published)
uv tool install patchwork-mcp-server

# From a local checkout
uv tool install .

# From a Git remote
uv tool install git+https://github.com/higebu/patchwork-mcp-server
```

The package installs a `patchwork-mcp-server` executable into `~/.local/bin/`. To
refresh an existing install after editing source locally:

```bash
uv tool install --reinstall .
```

## Configuration

| Variable                | Default              | Purpose                                          |
|-------------------------|----------------------|--------------------------------------------------|
| `PATCHWORK_SITES`       | `kernel` and `ozlabs` | Sites as `name=url[@api_version],...`, the default one first |
| `PATCHWORK_URL`         | unset                | Use this single instance instead                 |
| `PATCHWORK_API_VERSION` | `1.2`                | REST API version for `PATCHWORK_URL`             |

Read-only access to public Patchwork instances needs no credentials.

## Connect to Claude Code

After `uv tool install`, the executable is on your `PATH`, so registration
needs no path:

```bash
claude mcp add patchwork-mcp-server -- patchwork-mcp-server
```

For Claude Desktop, add it to `~/.config/claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "patchwork": {
      "command": "patchwork-mcp-server"
    }
  }
}
```

## Tools

| Tool             | Purpose                                                                    |
|------------------|----------------------------------------------------------------------------|
| `submissions`    | What one person sent to a site, by series, with the state in every project. |
| `find_by_msgid`  | Look up patches/covers by Message-Id across the projects of a site.        |
| `search_patches` | Newest patches by name, project, state, submitter, date.                   |
| `recent_series`  | Newest cover letters on a project, optional submitter filter and revision collapse. |
| `get_series`     | Series with every patch's state, delegate, archived flag, check summary.   |
| `get_patch`      | Single patch with submitter, tags, series links; optional diff.            |
| `get_checks`     | CI checks for a patch (checkpatch, build_*, sashiko-*, contest, ...). Optional `fail_only`. |
| `get_comments`   | Replies to a cover letter, a patch or a whole series (time-ordered, body preview). |
| `get_events`     | State changes, delegation, CI results, comments, newest first.             |
| `list_projects`  | Projects of a site, optional name filter.                                  |

Every tool takes `project`, which names both the site and the project on it. One
call queries one site.

| `project`          | Meaning                                                  |
|--------------------|----------------------------------------------------------|
| `ozlabs/uboot`     | U-Boot on patchwork.ozlabs.org                           |
| `kernel/linux-pci` | linux-pci on patchwork.kernel.org                        |
| `ozlabs`           | All projects of the site                                 |
| `netdevbpf`        | A project of the default site                            |

Things to know:

- Ids belong to one site. With several sites configured, tools that take an id
  need `project` with a site: `ozlabs/uboot` or just `ozlabs`.
- `submitter` is an exact email or a numeric id; Patchwork does not search
  people by name without an account. An email is also tried as the
  `devnull+...@kernel.org` address of b4's web endpoint.
- patchwork.kernel.org searches names only within a `project`.
- Comment events need API 1.3, which patchwork.ozlabs.org does not have.
- All times are UTC.

## Example interaction

> What's the state of my SRv6 Mobile series on netdev?

Behind the scenes the agent calls:

1. `find_by_msgid("20260505-seg6-mobile-v2-0-9e8022bdfdb6@gmail.com")`
   to discover series id `1089407` on `netdevbpf`.
2. `get_series(1089407, project="kernel")` for the per-patch state table.
3. `get_checks(<lead_patch>, fail_only=True, project="kernel")` to triage CI.
4. `get_comments("cover", 14117478, project="kernel")` to read the thread.

## Development

```bash
cd patchwork-mcp-server
uv sync --group dev
just check          # ruff lint + format check + pytest
```

`just release patch` bumps the version, regenerates `CHANGELOG.md` via
`git-cliff`, and tags locally. Push the tag to trigger the PyPI release
workflow.

## License

MIT
