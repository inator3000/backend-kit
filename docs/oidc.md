# Single sign-on (OpenID Connect)

`inator_backend_kit.oidc` signs people in with any OpenID Connect provider;
Authentik is the one it was built against. Install the `oidc` extra
(`inator-backend-kit[oidc]`: Authlib's protocol helpers and its JOSE library
`joserfc`, plus `httpx`).

## In the application

1. Models, next to the existing ones:

   ```python
   from inator_backend_kit.oidc import IntegerUserOidcIdentityMixin, PasswordLoginFieldsMixin

   class User(Base, AuthUserMixin, AdminUserFieldsMixin, PasswordLoginFieldsMixin): ...

   class OidcIdentity(Base, IntegerUserOidcIdentityMixin):   # UUIDv7OidcIdentityMixin for UUID users
       __tablename__ = "oidc_identities"
   ```

2. One Alembic migration: the `oidc_identities` table (unique `(issuer, subject)`
   and `(user_id, issuer)`, `user_id` → `users.id` ON DELETE CASCADE) and
   `users.password_login_disabled BOOLEAN NOT NULL DEFAULT false`.

3. Wiring: `create_auth_bundle(..., oidc=oidc_config_from_env(OidcIdentity))`.
   It needs `browser_session` with a public origin (`BROWSER_SESSION_PUBLIC_ORIGIN`)
   and `setting_model`. `setup_inator_app` mounts the routes.

Nothing changes until an admin fills in a provider at `/admin/sso`.

## In Authentik

- Create an OAuth2/OpenID provider: client type *confidential* (or *public*:
  PKCE is always used), redirect URI from the admin page
  (`https://<app>/api/auth/oidc/<slug>/callback`), scopes `openid email profile`,
  and a **signing key** (the default self-signed certificate is enough: HS256
  ID tokens are refused).
- Put the client secret into the app's environment as `OIDC_CLIENT_SECRET`.
  It is never stored in the database or returned by any route.
- The issuer is the provider's "OpenID Configuration Issuer"
  (`https://auth.example.org/application/o/<app-slug>/`, trailing slash included).

## Switches and the lockout guard

- `oidc.registration` ("Create accounts on first sign-in"): off by default.
  Accounts are found by `(issuer, sub)` only, never by e-mail.
- Account owners link and unlink in Settings → Account (current password
  required) and may switch their own password sign-in off once linked.
- Admins may switch password sign-in off for the instance once SSO is enabled
  and they have linked their own account.
- Nothing that would leave an account without a way in is accepted (409).
- `PASSWORD_LOGIN_BREAK_GLASS=1` lets admins sign in with a password whatever
  the switches say, for a provider outage. Logged at startup and on each use.

## Tests

`inator_backend_kit.oidc.testing.FakeOidcProvider` is a provider in memory
(discovery, JWKS, token endpoint with PKCE and client-secret checks). Pass its
`transport` as `OidcConfig.transport` and play the browser with `authorize()`.
