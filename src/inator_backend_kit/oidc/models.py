"""The identity table's mixins (:mod:`inator_backend_kit.oidc_models`).

Kept under ``oidc`` for applications that import them from here; importing
this module loads the ``oidc`` package and with it FastAPI. An application
layer that must stay transport-free imports
:mod:`inator_backend_kit.oidc_models` instead.
"""

from __future__ import annotations

from ..oidc_models import (
    BrowserSessionOidcMixin,
    IntegerUserOidcIdentityMixin,
    OidcIdentityPictureMixin,
    OidcIdentityRolesMixin,
    UUIDv7OidcIdentityMixin,
)

__all__ = [
    "BrowserSessionOidcMixin",
    "IntegerUserOidcIdentityMixin",
    "OidcIdentityPictureMixin",
    "OidcIdentityRolesMixin",
    "UUIDv7OidcIdentityMixin",
]
