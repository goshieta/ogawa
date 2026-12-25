"""FastAPI application factory and entry point.

The MCP Streamable HTTP endpoint at /mcp is served on the same FastAPI app as the
Web UI, behind AccessGate and the shared lifespan-wired BoardService.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from . import web
from .access import AccessGate, normalize_ip
from .config import Config, IPAddress, load_config
from .errors import ConfigError
from .health import router as health_router
from .limits import McpBodyLimitMiddleware
from .mcp_server import (
    MCP_PATH,
    MCPEndpoint,
    build_mcp_server,
    create_streamable_http_manager,
)
from .service import BoardService

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "/config/config.toml"
DEFAULT_DB_PATH = "/data/ogawa.db"
_WILDCARD_LISTEN_HOSTS = {"0.0.0.0", "::"}


def _health_local_ips(config: Config) -> tuple[IPAddress, ...]:
    listen_host = config.server.listen_host
    if listen_host in _WILDCARD_LISTEN_HOSTS:
        return ()
    address = normalize_ip(listen_host)
    return () if address is None else (address,)


def _resolve_config(
    config: Config | None, config_path: str | Path | None
) -> Config:
    if config is not None:
        return config
    path = config_path or os.environ.get("OGAWA_CONFIG", DEFAULT_CONFIG_PATH)
    return load_config(path)


def create_app(
    config: Config | None = None,
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
) -> FastAPI:
    resolved_config = _resolve_config(config, config_path)
    resolved_db_path = str(db_path or os.environ.get("OGAWA_DB", DEFAULT_DB_PATH))
    mcp_endpoint = MCPEndpoint()
    web_registered = False

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal web_registered
        if not web_registered:
            app.include_router(web.root_router)
            web_registered = True
        if not resolved_config.access.allow_cidrs:
            logger.warning(
                "access.allow_cidrs is empty; all application routes are denied (fail-closed)"
            )
        app.state.config = resolved_config
        app.state.db_path = resolved_db_path
        app.state.board_service = BoardService(resolved_db_path)
        mcp_server = build_mcp_server(lambda: app.state.board_service)
        session_manager = create_streamable_http_manager(mcp_server)
        mcp_endpoint.set_manager(session_manager)
        try:
            async with session_manager.run():
                logger.info(
                    "ogawa started listen=%s db=%s",
                    resolved_config.server.listen,
                    resolved_db_path,
                )
                yield
        finally:
            mcp_endpoint.clear_manager(session_manager)
            app.state.board_service = None

    app = FastAPI(title="ogawa", lifespan=lifespan)
    app.state.config = resolved_config
    app.state.db_path = resolved_db_path
    app.state.board_service = None
    app.add_middleware(McpBodyLimitMiddleware)
    app.add_middleware(web.SecurityHeadersMiddleware)
    app.add_middleware(
        AccessGate,
        config=resolved_config.access,
        health_local_ips=_health_local_ips(resolved_config),
    )
    app.include_router(health_router)
    app.include_router(web.router)
    app.mount("/static", StaticFiles(directory=str(web.STATIC_DIR)), name="static")
    app.router.routes.append(Route(MCP_PATH, endpoint=mcp_endpoint))

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse | web.HTMLResponse:
        if request.url.path == MCP_PATH:
            return JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
        return web.error_response(request, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse | web.HTMLResponse:
        if request.url.path == MCP_PATH:
            return JSONResponse(
                {"detail": exc.errors()}, status_code=422
            )
        return web.error_response(
            request,
            422,
            "リクエストが正しくありません",
            "送信内容を確認してください。",
        )

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config_path = os.environ.get("OGAWA_CONFIG", DEFAULT_CONFIG_PATH)
    db_path = os.environ.get("OGAWA_DB", DEFAULT_DB_PATH)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        logger.error("configuration error: %s", exc)
        raise SystemExit(2) from exc
    app = create_app(config=config, db_path=db_path)
    uvicorn.run(
        app,
        host=config.server.listen_host,
        port=config.server.listen_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
