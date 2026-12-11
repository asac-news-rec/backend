"""운영 이벤트는 JSON stdout으로, 처리 구간은 OpenTelemetry span으로 기록합니다."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import lru_cache
import json
import math
import os
import re
import sys
from threading import Lock
from time import perf_counter
import urllib.request
from uuid import uuid7

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.datastructures import MutableHeaders


_request_context: ContextVar[dict | None] = ContextVar("request_observability", default=None)
_connection_diagnostics: ContextVar[dict | None] = ContextVar("db_connection_diagnostics", default=None)
_stdout_lock = Lock()
_provider: TracerProvider | None = None
_provider_lock = Lock()
_cached_project_id: str | None = None
_instance_started_at = datetime.now(timezone.utc).isoformat()
_instance_started = perf_counter()
_instance_lock = Lock()
_request_sequence = 0
_request_id_pattern = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_unix_time_pattern = re.compile(r"[0-9]{10,13}(?:\.[0-9]{1,9})?\Z")
_propagator = TraceContextTextMapPropagator()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@lru_cache(maxsize=1)
def _resolve_project_id() -> str | None:
    """라이프사이클 시작 시 한 번만 조회하며 실패한 결과도 캐시합니다."""
    for name in ("GOOGLE_CLOUD_PROJECT", "GCP_PROJECT"):
        project = os.environ.get(name, "").strip()
        if project:
            return project
    if os.environ.get("K_SERVICE"):
        request = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/project/project-id",
            headers={"Metadata-Flavor": "Google"},
        )
        try:
            with urllib.request.urlopen(request, timeout=0.5) as response:
                return response.read(256).decode("ascii").strip() or None
        except (OSError, ValueError):
            pass
    return None


def configure_tracing() -> TracerProvider:
    """수집 주소가 없으면 추적 ID만 생성하고 외부로 span을 전송하지 않습니다."""
    global _provider, _cached_project_id
    with _provider_lock:
        _cached_project_id = _resolve_project_id()
        if _provider is not None:
            return _provider
        ratio = float(os.environ.get("OTEL_TRACES_SAMPLER_ARG", "1"))
        if not math.isfinite(ratio) or not 0 <= ratio <= 1:
            raise ValueError("OTEL_TRACES_SAMPLER_ARG must be between 0 and 1")
        provider = TracerProvider(
            resource=Resource.create({
                "service.name": os.environ.get("OTEL_SERVICE_NAME", "news-feed-was"),
                "service.version": os.environ.get("K_REVISION", "local"),
            }),
            sampler=ParentBased(TraceIdRatioBased(ratio)),
        )
        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        if not endpoint and os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            endpoint = os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/") + "/v1/traces"
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=2)))
        _provider = provider
        return provider


def shutdown_tracing() -> None:
    global _provider, _cached_project_id
    with _provider_lock:
        provider, _provider = _provider, None
        _cached_project_id = None
        _resolve_project_id.cache_clear()
    if provider is not None:
        provider.shutdown()


def _tracer():
    return configure_tracing().get_tracer("news-feed.observability")


def _parent_context(headers: dict[str, str]):
    context = _propagator.extract(headers)
    if trace.get_current_span(context).get_span_context().is_valid:
        return context
    # 이전 Cloud Run 추적 헤더도 지원합니다. span ID는 10진수입니다.
    match = re.fullmatch(r"([0-9a-f]{32})/([0-9]{1,20})(?:;o=([01]))?", headers.get("x-cloud-trace-context", ""))
    if match:
        span_context = SpanContext(
            trace_id=int(match[1], 16), span_id=int(match[2]), is_remote=True,
            trace_flags=TraceFlags(1 if match[3] == "1" else 0),
        )
        if span_context.is_valid:
            return trace.set_span_in_context(NonRecordingSpan(span_context))
    return context


def outbound_trace_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    _propagator.inject(headers)
    return headers


def outbound_request_headers() -> dict[str, str]:
    """현재 HTTP 요청의 운영 ID와 기존 추적 헤더를 다음 서버로 전달합니다."""
    headers = outbound_trace_headers()
    context = _request_context.get()
    if context is not None:
        headers["X-Request-ID"] = context["request_id"]
    return headers


def send_log(event: str, request_id: str | None, *, event_at: str | None = None,
             source: str = "was", destination: str = "was", **details) -> None:
    """출력 실패가 업무 API의 성공·실패를 바꾸지 않게 합니다."""
    logged_at = utc_now()
    context = _request_context.get()
    span_context = trace.get_current_span().get_span_context()
    record = {
        "schema_version": 1, "event_id": str(uuid7()),
        "severity": "ERROR" if event.endswith("failed") or details.get("status_code", 0) >= 500 else "INFO",
        "event_at": event_at or logged_at, "logged_at": logged_at,
        "service": "was", "source": source, "destination": destination,
        "request_id": request_id, "event": event, **details,
    }
    record["time"] = record["event_at"]
    if context and context.get("feed_request_id") is not None:
        record["feed_request_id"] = context["feed_request_id"]
    if context and context.get("input") is not None:
        record["input"] = context["input"]
    if event == "request.validated" and context is not None:
        context["input"] = details.get("input", {})
    if span_context.is_valid:
        record.update(trace_id=f"{span_context.trace_id:032x}", span_id=f"{span_context.span_id:016x}")
        project = _cached_project_id
        if project:
            record["logging.googleapis.com/trace"] = f"projects/{project}/traces/{span_context.trace_id:032x}"
        record["logging.googleapis.com/spanId"] = f"{span_context.span_id:016x}"
        record["logging.googleapis.com/trace_sampled"] = span_context.trace_flags.sampled
    try:
        line = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with _stdout_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    except (OSError, ValueError, TypeError):
        # 원문 이벤트·인증 정보나 예외 메시지를 비상 로그에 복제하지 않습니다.
        try:
            sys.stderr.write('{"severity":"ERROR","event":"logging.write.failed"}\n')
            sys.stderr.flush()
        except OSError:
            pass


def _accumulate_timing(destination: str, operation: str, duration_ms: float, failed: bool) -> None:
    context = _request_context.get()
    if context is None:
        return
    with context["timing_lock"]:
        timing = context["timing"]
        call = timing.setdefault(destination, {"ms": 0.0, "calls": 0})
        call["ms"] += duration_ms
        call["calls"] += 1
        if operation == "acquire_connection":
            timing["db_pool_wait_ms"] += duration_ms
        if failed:
            timing["failed_calls"] += 1


def _timing_summary(state: dict, total_ms: float) -> dict:
    with state["timing_lock"]:
        timing = state["timing"]
        summary = {}
        for destination, call in timing.items():
            if isinstance(call, dict):
                summary[f"{destination}_ms"] = round(call["ms"], 1)
                summary[f"{destination}_calls"] = call["calls"]
        other_ms = total_ms - timing["db"]["ms"] - timing["inference"]["ms"]
        summary.update(
            total_ms=round(total_ms, 1),
            db_pool_wait_ms=round(timing["db_pool_wait_ms"], 1),
            other_ms=round(other_ms, 1) if other_ms >= 0 else None,
            failed_calls=timing["failed_calls"],
        )
        return summary


_preparation_stages = frozenset({
    "tracing_ready", "request_logged", "route_entered", "body_received",
    "auth_dispatch", "auth_started", "auth_finished",
    "validation_started", "validation_finished", "handler_entered",
    "service_entered", "first_external_call",
})


def mark_preparation(stage: str, *, at: float | None = None, boundary: str | None = None) -> None:
    """피드 요청의 경계 시각만 기록합니다. 원문·쿠키·독자 정보는 보관하지 않습니다."""
    context = _request_context.get()
    if context is None or stage not in _preparation_stages or context.get("preparation") is None:
        return
    with context["timing_lock"]:
        preparation = context.get("preparation")
        if preparation is None or preparation.get("until") is not None:
            return
        elapsed = ((perf_counter() if at is None else at) - preparation["started"]) * 1000
        preparation["checkpoints"].setdefault(stage, elapsed)
        if boundary is not None:
            preparation["until"] = boundary


@contextmanager
def observe_body_validation():
    """본문 모델 검증을 그대로 호출하고 시작/종료 시각만 남깁니다."""
    mark_preparation("validation_started")
    try:
        yield
    finally:
        mark_preparation("validation_finished")


def _preparation_summary(state: dict, total_ms: float, terminal: str) -> dict:
    if state.get("preparation") is None:
        return {}
    with state["timing_lock"]:
        preparation = state.get("preparation")
        if preparation is None:
            return {}
        points = dict(preparation["checkpoints"])
        until = preparation.get("until")
        receive_wait_ms = preparation["receive_wait_ms"]
        body_chunks = preparation["body_chunks"]
        body_bytes = preparation["body_bytes"]
    if until is None:
        points[terminal] = total_ms
    end_ms = points["first_external_call"] if until is not None else total_ms
    ordered = sorted(((key, value) for key, value in points.items() if value <= end_ms),
                     key=lambda item: item[1])
    intervals = [
        {"from": left[0], "to": right[0], "duration_ms": round(right[1] - left[1], 3)}
        for left, right in zip(ordered, ordered[1:])
    ]
    measurements = {"body_receive_wait_ms": round(receive_wait_ms, 3)}
    for field, first, last in (
        ("tracing_setup_ms", "was_received", "tracing_ready"),
        ("receipt_logging_ms", "tracing_ready", "request_logged"),
        ("auth_dispatch_ms", "auth_dispatch", "auth_started"),
        ("auth_verify_ms", "auth_started", "auth_finished"),
        ("body_validation_ms", "validation_started", "validation_finished"),
        ("handler_dispatch_ms", "validation_finished", "handler_entered"),
    ):
        if first in points and last in points and points[last] >= points[first]:
            measurements[field] = round(points[last] - points[first], 3)
    return {"preparation": {
        "until": until or terminal, "total_ms": round(end_ms, 3),
        "checkpoints_ms": {key: round(value, 3) for key, value in ordered},
        "intervals": intervals, "measurements": measurements,
        "body_chunks": body_chunks, "body_bytes": body_bytes,
    }}


def _next_request_sequence() -> int:
    global _request_sequence
    with _instance_lock:
        _request_sequence += 1
        return _request_sequence


def _instance_summary(request_sequence: int) -> dict:
    return {
        "revision": os.environ.get("K_REVISION", "local"),
        "started_at": _instance_started_at,
        "uptime_s": round(perf_counter() - _instance_started, 1),
        "request_seq": request_sequence,
        # 프로세스의 첫 HTTP 요청 표시입니다. Cloud Run 기동 지연의 증명은 아닙니다.
        "cold_start": request_sequence == 1,
    }


@contextmanager
def log_external_call(request_id: str, destination: str, operation: str):
    call_id = str(uuid7())
    started_at, started = utc_now(), perf_counter()
    mark_preparation("first_external_call", at=started, boundary=f"{destination}.{operation}")
    with _tracer().start_as_current_span(
        f"{destination}.{operation}", kind=SpanKind.CLIENT,
        attributes={"request.id": request_id, "call.id": call_id, "operation": operation},
        record_exception=False, set_status_on_exception=False,
    ) as span:
        if os.environ.get("LOG_CALL_START_EVENTS", "true").lower() != "false":
            send_log(f"{destination}.request.started", request_id, event_at=started_at,
                     destination=destination, call_id=call_id, operation=operation, started_at=started_at)
        details = {}
        failed = False
        try:
            yield details
        except BaseException as exc:
            duration_ms = (perf_counter() - started) * 1000
            failed = True
            failed_at = utc_now()
            span.set_status(Status(StatusCode.ERROR))
            span.set_attribute("error.type", type(exc).__name__)
            send_log(f"{destination}.call.failed", request_id, event_at=failed_at,
                     destination=destination, call_id=call_id, operation=operation,
                     started_at=started_at, failed_at=failed_at,
                     duration_ms=duration_ms, error_type=type(exc).__name__,
                     **({"connection_acquisition": details["connection_acquisition"]}
                        if "connection_acquisition" in details else {}))
            raise
        else:
            duration_ms = (perf_counter() - started) * 1000
            received_at = utc_now()
            if details.get("status_code", 0) >= 400:
                span.set_status(Status(StatusCode.ERROR))
            send_log(f"{destination}.response.received", request_id, event_at=received_at,
                     source=destination, destination="was", call_id=call_id, operation=operation,
                     started_at=started_at, received_at=received_at,
                     duration_ms=duration_ms, **details)
        finally:
            _accumulate_timing(destination, operation, duration_ms, failed)


def fetch_query_rows(cursor, query, params, *, operation: str):
    """SQL 호출/결과 변환을 관측하되 상위 DB 시간에 중복 합산하지 않습니다."""
    context = _request_context.get()
    if context is None:
        cursor.execute(query, params)
        return cursor.fetchall()

    request_id = context["request_id"]
    started_at, started = utc_now(), perf_counter()
    executed = None
    phase = "execute"
    try:
        cursor.execute(query, params)
        executed = perf_counter()
        phase = "fetch"
        rows = cursor.fetchall()
        finished = perf_counter()
    except BaseException as exc:
        finished = perf_counter()
        send_log(
            "db.query.failed", request_id, destination="db",
            operation=operation, started_at=started_at,
            duration_ms=(finished - started) * 1000,
            execute_ms=((executed or finished) - started) * 1000,
            fetch_ms=(finished - executed) * 1000 if executed is not None else None,
            failed_phase=phase, error_type=type(exc).__name__,
            timing_scope="was_client",
        )
        raise

    send_log(
        "db.query.completed", request_id, destination="db",
        operation=operation, started_at=started_at,
        duration_ms=(finished - started) * 1000,
        execute_ms=(executed - started) * 1000,
        fetch_ms=(finished - executed) * 1000,
        row_count=len(rows), timing_scope="was_client",
    )
    return rows


@contextmanager
def capture_connection_diagnostics(details):
    """DB 모듈을 역으로 참조하지 않고 기존 호출 로그에 진단 정보를 전달합니다."""
    captured = {}
    token = _connection_diagnostics.set(captured)
    try:
        yield
    finally:
        _connection_diagnostics.reset(token)
        if details is not None:
            details.update(captured)


def record_connection_acquisition(details: dict) -> None:
    captured = _connection_diagnostics.get()
    if captured is not None:
        captured["connection_acquisition"] = details


@contextmanager
def observed_connection(connect, observe):
    """풀 대기/연결 확보와 트랜잭션 종료를 쿼리 호출과 별도로 측정합니다."""
    with observe("db", "acquire_connection") as details:
        with capture_connection_diagnostics(details):
            manager = connect()
            connection = manager.__enter__()
    try:
        yield connection
    except BaseException:
        exc_info = sys.exc_info()
        with observe("db", "rollback_and_release"):
            suppressed = manager.__exit__(*exc_info)
        if not suppressed:
            raise
    else:
        with observe("db", "commit_and_release"):
            manager.__exit__(None, None, None)


def bind_feed_request_id(feed_request_id: str) -> None:
    """피드 반환 ID를 현재 요청에 연결해 이후 성공·실패 로그에 함께 기록합니다."""
    context = _request_context.get()
    if context is not None:
        context["feed_request_id"] = feed_request_id


def with_output_summary(value):
    """원문 응답을 복제하지 않고 공개된 결과의 크기·ID·상태만 기록합니다."""
    context = _request_context.get()
    if context is not None and isinstance(value, dict):
        output = {key: value[key] for key in ("request_id", "status", "is_liked", "changed", "article_id") if key in value}
        if "items" in value:
            feed_request_id = output.pop("request_id", None)
            if feed_request_id is not None:
                bind_feed_request_id(feed_request_id)
            output.update(item_count=len(value["items"]), has_next_cursor=value.get("next_cursor") is not None)
        for field in ("category_list", "sub_category_list"):
            if field in value:
                output["item_count"] = len(value[field])
        if "content" in value:
            output["article_id"] = value["content"].get("article_id")
        context["output"] = output
    return value


def _proxy_timing(headers: dict[str, str], received: datetime) -> dict:
    # 관리하는 Nginx가 외부 입력 헤더를 덮어쓰는 환경에서만 활성화합니다.
    if os.environ.get("TRUST_PROXY_TIMING_HEADERS", "false").lower() != "true" or headers.get("x-request-forwarder") not in ("nginx", "frontend_proxy"):
        return {}
    result = {}
    for header, field in (("x-nginx-location-entered-at", "nginx_location_entered_at_unix"),
                          ("x-nginx-forwarded-at", "nginx_forwarded_at_unix"),
                          ("x-gateway-received-at", "gateway_received_at_unix"),
                          ("x-gateway-forwarded-at", "gateway_forwarded_at_unix")):
        raw = headers.get(header, "")
        if _unix_time_pattern.fullmatch(raw):
            result[field] = float(raw)
    if "nginx_forwarded_at_unix" in result:
        elapsed = (received.timestamp() - result["nginx_forwarded_at_unix"]) * 1000
        result["nginx_forward_to_was_observed_ms"] = elapsed if elapsed >= 0 else None
        result["proxy_clock_skew_detected"] = elapsed < 0
    if "gateway_forwarded_at_unix" in result:
        elapsed = (received.timestamp() - result["gateway_forwarded_at_unix"]) * 1000
        result["gateway_forward_to_was_observed_ms"] = elapsed if elapsed >= 0 else None
    return result


class RequestObservabilityMiddleware:
    """body를 읽거나 모으지 않고 ASGI 수신·헤더 준비·마지막 body 전송을 관측합니다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = perf_counter()
        received = datetime.now(timezone.utc)
        received_at = received.isoformat()
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        candidate = headers.get("x-request-id", "")
        request_id = candidate if _request_id_pattern.fullmatch(candidate) else str(uuid7())
        scope.setdefault("state", {})["request_id"] = request_id
        state = {
            "request_id": request_id, "output": {}, "timing_lock": Lock(),
            "timing": {
                "db": {"ms": 0.0, "calls": 0},
                "inference": {"ms": 0.0, "calls": 0},
                "db_pool_wait_ms": 0.0, "failed_calls": 0,
            },
        }
        request_sequence = _next_request_sequence()
        token = _request_context.set(state)
        peer = headers.get("x-request-forwarder")
        peer = peer if peer in ("nginx", "frontend_proxy") else "client"
        status_code, response_complete = None, False
        ready_at = None
        bytes_sent = 0
        method, path = scope["method"], scope["path"]
        preparation_enabled = method == "POST" and path == "/v1/news/feed"
        if preparation_enabled:
            state["preparation"] = {
                "started": started, "checkpoints": {"was_received": 0.0},
                "receive_wait_ms": 0.0, "body_chunks": 0, "body_bytes": 0,
            }

        async def observed_receive():
            waiting = perf_counter()
            message = await receive()
            finished = perf_counter()
            if message["type"] == "http.request":
                with state["timing_lock"]:
                    preparation = state["preparation"]
                    if preparation.get("until") is None:
                        preparation["receive_wait_ms"] += (finished - waiting) * 1000
                        preparation["body_chunks"] += 1
                        preparation["body_bytes"] += len(message.get("body", b""))
                if not message.get("more_body", False):
                    mark_preparation("body_received", at=finished)
            return message

        try:
            with _tracer().start_as_current_span(
                f"HTTP {method}", context=_parent_context(headers), kind=SpanKind.SERVER,
                attributes={"http.request.method": method, "request.id": request_id},
                record_exception=False, set_status_on_exception=False,
            ) as span:
                mark_preparation("tracing_ready")
                send_log("request.received", request_id, event_at=received_at, source=peer,
                         method=method, path=path, received_at=received_at, **_proxy_timing(headers, received))
                mark_preparation("request_logged")

                async def observed_send(message):
                    nonlocal status_code, ready_at, response_complete, bytes_sent
                    if message["type"] == "http.response.start":
                        status_code = message["status"]
                        ready_at = utc_now()
                        elapsed = (perf_counter() - started) * 1000
                        response_headers = MutableHeaders(scope=message)
                        response_headers["X-Request-ID"] = request_id
                        response_headers["X-Trace-ID"] = f"{span.get_span_context().trace_id:032x}"
                        response_headers["X-WAS-Received-At"] = received_at
                        response_headers["X-WAS-Response-Ready-At"] = ready_at
                        response_headers.append("Server-Timing", f"was_ready;dur={elapsed:.3f}")
                        for key, value in outbound_trace_headers().items():
                            response_headers[key] = value
                        span.set_attribute("http.response.status_code", status_code)
                        if status_code >= 500:
                            span.set_status(Status(StatusCode.ERROR))
                        send_log("response.ready", request_id, event_at=ready_at, destination=peer,
                                 method=method, path=path, status_code=status_code, received_at=received_at,
                                 response_ready_at=ready_at, duration_ms=elapsed, output=state["output"])
                    await send(message)
                    if message["type"] == "http.response.body":
                        bytes_sent += len(message.get("body", b""))
                        if not message.get("more_body", False):
                            response_complete = True
                            completed_at = utc_now()
                            total_ms = (perf_counter() - started) * 1000
                            send_log("response.completed", request_id, event_at=completed_at,
                                     destination=peer, method=method, path=path, status_code=status_code,
                                     received_at=received_at, response_ready_at=ready_at,
                                     response_completed_at=completed_at, duration_ms=total_ms,
                                     response_bytes=bytes_sent, output=state["output"],
                                     timing=_timing_summary(state, total_ms), instance=_instance_summary(request_sequence),
                                     **_preparation_summary(state, total_ms, "response_completed"))

                try:
                    await self.app(scope, observed_receive if preparation_enabled else receive, observed_send)
                except BaseException as exc:
                    span.set_status(Status(StatusCode.ERROR))
                    span.set_attribute("error.type", type(exc).__name__)
                    total_ms = (perf_counter() - started) * 1000
                    send_log("request.failed", request_id, method=method, path=path,
                             status_code=status_code if status_code is not None else 500,
                             duration_ms=total_ms,
                             error_type=type(exc).__name__, response_complete=response_complete,
                             timing=_timing_summary(state, total_ms), instance=_instance_summary(request_sequence),
                             **_preparation_summary(state, total_ms, "request_failed"))
                    raise
                finally:
                    route = scope.get("route")
                    if route is not None:
                        span.update_name(f"{method} {route.path}")
                        span.set_attribute("http.route", route.path)
        finally:
            _request_context.reset(token)
