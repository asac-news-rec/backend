"""대분류·소분류 API 데이터 모델."""

from pydantic import BaseModel, Field


class CategoryResponse(BaseModel):
    category_list: list[str]


class SubcategoryRequest(BaseModel):
    category: str = Field(min_length=1)


class SubcategoryResponse(BaseModel):
    sub_category_list: list[str]
