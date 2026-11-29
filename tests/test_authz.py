from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI

from neatsprint_lib.auth import Principal, get_principal, require_permission
from neatsprint_lib.authz import (
    assert_authorised_routes,
    route_permissions,
    unauthorised_routes,
)


def build_app() -> FastAPI:
    app = FastAPI()
    admin = require_permission("test:thing:manage")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/guarded")
    async def guarded(_: Principal = Depends(admin)) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/authenticated")
    async def authenticated(_: Principal = Depends(get_principal)) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/public")
    async def public() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/unguarded")
    async def unguarded() -> dict[str, str]:
        return {"ok": "yes"}

    return app


def test_route_permissions_reads_the_dependency_marker() -> None:
    app = build_app()
    routes = {route.path: route for route in app.routes if getattr(route, "path", None)}

    assert "test:thing:manage" in route_permissions(routes["/guarded"])
    assert route_permissions(routes["/authenticated"]) == frozenset({"authenticated"})
    assert route_permissions(routes["/unguarded"]) == frozenset()


def test_platform_routes_are_ignored() -> None:
    offenders = unauthorised_routes(build_app(), public_paths={"/public"})

    assert [route.path for route in offenders] == ["/unguarded"]


def test_public_prefixes_are_allowed() -> None:
    app = build_app()

    @app.get("/internal/health")
    async def internal() -> dict[str, str]:
        return {"ok": "yes"}

    offenders = unauthorised_routes(
        app, public_paths={"/public"}, public_prefixes=("/internal/",)
    )

    assert [route.path for route in offenders] == ["/unguarded"]


def test_assertion_message_lists_the_offenders() -> None:
    app = build_app()

    @app.post("/also-unguarded")
    async def also() -> None:
        return None

    try:
        assert_authorised_routes(app, public_paths={"/public"})
    except AssertionError as exc:
        message = str(exc)
    else:  # pragma: no cover - the assertion must fail
        raise AssertionError("expected the authz assertion to fail")

    assert "/unguarded" in message
    assert "/also-unguarded" in message
    assert "POST /also-unguarded" in message


def test_all_declared_routes_pass() -> None:
    app = build_app()
    app.router.routes = [
        route
        for route in app.router.routes
        if getattr(route, "path", None) != "/unguarded"
    ]

    assert_authorised_routes(app, public_paths={"/public"})


def test_included_router_routes_are_inspected() -> None:
    app = FastAPI()
    router = APIRouter()
    view = require_permission("router:item:view")

    @router.get("/guarded")
    async def included_guarded(_: Principal = Depends(view)) -> dict[str, str]:
        return {"ok": "yes"}

    @router.get("/open")
    async def included_open() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router, prefix="/api/v1")

    offenders = unauthorised_routes(app)

    assert [route.path for route in offenders] == ["/api/v1/open"]


def test_get_principal_marker_is_stable() -> None:
    principal = Principal(
        user_id=uuid4(),
        tenant_id=uuid4(),
        session_id=None,
        roles=("MEMBER",),
        permissions=frozenset(),
        jti="test",
    )

    assert principal.can("missing") is False
