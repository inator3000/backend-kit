# Date and time preferences

`inator_backend_kit.preferences` keeps how each account wants dates and times written, on the
server, so every browser the account signs in from, and everything the server writes for it
(notifications, push, ntfy, digests), use the same format, clock, first day of the week and zone.
The browser half is the UI kit's `src/v2/datetime` (Settings → Account → Preferences, and the one
formatter every v2 component uses).

| field | choices | Auto means |
|---|---|---|
| `date_format` | `auto`, `named` (24 Oct 2026), `dotted` (24.10.2026), `iso` (2026-10-24) | the browser locale's date |
| `clock` | `auto`, `24h`, `12h` | the browser locale's clock |
| `week_start` | `auto`, `mon`, `sun`, `sat` | the browser locale's region (CLDR) |
| `time_zone` | `null` or an IANA name | the browser's zone |

A server cannot see the browser, so the UI kit reports `detected_time_zone` and
`detected_locale` whenever the browser's differ from what the account holds; Auto is resolved
with them on the server. Without either, the server writes `24 Oct 2026, 15:05` in UTC (the
notification quiet hours' zone stands in for the zone when the account saved one).

## Adopting it

1. The table, and its migration (additive: a new table, one row per account, none until the
   first change):

   ```python
   from inator_backend_kit.preferences_models import UUIDv7UserPreferencesMixin  # IntegerUserPreferencesMixin for int ids

   class UserPreferences(UUIDv7UserPreferencesMixin, Base):
       __tablename__ = "user_preferences"
   ```

   `inator_backend_kit.preferences_models` loads no FastAPI, so an application layer that imports
   its ORM models stays transport-free; `inator_backend_kit.preferences` exports the same mixins.

   ```python
   op.create_table(
       "user_preferences",
       sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
       sa.Column("date_format", sa.String(8), server_default="auto", nullable=False),
       sa.Column("clock", sa.String(4), server_default="auto", nullable=False),
       sa.Column("week_start", sa.String(4), server_default="auto", nullable=False),
       sa.Column("time_zone", sa.String(64), nullable=True),
       sa.Column("detected_time_zone", sa.String(64), nullable=True),
       sa.Column("detected_locale", sa.String(35), nullable=True),
       sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
       sa.CheckConstraint("date_format IN ('auto', 'named', 'dotted', 'iso')", name="ck_user_preferences_date_format"),
       sa.CheckConstraint("clock IN ('auto', '24h', '12h')", name="ck_user_preferences_clock"),
       sa.CheckConstraint("week_start IN ('auto', 'mon', 'sun', 'sat')", name="ck_user_preferences_week_start"),
   )
   ```

2. The route, under the API prefix:

   ```python
   app.include_router(create_preferences_router(PreferencesRouterConfig(
       model=UserPreferences, get_db=get_db, get_current_user=get_current_user,
   )), prefix="/api")
   ```

3. `/auth/me`: `create_auth_bundle(..., me_extra_fn=preferences_me_extra(UserPreferences, avatar_me_extra(...)))`.
4. Notifications: `Notifier(..., preferences_model=UserPreferences)` (or
   `notifications_for_installation(..., preferences_model=UserPreferences)`).

## Routes

- `PATCH /auth/preferences` — JSON with any of the fields; a field left out stays as it is,
  `time_zone: null` goes back to Auto. → all six fields. 422 for a value outside the choices,
  an unknown or host-specific zone (`localtime`), a malformed locale, an unknown field, or `null`
  for one of the three choices.
- `GET /auth/me` — `preferences`: the same six fields.

## Writing dates on the server

```python
formatter = await notifier.formatter_for(db, user_id)   # or DateTimeFormatter(await load_preferences(db, UserPreferences, user_id))
formatter.date(day)                 # "24.10.2026"; a date is a calendar day, the same in every zone
formatter.datetime(instant)         # "24.10.2026, 3:05 PM" on the account's zone's clock
formatter.time(instant, zone_name=True)  # "3:05 PM EEST"
formatter.week_start(day)           # the first day of day's week (Monday, Sunday or Saturday)
```

`notify(..., dates=)` writes the dates a notification names in its recipient's way, once, so the
inbox, push and ntfy say the same:

```python
await notifier.notify(
    db, user_id=member.id, event="maintenance.due", dedupe_key=f"due:{entry.id}",
    title="{thing} due {due:date}", body="Booked for {slot:datetime}",
    dates={"due": entry.scheduled_on, "slot": entry.booked_at},
    texts={"thing": entry.thing_name},
)
```

The specs are `date`, `weekday` (`Sat, 24 Oct 2026`), `time` and `datetime` (an instant's
default; a day's is `date`). `{{` and `}}` are braces. Without `dates` or `texts` the text is
stored as it was written. A name the template uses but neither mapping has raises `KeyError`.

With `dates` or `texts`, `title` and `body` are templates, so never build them with an f-string
around text a user wrote: a thing called `Buy {milk}` would raise `KeyError` and fail the
caller's transaction (and a scheduler sweep, every run, while the name exists). Pass such text in
`texts` and name it as `{thing}`: it is written as it is, braces and all, and never parsed. A text
takes no spec, a spec holds no field (`{due:{thing}}`), and a name is either a date or a text
(all three raise `ValueError`). In short: `texts` is data, not template.
