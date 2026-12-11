from contextlib import contextmanager
from uuid import uuid7

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config
from .db_telemetry import check_connection, connection_class_for_pool, observed_pool_connection


_pool = None
_pool_id = None


@contextmanager
def database_pool():
    """WAS 시작 시 DB 연결 한 개를 준비하고, 프로세스 종료 시 풀을 닫습니다."""
    global _pool, _pool_id
    pool_id = str(uuid7())
    with ConnectionPool(
        connection_class=connection_class_for_pool(pool_id),
        kwargs={
            "host": config.PGHOST,
            "port": config.PGPORT,
            "dbname": config.PGDATABASE,
            "user": config.PGUSER,
            "password": config.PGPASSWORD,
            "row_factory": dict_row,
            "connect_timeout": 5,
            "options": "-c statement_timeout=10000 -c lock_timeout=5000",
        },
        min_size=1,
        max_size=config.get_pool_max_size(),
        timeout=3.0,
        check=check_connection,
        open=False,
    ) as pool:
        # 연결 한 개가 준비된 뒤 요청을 받습니다.
        # 제한 시간 안에 준비하지 못하면 시작을 실패 처리합니다.
        pool.wait(timeout=10.0)
        _pool = pool
        _pool_id = pool_id
        try:
            yield
        finally:
            _pool = None
            _pool_id = None


def connect():
    if _pool is None:
        raise psycopg.OperationalError("Database connection pool is not running")
    return observed_pool_connection(_pool, _pool_id)
