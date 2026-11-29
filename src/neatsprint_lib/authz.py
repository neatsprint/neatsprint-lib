"""Route-registration guard: every API route must declare its authorisation.

``require_permission`` tags its dependency with the permission code and
``get_principal`` tags itself as ``authenticated``. This module walks the FastAPI
dependency tree and reports any route that declares neither and is not on the
caller's public allow-list, so a forgotten guard fails CI instead of shipping.

Usage in a service test::

    from neatsprint_lib.authz import assert_authorised_routes
    from neatsprint_task.main import app

    def test_every_route_declares_authz() -> None:
        assert_authorised_routes(
            app,
            public_paths={"/api/v1/tasks/ping"},
            public_prefixes=("/internal/",),
        )
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute

AUTHENTICATED = "authenticated"
PLATFORM_PATHS = frozenset({"/", "/healthz", "/readyz", "/metrics"})


@dataclass(frozen=True)
class RouteGuard:
    path: str
    methods: tuple[str, ...]
    permissions: frozenset[str]

    def __str__(self) -> str:
        methods = ",".join(self.methods) or "ANY"
        return f"{methods} {self.path}"


def _iter_route_objects(app: FastAPI) -> Iterator[Any]:
    """Yield API routes, expanding routers included by newer FastAPI versions."""
    for route in app.router.routes:
        if isinstance(route, APIRoute):
            yield route
            continue
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates):
            for candidate in candidates():
                if getattr(candidate, "dependant", None) is not None:
                    yield candidate
            continue
        routes = getattr(route, "routes", None)
        if routes:
            yield from routes


def _collect(dependant: Any, found: set[str]) -> None:
    for dependency in getattr(dependant, "dependencies", ()):  # pragma: no branch
        permission = getattr(getattr(dependency, "call", None), "__permission__", None)
        if permission:
            found.add(permission)
        _collect(dependency, found)


def route_permissions(route: Any) -> frozenset[str]:
    """Permission codes (or ``authenticated``) declared by a route."""
    found: set[str] = set()
    _collect(route.dependant, found)
    return frozenset(found)


def _is_public(path: str, public_paths: frozenset[str], public_prefixes: tuple[str, ...]) -> bool:
    return path in public_paths or path.startswith(public_prefixes)


def unauthorised_routes(
    app: FastAPI,
    *,
    public_paths: Iterable[str] = (),
    public_prefixes: Iterable[str] = (),
) -> list[RouteGuard]:
    """API routes that declare neither a permission nor explicit public access."""
    paths = frozenset(PLATFORM_PATHS) | frozenset(public_paths)
    prefixes = tuple(public_prefixes)
    offenders: list[RouteGuard] = []
    for route in _iter_route_objects(app):
        path = str(getattr(route, "path", ""))
        if _is_public(path, paths, prefixes):
            continue
        permissions = route_permissions(route)
        if not permissions:
            offenders.append(
                RouteGuard(
                    path=path,
                    methods=tuple(sorted(str(m) for m in getattr(route, "methods", ()))),
                    permissions=permissions,
                )
            )
    return sorted(offenders, key=lambda item: (item.path, item.methods))


def assert_authorised_routes(
    app: FastAPI,
    *,
    public_paths: Iterable[str] = (),
    public_prefixes: Iterable[str] = (),
) -> None:
    """Fail when any route is missing a permission, authentication or allow-list entry."""
    offenders = unauthorised_routes(
        app, public_paths=public_paths, public_prefixes=public_prefixes
    )
    if offenders:
        listing = "\n".join(f"  - {route}" for route in offenders)
        raise AssertionError(
            "Routes without an authz declaration "
            "(add require_permission, Depends(get_principal), or a public allow-list entry):\n"
            f"{listing}"
        )
