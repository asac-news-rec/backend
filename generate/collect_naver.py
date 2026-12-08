"""네이버 뉴스 → OpenRouter 보강 → PostgreSQL. 파일에 진행 상태를 저장하지 않습니다."""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import random
import time
from urllib.parse import urlsplit
import uuid

from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import requests

# 같은 패키지의 네이버 파서·AI 프롬프트·기사 계약을 사용합니다.
from . import naver_source as naver


LOCK_KEY = (174935, 1)  # 같은 DB에서 새 수집기끼리 겹치는 실행을 막는 세션 잠금
LEASE = timedelta(minutes=10)


class LeaseLost(RuntimeError):
    """이미 만료되거나 다른 실행이 회수한 작업에는 결과를 쓰지 않습니다."""


class ServiceBlocked(RuntimeError):
    def __init__(self, service: str, until: datetime):
        self.service, self.until = service, until
        super().__init__(f"{service}: {until.isoformat()} 이후 재개")


def retry_after_deadline(value: str | None, now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    try:
        deadline = now + timedelta(seconds=int(value)) if value and value.isdecimal() else parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError, OverflowError):
        deadline = now + timedelta(hours=1)
    return max(deadline, now + timedelta(minutes=1))


def retry_delay(attempts: int) -> timedelta:
    seconds = min(3600, 300 * 2 ** min(max(attempts - 1, 0), 4))
    return timedelta(seconds=min(3600, random.uniform(seconds, seconds * 1.2)))


def parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized not in {"true", "false", "1", "0"}:
        raise ValueError("discard-previous-unfinished는 true 또는 false여야 합니다.")
    return normalized in {"true", "1"}


@dataclass(frozen=True)
class CollectionSettings:
    max_articles: int
    time_budget_seconds: int
    max_attempts: int
    discard_previous_unfinished: bool
    min_delay: float
    max_delay: float
    completed_retention_days: int

    @classmethod
    def from_args(cls, args):
        def value(name: str, environment: str, default):
            supplied = getattr(args, name, None)
            return supplied if supplied is not None else os.environ.get(environment, default)

        def positive(name: str, environment: str, default: int) -> int:
            raw = value(name, environment, default)
            try:
                number = int(str(raw))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{name}는 양의 정수여야 합니다.") from exc
            if number < 1:
                raise ValueError(f"{name}는 양의 정수여야 합니다.")
            return number

        try:
            minimum = float(value("min_delay", "NAVER_MIN_DELAY_SECONDS", 2))
            maximum = float(value("max_delay", "NAVER_MAX_DELAY_SECONDS", 5))
        except (ValueError, TypeError) as exc:
            raise ValueError("요청 간격은 숫자여야 합니다.") from exc
        if not (math.isfinite(minimum) and math.isfinite(maximum) and 0 <= minimum <= maximum):
            raise ValueError("요청 간격은 유한한 숫자이고 0 <= min-delay <= max-delay여야 합니다.")
        return cls(
            max_articles=positive("max_articles", "NAVER_MAX_ARTICLES", 250),
            time_budget_seconds=positive("time_budget_seconds", "NAVER_TIME_BUDGET_SECONDS", 1200),
            max_attempts=positive("max_attempts", "NAVER_MAX_ATTEMPTS", 5),
            discard_previous_unfinished=parse_bool(value(
                "discard_previous_unfinished", "NAVER_DISCARD_PREVIOUS_UNFINISHED", True,
            )),
            min_delay=minimum, max_delay=maximum,
            completed_retention_days=positive("completed_retention_days", "NAVER_COMPLETED_RETENTION_DAYS", 7),
        )


class Store:
    """autocommit 연결을 사용하고 여러 쓰기를 묶을 때만 짧은 트랜잭션을 엽니다."""

    def __init__(self, conn):
        self.conn = conn

    def one(self, query, params=()):
        with self.conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(query, params).fetchone()

    def verify(self):
        naver.verify_db_schema(self.conn)
        self.conn.execute("SELECT listing_payload, detail_payload, record_payload, status, attempts, max_attempts, next_attempt_at, lease_token, lease_until FROM public.news_collection_jobs LIMIT 0")
        self.conn.execute("SELECT service, blocked_until, status_code, reason, metadata FROM public.news_collector_state LIMIT 0")

    def acquire(self) -> bool:
        return self.conn.execute("SELECT pg_try_advisory_lock(%s, %s)", LOCK_KEY).fetchone()[0]

    def release(self):
        if not self.conn.closed:
            self.conn.execute("SELECT pg_advisory_unlock(%s, %s)", LOCK_KEY)

    def blocked(self, service: str):
        return self.one("SELECT blocked_until FROM public.news_collector_state WHERE service = %s AND blocked_until > clock_timestamp()", (service,))

    def check_allowed(self, service: str):
        state = self.blocked(service)
        if state:
            raise ServiceBlocked(service, state["blocked_until"])

    def block(self, service: str, response: requests.Response):
        deadline = retry_after_deadline(response.headers.get("Retry-After"))
        state = self.one("""
            INSERT INTO public.news_collector_state AS s (service, blocked_until, status_code, reason)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (service) DO UPDATE SET
                blocked_until = GREATEST(s.blocked_until, EXCLUDED.blocked_until),
                status_code = EXCLUDED.status_code, reason = EXCLUDED.reason,
                updated_at = clock_timestamp()
            RETURNING blocked_until
        """, (service, deadline, response.status_code, f"HTTP {response.status_code}"))
        raise ServiceBlocked(service, state["blocked_until"])

    def begin_cycle(self, run_id: str, discard_previous_unfinished: bool) -> int:
        """수집기 세션 잠금 획득 후 새 회차에서만 이전 미완료 작업을 정리합니다."""
        with self.conn.transaction():
            previous = self.one(
                "SELECT metadata FROM public.news_collector_state WHERE service = 'collector_cycle' FOR UPDATE"
            )
            if previous and previous["metadata"].get("run_id") == run_id:
                return 0
            removed = 0
            if discard_previous_unfinished:
                with self.conn.cursor() as cursor:
                    cursor.execute("""
                        DELETE FROM public.news_collection_jobs
                        WHERE source = %s AND last_run_id IS DISTINCT FROM %s
                        AND (status IN ('pending', 'retry')
                             OR (status = 'processing' AND lease_until <= clock_timestamp()))
                    """, (naver.SOURCE, run_id))
                    removed = cursor.rowcount
            self.conn.execute("""
                INSERT INTO public.news_collector_state AS s (service, metadata)
                VALUES ('collector_cycle', %s)
                ON CONFLICT (service) DO UPDATE SET
                    metadata = EXCLUDED.metadata, updated_at = clock_timestamp()
            """, (Jsonb({"run_id": run_id, "discarded_jobs": removed}),))
        return removed

    def enqueue(self, articles: list[dict], max_attempts: int = 5) -> int:
        # 같은 INSERT 안의 중복 키도 합쳐 ON CONFLICT의 중복 갱신 오류를 방지합니다.
        unique = {}
        for article in articles:
            key = naver.source_key(article)
            if key not in unique:
                unique[key] = {**article, "classifications": list(article["classifications"])}
            else:
                for classification in article["classifications"]:
                    if classification not in unique[key]["classifications"]:
                        unique[key]["classifications"].append(classification)
        if not unique:
            return 0
        with self.conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO public.news_collection_jobs AS j
                    (source, source_publisher_id, source_article_id, listing_payload, max_attempts)
                SELECT %s, item->>'publisher_id', item->>'article_id', item, %s
                FROM jsonb_array_elements(%s) AS entries(item)
                WHERE NOT EXISTS (
                    SELECT 1 FROM public.news_articles n WHERE n.source = %s
                    AND n.source_publisher_id = item->>'publisher_id'
                    AND n.source_article_id = item->>'article_id'
                )
                ON CONFLICT (source, source_publisher_id, source_article_id) DO UPDATE SET
                    listing_payload = jsonb_set(j.listing_payload, '{classifications}', (
                        SELECT jsonb_agg(DISTINCT c) FROM jsonb_array_elements(
                            (j.listing_payload->'classifications') || (EXCLUDED.listing_payload->'classifications')
                        ) AS classifications(c)
                    )), updated_at = clock_timestamp()
            """, (naver.SOURCE, max_attempts, Jsonb(list(unique.values())), naver.SOURCE))
            return cursor.rowcount

    def claim(self, run_id: str):
        with self.conn.transaction():
            # Pod 강제 종료로 남은 임대는 만료 후 회수합니다. 최종 결과가 있으면 적재를 재시도합니다.
            self.conn.execute("""
                UPDATE public.news_collection_jobs SET
                    status = CASE WHEN attempts >= max_attempts AND record_payload IS NULL THEN 'dead' ELSE 'retry' END,
                    lease_token = NULL, lease_until = NULL, next_attempt_at = clock_timestamp(),
                    last_error = '이전 작업의 임대 만료', updated_at = clock_timestamp()
                WHERE source = %s AND status = 'processing' AND lease_until <= clock_timestamp()
            """, (naver.SOURCE,))
            self.conn.execute("""
                UPDATE public.news_collection_jobs SET status = 'dead', updated_at = clock_timestamp()
                WHERE source = %s AND status IN ('pending', 'retry')
                AND attempts >= max_attempts AND record_payload IS NULL
            """, (naver.SOURCE,))
            return self.one("""
                WITH candidate AS (
                    SELECT source, source_publisher_id, source_article_id
                    FROM public.news_collection_jobs
                    WHERE source = %s AND status IN ('pending', 'retry')
                    AND next_attempt_at <= clock_timestamp()
                    ORDER BY next_attempt_at, first_seen_at, source_publisher_id, source_article_id
                    FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE public.news_collection_jobs j SET status = 'processing',
                    attempts = j.attempts + 1, lease_token = %s,
                    lease_until = clock_timestamp() + %s, last_run_id = %s,
                    updated_at = clock_timestamp()
                FROM candidate c WHERE (j.source, j.source_publisher_id, j.source_article_id)
                    = (c.source, c.source_publisher_id, c.source_article_id)
                RETURNING j.*
            """, (naver.SOURCE, uuid.uuid7(), LEASE, run_id))

    def owned_update(self, job: dict, assignments: str, values=()):
        # assignments는 아래 메서드의 고정 SQL만 받습니다. 외부 입력을 SQL로 넣지 않습니다.
        row = self.one(f"""
            UPDATE public.news_collection_jobs SET {assignments}, updated_at = clock_timestamp()
            WHERE source = %s AND source_publisher_id = %s AND source_article_id = %s
            AND status = 'processing' AND lease_token = %s AND lease_until > clock_timestamp()
            RETURNING status
        """, (*values, *naver.source_key(job), job["lease_token"]))
        if row is None:
            raise LeaseLost("작업 임대가 만료되거나 회수되었습니다.")

    def save_detail(self, job: dict, detail: dict):
        self.owned_update(job, "detail_payload = %s, lease_until = clock_timestamp() + %s", (Jsonb(detail), LEASE))

    def save_record(self, job: dict, record: dict):
        self.owned_update(job, "record_payload = %s, lease_until = clock_timestamp() + %s", (Jsonb(record), LEASE))

    def finish(self, job: dict, record: dict | None) -> bool:
        with self.conn.transaction():
            # 먼저 행을 잠가 소유권을 확인한 뒤 기사 INSERT와 완료 표시를 함께 확정합니다.
            owned = self.one("""
                SELECT 1 FROM public.news_collection_jobs WHERE source = %s
                AND source_publisher_id = %s AND source_article_id = %s
                AND status = 'processing' AND lease_token = %s AND lease_until > clock_timestamp()
                FOR UPDATE
            """, (*naver.source_key(job), job["lease_token"]))
            if owned is None:
                raise LeaseLost("완료 전에 작업 소유권이 해제되었습니다.")
            inserted = naver.insert_article(self.conn, record) if record is not None else False
            self.owned_update(job, "status = 'done', detail_payload = NULL, record_payload = NULL, lease_token = NULL, lease_until = NULL, last_error = NULL, finished_at = clock_timestamp()")
        return inserted

    def fail(self, job: dict, error: Exception, permanent=False):
        status = "dead" if permanent or job["attempts"] >= job["max_attempts"] else "retry"
        self.owned_update(job, "status = %s, next_attempt_at = clock_timestamp() + %s, lease_token = NULL, lease_until = NULL, last_error = %s",
                          (status, retry_delay(job["attempts"]), str(error)[:1000]))

    def defer(self, job: dict, blocked: ServiceBlocked):
        # 서비스 전체 제한은 기사 자체의 실패 횟수에 포함하지 않습니다.
        self.owned_update(job, "status = 'retry', attempts = GREATEST(0, attempts - 1), next_attempt_at = %s, lease_token = NULL, lease_until = NULL, last_error = %s",
                          (blocked.until, str(blocked)))

    def report(self, report: dict):
        self.conn.execute("""
            INSERT INTO public.news_collector_state (service, metadata) VALUES ('collector', %s)
            ON CONFLICT (service) DO UPDATE SET metadata = EXCLUDED.metadata, updated_at = clock_timestamp()
        """, (Jsonb(report),))

    def counts(self):
        return dict(self.conn.execute("SELECT status, count(*) FROM public.news_collection_jobs WHERE source = %s GROUP BY status", (naver.SOURCE,)).fetchall())

    def prune_completed(self, days: int):
        # 실패·대기 기사는 보존합니다. 삭제한 완료 항목은 news_articles UNIQUE 키로 계속 중복 방지합니다.
        self.conn.execute("DELETE FROM public.news_collection_jobs WHERE source = %s AND status = 'done' AND finished_at < clock_timestamp() - %s",
                          (naver.SOURCE, timedelta(days=days)))


class DbNaverClient:
    def __init__(self, store: Store, min_delay=2, max_delay=5):
        if not 0 <= min_delay <= max_delay:
            raise ValueError("요청 간격은 0 <= min-delay <= max-delay여야 합니다.")
        self.store, self.min_delay, self.max_delay = store, min_delay, max_delay
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0"})
        self.last_request = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.session.close()

    def get(self, url: str):
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or parsed.hostname not in {"news.naver.com", "n.news.naver.com"}:
            raise ValueError("허용된 네이버 뉴스 HTTPS 주소가 아닙니다.")
        self.store.check_allowed("naver")
        if self.last_request is not None:
            remaining = random.uniform(self.min_delay, self.max_delay) - (time.monotonic() - self.last_request)
            if remaining > 0:
                time.sleep(remaining)
        try:
            response = self.session.get(url, timeout=(10, 30))
        finally:
            self.last_request = time.monotonic()
        if response.status_code in {403, 429}:
            self.store.block("naver", response)
        response.raise_for_status()
        return response


class DbAiSession(requests.Session):
    def __init__(self, store: Store, api_key: str):
        super().__init__()
        self.store = store
        self.headers.update({"Authorization": f"Bearer {api_key}"})

    def post(self, *args, **kwargs):
        self.store.check_allowed("openrouter")
        response = super().post(*args, **kwargs)
        if response.status_code in {400, 401, 402, 403, 404, 422, 429}:
            self.store.block("openrouter", response)
        return response


def discover(
    store: Store, client: DbNaverClient, categories_path: Path, report: dict,
    *, max_attempts: int = 5, deadline: float | None = None,
):
    config = json.loads(categories_path.read_text(encoding="utf-8"))
    targets = [(category, child) for category in config["categories"] for child in category["subcategories"]]
    if not targets:
        raise ValueError("수집할 하위 분류가 없습니다.")
    random.shuffle(targets)
    for category, child in targets:
        if deadline is not None and time.monotonic() >= deadline:
            report["stop_reason"] = "time_budget"
            break
        try:
            articles = naver.parse_articles(client.get(child["url"]).text, category, child)
            report["queued_or_updated"] += store.enqueue(articles, max_attempts=max_attempts)
            report["sections_ok"] += 1
            print(f"[목록] {category['category']} > {child['subcategory']}: {len(articles)}건 DB 반영", flush=True)
        except (requests.RequestException, ValueError) as exc:
            report["listing_errors"].append({"url": child["url"], "error": str(exc)[:1000]})
            print(f"[목록 실패] {child['url']}: {type(exc).__name__}", flush=True)
        # 각 목록을 읽은 즉시 DB에 저장하므로 뒤쪽 분류에서 중단돼도 앞쪽 후보는 남습니다.


def reusable(record: dict | None, model: str, temperature: float) -> bool:
    if not record:
        return False
    metadata = record.get("raw_article", {}).get("ai_metadata", {})
    if (metadata.get("requested_model") != model
            or metadata.get("temperature") != temperature
            or metadata.get("prompt_version") != naver.PROMPT_VERSION):
        return False
    try:
        naver.validate_enrichment({name: record[name] for name in ("subtitle", "summary", "tags")})
    except (ValueError, KeyError, TypeError):
        return False
    return True


def process_job(
    store: Store, job: dict, client: DbNaverClient, ai: DbAiSession,
    model: str, temperature: float,
) -> bool:
    listing = job["listing_payload"]
    if naver.find_existing_articles(store.conn, [listing]):
        store.finish(job, None)
        return False
    record = job["record_payload"]
    if not reusable(record, model, temperature):
        detail = job["detail_payload"]
        if detail is None:
            detail = naver.parse_article_detail(client.get(listing["url"]).text, listing)
            store.save_detail(job, detail)
        generated, metadata = naver.enrich_article(ai, model, detail, temperature=temperature)
        record = naver.make_record(listing, detail, generated, metadata)
        store.save_record(job, record)
    # 이전 버전이 저장한 NULL 체크포인트도 AI 재호출 없이 기존 DB 계약에 맞춥니다.
    record["source_file"] = listing["url"]
    record["raw_article"]["source_metadata"]["classifications"] = listing["classifications"]
    return store.finish(job, record)


def run(args) -> dict:
    for name in ("PGHOST", "PGDATABASE", "PGUSER", "OPENROUTER_API_KEY"):
        if not os.environ.get(name):
            raise ValueError(f"필수 환경변수 {name}이 없습니다.")
    model = args.text_model or os.environ.get("OPENROUTER_TEXT_MODEL")
    if not model:
        raise ValueError("--text-model 또는 OPENROUTER_TEXT_MODEL을 지정하세요.")
    temperature = naver.parse_temperature(
        args.temperature if args.temperature is not None else os.environ.get("OPENROUTER_TEMPERATURE")
    )
    settings = CollectionSettings.from_args(args)
    started = time.monotonic()
    deadline = started + settings.time_budget_seconds
    report = {"run_id": args.run_id, "text_model": model, "temperature": temperature,
              "status": "completed", "sections_ok": 0,
              "queued_or_updated": 0, "processed": 0, "inserted": 0, "job_errors": 0, "listing_errors": [],
              "discarded_jobs": 0, "stop_reason": "article_limit", "settings": asdict(settings)}
    with psycopg.connect(connect_timeout=10, autocommit=True, application_name="naver-postgres-collector",
                         options="-c statement_timeout=30000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=30000") as conn:
        store = Store(conn)
        store.verify()
        if not store.acquire():
            return {**report, "status": "already_running"}
        try:
            try:
                for service in ("naver", "openrouter"):
                    store.check_allowed(service)
                report["discarded_jobs"] = store.begin_cycle(args.run_id, settings.discard_previous_unfinished)
                print(f"[회차 시작] {args.run_id}: 이전 미완료 {report['discarded_jobs']}건 정리", flush=True)
                store.prune_completed(settings.completed_retention_days)
                with DbNaverClient(store, settings.min_delay, settings.max_delay) as client, DbAiSession(store, os.environ["OPENROUTER_API_KEY"]) as ai:
                    discover(store, client, args.categories_file, report,
                             max_attempts=settings.max_attempts, deadline=deadline)
                    for _ in range(settings.max_articles):
                        if time.monotonic() >= deadline:
                            report["stop_reason"] = "time_budget"
                            break
                        job = store.claim(args.run_id)
                        if job is None:
                            report["stop_reason"] = "queue_empty_or_not_due"
                            break
                        try:
                            report["inserted"] += int(process_job(store, job, client, ai, model, temperature))
                            print(f"[기사 완료] {job['source_publisher_id']}/{job['source_article_id']}", flush=True)
                        except ServiceBlocked as exc:
                            store.defer(job, exc)
                            raise
                        except (requests.RequestException, ValueError, KeyError, naver.CollectionStopped) as exc:
                            permanent = isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in {404, 410}
                            store.fail(job, exc, permanent=permanent)
                            report["job_errors"] += 1
                            print(f"[기사 실패] {job['source_publisher_id']}/{job['source_article_id']}: {type(exc).__name__}", flush=True)
                        report["processed"] += 1
            except ServiceBlocked as exc:
                report.update(status="cooldown", stop_reason="service_cooldown",
                              service=exc.service, blocked_until=exc.until.isoformat())
            if report["status"] == "completed" and (report["job_errors"] or report["listing_errors"]):
                report["status"] = "completed_with_errors"
            report.update(finished_at=naver.utc_now(), jobs=store.counts(),
                          elapsed_seconds=round(time.monotonic() - started, 3))
            store.report(report)
            return report
        finally:
            store.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=naver.ROOT / ".env")
    parser.add_argument("--categories-file", type=Path, default=naver.CATEGORIES_PATH)
    parser.add_argument("--text-model", help="OpenRouter 모델 ID. 생략 시 OPENROUTER_TEXT_MODEL")
    parser.add_argument("--temperature", type=float,
                        help="0~2의 유한한 숫자. 생략 시 OPENROUTER_TEMPERATURE")
    parser.add_argument("--run-id", default=str(uuid.uuid7()))
    parser.add_argument("--max-articles", type=int, help="NAVER_MAX_ARTICLES, 기본 250")
    parser.add_argument("--time-budget-seconds", type=int, help="NAVER_TIME_BUDGET_SECONDS, 기본 1200")
    parser.add_argument("--max-attempts", type=int, help="NAVER_MAX_ATTEMPTS, 기본 5 (최초 시도 포함)")
    parser.add_argument("--discard-previous-unfinished", help="NAVER_DISCARD_PREVIOUS_UNFINISHED, 기본 true")
    parser.add_argument("--min-delay", type=float, help="NAVER_MIN_DELAY_SECONDS, 기본 2")
    parser.add_argument("--max-delay", type=float, help="NAVER_MAX_DELAY_SECONDS, 기본 5")
    parser.add_argument("--completed-retention-days", type=int, help="NAVER_COMPLETED_RETENTION_DAYS, 기본 7")
    args = parser.parse_args()
    load_dotenv(args.env_file, override=False)
    try:
        naver.load_runtime_secrets()
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
    except (psycopg.Error, requests.RequestException, ValueError, OSError, LeaseLost) as exc:
        parser.exit(1, f"PostgreSQL 뉴스 수집 실패: {exc}\n")


if __name__ == "__main__":
    main()
