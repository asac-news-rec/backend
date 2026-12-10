"""HTTP 상태 코드와 독립적인 업무 오류."""


class InvalidFeedRequest(Exception):
    """조회 조건과 커서가 일치하지 않습니다."""


class ResourceNotFound(Exception):
    """요청한 기사가 없습니다."""


class ResourceExpired(Exception):
    """조회 목록 또는 커서가 만료되었습니다."""


class ServiceUnavailable(Exception):
    """요청 처리에 필요한 조회·저장·외부 호출을 완료하지 못했습니다."""
