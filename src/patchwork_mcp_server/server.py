from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Annotated, Literal, NamedTuple

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from patchwork_mcp_server.client import PatchworkClient, PatchworkError, split_userinfo

# The first site is the default one.
# The ozlabs proxy fails requests over 11 s: keep them small and one at a time.
DEFAULT_SITES = {
    "kernel": {
        "base_url": "https://patchwork.kernel.org",
        "api_version": "1.3",
        "page_size": 160,
        "concurrency": 4,
    },
    "ozlabs": {"base_url": "https://patchwork.ozlabs.org"},
}
STANDARD_STATES = {
    "new",
    "under-review",
    "accepted",
    "rejected",
    "rfc",
    "not-applicable",
    "changes-requested",
    "awaiting-upstream",
    "superseded",
    "deferred",
}
EventCategory = Literal[
    "cover-created",
    "patch-created",
    "patch-completed",
    "patch-state-changed",
    "patch-delegated",
    "patch-relation-changed",
    "check-created",
    "series-created",
    "series-completed",
    "cover-comment-created",
    "patch-comment-created",
]


def _site_config() -> dict[str, dict]:
    if url := os.environ.get("PATCHWORK_URL"):
        version = os.environ.get("PATCHWORK_API_VERSION", "1.2")
        return {"default": {"base_url": url, "api_version": version}}
    if not (spec := os.environ.get("PATCHWORK_SITES")):
        return DEFAULT_SITES
    sites = {}
    for item in spec.split(","):
        name, _, address = item.strip().partition("=")
        url, version = re.fullmatch(r"(.*?)(?:@(\d+\.\d+))?", address).groups()
        sites[name] = {"base_url": url, "api_version": version or "1.2"}
    return sites


def _instructions() -> str:
    sites = _site_config()
    default = next(iter(sites))
    known = ", ".join(f"'{n}' = {split_userinfo(c['base_url'])[0]}" for n, c in sites.items())
    return (
        "Read-only access to Patchwork, the patch tracker of kernel-style mailing lists. "
        f"Sites: {known}. Every tool takes `project`, which names the site and the mailing list "
        "on it: 'kernel/linux-pci', 'ozlabs/uboot' (U-Boot). A site name alone means all its "
        f"projects; a project name alone is looked up on '{default}'. One call queries one site. "
        "One mail sent to several lists is a separate patch with its own id and state in every "
        "project; the maintainer's project has the state that matters. Numeric ids, people's "
        "included, are valid only on the site they came from. All times are UTC. "
        "patchwork.ozlabs.org can be slow: a call may take up to a minute."
    )


mcp = MCPServer("patchwork-mcp", instructions=_instructions())


def tool(fn: Callable) -> Callable:
    """Register a read-only tool; only ``ToolError`` text reaches the model."""

    @functools.wraps(fn)
    def call(*args: object, **kwargs: object) -> object:
        try:
            return fn(*args, **kwargs)
        except (PatchworkError, ValueError) as e:
            raise ToolError(str(e)) from e

    mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))(call)
    return fn


_client: dict[str, PatchworkClient] | None = None

Project = Annotated[
    str | None,
    Field(
        description="'site/project', e.g. 'kernel/linux-pci' or 'ozlabs/uboot'; "
        "a site alone ('ozlabs') means all its projects"
    ),
]
IdProject = Annotated[
    str | None,
    Field(
        description="Where the id comes from: 'ozlabs/uboot' or just the site, 'ozlabs'. "
        "The same number is another item on another site."
    ),
]
Submitter = Annotated[
    str | int | None,
    Field(
        description="Exact email, or the person's numeric id on that site. "
        "Names are not searchable without an account."
    ),
]
Since = Annotated[
    str | None,
    Field(description="Only items after this ISO-8601 time; UTC unless it has an offset"),
]


class Target(NamedTuple):
    site: str
    client: PatchworkClient
    project: str | None


def _get_sites() -> dict[str, PatchworkClient]:
    global _client
    if _client is None:
        _client = {name: PatchworkClient(**conf) for name, conf in _site_config().items()}
    return _client


def _resolve(project: str | None, for_id: bool = False) -> Target:
    """Split 'site/project'; ``for_id`` refuses to guess the site."""
    sites = _get_sites()
    site, slash, name = (project or "").strip().partition("/")
    if not slash and site not in sites:
        if for_id and len(sites) > 1:
            raise ValueError(
                f"ids differ between sites, pass project with a site: {', '.join(sites)}"
            )
        site, name = next(iter(sites)), site
    if site not in sites:
        raise ValueError(f"unknown site {site!r}, configured: {', '.join(sites)}")
    return Target(site, sites[site], name or None)


def _address(site: str, item: dict) -> str | None:
    """The project of ``item`` in the form that ``_resolve`` accepts."""
    name = (item.get("project") or {}).get("link_name")
    return f"{site}/{name}" if name and len(_get_sites()) > 1 else name


def _author(item: dict) -> str | None:
    """Name, or the address of a sender without one, as Patchwork itself shows it."""
    person = item.get("submitter") or {}
    return person.get("name") or person.get("email")


def _check_project(target: Target) -> None:
    if target.project and not target.client.has_project(target.project):
        raise ValueError(
            f"no project {target.project!r} on site {target.site!r} "
            f"(sites: {', '.join(_get_sites())}), see list_projects"
        )


def _utc(date: str | None) -> str | None:
    """Drop the offset: ozlabs appends its local one to times that are already UTC."""
    if not date:
        return None
    return re.sub(r"(\.\d+)?([+-]\d\d:\d\d|Z)?$", "", date) + "Z"


def _query_time(value: str | None) -> str | None:
    """Convert to the only form both sites accept: UTC without an offset."""
    if value is None:
        return None
    when = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", value.strip()))
    if when.tzinfo:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when.isoformat(timespec="seconds")


def _submitters(submitter: str | int | None) -> list[str | None]:
    """Values to query one by one: an unknown address empties a combined query."""
    if submitter is None:
        return [None]
    who = str(submitter).strip()
    if "@" in who:
        # b4's web endpoint sends as devnull+user.example.org@kernel.org.
        relay = f"devnull+{who.replace('@', '.')}@kernel.org"
        return [who] if who.startswith("devnull+") else [who, relay]
    if not who.isdigit():
        raise ValueError("submitter must be an exact email or a numeric id")
    return [who]


def _query(
    target: Target,
    path: str,
    limit: int,
    submitter: str | int | None = None,
    **params: object,
) -> list[dict]:
    """Newest-first query that reports filters the server would silently ignore."""
    rows: list[dict] = []
    for person in _submitters(submitter):
        rows += target.client.collect(
            path, limit, submitter=person, project=target.project, order="-id", **params
        )
    if not rows:
        _check_project(target)
        states = params.get("state") or []
        unknown = set([states] if isinstance(states, str) else states) - STANDARD_STATES
        if unknown:
            raise ValueError(
                f"no matches; {sorted(unknown)} is not a standard state "
                f"({', '.join(sorted(STANDARD_STATES))}) and may not exist on this site"
            )
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows[:limit]


def _compact_patch(site: str, p: dict) -> dict:
    return {
        "id": p["id"],
        "name": p["name"],
        "state": p["state"],
        "project": _address(site, p),
        "series_ids": [s["id"] for s in p.get("series") or []],
        "msgid": p["msgid"],
        "date": _utc(p["date"]),
        "submitter": _author(p),
    }


def _compact_cover(site: str, c: dict) -> dict:
    series = (c.get("series") or [{}])[0]
    return {
        "cover_id": c["id"],
        "name": c["name"],
        "series_id": series.get("id"),
        "series_name": series.get("name"),
        "version": series.get("version", 1),
        "project": _address(site, c),
        "msgid": c["msgid"],
        "date": _utc(c["date"]),
        "submitter": _author(c),
    }


def _full_patch(site: str, p: dict) -> dict:
    return {
        "id": p["id"],
        "name": p["name"],
        "state": p["state"],
        "archived": p["archived"],
        "delegate": (p.get("delegate") or {}).get("username"),
        "submitter": _author(p),
        "submitter_id": p.get("submitter", {}).get("id"),
        "submitter_email": p.get("submitter", {}).get("email"),
        "project": _address(site, p),
        "msgid": p["msgid"],
        "date": _utc(p["date"]),
        "tags": p.get("tags") or {},
        "check_summary": p.get("check"),
        "commit_ref": p.get("commit_ref"),
        "series": [
            {"id": s["id"], "name": s["name"], "version": s.get("version")}
            for s in (p.get("series") or [])
        ],
        "list_archive_url": p.get("list_archive_url"),
        "web_url": p.get("web_url"),
        "mbox_url": p.get("mbox"),
    }


def _compact_event(site: str, e: dict) -> dict:
    payload = e.get("payload") or {}
    row: dict = {
        "id": e["id"],
        "date": _utc(e["date"]),
        "category": e["category"],
        "project": _address(site, e),
        "actor": (e.get("actor") or {}).get("username"),
    }
    for key, value in payload.items():
        if key in ("patch", "cover", "series") and value:
            row[key] = {"id": value["id"], "name": value.get("name")}
        elif key == "check" and value:
            row[key] = {k: value.get(k) for k in ("context", "state", "target_url")}
        elif key == "comment" and value:
            row[key] = {k: value.get(k) for k in ("msgid", "web_url")}
        elif isinstance(value, dict):
            row[key] = value.get("username") or value.get("id")
        elif value:
            row[key] = value
    return {k: v for k, v in row.items() if v is not None}


def _position(name: str) -> int:
    match = re.match(r"\[[^\]]*?(\d+)/\d+[^\]]*\]", name)
    return int(match[1]) if match else 0


@tool
def list_projects(
    project: Annotated[
        str | None, Field(description="Site to list, e.g. 'ozlabs'; the default site if omitted")
    ] = None,
    query: Annotated[str | None, Field(description="Substring of the project or list name")] = None,
) -> list[dict]:
    """List the projects of one site (one project per mailing list).

    link_name is the value for every ``project`` argument.
    """
    target = _resolve(project)
    rows = [
        {
            "id": p["id"],
            "link_name": _address(target.site, {"project": p}),
            "name": p["name"],
            "list_id": p.get("list_id"),
        }
        for p in target.client.projects()
    ]
    needle = (query or "").lower()
    return [r for r in rows if needle in f"{r['link_name']} {r['name']} {r['list_id']}".lower()]


@tool
def find_by_msgid(
    msgid: Annotated[
        str,
        Field(description="Message-Id with or without angle brackets"),
    ],
    project: Project = None,
) -> dict:
    """Look up a patch or cover letter by Message-Id on one site.

    A single Message-Id appears once per project (e.g. netdevbpf and
    linux-rockchip), each with its own state. Use this to discover the
    projects and series ids before drilling in. For U-Boot pass 'ozlabs'.
    """
    msgid = msgid.strip().lstrip("<").rstrip(">")
    site, cli, name = target = _resolve(project)
    patches = cli.patches(msgid=msgid, project=name)
    covers = cli.covers(msgid=msgid, project=name)
    if not patches and not covers:
        _check_project(target)
    return {
        "patches": [_compact_patch(site, p) for p in patches],
        "covers": [_compact_cover(site, c) for c in covers],
    }


@tool
def get_series(series_id: int, project: IdProject = None) -> dict:
    """Get a series with every patch's state, delegate, and archived flag.

    ``check`` is 'pending' both for running CI and for lists that have no CI.
    """
    site, cli, _ = _resolve(project, for_id=True)
    s = cli.series(series_id)
    patches = [
        {
            "id": p["id"],
            "name": p["name"],
            "state": p["state"],
            "delegate": (p.get("delegate") or {}).get("username"),
            "archived": p.get("archived"),
            "msgid": p["msgid"],
            "check": p.get("check"),
        }
        for p in cli.collect("/patches/", 1000, series=series_id)
    ]
    cover = s.get("cover_letter") or {}
    return {
        "id": s["id"],
        "name": s["name"],
        "version": s.get("version"),
        "date": _utc(s.get("date")),
        "received": f"{s.get('received_total')}/{s.get('total')}",
        "project": _address(site, s),
        "submitter": _author(s),
        "web_url": s.get("web_url"),
        "mbox_url": s.get("mbox"),
        "cover_letter": (
            {"id": cover.get("id"), "msgid": cover.get("msgid"), "name": cover.get("name")}
            if cover
            else None
        ),
        "patches": sorted(patches, key=lambda p: _position(p["name"])),
    }


@tool
def get_patch(
    patch_id: int,
    project: IdProject = None,
    with_diff: Annotated[
        bool, Field(description="Include the commit message and the diff")
    ] = False,
) -> dict:
    """Get a single patch: submitter, delegate, state, tags, check summary, optional diff."""
    site, cli, _ = _resolve(project, for_id=True)
    p = cli.patch(patch_id)
    row = _full_patch(site, p)
    if with_diff:
        row |= {"content": p.get("content"), "diff": p.get("diff")}
    return row


@tool
def get_checks(
    patch_id: int,
    fail_only: Annotated[
        bool,
        Field(description="Return only checks in 'fail' or 'warning' state"),
    ] = False,
    project: IdProject = None,
) -> list[dict]:
    """Get CI check results for a patch (checkpatch, build_*, sashiko-*, contest, ...).

    Pair with get_patch's check_summary to triage failing series quickly.
    Few lists run CI: netdevbpf does, uboot does not.
    """
    items = _resolve(project, for_id=True).client.checks(patch_id)
    if fail_only:
        items = [c for c in items if c.get("state") in ("fail", "warning")]
    return [
        {
            "context": c.get("context"),
            "state": c.get("state"),
            "description": c.get("description"),
            "target_url": c.get("target_url") or None,
            "date": _utc(c.get("date")),
        }
        for c in items
    ]


@tool
def get_comments(
    kind: Annotated[
        Literal["cover", "patch", "series"],
        Field(description="Comments target; 'series' covers the cover letter and every patch"),
    ],
    id: Annotated[int, Field(description="Cover-letter, patch or series id")],
    preview_lines: Annotated[
        int,
        Field(description="Lines of body to include per comment (use 0 for no body)"),
    ] = 30,
    project: IdProject = None,
) -> list[dict]:
    """Get the replies to a cover letter, a patch or a whole series, time-ordered."""
    cli = _resolve(project, for_id=True).client
    targets = [(kind, id, None)]
    if kind == "series":
        s = cli.series(id)
        cover = s.get("cover_letter")
        targets = [("cover", cover["id"], cover.get("name"))] if cover else []
        targets += [("patch", p["id"], p.get("name")) for p in s.get("patches", [])]
    with ThreadPoolExecutor(4) as pool:
        threads = list(pool.map(lambda t: cli.comments(t[0], t[1]), targets))

    out = []
    for (_, _, target), items in zip(targets, threads, strict=True):
        for c in items:
            lines = (c.get("content") or "").splitlines()
            row = {
                "date": _utc(c.get("date")),
                "submitter": _author(c),
                "email": (c.get("submitter") or {}).get("email"),
                "msgid": c.get("msgid"),
                "preview": "\n".join(lines[: max(preview_lines, 0)]),
                "truncated": len(lines) > preview_lines,
            }
            out.append({"on": target, **row} if target else row)
    return sorted(out, key=lambda r: r["date"] or "")


@tool
def recent_series(
    project: Annotated[str, Project.__metadata__[0]],
    submitter: Submitter = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    collapse_revisions: Annotated[
        bool,
        Field(description="Keep only the highest version per series name"),
    ] = False,
) -> list[dict]:
    """List the newest cover letters on a project, optionally filtered by submitter.

    Patches sent without a cover letter are not listed; use search_patches or
    submissions for those. With collapse_revisions=True, older revisions of
    the same series name are dropped.
    """
    target = _resolve(project)
    items = [_compact_cover(target.site, c) for c in _query(target, "/covers/", limit, submitter)]
    if not collapse_revisions:
        return items
    seen: dict[str, dict] = {}
    for s in items:
        key = (s.get("series_name") or s["name"]).lower()
        prev = seen.get(key)
        if prev is None or (s.get("version") or 1) > (prev.get("version") or 1):
            seen[key] = s
    return sorted(seen.values(), key=lambda x: x.get("date") or "", reverse=True)


@tool
def search_patches(
    query: Annotated[
        str | None,
        Field(description="Substring of the patch name; on 'kernel' needs a project, not the site"),
    ] = None,
    project: Project = None,
    state: Annotated[
        str | list[str] | None,
        Field(description="State slug or slugs (e.g. 'new', 'changes-requested', 'accepted')"),
    ] = None,
    submitter: Submitter = None,
    archived: Annotated[bool | None, Field(description="Filter by archived flag")] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
    since: Since = None,
) -> list[dict]:
    """Search patches, newest first, by name, project, state, submitter and date."""
    target = _resolve(project)
    patches = _query(
        target,
        "/patches/",
        limit,
        submitter,
        q=query,
        state=state,
        archived=None if archived is None else str(archived).lower(),
        since=_query_time(since),
    )
    return [_compact_patch(target.site, p) for p in patches]


@tool
def submissions(
    submitter: Annotated[str | int, Submitter.__metadata__[0]],
    project: Project = None,
    since: Since = None,
    limit: Annotated[
        int, Field(ge=1, le=400, description="Patch records; each list's copy counts")
    ] = 100,
) -> list[dict]:
    """Show what one person sent to a site and its state in every project, by series.

    The best first call for "what happened to my patches"; make one call per
    site. ``states`` and ``series_ids`` are keyed by project. The oldest
    series may be cut by ``limit``.
    """
    target = _resolve(project)
    groups: dict[tuple, dict] = {}
    for p in _query(target, "/patches/", limit, submitter, since=_query_time(since)):
        series = (p.get("series") or [{}])[0]
        title = series.get("name") or re.sub(r"^\[[^\]]*\]\s*", "", p["name"])
        version = series.get("version") or 1
        date = _utc(p["date"]) or ""
        group = groups.setdefault(
            (title, version),
            {"series": title, "version": version, "date": date, "series_ids": {}, "patches": {}},
        )
        where = _address(target.site, p)
        group["date"] = min(group["date"], date)
        if series:
            group["series_ids"][where] = series["id"]
        patch = group["patches"].setdefault(
            p["msgid"], {"name": p["name"], "msgid": p["msgid"], "states": {}}
        )
        patch["states"][where] = p["state"]
    for g in groups.values():
        g["patches"] = sorted(g["patches"].values(), key=lambda p: _position(p["name"]))
    return sorted(groups.values(), key=lambda g: g["date"], reverse=True)


@tool
def get_events(
    project: Project = None,
    category: Annotated[
        EventCategory | None,
        Field(description="Comment events exist only on sites with API 1.3 ('kernel')"),
    ] = None,
    series_id: Annotated[int | None, Field(description="Only this series")] = None,
    patch_id: Annotated[int | None, Field(description="Only this patch")] = None,
    since: Since = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 30,
) -> list[dict]:
    """List what happened, newest first: state changes, delegation, CI results, comments.

    State changes carry previous_state and current_state. ozlabs keeps no
    events about comments; use get_comments there.
    """
    by_id = series_id is not None or patch_id is not None
    target = _resolve(project, for_id=by_id)
    if not by_id and not target.project:
        raise ValueError("pass a project ('site/project'), series_id or patch_id")
    version = target.client.api_version
    if category and "comment" in category and version < "1.3":
        raise ValueError(f"API {version} has no comment events, use get_comments")
    events = target.client.collect(
        "/events/",
        limit,
        project=target.project,
        category=category,
        series=series_id,
        patch=patch_id,
        since=_query_time(since),
    )
    if not events:
        _check_project(target)
    return [_compact_event(target.site, e) for e in events]


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
