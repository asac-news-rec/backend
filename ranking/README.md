# 뉴스 순위 집계

## 소유 범위와 현재 상태

**[현재 코드 / 운영 배포 전]** 조회·좋아요 원본을 집계하는 Python 프로그램과
작업 이미지, 테스트는 이 백엔드 저장소의 `ranking/`에서 관리합니다.
Airflow 실행 정의와 Pod 템플릿은 `data-ml-pipeline` 저장소에서 관리합니다.

| 파일 | 역할 |
| --- | --- |
| `build_news_rankings.py` | 집계 SQL, DB 연결, 스냅샷·순위 저장, CLI |
| `Dockerfile`, `Dockerfile.dockerignore` | Python 3.14 집계 이미지와 빌드 파일 범위 |
| `tests/test_build_news_rankings.py` | 실제 PostgreSQL 집계·저장·롤백 검증 |
| `tests/news_rankings_schema.sql` | 격리된 로컬 테스트 전용 스키마 |
| `tests/verify_postgres.py` | 임시 PostgreSQL 16과 실제 작업 컨테이너 검증·정리 |

`tests/`의 Python 테스트·검증 도구·SQL 스키마는 모두 테스트 전용입니다.
집계 작업 이미지에는 포함하지 않으며, 실제 집계 실행에는 필요하지 않습니다.

연결된 Airflow 파일은 `data-ml-pipeline/dags/build_news_rakings_airflow.py`와
`data-ml-pipeline/dags/pod_templates/news-rankings.yaml`입니다.
DAG는 작업 이미지의 `python -m ranking.build_news_rankings`를 실행합니다.
집계 SQL은 Python 파일의 `SQL` 문자열에 포함합니다.

## 집계 계약

| 종류 | 집계 구간 | 점수 |
| --- | --- | --- |
| popular | `[snapshot_at - 24시간, snapshot_at)` | 기사별 서로 다른 reader_id 수 |
| likes | `[snapshot_at - 24시간, snapshot_at)` | 현재 article_likes에 남아 있는 좋아요 수 |
| trending | `[snapshot_at - 5분, snapshot_at)` | 기사별 조회 행 수 |

- 입력은 `news_articles`, `article_views`, `article_likes`입니다.
- 같은 REPEATABLE READ 트랜잭션으로 `news_ranking_snapshots`와 `news_rankings`에 저장합니다.
- 이미 완료된 `snapshot_at`은 재실행해도 바꾸지 않습니다. 실패하면 전체 롤백합니다.
- 점수 0인 기사는 제외하고, 동점은 발행 시각·기사 ID 내림차순으로 고정합니다.
- 카테고리별 페이지 처리를 위해 상위 N건으로 제한하지 않습니다.
- 행동이 없어도 빈 스냅샷을 저장합니다. 현재 상태 테이블을 사용하는 좋아요의 과거 재현과
  보관 기간·과거 버전 자동 삭제는 구현하지 않았습니다.

## DB 연결과 권한

| 환경변수 | 의미 |
| --- | --- |
| PGHOST, PGPORT | DB 접속 주소·포트. 포트 기본값 5432 |
| PGDATABASE, PGUSER | DB명과 집계용 PostgreSQL 계정 |
| PGPASSWORD_SECRET | Secret Manager 비밀번호 전체 버전 경로 |
| PGPASSWORD | 로컬 실행 시 사용할 비밀번호. Secret 경로보다 우선 |

접속값은 실행 환경에서 주입하며, 다른 DB를 잘못 조회하지 않도록 `.env`를 자동으로 읽지 않습니다.
Pod는 Workload Identity/ADC로 Secret을 읽습니다. 비밀번호 값은 코드·이미지·로그에 넣지 않습니다.

**[운영 확인 필요]** 운영 테이블과 권한이 준비되어 있는지 인프라에서 확인합니다.
DB CONNECT, public 스키마 USAGE 외에 원본 세 테이블 SELECT,
신규 두 테이블 SELECT·INSERT가 필요합니다. 이 프로그램은 테이블 생성·권한 부여를 하지 않습니다.
테스트용 `tests/news_rankings_schema.sql`은 dev Cloud SQL에서 실행하지 않습니다.

## 실행과 이미지 빌드

아래 명령은 모두 backend 저장소 루트에서 실행합니다.

```bash
uv sync --locked --group ranking --group test --no-install-project
uv run --no-sync python -m ranking.build_news_rankings --snapshot-at 2026-11-30T08:10:00+00:00 --dry-run
```

시간대가 있는 과거·현재의 5분 경계 시각을 지정합니다.
`--dry-run`은 READ ONLY로 원본을 조회하고 결과 건수만 반환합니다.
플래그를 빼면 실제 DB에 저장합니다.

```bash
RANKING_IMAGE=asia-northeast3-docker.pkg.dev/final-project-513508/news-rec/news-ranking:backend-ranking-v1
docker buildx build --platform linux/amd64 --load -f ranking/Dockerfile --tag "$RANKING_IMAGE" .
docker push "$RANKING_IMAGE"
```

위 태그는 배포 예시이며 실제 업로드 상태를 뜻하지 않습니다.
이미지는 루트 `pyproject.toml`·`uv.lock`의 `ranking` 의존성 그룹만 설치합니다.
FastAPI 이미지와 별도로 빌드하며, GitHub Actions 자동화는
[`ranking_ci.yml`](../.github/workflows/ranking_ci.yml)과
[`ranking_cd.yml`](../.github/workflows/ranking_cd.yml)에 정의되어 있습니다.
코드 수정은 백엔드의 이슈·PR 절차를 거칩니다.

## GitHub Actions 검사와 이미지 업로드

**[현재 코드 / 원격 실행 전]** `ranking_ci.yml`은 PR과 `main` 푸시에서 검사만 수행합니다.
`ranking_cd.yml`은 릴리스 공개 또는 `main`에서 수동 실행할 때 이미지를 검사하고
Artifact Registry에 업로드합니다. CI는 경로 필터 없이 검사하므로 릴리스할 커밋마다
`main` CI 기록이 남습니다.

| 단계 | 확인하는 내용 |
| --- | --- |
| 잠금 의존성 설치 | Python 3.14에서 `uv.lock`과 `ranking` 그룹 설치 |
| 이미지 빌드·도움말 | `ranking/Dockerfile` 빌드와 컨테이너의 CLI 실행 |
| PostgreSQL 16 통합 검사 | 실제 SQL의 24시간·5분 범위, 중복 독자, 동점 순위, 20건 초과 저장 |
| 저장·실패 검사 | 최소 DB 권한, 재시도 불변성, 이전 버전 보존, 빈 입력, dry-run, 실패 시 전체 롤백 |
| 실제 이미지의 DB 실행 | 같은 기준 시각을 두 번 실행하여 스냅샷 1개·순위 5개만 저장되는지 확인 |

검사는 `tests/verify_postgres.py`가 만든 임시 PostgreSQL에만 연결하며 GCP 인증이나
운영 DB 비밀번호가 필요하지 않습니다. 기존 FastAPI CI도 별도로 실행됩니다.

CD는 해당 소스 커밋이 `main` 푸시의 `ranking_ci.yml`을 통과했는지 확인합니다.
아직 CI가 끝나지 않았다면 성공 후 CD를 다시 실행합니다.
CD 실행에서 새로 빌드한 이미지도 같은 DB·컨테이너 검사에 통과해야 합니다.
그 이미지에 전체 커밋 SHA 태그를 붙여 올리며, 검사 후 별도 이미지를 다시 빌드하지 않습니다.

업로드는 기존 Actions Variables `GCP_PROJECT`, `AR_REGION`, `AR_REPOSITORY`와
Secret `GCP_SA_KEY`를 사용합니다. 인증 계정에 대상 Artifact Registry 쓰기 권한이
필요하며, 이 변경은 IAM이나 클라우드 리소스를 생성하지 않습니다.
업로드 주소는 다음 형태로 Actions 실행 결과의 Summary에 표시합니다.

```text
<AR_REGION>-docker.pkg.dev/<GCP_PROJECT>/<AR_REPOSITORY>/news-ranking:<전체 커밋 SHA>
```

그 주소를 운영 Airflow의 `ranking_work_image`에 등록해야 새 Pod에 반영됩니다.
CI·CD는 Airflow Variable이나 GKE·Cloud Run 설정을 변경하지 않습니다.
같은 실행 인터페이스의 이전 이미지로 롤백할 때는 Variable을 이전 주소로 되돌립니다.
새 리소스 비용은 없으며 CI 실행 시간과 이미지 저장·전송 비용이 추가됩니다.

## Airflow 연결과 이동 후 배포 순서

| Airflow Variable | 값 |
| --- | --- |
| ranking_work_image | 실제 업로드한 집계 이미지 전체 주소·태그 또는 digest |
| ranking_db_user | 실제 집계용 PostgreSQL 계정 |
| ranking_db_password_secret | 그 계정의 비밀번호 Secret 전체 버전 경로 |
| ranking_db_host | 기본 cloud-sql-proxy |
| ranking_db_port | 기본 5432 |
| ranking_db_name | 기본 newsdb |

1. 순위 집계 DAG를 일시 정지합니다.
2. backend에서 새 작업 이미지를 빌드·업로드합니다.
3. `ranking.build_news_rankings`를 실행하는 DAG와 Pod 템플릿을 운영에 반영하고,
   `ranking_work_image`를 새 이미지 주소로 지정합니다.
4. 수동 실행의 이미지·저장 건수·API 조회를 확인한 뒤 예약 실행을 활성화합니다.

이동 전 이미지는 `transform.build_news_rankings`를 사용하므로 새 DAG와 혼용하지 않습니다.
이동 전 버전으로 롤백할 때는 DAG 실행 명령과 이미지 주소를 함께 되돌립니다.
이후 같은 실행 인터페이스를 유지한 이미지 버전 교체는 Variable 값만 변경할 수 있습니다.
Python·SQL 변경은 이미지 재빌드가 필요하며 DAG 파일 동기화만으로 반영되지 않습니다.

## 검증

```bash
uv run --no-sync python -m pytest ranking/tests
docker buildx build --platform linux/amd64 --load -f ranking/Dockerfile -t news-ranking:local-check .
uv run --no-sync python ranking/tests/verify_postgres.py
git diff --check
```

검증 도구는 임의 이름의 임시 PostgreSQL 16 컨테이너·DB를 만들고 실제 조회·저장·재시도·
롤백·최소 권한과 컨테이너 CLI를 확인한 뒤 해당 컨테이너·데이터만 제거합니다.
테스트 시작 전에는 호스트의 `127.0.0.1`에 매핑된 TCP 포트에서 대상 DB에 인증해 `SELECT 1`이
성공할 때까지 최대 30초 기다립니다. 컨테이너 내부 소켓만 열리는 초기화용 임시
서버를 준비 완료로 판단하지 않습니다. 이 검증 스크립트는 작업 이미지에 포함되지
않으므로 준비 확인 수정만으로 운영 이미지·Airflow Variable을 교체할 필요는 없습니다.
기존 로컬 DB나 dev Cloud SQL에는 연결하지 않습니다.
전체 백엔드 검증은 루트 README와 AGENTS.md의 Python 3.14·pytest 절차를 따릅니다.

## 비용과 롤백

새 클라우드 리소스를 만들지 않고 기존 GKE·Cloud SQL을 사용합니다.
5분마다 집계 Pod 1개와 최근 24시간 조회가 추가되므로 실행·DB 부하가 증가합니다.
Pod 요청 자원은 100m CPU·128Mi, 상한은 500m·256Mi이며 Pod 템플릿에서 관리합니다.
완료된 스냅샷은 유지됩니다. 진행 중 저장이 실패하면 전체 롤백합니다.
