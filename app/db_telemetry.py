"""공개 psycopg 풀 훅으로 연결 생성/검사와 풀 대기·배정을 구분합니다."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from time import perf_counter
from uuid import uuid7

import psycopg
from psycopg_pool import ConnectionPool

from .observability import record_connection_acquisition, send_log, utc_now


_checks: ContextVar[list | None] = ContextVar("db_acquisition_checks", default=None)
_STAT_KEYS = (
    "pool_min", "pool_max", "pool_size", "pool_available", "requests_waiting",
    "requests_queued", "requests_wait_ms", "connections_num", "connections_errors",
    "connections_lost", "returns_bad",
)


def _ms(seconds: float) -> float:
    return round(max(0.0, seconds) * 1000, 6)


def _error_fields(exc: BaseException) -> dict:
    # 예외 원문/DSN/SQL/파라미터는 기록하지 않습니다.
    result = {"error_type": type(exc).__name__}
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str):
        result["sqlstate"] = sqlstate
    return result


def _pool_snapshot(pool) -> dict | None:
    try:
        stats = pool.get_stats()
        # get_stats()는 프로세스 전체의 참고 스냅샷입니다. pop_stats()는 쓰지 않습니다.
        return {key: stats.get(key, 0) for key in _STAT_KEYS}
    except Exception:
        return None


def _creation_log(event: str, **details) -> None:
    try:
        send_log(
            event, None, destination="db", timing_scope="connection_factory",
            process_id=os.getpid(), revision=os.environ.get("K_REVISION", "local"),
            **details,
        )
    except Exception:
        # 추가 진단 로그 실패가 DB 연결 결과를 바꾸지 않게 합니다.
        pass


def connection_class_for_pool(pool_id: str):
    """풀마다 식별자를 묶되 라이브러리 내부 메서드는 재정의하지 않습니다."""
    class ObservedConnection(psycopg.Connection):
        @classmethod
        def connect(cls, conninfo: str = "", **kwargs):
            connection_id = str(uuid7())
            started_at, started = utc_now(), perf_counter()
            try:
                connection = super().connect(conninfo, **kwargs)
            except BaseException as exc:
                finished = perf_counter()
                _creation_log(
                    "db.connection.create.failed", pool_id=pool_id,
                    connection_id=connection_id, started_at=started_at,
                    duration_ms=_ms(finished - started), **_error_fields(exc),
                )
                raise

            finished = perf_counter()
            created_at = utc_now()
            # Python Connection 객체의 자체 메타데이터이며 psycopg 내부 상태는 바꾸지 않습니다.
            connection._db_observation = {
                "pool_id": pool_id, "connection_id": connection_id,
                "created_at": created_at, "create_ms": _ms(finished - started),
                "create_started": started, "create_finished": finished,
                "checkout_count": 0,
            }
            _creation_log(
                "db.connection.created", pool_id=pool_id, connection_id=connection_id,
                backend_pid=connection.info.backend_pid, started_at=started_at,
                created_at=created_at, duration_ms=_ms(finished - started),
            )
            return connection

    return ObservedConnection


def check_connection(connection) -> None:
    """기존 검사 콜백을 그대로 실행하고 현재 연결 확보 건에 결과를 묶습니다."""
    checks = _checks.get()
    if checks is None:
        ConnectionPool.check_connection(connection)
        return

    started = perf_counter()
    error = None
    try:
        ConnectionPool.check_connection(connection)
    except BaseException as exc:
        error = exc
        raise
    finally:
        finished = perf_counter()
        try:
            metadata = getattr(connection, "_db_observation", {})
            checks.append({
                "connection_id": metadata.get("connection_id"),
                "previous_checkouts": metadata.get("checkout_count"),
                "started": started, "finished": finished,
                "duration_ms": _ms(finished - started),
                "success": error is None,
                **(_error_fields(error) if error is not None else {}),
            })
        except Exception:
            pass


def _record_acquisition(pool, pool_id, connection, started_at, started, finished,
                        checks, before, error) -> None:
    try:
        check_seconds = sum(check["finished"] - check["started"] for check in checks)
        details = {
            "pool_id": pool_id, "started_at": started_at,
            "success": error is None, "acquire_ms": _ms(finished - started),
            "check_ms": _ms(check_seconds),
            "pool_wait_and_dispatch_ms": _ms(finished - started - check_seconds),
            "check_attempts": len(checks),
            "check_failures": sum(not check["success"] for check in checks),
            "checks": [
                {**{key: value for key, value in check.items()
                     if key not in ("started", "finished")},
                 "start_offset_ms": _ms(check["started"] - started)}
                for check in checks
            ],
            "pool_before": before, "pool_after": _pool_snapshot(pool),
        }
        if error is not None:
            details.update(_error_fields(error))
        if connection is not None:
            metadata = getattr(connection, "_db_observation", None)
            if metadata is not None:
                previous_checkouts = metadata["checkout_count"]
                metadata["checkout_count"] += 1
                creation_overlap = max(
                    0.0, min(finished, metadata["create_finished"])
                    - max(started, metadata["create_started"]),
                )
                origin = "reused" if previous_checkouts else (
                    "created_during_acquisition" if creation_overlap > 0 else "precreated"
                )
                details.update(
                    connection_id=metadata["connection_id"],
                    backend_pid=connection.info.backend_pid,
                    connection_origin=origin, checkout_number=previous_checkouts + 1,
                    connection_created_at=metadata["created_at"],
                    connection_age_ms=_ms(finished - metadata["create_finished"]),
                    connection_create_ms=metadata["create_ms"],
                    creation_overlap_ms=_ms(creation_overlap),
                )
        record_connection_acquisition(details)
    except Exception:
        # 추가 진단 실패가 연결 결과나 트랜잭션을 바꾸지 않게 합니다.
        record_connection_acquisition({"pool_id": pool_id, "diagnostics_status": "unavailable"})


@contextmanager
def observed_pool_connection(pool, pool_id: str):
    """connection()의 commit/rollback/반환 동작을 ExitStack으로 유지합니다."""
    with ExitStack() as stack:
        checks = []
        token = _checks.set(checks)
        connection = None
        started_at, started = utc_now(), perf_counter()
        before = _pool_snapshot(pool)
        try:
            connection = stack.enter_context(pool.connection())
        except BaseException as exc:
            finished = perf_counter()
            _record_acquisition(
                pool, pool_id, None, started_at, started, finished, checks, before, exc,
            )
            raise
        else:
            finished = perf_counter()
            _record_acquisition(
                pool, pool_id, connection, started_at, started, finished, checks, before, None,
            )
        finally:
            _checks.reset(token)
        yield connection
