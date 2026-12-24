"""FastAPI application factory and entry point.

Later waves add the Web UI router and the MCP Streamable HTTP app in create_app,
inside the AccessGate middleware and the shared lifespan-wired BoardService.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from .access import AccessGate
from .config import Config, load_config
from .errors import ConfigError
from .health import router as health_router
from .service import BoardService

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "/config/config.toml"
DEFAULT_DB_PATH = "/data/ogawa.db"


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

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not resolved_config.access.allow_cidrs:
            logger.warning(
                "access.allow_cidrs is empty; all application routes are denied (fail-closed)"
            )
        app.state.config = resolved_config
        app.state.db_path = resolved_db_path
        app.state.board_service = BoardService(resolved_db_path)
        logger.info(
            "ogawa started listen=%s db=%s",
            resolved_config.server.listen,
            resolved_db_path,
        )
        yield
        app.state.board_service = None

    app = FastAPI(title="ogawa", lifespan=lifespan)
    app.state.config = resolved_config
    app.state.db_path = resolved_db_path
    app.state.board_service = None
    app.add_middleware(AccessGate, config=resolved_config.access)
    app.include_router(health_router)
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
