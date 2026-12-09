#!/usr/bin/env bash
# 업로드할 이미지 자체를 임시 PostgreSQL에 연결합니다. 뉴스·AI 요청은 mock입니다.
set -euo pipefail
image="${1:?수집기 이미지 주소를 지정하세요}"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
postgres_container=""
cleanup() {
  if [[ -n "$postgres_container" ]]; then
    docker rm -f "$postgres_container" >/dev/null
  fi
}
trap cleanup EXIT
postgres_container="$(docker run --rm -d \
  -e POSTGRES_PASSWORD=ci-test-only \
  -e POSTGRES_DB=naver_collector_test \
  postgres:18)"
ready=false
for _ in {1..30}; do
  if docker exec "$postgres_container" pg_isready -U postgres -d naver_collector_test >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 1
done
if [[ "$ready" != true ]]; then
  docker logs "$postgres_container"
  echo '검사 전용 PostgreSQL이 준비되지 않았습니다.' >&2
  exit 1
fi
docker run --rm \
  --network "container:$postgres_container" \
  --mount "type=bind,source=$repo_root/tests,target=/tests,readonly" \
  --mount "type=bind,source=$repo_root/generate/load_postgres.py,target=/schema/load_postgres.py,readonly" \
  --mount "type=bind,source=$repo_root/observability/naver-collector,target=/observability/naver-collector,readonly" \
  -e NAVER_OBSERVABILITY_ROOT=/observability/naver-collector \
  -e NAVER_TEST_SCHEMA_SOURCE=/schema/load_postgres.py \
  -e PYTHONPATH=/app \
  -e TEST_DATABASE_URL=postgresql://postgres:ci-test-only@127.0.0.1:5432/naver_collector_test \
  --entrypoint python "$image" \
  -m unittest discover -s /tests -p 'test_naver*.py' -v
