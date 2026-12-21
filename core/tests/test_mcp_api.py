import json
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

from httpx import AsyncClient
from ember.config import env


async def _rpc(client: AsyncClient, token: str, method: str, params: dict | None = None) -> dict:
    response = await client.post(
        "/api/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200
    return response.json()["result"]


async def _tool(client: AsyncClient, token: str, name: str, arguments: dict) -> dict | list:
    result = await _rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert result.get("isError") is not True, result
    return json.loads(result["content"][0]["text"])


async def test_mcp_board_task_lifecycle_and_revocation(client: AsyncClient) -> None:
    signup = await client.post("/api/auth/signup", json={
        "email": "mcp@example.com", "password": "correct horse battery", "display_name": "MCP User",
    })
    access = signup.json()["access_token"]
    auth = {"Authorization": f"Bearer {access}"}
    workspace = (await client.post("/api/workspaces", headers=auth, json={"name": "Home"})).json()
    workspace_id = workspace["id"]
    board = (await client.post(f"/api/workspaces/{workspace_id}/boards", headers=auth,
                               json={"title": "Today"})).json()
    board_id = board["id"]
    backlog, doing, _ = board["columns"]
    created_token = (await client.post("/api/mcp/tokens", headers=auth,
                                       json={"name": "Test client"})).json()
    token = created_token["token"]

    assert (await client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1,
                                                  "method": "tools/list"})).status_code == 401
    initialized = await _rpc(client, token, "initialize")
    assert initialized["capabilities"] == {"tools": {}}
    workspaces = await _tool(client, token, "list_workspaces", {})
    assert workspaces[0]["id"] == workspace_id
    boards = await _tool(client, token, "list_boards", {"workspace_id": workspace_id})
    assert boards[0]["id"] == board_id

    calendar = (await client.post(f"/api/workspaces/{workspace_id}/calendars", headers=auth,
                                  json={"name": "Personal"})).json()
    calendars = await _tool(client, token, "list_calendars", {"workspace_id": workspace_id})
    assert calendars[0]["id"] == calendar["id"]
    event_args = {
        "workspace_id": workspace_id, "calendar_id": calendar["id"],
        "title": "Doctor", "start_at": "2026-12-22T10:00:00-03:00",
        "end_at": "2026-12-22T11:00:00-03:00", "all_day": False,
    }
    event = await _tool(client, token, "create_event", event_args)
    event_id = event["id"]
    events = await _tool(client, token, "list_events", {
        "workspace_id": workspace_id, "start": "2026-12-22T00:00:00-03:00",
        "end": "2026-12-23T00:00:00-03:00",
    })
    assert any(item["id"] == event_id for item in events)
    updated_event = await _tool(client, token, "update_event", {
        "workspace_id": workspace_id, "event_id": event_id,
        "start_at": "2026-12-22T11:00:00-03:00", "end_at": "2026-12-22T12:00:00-03:00",
        "title": "Doctor appointment",
    })
    assert updated_event["title"] == "Doctor appointment"
    deleted_event = await _tool(client, token, "delete_event", {
        "workspace_id": workspace_id, "event_id": event_id,
    })
    assert deleted_event["deleted"] is True

    identifiers = {"workspace_id": workspace_id, "board_id": board_id}
    task = await _tool(client, token, "create_task", {
        **identifiers, "column_id": backlog["id"], "title": "Pay bill", "due_date": "2026-12-21",
    })
    task_id = task["id"]
    listed = await _tool(client, token, "list_tasks", identifiers)
    assert listed["tasks"][0]["id"] == task_id
    updated = await _tool(client, token, "update_task", {
        **identifiers, "task_id": task_id, "description": "Electricity",
    })
    assert updated["description"] == "Electricity"
    checklist_item = await _tool(client, token, "add_checklist_item", {
        **identifiers, "task_id": task_id, "text": "Call provider",
    })
    item_id = checklist_item["item"]["id"]
    renamed_item = await _tool(client, token, "edit_checklist_item", {
        **identifiers, "task_id": task_id, "item_id": item_id, "text": "Call electricity provider",
    })
    assert renamed_item["item"]["text"] == "Call electricity provider"
    checked_item = await _tool(client, token, "toggle_checklist_item", {
        **identifiers, "task_id": task_id, "item_id": item_id, "done": True,
    })
    assert checked_item["item"]["done"] is True
    unchecked_item = await _tool(client, token, "toggle_checklist_item", {
        **identifiers, "task_id": task_id, "item_id": item_id, "done": False,
    })
    assert unchecked_item["item"]["done"] is False
    removed_item = await _tool(client, token, "remove_checklist_item", {
        **identifiers, "task_id": task_id, "item_id": item_id,
    })
    assert removed_item["item"] is None
    moved = await _tool(client, token, "move_task", {
        **identifiers, "task_id": task_id, "column_id": doing["id"], "position": 0,
    })
    assert moved["column_id"] == doing["id"]
    completed = await _tool(client, token, "complete_task", {
        **identifiers, "task_id": task_id, "completed": True,
    })
    assert completed["properties"]["completed"] is True
    reopened = await _tool(client, token, "complete_task", {
        **identifiers, "task_id": task_id, "completed": False,
    })
    assert reopened["properties"]["completed"] is False

    removed = await _tool(client, token, "remove_task_from_board", {
        **identifiers, "task_id": task_id,
    })
    assert removed["removed"] is True
    assert (await _tool(client, token, "list_tasks", identifiers))["total"] == 0
    added = await _tool(client, token, "add_task_to_board", {
        **identifiers, "task_id": task_id, "column_id": backlog["id"],
    })
    assert added["id"] == task_id
    deleted = await _tool(client, token, "delete_task", {**identifiers, "task_id": task_id})
    assert deleted["deleted"] is True
    assert (await _tool(client, token, "list_tasks", identifiers))["total"] == 0

    await client.delete(f"/api/mcp/tokens/{created_token['id']}", headers=auth)
    response = await client.post("/api/mcp", headers={"Authorization": f"Bearer {token}"},
                                 json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401


async def test_mcp_oauth_pkce_and_refresh(client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setitem(env, "MCP_PUBLIC_URL", "https://test/api/mcp")
    signup = await client.post("/api/auth/signup", json={
        "email": "oauth@example.com", "password": "correct horse battery", "display_name": "OAuth User",
    })
    access = signup.json()["access_token"]
    workspace = (await client.post("/api/workspaces", headers={"Authorization": f"Bearer {access}"},
                                   json={"name": "Home"})).json()
    discovery = await client.get("/.well-known/oauth-protected-resource/api/mcp")
    assert discovery.json()["resource"] == "https://test/api/mcp"
    metadata = await client.get("/.well-known/oauth-authorization-server")
    assert metadata.json()["code_challenge_methods_supported"] == ["S256"]

    registration = await client.post("/api/oauth/register", json={
        "client_name": "Chat client", "redirect_uris": ["https://chatgpt.com/connector/oauth/test"],
    })
    assert registration.status_code == 201
    client_id = registration.json()["client_id"]
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {"client_id": client_id, "redirect_uri": "https://chatgpt.com/connector/oauth/test",
              "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256",
              "resource": "https://test/api/mcp", "scope": "boards:read boards:write calendar:read calendar:write", "state": "opaque"}
    authorize = await client.get("/api/oauth/authorize", params=params)
    assert authorize.status_code == 200
    assert "Chat client" in authorize.text
    approval = await client.post("/api/oauth/authorize", data={
        **params, "email": "oauth@example.com", "password": "correct horse battery", "decision": "approve",
    }, follow_redirects=False)
    assert approval.status_code == 303
    code = parse_qs(urlsplit(approval.headers["location"]).query)["code"][0]
    wrong_verifier = await client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "code_verifier": "wrong", "redirect_uri": params["redirect_uri"], "resource": params["resource"],
    })
    assert wrong_verifier.status_code == 400
    exchange = await client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "code_verifier": verifier, "redirect_uri": params["redirect_uri"], "resource": params["resource"],
    })
    assert exchange.status_code == 200
    oauth_access = exchange.json()["access_token"]
    assert (await _tool(client, oauth_access, "list_workspaces", {}))[0]["id"] == workspace["id"]
    replay = await client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "code_verifier": verifier, "redirect_uri": params["redirect_uri"], "resource": params["resource"],
    })
    assert replay.status_code == 400
    renewed = await client.post("/api/oauth/token", data={
        "grant_type": "refresh_token", "client_id": client_id,
        "refresh_token": exchange.json()["refresh_token"], "resource": params["resource"],
    })
    assert renewed.status_code == 200
    assert (await _tool(client, renewed.json()["access_token"], "list_workspaces", {}))[0]["id"] == workspace["id"]
    old_access = await client.post("/api/mcp", headers={"Authorization": f"Bearer {oauth_access}"},
                                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert old_access.status_code == 401
