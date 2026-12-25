"""Private HTTP entry points for Money Manager imports."""

import asyncio
from collections.abc import Callable, Coroutine
from time import monotonic
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import (
    ErrorBody,
    ErrorResponse,
    RequestConflict,
    ValidationErrorResponse,
)
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.db.session import session_scope, transaction
from financeiq.modules.auth.dependencies import (
    CSRF_HEADER,
    CurrentSession,
    CurrentWriteSession,
)
from financeiq.modules.imports import history
from financeiq.modules.imports.cancellation import (
    CancellationConflict,
    CancellationPreview,
    ConfirmCancellationRequest,
    confirm_cancellation,
    preview_cancellation,
)
from financeiq.modules.imports.confirm import confirm_import
from financeiq.modules.imports.financial_decisions import InvalidFinancialDecision
from financeiq.modules.imports.limits import PREVIEW_TIMEOUT_SECONDS
from financeiq.modules.imports.preview import (
    AcceptedPreviewDigestMismatch,
    InvalidPreviewMappings,
    abandon_attempt,
    build_response,
    change_mappings,
    change_match_decisions,
    prepare_workbook,
)
from financeiq.modules.imports.preview_decisions import InvalidMatchDecision
from financeiq.modules.imports.preview_pages import (
    preview_candidates,
    preview_mappings,
    preview_observations,
    preview_rows,
)
from financeiq.modules.imports.preview_repository import (
    PreviewConflict,
    PreviewNotFound,
    read_attempt,
    require_attempt_owner,
)
from financeiq.modules.imports.preview_schemas import (
    ConfirmImportRequest,
    Diagnostic,
    MappingItem,
    MappingRequest,
    MatchCandidate,
    MatchDecisionIssue,
    MatchDecisionsRequest,
    MatchObservation,
    Preview,
    PreviewPage,
    PreviewRow,
)
from financeiq.modules.imports.upload import (
    ImportAdmission,
    UploadError,
    UploadFailure,
    WorkbookStorage,
    receive_workbook,
)
from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError

IMPORTS_PREFIX = "/imports"
_PREVIEW = "/attempts/{attempt_id}/preview"
_CANCELLATION = "/attempts/{attempt_id}/cancellation"
_LIMIT = Annotated[int, Query(ge=1, le=100)]
_GROUP_ID = Annotated[int, Path(ge=1)]
_HISTORY_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    422: {"model": ValidationErrorResponse},
    500: {"model": ErrorResponse},
}
_HISTORY_RESOURCE_ERRORS = _HISTORY_ERRORS | {404: {"model": ErrorResponse}}
_CONFLICT_MESSAGES = {
    "cancellation_blocked": "Отмену блокируют действующие зависимости. Проверьте предварительный просмотр.",
    "cancellation_plan_conflict": "Импорт уже отменён. Откройте сохранённый результат отмены.",
    "import_content_limit": "Достигнут предел трёх книг с неподтверждённым содержимым.",
    "import_file_mismatch": "Загрузите тот же XLSX. Изменённую книгу загрузите отдельно.",
    "preview_unavailable": "Предварительный просмотр недоступен для этого действия.",
    "stale_preview": "Предварительный просмотр обновился. Получите текущую версию.",
}
_WRITE_HEADERS = [
    {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
    for name in ("Origin", CSRF_HEADER)
]
_UPLOAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": Preview},
    **{
        status: {"model": ErrorResponse}
        for status in (400, 401, 403, 408, 409, 413, 415, 422, 429, 503)
    },
}
_WORKBOOK_UPLOAD = {
    "parameters": _WRITE_HEADERS,
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    },
}
_UPLOAD_ERRORS = {
    UploadFailure.BUSY: (429, "Обработка импорта занята. Повторите запрос позже."),
    UploadFailure.CLEANUP_PENDING: (
        503,
        "Сервер завершает восстановление импортов. Повторите запрос позже.",
    ),
    UploadFailure.UNSUPPORTED_MEDIA_TYPE: (
        415,
        "Отправьте книгу в multipart/form-data.",
    ),
    UploadFailure.INVALID_MULTIPART: (400, "Отправьте ровно один файл в поле file."),
    UploadFailure.EMPTY_FILE: (422, "Выберите непустую книгу XLSX."),
    UploadFailure.FILE_TOO_LARGE: (
        413,
        "Размер XLSX превышает 10 MiB. Проверьте выгрузку.",
    ),
    UploadFailure.HEADERS_TOO_LARGE: (413, "Сократите заголовки multipart."),
    UploadFailure.BODY_TOO_LARGE: (413, "Размер запроса превышает предел загрузки."),
    UploadFailure.TIMEOUT: (408, "Приём не завершился за 60 секунд. Повторите запрос."),
    UploadFailure.DISCONNECTED: (
        400,
        "Соединение прервалось. Проверьте состояние импорта.",
    ),
    UploadFailure.STORAGE_ERROR: (
        503,
        "Не удалось принять книгу. Повторите запрос позже.",
    ),
}
_PARSE_MESSAGES = {
    ParseFailure.TIMEOUT: "Истёк бюджет подготовки preview. Проверьте состояние импорта.",
    ParseFailure.MEMORY: "При разборе исчерпан лимит памяти. Проверьте выгрузку.",
    ParseFailure.RESTRICTIONS: "Изолированный разбор временно недоступен.",
    ParseFailure.WORKER: "Не удалось завершить проверку книги. Проверьте состояние импорта.",
}


class MappingErrorBody(ErrorBody):
    issues: list[Diagnostic]


class MappingErrorResponse(BaseModel):
    error: MappingErrorBody


class MatchDecisionsErrorBody(ErrorBody):
    issues: list[MatchDecisionIssue]


class MatchDecisionsErrorResponse(BaseModel):
    error: MatchDecisionsErrorBody


def _failure(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=ErrorResponse(error=ErrorBody(code=code, message=message)).model_dump(
            mode="json"
        ),
    )


class _ImportsRoute(SameOriginRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route(request)
            except PreviewNotFound, history.ImportHistoryNotFound:
                raise HTTPException(status_code=404) from None
            except AcceptedPreviewDigestMismatch as error:
                raise RequestConflict(
                    error.code,
                    "Импорт уже подтверждён. Откройте сохранённый результат импорта.",
                ) from None
            except (PreviewConflict, CancellationConflict) as error:
                raise RequestConflict(
                    error.code, _CONFLICT_MESSAGES[error.code]
                ) from None
            except InvalidPreviewMappings as error:
                return JSONResponse(
                    status_code=422,
                    content=MappingErrorResponse(
                        error=MappingErrorBody(
                            code="invalid_account_mappings",
                            message="Проверьте сопоставления счетов.",
                            issues=error.issues,
                        )
                    ).model_dump(mode="json"),
                )
            except (InvalidMatchDecision, InvalidFinancialDecision) as error:
                is_match = isinstance(error, InvalidMatchDecision)
                return JSONResponse(
                    status_code=422,
                    content=MatchDecisionsErrorResponse(
                        error=MatchDecisionsErrorBody(
                            code="invalid_match_decisions"
                            if is_match
                            else "invalid_financial_decisions",
                            message="Проверьте решения по совпадениям."
                            if is_match
                            else "Проверьте финансовые решения.",
                            issues=[error.issue],
                        )
                    ).model_dump(mode="json"),
                )
            except UploadError as error:
                status, message = _UPLOAD_ERRORS[error.reason]
                return _failure(status, error.reason, message)
            except ParseWorkerError as error:
                return _failure(503, error.reason, _PARSE_MESSAGES[error.reason])
            except ClientDisconnect:
                status, message = _UPLOAD_ERRORS[UploadFailure.DISCONNECTED]
                return _failure(status, UploadFailure.DISCONNECTED, message)

        return handle


router = APIRouter(prefix=IMPORTS_PREFIX, tags=["imports"], route_class=_ImportsRoute)


async def _until_disconnect[Result](
    request: Request,
    work: Coroutine[Any, Any, Result],
) -> Result:
    async def watch() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    preparing = asyncio.create_task(work)
    disconnected = asyncio.create_task(watch())
    try:
        done, _ = await asyncio.wait(
            (preparing, disconnected), return_when=asyncio.FIRST_COMPLETED
        )
        if preparing in done:
            return preparing.result()
        disconnected.result()
        raise ClientDisconnect()
    finally:
        for task in (preparing, disconnected):
            task.cancel()
        await asyncio.gather(preparing, disconnected, return_exceptions=True)


async def _read_preview_change[Model: BaseModel](
    request: Request, model: type[Model]
) -> Model:
    try:
        async with asyncio.timeout(60):
            return await read_json_model(request, model, max_bytes=4 * 1024**2)
    except TimeoutError:
        raise UploadError(UploadFailure.TIMEOUT) from None


@router.post(
    "",
    status_code=201,
    responses=_UPLOAD_RESPONSES,
    openapi_extra=_WORKBOOK_UPLOAD,
)
async def post_import(
    request: Request, response: Response, owner: CurrentWriteSession
) -> Preview:
    return await _receive_import(request, response, owner.user_id)


@router.post(
    "/attempts/{attempt_id}/retry",
    status_code=201,
    description=(
        "Принимает тот же XLSX для нового разбора, в том числе после отмены "
        "принятого результата. Повтор возвращает уже созданную следующую попытку."
    ),
    responses=_UPLOAD_RESPONSES
    | {
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse | ValidationErrorResponse},
    },
    openapi_extra=_WORKBOOK_UPLOAD,
)
async def post_import_retry(
    attempt_id: UUID,
    request: Request,
    response: Response,
    owner: CurrentWriteSession,
) -> Preview:
    return await _receive_import(
        request, response, owner.user_id, retry_attempt_id=attempt_id
    )


@router.post(
    "/attempts/{attempt_id}/abandon",
    responses=_HISTORY_RESOURCE_ERRORS
    | {status: {"model": ErrorResponse} for status in (403, 409)},
    openapi_extra={"parameters": _WRITE_HEADERS},
)
async def post_import_abandon(
    attempt_id: UUID, owner: CurrentWriteSession, session: DatabaseSession
) -> Preview:
    return await abandon_attempt(session, owner.user_id, attempt_id)


async def _receive_import(
    request: Request,
    response: Response,
    user_id: UUID,
    *,
    retry_attempt_id: UUID | None = None,
) -> Preview:
    admission: ImportAdmission = request.app.state.import_admission
    ready: asyncio.Event = request.app.state.import_cleanup_ready
    if not ready.is_set():
        raise UploadError(UploadFailure.CLEANUP_PENDING)
    storage: WorkbookStorage = request.app.state.import_storage
    async_sessions = request.app.state.session_factory
    if retry_attempt_id is not None:
        async with (
            session_scope(async_sessions) as session,
            transaction(session, read_only_snapshot=True),
        ):
            await require_attempt_owner(session, user_id, retry_attempt_id)
    with admission.reserve(user_id):
        async with receive_workbook(
            request.headers.get("content-type"), request.stream(), storage=storage
        ) as workbook:
            preview, created = await _until_disconnect(
                request,
                prepare_workbook(
                    async_sessions,
                    user_id,
                    workbook,
                    deadline=monotonic() + PREVIEW_TIMEOUT_SECONDS,
                    retry_attempt_id=retry_attempt_id,
                ),
            )
    response.status_code = 201 if created else 200
    response.headers["Location"] = str(
        request.app.url_path_for("get_import_preview", attempt_id=preview.attempt_id)
    )
    return preview


@router.get(_PREVIEW)
async def get_import_preview(
    attempt_id: UUID, owner: CurrentSession, session: DatabaseSession
) -> Preview:
    async with transaction(session, read_only_snapshot=True):
        return build_response(await read_attempt(session, owner.user_id, attempt_id))


@router.get("", responses=_HISTORY_ERRORS)
async def get_import_batches(
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> history.ImportBatchPage:
    return await history.list_batches(session, owner.user_id, cursor, limit)


@router.get("/batches/{batch_id}/attempts", responses=_HISTORY_RESOURCE_ERRORS)
async def get_import_attempts(
    batch_id: UUID,
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> history.ImportAttemptPage:
    return await history.list_attempts(session, owner.user_id, batch_id, cursor, limit)


@router.get("/attempts/{attempt_id}", responses=_HISTORY_RESOURCE_ERRORS)
async def get_import_attempt(
    attempt_id: UUID, owner: CurrentSession, session: DatabaseSession
) -> history.ImportAttemptDetail:
    return await history.read_attempt(session, owner.user_id, attempt_id)


@router.get(_CANCELLATION, responses=_HISTORY_RESOURCE_ERRORS)
async def get_import_cancellation(
    attempt_id: UUID, owner: CurrentSession, session: DatabaseSession
) -> history.ImportCancellationDetail:
    return await history.read_cancellation(session, owner.user_id, attempt_id)


@router.get(
    _CANCELLATION + "/preview",
    responses=_HISTORY_RESOURCE_ERRORS | {409: {"model": ErrorResponse}},
)
async def get_cancellation_preview(
    attempt_id: UUID, owner: CurrentSession, session: DatabaseSession
) -> CancellationPreview:
    return await preview_cancellation(session, owner.user_id, attempt_id)


@router.post(
    _CANCELLATION,
    openapi_extra=json_request_body(ConfirmCancellationRequest)
    | {"parameters": _WRITE_HEADERS},
    responses=_HISTORY_RESOURCE_ERRORS
    | {status: {"model": ErrorResponse} for status in (400, 403, 408, 409, 413, 415)},
)
async def post_cancellation(
    attempt_id: UUID,
    request: Request,
    owner: CurrentWriteSession,
    session: DatabaseSession,
) -> history.ImportCancellationDetail:
    payload = await _read_preview_change(request, ConfirmCancellationRequest)
    return await _until_disconnect(
        request, confirm_cancellation(session, owner.user_id, attempt_id, payload)
    )


@router.post(
    "/attempts/{attempt_id}/confirm",
    openapi_extra=json_request_body(ConfirmImportRequest)
    | {
        "parameters": [
            {
                "name": name,
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
            }
            for name in ("Origin", CSRF_HEADER)
        ]
    },
    responses={
        422: {"model": ValidationErrorResponse},
        **{
            status: {"model": ErrorResponse}
            for status in (400, 401, 403, 404, 408, 409, 413, 415, 429, 503)
        },
    },
)
async def post_import_confirmation(
    attempt_id: UUID,
    request: Request,
    owner: CurrentWriteSession,
    session: DatabaseSession,
) -> Preview:
    admission: ImportAdmission = request.app.state.import_admission
    with admission.reserve(owner.user_id):
        payload = await _read_preview_change(request, ConfirmImportRequest)
        return await _until_disconnect(
            request, confirm_import(session, owner.user_id, attempt_id, payload)
        )


@router.put(
    _PREVIEW + "/mappings",
    openapi_extra=json_request_body(MappingRequest),
    responses={
        422: {"model": MappingErrorResponse | ValidationErrorResponse},
        **{
            status: {"model": ErrorResponse}
            for status in (400, 408, 409, 413, 415, 429, 503)
        },
    },
)
async def put_import_mappings(
    attempt_id: UUID,
    request: Request,
    owner: CurrentWriteSession,
    session: DatabaseSession,
) -> Preview:
    admission: ImportAdmission = request.app.state.import_admission
    with admission.reserve(owner.user_id):
        payload = await _read_preview_change(request, MappingRequest)
        return await _until_disconnect(
            request, change_mappings(session, owner.user_id, attempt_id, payload)
        )


@router.patch(
    _PREVIEW + "/decisions",
    openapi_extra=json_request_body(MatchDecisionsRequest)
    | {
        "parameters": [
            {
                "name": name,
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
            }
            for name in ("Origin", CSRF_HEADER)
        ]
    },
    responses={
        422: {"model": MatchDecisionsErrorResponse | ValidationErrorResponse},
        **{
            status: {"model": ErrorResponse}
            for status in (400, 401, 403, 404, 408, 409, 413, 415, 429, 503)
        },
    },
)
async def patch_import_decisions(
    attempt_id: UUID,
    request: Request,
    owner: CurrentWriteSession,
    session: DatabaseSession,
) -> Preview:
    admission: ImportAdmission = request.app.state.import_admission
    with admission.reserve(owner.user_id):
        payload = await _read_preview_change(request, MatchDecisionsRequest)
        return await _until_disconnect(
            request, change_match_decisions(session, owner.user_id, attempt_id, payload)
        )


@router.get(_PREVIEW + "/mappings")
async def get_import_mappings(
    attempt_id: UUID,
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> PreviewPage[MappingItem]:
    return await preview_mappings(session, owner.user_id, attempt_id, cursor, limit)


@router.get(_PREVIEW + "/rows")
async def get_import_rows(
    attempt_id: UUID,
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> PreviewPage[PreviewRow]:
    return await preview_rows(session, owner.user_id, attempt_id, cursor, limit)


@router.get(_PREVIEW + "/matches/{group_id}")
async def get_import_matches(
    attempt_id: UUID,
    group_id: _GROUP_ID,
    movement_id: UUID,
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> PreviewPage[MatchCandidate]:
    return await preview_candidates(
        session, owner.user_id, attempt_id, group_id, movement_id, cursor, limit
    )


@router.get(_PREVIEW + "/matches/{group_id}/{fact_id}/observations")
async def get_import_match_observations(
    attempt_id: UUID,
    group_id: _GROUP_ID,
    fact_id: UUID,
    owner: CurrentSession,
    session: DatabaseSession,
    limit: _LIMIT = 50,
    cursor: str | None = None,
) -> PreviewPage[MatchObservation]:
    return await preview_observations(
        session, owner.user_id, attempt_id, group_id, fact_id, cursor, limit
    )
