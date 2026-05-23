# misaka-backend-kit

Shared FastAPI building blocks for the *inator3000 family.

## Install

```toml
# pyproject.toml of a sister project
[project]
dependencies = [
  "misaka-backend-kit @ git+https://gitea.misaka.ai/asuka/backend-kit.git",
]
```

## Quick wiring

```python
# backend/app.py
from fastapi import FastAPI
from misaka_backend_kit import (
    SecurityConfig, create_auth_router, make_get_current_user,
    make_version_router, ensure_first_invite,
)
from pydantic import BaseModel
from db.models import User, InviteCode
from db.session import async_session  # your project's sessionmaker

import os

SEC = SecurityConfig(secret=os.environ.get("JWT_SECRET", "dev-secret-change-me"))

async def get_db():
    async with async_session() as s:
        yield s

get_current_user = make_get_current_user(User, get_db, SEC)


class UpdateMeIn(BaseModel):
    avatar_url: str | None = None
    locale: str | None = None
    email: str | None = None


def user_out(u: User) -> dict:
    return {
        "id": u.id, "username": u.username, "email": u.email,
        "avatar_url": u.avatar_url, "locale": u.locale, "is_admin": u.is_admin,
    }


def apply_update(u: User, payload: UpdateMeIn) -> None:
    if payload.avatar_url is not None: u.avatar_url = payload.avatar_url
    if payload.locale     is not None: u.locale = payload.locale
    if payload.email      is not None: u.email = payload.email


app = FastAPI()
app.include_router(make_version_router(app_version="0.1.0"))
app.include_router(create_auth_router(AuthConfig(
    user_model=User, get_db=get_db, get_current_user=get_current_user,
    security=SEC, user_out_fn=user_out,
    update_me_schema=UpdateMeIn, apply_update_fn=apply_update,
    invite_model=InviteCode,
)))


@app.on_event("startup")
async def _seed_invite():
    async with async_session() as s:
        await ensure_first_invite(s, InviteCode)
```

That's the whole auth surface. Project code only declares its
`User`/`InviteCode` SQLAlchemy classes and the small `UpdateMeIn`
schema; everything else lives here.

## What's in the kit

| Symbol                  | Purpose                                                      |
|-------------------------|--------------------------------------------------------------|
| `SecurityConfig`        | dataclass for JWT secret + TTLs                              |
| `hash_password` / `verify_password` | bcrypt wrappers                                    |
| `make_access_token` / `make_refresh_token` / `decode_token` | JWT helpers     |
| `make_get_current_user` | builds the standard Bearer auth dependency for your project  |
| `create_auth_router`    | factory for /register, /login, /refresh, /me, PATCH /me     |
| `make_version_router`   | `/version` endpoint                                          |
| `get_git_info`          | low-level VersionInfo dataclass                              |
| `ensure_first_invite`   | bootstrap helper — random invite printed to stdout on startup |

## Requirements on your User / InviteCode models

`User` must expose:
- `id: int` (primary key)
- `username: str` (unique)
- `password_hash: str`
- optional: `email`, anything you list in `extra_register_fields`

`InviteCode` must expose:
- `code: str`
- `used_at: datetime | None`
- `used_by_user_id: int | None`
