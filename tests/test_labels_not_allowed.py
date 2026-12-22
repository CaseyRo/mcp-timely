"""Projects that do not allow labels (COS-642).

The real session talks to a fake Timely that answers like the live one: a write
that leaves labels on such an entry is a 422 and saves nothing.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastmcp.client.client import Client
from fastmcp.exceptions import ToolError

import mcp_timely.server as srv
from mcp_timely.config import Settings
from mcp_timely.session import TimelySession

NO_LABELS, LABELS_OK = 1, 2
REFUSAL = {"label_ids": ["are not allowed"], "tags": ["are not allowed"]}


@pytest.fixture
def entry():
    return {
        "id": 700,
        "user": {"id": 42},
        "project_id": LABELS_OK,
        "day": "2026-12-17",
        "label_ids": [9],
    }


@pytest.fixture
def writes(tmp_path, monkeypatch, entry):
    """Event bodies sent to the fake Timely, in order."""
    sent: list[dict] = []

    def timely(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/accounts"):
                return httpx.Response(200, json=[{"id": 5}])
            if path.endswith("/users/current"):
                return httpx.Response(200, json={"id": 42})
            if path.endswith("/labels"):
                return httpx.Response(200, json=[{"id": 9, "name": "Claude"}])
            return httpx.Response(200, json=entry)
        event = json.loads(request.content)["event"]
        sent.append(event)
        saved = {**(entry if request.method == "PUT" else {"id": 701}), **event}
        if saved["project_id"] == NO_LABELS and saved.get("label_ids"):
            return httpx.Response(422, json=REFUSAL)
        return httpx.Response(200, json=saved)

    settings = Settings(timely_token_file=tmp_path / "tokens.json")
    settings.timely_token_file.write_text('{"access_token": "a"}')
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(timely), base_url="https://api.test"
    )
    monkeypatch.setattr(srv, "session", TimelySession(settings, client=client))
    return sent


async def _call(tool: str, **args) -> dict:
    async with Client(srv.mcp) as client:
        return (await client.call_tool(tool, args)).structured_content


async def _create(project: int) -> dict:
    return await _call(
        "create_entry",
        project=project,
        day="2026-12-17",
        minutes=30,
        note="x",
        label="claude",
    )


async def test_create_leaves_the_label_out(writes):
    data = await _create(NO_LABELS)
    assert [e.get("label_ids") for e in writes] == [[9], None]
    assert data["created"] is True
    assert data["label"] is None
    assert "without label Claude" in data["summary"]


async def test_create_keeps_an_allowed_label(writes):
    data = await _create(LABELS_OK)
    assert len(writes) == 1
    assert data["label"] == "Claude"


async def test_move_clears_the_labels_the_entry_already_has(writes):
    data = await _call("update_entry", id=700, project=NO_LABELS)
    assert writes == [
        {"project_id": NO_LABELS},
        {"project_id": NO_LABELS, "label_ids": []},
    ]
    assert data["before"]["labels"] == ["Claude"]
    assert data["after"]["labels"] == []
    assert "Labels removed" in data["summary"]


async def test_labels_only_change_still_fails(writes, entry):
    entry.update(project_id=NO_LABELS, label_ids=[])
    with pytest.raises(ToolError, match="are not allowed"):
        await _call("update_entry", id=700, labels=["claude"])
    assert len(writes) == 1
