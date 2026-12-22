"""Accounts from the command line, for an install's operator.

Run in the app container, where the environment the app runs with is set,
with the interpreter that runs the app, naming the application's
``create_auth_bundle(...)`` result as ``<module>:<attribute>``::

    docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.accounts \\
        app.main:auth create --username anna

Commands:

``create --username NAME [--admin]``
    Makes the account the way ``POST /auth/register`` does: the same
    username and password rules, the application's registration hook (its
    personal workspace, for example), and one transaction. It skips the
    registration mode and invites, which are for people, not the operator.
    The first account of an empty install is its admin, as with the
    bootstrap code. It claims the install the same way, so ``BOOTSTRAP_CODE``
    and any bootstrap invite open nothing afterwards. ``--admin`` makes any
    other account an admin too. Where password sign-in is switched off, it is
    refused, as registration is.

``set-password --username NAME [--revoke-api-tokens]``
    Gives the account a new password the way ``POST /auth/password-reset``
    does. That ends every browser session of the account and its push
    subscriptions. Its API tokens keep working unless
    ``--revoke-api-tokens`` says otherwise, or the application always ends
    them with a new password. Any reset code an admin issued is void.

``list``
    One line per account, tab-separated: username, ``admin`` or ``-``, and
    when it was created (UTC), oldest first.

The password is never an argument, because those show in ``ps`` and shell
history. On a terminal it is asked twice with no echo. With
``--password-stdin`` it is read from standard input, and one trailing line
break is dropped, so a script can pipe it in::

    printf '%s\\n' "$password" | docker compose exec -T app ... create --username anna --password-stdin

Nothing secret is printed. Exit statuses:

* 0: done.
* 1: anything else refused it. Password sign-in is off, the account was
  claimed meanwhile, or the auth bundle cannot be found.
* 2: usage, including a password given as an argument.
* 3: ``create``: the username is taken.
* 4: ``set-password``: no account has that username.
* 5: the username or password breaks the rules, or the two entries differ.
* 6: the database cannot be reached.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from importlib import import_module
from typing import Any, NoReturn, TextIO

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ._account_rules import (
    PASSWORD_POLICY_VIOLATION,
    USERNAME_INVALID,
    USERNAME_TAKEN,
    AccountRules,
    username_matches,
)
from .bootstrap import has_users
from .database_errors import is_unique_violation
from .datetimes import as_utc
from .security import PasswordWorkLimiter, hash_password

MODULE_COMMAND = "python -m inator_backend_kit.accounts"

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_USERNAME_TAKEN = 3
EXIT_UNKNOWN_USER = 4
EXIT_RULES = 5
EXIT_DATABASE = 6

USAGE = "usage"
UNKNOWN_USER = "unknown_user"
ADMIN_UNSUPPORTED = "admin_unsupported"
_EXIT_BY_CODE = {
    USAGE: EXIT_USAGE,
    USERNAME_TAKEN: EXIT_USERNAME_TAKEN,
    UNKNOWN_USER: EXIT_UNKNOWN_USER,
    USERNAME_INVALID: EXIT_RULES,
    PASSWORD_POLICY_VIOLATION: EXIT_RULES,
}


class AccountCommandError(RuntimeError):
    """A refusal of the operator command; never carries a password."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.exit_status = _EXIT_BY_CODE.get(code, EXIT_REFUSED)


@dataclass(frozen=True)
class CreatedAccount:
    username: str
    admin: bool


@dataclass(frozen=True)
class AccountRow:
    username: str
    admin: bool
    created_at: datetime | None


def _refusal(exc: HTTPException) -> AccountCommandError:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    return AccountCommandError(
        str(detail.get("code", "refused")), str(detail.get("message", exc.detail))
    )


@dataclass(frozen=True)
class AccountOperator:
    """Makes accounts and sets passwords through an application's auth wiring.

    ``create_auth_bundle`` builds one (``AuthBundle.accounts``) from the
    rules its routes use. ``invite_model`` is there so that the first account
    also closes a bootstrap invite.
    """

    rules: AccountRules
    session_factory: Callable[[], Any]
    invite_model: type | None = None
    password_work_limiter: PasswordWorkLimiter = field(
        default_factory=PasswordWorkLimiter
    )

    async def create(
        self, username: str, password: str, *, admin: bool = False
    ) -> CreatedAccount:
        rules = self.rules
        users = rules.user_model
        try:
            name = rules.username(username)
            rules.check_password(password)
        except HTTPException as exc:
            raise _refusal(exc) from None
        if admin and not hasattr(users, "is_admin"):
            raise AccountCommandError(
                ADMIN_UNSUPPORTED, "This application's accounts have no admin flag"
            )
        async with self.session_factory() as db:
            try:
                await rules.check_password_login(db)
                first = not await has_users(db, users)
                await db.rollback()
                password_hash = await self.password_work_limiter.run(
                    hash_password, password
                )
                user = await rules.insert(
                    db,
                    username=name,
                    password_hash=password_hash,
                    # The first account is the admin wherever accounts have
                    # the flag; with BOOTSTRAP_CODE it also claims the install.
                    admin=admin or (first and hasattr(users, "is_admin")),
                    claims_bootstrap=first and rules.bootstrap is not None,
                )
                if first:
                    await self._close_bootstrap_invites(db, user.id)
                await db.commit()
            except HTTPException as exc:
                await db.rollback()
                raise _refusal(exc) from None
            except IntegrityError as exc:
                await db.rollback()
                if is_unique_violation(exc):
                    raise AccountCommandError(
                        USERNAME_TAKEN, "Username or email already registered"
                    ) from None
                raise
            return CreatedAccount(
                username=name, admin=bool(getattr(user, "is_admin", False))
            )

    async def _close_bootstrap_invites(self, db: AsyncSession, user_id: Any) -> None:
        """Spend every unused bootstrap invite, as redeeming one would."""

        invites = self.invite_model
        if invites is None or not hasattr(invites, "created_by_user_id"):
            return
        await db.execute(
            update(invites)
            .where(invites.created_by_user_id.is_(None), invites.used_at.is_(None))
            .values(used_at=func.now(), used_by_user_id=user_id)
            .execution_options(synchronize_session=False)
        )

    async def set_password(
        self, username: str, password: str, *, revoke_api_tokens: bool = False
    ) -> str:
        """Replace the password; returns the stored username.

        ``revoke_api_tokens`` also deletes the account's API tokens, as the
        same field of a password change does.
        """

        rules = self.rules
        users = rules.user_model
        try:
            rules.check_password(password, "The new password")
        except HTTPException as exc:
            raise _refusal(exc) from None
        async with self.session_factory() as db:
            found = (
                await db.execute(
                    select(users.id, users.username)
                    .where(username_matches(users, username.strip().lower()))
                    .limit(2)
                )
            ).all()
            await db.rollback()
            if len(found) != 1:
                raise AccountCommandError(
                    UNKNOWN_USER,
                    "No account has that username"
                    if not found
                    else "More than one account answers to that username",
                )
            user_id, stored = found[0]
            password_hash = await self.password_work_limiter.run(
                hash_password, password
            )
            values: dict[str, Any] = {"password_hash": password_hash}
            # A reset code issued before is void, as a reset spends it.
            for name in ("password_reset_hash", "password_reset_expires_at"):
                if hasattr(users, name):
                    values[name] = None
            try:
                await db.execute(
                    update(users)
                    .where(users.id == user_id)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
                await rules.end_access_after_new_password(
                    db, user_id, revoke_api_tokens=revoke_api_tokens
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            return stored

    async def list(self) -> list[AccountRow]:
        users = self.rules.user_model
        created = getattr(users, "created_at", None)
        columns = [users.username, getattr(users, "is_admin", None), created]
        order = [created] if created is not None else []
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(
                        *(column for column in columns if column is not None)
                    ).order_by(*order, users.username)
                )
            ).all()
        result = []
        for row in rows:
            values = row._mapping
            when = values.get("created_at") if created is not None else None
            result.append(
                AccountRow(
                    username=values["username"],
                    admin=bool(values.get("is_admin", False)),
                    created_at=as_utc(when) if isinstance(when, datetime) else None,
                )
            )
        return result


def _resolve(target: str) -> AccountOperator:
    module_name, _, attribute_path = target.partition(":")
    if not module_name or not attribute_path:
        raise AccountCommandError(
            "no_auth_bundle",
            f"name the auth bundle as <module>:<attribute>, not {target!r}",
        )
    value: Any = import_module(module_name)
    for attribute in attribute_path.split("."):
        value = getattr(value, attribute)
    if isinstance(value, AccountOperator):
        return value
    operator = getattr(value, "accounts", None)
    if isinstance(operator, AccountOperator):
        return operator
    raise AccountCommandError(
        "no_auth_bundle",
        f"{target} is neither an AccountOperator nor an auth bundle with one; "
        "build it with create_auth_bundle from create_backend_dependencies",
    )


async def _dispose(operator: AccountOperator) -> None:
    engine = getattr(operator.session_factory, "kw", {}).get("bind")
    dispose = getattr(engine, "dispose", None)
    if dispose is not None:
        await dispose()


def _read_password(
    arguments: argparse.Namespace,
    stdin: TextIO,
    ask: Callable[[str], str],
) -> str:
    if arguments.password_stdin:
        value = stdin.read()
        if value.endswith("\r\n"):
            return value[:-2]
        return value[:-1] if value.endswith("\n") else value
    if not stdin.isatty():
        raise AccountCommandError(
            USAGE,
            "no terminal to ask the password on: pipe it in with --password-stdin",
        )
    first = ask("Password: ")
    if ask("Password again: ") != first:
        raise AccountCommandError(PASSWORD_POLICY_VIOLATION, "The two passwords differ")
    return first


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """Refusals go to the caller and never repeat what was typed: a password
    given as an argument (``--password x``, ``--password=x``, a bare word)
    would be echoed back. Options are never abbreviated, so ``--pass=x`` is
    no ``--password-stdin``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise _UsageError(
            f"{self.format_usage()}{self.prog}: error: {_unechoed(message)}"
        )


def _unechoed(message: str) -> str:
    """argparse's ``message`` without any value the caller typed."""

    if message.startswith("the following arguments are required"):
        return message  # names options only
    if message.startswith("argument ") and ": " in message:
        name, _, detail = message.removeprefix("argument ").partition(": ")
        if detail == "expected one argument":
            return message
        return (
            f"argument {name}: not accepted as given (what was typed is not repeated)"
        )
    return (
        "unrecognized arguments (a password is never an argument: it is asked "
        "on the terminal, or piped in with --password-stdin)"
    )


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=MODULE_COMMAND,
        description="Create accounts and set passwords of this install.",
    )
    parser.add_argument(
        "auth", help="<module>:<attribute> of the application's auth bundle"
    )
    commands = parser.add_subparsers(
        dest="command", required=True, parser_class=_Parser
    )
    stdin_help = (
        "read the password from standard input instead of asking on the terminal"
    )
    create = commands.add_parser("create", help="create an account")
    create.add_argument("--username", required=True)
    create.add_argument(
        "--admin", action="store_true", help="make the account an admin"
    )
    create.add_argument("--password-stdin", action="store_true", help=stdin_help)
    set_password = commands.add_parser(
        "set-password", help="give an account a new password"
    )
    set_password.add_argument("--username", required=True)
    set_password.add_argument("--password-stdin", action="store_true", help=stdin_help)
    set_password.add_argument(
        "--revoke-api-tokens",
        action="store_true",
        help="also revoke all API tokens of the account (they keep working otherwise)",
    )
    commands.add_parser("list", help="list the accounts")
    return parser


async def run(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    ask: Callable[[str], str] = getpass.getpass,
) -> int:
    """The command, in a running event loop; returns its exit status."""

    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        arguments = _parser().parse_args(argv)
    except _UsageError as error:
        print(error, file=stderr)
        return EXIT_USAGE
    except SystemExit as exit_:
        # --help
        return EXIT_OK if exit_.code in (0, None) else EXIT_USAGE
    operator: AccountOperator | None = None
    try:
        try:
            operator = _resolve(arguments.auth)
        except (ImportError, AttributeError) as exc:
            raise AccountCommandError(
                "no_auth_bundle", f"cannot load {arguments.auth}: {exc}"
            ) from None
        if arguments.command == "list":
            for row in await operator.list():
                created = (
                    row.created_at.strftime("%Y-%m-%d %H:%M") if row.created_at else "-"
                )
                print(
                    f"{row.username}\t{'admin' if row.admin else '-'}\t{created}",
                    file=stdout,
                )
            return EXIT_OK
        password = _read_password(arguments, stdin, ask)
        if arguments.command == "create":
            made = await operator.create(
                arguments.username, password, admin=arguments.admin
            )
            role = ", an admin" if made.admin else ""
            print(f"Created the account '{made.username}'{role}.", file=stdout)
        else:
            stored = await operator.set_password(
                arguments.username,
                password,
                revoke_api_tokens=arguments.revoke_api_tokens,
            )
            tokens = (
                "its API tokens are revoked"
                if arguments.revoke_api_tokens or operator.rules.revoke_tokens
                else "its API tokens keep working (--revoke-api-tokens ends them)"
            )
            print(
                f"Set a new password for '{stored}'; its sessions are signed out, {tokens}.",
                file=stdout,
            )
        return EXIT_OK
    except AccountCommandError as error:
        print(f"accounts: {error}", file=stderr)
        return error.exit_status
    except (OperationalError, InterfaceError, OSError) as error:
        # The driver's message names the host, never the password.
        reason = type(getattr(error, "orig", None) or error).__name__
        print(f"accounts: the database cannot be reached ({reason})", file=stderr)
        return EXIT_DATABASE
    finally:
        if operator is not None:
            await _dispose(operator)


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run(argv))


if __name__ == "__main__":
    # ``python -m`` runs this file as ``__main__``, a second copy whose
    # ``AccountOperator`` is not the class the application's bundle holds.
    from inator_backend_kit.accounts import main as _package_main

    raise SystemExit(_package_main())
