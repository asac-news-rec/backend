"""기사 계측의 예외·중첩·다중 스레드 집계와 민감정보 경계를 검증합니다."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
import unittest
from unittest.mock import patch

from generate.collector_metrics import CollectorMetrics, write_json


class Clock:
    def __init__(self):
        self.wall = 0
        self.thread_cpu = 0
        self.process_cpu = 0

    def metrics(self, lines):
        return CollectorMetrics(
            "scheduled__2026-12-09T00:00:00+00:00", emit=lines.append,
            perf_ns=lambda: self.wall, thread_cpu_ns=lambda: self.thread_cpu,
            process_cpu_ns=lambda: self.process_cpu,
        )

    def advance(self, wall_ms, cpu_ms):
        self.wall += int(wall_ms * 1_000_000)
        self.thread_cpu += int(cpu_ms * 1_000_000)
        self.process_cpu += int(cpu_ms * 1_000_000)


class CollectorMetricsTests(unittest.TestCase):
    def test_exception_is_recorded_and_original_exception_is_preserved(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        original = TimeoutError("secret-response-body-and-api-key")
        with self.assertRaises(TimeoutError) as raised:
            with metrics.span("openrouter_http", source_article_id="0001234567", attempt=2) as span:
                span.http_status = 429
                clock.advance(500, 2)
                raise original
        self.assertIs(raised.exception, original)
        event = json.loads(lines[0])
        self.assertEqual(event["error_type"], "TimeoutError")
        self.assertEqual(event["status"], "error")
        self.assertEqual(event["http_status"], 429)
        self.assertEqual(event["wall_ms"], 500)
        self.assertEqual(event["thread_cpu_ms"], 2)
        self.assertNotIn("secret-response", lines[0])
        self.assertEqual(metrics.summary()["stages"]["openrouter_http"]["error"], 1)

    def test_nested_spans_keep_run_time_independent_of_inclusive_stage_totals(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        with metrics.span("article_total"):
            clock.advance(5, 2)
            with metrics.span("openrouter_http"):
                clock.advance(100, 1)
            clock.advance(5, 2)
        result = metrics.summary()
        self.assertEqual(result["wall_ms"], 110)
        self.assertEqual(result["process_cpu_ms"], 5)
        self.assertEqual(result["stages"]["article_total"]["total_wall_ms"], 110)
        self.assertEqual(result["stages"]["openrouter_http"]["total_wall_ms"], 100)
        self.assertNotIn("total_stage_wall_ms", result)

    def test_concurrent_workers_emit_complete_lines_and_keep_exact_counts(self):
        lines = []
        gate = threading.Barrier(4)
        metrics = CollectorMetrics("concurrent-test", emit=lines.append)

        def worker(worker_id):
            gate.wait(timeout=5)
            for index in range(60):
                with metrics.span("db_finish", source_article_id=str(worker_id * 1000 + index),
                                  operation="finish", worker=worker_id):
                    metrics.record_usage({"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(worker, range(4)))
        events = [json.loads(line) for line in lines]
        totals = metrics.summary()["stages"]["db_finish"]
        self.assertEqual(totals["count"], 240)
        self.assertEqual(totals["success"], 240)
        self.assertEqual(len(events), 240)
        self.assertEqual(metrics.summary()["ai_usage"]["total_tokens"], 1200)
        self.assertEqual({event["worker"] for event in events}, {0, 1, 2, 3})
        self.assertEqual(len({event["source_article_id"] for event in events}), 240)
        self.assertTrue(all("\n" not in line and "\x1b" not in line for line in lines))

    def test_default_and_public_writers_keep_lines_intact_on_a_fragmented_stream(self):
        class FragmentedStream:
            def __init__(self):
                self.parts = []

            def write(self, value):
                middle = max(1, len(value) // 2)
                self.parts.append(value[:middle])
                time.sleep(0)  # 본문 중간과 개행 전 다른 writer의 진입을 유도합니다.
                self.parts.append(value[middle:])
                return len(value)

            def flush(self):
                time.sleep(0)

        stream = FragmentedStream()
        metrics = (CollectorMetrics("writer-a"), CollectorMetrics("writer-b"))
        gate = threading.Barrier(6)

        def worker(worker_id):
            gate.wait(timeout=5)
            for index in range(20):
                if worker_id < 4:
                    with metrics[worker_id % 2].span("db_finish", worker=worker_id,
                                                    source_article_id=str(index)):
                        pass
                else:
                    write_json({"event": "collector_article", "worker": worker_id, "index": index})

        with patch("sys.stdout", stream), ThreadPoolExecutor(max_workers=6) as executor:
            list(executor.map(worker, range(6)))
        lines = "".join(stream.parts).splitlines()
        events = [json.loads(line) for line in lines]
        self.assertEqual(len(events), 120)
        self.assertEqual(sum(event["event"] == "collector_stage" for event in events), 80)
        self.assertEqual(sum(event["event"] == "collector_article" for event in events), 40)
        self.assertEqual({event["worker"] for event in events}, set(range(6)))

    def test_unknown_context_and_freeform_values_are_rejected_without_logging(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        for context in (
            {"api_key": "secret-key"}, {"paragraphs": ["secret-body"]},
            {"source_article_id": "secret\nbody"}, {"source": {"api_key": "secret"}},
        ):
            with self.subTest(context=context), self.assertRaises(ValueError):
                metrics.span("openrouter_http", **context)
        self.assertEqual(lines, [])

    def test_run_event_never_serializes_unapproved_report_payloads(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        event = metrics.emit_run({
            "status": "completed", "processed": 3, "inserted": 2,
            "text_model": "test-provider/model", "temperature": 1.0,
            "listing_errors": [{"error": "secret-upstream-body"}],
            "settings": {"api_key": "secret-key"},
            "paragraphs": ["secret-article"], "reason": "secret-token",
        })
        self.assertEqual(event["event"], "collector_run")
        self.assertEqual(event["processed"], 3)
        self.assertEqual(event["listing_error_count"], 1)
        self.assertEqual(json.loads(lines[0]), event)
        self.assertNotIn("secret", lines[0])
        self.assertNotIn("settings", event)

    def test_run_event_keeps_operational_counts_rates_and_safe_worker_setting(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        event = metrics.emit_run({
            "deferred": 3, "duplicates_skipped": 4, "elapsed_seconds": 12.5,
            "inserted_per_minute": 7.2,
            "settings": {"workers": 2, "api_key": "secret-settings-value"},
        })
        self.assertEqual(event["deferred"], 3)
        self.assertEqual(event["duplicates_skipped"], 4)
        self.assertEqual(event["elapsed_seconds"], 12.5)
        self.assertEqual(event["inserted_per_minute"], 7.2)
        self.assertEqual(event["workers"], 2)
        self.assertNotIn("settings", event)
        self.assertNotIn("secret-settings-value", lines[0])

    def test_run_event_rejects_invalid_rates_and_worker_settings(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        for value in (True, "2", -1, float("nan"), float("inf"), 10 ** 1000):
            with self.subTest(value=value):
                event = metrics.emit_run({"elapsed_seconds": value, "inserted_per_minute": value})
                self.assertNotIn("elapsed_seconds", event)
                self.assertNotIn("inserted_per_minute", event)
        for value in (None, True, "2", 0, 9, 1.5):
            with self.subTest(worker=value):
                event = metrics.emit_run({"workers": value, "settings": {"workers": value}})
                self.assertNotIn("workers", event)
        for value in (1, 8):
            self.assertEqual(metrics.emit_run({"settings": {"workers": value}})["workers"], value)
        self.assertEqual(metrics.emit_run({"workers": 999, "settings": {"workers": 2}})["workers"], 2)
        self.assertNotIn("workers", metrics.emit_run({"settings": ["secret"]}))
        event = metrics.emit_run({"elapsed_seconds": 0, "inserted_per_minute": 0})
        self.assertEqual(event["elapsed_seconds"], 0)
        self.assertEqual(event["inserted_per_minute"], 0)

    def test_cache_and_skip_outcomes_are_separate_from_external_call_success(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        for outcome in ("skipped", "checkpoint_reused", "cache_hit"):
            with metrics.span("article_total") as span:
                span.status = outcome
        totals = metrics.summary()["stages"]["article_total"]
        self.assertEqual(totals["success"], 0)
        self.assertEqual(totals["count"], 3)
        self.assertTrue(all(totals[name] == 1 for name in ("skipped", "checkpoint_reused", "cache_hit")))

    def test_logging_failure_cannot_mask_business_error(self):
        def broken_sink(line):
            raise OSError("secret-sink-configuration")

        metrics = CollectorMetrics("broken-output", emit=broken_sink)
        with self.assertRaisesRegex(ValueError, "original-error"):
            with metrics.span("ai_validate"):
                raise ValueError("original-error")
        result = metrics.summary()
        self.assertEqual(result["logging_errors"], 1)
        self.assertEqual(result["stages"]["ai_validate"]["error"], 1)

    def test_usage_accepts_only_nonnegative_integers_and_finite_cost(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        metrics.record_usage(None)
        metrics.record_usage({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                              "cost": 0.125, "api_key": "secret-key"})
        metrics.record_usage({"prompt_tokens": True, "completion_tokens": -2, "total_tokens": "20",
                              "cost": float("nan")})
        metrics.record_usage({"prompt_tokens": 1.5, "cost": float("inf")})
        metrics.record_usage({"cost": -1})
        metrics.record_usage({"cost": 10 ** 1000})
        metrics.record_usage({"cost": 0.125})
        self.assertEqual(metrics.summary()["ai_usage"], {
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.25,
        })
        metrics.emit_run({})
        self.assertNotIn("secret-key", lines[0])

    def test_aggregates_remain_bounded_even_if_stage_names_are_generated(self):
        clock, lines = Clock(), []
        metrics = clock.metrics(lines)
        for index in range(200):
            with metrics.span(f"stage_{index}"):
                pass
        result = metrics.summary()
        self.assertLessEqual(len(result["stages"]), 64)
        self.assertEqual(sum(stage["count"] for stage in result["stages"].values()), 200)


if __name__ == "__main__":
    unittest.main()
