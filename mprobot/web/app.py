"""FastAPI app factory. Routes are mounted here by the integrator; lanes write routers."""

from fastapi import FastAPI

from mprobot.web.schemas import Health

VERSION = "0.1.0"


def create_app() -> FastAPI:
    app = FastAPI(title="mprobot", version=VERSION, docs_url="/api/docs", openapi_url="/api/openapi.json")

    @app.get("/api/health", response_model=Health)
    async def health() -> Health:
        return Health(status="ok", version=VERSION)

    return app


app = create_app()
