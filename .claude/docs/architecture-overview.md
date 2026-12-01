# 아키텍처 개요

> Last Updated: 2026-11-25

뉴스 추천 프로젝트 전체에서 백엔드가 맡는 부분과 요청·배포 흐름을 설명합니다.
파일별 책임은 [에이전트 프로젝트 참조](agent-project-reference.md)를 참고합니다.

## 시스템 맥락

ASAC 뉴스 추천 프로젝트는 뉴스 서비스의 행동 로그를 모아 클릭 확률 예측 모델을
학습하고 그 결과를 서비스에 연결하는 것이 목표입니다. 이 저장소는 뉴스 API, 기사
생성·적재, 뉴스 DB 접근, 백엔드 CI/CD를 담당합니다. 전체 파이프라인 설계는
`blueprint` 저장소에서 관리합니다.

## 로컬 요청과 데이터 흐름 [현재]

```text
API 클라이언트 → 127.0.0.1:8000 → FastAPI → PostgreSQL
기사·썸네일 생성 → JSONL·이미지 → 기사 적재기 → PostgreSQL
```

- FastAPI는 뉴스 피드와 카테고리를 조회하고, 익명 `reader_id`를 발급합니다.
  피드 조회는 PostgreSQL에서 조건에 맞는 기사를 발행 시각과 기사 ID 역순으로 읽습니다.
- 좋아요 상태와 변경 이력은 PostgreSQL에 기록합니다. 기사 응답의 `image_url`은
  기사 적재 시 저장한 값을 사용합니다.
- `POST /v1/news/feed`는 반환 기사마다 `app/repository.py`의
  `save_news_impressions()`로 PostgreSQL의 `public.news_impressions`에 기록합니다.
  저장과 커밋이 성공한 뒤 피드를 반환하며, 로그 저장 중 DB 오류가 발생하면
  HTTP 503을 반환합니다. `tests/test_api.py`에서 응답과 DB 기록의 일치 및
  저장 실패 시 503 응답을 검증합니다.
- 이 로그는 서버의 기사 반환 기록이며, 브라우저의 실제 화면 노출·클릭 기록과는
  구분합니다. 로컬 `logging/`의 이전 파일 로그 코드는 현재 API에서 사용하지 않습니다.

**[현재 코드 / 운영 검증 전]** 인기순·좋아요순·급상승순 집계 로직은 백엔드의
`ranking/build_news_rankings.py`가 담당합니다. `data-ml-pipeline/dags`의 DAG가
이 백엔드 작업 이미지를 Pod로 실행하며, 집계 결과는 `news_ranking_snapshots`와
`news_rankings`에 저장합니다. 집계 로직·이미지·DB 테스트는 백엔드 소유이고,
실행 DAG·Pod 템플릿은 pipeline 소유입니다. 실제 운영 반영은 별도 검증이 필요합니다.

## 로컬 실행 [현재]

`compose.yaml`이 PostgreSQL 18과 FastAPI를 실행합니다. 기존 Nginx 서비스는
주석 처리되어 있으며 로컬 8080 포트와 `/images/`를 제공하지 않습니다. FastAPI는
Compose 내부의 `postgres:5432`에 연결합니다. 호스트에서 로컬 DB에 접속하는 기본
포트는 5433입니다. 로컬 화면·이미지 확인 방법과 프론트 Nginx 구성 계획은
[백엔드 README](../../README.md)의 로컬 실행 절을 참고합니다.

## Cloud Run 배포 [현재 코드]

1. 백엔드 릴리스를 공개하면 CD가 시작됩니다. 릴리스 태그의 커밋이
   `main` 푸시에서 CI를 통과했는지 확인합니다.
2. 릴리스 태그의 백엔드 커밋을 가져와 FastAPI 이미지만 빌드합니다.
3. FastAPI의 `/openapi.json`과 `POST /v1/news/feed` 정의를 직접 검사하고,
   해당 이미지를 Artifact Registry에 업로드합니다.
4. 기존 Cloud Run 서비스 `news-feed`의 `fastapi` 이미지만 갱신합니다.
   Nginx 이미지는 프론트 CD에서 갱신하며, 기존 서비스 설정은 유지합니다.
5. FastAPI는 Cloud SQL PostgreSQL 접속 설정을 환경변수로 받습니다.
   `PGPASSWORD`는 Cloud Run이 Secret Manager에서 읽어 주입합니다.

이 순서는 [CD 워크플로](../../.github/workflows/cd.yml)에 정의되어 있습니다.
배포 결과와 Cloud SQL 접속 상태는 실제 실행 후 확인합니다. 스모크 테스트가 확인하는
범위는 FastAPI 직접 응답과 뉴스 피드 경로 정의입니다. Nginx·화면·DB 연동은
별도 확인 대상입니다. 운영 요청 경로는 다음과 같으며 로컬 8080 포트와 무관합니다.

```text
브라우저 → 서비스 HTTPS(443) → Nginx(80) → /api/ 접두사 제거 → FastAPI(8000)
```

최초 서비스 구성, 배포 순서 조율, 배포 후 확인과 이미지 단위 롤백 절차는
[Cloud Run 배포 안내](../../README.md#cloud-run-배포)를 따릅니다.

## 프로젝트 전체 흐름 [계획]

| 단계 | 설계상 역할 |
| --- | --- |
| 수집 | 프론트 행동 이벤트와 백엔드 응답 기록을 모아 GCS에 저장 |
| 가공 | Airflow로 로그를 읽고 BigQuery에서 정제·집계 |
| 피처·학습 | 학습용 이력을 보관하고 모델을 학습해 MLflow에 기록 |
| 추천 서빙 | 온라인 피처와 예측 점수를 뉴스 피드에 연결 |

외부 로그 수신 서비스의 배포·연동 상태와 추론 서비스 운영 방식은 관련 담당자와 확인합니다.

## 변경 영향 체크리스트

- [ ] 프론트와 FastAPI 사이의 경로, 요청·응답 또는 `reader_id` 계약이 바뀌는가?
- [ ] DB 테이블, 기사 적재, 이미지 URL 또는 이벤트 로그에 영향이 있는가?
- [ ] 로컬 실행과 운영 Cloud Run을 구분하고 프론트의 Nginx 연동 영향을 확인했는가?
- [ ] GCP 실행 계정, Secret, 리전 또는 비용에 영향이 있는가?
