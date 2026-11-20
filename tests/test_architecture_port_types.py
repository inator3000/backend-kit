"""The ports rule reports Protocols whose results do not name their type."""

from __future__ import annotations

import itertools
import sys
import textwrap
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from inator_backend_kit.architecture_testing import (
    ArchitectureViolation,
    assert_no_architecture_violations,
    find_port_type_violations,
)

_counter = itertools.count()

type Writer = Callable[[dict[str, str]], str]


@pytest.fixture
def ports_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Writer]:
    """Write ``{relative path: source}`` as a fresh ``<app>.ports`` package."""

    created: list[str] = []

    def write(files: dict[str, str]) -> str:
        app = f"portsapp{next(_counter)}"
        created.append(app)
        root = tmp_path / app
        (root / "ports").mkdir(parents=True)
        (root / "__init__.py").write_text("")
        (root / "ports" / "__init__.py").write_text("")
        for relative, source in files.items():
            path = root / "ports" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(source))
        return f"{app}.ports"

    monkeypatch.syspath_prepend(str(tmp_path))
    yield write
    for name in [name for name in sys.modules if name.split(".")[0] in created]:
        del sys.modules[name]


def _messages(violations: tuple[ArchitectureViolation, ...]) -> list[str]:
    return sorted(violation.message for violation in violations)


ERASED_RESULTS = '''
from collections.abc import Mapping
from typing import Any, Dict, Protocol


class AccountRepository(Protocol):
    async def account(self, account_id: int) -> object: ...
    async def summary(self) -> Any: ...
    async def row(self, account_id: int) -> dict[str, Any]: ...
    async def rows(self) -> list[dict]: ...
    def settings(self) -> Mapping: ...
    def legacy(self) -> Dict: ...
    def maybe(self) -> int | object: ...
    def undeclared(self): ...

    @property
    def current(self) -> Any: ...

    @staticmethod
    def build() -> object: ...
'''


def test_every_erased_port_result_is_reported(ports_package: Writer) -> None:
    package = ports_package({"accounts.py": ERASED_RESULTS})

    assert _messages(find_port_type_violations(package)) == [
        "AccountRepository.account() returns object",
        "AccountRepository.build() returns object",
        "AccountRepository.current() returns Any",
        "AccountRepository.legacy() returns Dict",
        "AccountRepository.maybe() returns int | object",
        "AccountRepository.row() returns dict[str, Any]",
        "AccountRepository.rows() returns list[dict]",
        "AccountRepository.settings() returns Mapping",
        "AccountRepository.summary() returns Any",
        "AccountRepository.undeclared() declares no return type",
    ]


def test_type_aliases_are_judged_by_what_they_stand_for(ports_package: Writer) -> None:
    package = ports_package(
        {
            "catalog.py": '''
            from typing import Protocol

            type Row = dict[str, object]
            type Json = dict[str, Json] | list[Json] | str | int | None


            class Catalog(Protocol):
                def raw(self) -> Row: ...
                def document(self) -> Json: ...
            '''
        }
    )

    assert _messages(find_port_type_violations(package)) == ["Catalog.raw() returns Row"]


def test_typed_ports_and_what_the_rule_does_not_judge_pass(ports_package: Writer) -> None:
    package = ports_package(
        {
            "notes.py": '''
            from collections.abc import Mapping, Sequence
            from dataclasses import dataclass
            from typing import Any, Protocol
            from uuid import UUID


            @dataclass
            class Note:
                id: UUID

                def as_dict(self) -> object:  # not a Protocol
                    return {}


            class NoteRepository(Protocol):
                notes_by_id: Mapping[UUID, Note]

                async def by_id(self, note_id: UUID) -> Note | None: ...
                async def page(self) -> Sequence[Note]: ...
                async def index(self) -> dict[UUID, list[Note]]: ...
                async def flush(self) -> None: ...
                def no_tags(self) -> tuple[()]: ...
                async def save(self, raw: Mapping[str, Any]) -> None: ...
                def _private(self) -> object: ...
                async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...


            class InMemoryNotes(NoteRepository):  # an adapter, not a port
                async def page(self) -> object:
                    return []
            '''
        }
    )

    assert find_port_type_violations(package) == ()


def test_protocol_attributes_are_judged_where_they_are_declared(ports_package: Writer) -> None:
    package = ports_package(
        {
            "uow.py": '''
            from typing import Any, Protocol


            class BaseUnitOfWork(Protocol):
                session: Any


            class NoteUnitOfWork(BaseUnitOfWork, Protocol):
                notes: object
                count: int
            ''',
        }
    )

    assert _messages(find_port_type_violations(package)) == [
        "BaseUnitOfWork.session is typed Any",
        "NoteUnitOfWork.notes is typed object",
    ]


def test_parameters_are_judged_only_on_request(ports_package: Writer) -> None:
    package = ports_package(
        {
            "imports.py": '''
            from collections.abc import Mapping
            from typing import Any, Protocol


            class ImportRepository(Protocol):
                async def mark_done(self, summary: Mapping[str, Any], count: int) -> None: ...
            '''
        }
    )

    assert find_port_type_violations(package) == ()
    assert _messages(find_port_type_violations(package, check_parameters=True)) == [
        "ImportRepository.mark_done() takes summary: Mapping[str, Any]"
    ]


def test_nested_port_packages_are_walked_and_located(ports_package: Writer) -> None:
    source = '''
    from typing import Protocol


    class FarmQueries(Protocol):
        async def dashboard(self) -> object: ...
    '''
    package = ports_package({"farm/__init__.py": "", "farm/queries.py": source})

    (violation,) = find_port_type_violations(package)

    assert violation.rule == "port-erased-type"
    assert violation.path.endswith("ports/farm/queries.py")
    assert violation.line == 6
    assert "FarmQueries.dashboard() returns object" in str(violation)


def test_an_unresolvable_annotation_is_a_violation_not_a_crash(ports_package: Writer) -> None:
    package = ports_package(
        {
            "broken.py": '''
            from __future__ import annotations

            from typing import TYPE_CHECKING, Protocol

            if TYPE_CHECKING:
                from app.missing import Hidden


            class Broken(Protocol):
                def hidden(self) -> Hidden: ...
                def fine(self) -> int: ...
            '''
        }
    )

    (violation,) = find_port_type_violations(package)

    assert violation.message.startswith("Broken.hidden(): annotations cannot be resolved (NameError")


def test_violations_read_through_the_shared_assertion(ports_package: Writer) -> None:
    package = ports_package({"accounts.py": ERASED_RESULTS})

    with pytest.raises(AssertionError, match=r"port-erased-type: AccountRepository.account\(\) returns object"):
        assert_no_architecture_violations(find_port_type_violations(package))


def test_callables_awaitables_and_classes_must_name_their_types(ports_package: Writer) -> None:
    package = ports_package(
        {
            "hooks.py": '''
            from collections.abc import AsyncGenerator, Awaitable, Callable
            from typing import Any, Protocol


            class Note:
                pass


            class Hooks(Protocol):
                def handler(self) -> Callable: ...
                def pending(self) -> Awaitable: ...
                def stream(self) -> AsyncGenerator: ...
                def model(self) -> type: ...
                def parser(self) -> Callable[[Any], int]: ...
                def typed_handler(self) -> Callable[[int, str], Note]: ...
                def typed_pending(self) -> Awaitable[Note]: ...
                def typed_stream(self) -> AsyncGenerator[Note, None]: ...
                def typed_model(self) -> type[Note]: ...
                def any_arguments(self) -> Callable[..., Note]: ...
            '''
        }
    )

    assert _messages(find_port_type_violations(package)) == [
        "Hooks.handler() returns Callable",
        "Hooks.model() returns type",
        "Hooks.parser() returns Callable[[Any], int]",
        "Hooks.pending() returns Awaitable",
        "Hooks.stream() returns AsyncGenerator",
    ]


def test_a_bare_context_manager_erases_what_it_yields(ports_package: Writer) -> None:
    package = ports_package(
        {
            "sessions.py": '''
            from contextlib import AbstractAsyncContextManager, AbstractContextManager
            from typing import AsyncContextManager, ContextManager, Protocol


            class Session:
                pass


            class Sessions(Protocol):
                def open_async(self) -> AbstractAsyncContextManager: ...
                def open_sync(self) -> AbstractContextManager: ...
                def legacy_async(self) -> AsyncContextManager: ...
                def legacy_sync(self) -> ContextManager: ...
                def typed(self) -> AbstractAsyncContextManager[Session]: ...
            '''
        }
    )

    assert _messages(find_port_type_violations(package)) == [
        "Sessions.legacy_async() returns AsyncContextManager",
        "Sessions.legacy_sync() returns ContextManager",
        "Sessions.open_async() returns AbstractAsyncContextManager",
        "Sessions.open_sync() returns AbstractContextManager",
    ]


def test_an_erased_type_one_level_down_is_still_reported(ports_package: Writer) -> None:
    package = ports_package(
        {
            "rows.py": '''
            import abc
            from dataclasses import dataclass
            from typing import (
                TYPE_CHECKING,
                Annotated,
                Any,
                Generic,
                NamedTuple,
                NewType,
                Protocol,
                TypedDict,
                TypeVar,
            )

            from pydantic import BaseModel, Field

            if TYPE_CHECKING:
                from decimal import Decimal

            T = TypeVar("T")
            Opaque = NewType("Opaque", object)
            NoteId = NewType("NoteId", int)


            @dataclass
            class Row:
                key: str
                payload: Any


            @dataclass
            class Page:
                rows: list[Row]
                next: "Page | None"


            class Loose(TypedDict):
                data: Any


            class Pair(NamedTuple):
                left: int
                right: object


            class RowDto(BaseModel):
                key: Annotated[str, Field(max_length=64)]
                payload: Any


            class KeyDto(BaseModel):
                key: str
                extra: "KeyDto | None" = None


            class OuterDto(BaseModel):
                inner: "LaterDto"


            class LaterDto(BaseModel):
                payload: Any


            class PageDto(BaseModel, Generic[T]):
                items: list[T]


            class MixedDto(BaseModel):
                amount: "Decimal"
                payload: Any


            class Rows(Protocol):
                def dto(self, key: str) -> RowDto: ...
                def outer(self) -> OuterDto: ...
                def page_of_any(self) -> PageDto[Any]: ...
                def page_of_later(self) -> PageDto[LaterDto]: ...
                def page_of_keys(self) -> PageDto[KeyDto]: ...
                def mixed(self) -> MixedDto: ...
                def keys(self) -> list[KeyDto]: ...
                def row(self, key: str) -> Row: ...
                def page(self) -> Page: ...
                def loose(self, key: str) -> Loose: ...
                def pair(self) -> Pair: ...
                def opaque(self, key: str) -> Opaque: ...
                def note_id(self) -> NoteId: ...
                def anything(self, key: str) -> T: ...


            class LegacyRows(abc.ABC):
                @abc.abstractmethod
                def find(self, key: str) -> Any: ...
            '''
        }
    )

    assert _messages(find_port_type_violations(package)) == [
        "LegacyRows.find() returns Any",
        "Rows.anything() returns ~T, a type variable nothing binds",
        "Rows.dto() returns RowDto (RowDto.payload is Any)",
        "Rows.loose() returns Loose (Loose.data is Any)",
        "Rows.mixed() returns MixedDto (MixedDto.payload is Any)",
        "Rows.opaque() returns Opaque (Opaque is object)",
        "Rows.outer() returns OuterDto (LaterDto.payload is Any)",
        "Rows.page() returns Page (Row.payload is Any)",
        "Rows.page_of_any() returns PageDto[Any] (PageDto[Any].items is list[Any])",
        "Rows.page_of_later() returns PageDto[LaterDto] (LaterDto.payload is Any)",
        "Rows.pair() returns Pair (Pair.right is object)",
        "Rows.row() returns Row (Row.payload is Any)",
    ]


def test_a_type_variable_the_port_or_a_parameter_binds_is_a_type(
    ports_package: Writer,
) -> None:
    package = ports_package(
        {
            "store.py": '''
            from typing import Protocol, TypeVar

            K = TypeVar("K")
            N = TypeVar("N", bound=int)


            class Store[V](Protocol):
                def value(self) -> V: ...
                def by_kind(self, kind: type[K]) -> K: ...
                def number(self) -> N: ...
                def first[E](self, items: list[E]) -> E: ...
            '''
        }
    )

    assert find_port_type_violations(package) == ()
