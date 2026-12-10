"""상태 확인 HTTP 엔드포인트."""

from fastapi import APIRouter, Request

from ..observability import send_log, with_output_summary
from ..services import health as health_service

router = APIRouter()


@router.get("/health")
def health(request: Request):
    # [추가 4] API 입력값 로그: 이 API는 별도 입력 파라미터가 없습니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path, input={},
    )
    return with_output_summary(health_service.check_health(request.state.request_id))
