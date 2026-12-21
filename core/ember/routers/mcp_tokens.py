import hashlib
import secrets
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ember.db import get_db
from ember.dependencies import get_current_user
from ember.models import McpToken, User

router = APIRouter(prefix="/api/mcp/tokens", tags=["MCP"])


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value.strip()


class TokenInfo(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    revoked_at: datetime | None

    model_config = {"from_attributes": True}


class CreatedToken(TokenInfo):
    token: str


async def user_for_mcp_token(db: AsyncSession, raw_token: str) -> User | None:
    if not raw_token.startswith("ember_mcp_") or len(raw_token) > 200:
        return None
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    row = (await db.execute(select(McpToken).where(McpToken.token_hash == token_hash, McpToken.revoked_at.is_(None)))).scalar_one_or_none()
    return await db.get(User, row.user_id) if row else None


@router.post("", status_code=201)
async def create_token(data: TokenCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> CreatedToken:
    raw_token = "ember_mcp_" + secrets.token_urlsafe(32)
    row = McpToken(user_id=user.id, name=data.name.strip(), token_hash=hashlib.sha256(raw_token.encode()).hexdigest())
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return CreatedToken(id=row.id, name=row.name, created_at=row.created_at, revoked_at=None, token=raw_token)


@router.get("")
async def list_tokens(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> list[TokenInfo]:
    rows = (await db.execute(select(McpToken).where(McpToken.user_id == user.id).order_by(McpToken.created_at.desc()))).scalars()
    return [TokenInfo.model_validate(row) for row in rows]


@router.delete("/{token_id}", status_code=204)
async def revoke_token(token_id: uuid.UUID, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> None:
    row = (await db.execute(select(McpToken).where(McpToken.id == token_id, McpToken.user_id == user.id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found.")
    row.revoked_at = datetime.now(timezone.utc)
    await db.flush()
