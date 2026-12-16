"""Read-only REST API фича-флагов и выключателей зависимостей: `GET /sam/features` (ADR-024)."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter

from .features import FeatureCatalog, default_catalog

PREFIX = "/sam/features"


def make_router(catalog: Callable[[], FeatureCatalog] = default_catalog) -> APIRouter:
    """Возвращает read-only роутер снимка флагов и зависимостей стенда."""
    router = APIRouter(prefix=PREFIX)

    @router.get("")
    async def get_features():
        return catalog().snapshot()

    return router
