"""Platform application composition. Run uvicorn platform_backend.app:app."""
from importlib import import_module
import os
from fastapi import FastAPI
from .api import SECTIONS


def create_mock_app():
    app = FastAPI(title="Platform frontend mocks", version="0.3.0")
    for name in SECTIONS:
        mock = import_module("platform_backend.api." + name + ".mock")
        app.include_router(mock.create_router())

    @app.get("/healthz", tags=["system"])
    def health():
        return {"status": "ok", "mode": "mock"}

    return app


def create_app(store=None, token=None, *, mode=None):
    mode = mode or os.getenv("PLATFORM_MODE") or ("control" if store is not None or token is not None or os.getenv("PLATFORM_ENABLE_CONTROL") == "1" else "mock")
    mock = create_mock_app()
    if mode == "mock":
        return mock
    if mode != "control":
        raise ValueError("Unsupported application mode")
    from .api.vps import routers
    app = FastAPI(title="Platform API", version="0.3.0")
    routers.install(app, store=store, token=token, mock=mock)
    occupied = {(route.path, method) for route in app.routes for method in getattr(route, "methods", set())}
    for route in mock.routes:
        if route.path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/healthz"):
            continue
        if not any((route.path, method) in occupied for method in getattr(route, "methods", set())):
            app.router.routes.append(route)
    return app


app = create_app()
