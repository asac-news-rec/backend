"""운영 API를 호출하지 않고 수집 로그와 Infra 전달용 관측 정의의 계약을 검사합니다."""

import ast
import inspect
import json
import math
import os
from pathlib import Path
import re
import unittest

from generate.collector_metrics import CollectorMetrics


ROOT = Path(os.environ.get(
    "NAVER_OBSERVABILITY_ROOT",
    str(Path(__file__).resolve().parents[1] / "observability/naver-collector"),
))


class NaverObservabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        definitions = [json.loads(path.read_text(encoding="utf-8"))
                       for path in sorted(ROOT.glob("*.json")) if path.name != "dashboard.json"]
        cls.metrics = {definition["name"]: definition for definition in definitions}
        cls.dashboard = json.loads((ROOT / "dashboard.json").read_text(encoding="utf-8"))

    def test_exact_metric_inventory_and_low_cardinality_labels(self) -> None:
        self.assertEqual(set(self.metrics), {
            "naver_collector/stage_wall_ms", "naver_collector/stage_thread_cpu_ms",
            "naver_collector/article_outcomes",
        })
        for definition in self.metrics.values():
            with self.subTest(metric=definition["name"]):
                descriptor = definition["metricDescriptor"]
                self.assertEqual(descriptor["metricKind"], "DELTA")
                keys = {label["key"] for label in descriptor["labels"]}
                self.assertLessEqual(keys, {"stage", "status"})
                self.assertEqual(keys, set(definition["labelExtractors"]))
                for label in descriptor["labels"]:
                    self.assertEqual(label["valueType"], "STRING")
                    self.assertEqual(definition["labelExtractors"][label["key"]],
                                     f'EXTRACT(jsonPayload.{label["key"]})')
                for forbidden in ("run_id", "source_article_id", "source_publisher_id", "url", "worker"):
                    self.assertNotIn(forbidden, definition["labelExtractors"])
                # 생성 요청에 출력 전용 필드를 섞지 않습니다.
                self.assertNotIn("type", descriptor)
                self.assertNotIn("name", descriptor)

    def test_filters_target_only_raw_collector_container_logs(self) -> None:
        required = (
            'resource.type="k8s_container"',
            'resource.labels.cluster_name="news-rec-gke"',
            'resource.labels.namespace_name="airflow"',
            'resource.labels.container_name="base"',
            'log_id("stdout")',
        )
        for definition in self.metrics.values():
            for clause in required:
                with self.subTest(metric=definition["name"], clause=clause):
                    self.assertIn(clause, definition["filter"])

    def test_distribution_extractors_match_actual_structured_events(self) -> None:
        emitted = []
        metrics = CollectorMetrics("observability-test", emit=emitted.append)
        with metrics.span("openrouter_http", source_article_id="00001", source_publisher_id="001") as span:
            span.http_status = 200
        event = json.loads(emitted[0])
        self.assertEqual(event["event"], "collector_stage")
        for field in ("wall_ms", "thread_cpu_ms"):
            definition = self.metrics[f"naver_collector/stage_{field}"]
            descriptor = definition["metricDescriptor"]
            self.assertEqual(descriptor["valueType"], "DISTRIBUTION")
            self.assertEqual(descriptor["unit"], "ms")
            self.assertEqual(definition["valueExtractor"], f"EXTRACT(jsonPayload.{field})")
            self.assertIn(f"jsonPayload.{field}>=0", definition["filter"])
            self.assertIsInstance(event[field], (int, float))
            self.assertGreaterEqual(event[field], 0)
            self.assertIn(f'"{event["status"]}"', definition["filter"])

    def test_stage_label_whitelist_covers_the_actual_collector_source(self) -> None:
        stages = set()
        source_root = Path(inspect.getfile(CollectorMetrics)).parent
        for filename in ("collect_naver.py", "naver_source.py"):
            tree = ast.parse((source_root / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                index = (1 if isinstance(node.func, ast.Name) and node.func.id == "span"
                         else 0 if isinstance(node.func, ast.Attribute) and node.func.attr == "span"
                         else None)
                if index is not None and len(node.args) > index:
                    argument = node.args[index]
                    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                        stages.add(argument.value)
        self.assertTrue(stages)
        for field in ("wall_ms", "thread_cpu_ms"):
            definition = self.metrics[f"naver_collector/stage_{field}"]
            clause = re.search(r"jsonPayload.stage=\(([^)]*)\)", definition["filter"])
            self.assertIsNotNone(clause)
            configured = set(re.findall(r'"([a-z_]+)"', clause.group(1)))
            self.assertLessEqual(stages, configured)
            self.assertLessEqual(len(configured), 64)

    def test_histogram_boundaries_are_explicit_finite_and_strictly_increasing(self) -> None:
        for name, definition in self.metrics.items():
            if definition["metricDescriptor"]["valueType"] != "DISTRIBUTION":
                continue
            with self.subTest(metric=name):
                self.assertEqual(set(definition["bucketOptions"]), {"explicitBuckets"})
                bounds = definition["bucketOptions"]["explicitBuckets"]["bounds"]
                self.assertGreater(len(bounds), 2)
                self.assertLessEqual(len(bounds), 64)
                self.assertTrue(all(isinstance(value, (int, float)) and math.isfinite(value)
                                    and value >= 0 for value in bounds))
                self.assertEqual(bounds, sorted(set(bounds)))

    def test_article_counter_records_outcomes_without_latency_extractor(self) -> None:
        definition = self.metrics["naver_collector/article_outcomes"]
        self.assertIn('jsonPayload.event="collector_article"', definition["filter"])
        for status in ("inserted", "error", "duplicate", "deferred"):
            self.assertIn(f'"{status}"', definition["filter"])
        self.assertEqual(definition["metricDescriptor"]["valueType"], "INT64")
        self.assertEqual(definition["metricDescriptor"]["unit"], "1")
        self.assertEqual(set(definition["labelExtractors"]), {"status"})
        self.assertNotIn("valueExtractor", definition)
        self.assertNotIn("bucketOptions", definition)

    def test_dashboard_references_defined_metrics_and_merges_distributions_first(self) -> None:
        referenced = set()
        charts = [widget for widget in self.dashboard["gridLayout"]["widgets"] if "xyChart" in widget]
        self.assertEqual(len(charts), 5)
        for widget in charts:
            query = widget["xyChart"]["dataSets"][0]["timeSeriesQuery"]
            selection = query["timeSeriesFilter"]
            metric_type = re.search(r'metric.type="([^"]+)"', selection["filter"]).group(1)
            name = metric_type.removeprefix("logging.googleapis.com/user/")
            referenced.add(name)
            self.assertIn(name, self.metrics)
            self.assertEqual(query["unitOverride"], self.metrics[name]["metricDescriptor"]["unit"])
            aggregation = selection["aggregation"]
            self.assertEqual(aggregation["alignmentPeriod"], "60s")
            self.assertEqual(aggregation["perSeriesAligner"], "ALIGN_SUM")
            self.assertEqual(aggregation["crossSeriesReducer"], "REDUCE_SUM")
            self.assertLessEqual(set(aggregation["groupByFields"]),
                                 {"metric.label.stage", "metric.label.status"})
            if self.metrics[name]["metricDescriptor"]["valueType"] == "DISTRIBUTION":
                secondary = selection["secondaryAggregation"]
                if "P95" in widget["title"]:
                    self.assertEqual(secondary["perSeriesAligner"], "ALIGN_PERCENTILE_95")
                else:
                    self.assertEqual(secondary["perSeriesAligner"], "ALIGN_SUM")
                    self.assertEqual(secondary["crossSeriesReducer"], "REDUCE_MEAN")
            else:
                self.assertNotIn("secondaryAggregation", selection)
        self.assertEqual(referenced, set(self.metrics))


if __name__ == "__main__":
    unittest.main()
