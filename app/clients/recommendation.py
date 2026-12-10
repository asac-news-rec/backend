"""추천 서버 HTTP 호출과 외부 응답 계약 검증."""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
import logging

from pydantic import BaseModel, ConfigDict, Field, model_validator
import requests

from ..config import get_recommend_api_settings
from ..errors import ResourceExpired, ServiceUnavailable
from ..observability import outbound_request_headers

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
        raise ServiceUnavailable("추천 서비스 설정이 준비되지 않았습니다.") from exc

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
                raise ResourceExpired("추천 목록이 만료되었거나 조회 조건이 다릅니다. cursor 없이 다시 조회해 주세요.")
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
        raise ServiceUnavailable("추천순을 사용할 수 없습니다.") from exc
    return page
