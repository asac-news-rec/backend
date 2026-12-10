"""익명 독자 발급과 HTTP 쿠키 설정."""

import os
from typing import Annotated
from uuid import uuid7

from fastapi import APIRouter, Cookie, Request, Response

from ..auth import READER_COOKIE, READER_MAX_AGE, read_reader_id, reader_signer
from ..observability import send_log, with_output_summary

router = APIRouter()
legacy_router = APIRouter()


@legacy_router.post("/user/anonymous", include_in_schema=False)
@router.post("/user/anonymous")
def create_anonymous_user(
    request: Request,
    response: Response,
    token: Annotated[str | None, Cookie(alias=READER_COOKIE)] = None,
):
    # [추가 4] 인증 쿠키 값 대신 전달 여부만 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"has_reader_cookie": token is not None},
    )
    reader_id = read_reader_id(token)
    if reader_id is None:
        reader_id = str(uuid7())
        response.set_cookie(
            key=READER_COOKIE,
            value=reader_signer().dumps(reader_id),
            max_age=READER_MAX_AGE,
            httponly=True,
            secure=os.environ.get("READER_COOKIE_SECURE", "true").lower() != "false",
            samesite="lax",
            path="/",
        )

    response.headers["Cache-Control"] = "no-store"
    return with_output_summary({"reader_id": reader_id})
