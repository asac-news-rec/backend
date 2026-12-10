"""FastAPI 앱 구성·라우터 등록·공통 자원 수명 관리."""

from contextlib import asynccontextmanager, ExitStack
import os
from time import perf_counter
from uuid import uuid7

from fastapi import APIRouter, FastAPI

from .config import get_feed_cache_settings
from .db import database_pool
from .feed_cache import FeedPageCache
from .exception_handlers import register_exception_handlers
from .observability import (
    RequestObservabilityMiddleware, configure_tracing, shutdown_tracing, send_log, utc_now,
)
from .routers import categories, health, news, users


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # ASGI 초기화 시간입니다. 컨테이너 기동·Python 모듈 import 시간은 포함하지 않습니다.
    started_at = utc_now()
    started = perf_counter()
    startup_details = {
        "startup_id": str(uuid7()),
        "instance": {"revision": os.environ.get("K_REVISION", "local"), "pid": os.getpid()},
    }
    send_log("startup.started", None, event_at=started_at, started_at=started_at, **startup_details)
    try:
        with ExitStack() as resources:
            stage = "feed_cache"
            db_started = None
            try:
                enabled, ttl, max_pages = get_feed_cache_settings()
                cache = FeedPageCache(ttl_seconds=ttl, max_pages=max_pages) if enabled else None
                _app.state.feed_cache = cache
                if cache is not None:
                    resources.callback(cache.clear)
                stage = "tracing"
                configure_tracing()
                stage = "db_pool"
                db_started_at = utc_now()
                db_started = perf_counter()
                resources.enter_context(database_pool())
            except Exception as exc:
                failed_at = utc_now()
                failed = perf_counter()
                if db_started is not None:
                    send_log(
                        "db.pool.failed", None, event_at=failed_at, destination="db",
                        started_at=db_started_at, duration_ms=(failed - db_started) * 1000,
                        error_type=type(exc).__name__, **startup_details,
                    )
                send_log(
                    "startup.failed", None, event_at=failed_at, started_at=started_at,
                    duration_ms=(failed - started) * 1000, stage=stage,
                    error_type=type(exc).__name__, **startup_details,
                )
                raise

            db_ready_at = utc_now()
            db_pool_init_ms = (perf_counter() - db_started) * 1000
            send_log(
                "db.pool.ready", None, event_at=db_ready_at, destination="db",
                started_at=db_started_at, duration_ms=db_pool_init_ms, **startup_details,
            )
            ready_at = utc_now()
            total_ms = (perf_counter() - started) * 1000
            send_log(
                "startup.completed", None, event_at=ready_at, started_at=started_at,
                duration_ms=total_ms,
                timing={"total_ms": round(total_ms, 1), "db_pool_init_ms": round(db_pool_init_ms, 1)},
                **startup_details,
            )
            yield
    finally:
        _app.state.feed_cache = None
        shutdown_tracing()


# /api는 기존 Nginx의 외부 접두사입니다.
app = FastAPI(root_path="/api", lifespan=lifespan)
app.add_middleware(RequestObservabilityMiddleware)
register_exception_handlers(app)

app.include_router(health.router)
for routes in (news, users, categories):
    app.include_router(routes.legacy_router)

api_v1 = APIRouter()
for routes in (news, users, categories):
    api_v1.include_router(routes.router)
app.include_router(api_v1, prefix="/v1")
