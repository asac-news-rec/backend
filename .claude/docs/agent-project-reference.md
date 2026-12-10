# 에이전트 프로젝트 참조

> Last Updated: 2026-12-10

백엔드 저장소의 구조, 파일별 책임과 팀 소유권을 설명합니다.
상태 표기(**[현재]** / **[계획]** / **[미정]**)는 [AGENTS.md](../../AGENTS.md)를 따릅니다.

## 프로젝트 구조 [현재]

| 경로 | 역할 |
| --- | --- |
| `app/main.py` | FastAPI 앱 구성, 라우터·오류 처리기 등록과 공통 자원 수명 관리 |
| `app/routers/`, `app/schemas/` | 기능별 HTTP 요청·응답과 공개 데이터 모델 |
| `app/auth.py` | 독자 쿠키 검증·서명과 API 인증 의존성 |
| `app/services/` | 피드·상세·좋아요·분류·상태 확인 업무 순서와 트랜잭션 범위 |
| `app/errors.py`, `app/exception_handlers.py` | HTTP와 독립적인 업무 오류와 기존 HTTP 응답 변환 |
| `app/observability.py` | JSON stdout 운영 로그, 요청·DB·추론 호출 span, 선택적 OTLP 내보내기 |
| `app/clients/recommendation.py` | 추천 HTTP 호출·응답 검증. 기사 결합·반환 기록 저장은 `app/services/feed.py` |
| `app/config.py`, `app/db.py` | DB·추천·캐시 설정 검증과 PostgreSQL 연결 |
| `app/feed_cache.py` | 네 정렬 첫 페이지의 공통 데이터 TTL·크기·동시 접근·복사 관리 |
| `app/repository.py` | 피드·카테고리 조회, 좋아요·변경 이력 처리, `news_impressions` 반환 로그 저장 |
| `logging/` (Git 추적 제외) | 이전 파일 로그 코드와 테스트의 로컬 보관 위치. 현재 API에서 사용하지 않음 |
| `compose.yaml`, `.env.example` | 로컬 PostgreSQL 18·FastAPI 실행과 환경변수 예시. Nginx 서비스는 주석 처리 |
| `Dockerfile`, `pyproject.toml`, `uv.lock` | Python 3.14 기반 FastAPI 이미지와 잠금 의존성 |
| `tests/`, `pytest.ini` | 백엔드 API, PostgreSQL 조회 및 피드 반환 로그 저장·실패 응답 검증 |
| `generate/`, `exports/README.md` | 기사·썸네일 생성, 기사 적재, 별도로 전달받는 DB 백업의 복원 안내 |
| `ranking/` | 뉴스 순위 집계 로직·작업 이미지·DB 테스트·실행 안내. 실행 DAG·Pod 템플릿은 `data-ml-pipeline/dags` 소유 |
| `.github/workflows/` | 브랜치 이름 검사, 백엔드 CI, Cloud Run CD, 순위 집계 이미지 검사(`ranking_ci.yml`)·업로드(`ranking_cd.yml`) |
| `.github/scripts/smoke-containers.sh` | FastAPI 컨테이너 직접 실행 및 OpenAPI 응답 검사 |
| `.github/ISSUE_TEMPLATE/`, `.github/PULL_REQUEST_TEMPLATE.md` | 이슈와 PR 양식 |
| `AGENTS.md`, `.claude/docs/`, `CONTRIBUTING.md` | 에이전트 진입 문서, 상세 가이드, 협업 규칙 |

위 표는 백엔드 작업본의 파일을 기준으로 합니다. GitHub 반영과 실제 Cloud Run 배포 상태는
워크플로 실행 기록에서 확인합니다. 루트 `docs/`는 로컬 참고 문서 폴더입니다.

## API 계층 경계 [현재 코드]

- Router는 HTTP 입력·출력과 인증 정보 전달을, Service는 업무 순서와 연결·트랜잭션 범위를 관리합니다.
- Repository와 Client는 각각 DB와 추론 서버에 접근하며, Service·Repository·Client는 FastAPI에 의존하지 않습니다.
- 업무 오류는 `exception_handlers.py`에서 기존 상태 코드·메시지로 변환합니다.
- DB·추천 대체 테스트는 이동한 Service·Client 모듈에 적용합니다. 새 모듈이 `main.py`를 역으로 import하지 않습니다.
- 배포 진입점은 `app.main:app`입니다. `lifespan()`에서 내부 캐시를 생성·정리하고 `app.state.feed_cache`로 Router에 제공합니다.
- 캐시는 기본 30초·최대 128페이지(정렬·분류·버전 합계)이며 최신·인기·좋아요·급상승 첫 페이지에 적용합니다. `FEED_CACHE_ENABLED=false` 후 재시작하면 기존 SQL 경로를 사용합니다.
- 키는 `(sort_by, snapshot_at, category, subcategory, 20)`이며 최신순의 버전은 `None`입니다. 순위는 최신 버전을 DB에서 매번 확인하고 공통 목록만 버전별 캐시로 재사용합니다.
- 새 집계는 TTL 전에도 새 키로 읽고 빈 집계는 빈 결과로 반환합니다. 집계 없음의 첫 페이지 503, 기존 커서의 버전 고정·삭제 시 410을 유지합니다.
- 공통 기사만 보관하고 기사 존재 여부·좋아요는 매 요청 일괄 조회합니다. 삭제된 기사를 확인하면 해당 키를 지우고 기존 목록 조회로 복귀합니다.
- 캐시 적중 시에도 노출 ID 발급·반환 기록 저장·커밋 실패 시 503 정책을 유지합니다. 캐시 원본에 개인별 필드를 추가하지 않습니다.
- 캐시는 프로세스별로 독립적이며 새로운 기사·기사 수정은 TTL 동안 이전 결과가 반환될 수 있습니다. 캐시 대기 중에는 DB 연결을 미리 확보하지 않습니다.
- 동시 미적중은 같은 키의 공통 조회를 합치고, 다른 키의 로더는 캐시 잠금 밖에서 실행합니다. 실패한 결과는 보관하지 않습니다.

## 팀 소유권

| 도메인 | 팀원 | 책임 | 저장소 |
| --- | --- | --- | --- |
| 인프라 | 장주현 (`josiah113366-sketch`) | GCP 리소스, IAM, 공용 개발 인프라 | `infra` |
| 뉴스 서버·기사 | 태원 (`taewonkim2`) | 뉴스 API, 기사 생성·적재, 뉴스 DB, 백엔드 CI/CD | `backend` |
| 프론트·행동 수집 | 김세호 (`hosose`) | 화면, Nginx 이미지·API 프록시, 사용자 행동 이벤트 수집 | `frontend` |
| 데이터 처리·모델 | 신윤모 (`yoonmo335`) | Airflow DAG, BigQuery, 피처·학습, 청사진 | `data-ml-pipeline`, `blueprint` |
| 추론 서버 | [미정] | 서버 배포와 점수 계산 역할 분담 | [미정] |

백엔드 변경이 API 계약, Cloud SQL 접속 또는 이벤트 수집에 영향을 주면 해당 담당자를
리뷰에 포함합니다. PR Assignee는 작성자 본인으로 두고, 팀의 승인 절차는
[워크플로 가이드](agent-workflow-reference.md)를 따릅니다.

## 실행과 배포 범위

- 로컬 실행은 루트 `compose.yaml`로 PostgreSQL과 FastAPI를 띄웁니다.
  FastAPI 직접 호출은 `127.0.0.1:8000`이며, 로컬 화면·썸네일 연동은 README를 따릅니다.
- FastAPI CI/CD는 FastAPI 이미지를 빌드·검사합니다. CD는 이를 Artifact Registry에
  올리고 기존 Cloud Run 서비스 `news-feed`의 `fastapi` 이미지만 갱신합니다.
  Nginx 이미지와 `/api/` 프록시 설정은 `frontend`에서 관리합니다.
- Cloud SQL, IAM, 네트워크 등 GCP 리소스 정의는 `infra`에서 관리합니다.
  백엔드 CD는 기존 Cloud Run의 실행 계정·DB 접속 변수·Secret 참조를 유지합니다.
  신규 서비스 구성이나 해당 설정 변경은 인프라 담당자와 별도로 진행합니다.
- 기사·이미지 생성과 기사 적재는 `generate/`에서 진행합니다. API는 PostgreSQL에 저장된
  기사와 `image_url`을 조회합니다.
- 추천순은 `app/services/feed.py`가 `app/clients/recommendation.py`를 통해
  `POST /v1/recommend`를 호출하고, 받은 문자열 커서·position을 유지합니다. 후보·정렬·페이지 처리는 추천 서버가 담당합니다.
  기본 주소는 `http://10.10.0.220:8080`이며 별도 설정 없이 사용합니다. 주소·제한 시간을
  바꿀 때만 `RECOMMEND_API_BASE_URL`·`RECOMMEND_API_TIMEOUT_SECONDS`로 덮어씁니다.
  운영 Cloud Run에서의 실제 연결은 별도 검증이 필요합니다.
- 뉴스 순위 집계는 `ranking/`의 Python 코드와 전용 이미지에서 처리합니다.
  `ranking_ci.yml`은 PR·`main`에서 이미지·임시 PostgreSQL을 검사합니다.
  `ranking_cd.yml`은 릴리스·`main` 수동 실행에서 CI 성공을 확인하고 이미지를 빌드·검사·
  업로드합니다. 운영 Airflow Variable 변경은 별도입니다.
  Airflow 실행 DAG·Pod 템플릿만 `data-ml-pipeline/dags`에 두며, 집계 코드·이미지·DB 테스트를
  pipeline 저장소로 옮기지 않습니다. 운영 테이블·권한과 배포 검증은 별도로 확인합니다.

실행 명령과 GitHub 설정 이름은 [백엔드 README](../../README.md), 클라우드 리소스와의
경계는 [Terraform 참조](agent-terraform-reference.md)를 참고합니다.

## 변경 검증

- [ ] API나 DB 접근 변경은 관련 `pytest` 테스트에서 확인했습니다.
- [ ] Compose 변경은 `docker compose config --quiet`로 확인했습니다.
- [ ] FastAPI 이미지 변경은 PR의 Docker 스모크 테스트로 확인했습니다.
- [ ] 프록시·화면 연동에 영향이 있으면 프론트 담당자와 별도로 확인했습니다.
- [ ] 로컬 환경변수를 추가했다면 루트 `.env.example`에 이름을 기록했습니다.
- [ ] 배포용 변수나 Secret 참조가 바뀌면 README의 Actions 설정 안내를 갱신했습니다.
- [ ] 외부 저장소나 GCP 리소스에 영향이 있으면 PR에 범위와 검증 결과를 적었습니다.
