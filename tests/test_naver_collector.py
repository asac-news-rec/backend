"""TEST_DATABASE_URL은 이름이 _test로 끝나는 폐기 가능한 PostgreSQL DB만 허용합니다."""

import ast
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import psycopg
from psycopg.conninfo import make_conninfo
import requests

from generate import naver_source as naver
from generate import collect_naver as c


TEST_DSN = os.environ.get("TEST_DATABASE_URL")
CONNECT = psycopg.connect
MODEL = "test-model"
TEMPERATURE = 1.2
GENERATED = {"subtitle": "기사 원문을 바탕으로 작성한 부제입니다", "summary": "기사 원문에 등장하는 사실만을 바탕으로 작성한 요약입니다. 새로운 사실을 덧붙이지 않습니다.", "tags": ["키워드1", "키워드2", "키워드3"]}
METADATA = {"model": MODEL, "requested_model": MODEL, "temperature": TEMPERATURE, "prompt_version": naver.PROMPT_VERSION}
DETAIL = {"title": "원문 제목", "paragraphs": ["첫 번째 본문.", "두 번째 본문."], "published_at": "2026-12-07T10:00:00+09:00", "publisher": "언론사", "author": "기자명", "image_url": "https://example.com/image.jpg", "image_caption": "원문 사진 설명", "modified_at": None}
LIST_HTML = '''<div data-template-id="SECTION_ARTICLE_LIST_FOR_LATEST"><li class="sa_item"><a class="sa_text_title" href="https://n.news.naver.com/mnews/article/001/00001">목록 제목</a><div class="sa_text_press">언론사</div></li></div>'''


def listing(article_id="00001", publisher_id="001", subcategory="청와대"):
    classification = {"category": "정치", "category_code": "100", "subcategory": subcategory, "subcategory_code": "264" if subcategory == "청와대" else "269"}
    return {"article_id": article_id, "publisher_id": publisher_id, "title": "목록 제목", "publisher": "언론사", "url": f"https://n.news.naver.com/mnews/article/{publisher_id}/{article_id}", "image_url": None, **classification, "classifications": [classification]}


def record(item=None):
    return naver.make_record(item or listing(), DETAIL, GENERATED, METADATA)


def response(status=200, text="", retry_after=None):
    result = requests.Response()
    result.status_code = status
    result.encoding = "utf-8"
    result._content = text.encode()
    if retry_after is not None:
        result.headers["Retry-After"] = retry_after
    return result


class DeadlineTests(unittest.TestCase):
    def test_retry_after_seconds_date_and_invalid_fallback(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        self.assertEqual(c.retry_after_deadline("120", now), now + timedelta(seconds=120))
        self.assertEqual(c.retry_after_deadline("Mon, 07 Dec 2026 02:00:00 GMT", now), now + timedelta(hours=2))
        self.assertEqual(c.retry_after_deadline(None, now), now + timedelta(hours=1))
        self.assertEqual(c.retry_after_deadline("bad header", now), now + timedelta(hours=1))
        self.assertEqual(c.retry_after_deadline("0", now), now + timedelta(minutes=1))

    def test_retry_backoff_is_bounded_and_increases(self):
        with patch.object(c.random, "uniform", side_effect=lambda low, high: low):
            self.assertEqual([c.retry_delay(i).total_seconds() for i in range(1, 7)], [300, 600, 1200, 2400, 3600, 3600])


@unittest.skipUnless(TEST_DSN, "TEST_DATABASE_URL이 있어야 실제 PostgreSQL 테스트를 실행합니다.")
class DatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = CONNECT(TEST_DSN, autocommit=True)
        database = cls.admin.execute("SELECT current_database()").fetchone()[0]
        if not database.endswith("_test"):
            cls.admin.close()
            raise ValueError("테스트 전용 DB 이름은 _test로 끝나야 합니다.")
        # 수작업으로 제약을 느슨하게 복제하지 않고 기존 적재기의 실제 DDL을 사용합니다.
        schema_source = Path(os.environ.get(
            "NAVER_TEST_SCHEMA_SOURCE",
            str(Path(__file__).resolve().parents[1] / "generate/load_postgres.py"),
        ))
        tree = ast.parse(schema_source.read_text())
        ddl = next(ast.literal_eval(node.value) for node in tree.body
                   if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "CREATE_TABLE"
                           for target in node.targets))
        cls.admin.execute(ddl)
        cls.admin.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'news_app') THEN CREATE ROLE news_app LOGIN PASSWORD 'local-app-only'; END IF; END $$")
        # 아래 DDL은 _test 이름 검사 이후 테스트 DB에서만 실행합니다.
        for _ in range(2):
            cls.admin.execute("""
                -- 기존 public.news_articles가 있는 DB에 관리 계정으로 적용합니다.
                -- 운영 DB에는 자동 적용하지 않습니다. 같은 SQL을 다시 실행할 수 있습니다.
                BEGIN;
                SET LOCAL lock_timeout = '5s';

                ALTER TABLE public.news_articles
                    ADD COLUMN IF NOT EXISTS source TEXT,
                    ADD COLUMN IF NOT EXISTS source_publisher_id TEXT,
                    ADD COLUMN IF NOT EXISTS source_article_id TEXT;
                CREATE TABLE IF NOT EXISTS public.news_collection_jobs (
                    source TEXT NOT NULL,
                    source_publisher_id TEXT NOT NULL,
                    source_article_id TEXT NOT NULL,
                    listing_payload JSONB NOT NULL CHECK (jsonb_typeof(listing_payload) = 'object'),
                    detail_payload JSONB CHECK (jsonb_typeof(detail_payload) = 'object'),
                    record_payload JSONB CHECK (jsonb_typeof(record_payload) = 'object'),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'processing', 'retry', 'done', 'dead')),
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
                    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    lease_token UUID,
                    lease_until TIMESTAMPTZ,
                    last_run_id TEXT,
                    last_error TEXT,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    finished_at TIMESTAMPTZ,
                    PRIMARY KEY (source, source_publisher_id, source_article_id),
                    CHECK (
                        (status = 'processing' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
                        OR (status <> 'processing' AND lease_token IS NULL AND lease_until IS NULL)
                    )
                );
                CREATE INDEX IF NOT EXISTS news_collection_jobs_ready_idx
                    ON public.news_collection_jobs (source, next_attempt_at, first_seen_at)
                    WHERE status IN ('pending', 'retry');
                CREATE INDEX IF NOT EXISTS news_collection_jobs_lease_idx
                    ON public.news_collection_jobs (source, lease_until) WHERE status = 'processing';
                CREATE INDEX IF NOT EXISTS news_collection_jobs_done_idx
                    ON public.news_collection_jobs (finished_at) WHERE status = 'done';

                CREATE TABLE IF NOT EXISTS public.news_collector_state (
                    service TEXT PRIMARY KEY,
                    blocked_until TIMESTAMPTZ,
                    status_code INTEGER,
                    reason TEXT,
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                );

                COMMENT ON TABLE public.news_collection_jobs IS
                    '원본 식별자별 대기열·단계별 결과·재시도·작업 임대. 완료 시 본문/AI 중간 결과는 비워 중복 저장을 줄인다.';
                COMMENT ON TABLE public.news_collector_state IS
                    'naver/openrouter 요청 중단 시각과 collector의 최근 실행 보고서. JSONL/PVC를 사용하지 않는다.';
                COMMIT;

                -- 001_schema.sql 적용 뒤 자동 커밋 상태에서 이 문장만 단독 실행합니다.
                -- CONCURRENTLY는 트랜잭션 블록 안에서 실행할 수 없습니다.
                -- 기존 뉴스의 INSERT/UPDATE를 허용하면서 원본 식별자 인덱스를 만듭니다.
                CREATE UNIQUE INDEX IF NOT EXISTS news_articles_source_identity_uidx
                    ON public.news_articles (source, source_publisher_id, source_article_id);

                -- 스키마·인덱스 적용 후 관리 계정으로 실행합니다. 실제 서비스 계정이 다르면 바꿉니다.
                BEGIN;
                GRANT USAGE ON SCHEMA public TO news_app;
                GRANT SELECT, INSERT ON public.news_articles TO news_app;
                GRANT SELECT, INSERT, UPDATE, DELETE ON public.news_collection_jobs TO news_app;
                GRANT SELECT, INSERT, UPDATE ON public.news_collector_state TO news_app;
                COMMIT;
            """)
        cls.app_dsn = make_conninfo(TEST_DSN, user="news_app", password="local-app-only")

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.admin.execute("TRUNCATE public.news_collection_jobs, public.news_collector_state, public.news_articles")
        self.conn = CONNECT(self.app_dsn, autocommit=True)
        self.addCleanup(self.conn.close)
        self.store = c.Store(self.conn)
        self.store.verify()

    def due(self):
        self.admin.execute("UPDATE public.news_collection_jobs SET next_attempt_at = clock_timestamp() - interval '1 second'")

    def expire(self):
        self.admin.execute("UPDATE public.news_collection_jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE status = 'processing'")

    def read_job(self):
        return self.store.one("SELECT * FROM public.news_collection_jobs LIMIT 1")

    def test_enqueue_merges_classification_and_preserves_external_identity(self):
        self.store.enqueue([listing(), listing(subcategory="정치일반"), listing(publisher_id="002")])
        self.store.enqueue([listing(subcategory="정치일반")])
        jobs = self.conn.execute("SELECT source_publisher_id, source_article_id, listing_payload FROM public.news_collection_jobs ORDER BY source_publisher_id").fetchall()
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0][:2], ("001", "00001"))
        self.assertEqual(len(jobs[0][2]["classifications"]), 2)
        naver.insert_article(self.conn, record(listing(article_id="00002")))
        self.assertEqual(self.store.enqueue([listing(article_id="00002")]), 0)

    def test_transient_errors_wait_in_db_and_stop_after_five_attempts(self):
        self.store.enqueue([listing()])
        for attempt in range(1, 6):
            job = self.store.claim(f"run-{attempt}")
            self.assertEqual(job["attempts"], attempt)
            self.store.fail(job, requests.Timeout("테스트 응답 시간 초과"))
            state = self.read_job()
            self.assertEqual(state["status"], "dead" if attempt == 5 else "retry")
            self.assertIsNone(self.store.claim("too-early"))
            self.due()
        self.store.enqueue([listing()])
        self.assertIsNone(self.store.claim("no-automatic-resurrection"))
        self.assertEqual(self.read_job()["attempts"], 5)

    def test_crash_lease_expires_and_old_worker_cannot_write(self):
        self.store.enqueue([listing()])
        old = self.store.claim("same-airflow-run")
        self.assertIsNone(self.store.claim("cannot-claim-active"))
        self.expire()
        new = self.store.claim("same-airflow-run")
        self.assertNotEqual(old["lease_token"], new["lease_token"])
        self.assertEqual(new["attempts"], 2)
        with self.assertRaises(c.LeaseLost):
            self.store.save_detail(old, DETAIL)
        self.store.save_detail(new, DETAIL)

    def test_expired_fifth_attempt_becomes_dead(self):
        self.store.enqueue([listing()])
        self.admin.execute("UPDATE public.news_collection_jobs SET attempts = 4")
        self.store.claim("last-attempt")
        self.expire()
        self.assertIsNone(self.store.claim("after-crash"))
        self.assertEqual(self.read_job()["status"], "dead")

    def test_cached_record_survives_final_attempt_crash_without_external_calls(self):
        self.store.enqueue([listing()])
        self.admin.execute("UPDATE public.news_collection_jobs SET attempts = 4")
        old = self.store.claim("last-attempt")
        saved = record()
        saved["source_file"] = None  # 운영에서 실패한 이전 버전의 체크포인트
        self.store.save_record(old, saved)
        self.expire()
        new = self.store.claim("recovery")
        with patch.object(naver, "enrich_article", side_effect=AssertionError("AI 재호출 금지")):
            self.assertTrue(c.process_job(self.store, new, MagicMock(), MagicMock(), MODEL, TEMPERATURE))
        stored = self.conn.execute("SELECT id, source_file, image_caption FROM public.news_articles").fetchone()
        self.assertEqual(stored, (saved["id"], listing()["url"], "원문 사진 설명"))
        self.assertEqual(self.read_job()["status"], "done")
        self.assertIsNone(self.read_job()["record_payload"])

    def test_detail_is_reused_after_ai_timeout(self):
        self.store.enqueue([listing()])
        first = self.store.claim("first")
        client = MagicMock()
        with patch.object(naver, "parse_article_detail", return_value=DETAIL), patch.object(naver, "enrich_article", side_effect=requests.Timeout("AI 지연")):
            with self.assertRaises(requests.Timeout) as error:
                c.process_job(self.store, first, client, MagicMock(), MODEL, TEMPERATURE)
        self.store.fail(first, error.exception)
        self.assertEqual(self.read_job()["detail_payload"], DETAIL)
        self.due()
        second = self.store.claim("second")
        client.reset_mock()
        with patch.object(naver, "enrich_article", return_value=(GENERATED, METADATA)):
            self.assertTrue(c.process_job(self.store, second, client, MagicMock(), MODEL, TEMPERATURE))
        client.get.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT author, paragraphs FROM public.news_articles").fetchone(), ("기자명", DETAIL["paragraphs"]))

    def test_insert_and_done_are_atomic(self):
        self.store.enqueue([listing()])
        job = self.store.claim("atomic")
        saved = record()
        self.store.save_record(job, saved)
        with patch.object(self.store, "owned_update", side_effect=c.LeaseLost("완료 표시 실패")):
            with self.assertRaises(c.LeaseLost):
                self.store.finish(job, saved)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM public.news_articles").fetchone()[0], 0)
        self.assertEqual(self.read_job()["status"], "processing")
        self.assertTrue(self.store.finish(job, saved))
        self.assertFalse(naver.insert_article(self.conn, saved))
        self.assertEqual(self.read_job()["status"], "done")

    def test_rate_limit_is_shared_across_connections_and_stops_requests(self):
        with patch.object(c.requests, "Session") as session:
            session.return_value.get.return_value = response(429, retry_after="7200")
            with c.DbNaverClient(self.store, 0, 0) as client:
                with self.assertRaises(c.ServiceBlocked):
                    client.get("https://news.naver.com/section/100")
            session.return_value.get.assert_called_once()
        with CONNECT(self.app_dsn, autocommit=True) as other, patch.object(c.requests, "Session") as session:
            with c.DbNaverClient(c.Store(other), 0, 0) as client:
                with self.assertRaises(c.ServiceBlocked):
                    client.get("https://news.naver.com/section/100")
            session.return_value.get.assert_not_called()
        state = self.store.one("SELECT * FROM public.news_collector_state WHERE service = 'naver'")
        self.assertEqual(state["status_code"], 429)
        self.assertGreater(state["blocked_until"], datetime.now(timezone.utc) + timedelta(minutes=119))

    def test_ai_limit_is_persisted_without_consuming_article_attempt(self):
        self.store.enqueue([listing()])
        job = self.store.claim("ai-limit")
        with c.DbAiSession(self.store, "fake-key") as ai, patch.object(requests.Session, "post", return_value=response(401)):
            with self.assertRaises(c.ServiceBlocked) as blocked:
                ai.post("https://openrouter.ai/api/v1/chat/completions")
        self.store.defer(job, blocked.exception)
        self.assertEqual(self.read_job()["attempts"], 0)
        self.assertEqual(self.read_job()["status"], "retry")
        self.assertIsNotNone(self.store.blocked("openrouter"))
        self.assertIsNone(self.store.blocked("naver"))

    def test_session_lock_prevents_overlapping_collectors(self):
        self.assertTrue(self.store.acquire())
        with CONNECT(self.app_dsn, autocommit=True) as other:
            store = c.Store(other)
            self.assertFalse(store.acquire())
            self.store.release()
            self.assertTrue(store.acquire())
            store.release()

    def test_skip_locked_claims_another_ready_job(self):
        self.store.enqueue([listing(), listing(article_id="00002")])
        with self.conn.transaction():
            self.conn.execute("SELECT 1 FROM public.news_collection_jobs WHERE source_article_id = '00001' FOR UPDATE")
            with CONNECT(self.app_dsn, autocommit=True) as other:
                job = c.Store(other).claim("another-worker")
                self.assertEqual(job["source_article_id"], "00002")

    def test_prune_only_removes_old_done_jobs_and_keeps_final_news(self):
        self.store.enqueue([listing(), listing(article_id="00002")])
        job = self.store.claim("prune")
        self.store.finish(job, record(job["listing_payload"]))
        self.admin.execute("UPDATE public.news_collection_jobs SET finished_at = clock_timestamp() - interval '8 days' WHERE status = 'done'")
        self.store.prune_completed(7)
        self.assertEqual(self.store.counts(), {"pending": 1})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM public.news_articles").fetchone()[0], 1)

    def run_collector(self, **overrides):
        args = SimpleNamespace(text_model=MODEL, temperature=TEMPERATURE, run_id="integration-run", max_articles=50, min_delay=0, max_delay=0, completed_retention_days=7, categories_file=naver.CATEGORIES_PATH)
        for name, value in overrides.items():
            setattr(args, name, value)
        env = {"PGHOST": "127.0.0.1", "PGDATABASE": "naver_test", "PGUSER": "news_app", "OPENROUTER_API_KEY": "fake-key"}
        with patch.dict(os.environ, env), patch.object(c.psycopg, "connect", side_effect=lambda **kw: CONNECT(self.app_dsn, **kw)), patch.object(naver, "atomic_json", create=True, side_effect=AssertionError("상태 파일 저장 금지")), patch.object(Path, "write_text", side_effect=AssertionError("파일 저장 금지")):
            return c.run(args)

    def test_full_run_visits_47_sections_and_skips_existing_before_detail_ai(self):
        with patch.object(c.DbNaverClient, "get", return_value=response(text=LIST_HTML)) as get, patch.object(naver, "parse_article_detail", return_value=DETAIL), patch.object(naver, "enrich_article", return_value=(GENERATED, METADATA)) as enrich:
            first = self.run_collector()
            self.assertEqual(first["sections_ok"], 47)
            self.assertEqual(first["inserted"], 1)
            self.assertEqual(get.call_count, 48)
            enrich.assert_called_once()
            self.assertEqual(enrich.call_args.kwargs["temperature"], TEMPERATURE)
            get.reset_mock()
            enrich.reset_mock()
            second = self.run_collector()
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(get.call_count, 47)
            enrich.assert_not_called()
        raw = self.conn.execute("SELECT raw_article FROM public.news_articles").fetchone()[0]
        self.assertEqual(len(raw["source_metadata"]["classifications"]), 47)
        self.assertEqual(self.conn.execute("SELECT source_file FROM public.news_articles").fetchone()[0], listing()["url"])
        self.assertEqual(self.store.one("SELECT metadata FROM public.news_collector_state WHERE service = 'collector'")["metadata"]["run_id"], "integration-run")

    def test_listing_interruption_keeps_earlier_candidates_and_next_run_skips_network(self):
        with patch.object(requests.Session, "get", side_effect=[response(text=LIST_HTML), response(403)]) as get:
            first = self.run_collector()
            self.assertEqual(first["status"], "cooldown")
            self.assertEqual(get.call_count, 2)
            self.assertEqual(self.store.counts(), {"pending": 1})
            get.reset_mock()
            second = self.run_collector()
            self.assertEqual(second["status"], "cooldown")
            get.assert_not_called()


    def test_new_cycle_discards_only_previous_unfinished_jobs(self):
        self.store.enqueue([listing(article_id=f"{i:05}") for i in range(1, 8)])
        self.admin.execute("UPDATE public.news_collection_jobs SET status='retry', attempts=1 WHERE source_article_id='00002'")
        self.admin.execute("""UPDATE public.news_collection_jobs SET status='processing', lease_token=gen_random_uuid(),
            lease_until=clock_timestamp()-interval '1 second' WHERE source_article_id='00003'""")
        self.admin.execute("""UPDATE public.news_collection_jobs SET status='processing', lease_token=gen_random_uuid(),
            lease_until=clock_timestamp()+interval '1 hour' WHERE source_article_id IN ('00004','00005')""")
        done = self.store.one("SELECT * FROM public.news_collection_jobs WHERE source_article_id='00005'")
        self.store.finish(done, record(done["listing_payload"]))
        self.admin.execute("UPDATE public.news_collection_jobs SET status='dead',attempts=5 WHERE source_article_id='00006'")
        self.admin.execute("""UPDATE public.news_collection_jobs SET status='retry',last_run_id='new-cycle',
            record_payload=%s WHERE source_article_id='00007'""", (psycopg.types.json.Jsonb(record(listing('00007'))),))
        self.admin.execute("""INSERT INTO public.news_collector_state(service,blocked_until)
            VALUES ('naver',clock_timestamp()+interval '1 hour')""")
        self.assertTrue(self.store.acquire())
        self.addCleanup(self.store.release)
        self.assertEqual(self.store.begin_cycle('new-cycle', True), 3)
        rows = self.conn.execute("SELECT source_article_id,status FROM public.news_collection_jobs ORDER BY source_article_id").fetchall()
        self.assertEqual(rows, [('00004','processing'),('00005','done'),('00006','dead'),('00007','retry')])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM public.news_articles").fetchone()[0], 1)
        self.assertIsNotNone(self.store.blocked('naver'))
        self.store.enqueue([listing('00008')])
        self.assertEqual(self.store.begin_cycle('new-cycle', True), 0)
        self.assertIsNotNone(self.store.one("SELECT * FROM public.news_collection_jobs WHERE source_article_id='00008'"))
        cached = self.store.one("SELECT record_payload FROM public.news_collection_jobs WHERE source_article_id='00007'")
        self.assertEqual(cached['record_payload']['summary'], GENERATED['summary'])

    def test_cleanup_can_be_disabled_and_max_attempts_is_per_new_job(self):
        self.store.enqueue([listing()], max_attempts=2)
        self.assertEqual(self.store.begin_cycle('preserve-cycle', False), 0)
        self.assertEqual(self.read_job()['max_attempts'], 2)
        # 같은 기사 재발견으로 기존 실패 예산을 초기화하지 않습니다.
        self.store.enqueue([listing()], max_attempts=5)
        self.assertEqual(self.read_job()['max_attempts'], 2)
        first = self.store.claim('preserve-cycle')
        self.store.fail(first, ValueError('retryable'))
        self.due()
        second = self.store.claim('preserve-cycle')
        self.store.fail(second, ValueError('retryable'))
        self.assertEqual(self.read_job()['status'], 'dead')
        self.assertEqual(self.read_job()['attempts'], 2)

    def test_time_budget_stops_before_starting_another_article(self):
        with patch.object(c.time, 'monotonic', return_value=10) as clock:
            def discover(store, client, path, report, **kwargs):
                store.enqueue([listing()], max_attempts=kwargs['max_attempts'])
                clock.return_value = 16
            with patch.object(c, 'discover', side_effect=discover), patch.object(c, 'process_job') as process:
                report = self.run_collector(time_budget_seconds=5, max_attempts=2)
        process.assert_not_called()
        self.assertEqual(report['stop_reason'], 'time_budget')
        self.assertEqual(report['processed'], 0)
        self.assertEqual(self.read_job()['status'], 'pending')
        self.assertEqual(self.read_job()['max_attempts'], 2)

    def test_listing_requests_stop_when_run_budget_is_exhausted(self):
        report = {'queued_or_updated': 0, 'sections_ok': 0, 'listing_errors': []}
        client = MagicMock()
        with patch.object(c.time, 'monotonic', return_value=10):
            c.discover(self.store, client, naver.CATEGORIES_PATH, report, deadline=9)
        client.get.assert_not_called()
        self.assertEqual(report['stop_reason'], 'time_budget')
        self.assertEqual(self.store.counts(), {})


if __name__ == "__main__":
    unittest.main()
