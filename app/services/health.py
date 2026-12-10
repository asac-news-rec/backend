"""DB 상태 확인과 기존 진단 호출 계측."""

import psycopg

from ..db import connect
from ..errors import ServiceUnavailable
from ..observability import log_external_call, observed_connection
from ..repository import check_database


def check_health(request_id: str) -> dict:
    try:
        with observed_connection(connect, lambda destination, operation: log_external_call(
            request_id, destination, operation,
        )) as conn:
            with log_external_call(request_id, "db", "health_check"):
                result = check_database(conn)
        return {"status": "ok", "database": result["ok"]}
    except psycopg.Error as exc:
        raise ServiceUnavailable("DB연결 또는 query실행에 실패하였습니다.") from exc
