"""기사·피드·커서의 공개 API 데이터 모델."""

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import (
    AwareDatetime, BaseModel, Field, ModelWrapValidatorHandler, field_serializer, model_validator,
)

from ..observability import observe_body_validation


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
    @model_validator(mode="wrap")
    @classmethod
    def observe_validation(cls, value: Any, handler: ModelWrapValidatorHandler[Self]) -> Self:
        with observe_body_validation():
            return handler(value)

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
