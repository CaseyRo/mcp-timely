"""update_entries: one correction on many entries, each with update_entry's guards.

The real session talks to a fake Timely, so the calls counted are the calls made.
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

ME = 42
NO_LABELS = 3
PROJECTS = [{"id": 1, "name": "Garden"}, {"id": 2, "name": "Lighthouse"}]


def _entry(id: int, **patch) -> dict:
    return {
        "id": id,
        "user": {"id": ME},
        "project_id": 1,
        "day": "2026-01-05",
        "duration": {"total_hours": 1.0, "formatted": "01:00"},
        "label_ids": [9],
        **patch,
    }


class FakeTimely:
    def __init__(self, entries: list[dict], refuse_after: int | None = None):
        self.entries = {e["id"]: e for e in entries}
        self.refuse_after = refuse_after  # calls to /hours before every one is a 429
        self.calls: list[tuple[str, int]] = []
        self.writes: dict[int, dict] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for end, body in (
            ("/accounts", [{"id": 5}]),
            ("/users/current", {"id": ME}),
            ("/projects", PROJECTS),
            ("/labels", [{"id": 9, "name": "Tools"}]),
        ):
            if path.endswith(end):
                return httpx.Response(200, json=body)
        id = int(path.rsplit("/", 1)[1])
        if self.refuse_after is not None and len(self.calls) >= self.refuse_after:
            self.calls.append((request.method, id))
            return httpx.Response(429, headers={"retry-after": "60"})
        self.calls.append((request.method, id))
        if id not in self.entries:
            return httpx.Response(404, json={"message": "Not found"})
        if self.entries[id].get("hangs"):
            raise httpx.ReadTimeout("slow")
        if request.method == "GET":
            return httpx.Response(200, json=self.entries[id])
        event = json.loads(request.content)["event"]
        saved = {**self.entries[id], **event}
        if saved["project_id"] == NO_LABELS and saved["label_ids"]:
            return httpx.Response(422, json={"label_ids": ["are not allowed"]})
        self.entries[id], self.writes[id] = saved, event
        return httpx.Response(200, json=saved)


@pytest.fixture
def timely(tmp_path, monkeypatch):
    def start(*entries: dict, **kwargs) -> FakeTimely:
        fake = FakeTimely(list(entries), **kwargs)
        settings = Settings(timely_token_file=tmp_path / "tokens.json")
        settings.timely_token_file.write_text('{"access_token": "a"}')
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(fake), base_url="https://api.test"
        )
        monkeypatch.setattr(srv, "session", TimelySession(settings, client=client))
        return fake

    return start


async def _update(**args) -> dict:
    async with Client(srv.mcp) as client:
        return (await client.call_tool("update_entries", args)).structured_content


async def test_moves_every_entry_with_one_project_lookup(timely):
    fake = timely(*(_entry(i) for i in range(100, 150)))
    data = await _update(ids=[*range(100, 150)], project="lighthouse")
    assert fake.writes == {i: {"project_id": 2} for i in range(100, 150)}
    assert [c["before"]["id"] for c in data["changed"]] == [*range(100, 150)]
    first = data["changed"][0]
    assert (first["before"]["project_id"], first["after"]["project_id"]) == (1, 2)
    assert first["before"]["labels"] == ["Tools"]
    assert data["refused"] == []
    assert data["summary"] == "Updated 50 of 50 entries (project_id)."


async def test_every_guard_of_update_entry_holds_and_the_rest_still_changes(timely):
    fake = timely(
        _entry(1),
        _entry(2, billed=True),
        _entry(3, invoice_id=7),
        _entry(4, locked=True, locked_reason="period closed"),
        _entry(5, user={"id": 99}),
        _entry(6, timer_state="start"),
        _entry(7, hangs=True),
        _entry(9),
    )
    data = await _update(ids=[1, 2, 3, 4, 5, 6, 7, 8, 9, 1], note="fixed")
    assert fake.writes == {1: {"note": "fixed"}, 9: {"note": "fixed"}}
    assert [c["before"]["id"] for c in data["changed"]] == [1, 9]
    why = {r["id"]: r["why"] for r in data["refused"]}
    for id, text in {
        2: "is billed",
        3: "is billed",
        4: "is locked (period closed)",
        5: "another user",
        6: "running timer",
        7: "check this entry in work_log",
        8: "HTTP 404",
    }.items():
        assert text in why.pop(id)
    assert why == {}
    assert data["summary"].startswith("Updated 2 of 9 entries (note). 7 not changed")


async def test_a_rate_limit_stops_the_rest(timely):
    fake = timely(*(_entry(i) for i in range(50)), refuse_after=20)
    data = await _update(ids=[*range(50)], note="fixed")
    # The entries under way may still ask once; nothing new starts after a 429.
    assert len(fake.calls) <= 20 + srv._BATCH_PARALLEL
    assert {c["after"]["id"] for c in data["changed"]} == set(fake.writes)
    assert len(data["changed"]) + len(data["refused"]) == 50
    assert data["refused"][-1]["why"].startswith("Not tried. Timely rate limit hit")
    assert "Stopped early: Timely rate limit hit" in data["summary"]


async def test_out_of_time_still_answers(timely, monkeypatch):
    fake = timely(_entry(1))
    monkeypatch.setattr(srv, "_BATCH_SECONDS", -1)
    data = await _update(ids=[1], note="fixed")
    assert (data["changed"], fake.calls) == ([], [])
    assert data["refused"] == [
        {"id": 1, "why": "Not tried. Out of time for one call."},
    ]


async def test_labels_go_only_where_the_project_forbids_them(timely):
    fake = timely(_entry(1), _entry(2, label_ids=[]))
    data = await _update(ids=[1, 2], project=NO_LABELS)
    assert fake.writes[1] == {"project_id": NO_LABELS, "label_ids": []}
    assert fake.writes[2] == {"project_id": NO_LABELS}
    assert [("Labels removed" in c["summary"]) for c in data["changed"]] == [
        True,
        False,
    ]


@pytest.mark.parametrize(
    "args,match",
    [
        ({"ids": [1]}, "Nothing to change"),
        ({"ids": [1], "minutes": 0}, "must be positive"),
        ({"ids": [1], "project": "Nowhere"}, "No Timely project named"),
        ({"ids": [], "note": "x"}, "(?i)at least 1"),
        ({"ids": [*range(51)], "note": "x"}, "(?i)at most 50"),
    ],
)
async def test_bad_input_changes_nothing(timely, args, match):
    fake = timely(_entry(1))
    with pytest.raises(ToolError, match=match):
        await _update(**args)
    assert fake.calls == []
