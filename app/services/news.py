"""기사 상세 조회와 조회 기록 저장의 업무 처리."""

from datetime import datetime, timezone
from uuid import uuid7

import psycopg

from ..db import connect
from ..errors import ResourceNotFound, ServiceUnavailable
from ..observability import log_external_call, observed_connection
from ..repository import fetch_news_detail, save_article_view


def get_news_detail(article_id: str, reader_id: str, request_id: str) -> dict:
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "fetch_news_detail"):
                content = fetch_news_detail(
                    conn,
                    article_id,
                    reader_id,
                )
            if content is None:
                raise ResourceNotFound("기사를 찾을 수 없습니다.")

            view_id = uuid7()
            with log_external_call(request_id, "db", "save_article_view"):
                save_article_view(conn, view_id, reader_id, article_id)

    except psycopg.Error as exc:
        raise ServiceUnavailable("뉴스조회에 실패하였습니다.") from exc

    response = {
        "request_id": str(uuid7()),
        "served_at": datetime.now(timezone.utc).isoformat(),
        "content": content,
    }
    return response
