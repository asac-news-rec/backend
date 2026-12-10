import psycopg
import json
from datetime import datetime
from uuid import uuid7
from typing import Literal

from .observability import fetch_query_rows

def fetch_news(
    conn,
    reader_id: str,
    category: str | None = None,
    subcategory: str | None = None,
    *,
    after: tuple[datetime, str] | None = None,
):
    params = [reader_id, category, category, subcategory, subcategory]
    cursor_condition = ""
    if after is not None:
        # 이전 페이지의 마지막 기사 다음부터 조회한다.
        cursor_condition = "AND (a.published_at, a.id) < (%s, %s)"
        params.extend(after)

    with conn.cursor() as cur:
        rows = fetch_query_rows(cur, f"""
            SELECT
                a.id AS article_id,
                a.title,
                a.subtitle,
                a.summary,
                a.tags,
                a.category,
                a.subcategory,
                a.published_at,
                a.author,
                a.publisher,
                a.language,
                a.is_synthetic,
                a.url,
                a.image_url,
                a.image_caption,
                (l.reader_id IS NOT NULL) AS is_liked
            FROM public.news_articles AS a
            LEFT JOIN public.article_likes AS l
                ON l.article_id = a.id
                AND l.reader_id = %s
            WHERE (%s::text IS NULL OR a.category = %s)
                AND (%s::text IS NULL OR a.subcategory = %s)
                {cursor_condition}
            ORDER BY a.published_at DESC, a.id DESC
            LIMIT 21
        """, params, operation="fetch_news")

    # 21번째 기사는 다음 페이지가 있는지 확인하는 데 사용한다.
    return rows[:20], len(rows) > 20


def fetch_news_by_ids(conn, reader_id: str, article_ids: list[str]) -> list[dict]:
    """지정한 기사들의 피드 정보와 독자별 좋아요 상태를 한 번에 조회합니다."""
    if not article_ids:
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.id AS article_id, a.title, a.subtitle, a.summary, a.tags,
                a.category, a.subcategory, a.published_at, a.author, a.publisher,
                a.language, a.is_synthetic, a.url, a.image_url, a.image_caption,
                (l.reader_id IS NOT NULL) AS is_liked
            FROM public.news_articles AS a
            LEFT JOIN public.article_likes AS l
                ON l.article_id = a.id AND l.reader_id = %s
            WHERE a.id = ANY(%s::text[])
            """,
            (reader_id, article_ids),
        )
        return cur.fetchall()


def fetch_liked_news(
    conn,
    reader_id: str,
    category: str | None = None,
    subcategory: str | None = None,
):
    """최근 24시간 좋아요가 많은 기사 최대 20건과 다음 결과 유무를 반환합니다.

    동점은 발행일·기사 ID 내림차순으로 정렬하며, 다음 페이지 커서는 아직 받지 않습니다.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH recent_likes AS (
                SELECT article_id, COUNT(*) AS like_count
                FROM public.article_likes
                WHERE liked_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'
                    AND liked_at <= CURRENT_TIMESTAMP
                GROUP BY article_id
            )
            SELECT
                a.id AS article_id,
                a.title,
                a.subtitle,
                a.summary,
                a.tags,
                a.category,
                a.subcategory,
                a.published_at,
                a.author,
                a.publisher,
                a.language,
                a.is_synthetic,
                a.url,
                a.image_url,
                a.image_caption,
                (l.reader_id IS NOT NULL) AS is_liked,
                COALESCE(r.like_count, 0) AS like_count
            FROM public.news_articles AS a
            LEFT JOIN recent_likes AS r ON r.article_id = a.id
            LEFT JOIN public.article_likes AS l
                ON l.article_id = a.id AND l.reader_id = %s
            WHERE (%s::text IS NULL OR a.category = %s)
                AND (%s::text IS NULL OR a.subcategory = %s)
            ORDER BY like_count DESC, a.published_at DESC, a.id DESC
            LIMIT 21
            """,
            (reader_id, category, category, subcategory, subcategory),
        )
        rows = cur.fetchall()

    return rows[:20], len(rows) > 20


# category고유값 추출
def fetch_big_category(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                distinct(a.category)
            FROM public.news_articles AS a
            order by category
        """)
        return cur.fetchall()

# category값을 받아서 sub_category값을 추출
def fetch_sub_category(conn,category):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT a.subcategory
            FROM public.news_articles AS a
            WHERE a.category = %s
                AND a.subcategory IS NOT NULL
            ORDER BY a.subcategory
            """, (category,))
        return cur.fetchall()

class ArticleNotFound(Exception):
    pass

def set_like(conn, reader_id, article_id, desired):
    with conn.cursor() as cur:
        # 같은 사용자·기사에 대한 동시 변경을 순서대로 처리
        key = json.dumps([reader_id, article_id], separators=(",", ":"))

        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (key,),
        )

        # 기사 존재 확인. 처리 도중 해당 기사가 삭제되는 것도 방지
        cur.execute(
            """
            SELECT id
            FROM public.news_articles
            WHERE id = %s
            FOR KEY SHARE
            """,
            (article_id,),
        )

        if cur.fetchone() is None:
            raise ArticleNotFound()

        if desired:
            # 좋아요 설정
            cur.execute(
                """
                INSERT INTO public.article_likes (reader_id, article_id)
                VALUES (%s, %s)
                ON CONFLICT (reader_id, article_id) DO NOTHING
                RETURNING article_id
                """,
                (reader_id, article_id),
            )
        else:
            # 좋아요 해제
            cur.execute(
                """
                DELETE FROM public.article_likes
                WHERE reader_id = %s AND article_id = %s
                RETURNING article_id
                """,
                (reader_id, article_id),
            )

        # 실제로 추가·삭제된 행이 있으면 True
        changed = cur.fetchone() is not None

        # 상태가 바뀐 경우에만 이력 저장
        if changed:
            change_id = uuid7()
            cur.execute(
                """
                INSERT INTO public.article_like_history
                    (change_id, reader_id, article_id, action)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    change_id,
                    reader_id,
                    article_id,
                    "like" if desired else "unlike",
                ),
            )

    return {
        "article_id": article_id,
        "is_liked": desired,
        "changed": changed,
    }

def fetch_news_detail(
    conn,
    article_id :str,
    reader_id:str
):

    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                a.id AS article_id,
                a.title,
                a.subtitle,
                a.summary,
                a.paragraphs,
                a.tags,
                a.category,
                a.subcategory,
                a.published_at,
                a.author,
                a.publisher,
                a.language,
                a.is_synthetic,
                a.url,
                a.image_url,
                a.image_caption,
                (l.reader_id IS NOT NULL) AS is_liked
            FROM public.news_articles AS a
            LEFT JOIN public.article_likes AS l
                ON l.article_id = a.id
                AND l.reader_id = %s
            WHERE a.id = %s
        """, (reader_id,article_id))
        row = cur.fetchone()
    return row

def save_news_impressions(
    conn,
    reader_id :str,
    response:dict
):
    rows = [
        (item['impression_id'],
         response['request_id'],
         reader_id,
         item['article_id'],
         item['position'],
         response['served_at'],
         item.get('score'),
         item.get('model_version'),
         item.get('features_as_of')
         )
         for item in response['items']
    ]

    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO public.news_impressions(
                impression_id,
                request_id,
                reader_id,
                article_id,
                position,
                served_at,
                score,
                model_version,
                features_as_of
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,rows)

def save_article_view(conn,view_id,reader_id:str,article_id:str):
    with conn.cursor() as cur:
        cur.execute(
            """
                INSERT INTO public.article_views(
                    view_id,
                    reader_id,
                    article_id
                )
                VALUES (%s,%s,%s)
            """,
            (view_id,reader_id,article_id)
        )

# 인기순 상위
# def fetch_popular_news(
#         conn,
#         reader_id:str,
#         category:str,
#         subcategory:str
# ):
#     with conn.cursor() as cur:
#         cur.execute(
#             """
#             WITH recent_views AS(
#                 SELECT
#                     article_id,
#                     COUNT(DISTINCT reader_id) AS reader_count
#                 FROM public.article_views
#                 WHERE viewd_at >= CURRUNT_TIMESTAMP - INTERVAL '24 hours'
#                     AND viewed_at <= CURRUNT_TIMESTAMP
#             )

#             SELCT
#                 a.id AS article_id,
#                 a.title,
#                 a.subtitle,
#                 a.summary,
#                 a.tags,
#                 a.category,
#                 a.subcategory,
#                 a.published_at,
#                 a.author,
#                 a.publisher,
#                 a.language,
#                 a.is_synthetic,
#                 a.url,
#                 a.image_url,
#                 a.image_caption,
#                 (l.reader_id IS NOT NULL) AS is_liked,
#                 r.reader_count
#             FROM public.news_articles AS a
#             JOIN recent_views as r
#                 on r.article_id = a.id
#             LEFT JOIN public.article_likes AS l
#                 ON l.article_id = a.id
#                 AND l.reader_id = %s
#             WHERE (%s::text IS NULL OR a.catetory = %s)
#                 AND (%s::text IS NULL OR a.subcatetory = %s)
#             ORDER BY
#                 r.reader_count DESC
#                 a.published_at DESC
#                 a.id DESC
#             LIMIT 21
#             """,
#             (reader_id,category,category,subcategory,subcategory)
#         )
#         rows = cur.fetchall()
#     return rows[:20],len(rows) > 20

# 조회수 상위 category
# def fetch_popular_categories(conn):
#     """최근 24시간의 대분류별 조회 독자 수를 집계합니다."""
#     with conn.cursor() as cur:
#         cur.execute(
#             """
#             SELECT
#                 a.category,
#                 COUNT(DISTINCT v.reader_id) AS reader_count
#             FROM public.article_views AS v
#             JOIN public.news_articles AS a
#                 ON a.id = v.article_id
#             WHERE v.viewed_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'
#                 AND v.viewed_at <= CURRENT_TIMESTAMP
#             GROUP BY a.category
#             ORDER BY reader_count DESC, a.category
#             LIMIT 20
#             """
#         )
#         return cur.fetchall()

# 인기순/급상승/좋아요순 조회
def fetch_ranked_news(
    conn: psycopg.Connection,
    reader_id: str,
    ranking_type: Literal["popular", "likes", "trending"],
    category: str | None = None,
    subcategory: str | None = None,
    *,
    snapshot_at: datetime | None = None,
    after_rank: int = 0,
) -> tuple[list[dict], bool]:
    """집계된 순위에서 기사 최대 20건과 다음 페이지 유무를 반환합니다.

    첫 조회: snapshot_at=None, after_rank=0
    다음 조회: 이전 페이지의 snapshot_at과 마지막 rank_position 전달
    """
    if ranking_type not in ("popular", "likes", "trending"):
        raise ValueError("지원하지 않는 순위 종류입니다.")

    if after_rank < 0:
        raise ValueError("after_rank는 0 이상이어야 합니다.")

    if snapshot_at is None and after_rank != 0:
        raise ValueError("다음 페이지 조회에는 snapshot_at이 필요합니다.")

    if snapshot_at is not None and snapshot_at.utcoffset() is None:
        raise ValueError("snapshot_at에는 시간대가 필요합니다.")

    with conn.cursor() as cur:
        cur.execute(
            """
            WITH selected_snapshot AS (
                SELECT snapshot_at
                FROM public.news_ranking_snapshots
                WHERE (
                    %s::timestamptz IS NULL
                    OR snapshot_at = %s::timestamptz
                )
                ORDER BY snapshot_at DESC
                LIMIT 1
            ),
            ranked_page AS (
                SELECT
                    a.id AS article_id,
                    a.title,
                    a.subtitle,
                    a.summary,
                    a.tags,
                    a.category,
                    a.subcategory,
                    a.published_at,
                    a.author,
                    a.publisher,
                    a.language,
                    a.is_synthetic,
                    a.url,
                    a.image_url,
                    a.image_caption,
                    (l.reader_id IS NOT NULL) AS is_liked,
                    r.rank_position,
                    r.score AS ranking_score
                FROM public.news_rankings AS r
                JOIN selected_snapshot AS s
                    ON s.snapshot_at = r.snapshot_at
                JOIN public.news_articles AS a
                    ON a.id = r.article_id
                LEFT JOIN public.article_likes AS l
                    ON l.article_id = a.id
                    AND l.reader_id = %s
                WHERE r.ranking_type = %s
                    AND r.rank_position > %s
                    AND r.score > 0
                    AND (%s::text IS NULL OR a.category = %s)
                    AND (%s::text IS NULL OR a.subcategory = %s)
                ORDER BY r.rank_position
                LIMIT 21
            )
            SELECT s.snapshot_at, p.*
            FROM selected_snapshot AS s
            LEFT JOIN ranked_page AS p ON TRUE
            ORDER BY p.rank_position
            """,
            (
                snapshot_at,
                snapshot_at,
                reader_id,
                ranking_type,
                after_rank,
                category,
                category,
                subcategory,
                subcategory,
            ),
        )
        rows = cur.fetchall()

    if not rows:
        # 집계 버전이 아직 없거나, 요청한 과거 버전이 삭제된 경우
        raise LookupError("조회할 집계 버전이 없거나 만료되었습니다.")

    # 버전은 있지만 조회할 기사가 없으면 빈 기사 행 하나가 나옵니다.
    items = [row for row in rows if row["article_id"] is not None]

    # 21번째 기사는 다음 페이지 유무 확인에만 사용합니다.
    return items[:20], len(items) > 20


def check_database(conn) -> dict:
    """기존 상태 확인 쿼리를 실행합니다."""
    return conn.execute("SELECT 1 AS ok").fetchone()


def fetch_public_news(
    conn, category: str | None = None, subcategory: str | None = None,
) -> tuple[list[dict], bool]:
    """최신순 첫 페이지의 공통 기사 정보만 읽습니다. 개인별 상태·노출 정보는 제외합니다."""
    with conn.cursor() as cur:
        rows = fetch_query_rows(
            cur,
            """
            SELECT
                a.id AS article_id, a.title, a.subtitle, a.summary, a.tags,
                a.category, a.subcategory, a.published_at, a.author, a.publisher,
                a.language, a.is_synthetic, a.url, a.image_url, a.image_caption
            FROM public.news_articles AS a
            WHERE (%s::text IS NULL OR a.category = %s)
                AND (%s::text IS NULL OR a.subcategory = %s)
            ORDER BY a.published_at DESC, a.id DESC
            LIMIT 21
            """,
            (category, category, subcategory, subcategory),
            operation="fetch_public_news",
        )
    return rows[:20], len(rows) > 20


def fetch_article_like_states(conn, reader_id: str, article_ids: list[str]) -> dict[str, bool]:
    """존재하는 기사들의 독자별 좋아요 상태를 한 번에 읽습니다."""
    if not article_ids:
        return {}
    with conn.cursor() as cur:
        rows = fetch_query_rows(
            cur,
            """
            SELECT a.id AS article_id, (l.reader_id IS NOT NULL) AS is_liked
            FROM public.news_articles AS a
            LEFT JOIN public.article_likes AS l
                ON l.article_id = a.id AND l.reader_id = %s
            WHERE a.id = ANY(%s::text[])
            """,
            (reader_id, article_ids),
            operation="fetch_article_like_states",
        )
        return {row["article_id"]: row["is_liked"] for row in rows}


def fetch_latest_ranking_snapshot(conn) -> datetime:
    """최신 집계 버전을 조회합니다. 없으면 기존 첫 페이지 정책대로 실패합니다."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT snapshot_at FROM public.news_ranking_snapshots
            ORDER BY snapshot_at DESC LIMIT 1
            """
        )
        row = cur.fetchone()
    if row is None:
        raise LookupError("사용할 수 있는 집계 버전이 없습니다.")
    return row["snapshot_at"]


def fetch_public_ranked_news(
    conn, ranking_type: Literal["popular", "likes", "trending"],
    category: str | None = None, subcategory: str | None = None, *, snapshot_at: datetime,
) -> tuple[list[dict], bool]:
    """지정 버전의 순위 첫 페이지를 독자별 상태 없이 조회합니다."""
    if ranking_type not in ("popular", "likes", "trending"):
        raise ValueError("지원하지 않는 순위 종류입니다.")
    if snapshot_at.utcoffset() is None:
        raise ValueError("snapshot_at에는 시간대가 필요합니다.")
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH selected_snapshot AS (
                SELECT snapshot_at FROM public.news_ranking_snapshots
                WHERE snapshot_at = %s::timestamptz
            ), ranked_page AS (
                SELECT
                    a.id AS article_id, a.title, a.subtitle, a.summary, a.tags,
                    a.category, a.subcategory, a.published_at, a.author, a.publisher,
                    a.language, a.is_synthetic, a.url, a.image_url, a.image_caption,
                    r.rank_position, r.score AS ranking_score
                FROM public.news_rankings AS r
                JOIN selected_snapshot AS s ON s.snapshot_at = r.snapshot_at
                JOIN public.news_articles AS a ON a.id = r.article_id
                WHERE r.ranking_type = %s AND r.rank_position > 0 AND r.score > 0
                    AND (%s::text IS NULL OR a.category = %s)
                    AND (%s::text IS NULL OR a.subcategory = %s)
                ORDER BY r.rank_position LIMIT 21
            )
            SELECT s.snapshot_at, p.* FROM selected_snapshot AS s
            LEFT JOIN ranked_page AS p ON TRUE
            ORDER BY p.rank_position
            """,
            (snapshot_at, ranking_type, category, category, subcategory, subcategory),
        )
        rows = cur.fetchall()
    if not rows:
        raise LookupError("조회할 집계 버전이 없거나 만료되었습니다.")
    items = [row for row in rows if row["article_id"] is not None]
    return items[:20], len(items) > 20
