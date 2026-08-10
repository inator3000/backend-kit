# Canonical application example

This runnable app is the smallest complete example of the architecture in
[`docs/application-architecture.md`](../../docs/application-architecture.md).
It demonstrates strict request/response contracts, scalar operation context,
an app-owned repository/UoW port, a top-level command transaction, an explicit
fail-closed error catalog and a one-call FastAPI route adapter.
The feature router is composed through the single
`app/transport/http/router.py` aggregator; `main.py` never imports feature
routes directly.

Run it from the repository root:

```bash
uv run --with uvicorn uvicorn examples.canonical_app.app.main:app
```

The in-memory infrastructure exists only to make the example and its tests
self-contained. Production applications provide SQLAlchemy repositories and
construct `SQLAlchemyUnitOfWork` around their request-scoped `AsyncSession`.
