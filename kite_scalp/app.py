"""FastAPI app. Stage 1: health endpoint and a placeholder page with the mode banner.

Endpoints are async so all DB/state access stays on the event-loop thread.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from . import __version__
from .config import Settings
from .db import open_db, schema_version

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = open_db(settings.db_path)
        log.info(
            "started v%s mode=%s protection=%s db=%s",
            __version__,
            "DRY_RUN" if settings.dry_run else "LIVE",
            settings.protection_mode,
            settings.db_path,
        )
        try:
            yield
        finally:
            app.state.db.close()

    app = FastAPI(title="kite-scalp", version=__version__, lifespan=lifespan)
    app.state.settings = settings

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        return {
            "version": __version__,
            "schema_version": schema_version(app.state.db),
            **settings.public_dict(),
        }

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app
