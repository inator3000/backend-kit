"""The single sign-on identity table without the HTTP side.

An application's ORM models are imported by its application layer, which
must not load FastAPI (movieinator3000's
``test_pure_application_imports_do_not_require_runtime_environment``,
moneyinator3000's import-closure rule). ``inator_backend_kit.oidc`` is the
router side and loads FastAPI as its package is imported, so
``inator_backend_kit.oidc.models`` did too; ``inator_backend_kit.oidc_models``
holds the identity mixins and loads no transport. ``oidc`` and ``oidc.models``
keep exporting the same names.
"""

from __future__ import annotations

import json
import subprocess
import sys
from textwrap import dedent

import pytest


def _transport_modules_after(statement: str) -> list[str]:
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


def test_the_identity_mixins_load_no_transport() -> None:
    statement = (
        "from inator_backend_kit.oidc_models import "
        "IntegerUserOidcIdentityMixin, UUIDv7OidcIdentityMixin"
    )
    assert _transport_modules_after(statement) == []


@pytest.mark.parametrize(
    "module", ["inator_backend_kit.oidc", "inator_backend_kit.oidc.models"]
)
def test_the_router_side_exports_the_same_mixins(module: str) -> None:
    import importlib

    from inator_backend_kit import oidc_models

    exported = importlib.import_module(module)
    assert exported.UUIDv7OidcIdentityMixin is oidc_models.UUIDv7OidcIdentityMixin
    assert (
        exported.IntegerUserOidcIdentityMixin
        is oidc_models.IntegerUserOidcIdentityMixin
    )
