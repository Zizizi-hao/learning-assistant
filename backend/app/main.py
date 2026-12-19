from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.responses import FileResponse
from starlette.staticfiles import StaticFiles

from app.api import api, install_error_handlers
from app.api.contracts import not_found
from app.api.runtime import Runtime
from app.api.security import LocalOnly
from app.config import Settings


def create_app(settings: Settings | None = None, **dependencies) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(server: FastAPI):
        service = Runtime(settings, **dependencies)
        server.state.runtime = service
        try:
            await service.start()
            yield
        finally:
            await service.shutdown()

    server = FastAPI(
        title="多模态学习助手", version="1", docs_url=None, redoc_url=None,
        openapi_url=None, lifespan=lifespan, redirect_slashes=False,
    )
    server.include_router(api)
    install_error_handlers(server)
    server.add_middleware(LocalOnly)

    index = settings.frontend_dist / "index.html"
    assets = settings.frontend_dist / "assets"
    if assets.is_dir():
        server.mount("/assets", StaticFiles(directory=assets), name="frontend-assets")

    @server.get("/", include_in_schema=False)
    def index_page():
        if not index.is_file():
            raise not_found()
        return FileResponse(index, media_type="text/html")

    return server


app = create_app()
