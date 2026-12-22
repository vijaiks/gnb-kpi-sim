"""RFC 7807 problem details: every error of the data API is application/problem+json."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("data_api")

MEDIA_TYPE = "application/problem+json"
TYPE_PREFIX = "urn:gnb-kpi-sim:problem:"


class Problem(BaseModel):
    """RFC 7807 problem details (type, title, status, detail, instance), plus invalid params."""

    type: str = Field(examples=[TYPE_PREFIX + "invalid-parameter"])
    title: str
    status: int
    detail: str | None = None
    instance: str | None = None
    invalid_params: list[dict[str, Any]] | None = None


class ProblemError(Exception):
    def __init__(self, status: int, code: str, title: str, detail: str | None = None) -> None:
        super().__init__(detail or title)
        self.status, self.code, self.title, self.detail = status, code, title, detail


def bad_request(code: str, detail: str) -> ProblemError:
    return ProblemError(400, code, "Invalid request", detail)


def not_found(code: str, detail: str) -> ProblemError:
    return ProblemError(404, code, "Not found", detail)


def unavailable(code: str, detail: str) -> ProblemError:
    return ProblemError(503, code, "Service unavailable", detail)


def _response(request: Request, status: int, code: str, title: str, detail: str | None, **extra):
    body = Problem(
        type=TYPE_PREFIX + code,
        title=title,
        status=status,
        detail=detail,
        instance=request.url.path,
        **extra,
    ).model_dump(exclude_none=True)
    return JSONResponse(body, status_code=status, media_type=MEDIA_TYPE)


# Error responses for the OpenAPI document of each endpoint
RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {"model": Problem, "content": {MEDIA_TYPE: {}}, "description": desc}
    for code, desc in [
        (400, "Invalid parameter, window or page token"),
        (404, "Unknown run, cell or data type"),
        (503, "ClickHouse, Redis or the schema registry is unavailable"),
    ]
}


def install(app: FastAPI) -> None:
    """Problem handlers, and an OpenAPI document without FastAPI's 422 (invalid parameters
    are 400 problems here)."""
    default_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            doc = default_openapi()
            for ops in doc.get("paths", {}).values():
                for op in ops.values():
                    op.get("responses", {}).pop("422", None)
            schemas = doc.get("components", {}).get("schemas", {})
            for name in ("HTTPValidationError", "ValidationError"):
                schemas.pop(name, None)
            app.openapi_schema = doc
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    @app.exception_handler(ProblemError)
    async def _problem(request: Request, exc: ProblemError):
        return _response(request, exc.status, exc.code, exc.title, exc.detail)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        params = [
            {"name": ".".join(str(p) for p in e["loc"][1:]) or str(e["loc"][0]), "reason": e["msg"]}
            for e in exc.errors()
        ]
        return _response(
            request,
            400,
            "invalid-parameter",
            "Invalid request",
            "one or more parameters are invalid",
            invalid_params=params,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = {404: "not-found", 405: "method-not-allowed"}.get(exc.status_code, "http-error")
        return _response(request, exc.status_code, code, str(exc.detail), None)

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception):
        log.exception("unhandled error on %s", request.url.path)
        return _response(request, 500, "internal-error", "Internal server error", None)
