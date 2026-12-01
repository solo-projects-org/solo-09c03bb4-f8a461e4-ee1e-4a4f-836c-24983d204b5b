"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class GridCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class GridOut(BaseModel):
    id: int
    name: str


class ExposuresCreate(BaseModel):
    labels: list[str] = Field(min_length=1)

    @field_validator("labels")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("labels 中存在重复项")
        return v


class ExposureOut(BaseModel):
    id: int
    label: str


class ExposuresOut(BaseModel):
    grid_id: int
    exposures: list[ExposureOut]


class ImageCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["original", "stack"]
    readable: bool = True
    # 派生图可附同网格内直接登记的基准叠加图号;完整权重仍由 weights 给出。
    base_image_id: int | None = None
    weights: dict[str, int] = Field(default_factory=dict)

    @field_validator("weights")
    @classmethod
    def _nonzero_weights(cls, v: dict[str, int]) -> dict[str, int]:
        zeros = sorted(k for k, w in v.items() if w == 0)
        if zeros:
            raise ValueError(f"权重必须为非零整数,以下曝光权重为 0: {zeros}")
        return v


class ImageOut(BaseModel):
    id: int
    grid_id: int
    name: str
    kind: str
    readable: bool
    base_image_id: int | None = None
    weights: dict[str, int]


class ImagesOut(BaseModel):
    grid_id: int
    images: list[ImageOut]


class ReadabilityUpdate(BaseModel):
    readable: bool


class ReconstructionRequest(BaseModel):
    old_image_id: int
    bad_exposures: list[str] = Field(default_factory=list)


class PlanTermOut(BaseModel):
    image_id: int
    image_name: str
    numerator: int
    denominator: int
    coefficient: str  # 形如 "3/2"、"-3"、"1"


class PlanOut(BaseModel):
    id: int
    grid_id: int
    old_image_id: int
    old_image_name: str
    status: str
    bad_exposures: list[str]
    target_weights: dict[str, int]
    terms: list[PlanTermOut]
