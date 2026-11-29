"""Idempotency-Key replay and conflict handling for mutating endpoints.

Handlers call the helpers explicitly *after* authentication, so a replayed response
can never bypass a permission check:

    replay = await replay_if_seen(request, principal, fingerprint=...)
    if replay is not None:
        return replay

    ... perform the mutation, commit ...

    response = JSONResponse(...)
    await remember_response(request, response)
    return response

Semantics (API_SPEC §1.5):

- same key + same fingerprint  -> replay the stored status, body and content type
- same key + different payload -> ``409 idempotency_key_reused``
- same key still in flight     -> ``409 idempotency_in_progress`` after a short wait

Entries are scoped to tenant, user, method and path, so a key is never shared across
users or endpoints. Redis is used when ``app.state.settings.redis_url`` is configured;
otherwise a process-local store keeps the same semantics for tests and single-node
deployments.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from pydantic import BaseModel
from redis.asyncio import Redis

from neatsprint_lib.auth import Principal
from neatsprint_lib.errors import ApiError

logger = logging.getLogger(__name__)

HEADER = "Idempotency-Key"
TTL_SECONDS = 24 * 60 * 60
IN_PROGRESS_SECONDS = 30
MAX_KEY_LENGTH = 200
MAX_BODY_BYTES = 256 * 1024
WAIT_ATTEMPTS = 30
WAIT_INTERVAL = 0.1
PREFIX = "idem:"
REPLAY_HEADER = "Idempotent-Replay"
REPLAYED_HEADERS = ("content-type", "etag", "location")

_memory: dict[str, tuple[float, dict[str, Any]]] = {}
_clients: dict[str, Redis] = {}


class _Entry:
    __slots__ = ("fingerprint", "storage_key")

    def __init__(self, fingerprint: str, storage_key: str) -> None:
        self.fingerprint = fingerprint
        self.storage_key = storage_key


class _MemoryStore:
    async def get(self, key: str) -> dict[str, Any] | None:
        entry = _memory.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            _memory.pop(key, None)
            return None
        return value

    async def claim(self, key: str, value: dict[str, Any]) -> bool:
        if await self.get(key) is not None:
            return False
        _memory[key] = (time.monotonic() + IN_PROGRESS_SECONDS, value)
        return True

    async def put(self, key: str, value: dict[str, Any]) -> None:
        _memory[key] = (time.monotonic() + TTL_SECONDS, value)


class _RedisStore:
    def __init__(self, client: Redis) -> None:
        self.client = client

    async def get(self, key: str) -> dict[str, Any] | None:
        try:
            raw = await self.client.get(PREFIX + key)
        except Exception:  # noqa: BLE001 - degrade to no replay on a cache outage
            logger.debug("idempotency read failed", exc_info=True)
            return None
        return None if raw is None else json.loads(raw)

    async def claim(self, key: str, value: dict[str, Any]) -> bool:
        try:
            return bool(
                await self.client.set(
                    PREFIX + key,
                    json.dumps(value),
                    nx=True,
                    ex=IN_PROGRESS_SECONDS,
                )
            )
        except Exception:  # noqa: BLE001
            logger.debug("idempotency claim failed", exc_info=True)
            return True

    async def put(self, key: str, value: dict[str, Any]) -> None:
        try:
            await self.client.set(PREFIX + key, json.dumps(value), ex=TTL_SECONDS)
        except Exception:  # noqa: BLE001
            logger.debug("idempotency write failed", exc_info=True)


def _store(request: Request) -> _MemoryStore | _RedisStore:
    settings = getattr(request.app.state, "settings", None)
    url = getattr(settings, "redis_url", None)
    if not url:
        return _MemoryStore()
    client = _clients.get(url)
    if client is None:
        client = Redis.from_url(url, decode_responses=True)
        _clients[url] = client
    return _RedisStore(client)


def _storage_key(principal: Principal, request: Request, key: str) -> str:
    digest = hashlib.sha256(
        f"{request.method}:{request.url.path}:{key}".encode()
    ).hexdigest()
    return f"{principal.tenant_id}:{principal.user_id}:{digest}"


def fingerprint_payload(payload: BaseModel) -> str:
    """Stable fingerprint for a JSON body, independent of key order and formatting."""
    encoded = json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def fingerprint_values(*parts: object) -> str:
    """Stable fingerprint for multipart fields (for example capture metadata)."""
    encoded = json.dumps(parts, default=str, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _default_fingerprint(request: Request) -> str:
    body = await request.body()
    digest = hashlib.sha256()
    digest.update(request.method.encode())
    digest.update(b" ")
    digest.update(request.url.path.encode())
    digest.update(b"?")
    digest.update(request.url.query.encode())
    digest.update(b"\n")
    digest.update(body)
    return digest.hexdigest()


def _replay(stored: dict[str, Any], fingerprint: str) -> Response | None:
    if stored.get("fingerprint") != fingerprint:
        raise ApiError(
            409,
            "idempotency_key_reused",
            "That Idempotency-Key was already used with a different request body.",
        )
    if stored.get("state") != "done":
        return None
    response = Response(
        content=str(stored.get("body", "")).encode(),
        status_code=int(stored["status"]),
    )
    for name, value in (stored.get("headers") or {}).items():
        if name in REPLAYED_HEADERS:
            response.headers[name] = value
    response.headers[REPLAY_HEADER] = "true"
    return response


async def replay_if_seen(
    request: Request,
    principal: Principal,
    *,
    fingerprint: str | None = None,
) -> Response | None:
    """Return the stored response for this key, or ``None`` to execute the handler.

    Raises ``ApiError`` when the key was reused with another payload or when the
    original request is still in flight.
    """
    raw_key = (request.headers.get(HEADER) or "").strip()
    if not raw_key:
        return None
    if len(raw_key) > MAX_KEY_LENGTH:
        raise ApiError(
            400,
            "malformed_request",
            f"The {HEADER} header must be at most {MAX_KEY_LENGTH} characters.",
        )
    seen = fingerprint or await _default_fingerprint(request)
    storage_key = _storage_key(principal, request, raw_key)
    request.state.idempotency = _Entry(seen, storage_key)
    store = _store(request)

    stored = await store.get(storage_key)
    replayed = _replay(stored, seen) if stored is not None else None
    if replayed is not None:
        return replayed

    claimed = await store.claim(
        storage_key, {"state": "processing", "fingerprint": seen}
    )
    if claimed:
        return None

    for _ in range(WAIT_ATTEMPTS):
        await asyncio.sleep(WAIT_INTERVAL)
        stored = await store.get(storage_key)
        replayed = _replay(stored, seen) if stored is not None else None
        if replayed is not None:
            return replayed

    raise ApiError(
        409,
        "idempotency_in_progress",
        "A request with this Idempotency-Key is still being processed. Retry shortly.",
    )


async def remember_response(request: Request, response: Response) -> None:
    """Store a completed response for the key used by this request, when there is one."""
    entry: _Entry | None = getattr(request.state, "idempotency", None)
    if entry is None:
        return
    if response.status_code >= 500:
        return
    body = getattr(response, "body", None)
    if body is None or len(body) > MAX_BODY_BYTES:
        return
    headers = {
        name: response.headers[name]
        for name in REPLAYED_HEADERS
        if name in response.headers
    }
    await _store(request).put(
        entry.storage_key,
        {
            "state": "done",
            "fingerprint": entry.fingerprint,
            "status": response.status_code,
            "headers": headers,
            "body": body.decode("utf-8", "replace"),
        },
    )


def clear_memory() -> None:
    """Drop the process-local store (tests only)."""
    _memory.clear()
