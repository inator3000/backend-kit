from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError

from inator_backend_kit.wiring import _apply_profile_update, _create_update_me_schema


class UpdateMe(BaseModel):
    email: str | None = None
    locale: str | None = None


def test_profile_patch_distinguishes_omitted_from_explicit_null() -> None:
    user = SimpleNamespace(email="old@example.test", locale="en-US")

    _apply_profile_update(
        user,
        UpdateMe(email=None),
        fields=("email", "locale"),
        uppercase=frozenset({"locale"}),
    )

    assert user.email is None
    assert user.locale == "en-US"


def test_profile_patch_uppercases_only_present_non_null_values() -> None:
    user = SimpleNamespace(email="old@example.test", locale="en-US")

    _apply_profile_update(
        user,
        UpdateMe(locale="uk-ua"),
        fields=("email", "locale"),
        uppercase=frozenset({"locale"}),
    )

    assert user.email == "old@example.test"
    assert user.locale == "UK-UA"


def test_update_schema_allows_only_declared_nullable_fields() -> None:
    schema = _create_update_me_schema(
        ("avatar_url", "locale", "email"),
        frozenset({"avatar_url", "email"}),
    )

    payload = schema(avatar_url=None, email=None)
    assert payload.model_dump(exclude_unset=True) == {
        "avatar_url": None,
        "email": None,
    }

    with pytest.raises(ValidationError):
        schema(locale=None)
