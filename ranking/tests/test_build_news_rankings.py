"""PostgreSQL 16에서 실제 원본 조회·저장·재시도·롤백을 검증합니다."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import unittest
from uuid import uuid4

import psycopg
from psycopg import sql

from ranking.build_news_rankings import parse_snapshot_at, run


STAMP = datetime(2026, 11, 30, 0, 10, tzinfo=timezone.utc)


class RankingDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        name = os.environ.get("RANKING_TEST_DB")
        if not name:
            raise unittest.SkipTest("격리된 RANKING_TEST_DB가 필요합니다.")
        if not name.startswith("codex_ranking_test_"):
            raise RuntimeError("임시 검증 DB 이름만 허용합니다.")
        cls.config = {
            "host": os.environ["RANKING_TEST_HOST"],
            "port": os.environ["RANKING_TEST_PORT"],
            "dbname": name,
            "user": "postgres",
            "password": os.environ["RANKING_TEST_PASSWORD"],
        }
        cls.admin = psycopg.connect(**cls.config, autocommit=True)
        cls.admin.execute((Path(__file__).parent / "news_rankings_schema.sql").read_text())
        cls.admin.execute(sql.SQL("CREATE ROLE ranking_writer LOGIN PASSWORD {}").format(
            sql.Literal(cls.config["password"])
        ))
        cls.admin.execute("GRANT USAGE ON SCHEMA public TO ranking_writer")
        cls.admin.execute("GRANT SELECT ON public.news_articles, public.article_views, "
                          "public.article_likes TO ranking_writer")
        cls.admin.execute("GRANT SELECT, INSERT ON public.news_ranking_snapshots, "
                          "public.news_rankings TO ranking_writer")
        cls.writer = {**cls.config, "user": "ranking_writer"}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.admin.close()

    def setUp(self) -> None:
        self.admin.execute("ALTER TABLE public.news_rankings DROP CONSTRAINT IF EXISTS forced_failure")
        self.admin.execute("TRUNCATE public.news_rankings, public.news_ranking_snapshots, "
                           "public.article_views, public.article_likes, public.news_articles")

    def article(self, name: str, hours_old: int = 1) -> None:
        self.admin.execute("INSERT INTO public.news_articles VALUES (%s,%s)",
                           (name, STAMP - timedelta(hours=hours_old)))

    def view(self, article: str, reader: str, when: datetime) -> None:
        self.admin.execute("INSERT INTO public.article_views VALUES (%s,%s,%s,%s)",
                           (uuid4(), reader, article, when))

    def like(self, article: str, reader: str, when: datetime) -> None:
        self.admin.execute("INSERT INTO public.article_likes VALUES (%s,%s,%s)",
                           (reader, article, when))

    def rows(self, kind: str, stamp: datetime = STAMP) -> list:
        return self.admin.execute(
            "SELECT article_id, rank_position, score FROM public.news_rankings "
            "WHERE snapshot_at=%s AND ranking_type=%s ORDER BY rank_position",
            (stamp, kind),
        ).fetchall()

    def seed(self) -> None:
        self.article("A")
        self.article("B", hours_old=2)
        self.article("C")
        for reader, when in [
            ("r1", STAMP - timedelta(minutes=1)),
            ("r1", STAMP - timedelta(minutes=2)),
            ("r2", STAMP - timedelta(minutes=10)),
            ("r1", STAMP - timedelta(hours=24)),
            ("excluded_end", STAMP),
            ("excluded_old", STAMP - timedelta(hours=24, seconds=1)),
        ]:
            self.view("A", reader, when)
        self.view("B", "r1", STAMP - timedelta(minutes=4))
        self.view("C", "r8", STAMP - timedelta(minutes=5))
        self.view("deleted_article", "r9", STAMP - timedelta(minutes=1))
        self.like("A", "r1", STAMP - timedelta(hours=1))
        self.like("A", "r2", STAMP - timedelta(hours=24))
        self.like("B", "excluded_end", STAMP)
        self.like("C", "excluded_old", STAMP - timedelta(hours=24, seconds=1))

    def test_real_select_and_insert_with_only_required_grants(self) -> None:
        self.seed()
        result = run(self.writer, STAMP)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["rows"], {"popular": 3, "likes": 1, "trending": 3})
        self.assertEqual(self.rows("popular"), [("A", 1, 2), ("C", 2, 1), ("B", 3, 1)])
        self.assertEqual(self.rows("likes"), [("A", 1, 2)])
        self.assertEqual(self.rows("trending"), [("A", 1, 2), ("C", 2, 1), ("B", 3, 1)])

    def test_boundary_between_five_minute_and_24_hour_windows(self) -> None:
        self.article("A")
        self.view("A", "r1", STAMP - timedelta(minutes=5, seconds=1))
        result = run(self.writer, STAMP)
        self.assertEqual(result["rows"], {"popular": 1, "likes": 0, "trending": 0})

    def test_same_reader_repeats_count_once_for_popular(self) -> None:
        self.article("A")
        for _ in range(3):
            self.view("A", "same_reader", STAMP - timedelta(minutes=1))
        run(self.writer, STAMP)
        self.assertEqual(self.rows("popular"), [("A", 1, 1)])
        self.assertEqual(self.rows("trending"), [("A", 1, 3)])

    def test_retry_does_not_change_published_positions_or_scores(self) -> None:
        self.seed()
        run(self.writer, STAMP)
        before = {kind: self.rows(kind) for kind in ("popular", "likes", "trending")}
        self.view("B", "new_reader", STAMP - timedelta(minutes=1))
        self.admin.execute("DELETE FROM public.article_likes WHERE article_id='A'")
        self.assertEqual(run(self.writer, STAMP)["status"], "already_exists")
        self.assertEqual(before, {kind: self.rows(kind) for kind in before})
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM public.news_ranking_snapshots"
        ).fetchone()[0], 1)

    def test_new_version_keeps_previous_version(self) -> None:
        self.article("A")
        self.view("A", "r1", STAMP - timedelta(minutes=1))
        run(self.writer, STAMP)
        self.view("A", "r2", STAMP + timedelta(minutes=1))
        later = STAMP + timedelta(minutes=5)
        run(self.writer, later)
        self.assertEqual(self.rows("popular"), [("A", 1, 1)])
        self.assertEqual(self.rows("popular", later), [("A", 1, 2)])

    def test_rankings_failure_rolls_back_parent_snapshot(self) -> None:
        self.article("A")
        self.view("A", "r1", STAMP - timedelta(minutes=1))
        self.admin.execute("ALTER TABLE public.news_rankings ADD CONSTRAINT forced_failure CHECK (score < 1)")
        with self.assertRaises(psycopg.errors.CheckViolation):
            run(self.writer, STAMP)
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM public.news_ranking_snapshots"
        ).fetchone()[0], 0)
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM public.news_rankings"
        ).fetchone()[0], 0)

    def test_empty_inputs_still_publish_an_empty_snapshot(self) -> None:
        result = run(self.writer, STAMP)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["rows"], {"popular": 0, "likes": 0, "trending": 0})
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM public.news_ranking_snapshots"
        ).fetchone()[0], 1)

    def test_dry_run_reads_sources_without_writing(self) -> None:
        self.seed()
        result = run(self.writer, STAMP, dry_run=True)
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["rows"], {"popular": 3, "likes": 1, "trending": 3})
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM public.news_ranking_snapshots"
        ).fetchone()[0], 0)

    def test_more_than_twenty_articles_are_saved(self) -> None:
        for index in range(25):
            name = f"article-{index:02d}"
            self.article(name)
            self.view(name, "r1", STAMP - timedelta(minutes=1))
        result = run(self.writer, STAMP)
        self.assertEqual(result["rows"], {"popular": 25, "likes": 0, "trending": 25})
        self.assertEqual(len(self.rows("popular")), 25)

    def test_tied_scores_use_unique_article_id_as_last_order(self) -> None:
        for name in ("A", "Z"):
            self.article(name)
            self.view(name, "r1", STAMP - timedelta(minutes=1))
        run(self.writer, STAMP)
        self.assertEqual(self.rows("popular"), [("Z", 1, 1), ("A", 2, 1)])


class SnapshotInputTests(unittest.TestCase):
    def test_timezone_is_normalized_to_utc(self) -> None:
        self.assertEqual(parse_snapshot_at("2026-11-30T09:10:00+09:00"), STAMP)

    def test_naive_or_non_boundary_is_rejected(self) -> None:
        for value in ("2026-11-30T00:10:00", "2026-11-30T00:11:00+00:00",
                      "2026-11-30T00:10:01+00:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_snapshot_at(value)


if __name__ == "__main__":
    unittest.main()
