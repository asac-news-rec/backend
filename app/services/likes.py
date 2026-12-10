"""좋아요 상태·변경 이력 처리와 트랜잭션 관리."""

import psycopg

from ..db import connect
from ..errors import ResourceNotFound, ServiceUnavailable
from ..observability import log_external_call, observed_connection
from ..repository import ArticleNotFound, set_like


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
        return result

    except ArticleNotFound as exc:
        raise ResourceNotFound("기사가 없습니다.") from exc

    except psycopg.Error as exc:
        raise ServiceUnavailable("좋아요 변경에 실패했습니다.") from exc
