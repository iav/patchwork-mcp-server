from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from patchwork_mcp_server.client import PatchworkClient, PatchworkError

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

mcp = MCPServer(
    "patchwork-mcp",
    instructions=(
        "Read-only access to Patchwork, the patch tracker of kernel-style mailing lists. "
        "By default two sites are queried: 'kernel' (patchwork.kernel.org: most Linux lists) "
        "and 'ozlabs' (patchwork.ozlabs.org: U-Boot as project 'uboot', linux-mtd, rtc-linux, "
        "buildroot, openwrt). One mail sent to several lists is a separate patch "
        "with its own id and state in every project; the maintainer's project has the state that "
        "matters. Numeric ids are valid only on the site they came from. All times are UTC. "
        "ozlabs can be slow: a call may take up to a minute."
    ),
)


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

Site = Annotated[
    str | None,
    Field(description="Site name, e.g. 'kernel' or 'ozlabs'. Omit to query every site."),
]
IdSite = Annotated[
    str | None,
    Field(description="Site the id belongs to, e.g. 'kernel' or 'ozlabs'. Ids differ by site."),
]
Submitter = Annotated[
    str | None,
    Field(
        description="Exact email, or numeric ids as 'kernel:123,ozlabs:456'. "
        "Names are not searchable without an account."
    ),
]
Since = Annotated[
    str | None,
    Field(description="Only items after this ISO-8601 time; UTC unless it has an offset"),
]


class UnknownProject(ValueError):
    pass


def _get_sites() -> dict[str, PatchworkClient]:
    global _client
    if _client is None:
        if url := os.environ.get("PATCHWORK_URL"):
            version = os.environ.get("PATCHWORK_API_VERSION", "1.2")
            _client = {"default": PatchworkClient(url, api_version=version)}
        elif sites := os.environ.get("PATCHWORK_SITES"):
            _client = {}
            for item in sites.split(","):
                name, _, spec = item.strip().partition("=")
                url, _, version = spec.partition("@")
                _client[name] = PatchworkClient(url, api_version=version or "1.2")
        else:
            _client = {name: PatchworkClient(**conf) for name, conf in DEFAULT_SITES.items()}
    return _client


def _pick(site: str | None) -> tuple[str, PatchworkClient]:
    sites = _get_sites()
    if site is None and len(sites) == 1:
        return next(iter(sites.items()))
    if site is None:
        raise ValueError(f"Ids differ between sites, pass site: one of {', '.join(sites)}")
    if site not in sites:
        raise ValueError(f"Unknown site {site!r}, configured: {', '.join(sites)}")
    return site, sites[site]


def _tag(site: str, row: dict) -> dict:
    return {"site": site, **row} if len(_get_sites()) > 1 else row


def _fan(site: str | None, fetch: Callable[[str, PatchworkClient], list[dict]]) -> list[dict]:
    """Run ``fetch`` on one or all sites; a failed site becomes an ``error`` row."""
    sites = _get_sites()
    if site is not None or len(sites) == 1:
        name, cli = _pick(site)
        return [_tag(name, row) for row in fetch(name, cli)]

    rows: list[dict] = []
    failures: list[tuple[str, Exception]] = []
    with ThreadPoolExecutor(len(sites)) as pool:
        futures = {name: pool.submit(fetch, name, cli) for name, cli in sites.items()}
    for name, future in futures.items():
        try:
            rows += [_tag(name, row) for row in future.result()]
        except (PatchworkError, ValueError) as e:
            failures.append((name, e))
    if len(failures) == len(sites):
        raise ValueError("; ".join(f"{name}: {e}" for name, e in failures))
    rows.sort(key=lambda r: r.get("date") or "", reverse=True)
    # A project that lives on another site is not a failure.
    errors = [(n, e) for n, e in failures if not isinstance(e, UnknownProject)]
    return rows + [{"site": name, "error": str(e)} for name, e in errors]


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


def _submitters(site: str, submitter: str | None) -> list[str | None]:
    """Values to query one by one: an unknown address empties a combined query."""
    if submitter is None:
        return [None]
    submitter = submitter.strip()
    if "@" in submitter:
        # b4's web endpoint sends as devnull+user.example.org@kernel.org.
        relay = f"devnull+{submitter.replace('@', '.')}@kernel.org"
        return [submitter] if submitter.startswith("devnull+") else [submitter, relay]
    ids = []
    for item in submitter.split(","):
        name, _, number = item.strip().rpartition(":")
        if not number.isdigit() or (not name and len(_get_sites()) > 1):
            raise ValueError("submitter must be an exact email or ids like 'kernel:123,ozlabs:456'")
        if name in ("", site):
            ids.append(number)
    return ids


def _query(
    site: str,
    cli: PatchworkClient,
    path: str,
    limit: int,
    submitter: str | None = None,
    **params: object,
) -> list[dict]:
    """Newest-first query that reports filters the server would silently ignore."""
    who = _submitters(site, submitter)
    rows: list[dict] = []
    for person in who:
        rows += cli.collect(path, limit, submitter=person, order="-id", **params)
    if not rows and who:
        project = params.get("project")
        if project and not cli.has_project(str(project)):
            raise UnknownProject(f"no project {project!r} on this site, see list_projects")
        states = params.get("state") or []
        unknown = set([states] if isinstance(states, str) else states) - STANDARD_STATES
        if unknown:
            raise ValueError(
                f"no matches; {sorted(unknown)} is not a standard state "
                f"({', '.join(sorted(STANDARD_STATES))}) and may not exist on this site"
            )
    rows.sort(key=lambda r: r["id"], reverse=True)
    return rows[:limit]


def _compact_patch(p: dict) -> dict:
    return {
        "id": p["id"],
        "name": p["name"],
        "state": p["state"],
        "project": p.get("project", {}).get("link_name"),
        "series_ids": [s["id"] for s in p.get("series") or []],
        "msgid": p["msgid"],
        "date": _utc(p["date"]),
        "submitter": p.get("submitter", {}).get("name"),
    }


def _compact_cover(c: dict) -> dict:
    series = (c.get("series") or [{}])[0]
    return {
        "cover_id": c["id"],
        "name": c["name"],
        "series_id": series.get("id"),
        "series_name": series.get("name"),
        "version": series.get("version", 1),
        "project": c.get("project", {}).get("link_name"),
        "msgid": c["msgid"],
        "date": _utc(c["date"]),
        "submitter": c.get("submitter", {}).get("name"),
    }


def _full_patch(p: dict) -> dict:
    return {
        "id": p["id"],
        "name": p["name"],
        "state": p["state"],
        "archived": p["archived"],
        "delegate": (p.get("delegate") or {}).get("username"),
        "submitter": p.get("submitter", {}).get("name"),
        "submitter_id": p.get("submitter", {}).get("id"),
        "submitter_email": p.get("submitter", {}).get("email"),
        "project": p.get("project", {}).get("link_name"),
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


def _compact_event(e: dict) -> dict:
    payload = e.get("payload") or {}
    row: dict = {
        "id": e["id"],
        "date": _utc(e["date"]),
        "category": e["category"],
        "project": (e.get("project") or {}).get("link_name"),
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


@tool
def list_projects(
    site: Site = None,
    query: Annotated[str | None, Field(description="Substring of the project or list name")] = None,
) -> list[dict]:
    """List Patchwork projects (one per mailing list).

    link_name is the value for every ``project`` argument.
    """

    def fetch(_: str, cli: PatchworkClient) -> list[dict]:
        rows = [
            {
                "id": p["id"],
                "link_name": p["link_name"],
                "name": p["name"],
                "list_id": p.get("list_id"),
            }
            for p in cli.projects()
        ]
        needle = (query or "").lower()
        return [r for r in rows if needle in f"{r['link_name']} {r['name']} {r['list_id']}".lower()]

    return _fan(site, fetch)


@tool
def find_by_msgid(
    msgid: Annotated[
        str,
        Field(description="Message-Id with or without angle brackets"),
    ],
    site: Site = None,
) -> dict:
    """Look up a patch or cover letter by Message-Id across all projects and sites.

    A single Message-Id appears once per project (e.g. netdevbpf and
    linux-rockchip), each with its own state. Use this to discover the
    projects and series ids before drilling in.
    """
    msgid = msgid.strip().lstrip("<").rstrip(">")
    patches = _fan(site, lambda _, cli: [_compact_patch(p) for p in cli.patches(msgid=msgid)])
    covers = _fan(site, lambda _, cli: [_compact_cover(c) for c in cli.covers(msgid=msgid)])
    return {"patches": patches, "covers": covers}


@tool
def get_series(series_id: int, site: IdSite = None) -> dict:
    """Get a series with every patch's state, delegate, and archived flag.

    ``check`` is 'pending' both for running CI and for lists that have no CI.
    """
    name, cli = _pick(site)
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
    return _tag(
        name,
        {
            "id": s["id"],
            "name": s["name"],
            "version": s.get("version"),
            "date": _utc(s.get("date")),
            "received": f"{s.get('received_total')}/{s.get('total')}",
            "project": (s.get("project") or {}).get("link_name"),
            "submitter": (s.get("submitter") or {}).get("name"),
            "web_url": s.get("web_url"),
            "mbox_url": s.get("mbox"),
            "cover_letter": (
                {"id": cover.get("id"), "msgid": cover.get("msgid"), "name": cover.get("name")}
                if cover
                else None
            ),
            "patches": sorted(patches, key=lambda p: _position(p["name"])),
        },
    )


def _position(name: str) -> int:
    match = re.match(r"\[[^\]]*?(\d+)/\d+[^\]]*\]", name)
    return int(match[1]) if match else 0


@tool
def get_patch(
    patch_id: int,
    site: IdSite = None,
    with_diff: Annotated[
        bool, Field(description="Include the commit message and the diff")
    ] = False,
) -> dict:
    """Get a single patch: submitter, delegate, state, tags, check summary, optional diff."""
    name, cli = _pick(site)
    p = cli.patch(patch_id)
    row = _full_patch(p)
    if with_diff:
        row |= {"content": p.get("content"), "diff": p.get("diff")}
    return _tag(name, row)


@tool
def get_checks(
    patch_id: int,
    fail_only: Annotated[
        bool,
        Field(description="Return only checks in 'fail' or 'warning' state"),
    ] = False,
    site: IdSite = None,
) -> list[dict]:
    """Get CI check results for a patch (checkpatch, build_*, sashiko-*, contest, ...).

    Pair with get_patch's check_summary to triage failing series quickly.
    Few lists run CI: netdevbpf does, uboot does not.
    """
    _, cli = _pick(site)
    items = cli.checks(patch_id)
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
    site: IdSite = None,
) -> list[dict]:
    """Get the replies to a cover letter, a patch or a whole series, time-ordered."""
    _, cli = _pick(site)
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
                "submitter": (c.get("submitter") or {}).get("name"),
                "email": (c.get("submitter") or {}).get("email"),
                "msgid": c.get("msgid"),
                "preview": "\n".join(lines[: max(preview_lines, 0)]),
                "truncated": len(lines) > preview_lines,
            }
            out.append({"on": target, **row} if target else row)
    return sorted(out, key=lambda r: r["date"] or "")


@tool
def recent_series(
    project: Annotated[
        str,
        Field(description="Project link_name (e.g. 'netdevbpf', 'linux-pci', 'uboot')"),
    ],
    submitter: Submitter = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    collapse_revisions: Annotated[
        bool,
        Field(description="Keep only the highest version per series name"),
    ] = False,
    site: Site = None,
) -> list[dict]:
    """List the newest cover letters on a project, optionally filtered by submitter.

    Patches sent without a cover letter are not listed; use search_patches or
    submissions for those. With collapse_revisions=True, older revisions of
    the same series name are dropped.
    """

    def fetch(name: str, cli: PatchworkClient) -> list[dict]:
        covers = _query(name, cli, "/covers/", limit, submitter, project=project)
        items = [_compact_cover(c) for c in covers]
        if not collapse_revisions:
            return items
        seen: dict[str, dict] = {}
        for s in items:
            key = (s.get("series_name") or s["name"]).lower()
            prev = seen.get(key)
            if prev is None or (s.get("version") or 1) > (prev.get("version") or 1):
                seen[key] = s
        return sorted(seen.values(), key=lambda x: x.get("date") or "", reverse=True)

    return _fan(site, fetch)


@tool
def search_patches(
    query: Annotated[
        str | None,
        Field(description="Substring of the patch name; patchwork.kernel.org needs project too"),
    ] = None,
    project: Annotated[
        str | None,
        Field(description="Project link_name to scope the search"),
    ] = None,
    state: Annotated[
        str | list[str] | None,
        Field(description="State slug or slugs (e.g. 'new', 'changes-requested', 'accepted')"),
    ] = None,
    submitter: Submitter = None,
    archived: Annotated[bool | None, Field(description="Filter by archived flag")] = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Maximum per site")] = 30,
    since: Since = None,
    site: Site = None,
) -> list[dict]:
    """Search patches, newest first, by name, project, state, submitter and date."""
    params = {
        "q": query,
        "project": project,
        "state": state,
        "archived": None if archived is None else str(archived).lower(),
        "since": _query_time(since),
    }
    return _fan(
        site,
        lambda name, cli: [
            _compact_patch(p) for p in _query(name, cli, "/patches/", limit, submitter, **params)
        ],
    )


@tool
def submissions(
    submitter: Annotated[str, Submitter.__metadata__[0]],
    since: Since = None,
    project: Annotated[str | None, Field(description="Project link_name")] = None,
    limit: Annotated[
        int,
        Field(ge=1, le=400, description="Patch records per site; each list's copy counts"),
    ] = 100,
    site: Site = None,
) -> dict:
    """Show what one person sent and its state in every project, grouped by series.

    ``states`` maps 'site/project' to the state there. The best first call for
    "what happened to my patches". The oldest series may be cut by ``limit``.
    """
    params = {"project": project, "since": _query_time(since)}
    rows = _fan(
        site,
        lambda name, cli: [
            {**p, "_site": name, "date": _utc(p["date"])}
            for p in _query(name, cli, "/patches/", limit, submitter, **params)
        ],
    )
    groups: dict[tuple, dict] = {}
    for p in rows:
        if "error" in p:
            continue
        series = (p.get("series") or [{}])[0]
        title = series.get("name") or re.sub(r"^\[[^\]]*\]\s*", "", p["name"])
        version = series.get("version") or 1
        group = groups.setdefault(
            (title, version),
            {"series": title, "version": version, "date": p["date"], "ids": {}, "patches": {}},
        )
        where = f"{p['_site']}/{p['project']['link_name']}"
        group["date"] = min(group["date"], p["date"])
        if series:
            group["ids"][where] = series["id"]
        patch = group["patches"].setdefault(
            p["msgid"], {"name": p["name"], "msgid": p["msgid"], "states": {}}
        )
        patch["states"][where] = p["state"]
    out = sorted(groups.values(), key=lambda g: g["date"], reverse=True)
    for g in out:
        g["series_ids"] = g.pop("ids")
        g["patches"] = sorted(g["patches"].values(), key=lambda p: _position(p["name"]))
    return {"series": out, "errors": [r for r in rows if "error" in r]}


@tool
def get_events(
    project: Annotated[str | None, Field(description="Project link_name")] = None,
    category: Annotated[
        EventCategory | None,
        Field(description="Comment events exist only on sites with API 1.3 ('kernel')"),
    ] = None,
    series_id: Annotated[int | None, Field(description="Only this series; needs site")] = None,
    patch_id: Annotated[int | None, Field(description="Only this patch; needs site")] = None,
    since: Since = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum per site")] = 30,
    site: Site = None,
) -> list[dict]:
    """List what happened, newest first: state changes, delegation, CI results, comments.

    State changes carry previous_state and current_state. ozlabs keeps no
    events about comments; use get_comments there.
    """
    if project is None and series_id is None and patch_id is None:
        raise ValueError("pass project, series_id or patch_id")
    if series_id is not None or patch_id is not None:
        site, _ = _pick(site)
    params = {
        "project": project,
        "category": category,
        "series": series_id,
        "patch": patch_id,
        "since": _query_time(since),
    }

    def fetch(_: str, cli: PatchworkClient) -> list[dict]:
        if category and "comment" in category and cli.api_version < "1.3":
            raise ValueError(f"API {cli.api_version} has no comment events, use get_comments")
        events = cli.collect("/events/", limit, **params)
        if not events and project and not cli.has_project(project):
            raise UnknownProject(f"no project {project!r} on this site, see list_projects")
        return [_compact_event(e) for e in events]

    return _fan(site, fetch)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
