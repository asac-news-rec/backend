"""[테스트 전용] 임시 PostgreSQL 16에서 SQL·컨테이너 CLI를 검증한 뒤 제거합니다."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4

import psycopg


ROOT = Path(__file__).resolve().parents[2]


def docker(*args: str, env: dict | None = None) -> str:
    result = subprocess.run(["docker", *args], env=env, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def main() -> int:
    suffix = secrets.token_hex(5)
    name = "codex-ranking-postgres-" + suffix
    dbname = "codex_ranking_test_" + suffix
    password = secrets.token_urlsafe(32)
    env = {**os.environ, "POSTGRES_PASSWORD": password, "POSTGRES_DB": dbname}
    started = False
    try:
        docker("run", "--detach", "--rm", "--name", name,
               "--publish", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
               "--env", "POSTGRES_PASSWORD", "--env", "POSTGRES_DB", "postgres:16", env=env)
        started = True
        port = docker("port", name, "5432/tcp").rsplit(":", 1)[1]
        config = {"host": "127.0.0.1", "port": port, "dbname": dbname,
                  "user": "postgres", "password": password}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                # 테스트와 같은 TCP 경로로 초기화 완료·대상 DB·인증까지 확인합니다.
                with psycopg.connect(**config, connect_timeout=1, autocommit=True) as probe:
                    probe.execute("SELECT 1").fetchone()
            except psycopg.OperationalError:
                time.sleep(0.25)
            else:
                break
        else:
            raise RuntimeError("임시 PostgreSQL TCP 연결 준비 시간 초과")
        env.update({
            "RANKING_TEST_DB": dbname,
            "RANKING_TEST_HOST": "127.0.0.1",
            "RANKING_TEST_PORT": port,
            "RANKING_TEST_PASSWORD": password,
        })
        tests = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(ROOT / "ranking" / "tests"),
             "-p", "test_build_news_rankings.py", "-v"],
            cwd=ROOT, env=env, timeout=90,
        )
        if tests.returncode:
            return tests.returncode
        stamp = datetime.now(timezone.utc)
        stamp = stamp.replace(minute=stamp.minute // 5 * 5, second=0, microsecond=0)
        with psycopg.connect(**config, autocommit=True) as admin:
            admin.execute("TRUNCATE public.news_rankings, public.news_ranking_snapshots, "
                          "public.article_views, public.article_likes, public.news_articles")
            for article in ("smoke-A", "smoke-B"):
                admin.execute("INSERT INTO public.news_articles VALUES (%s,%s)",
                              (article, stamp - timedelta(hours=1)))
                admin.execute("INSERT INTO public.article_views VALUES (%s,%s,%s,%s)",
                              (uuid4(), "reader-1", article, stamp - timedelta(minutes=1)))
            admin.execute("INSERT INTO public.article_likes VALUES (%s,%s,%s)",
                          ("reader-1", "smoke-A", stamp - timedelta(minutes=1)))
            cli_env = {**os.environ, "PGHOST": "127.0.0.1", "PGPORT": "5432",
                       "PGDATABASE": dbname, "PGUSER": "ranking_writer", "PGPASSWORD": password}
            command = ["run", "--rm", "--network", "container:" + name]
            for key in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD"):
                command.extend(["--env", key])
            image = os.environ.get("RANKING_TEST_IMAGE", "news-ranking:local-check")
            command.extend([image, "python", "-m", "ranking.build_news_rankings",
                            "--snapshot-at", stamp.isoformat()])
            first = json.loads(docker(*command, env=cli_env))
            repeated = json.loads(docker(*command, env=cli_env))
            assert first["status"] == "published", first
            assert first["rows"] == {"popular": 2, "likes": 1, "trending": 2}, first
            assert repeated["status"] == "already_exists", repeated
            snapshots = admin.execute("SELECT count(*) FROM public.news_ranking_snapshots").fetchone()[0]
            rankings = admin.execute("SELECT count(*) FROM public.news_rankings").fetchone()[0]
            assert (snapshots, rankings) == (1, 5), (snapshots, rankings)
            report = {"image": image, "postgres_version": admin.execute("SHOW server_version").fetchone()[0],
                      "database_tests": 12, "container_first_run": first,
                      "container_retry": repeated, "stored_snapshots": snapshots,
                      "stored_rankings": rankings}
        report_path = os.environ.get("RANKING_VALIDATION_REPORT")
        if report_path:
            Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return 0
    finally:
        if started:
            docker("rm", "--force", name)
            print("임시 PostgreSQL 컨테이너와 데이터 정리 완료", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
