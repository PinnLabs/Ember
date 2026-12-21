"""Stateless MCP endpoint for workspace boards and calendars (JSON-RPC over HTTP or stdio)."""

import asyncio
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ember.db import async_session, get_db
from ember.config import env
from ember.models import BoardCard, Entity, EntityType, Event, User
from ember.routers.mcp_oauth import user_for_oauth_access
from ember.routers.mcp_tokens import user_for_mcp_token
from ember.schemas.calendars import CalendarCreateRequest
from ember.schemas.events import EventCreateRequest, EventResponse, EventUpdateRequest
from ember.schemas.knowledge import EntityCreateRequest, EntityUpdateRequest
from ember.services.knowledge import (
    add_entity_to_board, create_entity, delete_entity, get_board, get_board_card,
    get_board_column, get_entity, list_board_cards, list_board_columns, list_boards,
    move_board_card, update_entity,
)
from ember.services.workspaces import NotAWorkspaceMemberError, assert_workspace_member, list_my_workspaces
from ember.services.calendars import create_calendar, get_calendar, list_calendars
from ember.services.events import (
    EventOccurrence,
    create_event,
    delete_event,
    get_event_or_none,
    list_events_in_range,
    update_event,
)

router = APIRouter()


class ToolError(Exception):
    pass


class WorkspaceArgs(BaseModel):
    workspace_id: uuid.UUID


class BoardArgs(WorkspaceArgs):
    workspace_id: uuid.UUID
    board_id: uuid.UUID


class TaskArgs(BoardArgs):
    task_id: uuid.UUID


class ListTasksArgs(BoardArgs):
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    column_id: uuid.UUID | None = None
    completed: bool | None = None


class CreateTaskArgs(BoardArgs):
    column_id: uuid.UUID
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=100_000)
    due_date: str = ""
    urgent: bool = False
    important: bool = False

    @field_validator("due_date")
    @classmethod
    def valid_due_date(cls, value: str) -> str:
        if value:
            date.fromisoformat(value)
        return value


class UpdateTaskArgs(TaskArgs):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=100_000)
    due_date: str | None = None
    urgent: bool | None = None
    important: bool | None = None
    recurrence: str | None = Field(default=None, pattern="^(none|daily)$")
    labels: list[str] | None = Field(default=None, max_length=30)
    assignees: list[str] | None = Field(default=None, max_length=30)
    checklist: list[dict[str, Any]] | None = Field(default=None, max_length=100)

    @field_validator("due_date")
    @classmethod
    def valid_due_date(cls, value: str | None) -> str | None:
        if value:
            date.fromisoformat(value)
        return value


class MoveTaskArgs(TaskArgs):
    column_id: uuid.UUID
    position: int = Field(default=0, ge=0)


class CompleteTaskArgs(TaskArgs):
    completed: bool


class AddTaskArgs(TaskArgs):
    column_id: uuid.UUID


class ChecklistItemArgs(TaskArgs):
    item_id: str = Field(min_length=1, max_length=100)


class AddChecklistItemArgs(TaskArgs):
    text: str = Field(min_length=1, max_length=500)


class EditChecklistItemArgs(ChecklistItemArgs):
    text: str = Field(min_length=1, max_length=500)


class ToggleChecklistItemArgs(ChecklistItemArgs):
    done: bool


class CalendarArgs(WorkspaceArgs):
    pass


class EventArgs(WorkspaceArgs):
    event_id: uuid.UUID


class ListEventsArgs(WorkspaceArgs):
    start: datetime
    end: datetime


class CreateCalendarArgs(WorkspaceArgs):
    name: str = Field(min_length=1, max_length=120)
    color: str | None = None


class CreateEventArgs(BaseModel):
    calendar_id: uuid.UUID
    title: str = Field(min_length=1, max_length=200)
    start_at: datetime
    end_at: datetime
    workspace_id: uuid.UUID
    description: str | None = None
    location: str | None = None
    all_day: bool = False
    color: str | None = None
    attendees: list[str] = Field(default_factory=list)
    recurrence: dict | None = None

    @field_validator("start_at", "end_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("event timestamps must include a timezone offset")
        return value


class UpdateEventArgs(EventArgs):
    start_at: datetime
    end_at: datetime
    title: str | None = None
    color: str | None = None
    scope: str = Field(default="this_only", pattern="^(this_only|this_and_future|all)$")
    occurrence_start: datetime | None = None

    @field_validator("start_at", "end_at", "occurrence_start")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("event timestamps must include a timezone offset")
        return value


class DeleteEventArgs(WorkspaceArgs):
    event_id: uuid.UUID
    mode: str | None = Field(default=None, pattern="^(this_only|this_and_future)$")
    occurrence_start: datetime | None = None

    @field_validator("occurrence_start")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("event timestamps must include a timezone offset")
        return value


TOOL_MODELS: dict[str, type[BaseModel] | None] = {
    "list_workspaces": None,
    "list_boards": WorkspaceArgs,
    "list_tasks": ListTasksArgs,
    "get_task": TaskArgs,
    "create_task": CreateTaskArgs,
    "update_task": UpdateTaskArgs,
    "move_task": MoveTaskArgs,
    "complete_task": CompleteTaskArgs,
    "add_task_to_board": AddTaskArgs,
    "remove_task_from_board": TaskArgs,
    "delete_task": TaskArgs,
    "add_checklist_item": AddChecklistItemArgs,
    "edit_checklist_item": EditChecklistItemArgs,
    "toggle_checklist_item": ToggleChecklistItemArgs,
    "remove_checklist_item": ChecklistItemArgs,
    "list_calendars": CalendarArgs,
    "create_calendar": CreateCalendarArgs,
    "list_events": ListEventsArgs,
    "get_event": EventArgs,
    "create_event": CreateEventArgs,
    "update_event": UpdateEventArgs,
    "delete_event": DeleteEventArgs,
}

DESCRIPTIONS = {
    "list_workspaces": "List workspaces accessible to the connected Ember user.",
    "list_boards": "List boards and their columns in a workspace.",
    "list_tasks": "List board tasks, optionally filtering by column or completion. Returns a page of results.",
    "get_task": "Read one board task including its description and properties.",
    "create_task": "Create a task in a board column.",
    "update_task": "Edit task title, description, due date, priority, recurrence, labels, assignees, or the whole checklist. Omitted fields stay unchanged. Checklist entries use {id, text, done}.",
    "move_task": "Move a task into a board column at a position. This changes its status.",
    "complete_task": "Mark a task completed or reopen it.",
    "add_task_to_board": "Add an existing workspace task to a board column.",
    "remove_task_from_board": "Remove a task from a board while retaining the underlying entity.",
    "delete_task": "Permanently delete a task entity from its workspace.",
    "add_checklist_item": "Add an item to a task checklist. The item starts unchecked.",
    "edit_checklist_item": "Change checklist item text while keeping its checked state.",
    "toggle_checklist_item": "Check or uncheck one checklist item.",
    "remove_checklist_item": "Remove one item from a task checklist.",
    "list_calendars": "List calendars in a workspace.",
    "create_calendar": "Create a calendar in a workspace.",
    "list_events": "List calendar events overlapping a date-time window. End is exclusive.",
    "get_event": "Get an event by ID after confirming it belongs to the workspace.",
    "create_event": "Create a calendar event, optionally recurring, with attendees. Timestamps must include a timezone.",
    "update_event": "Edit event time, title, or color. For recurring series, choose this_only, this_and_future, or all.",
    "delete_event": "Delete an event; recurring events can delete one occurrence, this and future, or the whole series.",
}


def _schema(name: str) -> dict:
    model = TOOL_MODELS[name]
    return model.model_json_schema() if model else {"type": "object", "properties": {}}


def _task(card: BoardCard, entity: Entity) -> dict:
    return {
        "id": str(entity.id), "board_id": str(card.board_id), "column_id": str(card.column_id),
        "position": card.position, "title": entity.title, "description": entity.content,
        "properties": entity.properties, "created_at": entity.created_at.isoformat(),
        "updated_at": entity.updated_at.isoformat(),
    }


def _event(response: Event | EventOccurrence) -> dict:
    result = EventResponse.model_validate(response).model_dump(mode="json")
    result["occurrence_start"] = response.start_at.isoformat() if response.recurrence else None
    return result


async def _board(db, user_id: uuid.UUID, workspace_id: uuid.UUID, board_id: uuid.UUID):
    try:
        await assert_workspace_member(db, workspace_id, user_id)
    except NotAWorkspaceMemberError as exc:
        raise ToolError("Workspace not found.") from exc
    board = await get_board(db, workspace_id, board_id)
    if board is None:
        raise ToolError("Board not found.")
    return board


async def _board_task(db, board, task_id: uuid.UUID):
    card = await get_board_card(db, board.id, task_id)
    entity = await get_entity(db, board.workspace_id, task_id)
    if card is None or entity is None or entity.type != EntityType.TASK:
        raise ToolError("Task not found on this board.")
    return card, entity


@asynccontextmanager
async def _tool_db(db: AsyncSession | None):
    if db is None:
        async with async_session() as session:
            async with session.begin():
                yield session
    else:
        async with db.begin():
            yield db


async def call_tool(name: str, arguments: dict, user: User, db: AsyncSession | None = None) -> Any:
    if name not in TOOL_MODELS:
        raise ToolError("Unknown tool.")
    try:
        model = TOOL_MODELS[name]
        args = model.model_validate(arguments) if model else None
    except ValidationError as exc:
        raise ToolError(str(exc)) from exc

    async with _tool_db(db) as db:
            if name == "list_workspaces":
                return [{"id": str(workspace.id), "name": workspace.name} for workspace, _ in await list_my_workspaces(db, user.id)]
            if name == "list_boards":
                try:
                    await assert_workspace_member(db, args.workspace_id, user.id)
                except NotAWorkspaceMemberError as exc:
                    raise ToolError("Workspace not found.") from exc
                boards = await list_boards(db, args.workspace_id)
                return [{"id": str(board.id), "title": board.title,
                         "columns": [{"id": str(col.id), "title": col.title, "position": col.position}
                                     for col in await list_board_columns(db, board.id)]} for board in boards]

            if name in {"list_calendars", "create_calendar", "list_events", "create_event", "get_event", "update_event", "delete_event"}:
                try:
                    await assert_workspace_member(db, args.workspace_id, user.id)
                except NotAWorkspaceMemberError as exc:
                    raise ToolError("Workspace not found.") from exc
                if name == "list_calendars":
                    return [{"id": str(item.id), "workspace_id": str(item.workspace_id),
                             "name": item.name, "color": item.color}
                            for item in await list_calendars(db, args.workspace_id)]
                if name == "create_calendar":
                    calendar = await create_calendar(db, args.workspace_id,
                        CalendarCreateRequest(name=args.name, color=args.color))
                    return {"id": str(calendar.id), "workspace_id": str(calendar.workspace_id),
                            "name": calendar.name, "color": calendar.color}
                if name == "list_events":
                    if args.end <= args.start:
                        raise ToolError("end must be after start.")
                    return [_event(item) for item in await list_events_in_range(
                        db, args.workspace_id, args.start, args.end)]
                if name == "create_event":
                    calendar = await get_calendar(db, args.calendar_id)
                    if calendar is None or calendar.workspace_id != args.workspace_id:
                        raise ToolError("Calendar not found in this workspace.")
                    event_data = EventCreateRequest.model_validate(args.model_dump(exclude={"workspace_id", "calendar_id"}))
                    event = await create_event(db, calendar.id, event_data)
                    return _event(event)
                event = await get_event_or_none(db, args.event_id)
                if event is None:
                    raise ToolError("Event not found.")
                calendar = await get_calendar(db, event.calendar_id)
                if calendar is None or calendar.workspace_id != args.workspace_id:
                    raise ToolError("Event not found in this workspace.")
                if name == "get_event":
                    return _event(event)
                if name == "update_event":
                    update_data = EventUpdateRequest.model_validate(args.model_dump(exclude={"workspace_id", "event_id"}))
                    updated = await update_event(db, event, update_data)
                    return _event(updated)
                if args.mode is None:
                    await delete_event(db, event)
                else:
                    from ember.services.events import DeleteMode, bulk_delete_recurring_event
                    try:
                        mode = DeleteMode(args.mode)
                    except ValueError as exc:
                        raise ToolError("mode must be this_only or this_and_future.") from exc
                    await bulk_delete_recurring_event(db, event.id, mode, args.occurrence_start)
                return {"deleted": True, "event_id": str(args.event_id)}

            board = await _board(db, user.id, args.workspace_id, args.board_id)
            if name == "list_tasks":
                rows = [(card, entity) for card, entity in await list_board_cards(db, board.id)
                        if entity.type == EntityType.TASK and
                        (args.column_id is None or card.column_id == args.column_id) and
                        (args.completed is None or bool(entity.properties.get("completed")) == args.completed)]
                rows.sort(key=lambda row: (row[0].column_id.hex, row[0].position))
                return {"tasks": [_task(card, entity) for card, entity in rows[args.offset:args.offset + args.limit]],
                        "total": len(rows), "offset": args.offset, "limit": args.limit}
            if name == "create_task":
                column = await get_board_column(db, board.id, args.column_id)
                if column is None:
                    raise ToolError("Column not found on this board.")
                entity = await create_entity(db, board.workspace_id, user.id, EntityCreateRequest(
                    type=EntityType.TASK, title=args.title, content=args.description,
                    properties={"status": column.status_key or column.title, "due_date": args.due_date,
                                "urgent": args.urgent, "important": args.important, "completed": False},
                ))
                card = await add_entity_to_board(db, board, entity, column.id)
                await db.refresh(entity)
                await db.refresh(card)
                return _task(card, entity)

            if name == "add_task_to_board":
                entity = await get_entity(db, board.workspace_id, args.task_id)
                column = await get_board_column(db, board.id, args.column_id)
                if entity is None or entity.type != EntityType.TASK or column is None:
                    raise ToolError("Task or column not found in this workspace and board.")
                if await get_board_card(db, board.id, entity.id):
                    raise ToolError("Task is already on this board.")
                card = await add_entity_to_board(db, board, entity, column.id)
                entity = await update_entity(db, entity, EntityUpdateRequest(
                    properties={**entity.properties, "status": column.status_key or column.title}))
                return _task(card, entity)

            card, entity = await _board_task(db, board, args.task_id)
            if name == "get_task":
                return _task(card, entity)
            if name == "update_task":
                changes = args.model_dump(exclude_unset=True)
                props = dict(entity.properties)
                for field in ("due_date", "urgent", "important", "recurrence", "labels", "assignees", "checklist"):
                    if field in changes:
                        props[field] = changes[field]
                entity_changes = {}
                if "title" in changes:
                    entity_changes["title"] = changes["title"]
                if "description" in changes:
                    entity_changes["content"] = changes["description"]
                if any(field in changes for field in ("due_date", "urgent", "important", "recurrence", "labels", "assignees", "checklist")):
                    entity_changes["properties"] = props
                entity = await update_entity(
                    db, entity, EntityUpdateRequest.model_validate(entity_changes))
                return _task(card, entity)
            if name in {"add_checklist_item", "edit_checklist_item", "toggle_checklist_item", "remove_checklist_item"}:
                raw = entity.properties.get("checklist", [])
                checklist = [
                    {"id": item["id"], "text": item["text"], "done": item.get("done") is True}
                    for item in raw
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("text"), str)
                ] if isinstance(raw, list) else []
                if name == "add_checklist_item":
                    item_id = str(uuid.uuid4())
                    checklist.append({"id": item_id, "text": args.text.strip(), "done": False})
                else:
                    item_id = args.item_id
                    found = False
                    for item in checklist:
                        if item["id"] == item_id:
                            found = True
                            if name == "edit_checklist_item":
                                item["text"] = args.text.strip()
                            elif name == "toggle_checklist_item":
                                item["done"] = args.done
                    if not found:
                        raise ToolError("Checklist item not found on this task.")
                    if name == "remove_checklist_item":
                        checklist = [item for item in checklist if item["id"] != item_id]
                entity = await update_entity(db, entity, EntityUpdateRequest(
                    properties={**entity.properties, "checklist": checklist}))
                return {"task_id": str(entity.id), "checklist": checklist,
                        "item": next((item for item in checklist if item["id"] == item_id), None)}
            if name == "move_task":
                column = await get_board_column(db, board.id, args.column_id)
                if column is None:
                    raise ToolError("Column not found on this board.")
                await move_board_card(db, card, column.id, args.position)
                entity = await update_entity(db, entity, EntityUpdateRequest(
                    properties={**entity.properties, "status": column.status_key or column.title}))
                return _task(card, entity)
            if name == "complete_task":
                now = datetime.now(timezone.utc).isoformat()
                props = {**entity.properties, "completed": args.completed,
                         "completed_at": now if args.completed else "",
                         "closed": args.completed and entity.properties.get("recurrence") != "daily",
                         "closed_at": now if args.completed and entity.properties.get("recurrence") != "daily" else ""}
                entity = await update_entity(db, entity, EntityUpdateRequest(properties=props))
                return _task(card, entity)
            if name == "remove_task_from_board":
                await db.execute(delete(BoardCard).where(BoardCard.board_id == board.id, BoardCard.entity_id == entity.id))
                return {"removed": True, "task_id": str(entity.id)}
            if name == "delete_task":
                await delete_entity(db, entity)
                return {"deleted": True, "task_id": str(entity.id)}
    raise ToolError("Unknown tool.")


async def handle_message(message: Any, user: User, db: AsyncSession | None = None) -> dict | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    request_id = message.get("id")
    if request_id is None:
        return None
    method = message.get("method")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
            "serverInfo": {"name": "ember-boards", "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
            {"name": name, "description": DESCRIPTIONS[name], "inputSchema": _schema(name),
             "annotations": {
                 "readOnlyHint": name in {"list_workspaces", "list_boards", "list_tasks", "get_task", "list_calendars", "list_events", "get_event"},
                 "destructiveHint": name in {"delete_task", "delete_event"},
             }}
            for name in TOOL_MODELS]}}
    if method == "tools/call":
        params = message.get("params") or {}
        if not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}
        try:
            result = await call_tool(params.get("name"), params.get("arguments", {}), user, db)
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}}
        except ToolError as exc:
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text", "text": str(exc)}], "isError": True}}
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}


@router.api_route("/api/mcp", methods=["GET", "POST", "DELETE"])
async def mcp_http(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    authorization = request.headers.get("authorization", "")
    metadata_url = env["MCP_PUBLIC_URL"].removesuffix("/api/mcp") + "/.well-known/oauth-protected-resource"
    challenge = f'Bearer resource_metadata="{metadata_url}", scope="boards:read boards:write calendar:read calendar:write"' if env["MCP_PUBLIC_URL"] else "Bearer"
    if not authorization.startswith("Bearer "):
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers={"WWW-Authenticate": challenge})
    user = await user_for_mcp_token(db, authorization[7:])
    scope = "boards:read boards:write calendar:read calendar:write" if user else ""
    if user is None and env["MCP_PUBLIC_URL"]:
        principal = await user_for_oauth_access(db, authorization[7:])
        if principal:
            user, scope = principal
    await db.commit()
    if user is None:
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers={"WWW-Authenticate": challenge})
    try:
        message = await request.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if isinstance(message, dict) and message.get("method") == "tools/call":
        tool_name = (message.get("params") or {}).get("name") if isinstance(message.get("params"), dict) else None
        read_tools = {"list_workspaces", "list_boards", "list_tasks", "get_task", "list_calendars", "list_events", "get_event"}
        scopes = set(scope.split())
        if tool_name in {"list_calendars", "list_events", "get_event"}:
            required = "calendar:read"
        elif tool_name in {"create_calendar", "create_event", "update_event", "delete_event"}:
            required = "calendar:write"
        elif tool_name in read_tools:
            required = "boards:read"
        else:
            required = "boards:write"
        if required not in scopes:
            return JSONResponse({"error": "insufficient_scope"}, status_code=403,
                                headers={"WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{required}"'})
    response = await handle_message(message, user, db)
    if response is None:
        return Response(status_code=202)
    return JSONResponse(response)


async def stdio_main() -> None:
    token = os.environ.get("EMBER_MCP_TOKEN", "")
    if not token:
        print("EMBER_MCP_TOKEN is required", file=sys.stderr)
        raise SystemExit(1)
    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            message = json.loads(line)
            async with async_session() as db:
                user = await user_for_mcp_token(db, token)
            if user is None:
                print("Invalid or revoked EMBER_MCP_TOKEN", file=sys.stderr)
                raise SystemExit(1)
            response = await handle_message(message, user)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(stdio_main())
