from contextlib import asynccontextmanager, ExitStack
from datetime import datetime, timezone
import os
from time import perf_counter
from typing import Annotated
from uuid import uuid7
from pydantic import AwareDatetime, BaseModel, Field, field_serializer
from .repository import (
    ArticleNotFound,
    fetch_news,
    fetch_ranked_news,
    set_like,
    fetch_big_category,
    fetch_sub_category,
    fetch_news_detail,
    save_news_impressions,
    save_article_view,
)

import psycopg
from fastapi import APIRouter, Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from psycopg_pool import PoolTimeout
from .db import connect, database_pool
from .recommendation import build_recommended_feed_response
from typing import Literal


from .observability import (
    RequestObservabilityMiddleware, configure_tracing, shutdown_tracing,
    send_log, log_external_call, observed_connection, with_output_summary, utc_now,
    bind_feed_request_id,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # ASGI 초기화 시간입니다. 컨테이너 기동·Python 모듈 import 시간은 포함하지 않습니다.
    started_at = utc_now()
    started = perf_counter()
    startup_details = {
        "startup_id": str(uuid7()),
        "instance": {"revision": os.environ.get("K_REVISION", "local"), "pid": os.getpid()},
    }
    send_log("startup.started", None, event_at=started_at, started_at=started_at, **startup_details)
    try:
        with ExitStack() as resources:
            stage = "tracing"
            db_started = None
            try:
                configure_tracing()
                stage = "db_pool"
                db_started_at = utc_now()
                db_started = perf_counter()
                resources.enter_context(database_pool())
            except Exception as exc:
                failed_at = utc_now()
                failed = perf_counter()
                if db_started is not None:
                    send_log(
                        "db.pool.failed", None, event_at=failed_at, destination="db",
                        started_at=db_started_at, duration_ms=(failed - db_started) * 1000,
                        error_type=type(exc).__name__, **startup_details,
                    )
                send_log(
                    "startup.failed", None, event_at=failed_at, started_at=started_at,
                    duration_ms=(failed - started) * 1000, stage=stage,
                    error_type=type(exc).__name__, **startup_details,
                )
                raise

            db_ready_at = utc_now()
            db_pool_init_ms = (perf_counter() - db_started) * 1000
            send_log(
                "db.pool.ready", None, event_at=db_ready_at, destination="db",
                started_at=db_started_at, duration_ms=db_pool_init_ms, **startup_details,
            )
            ready_at = utc_now()
            total_ms = (perf_counter() - started) * 1000
            send_log(
                "startup.completed", None, event_at=ready_at, started_at=started_at,
                duration_ms=total_ms,
                timing={"total_ms": round(total_ms, 1), "db_pool_init_ms": round(db_pool_init_ms, 1)},
                **startup_details,
            )
            yield
    finally:
        shutdown_tracing()


# /api는 Nginx의 외부 접두사입니다.
app = FastAPI(root_path="/api", lifespan=lifespan)
app.add_middleware(RequestObservabilityMiddleware)


# 업무 API는 버전별 라우터로 관리합니다. /api는 Nginx의 외부 접두사입니다.
api_v1 = APIRouter()


@app.exception_handler(PoolTimeout)
async def handle_pool_timeout(_request: Request, _exc: PoolTimeout) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "DB 연결을 기다리는 시간이 초과되었습니다."},
    )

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


def require_reader_id(
    token: Annotated[str | None, Cookie(alias=READER_COOKIE)] = None,
) -> str:
    reader_id = read_reader_id(token)
    if reader_id is None:
        raise HTTPException(status_code=401, detail="익명 독자 인증이 필요합니다.")
    return reader_id

class ArticleDetail(BaseModel):
    article_id: str
    title: str
    subtitle: str | None
    summary: str | None
    paragraphs: list[str]
    tags: list[str]
    category: str
    subcategory: str | None
    published_at: datetime = Field(json_schema_extra={"format": "date-time"})
    author: str | None
    publisher: str | None
    language: str | None
    is_synthetic: bool
    url: str | None
    image_url: str | None
    image_caption: str | None
    is_liked: bool

    @field_serializer("published_at", when_used="json")
    def serialize_published_at(self, value: datetime) -> str:
        # 기존 JSON의 시간대 표기(+00:00 등)를 유지한다.
        return value.isoformat()


class NewsDetailResponse(BaseModel):
    request_id: str
    served_at: str = Field(json_schema_extra={"format": "date-time"})
    content: ArticleDetail


class FeedCursor(BaseModel):
    published_at: AwareDatetime
    article_id: str = Field(min_length=1)
    returned_count: int = Field(ge=1)


class RankedFeedCursor(BaseModel):
    sort_by: Literal["popular", "likes", "trending"]
    snapshot_at: AwareDatetime
    rank_position: int = Field(ge=1)
    returned_count: int = Field(ge=1)
    category: str | None = None
    subcategory: str | None = None


class FeedRequest(BaseModel):
    sort_by: Literal[
        "latest",
        "popular",
        "likes",
        "trending",
        "recommended",
    ] = "latest"

    category: str | None = None
    subcategory: str | None = None
    cursor: FeedCursor | RankedFeedCursor | str | None = None


class FeedItem(BaseModel):
    article_id: str
    title: str
    subtitle: str | None
    summary: str | None
    # paragraphs: list[str]  # 본문은 상세 조회 응답에만 포함합니다.
    tags: list[str]
    category: str
    subcategory: str | None
    published_at: datetime = Field(json_schema_extra={"format": "date-time"})
    author: str | None
    publisher: str | None
    language: str | None
    is_synthetic: bool
    url: str | None
    image_url: str | None
    image_caption: str | None
    is_liked: bool
    impression_id: str
    position: int
    model_version: str | None = None
    score: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False,
    )

    @field_serializer("published_at", when_used="json")
    def serialize_published_at(self, value: datetime) -> str:
        # 기존 JSON의 시간대 표기(+00:00 등)를 유지한다.
        return value.isoformat()


class FeedResponse(BaseModel):
    request_id: str
    served_at: str = Field(json_schema_extra={"format": "date-time"})
    items: list[FeedItem]
    next_cursor: FeedCursor | RankedFeedCursor | str | None


class CategoryResponse(BaseModel):
    category_list: list[str]


class SubcategoryRequest(BaseModel):
    category: str = Field(min_length=1)


class SubcategoryResponse(BaseModel):
    sub_category_list: list[str]


@app.get("/health")
def health(request: Request):
    # [추가 4] API 입력값 로그: 이 API는 별도 입력 파라미터가 없습니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path, input={},
    )
    # psycopg.Error 오류가 발생하는 지가 성공/실패의 기준. db접속 및 결과조희의 성공/실패를 포함
    try:
        # 풀에서 빌린 연결은 트랜잭션 종료 후 반환한다.
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request.state.request_id, destination, operation,
        )) as conn:
            with log_external_call(request.state.request_id, "db", "health_check"):
                result = conn.execute("SELECT 1 AS ok").fetchone()
        return with_output_summary({
            "status":"ok",
            "database":result['ok']
        })
    except psycopg.Error as exc:
        # HTTPException : 현재 처리를 중단하고 client에 HTTP오류응답을 보내는 code
        raise HTTPException(
            status_code = 503,
            detail="DB연결 또는 query실행에 실패하였습니다."
            # from exc: “새로 발생시키는 예외의 원인이 원래 오류 exc다”라고 연결하는 문법
        ) from exc

@app.get("/news/{article_id}", response_model=NewsDetailResponse, include_in_schema=False)
@api_v1.get("/news/{article_id}", response_model=NewsDetailResponse)
def news_feed_detail(
    request: Request,
    article_id: str,
    reader_id: Annotated[str, Depends(require_reader_id)],
):
    # [추가 4] URL 경로에서 검증된 기사 ID를 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"article_id": article_id},
    )
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request.state.request_id, destination, operation,
        )) as conn:
            with log_external_call(request.state.request_id, "db", "fetch_news_detail"):
                content = fetch_news_detail(
                    conn,
                    article_id,
                    reader_id
                )
            if content is None:
                raise HTTPException(
                    status_code=404,
                    detail="기사를 찾을 수 없습니다.",
            )

            view_id = uuid7()
            with log_external_call(request.state.request_id, "db", "save_article_view"):
                save_article_view(conn,
                                view_id,
                                reader_id,
                                article_id)

    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="뉴스조회에 실패하였습니다.",
        ) from exc


    response = {
        "request_id": str(uuid7()),
        "served_at": datetime.now(timezone.utc).isoformat(),
        "content": content,
    }
    return with_output_summary(response)



@api_v1.post("/news/feed", response_model=FeedResponse)
def news_feed(
    request: Request,
    body: FeedRequest,
    reader_id: Annotated[str, Depends(require_reader_id)],
):
    # [추가 4] 검증된 본문의 조회 조건을 기록하며, 커서는 유무만 남깁니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={
            "sort_by": body.sort_by,
            "category": body.category,
            "subcategory": body.subcategory,
            "has_cursor": body.cursor is not None,
        },
    )
    if body.sort_by == "recommended":
        # 추천 서버 내부가 아니라 WAS 쪽의 HTTP·DB 호출을 계측합니다.
        return build_recommended_feed_response(
            reader_id, category=body.category, subcategory=body.subcategory, cursor=body.cursor,
            observe_call=lambda destination, operation: log_external_call(
                request.state.request_id, destination, operation,
            ),
        )
    return build_feed_response(body, reader_id, request.state.request_id)


def build_feed_response(body: FeedRequest, reader_id: str, request_id: str):
    cursor = body.cursor

    if body.sort_by == "latest":
        if cursor is not None and not isinstance(cursor, FeedCursor):
            raise HTTPException(
                status_code=422,
                detail="최신순에 맞는 커서가 필요합니다.",
            )
    elif body.sort_by in ("popular", "likes", "trending"):
        if cursor is not None:
            if not isinstance(cursor, RankedFeedCursor):
                raise HTTPException(
                    status_code=422,
                    detail="순위 조회에 맞는 커서가 필요합니다.",
                )
            if (
                cursor.sort_by != body.sort_by
                or cursor.category != body.category
                or cursor.subcategory != body.subcategory
            ):
                raise HTTPException(
                    status_code=422,
                    detail="조회 조건을 변경했다면 cursor 없이 다시 조회해 주세요.",
                )
    else:
        raise HTTPException(
            status_code=503,
            detail="추천순을 사용할 수 없습니다.",
        )

    returned_count = cursor.returned_count if cursor is not None else 0

    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            if body.sort_by == "latest":
                after = (
                    (cursor.published_at, cursor.article_id)
                    if cursor is not None
                    else None
                )
                with log_external_call(request_id, "db", "fetch_news"):
                    items, has_more = fetch_news(
                        conn,
                        reader_id,
                        category=body.category,
                        subcategory=body.subcategory,
                        after=after,
                    )
            else:
                with log_external_call(request_id, "db", "fetch_ranked_news"):
                    items, has_more = fetch_ranked_news(
                        conn,
                        reader_id,
                        ranking_type=body.sort_by,
                        category=body.category,
                        subcategory=body.subcategory,
                        snapshot_at=cursor.snapshot_at if cursor is not None else None,
                        after_rank=cursor.rank_position if cursor is not None else 0,
                    )
    except LookupError as exc:
        if cursor is not None:
            raise HTTPException(
                status_code=410,
                detail="순위 조회가 만료되었습니다. cursor 없이 새 목록을 조회해 주세요.",
            ) from exc
        raise HTTPException(
            status_code=503,
            detail="사용할 수 있는 집계 순위가 아직 없습니다.",
        ) from exc
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="뉴스조회에 실패하였습니다.",
        ) from exc

    for position, item in enumerate(items, start=returned_count + 1):
        item["impression_id"] = str(uuid7())
        item["position"] = position

    next_cursor = None
    if has_more:
        last_item = items[-1]
        next_count = returned_count + len(items)

        if body.sort_by == "latest":
            next_cursor = FeedCursor(
                published_at=last_item["published_at"],
                article_id=last_item["article_id"],
                returned_count=next_count,
            )
        else:
            next_cursor = RankedFeedCursor(
                sort_by=body.sort_by,
                snapshot_at=last_item["snapshot_at"],
                rank_position=last_item["rank_position"],
                returned_count=next_count,
                category=body.category,
                subcategory=body.subcategory,
            )

    response = {
        "request_id": str(uuid7()),
        "served_at": datetime.now(timezone.utc).isoformat(),
        "items": items,
        "next_cursor": next_cursor,
    }
    bind_feed_request_id(response["request_id"])

    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "save_news_impressions"):
                save_news_impressions(conn, reader_id, response)
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="뉴스 전송내역 저장에 실패하였습니다.",
        ) from exc

    return with_output_summary(response)


# 설정·해제 API가 공통으로 사용하는 처리 함수
def change_like(article_id: str, reader_id: str, desired: bool, request_id: str):
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "set_like"):
                result = set_like(
                    conn,
                    reader_id,
                    article_id,
                    desired,
                )

        # with 블록 종료 시 DB 커밋에 성공한 뒤 응답
        return with_output_summary(result)

    except ArticleNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail="기사가 없습니다.",
        ) from exc

    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="좋아요 변경에 실패했습니다.",
        ) from exc


@app.put("/news/{article_id}/like", include_in_schema=False)
@api_v1.put("/news/{article_id}/like")
def like(request: Request, article_id: str, reader_id: Annotated[str, Depends(require_reader_id)]):
    # [추가 4] 좋아요 등록 대상 기사 ID를 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"article_id": article_id},
    )
    return change_like(article_id, reader_id, True, request.state.request_id)


@app.delete("/news/{article_id}/like", include_in_schema=False)
@api_v1.delete("/news/{article_id}/like")
def unlike(request: Request, article_id: str, reader_id: Annotated[str, Depends(require_reader_id)]):
    # [추가 4] 좋아요 해제 대상 기사 ID를 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"article_id": article_id},
    )
    return change_like(article_id, reader_id, False, request.state.request_id)


@app.post("/user/anonymous", include_in_schema=False)
@api_v1.post("/user/anonymous")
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


@app.post("/category", response_model=CategoryResponse, include_in_schema=False)
@api_v1.post("/category", response_model=CategoryResponse)
def call_category(request: Request):
    # [추가 4] 대분류 조회에는 별도 입력 파라미터가 없습니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path, input={},
    )
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request.state.request_id, destination, operation,
        )) as conn:
            with log_external_call(request.state.request_id, "db", "fetch_big_category"):
                rows = fetch_big_category(conn)
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="카테고리 조회에 실패했습니다.",
        ) from exc
    return with_output_summary({"category_list": [row["category"] for row in rows]})


@app.post("/subcategory", response_model=SubcategoryResponse, include_in_schema=False)
@api_v1.post("/subcategory", response_model=SubcategoryResponse)
def call_subcategory(request: Request, body: SubcategoryRequest):
    # [추가 4] 검증된 본문의 대분류 조건을 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"category": body.category},
    )
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request.state.request_id, destination, operation,
        )) as conn:
            with log_external_call(request.state.request_id, "db", "fetch_sub_category"):
                rows = fetch_sub_category(conn, body.category)
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=503,
            detail="소분류 조회에 실패했습니다.",
        ) from exc
    return with_output_summary({"sub_category_list": [row["subcategory"] for row in rows]})


app.include_router(api_v1, prefix="/v1")
