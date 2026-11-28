import json

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from . import serializers
from .clock import advance, get_now
from .database import get_db, init_db, session_scope
from .models import (
    Dish,
    DisposalTask,
    DiningSession,
    OrderLine,
    OrderRound,
    WorkItem,
)
from .schemas import (
    AdvanceIn,
    ConfirmIn,
    DinerIn,
    DinerTokenIn,
    DisposalConfirmIn,
    ItemIdsIn,
    LoginIn,
    ModifyLineIn,
    PayIn,
    PlanIn,
    QueryPayIn,
    QueryRefundIn,
    SessionIn,
)
from .security import current_staff, issue_token
from .seed import seed
from .services import domain, billing
from .services.domain import DomainError, idem_get, idem_put

app = FastAPI(
    title="堂食点单与出餐协作平台 API",
    version="1.0.0",
    description="虚构菜单 + 模拟时钟；顾客确认后才生成厨房工作项，份级追踪预留/耗用/接手/送达。",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _startup():
    init_db()
    seed()


def _scope(staff) -> str:
    return f"staff:{staff.id}"


def _run_idempotent(db, key: str | None, scope: str, fn):
    """幂等：同 key 重放直接返回首次结果，不重复执行业务。"""
    cached = idem_get(db, key, scope)
    if cached:
        return cached
    try:
        result = fn()
    except DomainError:
        raise
    status = 200
    idem_put(db, key, scope, status, result if isinstance(result, dict) else {"ok": True}, get_now(db))
    return status, result


# ---------------- 鉴权 ----------------

@app.post("/api/auth/login", tags=["auth"])
def login(body: LoginIn, db=Depends(get_db)):
    from .models import Staff
    staff = db.scalar(select(Staff).where(Staff.username == body.username))
    if staff is None or staff.password != body.password:
        raise HTTPException(401, "账号或密码错误")
    return {"token": issue_token(staff.username), "staff": serializers.staff_out(staff)}


@app.get("/api/auth/me", tags=["auth"])
def me(staff=Depends(current_staff)):
    return serializers.staff_out(staff)


# ---------------- 时钟 ----------------

@app.get("/api/clock", tags=["clock"])
def clock(db=Depends(get_db)):
    return {"now": get_now(db)}


@app.post("/api/clock/advance", tags=["clock"])
def clock_advance(body: AdvanceIn, db=Depends(get_db)):
    ts = advance(db, body.seconds)
    # 推进后处理超时转处置，并自动把到时的制作中菜品做好
    made = domain.auto_complete_due(db, ts)
    disposed = domain.sweep_timeouts(db, ts)
    db.commit()
    return {"now": ts, "auto_ready": made["ready"], "timeout_disposal_item_ids": disposed}


# ---------------- 菜单 ----------------

@app.get("/api/dishes", tags=["menu"])
def list_dishes(db=Depends(get_db)):
    dishes = db.scalars(select(Dish).order_by(Dish.code)).all()
    return [serializers.dish_out(d) for d in dishes]


# ---------------- 顾客：桌次与点单 ----------------

@app.post("/api/sessions", tags=["customer"])
def create_session(body: SessionIn, db=Depends(get_db)):
    s = domain.create_session(db, body.physical_table_no, get_now(db))
    db.commit()
    return serializers.session_out(db, s, get_now(db))


@app.get("/api/sessions", tags=["customer"])
def list_sessions(db=Depends(get_db)):
    rows = db.scalars(select(DiningSession).order_by(DiningSession.id.desc())).all()
    now = get_now(db)
    return [serializers.session_out(db, s, now) for s in rows]


@app.get("/api/sessions/{session_id}", tags=["customer"])
def get_session(session_id: int, db=Depends(get_db)):
    s = db.get(DiningSession, session_id)
    if s is None:
        raise HTTPException(404, "桌次不存在")
    return serializers.session_out(db, s, get_now(db))


@app.post("/api/sessions/{session_id}/confirm", tags=["customer"])
def confirm_order(
    session_id: int,
    body: ConfirmIn,
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    scope = f"customer:session:{session_id}"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        rnd = domain.confirm_order(db, session_id, body.model_dump(), get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    result = serializers.round_out(db, rnd)
    idem_put(db, idempotency_key, scope, 200, result, get_now(db))
    db.commit()
    return result


@app.post("/api/lines/{line_id}/cancel", tags=["customer"])
def cancel_line(
    line_id: int,
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    scope = f"customer:line:{line_id}:cancel"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        line = domain.cancel_line(db, line_id, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    result = serializers.line_out(db, line)
    idem_put(db, idempotency_key, scope, 200, result, get_now(db))
    db.commit()
    return result


@app.patch("/api/lines/{line_id}", tags=["customer"])
def modify_line(line_id: int, body: ModifyLineIn, db=Depends(get_db)):
    try:
        if body.qty is not None:
            line = domain.reduce_line(db, line_id, body.qty, get_now(db))
        elif body.remark is not None:
            line = db.get(OrderLine, line_id)
            if line is None:
                raise HTTPException(404, "点单行不存在")
            line.remark = body.remark
        else:
            raise HTTPException(422, "必须提供 qty 或 remark")
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return serializers.line_out(db, line)


@app.post("/api/lines/{line_id}/withdraw", tags=["manager"])
def withdraw_line(line_id: int, staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可撤行")
    try:
        out = domain.withdraw_line(db, line_id, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return out


# ---------------- 厨房 ----------------

@app.get("/api/kitchen/board", tags=["kitchen"])
def kitchen_board(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "chef":
        raise HTTPException(403, "仅厨师可查看厨房屏")
    items = db.scalars(
        select(WorkItem)
        .where(WorkItem.station == staff.station)
        .order_by(WorkItem.id)
    ).all()
    now = get_now(db)
    return {
        "station": staff.station,
        "now": now,
        "items": [serializers.item_out(db, i) for i in items],
    }


@app.post("/api/kitchen/start", tags=["kitchen"])
def kitchen_start(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.start_items(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/kitchen/complete", tags=["kitchen"])
def kitchen_complete(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.complete_items(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


# ---------------- 传菜 ----------------

@app.get("/api/runner/board", tags=["runner"])
def runner_board(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "runner":
        raise HTTPException(403, "仅传菜员可查看传菜屏")
    now = get_now(db)
    items = db.scalars(select(WorkItem).order_by(WorkItem.id)).all()
    relevant = [
        i for i in items
        if i.status in ("ready", "serving")
        and not (i.status == "ready" and i.held)
    ]
    mine = [i for i in items if i.status == "serving" and i.handed_by == staff.id]
    return {
        "now": now,
        "ready_to_take": [
            serializers.item_out(db, i) for i in relevant if i.status == "ready"
        ],
        "my_serving": [serializers.item_out(db, i) for i in mine],
    }


@app.post("/api/runner/handover", tags=["runner"])
def runner_handover(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.handover(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/runner/serve", tags=["runner"])
def runner_serve(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.serve(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


# ---------------- 处置与事件 ----------------

@app.get("/api/disposals", tags=["manager"])
def list_disposals(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可查看处置事项")
    tasks = db.scalars(select(DisposalTask).order_by(DisposalTask.id.desc())).all()
    return [serializers.disposal_out(db, t) for t in tasks]


@app.post("/api/disposals/{task_id}/confirm", tags=["manager"])
def confirm_disposal(
    task_id: int,
    body: DisposalConfirmIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        t = domain.confirm_disposal(db, task_id, staff, get_now(db), body.note)
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = serializers.disposal_out(db, t)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/events", tags=["ops"])
def list_events(
    session_id: int | None = Query(default=None),
    limit: int = Query(default=100, le=500),
    db=Depends(get_db),
):
    from .models import EventLog
    q = select(EventLog).order_by(EventLog.id.desc()).limit(limit)
    if session_id is not None:
        q = select(EventLog).where(EventLog.session_id == session_id).order_by(
            EventLog.id.desc()
        ).limit(limit)
    rows = db.scalars(q).all()
    return [
        {"ts": e.ts, "kind": e.kind, "actor": e.actor,
         "session_id": e.session_id, "payload": json.loads(e.payload)}
        for e in rows
    ]


@app.post("/api/sessions/{session_id}/close", tags=["manager"])
def close_session(session_id: int, staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可关桌结账")
    try:
        s = domain.end_session(db, session_id, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return serializers.session_out(db, s, get_now(db))


# ---------------- 顾客：分账 / 确认 / 付款 / 退款 ----------------

@app.post("/api/sessions/{session_id}/billing/diners", tags=["billing"])
def add_diner(session_id: int, body: DinerIn, db=Depends(get_db),
              idempotency_key: str | None = Header(default=None)):
    scope = f"billing:session:{session_id}"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        d = billing.add_diner(db, session_id, body.name, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = serializers.diner_out(d)
    idem_put(db, idempotency_key, scope, 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/sessions/{session_id}/billing", tags=["billing"])
def get_billing(session_id: int, db=Depends(get_db)):
    s = db.get(DiningSession, session_id)
    if s is None:
        raise HTTPException(404, "桌次不存在")
    return serializers.billing_board(db, s)


@app.post("/api/sessions/{session_id}/billing/plans", tags=["billing"])
def create_plan(session_id: int, body: PlanIn, db=Depends(get_db),
                idempotency_key: str | None = Header(default=None)):
    scope = f"billing:session:{session_id}"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        plan = billing.create_plan(
            db, session_id, body.method,
            [c.model_dump() for c in body.claims], get_now(db),
        )
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = serializers.plan_out(db, plan)
    idem_put(db, idempotency_key, scope, 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/sessions/{session_id}/billing/confirm", tags=["billing"])
def confirm_share(session_id: int, body: DinerTokenIn, db=Depends(get_db)):
    try:
        conf = billing.confirm_share(db, session_id, body.diner_token, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return {
        "diner_id": conf.diner_id, "plan_id": conf.plan_id,
        "amount_cents": conf.amount_cents, "status": conf.status,
        "dependency_fingerprint": conf.dependency_fingerprint,
    }


@app.post("/api/sessions/{session_id}/billing/revoke", tags=["billing"])
def revoke_confirmation(session_id: int, body: DinerTokenIn, db=Depends(get_db)):
    try:
        out = billing.revoke_confirmation(db, session_id, body.diner_token, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return out


@app.post("/api/sessions/{session_id}/billing/pay", tags=["billing"])
def pay(session_id: int, body: PayIn, db=Depends(get_db),
        idempotency_key: str | None = Header(default=None)):
    scope = f"billing:session:{session_id}"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        p = billing.pay(db, session_id, body.diner_token, body.mode,
                        body.request_no, get_now(db), amount=body.amount_cents,
                        idem_key=idempotency_key)
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = {
        "request_no": p.request_no, "amount_cents": p.amount_cents,
        "status": p.status, "gateway_txn": p.gateway_txn,
        "hint": "结果未知(pending)时请用同一原请求号调用查询接口，切勿重复发起",
    }
    idem_put(db, idempotency_key, scope, 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/sessions/{session_id}/billing/pay/query", tags=["billing"])
def query_pay(session_id: int, body: QueryPayIn, db=Depends(get_db)):
    try:
        p = billing.query_payment(db, session_id, body.diner_token,
                                  body.request_no, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return {
        "request_no": p.request_no, "amount_cents": p.amount_cents,
        "status": p.status, "gateway_txn": p.gateway_txn,
    }


@app.get("/api/sessions/{session_id}/billing/refunds", tags=["billing"])
def list_refunds(session_id: int, db=Depends(get_db)):
    from .models import Refund
    if db.get(DiningSession, session_id) is None:
        raise HTTPException(404, "桌次不存在")
    rows = db.scalars(select(Refund).where(
        Refund.session_id == session_id).order_by(Refund.id)).all()
    return [serializers.refund_out(db, r) for r in rows]


@app.post("/api/sessions/{session_id}/billing/refunds/query", tags=["billing"])
def query_refund(session_id: int, body: QueryRefundIn, db=Depends(get_db)):
    # 退款事实据实查询落账；unknown 未经查询确认前一律不计入已退
    try:
        r = billing.query_refund(db, session_id, body.request_no, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return serializers.refund_out(db, r)


@app.get("/api/health", tags=["ops"])
def health():
    return {"status": "ok"}
