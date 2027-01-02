import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from cloud import releases
from cloud.api.limiter import limiter
from cloud.api.routes import auth, children, devices, nintendo, users, sync
from cloud.db import migrate, retention, session
from cloud.web import mount_web


@asynccontextmanager
async def migrated(app: FastAPI):
    # If this fails the server does not start, and Render keeps the old version
    migrate.upgrade(session.engine)
    releases.latest()  # starts looking it up
    forgetting = asyncio.create_task(retention.keep_forgetting())
    yield
    forgetting.cancel()


def create_app(lifespan=None) -> FastAPI:
    app = FastAPI(title="screenwarden-cloud", lifespan=lifespan)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    app.include_router(auth.router, prefix="/auth", tags=["auth"])
    app.include_router(children.router, prefix="/children", tags=["children"])
    app.include_router(devices.router, prefix="/devices", tags=["devices"])
    app.include_router(users.router, prefix="/users", tags=["users"])
    app.include_router(nintendo.router, prefix="/nintendo", tags=["nintendo"])
    app.include_router(sync.router, tags=["sync"])

    mount_web(app)

    return app


app = create_app(lifespan=migrated)
