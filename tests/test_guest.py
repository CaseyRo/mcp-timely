"""The guest key: another organisation, limited to one Timely project (auth.py).

Runs the real HTTP app in-process with both keys, and a fake Timely behind the real
session, so the auth check, the filters and the error texts are all the shipped ones.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastmcp.exceptions import ToolError
from fastmcp.utilities.tests import asgi_server
from pydantic import ValidationError

import mcp_timely.server as srv
from mcp_timely.auth import BearerTokenVerifier, settings
from mcp_timely.config import Settings
from mcp_timely.session import TimelySession

ME = 42
OWN = {"id": 1, "name": "Garden", "client": {"id": 11, "name": "Greenhouse"}}
OTHER = {"id": 2, "name": "Lighthouse", "client": {"id": 22, "name": "Harbour"}}
# Nothing of the other project, and no money, may reach a guest in any answer.
SECRETS = ["Lighthouse", "Harbour", "secret note", "987", "budget", "rate", "cost"]


def _entry(id, project, hours, **extra):
    return {
        "id": id,
        "user": {"id": ME},
        "project": {**project, "hour_rate": 987, "budget": 987},
        "day": "2026-01-05",
        "duration": {"total_hours": hours, "formatted": f"{int(hours):02d}:00"},
        "cost": {"amount": 987.0, "formatted": "€987,00"},
        "note": "weeding" if project is OWN else "secret note",
        "label_ids": [],
        "billable": True,
        "billed": False,
        **extra,
    }


ENTRIES = {
    e["id"]: e
    for e in [
        _entry(100, OWN, 2.0, label_ids=[7, 8], external_id="mine"),
        _entry(101, OWN, 1.0, day="2026-01-06", billable=False),
        _entry(102, OWN, 5.0, user={"id": 99}),
        _entry(103, OWN, 0.0, billed=True),
        _entry(104, OWN, 0.0, locked=True, locked_reason="Lighthouse budget"),
        _entry(200, OTHER, 4.0, label_ids=[7], external_id="theirs"),
        _entry(201, OTHER, 4.0, billed=True),
    ]
}


class FakeTimely:
    """Ignores project_id on purpose: the server must filter by itself."""

    def __init__(self):
        self.writes: list[tuple[str, str, dict]] = []
        self.write_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/1.1")
        if request.method in ("PUT", "DELETE") or (request.method, path) == (
            "POST",
            "/5/hours",
        ):
            event = json.loads(request.content or b"{}").get("event", {})
            self.writes.append((request.method, path, event))
            if self.write_status != 200:
                text = {"errors": "Lighthouse is over budget"}
                return httpx.Response(self.write_status, json=text)
            old = (
                ENTRIES.get(int(path.split("/")[-1])) if "PUT" == request.method else {}
            )
            return httpx.Response(200, json={"id": 300, "project": OWN, **old, **event})
        if path == "/accounts":
            return httpx.Response(200, json=[{"id": 5}])
        if path == "/5/users/current":
            return httpx.Response(200, json={"id": ME})
        if path == "/5/projects":
            return httpx.Response(200, json=[OWN, OTHER])
        if path == "/5/labels":
            labels = [{"id": 7, "name": "Tools"}, {"id": 8, "name": "Soil"}]
            return httpx.Response(200, json=labels)
        if path == "/5/hours":
            return httpx.Response(200, json=list(ENTRIES.values()))
        if path == "/5/reports":
            report = [{"name": "Harbour", "projects": [{**OTHER, "duration": 4}]}]
            return httpx.Response(200, json=report)
        entry = ENTRIES.get(int(path.split("/")[-1]))
        return httpx.Response(200 if entry else 404, json=entry or {"error": "gone"})


@pytest.fixture
def timely(monkeypatch, tmp_path):
    fake = FakeTimely()
    tokens = tmp_path / "tokens.json"
    tokens.write_text('{"access_token": "a", "refresh_token": "r"}')
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake), base_url="https://api.test"
    )
    session = TimelySession(Settings(timely_token_file=tokens), client=client)
    monkeypatch.setattr(srv, "session", session)
    monkeypatch.setattr(settings, "guest_project_id", OWN["id"])
    verifier = BearerTokenVerifier("owner-key", guest_key="guest-key", guest_org="acme")
    monkeypatch.setattr(srv.mcp, "auth", verifier)
    return fake


@pytest.fixture
async def server(timely):
    async with asgi_server(srv.mcp, stateless_http=True) as running:
        yield running


@pytest.fixture
async def guest(server):
    async with server.client(auth="guest-key") as client:
        yield client


@pytest.fixture
async def owner(server):
    async with server.client(auth="owner-key") as client:
        yield client


async def _call(client, tool, **args) -> dict:
    data = (await client.call_tool(tool, args)).structured_content
    assert not [s for s in SECRETS if s in json.dumps(data, ensure_ascii=False)]
    return data


async def _refusal(client, tool, **args) -> str:
    with pytest.raises(ToolError) as exc:
        await client.call_tool(tool, args)
    assert not [s for s in SECRETS if s in str(exc.value) and s not in str(args)]
    return str(exc.value)


# -- the key itself -----------------------------------------------------------


async def test_each_key_gets_its_own_scope():
    verifier = BearerTokenVerifier("owner-key", guest_key="guest-key", guest_org="acme")
    assert (await verifier.verify_token("owner-key")).scopes == []
    assert (await verifier.verify_token("guest-key")).scopes == ["acme"]
    assert await verifier.verify_token("wrong") is None
    # No guest configured: an empty token must not match the empty guest key.
    assert await BearerTokenVerifier("owner-key").verify_token("") is None


@pytest.mark.parametrize(
    "bad,match",
    [
        ({"mcp_guest_api_key": "owner-key"}, "must differ"),
        ({"mcp_guest_api_key": "owner-key "}, "must differ"),  # HTTP drops the space
        ({"guest_org": " "}, "GUEST_ORG"),
        ({"guest_project_id": 0}, "GUEST_PROJECT_ID"),
    ],
)
def test_half_configured_guest_refuses_to_start(bad, match):
    good = {
        "mcp_api_key": "owner-key",
        "mcp_guest_api_key": "guest-key",
        "guest_org": "acme",
        "guest_project_id": 1,
    }
    Settings(**good)
    with pytest.raises(ValidationError, match=match) as exc:
        Settings(**{**good, **bad})
    assert "input_value" not in str(exc.value)  # the start-up error lands in the logs


def test_empty_guest_variables_mean_no_guest(monkeypatch):
    """compose.yaml passes unset variables as empty strings."""
    for name in ("MCP_GUEST_API_KEY", "GUEST_ORG", "GUEST_PROJECT_ID"):
        monkeypatch.setenv(name, "")
    assert Settings().guest_project_id == 0


# -- what is open -------------------------------------------------------------


async def test_guest_sees_only_tagged_components(guest, owner):
    # Added after the fact and untagged, as a future change would.
    srv.mcp.tool(lambda: "x", name="later_tool")
    srv.mcp.resource("later://one", name="later_resource")(lambda: "x")
    srv.mcp.resource("later://{id}/x", name="later_template")(lambda id: "x")
    srv.mcp.prompt(lambda: "x", name="later_prompt")
    try:
        assert {t.name for t in await guest.list_tools()} == {
            "time_spent",
            "work_log",
            "create_entry",
            "update_entry",
        }
        assert await guest.list_resources() == []
        assert await guest.list_resource_templates() == []
        assert await guest.list_prompts() == []
        for use in (
            lambda c: c.call_tool("later_tool", {}),
            lambda c: c.read_resource("later://one"),
            lambda c: c.read_resource("later://1/x"),
            lambda c: c.get_prompt("later_prompt"),
        ):
            await use(owner)
            with pytest.raises(Exception, match="(?i)authoriz|permission|not found"):
                await use(guest)
        assert len(await owner.list_tools()) == 9
    finally:
        srv.mcp.local_provider.remove_tool("later_tool")
        srv.mcp.local_provider.remove_resource("later://one")
        srv.mcp.local_provider.remove_template("later://{id}/x")
        srv.mcp.local_provider.remove_prompt("later_prompt")


@pytest.mark.parametrize(
    "tool,args",
    [
        ("projects_overview", {}),
        ("delete_entry", {"id": 100, "confirm": True}),
        ("update_entries", {"ids": [100], "note": "x"}),
        ("mark_billed", {"project": 1, "since": "2026-01-01", "upto": "2026-01-31"}),
    ],
)
async def test_closed_tools_refuse_a_direct_call(guest, timely, tool, args):
    await _refusal(guest, tool, **args)
    assert timely.writes == []


# -- reads --------------------------------------------------------------------

JANUARY = {"since": "2026-01-01", "until": "2026-01-31"}


@pytest.mark.parametrize(
    "group_by,groups",
    [
        ("project", {"Garden": 3.0}),
        ("client", {"Greenhouse": 3.0}),
        ("day", {"2026-01-05": 2.0, "2026-01-06": 1.0}),
        ("label", {"Tools": 2.0, "Soil": 2.0, "No label": 1.0}),
    ],
)
async def test_time_spent_counts_only_the_own_project(guest, group_by, groups):
    data = await _call(guest, "time_spent", **JANUARY, group_by=group_by)
    assert {g["name"]: g["hours"] for g in data["groups"]} == groups
    assert (data["total_hours"], data["total_formatted"]) == (3.0, "03:00")
    assert (data["billable_hours"], data["non_billable_hours"]) == (2.0, 1.0)
    assert data["summary"].startswith("3.0h between")


async def test_work_log_counts_only_the_own_project(guest):
    data = await _call(guest, "work_log", since="2026-01-01", upto="2026-01-31")
    assert [e["id"] for e in data["entries"]] == [100, 103, 104, 101]
    assert data["total_hours"] == 3.0
    assert data["summary"].startswith("4 entries, 3.0h")


async def test_owner_still_sees_everything(owner):
    log = await owner.call_tool(
        "work_log", {"since": "2026-01-01", "upto": "2026-01-31"}
    )
    mine = {i for i, e in ENTRIES.items() if e["user"]["id"] == ME}
    assert {e["id"] for e in log.structured_content["entries"]} == mine
    assert len(mine) < len(ENTRIES)  # someone else's entry is not my work
    spent = await owner.call_tool("time_spent", JANUARY)
    assert [g["name"] for g in spent.structured_content["groups"]] == ["Lighthouse"]


def test_formatted_hours_never_show_sixty_minutes():
    assert srv._fmt_hours(0.333333 * 6) == "02:00"


# -- writes -------------------------------------------------------------------

NEW = {"day": "2026-01-07", "minutes": 60, "note": "pruning"}


@pytest.mark.parametrize("project", [None, 1, "1", "garden"])
async def test_create_goes_to_the_own_project(guest, timely, project):
    args = {} if project is None else {"project": project}
    data = await _call(guest, "create_entry", **NEW, **args)
    assert data["project_id"] == 1
    [(method, path, event)] = timely.writes
    assert (method, path, event["project_id"]) == ("POST", "/5/hours", 1)


async def test_other_projects_answer_like_missing_ones(guest, timely):
    for tool, args in (("create_entry", NEW), ("update_entry", {"id": 100})):
        answers = {
            (await _refusal(guest, tool, **args, project=p)).replace(repr(p), "_")
            for p in ("Lighthouse", "Nowhere", 2, 999)
        }
        assert len(answers) == 1, answers
    assert timely.writes == []


async def test_other_entries_answer_like_missing_ones(guest, timely):
    answers = {
        (await _refusal(guest, "update_entry", id=i, note="x")).replace(str(i), "_")
        for i in (200, 201, 999)  # elsewhere, elsewhere and billed, nowhere
    }
    assert len(answers) == 1, answers
    assert timely.writes == []


async def test_update_own_entry(guest, timely):
    data = await _call(guest, "update_entry", id=100, note="mulching")
    assert data["after"]["note"] == "mulching"
    assert timely.writes == [("PUT", "/5/hours/100", {"note": "mulching"})]


async def test_own_entries_that_are_closed_stay_closed(guest, timely):
    for id, why in ((102, "another user"), (103, "is billed"), (104, "is locked;")):
        assert why in await _refusal(guest, "update_entry", id=id, note="x")
    assert timely.writes == []


async def test_billing_flag_is_closed(guest, timely):
    assert "billable" in await _refusal(guest, "update_entry", id=100, billable=False)
    assert "billable" in await _refusal(guest, "create_entry", **NEW, billable=False)
    assert timely.writes == []


async def test_external_id_only_matches_the_own_project(guest, timely):
    mine = await _call(guest, "create_entry", **NEW, external_id="mine")
    assert (mine["created"], mine["entry_id"], timely.writes) == (False, 100, [])
    theirs = await _call(guest, "create_entry", **NEW, external_id="theirs")
    assert (theirs["created"], theirs["entry_id"]) == (True, 300)


async def test_timelys_own_error_text_stays_with_the_owner(guest, owner, timely):
    timely.write_status = 422
    assert "HTTP 422" in await _refusal(guest, "create_entry", **NEW)
    with pytest.raises(ToolError, match="Lighthouse is over budget"):
        await owner.call_tool("create_entry", {**NEW, "project": 1})


async def test_owner_must_name_a_project(owner, timely):
    with pytest.raises(ToolError, match="project is required"):
        await owner.call_tool("create_entry", NEW)
    assert timely.writes == []
