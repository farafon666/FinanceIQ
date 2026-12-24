"""Application factory without import-time configuration or server startup."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException

from financeiq.api.errors import (
    database_error_handler,
    http_error_handler,
    request_validation_error_handler,
)
from financeiq.api.private_responses import PrivateResponseMiddleware
from financeiq.api.router import API_PREFIX, create_router
from financeiq.core.config import ConfigurationError, load_settings
from financeiq.db.errors import DATABASE_EXCEPTIONS, DatabaseError, finish_cleanup
from financeiq.db.session import create_engine, create_session_factory
from financeiq.modules.accounts.router import ACCOUNTS_PREFIX
from financeiq.modules.accounts.schemas import (
    AccountCreateRequest,
    AccountLifecycleRequest,
    BalanceConfirmationRequest,
    BalanceCorrectionRequest,
    HistoryConfirmationRequest,
)
from financeiq.modules.auth.cleanup import run_auth_cleanup
from financeiq.modules.auth.router import AUTH_PREFIX
from financeiq.modules.auth.schemas import TimezoneUpdateRequest
from financeiq.modules.categories.router import CATEGORIES_PREFIX
from financeiq.modules.categories.rule_router import CATEGORIZATION_RULES_PREFIX
from financeiq.modules.categories.schemas import (
    CategoryCreateRequest,
    CategoryRenameRequest,
    RuleCreateRequest,
    RulePatchRequest,
    RulePrioritiesRequest,
)
from financeiq.modules.imports.cleanup import run_import_cleanup
from financeiq.modules.imports.preview_schemas import (
    MappingRequest,
    MatchDecisionsRequest,
)
from financeiq.modules.imports.router import IMPORTS_PREFIX
from financeiq.modules.imports.upload import ImportAdmission, WorkbookStorage
from financeiq.modules.transactions.router import TRANSACTIONS_PREFIX
from financeiq.modules.transactions.schemas import (
    RefundChangePreviewRequest,
    RefundChangeRequest,
    TransactionCategoryRequest,
    TransactionKindRequest,
    TransferChangePreviewRequest,
    TransferChangeRequest,
    TransferConfirmationRequest,
)


class _FinanceIQAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        schema = super().openapi()
        # These handlers read their bodies after the access dependencies run.
        schemas = schema["components"]["schemas"]
        for model in (
            TimezoneUpdateRequest,
            AccountCreateRequest,
            AccountLifecycleRequest,
            BalanceConfirmationRequest,
            BalanceCorrectionRequest,
            HistoryConfirmationRequest,
            CategoryCreateRequest,
            CategoryRenameRequest,
            RefundChangePreviewRequest,
            RefundChangeRequest,
            TransactionCategoryRequest,
            TransactionKindRequest,
            TransferChangePreviewRequest,
            TransferChangeRequest,
            TransferConfirmationRequest,
            RuleCreateRequest,
            RulePatchRequest,
            RulePrioritiesRequest,
            MappingRequest,
            MatchDecisionsRequest,
        ):
            if model.__name__ not in schemas:
                body_schema = model.model_json_schema(
                    ref_template="#/components/schemas/{model}"
                )
                schemas.update(body_schema.pop("$defs", {}))
                schemas[model.__name__] = body_schema
        return schema


async def _stop_maintenance(*tasks: asyncio.Task[None]) -> None:
    for task in tasks:
        task.cancel()
    for outcome in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(outcome, BaseException) and not isinstance(
            outcome, asyncio.CancelledError
        ):
            raise outcome


def create_app(*, env_file: Path | None = None) -> FastAPI:
    """Create an independent application from explicitly loaded settings."""
    settings = load_settings(env_file=env_file)
    is_nonproduction = settings.app_env in ("development", "test")
    if not is_nonproduction and (
        settings.public_origin is None or settings.auth_rate_limit_secret is None
    ):
        raise ConfigurationError(
            "Production Auth requires FINANCEIQ_PUBLIC_ORIGIN and "
            "FINANCEIQ_AUTH_RATE_LIMIT_SECRET."
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        application.state.engine = engine
        cancelled = False
        try:
            factory = create_session_factory(engine)
            application.state.session_factory = factory
            auth_cleanup = asyncio.create_task(run_auth_cleanup(factory))
            import_ready: asyncio.Event = application.state.import_cleanup_ready
            import_ready.clear()
            import_cleanup = asyncio.create_task(
                run_import_cleanup(
                    factory,
                    application.state.import_admission,
                    application.state.import_storage,
                    import_ready,
                )
            )
            try:
                yield
            finally:
                await finish_cleanup(_stop_maintenance(auth_cleanup, import_cleanup))
        except asyncio.CancelledError:
            cancelled = True
            raise
        except DATABASE_EXCEPTIONS:
            raise DatabaseError() from None
        finally:
            try:
                await finish_cleanup(engine.dispose())
            except DatabaseError:
                if not cancelled:
                    raise

    app = _FinanceIQAPI(
        title="FinanceIQ API",
        debug=False,
        lifespan=lifespan,
        redirect_slashes=False,
        docs_url="/api/v1/docs" if is_nonproduction else None,
        openapi_url="/api/v1/openapi.json" if is_nonproduction else None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
    )
    app.state.settings = settings
    app.state.import_admission = ImportAdmission()
    app.state.import_cleanup_ready = asyncio.Event()
    app.state.import_storage = WorkbookStorage()
    app.state.public_origin = settings.public_origin or "https://localhost:8000"
    app.add_exception_handler(DatabaseError, database_error_handler)
    app.add_exception_handler(HTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.add_middleware(
        PrivateResponseMiddleware,
        prefixes=(
            API_PREFIX + AUTH_PREFIX,
            API_PREFIX + ACCOUNTS_PREFIX,
            API_PREFIX + CATEGORIES_PREFIX,
            API_PREFIX + CATEGORIZATION_RULES_PREFIX,
            API_PREFIX + TRANSACTIONS_PREFIX,
            API_PREFIX + IMPORTS_PREFIX,
        ),
    )
    app.include_router(create_router())
    return app
