"""OAuth 2.1 authorization-code + PKCE for remote MCP clients."""

import base64
import hashlib
import html
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ember.config import env
from ember.db import get_db
from ember.models import McpOAuthClient, McpOAuthCode, McpOAuthGrant, User
from ember.security import verify_password, verify_password_timing_safe_dummy

router = APIRouter(tags=["MCP OAuth"])
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")


def _resource() -> str:
    value = env["MCP_PUBLIC_URL"].rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme not in {"https", "http"} or not parsed.netloc or
            parsed.path != "/api/mcp" or parsed.query or parsed.fragment or
            parsed.username or parsed.password):
        raise HTTPException(status_code=503, detail="MCP_PUBLIC_URL must be a public /api/mcp URL.")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "test"}:
        raise HTTPException(status_code=503, detail="MCP OAuth requires HTTPS.")
    return value


def _issuer() -> str:
    parsed = urlsplit(_resource())
    return f"{parsed.scheme}://{parsed.netloc}"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RegisterClient(BaseModel):
    client_name: str = Field(default="MCP client", min_length=1, max_length=120)
    redirect_uris: list[str] = Field(min_length=1, max_length=10)
    token_endpoint_auth_method: str = "none"


def _valid_redirect(uri: str) -> bool:
    parsed = urlsplit(uri)
    return (not parsed.fragment and not parsed.username and not parsed.password and
            ((parsed.scheme == "https" and bool(parsed.netloc)) or
             (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"})))


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/api/mcp")
async def protected_resource_metadata() -> dict:
    return {"resource": _resource(), "authorization_servers": [_issuer()],
            "scopes_supported": ["boards:read", "boards:write", "calendar:read", "calendar:write"]}


@router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata() -> dict:
    issuer = _issuer()
    return {"issuer": issuer, "authorization_endpoint": issuer + "/api/oauth/authorize",
            "token_endpoint": issuer + "/api/oauth/token",
            "registration_endpoint": issuer + "/api/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["boards:read", "boards:write", "calendar:read", "calendar:write", "offline_access"]}


@router.post("/api/oauth/register", status_code=201)
async def register_client(data: RegisterClient, db: AsyncSession = Depends(get_db)) -> dict:
    _resource()
    if data.token_endpoint_auth_method != "none" or any(not _valid_redirect(uri) for uri in data.redirect_uris):
        raise HTTPException(status_code=400, detail="Invalid public client or redirect URI.")
    client = McpOAuthClient(name=data.client_name.strip(), redirect_uris=json.dumps(data.redirect_uris))
    db.add(client)
    await db.flush()
    return {"client_id": str(client.id), "client_name": client.name,
            "redirect_uris": data.redirect_uris, "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}


async def _authorization_request(db: AsyncSession, params: dict) -> tuple[McpOAuthClient, str, str, str, str]:
    try:
        client_id = uuid.UUID(str(params.get("client_id", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid client_id.") from exc
    client = await db.get(McpOAuthClient, client_id)
    redirect_uri = str(params.get("redirect_uri", ""))
    challenge = str(params.get("code_challenge", ""))
    resource = str(params.get("resource", ""))
    scope = str(params.get("scope", "boards:read boards:write calendar:read calendar:write"))
    if (client is None or redirect_uri not in json.loads(client.redirect_uris) or
            params.get("response_type") != "code" or params.get("code_challenge_method") != "S256" or
            not _CHALLENGE.fullmatch(challenge) or resource != _resource() or
            not set(scope.split()).issubset({"boards:read", "boards:write", "calendar:read", "calendar:write", "offline_access"}) or
            not set(scope.split()).intersection({"boards:read", "calendar:read"})):
        raise HTTPException(status_code=400, detail="Invalid OAuth authorization request.")
    return client, redirect_uri, challenge, resource, scope


@router.get("/api/oauth/authorize")
async def authorize_start(request: Request, db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    params = dict(request.query_params)
    client, redirect_uri, _, _, _ = await _authorization_request(db, params)
    hidden = "".join(f'<input type="hidden" name="{html.escape(key, quote=True)}" value="{html.escape(value, quote=True)}">'
                     for key, value in params.items())
    document = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Ember</title><main style="font:16px system-ui;max-width:440px;margin:10vh auto;padding:24px">
<h1>Connect to Ember</h1><p><strong>{html.escape(client.name)}</strong> requests access to your boards and tasks.</p>
<p>After approval, Ember will return you to <strong>{html.escape(urlsplit(redirect_uri).netloc)}</strong>.</p>
<form method="post" action="/api/oauth/authorize">{hidden}
<label>Email<br><input type="email" name="email" required autocomplete="username" style="width:100%;padding:8px"></label><br><br>
<label>Password<br><input type="password" name="password" required autocomplete="current-password" style="width:100%;padding:8px"></label><br><br>
<button type="submit" name="decision" value="approve">Connect</button>
<button type="submit" name="decision" value="deny">Cancel</button></form></main></html>"""
    return HTMLResponse(document, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


@router.post("/api/oauth/authorize")
async def authorize_finish(request: Request, db: AsyncSession = Depends(get_db)) -> RedirectResponse:
    form = await request.form()
    params = {str(key): str(value) for key, value in form.items()}
    client, redirect_uri, challenge, resource, scope = await _authorization_request(db, params)
    if params.get("decision") != "approve":
        query = {"error": "access_denied", "iss": _issuer()}
        if params.get("state"):
            query["state"] = params["state"]
        delimiter = "&" if urlsplit(redirect_uri).query else "?"
        return RedirectResponse(redirect_uri + delimiter + urlencode(query), status_code=303)
    email = params.get("email", "").strip().lower()
    password = params.get("password", "")
    user = (await db.execute(select(User).where(User.email == email)
                             .options(selectinload(User.credential)))).scalar_one_or_none()
    if user is None or user.credential is None:
        verify_password_timing_safe_dummy(password)
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if not verify_password(user.credential.password_hash, password):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    code = secrets.token_urlsafe(32)
    db.add(McpOAuthCode(code_hash=_hash(code), client_id=client.id, user_id=user.id,
                        redirect_uri=redirect_uri, code_challenge=challenge,
                        resource=resource, scope=scope, expires_at=_now() + timedelta(minutes=5)))
    await db.flush()
    query = {"code": code, "iss": _issuer()}
    if params.get("state"):
        query["state"] = str(params["state"])
    delimiter = "&" if urlsplit(redirect_uri).query else "?"
    return RedirectResponse(redirect_uri + delimiter + urlencode(query), status_code=303,
                            headers={"Cache-Control": "no-store"})


def _token_error(description: str) -> JSONResponse:
    return JSONResponse({"error": "invalid_grant", "error_description": description}, status_code=400,
                        headers={"Cache-Control": "no-store"})


def _token_response(access: str, refresh: str, scope: str) -> JSONResponse:
    return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": 900,
                         "refresh_token": refresh, "scope": scope},
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/api/oauth/token")
async def exchange_token(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    form = await request.form()
    grant_type = str(form.get("grant_type", ""))
    try:
        client_id = uuid.UUID(str(form.get("client_id", "")))
    except ValueError:
        return _token_error("Unknown client.")
    client = await db.get(McpOAuthClient, client_id)
    resource = str(form.get("resource", ""))
    if client is None or resource != _resource():
        return _token_error("Invalid client or resource.")

    now = _now()
    if grant_type == "authorization_code":
        code_hash = _hash(str(form.get("code", "")))
        code = (await db.execute(select(McpOAuthCode).where(McpOAuthCode.code_hash == code_hash)
                                 .with_for_update())).scalar_one_or_none()
        verifier = str(form.get("code_verifier", ""))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if (code is None or code.used_at is not None or code.expires_at <= now or
                code.client_id != client.id or code.resource != resource or
                code.redirect_uri != str(form.get("redirect_uri", "")) or
                not secrets.compare_digest(challenge, code.code_challenge)):
            return _token_error("Invalid or expired authorization code.")
        code.used_at = now
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.add(McpOAuthGrant(access_hash=_hash(access), refresh_hash=_hash(refresh),
                             client_id=client.id, user_id=code.user_id, resource=resource, scope=code.scope,
                             access_expires_at=now + timedelta(minutes=15),
                             refresh_expires_at=now + timedelta(days=30)))
        await db.flush()
        return _token_response(access, refresh, code.scope)

    if grant_type == "refresh_token":
        refresh_hash = _hash(str(form.get("refresh_token", "")))
        grant = (await db.execute(select(McpOAuthGrant).where(McpOAuthGrant.refresh_hash == refresh_hash)
                                  .with_for_update())).scalar_one_or_none()
        if (grant is None or grant.revoked_at is not None or grant.refresh_expires_at <= now or
                grant.client_id != client.id or grant.resource != resource):
            return _token_error("Invalid or expired refresh token.")
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        grant.access_hash = _hash(access)
        grant.refresh_hash = _hash(refresh)
        grant.access_expires_at = now + timedelta(minutes=15)
        await db.flush()
        return _token_response(access, refresh, grant.scope)
    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


async def user_for_oauth_access(db: AsyncSession, raw_token: str) -> tuple[User, str] | None:
    if len(raw_token) > 200:
        return None
    grant = (await db.execute(select(McpOAuthGrant).where(
        McpOAuthGrant.access_hash == _hash(raw_token), McpOAuthGrant.revoked_at.is_(None),
        McpOAuthGrant.access_expires_at > _now(), McpOAuthGrant.resource == _resource(),
    ))).scalar_one_or_none()
    if grant is None:
        return None
    user = await db.get(User, grant.user_id)
    return (user, grant.scope) if user else None
