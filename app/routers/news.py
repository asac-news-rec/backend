"""뉴스 HTTP 요청·응답과 인증 정보 전달."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.routing import APIRoute

from ..auth import require_reader_id
from ..observability import mark_preparation, send_log, with_output_summary
from ..schemas.news import FeedRequest, FeedResponse, NewsDetailResponse
from ..services import feed as feed_service, likes as likes_service, news as news_service


class FeedPreparationRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def observed_handler(request: Request) -> Response:
            mark_preparation("route_entered")
            return await original_handler(request)

        return observed_handler


router = APIRouter(route_class=FeedPreparationRoute)
legacy_router = APIRouter()


@legacy_router.get("/news/{article_id}", response_model=NewsDetailResponse, include_in_schema=False)
@router.get("/news/{article_id}", response_model=NewsDetailResponse)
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
    return with_output_summary(news_service.get_news_detail(
        article_id, reader_id, request.state.request_id,
    ))


@router.post("/news/feed", response_model=FeedResponse)
def news_feed(
    request: Request,
    body: FeedRequest,
    reader_id: Annotated[str, Depends(require_reader_id)],
):
    mark_preparation("handler_entered")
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
    return with_output_summary(feed_service.get_feed(
        body, reader_id, request.state.request_id,
        cache=request.app.state.feed_cache,
    ))


@legacy_router.put("/news/{article_id}/like", include_in_schema=False)
@router.put("/news/{article_id}/like")
def like(request: Request, article_id: str, reader_id: Annotated[str, Depends(require_reader_id)]):
    # [추가 4] 좋아요 등록 대상 기사 ID를 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"article_id": article_id},
    )
    return with_output_summary(likes_service.change_like(
        article_id, reader_id, True, request.state.request_id,
    ))


@legacy_router.delete("/news/{article_id}/like", include_in_schema=False)
@router.delete("/news/{article_id}/like")
def unlike(request: Request, article_id: str, reader_id: Annotated[str, Depends(require_reader_id)]):
    # [추가 4] 좋아요 해제 대상 기사 ID를 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"article_id": article_id},
    )
    return with_output_summary(likes_service.change_like(
        article_id, reader_id, False, request.state.request_id,
    ))
