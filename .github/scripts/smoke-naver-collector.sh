#!/usr/bin/env bash
# 실제 이미지의 수집기 모듈·47개 분류·필수 의존성·외부 설정을 확인합니다.
set -euo pipefail
image="${1:?수집기 이미지 주소를 지정하세요}"
docker run --rm --entrypoint python "$image" -m generate.collect_naver --help
docker run --rm --entrypoint python "$image" -c '
import json
from generate import collect_naver, naver_source, collector_metrics
from google.cloud import secretmanager
with naver_source.CATEGORIES_PATH.open(encoding="utf-8") as stream:
    config = json.load(stream)
assert sum(len(category["subcategories"]) for category in config["categories"]) == 47
assert callable(collect_naver.run)
assert callable(collect_naver.run_jobs)
assert collect_naver.CollectionSettings.from_args(type("Args", (), {})()).workers >= 1
assert collector_metrics.CollectorMetrics("smoke", emit=lambda line: None).summary()["stages"] == {}
assert naver_source.parse_temperature("0") == 0
assert naver_source.parse_temperature("1.2") == 1.2
assert naver_source.parse_temperature("2") == 2
print("네이버 수집기 모듈·분류·외부 설정 검사 통과")
'
