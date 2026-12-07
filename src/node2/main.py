"""FastAPI application factory and system/domain endpoints."""

from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .model3_wire_bridge import WireBridgeError, decode_model3_wire
from .semantic_backend.postgres_vector_store import CdsOperationConflict, CdsRevisionConflict
from .answer_templates import TemplateAnswerService
from .api_support import API_VERSION, SemanticRetrievalError, error_payload, utc_now
from .semantic_backend.ingestion import ContextIngestionService
from .semantic_backend.matching import (
    QueryContextNotFoundError,
    QueryIdConflictError,
    SemanticMatchingService,
)
from .semantic_backend.validation import ContextValidationError, QueryValidationError
from .version import VERSION


APPLICATION_NAME = "STAR-HERD Farmer Application"
SERVICE_NAME = "star-herd-application-delivery"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    ingestion_service: ContextIngestionService | None = None,
    matching_service: SemanticMatchingService | None = None,
    answer_service: TemplateAnswerService | None = None,
    *,
    serve_demo: bool = True,
) -> FastAPI:
    application = FastAPI(
        title=APPLICATION_NAME if serve_demo else "STAR-HERD Semantic Backend",
        version=VERSION,
        description="AGRARIAN farmer application for STAR-HERD context queries.",
        docs_url="/docs" if serve_demo else None,
        redoc_url="/redoc" if serve_demo else None,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-Correlation-ID"],
        expose_headers=["X-Correlation-ID"],
    )
    context_ingestion_service = ingestion_service or ContextIngestionService()
    semantic_matching_service = matching_service or SemanticMatchingService(
        settings=context_ingestion_service.settings,
        embedder=context_ingestion_service.embedder,
        vector_store=context_ingestion_service.vector_store,
    )
    template_answer_service = answer_service or TemplateAnswerService()

    @application.middleware("http")
    async def add_local_demo_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

    if serve_demo and STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @application.get("/", tags=["system"])
    async def application_info() -> dict[str, str]:
        return {
            "name": APPLICATION_NAME if serve_demo else "STAR-HERD Semantic Backend",
            "service": SERVICE_NAME,
            "version": VERSION,
            "project": "AGRARIAN",
            "profile": "STAR-HERD",
            "status": "running",
        }

    @application.get("/health", tags=["system"])
    async def health() -> dict[str, str]:
        return {
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": VERSION,
        }

    if serve_demo:
        @application.get("/demo", include_in_schema=False)
        async def demo() -> RedirectResponse:
            return RedirectResponse(url="/static/prototypes/basic-layout.html")

    @application.post("/context", tags=["semantic-retrieval"], status_code=201)
    async def ingest_context(
        response: Response,
        payload: Any = Body(...),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-ID"),
    ) -> dict[str, Any]:
        try:
            result = context_ingestion_service.ingest(payload)
        except ContextValidationError as error:
            return _api_error(
                SemanticRetrievalError(
                    422,
                    "validation_failed",
                    str(error),
                    error.details,
                ),
                x_correlation_id,
            )
        except (CdsOperationConflict, CdsRevisionConflict) as error:
            return _api_error(SemanticRetrievalError(409, "operation_conflict", str(error)), x_correlation_id)
        except RuntimeError as error:
            return _api_error(
                SemanticRetrievalError(503, "service_unavailable", str(error)),
                x_correlation_id,
            )
        response.status_code = 201 if result.status == "created" else 200
        if x_correlation_id:
            response.headers["X-Correlation-ID"] = x_correlation_id
        return {
            "api_version": API_VERSION,
            "context_payload_id": result.context_payload_id,
            "status": result.status,
            "received_at": utc_now(),
            "chunk_count": result.chunk_count,
            "embedding_model": result.embedding_model,
        }

    @application.post("/context/model3-wire", tags=["semantic-retrieval"], status_code=201)
    async def ingest_model3_wire(
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        # Internal integration endpoint only: VPN/gateway must enforce access.
        # Socket framing/ACK/retries are deliberately not implemented here.
        raw = await request.body()
        try:
            converted = decode_model3_wire(raw)
            result = context_ingestion_service.ingest(converted)
        except (WireBridgeError, ContextValidationError) as error:
            return _api_error(
                SemanticRetrievalError(422, "validation_failed", str(error)), None,
            )
        except (CdsOperationConflict, CdsRevisionConflict) as error:
            return _api_error(SemanticRetrievalError(409, "operation_conflict", str(error)), None)
        except RuntimeError as error:
            return _api_error(
                SemanticRetrievalError(503, "service_unavailable", str(error)), None,
            )
        response.status_code = 201 if result.status == "created" else 200
        return {
            "api_version": API_VERSION,
            "context_payload_id": result.context_payload_id,
            "status": result.status,
            "received_at": utc_now(),
            "chunk_count": result.chunk_count,
            "embedding_model": result.embedding_model,
        }

    @application.post("/query", tags=["semantic-retrieval"])
    async def query(
        response: Response,
        payload: Any = Body(...),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-ID"),
    ) -> dict[str, Any]:
        try:
            body = semantic_matching_service.query(payload)
            body = {**body, "answer": template_answer_service.build(payload, body["matches"])}
        except QueryValidationError as error:
            return _api_error(
                SemanticRetrievalError(422, "validation_failed", str(error), error.details),
                x_correlation_id,
            )
        except QueryContextNotFoundError as error:
            return _api_error(
                SemanticRetrievalError(
                    404,
                    "context_not_found",
                    str(error),
                    [
                        {"path": "scope.context_payload_refs", "reason": ref}
                        for ref in error.missing_refs
                    ],
                ),
                x_correlation_id,
            )
        except QueryIdConflictError as error:
            return _api_error(
                SemanticRetrievalError(409, "id_conflict", str(error)),
                x_correlation_id,
            )
        except RuntimeError as error:
            return _api_error(
                SemanticRetrievalError(503, "service_unavailable", str(error)),
                x_correlation_id,
            )
        if x_correlation_id:
            response.headers["X-Correlation-ID"] = x_correlation_id
        return body

    @application.get("/retrieval-health", tags=["semantic-retrieval"])
    async def retrieval_health() -> dict[str, str]:
        return {
            "api_version": API_VERSION,
            "status": "ok",
            "service": "semantic-retrieval",
            "time": utc_now(),
        }

    return application


def _api_error(error: SemanticRetrievalError, correlation_id: str | None) -> JSONResponse:
    headers = {"X-Correlation-ID": correlation_id} if correlation_id else None
    return JSONResponse(
        status_code=error.status_code,
        content=error_payload(error, correlation_id),
        headers=headers,
    )
