"""Version 1 of the API, under ``/api/v1``."""

from fastapi import APIRouter

from . import events, logs, office, packing


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    router.include_router(packing.router)
    router.include_router(office.router)
    router.include_router(events.router)
    router.include_router(logs.router)
    return router
