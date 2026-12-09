# OpenRouter 뉴스 생성기 이미지

로컬 Airflow 환경(`generate/local_airflow/`)과 이전 로컬 생성기·출력물
(`generate/local_generate/`)은 `.gitignore`로 제외해 PC에만 보관합니다.
GCP 생성기 이미지에는 아래 Dockerfile에 지정된 소스·CSV·의존성 파일을 사용합니다.
생성기 CD는 이미지 빌드·검사·Artifact Registry 업로드까지 수행합니다.
업로드 후 Actions Summary에 표시된 전체 주소를 운영 Airflow Variable
`generator_work_image`의 값으로 등록합니다. Variable 방식의 DAG가 운영에 반영된 뒤에는
이미지 주소만 바꾸기 위한 pipeline DAG·Pod YAML 수정이 필요하지 않습니다.
다른 저장소 체크아웃·PR 자동 생성이나 운영 Airflow Variable 자동 변경은 수행하지 않습니다.

[현재] Python 3.14와 uv를 사용합니다. 루트의 `pyproject.toml`과 `uv.lock`에 정의된 `openrouter` 의존성 그룹을 설치합니다.

기사는 매번 요청한 건수만큼 생성하고, 보관된 일별 JSONL의 고유 기사 수를 기준으로 10건마다 썸네일 한 장을 생성합니다. 1~9번째 기사는 이미지 없이 저장하고 10번째 기사에 이미지를 생성합니다. 날짜가 바뀌어도 누적 순서를 이어가며 같은 실행의 재시도는 기존 기사를 재사용합니다. 이미지 없는 기사의 `image_path`·`image_url`·`image_caption`은 null 또는 생략이며 DB의 `image_url`은 NULL입니다. 본문 모델은 모든 기사에서 `image_prompt`를 생성하되 이미지 API는 열 번째 기사마다 호출합니다.

누적 건수는 동일 출력 루트에 보관된 날짜별 백업 전체로 계산합니다. 실행 간 같은 PVC를 사용해야 하며, 백업을 삭제하거나 출력 루트를 바꾸면 집계 기준도 달라집니다. 출력 루트의 `.articles.lock`으로 동시 생성과 백업 집계를 잠급니다.

백엔드 루트에서 빌드합니다.

```bash
docker build --platform linux/amd64 -f generate/Dockerfile -t news-generator:local .
docker run --rm news-generator:local --help
```

`generate/Dockerfile.dockerignore`는 이 Dockerfile 전용 빌드 제외 설정입니다. 이미지에는 생성기 Python 파일 3개와 CSV 2개를 복사합니다.

모델 ID는 실행 인자 `--text-model`, `--image-model`로 지정합니다. 기사 모델은 `POST /api/v1/chat/completions`의 JSON Schema 구조화 출력을, 이미지 모델은 현재 사용하는 `POST /api/v1/images`의 요청·응답 형식을 지원해야 합니다. 기존 모델 설정은 기사 생성용 `google/gemini-2.5-flash`, 썸네일용 `black-forest-labs/flux.2-klein-4b`입니다. 이미지 API로 16:9 PNG 한 장을 요청하고 `data[0].b64_json`을 디코딩한 뒤 640×360 PNG로 저장합니다.

기사 생성 프롬프트는 지정 대분류·중분류에 맞는 주제와 본문에 등장하는 구체적인
키워드 태그 3~8개를 요청합니다. 분류·발행일·생성 지시는 하나의 문자열로 연결해
OpenRouter 요청의 `messages[].content`에 전달합니다.

모델 ID와 API 키를 환경변수에 준비한 다음 기사 1건을 생성합니다. 생성 결과는 호스트의 `news-output` 폴더에 보관합니다.

```bash
mkdir -p news-output
export OPENROUTER_TEXT_MODEL=google/gemini-2.5-flash
export OPENROUTER_IMAGE_MODEL=black-forest-labs/flux.2-klein-4b
docker run --rm \
  -e OPENROUTER_API_KEY \
  -v "$PWD/news-output:/output" \
  news-generator:local \
  --text-model "$OPENROUTER_TEXT_MODEL" \
  --image-model "$OPENROUTER_IMAGE_MODEL" \
  --temperature 1.2 \
  --count 1 --output-root /output
```

`--temperature`는 기사 생성 요청에만 적용하며 기본값은 `1.2`입니다. 0~2 범위의
유한한 숫자만 허용합니다. 값이 커지면 표현의 다양성이 높아질 수 있지만 제목·이름의
중복 방지를 보장하지는 않습니다. 이미지 API에는 이 값을 전달하지 않습니다.

### Airflow에서 모델·temperature 변경

[현재 코드 / 운영 반영 필요] pipeline의 `dags/generate_news.py`가 다음 Variables를
실행 인자로 전달합니다. 값은 Airflow UI의 Variables 또는 운영 Airflow CLI로 등록합니다.

| Variable | 전달 인자 | 초기 설정 예시 |
| --- | --- | --- |
| `generator_text_model` | `--text-model` | `google/gemini-2.5-flash` |
| `generator_image_model` | `--image-model` | `black-forest-labs/flux.2-klein-4b` |
| `generator_temperature` | `--temperature` | `1.2` |

최초에는 이 변경을 포함한 생성기 이미지를 빌드·업로드하고 `generator_work_image`를
해당 주소로 교체합니다. 위 세 Variable도 등록한 뒤 새 인자를 전달하는 DAG를
배포합니다. 이전 이미지는 `--temperature`를 지원하지 않으므로 새 DAG보다 먼저
이미지를 반영해야 합니다. Variable이 없으면 Pod 생성 전 템플릿 렌더링이 실패합니다.

이후 모델·temperature만 변경할 때는 Variable 값만 수정하면 됩니다. 다음에 실행되는
작업에 적용되며 이미지 빌드·DAG 재배포는 필요하지 않습니다. 이미 실행 중인 Pod와
저장된 기사는 바뀌지 않습니다. 같은 DagRun을 재시도하면 기존 기사를 재사용할 수
있으므로 결과를 비교할 때는 새 DagRun을 실행합니다.

설정 실험을 되돌릴 때는 이전 모델·temperature 값으로 복원합니다. `--temperature`
지원 전 이미지로 롤백할 때는 DAG도 먼저 이전 버전으로 되돌려야 합니다.
새 클라우드 리소스는 만들지 않으며 모델 변경에 따라 API 사용료가 달라질 수 있습니다.
검증은 `uv run --no-sync python -m pytest tests/test_generator_settings.py`로 수행합니다.
CLI에서 실제 HTTP 요청 payload·JSONL 저장까지 외부 API 없이 확인하고 잘못된
temperature가 API 호출 전에 거부되는지 검사합니다.

실제 생성은 OpenRouter 사용료가 발생합니다. 키는 실행 환경에서 주입합니다. 호출 형식은 [이미지 생성 공식 문서](https://openrouter.ai/docs/guides/overview/multimodal/image-generation)와 [구조화 출력 공식 문서](https://openrouter.ai/docs/guides/features/structured-outputs)를 기준으로 합니다.

DB 적재 시 `--write-db`, `--date`, `--run-id`, `--image-base-url`과 DB 접속 환경변수가 필요합니다. 대상 DB에는 테이블이 사전 준비돼 있어야 합니다.

GKE에서는 `PGPASSWORD_SECRET=projects/final-project-513508/secrets/news-db-password/versions/latest`를 전달합니다. 생성기가 Google 공식 Secret Manager SDK와 ADC 인증으로 비밀번호를 읽고 `.strip()`으로 앞뒤 공백·줄바꿈을 제거한 뒤 프로세스의 `PGPASSWORD`에 설정합니다. 비밀번호 중간의 공백은 유지합니다. Pod 서비스 계정의 Workload Identity 연결과 해당 Secret에 대한 `roles/secretmanager.secretAccessor` 권한이 필요합니다. Secret 경로를 지정하면 기존 `PGPASSWORD`보다 우선합니다. 로컬에서는 `PGPASSWORD`를 직접 설정할 수 있습니다. Secret 읽기 실패 시 DB 적재 전에 오류로 종료합니다.

[현재] JSONL·PNG는 지정 폴더에 저장합니다. `--thumbnail-bucket` 또는 `THUMBNAIL_BUCKET`을 지정하면 이미지가 있는 기사에서 PNG를 GCS에 업로드한 뒤 DB에 적재합니다. JSONL 백업은 PVC에 유지합니다.

[현재] CLI 생성 작업이 정상 완료되면 출력 루트 바로 아래의 `YYYY-MM-DD` 폴더를
확인해 한국 시간 기준 오늘을 포함한 최근 7일만 보관합니다. 예를 들어 11월 20일에는
11월 14~20일 폴더를 유지하고 11월 13일 이전 폴더와 그 안의 JSONL·PNG를 삭제합니다.
날짜 형식이 아닌 폴더와 심볼릭 링크는 건드리지 않으며, 생성과 동일한 `.articles.lock`을
잡고 정리합니다. GCS 객체와 DB 기사는 삭제하지 않습니다. 생성 실패 시에는 정리하지
않고, 중지 기간의 정리는 다음 성공 실행에서 수행합니다. `--date`로 오래된 날짜를
수동 생성한 경우에도 실제 실행일 기준 보관 기간이 적용됩니다.
따라서 7일 보관 범위 밖의 날짜로 수동 생성에 성공하면 그 백업도 즉시 정리되며,
이후에는 같은 `run_id`로 해당 백업을 재사용할 수 없습니다. 현재 GKE DAG는
`catchup=False`이며 `--date`에 한국 시간으로 변환한 `data_interval_end` 날짜를 전달합니다.
UTC 날짜인 `ds`를 사용하면 한국 시간 자정~오전 9시에 전날 폴더를 선택할 수 있으므로
현재 한국 날짜 전달 방식을 유지합니다.

정리 도중 파일 권한·디스크 오류가 발생하면 `경고: 오래된 백업 정리 실패`를 출력하되
이미 성공한 생성·업로드·DB 적재 결과와 종료 코드는 성공으로 유지합니다. 운영자는
경고의 원인을 확인하고, 해결 후 다음 성공 실행에서 정리하도록 합니다.

삭제된 로컬 백업은 자동 복구되지 않으므로 별도 보관이 필요한 파일은 출력 루트 밖에
복사합니다. 자동 정리를 되돌리려면 이전 생성기 이미지로 롤백합니다. 새 리소스나 API
호출 비용은 없으며, PVC 2Gi 요청 용량 자체가 정리 후 자동 축소되지는 않습니다.
썸네일 순번은 위에서 설명한 대로 보관 중인 백업의 기사 수를 기준으로 하므로,
기간 경과 백업을 삭제하면 그 이후 집계 기준도 달라집니다.
예를 들어 29건 중 3건의 백업을 지우면 집계가 26건이 되어 다음 썸네일은 신규 4건째에
생성됩니다(삭제가 없으면 신규 1건째). 삭제 직후 주기가 어긋날 수 있으며, 이는 현재
보관 백업 수를 기준으로 하는 방식의 제한입니다. 누적 생성 횟수를 유지하는 방식은
별도 변경이 필요합니다.

자동 검증은 `uv run --no-sync python -m pytest tests/test_generator_retention.py`로
실행합니다. 임시 폴더에서 7일 경계·예외 경로·반복 실행과 정리 실패 시 CLI 성공,
생성 실패 시 정리 미실행을 확인하며 실제 백업·GCS·DB는 변경하지 않습니다.

검증은 이미지 빌드와 `--help` 실행 후 실제 환경에서 생성·저장 순서로 진행합니다. 롤백은 Airflow에서 이전 이미지 버전을 지정합니다. 생성 건수와 실행 주기는 모델 사용료 및 저장 용량에 영향을 줍니다.

## GitHub Actions 이미지 업로드

[현재] 생성기 전용 `generator-ci.yml`의 `Generator image smoke test`가 PR과 main 푸시에서 생성기 이미지를 빌드하고 진입점·모듈·CSV·스키마를 검사합니다. 이 검사는 API 키와 DB 접속 없이 실행합니다.

`generator-cd.yml`은 릴리스 공개 또는 main 브랜치의 Actions → generator-cd → Run workflow로 시작합니다. 해당 커밋의 main 푸시 생성기 CI 성공을 확인한 뒤 이미지를 다시 빌드·검사하고 Artifact Registry에 업로드합니다. CI가 아직 완료되지 않았으면 CI 성공 후 다시 실행합니다.

기존 백엔드 CD와 같은 Actions Variables `GCP_PROJECT`, `AR_REGION`, `AR_REPOSITORY` 및 인증 Secret `GCP_SA_KEY`를 사용합니다. 인증 계정에는 대상 이미지 저장소의 업로드 권한이 필요합니다.

이미지 주소는 `<AR_REGION>-docker.pkg.dev/<GCP_PROJECT>/<AR_REPOSITORY>/news-generator:<커밋SHA>`입니다. 업로드 성공 후 다음 순서로 수동 반영합니다.

1. Actions → generator-cd → 해당 실행 → Summary의 `뉴스 생성기 이미지`에서 전체 주소를 복사합니다.
2. 운영 Airflow의 Variables에서 `generator_work_image` 값을 해당 전체 주소로 변경합니다. 운영 Airflow 환경의 `airflow variables set generator_work_image '<전체 이미지 주소>'` 명령도 사용할 수 있습니다.
3. 이후 새 태스크가 생성한 Pod의 이미지와 생성·DB 적재 결과를 확인합니다. 실행 중인 Pod의 이미지는 바뀌지 않습니다.

이미지 주소만 교체하는 경우 pipeline DAG·Pod YAML 수정과 그 주소 변경을 위한 PR은 필요하지 않습니다. 실제 생성기 소스 변경은 이 백엔드 저장소의 이슈·브랜치·PR 절차를 유지합니다. Pod YAML에는 이미지 주소를 넣지 않으며 DAG가 `{{ var.value.generator_work_image }}`로 읽습니다.

최초 전환 때는 기존 이미지 주소로 `generator_work_image`를 먼저 등록하고 Variable을 읽는 DAG를 운영에 반영해야 합니다. 이 전환용 DAG 변경은 pipeline 저장소의 이슈·PR 대상입니다. Variable이 없으면 Pod 생성 전 렌더링이 실패합니다. `AIRFLOW_VAR_GENERATOR_WORK_IMAGE` 환경변수로 주입하고 있다면 해당 설정의 우선순위와 적용 절차도 확인합니다.

생성기 CD는 pipeline 저장소에 접근하지 않으므로 `PIPELINE_REPO_TOKEN`을 사용하지 않습니다. 이미 등록된 GitHub Secret은 이 코드 변경에서 삭제하지 않습니다. 이미지 업로드 완료가 GKE 실행 완료를 뜻하지는 않으며, 실제 작업 실행은 Airflow에서 확인합니다.

릴리스 공개 시 기존 Cloud Run CD와 생성기 이미지 업로드가 각각 실행됩니다. 생성기 이미지 업로드만 원하면 main에서 수동 workflow를 사용합니다. 이 workflow의 산출물은 업로드된 이미지이며, Airflow에서 실제 작업을 실행하려면 Pod 템플릿·Secret·저장소 설정을 준비해야 합니다. 모델 API 실제 호출은 Airflow 검증 단계에서 확인합니다.

문제 발생 시 DAG를 일시 중지하고 운영 Airflow의 `generator_work_image`를 이전에 검증한 이미지 주소로 되돌린 뒤 확인합니다. 업로드 시 이미지 보관 비용, CI 실행 시간 및 네트워크 사용이 발생합니다.

OpenRouter 키도 `OPENROUTER_API_KEY_SECRET`에 지정한 Secret Manager 버전 경로를 직접 조회합니다. 경로가 있으면 로컬 환경변수 `OPENROUTER_API_KEY`보다 우선합니다. 제안 경로는 `projects/final-project-513508/secrets/openrouter-api-key/versions/latest`이며 실제 Secret 생성 여부와 이름은 인프라에서 확인해야 합니다. 실행 계정에는 이 Secret의 읽기 권한도 필요합니다.


## 기존 썸네일 버킷 연결

공유받은 기존 경로 규칙에 맞춰 `THUMBNAIL_BUCKET=final-project-513508-news-thumbnails`, `IMAGE_BASE_URL=https://storage.googleapis.com/final-project-513508-news-thumbnails/images`를 사용합니다.

예를 들어 `<output-root>/2026-11-19/images/news-123.png`를 `gs://final-project-513508-news-thumbnails/images/2026-11-19/images/news-123.png`로 업로드합니다. DB URL은 `https://storage.googleapis.com/final-project-513508-news-thumbnails/images/2026-11-19/images/news-123.png`가 됩니다. 최상위 images와 날짜 아래 images는 기존 경로 규칙을 유지한 것입니다.

PNG와 JSONL은 PVC에 먼저 기록합니다. 업로드 실패 시 DB 적재 전에 종료하며, 같은 실행을 재시도하면 백업에서 기존 기사와 PNG를 재사용합니다. 이미 업로드한 객체가 있으면 해시를 비교해 같은 파일임을 확인합니다. 생성기 실행 계정에는 버킷의 images/ 경로 아래 `storage.objects.create`, `storage.objects.get` 권한이 필요합니다. 버킷 공개 읽기 설정은 인프라에서 관리합니다. 첨부받은 운영 설명을 기준으로 경로를 반영했으며 현재 버킷의 공개 설정과 실제 쓰기 권한은 배포 전에 확인해야 합니다.

## 네이버 실제 뉴스 수집

**[현재 코드 / #37 개선 운영 배포 전]** 네이버 수집기는 `generate/collect_naver.py`, 목록·상세 파서와
기사 계약은 `generate/naver_source.py`, 47개 하위 분류는 `generate/naver_categories.json`에 있습니다.
기존 가상 생성기 `generate/generate.py`와 별도의 실행 경로입니다.

```bash
uv sync --locked --group naver --no-install-project
uv run --no-sync python -m generate.collect_naver --help
OPENROUTER_TEXT_MODEL=google/gemini-2.5-flash-lite OPENROUTER_TEMPERATURE=1.2 \
  uv run --no-sync python -m generate.collect_naver
```

로컬 환경변수는 백엔드 루트 `.env`에서 읽습니다. DB는 `PGHOST`, `PGPORT`, `PGDATABASE`,
`PGUSER`, `PGPASSWORD`를 사용합니다. OpenRouter 키는 `OPENROUTER_API_KEY`, 모델은
`--text-model` 또는 `OPENROUTER_TEXT_MODEL`로 지정하고, temperature는 `--temperature` 또는
`OPENROUTER_TEMPERATURE`로 지정합니다. 실행 인자가 환경변수보다 우선하며, 두 값 모두
기본 고정값 없이 명시적으로 설정해야 합니다. temperature는 API 요청 전에 0~2 범위의
유한한 숫자인지 검사합니다. 요청한 모델과 temperature는 기사 AI 메타데이터와 최근 실행
보고서에 기록하며, AI 체크포인트는 두 값이 모두 같은 경우에만 재사용합니다.
`OPENROUTER_API_KEY_SECRET`과
`PGPASSWORD_SECRET`을 지정하면 기존 Workload Identity로 Secret Manager에서 읽습니다.
모델 예시는 기존 검증값이며 해당 모델의 제공 여부는 실행 시 확인합니다.

인프라에서 원본 식별 컬럼 `source`, `source_publisher_id`, `source_article_id`와 세 컬럼의
UNIQUE 인덱스, `news_collection_jobs`·`news_collector_state` 및 수집기 계정 권한을 준비해야 합니다.
수집기는 테이블을 자동 생성하지 않고 준비 여부를 검사합니다. DB 변경 DDL은 infra에서 관리합니다.

수집기는 기사·대기열·본문/AI 체크포인트·재시도·요청 재개 시각을 PostgreSQL에 저장합니다.
JSONL·캐시 파일·PVC는 사용하지 않습니다. 최종 기사 INSERT와 작업 완료는 같은 트랜잭션으로
처리하며, 원본 키 UNIQUE와 DB 세션 잠금으로 중복 적재·실행을 제한합니다.

**[현재 코드 / #35 운영 반영 전]** 새 회차가 실제 수집을 시작할 때 이전 회차의 pending·retry와
임대가 만료된 processing 작업을 정리합니다. 같은 Airflow run_id의 재시도에서는 정리를 반복하지 않아
본문·AI 체크포인트를 재사용합니다. 최종 기사, done 작업, 유효한 처리 임대와 dead 원본 ID는 보존합니다.
완료 작업 기록은 기본 7일 후 정리하며 최종 기사 자체는 삭제하지 않습니다. collector_cycle 상태에
회차 식별자와 정리 건수를 남기고, 서비스별 cooldown은 별도로 유지합니다. cooldown 중인 실행은
네트워크 요청과 새 회차 정리를 시작하지 않습니다.

기사별 시도 횟수는 신규 작업 생성 시 확정되며 기본 5회(최초 시도 포함)입니다. 같은 기사 재발견이나
재시도로 시도 횟수를 초기화하지 않습니다. 중단된 Pod의 작업은 10분 임대 만료 후 회수하고,
네이버 403/429와 OpenRouter 서비스 오류의 재개 시각은 DB에 보존합니다.

다음 설정은 CLI 인자 → 환경변수 → 기본값 순서로 적용합니다. 모델·temperature는 기존처럼 별도
필수 설정이며 아래 기본값으로 대체되지 않습니다.

| 인자 | 환경변수 | 기본값 |
| --- | --- | --- |
| --max-articles | NAVER_MAX_ARTICLES | 250 (실패·재시도를 포함한 작업 상한) |
| --time-budget-seconds | NAVER_TIME_BUDGET_SECONDS | 1200 |
| --max-attempts | NAVER_MAX_ATTEMPTS | 5 |
| --discard-previous-unfinished | NAVER_DISCARD_PREVIOUS_UNFINISHED | true |
| --min-delay | NAVER_MIN_DELAY_SECONDS | 2 |
| --max-delay | NAVER_MAX_DELAY_SECONDS | 5 |
| --completed-retention-days | NAVER_COMPLETED_RETENTION_DAYS | 7 |
| --workers | NAVER_WORKERS | 1 (1~8) |
| --shutdown-grace-seconds | NAVER_SHUTDOWN_GRACE_SECONDS | 180 (1~900초) |

시간 예산은 DB 연결·목록 조회·기사 처리를 포함합니다. 마감이 지나거나 SIGTERM/SIGINT를
수신하면 새 작업 선점과 새 외부 요청을 멈춥니다. 이미 전송한 응답은 저장을 마칠 수 있도록
기다립니다. 종료 유예 초과는 `collector_shutdown_grace_exceeded`로 기록하며, 스레드를 강제로
취소하지 않습니다. Airflow DAG 래퍼가 `수집 예산 + 종료 유예 + 준비 여유 120초`를 자식 전체
실행 상한으로 적용하고, 초과 시 프로세스를 종료·회수하여 작업 실패를 전달합니다.
기본 상한은 1500초(25분)이며 Pod 준비 600초와 Airflow 1시간 상한을 고려해 3000초 이하만
허용합니다. CLI 직접 실행에는 DAG 래퍼의 강제 종료 보호가 없으므로 별도 실행 관리자가 필요합니다.

### 기사 동시 처리·요청 제한 (#37)

47개 분류의 목록과 분류 정보를 먼저 합친 뒤 기사별 본문 조회 → AI 생성 → 최종 저장을
`ThreadPoolExecutor`로 동시 처리합니다. 작업자 수만큼만 시작 직전에 DB에서 선점하며,
완료한 자리에 다음 기사를 배정합니다. 기사 한 건을 기다리는 동안 다른 기사 저장이 가능합니다.
전체 회차의 advisory lock은 관리 연결 하나가 유지하고, 작업자별 DB 연결·HTTP 세션은 각각
생성해 재사용합니다. 최대 DB 연결은 작업자 수 + 관리 연결 1개입니다. 네트워크 대기 중에는
DB 트랜잭션을 열어두지 않으며, 관리 연결이 처리 중 임대를 주기적으로 갱신합니다.

목록과 본문은 **공유 Naver limiter 하나**를 사용합니다. 네이버 HTTP 동시 요청 1개와 응답 완료 후
2~5초 기본 간격을 유지하므로 작업자가 늘어도 네이버 요청이 동시에 폭증하지 않습니다.
OpenRouter 동시 요청은 작업자 수 이하이며, 403/429·인증·잔액 등의 서비스 오류는 DB cooldown과
공통 중단 신호로 신규 작업·요청을 멈춥니다. 이미 전송한 요청은 즉시 취소할 수 없습니다.
기사 INSERT와 done 변경은 기존처럼 같은 트랜잭션이며 원본 세 컬럼의 UNIQUE를 유지합니다.
강제 종료 직전 체크포인트에 저장하지 못한 AI 응답은 재호출될 수 있습니다.

### 성능 로그와 비교

`collector_stage`는 각 구간의 `wall_ms`와 현재 스레드의 `thread_cpu_ms`를 JSON 한 줄로
기록합니다. `naver_queue_wait`(다른 요청의 통로 대기), `naver_throttle_wait`(의도한 요청 간격),
`naver_http`, `listing_parse`, `detail_parse`, `openrouter_http`, `ai_response_parse`,
`record_build`, `db`, `article_total`을 구분합니다. 실패도 error_type만 남기며 본문·프롬프트·키·
예외 메시지는 포함하지 않습니다. `db.operation`은 고정된 DB 작업 이름입니다.

`collector_run`은 회차 경과시간·프로세스 CPU·처리량·오류·단계별 통계·사용량을 기록하고,
기존 `news_collector_state` 보고서에도 집계를 저장합니다. article_total과 하위 단계, 여러
기사의 겹치는 시간을 더해 회차 시간으로 해석하지 않습니다. wall-CPU 차이에는 네트워크 외에
명시적 대기·잠금·CPU 배정 대기도 포함됩니다. 기사/실행 ID는 로그 검색에만 사용합니다.

Cloud Logging 검색 예시(단계별 계측은 이 이미지 배포 후부터 생성):

```text
resource.type="k8s_container"
resource.labels.namespace_name="airflow"
jsonPayload.event="collector_stage"
jsonPayload.stage="openrouter_http"
```

로그 기반 측정항목·Monitoring 대시보드 정의와 Infra 적용 절차는
[`observability/naver-collector/README.md`](../observability/naver-collector/README.md)에 있습니다.
정의 파일 준비와 실제 GCP 반영은 구분하며, 이번 코드 변경이 리소스를 자동 생성하지 않습니다.

동일 이미지에서 먼저 worker=1로 기준을 얻고 2 → 4로 바꾸어 신규 수집 처리량·AI 지연·429·
CPU·메모리·연결 수·토큰/비용을 비교합니다. 모델·temperature·요청 간격·작업 상한은 함께
변경하지 않습니다. 기사 길이·토큰 수와 체크포인트 재사용 여부도 구분합니다. 로컬의 고정
응답 지연 비교는 동시 처리 검증이며 실제 모델 지연·운영 성능을 보장하지 않습니다.

새 수집기 이미지와 #96 DAG는 새 CLI 인자 때문에 함께 전환합니다. 최초 worker 기본값은 1이며
`news_collector_workers=2`로 활성화합니다. 문제 발생 시 우선 1로 되돌리고, 이전 이미지로
복귀할 경우에는 이전 DAG도 함께 복원합니다. 기존 실행주기와 모델 설정, 미완료 정리 정책은
바꾸지 않습니다. 처리량 증가로 더 많은 AI 요청을 실행하면 회당 총비용은 늘 수 있습니다.

보고서의 settings·submitted·processed·inserted·duplicates_skipped·deferred·discarded_jobs·
stop_reason·elapsed_seconds·inserted_per_minute·metrics를 확인합니다. stop_reason은
article_limit, time_budget, queue_empty_or_not_due, service_cooldown, signal 등으로 구분합니다.

정리 후에도 최신 목록에 다시 등장한 미수집 기사는 후보로 재등록될 수 있습니다. 이 정책은 모든
기사를 영구 보관하는 수집이 아니라 현재 목록 중심으로 제한된 기사 수를 처리하는 방식입니다.

`author`는 기자명, `publisher`는 언론사, `source`는 `naver`입니다. 이미지는 네이버 원본 URL을
기존 `image_url`에 저장하고 GCS로 복사하지 않습니다. 원문 사진 설명을 유지하며 AI는 부제·요약·태그만
생성합니다. 공개 API의 `url`은 NULL이며 원문 기사 주소는 `raw_article.source_metadata.url`에 보존합니다.
기존 DB가 `source_file NOT NULL`을 요구하므로 이 컬럼에는 실제 원본 기사 URL을 적재 출처로 저장합니다.
JSONL 파일이나 PVC를 새로 만들지는 않습니다. 이전 버전의 `source_file=NULL` AI 체크포인트도
저장 직전에 원문 URL을 채워 AI를 다시 호출하지 않고 복구합니다. DB 스키마 변경은 필요하지 않습니다.

### 작업 이미지와 Airflow 연결

백엔드 루트를 빌드 컨텍스트로 사용합니다. 전용 dockerignore가 실행 파일 3개와 의존성 파일만 포함합니다.

```bash
docker build --platform linux/amd64 -f generate/Dockerfile.naver -t naver-news-collector:local .
docker run --rm naver-news-collector:local python -m generate.collect_naver --help
```

이미지는 backend 루트 uv 설정의 `naver` 의존성 그룹만 설치합니다. FastAPI 이미지와 기존 생성기
Dockerfile은 별도입니다. 수집기 전용 `naver-collector-ci.yml`이 PR·main 푸시에서 이미지를 빌드하고,
`smoke-naver-collector.sh`와 `verify-naver-collector.sh`로 실행 파일·47개 분류·설정 전달 및
임시 PostgreSQL 적재·중복 방지·재시도·요청 중단을 검사합니다. 이 검사에는 실제 뉴스·AI·GCP
인증이 필요하지 않습니다. DB DDL은 `_test` 이름을 확인한 테스트 DB에서만 실행합니다.

`naver-collector-cd.yml`은 main에서 수동 실행하거나 릴리스 공개로 시작합니다. 해당 커밋의
`naver-collector-ci` 성공을 확인하고 이번 실행에서 빌드·검사한 동일 이미지를 Artifact Registry에
업로드합니다. 기존 `GCP_PROJECT`, `AR_REGION`, `AR_REPOSITORY`, `GCP_SA_KEY` 설정을 사용합니다.
이미지 주소는 `<AR_REGION>-docker.pkg.dev/<GCP_PROJECT>/<AR_REPOSITORY>/news-collector:<전체 커밋 SHA>`이며,
Actions Summary의 **네이버 뉴스 수집기 이미지**에 표시됩니다. 기존 `generator-cd`와 `ranking-cd`는
수집기 이미지를 만들지 않으므로 수집기 배포에는 `naver-collector-cd`를 선택합니다.

로컬에서도 CI와 동일하게 검사할 수 있습니다.

```bash
bash .github/scripts/smoke-naver-collector.sh naver-news-collector:local
bash .github/scripts/verify-naver-collector.sh naver-news-collector:local
```

두 번째 스크립트는 격리된 PostgreSQL 18과 검사 컨테이너를 실행하고 종료 시 정리합니다.
모델 API 비용·운영 DB 변경은 없으며 로컬 Docker 또는 CI 실행기 자원을 사용합니다.

실행 DAG는 pipeline 저장소의 `dags/collect_naver_news_postgres.py`에 두고,
이미지 안에서 `python -m generate.collect_naver`를 실행합니다.

| Airflow Variable | 용도 |
| --- | --- |
| `news_collector_postgres_image` | 이 Dockerfile로 빌드·업로드한 전체 이미지 주소 또는 digest |
| `generator_text_model` | 기존 `generate_news`와 공유하는 OpenRouter 텍스트 모델 ID |
| `generator_temperature` | 기존 `generate_news`와 공유하는 temperature |

모델과 temperature는 기존 생성기의 Variable을 매번 직접 읽으므로 값을 복사하거나 별도
`news_collector_text_model`을 등록하지 않습니다. 이미지 주소는 수집기 전용 Variable로 관리합니다.
Airflow 환경변수로 주입할 때는 각각 `AIRFLOW_VAR_GENERATOR_TEXT_MODEL`,
`AIRFLOW_VAR_GENERATOR_TEMPERATURE`, `AIRFLOW_VAR_NEWS_COLLECTOR_POSTGRES_IMAGE`를 사용합니다.
이미지 주소는 `generate/Dockerfile.naver`로 빌드한 이미지여야 합니다. `news-generator`와
`news-ranking` 이미지는 네이버 수집기 실행 파일을 포함하지 않습니다.

새 DAG는 최초 등록 시 일시 중지됩니다. 기존 `generate_news`를 중지하고 실행 중인 작업이 끝난 뒤
DB 준비와 새 이미지·설정을 확인하고 활성화합니다. 실행 중이거나 대기 중인 DagRun이 없다면
수동 실행을 요청해 검증합니다. Airflow 3.2.2에서는 Pause 상태에서 trigger해도 대기만 합니다.
이번 temperature 지원 코드와 DAG는 처음 한 번 배포해야 하며, 이후 모델·temperature·이미지
주소만 변경할 때는 외부 설정만 바꾸면 다음 실행에 적용됩니다. 코드 변경에는 새 이미지가 필요합니다.
**[현재 코드 / #35·#80 운영 반영 전]** DAG는 @continuous와 비동기 시각 대기를 사용합니다.
이전 DagRun 종료 후 다음 회차가 시작되면 기본 30~45분을 무작위로 대기한 뒤 수집기 Pod를 실행합니다.
최초 활성화·수동 실행에도 같은 대기가 적용됩니다. 같은 run_id의 대기 목표 시각은 재시도에도 같습니다.
대기 중 worker 슬롯과 수집기 Pod를 점유하지 않으며 max_active_runs=1을 유지합니다.
기본 처리 예산은 최대 250개 작업 또는 20분이며, 네이버 요청 간격은 2~5초를 유지합니다.
대기 범위와 수집기 제어값은 pipeline README의 news_collector_* Variable로 설정합니다.
동일 회차의 Airflow 태스크 재시도는 기존처럼 최대 2회·5분 간격이며, 기사별 시도 횟수와 별개입니다.
기존 cron은 새 DAG 배포 후 더 이상 사용하지 않습니다. 이 코드와 이미지를 먼저 배포한 후에는
모델·temperature·이미지·처리 제어값을 설정만 바꿔 다음 실행에 반영할 수 있습니다.


### 변경 반영 순서

1. backend 변경을 main에 반영하고 `naver-collector-ci` 성공을 확인합니다.
2. Actions → `naver-collector-cd` → Run workflow → main에서 실행합니다. 기존 릴리스의
   `generator-cd`를 다시 실행해도 새 수집기는 배포되지 않습니다.
3. collector DAG를 Pause하고 기존 실행 종료를 확인합니다.
4. Summary의 전체 news-collector:<SHA> 주소를 news_collector_postgres_image에 등록하고,
   관련 설정과 data-ml-pipeline #80 DAG를 반영합니다. DB 스키마·권한 추가는 없습니다.
5. 기존 생성기 중지·실행 종료를 확인한 뒤 새 DAG를 활성화하고 실행 결과와 실제 DB 적재를 확인합니다.

배스천 명령과 상태 확인·롤백은 data-ml-pipeline README의 네이버 수집 절을 따릅니다.
이미지 업로드와 DAG 반영은 서로 다른 저장소의 작업입니다. 이 CD는 Airflow를 직접 바꾸지 않습니다.

#35/#80 변경을 되돌릴 때는 collector DAG Pause → 실행 종료 확인 → 이전 DAG·수집기 이미지·설정
복원 순서로 진행합니다. 미완료 정리를 끄려면 news_collector_discard_previous_unfinished=false를
사용합니다. 이미 정리한 대기 행은 복원되지 않습니다. 최종 뉴스와 서비스 cooldown에는 영향이 없습니다.
