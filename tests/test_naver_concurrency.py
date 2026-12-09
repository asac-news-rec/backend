"""실제 격리 PostgreSQL에서 수집기의 동시 처리·중단·작업 임대를 검증합니다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

import requests

from generate import collect_naver as collector
from generate import naver_source as naver
try:
    from tests import test_naver_collector as fixtures
except ImportError:
    import test_naver_collector as fixtures


@unittest.skipUnless(fixtures.TEST_DSN, "TEST_DATABASE_URL이 있어야 PostgreSQL 동시성 테스트를 실행합니다.")
class ConcurrencyTests(unittest.TestCase):
    # 기존 테스트 메서드를 상속하지 않고 _test DB 검사·DDL·정리 절차만 재사용합니다.
    setUpClass = classmethod(fixtures.DatabaseTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.DatabaseTests.tearDownClass.__func__)
    setUp = fixtures.DatabaseTests.setUp
    run_collector = fixtures.DatabaseTests.run_collector

    @staticmethod
    def detail(_html, item):
        key = f"{item['publisher_id']}/{item['article_id']}"
        return {**fixtures.DETAIL, "title": f"원문 제목 {key}", "paragraphs": [f"원문 본문 {key}"]}

    @staticmethod
    def generated(detail):
        key = detail["title"].removeprefix("원문 제목 ")
        return {**fixtures.GENERATED,
                "subtitle": f"기사 {key}의 사실을 바탕으로 작성한 부제입니다",
                "summary": f"기사 {key}의 원문에 등장한 사실만을 바탕으로 작성한 요약입니다. 다른 기사의 내용을 섞지 않습니다."}

    def run_articles(self, articles, enrich=None, **settings):
        def discover(store, _client, _path, report, **kwargs):
            report["queued_or_updated"] += store.enqueue(articles, max_attempts=kwargs["max_attempts"])
            report["sections_ok"] = 47
            # 후보 발견 순서와 시스템 시각의 미세한 차이가 worker 배정을 바꾸지 않게 합니다.
            for offset, item in enumerate(sorted(articles, key=lambda item: (item["publisher_id"], item["article_id"]))):
                store.conn.execute("""UPDATE public.news_collection_jobs
                    SET next_attempt_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + %s * interval '1 second',
                        first_seen_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + %s * interval '1 second'
                    WHERE source=%s AND source_publisher_id=%s AND source_article_id=%s""",
                    (offset, offset, naver.SOURCE, item["publisher_id"], item["article_id"]))

        with patch.object(collector, "discover", side_effect=discover), \
             patch.object(collector.DbNaverClient, "get", return_value=fixtures.response(text="본문 HTML")), \
             patch.object(naver, "parse_article_detail", side_effect=self.detail):
            if enrich is None:
                return self.run_collector(**settings)
            with patch.object(naver, "enrich_article", side_effect=enrich):
                return self.run_collector(**settings)

    def test_two_workers_overlap_with_separate_connections_and_preserve_article_identity(self):
        articles = [fixtures.listing("00001", "001"), fixtures.listing("00001", "002"),
                    fixtures.listing("00002", "001"), fixtures.listing("00003", "001")]
        rendezvous = threading.Barrier(2, timeout=5)
        mutex = threading.Lock()
        calls = []
        backends = set()
        active = maximum_active = 0

        def enrich(session, _model, detail, *, temperature, **_kwargs):
            nonlocal active, maximum_active
            self.assertEqual(temperature, fixtures.TEMPERATURE)
            backend = session.store.conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            with mutex:
                calls.append(detail["title"])
                backends.add(backend)
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                rendezvous.wait()
                return self.generated(detail), fixtures.METADATA
            finally:
                with mutex:
                    active -= 1

        report = self.run_articles(articles, enrich, workers=2)
        self.assertEqual(report["inserted"], len(articles))
        self.assertEqual(maximum_active, 2)
        self.assertGreaterEqual(len(backends), 2)
        self.assertEqual(len(calls), len(set(calls)))
        rows = self.conn.execute("""SELECT source_publisher_id, source_article_id, title, paragraphs, subtitle
                                    FROM public.news_articles""").fetchall()
        self.assertEqual(len(rows), len(articles))
        for publisher, article_id, title, paragraphs, subtitle in rows:
            key = f"{publisher}/{article_id}"
            self.assertEqual(title, f"원문 제목 {key}")
            self.assertEqual(paragraphs, [f"원문 본문 {key}"])
            self.assertIn(key, subtitle)
        self.assertEqual(self.store.counts(), {"done": len(articles)})

    def test_fast_article_commits_while_an_earlier_article_waits_for_ai(self):
        first_started = threading.Event()
        observed = []

        def enrich(session, _model, detail, *, temperature, **_kwargs):
            if detail["title"].endswith("/00001"):
                first_started.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    saved = session.store.conn.execute("SELECT source_article_id FROM public.news_articles").fetchall()
                    if saved:
                        observed.append(saved)
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("첫 기사의 AI가 끝나기 전에 두 번째 기사를 저장하지 못했습니다.")
            else:
                self.assertTrue(first_started.wait(5))
            return self.generated(detail), fixtures.METADATA

        report = self.run_articles([fixtures.listing("00001"), fixtures.listing("00002")], enrich, workers=2)
        self.assertEqual(report["inserted"], 2)
        self.assertEqual(observed, [[("00002",)]])

    def test_claims_are_bounded_and_article_limit_includes_inflight_work(self):
        articles = [fixtures.listing(f"{number:05}") for number in range(1, 9)]
        first_pair = threading.Barrier(2, timeout=5)
        mutex = threading.Lock()
        claims = []
        call_number = 0

        def enrich(session, _model, detail, *, temperature, **_kwargs):
            nonlocal call_number
            with mutex:
                call_number += 1
                number = call_number
            claims.append(session.store.conn.execute(
                "SELECT count(*) FROM public.news_collection_jobs WHERE status='processing'"
            ).fetchone()[0])
            if number <= 2:
                first_pair.wait()
            return self.generated(detail), fixtures.METADATA

        report = self.run_articles(articles, enrich, workers=2, max_articles=3)
        self.assertEqual(report["processed"], 3)
        self.assertEqual(report["inserted"], 3)
        self.assertEqual(call_number, 3)
        self.assertTrue(claims)
        self.assertLessEqual(max(claims), 2)
        self.assertEqual(self.store.counts(), {"done": 3, "pending": 5})

    def test_ai_429_is_shared_and_unsubmitted_article_is_not_requested(self):
        first_started = threading.Event()
        mutex = threading.Lock()
        called = []

        def post(session, _url, **kwargs):
            detail = json.loads(kwargs["json"]["messages"][1]["content"])
            article_id = detail["title"].split("/")[-1]
            with mutex:
                called.append(article_id)
            if article_id == "00002":
                self.assertTrue(first_started.wait(5))
                return fixtures.response(429, retry_after="120")
            if article_id != "00001":
                raise AssertionError("요청 중단 이후 새 기사를 AI에 전달했습니다.")
            first_started.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if session.store.blocked("openrouter") and session.control.stopped:
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("다른 worker의 요청 중단 상태가 DB에 반영되지 않았습니다.")
            payload = {"model": fixtures.MODEL,
                       "choices": [{"message": {"content": json.dumps(self.generated(detail))}}]}
            return fixtures.response(text=json.dumps(payload))

        with patch.object(requests.Session, "post", autospec=True, side_effect=post):
            report = self.run_articles([fixtures.listing(f"{number:05}") for number in range(1, 4)], workers=2)
        self.assertEqual(report["status"], "cooldown")
        self.assertCountEqual(called, ["00001", "00002"])
        blocked = self.store.blocked("openrouter")
        self.assertIsNotNone(blocked)
        self.assertGreater(blocked["blocked_until"], datetime.now(timezone.utc))
        rows = self.conn.execute("""SELECT source_article_id, status, attempts, record_payload
                                    FROM public.news_collection_jobs ORDER BY source_article_id""").fetchall()
        self.assertEqual(rows[1][1:3], ("retry", 0))
        self.assertEqual(rows[2][1:3], ("pending", 0))
        self.assertNotIn("processing", [row[1] for row in rows])
        # 이미 응답을 기다리던 정상 결과는 저장하거나 재사용 가능한 체크포인트로 보존합니다.
        self.assertTrue(rows[0][1] == "done" or rows[0][3] is not None)

    def test_lease_renewal_checks_ownership_and_extends_expiry(self):
        self.store.enqueue([fixtures.listing()])
        job = self.store.claim("renew-test")
        self.admin.execute("UPDATE public.news_collection_jobs SET lease_until=clock_timestamp()+interval '1 second'")
        self.store.renew(job)
        current = self.store.one("SELECT lease_until FROM public.news_collection_jobs LIMIT 1")
        self.assertGreater(current["lease_until"], datetime.now(timezone.utc) + timedelta(minutes=9))
        self.admin.execute("UPDATE public.news_collection_jobs SET lease_until=clock_timestamp()-interval '1 second'")
        new_job = self.store.claim("replacement")
        self.assertNotEqual(job["lease_token"], new_job["lease_token"])
        with self.assertRaises(collector.LeaseLost):
            self.store.renew(job)
        self.store.renew(new_job)

    def test_coordinator_renews_lease_while_worker_waits_for_ai(self):
        def enrich(session, _model, detail, *, temperature, **_kwargs):
            # 원래 1초 임대보다 오래 기다려, coordinator가 실제 DB 임대를 갱신하게 합니다.
            time.sleep(1.25)
            with fixtures.CONNECT(self.app_dsn, autocommit=True) as other:
                self.assertIsNone(collector.Store(other).claim("must-not-steal-active-work"))
            active = session.store.one("SELECT lease_until FROM public.news_collection_jobs LIMIT 1")
            self.assertGreater(active["lease_until"], datetime.now(timezone.utc))
            return self.generated(detail), fixtures.METADATA

        with patch.object(collector, "LEASE", timedelta(seconds=1)), \
             patch.object(collector, "HEARTBEAT_SECONDS", 0.03):
            report = self.run_articles([fixtures.listing()], enrich, workers=1)
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(self.store.counts(), {"done": 1})


    def test_shared_naver_limiter_serializes_http_and_preserves_request_gap(self):
        control = collector.RunControl(time.monotonic() + 5)
        limiter = collector.NaverLimiter(0.02, 0.02, control=control)
        rendezvous = threading.Barrier(2, timeout=5)
        mutex = threading.Lock()
        starts, ends = [], []
        active = maximum_active = 0

        def get(_session, _url, **_kwargs):
            nonlocal active, maximum_active
            with mutex:
                starts.append(time.monotonic())
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                time.sleep(0.01)
                return fixtures.response()
            finally:
                with mutex:
                    ends.append(time.monotonic())
                    active -= 1

        def request():
            with fixtures.CONNECT(self.app_dsn, autocommit=True) as conn:
                with collector.DbNaverClient(collector.Store(conn), limiter=limiter) as client:
                    rendezvous.wait()
                    return client.get("https://news.naver.com/section/100").status_code

        with patch.object(requests.Session, "get", autospec=True, side_effect=get):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(request) for _ in range(2)]
                self.assertEqual([future.result(timeout=5) for future in futures], [200, 200])
        self.assertEqual(maximum_active, 1)
        self.assertEqual(len(starts), 2)
        self.assertGreaterEqual(starts[1] - ends[0], 0.018)

    def test_waiting_naver_worker_does_not_send_after_shared_429(self):
        control = collector.RunControl(time.monotonic() + 5)
        limiter = collector.NaverLimiter(0, 0, control=control)
        sent, second_entered, release = threading.Event(), threading.Event(), threading.Event()

        def get(_session, _url, **_kwargs):
            sent.set()
            if not release.wait(5):
                raise AssertionError("429 응답 반환을 위한 테스트 신호가 없습니다.")
            return fixtures.response(429, retry_after="120")

        def request(second=False):
            with fixtures.CONNECT(self.app_dsn, autocommit=True) as conn:
                with collector.DbNaverClient(collector.Store(conn), limiter=limiter) as client:
                    if second:
                        second_entered.set()
                    try:
                        client.get("https://news.naver.com/section/100")
                    except (collector.ServiceBlocked, collector.RunStopped) as exc:
                        return type(exc).__name__
                    raise AssertionError("요청 중단 상태를 무시했습니다.")

        with patch.object(requests.Session, "get", autospec=True, side_effect=get) as network:
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(request)
                try:
                    self.assertTrue(sent.wait(5))
                    second = executor.submit(request, True)
                    self.assertTrue(second_entered.wait(5))
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5), "ServiceBlocked")
                self.assertIn(second.result(timeout=5), {"RunStopped", "ServiceBlocked"})
            self.assertEqual(network.call_count, 1)
        self.assertTrue(control.stopped)
        self.assertIsNotNone(self.store.blocked("naver"))

    def test_fixed_ai_latency_demonstrates_workers_one_two_and_four(self):
        elapsed = {}
        observed = {}
        for workers in (1, 2, 4):
            with self.subTest(workers=workers):
                self.admin.execute("TRUNCATE public.news_collection_jobs, public.news_collector_state, public.news_articles")
                mutex = threading.Lock()
                active = maximum = 0

                def enrich(_session, _model, detail, *, temperature, **_kwargs):
                    nonlocal active, maximum
                    with mutex:
                        active += 1
                        maximum = max(maximum, active)
                    try:
                        time.sleep(0.12)  # 운영 AI 지연 측정값이 아닌 고정된 테스트 대기입니다.
                        return self.generated(detail), fixtures.METADATA
                    finally:
                        with mutex:
                            active -= 1

                start = time.perf_counter()
                report = self.run_articles([fixtures.listing(f"{number:05}") for number in range(1, 9)],
                                           enrich, workers=workers)
                elapsed[workers] = time.perf_counter() - start
                observed[workers] = maximum
                self.assertEqual(report["inserted"], 8)
                self.assertEqual(maximum, workers)
        # 세밀한 속도 배율을 고정하지 않고 대기 겹치기에 따른 큰 차이만 검사합니다.
        self.assertLess(elapsed[2], elapsed[1], (elapsed, observed))
        self.assertLess(elapsed[4], elapsed[1], (elapsed, observed))

    def test_sigterm_stops_new_work_and_saves_an_already_received_result(self):
        script = textwrap.dedent(r'''
            import json, os, sys
            from types import SimpleNamespace
            from unittest.mock import patch
            from generate import collect_naver as c, naver_source as n
            try:
                from tests import test_naver_collector as f
            except ImportError:
                import test_naver_collector as f
            connect = f.CONNECT
            dsn = os.environ["COLLECTOR_TEST_APP_DSN"]
            with connect(dsn, autocommit=True) as safety:
                if not safety.execute("SELECT current_database()").fetchone()[0].endswith("_test"):
                    raise RuntimeError("폐기 가능한 _test DB만 허용합니다.")
            def discover(store, client, path, report, **kwargs):
                store.enqueue([f.listing("00001"), f.listing("00002")])
                store.conn.execute("""UPDATE public.news_collection_jobs
                    SET next_attempt_at=TIMESTAMPTZ '2026-01-01 00:00:00+00' +
                        source_article_id::int * interval '1 second'""")
            def enrich(session, model, detail, *, temperature, **kwargs):
                print("COLLECTOR_TEST_AI_READY", flush=True)
                if sys.stdin.readline().strip() != "complete":
                    raise RuntimeError("정상 응답 완료 신호가 없습니다.")
                return f.GENERATED, f.METADATA
            args = SimpleNamespace(text_model=f.MODEL, temperature=f.TEMPERATURE,
                run_id="signal-integration", workers=1, max_articles=2, time_budget_seconds=30,
                shutdown_grace_seconds=2, min_delay=0, max_delay=0,
                categories_file=n.CATEGORIES_PATH, discard_previous_unfinished="false")
            env={"PGHOST":"unused.invalid", "PGDATABASE":"signal_test", "PGUSER":"news_app",
                 "OPENROUTER_API_KEY":"fake-key"}
            with patch.dict(os.environ, env), patch.object(c.psycopg,"connect",side_effect=lambda **kwargs:connect(dsn,**kwargs)), \
                 patch.object(c,"discover",side_effect=discover), \
                 patch.object(c.DbNaverClient,"get",return_value=f.response(text="본문")), \
                 patch.object(n,"parse_article_detail",return_value=f.DETAIL), \
                 patch.object(n,"enrich_article",side_effect=enrich):
                report=c.run(args)
            print("COLLECTOR_TEST_REPORT="+json.dumps(report),flush=True)
        ''')
        env = {**os.environ, "COLLECTOR_TEST_APP_DSN": self.app_dsn}
        env["PYTHONPATH"] = os.pathsep.join([str(Path(fixtures.__file__).parent),
                                              str(Path(naver.__file__).parents[1]),
                                              env.get("PYTHONPATH", "")])
        child = subprocess.Popen([sys.executable, "-u", "-c", script], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        output = bytearray()
        selector = selectors.DefaultSelector()
        selector.register(child.stdout, selectors.EVENT_READ)
        try:
            deadline = time.monotonic() + 10
            while b"COLLECTOR_TEST_AI_READY\n" not in output:
                self.assertIsNone(child.poll(), output.decode(errors="replace"))
                remaining = deadline - time.monotonic()
                self.assertGreater(remaining, 0, output.decode(errors="replace"))
                if selector.select(min(remaining, 0.2)):
                    chunk = os.read(child.stdout.fileno(), 4096)
                    self.assertTrue(chunk, output.decode(errors="replace"))
                    output.extend(chunk)
            child.send_signal(signal.SIGTERM)
            # coordinator가 signal flag를 관측한 뒤 이미 진행 중인 AI 응답을 완료시킵니다.
            time.sleep(0.25)
            child.stdin.write(b"complete\n")
            child.stdin.flush()
            remainder, _ = child.communicate(timeout=5)
            output.extend(remainder)
            self.assertEqual(child.returncode, 0, output.decode(errors="replace"))
        finally:
            selector.close()
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
            for stream in (child.stdin, child.stdout):
                if stream is not None:
                    stream.close()
        reports = [json.loads(line.partition("=")[2]) for line in output.decode().splitlines()
                   if line.startswith("COLLECTOR_TEST_REPORT=")]
        self.assertEqual(len(reports), 1, output.decode(errors="replace"))
        self.assertEqual(reports[0]["status"], "interrupted")
        self.assertEqual(reports[0]["stop_reason"], "signal")
        self.assertEqual(reports[0]["inserted"], 1)
        self.assertEqual(self.store.counts(), {"done": 1, "pending": 1})
        self.assertTrue(self.store.acquire())
        self.store.release()


class RunControlTests(unittest.TestCase):
    def test_stop_interrupts_a_long_wait_without_waiting_for_its_duration(self):
        control = collector.RunControl(time.monotonic() + 60)
        entered = threading.Event()

        def sleep():
            entered.set()
            with self.assertRaises(collector.RunStopped):
                control.sleep(30)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(sleep)
            self.assertTrue(entered.wait(2))
            control.stop("test-stop")
            future.result(timeout=1)
        self.assertTrue(control.stopped)

    def test_expired_deadline_prevents_entering_a_wait(self):
        control = collector.RunControl(time.monotonic() - 1)
        with self.assertRaises(collector.RunStopped):
            control.sleep(30)
        self.assertEqual(control.reason, "time_budget")


if __name__ == "__main__":
    unittest.main()
