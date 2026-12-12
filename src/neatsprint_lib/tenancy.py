"""Tenant-scoped export, import and purge primitives.

A tenant's data spans every service, and no service may read another service's database. Each
service therefore owns a small surface built on these helpers: stream its own tenant rows as NDJSON,
load them back, or delete them. Core orchestrates the services and owns the archive.

Design rules enforced here:

* Every operation binds the session to one tenant, so PostgreSQL RLS applies even though the
  endpoint is not a user request.
* Tables are discovered from ``Base.metadata`` by the presence of a ``tenant_id`` column and ordered
  with SQLAlchemy's dependency sort, so imports insert parents before children and purges delete
  children before parents.
* Values round-trip through JSON without loss: UUIDs, timestamps, dates, times, decimals, bytes and
  JSONB documents keep their types.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import Column, MetaData, Table, delete, insert, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.sqltypes import Date, DateTime, LargeBinary, Numeric, Time

from neatsprint_lib.db import bind_tenant

TENANT_COLUMN = "tenant_id"
BATCH_SIZE = 500


@dataclass(frozen=True)
class TenantTable:
    """One table in a tenant snapshot.

    ``parent`` is set for tables that carry no ``tenant_id`` of their own and belong to a tenant
    through a single-column foreign key (credentials, role assignments, device commands, ...).
    Such rows are selected through the parent's tenant filter.
    """

    table: Table
    parent: Table | None = None
    link: Column[Any] | None = None


def tenant_plan(metadata: MetaData) -> list[TenantTable]:
    """Every table holding a tenant's data, in dependency order (parents first).

    Seeds are tables with ``tenant_id``. Tables with a single-column foreign key to a seed are
    included as children, because dropping them would either lose identity (credentials, role
    assignments, MFA) or leak rows on purge (device commands, audit details).
    """
    ordered = metadata.sorted_tables
    seeds = [table for table in ordered if TENANT_COLUMN in table.c]
    seed_names = {table.name for table in seeds}
    plan: list[TenantTable] = [TenantTable(table=table) for table in seeds]
    for table in ordered:
        if table.name in seed_names:
            continue
        for constraint in table.foreign_key_constraints:
            columns = list(constraint.columns)
            if len(columns) != 1:
                continue
            referred = constraint.referred_table
            if referred.name in seed_names:
                plan.append(
                    TenantTable(table=table, parent=referred, link=columns[0])
                )
                break
    order = {table.name: index for index, table in enumerate(ordered)}
    return sorted(plan, key=lambda item: order[item.table.name])


def tenant_tables(metadata: MetaData) -> list[Table]:
    """Tenant-owned tables (including FK children) in dependency order."""
    return [item.table for item in tenant_plan(metadata)]


def _predicate(entry: TenantTable, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    if entry.parent is None:
        return entry.table.c[TENANT_COLUMN] == tenant_id
    assert entry.link is not None
    parent_key = next(iter(entry.link.foreign_keys)).column
    parents = select(parent_key).where(
        entry.parent.c[TENANT_COLUMN] == tenant_id
    )
    return entry.link.in_(parents)


def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "tolist") and callable(value.tolist):
        return _encode(value.tolist())
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if isinstance(value, set):
        return sorted(_encode(item) for item in value)
    return str(value)


def _decode_json(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$b64"}:
            return base64.b64decode(value["$b64"])
        return {key: _decode_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_json(item) for item in value]
    return value


def _decode(value: Any, column: Column[Any]) -> Any:
    if value is None:
        return None
    column_type = column.type
    if isinstance(column_type, PG_UUID):
        return uuid.UUID(value) if isinstance(value, str) else value
    if isinstance(column_type, DateTime):
        return datetime.fromisoformat(value) if isinstance(value, str) else value
    if isinstance(column_type, Date):
        return date.fromisoformat(value) if isinstance(value, str) else value
    if isinstance(column_type, Time):
        return time.fromisoformat(value) if isinstance(value, str) else value
    if isinstance(column_type, Numeric):
        return Decimal(value) if isinstance(value, str) else value
    if isinstance(column_type, LargeBinary):
        return base64.b64decode(value["$b64"]) if isinstance(value, dict) else value
    if "VECTOR" in type(column_type).__name__.upper():
        return _decode_vector(value)
    return _decode_json(value)


def _decode_vector(value: Any) -> list[float]:
    if isinstance(value, str):
        return [float(item) for item in value.strip("[]").split(",") if item.strip()]
    return [float(item) for item in value]


def _line(table: str, row: dict[str, Any]) -> bytes:
    payload = {"t": table, "v": {key: _encode(value) for key, value in row.items()}}
    return (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


async def export_tenant(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    metadata: MetaData,
    exclude: Iterable[str] = (),
) -> AsyncIterator[bytes]:
    """Yield the tenant's rows as NDJSON, one line per row, ordered by table dependency."""
    bind_tenant(session, tenant_id)
    skipped = set(exclude)
    for entry in tenant_plan(metadata):
        if entry.table.name in skipped:
            continue
        result = await session.stream(
            select(entry.table).where(_predicate(entry, tenant_id))
        )
        async for row in result.mappings():
            yield _line(entry.table.name, dict(row))


async def import_tenant(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    lines: AsyncIterable[bytes],
    *,
    metadata: MetaData,
    exclude: Iterable[str] = (),
) -> dict[str, int]:
    """Insert NDJSON rows for one tenant. Raises on unknown tables or duplicate keys."""
    bind_tenant(session, tenant_id)
    skipped = set(exclude)
    allowed = {entry.table.name: entry for entry in tenant_plan(metadata)}
    counts: dict[str, int] = {}
    batch: list[dict[str, Any]] = []
    current: Table | None = None

    async def flush() -> None:
        nonlocal batch, current
        if current is not None and batch:
            await session.execute(insert(current), batch)
            counts[current.name] = counts.get(current.name, 0) + len(batch)
        batch = []

    async def handle(raw: bytes) -> None:
        nonlocal current
        text = raw.strip()
        if not text:
            return
        payload = json.loads(text)
        name = payload.get("t")
        entry = allowed.get(name)
        if entry is None or name in skipped:
            raise ValueError(f"Unexpected table in archive: {name!r}")
        table = entry.table
        if current is not None and table.name != current.name:
            await flush()
        current = table
        values = payload.get("v") or {}
        row: dict[str, Any] = {}
        for column_name, value in values.items():
            column = table.c.get(column_name)
            if column is None:
                raise ValueError(f"Unexpected column {name}.{column_name}")
            row[column_name] = _decode(value, column)
        if TENANT_COLUMN in table.c:
            row[TENANT_COLUMN] = tenant_id
        batch.append(row)
        if len(batch) >= BATCH_SIZE:
            await flush()

    # HTTP chunks do not respect line boundaries: buffer until a newline before parsing.
    buffer = bytearray()
    async for chunk in lines:
        buffer.extend(chunk)
        while (index := buffer.find(b"\n")) >= 0:
            await handle(bytes(buffer[:index]))
            del buffer[: index + 1]
    if buffer.strip():
        await handle(bytes(buffer))
    await flush()
    return counts


async def purge_tenant(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    metadata: MetaData,
    exclude: Iterable[str] = (),
) -> dict[str, int]:
    """Delete every tenant-owned row, children before parents."""
    bind_tenant(session, tenant_id)
    skipped = set(exclude)
    counts: dict[str, int] = {}
    for entry in reversed(tenant_plan(metadata)):
        if entry.table.name in skipped:
            continue
        result = await session.execute(
            delete(entry.table).where(_predicate(entry, tenant_id))
        )
        counts[entry.table.name] = int(getattr(result, "rowcount", 0) or 0)
    return counts


async def tenant_row_counts(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    metadata: MetaData,
    exclude: Iterable[str] = (),
) -> dict[str, int]:
    """Row counts per tenant table, used by restore verification."""
    from sqlalchemy import func

    bind_tenant(session, tenant_id)
    skipped = set(exclude)
    counts: dict[str, int] = {}
    for entry in tenant_plan(metadata):
        if entry.table.name in skipped:
            continue
        total = await session.scalar(
            select(func.count()).select_from(entry.table).where(
                _predicate(entry, tenant_id)
            )
        )
        counts[entry.table.name] = int(total or 0)
    return counts
