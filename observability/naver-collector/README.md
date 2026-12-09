# 네이버 수집기 관측 정의

**[정의 파일 준비 / 운영 미적용]** 이 폴더는 Infra 전달용 Cloud Logging 측정항목과
Cloud Monitoring 대시보드 정의입니다. 수집기·DAG 배포와 별도로 Infra가 검토하여 적용합니다.
이 작업에서 GCP 자원을 생성하거나 권한·알림 정책을 변경하지 않았습니다.

| 파일 | 용도 |
| --- | --- |
| `stage-wall-ms.json` | 단계별 경과시간 분포(ms) |
| `stage-thread-cpu-ms.json` | 단계별 현재 스레드 CPU 시간 분포(ms) |
| `article-outcomes.json` | 저장·실패·중복 제외·연기된 기사 작업 결과 건수 |
| `dashboard.json` | 단계별 평균·P95와 분당 작업 결과 차트 |

## 수집 경로와 적용 순서

수집기는 한 줄 JSON을 stdout에 기록합니다. 기존 GKE WORKLOADS 로그 수집이 이를 Cloud Logging의
`jsonPayload`로 전달합니다. 대상은 `news-rec-gke` 클러스터, `airflow` namespace,
수집기 Pod의 `base` 컨테이너입니다. stdout만 선택하여 Airflow가 중계한 태스크 로그를
별도로 중복 집계하지 않습니다. 배포 후 실제 로그의 resource와 jsonPayload 필드를 먼저 확인합니다.

Infra는 프로젝트 `final-project-513508`에 로그 기반 측정항목 세 개를 등록하고 대시보드를 적용합니다.
동일 이름의 기존 정의가 있다면 생성 중복 없이 기존 Infra 관리 방식으로 갱신합니다.
측정항목 ID는 `naver_collector/stage_wall_ms`, `naver_collector/stage_thread_cpu_ms`,
`naver_collector/article_outcomes`이며 Monitoring의 타입에는 `logging.googleapis.com/user/`가 붙습니다.
JSON은 Cloud Logging `LogMetric`과 Monitoring `Dashboard` API 요청 본문 형식입니다.
Infra가 Terraform으로 관리한다면 동일 필터·라벨·버킷·집계를 그 저장소 리소스로 옮겨 관리합니다.
수집기 이미지 안에서 Cloud Logging/Monitoring API를 직접 호출하지 않습니다.

적용 담당자는 측정항목·대시보드 생성/갱신 권한이 필요하지만 수집기 실행 계정의 IAM 확장은
필요하지 않습니다. DB 테이블·컬럼·PVC와 GKE CPU 할당은 이 정의의 변경 대상이 아닙니다.
이번 구성은 로그 기반 측정항목을 사용하므로 Observability Analytics 버킷 기능을 추가로 켤 필요가 없습니다.
측정항목 생성 이전의 로그를 과거 지표로 소급 생성하지 않으므로 적용 뒤 새 수집 실행으로 확인합니다.

## 로그 계약과 라벨

시간 로그는 `event=collector_stage`이며 `stage`, `status`, 숫자 `wall_ms`, `thread_cpu_ms`를 사용합니다.
분포는 숫자를 `EXTRACT(jsonPayload.wall_ms)` 또는 `EXTRACT(jsonPayload.thread_cpu_ms)`로 추출합니다.
라벨은 `stage`, `status`만 사용하며 필터가 현재 코드의 고정 단계 이름과 상태 목록으로 값을 제한합니다.
새 단계를 추가할 때는 두 분포 필터도 함께 갱신해야 하며 계약 테스트가 누락을 검사합니다. 기사 결과는 `event=collector_article`의
`inserted`, `error`, `duplicate`, `deferred`를 `status` 라벨로 셉니다.
재시도된 같은 기사가 여러 실행에 나오면 작업 결과도 여러 번 집계됩니다.
최종 저장 기사 총수와 동일한 지표가 아니므로 DB의 기사 수와 목적을 구분합니다.

`run_id`, 언론사/기사 ID, URL, worker 번호는 측정항목 라벨로 만들지 않습니다.
개별 기사를 찾을 때는 Cloud Logging 원본 로그에서 다음 필터에 해당 ID 조건을 추가합니다.

```text
resource.type="k8s_container"
resource.labels.cluster_name="news-rec-gke"
resource.labels.namespace_name="airflow"
resource.labels.container_name="base"
jsonPayload.event=("collector_stage" OR "collector_article")
```

## 차트 해석

평균과 P95는 60초 구간의 stage/status별 분포입니다. 먼저 `ALIGN_SUM`과 `REDUCE_SUM`으로
Pod별 분포를 합친 뒤 평균은 `REDUCE_MEAN`, P95는 `ALIGN_PERCENTILE_95`로 산출합니다.
Pod별 P95를 평균 내지 않습니다. 분포에 `ALIGN_MEAN`을 직접 적용하지 않습니다.
히스토그램은 유한한 명시적 경계를 사용하며 P95는 버킷으로부터 추정한 값입니다.

기사 전체 구간과 하위 구간을 더해 전체 실행시간을 계산하지 않습니다.
멀티스레드 처리에서는 기사별 시간 합계가 실제 실행 경과시간보다 클 수 있습니다.
스레드 CPU 시간은 CPU 사용률이 아니며, 경과시간에서 CPU 시간을 뺀 값이 정확한 I/O 시간인 것도 아닙니다.
회차 사이 30~45분 대기 구간에 데이터가 없는 것은 정상이며 0건 또는 장애로 단정하지 않습니다.

Pod 부하는 기존 GKE 지표 `kubernetes.io/container/cpu/core_usage_time`의 시간 증가율과
`kubernetes.io/container/memory/used_bytes`를 함께 확인합니다. 이 둘을 위한 새 사용자 지표는
만들지 않습니다. 대상 Pod·컨테이너와 요청/제한 리소스도 함께 확인합니다.
임계값·알림은 실제 1/2/4 worker 비교 결과를 확인한 뒤 별도로 정하며 이 폴더에 알림 정책은 없습니다.

## 로컬 검증

```bash
python -m unittest discover -s tests -p test_naver_observability.py -v
```

테스트는 JSON 계약·추출 필드·낮은 라벨 수·버킷 순서·대시보드의 측정항목 참조와 집계 방식을 검사합니다.
컨테이너 검증에서는 `NAVER_OBSERVABILITY_ROOT`로 읽기 전용 정의 파일 경로를 지정할 수 있습니다.
API 스키마는 임시 환경의 `google-cloud-logging==3.17.2`와
`google-cloud-monitoring-dashboards==3.2.0` protobuf 파서로 알 수 없는 필드를 허용하지 않고
검사했습니다. 이 검증은 운영 API를 호출하지 않습니다.
로컬 JSON/protobuf 검증은 실제 수집·권한·차트 렌더링까지 검증하는 것은 아닙니다.

공식 스키마: [LogMetric](https://docs.cloud.google.com/logging/docs/reference/v2/rest/v2/projects.metrics),
[Dashboard](https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v1/projects.dashboards),
[분포 집계](https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.alertPolicies#Aligner).
