"""추천 API의 한 페이지에 기사 정보를 결합하고 반환 기록을 저장합니다."""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timezone
import logging
from uuid import uuid7

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
import psycopg
import requests

from .config import get_recommend_api_settings
from .db import connect
from .observability import (
    bind_feed_request_id, observed_connection, outbound_request_headers, with_output_summary,
)
from .repository import fetch_news_by_ids, save_news_impressions


logger = logging.getLogger(__name__)
PAGE_SIZE = 20
type CallObserver = Callable[[str, str], AbstractContextManager[dict[str, object]]]


class RecommendItem(BaseModel):
    model_config = ConfigDict(strict=True)

    article_id: str = Field(min_length=1)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    position: int = Field(ge=1)


class RecommendPage(BaseModel):
    model_config = ConfigDict(strict=True)

    model_version: str = Field(min_length=1)
    items: list[RecommendItem] = Field(max_length=PAGE_SIZE)
    next_cursor: str | None = Field(min_length=1)

    @model_validator(mode="after")
    def validate_page(self) -> "RecommendPage":
        if len({item.article_id for item in self.items}) != len(self.items):
            raise ValueError("추천 응답에 중복 기사가 있습니다.")
        if self.items:
            positions = [item.position for item in self.items]
            if positions != list(range(positions[0], positions[0] + len(positions))):
                raise ValueError("추천 응답의 순번이 연속되지 않습니다.")
        elif self.next_cursor is not None:
            raise ValueError("빈 추천 응답에 다음 커서가 있습니다.")
        return self


def request_recommendations(
    reader_id: str,
    *,
    feed_request_id: str,
    category: str | None = None,
    subcategory: str | None = None,
    cursor: str | None = None,
    observe_call: CallObserver | None = None,
) -> RecommendPage:
    """후보·순위·페이지 처리를 추천 서버에 맡기고 응답을 검증합니다."""
    observe = observe_call or (lambda _destination, _operation: nullcontext({}))
    try:
        base_url, timeout = get_recommend_api_settings()
    except ValueError as exc:
        logger.error("추천 API 설정 오류 feed_request_id=%s", feed_request_id)
        raise HTTPException(503, "추천 서비스 설정이 준비되지 않았습니다.") from exc

    # 본문의 request_id는 기존 피드 반환 ID(B), 헤더에는 운영 요청 ID(A)를 넣습니다.
    payload = {"reader_id": reader_id, "size": PAGE_SIZE, "request_id": feed_request_id}
    payload.update({
        name: value
        for name, value in (("category", category), ("subcategory", subcategory), ("cursor", cursor))
        if value is not None
    })
    try:
        with observe("inference", "request_recommendations") as details:
            response = requests.post(
                f"{base_url}/v1/recommend", json=payload, headers=outbound_request_headers(), timeout=timeout, allow_redirects=False,
            )
            details["status_code"] = response.status_code
        if response.status_code == 400 and cursor is not None:
            error = response.json()
            if isinstance(error, dict) and error.get("field") == "body.cursor":
                raise HTTPException(410, "추천 목록이 만료되었거나 조회 조건이 다릅니다. cursor 없이 다시 조회해 주세요.")
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("추천 API가 HTTP 200을 반환하지 않았습니다.")
        page = RecommendPage.model_validate(response.json())
        if page.items and cursor is None and page.items[0].position != 1:
            raise ValueError("첫 추천 페이지의 순번이 1부터 시작하지 않습니다.")
        if cursor is not None and page.next_cursor == cursor:
            raise ValueError("추천 커서가 다음 위치로 진행하지 않았습니다.")
    except (requests.RequestException, ValueError) as exc:
        logger.warning("추천 API 호출·응답 검증 실패 feed_request_id=%s", feed_request_id)
        raise HTTPException(503, "추천순을 사용할 수 없습니다.") from exc
    return page


def build_recommended_feed_response(
    reader_id: str,
    *,
    category: str | None = None,
    subcategory: str | None = None,
    cursor: str | None = None,
    observe_call: CallObserver | None = None,
) -> dict:
    """추천 순서·커서를 유지하고 반환 기록 저장이 성공한 뒤 피드를 반환합니다."""
    observe = observe_call or (lambda _destination, _operation: nullcontext({}))
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise HTTPException(422, "추천순에는 추천 서버가 반환한 문자열 커서가 필요합니다.")
    if category == "" or subcategory == "":
        raise HTTPException(422, "전체 분류는 빈 문자열 대신 생략하거나 null로 보내 주세요.")

    feed_request_id = str(uuid7())
    bind_feed_request_id(feed_request_id)
    page = request_recommendations(
        reader_id, feed_request_id=feed_request_id, category=category, subcategory=subcategory, cursor=cursor,
        observe_call=observe_call,
    )
    response = {
        "request_id": feed_request_id,
        "served_at": datetime.now(timezone.utc).isoformat(),
        "items": [],
        "next_cursor": page.next_cursor,
    }
    if not page.items:
        return with_output_summary(response)

    # HTTP 요청을 마친 뒤 DB 연결을 확보해 기사 조회·반환 기록 저장을 처리합니다.
    try:
        with observed_connection(connect, observe) as conn:
            with observe("db", "fetch_news_by_ids"):
                articles = fetch_news_by_ids(conn, reader_id, [item.article_id for item in page.items])
            by_id = {article["article_id"]: article for article in articles}
            if any(item.article_id not in by_id for item in page.items):
                logger.warning("추천 기사 DB 조회 불일치 feed_request_id=%s", feed_request_id)
                raise HTTPException(503, "추천 기사 정보를 모두 조회할 수 없습니다.")
            response["items"] = [
                {
                    **by_id[item.article_id],
                    "impression_id": str(uuid7()),
                    "position": item.position,
                    "score": item.score,
                    "model_version": page.model_version,
                }
                for item in page.items
            ]
            with observe("db", "save_news_impressions"):
                save_news_impressions(conn, reader_id, response)
    except psycopg.Error as exc:
        logger.warning("추천 기사 조회·반환 기록 저장 실패 feed_request_id=%s", feed_request_id)
        raise HTTPException(503, "추천 기사 조회 또는 전송내역 저장에 실패하였습니다.") from exc
    return with_output_summary(response)
