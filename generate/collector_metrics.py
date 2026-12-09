"""수집기 구간별 경과·스레드 CPU 시간을 기록하고 회차 통계를 집계합니다.

각 stage 통계는 해당 구간 전체를 포함합니다. article_total 같은 상위 구간과
하위 구간을 더해 회차 시간을 계산하지 않습니다. 회차 경과·프로세스 CPU 시간은
독립적인 시계로 측정하며 P95는 개별 로그의 분포에서 외부 집계합니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import math
import re
import threading
import time
from typing import Callable


_CONTEXT_FIELDS = frozenset({
    "source_publisher_id", "source_article_id", "attempt", "category_code",
    "subcategory_code", "source", "service", "operation", "worker",
})
_STATUSES = ("success", "error", "skipped", "checkpoint_reused", "cache_hit")
_STAGE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9._:/+@=\-]{1,256}\Z")
_MAX_STAGES = 64
_line_lock = threading.Lock()
_REPORT_COUNTS = frozenset({
    "processed", "inserted", "job_errors", "sections_ok", "discarded_jobs",
    "queued_or_updated", "submitted", "max_articles", "deferred", "duplicates_skipped",
})
_REPORT_LABELS = frozenset({
    "status", "stop_reason", "service", "text_model", "finished_at", "blocked_until",
})


def _write_line(line: str) -> None:
    # print의 본문과 개행 쓰기를 함께 보호해 서로 다른 이벤트가 섞이지 않게 합니다.
    with _line_lock:
        print(line, flush=True)


def write_json(event: dict) -> None:
    """호출자가 선택한 비민감 이벤트를 계측 로그와 같은 잠금으로 출력합니다."""
    _write_line(json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("계측 식별자는 길이가 제한된 단일 행 문자열이어야 합니다.")
    return value


def _context(values: dict) -> dict:
    if values.keys() - _CONTEXT_FIELDS:
        raise ValueError("허용되지 않은 계측 문맥 필드입니다.")
    result = {}
    for name, value in values.items():
        if value is None:
            continue
        if name in {"attempt", "worker"}:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("계측 시도 횟수와 worker 번호는 0 이상의 정수여야 합니다.")
            result[name] = value
        elif isinstance(value, (str, int)) and not isinstance(value, bool):
            result[name] = _identifier(str(value))
        else:
            raise ValueError("계측 문맥 값은 짧은 식별자여야 합니다.")
    return result


def _finite_nonnegative(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


@dataclass
class _Totals:
    count: int = 0
    outcomes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_STATUSES, 0))
    wall_ns: int = 0
    cpu_ns: int = 0
    max_wall_ns: int = 0

    def add(self, status: str, wall_ns: int, cpu_ns: int) -> None:
        self.count += 1
        self.outcomes[status] += 1
        self.wall_ns += wall_ns
        self.cpu_ns += cpu_ns
        self.max_wall_ns = max(self.max_wall_ns, wall_ns)

    def snapshot(self) -> dict:
        return {
            "count": self.count, **self.outcomes,
            "total_wall_ms": round(self.wall_ns / 1_000_000, 3),
            "total_thread_cpu_ms": round(self.cpu_ns / 1_000_000, 3),
            "mean_wall_ms": round(self.wall_ns / self.count / 1_000_000, 3),
            "mean_thread_cpu_ms": round(self.cpu_ns / self.count / 1_000_000, 3),
            "max_wall_ms": round(self.max_wall_ns / 1_000_000, 3),
        }


class Span:
    """with 블록 안에서 status와 http_status를 설정할 수 있는 측정 구간입니다."""

    def __init__(self, metrics: CollectorMetrics, stage: str, context: dict):
        self._metrics = metrics
        self._stage = stage
        self._context = context
        self._status = "success"
        self._http_status: int | None = None
        self._entered = False

    @property
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str) -> None:
        if value not in _STATUSES:
            raise ValueError("허용되지 않은 계측 결과 상태입니다.")
        self._status = value

    @property
    def http_status(self) -> int | None:
        return self._http_status

    @http_status.setter
    def http_status(self, value: int | None) -> None:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599
        ):
            raise ValueError("계측 HTTP 상태는 100~599의 정수여야 합니다.")
        self._http_status = value

    def __enter__(self) -> Span:
        if self._entered:
            raise RuntimeError("같은 계측 구간은 재사용할 수 없습니다.")
        self._entered = True
        self._wall_start = self._metrics._perf_ns()
        self._cpu_start = self._metrics._thread_cpu_ns()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        wall_ns = max(0, self._metrics._perf_ns() - self._wall_start)
        cpu_ns = max(0, self._metrics._thread_cpu_ns() - self._cpu_start)
        status = "error" if exc_type is not None else self._status
        event = {
            "event": "collector_stage", "run_id": self._metrics.run_id,
            "stage": self._stage, **self._context, "status": status,
            "wall_ms": round(wall_ns / 1_000_000, 3),
            "thread_cpu_ms": round(cpu_ns / 1_000_000, 3),
        }
        if exc_type is not None:
            # 예외 본문에는 요청 URL·응답·인증값 등이 섞일 수 있어 클래스명만 남깁니다.
            event["error_type"] = exc_type.__name__[:80]
        if self._http_status is not None:
            event["http_status"] = self._http_status
        self._metrics._record(self._stage, status, wall_ns, cpu_ns, event)
        return False


class CollectorMetrics:
    """기사 worker가 공유하는 제한된 크기의 계측 집계기입니다.

    emit은 한 줄로 직렬화된 JSON 문자열을 받습니다. 로그 출력 실패가 기사 처리
    예외를 가리지 않도록 실패 횟수만 별도로 집계합니다. clock 주입은 외부 요청이나
    sleep 없이 측정·중첩 경계를 검증하기 위한 테스트용입니다.
    """

    def __init__(
        self, run_id: str, *, emit: Callable[[str], None] | None = None,
        perf_ns: Callable[[], int] = time.perf_counter_ns,
        thread_cpu_ns: Callable[[], int] = time.thread_time_ns,
        process_cpu_ns: Callable[[], int] = time.process_time_ns,
    ):
        self.run_id = _identifier(run_id)
        self._emit = emit if emit is not None else _write_line
        self._perf_ns = perf_ns
        self._thread_cpu_ns = thread_cpu_ns
        self._process_cpu_ns = process_cpu_ns
        self._wall_start = perf_ns()
        self._process_start = process_cpu_ns()
        self._lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._stages: dict[str, _Totals] = {}
        self._logging_errors = 0
        self._ai_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0}

    def span(self, stage: str, **context) -> Span:
        if not isinstance(stage, str) or not _STAGE.fullmatch(stage):
            raise ValueError("계측 단계는 짧은 영문 소문자 식별자여야 합니다.")
        return Span(self, stage, _context(context))

    def _output(self, event: dict) -> None:
        event["event_at"] = datetime.now(UTC).isoformat()
        try:
            line = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            with self._emit_lock:
                self._emit(line)
        except Exception:
            # 출력 오류의 메시지도 기록하지 않아 원래 예외와 민감정보를 보존합니다.
            with self._lock:
                self._logging_errors += 1

    def _record(self, stage: str, status: str, wall_ns: int, cpu_ns: int, event: dict) -> None:
        with self._lock:
            # 단계 이름을 잘못 동적으로 생성해도 기사 수만큼 집계 상태가 늘지 않습니다.
            bucket = stage if stage in self._stages or len(self._stages) < _MAX_STAGES - 1 else "other"
            totals = self._stages.setdefault(bucket, _Totals())
            totals.add(status, wall_ns, cpu_ns)
        self._output(event)

    def record_usage(self, usage: dict | None) -> None:
        """OpenRouter 사용량에서 허용된 비음수 토큰 수·유한 비용만 합산합니다."""
        if not isinstance(usage, dict):
            return
        with self._lock:
            for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = usage.get(name)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    self._ai_usage[name] += value
            cost = _finite_nonnegative(usage.get("cost"))
            if cost is not None:
                new_cost = self._ai_usage["cost"] + cost
                if math.isfinite(new_cost):
                    self._ai_usage["cost"] = new_cost

    def summary(self) -> dict:
        wall_ns = max(0, self._perf_ns() - self._wall_start)
        cpu_ns = max(0, self._process_cpu_ns() - self._process_start)
        with self._lock:
            return {
                "wall_ms": round(wall_ns / 1_000_000, 3),
                "process_cpu_ms": round(cpu_ns / 1_000_000, 3),
                "stages": {name: totals.snapshot() for name, totals in sorted(self._stages.items())},
                "logging_errors": self._logging_errors,
                "ai_usage": dict(self._ai_usage),
            }

    def emit_run(self, report: dict) -> dict:
        """보고서 원문 대신 허용된 카운터·식별자와 계측 요약만 출력합니다."""
        event = {"event": "collector_run", "run_id": self.run_id}
        for name in _REPORT_COUNTS:
            value = report.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                event[name] = value
        for name in ("elapsed_seconds", "inserted_per_minute"):
            number = _finite_nonnegative(report.get(name))
            if number is not None:
                event[name] = number
        settings = report.get("settings")
        nested_workers = settings.get("workers") if isinstance(settings, dict) else None
        for workers in (report.get("workers"), nested_workers):
            if isinstance(workers, int) and not isinstance(workers, bool) and 1 <= workers <= 8:
                event["workers"] = workers
                break
        for name in _REPORT_LABELS:
            value = report.get(name)
            if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
                event[name] = value
        temperature = report.get("temperature")
        if isinstance(temperature, (int, float)) and not isinstance(temperature, bool) and 0 <= temperature <= 2:
            event["temperature"] = temperature
        if isinstance(report.get("listing_errors"), list):
            event["listing_error_count"] = len(report["listing_errors"])
        event["metrics"] = self.summary()
        self._output(event)
        return event
