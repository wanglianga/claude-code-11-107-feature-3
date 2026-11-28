from typing import Optional

from pydantic import BaseModel, Field


class LoginIn(BaseModel):
    username: str
    password: str


class DishOut(BaseModel):
    code: str
    name: str
    station: str
    cook_seconds: int
    max_wait_seconds: int
    daily_total: int
    reserved: int
    consumed: int
    available: int
    price: int
    spec_options: dict


class SessionIn(BaseModel):
    physical_table_no: str = Field(min_length=1, max_length=16)


class ConfirmLineIn(BaseModel):
    dish_code: str
    spec: dict
    qty: int = Field(ge=1, le=20)
    remark: str = Field(default="", max_length=256)


class ConfirmIn(BaseModel):
    dispatch_policy: str = Field(default="batch", pattern="^(batch|immediate)$")
    lines: list[ConfirmLineIn] = Field(min_length=1)


class ModifyLineIn(BaseModel):
    qty: Optional[int] = Field(default=None, ge=1, le=20)
    remark: Optional[str] = Field(default=None, max_length=256)


class ItemIdsIn(BaseModel):
    item_ids: list[int] = Field(min_length=1)


class DisposalConfirmIn(BaseModel):
    note: str = Field(default="", max_length=256)


class AdvanceIn(BaseModel):
    seconds: int = Field(ge=1, le=7200)


# ---------------- 分账 / 付款 ----------------

class DinerIn(BaseModel):
    name: str = Field(min_length=1, max_length=32)


class ClaimIn(BaseModel):
    line_id: int
    portion_seq: int = Field(ge=1, le=20)
    diner_token: str = Field(min_length=8, max_length=64)


class PlanIn(BaseModel):
    method: str = Field(pattern="^(split|claim)$")
    claims: list[ClaimIn] = Field(default_factory=list)


class DinerTokenIn(BaseModel):
    diner_token: str = Field(min_length=8, max_length=64)


class PayIn(BaseModel):
    diner_token: str = Field(min_length=8, max_length=64)
    # 模拟支付网关结果：success 成功 / reject 拒绝 / lost 成功后丢响应
    mode: str = Field(pattern="^(success|reject|lost)$")
    request_no: str = Field(min_length=4, max_length=64)
    # 可选部分付款金额（整数分）；不传则一次性付清剩余
    amount_cents: Optional[int] = Field(default=None, ge=1)


class QueryPayIn(BaseModel):
    diner_token: str = Field(min_length=8, max_length=64)
    request_no: str = Field(min_length=4, max_length=64)


class QueryRefundIn(BaseModel):
    request_no: str = Field(min_length=4, max_length=64)
