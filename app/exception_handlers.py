"""업무 오류를 기존 공개 API의 상태 코드·본문으로 변환합니다."""

from functools import partial

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from .errors import InvalidFeedRequest, ResourceExpired, ResourceNotFound, ServiceUnavailable


async def handle_application_error(
    _request: Request, exc: Exception, *, status_code: int,
) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": str(exc)})


async def handle_pool_timeout(_request: Request, _exc: PoolTimeout) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "DB 연결을 기다리는 시간이 초과되었습니다."},
    )


def register_exception_handlers(app: FastAPI) -> None:
    for error_type, status_code in (
        (InvalidFeedRequest, 422),
        (ResourceNotFound, 404),
        (ResourceExpired, 410),
        (ServiceUnavailable, 503),
    ):
        app.add_exception_handler(
            error_type, partial(handle_application_error, status_code=status_code),
        )
    app.add_exception_handler(PoolTimeout, handle_pool_timeout)
