# Single sign-on (OpenID Connect)

`inator_backend_kit.oidc` signs people in with any OpenID Connect provider;
Authentik is the one it was built against. Install the `oidc` extra
(`inator-backend-kit[oidc]`: Authlib's protocol helpers and its JOSE library
`joserfc`, plus `httpx`).

**Provisional.** Thinginator3000 is the first application (thinginator3000#341),
paired with `@inator/ui-kit` ui-kit#312, which ships `createSsoRoutes` and the
single sign-on page parts. Until it runs on them, the module may change in a minor release.
It is laid out like the kit's other shared feature modules
(application-architecture.md): `OidcService` over `OidcUnitOfWork`, strict
contracts, `SsoError` refusals with `SSO_ERROR_CATALOG`, the provider behind
`OidcProviderPort`, and thin routes (`http` for JSON, `redirects` for the
browser's round trip).

## In the application

1. One model, next to the existing ones:

   ```python
   # oidc_models loads no FastAPI (an application layer that imports its ORM
   # models stays transport-free); inator_backend_kit.oidc exports the same names.
   from inator_backend_kit.oidc_models import IntegerUserOidcIdentityMixin

   class OidcIdentity(Base, IntegerUserOidcIdentityMixin):   # UUIDv7OidcIdentityMixin for UUID users
       __tablename__ = "oidc_identities"
   ```

2. One Alembic migration: the `oidc_identities` table (unique `(issuer, subject)`
   and `(user_id, issuer)`, `user_id` → `users.id` ON DELETE CASCADE, indexed).
   That is the whole schema: the configuration lives in the environment.

3. Wiring: `create_auth_bundle(..., oidc=oidc_config_from_env(OidcIdentity))`.
   It needs `browser_session` with a public origin (`BROWSER_SESSION_PUBLIC_ORIGIN`).
   `setup_inator_app` mounts the routes. A variable that cannot be used stops
   the application at startup with its name.

Nothing changes until `OIDC_ISSUER` and `OIDC_CLIENT_ID` are set.

4. Optional, the provider's picture as the account avatar (below): add
   `OidcIdentityPictureMixin` to the model and pass the avatar model to
   `create_auth_bundle(avatar_model=UserAvatar)` (it is also the admin's).

   ```python
   from inator_backend_kit.oidc_models import OidcIdentityPictureMixin

   class OidcIdentity(Base, IntegerUserOidcIdentityMixin, OidcIdentityPictureMixin):
       __tablename__ = "oidc_identities"
   ```

   Its migration only adds two nullable columns:

   ```python
   op.add_column("oidc_identities", sa.Column("picture_url", sa.String(2048), nullable=True))
   op.add_column("oidc_identities", sa.Column("picture_sha256", sa.String(64), nullable=True))
   ```

## Environment

| variable | default | meaning |
|---|---|---|
| `OIDC_ISSUER` | unset | The provider's issuer URL, exactly as its discovery document names it (`https://` only). |
| `OIDC_CLIENT_ID` | unset | The application's client ID at the provider. |
| `OIDC_CLIENT_SECRET` | unset | The confidential client's secret. Unset: a public client (PKCE only). Never stored in the database or returned by any route. |
| `OIDC_BUTTON_LABEL` | `SSO` | The provider's name on the login button ("Sign in with Authentik" for `Authentik`) and in its notices; at most 64 characters. |
| `OIDC_ENABLED` | `on` once issuer and client ID are set | `off` hides the button and refuses sign-ins, keeping the other values. |
| `OIDC_AUTO_REGISTER` | `off` | `on` creates an account on the first sign-in of an identity nobody has linked. |
| `PASSWORD_LOGIN` | `on` | `off` switches password sign-in off for the whole instance (see the lockout guard). |
| `PASSWORD_LOGIN_BREAK_GLASS` | `off` | Emergency only, see below. |
| `OIDC_SYNC_PICTURE` | `on` | `off` stops using the provider's picture as the account avatar. |
| `OIDC_PICTURE_ALLOW_HTTP` | `off` | `on` fetches `http://` pictures too: local development only. |
| `OIDC_SYNC_EMAIL` | `off` | `on`: each sign-in copies the provider's verified email to the account (see "The account's email"). |
| `OIDC_GROUPS_CLAIM` | `groups` | The ID token claim listing the account's groups (Authentik sends `groups` with the `profile` scope). |
| `OIDC_ADMIN_GROUPS` | unset | Comma-separated group names; at each single sign-on a member is an admin and a non-member is not (see "Roles from the provider's groups"). Unset: admins are not managed by single sign-on. |
| `OIDC_ALLOWED_GROUPS` | unset | Comma-separated group names; a single sign-on outside them is refused with `sso_error=not_allowed`, one whose token has no groups claim with `sso_error=groups_missing`. Unset: anyone the provider lets through. |
| `OIDC_LOGOUT_AT_PROVIDER` | `on` | Signing out of a session that single sign-on started sends the browser on to the provider's end-session page (see "Signing out"). `off`: the application only. |
| `OIDC_PICTURE_ALLOWED_NETWORKS` | unset | Networks a picture may come from besides public addresses (a provider on the LAN: `192.168.1.0/24`). Loopback only when listed; cloud metadata never. `OIDC_PICTURE_BLOCKED_NETWORKS` and `OIDC_PICTURE_NAT64_NETWORKS` as for every outbound policy. |

Switches take `on`/`off` (or `1`/`0`, `true`/`false`, `yes`/`no`). Put the
secret in the host's env file or a secret reference, never in a repository.

The admin page (`GET /api/admin/sso`) shows this read-only: whether SSO is
configured and enabled, the issuer, label and client ID, whether a secret is
set, the redirect URI and the switches. **Test** (`POST /api/admin/sso/test`)
fetches the discovery document and the JWKS and checks that ID tokens are
signed with an asymmetric algorithm.

## In Authentik

1. *Applications → Providers → Create → OAuth2/OpenID Provider*.
   - Client type *Confidential* (or *Public*: PKCE is always used).
   - Redirect URI: `https://<app>/api/auth/oidc/sso/callback` (strict; the admin
     page shows it).
   - **Signing Key: pick one** (the default `authentik Self-signed Certificate`
     is enough). Without a signing key Authentik signs ID tokens with HS256 and
     the client secret, which this kit refuses: only RS*, PS*, ES* and EdDSA
     are accepted, never HS* or `none`. Test says so.
   - Scopes: `openid`, `email`, `profile` (the defaults).
2. *Applications → Create*: name it, pick that provider, and bind the users or
   groups that may sign in (Authentik decides who gets in).
3. Into the application's environment: `OIDC_ISSUER` is the provider's
   "OpenID Configuration Issuer" (`https://auth.example.org/application/o/<app-slug>/`,
   trailing slash included), `OIDC_CLIENT_ID` and `OIDC_CLIENT_SECRET` from the
   provider page, and `OIDC_BUTTON_LABEL=Authentik`. Restart.
4. As an admin: Settings → Registration → Single sign-on → **Test**. Then
   Settings → Account → link your own account (current password required).
5. Before `PASSWORD_LOGIN=off`: have **every** user link their account in
   Settings → Account. With it off, an account without a linked identity has
   no way in (an admin's reset code gives a password nobody may use). The
   admin page counts them (`accounts_without_sso`).

## Signing out

`POST /api/auth/logout` ends the application's session as always. When that
session started with single sign-on (the session table has
`BrowserSessionSignInMixin`) and the provider's discovery document names an
`end_session_endpoint`, the answer also carries `provider_logout_url`:

```
<end_session_endpoint>?client_id=<OIDC_CLIENT_ID>&post_logout_redirect_uri=<BROWSER_SESSION_PUBLIC_ORIGIN>/login
```

ui-kit's sign-out sends the browser there once the application's session has
ended (OpenID Connect RP-Initiated Logout 1.0). A password session, a provider
without an end-session endpoint or one that cannot be reached, and
`OIDC_LOGOUT_AT_PROVIDER=off` answer `provider_logout_url: null` and sign out
of the application only, as before.
A provider that does not answer delays the sign-out by at most 3 s: the
discovery document is fetched with that limit (and cached, shared with
sign-in through `provider_client_for`), and past it the answer is `null`.

The kit names the application with `client_id`, not `id_token_hint`: it keeps
no ID token. Storing one would keep a credential per session, and Authentik's
can be up to a mebibyte with an uploaded avatar in it (`picture` as a `data:`
URI), far past what a URL can carry.

**In Authentik** (2025.8 or later), with *Post logout redirect URIs* left
**empty** on the provider, Authentik shows its own page: "You've logged out of
<application>", with *Go back to overview*, *Log out of authentik* and *Log
back into <application>*. That last button opens the application's *Launch
URL*: set it to `https://<app>/login` (Applications → <app> → UI settings).
Do not register `https://<app>/login` as a post-logout redirect URI there:
Authentik accepts a registered one only together with `id_token_hint`, so
every sign-out would end on its "invalid request" page. A provider that
accepts `client_id` with a registered `post_logout_redirect_uri` (Keycloak,
for one) sends the browser straight back to the login page once
`https://<app>/login` is registered with it.

## The account's email

With `OIDC_SYNC_EMAIL=on`, each single sign-on (not a link) copies the ID
token's `email` to the account when the provider vouches for it
(`email_verified: true`). The account keeps its own address when the
provider sends none, does not vouch for it, sends the same address in
another letter case, or when **another account already has it** in any case:
two accounts never share an address, and the kit logs a warning naming the
account (not the address). The copy happens after the sign-in committed, so
it can never fail a sign-in. Accounts made by `OIDC_AUTO_REGISTER` get the
verified address at once, as before. The identity's own `email` (shown with
the linked identity in Settings → Account) is always the provider's last.

**In Authentik** 2025.10 and later the `email` scope sends
`email_verified: false` unless told otherwise, and then nothing is copied.
Either set up its email verification (Authentik docs, "Verify email
addresses"), or, if every address in Authentik is one you trust, give the
provider a scope mapping for `email` that returns
`{"email": request.user.email, "email_verified": True}` in place of the
default one.

## Roles from the provider's groups

The kit has one instance-wide role, admin (`users.is_admin`); workspace
roles belong to each workspace and are not the provider's to give. Both
settings read the ID token's groups claim (`OIDC_GROUPS_CLAIM`), a list of
group names matched exactly (letter case included; one name alone counts as
a list of one). A claim that is not a list, or a list with no name in it
(objects instead of names), counts as **missing**; an empty list means "in
no group". Changes apply at each
single sign-on; nothing happens between sign-ins, and a password sign-in
never changes a role. The behaviour is that of Grafana, Gitea and Portainer:
strict, with no hidden exceptions.

**`OIDC_ALLOWED_GROUPS`**: a single sign-on (and a link, and an account
`OIDC_AUTO_REGISTER` would make) of an identity in none of these groups is
refused: the login page gets `sso_error=not_allowed` ("Your <provider>
account is not in a group that may use this app. Ask an admin."), the
account page `sso_link=not_allowed`. `OIDC_ADMIN_GROUPS` does not widen it:
list the admin groups here too if their members are not otherwise allowed.
A token **without the groups claim** is refused as well, with
`sso_error=groups_missing` / `sso_link=groups_missing` ("<provider> did not
say which groups you are in. Ask an admin to check the single sign-on settings."),
and a warning in the log: a missing claim is a mapping problem, not a
membership. Password sign-in is not affected.

**`OIDC_ADMIN_GROUPS`**: at each single sign-on the account's admin role
mirrors the groups exactly: in one of them, an admin; in none, not an admin.
There is no exception, not for the bootstrap admin, an admin another admin
made, nor the last admin. Losing the role revokes the unused invites the
account made, as an admin's demotion does while only admins may invite.
With both settings set, a sign-in `OIDC_ALLOWED_GROUPS` refuses still takes
the admin role from an account in none of the admin groups (someone removed
from every group in the provider is refused **and** no longer an admin, also
for the password), and never gives it.
Safety is explicit instead:

- every change of the role is logged at WARNING with the account (id and
  username) and the groups the token carried;
- a token **without the groups claim** changes no role (WARNING in the log);
  only a token that lists the groups, even an empty list, can take the role;
- accounts that never sign in with single sign-on (password-only, the
  break-glass admin) are never touched: keep one such admin if the provider
  should not be able to take every admin away.

An admin may still change a role in Settings → Users; the next single
sign-on of that account sets it back to what the groups say.

**Recovery.** Unsetting `OIDC_ADMIN_GROUPS` (and restarting) stops single
sign-on from managing roles; it does not give back a role already taken.
To re-grant admin: another admin does it in Settings → Users; if no admin is
left, there is no kit command for it: set it in the database, e.g.
`UPDATE users SET is_admin = true WHERE username = '<name>';` (the
application's own user table), then sign in again. `BOOTSTRAP_CODE` only
works on an empty database, and break-glass (`PASSWORD_LOGIN_BREAK_GLASS`)
only helps an account that is still an admin.

**In Authentik**, the `profile` scope sends `groups` (the names of the
user's groups) when the provider's *Include claims in id_token* is on (the
default). Create the groups (e.g. `inator-admins`, `inator-users`), add the
users, and set `OIDC_ADMIN_GROUPS=inator-admins` and/or
`OIDC_ALLOWED_GROUPS=inator-users,inator-admins` in the application's
environment.

## Back-channel logout (the provider ends sessions)

`POST /api/auth/oidc/sso/backchannel-logout` is OpenID Connect Back-Channel
Logout 1.0: the provider posts a signed `logout_token` (form field) server to
server, without a browser. The kit checks it as the specification says:

- signed with an asymmetric algorithm by a key of the provider's JWKS (a key
  id it does not know fetches the JWKS again at most once a minute);
- `iss` is the issuer, `aud` names the client id;
- `iat` not in the future and at most 10 minutes old (60 s of leeway), `exp`
  (if present) not passed;
- `events` holds `http://schemas.openid.net/event/backchannel-logout` as an
  object, and there is **no** `nonce` (an ID token is never a logout token);
- a `jti`, not used before (remembered by the process for as long as the token
  could be accepted), and a `sub`, a `sid`, or both.

Then it ends sessions, with no other effect (API tokens and push
subscriptions stay):

- with `sid` and the session table's `BrowserSessionOidcMixin` (one nullable,
  indexed `oidc_sid` column, set from the ID token's `sid` at each single
  sign-on): exactly the sessions started in that provider session (and the
  `sub`'s single sign-on sessions that recorded none, see below);
- otherwise with `sub`: every session single sign-on started for the
  account linked to it (every session of it, without
  `BrowserSessionSignInMixin`). Password sessions are not the provider's.

An ended session's access token is refused at once, its refresh cookie too.
A token naming nobody known ends nothing and is answered 200. A refused
token is 400 `{"error": "invalid_request"}`; a provider whose discovery or
keys cannot be fetched is 503 `temporarily_unavailable` (it may retry).
Sessions that recorded no provider session (started before `oidc_sid`
existed, or from an ID token without `sid`) are ended by a token whose `sub`
is their account, whatever its `sid`: Authentik always sends `sub`, so
deactivating a user reaches them too. A `sid`-only token cannot find them.
A token whose sessions could not be ended (the database failed) is not
remembered as used: the provider's retry of it is acted on.

**In Authentik** (2025.8 or later), on the OAuth2 provider: *Logout URI*
`https://<app>/api/auth/oidc/sso/backchannel-logout`, *Logout Method*
**Back-channel**. Authentik then sends a logout token when the user signs out
of Authentik, when an admin deletes the user's session, and when the user
is **deactivated** (or their session expires or is revoked); each ends the
application sessions started from that Authentik session. A deactivated
user also cannot sign in again with single sign-on, since Authentik refuses
them; a password the account has still works until an admin disables the
account in the application.

## The provider's picture

With `OidcIdentityPictureMixin` on the identity model and an avatar model
(`create_auth_bundle(avatar_model=...)`), each single sign-on (a sign-in, an
auto-registration, a link) whose ID token has `picture` makes that picture
the account's avatar, through the same pipeline as an upload (decoded by
Pillow, cut square, a 256 px WebP without metadata). `OIDC_SYNC_PICTURE=off`
switches it off. The claim is read from the ID token (the kit does not call
the userinfo endpoint).

- **An upload always wins.** The identity keeps the URL and the digest of the
  avatar made from it; an avatar with any other digest is the user's own and
  is never replaced. Deleting it brings the provider's picture back at the
  next sign-in.
- **Fetched once per URL.** The same `picture` URL as last time is not fetched
  again; a new URL (the provider's picture changed) replaces the provider's
  avatar.
- **Fetched like a stranger's URL.** `https` only (`OIDC_PICTURE_ALLOW_HTTP`
  for development); the host is resolved and every address judged by an
  `OutboundTargetPolicy` (no loopback, private, link-local or metadata
  address unless `OIDC_PICTURE_ALLOWED_NETWORKS` names it), then the judged
  address is dialled, so the name cannot answer differently; each redirect
  hop is judged the same way, at most 3; 5 seconds in all; at most 5 MB,
  counted as it streams; the answer must be `image/*` and decode as a
  picture. No cookie, credential or proxy is used.
- **Never fails a sign-in.** A refusal or an error is a warning in the log,
  naming the host and never the URL (it may be signed), and the previous
  avatar stays. The fetch runs after the sign-in has committed, so it holds
  no transaction, but the browser's redirect waits for it (5 seconds at most).
- **The account page can say so.** `avatar_me_extra(UserAvatar, ..., oidc=sso)`
  (the same `OidcConfig` given to `create_auth_bundle`) adds two fields to
  `/auth/me`. `avatar_source` is `"sso"` while the avatar is the provider's
  picture and the next sign-in would bring it back if it were removed: the
  account's own identity of the configured provider (by issuer) recorded it,
  the provider is enabled and `sync_picture` is on. Any other avatar is
  `"upload"`, the account's own, whose removal sticks (a picture the provider
  once sent, with the sync or the provider off, too); null without one.
  `avatar_sso_label` is the provider's button label (`OIDC_BUTTON_LABEL`)
  with `"sso"`, null otherwise. Meant for an account page that marks the
  synced picture and offers no Remove for it (ui-kit 2.47.0,
  `SettingsAccountPage` `avatarSource` / `avatarSsoLabel`, inator3000/ui-kit#399).

- **What else a provider sends.**
  - A `data:` URI (`data:image/png;base64,...`) is read in place, with no
    connection: PNG, JPEG, WebP or GIF only, base64, within the same 5 MB and
    decoded the same way. The identity keeps its fingerprint
    (`data:<type>;sha256=<hex>`), so an unchanged one is not decoded again.
  - SVG, as a `data:` URI or as an answer, is never stored and counts as no
    picture (the avatar stays, no warning): generated initials duplicate the
    initials the app shows without a picture, and SVG can carry script.
  - A Gravatar URL (`gravatar.com` and its subdomains) is asked with `d=404`
    (replacing any `d`/`default`), so an address without a Gravatar is a 404,
    which counts as no picture, instead of Gravatar's default image. An
    answer of no picture is remembered for the day (UTC): the same URL is not
    asked again until the next, so an account without a Gravatar does not
    wait for Gravatar at every sign-in.
  - A GIF becomes its first frame.

Authentik's default `profile` scope sends `picture` from its *Avatars*
setting (*System → Settings*, default `gravatar,initials`): a Gravatar URL,
any URL or attribute you configure, and, in some versions, the generated
initials as a `data:image/svg+xml` URI, which is skipped. Recent versions
send no `data:` picture at all, so an account without a Gravatar keeps the
app's own initials. A picture served by Authentik itself on a private
address needs that address in `OIDC_PICTURE_ALLOWED_NETWORKS`; a relative
path is refused, which changes nothing.

An avatar uploaded into Authentik (a prompt *File* field stored in a user
attribute, sent by a scope mapping such as
`return {"picture": request.user.attributes["avatar"]}`) arrives as a
`data:` URI inside the ID token, and with Authentik inside its access token
too: the image is base64 in the URI and base64 again in each token. The kit
takes an ID token of up to 1 MiB (`MAX_ID_TOKEN_BYTES`, a picture of about
550 KB) and a token response of up to 4 MiB (`MAX_TOKEN_RESPONSE_BYTES`); a
larger one is refused as `sso_error=token_invalid` and logged as "larger
than … bytes", so a `data:` picture past about 550 KB fails the sign-in
even though `picture_max_bytes` (5 MB) would take it. Within the cap, a
picture that cannot be used never fails the sign-in.

## Accounts, usernames and the lockout guard

- Accounts are found by `(issuer, sub)` only, never by e-mail. An e-mail is
  copied to a new account only when verified and not used by another account.
- An account made by `OIDC_AUTO_REGISTER` has no password and a username from
  `preferred_username` (else the e-mail's local part): Cyrillic in Ukraine's
  national transliteration (2010; Russian ё ы э ъ as yo/io, y, e, dropped),
  lowercased, whitespace as `-`, anything outside `a-z0-9._-` dropped, cut to
  64 characters, `-2`, `-3`… on collision, `user-<6 hex>` when nothing is
  left. The first account still registers with `BOOTSTRAP_CODE`.
- Account owners link and unlink in Settings → Account (current password
  required) and, once linked, may remove their password. An admin's reset code
  gives such an account a password again; for an admin's own account another
  admin issues it (409 `own_password_reset` for one's own).
- `PASSWORD_LOGIN=off` takes effect only while SSO is enabled **and** an
  enabled admin has linked their own account at its issuer; until then
  passwords keep working and the admin page says why.
- An account's own actions never leave it without a way in: unlinking the
  last identity or removing the password then is refused (409), also when both
  are asked for at once (the account's row is locked first). The instance
  switch is the admin's decision: it shuts out every account not yet linked,
  which the admin page counts.

## Break-glass (emergency only)

`PASSWORD_LOGIN_BREAK_GLASS=1` lets admins sign in with their password while
`PASSWORD_LOGIN=off`, for when the provider is down. It is off by default and
logged at startup and on each use. To use it: set it, restart, sign in as an
admin and fix what is wrong, then remove it and restart again.

## Tests

`inator_backend_kit.oidc.testing.FakeOidcProvider` is a provider in memory
(discovery, JWKS, token endpoint with PKCE and client-secret checks). Pass its
`transport` as `OidcConfig.transport` and play the browser with `authorize()`.
`authorize(..., sid=...)` puts a provider session in the ID token and
`logout_token(subject=..., sid=..., **claims)` makes the back-channel logout
token that ends it (a claim of None is left out).
Its `id_token_claims` adds claims to every ID token (`{"picture": url}`); a
test that serves the picture from a local server opens loopback with
`OidcConfig(picture_policy=OutboundTargetPolicy(allowed_networks=...),
picture_allow_http=True)`.
