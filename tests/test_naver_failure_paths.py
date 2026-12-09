"""차단 상태 저장 지연과 worker 장애가 겹치는 실제 경합 경계를 검증합니다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import patch

import psycopg
import requests

from generate import collect_naver as collector


class NaverFailurePathTests(unittest.TestCase):
    def assert_block_stops_requests_before_db_commit(self, service):
        control = collector.RunControl(time.monotonic() + 30)
        persisting, release = threading.Event(), threading.Event()
        calls = []
        blocked = collector.ServiceBlocked(
            service, datetime.now(timezone.utc) + timedelta(minutes=10),
        )

        class SlowStateStore:
            def check_allowed(self, name):
                # 다른 연결의 SELECT는 차단 상태가 아직 커밋되지 않아 허용 상태입니다.
                return None

            def block(self, name, response):
                persisting.set()
                if not release.wait(3):
                    raise TimeoutError("test did not release state write")
                raise blocked

        def send(session, url, *args, **kwargs):
            calls.append(url)
            response = requests.Response()
            response.status_code = 429 if url.endswith("/blocked") else 200
            return response

        if service == "openrouter":
            first = collector.DbAiSession(SlowStateStore(), "fake-key", control=control)
            second = collector.DbAiSession(SlowStateStore(), "fake-key", control=control)
            method = "post"
            request = lambda client, url: client.post(url)
        else:
            limiter = collector.NaverLimiter(0, 0, control=control)
            first = collector.DbNaverClient(SlowStateStore(), limiter=limiter)
            second = collector.DbNaverClient(SlowStateStore(), limiter=limiter)
            method = "get"
            request = lambda client, url: client.get(url)

        try:
            with patch.object(requests.Session, method, send), ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(request, first, "https://news.naver.com/blocked")
                try:
                    self.assertTrue(persisting.wait(3), "first request did not reach state write")
                    self.assertTrue(control.stopped, "429 must stop workers before slow DB persistence")
                    with self.assertRaises(collector.RunStopped):
                        request(second, "https://news.naver.com/after-block")
                    self.assertEqual(calls, ["https://news.naver.com/blocked"])
                finally:
                    release.set()
                with self.assertRaises(collector.ServiceBlocked) as raised:
                    future.result(timeout=3)
                self.assertIs(raised.exception, blocked)
        finally:
            release.set()
            for client in (first, second):
                if service == "openrouter":
                    client.close()
                else:
                    client.__exit__(None, None, None)

    def test_openrouter_429_stops_other_workers_before_state_write_finishes(self):
        self.assert_block_stops_requests_before_db_commit("openrouter")

    def test_naver_429_stops_waiting_workers_before_state_write_finishes(self):
        self.assert_block_stops_requests_before_db_commit("naver")

    def test_fatal_worker_error_drains_and_counts_other_inflight_success(self):
        control = collector.RunControl(time.monotonic() + 30)
        second_started = threading.Event()
        committed, closed = [], []
        original = psycopg.OperationalError("simulated worker database failure")

        class Coordinator:
            def __init__(self):
                self.claimed = []
                self.jobs = iter([
                    {"source_publisher_id": "001", "source_article_id": str(index), "attempts": 1}
                    for index in (1, 2, 3)
                ])

            def claim(self, run_id):
                job = next(self.jobs, None)
                self.claimed.append(job)
                return job

            def renew(self, job):
                pass

        class Resources:
            def __init__(self, *args, **kwargs):
                pass

            def get(self):
                return tuple(SimpleNamespace(context={}) for _ in range(3))

            def close(self):
                closed.append(True)

        def process(store, job, *args, **kwargs):
            if job["source_article_id"] == "1":
                if not second_started.wait(3):
                    raise TimeoutError("second worker did not start")
                raise original
            second_started.set()
            if not control.event.wait(3):
                raise TimeoutError("fatal worker did not stop the run")
            # 이미 외부 응답을 받은 worker가 체크포인트·최종 저장을 마치는 경로입니다.
            committed.append(job["source_article_id"])
            return True

        coordinator = Coordinator()
        settings = SimpleNamespace(workers=2, max_articles=5, shutdown_grace_seconds=1)
        report = {
            "run_id": "fatal-drain-test", "status": "completed", "stop_reason": "article_limit",
            "submitted": 0, "processed": 0, "inserted": 0, "job_errors": 0,
            "duplicates_skipped": 0, "deferred": 0,
        }
        started = time.monotonic()
        with patch.object(collector, "WorkerResources", Resources), \
             patch.object(collector, "process_job", process):
            with self.assertRaises(psycopg.OperationalError) as raised:
                collector.run_jobs(
                    coordinator, settings, report, control, None, None,
                    "test-model", 1.0, "fake-key", {},
                )
        self.assertIs(raised.exception, original)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(committed, ["2"])
        self.assertEqual(len(coordinator.claimed), 2, "fatal failure must prevent a third claim")
        self.assertEqual(report["submitted"], 2)
        self.assertEqual(report["processed"], 2)
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["job_errors"], 1)
        self.assertTrue(closed, "worker resources must close after in-flight work is drained")

    def test_later_shorter_cooldown_cannot_replace_the_longest_stop(self):
        now = datetime.now(timezone.utc)
        control = collector.RunControl(time.monotonic() + 30)
        longest = collector.ServiceBlocked("openrouter", now + timedelta(hours=2))
        for service in ("openrouter", "naver"):
            with self.subTest(service=service):
                control.stop("service_cooldown", longest)
                shorter = collector.ServiceBlocked(service, now + timedelta(minutes=10))
                control.stop("service_cooldown", shorter)
                self.assertIs(control.blocked, longest)
                control.stop("fatal_error")
                self.assertIs(control.blocked, longest)
                self.assertTrue(control.stopped)
        even_later = collector.ServiceBlocked("naver", now + timedelta(hours=3))
        control.stop("service_cooldown", even_later)
        self.assertIs(control.blocked, even_later)


if __name__ == "__main__":
    unittest.main()
