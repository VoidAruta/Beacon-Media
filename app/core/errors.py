"""Unified error envelope matching BACKEND_CONTRACT.md §1.4."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        retryable: bool = False,
        retry_after_sec: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after_sec = retry_after_sec


def error_payload(
    code: str,
    message: str,
    retryable: bool = False,
    retry_after_sec: int | None = None,
) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "retry_after_sec": retry_after_sec,
        }
    }


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
                retry_after_sec=exc.retry_after_sec,
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", []))
        msg = first.get("msg", "Invalid request payload")
        detail = f"{loc}: {msg}" if loc else msg
        return JSONResponse(
            status_code=422,
            content=error_payload(
                code="VALIDATION_ERROR",
                message=detail,
                retryable=False,
                retry_after_sec=None,
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code_map = {
            400: "BAD_REQUEST",
            401: "UNAUTHORIZED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            410: "STREAM_EXPIRED",
            422: "VALIDATION_ERROR",
        }
        status = exc.status_code
        code = code_map.get(status, "HTTP_ERROR")
        retryable = status >= 500 or status == 410
        retry_after = 3 if retryable else None
        return JSONResponse(
            status_code=status,
            content=error_payload(
                code=code,
                message=str(exc.detail),
                retryable=retryable,
                retry_after_sec=retry_after,
            ),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        _request: Request, _exc: Exception
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content=error_payload(
                code="INTERNAL_ERROR",
                message="Unexpected server error",
                retryable=True,
                retry_after_sec=5,
            ),
        )
