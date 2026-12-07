from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config


_pool = None


@contextmanager
def database_pool():
    """기준 측정용으로 사전 연결 없이 풀을 열고, 프로세스 종료 시 닫습니다."""
    global _pool
    with ConnectionPool(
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
        min_size=0,
        max_size=config.get_pool_max_size(),
        timeout=3.0,
        check=ConnectionPool.check_connection,
        open=False,
    ) as pool:
        # min_size=0에서는 즉시 반환하며 DB 연결을 미리 생성하지 않습니다.
        # 비교 측정 후 1로 바꾸면 이 호출이 연결 한 개의 준비를 기다립니다.
        pool.wait(timeout=10.0)
        _pool = pool
        try:
            yield
        finally:
            _pool = None


def connect():
    if _pool is None:
        raise psycopg.OperationalError("Database connection pool is not running")
    return _pool.connection()
