"""Physically separated ASGI apps:
- Public app (127.0.0.1:8765): OAuth 2.1 + `/mcp` + `/health` ONLY (tunnel target).
- Admin app  (127.0.0.1:8766): Local Dispatcher `/api/*` + `/health` ONLY (never tunneled).
"""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .auth import PersonalOAuth
from .chat_api import chat_routes
from .config import Settings
from .engine import DotBridgeEngine
from .errors import BridgeError
from .mcp_server import create_mcp
from .notifier import normalize_paseo_agent_id

MAX_REQUEST_BYTES = 512 * 1024


class _TaskCreateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=32000)
    skill_names: list[str] = Field(default_factory=list, max_length=16)
    context_refs: list[str] = Field(default_factory=list, max_length=32)
    max_attempts: int = Field(default=3, ge=1, le=10)


class _BatchCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    channel: str = Field(default="default", min_length=1, max_length=128)
    instructions: str = Field(default="", max_length=16000)
    request_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    notify_paseo_agent_id: str | None = Field(default=None, max_length=128)
    # None = follow the server's pilot default; True/False = explicit request.
    persistent: bool | None = None
    tasks: list[_TaskCreateItem] = Field(min_length=1, max_length=100)

    @field_validator("notify_paseo_agent_id", mode="before")
    @classmethod
    def clean_notify_agent_id(cls, value: Any) -> str | None:
        return normalize_paseo_agent_id(value)


class RequestGuard:
    """Enforce request body caps, security headers, and strict origin checks."""

    def __init__(self, app, *, allowed_origins: set[str], block_cross_origin_all: bool = False):
        self.app = app
        self.allowed_origins = allowed_origins
        self.block_cross_origin_all = block_cross_origin_all

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        origin = headers.get(b"origin", b"").decode("latin-1")
        if (
            (self.block_cross_origin_all or scope["path"].startswith("/api/"))
            and origin
            and origin not in self.allowed_origins
        ):
            await JSONResponse({"code": "origin_rejected", "message": "Origin not allowed."}, 403)(
                scope, receive, send
            )
            return
        try:
            declared_length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            declared_length = MAX_REQUEST_BYTES + 1
        if declared_length > MAX_REQUEST_BYTES or declared_length < 0:
            await JSONResponse(
                {"code": "body_too_large", "message": "Request body is too large."}, 413
            )(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > MAX_REQUEST_BYTES:
                await JSONResponse(
                    {"code": "body_too_large", "message": "Request body is too large."}, 413
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def secured_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ]
            await send(message)

        await self.app(scope, replay, secured_send)


def _invalid_json():
    raise ValueError("Non-finite JSON number")


async def _parse_json(request: Request) -> Any:
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise BridgeError("invalid_content_type", "Expected application/json.", 415)
    try:
        return json.loads(await request.body(), parse_constant=lambda _: _invalid_json())
    except (ValueError, UnicodeError, RecursionError):
        raise BridgeError("invalid_json", "Expected a valid JSON request body.", 400) from None


def create_public_app(
    settings: Settings,
    *,
    engine: DotBridgeEngine | None = None,
    start_worker: bool = True,
) -> Starlette:
    """Create the tunnel-facing ASGI app (127.0.0.1:public_port).

    Exposes ONLY `/health`, OAuth endpoints (`/authorize`, `/consent`, `/token`, `/revoke`,
    `/.well-known/*`), and `/mcp`. Local admin `/api/*` routes are NOT registered here.
    """
    engine = engine or DotBridgeEngine(settings)
    auth = PersonalOAuth(
        db_path=settings.db_path,
        public_base_url=settings.public_base_url,
        owner_key=settings.owner_key,
        redirect_uris=settings.all_redirect_uris,
        client_id=settings.client_id,
        owner_user_id=settings.owner_user_id,
        defer_initialize=True,
    )
    auth.on_revoke = engine.revoke_subscriptions
    mcp = create_mcp(engine, auth)
    public = urlsplit(settings.public_base_url)
    local_origins = {
        f"http://127.0.0.1:{settings.public_port}",
        f"http://localhost:{settings.public_port}",
        f"http://[::1]:{settings.public_port}",
    }
    allowed_hosts = list({public.hostname, "127.0.0.1", "localhost", "::1"})
    mcp_app = mcp.http_app(
        path="/mcp",
        json_response=True,
        stateless_http=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=[settings.public_base_url, *local_origins],
    )

    async def health(request: Request):
        return JSONResponse({"status": "ok", "role": "public-mcp"})

    @asynccontextmanager
    async def lifespan(app):
        await engine.initialize()  # Check queue DB isolation before touching OAuth tables.
        await asyncio.to_thread(auth.initialize)
        async with mcp_app.router.lifespan_context(mcp_app):
            try:
                if start_worker:
                    await engine.start()
                yield
            finally:
                if start_worker:
                    await engine.close()

    app = Starlette(
        routes=[
            Route("/health", health),
            Mount("/", app=mcp_app),
        ],
        lifespan=lifespan,
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts),
            Middleware(RequestGuard, allowed_origins={settings.public_base_url, *local_origins}),
        ],
    )
    app.state.engine = engine
    app.state.auth = auth
    app.state.mcp = mcp
    return app


def create_admin_app(
    settings: Settings,
    *,
    engine: DotBridgeEngine | None = None,
) -> Starlette:
    """Create the loopback-only Dispatcher Admin ASGI app (127.0.0.1:admin_port).

    Exposes ONLY `/health` and Bearer-authenticated `/api/*` endpoints. Never mounted on
    the tunnel-facing port.
    """
    engine = engine or DotBridgeEngine(settings)
    local_origins = {
        f"http://127.0.0.1:{settings.admin_port}",
        f"http://localhost:{settings.admin_port}",
        f"http://[::1]:{settings.admin_port}",
    }
    allowed_hosts = ["127.0.0.1", "localhost", "::1"]

    def authorize(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(
            token.encode("utf-8"), settings.api_key.encode("utf-8")
        ):
            raise BridgeError("unauthorized", "Invalid or missing admin API key.", 401)

    async def health(request: Request):
        return JSONResponse({"status": "ok", "role": "local-admin"})

    async def create_batch(request: Request):
        authorize(request)
        payload = await _parse_json(request)
        try:
            req = _BatchCreateRequest.model_validate(payload)
        except ValidationError as exc:
            raise BridgeError("invalid_batch", str(exc), 422) from None
        batch = await engine.enqueue_batch(
            title=req.title,
            channel=req.channel,
            instructions=req.instructions,
            metadata=req.metadata,
            request_id=req.request_id,
            notify_paseo_agent_id=req.notify_paseo_agent_id,
            persistent=req.persistent,
            tasks=[t.model_dump() for t in req.tasks],
        )
        return JSONResponse(batch, status_code=202)

    async def list_batches(request: Request):
        authorize(request)
        try:
            limit = int(request.query_params.get("limit", "20"))
        except ValueError:
            raise BridgeError("invalid_query", "limit must be an integer.", 422) from None
        return JSONResponse({"batches": await engine.store.list_batches(limit=limit)})

    async def get_batch(request: Request):
        authorize(request)
        return JSONResponse(await engine.store.get_batch(request.path_params["batch_id"]))

    async def cancel_batch(request: Request):
        authorize(request)
        res = await engine.store.cancel_batch(request.path_params["batch_id"])
        if res.get("cancelled"):
            engine.wake_worker()
        return JSONResponse(res)

    async def get_task(request: Request):
        authorize(request)
        return JSONResponse(await engine.store.get_task(request.path_params["task_id"]))

    async def list_subscriptions(request: Request):
        authorize(request)
        return JSONResponse(
            {"subscriptions": await engine.store.list_subscriptions(engine.owner_user_id)}
        )

    async def delete_subscription(request: Request):
        authorize(request)
        deleted = await engine.store.delete_subscription_by_id(
            request.path_params["subscription_id"], engine.owner_user_id
        )
        return JSONResponse({"deleted": deleted})

    async def list_wake_logs(request: Request):
        authorize(request)
        return JSONResponse({"wake_logs": await engine.store.list_wake_logs()})

    async def bridge_error(request: Request, exc: BridgeError):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse(
            {"code": exc.code, "message": exc.message}, exc.status_code, headers=headers
        )

    @asynccontextmanager
    async def lifespan(app):
        await engine.initialize()
        yield

    app = Starlette(
        routes=[
            Route("/health", health),
            Route("/api/batches", create_batch, methods=["POST"]),
            Route("/api/batches", list_batches, methods=["GET"]),
            Route("/api/batches/{batch_id}", get_batch, methods=["GET"]),
            Route("/api/batches/{batch_id}/cancel", cancel_batch, methods=["POST"]),
            Route("/api/tasks/{task_id}", get_task, methods=["GET"]),
            Route("/api/subscriptions", list_subscriptions, methods=["GET"]),
            Route("/api/subscriptions/{subscription_id}", delete_subscription, methods=["DELETE"]),
            Route("/api/wake-log", list_wake_logs, methods=["GET"]),
            # Registered only when a chat_key is configured.
            *(chat_routes(settings, engine) if getattr(settings, "chat_key", None) else []),
        ],
        lifespan=lifespan,
        exception_handlers={BridgeError: bridge_error},
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts),
            Middleware(RequestGuard, allowed_origins=local_origins, block_cross_origin_all=True),
        ],
    )
    app.state.engine = engine
    return app
