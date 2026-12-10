from dotenv import load_dotenv
import math
import os
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env",override=False)

PGHOST      = os.environ.get("PGHOST","127.0.0.1")
PGPORT      = os.environ.get("PGPORT","5433")
PGDATABASE  = os.environ.get("PGDATABASE","newsdb")
PGUSER      = os.environ.get("PGUSER","recommend")
PGPASSWORD  = os.environ.get("PGPASSWORD")


def get_pool_max_size() -> int:
    try:
        size = int(os.environ.get("DB_POOL_MAX_SIZE", "4"))
    except ValueError as exc:
        raise ValueError("DB_POOL_MAX_SIZE must be a positive integer") from exc
    if size < 1:
        raise ValueError("DB_POOL_MAX_SIZE must be a positive integer")
    return size


def get_recommend_api_settings() -> tuple[str, float]:
    """추천 API의 기본 주소와 연결·읽기 제한 시간(초)을 반환합니다."""
    base_url = (
        os.environ.get("RECOMMEND_API_BASE_URL", "").strip().rstrip("/")
        or "http://10.10.0.220:8080"
    )
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("RECOMMEND_API_BASE_URL에 추천 서버의 HTTP(S) 주소를 설정하세요.")
    try:
        timeout = float(os.environ.get("RECOMMEND_API_TIMEOUT_SECONDS", "5"))
    except ValueError as exc:
        raise ValueError("RECOMMEND_API_TIMEOUT_SECONDS는 양의 유한한 숫자여야 합니다.") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("RECOMMEND_API_TIMEOUT_SECONDS는 양의 유한한 숫자여야 합니다.")
    return base_url, timeout


def get_feed_cache_settings() -> tuple[bool, float, int]:
    """내부 피드 캐시의 사용 여부·유효시간·최대 페이지 수를 검증합니다."""
    raw_enabled = os.environ.get("FEED_CACHE_ENABLED", "true").strip().lower()
    if raw_enabled not in {"true", "false"}:
        raise ValueError("FEED_CACHE_ENABLED는 true 또는 false여야 합니다.")
    try:
        ttl = float(os.environ.get("FEED_CACHE_TTL_SECONDS", "30"))
    except ValueError as exc:
        raise ValueError("FEED_CACHE_TTL_SECONDS는 양의 유한한 숫자여야 합니다.") from exc
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("FEED_CACHE_TTL_SECONDS는 양의 유한한 숫자여야 합니다.")
    try:
        max_pages = int(os.environ.get("FEED_CACHE_MAX_PAGES", "128"))
    except ValueError as exc:
        raise ValueError("FEED_CACHE_MAX_PAGES는 양의 정수여야 합니다.") from exc
    if max_pages < 1:
        raise ValueError("FEED_CACHE_MAX_PAGES는 양의 정수여야 합니다.")
    return raw_enabled == "true", ttl, max_pages
