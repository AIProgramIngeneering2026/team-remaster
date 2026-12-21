"""HTTP entry point for the Remaster document processing service."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, FastAPI, File, Header, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException

from remaster.advisor import AdviceError, AdviceTool, MockAdvisor, analyze
from remaster.proposal import Decision, DecisionRequest, Proposal
from remaster.dispatcher import Dispatcher
from remaster.domain.job import InvalidTransition, JobError, JobStatus
from remaster.domain.job_store import (
    ConcurrentJobUpdate, IdempotencyConflict, JobStore, StoredJob, utc_now,
)
from remaster.events import configure_events, log_event, new_correlation_id
from remaster.processors.contracts import Document, InvalidParams
from remaster.processors.registry import ProcessorRegistry, UnknownOperation
from remaster.processors.stats import StatsProcessor
from remaster.processors.text_extractor import TextExtractor
from remaster.processors.translation import TranslationProcessor
from remaster.translation_client import TranslationClient
from remaster.storage.factory import store_from_database_url
from remaster.storage.postgres import PostgresJobStore, StorageUnavailable
from remaster.storage.sqlite import SQLiteJobStore

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_JOB_BYTES = 64 * 1024
FORMATS = {"txt", "pdf", "docx"}


def _route_path(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", "<unmatched>")


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any]


class HealthResponse(BaseModel):
    status: str


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **details: Any) -> None:
        self.status = status_code
        self.body = ErrorBody(code=code, message=message, details=details)


class DocumentResponse(BaseModel):
    document_id: UUID
    filename: str
    size_bytes: int
    created_at: datetime


class CreateJobBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    operation: str
    params: dict[str, Any] = Field(default_factory=dict)


class JobFailure(BaseModel):
    code: str
    message: str


class JobResponse(BaseModel):
    id: UUID
    document_id: UUID
    operation: str
    params: dict[str, Any]
    status: JobStatus
    result: dict[str, Any] | None
    error: JobFailure | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_record(cls, record: StoredJob) -> "JobResponse":
        job = record.job
        error = None if job.error is None else JobFailure(code=job.error.code, message=job.error.message)
        return cls(
            id=job.id, document_id=record.document_id, operation=record.operation,
            params=record.params, status=job.status, result=job.result, error=error,
            created_at=record.created_at, updated_at=record.updated_at,
        )


async def read_job_body(request: Request) -> dict[str, Any]:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_JOB_BYTES:
            raise ApiError(413, "payload_too_large", "Job request exceeds 64 KB", max_bytes=MAX_JOB_BYTES)
        data.extend(chunk)
    try:
        body = json.loads(data)
        json.dumps(body, allow_nan=False)
    except (ValueError, UnicodeError, RecursionError):
        raise ApiError(400, "invalid_params", "Invalid JSON request body", field="body") from None
    return body


def validation_error(error: ValidationError | RequestValidationError) -> ApiError:
    errors = error.errors()
    if any(tuple(item["loc"]) == ("header", "Idempotency-Key") for item in errors):
        return ApiError(400, "missing_idempotency_key", "Expected a key of 1 to 64 characters",
                        field="Idempotency-Key")
    location = errors[0]["loc"]
    field = ".".join(str(part) for part in location if part not in {"body", "path"}) or "body"
    return ApiError(400, "invalid_params", "Invalid or missing request field", field=field)


def error_responses(*statuses: int) -> dict[int, dict[str, Any]]:
    return {status: {"model": ErrorBody} for status in (*statuses, 500)}


def create_app(
    data_dir: str | Path | None = None, *,
    store: JobStore | None = None, translation: TranslationClient | None = None,
    advisor: AdviceTool | None = None,
) -> FastAPI:
    tool = advisor if advisor is not None else MockAdvisor()
    configure_events()
    directory = Path(data_dir or os.environ.get("REMASTER_DATA_DIR", ".remaster-data"))
    documents = directory / "documents"
    if store is not None:
        job_store: JobStore = store
    elif data_dir is not None:
        job_store = SQLiteJobStore(Path(data_dir) / "jobs.sqlite")
    else:
        database_url = os.environ.get("DATABASE_URL")
        job_store = (
            store_from_database_url(database_url) if database_url
            else SQLiteJobStore(directory / "jobs.sqlite")
        )
    translator = translation if translation is not None else TranslationClient(
        os.environ.get("TRANSLATION_BASE_URL", "http://localhost:5000"),
    )
    registry = ProcessorRegistry([TextExtractor(), StatsProcessor(), TranslationProcessor(translator)])
    dispatcher = Dispatcher(registry)

    def find_document(document_id: str) -> Document | None:
        path = next(documents.glob(f"{document_id}.*"), None)
        if path is None:
            return None
        return Document(document_id, str(path), path.suffix[1:], path.stat().st_size)

    def require_job(job_id: str) -> StoredJob:
        record = job_store.get(job_id)
        if record is None:
            raise ApiError(404, "job_not_found", "Job not found")
        return record

    def process_job(job_id: str, correlation_id: str | None = None) -> None:
        record = job_store.get(job_id)
        if record is None:
            return

        def job_fields(saved: StoredJob, outcome: str, **extra: Any) -> dict[str, Any]:
            fields: dict[str, Any] = {
                "job_id": saved.job.id,
                "operation": saved.operation,
                "outcome": outcome,
            }
            if correlation_id is not None:
                fields["correlation_id"] = correlation_id
            fields.update(extra)
            return fields

        def finish(saved: StoredJob) -> None:
            extra = {} if saved.job.error is None else {"error_code": saved.job.error.code}
            log_event("job.finished", **job_fields(saved, saved.job.status.value, **extra))

        job = record.job
        try:
            if job.status is JobStatus.UPLOADED:
                document = find_document(record.document_id)
                if document is None:
                    job.reject(JobError("corrupted_file", "Document is no longer available"))
                    finish(job_store.save(record))
                    return
                if document.format not in FORMATS:
                    job.reject(JobError("unsupported_format", "Document format is not supported"))
                    finish(job_store.save(record))
                    return
                job.queue()
                record = job_store.save(record)
                job = record.job
            if job.status is not JobStatus.QUEUED:
                return
            job.start()
            record = job_store.save(record)
        except ConcurrentJobUpdate:
            return

        log_event("job.started", **job_fields(record, JobStatus.PROCESSING.value))
        document = find_document(record.document_id)
        if document is None:
            record.job.fail(JobError("corrupted_file", "Document is no longer available"))
        else:
            dispatcher.run_started(record.job, record.operation, document, record.params)
        finish(job_store.save(record))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        documents.mkdir(parents=True, exist_ok=True)
        if isinstance(job_store, SQLiteJobStore):
            job_store.migrate()
        elif isinstance(job_store, PostgresJobStore):
            try:
                job_store.migrate()
            except StorageUnavailable:
                log_event("storage.unavailable", level=logging.WARNING, stage="startup_migrate")
        try:
            processing = job_store.ids_in(JobStatus.PROCESSING)
            pending = job_store.ids_in(JobStatus.UPLOADED, JobStatus.QUEUED)
        except StorageUnavailable:
            log_event("storage.unavailable", level=logging.WARNING, stage="startup_recovery")
            processing = []
            pending = []
        for job_id in processing:
            record = require_job(job_id)
            record.job.fail(JobError("interrupted", "Processing was interrupted by a restart"))
            saved = job_store.save(record)
            log_event(
                "job.finished",
                job_id=saved.job.id,
                operation=saved.operation,
                outcome=saved.job.status.value,
                error_code=saved.job.error.code,
                trigger="startup_recovery",
            )

        async def resume_pending() -> None:
            for job_id in pending:
                await asyncio.to_thread(process_job, job_id, None)

        recovery = asyncio.create_task(resume_pending())
        try:
            yield
        finally:
            await recovery

    app = FastAPI(
        title="Remaster — конвейер обработки документов",
        version="0.1.0",
        description="Обработка PDF, DOCX и TXT в доверенной среде. Доступны extract_text, stats и translate.",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def correlate_request(request: Request, call_next):
        correlation_id = new_correlation_id()
        request.state.correlation_id = correlation_id
        started = perf_counter()
        try:
            response = await call_next(request)
        except Exception as error:
            log_event(
                "http.request",
                level=logging.ERROR,
                correlation_id=correlation_id,
                method=request.method,
                path=_route_path(request),
                status_code=500,
                duration_ms=round((perf_counter() - started) * 1000, 3),
                error_type=type(error).__name__,
            )
            raise
        else:
            fields: dict[str, Any] = {
                "correlation_id": correlation_id,
                "method": request.method,
                "path": _route_path(request),
                "status_code": response.status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 3),
            }
            job_id = getattr(request.state, "job_id", None)
            if job_id is not None:
                fields["job_id"] = job_id
            log_event("http.request", **fields)
            response.headers["X-Correlation-ID"] = correlation_id
            return response

    @app.exception_handler(ApiError)
    async def handle_api_error(_: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(error.body.model_dump(), status_code=error.status)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, error: RequestValidationError) -> JSONResponse:
        return await handle_api_error(request, validation_error(error))

    @app.exception_handler(HTTPException)
    async def handle_http(request: Request, error: HTTPException) -> JSONResponse:
        messages = {400: ("invalid_params", "Invalid request"), 404: ("not_found", "Route not found"),
                    405: ("method_not_allowed", "Method not allowed")}
        code, message = messages.get(error.status_code, ("http_error", "Request failed"))
        response = await handle_api_error(request, ApiError(error.status_code, code, message))
        if error.headers:
            response.headers.update(error.headers)
        return response

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, error: Exception) -> JSONResponse:
        log_event(
            "request.failed",
            level=logging.ERROR,
            correlation_id=getattr(request.state, "correlation_id", None),
            error_type=type(error).__name__,
            path=_route_path(request),
        )
        return await handle_api_error(request, ApiError(500, "internal_error", "Internal service error"))

    @app.get("/health/live", response_model=HealthResponse, tags=["health"])
    def health_live() -> HealthResponse:
        """Liveness probe: answers while the process is alive and never touches the database."""
        return HealthResponse(status="alive")

    @app.get(
        "/health/ready", response_model=HealthResponse, tags=["health"],
        responses={503: {"model": HealthResponse, "description": "Database is unavailable"}},
    )
    def health_ready(response: Response) -> HealthResponse:
        """Readiness probe: the mandatory database is reachable and the schema is migrated."""
        try:
            ready = job_store.ping()
        except Exception:
            ready = False
        if ready:
            return HealthResponse(status="ready")
        response.status_code = 503
        return HealthResponse(status="not_ready")

    @app.post("/documents", status_code=201, responses=error_responses(400, 413), tags=["documents"])
    def upload_document(file: Annotated[UploadFile, File()]) -> DocumentResponse:
        filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not filename:
            raise ApiError(400, "invalid_params", "File is required", field="file")
        data = file.file.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ApiError(413, "file_too_large", "File exceeds 20 MB", max_bytes=MAX_FILE_BYTES)
        document_id = uuid4()
        suffix = Path(filename).suffix.lower().lstrip(".")
        format_name = suffix if suffix in FORMATS else "unsupported"
        temporary = documents / f".{document_id}.upload"
        try:
            temporary.write_bytes(data)
            temporary.replace(documents / f"{document_id}.{format_name}")
        finally:
            temporary.unlink(missing_ok=True)
        return DocumentResponse(
            document_id=document_id, filename=filename, size_bytes=len(data), created_at=utc_now(),
        )

    @app.post(
        "/jobs", status_code=201, tags=["jobs"],
        description="Создаёт Job в фоне. Повтор с тем же ключом и телом в течение 24 часов "
                    "возвращает текущий Job с 200. Другое тело с тем же ключом даёт 409.",
        responses={200: {"model": JobResponse}, **error_responses(400, 404, 409, 413)},
        openapi_extra={"requestBody": {"required": True, "content": {
            "application/json": {"schema": CreateJobBody.model_json_schema()},
        }}},
    )
    async def create_job(
        request: Request, response: Response, background: BackgroundTasks,
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=64)],
    ) -> JobResponse:
        body = await read_job_body(request)
        try:
            parsed = CreateJobBody.model_validate(body)
        except ValidationError as error:
            raise validation_error(error) from None
        try:
            registry.get(parsed.operation).validate_params(parsed.params)
        except UnknownOperation:
            raise ApiError(400, "unknown_operation", "Unknown operation",
                           field="operation", allowed=sorted(registry.operations)) from None
        except InvalidParams as error:
            raise ApiError(400, "invalid_params", str(error), field=error.field) from None
        document_id = str(parsed.document_id)
        if find_document(document_id) is None:
            raise ApiError(404, "document_not_found", "Document not found", field="document_id")
        try:
            outcome = job_store.create(
                key, body, document_id=document_id, operation=parsed.operation, params=parsed.params,
            )
        except IdempotencyConflict as error:
            raise ApiError(409, "idempotency_conflict", str(error),
                           field="Idempotency-Key", job_id=error.job_id) from None
        if outcome.created:
            background.add_task(process_job, outcome.record.job.id, request.state.correlation_id)
            log_event(
                "job.created",
                correlation_id=request.state.correlation_id,
                job_id=outcome.record.job.id,
                operation=outcome.record.operation,
                outcome=outcome.record.job.status.value,
            )
        else:
            response.status_code = 200
        request.state.job_id = outcome.record.job.id
        return JobResponse.from_record(outcome.record)

    @app.get("/jobs/{id}", responses=error_responses(400, 404), tags=["jobs"])
    def get_job(id: UUID, request: Request) -> JobResponse:
        request.state.job_id = str(id)
        record = require_job(str(id))
        log_event(
            "job.status",
            correlation_id=request.state.correlation_id,
            job_id=record.job.id,
            operation=record.operation,
            outcome=record.job.status.value,
        )
        return JobResponse.from_record(record)

    @app.get(
        "/jobs/{id}/result", responses=error_responses(400, 404, 409), tags=["jobs"],
        status_code=409, response_model=ErrorBody,
        description="Файловые результаты недоступны. Результат операций находится в GET /jobs/{id}.",
    )
    def get_file_result(id: UUID, request: Request) -> ErrorBody:
        request.state.job_id = str(id)
        record = require_job(str(id))
        raise ApiError(409, "result_not_ready", "File result is not available", status=record.job.status)

    @app.post("/jobs/{id}/cancel", responses=error_responses(400, 404, 409), tags=["jobs"])
    def cancel_job(id: UUID, request: Request) -> JobResponse:
        request.state.job_id = str(id)
        while True:
            record = require_job(str(id))
            try:
                if not record.job.cancel():
                    return JobResponse.from_record(record)
            except InvalidTransition as error:
                raise ApiError(409, "invalid_transition", str(error), status=error.current) from None
            try:
                saved = job_store.save(record)
                log_event(
                    "job.finished",
                    correlation_id=request.state.correlation_id,
                    job_id=saved.job.id,
                    operation=saved.operation,
                    outcome=saved.job.status.value,
                )
                return JobResponse.from_record(saved)
            except ConcurrentJobUpdate:
                continue

    @app.post("/jobs/{id}/proposal", responses=error_responses(400, 404, 409, 502, 504))
    async def propose(id: UUID, request: Request) -> Proposal:
        job_id = request.state.job_id = str(id)
        correlation = request.state.correlation_id
        record = await asyncio.to_thread(require_job, job_id)
        saved = await asyncio.to_thread(job_store.proposal_for, job_id)
        if saved is None:
            try:
                advice = await analyze(record, tool)
            except AdviceError as error:
                log_event("proposal.denied", job_id=job_id, correlation_id=correlation,
                          reason=error.code)
                statuses = {"job_not_analyzable": 409, "advisor_timeout": 504,
                            "invalid_advice": 502}
                raise ApiError(statuses[error.code], error.code, "Advice unavailable") from error
            saved = await asyncio.to_thread(job_store.publish, Proposal(job_id=job_id, advice=advice))
        log_event("proposal.ready", job_id=job_id, proposal_id=saved.id,
                  correlation_id=correlation)
        return saved

    @app.get("/jobs/{id}/proposal", responses=error_responses(400, 404))
    def get_proposal(id: UUID, request: Request) -> Proposal:
        request.state.job_id = str(id)
        require_job(str(id))
        saved = job_store.proposal_for(str(id))
        if saved is None:
            raise ApiError(404, "proposal_not_found", "Proposal not found")
        return saved

    @app.post("/proposals/{id}/decision", responses=error_responses(400, 404, 409))
    def decide(id: UUID, body: DecisionRequest, request: Request) -> Proposal:
        saved = job_store.decide(str(id), Decision(**body.model_dump(), decided_at=utc_now()))
        if saved is None:
            raise ApiError(404, "proposal_not_found", "Proposal not found")
        request.state.job_id = saved.job_id
        fields = dict(job_id=saved.job_id, proposal_id=saved.id,
                      correlation_id=request.state.correlation_id)
        if (saved.decision.choice, saved.decision.comment) != (body.choice, body.comment):
            log_event("proposal.denied", reason="decision_conflict", **fields)
            raise ApiError(409, "decision_conflict", "Decision already recorded")
        log_event("proposal.decision", choice=body.choice, **fields)
        return saved

    original_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = original_openapi()
        for path in schema["paths"].values():
            for operation in path.values():
                operation["responses"].pop("422", None)
        schemas = schema["components"]["schemas"]
        schemas.pop("HTTPValidationError", None)
        schemas.pop("ValidationError", None)
        return schema

    app.openapi = openapi
    return app


app = create_app()
