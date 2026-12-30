"""MCP server exposing question-shaped tools for Timely.

Three reads, each ≤2 upstream calls: ``projects_overview``, ``time_spent``,
``work_log``. Five guarded writes: ``create_entry``, ``update_entry``,
``update_entries``, ``delete_entry``, ``mark_billed``. Everything is scoped to the authorized user by design.
With the guest key (auth.py) only the tools tagged ``guest`` exist, and they see one project.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any, Literal, NamedTuple

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import AuthMiddleware
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import (
    GUEST_TAG,
    BearerTokenVerifier,
    guest_project,
    guest_sees_only_tagged,
)
from .config import settings
from .session import (
    LabelsNotAllowed,
    TimelyNotFound,
    TimelySession,
    TimelyUnavailable,
)
from .usage import UsageMiddleware

try:
    # Releases are git tags; the image carries the tag as APP_VERSION.
    __version__ = os.environ.get("APP_VERSION") or version("mcp-timely")
except PackageNotFoundError:  # running from a source tree
    __version__ = "dev"

_start_time = datetime.now(timezone.utc)

session = TimelySession()

_auth = None
if settings.mcp_api_key.get_secret_value():
    _auth = BearerTokenVerifier(
        settings.mcp_api_key.get_secret_value(),
        guest_key=settings.mcp_guest_api_key.get_secret_value(),
        guest_org=settings.guest_org.strip(),
    )

mcp = FastMCP("mcp-timely", auth=_auth)
mcp.add_middleware(UsageMiddleware("timely"))
mcp.add_middleware(AuthMiddleware(auth=guest_sees_only_tagged))


# -- envelopes ----------------------------------------------------------------


class ProjectSummary(BaseModel):
    id: int
    name: str
    client: str | None = None
    active: bool = True
    billable: bool = False
    hours_logged: float = 0.0
    hours_formatted: str = "00:00"
    budget: float | None = None
    budget_type: str | None = None  # "H" = hours, "M" = money
    budget_percent: float | None = None
    unbilled_hours: float = 0.0
    unbilled_cost: str | None = None  # pre-formatted by Timely, e.g. "€1.234,00"
    hour_rate: float | None = None


class ProjectsOverviewResult(BaseModel):
    summary: str
    count: int
    projects: list[ProjectSummary]


class GroupSlice(BaseModel):
    name: str
    hours: float
    hours_formatted: str
    billable_hours: float = 0.0
    non_billable_hours: float = 0.0


class TimeSpentResult(BaseModel):
    summary: str
    since: str
    until: str
    group_by: str
    total_hours: float
    total_formatted: str
    billable_hours: float
    non_billable_hours: float
    groups: list[GroupSlice]


class WorkLogEntry(BaseModel):
    id: int | None = None  # Timely event id; what update_entry/delete_entry take
    day: str
    hours: float
    hours_formatted: str
    note: str | None = None
    project: str | None = None
    labels: list[str] = []
    billable: bool = False
    billed: bool = False
    timer_running: bool = False


class WorkLogResult(BaseModel):
    summary: str
    since: str
    upto: str
    total_hours: float
    entries: list[WorkLogEntry]


class EntrySnapshot(WorkLogEntry):
    project_id: int | None = None  # so a move can be reversed by hand


class UpdateEntryResult(BaseModel):
    summary: str
    before: EntrySnapshot
    after: EntrySnapshot


class RefusedEntry(BaseModel):
    id: int
    why: str


class UpdateEntriesResult(BaseModel):
    summary: str
    changed: list[UpdateEntryResult]
    refused: list[RefusedEntry]


class DeleteEntryResult(BaseModel):
    summary: str
    before: EntrySnapshot


class MarkBilledResult(BaseModel):
    summary: str
    marked: bool  # False on a dry run (confirm not true)
    project_id: int
    project: str | None = None
    since: str
    upto: str
    count: int
    hours: float
    hours_formatted: str
    entry_ids: list[int]
    failed_ids: list[int] = []  # PUT went through but Timely did not report billed


class CreateEntryResult(BaseModel):
    summary: str
    created: bool  # False when an entry with this external_id already existed
    entry_id: int | None = None
    project_id: int
    project: str | None = None
    day: str
    hours: float
    hours_formatted: str
    label: str | None = None
    note: str | None = None
    external_id: str | None = None


# -- upstream value parsing ---------------------------------------------------
# Timely durations are objects like {"total_hours": 6.5, "formatted": "06:30"},
# money values like {"amount": 0.0, "formatted": "€0,00"}. Parse defensively.


def _hours(value: Any) -> float:
    if isinstance(value, dict):
        return float(value.get("total_hours") or 0.0)
    return float(value or 0.0)


def _formatted(value: Any) -> str:
    if isinstance(value, dict) and value.get("formatted"):
        return str(value["formatted"])
    return "00:00"


def _money(value: Any) -> str | None:
    if isinstance(value, dict) and value.get("formatted"):
        return str(value["formatted"])
    return None


def _fmt_hours(total_hours: float) -> str:
    whole, minutes = divmod(round(total_hours * 60), 60)
    return f"{whole:02d}:{minutes:02d}"


def _slice(entry: dict[str, Any]) -> GroupSlice:
    name = str(entry.get("name") or entry.get("day") or entry.get("id") or "?")
    return GroupSlice(
        name=name,
        hours=_hours(entry.get("duration")),
        hours_formatted=_formatted(entry.get("duration")),
        billable_hours=_hours(entry.get("billable_duration")),
        non_billable_hours=_hours(entry.get("non_billable_duration")),
    )


def _group_entries(
    entries: list[dict[str, Any]], group_by: str, names: dict[int, str]
) -> list[GroupSlice]:
    """Roll entries up here instead of in Timely, whose reports span every project."""
    split: dict[str, list[float]] = {}
    for raw in entries:
        e = _snapshot(raw, names)
        client = ((raw.get("project") or {}).get("client") or {}).get("name")
        keys = {
            "project": [e.project or "?"],
            "client": [client or "?"],
            "label": e.labels or ["No label"],
            "day": [e.day],
        }[group_by]
        for key in keys:
            split.setdefault(key, [0.0, 0.0])[0 if e.billable else 1] += e.hours
    return [
        GroupSlice(
            name=name,
            hours=yes + no,
            hours_formatted=_fmt_hours(yes + no),
            billable_hours=yes,
            non_billable_hours=no,
        )
        for name, (yes, no) in split.items()
    ]


# -- write-path resolution ----------------------------------------------------
# Callers know names ("StoryKeep Retainer (October)", "claude"), not numeric ids,
# and the retainer project is renamed every month. Resolve here so the caller
# never needs a lookup round-trip of its own.

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_MINUTES = 24 * 60


def _check_day(day: str) -> str:
    day = day.strip()
    if not _DAY_RE.match(day):
        raise ToolError(f"day must be YYYY-MM-DD, got {day!r}.")
    return day


def _check_minutes(minutes: int) -> None:
    if minutes <= 0:
        raise ToolError(f"minutes must be positive, got {minutes}.")
    if minutes > _MAX_MINUTES:
        raise ToolError(
            f"minutes must be at most {_MAX_MINUTES} (24h) for one day, got "
            f"{minutes} — refusing to log an implausible duration."
        )


def _check_note(note: str) -> str:
    note = note.strip()
    if not note:
        raise ToolError("note is required: a logged hour must say what it was for.")
    return note


def _check_billable(billable: bool | None) -> None:
    if billable is not None and guest_project() is not None:
        raise ToolError("billable cannot be set with this key; leave it out.")


def _timer_running(e: dict[str, Any]) -> bool:
    return str(e.get("timer_state") or "") in {"start", "started", "running"}


def _project_id(e: dict[str, Any]) -> int | None:
    return (e.get("project") or {}).get("id") or e.get("project_id")


def _snapshot(e: dict[str, Any], names: dict[int, str]) -> EntrySnapshot:
    return EntrySnapshot(
        id=int(e["id"]) if e.get("id") is not None else None,
        day=str(e.get("day") or ""),
        hours=_hours(e.get("duration")),
        hours_formatted=_formatted(e.get("duration")),
        note=(e.get("note") or None),
        project=(e.get("project") or {}).get("name"),
        project_id=_project_id(e),
        labels=[names.get(int(i), str(i)) for i in (e.get("label_ids") or [])],
        billable=bool(e.get("billable", False)),
        billed=bool(e.get("billed", False)),
        timer_running=_timer_running(e),
    )


async def _label_names(acc: int, events: list[dict[str, Any]]) -> dict[int, str]:
    """Events carry label ids only; one lookup names them, skipped when unlabelled."""
    if not any(e.get("label_ids") for e in events):
        return {}
    return await _all_label_names(acc)


async def _all_label_names(acc: int) -> dict[int, str]:
    labels = (await session.get(f"/1.1/{acc}/labels")).json()
    return {int(lb["id"]): str(lb.get("name") or "") for lb in _flatten_labels(labels)}


async def _entries(
    acc: int, me: int, since: str, upto: str, project_id: int | None = None
) -> list[dict[str, Any]]:
    """All my entries in a date range; for a guest only those of its own project."""
    project_id = guest_project() or project_id
    params: dict[str, Any] = {
        "since": since,
        "upto": upto,
        "user_id": me,
        "per_page": 5000,
        "page": 1,
    }
    if project_id is not None:
        params["project_id"] = project_id
    found: dict[int, dict[str, Any]] = {}
    while True:
        raw = (await session.get(f"/1.1/{acc}/hours", params=dict(params))).json()
        new = {int(e["id"]): e for e in raw if int(e["id"]) not in found}
        found.update(new)
        # Timely documents both 100 and 5000 as the most it sends per page, so only
        # a page under 100, or one that adds nothing, proves that this was the last.
        if len(raw) < 100 or not new:
            break
        params["page"] += 1
    # Filtered again here: Timely ignores parameters it does not know.
    return [
        e
        for e in found.values()
        if (project_id is None or int(_project_id(e) or -1) == project_id)
        and int((e.get("user") or {}).get("id") or e.get("user_id") or -1) == me
    ]


def _client_name(e: dict[str, Any]) -> str:
    return str(((e.get("project") or {}).get("client") or {}).get("name") or "")


async def _editable_entry(acc: int, me: int, entry_id: int) -> dict[str, Any]:
    """Fetch an entry and refuse anything a correction must not touch.

    Billed/locked/invoiced entries are already on a client invoice; another
    user's entry is not ours to change; a running timer would overwrite the
    edit when it stops.
    """
    guest = guest_project()
    try:
        e = (await session.get(f"/1.1/{acc}/hours/{entry_id}")).json()
    except TimelyNotFound:
        if guest is None:
            raise
        e = {}
    if guest is not None and _project_id(e) != guest:
        # One answer for "elsewhere" and "nowhere", before any other check can differ.
        raise ToolError(f"No entry {entry_id} in the project of this key.")
    owner = (e.get("user") or {}).get("id") or e.get("user_id")
    if owner is None or int(owner) != me:
        raise ToolError(f"Entry {entry_id} belongs to another user; refusing.")
    if e.get("billed") or e.get("invoice_id"):
        raise ToolError(f"Entry {entry_id} is billed; refusing to change it.")
    if e.get("locked"):
        why = f" ({e['locked_reason']})" if e.get("locked_reason") and not guest else ""
        raise ToolError(f"Entry {entry_id} is locked{why}; refusing to change it.")
    if _timer_running(e):
        raise ToolError(
            f"Entry {entry_id} has a running timer; stop it in Timely first."
        )
    return e


async def _changes(
    project: int | str | None,
    minutes: int | None,
    note: str | None,
    day: str | None,
    labels: list[str] | None,
    billable: bool | None,
) -> dict[str, Any]:
    """The event fields for a correction: only those passed, names resolved to ids."""
    # Validate before any call: a caller bug must not become an invoice line.
    if day is not None:
        day = _check_day(day)
    if minutes is not None:
        _check_minutes(minutes)
    if note is not None:
        note = _check_note(note)
    if all(v is None for v in (project, minutes, note, day, labels, billable)):
        raise ToolError("Nothing to change: pass at least one field to update.")
    _check_billable(billable)

    acc = await session.account_id()
    event: dict[str, Any] = {}
    if project is not None:
        event["project_id"], _ = await _resolve_project(acc, project)
    if labels is not None:
        event["label_ids"] = [(await _resolve_label(acc, n))[0] for n in labels]
    if minutes is not None:
        event["hours"], event["minutes"] = divmod(int(minutes), 60)
    if note is not None:
        event["note"] = note
    if day is not None:
        event["day"] = day
    if billable is not None:
        event["billable"] = billable
    return event


class _Change(NamedTuple):
    before: dict[str, Any]
    after: dict[str, Any]
    event: dict[str, Any]  # as sent, so with label_ids when the labels were dropped
    dropped: str


async def _change_entry(
    acc: int, me: int, entry_id: int, event: dict[str, Any]
) -> _Change:
    before = await _editable_entry(acc, me, entry_id)
    path, dropped = f"/1.1/{acc}/hours/{entry_id}", ""
    try:
        resp = await session.request("PUT", path, json_body={"event": event})
    except LabelsNotAllowed:
        if set(event) == {"label_ids"}:
            raise  # only the labels were to change, so there is nothing left to do
        # Sent empty, not left out: Timely also refuses the labels the entry
        # already carries, which is what a move to such a project runs into.
        event = {**event, "label_ids": []}
        resp = await session.request("PUT", path, json_body={"event": event})
        dropped = " Labels removed: the project does not allow them."
    return _Change(before, resp.json(), event, dropped)


def _field_names(event: dict[str, Any]) -> str:
    return ", ".join(sorted(event)).replace("hours, minutes", "duration")


def _update_result(change: _Change, names: dict[int, str]) -> UpdateEntryResult:
    before, after = _snapshot(change.before, names), _snapshot(change.after, names)
    return UpdateEntryResult(
        summary=f"Updated entry {before.id} ({_field_names(change.event)}): "
        f"{before.project} {before.day} {before.hours_formatted} -> {after.project} "
        f"{after.day} {after.hours_formatted}.{change.dropped}",
        before=before,
        after=after,
    )


def _flatten_labels(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Timely labels nest via ``children``; match against parents and children."""
    out: list[dict[str, Any]] = []
    for label in raw:
        out.append(label)
        out.extend(_flatten_labels(label.get("children") or []))
    return out


async def _resolve_label(acc: int, name: str) -> tuple[int, str]:
    # Deliberately uncached: the usual failure is "label not created yet", and a
    # cache would keep serving that miss after the user creates it.
    raw = (await session.get(f"/1.1/{acc}/labels")).json()
    wanted = name.strip().casefold()
    for label in _flatten_labels(raw):
        if str(label.get("name") or "").strip().casefold() == wanted:
            return int(label["id"]), str(label["name"])
    raise ToolError(
        f"No Timely label named {name!r}. Create it once in Timely, then retry."
    )


async def _resolve_project(
    acc: int, project: int | str | None
) -> tuple[int, str | None]:
    guest = guest_project()
    if guest is not None:
        if project is None or str(project).strip() == str(guest):
            return guest, None
        raw = (
            await session.get(f"/1.1/{acc}/projects", params={"per_page": 500})
        ).json()
        own = next((str(p.get("name") or "") for p in raw if p.get("id") == guest), "")
        if own and str(project).strip().casefold() == own.strip().casefold():
            return guest, own
        raise ToolError(
            f"No project {project!r} for this key. Leave project out to use its own."
        )
    if project is None:
        raise ToolError("project is required: a numeric id or an exact project name.")
    if isinstance(project, int) or str(project).strip().isdigit():
        return int(project), None  # trusted as-is; Timely rejects a bad id
    raw = (await session.get(f"/1.1/{acc}/projects", params={"per_page": 500})).json()
    wanted = str(project).strip().casefold()
    hits = [p for p in raw if str(p.get("name") or "").strip().casefold() == wanted]
    if not hits:
        active = sorted(str(p.get("name") or "") for p in raw if p.get("active", True))
        raise ToolError(
            f"No Timely project named {project!r}. Active projects: "
            + ", ".join(active[:20])
        )
    if len(hits) > 1:
        ids = ", ".join(str(p["id"]) for p in hits)
        raise ToolError(
            f"{len(hits)} Timely projects are named {project!r} (ids: {ids}); "
            "pass the id instead."
        )
    return int(hits[0]["id"]), str(hits[0].get("name") or "")


async def _entry_with_external_id(
    acc: int, me: int, day: str, external_id: str
) -> int | None:
    for entry in await _entries(acc, me, day, day):
        if str(entry.get("external_id") or "") == external_id:
            return int(entry["id"])
    return None


# -- tools --------------------------------------------------------------------

_READ_ONLY = dict(read_only_hint=True, idempotent_hint=True, open_world_hint=True)


@mcp.tool(
    tags={"time-tracking"},
    annotations=ToolAnnotations(title="Projects overview", **_READ_ONLY),
)
async def projects_overview(include_inactive: bool = False) -> ProjectsOverviewResult:
    """[timely] What's on my plate? Every project with client, logged hours,
    budget burn, and unbilled amounts, sorted by hours logged."""
    acc = await session.account_id()
    # ponytail: no pagination — fine up to 500 projects; page when someone has more
    raw = (await session.get(f"/1.1/{acc}/projects", params={"per_page": 500})).json()
    projects = []
    for p in raw:
        if not include_inactive and not p.get("active", True):
            continue
        projects.append(
            ProjectSummary(
                id=int(p["id"]),
                name=str(p.get("name") or ""),
                client=(p.get("client") or {}).get("name"),
                active=bool(p.get("active", True)),
                billable=bool(p.get("billable", False)),
                hours_logged=_hours(p.get("duration")),
                hours_formatted=_formatted(p.get("duration")),
                budget=float(p["budget"]) if p.get("budget") else None,
                budget_type=p.get("budget_type") or None,
                budget_percent=p.get("budget_percent"),
                unbilled_hours=_hours(p.get("unbilled_duration")),
                unbilled_cost=_money(p.get("unbilled_cost")),
                hour_rate=float(p["hour_rate"]) if p.get("hour_rate") else None,
            )
        )
    projects.sort(key=lambda p: p.hours_logged, reverse=True)
    total = sum(p.hours_logged for p in projects)
    scope = "incl. inactive" if include_inactive else "active only"
    summary = f"{len(projects)} projects ({scope}), {total:.1f}h logged overall."
    return ProjectsOverviewResult(
        summary=summary, count=len(projects), projects=projects
    )


_POST_GROUP_KEYS = {"label": "labels", "day": "days"}


@mcp.tool(
    tags={"time-tracking", GUEST_TAG},
    annotations=ToolAnnotations(title="Time spent", **_READ_ONLY),
)
async def time_spent(
    since: str,
    until: str,
    group_by: Literal["project", "client", "label", "day"] = "project",
) -> TimeSpentResult:
    """[timely] Where did my time go? Server-side rollups for a date range
    (YYYY-MM-DD), grouped by project, client, label, or day, with billable
    split. Totals are computed by Timely, not client-side. Day buckets follow
    the Timely account's timezone (a day's bucket equals the sum of that
    day's entries)."""
    acc = await session.account_id()
    guest_total: list[GroupSlice] | None = None
    if guest_project() is not None:
        entries = await _entries(acc, await session.user_id(), since, until)
        names = await _label_names(acc, entries) if group_by == "label" else {}
        slices = _group_entries(entries, group_by, names)
        # An entry with two labels sits in two groups, so labels cannot be summed.
        guest_total = _group_entries(entries, "project", names)
    elif group_by in ("project", "client"):
        raw = (
            await session.get(
                f"/1.1/{acc}/reports", params={"since": since, "until": until}
            )
        ).json()
        if group_by == "client":
            slices = [_slice(e) for e in raw]
        else:
            slices = [_slice(p) for e in raw for p in (e.get("projects") or [])]
    else:
        me = await session.user_id()
        key = _POST_GROUP_KEYS[group_by]
        raw = (
            await session.post(
                f"/1.1/{acc}/reports/filter",
                json_body={
                    "since": since,
                    "until": until,
                    "group_by": [key],
                    "user_ids": [me],
                },
            )
        ).json()
        slices = [_slice(e) for e in (raw.get(key) or [])]
    slices = [s for s in slices if s.hours > 0]
    slices.sort(key=lambda s: s.hours, reverse=True)
    whole = slices if guest_total is None else guest_total
    total = sum(s.hours for s in whole)
    billable = sum(s.billable_hours for s in whole)
    non_billable = sum(s.non_billable_hours for s in whole)
    top = f", top: {slices[0].name} ({slices[0].hours:.1f}h)" if slices else ""
    summary = (
        f"{total:.1f}h between {since} and {until} "
        f"({billable:.1f}h billable), grouped by {group_by}{top}."
    )
    return TimeSpentResult(
        summary=summary,
        since=since,
        until=until,
        group_by=group_by,
        total_hours=total,
        total_formatted=_fmt_hours(total),
        billable_hours=billable,
        non_billable_hours=non_billable,
        groups=slices,
    )


@mcp.tool(
    tags={"time-tracking", GUEST_TAG},
    annotations=ToolAnnotations(title="Work log", **_READ_ONLY),
)
async def work_log(
    since: str,
    upto: str,
    project: int | str | None = None,
    client: str | None = None,
) -> WorkLogResult:
    """[timely] What did I actually do? Individual entries with notes and
    labels for a date range (YYYY-MM-DD) — standup, diary, and invoicing raw
    material. Each entry's `id` is what update_entry and delete_entry take.
    Narrow it with `project` (a numeric id, or an exact project name) or
    `client` (an exact client name): a whole month of everything is long."""
    acc = await session.account_id()
    me = await session.user_id()
    project_id = None
    if project is not None:
        project_id, _ = await _resolve_project(acc, project)
    raw = await _entries(acc, me, since, upto, project_id)
    if client is not None:
        wanted = client.strip().casefold()
        clients = sorted({_client_name(e) for e in raw} - {""})
        if wanted not in {c.strip().casefold() for c in clients}:
            raise ToolError(
                f"No entries for a client named {client!r} between {since} and {upto}. "
                f"Clients with entries: {', '.join(clients) or 'none'}."
            )
        raw = [e for e in raw if _client_name(e).strip().casefold() == wanted]
    names = await _label_names(acc, raw)
    entries = [
        WorkLogEntry(**_snapshot(e, names).model_dump(exclude={"project_id"}))
        for e in raw
    ]
    entries.sort(key=lambda e: e.day)
    total = sum(e.hours for e in entries)
    summary = f"{len(entries)} entries, {total:.1f}h between {since} and {upto}."
    return WorkLogResult(
        summary=summary, since=since, upto=upto, total_hours=total, entries=entries
    )


@mcp.tool(
    tags={"time-tracking", GUEST_TAG},
    annotations=ToolAnnotations(
        title="Create time entry",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,  # repeat-safe when external_id is supplied
        open_world_hint=True,
    ),
)
async def create_entry(
    day: str,
    minutes: int,
    note: str,
    project: int | str | None = None,
    label: str | None = None,
    external_id: str | None = None,
    billable: bool | None = None,
) -> CreateEntryResult:
    """[timely] Log time I already spent. Creates one entry for the authorized
    user against `project` (a numeric id, or an exact project name) on `day`
    (YYYY-MM-DD), lasting `minutes`, with a `note` saying what the time went on.
    `project` is required, unless your key is limited to one project.

    Pass `external_id` to make the call safe to repeat: if an entry on that day
    already carries it, nothing is created and `created` comes back false.
    `label` is the name of a label that already exists in Timely; a project
    that does not allow it gets the entry without it. `billable` defaults to the
    project's own setting.
    """
    # Validation is deliberate, not defensive padding: these entries price at a
    # real hourly rate on a client retainer, so a caller bug must not become an
    # invoice line.
    day = _check_day(day)
    _check_minutes(minutes)
    note = _check_note(note)
    _check_billable(billable)

    acc = await session.account_id()
    me = await session.user_id()
    project_id, project_name = await _resolve_project(acc, project)

    label_id: int | None = None
    label_name: str | None = None
    if label:
        label_id, label_name = await _resolve_label(acc, label)

    total_hours = minutes / 60
    formatted = _fmt_hours(total_hours)

    if external_id:
        already = await _entry_with_external_id(acc, me, day, external_id)
        if already is not None:
            return CreateEntryResult(
                summary=(
                    f"Nothing created: entry {already} on {day} already carries "
                    f"external_id {external_id!r}."
                ),
                created=False,
                entry_id=already,
                project_id=project_id,
                project=project_name,
                day=day,
                hours=total_hours,
                hours_formatted=formatted,
                note=note,
                external_id=external_id,
            )

    hours, mins = divmod(int(minutes), 60)
    event: dict[str, Any] = {
        "project_id": project_id,
        "user_id": me,
        "day": day,
        "hours": hours,
        "minutes": mins,
        "note": note,
    }
    if label_id is not None:
        event["label_ids"] = [label_id]
    if external_id:
        event["external_id"] = external_id
    if billable is not None:
        event["billable"] = billable

    tag = f", label {label_name}" if label_name else ""
    try:
        resp = await session.post(f"/1.1/{acc}/hours", json_body={"event": event})
    except LabelsNotAllowed:
        if event.pop("label_ids", None) is None:
            raise
        resp = await session.post(f"/1.1/{acc}/hours", json_body={"event": event})
        tag = f" without label {label_name}: the project does not allow it"
        label_name = None
    raw = resp.json()
    where = project_name or (raw.get("project") or {}).get("name")
    return CreateEntryResult(
        summary=f"Logged {formatted} to {where or f'project {project_id}'} "
        f"on {day}{tag}.",
        created=True,
        entry_id=int(raw["id"]) if raw.get("id") else None,
        project_id=project_id,
        project=where,
        day=day,
        hours=total_hours,
        hours_formatted=formatted,
        label=label_name,
        note=note,
        external_id=external_id,
    )


@mcp.tool(
    tags={"time-tracking", GUEST_TAG},
    annotations=ToolAnnotations(
        title="Correct time entry",
        read_only_hint=False,
        destructive_hint=True,  # overwrites fields of an existing entry
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def update_entry(
    id: int,
    project: int | str | None = None,
    minutes: int | None = None,
    note: str | None = None,
    day: str | None = None,
    labels: list[str] | None = None,
    billable: bool | None = None,
) -> UpdateEntryResult:
    """[timely] Fix one of my time entries: move it to another project, or
    change its minutes, note, day, labels or billable flag. `id` comes from
    work_log. Only the fields you pass change; `labels` replaces the entry's
    labels (names that already exist in Timely; [] clears them), and
    `project` is a numeric id or an exact project name. Labels the project does
    not allow are removed from the entry, and the summary says so.

    Refuses entries that are billed or locked, belong to another user, or have
    a running timer, and never creates a project or label. Returns `before`
    and `after` so a move can be reversed by hand.
    """
    event = await _changes(project, minutes, note, day, labels, billable)
    acc = await session.account_id()
    me = await session.user_id()
    change = await _change_entry(acc, me, id, event)
    return _update_result(
        change, await _label_names(acc, [change.before, change.after])
    )


# Two calls per entry. Timely publishes no rate limit for this API (docs read on
# 2026-12-30), so: a few at a time, and a 429 stops the rest.
# shortcut: up to 100 calls for 50 entries, fine until Timely starts to answer 429; then
# read them with one GET /hours?hour_ids= and write with POST /bulk/hours.
_BATCH_PARALLEL = 4
_BATCH_SECONDS = 40  # a proxy that cuts the call at 60 s would lose the answer


@mcp.tool(
    tags={"time-tracking"},
    annotations=ToolAnnotations(
        title="Correct many time entries",
        read_only_hint=False,
        destructive_hint=True,  # overwrites fields of existing entries
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def update_entries(
    ids: Annotated[list[int], Field(min_length=1, max_length=50)],
    project: int | str | None = None,
    minutes: int | None = None,
    note: str | None = None,
    day: str | None = None,
    labels: list[str] | None = None,
    billable: bool | None = None,
) -> UpdateEntriesResult:
    """[timely] Make the same correction to up to 50 of my time entries, e.g.
    move them all to one project. Takes the `ids` from work_log and the fields
    of update_entry; every entry gets the same values.

    Each entry is checked like in update_entry: one that is billed or locked,
    belongs to another user or has a running timer is refused, and the others
    still change. `changed` holds each entry before and after, `refused` says
    why per id. When Timely's rate limit or the time for one call runs out, the
    rest comes back as not tried: call again with those ids.
    """
    event = await _changes(project, minutes, note, day, labels, billable)
    acc = await session.account_id()
    me = await session.user_id()
    # Before any write: after one, a failed lookup would cost the answer.
    names = await _all_label_names(acc)
    ids = list(dict.fromkeys(ids))
    changed: dict[int, UpdateEntryResult] = {}
    refused: dict[int, str] = {}
    gate = asyncio.Semaphore(_BATCH_PARALLEL)
    deadline = time.monotonic() + _BATCH_SECONDS
    stop = ""

    async def change(entry_id: int) -> None:
        nonlocal stop
        async with gate:
            if not stop and time.monotonic() > deadline:
                stop = "Out of time for one call."
            if stop:
                refused[entry_id] = f"Not tried. {stop}"
                return
            try:
                done = await _change_entry(acc, me, entry_id, event)
                changed[entry_id] = _update_result(done, names)
            except TimelyUnavailable as e:
                stop = refused[entry_id] = str(e)
            except ToolError as e:
                refused[entry_id] = str(e)
            except Exception as e:  # e.g. a timeout; the others still need their answer
                refused[entry_id] = (
                    f"No usable answer from Timely ({type(e).__name__}); "
                    "check this entry in work_log."
                )

    await asyncio.gather(*(change(i) for i in ids))
    summary = f"Updated {len(changed)} of {len(ids)} entries ({_field_names(event)})."
    if refused:
        summary += f" {len(refused)} not changed, see refused."
    if stop:
        summary += f" Stopped early: {stop}"
    return UpdateEntriesResult(
        summary=summary,
        changed=[changed[i] for i in ids if i in changed],
        refused=[RefusedEntry(id=i, why=refused[i]) for i in ids if i in refused],
    )


@mcp.tool(
    tags={"time-tracking"},
    annotations=ToolAnnotations(
        title="Delete time entry",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
)
async def delete_entry(id: int, confirm: bool = False) -> DeleteEntryResult:
    """[timely] Delete one of my time entries, e.g. a duplicate. `id` comes
    from work_log. Nothing is deleted unless `confirm` is true.

    Refuses entries that are billed or locked, belong to another user, or have
    a running timer. Returns the deleted entry as `before` so it can be
    re-created by hand.
    """
    if confirm is not True:
        raise ToolError(
            f"Not deleted: pass confirm=true to delete entry {id}. "
            "Check it in work_log first."
        )
    acc = await session.account_id()
    me = await session.user_id()
    before_raw = await _editable_entry(acc, me, id)
    await session.request("DELETE", f"/1.1/{acc}/hours/{id}")
    before = _snapshot(before_raw, await _label_names(acc, [before_raw]))
    return DeleteEntryResult(
        summary=f"Deleted entry {id}: {before.hours_formatted} on "
        f"{before.project or 'no project'} on {before.day}.",
        before=before,
    )


@mcp.tool(
    tags={"time-tracking"},
    annotations=ToolAnnotations(
        title="Mark entries billed",
        read_only_hint=False,
        destructive_hint=True,  # billed entries lock; no unbill tool
        idempotent_hint=True,  # already billed entries are skipped
        open_world_hint=True,
    ),
)
async def mark_billed(
    project: int | str, since: str, upto: str, confirm: bool = False
) -> MarkBilledResult:
    """[timely] After an invoice goes out: mark my billable, not-yet-billed
    entries on `project` (a numeric id, or an exact project name) between
    `since` and `upto` (YYYY-MM-DD, inclusive) as billed.

    Without `confirm: true` this is a dry run: it lists what would be marked
    and writes nothing. Non-billable entries, running timers and other users'
    entries are never touched; entries already billed are skipped. Billed
    entries lock, and update_entry/delete_entry refuse them afterwards.
    """
    since, upto = _check_day(since), _check_day(upto)
    if since > upto:
        raise ToolError(f"since ({since}) is after upto ({upto}).")
    acc = await session.account_id()
    me = await session.user_id()
    project_id, project_name = await _resolve_project(acc, project)
    todo = [
        e
        for e in await _entries(acc, me, since, upto, project_id)
        if e.get("billable")
        and not e.get("billed")
        and not e.get("invoice_id")
        and not _timer_running(e)
    ]
    project_name = project_name or (
        (todo[0].get("project") or {}).get("name") if todo else None
    )
    total = sum(_hours(e.get("duration")) for e in todo)
    ids = [int(e["id"]) for e in todo]
    where = f"{project_name or f'project {project_id}'} {since}..{upto}"

    failed: list[int] = []
    if confirm is True:
        # ponytail: one PUT per entry; switch to POST /bulk/hours past ~100 entries
        for entry_id in ids:
            after = (
                await session.request(
                    "PUT",
                    f"/1.1/{acc}/hours/{entry_id}",
                    json_body={"event": {"billed": True}},
                )
            ).json()
            if not after.get("billed"):
                failed.append(entry_id)
        done = len(ids) - len(failed)
        summary = f"Marked {done} entries ({_fmt_hours(total)}) billed on {where}."
        if failed:
            summary += f" {len(failed)} did not come back billed: {failed}."
    else:
        summary = (
            f"Dry run: {len(ids)} entries ({_fmt_hours(total)}) on {where} would be "
            "marked billed. Pass confirm=true to mark them."
        )
    return MarkBilledResult(
        summary=summary,
        marked=confirm is True,
        project_id=project_id,
        project=project_name,
        since=since,
        upto=upto,
        count=len(ids),
        hours=total,
        hours_formatted=_fmt_hours(total),
        entry_ids=ids,
        failed_ids=failed,
    )


# -- health -------------------------------------------------------------------


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Public health endpoint. Does not call Timely — process liveness only."""
    return JSONResponse(
        {
            "status": "healthy",
            "service": "mcp-timely",
            "version": __version__,
            "uptime_seconds": int(
                (datetime.now(timezone.utc) - _start_time).total_seconds()
            ),
        }
    )


@mcp.custom_route("/healthz", methods=["GET"])
async def health_check_z(request: Request) -> JSONResponse:
    return await health_check(request)


# -- entry points -------------------------------------------------------------


def _bootstrap_auth() -> None:
    """One-time OOB authorization: prints the URL, takes the code, writes tokens."""
    import asyncio

    if (
        not settings.timely_client_id
        or not settings.timely_client_secret.get_secret_value()
    ):
        sys.exit(
            "Set TIMELY_CLIENT_ID and TIMELY_CLIENT_SECRET first (see .env.example)."
        )
    print("Open this URL, authorize, and paste the code Timely shows you:\n")
    print(f"  {session.authorize_url()}\n")
    code = input("Code: ").strip()
    asyncio.run(session.exchange_code(code))
    print(
        f"Tokens saved to {settings.timely_token_file}. No further interaction needed."
    )


def main() -> None:
    """Entry point for the mcp-timely server (or `mcp-timely auth` bootstrap)."""
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        _bootstrap_auth()
        return
    if settings.transport == "http":
        mcp.run(
            transport="streamable-http",
            host=settings.host,
            port=settings.port,
            stateless_http=True,
        )
    else:
        mcp.run()


if __name__ == "__main__":
    main()
