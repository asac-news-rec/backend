"""[집계] Cloud SQL 행동 원본 → 불변 뉴스 순위 스냅샷을 저장합니다."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os

import psycopg


# 0점 제외·카테고리별 페이지 조회를 위한 집계 쿼리입니다.
SQL = """
-- 0점 기사는 저장하지 않습니다. 카테고리별 페이지를 위해 상위 N건 제한을 두지 않습니다.
WITH bounds AS (
    SELECT %(snapshot_at)s::timestamptz AS snapshot_at
), view_counts AS (
    SELECT
        v.article_id,
        COUNT(DISTINCT v.reader_id) AS popular_score,
        COUNT(*) FILTER (
            WHERE v.viewed_at >= b.snapshot_at - INTERVAL '5 minutes'
        ) AS trending_score
    FROM public.article_views AS v
    CROSS JOIN bounds AS b
    WHERE v.viewed_at >= b.snapshot_at - INTERVAL '24 hours'
      AND v.viewed_at < b.snapshot_at
    GROUP BY v.article_id
), like_counts AS (
    SELECT l.article_id, COUNT(*) AS score
    FROM public.article_likes AS l
    CROSS JOIN bounds AS b
    WHERE l.liked_at >= b.snapshot_at - INTERVAL '24 hours'
      AND l.liked_at < b.snapshot_at
    GROUP BY l.article_id
), scores AS (
    SELECT article_id, 'popular'::text AS ranking_type, popular_score AS score
    FROM view_counts
    UNION ALL
    SELECT article_id, 'likes', score FROM like_counts
    UNION ALL
    SELECT article_id, 'trending', trending_score FROM view_counts
)
SELECT
    b.snapshot_at,
    s.ranking_type,
    s.article_id,
    ROW_NUMBER() OVER (
        PARTITION BY s.ranking_type
        ORDER BY s.score DESC, a.published_at DESC, a.id DESC
    ) AS rank_position,
    s.score
FROM scores AS s
JOIN public.news_articles AS a ON a.id = s.article_id
CROSS JOIN bounds AS b
WHERE s.score > 0
""".strip()
RANKING_TYPES = ("popular", "likes", "trending")


def parse_snapshot_at(value: str) -> datetime:
    """시간대가 있는 5분 경계 시각을 UTC로 정규화합니다."""
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("snapshot_at에는 시간대가 필요합니다.")
    stamp = stamp.astimezone(timezone.utc)
    if stamp.minute % 5 or stamp.second or stamp.microsecond:
        raise ValueError("snapshot_at은 초·마이크로초가 0인 5분 경계여야 합니다.")
    if stamp > datetime.now(timezone.utc):
        raise ValueError("미래 snapshot_at은 집계할 수 없습니다.")
    return stamp


def db_password() -> str:
    """기존 작업과 같이 환경변수 또는 Secret Manager에서 읽습니다."""
    if os.environ.get("PGPASSWORD"):
        return os.environ["PGPASSWORD"]
    name = os.environ.get("PGPASSWORD_SECRET")
    if not name:
        raise ValueError("PGPASSWORD 또는 PGPASSWORD_SECRET이 필요합니다.")
    from google.cloud import secretmanager

    with secretmanager.SecretManagerServiceClient() as client:
        response = client.access_secret_version(request={"name": name})
    return response.payload.data.decode("utf-8")


def db_config() -> dict[str, str]:
    """실제 DB 연결값을 읽습니다. 반환값을 로그에 출력하지 않습니다."""
    missing = [name for name in ("PGHOST", "PGDATABASE", "PGUSER")
               if not os.environ.get(name)]
    if missing:
        raise ValueError("DB 환경변수가 없습니다: " + ", ".join(missing))
    return {
        "host": os.environ["PGHOST"],
        "port": os.environ.get("PGPORT", "5432"),
        "dbname": os.environ["PGDATABASE"],
        "user": os.environ["PGUSER"],
        "password": db_password(),
        "connect_timeout": "10",
        "application_name": "airflow_build_news_rankings",
        "options": (
            "-c statement_timeout=120000 -c lock_timeout=5000 "
            "-c idle_in_transaction_session_timeout=180000"
        ),
    }


def run(
    config: dict[str, str],
    snapshot_at: datetime,
    *,
    dry_run: bool = False,
) -> dict:
    """한 연결·트랜잭션으로 조회와 저장을 수행합니다. 실패는 호출자에 전파합니다."""
    stamp = parse_snapshot_at(snapshot_at.isoformat())
    params = {"snapshot_at": stamp}
    counts = dict.fromkeys(RANKING_TYPES, 0)
    with psycopg.connect(**config) as conn:
        # 첫 원본 조회 이후의 변경이 같은 집계에 섞이지 않도록 고정합니다.
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        if dry_run:
            conn.execute("SET TRANSACTION READ ONLY")
            rows = conn.execute(
                "SELECT ranking_type, count(*) FROM (" + SQL + ") AS preview "
                "GROUP BY ranking_type",
                params,
            ).fetchall()
            counts.update(dict(rows))
            status = "preview"
        else:
            inserted = conn.execute(
                """
                INSERT INTO public.news_ranking_snapshots (snapshot_at)
                VALUES (%s)
                ON CONFLICT (snapshot_at) DO NOTHING
                RETURNING snapshot_at
                """,
                (stamp,),
            ).fetchone()
            if inserted is None:
                status = "already_exists"
            else:
                conn.execute(
                    "INSERT INTO public.news_rankings "
                    "(snapshot_at, ranking_type, article_id, rank_position, score) "
                    + SQL,
                    params,
                )
                status = "published"
            # 정상적인 빈 스냅샷과 이미 완료된 스냅샷을 구분해 기록합니다.
            rows = conn.execute(
                "SELECT ranking_type, count(*) FROM public.news_rankings "
                "WHERE snapshot_at = %s GROUP BY ranking_type",
                (stamp,),
            ).fetchall()
            counts.update(dict(rows))
        result = {"status": status, "snapshot_at": stamp.isoformat(), "rows": counts}
    # with 블록의 커밋이 성공한 다음에만 성공 결과를 반환합니다.
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="기사별 세 순위를 Cloud SQL에 저장")
    parser.add_argument("--snapshot-at", required=True, type=parse_snapshot_at)
    parser.add_argument("--dry-run", action="store_true", help="원본 조회만 수행하고 저장하지 않음")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        result = run(db_config(), args.snapshot_at, dry_run=args.dry_run)
    except Exception as exc:
        # DB 비밀번호나 설정 사전·전체 Pod 명세는 출력하지 않습니다.
        state = getattr(exc, "sqlstate", None)
        if isinstance(exc, ValueError):
            logging.error("설정 오류: %s", exc)
        else:
            logging.error("순위 집계 실패: %s, SQLSTATE=%s", type(exc).__name__, state)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
