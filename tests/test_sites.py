from __future__ import annotations

import asyncio

import pytest
import respx
from httpx import ConnectTimeout, Response
from mcp.server.mcpserver.exceptions import ToolError

import patchwork_mcp_server.server as server
from patchwork_mcp_server.client import PatchworkClient, PatchworkError

A = "https://a.example/api/1.3"
B = "https://b.example/api/1.2"


def patch(id: int, project: str, **extra) -> dict:
    return {
        "id": id,
        "name": f"[1/2] patch {id}",
        "state": "new",
        "project": {"link_name": project},
        "submitter": {"name": "Alice"},
        "msgid": f"<{id}@x>",
        "date": "2026-12-11T02:14:19",
        "series": [{"id": 70, "name": "demo", "version": 1}],
        **extra,
    }


@pytest.fixture(autouse=True)
def two_sites(monkeypatch):
    monkeypatch.delenv("PATCHWORK_URL")
    monkeypatch.setenv("PATCHWORK_SITES", "a=https://a.example@1.3, b=https://b.example")
    monkeypatch.setattr("patchwork_mcp_server.client.time.sleep", lambda _: None)


def test_error_text_reaches_the_model():
    with pytest.raises(ToolError, match="pass site"):
        asyncio.run(server.mcp.call_tool("get_patch", {"patch_id": 1}))


def test_default_sites_are_kernel_and_ozlabs(monkeypatch):
    monkeypatch.delenv("PATCHWORK_SITES")
    sites = server._get_sites()
    assert sites["kernel"].api_root == "https://patchwork.kernel.org/api/1.3"
    assert sites["ozlabs"].api_root == "https://patchwork.ozlabs.org/api/1.2"


@respx.mock
def test_search_merges_sites_newest_first():
    a = respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[patch(1, "linux-pci")]))
    respx.get(f"{B}/patches/").mock(
        return_value=Response(
            200, json=[patch(2, "linux-pci", date="2026-12-12T00:00:00.123+11:00")]
        )
    )
    out = server.search_patches(project="linux-pci")
    assert [(r["site"], r["id"]) for r in out] == [("b", 2), ("a", 1)]
    assert out[0]["date"] == "2026-12-12T00:00:00Z"
    assert a.calls.last.request.url.params["order"] == "-id"


@respx.mock
def test_project_of_one_site_is_not_an_error_on_the_other():
    respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[]))
    respx.get(f"{A}/projects/uboot/").mock(return_value=Response(404, json={}))
    respx.get(f"{B}/patches/").mock(return_value=Response(200, json=[patch(2, "uboot")]))
    out = server.search_patches(project="uboot")
    assert [r["site"] for r in out] == ["b"]


@respx.mock
def test_unknown_project_everywhere_raises():
    for root in (A, B):
        respx.get(f"{root}/patches/").mock(return_value=Response(200, json=[]))
        respx.get(f"{root}/projects/typo/").mock(return_value=Response(404, json={}))
    with pytest.raises(ValueError, match="no project 'typo'"):
        server.search_patches(project="typo")


@respx.mock
def test_misspelled_state_raises_instead_of_returning_nothing():
    respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[]))
    respx.get(f"{A}/projects/linux-pci/").mock(return_value=Response(200, json={"id": 1}))
    with pytest.raises(ValueError, match="acepted"):
        server.search_patches(project="linux-pci", state="acepted", site="a")


@respx.mock
def test_failed_site_is_reported_next_to_results():
    respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[patch(1, "linux-pci")]))
    respx.get(f"{B}/patches/").mock(return_value=Response(502, text="Proxy Error"))
    out = server.search_patches(project="linux-pci")
    assert out[0]["id"] == 1
    assert out[1]["site"] == "b"
    assert "502" in out[1]["error"]


def test_id_tools_require_site():
    with pytest.raises(ValueError, match="pass site"):
        server.get_patch(1)
    with pytest.raises(ValueError, match="Unknown site"):
        server.get_patch(1, site="nope")


@respx.mock
def test_get_series_reads_all_states_in_one_request():
    respx.get(f"{A}/series/70/").mock(
        return_value=Response(200, json={"id": 70, "name": "demo", "received_total": 2, "total": 2})
    )
    states = respx.get(f"{A}/patches/", params={"series": "70"}).mock(
        return_value=Response(
            200,
            json=[
                patch(12, "p", name="[v2,2/2] b", state="accepted"),
                patch(11, "p", name="[v2,1/2] a"),
            ],
        )
    )
    s = server.get_series(70, site="a")
    assert [(p["id"], p["state"]) for p in s["patches"]] == [(11, "new"), (12, "accepted")]
    assert states.call_count == 1


@respx.mock
def test_email_is_also_searched_as_b4_relay_address():
    route = respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[]))
    server.search_patches(submitter="alice@x.org", site="a")
    asked = [c.request.url.params["submitter"] for c in route.calls]
    assert asked == ["alice@x.org", "devnull+alice.x.org@kernel.org"]


@respx.mock
def test_numeric_submitter_ids_go_to_their_own_site():
    a = respx.get(f"{A}/patches/").mock(return_value=Response(200, json=[]))
    b = respx.get(f"{B}/patches/").mock(return_value=Response(200, json=[]))
    server.search_patches(submitter="a:11,b:22")
    assert a.calls.last.request.url.params["submitter"] == "11"
    assert b.calls.last.request.url.params["submitter"] == "22"


@pytest.mark.parametrize("who", ["Alice", "11", "a:Alice"])
def test_unsearchable_submitter_raises(who):
    with pytest.raises(ValueError, match="exact email"):
        server.search_patches(submitter=who)


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2026-12-20", "2026-12-20T00:00:00"),
        ("2026-12-20T10:00:00Z", "2026-12-20T10:00:00"),
        ("2026-12-20T10:00:00+02:00", "2026-12-20T08:00:00"),
    ],
)
def test_since_is_sent_as_utc_without_offset(given, sent):
    assert server._query_time(given) == sent


@respx.mock
def test_submissions_collects_states_of_all_copies():
    respx.get(f"{A}/patches/").mock(
        return_value=Response(
            200,
            json=[
                patch(1, "linux-pci", msgid="<m@x>", state="accepted"),
                patch(2, "linux-pm", msgid="<m@x>"),
            ],
        )
    )
    respx.get(f"{B}/patches/").mock(
        return_value=Response(200, json=[patch(9, "linux-pci", msgid="<m@x>")])
    )
    out = server.submissions("a:1,b:2")
    assert out["errors"] == []
    assert len(out["series"]) == 1
    assert out["series"][0]["patches"][0]["states"] == {
        "a/linux-pci": "accepted",
        "a/linux-pm": "new",
        "b/linux-pci": "new",
    }


@respx.mock
def test_series_comments_cover_every_mail_of_the_series():
    respx.get(f"{A}/series/70/").mock(
        return_value=Response(
            200,
            json={
                "id": 70,
                "cover_letter": {"id": 5, "name": "[0/1] demo"},
                "patches": [{"id": 6, "name": "[1/1] a"}],
            },
        )
    )

    def reply(date: str) -> Response:
        return Response(200, json=[{"date": date, "content": "ok", "submitter": {"name": "Bob"}}])

    root = "https://a.example/api"
    respx.get(f"{root}/covers/5/comments/").mock(return_value=reply("2026-12-02T00:00:00"))
    respx.get(f"{root}/patches/6/comments/").mock(return_value=reply("2026-12-01T00:00:00"))
    out = server.get_comments("series", 70, site="a")
    assert [c["on"] for c in out] == ["[1/1] a", "[0/1] demo"]


@respx.mock
def test_events_keep_both_states():
    respx.get(f"{B}/events/").mock(
        return_value=Response(
            200,
            json=[
                {
                    "id": 1,
                    "date": "2026-12-23T19:59:10.967546+11:00",
                    "category": "patch-state-changed",
                    "project": {"link_name": "uboot"},
                    "actor": None,
                    "payload": {
                        "patch": {"id": 7, "name": "p"},
                        "previous_state": "new",
                        "current_state": "accepted",
                    },
                }
            ],
        )
    )
    (event,) = server.get_events(project="uboot", site="b")
    assert (event["previous_state"], event["current_state"]) == ("new", "accepted")
    assert event["date"] == "2026-12-23T19:59:10Z"


def test_comment_events_are_refused_where_the_api_lacks_them():
    with pytest.raises(ValueError, match="no comment events"):
        server.get_events(project="uboot", category="patch-comment-created", site="b")


@respx.mock
def test_collect_halves_the_page_without_losing_items():
    items = [{"id": i} for i in range(50)]

    def serve(request):
        size, page = (int(request.url.params[k]) for k in ("per_page", "page"))
        # The second page of 20 is too slow for the proxy.
        if size == 20 and page == 2:
            return Response(502, text="Proxy Error")
        return Response(200, json=items[size * (page - 1) : size * page])

    respx.get(f"{B}/patches/").mock(side_effect=serve)
    with PatchworkClient("https://b.example") as cli:
        assert cli.collect("/patches/", 45) == items[:45]


@respx.mock
def test_collect_stops_at_the_page_after_the_last():
    full = [{"id": i} for i in range(20)]
    respx.get(f"{B}/patches/").mock(
        side_effect=[Response(200, json=full), Response(404, json={"detail": "Invalid page."})]
    )
    with PatchworkClient("https://b.example") as cli:
        assert len(cli.collect("/patches/", 100)) == 20


@respx.mock
def test_gateway_errors_and_timeouts_are_retried():
    respx.get(f"{B}/patches/1/").mock(
        side_effect=[Response(502), ConnectTimeout("slow"), Response(200, json={"id": 1})]
    )
    with PatchworkClient("https://b.example") as cli:
        assert cli.patch(1) == {"id": 1}


@respx.mock
def test_server_error_500_is_not_retried():
    route = respx.get(f"{B}/patches/1/").mock(return_value=Response(500))
    with PatchworkClient("https://b.example") as cli, pytest.raises(PatchworkError):
        cli.patch(1)
    assert route.call_count == 1


@respx.mock
def test_patch_comments_use_the_patches_endpoint():
    route = respx.get("https://b.example/api/patches/7/comments/").mock(
        return_value=Response(200, json=[])
    )
    with PatchworkClient("https://b.example") as cli:
        cli.comments("patch", 7)
    assert route.called
