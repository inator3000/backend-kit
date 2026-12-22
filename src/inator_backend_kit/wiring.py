"""High-level wiring for the common Inator3000 authentication stack."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Awaitable
from typing import Any, Callable, Iterable

from pydantic import BaseModel, Field, create_model

from .password_login import PasswordLoginPolicy
from .auth import (
    AUTH_PROFILE_FIELD_MAX_LENGTHS,
    DEFAULT_INVITE_FAILURE_LIMIT,
    DEFAULT_INVITE_FAILURE_WINDOW_SECONDS,
    AuthConfig,
    BrowserSessionConfig,
    account_rules_for,
    create_auth_router,
)
from ._auth_models import _profile_field_type
from .deps import _require_browser_session_binding, make_get_current_user
from .invites import (
    DEFAULT_INVITE_MAX_UNUSED_PER_USER,
    InvitesConfig,
    create_invites_router,
)
from .ids import EntityIdParser, entity_id_parser_for_model, parse_entity_id
from .security import PasswordWorkLimiter, SecurityConfig, security_config_from_env
from .rate_limit import ClientKeyResolver, SlidingWindowRateLimiter, request_client_host
from .accounts import AccountOperator
from .release_canary import ReleaseCanary
from .admin import AdminConfig, create_admin_router
from .bootstrap import Bootstrap, check_bootstrap_at_startup
from .invite_codes import DEFAULT_INVITE_CODE_PREFIX
from .tokens import (
    TokensConfig,
    create_tokens_router,
    make_api_token_auth,
    make_jwt_or_token_auth,
)
from .api_models import AuthMeCoreOut
from .ids import EntityId
from .workspaces import (
    WorkspaceConfig,
    make_get_current_workspace,
    make_personal_workspace_provisioner,
    make_workspace_me_extra,
)


@dataclass(frozen=True)
class BackendDependencies:
    security: SecurityConfig
    get_db: Callable[..., Any]
    get_jwt_user: Callable[..., Any]
    get_current_user: Callable[..., Any]
    get_api_token_user: Callable[..., Any]
    user_id_parser: EntityIdParser = parse_entity_id
    # The session factory ``get_db`` opens sessions from, for work outside a
    # request such as seeding the release canary. ``None`` when the
    # dependencies were assembled by hand.
    session_factory: Callable[[], Any] | None = None


@dataclass(frozen=True)
class WorkspaceDependencyBundle:
    """Canonical workspace dependencies without owning any HTTP router."""

    jwt_config: WorkspaceConfig
    domain_config: WorkspaceConfig
    get_jwt_workspace: Callable[..., Any]
    get_current_workspace: Callable[..., Any]
    provision_personal_workspace: Callable[..., Any]
    workspace_me_extra: Callable[..., Any]


def create_workspace_dependency_bundle(
    *,
    workspace_model: type,
    membership_model: type,
    dependencies: BackendDependencies,
    personal_workspace_name: Callable[[Any], str] | None = None,
    header: str = "X-Workspace-ID",
    workspace_id_parser: EntityIdParser | None = None,
    response_model: type[BaseModel] | None = None,
    workspace_avatar_model: type | None = None,
    avatar_prefix: str = "/api",
) -> WorkspaceDependencyBundle:
    """Build the repeated JWT/domain workspace composition primitives.

    The function intentionally does not construct an ``APIRouter``.  Each
    application keeps workspace HTTP ownership in its canonical feature
    adapter while sharing the dependency/config wiring.

    ``workspace_avatar_model`` is the application's workspace pictures table
    (``inator_backend_kit.workspace_avatars``): ``/auth/me`` and ``GET
    /workspaces`` then give each workspace its ``avatar`` URL, under
    ``avatar_prefix``.
    """

    common = {
        "workspace_model": workspace_model,
        "membership_model": membership_model,
        "get_db": dependencies.get_db,
        "header": header,
        "workspace_id_parser": workspace_id_parser,
        "response_model": response_model,
        "avatar_model": workspace_avatar_model,
        "avatar_prefix": avatar_prefix,
    }
    jwt_config = WorkspaceConfig(
        **common,
        get_current_user=dependencies.get_jwt_user,
    )
    domain_config = WorkspaceConfig(
        **common,
        get_current_user=dependencies.get_current_user,
    )
    return WorkspaceDependencyBundle(
        jwt_config=jwt_config,
        domain_config=domain_config,
        get_jwt_workspace=make_get_current_workspace(jwt_config),
        get_current_workspace=make_get_current_workspace(domain_config),
        provision_personal_workspace=make_personal_workspace_provisioner(
            workspace_model,
            membership_model,
            name_fn=personal_workspace_name,
        ),
        workspace_me_extra=make_workspace_me_extra(
            workspace_model,
            membership_model,
            avatar_model=workspace_avatar_model,
            avatar_prefix=avatar_prefix,
        ),
    )


def create_backend_dependencies(
    *,
    user_model: type,
    token_model: type,
    session_factory: Callable[[], Any],
    security: SecurityConfig | None = None,
    user_id_parser: EntityIdParser | None = None,
    browser_session_model: type | None = None,
) -> BackendDependencies:
    """Build the standard DB and JWT/API-token FastAPI dependencies.

    Applications that run browser sessions pass the ``browser_session_model``
    of their ``BrowserSessionConfig``: both JWT dependencies then accept an
    access token only while its browser session is live.
    """
    resolved_security = security or security_config_from_env()
    resolved_id_parser = entity_id_parser_for_model(user_model, user_id_parser)

    async def get_db():
        async with session_factory() as session:
            yield session

    get_jwt_user = make_get_current_user(
        user_model,
        get_db,
        resolved_security,
        id_parser=resolved_id_parser,
        browser_session_model=browser_session_model,
    )
    get_api_token_user = make_api_token_auth(token_model, user_model, get_db)
    get_current_user = make_jwt_or_token_auth(
        user_model=user_model,
        token_model=token_model,
        get_db=get_db,
        security=resolved_security,
        user_id_parser=resolved_id_parser,
        browser_session_model=browser_session_model,
    )
    return BackendDependencies(
        security=resolved_security,
        get_db=get_db,
        get_jwt_user=get_jwt_user,
        get_current_user=get_current_user,
        get_api_token_user=get_api_token_user,
        user_id_parser=resolved_id_parser,
        session_factory=session_factory,
    )


@dataclass(frozen=True)
class AuthBundle:
    auth_router: Any
    tokens_router: Any
    invites_router: Any
    password_work_limiter: PasswordWorkLimiter | None = None
    # Creates the release canary account as registration would
    # (``python -m inator_backend_kit.release_canary <module>:<bundle>``).
    release_canary: ReleaseCanary | None = None
    # Creates accounts and sets passwords for the operator, by the rules of
    # the routes (``python -m inator_backend_kit.accounts <module>:<bundle>``).
    accounts: AccountOperator | None = None
    # ``/admin``, built when the bundle has a ``setting_model``.
    admin_router: Any = None
    # ``async (db, log_prefix)``: the startup check ``setup_inator_app`` runs
    # instead of seeding an invite, when the bundle has ``bootstrap``.
    bootstrap_check: Any = None
    # ``create_auth_bundle(oidc=...)``: the single sign-on routers (``/auth``
    # and ``/admin``), mounted by ``setup_inator_app``.
    sso_routers: tuple[Any, ...] = ()


def _apply_profile_update(
    user: Any,
    payload: BaseModel,
    *,
    fields: tuple[str, ...],
    uppercase: frozenset[str],
) -> None:
    """Apply only fields present in a PATCH payload, including explicit nulls."""

    for name in fields:
        if name not in payload.model_fields_set:
            continue
        value = getattr(payload, name)
        setattr(
            user,
            name,
            value.upper() if value is not None and name in uppercase else value,
        )


def _create_update_me_schema(
    fields: tuple[str, ...],
    nullable: frozenset[str],
) -> type[BaseModel]:
    annotations = {
        name: (
            _profile_field_type(name, nullable=name in nullable),
            Field(
                default=None,
                max_length=AUTH_PROFILE_FIELD_MAX_LENGTHS.get(name),
            ),
        )
        for name in fields
    }
    return create_model("UpdateMeIn", **annotations)


def _model_id_type(model: type) -> type | Any:
    """Return a model's concrete ID type for an accurate response schema."""

    try:
        return model.id.property.columns[0].type.python_type
    except AttributeError, IndexError, NotImplementedError, TypeError:
        return EntityId


def _create_me_response_model(
    user_model: type,
    fields: tuple[str, ...],
    *,
    extra_model: type[BaseModel] | None = None,
) -> type[BaseModel]:
    """Build the bundle's concrete user projection without filtering extras."""

    base = extra_model or AuthMeCoreOut
    if extra_model is not None and not issubclass(extra_model, AuthMeCoreOut):
        base = create_model(
            "AuthMeBaseOut",
            __base__=(AuthMeCoreOut, extra_model),
        )
    return create_model(
        "AuthMeOut",
        __base__=base,
        id=(_model_id_type(user_model), ...),
        **{name: (str | None, ...) for name in fields},
    )


def _bootstrap_check(user_model: type, bootstrap: Bootstrap) -> Any:
    async def check(db: Any, log_prefix: str) -> None:
        await check_bootstrap_at_startup(
            db, user_model, bootstrap, log_prefix=log_prefix
        )

    return check


def create_auth_bundle(
    *,
    user_model: type,
    invite_model: type,
    token_model: type,
    dependencies: BackendDependencies,
    token_prefix: str,
    profile_fields: Iterable[str] = ("avatar_url", "locale", "email"),
    nullable_profile_fields: Iterable[str] | None = None,
    uppercase_fields: Iterable[str] = (),
    after_register_fn: Callable[[Any, Any], Awaitable[Any]] | None = None,
    me_extra_fn: Callable[[Any, Any], Awaitable[dict[str, Any]]] | None = None,
    me_response_model: type[BaseModel] | None = None,
    invite_response_model: type[BaseModel] | None = None,
    token_response_model: type[BaseModel] | None = None,
    token_create_response_model: type[BaseModel] | None = None,
    get_current_workspace: Callable[..., Any] | None = None,
    registration_rate_limit_per_minute: int | None = 10,
    registration_rate_limit_max_clients: int = 4096,
    login_rate_limit_per_minute: int | None = 30,
    refresh_rate_limit_per_minute: int | None = 120,
    browser_session: BrowserSessionConfig | None = None,
    rate_limit_client_key: ClientKeyResolver = request_client_host,
    password_work_limiter: PasswordWorkLimiter | None = None,
    invite_max_unused_per_user: int | None = DEFAULT_INVITE_MAX_UNUSED_PER_USER,
    token_requires_password: bool = False,
    invite_failure_limit: int | None = DEFAULT_INVITE_FAILURE_LIMIT,
    invite_failure_window_seconds: float = DEFAULT_INVITE_FAILURE_WINDOW_SECONDS,
    token_revoked_on_password_change: bool = False,
    token_revoked_on_revoke_all: bool = False,
    token_scopes: Iterable[str] = (),
    token_every_workspace: bool = False,
    invite_code_prefix: str = DEFAULT_INVITE_CODE_PREFIX,
    setting_model: type | None = None,
    bootstrap: Bootstrap | None = None,
    delete_user_fn: Callable[[Any, Any], Awaitable[None]] | None = None,
    disable_user_fn: Callable[[Any, Any], Awaitable[None]] | None = None,
    admin_user_row_fn: Callable[[Any, str], Any] | None = None,
    avatar_model: type | None = None,
    avatar_prefix: str = "/api",
    push_subscription_model: type | None = None,
    oidc: Any = None,
) -> AuthBundle:
    """Create auth, API-token and invite routers with standard profile CRUD.

    Workspace-enabled applications pass an atomic ``after_register_fn`` that
    provisions the personal workspace, a ``me_extra_fn`` projection, and a
    JWT-only ``get_current_workspace`` dependency for token management.

    ``invite_max_unused_per_user`` becomes the invites router's
    ``InvitesConfig.max_unused_per_user``. An invite lasts ``INVITE_TTL_DAYS``
    days from the environment (at least 1, 7 when unset); nothing in code sets
    it. ``invite_failure_limit`` and
    ``invite_failure_window_seconds`` cap failed invite redemptions from all
    clients together (``AuthConfig`` describes them and their trade-off).

    ``token_requires_password`` is ignored since 1.12.0 and removed in 3.0:
    ``POST /tokens`` no longer asks for the current password (an account
    signed in through OIDC has none), and a ``currentPassword`` an older UI
    kit still sends is ignored. ``POST /auth/password`` still needs it.

    ``oidc=oidc_config_from_env(OidcIdentity)`` (the ``oidc`` extra) adds
    single sign-on: ``/auth/sign-in-options``, ``/auth/oidc/<slug>/...``,
    ``/auth/sign-in-methods``, ``/admin/sso`` (``inator_backend_kit.oidc``),
    and the password sign-in switch of ``password_login``, all configured in
    the environment. It needs ``browser_session`` with a public origin.

    ``token_revoked_on_password_change=True`` makes ``POST /auth/password``
    and ``POST /auth/password-reset`` also delete every API token of the
    user; ``token_revoked_on_revoke_all
    =True`` does the same for ``POST /auth/revoke-all`` ("sign out
    everywhere"). Both are off by default, so tokens survive either, and both
    need ``browser_session``. Tell the user in the matching UI copy. With both
    off, the tokens end with one new password when whoever sets it says so
    with ``"revoke_api_tokens": true`` (the UI kit's checkbox): the user in
    ``POST /auth/password``, an admin in ``POST
    /admin/users/{id}/password-reset``, for when its code is used.

    ``rate_limit_client_key=ipv6_prefix_client_key()`` makes the per-client
    limits (sign-in, registration, refresh) count an IPv6 /64 as one client.

    ``push_subscription_model`` (the application's Web Push subscription
    model): disabling an account, ``POST /auth/revoke-all`` and ``POST
    /auth/password-reset`` forget the account's push subscriptions in their
    own transaction, so a disabled or signed-out device is sent nothing.

    ``token_scopes`` (e.g. ``("measurements",)``) becomes
    ``TokensConfig.scopes``: tokens can be minted narrower than ``all``, and
    routes enforce that with ``require_api_token_scope``.

    ``token_every_workspace`` becomes ``TokensConfig.every_workspace``:
    ``GET /tokens`` lists, and ``DELETE /tokens/{id}`` revokes, the caller's
    tokens in every workspace they are a member of, not only the current one.

    ``invite_code_prefix`` (e.g. ``"THING"``) starts every invite code the
    application makes; an invite model with ``code_hint`` keeps only hashes
    (see ``invite_codes``). ``setting_model`` (a ``KitSettingMixin`` class)
    turns on the database settings — registration mode, who may create
    invites, their default lifetime — and builds ``admin_router`` (``/admin``,
    which needs ``AdminUserFieldsMixin`` on the user); ``delete_user_fn`` is
    its deletion policy, ``disable_user_fn`` its part of disabling an account
    (its own invites, say; same transaction) and ``admin_user_row_fn``
    (``(row, admin_id) -> row``)
    the application's own word on each account row's ``can_*`` flags and
    reasons (see ``admin``); ``avatar_model`` (the application's
    ``inator_backend_kit.avatars`` table) gives each account row its
    ``avatar`` URL, under ``avatar_prefix`` (``/api``: where the avatar
    routes are mounted); with ``oidc`` it is also where the provider's
    picture becomes the account avatar (``inator_backend_kit.oidc.pictures``).
    ``bootstrap=bootstrap_from_env()``
    registers the first account with ``BOOTSTRAP_CODE`` and makes it the
    admin; ``setup_inator_app`` then refuses to start an install with no
    user and no code (see ``bootstrap``).
    """
    if delete_user_fn is not None and setting_model is None:
        raise ValueError("delete_user_fn needs setting_model, which builds the admin router")
    if disable_user_fn is not None and setting_model is None:
        raise ValueError("disable_user_fn needs setting_model, which builds the admin router")
    if admin_user_row_fn is not None and setting_model is None:
        raise ValueError("admin_user_row_fn needs setting_model, which builds the admin router")
    if avatar_model is not None and setting_model is None:
        raise ValueError("avatar_model needs setting_model, which builds the admin router")
    fields = tuple(profile_fields)
    nullable = frozenset(
        {"avatar_url", "email"}.intersection(fields)
        if nullable_profile_fields is None
        else nullable_profile_fields
    )
    unknown_nullable = nullable.difference(fields)
    if unknown_nullable:
        raise ValueError(
            f"Nullable profile fields are not exposed: {sorted(unknown_nullable)!r}"
        )
    uppercase = frozenset(uppercase_fields)
    UpdateMe = _create_update_me_schema(fields, nullable)
    inferred_extra_model = (
        getattr(me_extra_fn, "__inator_response_model__", None)
        if me_extra_fn is not None
        else None
    )
    MeOut = me_response_model or _create_me_response_model(
        user_model,
        fields,
        extra_model=inferred_extra_model,
    )

    def user_out(user: Any) -> dict[str, Any]:
        result = {"id": user.id, "username": user.username}
        for name in fields:
            result[name] = getattr(user, name, None)
        result["is_admin"] = bool(getattr(user, "is_admin", False))
        return result

    def apply_update(user: Any, payload: BaseModel) -> None:
        _apply_profile_update(
            user,
            payload,
            fields=fields,
            uppercase=uppercase,
        )

    deps = dependencies
    session_model = (
        browser_session.session_model if browser_session is not None else None
    )
    for name in ("get_jwt_user", "get_current_user"):
        _require_browser_session_binding(
            getattr(deps, name, None),
            session_model,
            owner=f"dependencies.{name}",
            remedy=(
                "build the dependencies with create_backend_dependencies(..., "
                "browser_session_model=BrowserSessionConfig.session_model)"
            ),
        )
    resolved_password_work_limiter = password_work_limiter or PasswordWorkLimiter()
    # Dependencies built by hand (or by an older caller) may not carry one.
    session_factory = getattr(deps, "session_factory", None)
    # One login budget for sign-in and password change.
    shared_login_limiter = (
        SlidingWindowRateLimiter(
            limit=login_rate_limit_per_minute,
            window_seconds=60.0,
            max_keys=registration_rate_limit_max_clients,
            key_resolver=rate_limit_client_key,
            detail="Too many login attempts",
        )
        if isinstance(login_rate_limit_per_minute, int)
        and login_rate_limit_per_minute > 0
        else None
    )
    password_login_policy: PasswordLoginPolicy | None = None
    provider_logout: Any = None
    provider_client: Any = None
    if oidc is not None:
        # Imported here: the oidc extra (Authlib) is needed only by its users.
        from .oidc import password_login_policy_for, provider_client_for, provider_logout_for

        password_login_policy = password_login_policy_for(oidc, user_model)
        # One client of the provider: sign-in warms the discovery cache the
        # sign-out reads.
        provider_client = provider_client_for(oidc)
        provider_logout = provider_logout_for(
            oidc,
            browser_session.public_origin if browser_session is not None else None,
            client=provider_client,
        )
    auth_config = AuthConfig(
        user_model=user_model,
        get_db=deps.get_db,
        get_current_user=deps.get_jwt_user,
        security=deps.security,
        user_out_fn=user_out,
        update_me_schema=UpdateMe,
        apply_update_fn=apply_update,
        invite_model=invite_model,
        id_parser=deps.user_id_parser,
        after_register_fn=after_register_fn,
        me_extra_fn=me_extra_fn,
        me_response_model=MeOut,
        registration_rate_limit_per_minute=(registration_rate_limit_per_minute),
        registration_rate_limit_max_clients=(
            registration_rate_limit_max_clients
        ),
        login_rate_limit_per_minute=login_rate_limit_per_minute,
        refresh_rate_limit_per_minute=refresh_rate_limit_per_minute,
        browser_session=browser_session,
        rate_limit_client_key=rate_limit_client_key,
        password_work_limiter=resolved_password_work_limiter,
        login_limiter=shared_login_limiter,
        invite_failure_limit=invite_failure_limit,
        invite_failure_window_seconds=invite_failure_window_seconds,
        token_model=token_model,
        token_revoked_on_password_change=token_revoked_on_password_change,
        token_revoked_on_revoke_all=token_revoked_on_revoke_all,
        invite_code_prefix=invite_code_prefix,
        setting_model=setting_model,
        bootstrap=bootstrap,
        push_subscription_model=push_subscription_model,
        password_login_policy=password_login_policy,
        provider_logout=provider_logout,
    )
    sso_routers: tuple[Any, ...] = ()
    if oidc is not None:
        # Imported here: the oidc extra (Authlib) is needed only by its users.
        from .oidc import create_oidc_routers

        # The provider's picture becomes the avatar in the same table.
        sso_routers = create_oidc_routers(
            oidc, auth_config, avatar_model=avatar_model, provider_client=provider_client
        )
    return AuthBundle(
        auth_router=create_auth_router(auth_config, prefix="/auth"),
        sso_routers=sso_routers,
        tokens_router=create_tokens_router(
            TokensConfig(
                token_model=token_model,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                get_current_workspace=get_current_workspace,
                prefix=token_prefix,
                response_model=token_response_model,
                create_response_model=token_create_response_model,
                scopes=tuple(token_scopes),
                every_workspace=token_every_workspace,
                get_token_user=getattr(deps, "get_current_user", None),
            ),
            prefix="/tokens",
        ),
        invites_router=create_invites_router(
            InvitesConfig(
                invite_model=invite_model,
                user_model=user_model,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                response_model=invite_response_model,
                max_unused_per_user=invite_max_unused_per_user,
                invite_code_prefix=invite_code_prefix,
                setting_model=setting_model,
            )
        ),
        admin_router=(
            create_admin_router(
                AdminConfig(
                    user_model=user_model,
                    setting_model=setting_model,
                    get_db=deps.get_db,
                    get_current_user=deps.get_jwt_user,
                    session_model=session_model,
                    token_model=token_model,
                    invite_model=invite_model,
                    push_subscription_model=push_subscription_model,
                    delete_user_fn=delete_user_fn,
                    disable_user_fn=disable_user_fn,
                    user_row_fn=admin_user_row_fn,
                    avatar_model=avatar_model,
                    avatar_prefix=avatar_prefix,
                )
            )
            if setting_model is not None
            else None
        ),
        bootstrap_check=(
            _bootstrap_check(user_model, bootstrap) if bootstrap is not None else None
        ),
        password_work_limiter=resolved_password_work_limiter,
        accounts=(
            AccountOperator(
                rules=account_rules_for(auth_config),
                session_factory=session_factory,
                invite_model=invite_model,
                password_work_limiter=resolved_password_work_limiter,
            )
            if session_factory is not None
            else None
        ),
        release_canary=(
            ReleaseCanary(
                user_model=user_model,
                session_factory=session_factory,
                after_register_fn=after_register_fn,
                password_work_limiter=resolved_password_work_limiter,
            )
            if session_factory is not None
            else None
        ),
    )
