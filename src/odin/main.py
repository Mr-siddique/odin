from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.api import tasks, webhooks
from odin.config import Settings, get_settings
from odin.db.session import make_engine, make_sessionmaker
from odin.logging import configure_logging


def create_app(
    settings: Settings | None = None, sessionmaker: async_sessionmaker[AsyncSession] | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if sessionmaker is not None:
            app.state.sessionmaker = sessionmaker
            yield
            return
        engine = make_engine(settings.database_url)
        app.state.sessionmaker = make_sessionmaker(engine)
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="Odin", version="0.1.0", lifespan=lifespan)
    app.dependency_overrides[get_settings] = lambda: settings

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(webhooks.router)
    app.include_router(tasks.router, prefix="/api")
    return app
