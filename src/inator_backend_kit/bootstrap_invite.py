"""Print the bootstrap invite of an install, for its operator.

``ensure_first_invite`` no longer prints the code at startup: container logs
are kept, shipped and shared, and the code is the only credential an empty
install has. The operator reads it from the database instead, in the app
container, where ``DATABASE_URL`` is already set, with the interpreter that
runs the app (the startup log line names it)::

    docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.bootstrap_invite

The code goes to stdout alone (scriptable); its expiry goes to stderr. Exit
status 1 means no bootstrap invite can be redeemed: someone already
registered with it, or it expired or was revoked unused, in which case the
next start of the app seeds a fresh one. ``--database-url`` and ``--table``
(default ``invite_codes``) cover an app that names them differently.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import MetaData, Table, select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from .database import asyncpg_connect_options
from .datetimes import as_utc, is_expired

DEFAULT_INVITE_TABLE = "invite_codes"
MODULE_COMMAND = "python -m inator_backend_kit.bootstrap_invite"


def operator_command() -> str:
    """This command, run by the current process's interpreter.

    An app image keeps the kit in a venv that is not on ``PATH``, and
    ``docker compose exec`` skips the image's entrypoint, so a bare
    ``python`` there cannot import the kit. The interpreter running the app
    can, wherever it lives.
    """
    if not sys.executable:
        return MODULE_COMMAND
    return f"{shlex.quote(sys.executable)} -m inator_backend_kit.bootstrap_invite"


@dataclass(frozen=True)
class BootstrapInvite:
    code: str
    expires_at: datetime | None


async def read_bootstrap_invite(
    database_url: str | URL, *, table: str = DEFAULT_INVITE_TABLE
) -> BootstrapInvite | None:
    """The newest bootstrap invite that can still be redeemed, or None.

    A bootstrap invite has no creator. Redeemable means not used, not revoked
    and not expired; ``revoked_at`` and ``expires_at`` count only where the
    table has them.
    """
    url, connect_args = asyncpg_connect_options(make_url(database_url))
    engine = create_async_engine(url, connect_args=connect_args, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            invites = await connection.run_sync(
                lambda sync: Table(table, MetaData(), autoload_with=sync)
            )
            columns = invites.c
            query = select(invites).where(
                columns.created_by_user_id.is_(None), columns.used_at.is_(None)
            )
            if "revoked_at" in columns:
                query = query.where(columns.revoked_at.is_(None))
            if "created_at" in columns:
                query = query.order_by(columns.created_at.desc())
            rows = (await connection.execute(query)).mappings().all()
    finally:
        await engine.dispose()
    for row in rows:
        expires_at = row.get("expires_at")
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if not is_expired(expires_at):
            return BootstrapInvite(
                code=row["code"],
                expires_at=None if expires_at is None else as_utc(expires_at),
            )
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=operator_command(),
        description="Print the bootstrap invite code of this install.",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", ""),
        help="the app's database URL (default: $DATABASE_URL)",
    )
    parser.add_argument(
        "--table",
        default=DEFAULT_INVITE_TABLE,
        help=f"the invite table (default: {DEFAULT_INVITE_TABLE})",
    )
    arguments = parser.parse_args(argv)
    if not arguments.database_url.strip():
        parser.error("DATABASE_URL is not set: pass --database-url")
    invite = asyncio.run(
        read_bootstrap_invite(arguments.database_url.strip(), table=arguments.table)
    )
    if invite is None:
        print(
            "No bootstrap invite can be redeemed: someone registered with it, or "
            "it expired or was revoked unused. If nobody has registered yet, "
            "restart the app and it seeds a new one.",
            file=sys.stderr,
        )
        return 1
    print(invite.code)
    if invite.expires_at is None:
        print("It never expires.", file=sys.stderr)
    else:
        print(
            f"It expires {invite.expires_at.strftime('%Y-%m-%d %H:%M')} UTC.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
