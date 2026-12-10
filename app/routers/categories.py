"""대분류·소분류 HTTP 요청·응답."""

from fastapi import APIRouter, Request

from ..observability import send_log, with_output_summary
from ..schemas.categories import CategoryResponse, SubcategoryRequest, SubcategoryResponse
from ..services import categories as categories_service

router = APIRouter()
legacy_router = APIRouter()


@legacy_router.post("/category", response_model=CategoryResponse, include_in_schema=False)
@router.post("/category", response_model=CategoryResponse)
def call_category(request: Request):
    # [추가 4] 대분류 조회에는 별도 입력 파라미터가 없습니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path, input={},
    )
    return with_output_summary(categories_service.get_categories(request.state.request_id))


@legacy_router.post("/subcategory", response_model=SubcategoryResponse, include_in_schema=False)
@router.post("/subcategory", response_model=SubcategoryResponse)
def call_subcategory(request: Request, body: SubcategoryRequest):
    # [추가 4] 검증된 본문의 대분류 조건을 기록합니다.
    send_log(
        "request.validated", request.state.request_id,
        method=request.method, path=request.url.path,
        input={"category": body.category},
    )
    return with_output_summary(categories_service.get_subcategories(body.category, request.state.request_id))
