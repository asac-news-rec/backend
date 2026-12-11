"""API 경계의 익명 독자 쿠키 서명·검증과 인증 의존성."""

import os
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer

from .observability import mark_preparation

READER_COOKIE = "news_reader"
READER_MAX_AGE = 30 * 24 * 60 * 60


def reader_signer() -> URLSafeTimedSerializer:
    secret = os.environ.get("READER_COOKIE_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="익명 독자 인증을 사용할 수 없습니다.")
    return URLSafeTimedSerializer(secret, salt="news-reader-v1")


def read_reader_id(token: str | None) -> str | None:
    if not token:
        return None
    try:
        reader_id = reader_signer().loads(token, max_age=READER_MAX_AGE)
    except BadData:
        return None
    return reader_id if isinstance(reader_id, str) and reader_id else None


async def _auth_dispatch_checkpoint() -> None:
    # 동기 인증 의존성을 작업 스레드에 넘기기 직전의 경계입니다.
    mark_preparation("auth_dispatch")


def require_reader_id(
    token: Annotated[str | None, Cookie(alias=READER_COOKIE)] = None,
    _dispatch: Annotated[None, Depends(_auth_dispatch_checkpoint)] = None,
) -> str:
    mark_preparation("auth_started")
    try:
        reader_id = read_reader_id(token)
        if reader_id is None:
            raise HTTPException(status_code=401, detail="익명 독자 인증이 필요합니다.")
        return reader_id
    finally:
        mark_preparation("auth_finished")
