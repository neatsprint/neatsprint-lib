from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from neatsprint_lib.auth import Principal
from neatsprint_lib.errors import install_error_handlers
from neatsprint_lib.idempotency import (
    clear_memory,
    fingerprint_payload,
    remember_response,
    replay_if_seen,
)


class Payload(BaseModel):
    title: str


def build_app(calls: list[str], *, delay: float = 0.0) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    async def principal(x_user: str = Header(default="1")) -> Principal:
        return Principal(
            user_id=UUID(int=int(x_user)),
            tenant_id=UUID(int=1),
            session_id=None,
            roles=("MEMBER",),
            permissions=frozenset({"task:item:create"}),
            jti="test",
        )

    @app.post("/items")
    async def create(
        payload: Payload,
        request: Request,
        actor: Principal = Depends(principal),
    ) -> JSONResponse:
        replay = await replay_if_seen(
            request, actor, fingerprint=fingerprint_payload(payload)
        )
        if replay is not None:
            return replay
        if delay:
            await asyncio.sleep(delay)
        calls.append(payload.title)
        response = JSONResponse(
            {"title": payload.title, "calls": len(calls)}, status_code=201
        )
        await remember_response(request, response)
        return response

    return app


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_memory()


def test_replays_same_key_and_payload() -> None:
    calls: list[str] = []
    client = TestClient(build_app(calls))
    headers = {"Idempotency-Key": "create-1"}

    first = client.post("/items", json={"title": "One"}, headers=headers)
    second = client.post("/items", json={"title": "One"}, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json() == second.json()
    assert calls == ["One"]
    assert second.headers.get("Idempotent-Replay") == "true"
    assert second.headers.get("content-type", "").startswith("application/json")


def test_conflicts_when_key_reused_with_another_payload() -> None:
    calls: list[str] = []
    client = TestClient(build_app(calls))
    headers = {"Idempotency-Key": "create-2"}

    client.post("/items", json={"title": "One"}, headers=headers)
    conflict = client.post("/items", json={"title": "Two"}, headers=headers)

    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_key_reused"
    assert calls == ["One"]


def test_keys_are_scoped_per_user() -> None:
    calls: list[str] = []
    client = TestClient(build_app(calls))
    headers = {"Idempotency-Key": "shared"}

    client.post("/items", json={"title": "One"}, headers={**headers, "X-User": "1"})
    client.post("/items", json={"title": "One"}, headers={**headers, "X-User": "2"})

    assert calls == ["One", "One"]


def test_requests_without_a_key_are_not_stored() -> None:
    calls: list[str] = []
    client = TestClient(build_app(calls))

    client.post("/items", json={"title": "One"})
    client.post("/items", json={"title": "One"})

    assert calls == ["One", "One"]


def test_rejects_an_overlong_key() -> None:
    client = TestClient(build_app([]))

    response = client.post(
        "/items",
        json={"title": "One"},
        headers={"Idempotency-Key": "x" * 201},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "malformed_request"


async def test_concurrent_requests_compute_once() -> None:
    calls: list[str] = []
    app = build_app(calls, delay=0.2)
    transport = ASGITransport(app=app)
    headers = {"Idempotency-Key": "race"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first, second = await asyncio.gather(
            client.post("/items", json={"title": "One"}, headers=headers),
            client.post("/items", json={"title": "One"}, headers=headers),
        )

    assert {first.status_code, second.status_code} == {201}
    assert first.json() == second.json()
    assert len(calls) == 1
