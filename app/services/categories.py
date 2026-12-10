"""대분류·소분류 조회의 업무 처리."""

import psycopg

from ..db import connect
from ..errors import ServiceUnavailable
from ..observability import log_external_call, observed_connection
from ..repository import fetch_big_category, fetch_sub_category


def get_categories(request_id: str) -> dict:
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "fetch_big_category"):
                rows = fetch_big_category(conn)
    except psycopg.Error as exc:
        raise ServiceUnavailable("카테고리 조회에 실패했습니다.") from exc
    return {"category_list": [row["category"] for row in rows]}


def get_subcategories(category: str, request_id: str) -> dict:
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "fetch_sub_category"):
                rows = fetch_sub_category(conn, category)
    except psycopg.Error as exc:
        raise ServiceUnavailable("소분류 조회에 실패했습니다.") from exc
    return {"sub_category_list": [row["subcategory"] for row in rows]}
