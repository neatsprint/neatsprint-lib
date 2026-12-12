"""Round-trip and ordering tests for the tenant export primitives."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, MetaData, String, Table
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from neatsprint_lib import tenancy


def _metadata() -> MetaData:
    metadata = MetaData()
    Table(
        "projects",
        metadata,
        Column("id", PG_UUID(as_uuid=True), primary_key=True),
        Column("tenant_id", PG_UUID(as_uuid=True), nullable=False),
        Column("name", String(80), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
    )
    Table(
        "items",
        metadata,
        Column("id", PG_UUID(as_uuid=True), primary_key=True),
        Column("tenant_id", PG_UUID(as_uuid=True), nullable=False),
        Column("project_id", PG_UUID(as_uuid=True), ForeignKey("projects.id"), nullable=True),
        Column("payload", JSON, nullable=True),
        Column("points", Integer, nullable=True),
    )
    Table(
        "item_tags",
        metadata,
        Column("item_id", PG_UUID(as_uuid=True), ForeignKey("items.id"), primary_key=True),
        Column("tag", String(32), primary_key=True),
    )
    Table(
        "plans",
        metadata,
        Column("code", String(24), primary_key=True),
        Column("max_users", Integer, nullable=False),
    )
    return metadata


def test_only_tenant_tables_are_selected() -> None:
    names = [table.name for table in tenancy.tenant_tables(_metadata())]
    assert names == ["projects", "items", "item_tags"]
    assert "plans" not in names


def test_children_without_tenant_column_belong_to_the_plan() -> None:
    plan = {entry.table.name: entry for entry in tenancy.tenant_plan(_metadata())}
    assert plan["item_tags"].parent is not None
    assert plan["item_tags"].parent.name == "items"
    assert plan["items"].parent is None
    predicate = tenancy._predicate(plan["item_tags"], uuid.uuid4())
    assert "item_tags" in str(predicate.compile(compile_kwargs={"literal_binds": True}))


def test_values_round_trip_through_json() -> None:
    identifier = uuid.uuid4()
    moment = datetime(2026, 12, 12, 10, 15, tzinfo=UTC)
    encoded = tenancy._encode(
        {
            "id": identifier,
            "when": moment,
            "amount": Decimal("12.50"),
            "blob": b"\x00\x01",
            "tags": ["a", identifier],
            "missing": None,
        }
    )
    decoded = json.loads(json.dumps(encoded))
    assert decoded["id"] == str(identifier)
    assert decoded["when"] == moment.isoformat()
    assert decoded["amount"] == "12.50"
    assert decoded["blob"] == {"$b64": "AAE="}
    assert decoded["tags"] == ["a", str(identifier)]


def test_decoding_restores_types_by_column() -> None:
    metadata = _metadata()
    projects = metadata.tables["projects"]
    value = {
        "id": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        "name": "Launch",
        "created_at": "2026-12-12T10:15:00+00:00",
    }
    row = {key: tenancy._decode(item, projects.c[key]) for key, item in value.items()}
    assert isinstance(row["id"], uuid.UUID)
    assert isinstance(row["created_at"], datetime)
    assert row["name"] == "Launch"


def test_nested_json_with_binary_marker_is_decoded() -> None:
    decoded = tenancy._decode_json({"inner": {"$b64": "AAE="}})
    assert decoded == {"inner": b"\x00\x01"}


class _Array:
    def __init__(self, values: list[float]) -> None:
        self._values = values

    def tolist(self) -> list[float]:
        return self._values


def test_vector_like_values_are_encoded_as_lists() -> None:
    encoded = tenancy._encode({"embedding": _Array([0.5, 0.25])})
    assert encoded == {"embedding": [0.5, 0.25]}


def test_line_format_is_one_object_per_row() -> None:
    text = tenancy._line("items", {"id": uuid.uuid4(), "payload": {"key": "value"}})
    assert text.endswith(b"\n")
    payload = json.loads(text)
    assert payload["t"] == "items"
    assert payload["v"]["payload"] == {"key": "value"}


@pytest.mark.asyncio
async def test_import_rejects_a_table_that_is_not_tenant_owned() -> None:
    class Session:
        info: dict[str, str] = {}

        async def execute(self, *_args: object, **_kwargs: object) -> None:
            return None

    line = tenancy._line("plans", {"code": "TEAM", "max_users": 10})
    with pytest.raises(ValueError, match="Unexpected table"):
        await tenancy.import_tenant(
            Session(),  # type: ignore[arg-type]
            uuid.uuid4(),
            _lines(line),
            metadata=_metadata(),
        )


async def _lines(*items: bytes):
    for item in items:
        yield item

class _CaptureSession:
    """Minimal session double: records batched inserts."""

    def __init__(self) -> None:
        self.info: dict[str, str] = {}
        self.rows: list[dict[str, object]] = []

    async def execute(self, _statement: object, params: object = None) -> None:
        if isinstance(params, list):
            self.rows.extend(params)


@pytest.mark.asyncio
async def test_import_handles_lines_split_across_chunks() -> None:
    metadata = _metadata()
    first = tenancy._line("projects", {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "name": "Split",
        "created_at": datetime(2026, 12, 12, tzinfo=UTC).isoformat(),
    })
    second = tenancy._line("items", {"id": uuid.uuid4(), "tenant_id": uuid.uuid4()})
    stream = first + second

    async def chunks():
        yield stream[:20]
        yield stream[20:70]
        yield stream[70:]

    session = _CaptureSession()
    counts = await tenancy.import_tenant(
        session,  # type: ignore[arg-type]
        uuid.uuid4(),
        chunks(),
        metadata=metadata,
    )
    assert counts == {"projects": 1, "items": 1}
    assert len(session.rows) == 2
