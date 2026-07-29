from __future__ import annotations

import base64
import inspect as python_inspect
import json
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Integer, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit.pagination import (
    CountedCursorPage,
    CursorCodec,
    CursorError,
    CursorNamespaceMismatch,
    CursorPage,
    CursorShapeMismatch,
    CursorSortMismatch,
    CursorVersionMismatch,
    apply_keyset,
    build_counted_cursor_page,
    build_cursor_page,
    keyset_predicate,
    make_page_size_dependency,
)


def test_cursor_round_trip_for_every_supported_type() -> None:
    timestamp = datetime(2026, 7, 16, 18, 30, tzinfo=timezone.utc)
    day = date(2026, 7, 16)
    identifier = uuid4()
    codec = CursorCodec(
        namespace="labs.results",
        sort="measured_at_desc",
        key_types=(datetime, date, int, str, type(identifier)),
    )

    cursor = codec.encode(timestamp, day, 42, "raw marker", identifier)

    assert codec.decode(cursor) == (timestamp, day, 42, "raw marker", identifier)
    assert "+" not in cursor and "/" not in cursor and "=" not in cursor


def test_cursor_accepts_uuid_subclasses_returned_by_database_drivers() -> None:
    class DriverUUID(UUID):
        pass

    identifier = DriverUUID(str(uuid4()))
    codec = CursorCodec(
        namespace="transactions",
        sort="occurred_at_desc",
        key_types=(UUID,),
    )

    cursor = codec.encode(identifier)
    decoded = codec.decode(cursor)

    assert decoded == (identifier,)
    assert type(decoded[0]) is UUID


@pytest.mark.parametrize(
    ("target", "error_type", "error_code"),
    [
        (
            CursorCodec(namespace="other", sort="created_desc", key_types=(int,)),
            CursorNamespaceMismatch,
            "cursor_namespace_mismatch",
        ),
        (
            CursorCodec(namespace="items", sort="name_asc", key_types=(int,)),
            CursorSortMismatch,
            "cursor_sort_mismatch",
        ),
        (
            CursorCodec(
                namespace="items", sort="created_desc", key_types=(int,), version=2
            ),
            CursorVersionMismatch,
            "cursor_version_mismatch",
        ),
    ],
)
def test_cursor_contract_mismatches_are_explicit(
    target: CursorCodec,
    error_type: type[Exception],
    error_code: str,
) -> None:
    source = CursorCodec(namespace="items", sort="created_desc", key_types=(int,))
    cursor = source.encode(10)

    with pytest.raises(error_type) as raised:
        target.decode(cursor)
    assert raised.value.code == error_code

    with pytest.raises(HTTPException) as http_error:
        target.decode_or_422(cursor)
    assert http_error.value.status_code == 422
    assert http_error.value.detail["code"] == error_code


def test_signed_cursor_rejects_tampering_and_wrong_secret() -> None:
    codec = CursorCodec(
        namespace="conditions",
        sort="date_desc",
        key_types=(date, int),
        secret="correct-secret",
    )
    cursor = codec.encode(date(2026, 7, 16), 99)
    payload, signature = cursor.split(".")

    replacement = "A" if payload[0] != "A" else "B"
    with pytest.raises(ValueError, match="signature"):
        codec.decode(f"{replacement}{payload[1:]}.{signature}")
    with pytest.raises(ValueError, match="signature"):
        CursorCodec(
            namespace="conditions",
            sort="date_desc",
            key_types=(date, int),
            secret="wrong-secret",
        ).decode(cursor)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("v", True, "version must be an integer"),
        ("n", 123, "namespace must be a string"),
        ("s", ["created_desc"], "sort must be a string"),
    ],
)
def test_cursor_metadata_types_are_strict(
    field: str, value: object, message: str
) -> None:
    payload = {"v": 1, "n": "items", "s": "created_desc", "k": [["int", "1"]]}
    payload[field] = value
    encoded = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )
    codec = CursorCodec(namespace="items", sort="created_desc", key_types=(int,))

    with pytest.raises(CursorShapeMismatch, match=message):
        codec.decode(encoded)


def test_cursor_rejects_wrong_shape_type_and_naive_datetime() -> None:
    codec = CursorCodec(namespace="logs", sort="time_desc", key_types=(datetime, int))
    with pytest.raises(ValueError, match="timezone"):
        codec.encode(datetime(2026, 7, 16, 12, 0), 1)
    with pytest.raises(TypeError, match="must be int"):
        codec.encode(datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc), "1")

    another = CursorCodec(namespace="logs", sort="time_desc", key_types=(datetime, str))
    with pytest.raises(CursorShapeMismatch, match="must be str"):
        another.decode(
            codec.encode(datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc), 1)
        )


@pytest.mark.parametrize("cursor", ["", "%%%", "bm90LWpzb24"])
def test_cursor_rejects_empty_base64_and_non_json_payloads(cursor: str) -> None:
    codec = CursorCodec(namespace="logs", sort="id_desc", key_types=(int,))
    with pytest.raises(CursorError):
        codec.decode(cursor)


def test_cursor_page_uses_limit_plus_one_and_last_visible_row() -> None:
    page = build_cursor_page(
        [9, 8, 7, 6], page_size=3, cursor_for=lambda row: f"c{row}"
    )
    assert page == CursorPage[int](items=[9, 8, 7], next_cursor="c7", has_more=True)
    assert page.model_dump() == {
        "items": [9, 8, 7],
        "next_cursor": "c7",
        "has_more": True,
    }

    final_page = build_cursor_page([2, 1], page_size=3, cursor_for=str)
    assert final_page.items == [2, 1]
    assert final_page.next_cursor is None
    assert final_page.has_more is False


def test_counted_cursor_page_uses_explicit_endpoint_total() -> None:
    page = build_counted_cursor_page(
        [9, 8, 7, 6],
        page_size=3,
        cursor_for=lambda row: f"c{row}",
        total=11_339,
    )

    assert page == CountedCursorPage[int](
        items=[9, 8, 7],
        next_cursor="c7",
        has_more=True,
        total=11_339,
    )
    assert page.model_dump() == {
        "items": [9, 8, 7],
        "next_cursor": "c7",
        "has_more": True,
        "total": 11_339,
    }

    continuation = build_counted_cursor_page(
        [2, 1],
        page_size=3,
        cursor_for=str,
        total=None,
    )
    assert continuation.model_dump() == {
        "items": [2, 1],
        "next_cursor": None,
        "has_more": False,
        "total": None,
    }


def test_page_size_dependency_exposes_fastapi_bounds() -> None:
    dependency = make_page_size_dependency(default=25, minimum=5, maximum=80)
    parameter = python_inspect.signature(dependency).parameters["limit"]
    query = parameter.default

    assert query.default == 25
    assert any(getattr(item, "ge", None) == 5 for item in query.metadata)
    assert any(getattr(item, "le", None) == 80 for item in query.metadata)
    assert dependency(40) == 40

    with pytest.raises(ValueError):
        make_page_size_dependency(default=101, maximum=100)


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group: Mapped[int] = mapped_column(Integer)


def test_keyset_helpers_execute_lexicographic_descending_query() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Item(id=1, group=1),
                Item(id=2, group=1),
                Item(id=3, group=2),
                Item(id=4, group=2),
                Item(id=5, group=3),
            ]
        )
        session.commit()

        first = session.scalars(
            apply_keyset(
                select(Item),
                columns=(Item.group, Item.id),
                page_size=2,
                direction="desc",
            )
        ).all()
        assert [(item.group, item.id) for item in first] == [(3, 5), (2, 4), (2, 3)]

        after = session.scalars(
            apply_keyset(
                select(Item),
                columns=(Item.group, Item.id),
                values=(2, 4),
                page_size=10,
                direction="desc",
            )
        ).all()
        assert [(item.group, item.id) for item in after] == [(2, 3), (1, 2), (1, 1)]

        mixed = session.scalars(
            apply_keyset(
                select(Item),
                columns=(Item.group, Item.id),
                values=(1, 2),
                page_size=10,
                direction=("asc", "desc"),
            )
        ).all()
        assert [(item.group, item.id) for item in mixed] == [
            (1, 1),
            (2, 4),
            (2, 3),
            (3, 5),
        ]


def test_keyset_predicate_rejects_unsafe_ambiguous_inputs() -> None:
    with pytest.raises(ValueError, match="equal non-zero"):
        keyset_predicate((Item.id,), ())
    with pytest.raises(ValueError, match="cannot be null"):
        keyset_predicate((Item.id,), (None,))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="one asc/desc"):
        keyset_predicate((Item.group, Item.id), (1, 2), direction=("asc",))
