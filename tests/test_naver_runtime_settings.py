"""외부 설정이 DB 연결과 AI 요청 전에 반영되는지 검증합니다."""

import copy
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from generate import collect_naver as collector
from generate import naver_source as naver


GENERATED = {
    "subtitle": "기사 원문을 바탕으로 작성한 부제입니다",
    "summary": "기사 원문에 등장하는 사실만을 바탕으로 작성한 요약입니다. 새로운 사실을 덧붙이지 않습니다.",
    "tags": ["키워드1", "키워드2", "키워드3"],
}
ENV = {"PGHOST": "unused.invalid", "PGDATABASE": "news_test", "PGUSER": "news_app",
       "OPENROUTER_API_KEY": "fake-test-key"}


class NaverRuntimeSettingsTests(unittest.TestCase):
    def run_without_network(self, *, env, text_model=None, temperature=None, **overrides):
        args = SimpleNamespace(text_model=text_model, temperature=temperature, run_id="settings-test")
        for name, value in overrides.items():
            setattr(args, name, value)
        store = MagicMock()
        store.acquire.return_value = False
        with patch.dict(os.environ, {**ENV, **env}, clear=True), \
             patch.object(collector.psycopg, "connect"), \
             patch.object(collector, "Store", return_value=store):
            return collector.run(args)

    def test_environment_settings_are_used_without_cli_arguments(self):
        report = self.run_without_network(env={
            "OPENROUTER_TEXT_MODEL": "test-provider/shared-model", "OPENROUTER_TEMPERATURE": "1.2",
        })
        self.assertEqual(report["text_model"], "test-provider/shared-model")
        self.assertEqual(report["temperature"], 1.2)

    def test_cli_overrides_environment_and_preserves_zero(self):
        report = self.run_without_network(
            env={"OPENROUTER_TEXT_MODEL": "old-model", "OPENROUTER_TEMPERATURE": "1.2"},
            text_model="new-model", temperature=0.0,
        )
        self.assertEqual(report["text_model"], "new-model")
        self.assertEqual(report["temperature"], 0.0)

    def test_invalid_or_missing_temperature_fails_before_db_connection(self):
        for value in (None, "", "not-a-number", "nan", "inf", "-inf", "-0.1", "2.1"):
            with self.subTest(value=value), patch.dict(os.environ, ENV, clear=True), \
                 patch.object(collector.psycopg, "connect") as connect:
                args = SimpleNamespace(text_model="test-model", temperature=None, run_id="invalid")
                if value is not None:
                    os.environ["OPENROUTER_TEMPERATURE"] = value
                with self.assertRaisesRegex(ValueError, "temperature"):
                    collector.run(args)
                connect.assert_not_called()

    def test_missing_model_has_no_hardcoded_fallback(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(collector.psycopg, "connect") as connect:
            with self.assertRaisesRegex(ValueError, "OPENROUTER_TEXT_MODEL"):
                collector.run(SimpleNamespace(text_model=None, temperature=1.0, run_id="invalid"))
            connect.assert_not_called()

    def test_model_and_temperature_reach_openrouter_request_and_metadata(self):
        for model, temperature in (("test-model-a", 0), ("test-model-b", 1.2), ("test-model-c", 2)):
            with self.subTest(model=model, temperature=temperature):
                session = MagicMock()
                session.post.return_value.status_code = 200
                session.post.return_value.json.return_value = {
                    "model": model, "choices": [{"message": {"content": json.dumps(GENERATED)}}],
                }
                _, metadata = naver.enrich_article(
                    session, model, {"title": "원문", "paragraphs": ["원문 본문"]},
                    temperature=temperature,
                )
                request = session.post.call_args.kwargs["json"]
                self.assertEqual(request["model"], model)
                self.assertEqual(request["temperature"], temperature)
                self.assertEqual(metadata["requested_model"], model)
                self.assertEqual(metadata["temperature"], temperature)

    def test_checkpoint_requires_same_model_temperature_and_prompt(self):
        record = {**GENERATED, "raw_article": {"ai_metadata": {
            "requested_model": "test-model", "temperature": 1.2,
            "prompt_version": naver.PROMPT_VERSION,
        }}}
        self.assertTrue(collector.reusable(record, "test-model", 1.2))
        self.assertFalse(collector.reusable(record, "other-model", 1.2))
        self.assertFalse(collector.reusable(record, "test-model", 0.2))
        old_record = copy.deepcopy(record)
        del old_record["raw_article"]["ai_metadata"]["temperature"]
        self.assertFalse(collector.reusable(old_record, "test-model", 1.2))


    def test_collection_controls_use_environment_and_cli_overrides(self):
        env = {
            "OPENROUTER_TEXT_MODEL": "test-model", "OPENROUTER_TEMPERATURE": "1",
            "NAVER_MAX_ARTICLES": "180", "NAVER_TIME_BUDGET_SECONDS": "900",
            "NAVER_MAX_ATTEMPTS": "2", "NAVER_DISCARD_PREVIOUS_UNFINISHED": "false",
            "NAVER_MIN_DELAY_SECONDS": "3", "NAVER_MAX_DELAY_SECONDS": "6",
            "NAVER_COMPLETED_RETENTION_DAYS": "10",
        }
        settings = self.run_without_network(env=env)["settings"]
        self.assertEqual(settings, {
            "max_articles": 180, "time_budget_seconds": 900, "max_attempts": 2,
            "discard_previous_unfinished": False, "min_delay": 3.0,
            "max_delay": 6.0, "completed_retention_days": 10,
            "workers": 1, "shutdown_grace_seconds": 180,
        })
        overridden = self.run_without_network(
            env=env, max_articles=120, max_attempts=3, discard_previous_unfinished="true", min_delay=0,
        )["settings"]
        self.assertEqual(overridden["max_articles"], 120)
        self.assertEqual(overridden["max_attempts"], 3)
        self.assertTrue(overridden["discard_previous_unfinished"])
        self.assertEqual(overridden["min_delay"], 0)

    def test_concurrency_and_shutdown_controls_use_environment_and_cli(self):
        env = {**ENV, "OPENROUTER_TEXT_MODEL": "test-model", "OPENROUTER_TEMPERATURE": "1",
               "NAVER_WORKERS": "3", "NAVER_SHUTDOWN_GRACE_SECONDS": "240"}
        settings = self.run_without_network(env=env)["settings"]
        self.assertEqual(settings["workers"], 3)
        self.assertEqual(settings["shutdown_grace_seconds"], 240)
        settings = self.run_without_network(env=env, workers=2, shutdown_grace_seconds=60)["settings"]
        self.assertEqual(settings["workers"], 2)
        self.assertEqual(settings["shutdown_grace_seconds"], 60)

    def test_invalid_collection_controls_fail_before_database_connection(self):
        cases = {
            "NAVER_MAX_ARTICLES": ("0", "-1", "1.5", "nan"),
            "NAVER_TIME_BUDGET_SECONDS": ("0", "bad"),
            "NAVER_MAX_ATTEMPTS": ("0", "-2"),
            "NAVER_DISCARD_PREVIOUS_UNFINISHED": ("yes", ""),
            "NAVER_MIN_DELAY_SECONDS": ("-1", "nan", "inf", "6"),
            "NAVER_COMPLETED_RETENTION_DAYS": ("0",),
            "NAVER_WORKERS": ("0", "9", "1.5", "nan"),
            "NAVER_SHUTDOWN_GRACE_SECONDS": ("0", "901", "bad"),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), patch.dict(os.environ, {
                    **ENV, "OPENROUTER_TEXT_MODEL": "test-model", "OPENROUTER_TEMPERATURE": "1", name: value,
                }, clear=True), patch.object(collector.psycopg, "connect") as connect:
                    with self.assertRaises(ValueError):
                        collector.run(SimpleNamespace(text_model=None, temperature=None, run_id="invalid"))
                    connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
