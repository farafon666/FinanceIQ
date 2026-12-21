"""Shared entry point for versioned HTTP routes."""

from fastapi import APIRouter

from financeiq.api.health import router as health_router
from financeiq.modules.accounts.router import router as accounts_router
from financeiq.modules.auth.router import router as auth_router
from financeiq.modules.categories.router import router as categories_router
from financeiq.modules.categories.rule_router import (
    router as categorization_rules_router,
)
from financeiq.modules.imports.router import router as imports_router
from financeiq.modules.transactions.router import router as transactions_router

API_PREFIX = "/api/v1"


def create_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)
    router.include_router(health_router)
    router.include_router(auth_router)
    router.include_router(accounts_router)
    router.include_router(categories_router)
    router.include_router(categorization_rules_router)
    router.include_router(transactions_router)
    router.include_router(imports_router)
    return router
