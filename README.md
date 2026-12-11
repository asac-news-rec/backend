# 뉴스 추천 백엔드

ASAC 뉴스 추천 시스템의 FastAPI 서버입니다. 뉴스 피드와 카테고리를 조회하고, 익명 독자 ID를 발급하며, 좋아요 상태와 변경 이력을 PostgreSQL에 기록합니다. 기사·썸네일 생성 및 기사 적재 도구도 이 저장소에서 관리합니다.

## 저장소 구성

| 위치 | 역할 |
| --- | --- |
| [`app/`](app/) | Router·Service·Repository와 추천 Client로 분리한 FastAPI 애플리케이션 |
| [`compose.yaml`](compose.yaml) | 로컬 PostgreSQL 18·FastAPI 실행 구성 |
| [`Dockerfile`](Dockerfile) | FastAPI 이미지 빌드 |
| [`tests/`](tests/) · [`pytest.ini`](pytest.ini) | API 테스트와 PostgreSQL 조회 통합 테스트 |
| [`pyproject.toml`](pyproject.toml) · [`uv.lock`](uv.lock) | Python 3.14 의존성과 생성·테스트 그룹, 고정된 패키지 버전 |
| [`generate/`](generate/) · [`exports/`](exports/) | 기사·썸네일 생성, 기사 적재, DB 백업과 복원 |
| [`ranking/`](ranking/README.md) | 뉴스 순위 집계 실행 코드·작업 이미지·DB 테스트 |
| [`.github/workflows/`](.github/workflows/) | PR 브랜치 이름 검사, 백엔드 CI, Cloud Run CD |

## API 코드 구성

**[현재 코드 / 배포 확인 필요]** API 코드는 같은 FastAPI 애플리케이션 안에서 책임에 따라 나눕니다.

| 위치 | 역할 |
| --- | --- |
| [`app/main.py`](app/main.py) | 앱 생성, 라우터·오류 처리기 등록, DB 풀·추적의 시작과 종료 |
| [`app/routers/`](app/routers/) | HTTP 요청, 인증 정보 전달, 결과 요약·응답 |
| [`app/schemas/`](app/schemas/) | 기사·피드·커서·분류의 공개 요청·응답 모델 |
| [`app/auth.py`](app/auth.py) | 독자 쿠키 서명·검증과 인증 의존성 |
| [`app/services/`](app/services/) | 피드·상세·좋아요·분류·상태 확인 업무 순서와 트랜잭션 범위 |
| [`app/repository.py`](app/repository.py) | SQL 조회·저장. 연결은 Service에서 전달 |
| [`app/clients/recommendation.py`](app/clients/recommendation.py) | 추천 HTTP 요청과 외부 응답 검증 |
| [`app/errors.py`](app/errors.py) · [`app/exception_handlers.py`](app/exception_handlers.py) | HTTP와 독립적인 업무 오류, 기존 상태 코드·메시지로 변환 |
| [`app/observability.py`](app/observability.py) | 공통 로그·추적·DB·추론 호출 계측 |
| [`app/feed_cache.py`](app/feed_cache.py) | 최신순 첫 페이지의 공통 데이터를 보관하는 내부 TTL 캐시 |

호출은 `Router → Service → Repository / Client` 순서이며 계층 사이에는 일반 Python 함수를 사용합니다.
서비스 계층은 새 Cloud Run 서비스가 아닙니다. 배포 진입점은 기존 `app.main:app`을 유지합니다.
요청·응답 필드, 커서, 쿠키와 반환 기록 저장·커밋 실패 시 응답 정책을 유지합니다.
Service는 DB 연결 확보·반환과 조회·저장을 조율하고, 추천 HTTP 호출은 DB 연결 확보 전에 끝냅니다.
최신·인기·좋아요·급상승 첫 페이지는 아래 내부 캐시를 사용하며, 후보·추천 페이지 처리의 백엔드 이관은 아직 적용하지 않았습니다.

구조 변경은 이전 FastAPI 이미지로 롤백합니다. 이 변경에 새 인프라·추가 실행 리소스는 없습니다.

## 피드 첫 페이지 내부 캐시

**[현재 코드 / 배포 확인 필요]** 커서가 없는 `latest`, `popular`, `likes`, `trending` 요청의
공통 기사 정보와 다음 페이지 유무를 프로세스 메모리에서 재사용합니다.
`app.main.lifespan()`이 `FeedPageCache`를 한 번 생성하고 앱 종료 시 비웁니다.
Router는 이 객체를 `app/services/feed.py`에 전달합니다.

| 설정 | 기본값 | 의미 |
| --- | --- | --- |
| `FEED_CACHE_ENABLED` | `true` | `false`이면 각 정렬의 기존 기사·좋아요 조인 조회 경로 사용 |
| `FEED_CACHE_TTL_SECONDS` | `30` | 보관 결과의 유효시간. 양의 유한한 숫자 |
| `FEED_CACHE_MAX_PAGES` | `128` | 네 정렬·분류·버전을 합한 최대 보관 페이지 수. 양의 정수 |

설정은 앱 시작 시 읽고 검증합니다. 변경을 반영하려면 앱을 다시 시작해야 합니다.
캐시 키는 `(sort_by, snapshot_at, category, subcategory, 20)`입니다.
최신순의 `snapshot_at`은 `None`이며 세 순위는 선택한 집계 버전입니다.
정렬·분류·버전이 다르면 별도 항목이고 사용자 ID는 포함하지 않습니다.
본문·이미지 파일, 독자별 좋아요, 노출 ID와 응답 ID는 보관하지 않습니다.

1. 순위 첫 페이지는 `fetch_latest_ranking_snapshot()`으로 최신 집계 시각을 매번 확인합니다.
   버전 조회용 DB 연결을 반환한 뒤 캐시를 확인하므로 캐시 대기 중 연결을 보유하지 않습니다.
2. 미적중이면 최신순은 `fetch_public_news()`, 세 순위는 `fetch_public_ranked_news()`로 공통 정보를 조회합니다.
   최대 20건과 다음 페이지 유무를 보관하며 순위 행에는 버전·저장된 순번도 보존합니다.
3. 캐시 결과를 복사하고 `fetch_article_like_states()`로 기사 존재 여부와 독자별 좋아요를 일괄 확인합니다.
4. 삭제된 기사를 확인하면 해당 항목을 무효화하고 기존 조회로 다시 읽습니다. 순위는 선택한 버전을 유지합니다.
5. 매 요청의 노출 ID·응답 ID·시각·표시 순서·커서를 구성하고, 반환 기록 저장·커밋 성공 후 응답합니다.
   실패 시 503이며 다른 독자의 상태로 대체하지 않습니다. 집계 점수는 추천 점수로 저장하지 않습니다.

새 순위 집계가 나오면 TTL이 남아 있어도 새 버전의 키를 사용합니다. 새 버전의 결과가 비었으면
빈 목록을 반환하고 과거 캐시로 대체하지 않습니다. 집계 버전이 전혀 없으면 첫 페이지는 기존처럼 503입니다.
다음 페이지는 캐시를 사용하지 않고 커서의 `snapshot_at`과 `rank_position`으로 조회합니다.
이후 새 집계가 나와도 해당 커서는 이전 버전을 유지하며, 버전이 삭제되면 기존처럼 410입니다.

`cachetools.TTLCache`에 조건 변수로 접근을 동기화합니다. 같은 키의 동시 미적중은
공통 조회 결과를 기다려 재사용하고, 다른 키의 DB 조회를 캐시 잠금으로 막지 않습니다.
보관·반환 시 데이터를 복사해 좋아요·노출 정보·중첩 값이 다른 요청에 섞이지 않도록 합니다.
조회·커밋이 실패한 결과는 보관하지 않으며 빈 목록은 정상 결과로 보관합니다.

`cache.lookup.completed` 로그에 `cache=feed_first_page`, `sort_by`, `hit`, `duration_ms`를 남깁니다.
동시 요청이 다른 요청의 조회 완료를 기다려 재사용한 경우도 적중입니다.
이 시간은 캐시 조회·대기와 미적중 시 공통 DB 조회를 포함하며, 그 전에 실행하는
최신 집계 버전 조회는 별도 DB 호출 시간에 포함됩니다. 순수 메모리 조회 시간으로 해석하지 않습니다.
원문 캐시 키와 독자 ID는 이 로그에 포함하지 않습니다. 삭제된 기사로 무효화할 때는
`cache.invalidated`, `reason=article_missing`, `sort_by`를 남깁니다.

캐시는 worker·인스턴스마다 별개이며 재시작하면 사라집니다. 기사 추가·수정은 TTL 동안 이전 데이터로
반환될 수 있습니다. 별도로 실행되는 기사 적재기에서 API 메모리를 직접 비우지는 않습니다.
최대 페이지 수는 메모리 바이트 한도가 아니므로 메모리 사용량도 확인해야 합니다.
캐시 적중 시에도 순위의 최신 버전 조회, 개인별 상태 조회, 반환 기록 저장은 DB를 사용합니다.
미적중 시에는 버전·공통 목록·개인별 조회가 나뉘어 DB 왕복이 추가됩니다.
응답 시간과 작업별 DB 시간·정렬별 적중률로 효과를 판단합니다.

추천순은 기존 추천 서버의 목록 보관·페이지 계약을 유지합니다. 캐시를 끄고 재시작하면
기존 DB 조회 경로로 복귀할 수 있으며, DB 스키마 변경이나 외부 캐시 리소스는 없습니다.

## 로컬 실행

### PostgreSQL과 FastAPI 실행

Docker와 Docker Compose가 필요합니다. 아래 명령은 `backend` 루트에서 실행합니다. 화면 제공용 Nginx 이미지의 빌드·배포는 프론트 저장소에서 관리합니다.

처음 설정할 때 [`.env.example`](.env.example)을 `.env`로 복사하고 로컬 DB 접속값을 채웁니다. `PGPASSWORD`를 포함한 실제 접속값은 로컬 `.env`에 보관합니다.

```bash
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 90
docker compose ps
```

| 접속 대상 | 기본 주소 |
| --- | --- |
| API 문서 | <http://127.0.0.1:8000/docs> |
| API 상태와 DB 접속 확인 | <http://127.0.0.1:8000/health> |
| 로컬 PostgreSQL | `127.0.0.1:5433` · 기본 DB `newsdb`, 사용자 `recommend` |

`DB_POOL_MAX_SIZE`는 FastAPI 프로세스당 최대 PostgreSQL 연결 수이며 기본값은 `4`입니다.
`app/db.py`는 `min_size=1`로 시작하고 기존 `pool.wait(timeout=10.0)`로 연결 한 개가
준비된 뒤 요청을 받습니다. 10초 안에 준비하지 못하면 시작을 실패 처리하고 풀을 닫습니다.
요청 중 추가 연결이 필요하면 기존 최대 크기까지 늘어나며, 확보 제한 3초를 넘기면 HTTP 503을 반환합니다.

최초 접속 비용은 WAS 시작 단계로 이동하므로, DB 연결 확보 시간과 WAS 시작/클라이언트
응답시간을 함께 비교합니다. 변경 전 기준을 재현하려면 `min_size=0`으로 되돌립니다.

로컬에서는 FastAPI의 8000번 포트에 직접 요청합니다(`POST /v1/news/feed`). Cloud Run의 기존 Nginx를 거치는 외부 경로는 `POST /api/v1/news/feed`입니다.
이전 Nginx 구성은 [삭제 전 커밋의 파일](https://github.com/asac-news-rec/backend/tree/54317e07df0dc8076c2949f8d66d0368bbdd4af6/nginx)에서 확인합니다.
Git에서 제외된 작성자 PC의 보관본은 새 checkout의 실행 전제에 포함하지 않습니다.

### 로컬 화면·썸네일 연동

**[현재 코드]** 백엔드 Compose는 Nginx를 실행하지 않으므로 이전 로컬 8080 포트와
`/images/` 경로를 제공하지 않습니다. 주석 처리된 Nginx 블록은 삭제된 설정 파일을
참조하므로 주석만 해제해도 복원되지 않습니다.
[프론트 Compose](https://github.com/asac-news-rec/frontend/blob/150a11881ee327518ec18c8fdc8ece295dfffebc/compose.yaml)는
Nginx 대신 Node 개발 서버를 실행합니다. 화면 기본 주소는 `http://127.0.0.1:4181`이며,
기본 API 연결 대상 `http://host.docker.internal:8080/`은 이전 백엔드 Nginx를 전제로 합니다.

현재 프론트 개발 서버로 연결하려면, 백엔드를 먼저 실행한 뒤 `backend` 루트에서
다음처럼 API 연결 대상만 지정할 수 있습니다. 옆에 `frontend` 저장소가 있어야 합니다.
이 연결은 코드 기준 안내이며 이번 문서 수정에서 화면 통합 실행을 검증하지 않았습니다.

```bash
NEWS_BACKEND_URL=http://host.docker.internal:8000/ docker compose -f ../frontend/compose.yaml up -d --build web
```

썸네일은 DB의 `image_url`이 가리키는 실제 서버에서 제공되어야 합니다.
GCS URL을 사용하는 기사는 해당 객체 접근 권한을 확인합니다. 로컬 파일을 사용하는
백업은 이미지 폴더도 별도로 전달받고, 저장된 URL의 호스트·포트·경로에 맞춰
제공해야 합니다. `http://localhost:8001/...` URL의 실행 예시는
[백업 이미지 확인 절](exports/README.md#6-이미지-확인)을 참고합니다.
`/images/...` 상대 URL은 현재 백엔드 Compose만으로 제공되지 않습니다.

**[계획·프론트 협의 필요]** 프론트에서 로컬 Nginx를 `127.0.0.1:8080:80`으로
실행하고 API 프록시와 `/images/` 마운트를 구성하면 기존 8080 연결 대상을 유지할 수
있습니다. 별도 로컬 컨테이너의 프록시는 공용 Docker 네트워크의 API 서비스 주소나
`host.docker.internal:8000`을 사용해야 합니다. Cloud Run의 같은 인스턴스에서 쓰는
`127.0.0.1:8000`을 별도 로컬 Nginx 컨테이너에 그대로 복사하지 않습니다.
이 로컬 구성은 아직 구현된 것으로 간주하지 않습니다. 운영 Cloud Run의 80→8000
연결은 이번 로컬 8080 포트 변경과 무관합니다.

### FastAPI를 직접 실행

백엔드 코드를 로컬에서 수정하며 확인할 때는 PostgreSQL만 Compose로 띄우고 `uv`로 FastAPI를 실행합니다. FastAPI는 표준 라이브러리의 `uuid7()`을 사용하므로 Python 3.14가 필요합니다.

```bash
docker compose up -d --wait postgres
uv python install 3.14
uv sync --locked --no-install-project
uv run --no-sync python -m uvicorn app.main:app --reload
```

직접 실행한 FastAPI의 상태 확인 주소는 <http://127.0.0.1:8000/health>입니다.

### JSON stdout 운영 로그와 구간 추적

**[현재·코드]** `app/observability.py`가 운영 이벤트를 JSON 한 줄로 stdout에 출력합니다.
Kafka·Pub/Sub·별도 Consumer 없이 실행하며 기본 진입점은 기존 `app.main:app`입니다.
Cloud Run은 stdout을 Cloud Logging으로 수집합니다. GCS 저장은 인프라에서 Log Router
싱크·대상 버킷 권한을 별도로 설정해야 하며 이 변경은 클라우드 설정을 적용하지 않습니다.
기존 `app/log_consumer.py`와 해당 테스트, `confluent-kafka` 의존성을 제거했습니다.

```bash
uv sync --locked --group test --group naver --no-install-project
uv run --no-sync python -m uvicorn app.main:app --reload
```

레코드에는 `schema_version=1`, 중복 식별용 `event_id`, `event`, `service`,
`source`, `destination`, `request_id`, UTC ISO 8601 `event_at`·`logged_at`,
`trace_id`·`span_id`가 있습니다. `time=event_at`으로 관측 시각을 전달하고,
소요 시간은 `perf_counter()`로 따로 측정합니다.
프로젝트 ID는 앱 시작의 `configure_tracing()`에서 `GOOGLE_CLOUD_PROJECT` → `GCP_PROJECT` 순서로
읽습니다. 둘 다 없고 `K_SERVICE`가 있으면 메타데이터 서버에서 `Metadata-Flavor: Google`과
0.5초 타임아웃으로 한 번 조회합니다. 실패한 None도 캐시하므로 요청 처리 중에는 재조회하지 않습니다.
SDK를 종료한 뒤 앱 라이프사이클을 새로 시작하면 캐시도 초기화합니다.
프로젝트 ID가 있으면 `logging.googleapis.com/trace`·`spanId`·`trace_sampled`로 요청 로그와 연결하고,
조회에 실패해도 API와 JSON 로그는 정상 동작합니다.
stdout 기록 실패는 일반적인 출력 실패 알림만 stderr에 남기며 업무 응답을 바꾸지 않습니다.
강제 종료·출력 오류·라우팅 오류까지 무손실을 보장하는 감사 원장은 아닙니다.

시작 단계도 같은 JSON stdout으로 기록합니다. HTTP 요청이 아니므로 `request_id=null`이며,
한 번의 앱 시작은 UUIDv7 `startup_id`로 묶습니다. `instance.revision`과 `instance.pid`로
리비전·프로세스도 구분합니다. 성공 시 다음 세 이벤트가 순서대로 출력됩니다.

| 사건 | 기록하는 내용 |
| --- | --- |
| `startup.started` | ASGI lifespan 초기화 시작 시각 |
| `db.pool.ready` | DB 풀 초기화의 시작/완료 시각과 `duration_ms`. 현재 `min_size=1`이므로 실제 DB 연결 한 개의 준비를 포함 |
| `startup.completed` | ASGI 초기화 시작부터 준비 완료까지의 `duration_ms`, `timing.total_ms`, `timing.db_pool_init_ms` |

풀 초기화 실패는 `db.pool.failed`와 `startup.failed`에 경과 시간·예외 클래스명을 남기고
시작을 중단합니다. 현재는 실제 DB 연결 한 개를 준비하므로 시작 단계에서 접속 실패를 확인합니다. 추적 설정 실패는 `startup.failed`의 `stage=tracing`으로 구분합니다.
실패 이벤트에는 비밀번호·접속 문자열·예외 메시지를 넣지 않습니다.
WAS 시작 시간의 측정 범위는 **ASGI lifespan 초기화 시작부터 요청 수락 준비 직전**입니다.
컨테이너 기동·Python 모듈 import·Cloud Run의 인스턴스 대기는 포함하지 않으며,
Cloud Run의 자동 기동 지표와 별도로 비교합니다. DB 풀 초기화 시간은 WAS 초기화 시간에 포함됩니다.
현재 `min_size=1`의 `timing.db_pool_init_ms`에는 DB 연결 한 개의 실제 접속 준비가 포함됩니다.
시작 단계의 연결 준비는 HTTP 요청의 `timing.db_ms`·`db_pool_wait_ms`에 합산하지 않습니다.
Log Explorer에서 `jsonPayload.event="startup.completed"`로 완료 로그를 조회하고,
`jsonPayload.startup_id`로 해당 시작의 로그를 함께 찾을 수 있습니다.

| 사건 | 관측 기준 |
| --- | --- |
| `request.received` | WAS의 ASGI 미들웨어 진입 시각·메서드·경로 |
| `request.validated` | 인증·입력 검증을 통과해 API 함수에 진입한 시각과 허용된 입력 요약 |
| `response.ready` | 응답 헤더가 준비된 시각·상태 코드·입출력 요약·경과 시간 |
| `response.completed` | 마지막 body를 ASGI 서버에 넘기는 `send()`가 반환한 시각·바이트 수·경과 시간 |
| `request.failed` | 처리·전송 중 예외 종류, 당시 응답 상태·완료 여부. 처리되지 않은 500도 기록 |
| `db.request.started` / `inference.request.started` | 외부 호출 직전. `call_id`·`operation`으로 개별 호출 구분 |
| `db.response.received` / `inference.response.received` | 호출 코드가 반환한 시각·소요 시간. HTTP는 상태 코드도 기록 |
| `db.call.failed` / `inference.call.failed` | 실패 시각·소요 시간·예외 클래스명 |

`response.completed`와 `request.failed`에는 요청 단위 합계인 `timing`도 들어갑니다.
호출마다 공유 요청 상태에 Lock으로 누적하므로 동기 엔드포인트의 스레드풀 실행에서도 합계를 유지합니다.

| 필드 | 의미 |
| --- | --- |
| `total_ms` | 기존 `duration_ms`를 소수 1자리로 반올림한 전체 시간. 기존 필드의 정밀도는 유지 |
| `db_ms`, `db_calls` | DB 연결 확보·조회·저장·커밋/롤백 호출의 소요 시간 합과 건수 |
| `db_pool_wait_ms` | `acquire_connection` 합계. `db_ms`에 포함되며 신규 연결·확인 시간도 포함 |
| `inference_ms`, `inference_calls` | 추론 HTTP 호출 소요 시간 합과 건수 |
| `other_ms` | 전체 시간에서 DB·추론 합을 뺀 나머지. 중첩 호출로 음수가 되면 null |
| `failed_calls` | 외부 호출 블록에서 예외가 발생해 `*.call.failed`가 기록된 건수 |

새 `timing`의 시간 값은 소수 1자리이며 호출이 없어도 DB·추론·연결 확보·실패 값은 항상 0입니다.
전체 시간과 나머지 시간은 외부 호출이 없어도 실측값입니다. 다른 destination은 요청 상태에 자동
추가하고 `<destination>_ms`, `<destination>_calls`로 출력합니다. 호출 시간 합계는 병렬 실행 시
전체 시간보다 클 수 있으므로 CPU 사용 시간이나 서로 겹치지 않는 처리 시간으로 해석하지 않습니다.
HTTP 오류 응답 수신은 기존 `*.response.received`와 HTTP 상태로 구분하며 위 예외 건수와 다를 수 있습니다.

종료·실패 로그의 `instance`에는 `revision`(K_REVISION, 없으면 local), `started_at`(모듈 초기화 UTC 시각),
`uptime_s`, Lock으로 증가시키는 프로세스별 `request_seq`, `cold_start=(request_seq == 1)`이 있습니다.
이 값은 첫 HTTP 요청 표시입니다. health probe가 먼저 오거나 여러 worker를 쓰는 경우를 포함하며,
Cloud Run 컨테이너 기동 대기 시간이 실제로 발생했다는 증명은 플랫폼 지표·시스템 로그와 대조합니다.

`LOG_CALL_START_EVENTS=false`를 설정하면 `*.request.started`만 생략하고 종료·실패 이벤트의
`started_at`, `duration_ms`, 요청 단위 `timing`은 유지합니다. 기본값 true는 기존 이벤트 순서를 유지합니다.

401·422 등으로 API 함수가 실행되지 않으면 검증된 입력 이벤트는 없고 수신·응답 사건만
있습니다. 처리되지 않은 예외가 응답 헤더 전에 발생하면 `request.failed`가 종료 기록이며,
바깥 FastAPI 오류 처리기가 생성하는 500 body를 `response.completed`로 오인하지 않습니다.
스트리밍 응답은 모으거나 파싱하지 않습니다. 응답 완료는 브라우저 수신·화면 표시 완료가
아니며, 프로세스 강제 종료나 연결 단절 시 종료 사건이 없거나 실패 사건만 있을 수 있습니다.

| API | 기록하는 입력·출력 요약 |
| --- | --- |
| 피드 | 입력 `sort_by`, `category`, `subcategory`, `has_cursor`; 출력 기사 수·다음 페이지 유무, 별도 `feed_request_id`로 피드 반환 번호 기록 |
| 기사 상세 | 입력/출력 article_id·응답 본문 request_id |
| 좋아요 | 입력 article_id; 출력 is_liked·changed·article_id |
| 분류 | 입력 category(소분류); 출력 항목 수 |
| 익명 독자 발급 | 입력 쿠키 유무만 기록. 독자 ID·서명 쿠키는 기록하지 않음 |
| health | 출력 상태 |

입력·출력 본문 전체, 쿠키·토큰, 원문 커서, SQL·파라미터, 예외 메시지는 남기지 않습니다.
운영 로그의 `request_id`(A)는 기존처럼 HTTP 요청의 `X-Request-ID`이며, 없거나 유효하지 않으면
WAS가 UUIDv7으로 생성합니다. 기존 대시보드의 `jsonPayload.request_id` 조회는 유지합니다.
피드 응답 본문·DB `news_impressions.request_id`·추론 요청 본문의 `request_id`(B)는 기존 UUIDv7
발급·저장 계약을 유지하고, 운영 로그에서는 최상위 `feed_request_id`로 구분합니다.

```json
{"request_id":"운영 요청 번호 A","feed_request_id":"기존 피드 반환 번호 B"}
```

B가 발급된 시점부터 현재 요청의 로그 문맥에 연결하므로 이후 DB·추론 호출의 성공/실패와
최종 응답 로그에 함께 기록됩니다. 추천순은 추론 호출 전, 나머지 정렬은 피드 응답을 구성한 뒤
반환 내역을 저장하기 전에 연결합니다. B 발급 전 로그에는 `feed_request_id`가 없으며 A로
해당 요청의 전체 과정을 찾습니다. 피드 로그의 기존 `output.request_id`는 이 필드로 옮기고,
`output`에는 기사 수·다음 페이지 유무를 남깁니다. 기사 상세의 별도 응답 번호는 기존처럼
`output.request_id`에 기록합니다. 이미 수집된 과거 로그의 필드명은 변경되지 않습니다.

DB는 `acquire_connection`(풀 대기·필요 시 신규 연결/확인), 기존 조회·저장 함수,
`commit_and_release` 또는 `rollback_and_release`를 각각 측정합니다.
조회·저장 함수의 구간에는 여러 SQL과 결과 변환이 들어갈 수 있으며 DB 서버만의 실행 시간은
아닙니다. 추천 HTTP 구간은 응답 본문을 받은 뒤 `requests.post()`가 반환할 때까지이고,
추천 서버 내부 처리와 이후 JSON·업무 응답 검증 시간은 별도로 구분합니다.
기존 반환 기록 실패 시 503 정책은 유지합니다.

### 조회 요청으로 로그 확인

`scripts/query_feed.py`는 익명 독자 쿠키를 발급받은 뒤 같은 쿠키로 피드를 순차 조회합니다.
기본값은 최신순 5회이며 응답 후 다음 요청까지 1초 대기합니다. 별도 패키지 추가는 없습니다.
`--count` 대신 `--duration-minutes`를 지정하면 쿠키 발급이 끝난 시점부터 지정한 시간 동안
반복합니다. 두 옵션은 함께 사용할 수 없으며, `--interval`로 요청 사이의 대기 시간을 바꿉니다.

```bash
# 로컬 FastAPI 직접 조회
uv run --no-sync python scripts/query_feed.py http://127.0.0.1:8000

# YOUR-SERVICE 주소를 실제 Cloud Run 주소로 교체합니다. 외부 API 접두사 /api를 포함합니다.
uv run --no-sync python scripts/query_feed.py "https://YOUR-SERVICE.run.app/api" --count 10

# 추론 호출이 포함된 추천순 조회
uv run --no-sync python scripts/query_feed.py "https://YOUR-SERVICE.run.app/api" --sort-by recommended

# 30분 동안 추천순 반복 조회, 각 응답 후 2초 대기
uv run --no-sync python scripts/query_feed.py "https://YOUR-SERVICE.run.app/api" \
  --duration-minutes 30 --interval 2 --sort-by recommended
```

시간 지정 모드에서는 HTTP 오류·통신 실패도 기록한 뒤 다음 간격에 다시 조회합니다.
첫 익명 독자 발급이 실패하면 종료하며, 횟수 지정 모드도 조회 실패 시 종료합니다.
`Ctrl+C`로 중단할 수 있습니다. 지정 시간이 지나면 새 요청은 보내지 않으며,
이미 진행 중인 요청의 응답 또는 타임아웃을 기다리느라 종료가 늦어질 수 있습니다.

출력은 상태 코드·기사 수·클라이언트 왕복 시간·요청 ID 요약이며 쿠키는 출력하지 않습니다.
`client_elapsed_ms`는 프록시·네트워크 등을 포함한 클라이언트 관측값으로 WAS의 `duration_ms`와 다릅니다.
`log_request_id`는 A, `response_request_id`는 B입니다. A를 받지 못했으면 B를
`jsonPayload.feed_request_id`로 검색한 뒤 해당 로그의 `request_id`로 전체 과정을 조회합니다.
이 변경을 배포하기 전 피드 로그는 기존 `jsonPayload.output.request_id`로 검색합니다.
Cloud Run의 공개 경로를 사용하면 기존 Nginx·프록시 경로를 거치며, 동작이나 설정을 변경하지 않습니다.

### Nginx와 WAS 연결

프론트 저장소의 `nginx/observability.conf`, `api-observability.conf`가 `/api/`의 JSON
access log와 전달 헤더를 정의합니다. Nginx 이미지를 갱신하고 WAS에
`TRUST_PROXY_TIMING_HEADERS=true`를 설정한 뒤 사용합니다. 외부 요청은 관리하는 Nginx를
거치도록 해야 하며, 관측 헤더는 인증 수단이 아닙니다.

- Nginx는 외부 요청 ID·관측 시각을 덮어쓰고 자체 `$request_id`를 전달합니다.
- `nginx_location_entered_at_unix`: API location rewrite 단계 진입 시각. TCP 첫 바이트 도착 시각과 구분합니다.
- `nginx_forwarded_at_unix`: upstream 요청 헤더를 구성할 때 관측한 시각. Nginx 요청 안에서 캐시합니다.
- `nginx_forward_to_was_observed_ms`: WAS 진입 시각에서 위 전달 시각을 뺀 관측값입니다.
  Nginx~WAS 사이 대기·버퍼링·스케줄링과 시계 오차를 포함하며 순수 네트워크 전송 시간이 아닙니다.
  음수는 값 대신 null과 `proxy_clock_skew_detected=true`를 남깁니다.
- Nginx 완료 로그는 `$request_time`, upstream 연결·헤더 대기·응답 시간, WAS 수신·응답 준비 시각,
  WAS가 반환한 trace ID를 같은 요청 ID로 기록합니다. upstream 시간은 재시도 시 여러 값이나 `-`일 수 있습니다.
- 행동 수집 모드의 피드는 Nginx → `behavior-proxy` → WAS를 거칩니다. gateway가 ID·추적 헤더와
  Nginx 시각을 전달하고 자체 수신·전달 시각도 덧붙입니다. 이 경로의 Nginx~WAS 관측값에는
  gateway 처리가 포함됩니다. `gateway_forward_to_was_observed_ms`는 마지막 hop의 관측값입니다.
  gateway의 `gateway.response.completed` 로그에는 WAS 왕복·후속 수집 처리·전체 시간이 있습니다.
  gateway 내부는 별도의 span이 없고 Nginx와 WAS의 trace 문맥을 이어 줍니다.
- 응답 헤더 `X-Request-ID`, `X-Trace-ID`, `X-WAS-Received-At`, `X-WAS-Response-Ready-At`,
  `Server-Timing: was_ready;dur=...`는 개발자 도구 Network에서도 확인할 수 있습니다.

브라우저 요청 시작·최종 수신·렌더링 완료는 브라우저 계측과 별도 수집 경로가 있어야 중앙 로그로
남길 수 있습니다. 이 변경에는 신규 브라우저 수집 API가 없습니다. Cloud Run 기동·인스턴스
배정 대기는 Nginx/WAS에 도착하기 전이므로 플랫폼 지표·시스템 로그에서 확인합니다.

### Cloud Trace 활성화와 조회

WAS는 W3C `traceparent`(호환용 `X-Cloud-Trace-Context`)를 받아 SERVER span과
DB·추천 호출 CLIENT span을 연결합니다. 추천 HTTP 요청에도 `traceparent`를 전달합니다.
추천 서버 내부 span은 그 서버에도 계측이 있어야 보입니다. 원문 SQL·본문·예외 메시지는 span에
넣지 않습니다. **stdout 로그를 남기는 것만으로 span이 Cloud Trace에 저장되지는 않습니다.**

1. 인프라에서 Google-Built OpenTelemetry Collector를 준비합니다. Cloud Run sidecar라면
   OTLP/gRPC `127.0.0.1:4317`과 OTLP/HTTP `127.0.0.1:4318`을 수신하고 Google Cloud로 내보냅니다.
   실행 계정의 Trace 내보내기 권한과 API, 버퍼·재시도·메모리 설정을 함께 준비합니다.
   `observability/collector-privacy.yaml`의 processor를 기본 설정과 병합하고 traces pipeline의
   batch/exporter 앞에 `transform/request_privacy`를 넣습니다. Nginx 모듈의 기본 `http.target`에는
   쿼리 문자열이 들어가며 사용자 속성만 추가해서는 원문이 제거되지 않으므로 이 필터를 적용해야 합니다.
2. WAS에 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:4318/v1/traces`,
   `OTEL_SERVICE_NAME=news-feed-was`, `GOOGLE_CLOUD_PROJECT`를 설정합니다.
   `OTEL_TRACES_SAMPLER_ARG`는 새 trace의 샘플 비율(0~1, 기본 1)이고 상위 결정을 우선합니다.
   비용과 트래픽에 맞게 운영 비율을 정합니다. 주소가 비어 있으면 외부 전송하지 않고 로그만 기록합니다.
3. Nginx까지 span으로 보려면 frontend의 `production-tracing` 또는
   `production-behavior-tracing` 이미지를 사용합니다. 모듈이 Nginx span을 만들고
   추적 헤더를 WAS에 전달하며 Collector의 gRPC 포트로 전송합니다.
4. SDK와 Nginx exporter는 비동기 배치이므로 Cloud Run 유휴 시 CPU 제한의 영향을 점검하고
   Collector·exporter가 전송할 CPU 시간을 확보합니다. 종료 시 flush만으로 모든 전달을 보장하지 않습니다.
5. Trace Explorer에서 응답 `X-Trace-ID`로 찾고, Logging에서는 아래처럼 조회합니다.
   샘플링되지 않은 요청도 로그는 남지만 저장된 trace가 없을 수 있습니다.

```text
resource.type="cloud_run_revision"
resource.labels.service_name="news-feed"
jsonPayload.request_id="응답의 X-Request-ID 값"
```

`duration_ms`를 분포형 로그 기반 지표로, HTTP 5xx를 카운터 지표로 정의하고
Cloud Monitoring 차트·알림을 구성하는 것은 별도 인프라 설정입니다.
로그의 `request_id`/`event_id`를 지표 label로 사용하지 않습니다.
GCS 싱크도 별도 설정이며 시간 단위 배치·통상 2~3시간 지연을 고려해 사후 처리합니다.

검증은 JSON stdout·입출력 허용 목록·추적 부모/자식 연결·추천 헤더 전파·401/422/503/500·
스트리밍·출력 오류와 PostgreSQL 커밋/롤백 동작을 확인합니다. 실제 Cloud Run 배포,
Collector/IAM·대시보드·GCS 싱크는 로컬 코드 검증만으로 완료되었다고 간주하지 않습니다.
배포 시 WAS와 Nginx 이미지를 순차 갱신하고, 문제 시 이전 이미지로 되돌립니다.

공식 참고: [Cloud Run 구조화 로그](https://docs.cloud.google.com/run/docs/logging),
[Nginx OpenTelemetry](https://nginx.org/en/docs/ngx_otel_module.html),
[Cloud Run Collector](https://docs.cloud.google.com/stackdriver/docs/instrumentation/opentelemetry-collector-cloud-run).

### 피드 요청의 첫 외부 호출 전 준비 시간

`POST /v1/news/feed`의 `response.completed`와 `request.failed`에는 `preparation`을
추가합니다. 정상 경로는 최초 외부 호출을 시작하는 시각에 관측을 마감합니다.
최신순은 보통 `until="db.acquire_connection"`이며 추천순은 첫 추론 호출이 경계가
될 수 있으므로 `until`을 확인합니다. 외부 호출 전에 끝난 인증/검증 실패는 응답 또는
예외 시점까지 기록합니다. 기존 `timing.db_ms`나 `other_ms`의 계산 방식은 유지합니다.

| 항목 | 측정 범위 |
| --- | --- |
| `preparation.total_ms` | WAS 접수부터 첫 외부 호출 시작까지. Cloud Run 인스턴스 기동 대기는 제외 |
| `checkpoints_ms` | 추적 준비/수신 로그 완료/라우트 진입/본문 수신 완료/인증 배정/인증 시작과 종료/모델 검증 시작과 종료/핸들러 진입/서비스 진입의 접수 기준 경과시간 |
| `intervals` | 실제로 기록된 경계들을 시간순으로 연결한 서로 겹치지 않는 구간. `from`, `to`, `duration_ms` 포함 |
| `measurements.auth_dispatch_ms` | 비동기 사전 의존성부터 동기 인증 함수 진입까지. 스레드 실행 배정/최초 초기화/프레임워크 전달 비용을 포함하며 순수 큐 대기만의 시간은 아님 |
| `measurements.auth_verify_ms` | 기존 독자 쿠키 검증 함수의 실행시간 |
| `measurements.body_validation_ms` | 기존 Pydantic 본문 모델 검증 실행시간. 커서 검증 포함 |
| `measurements.handler_dispatch_ms` | 모델 검증 종료부터 동기 라우터 함수 진입까지. 프레임워크의 후속 처리와 실행 배정을 포함 |
| `measurements.body_receive_wait_ms` | ASGI `receive()`를 기다린 시간 합계. JSON 해석/모델 검증은 제외 |
| `measurements.tracing_setup_ms`, `receipt_logging_ms` | 추적 준비 및 기존 요청 수신 로그 출력 구간 |
| `body_chunks`, `body_bytes` | 본문 수신 청크 수와 바이트 수. 본문 내용은 저장하지 않음 |

본문을 추가로 읽거나 버퍼에 모으지 않고 기존 `receive()` 결과를 그대로 전달합니다.
쿠키/서명/독자 ID/본문 원문/커서 값/예외 원문은 새 필드에 기록하지 않습니다.
인증과 검증의 동기/비동기 실행 방식 및 실패 응답은 유지합니다.
실행되지 않은 경계는 누락하며 0ms로 가정하지 않습니다. `measurements`는
`intervals` 내부의 상세 관측이므로 두 값을 더하지 않습니다. 준비 시간 역시 기존
WAS 전체 시간에 포함되므로 전체 시간에 다시 합산하지 않습니다.
추가 이벤트 대신 기존 응답/실패 로그에 요약하므로 요청당 로그 이벤트 수는 늘지 않습니다.

### DB 연결 확보의 원인 구분

[현재 / 로컬 구현] 기존 `db.response.received`의 `operation="acquire_connection"`에
`connection_acquisition`을 추가합니다. 타임아웃 등 확보 실패는 기존 `db.call.failed`에
같은 진단 정보를 남깁니다. 쿼리/commit/rollback 이벤트와 기존 `db_ms`,
`db_pool_wait_ms` 집계는 유지합니다. 배포 후 발생한 요청부터 상세 분석이 가능합니다.

| 필드 | 의미 |
| --- | --- |
| `acquire_ms` | 풀 연결 확보 시작부터 검사에 통과한 연결을 받을 때까지 |
| `check_ms`, `checks` | 기존 연결 검사 콜백의 실제 실행시간 합계, 각 검사의 연결 ID/시작 위치/시간/성공 여부/오류 클래스/SQLSTATE |
| `pool_wait_and_dispatch_ms` | 확보 전체에서 검사 시간을 뺀 값. 큐 대기 외에도 배정/스케줄링/내부 처리/검사 실패 후 재시도 대기 포함. 순수 큐 대기 시간으로 단정하지 않음 |
| `connection_origin` | `reused`: 이전에 사용한 연결 / `precreated`: 사전 생성된 연결의 첫 사용 / `created_during_acquisition`: 확보 중 생성된 연결의 첫 사용 |
| `connection_create_ms` | 이번에 받은 연결이 최초 생성될 당시의 실제 접속 시간. 재사용 시 현재 요청의 소요시간이 아님 |
| `creation_overlap_ms` | 이번 확보 구간과 해당 연결의 생성 구간이 겹친 시간. 풀 대기와 겹치므로 다시 합산하지 않음 |
| `connection_id`, `pool_id`, `backend_pid` | 연결/풀/DB 세션 식별. 연결 생성 로그 및 같은 연결의 이전 사용과 대조. 지표 라벨로 등록하지 않음 |
| `connection_created_at`, `connection_age_ms`, `checkout_number` | 생성 시각/생성 후 경과시간/성공적으로 빌려준 누적 순번 |
| `check_attempts`, `check_failures` | 확보 중 검사 횟수와 실패 횟수. 실패 후 다른 연결로 바뀌었는지는 `checks`의 연결 ID와 비교 |
| `pool_before`, `pool_after` | 확보 전후의 풀 크기/가용 연결/대기자와 생성/실패 누적 통계. 같은 풀의 전체 요청에 대한 값이며 차이를 특정 요청의 대기 시간으로 해석하지 않음 |

새 연결 생성은 풀의 백그라운드 작업에서 수행되므로 `db.connection.created` 또는
`db.connection.create.failed` 이벤트로 별도 기록합니다. `pool_id`, `connection_id`,
프로세스/리비전, 시작 시각과 소요시간으로 대조하며 배경 작업에 요청 ID를 임의로 붙이지
않습니다. 확보가 실패해 받은 연결이 없는 경우에도 검사 이력과 풀 상태를 남기고,
생성 실패 이벤트는 같은 풀/시각의 참고 근거로 사용합니다. 동시 요청 중 특정 요청이
그 생성 실패를 직접 유발했다고 단정하지 않습니다.

**`acquire_ms ≈ check_ms + pool_wait_and_dispatch_ms`입니다.** 연결 생성 시간은
여기에 별도로 더하지 않습니다. 검사 콜백은 새 연결의 첫 사용 때도 실행되며,
`previous_checkouts=0`과 연결 ID로 기존 연결 재검사와 구분합니다. 같은 연결의
재검사가 느린지, 검사 실패 후 다른 연결을 기다렸는지, 확보 중 생성된 연결을
받았는지까지 구분할 수 있지만 순수 큐 대기와 스케줄링의 정확한 분리는 하지 않습니다.

공개 API인 `connection_class`/`check`/`connection()`/`get_stats()`만 사용하고 추가
검사용 SQL은 실행하지 않습니다. 풀의 최소/최대 크기, 검사 방식, 확보 제한시간,
저장 후 commit 및 연결 반환 순서는 유지합니다. 비밀번호/DSN/SQL/파라미터/
예외 원문은 추가 로그에 기록하지 않습니다. 요청별 추가 이벤트 없이 기존 확보 로그를
확장하며 새 연결 생성 시에만 이벤트가 늘어납니다. 동작 확인은 배포 후 실제 로그로
진행하며 이번 변경에서 테스트/부하 요청은 실행하지 않았습니다.

Cloud Logging에서 상세 로그를 찾는 필터:

```text
resource.type="cloud_run_revision"
resource.labels.service_name="news-feed"
jsonPayload.service="was"
jsonPayload.operation="acquire_connection"
jsonPayload.connection_acquisition:*
```

느린 요청은 `jsonPayload.request_id="운영 요청 ID"`를 더해 조회합니다. 반환된
`connection_id`로 `db.connection.created`를 찾을 때는 요청 ID와 `operation`
조건을 제거합니다. 생성 이벤트에는 두 값이 없습니다.
롤백은 `app/db.py`의 계측 연결 클래스/검사/컨텍스트 매니저 연결과
`app/observability.py`의 진단 정보 연결을 함께 되돌리면 됩니다. DB 스키마와
Cloud Run/Cloud SQL 설정은 변경하지 않았습니다.

공식 참고: [psycopg 풀 공개 API](https://www.psycopg.org/psycopg3/docs/api/pool.html),
[백그라운드 연결과 풀 통계](https://www.psycopg.org/psycopg3/docs/advanced/pool.html).

## 기사 적재와 DB 관리

Compose로 PostgreSQL을 시작하면 DB와 계정이 준비됩니다. **기사·좋아요 테이블과 기사 데이터는 적재 단계에서 준비**합니다. 적재기는 백엔드 루트의 `.env`에서 DB 접속값을 읽습니다.

```bash
uv sync --locked --group generation --no-install-project
(cd generate && ../.venv/bin/python -m load_postgres --output-root local_generate/output_with_thumbnail --date 2026-11-02 --validate-only)
(cd generate && ../.venv/bin/python -m load_postgres --output-root local_generate/output_with_thumbnail --date 2026-11-02)
```

날짜는 적재할 데이터 폴더에 맞게 바꿉니다. 위 `local_generate/output_with_thumbnail`은 별도로 준비한 데이터 폴더 예시이며 새 clone에 포함되지 않습니다. 먼저 `--validate-only`로 JSONL을 검증하고 통과한 뒤 실제 적재 명령을 실행합니다. 현재 생성기와 썸네일 업로드 설정은 [생성기 안내](generate/README.md), 기존 DB 백업과 로컬 이미지를 받을 때는 [백업 복원 안내](exports/README.md)를 참고하세요.

### 피드 반환 로그 테이블 준비

기사·좋아요 테이블 외에 `public.news_impressions` 테이블도 필요합니다.
기사 적재기의 `ensure_schema()`는 이 로그 테이블을 만들지 않습니다.
운영 Cloud SQL은 코드 배포 전에 인프라 담당자에게 로그 테이블 생성과 현재
FastAPI의 PostgreSQL 접속 사용자의 `INSERT` 권한 부여를 요청합니다.
로컬 DB에도 동일한 구조의 로그 테이블이 필요하며, 테스트 DB는
`tests/conftest.py`에서 테스트용 테이블을 준비합니다.
현재 CI/CD는 운영 테이블 생성과 권한 부여를 자동 실행하지 않습니다.

`POST /v1/news/feed`는 반환 기사마다 같은 응답의 ID·순서·시각을 사용해
로그를 저장합니다. 추천순은 추천 서버가 반환한 기사별 `score`와 `model_version`을
저장하고, 최신순·인기순·좋아요순·급상승순은 두 값을 `NULL`로 저장합니다.
추천 서버가 제공하지 않는 `features_as_of`는 모든 정렬에서 `NULL`로 저장합니다.
저장과 커밋이 성공하면 피드를 반환하고, DB 오류가 발생하면 기사 목록 대신
HTTP 503과 `뉴스 전송내역 저장에 실패하였습니다.`를 반환합니다.
이 로그는 서버 반환 기록이며 브라우저의 실제 수신·화면 노출을 보장하지 않습니다.

이번 변경은 기존 DB의 저장 공간과 INSERT·인덱스 유지 비용을 늘리며 새 클라우드
리소스를 만들지 않습니다. 롤백은 로그 저장 연결 전의 백엔드 이미지로 되돌립니다.
기존 로그 테이블과 데이터는 보존하고, 삭제가 필요하면 별도로 결정합니다.

### 익명 독자 쿠키

브라우저는 먼저 `POST /api/v1/user/anonymous`를 호출해 `news_reader` 서명 쿠키를 받습니다.
유효한 쿠키가 있으면 같은 독자 ID를 반환합니다. 피드와 좋아요 API는 이 쿠키에서
검증한 `reader_id`를 사용하며, 쿠키가 없거나 만료됐으면 HTTP 401을 반환합니다.
쿠키는 발급 후 30일 동안 유효합니다. 기존 브라우저는 새 쿠키를 받을 때 새 익명 ID를 발급받습니다.

로컬에서는 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`로 키를 한 번 생성해
루트 `.env`의 `READER_COOKIE_SECRET`에 넣습니다. HTTP로 접속하는 로컬 환경에서는
`READER_COOKIE_SECURE=false`를 사용합니다.

### 카테고리 조회

`POST /category`는 `category_list`를 반환합니다.
`POST /subcategory`에 `{"category": "경제"}`를 보내면 해당 대분류의
소분류를 이름순으로 정렬해 `sub_category_list`로 반환합니다.
두 목록은 문자열 배열이며 OpenAPI에서 응답 형식을 확인할 수 있습니다.
두 API는 DB 연결 또는 쿼리 실행에 실패하면 HTTP 503을 반환합니다.

### 뉴스 피드 페이지 조회

`POST /v1/news/feed`의 첫 요청은 서명 쿠키와 `sort_by`, 필요한 카테고리 필터를
보냅니다. `sort_by` 기본값은 `latest`이며, 필터를 생략할 경우 JSON 본문은 `{}`입니다.

| `sort_by` | 조회 기준 |
| --- | --- |
| `latest` | 기존 기사 테이블의 발행 시각·기사 ID 내림차순 |
| `popular` | 집계된 최근 24시간의 기사별 조회 고객 수 순위 |
| `likes` | 집계된 최근 24시간에 등록되어 유지 중인 좋아요 수 순위 |
| `trending` | 집계된 최근 5분의 기사별 조회 횟수 순위 |
| `recommended` | 추천 서버의 `POST /v1/recommend` 결과 순서 |

다음 페이지가 있으면 응답의 `next_cursor`를 다음 요청의 `cursor`에 그대로 넣습니다.
최신순 커서는 기존의 `published_at`, `article_id`, `returned_count`를 유지합니다.
나머지 세 순위의 커서는 `sort_by`, `snapshot_at`, `rank_position`,
`returned_count`, `category`, `subcategory`를 담습니다. `rank_position`은 마지막으로
반환한 기사의 저장된 순위이며 누적 반환 건수와 다를 수 있습니다.
순위 페이지를 이어 받을 때는 정렬·카테고리 조건을 유지해야 하며,
조건을 바꿀 때는 `cursor`를 빼고 새 목록을 시작합니다. 조건이 다른 순위 커서는
HTTP 422로 거절합니다. `next_cursor`가 `null`이면 마지막 페이지입니다.
페이지당 최대 20건을 반환하며, `position`은 이전 페이지의 마지막 순번부터 이어집니다.
추천순은 추천 서버가 반환한 문자열 커서를 그대로 사용합니다. 프론트에서 커서를
해석·조립하지 않으며 다음 요청에도 `sort_by=recommended`와 같은 분류 조건을 보냅니다.

**[현재 코드]** 순위 조회는 `public.news_ranking_snapshots`에서 집계 버전을 선택하고
`public.news_rankings`의 해당 종류·버전에 저장된 결과를 읽습니다. API 요청마다
원본 기록을 집계하지 않습니다. 첫 조회에서 집계 버전이 없으면 HTTP 503,
다음 조회에서 지정한 버전이 삭제되어 없으면 HTTP 410을 반환합니다.
410을 받은 프론트는 기존 목록을 비우고 `cursor` 없이 다시 조회합니다.
최신 버전의 해당 순위가 0건이면 빈 목록을 반환하며 이전 버전으로 대체하지 않습니다.

**[준비 필요]** 운영 테이블 생성과 조회 권한 부여는 인프라 요청으로 준비합니다.
집계 로직과 작업 이미지는 이 저장소의 [`ranking/`](ranking/README.md)에서 관리하며,
실행 DAG와 Pod 템플릿은 `data-ml-pipeline/dags`에서 관리합니다.
과거 버전 자동 정리는 아직 구현하지 않았습니다.
제안한 1시간 보관과 시간 기준 만료 검사는 아직 이 조회 연결에 포함되지 않았습니다.
이번 변경은 기존 DB에 순위 결과 조회를 추가하며 신규 클라우드 리소스는 만들지 않습니다.
API 롤백 시 이전 백엔드 이미지로 되돌리고 프론트는 `latest`로 새 목록을 조회합니다.

이 API 변경을 배포할 때는 프론트 API 클라이언트도 `cursor`와 `next_cursor`를 사용하고,
피드나 좋아요를 호출하기 전에 익명 독자 쿠키를 발급받아야 합니다.

### 추천 API 연동

[현재 코드 / 운영 연결 검증 필요] Router의 `news_feed()`는
[`app/services/feed.py`](app/services/feed.py)의 `get_feed()`를 호출합니다.
Service는 `recommended`를 `build_recommended_feed_response()`로, 나머지 정렬을
`build_feed_response()`로 분기합니다. 추천 HTTP 호출·응답 검증은
[`app/clients/recommendation.py`](app/clients/recommendation.py)가 담당합니다.
추천 서버에는 쿠키에서 확인한 `reader_id`, 분류 조건, `size=20`, 피드 반환 ID(B)를 담은
기존 본문 필드 `request_id`와 다음 페이지용 문자열 `cursor`를 전달합니다.
운영 요청 ID(A)는 `X-Request-ID` 헤더로 별도 전달하며 기존 추적 헤더도 유지합니다.
추론 서버 자체 로그까지 A로 연결하려면 추론 담당이 이 헤더를 읽어 운영 로그에 기록해야 합니다.
첫 조회에서는 cursor를 생략합니다.
후보 선정·점수 계산·정렬·페이지 처리는 추천 서버가 담당합니다.

추천 서버 기본 주소는 코드에 `http://10.10.0.220:8080`으로 지정되어 있습니다.
현재 주소를 사용할 때는 Cloud Run에 별도 환경변수를 등록하지 않아도 됩니다.
주소나 제한 시간을 바꿀 때만 다음 환경변수로 덮어씁니다. 로컬 예시는 `.env.example`에
있으며 Compose는 루트 `.env`의 값을 API 컨테이너로 전달합니다.

| 환경변수 | 값 |
| --- | --- |
| `RECOMMEND_API_BASE_URL` | 선택. 생략·빈 값이면 `http://10.10.0.220:8080` 사용 |
| `RECOMMEND_API_TIMEOUT_SECONDS` | 양의 유한한 초 단위 숫자, 기본 `5` |

주소는 `/v1/recommend`를 제외한 기본 주소입니다. 제한 시간은 HTTP 연결과 응답 읽기에
각각 적용하며 전체 요청의 단일 마감 시간을 뜻하지는 않습니다. 덮어쓴 주소나 제한 시간이
올바르지 않으면 추천순 요청만 503으로 실패합니다. 다른 정렬에는 이 설정이 필요하지 않습니다.
실제 Cloud Run에서 내부 추천 서버로 연결되는지 배포 후 확인해야 합니다.

추천 HTTP 응답을 받은 뒤 기사 ID 목록으로 기사·좋아요 상태를 DB에서 한 번에 조회하고
추천 순서와 누적 `position`을 유지해 응답합니다. 기사마다 새 `impression_id`를 발급하며,
HTTP 요청에 보낸 `request_id`와 같은 값으로 반환 기록을 저장합니다. `score`·`model_version`은
`news_impressions`에 기록하며, HTTP 응답의 각 `items` 항목에도 포함합니다.
`FeedItem`은 두 필드를 선택 필드로 정의하므로 나머지 정렬에서도 키는 존재하며 값은
`null`입니다. 기사·임프레션 ID로 두 값을 연결해 프론트의 반환 기록에도 전달할 수 있습니다.

| 응답 필드 | 형식 | 추천순 | 최신순·인기순·좋아요순·급상승순 |
| --- | --- | --- | --- |
| `items[].model_version` | 문자열 또는 `null` | 추천 서버가 반환한 모델 버전 문자열 그대로 | `null` |
| `items[].score` | 0 이상 1 이하의 유한한 숫자 또는 `null` | 해당 기사의 예측 점수 | `null` |

추천순 응답의 `items` 중 한 항목에서 관련 필드만 발췌한 예시입니다.

```json
{
  "article_id": "article-123",
  "impression_id": "019aa111-2222-7333-8444-555555555555",
  "position": 1,
  "model_version": "test-model@7",
  "score": 0.8
}
```

두 필드의 추가에 따라 `/openapi.json`과 `/docs`의 피드 응답 스키마도 갱신됩니다.
추천 서버가 제공하지 않는 `features_as_of`는 기존처럼 DB에 NULL로 저장합니다.
나머지 정렬의 점수·모델 버전·피처 기준 시각도 DB에는 NULL입니다.
조회와 반환 기록 저장은 같은 DB 연결에서
처리하며 커밋이 성공한 뒤 피드를 반환합니다. 빈 추천 결과는 빈 목록과 null 커서를 반환합니다.

| 상황 | WAS 응답·프론트 처리 |
| --- | --- |
| 추천 서버가 `400`, `field=body.cursor` 반환 | 410. 기존 목록을 비우고 cursor 없이 다시 조회 |
| 정렬에 맞지 않는 커서 타입·빈 추천 커서 | 422. 정렬을 바꾸면 cursor를 생략 |
| 연결 실패·시간 초과·추천 서버 장애 | 503. 추천 요청 실패로 처리 |
| 20건 초과·중복 기사·잘못된 순번 등 응답 계약 위반 | 503. 결과를 임의로 잘라 커서를 진행하지 않음 |
| 추천 기사 중 DB에 없는 기사 존재 | 503. 반환 기록 없이 페이지 전체 실패 |
| 기사 조회·반환 기록 저장·커밋 실패 | 503 |

WAS가 커서를 해석하거나 추천 목록을 캐시하지 않습니다. 실패할 때 최신순으로 자동
전환하거나 첫 페이지를 자동으로 이어 붙이지 않습니다. 추천 서버의 목록 보관 기간이
지났거나 독자·분류 조건이 달라져 410을 받으면 새 목록을 시작해야 합니다.

기본 검증은 `tests/test_recommendation.py`에서 추천 HTTP 요청과 DB 연결을 대체해 수행합니다.
첫 페이지 20건과 다음 페이지 5건 전체의 순서·커서·점수·모델 버전을 확인하고,
추천 서버의 값이 HTTP 응답과 DB 저장 인자에 일치하는지 검사합니다.
최신순·인기순·좋아요순·급상승순은 첫 페이지와 다음 페이지 모두 두 응답 필드가
`null`이고 DB 저장 값도 NULL인지 확인합니다. 오류와 응답 계약도 검사하며,
`POSTGRES_TEST_DSN`이 있으면 실제 PostgreSQL에서 좋아요·점수·모델 버전 저장과
실패 시 롤백도 확인합니다. 이 검사는 운영 추천 API·운영 DB를 호출하지 않습니다.
롤백은 이전 FastAPI 이미지로 되돌립니다. 새 테이블·패키지·클라우드 리소스는 추가하지
않으며 추천순 피드 요청마다 추천 서버 호출 1회와 DB 조회·반환 기록 저장이 발생합니다.

로컬 PostgreSQL 데이터는 `asac-news-backend-postgres-data` 볼륨에 저장됩니다. 서비스만 멈출 때는 `docker compose stop`을 사용합니다. `docker compose down -v`는 DB 볼륨도 삭제합니다. 초기 DB 계정과 비밀번호는 빈 볼륨을 처음 시작할 때 적용됩니다.

## 검증

순위 집계의 실행·이미지 빌드·격리된 PostgreSQL 검증은
[`ranking/README.md`](ranking/README.md)를 참고합니다.
순위 집계용 의존성은 루트 `pyproject.toml`의 `ranking` 그룹과 `uv.lock`으로 관리합니다.

```bash
uv python install 3.14
uv sync --locked --group test --group naver --no-install-project
uv run --no-sync python -m pytest
docker compose config --quiet
git diff --check
```

뉴스 피드 정상 조회 테스트와 SQL 직접 조회 테스트는 fixture로 테스트용 임시 PostgreSQL에 기사를 넣고 조회한 뒤 롤백합니다. 피드의 DB 오류 응답은 `FakeConnection`으로 재현합니다.
기사 INSERT는 `tests/helpers.py`의 일반 함수 `insert_articles(conn, rows)`를
명시적으로 import해 호출합니다. `tests/conftest.py`는 DB 연결과 공용 테스트 준비를
관리하며, 기사 준비 코드가 연결과 기사 목록을 이 함수에 직접 전달합니다.
DB 대체는 `app.services`의 연결 함수에, 추천 HTTP 대체는 `app.clients.recommendation`에 적용합니다.
`tests/test_feed_service.py`는 HTTP 없이 커서 검증, 추천 순서·기록 메타데이터, 저장 실패의 업무 오류를 확인합니다.
기존 계약 테스트는 `FEED_CACHE_ENABLED=false`로 이전 조회 경로를 유지합니다.
`tests/test_feed_cache.py`는 TTL·크기 제한·복사·동시 요청·설정을 검증하고,
`tests/test_feed_cache_api.py`는 캐시를 켜서 독자별 상태·노출 기록·페이지·오류를 확인합니다.
`POSTGRES_TEST_DSN`이 있으면 같은 파일에서 실제 SQL 일치·만료·좋아요 변경·기사 삭제·기록 롤백도 확인합니다.
`tests/test_feed_cache_ranked.py`는 인기·좋아요·급상승의 공통 SQL 일치·개인 상태·집계 버전 전환·빈 순위·커서 만료·분류 필터를 확인합니다.
캐시 클라이언트와 순위 데이터 fixture는 `tests/conftest.py`에서 공유합니다.
`tests/test_api.py`는 v1 피드 응답과 DB의 반환 로그가 일치하는지 확인합니다.
로그 저장 실패 시 503을 반환하는 검사는 저장 함수만 오류를 내도록 임시 교체합니다.
`tests/test_db_pool.py`는 테스트용 임시 PostgreSQL에서 연결 재사용, 풀 고갈과 반환 후 복구,
좋아요 설정·해제 시 상태와 이력의 커밋 및 이력 저장 실패 시 롤백을 검증합니다.

로컬에서 PostgreSQL 통합 테스트를 실행하려면 테스트용 임시 PostgreSQL의 접속 문자열을 `POSTGRES_TEST_DSN`으로 지정합니다. 지정하지 않으면 PostgreSQL을 사용하는 테스트를 건너뜁니다.

[백엔드 CI](.github/workflows/ci.yml)는 PR과 `main` 푸시에서 테스트 전용 PostgreSQL 18을 시작하고 `pytest`를 실행합니다. PR에서는 FastAPI 이미지 하나를 빌드해 [스모크 테스트](.github/scripts/smoke-containers.sh)를 실행합니다. 스크립트는 검사 전용 PostgreSQL 18과 네트워크를 준비해 WAS를 시작하고, 8000번 포트에서 `/openapi.json`의 HTTP 200과 `POST /v1/news/feed` 정의를 확인합니다. `min_size=1`에서는 시작 준비에 DB 연결 한 개의 확보가 포함됩니다. 종료 시 WAS·DB 컨테이너, 검사 DB의 임시 볼륨·네트워크·파일을 정리합니다. 운영 DB는 사용하지 않으며 Nginx·화면 파일·뉴스 데이터 조회는 이 스크립트의 검사 대상이 아닙니다.

[순위 집계 CI](.github/workflows/ranking_ci.yml)는 PR과 `main` 푸시에서 전용 이미지를
빌드하고 임시 PostgreSQL 16으로 SQL·저장·재시도·롤백과 실제 컨테이너 실행을 검증합니다.
[순위 집계 CD](.github/workflows/ranking_cd.yml)는 릴리스 공개 또는 `main` 수동 실행에서
해당 커밋의 `main` 순위 집계 CI 성공을 확인하고, 이번 실행에서 빌드·DB 검사한 이미지를
`news-ranking:<전체 커밋 SHA>`로 업로드합니다.
기존 Actions Variables `GCP_PROJECT`·`AR_REGION`·`AR_REPOSITORY`와 Secret `GCP_SA_KEY`를
사용합니다. 결과 주소를 Airflow의 `ranking_work_image`에 등록하는 단계는 별도입니다.
검사 범위·비용·롤백은 [순위 집계 안내](ranking/README.md#github-actions-검사와-이미지-업로드)를 참고합니다.

네이버 실제 뉴스 수집기는 `naver-collector-ci.yml`과 `naver-collector-cd.yml`로 별도 검사·업로드합니다.
`generate/Dockerfile.naver`로 빌드한 실제 이미지에 임시 PostgreSQL을 연결해 검증하고,
`news-collector:<전체 커밋 SHA>` 주소를 Summary에 출력합니다. 실행 중인 수집기의 설정·DAG는
이 workflow가 변경하지 않습니다. 배포와 롤백은 [네이버 수집기 안내](generate/README.md)를
참고하세요. 전체 pytest는 `naver` 그룹을 함께 설치하며, DB 수집기 검사는 격리된
`TEST_DATABASE_URL`이 있을 때 실행합니다. 운영 DB에는 이 변수를 지정하지 않습니다.

## Cloud Run 배포

[백엔드 CD](.github/workflows/cd.yml)는 GitHub에서 백엔드 릴리스를 공개하면 실행됩니다.

1. 릴리스 태그의 커밋이 `main` 푸시에서 CI를 통과했는지 확인합니다. 통과한 백엔드
   커밋을 가져옵니다.
2. FastAPI 이미지만 빌드하고 임시 컨테이너에서 스모크 테스트를 실행합니다.
3. Google Cloud에 인증하고 FastAPI 이미지를 Artifact Registry에 업로드합니다.
4. `gcloud run services update news-feed --container fastapi --image ...`로 해당 컨테이너 이미지 하나만 갱신합니다. 프로젝트·리전 등 서비스 옵션은 `--container` 앞에 지정합니다.

기존 Cloud Run 서비스 `news-feed`와 이름이 `fastapi`인 컨테이너가 준비되어 있어야 합니다.
서비스 전체 YAML을 생성하거나 교체하지 않습니다. 기존 Nginx 이미지, 포트, 실행 계정,
Cloud SQL 연결, 환경변수와 Secret 참조 등 기존 설정은 유지합니다.
프론트 저장소가 화면 파일을 포함한 `nginx` 이미지를 별도로 갱신합니다.
같은 인스턴스에서 Nginx는 80번 포트로 받고 `/api/` 요청을 FastAPI의
`127.0.0.1:8000`으로 전달합니다.
[프론트의 현재 Nginx 설정](https://github.com/asac-news-rec/frontend/blob/150a11881ee327518ec18c8fdc8ece295dfffebc/nginx/cloud-run.conf)에
`location /api/`와 `proxy_pass http://127.0.0.1:8000/`이 정의되어 있습니다.
이는 저장소 코드 확인 결과이며 실제 서비스에 해당 이미지가 배포되었는지는 별도 확인합니다.

### 최초 구성과 배포 순서

- 이번 CD는 기존 서비스 갱신용입니다. 신규 환경은 인프라 담당자와 서비스·실행 계정·
  Cloud SQL·Secret 설정을 준비하고 프론트·백엔드 담당자가 두 컨테이너 구성을 확인한
  뒤 사용합니다. 백엔드 배포자는 기존 `news-feed`에 `nginx`와 `fastapi`라는 이름의
  컨테이너가 있는지 확인합니다. 없거나 이름이 다르면 이 CD를 최초 구성용으로 실행하지 않습니다.
- 백엔드의 `concurrency`는 이 저장소 안의 배포만 직렬화합니다. 다른 저장소의 프론트
  배포까지 잠그지 않습니다. 같은 서비스의 동시 갱신 동작은 아직 실환경 검증하지
  않았으므로, 프론트·백엔드 담당자가 배포 시간을 조율해 한쪽 완료 후 다른 쪽을 진행합니다.
- 백엔드 배포 담당자는 CD 성공 직후 `nginx` 이미지가 배포 전과 동일하고 `fastapi`만
  새 주소인지 확인합니다. 이어 서비스 URL의 `/api/openapi.json`이 HTTP 200인지와
  `POST /v1/news/feed` 정의를 확인합니다. 비공개 서비스는 호출 권한이 있는 인증으로
  확인합니다. 프론트 배포 후에는 프론트 담당자와 화면·API·썸네일을 함께 확인합니다.
- 실제 배포·화면 통합 검증 결과는 실행 후 PR 또는 이슈에 기록합니다. FastAPI 단독
  스모크 테스트 통과를 이 통합 검증의 완료로 표시하지 않습니다.

백엔드 저장소의 **Settings → Secrets and variables → Actions**에서 워크플로가 참조하는 값을 설정합니다.

| GitHub 설정 | 이름 | 용도 |
| --- | --- | --- |
| Secrets | `GCP_SA_KEY` | GitHub Actions의 GCP 배포용 서비스 계정 JSON 키 |
| Variables | `GCP_PROJECT`, `RUN_REGION` | Cloud Run 배포 프로젝트와 리전 |
| Variables | `AR_REGION`, `AR_REPOSITORY` | 이미지 저장소의 리전과 이름 |

실행 계정, Cloud SQL 연결과 `PGHOST`·`PGPORT`·`PGDATABASE`·`PGUSER`·`PGPASSWORD`,
`DB_POOL_MAX_SIZE`, `READER_COOKIE_SECRET` 설정은 기존 Cloud Run 서비스에 유지합니다.
추천 서버의 코드 기본 주소를 사용하면 추가 설정 없이 배포할 수 있습니다. 기본값을
바꿀 때만 `RECOMMEND_API_BASE_URL`·`RECOMMEND_API_TIMEOUT_SECONDS`를 FastAPI 실행
환경변수로 등록합니다.
DB 비밀번호는 Secret Manager의 `news-db-password`, 독자 쿠키 서명 키는
`news-reader-cookie-secret` 버전 `1`을 참조하는 기존 설정을 사용합니다.
이번 CD는 이미지 갱신만 하므로 GitHub Variables의 DB·실행 계정·풀 크기를 바꾸는 것만으로
Cloud Run 설정이 갱신되지는 않습니다. 해당 설정 변경은 인프라 담당 절차로 적용합니다.

일반 환경변수와 Secret 참조 버전 변경은 새 리비전의 설정으로 적용합니다.
`DB_POOL_MAX_SIZE`는 새 인스턴스의 FastAPI 프로세스가 시작할 때 읽으며 기존 실행
프로세스의 값은 자동 변경되지 않습니다. Secret 환경변수도 인스턴스 시작 시
읽습니다. DB 비밀번호가 `latest`를 참조하면 새 인스턴스가 시작할 때 최신 값을
읽지만, 쿠키 서명 키의 고정 버전 `1`은 새 Secret 버전을 추가하는 것만으로 바뀌지
않습니다. 이미지 롤백도 `latest` Secret의 예전 값을 복원하지 않습니다.
자세한 반영 시점은 Google의 [환경변수](https://docs.cloud.google.com/run/docs/configuring/services/environment-variables)와
[Secret 안내](https://docs.cloud.google.com/run/docs/configuring/services/secrets)를 참고합니다.

Cloud Run의 DB 연결 수는 인스턴스 수와 프로세스당 풀 상한에 따라 늘어납니다.
현재 `min_size=1`에서는 프로세스 시작 시 연결 한 개를 준비하며, 이후 기존 `DB_POOL_MAX_SIZE`까지 사용합니다.
변경 전 기준을 재현하거나 롤백할 때는 최소 연결 수를 `0`으로 되돌립니다.
이 변경은 연결 준비 비용을 요청 전으로 옮기므로 최소 인스턴스가 0인 Cloud Run의
새 인스턴스 기동 대기까지 없애지는 않습니다.
기사 적재와 관리 접속도 포함해 Cloud SQL 연결 한도에 여유가 있도록 풀 상한을 정합니다.
Cloud Run 실행 계정에는 Cloud SQL 연결과 해당 Secret 읽기 권한이 필요합니다. GCP 리소스 정의는 [infra 저장소](https://github.com/asac-news-rec/infra)에서 관리합니다.

Nginx와 백엔드의 이미지 업로드·배포는 각 저장소에서 수행합니다. 신규 서비스·권한·리소스를
추가하지 않으며 백엔드의 Nginx 이미지 빌드·업로드 비용을 줄입니다.
문제 발생 시 이전에 검증한 FastAPI 이미지 주소로 `--container fastapi --image ...`만
갱신해 롤백합니다. 서비스 전체 리비전으로 되돌리면 프론트 버전도 함께 되돌아갈 수 있으므로,
전체 리비전 롤백이 필요한 경우 프론트 담당자와 함께 확인합니다.
배포 전후의 `nginx` 이미지가 같은지, `fastapi`만 새 주소로 바뀌었는지 확인합니다.

### 이전 이미지 확인과 롤백

1. GCP 콘솔 → Cloud Run → `news-feed` → 업데이트 기록(리비전 목록)에서 이전에
   정상 동작한 리비전의 `fastapi` 이미지 전체 주소를 확인합니다. Artifact Registry의
   `news-feed` 이미지 버전·커밋 SHA 태그 또는 이전 백엔드 CD의 빌드·업로드 로그에서도
   찾을 수 있습니다. 현재 `nginx` 이미지 주소도 기록합니다.
2. 백엔드만 되돌릴 때는 확인한 이전 주소로 아래 명령을 실행합니다. 프로젝트·리전은
   현재 운영 대상 값으로 지정합니다. 새 리비전의 준비 상태와 트래픽 대상도 확인합니다.

```bash
gcloud run services update news-feed \
  --project "$GCP_PROJECT" \
  --region "$RUN_REGION" \
  --container fastapi \
  --image "$PREVIOUS_FASTAPI_IMAGE"
```

3. 갱신 후 현재 Nginx 이미지 유지와 `/api/openapi.json` 응답을 확인합니다.
   이전 리비전으로 트래픽을 전환하는 방식은 당시 Nginx와 환경설정도 함께 사용하는
   것이므로, 위 FastAPI 이미지 갱신과 구분해 프론트 담당자와 협의합니다.

**[확인 필요]** `infra`가 이 Cloud Run 서비스를 Terraform state에서 관리하는지는
인프라 담당자가 확인합니다. Terraform 코드가 이미지 주소를 관리한다면 다음
`apply`에서 CD가 바꾼 이미지가 되돌아갈 수 있으므로 plan의 이미지 변경을 검토하고
소유권을 합의합니다. 관련 제외 설정이 이미 있다고 가정하지 않습니다.
이번 문서 수정에서는 실제 배포·롤백·Terraform 적용을 수행하지 않았습니다.

## 릴리스 초안

[Release Drafter](.github/workflows/release-drafter.yml)는 백엔드 `main`에 변경이 들어오면
[릴리스 형식](.github/release-drafter.yml)에 맞춰 머지된 PR 제목과 번호를 초안에 모읍니다.
GitHub의 **Releases**에서 배포할 `main` 커밋의 CI가 성공했는지 확인한 뒤
**Publish release**로 공개합니다. CD가 CI 성공 기록을 찾지 못해 실패하면,
해당 커밋의 CI 성공을 확인한 후 실패한 CD 실행을 다시 실행합니다.

## 협업 문서

이슈·브랜치·PR 절차는 [CONTRIBUTING.md](CONTRIBUTING.md), AI 코딩 도구의 작업 지침은 [AGENTS.md](AGENTS.md)를 참고합니다.

## API 버전 경로

업무 API는 URL 접두사 `/v1`로 버전을 구분합니다. FastAPI의 `api_v1` 라우터에
업무 경로를 등록하고 `app.include_router(api_v1, prefix="/v1")`로 연결합니다.
Nginx는 `/api/` 접두사만 제거하므로 프론트에서 사용하는 주소는 다음과 같습니다.

| 용도 | 메서드 | 외부 주소 | FastAPI 직접 호출 |
| --- | --- | --- | --- |
| 익명 독자 발급 | POST | `/api/v1/user/anonymous` | `/v1/user/anonymous` |
| 피드 | POST | `/api/v1/news/feed` | `/v1/news/feed` |
| 기사 상세 | GET | `/api/v1/news/{article_id}` | `/v1/news/{article_id}` |
| 좋아요 등록 | PUT | `/api/v1/news/{article_id}/like` | `/v1/news/{article_id}/like` |
| 좋아요 해제 | DELETE | `/api/v1/news/{article_id}/like` | `/v1/news/{article_id}/like` |
| 대분류 | POST | `/api/v1/category` | `/v1/category` |
| 중분류 | POST | `/api/v1/subcategory` | `/v1/subcategory` |

상태 확인 `/health`와 API 문서 `/docs`·`/openapi.json`은 버전 접두사를 붙이지 않습니다.
피드는 `POST /v1/news/feed`만 제공하며, 버전 없는 `POST /news/feed`는 제거했습니다.
프론트는 외부 경로 `/api/v1/news/feed`를 사용해야 합니다.
익명 독자·상세·좋아요·카테고리의 버전 없는 호환 경로는 각 Router의 `legacy_router`를
기존 `app`에 등록하며, `include_in_schema=False`로 OpenAPI에는 v1 업무 경로만 표시합니다.
쿠키 이름과 인증 방식은 유지합니다.
v2에서 호환되지 않는 변경을 도입할 때는 별도 라우터·모델을 정의해 `/v2`에 연결합니다.
이번 변경은 로컬 코드 변경이며 실제 서비스 배포는 수행하지 않았습니다.
롤백할 백엔드 이미지가 `/v1`·상세 경로를 제공하는지 확인하고 프론트 버전과 함께
복원 범위를 정합니다. 기존 백엔드 이미지를 보관하며 새 인프라와 추가 비용은 없습니다.

`POST /api/v1/news/feed`는 본문을 조회·전송하지 않습니다.
본문은 `GET /api/v1/news/{article_id}` 상세 조회의 `content.paragraphs`에서 제공합니다.
배포 전에 프론트가 `/api/v1/news/feed`와 상세 조회를 사용하도록 전환됐는지 확인합니다.
상세 SQL은 `tests/test_repository_postgres.py`에서 실제 PostgreSQL로 본문·독자별 좋아요·
좋아요 해제·미존재 기사를 검증합니다. 기존 CI의 임시 PostgreSQL 환경에서 자동 실행합니다.

### 집계 순위 조회 함수

[현재 코드] `app/repository.py`의 `fetch_ranked_news()`를 피드 API에 연결했습니다.
`popular`, `likes`, `trending`이 같은 조회 함수를 사용하며 `ranking_type`으로 구분합니다.
반환값은 `(최대 20건의 기사 목록, 추가 결과 유무)`입니다. 반환 행의 `snapshot_at`과
`rank_position`으로 다음 페이지 커서를 만들며, `is_liked`는 현재 독자의 좋아요 상태입니다.
집계 점수 `ranking_score`는 추론 서버의 예측 점수와 구분하며 피드 반환 로그의
`score`에 저장하지 않습니다.

직접 집계하는 기존 `fetch_liked_news()`는 남아 있지만 피드 API에서는 사용하지 않습니다.
요청·커서 형식과 운영 준비 사항은 [페이지 조회 안내](#뉴스-피드-페이지-조회)를 따릅니다.

### 조회/반환 기록 저장의 연결 재사용

피드 서비스는 조회와 impression 저장에 같은 DB 연결을 사용하고 저장/커밋을 완료한
뒤 응답합니다. SQL 문과 응답/저장 형식은 유지합니다. 저장 실패는 기존처럼 HTTP 503이며,
공유 트랜잭션은 롤백하고 연결을 반환합니다.

| 최신순 정상 경로 | 요청당 연결 확보 횟수 |
| --- | --- |
| 캐시 미사용, 다음 페이지 포함 | 1회, 기사 조회부터 impression 저장까지 공유 |
| 캐시 적중 | 1회, 개인별 좋아요 조회부터 impression 저장까지 공유 |
| 캐시 미적중 | 2회, 공통 기사 목록 로딩 1회와 개인별 조회/저장 1회 |

공통 캐시 로딩 대기가 끝난 뒤 개인별 처리용 연결을 확보합니다. 캐시 누락 기사로
원본을 재조회할 때도 확보한 개인별 연결을 재사용합니다. 순위 첫 페이지의 최신
스냅샷 확인은 기존대로 별도 호출입니다.

이 변경은 실행 중인 연결의 검사/교체 지연까지 제거한다고 보장하지 않습니다.
DB 풀 상한과 연결 확인 정책, Cloud Run 최소 인스턴스 설정은 변경하지 않습니다.

### 기사 목록/좋아요 조회의 세부 계측

최신순의 `fetch_news`, `fetch_public_news`, `fetch_article_like_states` 호출은 기존
DB 호출 로그에 더해 `db.query.completed`를 기록합니다. 실패는 `db.query.failed`로
기록하며 기존 예외 처리를 유지합니다.

| 필드 | 측정 범위 |
| --- | --- |
| `operation` | 기사+좋아요 통합 조회 / 공통 기사 조회 / 개인별 좋아요 조회의 함수명 |
| `execute_ms` | SQL 전달부터 결과 수신/버퍼 준비까지 WAS에서 관측한 호출 시간 |
| `fetch_ms` | 받은 결과를 Python 행 객체로 읽는 시간 |
| `duration_ms` | 위 두 구간의 합계, DB 연결 확보와 커밋은 제외 |
| `row_count` | 읽은 행 수, 기사 목록은 다음 페이지 판정용 21번째 행을 포함할 수 있음 |

이 세부 시간은 기존 `db_ms`에 포함된 하위 구간이므로 별도로 더하지 않습니다.
`execute_ms`는 DB 서버만의 순수 SQL 실행시간이 아닙니다. 검색/정렬/좋아요 결합의
내부 비용은 별도 실행계획으로 확인합니다. 원본 SQL, SQL 인자와 독자 ID는 새 로그에
출력하지 않습니다.

기존 `cache.lookup.completed`의 `hit`와 요청별 `request_id`를 연결해 캐시 적중/
미적중을 나눕니다. 미적중의 캐시 조회시간에는 공통 기사 DB 조회가 포함되므로 DB
시간과 중복 합산하지 않습니다. 이전 통합 조회는 좋아요 시간을 분리한 값으로
표시하지 않습니다.

추가 로그는 새 코드 배포 후부터 쌓입니다. 대시보드 시간 범위를 따르는 SQL 차트로
집계하며 원복은 새 계측 호출과 관련 차트만 제거합니다. 이번 계측은 SQL과 반환/저장
계약을 바꾸지 않으며 로그량은 계측 대상 조회당 성공/실패 이벤트 1개가 추가됩니다.
