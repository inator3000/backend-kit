"""The preferences table without the HTTP side.

An application's ORM models are imported by its application layer, which
must not load FastAPI (an app's own import-closure rule).
``inator_backend_kit.preferences_models`` holds the mixins and their choices
and loads no transport; ``inator_backend_kit.preferences`` keeps exporting the
same names for the router side.
"""

from __future__ import annotations

import json
import subprocess
import sys
from textwrap import dedent

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import preferences, preferences_models
from inator_backend_kit.models import UUIDv7PrimaryKeyMixin


def _fresh_import(statement: str) -> list[str]:
    script = dedent(
        f"""
        import json, sys
        {statement}
        print(json.dumps(sorted(
            name for name in sys.modules
            if name.split(".")[0] in {{"fastapi", "starlette"}}
        )))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_preferences_mixins_load_no_transport() -> None:
    loaded = _fresh_import(
        "from inator_backend_kit.preferences_models import ("
        "CLOCKS, DATE_FORMATS, WEEK_STARTS, "
        "IntegerUserPreferencesMixin, UUIDv7UserPreferencesMixin)"
    )

    assert loaded == []


def test_a_model_on_the_neutral_mixin_is_the_one_the_router_reads() -> None:
    class Base(DeclarativeBase):
        pass

    class User(UUIDv7PrimaryKeyMixin, Base):
        __tablename__ = "users"
        name: Mapped[str] = mapped_column()

    class UserPreferences(preferences_models.UUIDv7UserPreferencesMixin, Base):
        __tablename__ = "user_preferences"

    # The router side takes the same model: its mixin names are these.
    assert issubclass(UserPreferences, preferences.UUIDv7UserPreferencesMixin)
    table = UserPreferences.__table__
    assert {"user_id", "date_format", "clock", "week_start", "time_zone"} <= set(table.c.keys())
    assert table.c.user_id.primary_key
    assert {constraint.name for constraint in table.constraints if constraint.name} >= {
        "ck_user_preferences_date_format",
        "ck_user_preferences_clock",
        "ck_user_preferences_week_start",
    }
