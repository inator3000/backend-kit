from __future__ import annotations

from types import MappingProxyType
from uuid import UUID

import pytest
from pydantic import ValidationError

from inator_backend_kit.api_models import (
    ExtensibleResponseModel as HistoricalExtensible,
)
from inator_backend_kit.application_models import (
    ExtensibleResponseModel,
    OrmResponseModel,
    StrictRequestModel,
    StrictResponseModel,
)
from inator_backend_kit.context import OperationContext
from inator_backend_kit.errors import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    InvalidInputError,
    ServiceError,
)
from inator_backend_kit.validation import StrictRequestModel as HistoricalStrictRequest


def test_application_error_is_semantic_immutable_public_data() -> None:
    source = {"field": "title", "limit": 128}
    error = ConflictError(
        "note.title_conflict",
        "A note with this title already exists",
        params=source,
    )
    source["field"] = "changed"

    assert error.kind is ErrorKind.CONFLICT
    assert error.code == "note.title_conflict"
    assert error.message == "A note with this title already exists"
    assert error.params == {"field": "title", "limit": 128}
    assert isinstance(error.params, MappingProxyType)
    with pytest.raises(TypeError):
        error.params["new"] = "value"  # type: ignore[index]


@pytest.mark.parametrize(
    "code",
    ("", "Uppercase", "contains spaces", ".leading", "trailing.", "a" * 129),
)
def test_application_error_rejects_unstable_codes(code: str) -> None:
    with pytest.raises(ValueError):
        InvalidInputError(code, "Invalid input")


def test_application_error_rejects_non_scalar_or_nonfinite_params() -> None:
    with pytest.raises(TypeError):
        ConflictError("probe.conflict", "Conflict", params={"nested": {}})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        ConflictError("probe.conflict", "Conflict", params={"ratio": float("nan")})


def test_base_application_error_is_explicitly_internal() -> None:
    error = ApplicationError("internal.probe", "Not public")
    assert error.kind is ErrorKind.INTERNAL


def test_service_error_accepts_steam_positional_and_money_keyword_forms() -> None:
    positional = ServiceError(409, "conflict", {"Retry-After": "2"})
    keyword = ServiceError(
        status_code=422,
        detail={"code": "invalid"},
        headers={"X-Reason": "test"},
    )

    assert (positional.status_code, positional.detail, positional.headers) == (
        409,
        "conflict",
        {"Retry-After": "2"},
    )
    assert keyword.status_code == 422
    assert keyword.detail == {"code": "invalid"}
    assert keyword.headers == {"X-Reason": "test"}


def test_application_model_reexports_preserve_historical_class_identity() -> None:
    assert StrictRequestModel is HistoricalStrictRequest
    assert ExtensibleResponseModel is HistoricalExtensible


def test_semantic_response_models_are_strict_and_orm_aware() -> None:
    class StrictOut(StrictResponseModel):
        value: int

    class OrmOut(OrmResponseModel):
        value: int

    class Row:
        value = 7

    assert OrmOut.model_validate(Row()).value == 7
    with pytest.raises(ValidationError):
        StrictOut.model_validate({"value": 7, "unexpected": True})


def test_operation_context_accepts_only_verified_scalar_claims() -> None:
    workspace_id = UUID("0198a706-4990-72e7-8902-a1f274f84be8")
    context = OperationContext(
        actor_id=1,
        workspace_id=workspace_id,
        role="owner",
        auth_kind="api_token",
        request_id="request-1",
    )

    assert context.workspace_id == workspace_id
    assert context.auth_kind == "api_token"
    with pytest.raises((AttributeError, TypeError)):
        context.role = "editor"  # type: ignore[misc]
    with pytest.raises(TypeError):
        OperationContext(actor_id=True, workspace_id=workspace_id)
    with pytest.raises(ValueError):
        OperationContext(actor_id=1, workspace_id=workspace_id, auth_kind="cookie")  # type: ignore[arg-type]
