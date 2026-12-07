"""익명 독자 쿠키를 유지하면서 뉴스 피드를 순서대로 조회합니다."""

import argparse
import json
import math
import sys
import time
from urllib.parse import urlsplit

import requests


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base_url",
        help="로컬: http://127.0.0.1:8000 / Cloud Run: https://서비스주소/api",
    )
    limit = parser.add_mutually_exclusive_group()
    limit.add_argument("--count", type=int, help="조회 횟수 (시간 미지정 시 기본 5회)")
    limit.add_argument("--duration-minutes", type=float, help="쿠키 발급 후 조회를 반복할 시간 (분)")
    parser.add_argument("--interval", type=float, default=1, help="응답 후 다음 요청까지 대기할 시간 (초, 기본 1초)")
    parser.add_argument("--sort-by", choices=("latest", "recommended"), default="latest")
    args = parser.parse_args()
    if args.count is None and args.duration_minutes is None:
        args.count = 5
    if args.count is not None and args.count < 1:
        parser.error("--count는 1 이상이어야 합니다.")
    duration_seconds = args.duration_minutes * 60 if args.duration_minutes is not None else None
    if duration_seconds is not None and (not math.isfinite(duration_seconds) or duration_seconds <= 0):
        parser.error("--duration-minutes는 0보다 큰 유한한 값이어야 합니다.")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval은 0보다 큰 유한한 값이어야 합니다.")

    base_url = args.base_url.rstrip("/")
    address = urlsplit(base_url)
    if address.scheme not in ("http", "https") or not address.netloc:
        parser.error("base_url에 http:// 또는 https://로 시작하는 API 주소를 입력하세요.")

    try:
        with requests.Session() as session:
            session.headers["Origin"] = f"{address.scheme}://{address.netloc}"
            issued = session.post(f"{base_url}/v1/user/anonymous", timeout=30)
            issued.raise_for_status()

            deadline = time.monotonic() + duration_seconds if duration_seconds is not None else None
            index = 0
            while args.count is None or index < args.count:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                index += 1
                started = time.perf_counter()
                record = {
                    "index": index,
                    "status_code": None,
                    "sort_by": args.sort_by,
                    "article_count": None,
                    "log_request_id": None,
                    "response_request_id": None,
                }
                try:
                    response = session.post(
                        f"{base_url}/v1/news/feed",
                        json={"sort_by": args.sort_by},
                        timeout=30,
                    )
                    record["client_elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                    record["status_code"] = response.status_code
                    record["log_request_id"] = response.headers.get("X-Request-ID")
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise ValueError("JSON 객체 응답이 필요합니다.")
                    record["article_count"] = len(payload.get("items", []))
                    record["response_request_id"] = payload.get("request_id")
                except (requests.RequestException, ValueError) as error:
                    record["error_type"] = type(error).__name__
                if "client_elapsed_ms" not in record:
                    record["client_elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
                print(json.dumps(record, ensure_ascii=False), flush=True)
                # 시간 지정 모드는 실패도 기록하고 다음 간격에 다시 조회합니다.
                if "error_type" in record and deadline is None:
                    return 1
                if args.count is not None and index >= args.count:
                    break
                pause = args.interval
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    pause = min(pause, remaining)
                time.sleep(pause)
    except KeyboardInterrupt:
        print("조회 생성을 중단했습니다.", file=sys.stderr)
        return 130
    except (requests.RequestException, ValueError) as error:
        print(f"조회 실패: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
