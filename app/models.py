"""API 请求模型（/docs 表单带示例与下拉框）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

EndpointName = Literal["echo-a", "echo-b"]


class TrialStart(BaseModel):
    prefix: str = Field(..., examples=["10.1.0.0/16"], description="要试改的已有前缀")
    new_endpoint: EndpointName = Field(..., description="试改后的下一跳（回显端）")
    confirm_seconds: int = Field(30, ge=1, le=600, description="确认时限（秒）")


class RouteChange(BaseModel):
    prefix: str = Field(..., examples=["192.168.0.0/16"], description="正式改动的前缀")
    endpoint: EndpointName = Field(..., description="新的下一跳（回显端）")


class ProbeRequest(BaseModel):
    target: str = Field(..., examples=["10.1.0.9"], description="探测目标 IPv4 地址")
