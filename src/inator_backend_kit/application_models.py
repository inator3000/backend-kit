"""Semantic Pydantic bases for application boundaries."""

from __future__ import annotations

from pydantic import ConfigDict

from .api_models import ExtensibleResponseModel, StrictResponseModel
from .validation import StrictRequestModel


class OrmResponseModel(StrictResponseModel):
    """Strict response model that can project mapped/domain object attributes."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)


__all__ = [
    "ExtensibleResponseModel",
    "OrmResponseModel",
    "StrictRequestModel",
    "StrictResponseModel",
]
