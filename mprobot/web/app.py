"""FastAPI app factory: JSON API under /api, the built SPA (webapp/dist) at / when present."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mprobot.config import ROOT, get_settings
from mprobot.web.routes import api, public
from mprobot.web.schemas import Health

VERSION = "0.1.0"
SPA_DIR = ROOT / "webapp" / "dist"


class _LazySessionFactory:
    """Builds the engine on first use, so importing the app never needs a database."""

    def __init__(self, url: str):
        self._url, self._factory = url, None

    def __call__(self):
        if self._factory is None:
            from mprobot.db.session import make_engine, make_session_factory
            self._factory = make_session_factory(make_engine(self._url))
        return self._factory()


def create_app(settings=None, session_factory=None, quote_reviser=None, spa_dir: Path | None = None) -> FastAPI:
    settings = settings or get_settings()
    # no public API schema or docs: everything but health and login needs a session
    app = FastAPI(title="mprobot", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.session_factory = session_factory or _LazySessionFactory(settings.database_url)
    app.state.quote_reviser = quote_reviser or api.default_reviser

    @app.get("/api/health", response_model=Health)
    async def health() -> Health:
        return Health(ok=True)

    app.include_router(api.public)
    app.include_router(api.private)
    app.include_router(public.router)  # «Идеальные заявки»: read-only, reference lots only, login required

    spa = spa_dir or SPA_DIR
    if (spa / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=spa / "assets", check_dir=False), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa_fallback(path: str):
            if path.startswith("api/"):
                from fastapi import HTTPException
                raise HTTPException(status_code=404)
            candidate = (spa / path).resolve()
            if path and candidate.is_relative_to(spa.resolve()) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(spa / "index.html")  # client-side routes

    return app


app = create_app()
